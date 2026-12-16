"""The orchestrator's sectioned path for long documents, with fakes (no database, no models)."""
import asyncio
from contextlib import asynccontextmanager

from civic_tracker.pipeline import orchestrator as O
from civic_tracker.pipeline import sections as S
from civic_tracker.pipeline.stage1_nlp import Stage1Result
from civic_tracker.pipeline.stage2_llm import ArticleExtractionResult


class _Conn:
    @asynccontextmanager
    async def transaction(self):
        yield


class _Pool:
    @asynccontextmanager
    async def connection(self):
        yield _Conn()


class _Stage1:
    def __init__(self):
        self.calls = 0

    async def aprocess(self, text):
        self.calls += 1
        names = ["Jane Roe"] if "Roe" in text else []
        return Stage1Result(resolved_text=text, evidence_bundle=text[:200] if names else "",
                            candidate_entities=[f"{n} (person)" for n in names],
                            entities=[{"text": n} for n in names])


class _Encoder:
    async def embed(self, texts, task=None):
        return [[0.0] * 4 for _ in texts]


class _Extractor:
    def __init__(self):
        self.sections = []

    async def extract(self, title, published_at, cands, bundle, on_call=None, genre=None, jurisdiction=None,
                      record_kind=None, section=None):
        self.sections.append(section)
        return ArticleExtractionResult.model_validate({"affiliations": [], "events": [{
            "canonical_title": "Riverton Planning Commission considers Elm Street apartments",
            "event_type": "MEETING", "summary": "s", "topic_tags": ["housing"],
            "involvements": [{"entity_name": "Jane Roe", "entity_type": "PERSON", "role_in_event": "r",
                              "stance": "NEUTRAL", "action_summary": f"part {section['number']}",
                              "direct_quotes": []}]}]})


def _doc() -> str:
    para = "Commissioner Jane Roe asked about the Elm Street apartments and parking.\n\n"
    plans = "\nEXHIBIT A: Project Plans\n" + "Sheet 12 40 1:48 2024 03 01\n" * 2500  # no names: no LLM call
    return "Riverton Planning Commission staff report.\n\n" + para * 900 + plans


def test_long_document_runs_per_section_and_merges(monkeypatch):
    saved = {}

    async def save_stage1(conn, aid, **kw):
        saved.update(kw)

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(O.repo, "save_stage1", save_stage1)
    monkeypatch.setattr(O.repo, "set_article_embedding", noop)
    monkeypatch.setattr(O.telemetry, "record_stage_timings", noop)
    s1, ex = _Stage1(), _Extractor()
    orch = O.Orchestrator(_Pool(), stage1=s1, extractor=ex, encoder=_Encoder())
    text = _doc()
    art = {"id": 7, "title": "Elm Street", "published_at": None, "full_text": text, "prev_status": "PENDING",
           "genre": "official_record"}
    stats, steps, timings = O.RunStats(), [], {}
    result, quote_text = asyncio.run(orch._extract_sections(art, stats, steps.append, timings, "Riverton",
                                                             "staff_report"))
    secs = S.select(S.sections(text))[0]
    assert s1.calls == len(secs) > 2
    named = [s for s in secs if "Roe" in s.text]
    assert len(ex.sections) == len(named)                         # the plans section has no names: no LLM call
    assert ex.sections[0]["preamble"] == "" and ex.sections[1]["preamble"].startswith("Riverton Planning")
    assert ex.sections[1]["earlier_titles"] == ["Riverton Planning Commission considers Elm Street apartments"]
    assert len(result.events) == 1                                # one event across sections
    assert "part 1" in result.events[0].involvements[0].action_summary
    assert "part 2" in result.events[0].involvements[0].action_summary
    assert S.split_marked(saved["evidence_bundle"]) is not None   # stored with section marks
    assert saved["status"] == "IN_PROGRESS" and saved["candidate_entities"] == ["Jane Roe (person)"]
    assert quote_text == "\n".join(s.text for s in secs)
    assert "STAGE2_LLM 1/%d" % len(named) in steps

    # a retry after Stage 1 (STAGE1_DONE) reuses the stored per-section bundles
    s1.calls = 0
    art.update(prev_status="STAGE1_DONE", evidence_bundle=saved["evidence_bundle"],
               candidate_entities=saved["candidate_entities"])
    asyncio.run(orch._extract_sections(art, O.RunStats(), steps.append, {}, "Riverton", "staff_report"))
    assert s1.calls == 0
