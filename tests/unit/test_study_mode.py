"""Study mode (sql/034): Self-Test replaces Review on that course, and nowhere else."""

import pytest
from fastapi import HTTPException

from app.api.v1.admin import courses as admin_courses
from app.api.v1.lecturer import courses, modules
from app.api.v1.sessions import router as sessions
from app.core import course_modules
from app.core import enrolment as en

ATTEMPTS_FK = Exception(
    'update or delete on table "course_modules" violates foreign key constraint '
    '"self_test_attempts_module_id_fkey" on table "self_test_attempts"')


class DB:
    """One course row for every table. ``fail`` = {operation or column: error}."""

    def __init__(self, course=None, fail=None):
        self.course, self.fail = {"id": "c", **(course or {})}, fail or {}
        self.updates, self.op = [], ""

    def table(self, _name): self.op = ""; return self
    def select(self, columns="*", **_k): self.op = columns; return self
    def update(self, row): self.updates.append(row); self.op = "update " + " ".join(row); return self
    def delete(self): self.op = "delete"; return self
    def __getattr__(self, _): return lambda *a, **k: self

    def execute(self):
        for part, error in self.fail.items():
            if part in self.op:
                raise error
        return type("R", (), {"data": [self.course], "count": 0})()


@pytest.fixture
def use(monkeypatch):
    def install(course=None, fail=None):
        db = DB(course, fail)
        for module in (en, courses, modules, admin_courses, course_modules):
            monkeypatch.setattr(module, "get_supabase", lambda: db)
        for module in (courses, modules):
            monkeypatch.setattr(module, "assert_course_owner", lambda *_: None)
            monkeypatch.setattr(module.audit, "record", lambda **_: None)
        return db
    return install


def refused(call, status):
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == status
    return exc.value.detail


class TestReviewOnAStudyCourse:
    @pytest.mark.parametrize("mode", ["review", "application", " Review "])
    def test_review_cannot_start(self, use, mode):
        use({"study_mode": True, "practice_mode_enabled": True})
        assert "Self-Test" in refused(lambda: en.require_mode_enabled("c", mode), 403)

    def test_learn_still_works(self, use):
        use({"study_mode": True})
        en.require_mode_enabled("c", "learn")

    @pytest.mark.parametrize("mode", ["review", "application"])
    def test_other_courses_are_unchanged(self, use, mode):
        use({"study_mode": False, "practice_mode_enabled": True})
        en.require_mode_enabled("c", mode)

    @pytest.mark.parametrize("mode", ["review", "application"])
    def test_without_the_migration_nothing_changes(self, use, mode):
        use({"practice_mode_enabled": True},
            fail={"study_mode": Exception("column courses.study_mode does not exist")})
        assert en.is_study_course("c") is False
        en.require_mode_enabled("c", mode)

    def test_a_database_fault_is_not_read_as_no(self, use):
        use(fail={"study_mode": RuntimeError("connection lost")})
        refused(lambda: en.require_mode_enabled("c", "review"), 503)

    def test_a_review_already_open_stops_too(self, use, monkeypatch):
        import asyncio

        from app.ai.rag.modes_sessions import router as modes

        use({"study_mode": True})
        monkeypatch.setattr(modes, "get_user_client", lambda _: None)
        monkeypatch.setattr(modes, "_ensure_mode_session_ownership",
                            lambda *_: {"session_id": "s", "mode": "review"})
        monkeypatch.setattr(modes, "_ensure_chat_session_ownership", lambda *_: "c")
        monkeypatch.setattr(modes, "require_enrolment", lambda *_: None)
        refused(lambda: asyncio.run(modes.mode_session_turn(
            "m", modes.ModeSessionTurnRequest(message="B"), {"id": "u", "token": "t"})), 403)

    def test_the_socket_makes_the_same_check(self):
        import inspect

        from app.api.v1.ws import router as ws

        turn = inspect.getsource(ws).split('elif msg_type == "mode_session_turn"')[1]
        queued = turn.index("process_mode_session_turn_task.apply_async")
        # Only this socket's own session, whose course the checks were made for.
        assert turn.index('ms["session_id"]) != str(session_id)') < turn.index("refuse_review_on_study_course") < queued

    def test_the_browser_is_told(self, use, monkeypatch):
        use({"study_mode": True})
        monkeypatch.setattr(sessions, "require_enrolment", lambda *_: None)
        monkeypatch.setattr(sessions.course_modules, "modules_for_student", lambda _: [])
        assert sessions.list_course_modules("c", {"id": "s"}) == {"modules": [], "study_mode": True}


class TestTheSwitch:
    def update(self, **fields):
        return courses.update_course("c", courses.CourseUpdate(**fields), None, {"id": "t"})

    def test_on_and_off(self, use):
        db = use({"is_structured": True, "study_mode": False})
        self.update(study_mode=True)
        self.update(study_mode=False)
        assert db.updates == [{"study_mode": True}, {"study_mode": False}]

    def test_it_needs_modules(self, use):
        db = use({"is_structured": False})
        assert "modules" in refused(lambda: self.update(study_mode=True), 400)
        assert db.updates == []

    def test_both_can_be_turned_on_together(self, use):
        use({"is_structured": False})
        self.update(study_mode=True, is_structured=True)

    def test_modules_cannot_be_switched_off_under_it(self, use):
        db = use({"is_structured": True, "study_mode": True})
        assert "Study mode" in refused(lambda: self.update(is_structured=False), 400)
        assert db.updates == []

    def test_a_missing_migration_is_named(self, use):
        use({"is_structured": True},
            fail={"update study_mode": Exception("Could not find the 'study_mode' column")})
        assert "034" in refused(lambda: self.update(study_mode=True), 503)


class TestStudyDataIsKept:
    def test_a_module_with_attempts_cannot_be_deleted(self, use, monkeypatch):
        use(fail={"delete": ATTEMPTS_FK})
        monkeypatch.setattr(modules, "_one", lambda *_: {"title": "Limits"})
        detail = refused(lambda: modules.delete_course_module("c", "m", None, {"id": "t"}), 409)
        assert detail == "Participants have taken this module's Self-Test, so it cannot be deleted."

    def test_nor_can_its_course(self, use):
        use(fail={"delete": ATTEMPTS_FK})
        refused(lambda: admin_courses.delete_course("c", {"role": "super_admin"}), 409)

    def test_other_errors_are_not_disguised(self, use, monkeypatch):
        use(fail={"delete": RuntimeError("connection lost")})
        monkeypatch.setattr(modules, "_one", lambda *_: {"title": "Limits"})
        with pytest.raises(RuntimeError):
            modules.delete_course_module("c", "m", None, {"id": "t"})
