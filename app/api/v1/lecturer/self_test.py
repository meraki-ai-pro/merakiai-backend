"""A module's Self-Test questions: write, check, open (sql/034).

Questions can change only while the Self-Test is closed and nobody has started
it: everyone in the study must draw from the same set.
"""

from __future__ import annotations

import logging
import random

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.core import audit
from app.core import self_test as core
from app.core.auth import assert_course_owner, lecturer_guard
from app.core.course_modules import STUDY_MIGRATION_HINT
from app.db.supabase import get_supabase

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/courses/{course_id}/modules/{module_id}/self-test", tags=["Instructor – Self-Test"]
)


class QuestionEdit(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    options: list[str] = Field(..., max_length=6)
    correct_answer: str = Field(..., max_length=2000)
    explanation: str = Field("", max_length=4000)


def _load(user: dict, course_id: str, module_id: str) -> tuple[dict, dict]:
    """The module and its bank, once the caller is known to own the course."""
    assert_course_owner(user, course_id)
    sb = get_supabase()
    try:
        modules = (
            sb.table("course_modules").select("id, title, self_test_open")
            .eq("id", module_id).eq("course_id", course_id).execute().data
        )
    except Exception as exc:
        if "does not exist" in str(exc):
            raise HTTPException(status_code=503, detail=STUDY_MIGRATION_HINT) from exc
        if "invalid input syntax" in str(exc):  # not a uuid
            raise HTTPException(status_code=404, detail="Module not found") from exc
        raise
    if not modules:
        raise HTTPException(status_code=404, detail="Module not found")
    questions = (
        sb.table("self_test_questions")
        .select("id, difficulty, position, prompt, options, correct_answer, explanation")
        .eq("module_id", module_id).order("position").execute().data or []
    )
    questions.sort(key=lambda q: core.LEVELS.index(q["difficulty"]))
    started = sb.table("self_test_attempts").select("id").eq("module_id", module_id).limit(1).execute().data
    return modules[0], {
        "open": bool(modules[0].get("self_test_open")),
        "frozen": bool(started),
        "needed": core.NEEDED,
        "counts": {level: sum(q["difficulty"] == level for q in questions) for level in core.LEVELS},
        "questions": questions,
    }


def _editable(user: dict, course_id: str, module_id: str) -> tuple[dict, dict]:
    module, bank = _load(user, course_id, module_id)
    if bank["frozen"]:
        raise HTTPException(
            status_code=409,
            detail="Participants have started this Self-Test, so its questions can no longer be changed.",
        )
    if bank["open"]:
        raise HTTPException(status_code=409, detail="Close the Self-Test before changing its questions.")
    return module, bank


def _record(user, action, course_id, module_id, request, **values):
    audit.record(
        actor=user, action=f"self_test.{action}", resource_type="course_module",
        resource_id=module_id, course_id=course_id, new_values=values or None, request=request,
    )


@router.get("")
def get_bank(course_id: str, module_id: str, user=Depends(lecturer_guard)):
    return _load(user, course_id, module_id)[1]


@router.post("/generate")
async def generate(course_id: str, module_id: str, request: Request, user=Depends(lecturer_guard)):
    """Write up to five questions for the first level that is short.

    A few at a time so a request ends well inside the proxy's limit and what is
    written is kept if a later one fails; the browser repeats it until full.
    """
    module, bank = _editable(user, course_id, module_id)
    gap = core.next_gap(bank["counts"])
    if not gap:
        return {**bank, "added": 0}
    level, count = gap

    passages = await core.module_passages(course_id, module_id, f"{module['title']} {level}")
    if not passages:
        raise HTTPException(
            status_code=400,
            detail="Add files to this module first. They must be published and finished processing.",
        )
    prompts = [q["prompt"] for q in bank["questions"]]
    # The last few of a level can come back all repeats, and asking again about
    # the same passages mostly repeats them. Try anywhere in the module.
    where = len(prompts) if count == core.SET_SIZE else random.randrange(sum(core.NEEDED.values()))
    try:
        questions = await core.write_questions(
            module, level, count, core.passage_window(passages, where), prompts)
    except Exception as exc:  # noqa: BLE001 — the model or its reply; the instructor retries either way
        # The type only: a parse error quotes the reply, answers included.
        logger.warning("Self-Test generation failed for module=%s: %s", module_id, type(exc).__name__)
        questions = []
    if not questions:
        raise HTTPException(status_code=502, detail="No usable questions came back. Try again.")

    # Writing takes a while: it may have been opened, or added to, meanwhile.
    _, bank = _editable(user, course_id, module_id)
    prompts = [q["prompt"] for q in bank["questions"]]
    room = max(core.NEEDED[level] - bank["counts"][level], 0)
    questions = [q for q in questions if not core.repeats(q["prompt"], prompts)][:room]
    if not questions:  # another tab wrote them
        return {**bank, "added": 0}
    last = max((q["position"] for q in bank["questions"] if q["difficulty"] == level), default=0)
    get_supabase().table("self_test_questions").insert([
        {**q, "module_id": module_id, "difficulty": level, "position": last + n}
        for n, q in enumerate(questions, start=1)
    ]).execute()
    _record(user, "generate", course_id, module_id, request, level=level, added=len(questions))
    return {**_load(user, course_id, module_id)[1], "added": len(questions)}


def _question(bank: dict, question_id: str) -> dict:
    found = next((q for q in bank["questions"] if q["id"] == question_id), None)
    if not found:
        raise HTTPException(status_code=404, detail="Question not found")
    return found


@router.put("/questions/{question_id}")
def edit_question(
    course_id: str, module_id: str, question_id: str, payload: QuestionEdit, request: Request,
    user=Depends(lecturer_guard),
):
    _, bank = _editable(user, course_id, module_id)
    before = _question(bank, question_id)
    row = {
        "prompt": payload.prompt.strip(), "options": [o.strip() for o in payload.options],
        "correct_answer": payload.correct_answer.strip(), "explanation": payload.explanation.strip(),
    }
    if not row["prompt"] or not core.answerable(row["options"], row["correct_answer"]):
        raise HTTPException(
            status_code=400,
            detail="A question needs four different options, one of them marked correct.",
        )
    get_supabase().table("self_test_questions").update(row).eq("id", question_id).execute()
    _record(user, "question.update", course_id, module_id, request,
            question_id=question_id, was=before["prompt"], **row)
    return _load(user, course_id, module_id)[1]


@router.delete("/questions/{question_id}")
def delete_question(
    course_id: str, module_id: str, question_id: str, request: Request, user=Depends(lecturer_guard)
):
    _, bank = _editable(user, course_id, module_id)
    before = _question(bank, question_id)
    get_supabase().table("self_test_questions").delete().eq("id", question_id).execute()
    _record(user, "question.delete", course_id, module_id, request, was=before["prompt"])
    return _load(user, course_id, module_id)[1]


def _set_open(user, course_id, module_id, request, value: bool) -> dict:
    get_supabase().table("course_modules").update({"self_test_open": value}).eq("id", module_id).execute()
    _record(user, "open" if value else "close", course_id, module_id, request)
    return _load(user, course_id, module_id)[1]


@router.post("/open")
def open_self_test(course_id: str, module_id: str, request: Request, user=Depends(lecturer_guard)):
    _, bank = _load(user, course_id, module_id)
    short = [f"{core.NEEDED[level] - n} more {level}" for level, n in bank["counts"].items() if n < core.NEEDED[level]]
    if short:
        raise HTTPException(status_code=409, detail=f"This Self-Test needs {', '.join(short)} before it can open.")
    return _set_open(user, course_id, module_id, request, True)


@router.post("/close")
def close_self_test(course_id: str, module_id: str, request: Request, user=Depends(lecturer_guard)):
    """Nobody new can start; anyone part-way through may finish."""
    _load(user, course_id, module_id)
    return _set_open(user, course_id, module_id, request, False)
