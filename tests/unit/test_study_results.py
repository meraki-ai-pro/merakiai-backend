"""Study results: the two Self-Test downloads, and no names or emails in any download."""

import base64
import io
from datetime import date

import pytest
from openpyxl import load_workbook

from app.api.v1 import assessments
from app.api.v1.lecturer import courses, students
from app.api.v1.lecturer import data_center as dc
from app.core.participants import display_profile, participant_address, participant_id
from self_test_fake import Store


class TestParticipantIds:
    def test_there_and_back(self):
        assert participant_address(" P001 ") == "p001@participants.invalid"
        assert participant_id("p001@participants.invalid") == "P001"

    @pytest.mark.parametrize("email", [
        None, "", "ama@ug.edu.gh", "x@participants.invalid.example.com",
        "p001@participants.invalid.example.com", "p001@evil.participants.invalid"])
    def test_anyone_else_has_none(self, email):
        assert participant_id(email) is None

    def test_a_participant_is_shown_by_id_alone(self):
        shown = display_profile({"id": "u", "email": "p001@participants.invalid", "first_name": "Ama", "last_name": "Mensah"})
        assert (shown["first_name"], shown["last_name"], shown["email"], shown["id"]) == ("P001", None, None, "u")

    def test_an_ordinary_student_is_unchanged(self):
        row = {"id": "u", "email": "ama@ug.edu.gh", "first_name": "Ama", "last_name": "Mensah"}
        assert display_profile(row) == row


LEVELS = ["basic", "intermediate", "advanced", "advanced", "intermediate"]


def sets(attempt, scores, day="2026-11-02"):
    """One marked set per score: that many right, the rest wrong."""
    return [{"attempt_id": attempt, "set_no": n, "difficulty": level, "question_ids": ["q1"], "served_at": f"{day}T10:0{n}:00+00:00",
             "submitted_at": f"{day}T10:1{n}:00+00:00", "score": right,
             "answers": [{"question_id": "q1", "choice": "=2" if i < right else "3", "correct": i < right, "seconds": 9} for i in range(5)]}
            for n, (level, right) in enumerate(zip(LEVELS, scores), start=1)]


@pytest.fixture
def store(monkeypatch):
    def attempt(i, student, started, **more):
        return {"id": i, "course_id": "c", "module_id": "m", "student_id": student, "started_at": started, "completed_at": None, "score": None, **more}

    store = Store(
        courses=[{"id": "c", "name": "Calc", "owner_id": "teacher", "study_mode": False}],
        course_modules=[{"id": "m", "course_id": "c", "title": "Limits"}],
        users=[{"id": "s1", "email": "p001@participants.invalid", "first_name": "Ama", "last_name": "Mensah"},
               {"id": "s2", "email": "p002@participants.invalid"},
               {"id": "s3", "email": "p003@participants.invalid", "deleted_at": "2026-11-03T00:00:00+00:00"},
               {"id": "s4", "email": "kofi@ug.edu.gh", "first_name": "Kofi", "last_name": "Boateng"}],
        enrolments=[{"course_id": "c", "student_id": s, "status": "active", "enrolled_at": "2026-11-01T00:00:00+00:00"} for s in ("s1", "s2", "s3", "s4")],
        self_test_questions=[{"id": "q1", "module_id": "m", "difficulty": "basic", "position": 7, "prompt": "What is 1 + 1?", "correct_answer": "=2"}],
        self_test_attempts=[
            attempt("a1", "s1", "2026-11-02T10:00:00+00:00", completed_at="2026-11-02T10:15:00+00:00", score=17),
            attempt("a2", "s2", "2026-11-05T10:00:00+00:00"),
            attempt("a3", "s3", "2026-11-02T10:00:00+00:00"),
            attempt("a4", "s4", "2026-11-02T10:00:00+00:00"),
            attempt("other", "s1", "2026-11-02T10:00:00+00:00", course_id="d")],
        self_test_sets=[*sets("a1", [5, 4, 3, 2, 3]), *sets("a2", [4], "2026-11-05"),
                        {"attempt_id": "a2", "set_no": 2, "difficulty": "intermediate", "question_ids": ["q1"]},
                        *sets("a3", [5]), *sets("a4", [1]), *sets("other", [5])])
    for module in (dc, students, assessments, courses):
        monkeypatch.setattr(module, "get_supabase", lambda: store)
    for module in (dc, students, courses):
        monkeypatch.setattr(module, "assert_course_owner", lambda *_: None)
    return store


def sheet(dataset, start=None, end=None):
    """The download as the instructor opens it: every cell, and the data as dicts."""
    wb = load_workbook(io.BytesIO(base64.b64decode(dc.download("c", dataset, start, end, user={"id": "teacher"})["xlsx"])))
    head, *body = wb.worksheets[1].iter_rows(values_only=True)
    text = " ".join(str(v) for ws in wb for row in ws.iter_rows(values_only=True) for v in row)
    return [dict(zip(head, row)) for row in body], text, wb


class TestSelfTestResults:
    def test_a_finished_attempt(self, store):
        row = sheet("self_tests")[0][0]
        assert (row["Participant ID"], row["Module"], row["Self-Test status"], row["Total score"], row["Out of"]) == (
            "P001", "Limits", "Finished", 17, 25)
        assert [row[f"Set {n} level"] for n in range(1, 6)] == ["Basic", "Intermediate", "Advanced", "Advanced", "Intermediate"]
        assert [row[f"Set {n} score"] for n in range(1, 6)] == [5, 4, 3, 2, 3]
        assert [(row[f"{v} correct"], row[f"{v} attempted"]) for v in ("Basic", "Intermediate", "Advanced")] == [(5, 5), (7, 10), (5, 10)]

    def test_an_unfinished_attempt_has_no_score(self, store):
        row = next(r for r in sheet("self_tests")[0] if r["Participant ID"] == "P002")
        assert (row["Self-Test status"], row["Total score"], row["Finished at (UTC)"], row["Set 1 score"]) == ("In progress", None, None, 4)
        # Set 2 was served but never submitted: not an attempt at anything.
        assert (row["Set 2 level"], row["Intermediate attempted"]) == (None, 0)

    def test_a_total_that_was_never_saved_is_still_right(self, store):
        store.tables["self_test_attempts"][0].update(score=None, completed_at=None)
        row = sheet("self_tests")[0][0]
        assert (row["Self-Test status"], row["Total score"]) == ("Finished", 17) and row["Finished at (UTC)"]

    def test_answers(self, store):
        rows, _, wb = sheet("self_test_answers")
        mine = [r for r in rows if r["Participant ID"] == "P001"]
        assert len(mine) == 25 and len(rows) == 35
        first = mine[0]
        assert (first["Module"], first["Set"], first["Question in set"], first["Level"], first["Bank question"]) == ("Limits", 1, 1, "Basic", "Basic 7")
        assert (first["Question text"], first["Answer given"], first["Correct answer"], first["Correct"], first["Seconds to answer"]) == (
            "What is 1 + 1?", "=2", "=2", "Yes", 9)
        assert all(c.data_type != "f" for row in wb.worksheets[1].iter_rows() for c in row)

    @pytest.mark.parametrize("dataset", ["self_tests", "self_test_answers"])
    def test_dates_and_deleted_students(self, store, dataset):
        def who(*days): return {r["Participant ID"] for r in sheet(dataset, *days)[0]}
        assert who() == {"P001", "P002", "Not a participant"}
        assert who(date(2026, 11, 3), date(2026, 11, 5)) == {"P002"}

    @pytest.mark.parametrize("dataset", ["self_tests", "self_test_answers"])
    def test_nobody_is_named(self, store, dataset):
        rows, text, _ = sheet(dataset)
        assert "Email" not in rows[0] and "Student name" not in rows[0]
        for private in ("Ama", "Mensah", "Kofi", "Boateng", "@"):
            assert private not in text

    def test_the_guide_explains_the_score(self, store):
        text = sheet("self_tests")[1]
        assert "Participants who did well met harder questions" in text
        assert "Struggling" not in text + sheet("self_test_answers")[1]

    def test_empty(self, store):
        store.tables["self_test_attempts"].clear()
        assert "Nothing in this period." in sheet("self_tests")[1] and "Nothing in this period." in sheet("self_test_answers")[1]


class TestOtherDownloads:
    def test_data_center(self, store):
        rows, text, _ = sheet("students")
        assert {r["Student name"]: r["Email"] for r in rows} == {"P001": None, "P002": None, "Kofi Boateng": "kofi@ug.edu.gh"}
        assert "participants.invalid" not in text and "Mensah" not in text

    def test_class_list(self, store):
        csv = students.export_students("c", user={"id": "teacher"})["csv"]
        assert "P001" in csv and "kofi@ug.edu.gh" in csv
        assert "participants.invalid" not in csv and "Mensah" not in csv

    def test_assessment_marks(self, store):
        assert assessments._names(["s1", "s4"]) == {
            "s1": {"name": "P001", "email": None}, "s4": {"name": "Kofi Boateng", "email": "kofi@ug.edu.gh"}}


class TestResultsOutliveStudyMode:
    """The instructor turns study mode off afterwards and still needs the data."""

    def test_the_course_says_it_has_results(self, store):
        assert courses.get_course("c", user={"id": "teacher"})["course"]["has_self_tests"] is True
        store.tables["self_test_attempts"].clear()
        assert courses.get_course("c", user={"id": "teacher"})["course"]["has_self_tests"] is False

    def test_a_database_without_study_mode_is_not_asked(self, store):
        del store.tables["courses"][0]["study_mode"], store.tables["self_test_attempts"]
        assert "has_self_tests" not in courses.get_course("c", user={"id": "teacher"})["course"]
        assert "self_test_attempts" not in store.tables
