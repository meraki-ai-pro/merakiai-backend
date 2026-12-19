"""Data Center: whole-day date ranges and Excel output."""

import io
from datetime import date, datetime

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook

from app.api.v1.lecturer.data_center import MAX_ROWS, build_workbook, day_bounds, format_dataset, student_summary


def test_end_date_is_inclusive_whole_days_in_utc():
    lo, hi = day_bounds(date(2026, 9, 1), date(2026, 9, 30))
    assert lo == "2026-09-01T00:00:00+00:00"
    assert hi == "2026-10-01T00:00:00+00:00"  # filtered with <, so all of 30 Sept is in


def test_open_ranges_and_a_backwards_range():
    assert day_bounds(None, None) == (None, None)
    assert day_bounds(date(2026, 9, 1), None)[1] is None
    with pytest.raises(HTTPException):
        day_bounds(date(2026, 9, 30), date(2026, 9, 1))


def _open(dataset, header, rows):
    return load_workbook(io.BytesIO(build_workbook(dataset, "Calculus 100", "All time", header, rows)))


def test_workbook_has_a_summary_a_filterable_table_and_a_column_guide():
    wb = _open("mastery", *format_dataset("mastery", ["student_id", "name", "email", "topic", "mastery_percent"], [
        ["1", "Ama", "a@ug.edu.gh", "Limits", 80], ["1", "Ama", "a@ug.edu.gh", "Series", 30],
        ["2", "Kofi", "k@ug.edu.gh", "Limits", 50]]))
    assert wb.sheetnames == ["Summary", "Topic mastery", "Column guide"]
    assert wb["Summary"]["A1"].value == "Calculus 100 — Topic mastery"
    assert [c.value for c in wb["Summary"][8]] == ["Ama", "a@ug.edu.gh", 80, 30]
    assert [c.value for c in wb["Summary"][9]] == ["Kofi", "k@ug.edu.gh", 50, None]  # never a zero for "not practised"
    assert wb["Topic mastery"].tables["CourseData"].ref == "A1:F4"
    assert "Level" in [r[0].value for r in wb["Column guide"]]


def test_workbook_text_is_never_a_formula_and_bad_characters_do_not_break_it():
    ws = _open("feedback", ["Comment"], [["=HYPERLINK(\"x\")"], ["bell\x07"], ["-2x"]])["Feedback"]
    assert [(ws.cell(r, 1).value, ws.cell(r, 1).data_type) for r in (2, 3, 4)] == [
        ("=HYPERLINK(\"x\")", "s"), ("bell", "s"), ("-2x", "s")]


def test_empty_and_cut_downloads_say_so(monkeypatch):
    from app.api.v1.lecturer import data_center

    assert _open("feedback", ["Comment"], [])["Feedback"]["A2"].value == "Nothing in this period."
    monkeypatch.setattr(data_center, "MAX_ROWS", 2)
    assert "narrow the date range" in _open("feedback", ["Comment"], [["a"], ["b"]])["Summary"]["A4"].value


def test_students_who_share_a_name_stay_separate():
    header = ["Student name", "Email", "Event", "Student ID"]
    _, rows = student_summary("engagement", header, [
        ["Ama", "a@x", "Question answered", "1"], ["Ama", "b@x", "Question answered", "2"]])
    assert len(rows) == 2


def test_the_instructor_is_left_out(monkeypatch):
    from app.api.v1.lecturer import data_center as dc

    class Courses:
        def table(self, _): return self
        def select(self, _): return self
        def eq(self, *_): return self
        def execute(self): return type("R", (), {"data": [{"name": "Calc", "owner_id": "teacher"}]})()
    monkeypatch.setattr(dc, "assert_course_owner", lambda *_: None)
    monkeypatch.setattr(dc, "get_supabase", Courses)
    monkeypatch.setitem(dc.DATASETS, "mastery", lambda *_: (
        ["student_id", "name", "email", "topic", "mastery_percent"],
        [["teacher", "T", "t@x", "Limits", 90], ["s1", "Ama", "a@x", "Limits", 40]]))
    assert dc.download("c", "mastery", None, None, user={"id": "teacher"})["rows"] == 1


def test_formula_cells_are_neutralised_but_numbers_are_not():
    from app.api.v1.lecturer.data_center import safe_cell

    for bad in ("=HYPERLINK(\"x\")", "+1+1", "-2x", "@SUM(A1)", "\tx", "\rx"):
        assert safe_cell(bad) == "'" + bad
    assert safe_cell("x = 2") == "x = 2"
    assert safe_cell(-3) == -3 and safe_cell(None) == ""


def test_soft_deleted_students_are_left_out():
    from app.api.v1.lecturer.data_center import _live

    people = {"a": {"deleted_at": None}, "b": {"deleted_at": "2026-10-01T00:00:00Z"}}
    rows = [{"student_id": "a"}, {"student_id": "b"}, {"student_id": "unknown"}]
    assert _live(rows, "student_id", people) == [{"student_id": "a"}, {"student_id": "unknown"}]


def test_guide_identity_order_dates_units_and_long_text():
    header, rows = format_dataset("feedback", ["email", "name", "student_id", "comment", "at", "nps"],
        [["ama@example.com", "Ama", "s1", "Good", "2026-11-01T15:00:00+02:00", 8]])
    assert header[:2] == ["Student name", "Email"]
    assert header[-2:] == ["Comment", "Student ID"]  # internal references go last
    assert rows[0][header.index("Given at (UTC)")] == datetime(2026, 11, 1, 13, 0)
    assert rows[0][header.index("Recommendation score (0 to 10)")] == 8


def test_mastery_levels_match_dashboard():
    header, rows = format_dataset("mastery", ["student_id", "mastery_percent"], [["a", 70], ["b", 40], ["c", 39]])
    assert [r[header.index("Level")] for r in rows] == ["Secure", "Developing", "Struggling"]


def test_guided_scenarios_count_as_review():
    for dataset in ("sessions", "conversations", "feedback"):
        header, rows = format_dataset(dataset, ["mode"], [["learn"], ["review"], ["application"], ["practice"]])
        assert (header, rows) == (["Mode"], [["Learn"], ["Review"], ["Review"], ["Review"]])
