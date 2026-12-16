"""Re-read official records that were stored cut at the old 40,000-character limit, and requeue them.

Until v1.13 every official record's text was cut at 40,000 characters. Long documents are now processed in
sections (pipeline/sections.py), so this re-reads each cut record in full - downloading it again through the
polite client (robots.txt, one request at a time, >= CRAWL_DELAY_SECONDS apart), or from disk for records
releases - and puts it back in the queue. Its current extraction stays visible until the worker re-processes
it; the worker then replaces it in one transaction.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from psycopg_pool import AsyncConnectionPool

import httpx

from civic_tracker.crawler.civicclerk import (MAX_TEXT_CHARS, _pages, api_base, flatten_items, join_pages,
                                              split_packet, staff_report)
from civic_tracker.crawler.polite import SourceThrottled
from civic_tracker.crawler.scraper import _Robots, make_client, sha256_text

log = logging.getLogger(__name__)

OLD_CAP = 40_000  # stored text was stripped after the cut, so cut records are 39,900-40,000 chars
PLATFORMS = ("civicclerk", "civicplus_agendacenter", "pdf_links", "records_release")
PROBE_CHARS = 200


@dataclass
class ReloadStats:
    found: int = 0
    reloaded: int = 0
    unchanged: int = 0
    failed: List[str] = field(default_factory=list)
    lines: List[str] = field(default_factory=list)


def splice(old_text: str, body: str) -> Optional[str]:
    """The stored text with its document body replaced by the full `body`: the header the crawler put before
    the body (meeting, item, recommendation) is kept. None when the body can't be found in the stored text."""
    probe = body[:PROBE_CHARS]
    i = old_text.find(probe) if probe else -1
    if i < 0:
        return None
    return (old_text[:i] + body)[:MAX_TEXT_CHARS]


async def capped_articles(pool: AsyncConnectionPool, platform: Optional[str] = None,
                          article_ids: Optional[List[int]] = None) -> List[Dict]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT id, url, title, full_text, processing_status, doc_meta FROM TB_Article
               WHERE length(full_text) BETWEEN %s - 100 AND %s AND doc_meta->>'platform' = ANY(%s)
                 AND processing_status NOT IN ('IN_PROGRESS')
                 AND (%s::text IS NULL OR doc_meta->>'platform' = %s)
                 AND (%s::int[] IS NULL OR id = ANY(%s))
               ORDER BY doc_meta->>'platform', doc_meta->>'packet_file_id', id""",
            (OLD_CAP, OLD_CAP, list(PLATFORMS), platform, platform, article_ids, article_ids))
        return list(await cur.fetchall())


class _Fetcher:
    """Full document text per record, by platform. Packets are downloaded once per run."""

    def __init__(self, client) -> None:
        self.client = client
        self.robots = _Robots()
        self._packets: Dict[str, List[Dict]] = {}

    async def _pdf(self, url: str) -> List[str]:
        if not await self.robots.allowed(self.client, url):
            raise PermissionError(f"robots.txt disallows {url}")
        return await _pages(self.client, url)

    async def body(self, art: Dict) -> str:
        m = art["doc_meta"] or {}
        plat, kind = m.get("platform"), m.get("kind")
        if plat == "records_release":
            from civic_tracker.crawler.records_import import read_pages
            return join_pages(await asyncio.to_thread(read_pages, Path(m["path"])))
        if plat in ("pdf_links", "civicplus_agendacenter"):
            return join_pages(await self._pdf(art["url"]))
        if plat == "civicclerk":
            tenant = m["tenant"]
            if kind == "minutes":
                return join_pages(await self._pdf(
                    f"{api_base(tenant)}/Meetings/GetMeetingFileStream(fileId={m['minutes_file_id']},plainText=false)"))
            if kind == "staff_report":
                try:
                    return join_pages(await self._pdf(m["report_url"]))
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                # the report was re-uploaded since we crawled it: look its current link up on the agenda
                r = await self.client.get(f"{api_base(tenant)}/Meetings/{m['agenda_id']}")
                r.raise_for_status()
                for it in flatten_items(r.json().get("items")):
                    if it.get("id") == m["item_id"] and (rep := staff_report(it)):
                        return join_pages(await self._pdf(rep["pdfMediaFullPath"]))
                raise LookupError(f"item {m['item_id']} has no staff report on agenda {m['agenda_id']}")
            if kind == "packet_staff_report":
                pkt = f"{api_base(tenant)}/Meetings/GetMeetingFileStream(fileId={m['packet_file_id']},plainText=false)"
                if pkt not in self._packets:
                    self._packets = {pkt: split_packet(await self._pdf(pkt))}  # keep one packet in memory
                key = art["url"].rsplit("#packet-", 1)[1].split("-", 1)[1]
                for p in self._packets[pkt]:
                    if (p["file_no"] or f"p{p['start_page']}") == key:
                        return p["text"]
                # Packets split before repeated cover pages were merged start reports at other pages: find the
                # report by its body instead.
                for p in self._packets[pkt]:
                    probe = p["text"][:PROBE_CHARS]
                    if probe and probe in art["full_text"]:
                        return p["text"]
                raise LookupError(f"report {key} not found in packet {m['packet_file_id']}")
        raise ValueError(f"don't know how to re-read {plat}/{kind}")


async def reload_capped(pool: AsyncConnectionPool, *, platform: Optional[str] = None,
                        article_ids: Optional[List[int]] = None, limit: Optional[int] = None,
                        dry_run: bool = False, progress: Callable[[str], None] = lambda _m: None) -> ReloadStats:
    st = ReloadStats()
    arts = await capped_articles(pool, platform, article_ids)
    st.found = len(arts)
    if limit:
        arts = arts[:limit]
    if dry_run:
        by: Dict[str, int] = {}
        for a in arts:
            k = f"{a['doc_meta'].get('platform')}/{a['doc_meta'].get('kind')}"
            by[k] = by.get(k, 0) + 1
        st.lines = [f"{n:4}  {k}" for k, n in sorted(by.items(), key=lambda x: -x[1])]
        return st
    async with make_client() as client:
        f = _Fetcher(client)
        for n, art in enumerate(arts, 1):
            progress(f"{n}/{len(arts)} #{art['id']} {art['title'][:70]}")
            try:
                body = await f.body(art)
            except SourceThrottled as exc:
                st.failed.append(f"#{art['id']}: site throttled us, stopping: {exc}")
                break
            except Exception as exc:  # noqa: BLE001 - one unreadable record must not stop the run
                st.failed.append(f"#{art['id']}: {type(exc).__name__}: {str(exc)[:200]}")
                continue
            text = splice(art["full_text"], body)
            if text is None:
                st.failed.append(f"#{art['id']}: re-read text does not match the stored text")
                continue
            if len(text) <= len(art["full_text"]):
                st.unchanged += 1
                continue
            try:
                async with pool.connection() as conn:
                    # back to the queue with Stage 1 cleared; the current extraction stays until the worker
                    # replaces it (orchestrator: an article with an extraction is re-resolved in replace mode)
                    await conn.execute(
                        """UPDATE TB_Article SET full_text = %s, content_hash = %s, resolved_text = NULL,
                                  evidence_bundle = NULL, candidate_entities = NULL,
                                  processing_status = 'PENDING', claimed_at = NULL
                           WHERE id = %s AND processing_status <> 'IN_PROGRESS'""",
                        (text, sha256_text(text), art["id"]))
            except Exception as exc:  # noqa: BLE001
                st.failed.append(f"#{art['id']}: could not save: {type(exc).__name__}: {str(exc)[:200]}")
                continue
            st.reloaded += 1
            st.lines.append(f"#{art['id']}: {len(art['full_text']):,} -> {len(text):,} chars: {art['title'][:70]}")
    return st
