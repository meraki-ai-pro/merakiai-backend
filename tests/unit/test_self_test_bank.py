"""The Self-Test question bank: what gets in, where it comes from, when it locks."""

import asyncio
import json

import pytest
from fastapi import HTTPException

from app.ai.rag import claude, retriever, visibility
from app.api.v1.lecturer import self_test as api
from app.core import self_test as core
from self_test_fake import Store

OWNER = {"id": "t", "role": "lecturer"}


def raw(question="What is a limit?", answer="A value approached", **changes):
    return {"question": question, "explanation": "By definition.", "correct_answer": answer,
            "options": {"A": answer, "B": "A slope", "C": "An area", "D": "A sum"}, **changes}


def bank(basic=0, intermediate=0, advanced=0):
    counts = {"basic": basic, "intermediate": intermediate, "advanced": advanced}
    return [{"id": f"{level}{n}", "module_id": "m", "difficulty": level, "position": n,
             "prompt": f"{level} {n}?", "options": list("abcd"), "correct_answer": "a", "explanation": ""}
            for level, total in counts.items() for n in range(1, total + 1)]


@pytest.fixture
def use(monkeypatch):
    def install(questions=(), open=False, attempts=(), reply=None, passages=("Limits notes",)):
        store = Store(
            course_modules=[{"id": "m", "course_id": "c", "title": "Limits", "self_test_open": open}],
            self_test_questions=list(questions), self_test_attempts=list(attempts))
        store.prompts = []

        async def generate(prompt, mode, system_parts=None, images=None):
            store.prompts.append(prompt)
            return reply if isinstance(reply, str) else json.dumps({"questions": reply or []})

        async def found(*_a): return list(passages)

        monkeypatch.setattr(api, "get_supabase", lambda: store)
        monkeypatch.setattr(api, "assert_course_owner", lambda *_: None)
        monkeypatch.setattr(api.audit, "record", lambda **_: None)
        monkeypatch.setattr(core, "module_passages", found)
        monkeypatch.setattr(claude, "generate_response", generate)
        return store
    return install


def refused(call, status):
    with pytest.raises(HTTPException) as exc:
        result = call()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    assert exc.value.status_code == status
    return exc.value.detail


def generate():
    return asyncio.run(api.generate("c", "m", None, OWNER))


class TestWhatGetsIn:
    def test_next_gap(self):
        assert core.next_gap({"basic": 25, "intermediate": 18, "advanced": 0}) == ("intermediate", 2)
        assert core.next_gap({}) == ("basic", 5)
        assert core.next_gap(core.NEEDED) is None

    def test_a_good_question_keeps_its_answer(self):
        (q,) = core.usable_questions([raw()], [])
        assert q["prompt"] == "What is a limit?" and q["correct_answer"] == "A value approached"
        assert sorted(q["options"]) == ["A slope", "A sum", "A value approached", "An area"]

    @pytest.mark.parametrize("bad", [
        raw(options={"A": "A value approached", "B": "A slope", "C": "An area"}),
        raw(options={"A": "A value approached", "B": "A slope", "C": "A slope", "D": "A sum"}),
        raw(correct_answer="Something else"),
        raw(question="  "),
        raw(options={"A": "A value approached", "B": "A slope", "C": "An area", "D": "All of the above"}),
        raw(question="According to the reference material, what is a limit?"),
        "not a question", None,
    ])
    def test_bad_questions_are_dropped(self, bad):
        assert core.usable_questions([bad], []) == []

    def test_repeats_are_dropped(self):
        assert core.usable_questions([raw()], ["what is  a LIMIT?"]) == []
        assert len(core.usable_questions([raw(), raw("What is a  limit?")], [])) == 1

    def test_near_copies_are_dropped(self):
        # Seen in the trial run: the second hands over the first one's answer.
        mill = ("A factory has two machines. Machine X makes 60% of items with a 4% defect rate and "
                "Machine Y makes 40% with a 7% defect rate. ")
        asks, gives = mill + "What is the total probability of a defect?", (
            mill + "The total probability of a defect is 0.052. What is the probability a defect came from Machine Y?")
        assert [q["prompt"] for q in core.usable_questions([raw(asks), raw(gives)], [])] == [asks]
        assert core.usable_questions([raw(gives)], [asks]) == []

    def test_different_questions_on_one_topic_are_kept(self):
        prompts = ["What is the derivative of $x^5$?", "What does the derivative tell us about a curve?",
                   "Which rule gives the derivative of a power of $x$?", "Where is the slope of $y = x^2$ equal to 6?"]
        assert len(core.usable_questions([raw(p) for p in prompts], [])) == 4

    @pytest.mark.parametrize("one,other", [
        ("What is the sample mean?", "What is the sample variance?"),
        ("What is a Type I error?", "What is a Type II error?"),
        ("What is the derivative of $x^3$?", "What is the derivative of $x^5$?"),
        ("What is variance?", "A random variable $X$ has variance 4. What is the variance of $2X + 3$?"),
        ("Simplify $a + b - c$.", "Simplify $a - b + c$."),
    ])
    def test_short_questions_need_only_differ(self, one, other):
        assert len(core.usable_questions([raw(one), raw(other)], [])) == 2

    @pytest.mark.parametrize("sent", [r"$\frac{1}{2} \times 3 \neq \theta$", r"$\\frac{1}{2} \\times 3 \\neq \\theta$"])
    def test_maths_survives_however_the_model_escapes_it(self, sent):
        reply = '{"questions": [{"question": "Is ' + sent + ' true?\\nWhy?", "note": "a \\"quoted\\" word"}]}'
        (q,) = json.loads(core.keep_latex(reply))["questions"]
        assert q["question"] == "Is $\\frac{1}{2} \\times 3 \\neq \\theta$ true?\nWhy?"
        assert q["note"] == 'a "quoted" word'


class TestGenerating:
    def test_it_fills_the_first_short_level(self, use):
        store = use(bank(basic=23), reply=[raw(f"New {n}?") for n in range(5)])
        out = generate()
        # Two were needed, so three are not kept.
        assert (out["added"], out["counts"]["basic"]) == (2, 25)
        assert [q["position"] for q in store.tables["self_test_questions"][-2:]] == [24, 25]
        assert "basic 7?" in store.prompts[0] and "Limits notes" in store.prompts[0]

    def test_a_full_bank_writes_nothing(self, use):
        store = use(bank(25, 20, 15))
        assert generate()["added"] == 0 and store.prompts == []

    def test_a_module_without_files_is_refused(self, use):
        store = use(passages=())
        assert refused(generate, 400).startswith("Add files to this module first.")
        assert store.prompts == []

    @pytest.mark.parametrize("reply", [[raw(correct_answer="?")], "not json", {"questions": "x"}])
    def test_nothing_usable_is_an_error(self, use, reply):
        store = use(reply=reply if isinstance(reply, (str, list)) else json.dumps(reply))
        assert refused(generate, 502) == "No usable questions came back. Try again."
        assert store.tables["self_test_questions"] == []

    def test_the_log_never_holds_the_answers(self, use, caplog):
        use(reply='{"questions": [{"correct_answer": "SECRET"')
        refused(generate, 502)
        assert "generation failed" in caplog.text and "SECRET" not in caplog.text

    def test_opened_while_writing_nothing_is_added(self, use, monkeypatch):
        store = use(bank(basic=1), reply=[raw()])

        async def opened(*_a, **_k):
            store.tables["course_modules"][0]["self_test_open"] = True
            return json.dumps({"questions": [raw()]})
        monkeypatch.setattr(claude, "generate_response", opened)
        refused(generate, 409)
        assert len(store.tables["self_test_questions"]) == 1

    def test_two_tabs_do_not_overfill_a_level(self, use, monkeypatch):
        store = use(bank(basic=23))
        sent = json.dumps({"questions": [raw("Written by both?"), raw("Only here?"), raw("One too many?")]})

        async def generate_while_the_other_tab_saves(**_k):
            store.tables["self_test_questions"].append({**bank(basic=1)[0], "id": "x", "position": 24, "prompt": "Written by both?"})
            return sent

        monkeypatch.setattr(claude, "generate_response", generate_while_the_other_tab_saves)
        out = generate()
        assert out["added"] == 1 and out["counts"]["basic"] == 25
        assert [q["prompt"] for q in out["questions"]].count("Written by both?") == 1

    def test_later_batches_read_other_passages(self):
        passages = [f"p{n}" for n in range(20)]
        assert core.passage_window(passages, 0) == passages[:8]
        assert core.passage_window(passages, 5) == passages[8:16]
        assert core.passage_window(passages, 10) == passages[16:] + passages[:4]
        assert core.passage_window(["only"], 10) == ["only"]


class TestOpening:
    def test_open_needs_a_full_bank(self, use):
        use(bank(25, 20, 14))
        assert "1 more advanced" in refused(lambda: api.open_self_test("c", "m", None, OWNER), 409)
        use(bank(25, 20, 15))
        assert api.open_self_test("c", "m", None, OWNER)["open"] is True

    def test_close_and_reopen_after_someone_started(self, use):
        use(bank(25, 20, 15), open=True, attempts=[{"id": "a", "module_id": "m"}])
        closed = api.close_self_test("c", "m", None, OWNER)
        assert (closed["open"], closed["frozen"]) == (False, True)
        assert api.open_self_test("c", "m", None, OWNER)["open"] is True

    @pytest.mark.parametrize("state", [{"open": True}, {"attempts": [{"id": "a", "module_id": "m"}]}])
    def test_questions_lock(self, use, state):
        store = use(bank(basic=2), reply=[raw()], **state)
        edit = api.QuestionEdit(prompt="New?", options=list("abcd"), correct_answer="b")
        refused(lambda: api.edit_question("c", "m", "basic1", edit, None, OWNER), 409)
        refused(lambda: api.delete_question("c", "m", "basic1", None, OWNER), 409)
        refused(generate, 409)
        assert store.tables["self_test_questions"] == bank(basic=2)


class TestEditing:
    def test_edit(self, use):
        use(bank(basic=1))
        out = api.edit_question("c", "m", "basic1", api.QuestionEdit(
            prompt=" New? ", options=["1", "2", "3", " 4 "], correct_answer="4", explanation="Because"), None, OWNER)
        q = out["questions"][0]
        assert (q["prompt"], q["options"], q["correct_answer"]) == ("New?", ["1", "2", "3", "4"], "4")

    @pytest.mark.parametrize("options, answer", [(list("abc"), "a"), (list("aabc"), "a"), (list("abcd"), "e")])
    def test_an_unanswerable_edit_is_refused(self, use, options, answer):
        store = use(bank(basic=1))
        refused(lambda: api.edit_question("c", "m", "basic1", api.QuestionEdit(
            prompt="New?", options=options, correct_answer=answer), None, OWNER), 400)
        assert store.tables["self_test_questions"] == bank(basic=1)

    def test_delete_leaves_a_gap_to_fill(self, use):
        use(bank(basic=2))
        assert api.delete_question("c", "m", "basic1", None, OWNER)["counts"]["basic"] == 1
        refused(lambda: api.delete_question("c", "m", "basic1", None, OWNER), 404)


EVERY_ROUTE = [
    lambda c, m: api.get_bank(c, m, OWNER),
    lambda c, m: api.generate(c, m, None, OWNER),
    lambda c, m: api.edit_question(c, m, "basic1", api.QuestionEdit(
        prompt="?", options=list("abcd"), correct_answer="a"), None, OWNER),
    lambda c, m: api.delete_question(c, m, "basic1", None, OWNER),
    lambda c, m: api.open_self_test(c, m, None, OWNER),
    lambda c, m: api.close_self_test(c, m, None, OWNER),
]


@pytest.mark.parametrize("route", EVERY_ROUTE)
class TestWhoseBank:
    def test_another_instructors_course(self, use, monkeypatch, route):
        use(bank(25, 20, 15))

        def deny(*_): raise HTTPException(status_code=404, detail="Course not found")
        monkeypatch.setattr(api, "assert_course_owner", deny)
        refused(lambda: route("c", "m"), 404)

    def test_another_courses_module(self, use, route):
        use(bank(25, 20, 15))
        refused(lambda: route("other", "m"), 404)


class TestOnlyTheModulesFiles:
    @pytest.fixture
    def course(self, monkeypatch):
        """Files by mode; the search records which ones it was allowed to see."""
        files = {"learn": ["slides", "both"], "review": ["past-paper", "both"]}
        searched = []

        async def ids(_c, mode, module_id, **_k): return files.get(mode, []) if module_id == "m" else []
        async def visible(*_a, **_k): return ["slides", "past-paper", "both", "other-module"]
        async def embed(_): return [0.0]

        async def query(_e, namespace, _mode, _k, allowed=None):
            searched.append(allowed)
            return [retriever.RetrievedChunk(id=f"{namespace}:{d}", text=f"text of {d}", dense_score=0.5, score=0.5)
                    for d in allowed] if namespace.endswith("v2") else []

        for module in (retriever, visibility):
            monkeypatch.setattr(module, "module_document_ids", ids)
        monkeypatch.setattr(retriever, "visible_document_ids", visible)
        monkeypatch.setattr(retriever, "embed_query", embed)
        monkeypatch.setattr(retriever, "_query_namespace", query)
        monkeypatch.setattr(retriever, "emit", lambda *_a, **_k: None)
        return searched

    @pytest.mark.parametrize("mode", ["learn", "review"])
    def test_an_empty_module_finds_nothing(self, course, mode):
        assert asyncio.run(retriever.retrieve("q", mode, "c", module_id="empty", strict_module=True)) == []
        assert course == []

    @pytest.mark.parametrize("mode", ["learn", "review"])
    def test_the_rest_of_the_course_is_never_searched(self, course, mode):
        asyncio.run(retriever.retrieve("q", mode, "c", module_id="m", strict_module=True))
        assert course and all("other-module" not in ids for ids in course)

    def test_every_file_counts_whatever_it_was_uploaded_for(self, course):
        found = asyncio.run(core.module_passages("c", "m", "Limits basic"))
        assert sorted(found) == ["text of both", "text of past-paper", "text of slides"]
