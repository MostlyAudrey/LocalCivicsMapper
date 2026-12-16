"""Long documents in sections (pipeline/sections.py) and the full-text reload splice. Made-up documents."""
from civic_tracker.crawler.reload_long import splice
from civic_tracker.pipeline import sections as S
from civic_tracker.pipeline.stage2_llm import ArticleExtractionResult, build_user_prompt


def _para(word: str, n: int) -> str:
    return "\n\n".join(f"{word} paragraph {i}: Councilmember Jane Roe asked staff about the project." for i in range(n))


def _report() -> str:
    body = "Riverton Planning Commission staff report. Subject: 100 Elm Street apartments.\n\n" + _para("Body", 400)
    comments = "\nATTACHMENT 2\nPublic Comment Letters\n" + _para("Letter", 400)
    plans = "\nEXHIBIT A: Project Plans\n" + "\n".join("Sheet A-%d 12'-6\" x 40'-0\" 1:48 2024-03-01" % i
                                                       for i in range(1500))
    return body + comments + plans


def test_split_at_headings_and_label_sections():
    text = _report()
    secs = S.sections(text)
    assert len(text) > S.SECTION_THRESHOLD_CHARS
    assert all(len(s.text) <= S.SECTION_TARGET_CHARS * 1.3 for s in secs)  # tail allowance
    assert "".join(s.text for s in secs) == text           # nothing lost or repeated
    assert secs[0].label == "Opening" and secs[0].value == "high"
    labels = {s.label for s in secs}
    assert "ATTACHMENT 2: Public Comment Letters" in labels
    assert any(s.label.startswith("EXHIBIT A: Project Plans") and s.value == "low" for s in secs)
    # sections begin at the attachment headings rather than mid-paragraph
    starts = [s.text.lstrip("\n")[:12] for s in secs]
    assert "ATTACHMENT 2" in starts and "EXHIBIT A: P" in starts


def test_wrapped_cross_reference_is_not_a_heading():
    assert not S.ATTACHMENT_RE.search("Exhibit F of the Development Agreement), the location")
    assert not S.ATTACHMENT_RE.search("Attachment #2 of the August 24 staff report, is hereby")
    for h in ("ATTACHMENT 1", "Attachment 3 - Public Comments", "Exhibit A: Project Plans", "EXHIBIT B",
              "Attachment #1: Findings"):
        assert S.ATTACHMENT_RE.search(h), h


def test_select_keeps_opening_then_high_value_within_budget():
    secs = [S.Section(i, 0, 0, f"s{i}", "", v) for i, v in
            enumerate(["high", "low", "normal", "high", "low", "normal"])]
    chosen, skipped = S.select(secs, limit=3)
    assert [s.index for s in chosen] == [0, 2, 3]            # opening, the other high, first normal
    assert [s.index for s in skipped] == [1, 4, 5]


def test_marked_bundle_round_trip_and_candidates():
    stored = S.join_marked([("Opening", "Jane Roe spoke."), ("ATTACHMENT 2: Letters", ""),
                            ("EXHIBIT A", "Sam Poe wrote.")])
    parts = S.split_marked(stored)
    assert parts == [("Opening", "Jane Roe spoke."), ("ATTACHMENT 2: Letters", ""), ("EXHIBIT A", "Sam Poe wrote.")]
    assert S.split_marked("an ordinary bundle") is None
    assert S.candidates_in(["Jane Roe (person)", "Sam Poe (person)"], parts[2][1]) == ["Sam Poe (person)"]


def _event(title, involvements, **kw):
    return {"canonical_title": title, "event_type": "MEETING", "event_date_iso": kw.get("date"),
            "summary": "s", "topic_tags": kw.get("tags", ["housing"]), "involvements": involvements,
            "sides": [], "measures": kw.get("measures", []), "votes": []}


def _inv(name, stance="NEUTRAL", quotes=(), summary="did something"):
    return {"entity_name": name, "entity_type": "PERSON", "role_in_event": "r", "stance": stance,
            "action_summary": summary, "direct_quotes": list(quotes), "evidence": "reported"}


def test_merge_results_joins_same_event_across_sections():
    t = "Riverton Planning Commission considers 100 Elm Street apartments"
    r1 = ArticleExtractionResult.model_validate({
        "affiliations": [{"person_name": "Jane Roe", "organization_name": "Riverton Planning Commission",
                          "role_title": "Commissioner"}],
        "events": [_event(t, [_inv("Jane Roe", quotes=["We need homes."])], date="2023-01-25")]})
    r2 = ArticleExtractionResult.model_validate({
        "affiliations": [{"person_name": "Jane Roe", "organization_name": "Riverton Planning Commission",
                          "role_title": "Commissioner"}],
        "events": [_event(t, [_inv("Jane Roe", "SUPPORT", ["Build it."], "voiced support"),
                              _inv("Sam Poe", "OPPOSE", summary="wrote a letter against it")], tags=["parking"]),
                   _event("Riverton adopts parking rules", [_inv("Sam Poe")])]})
    m = S.merge_results([r1, r2])
    assert len(m.affiliations) == 1
    assert [e.canonical_title for e in m.events] == [t, "Riverton adopts parking rules"]
    ev = m.events[0]
    assert ev.event_date_iso == "2023-01-25" and ev.topic_tags == ["housing", "parking"]
    roe = next(i for i in ev.involvements if i.entity_name == "Jane Roe")
    assert roe.stance == "SUPPORT" and roe.direct_quotes == ["We need homes.", "Build it."]
    assert "voiced support" in roe.action_summary
    assert {i.entity_name for i in ev.involvements} == {"Jane Roe", "Sam Poe"}


def test_merge_by_shared_measure_and_date():
    meas = [{"title": "Elm Street Apartments", "measure_type": "LAND_USE"}]
    r1 = ArticleExtractionResult.model_validate({"affiliations": [], "events": [
        _event("Commission reviews Elm Street project", [_inv("Jane Roe")], measures=meas, date="2023-01-25")]})
    r2 = ArticleExtractionResult.model_validate({"affiliations": [], "events": [
        _event("Elm Street Apartments hearing", [_inv("Sam Poe")], measures=meas, date="2023-01-25")]})
    assert len(S.merge_results([r1, r2]).events) == 1


def test_section_context_in_prompt():
    sec = S.Section(2, 0, 0, "ATTACHMENT 2: Public Comment Letters", "", "high")
    ctx = S.section_context(sec, 2, 5, "Riverton staff report. Subject: Elm Street.", ["Commission considers Elm"])
    p = build_user_prompt("t", None, [], "bundle", "official_record", "Riverton", "staff_report", ctx)
    assert "Document section: 2 of 5 (ATTACHMENT 2: Public Comment Letters)" in p
    assert "Subject: Elm Street." in p and "- Commission considers Elm" in p
    assert "Document section" not in build_user_prompt("t", None, [], "bundle")
    first = S.section_context(S.Section(0, 0, 0, "Opening", "", "high"), 1, 5, "preamble text", [])
    assert "preamble text" not in build_user_prompt("t", None, [], "b", section=first)


def test_splice_keeps_crawler_header():
    body = "Page one of the report. " * 50 + "Later pages. " * 5000
    old = ("Riverton City Council meeting, 2023-01-25. Agenda item 6: Elm.\n\nRecommendation: approve.\n\n"
           + body)[:40_000]
    new = splice(old, body)
    assert new.startswith("Riverton City Council meeting") and new.endswith(body) and len(new) > 40_000
    assert splice(old, "text that is not there") is None
