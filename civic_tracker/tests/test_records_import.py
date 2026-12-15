"""Folder import of official records (crawler/records_import.py): file kinds, dates, skip rules."""
import zipfile
from datetime import date

from civic_tracker.crawler import records_import as ri


def test_file_kind_and_date_from_name():
    assert ri.file_kind("Planning-Commission-Minutes-2022-06-22.pdf") == "minutes"
    assert ri.file_kind("Planning-Commission-Special-Meeting-Minutes-2022-11-29.pdf") == "minutes"
    assert ri.file_kind("05A-PC-Minutes-Apr13-and-May11-2022.pdf") == "draft_minutes"
    assert ri.file_kind("06A-100-Example-Way-Use-Permit.pdf") == "staff_report"
    assert ri.file_kind("PC-Agenda-06-08-22.doc") == "agenda"
    assert ri.file_kind("PC-Mtg-Cancellation-Notice-02-22-23.doc") == "cancellation"
    assert ri.date_from_name("Planning-Commission-Minutes-2022-06-22.pdf") == date(2022, 6, 22)
    assert ri.date_from_name("PC-Agenda-06-08-22.doc") == date(2022, 6, 8)
    assert ri.date_from_name("06A-100-Example-Way-Use-Permit.pdf") is None
    assert ri.humanize("06A-100-Example-Way-Use-Permit-reduced.pdf") == "100 Example Way Use Permit"


def _docx(path, paragraphs):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>')


def test_plan_folder_skip_rules(tmp_path, monkeypatch):
    def fake_pages(data: bytes):
        when = "October 27, 2021" if b"oct" in data else "June 8, 2022"
        return [f"Minutes of the meeting held {when}. Commissioner Jane Example moved approval. " * 5]

    monkeypatch.setattr(ri, "pdf_pages", fake_pages)
    for name, data in (("Planning-Commission-Minutes-2022-06-08.pdf", b"%PDF"),
                       ("05A-PC-Minutes-06-08-22.pdf", b"%PDF"),       # draft; its final is here -> skip
                       ("05A-PC-Minutes-Oct27-2021.pdf", b"%PDF oct"),  # draft, no final -> import, date from text
                       ("06A-100-Example-Way.pdf", b"%PDF"),
                       ("06A-100-Example-Way-reduced.pdf", b"%PDF"),   # smaller copy -> skip
                       ("PC-Mtg-Cancellation-Notice-02-22-23.doc", b""),  # cancellation -> skip
                       ("notes.txt", b"")):                            # unsupported -> skip
        (tmp_path / name).write_bytes(data)
    _docx(tmp_path / "PC-Agenda-06-08-22.docx", ["CITY OF EXAMPLE", "PLANNING COMMISSION AGENDA"])

    plan = {rf.path.name: rf for rf in ri.plan_folder(tmp_path)}
    assert plan["Planning-Commission-Minutes-2022-06-08.pdf"].skip is None
    assert "final minutes" in plan["05A-PC-Minutes-06-08-22.pdf"].skip
    assert plan["05A-PC-Minutes-Oct27-2021.pdf"].skip is None
    assert plan["05A-PC-Minutes-Oct27-2021.pdf"].meeting_date == date(2021, 10, 27)
    assert plan["06A-100-Example-Way.pdf"].skip is None and plan["06A-100-Example-Way.pdf"].item == "06A"
    assert "smaller copy" in plan["06A-100-Example-Way-reduced.pdf"].skip
    assert "cancellation" in plan["PC-Mtg-Cancellation-Notice-02-22-23.doc"].skip
    assert "unsupported" in plan["notes.txt"].skip
    assert "agenda" in plan["PC-Agenda-06-08-22.docx"].skip

    with_agendas = {rf.path.name: rf for rf in ri.plan_folder(tmp_path, include_agendas=True)}
    agenda = with_agendas["PC-Agenda-06-08-22.docx"]
    assert agenda.skip is None and "PLANNING COMMISSION AGENDA" in agenda.pages[0]

    rf = plan["06A-100-Example-Way.pdf"]
    assert ri.record_title("Example", "Planning Commission", rf) == \
        "Example Planning Commission, 2022-06-08: Item 06A: 100 Example Way"
