"""Taking a Self-Test: what is served, marked, and kept."""

import itertools

import pytest
from fastapi import HTTPException

from app.api.v1 import self_test as api
from app.core.self_test import LEVELS, NEEDED, SET_SIZE, SETS, next_level, pick_set
from self_test_fake import Store

ME = {"id": "me"}


def full_bank(module="m"):
    return [{"id": f"{module}-{level}-{n}", "module_id": module, "difficulty": level, "position": n,
             "prompt": f"{level} {n}?", "options": ["right", "x", "y", "z"], "correct_answer": "right",
             "explanation": "why"}
            for level in LEVELS for n in range(1, NEEDED[level] + 1)]


@pytest.mark.parametrize("level,correct,expected", [
    ("basic", 5, "intermediate"), ("basic", 4, "intermediate"), ("basic", 3, "basic"),
    ("basic", 0, "basic"), ("intermediate", 4, "advanced"), ("intermediate", 3, "intermediate"),
    ("intermediate", 2, "basic"), ("advanced", 5, "advanced"), ("advanced", 3, "advanced"),
    ("advanced", 2, "intermediate"),
])
def test_next_level(level, correct, expected):
    assert next_level(level, correct) == expected


def test_a_full_bank_serves_every_possible_path():
    bank = full_bank()
    for scores in itertools.product((0, 3, 5), repeat=SETS):
        level, used = "basic", set()
        for correct in scores:
            chosen = pick_set(bank, level, used)
            assert len(chosen) == SET_SIZE and all(q["difficulty"] == level for q in chosen)
            used |= {q["id"] for q in chosen}
            level = next_level(level, correct)
        assert len(used) == 25


@pytest.fixture
def world(monkeypatch):
    store = Store(
        course_modules=[
            {"id": "m", "course_id": "c", "title": "Limits", "position": 1, "self_test_open": True},
            {"id": "shut", "course_id": "c", "title": "Series", "position": 2, "self_test_open": False}],
        self_test_questions=full_bank() + full_bank("shut"), self_test_attempts=[], self_test_sets=[])
    store.study, store.enrolled = True, True

    def enrolment(*_a):
        if store.enrolled == "refused":
            raise HTTPException(status_code=403, detail="You are not enrolled on this course.")
        return {"status": "active"} if store.enrolled else None  # None = staff

    monkeypatch.setattr(api, "get_supabase", lambda: store)
    monkeypatch.setattr(api, "is_study_course", lambda _: store.study)
    monkeypatch.setattr(api, "require_enrolment", enrolment)
    return store


def start(module="m", user=ME):
    return api.start(module, user)


def answers(state, correct=5):
    return [api.Answer(question_id=q["id"], choice="right" if n < correct else "x", seconds=7)
            for n, q in enumerate(state["questions"])]


def submit(state, correct=5, user=ME, **changes):
    payload = api.Submission(answers=changes.get("answers", answers(state, correct)))
    return api.submit(state["attempt_id"], state["set_no"], payload, user)


def play(*scores):
    out = None
    for correct in scores:
        out = submit(start(), correct)
    return out


def refused(call, status):
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == status
    return exc.value.detail


class TestServing:
    def test_the_first_set_is_basic(self, world):
        state = start()
        assert (state["set_no"], state["sets"], state["completed"], state["title"]) == (1, 5, False, "Limits")
        assert {q["id"] for q in state["questions"]} == {f"m-basic-{n}" for n in range(1, 6)}

    def test_the_level_follows_the_score(self, world):
        play(4, 5, 3, 2, 0)
        assert [s["difficulty"] for s in world.tables["self_test_sets"]] == [
            "basic", "intermediate", "advanced", "advanced", "intermediate"]

    def test_no_question_twice(self, world):
        play(3, 3, 3, 3, 3)
        served = [q for s in world.tables["self_test_sets"] for q in s["question_ids"]]
        assert len(served) == len(set(served)) == 25

    def test_the_answer_never_reaches_the_browser(self, world):
        state = start()
        text = repr(state) + repr(submit(state, 2)) + repr(api.list_modules("c", ME))
        for secret in ("correct_answer", "explanation", "difficulty", "why", "basic'", "position"):
            assert secret not in text

    def test_leaving_and_returning_resumes(self, world):
        assert start() == start()
        assert len(world.tables["self_test_sets"]) == 1

    def test_people_see_a_different_order(self, world):
        def order(user): return [(q["id"], q["options"]) for q in start(user={"id": user})["questions"]]
        seen = [order(f"p{n}") for n in range(6)]
        assert any(o != seen[0] for o in seen) and all(sorted(q for q, _ in o) == sorted(q for q, _ in seen[0]) for o in seen)


class TestMarking:
    def test_right_and_wrong(self, world):
        state = start()
        out = submit(state, 2)
        assert [r["correct"] for r in out["results"]] == [True, True, False, False, False]
        assert (out["set_score"], out["completed"], out["score"]) == (2, False, None)
        saved = world.tables["self_test_sets"][0]
        assert saved["submitted_at"] and saved["score"] == 2 and saved["answers"][0] == {
            "question_id": state["questions"][0]["id"], "choice": "right", "correct": True, "seconds": 7}

    def test_submitting_twice_marks_once(self, world):
        state = start()
        first = submit(state, 1)
        assert submit(state, 5) == first
        assert world.tables["self_test_sets"][0]["score"] == 1

    def test_two_submits_at_once_mark_once(self, world):
        state, first = start(), []
        world.before["self_test_sets", "update"] = lambda: first.append(submit(state, 1))
        assert submit(state, 5) == first[0]

    @pytest.mark.parametrize("spoil", [
        lambda a: a[:4],
        lambda a: a[:4] + [a[0]],
        lambda a: a[:4] + [api.Answer(question_id="m-advanced-1", choice="right")],
        lambda a: a[:4] + [api.Answer(question_id=a[4].question_id, choice="not an option")],
        lambda a: [],
    ])
    def test_all_five_must_be_answered(self, world, spoil):
        state = start()
        refused(lambda: submit(state, answers=spoil(answers(state))), 400)
        assert "submitted_at" not in world.tables["self_test_sets"][0]

    @pytest.mark.parametrize("sent, kept", [(-5, 0), (10**9, 86400), (None, 0), (12.6, 13)])
    def test_seconds_are_kept_sensible(self, world, sent, kept):
        state = start()
        submit(state, answers=[api.Answer(question_id=q["id"], choice="x", seconds=sent) for q in state["questions"]])
        assert {a["seconds"] for a in world.tables["self_test_sets"][0]["answers"]} == {kept}

    def test_a_set_not_served_yet(self, world):
        state = start()
        refused(lambda: submit({**state, "set_no": 2}), 404)


class TestTheScore:
    def test_total_is_recorded(self, world):
        out = play(4, 5, 3, 2, 1)
        assert (out["completed"], out["score"]) == (True, 15)
        (attempt,) = world.tables["self_test_attempts"]
        assert attempt["score"] == 15
        assert attempt["completed_at"] == world.tables["self_test_sets"][-1]["submitted_at"]

    def test_only_one_attempt(self, world):
        play(5, 5, 5, 5, 5)
        again = start()
        assert (again["completed"], again["score"], again["questions"]) == (True, 25, [])
        assert len(world.tables["self_test_attempts"]) == 1 and len(world.tables["self_test_sets"]) == 5

    def test_two_first_starts_at_once(self, world):
        other = []
        world.before["self_test_attempts", "insert"] = lambda: other.append(start())
        assert start() == other[0]
        assert len(world.tables["self_test_attempts"]) == 1 and len(world.tables["self_test_sets"]) == 1

    def test_the_next_set_is_not_served_twice(self, world):
        submit(start(), 5)
        other = []
        world.before["self_test_sets", "insert"] = lambda: other.append(start())
        assert start() == other[0]
        assert len(world.tables["self_test_sets"]) == 2

    @pytest.mark.parametrize("comeback", [
        lambda state: start(),
        lambda state: api.list_modules("c", ME)["modules"][0],
        lambda state: submit(state),
    ])
    def test_an_interrupted_finish_is_completed(self, world, comeback):
        play(5, 5, 5, 5)
        last = start()
        submit(last, 3)
        attempt = world.tables["self_test_attempts"][0]
        attempt.update(completed_at=None, score=None)
        assert comeback(last)["score"] == 23
        assert attempt["score"] == 23 and attempt["completed_at"]


class TestWhoAndWhen:
    def test_the_list(self, world):
        def rows(): return [(m["title"], m["status"], m["sets_done"], m["score"]) for m in api.list_modules("c", ME)["modules"]]
        assert rows() == [("Limits", "not_started", 0, None), ("Series", "closed", 0, None)]
        submit(start(), 4)
        assert rows()[0] == ("Limits", "in_progress", 1, None)
        play(1, 1, 1, 1)
        assert rows()[0] == ("Limits", "done", 5, 8)

    def test_someone_elses_attempt_is_not_found(self, world):
        state = start()
        refused(lambda: submit(state, user={"id": "someone"}), 404)

    def test_closed_module(self, world):
        refused(lambda: start("shut"), 403)
        assert world.tables["self_test_attempts"] == []
        state = start()
        world.tables["course_modules"][0]["self_test_open"] = False
        submit(state)
        assert start()["set_no"] == 2

    def test_staff_cannot_take_it(self, world):
        world.enrolled = False
        refused(start, 403)
        assert world.tables["self_test_attempts"] == []

    def test_not_enrolled(self, world):
        world.enrolled = "refused"
        for call in (start, lambda: api.list_modules("c", ME)):
            refused(call, 403)

    def test_not_a_study_course(self, world):
        world.study = False
        refused(start, 404)
        refused(lambda: api.list_modules("c", ME), 404)
        refused(lambda: start("nowhere"), 404)

    def test_answers_are_kept_if_study_mode_goes_off_midway(self, world):
        state = start()
        world.study = False
        assert submit(state)["set_score"] == 5
        assert start()["set_no"] == 2  # and they can finish
