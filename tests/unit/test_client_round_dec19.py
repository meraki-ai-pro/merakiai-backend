"""Client round 2026-12-19: assessment rename/delete, and a student
count that leaves the instructor out."""

from datetime import timedelta

import pytest
from fastapi import HTTPException

from app.api.v1 import assessments as exams
from app.api.v1.lecturer import analytics

PAPER = {"id": "e1", "course_id": "c", "kind": "test", "title": "Mid-sem", "is_published": True}


class FakeDB:
    """Filters ``rows[table]`` by eq(); remembers deletes."""

    def __init__(self, **rows):
        self.rows, self.deleted = rows, []

    def table(self, name):
        return _Query(self, name)


class _Query:
    def __init__(self, db, name):
        self.db, self.name, self.wheres, self.deleting = db, name, {}, False

    def select(self, *_a, **_k): return self
    def limit(self, *_): return self
    def eq(self, column, value): self.wheres[column] = value; return self
    def delete(self): self.deleting = True; return self

    def execute(self):
        if self.name not in self.db.rows:
            raise RuntimeError(f"relation {self.name} does not exist")
        if self.deleting:
            self.db.deleted.append((self.name, self.wheres))
        data = [r for r in self.db.rows[self.name] if all(r.get(k) == v for k, v in self.wheres.items())]
        return type("R", (), {"data": data})()


@pytest.fixture
def use(monkeypatch):
    def install(**rows):
        db = FakeDB(**rows)
        for module in (exams, analytics):
            monkeypatch.setattr(module, "get_supabase", lambda: db)
            monkeypatch.setattr(module, "assert_course_owner", lambda *_: None)
        monkeypatch.setattr(exams.audit, "record", lambda **_: None)
        return db
    return install


class TestDelete:
    def test_a_published_paper_nobody_has_opened_is_deleted(self, use):
        db = use(assessments=[PAPER], assessment_attempts=[], assessment_starts=[])
        exams.delete_assessment("e1", None, user={"id": "t"})
        assert db.deleted == [("assessments", {"id": "e1"})]

    def test_student_work_is_not_deleted_without_saying_so(self, use):
        db = use(assessments=[PAPER],
                 assessment_attempts=[{"assessment_id": "e1", "student_id": "a"}] * 3,
                 # Still sitting it: no attempt rows yet.
                 assessment_starts=[{"assessment_id": "e1", "student_id": s} for s in "ab"])
        with pytest.raises(HTTPException) as exc:
            exams.delete_assessment("e1", None, user={"id": "t"})
        assert exc.value.status_code == 409 and exc.value.detail.startswith("2 students have")
        assert db.deleted == []
        exams.delete_assessment("e1", None, delete_submissions=True, user={"id": "t"})
        assert db.deleted


class TestReuseTitle:
    @pytest.mark.parametrize("body, expected", [
        (exams.ReuseRequest(title=" Mid-sem 2027 "), "Mid-sem 2027"),
        (exams.ReuseRequest(title="  "), "Mid-sem (copy)"),
        (None, "Mid-sem (copy)"),
    ])
    def test_the_instructor_names_the_copy(self, use, monkeypatch, body, expected):
        use(assessments=[PAPER], assessment_questions=[])
        saved = {}
        monkeypatch.setattr(exams, "create_assessment",
                            lambda payload, *_: saved.update(title=payload.title) or {"assessment": {"id": "new"}})
        exams.reuse_assessment("e1", None, {"id": "t"}, body)
        assert saved["title"] == expected


class TestExtraTimeIsCourseWide:
    """2026-12-29: the client took extra time back out of single assessments."""

    def test_one_allowance_applies_to_every_timed_assessment(self, use, monkeypatch):
        monkeypatch.setattr(exams, "require_enrolment", lambda *_: None)
        db = use(assessments=[{**PAPER, "time_limit_minutes": 60}],
                 enrolments=[{"course_id": "c", "student_id": "a", "extra_time_minutes": 15}],
                 # A leftover sql/032 row must not override it.
                 assessment_extra_time=[{"assessment_id": "e1", "student_id": "a", "extra_time_minutes": 0}],
                 assessment_starts=[{"assessment_id": "e1", "student_id": "a",
                                     "started_at": (exams._now() - timedelta(minutes=70)).isoformat()}],
                 assessment_questions=[{"id": "q", "assessment_id": "e1"}], assessment_attempts=[])
        # 70 minutes into a 60-minute paper: only the +15 keeps it open.
        exams._prepare_submission("e1", {"id": "a"})
        db.rows["enrolments"][0]["extra_time_minutes"] = 0
        with pytest.raises(HTTPException) as exc:
            exams._prepare_submission("e1", {"id": "a"})
        assert exc.value.status_code == 403


class TestInstructorIsNotAStudent:
    ROWS = [{"course_id": "c", "topic": "Limits", "mastery_score": 0.9, "student_id": s} for s in ("teacher", "a")]
    ENROLMENTS = [{"course_id": "c", "student_id": "a", "status": "active"}]

    def test_the_overview_counts_only_enrolled_students(self, use):
        db = use(mastery_states=self.ROWS)
        assert analytics._mastery_summary(db, "c", {"a"})["students_tracked"] == 1

    def test_so_does_the_student_table(self, use):
        use(mastery_states=self.ROWS, enrolments=self.ENROLMENTS, users=[])
        # users.in_() is absent from the fake on purpose: names degrade to None.
        out = analytics.mastery_breakdown("c", user={"id": "teacher"})
        assert [s["student_id"] for s in out["students"]] == ["a"]
        assert out["topics"][0]["students"] == 1
