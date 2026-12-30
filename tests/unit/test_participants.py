"""Participants: accounts issued by a super admin, sign-in by ID, shown by ID only."""

import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1 import auth
from app.api.v1.admin import users as admin_users
from app.api.v1.lecturer import analytics, students
from app.models.models import LoginPayload, ParticipantLoginPayload
from self_test_fake import Store

SUPER = {"id": "sa", "role": "super_admin"}


# ── Signing in ────────────────────────────────────────────────────────────────

@pytest.fixture
def supabase(monkeypatch):
    seen = SimpleNamespace(signins=[], limits=[], error=None)

    def sign_in(credentials):
        seen.signins.append(credentials)
        if seen.error:
            raise seen.error if isinstance(seen.error, Exception) else RuntimeError(seen.error)
        return SimpleNamespace(
            user=SimpleNamespace(id="u1", email=credentials["email"], app_metadata={}, user_metadata={}),
            session=SimpleNamespace(access_token="at", refresh_token="rt", expires_in=3600))

    monkeypatch.setattr(auth, "get_supabase_anon", lambda: SimpleNamespace(auth=SimpleNamespace(sign_in_with_password=sign_in)))
    monkeypatch.setattr(auth, "enforce_rate_limit", lambda **k: seen.limits.append(k))
    monkeypatch.setattr("app.core.analytics.log_login", lambda _id: None)
    return seen


def sign_in(pid="P001", password="pw", **more):
    return auth.participant_login(ParticipantLoginPayload(participant_id=pid, password=password, **more), None)


class TestSignIn:
    def test_the_id_becomes_the_account_and_the_reply_matches_ordinary_sign_in(self, supabase):
        out = sign_in(" p001 ", captcha_token="tok")
        assert supabase.signins == [{"email": "p001@participants.invalid", "password": "pw", "options": {"captcha_token": "tok"}}]
        assert out.keys() == auth.login(LoginPayload(email="ama@ug.edu.gh", password="pw"), None).keys()

    @pytest.mark.parametrize("pid", ["", "P1", "001", "ama@ug.edu.gh", "p001@participants.invalid", "P001 x", "P٠٠١"])
    def test_something_that_is_not_an_id_reads_like_a_wrong_password(self, supabase, pid):
        with pytest.raises(HTTPException) as e:
            sign_in(pid)
        assert (e.value.status_code, e.value.detail) == (401, "Incorrect Participant ID or password.")
        assert not supabase.signins

    def test_a_wrong_password(self, supabase):
        supabase.error = "Invalid login credentials"
        with pytest.raises(HTTPException) as e:
            sign_in()
        assert (e.value.status_code, e.value.detail) == (401, "Incorrect Participant ID or password.")
        with pytest.raises(HTTPException) as e:
            auth.login(LoginPayload(email="ama@ug.edu.gh", password="pw"), None)
        assert (e.value.status_code, e.value.detail) == (401, "Invalid email or password.")

    @pytest.mark.parametrize("status,expected", [(429, 429), (0, 503), (502, 503), (400, 401)])
    def test_a_busy_or_broken_service_is_not_a_wrong_password(self, supabase, status, expected):
        supabase.error = RuntimeError("no")
        supabase.error.status = status
        with pytest.raises(HTTPException) as e:
            sign_in()
        assert e.value.status_code == expected and ("Incorrect" in e.value.detail) == (expected == 401)

    def test_a_failed_captcha_says_so(self, supabase):
        supabase.error = "captcha protection: request disallowed"
        with pytest.raises(HTTPException) as e:
            sign_in()
        assert e.value.status_code == 400

    def test_same_limits_as_ordinary_sign_in(self, supabase):
        sign_in("P001"); sign_in("p001")
        auth.login(LoginPayload(email="ama@ug.edu.gh", password="pw"), None)
        a, b, ordinary = supabase.limits
        assert a == b and {**a, "identifier": ""} == {**ordinary, "identifier": ""}

    def test_ordinary_sign_in_does_not_take_a_participant_address(self):
        with pytest.raises(ValidationError):
            LoginPayload(email="p001@participants.invalid", password="pw")


# ── Issuing IDs ───────────────────────────────────────────────────────────────

class Admin:
    """Supabase's account admin; like production, creating an account adds its profile row."""

    def __init__(self, store):
        self.store, self.passwords, self.removed, self.lock = store, {}, [], threading.Lock()

    def create_user(self, attrs):
        email = attrs["email"]
        if email in self.passwords:
            raise RuntimeError("A user with this email address has already been registered")
        with self.lock:
            self.passwords[email] = attrs["password"]
            self.store.tables["users"].append({"id": f"id-{email[:4]}", "email": email, "created_at": "2026-12-30"})
        assert attrs["email_confirm"] is True and "must_change_password" not in str(attrs)
        return SimpleNamespace(user=SimpleNamespace(id=f"id-{email[:4]}"))

    def delete_user(self, uid):
        self.removed.append(uid)
        self.store.tables["users"][:] = [u for u in self.store.tables["users"] if u["id"] != uid]


@pytest.fixture
def db(monkeypatch):
    store = Store(courses=[{"id": "c", "name": "Calc", "owner_id": "teacher"}], users=[], enrolments=[])
    store.auth = SimpleNamespace(admin=Admin(store))
    store.audit = []
    monkeypatch.setattr(admin_users, "get_supabase", lambda: store)
    monkeypatch.setattr(admin_users.audit, "record", lambda **k: store.audit.append(k))
    return store


def issue(count=2, prefix="P", course_id="c", user=SUPER):
    return admin_users.create_participants(
        admin_users.ParticipantsPayload(course_id=course_id, prefix=prefix, count=count), None, user, None)


class TestIssuing:
    def test_only_super_admins(self, db):
        with pytest.raises(HTTPException) as e:
            issue(user={"id": "ad", "role": "admin"})
        assert e.value.status_code == 403 and not db.tables["users"]

    @pytest.mark.parametrize("bad", [{"count": 0}, {"count": 51}, {"prefix": ""}, {"prefix": "P1"}, {"prefix": "TOOLONG"}, {"prefix": "%"}])
    def test_limits(self, db, bad):
        with pytest.raises(ValidationError):
            issue(**bad)

    def test_an_unknown_course(self, db):
        with pytest.raises(HTTPException) as e:
            issue(course_id="nope")
        assert e.value.status_code == 404 and not db.tables["users"]

    def test_each_is_an_enrolled_student_with_its_own_password(self, db):
        out = issue(3, prefix="p")
        assert [c["participant_id"] for c in out["created"]] == ["P001", "P002", "P003"] and out["failed"] == []
        assert {f"{c['participant_id'].lower()}@participants.invalid": c["password"] for c in out["created"]} == db.auth.admin.passwords
        assert len({c["password"] for c in out["created"]}) == 3 and all(len(c["password"]) == 10 for c in out["created"])
        assert {(e["course_id"], e["student_id"], e["status"]) for e in db.tables["enrolments"]} == {("c", f"id-p00{n}", "active") for n in (1, 2, 3)}
        assert all(u["role"] == "user" and u["first_name"].startswith("P00") for u in db.tables["users"])

    def test_numbering_carries_on_after_the_highest_for_that_prefix(self, db):
        db.tables["users"] += [{"id": str(i), "email": e, "created_at": "2026"} for i, e in enumerate(
            ["p009@participants.invalid", "p002@participants.invalid", "pilot050@participants.invalid", "p100@ug.edu.gh"])]
        assert [c["participant_id"] for c in issue()["created"]] == ["P010", "P011"]
        assert [c["participant_id"] for c in issue(1, prefix="PILOT")["created"]] == ["PILOT051"]

    def test_running_out_of_numbers(self, db):
        db.tables["users"].append({"id": "x", "email": "p9999@participants.invalid", "created_at": "2026"})
        with pytest.raises(HTTPException) as e:
            issue(1)
        assert e.value.status_code == 400

    def test_one_that_cannot_be_enrolled_is_removed_and_reported(self, db):
        def broken():
            raise RuntimeError("no")
        db.before[("enrolments", "insert")] = broken
        out = issue(1)
        assert out == {"created": [], "failed": ["P001"]}
        assert db.auth.admin.removed == ["id-p001"] and not db.tables["users"]

    def test_one_already_taken_is_reported_and_left_alone(self, db):
        db.auth.admin.passwords["p001@participants.invalid"] = "theirs"
        out = issue(2)
        assert [c["participant_id"] for c in out["created"]] == ["P002"] and out["failed"] == ["P001"]
        assert db.auth.admin.removed == [] and db.auth.admin.passwords["p001@participants.invalid"] == "theirs"

    def test_the_audit_entry_has_ids_and_no_passwords(self, db):
        out = issue(2)
        (entry,) = db.audit
        assert entry["new_values"]["participant_ids"] == ["P001", "P002"]
        assert not any(c["password"] in str(entry) for c in out["created"])


# ── What instructors see ──────────────────────────────────────────────────────

class TestInstructorScreens:
    @pytest.fixture(autouse=True)
    def course(self, monkeypatch):
        self.store = Store(
            users=[{"id": "s1", "email": "p001@participants.invalid", "first_name": "Ama", "last_name": "Mensah", "university_name": ""},
                   {"id": "s4", "email": "kofi@ug.edu.gh", "first_name": "Kofi", "last_name": "Boateng", "university_name": "UG"}],
            enrolments=[{"id": s, "course_id": "c", "student_id": s, "status": "active", "enrolled_at": "2026-11-01"} for s in ("s1", "s4")],
            sessions=[],
            mastery_states=[{"course_id": "c", "student_id": s, "topic": "Limits", "mastery_score": 0.5} for s in ("s1", "s4")])
        for module in (analytics, students):
            monkeypatch.setattr(module, "get_supabase", lambda: self.store)
            monkeypatch.setattr(module, "assert_course_owner", lambda *_: None)

    def test_class_list(self):
        shown = {s["student_id"]: s["profile"] for s in students.list_students("c", None, SUPER)["students"]}
        assert (shown["s1"]["first_name"], shown["s1"]["last_name"], shown["s1"]["email"]) == ("P001", None, None)
        assert shown["s4"] == self.store.tables["users"][1]

    def test_overview_names(self):
        people = analytics._people(self.store, ["s1", "s4"])
        assert people["s1"] == {"student_id": "s1", "name": "P001", "email": None}
        assert people["s4"] == {"student_id": "s4", "name": "Kofi Boateng", "email": "kofi@ug.edu.gh"}

    def test_mastery(self):
        shown = {s["student_id"]: (s["name"], s["email"]) for s in analytics.mastery_breakdown("c", SUPER)["students"]}
        assert shown == {"s1": ("P001", None), "s4": ("Kofi Boateng", "kofi@ug.edu.gh")}

    def test_student_profile(self):
        assert analytics._profile(self.store, "c", "s1", {})["email"] is None
        assert analytics._profile(self.store, "c", "s4", {})["email"] == "kofi@ug.edu.gh"
