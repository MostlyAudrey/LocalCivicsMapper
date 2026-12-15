"""Import a folder of official records (e.g. files a city sent in reply to a public-records request).

Each usable file becomes one PENDING `official_record` article (triage skipped, like crawled records) under an
inactive records source. Nothing is fetched: the files are already here. The article URL is a wiki path,
`/records/<release>/<file>`; the website serves the original file there (behind the site password) by looking
up the article's `doc_meta.path`, so only files imported here can be served.

File kinds come from the names the city uses, e.g.
  Planning-Commission-Minutes-2022-06-22.pdf   -> minutes (final)
  05A-PC-Minutes-Apr13-and-May11-2022.pdf      -> draft minutes in a packet (skipped when the final is here)
  06A-717-D-St-Tentative-Subdivision-Map.pdf   -> staff report (agenda item 6A)
  PC-Agenda-06-08-22.doc                       -> agenda (skipped unless include_agendas)
  PC-Mtg-Cancellation-Notice-02-22-23.doc      -> cancellation notice (skipped: nothing to extract)
"""
from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote
from xml.etree import ElementTree

from psycopg_pool import AsyncConnectionPool

from civic_tracker.crawler.agendacenter import _when
from civic_tracker.crawler.civicclerk import MAX_TEXT_CHARS, join_pages, pdf_pages
from civic_tracker.crawler.pdflinks import parse_doc_date
from civic_tracker.db import repositories as repo

SUPPORTED = (".pdf", ".docx", ".doc")
ITEM_RE = re.compile(r"^(\d{2}[A-Z])-")
ISO_DATE_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")
MDY_DATE_RE = re.compile(r"(?<!\d)(\d{2})-(\d{2})-(\d{2})(?!\d)")


@dataclass
class RecordFile:
    path: Path
    kind: str                       # minutes | draft_minutes | staff_report | agenda | cancellation | document
    item: Optional[str] = None      # agenda item number, e.g. "06A"
    meeting_date: Optional[date] = None
    skip: Optional[str] = None      # reason, when the file is not imported
    pages: List[str] = field(default_factory=list)


def file_kind(name: str) -> str:
    n = name.lower()
    if "cancellation" in n:
        return "cancellation"
    if n.startswith("planning-commission-") and "minutes" in n:
        return "minutes"
    if "minutes" in n:
        return "draft_minutes"
    if re.match(r"pc-agenda", n):
        return "agenda"
    if ITEM_RE.match(name):
        return "staff_report"
    return "document"


def date_from_name(name: str) -> Optional[date]:
    m = ISO_DATE_RE.search(name)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = MDY_DATE_RE.search(name)
        if not m:
            return None
        mo, d, y = map(int, m.groups())
        y += 2000
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def docx_text(path: Path) -> List[str]:
    """Paragraph text of a .docx (stdlib only), as one 'page'."""
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path) as z:
        root = ElementTree.fromstring(z.read("word/document.xml"))
    paras = ["".join(t.text or "" for t in p.iter(ns + "t")) for p in root.iter(ns + "p")]
    return ["\n".join(p for p in paras if p.strip())]


def doc_text(path: Path) -> List[str]:
    """Old binary Word (.doc) via antiword, if installed."""
    exe = shutil.which("antiword")
    if not exe:
        raise RuntimeError("needs antiword to read .doc files (apt install antiword)")
    out = subprocess.run([exe, str(path)], capture_output=True, text=True, timeout=60, check=True).stdout
    return [out]


def read_pages(path: Path) -> List[str]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return pdf_pages(path.read_bytes())
    if suffix == ".docx":
        return docx_text(path)
    return doc_text(path)


def humanize(name: str) -> str:
    stem = ITEM_RE.sub("", Path(name).stem)
    stem = re.sub(r"-reduced$", "", stem, flags=re.I)
    return re.sub(r"\s+", " ", stem.replace("-", " ")).strip()


def plan_folder(folder: Path, *, include_agendas: bool = False) -> List[RecordFile]:
    """Classify every file and decide what to skip. Reads the text of the files it will import."""
    files = sorted(p for p in folder.iterdir() if p.is_file())
    names = {p.name.lower() for p in files}
    out: List[RecordFile] = []
    for p in files:
        rf = RecordFile(path=p, kind=file_kind(p.name))
        m = ITEM_RE.match(p.name)
        rf.item = m.group(1) if m else None
        rf.meeting_date = date_from_name(p.name)
        if p.suffix.lower() not in SUPPORTED:
            rf.skip = f"unsupported file type {p.suffix or '(none)'}"
        elif rf.kind == "cancellation":
            rf.skip = "meeting cancellation notice (nothing to extract)"
        elif rf.kind == "agenda" and not include_agendas:
            rf.skip = "agenda (the minutes and staff reports cover the same items)"
        elif re.search(r"-reduced\.pdf$", p.name, re.I) and re.sub(r"-reduced", "", p.name.lower()) in names:
            rf.skip = "smaller copy of a file that is also here"
        out.append(rf)

    finals = {rf.meeting_date for rf in out if rf.kind == "minutes" and rf.meeting_date}
    for rf in out:
        if rf.skip:
            continue
        try:
            rf.pages = read_pages(rf.path)
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the import
            rf.skip = f"could not read: {exc}"[:200]
            continue
        if not any(p.strip() for p in rf.pages):
            rf.skip = "no text layer (scanned; OCR not supported)"
            continue
        if rf.meeting_date is None:
            rf.meeting_date = parse_doc_date(" ".join(p for p in rf.pages[:2] if p)[:3000])
        if rf.meeting_date is None:
            rf.skip = "no date in the file name or its first pages"
        elif rf.kind == "draft_minutes" and rf.meeting_date in finals:
            rf.skip = "draft minutes; the final minutes of that meeting are here"
    return out


def record_title(city: str, body: str, rf: RecordFile) -> str:
    d = rf.meeting_date.isoformat() if rf.meeting_date else "undated"
    label = {"minutes": "Minutes", "draft_minutes": "Draft minutes", "agenda": "Agenda"}.get(rf.kind)
    if label is None:
        label = f"Item {rf.item}: {humanize(rf.path.name)}" if rf.item else humanize(rf.path.name)
    return f"{city} {body}, {d}: {label}"[:500]


async def import_folder(
    pool: AsyncConnectionPool,
    folder: Path,
    source: Dict[str, Any],
    *,
    release: str,
    body: str,
    include_agendas: bool = False,
    dry_run: bool = False,
    progress: Callable[[str], None] = lambda _m: None,
) -> List[str]:
    """Import the folder's records under `source`. Returns one result line per file."""
    from civic_tracker.crawler.scraper import CrawlStats, _store, _store_outcome

    cfg = source.get("scrape_config") or {}
    city = cfg.get("jurisdiction") or ""
    tz = cfg.get("timezone", "America/Los_Angeles")
    lines: List[str] = []
    plan = plan_folder(folder, include_agendas=include_agendas)
    for i, rf in enumerate(plan):
        if rf.skip:
            lines.append(f"skip   {rf.path.name}: {rf.skip}")
            continue
        url = f"/records/{quote(release)}/{quote(rf.path.name)}"
        title = record_title(city, body, rf)
        if dry_run:
            lines.append(f"import {rf.path.name}: {title} ({len(rf.pages)} pages)")
            continue
        progress(f"{i + 1}/{len(plan)} {rf.path.name}")
        async with pool.connection() as conn:
            known = not await repo.filter_new_urls(conn, [url])
        if known:
            lines.append(f"skip   {rf.path.name}: already imported")
            continue
        kind = "minutes" if rf.kind in ("minutes", "draft_minutes") else rf.kind  # Stage 2 vote rules
        head = f"{city} {body} meeting, {rf.meeting_date.isoformat()}. {title.split(': ', 1)[-1]}"
        st = CrawlStats()
        new_id = await _store(
            pool, st, source, url=url, title=title, author=None, published_at=_when(rf.meeting_date, tz),
            text=f"{head}\n\n{join_pages(rf.pages)}"[:MAX_TEXT_CHARS], since=None, until=None, backfill=False,
            genre="official_record",
            doc_meta={"platform": "records_release", "release": release, "body": body, "kind": kind,
                      "file_kind": rf.kind, "item": rf.item, "meeting_date": rf.meeting_date.isoformat(),
                      "file": rf.path.name, "path": str(rf.path.resolve()), "pages": len(rf.pages)},
        )
        lines.append(f"queued {rf.path.name}: article #{new_id}" if new_id else
                     f"skip   {rf.path.name}: {_store_outcome(CrawlStats(), st)}")
    return lines
