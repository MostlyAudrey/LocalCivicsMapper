"""Long documents (staff reports with attachments, packets, long minutes) in sections.

A document longer than SECTION_THRESHOLD_CHARS is cut into sections of about SECTION_TARGET_CHARS at its own
structure (attachment / exhibit headings, agenda-item headings in minutes, else paragraph breaks). Stage 1 and
the Stage 2 LLM call run once per section; the per-section extractions are merged into one result before the
quote check and the resolver, so the rest of the pipeline sees one ordinary article.

Effort is spent by section value: the opening section is always processed, public-comment letters and
correspondence first, technical appendices (traffic studies, CEQA checklists, plan sets, mostly-number tables)
last; at most MAX_SECTIONS per document. Skipped sections are reported, not silently dropped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from civic_tracker.pipeline.stage2_llm import ArticleExtractionResult, fit_lengths

SECTION_THRESHOLD_CHARS = 45_000  # documents up to this length go to the LLM in one piece (as before)
SECTION_TARGET_CHARS = 30_000     # a section is at most this long
MAX_SECTIONS = 8                  # sections processed per document (the rest are skipped and reported)
LIST_ZONE_CHARS = 5_000           # attachment headings this early are the report's list of attachments
PREAMBLE_CHARS = 3_000            # opening of the document sent with every later section (subject, roll call)

# "Attachment 3 - Public Comments", "EXHIBIT A", "Appendix C: Traffic Study"
# (a heading line: the word, an identifier, then end of line or a separator - not a wrapped cross-reference such
# as "Exhibit F of the Development Agreement), ...")
ATTACHMENT_RE = re.compile(
    r"(?im)^[ \t]*(?:attachment|exhibit|appendix|enclosure)[ \t]+(?:no\.?[ \t]*)?#?[\"“]?(?:\d{1,2}|[a-z]{1,2})"
    r"[\"”]?\.?[ \t]*(?:[-–—:.][^\n]{0,90})?$")
# minutes / agenda items: "6. PUBLIC HEARINGS", "B.2 CONFERENCE WITH ...", "VIDEO C. PLEDGE ...", "06A Item"
ITEM_RE = re.compile(r"(?m)^[ \t]*(?:VIDEO[ \t]+)?(?:[A-Z]\.\d{1,2}\.?|\d{1,2}[A-Z]?\.|\d{2}[A-Z]|[A-Z]\.)[ \t]+[A-Z][^\n]{3,}$")

HIGH_LABEL_RE = re.compile(r"(?i)public comment|comments? received|correspondence|letters?\b|e-?mails?\b|petition"
                           r"|testimony|speaker|minutes|commission meeting|council meeting|public hearing")
HIGH_BODY_RE = re.compile(r"(?i)public comments?\b|comments? received|correspondence received")
LOW_VALUE_RE = re.compile(
    r"(?i)traffic|transportation (?:impact|study|analysis)|\bVMT\b|initial study|checklist|mitigation monitoring"
    r"|air quality|noise|geotechnical|biological|arborist|phase i\b|site assessment|greenhouse|hydrolog|drainage"
    r"|plan set|project plans|site plans?|floor plans?|elevations|technical|cultural resources|specifications"
    r"|schedule of values|financial statements?|budget detail|maps?\b"
    # plan / code / agreement text: long, few people in it
    r"|specific plan|general plan|form[- ]based code|zoning code|design guidelines|development agreement"
    r"|legal description|conditions of approval|applicable city ordinances|impact fees|project features"
    r"|sustainability commitments|mitigation|consistency analysis")
NUMERIC_SHARE_LOW = 0.20  # sections where >= 20% of the non-space characters are digits are tables

SECTION_MARK = "=== SECTION {n}/{total}: {label} ==="
SECTION_MARK_RE = re.compile(r"(?m)^=== SECTION (\d+)/(\d+): (.*) ===$")


@dataclass
class Section:
    index: int    # 0-based position in the document
    start: int
    end: int
    label: str
    text: str
    value: str    # "high" | "normal" | "low"


def _cut(text: str, pos: int, target: int, attachments: Sequence[int], items: Sequence[int]) -> int:
    """Where the section starting at `pos` ends (about `target` chars on): the last attachment heading after
    30% of the target (up to 10% past it), else the last agenda-item heading after 60%, else a paragraph
    break / newline / space."""
    hi = pos + target
    for heads, share, over in ((attachments, 0.3, 0.1), (items, 0.6, 0.0)):
        inside = [h for h in heads if pos + target * share < h <= hi + target * over]
        if inside:
            return inside[-1]
    lo = pos + int(target * 0.6)
    for sep in ("\n\n", "\n", " "):
        k = text.rfind(sep, lo, hi)
        if k > lo:
            return k + len(sep)
    return hi


def split_text(text: str, target: int = SECTION_TARGET_CHARS) -> List[Tuple[int, int]]:
    """(start, end) spans of at most about `target` chars, cut at headings / paragraph breaks. A tail up to
    30% over the target stays with the section before it."""
    # attachment headings in the opening pages are the report's list of attachments, not the attachments
    attachments = [m.start() for m in ATTACHMENT_RE.finditer(text) if m.start() >= LIST_ZONE_CHARS]
    items = [m.start() for m in ITEM_RE.finditer(text)]
    spans: List[Tuple[int, int]] = []
    pos = 0
    while len(text) - pos > target * 1.3:
        end = _cut(text, pos, target, attachments, items)
        spans.append((pos, end))
        pos = end
    spans.append((pos, len(text)))
    return spans


def _label(text: str, start: int, end: int, index: int) -> str:
    """The attachment the section is in (last attachment heading before its first lines), else its first
    agenda-item heading, else 'Part N'."""
    att = None
    # headings in the opening pages are usually the report's list of attachments, not the attachments
    for m in ATTACHMENT_RE.finditer(text, min(LIST_ZONE_CHARS, start), min(len(text), start + 300)):
        att = m
    if att is not None and index > 0:
        label = " ".join(att.group(0).split())
        if len(label) < 16:  # a bare "ATTACHMENT 2": its title is usually the next line
            nxt = next((ln.strip() for ln in text[att.end():att.end() + 300].split("\n") if ln.strip()), "")
            label = f"{label}: {nxt}" if nxt else label
        return label[:80]
    if index == 0:
        return "Opening"
    m = ITEM_RE.search(text, start, end)
    return " ".join(m.group(0).split())[:80] if m else f"Part {index + 1}"


def _value(label: str, body: str) -> str:
    if HIGH_LABEL_RE.search(label) or HIGH_BODY_RE.search(body[:1500]):
        return "high"
    nonspace = [c for c in body if not c.isspace()]
    digits = sum(c.isdigit() for c in nonspace)
    if LOW_VALUE_RE.search(label) or (nonspace and digits / len(nonspace) >= NUMERIC_SHARE_LOW):
        return "low"
    return "normal"


def sections(text: str, target: int = SECTION_TARGET_CHARS) -> List[Section]:
    out = []
    for i, (s, e) in enumerate(split_text(text, target)):
        label = _label(text, s, e, i)
        body = text[s:e]
        out.append(Section(index=i, start=s, end=e, label=label, text=body,
                           value="high" if i == 0 else _value(label, body)))
    return out


def select(secs: Sequence[Section], limit: int = MAX_SECTIONS) -> Tuple[List[Section], List[Section]]:
    """(chosen, skipped), both in document order: the opening, then high, normal, low value sections."""
    order = {"high": 0, "normal": 1, "low": 2}
    ranked = sorted(secs, key=lambda s: (s.index != 0, order[s.value], s.index))
    keep = {s.index for s in ranked[:limit]}
    return [s for s in secs if s.index in keep], [s for s in secs if s.index not in keep]


def section_context(sec: Section, number: int, total: int, preamble: str, earlier_titles: Sequence[str]) -> Dict:
    return {"number": number, "total": total, "label": sec.label,
            "preamble": preamble if sec.index > 0 else "", "earlier_titles": list(earlier_titles)}


# ---------------------------------------------------------------------------
# Stored Stage 1 output for a sectioned document: one bundle with section marks
# ---------------------------------------------------------------------------
def join_marked(parts: Sequence[Tuple[str, str]]) -> str:
    """[(label, text)] -> one string with a mark line before each part (stored as evidence_bundle)."""
    total = len(parts)
    return "\n".join(f"{SECTION_MARK.format(n=i, total=total, label=label)}\n{body}"
                     for i, (label, body) in enumerate(parts, 1))


def split_marked(text: str) -> Optional[List[Tuple[str, str]]]:
    """Inverse of join_marked; None when the text has no section marks (an ordinary bundle)."""
    marks = list(SECTION_MARK_RE.finditer(text or ""))
    if not marks:
        return None
    out = []
    for k, m in enumerate(marks):
        end = marks[k + 1].start() if k + 1 < len(marks) else len(text)
        out.append((m.group(3), text[m.end():end].strip("\n")))
    return out


def candidates_in(candidates: Sequence[str], bundle: str) -> List[str]:
    """The stored 'Name (label)' candidates whose name occurs in this section's bundle."""
    low = bundle.lower()
    return [c for c in candidates if c.rsplit(" (", 1)[0].lower() in low]


# ---------------------------------------------------------------------------
# Merging per-section extractions
# ---------------------------------------------------------------------------
_WEAK_STANCES = {"NEUTRAL", "PARTICIPANT"}


def _norm(s: Optional[str]) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (s or "").lower()))


def _union(a: List, b: List, key=lambda x: x) -> List:
    seen = {key(x) for x in a}
    out = list(a)
    for x in b:
        if key(x) not in seen:
            seen.add(key(x))
            out.append(x)
    return out


def _merge_involvement(a: Dict, b: Dict) -> Dict:
    if a.get("stance") in _WEAK_STANCES and b.get("stance") not in _WEAK_STANCES:
        a["stance"] = b["stance"]
    if a.get("evidence") == "claimed" and b.get("evidence") in ("reported", "self"):
        a["evidence"], a["claimed_by"] = b["evidence"], None
    sa, sb = a.get("action_summary") or "", b.get("action_summary") or ""
    if sb and _norm(sb) not in _norm(sa):
        a["action_summary"] = f"{sa} {sb}".strip()
    a["direct_quotes"] = _union(a.get("direct_quotes") or [], b.get("direct_quotes") or [])
    a["sides"] = _union(a.get("sides") or [], b.get("sides") or [], _norm)[:4]
    return a


def _merge_event(a: Dict, b: Dict) -> Dict:
    a["event_date_iso"] = a.get("event_date_iso") or b.get("event_date_iso")
    a["topic_tags"] = _union(a.get("topic_tags") or [], b.get("topic_tags") or [], _norm)[:5]
    a["sides"] = _union(a.get("sides") or [], b.get("sides") or [], lambda s: _norm(s["label"]))[:6]
    a["measures"] = _union(a.get("measures") or [], b.get("measures") or [], lambda m: _norm(m["title"]))
    a["votes"] = _union(a.get("votes") or [], b.get("votes") or [],
                        lambda v: (_norm(v["measure"]["title"]), _norm(v["motion"])[:120]))
    by_name = {_norm(i["entity_name"]): i for i in a["involvements"]}
    for inv in b.get("involvements") or []:
        k = _norm(inv["entity_name"])
        if k in by_name:
            _merge_involvement(by_name[k], inv)
        else:
            by_name[k] = inv
            a["involvements"].append(inv)
    return a


def _same_event(a: Dict, b: Dict) -> bool:
    if _norm(a["canonical_title"]) == _norm(b["canonical_title"]):
        return True
    # the same measure on the same date (titles worded differently by different sections)
    ma = {_norm(m["title"]) for m in a.get("measures") or []}
    mb = {_norm(m["title"]) for m in b.get("measures") or []}
    return bool(ma & mb) and a.get("event_date_iso") == b.get("event_date_iso") and a.get("event_type") == b.get(
        "event_type")


def merge_results(results: Sequence[ArticleExtractionResult]) -> ArticleExtractionResult:
    """One extraction from per-section extractions: same events merged (involvements joined per entity,
    quotes added, the clearer stance kept), affiliations de-duplicated, each vote once."""
    affs: List[Dict] = []
    events: List[Dict] = []
    for r in results:
        d = r.model_dump()
        affs = _union(affs, d["affiliations"],
                      lambda x: (_norm(x["person_name"]), _norm(x.get("organization_name")), _norm(x["role_title"])))
        for ev in d["events"]:
            same = next((e for e in events if _same_event(e, ev)), None)
            if same is None:
                events.append(ev)
            else:
                _merge_event(same, ev)
    data = fit_lengths(ArticleExtractionResult, {"affiliations": affs, "events": events})
    return ArticleExtractionResult.model_validate(data)
