"""Taking a Self-Test (sql/034): five sets of five, once per module.

Which answers are right is all a student is told. The level, the correct answer
and the explanation stay on the server, because classmates share the bank.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.v1.assessments import shuffled_options
from app.core import self_test as core
from app.core.auth import auth_guard
from app.core.enrolment import PARTICIPATING_STATUSES, is_study_course, require_enrolment
from app.core.rate_limit import rate_limit
from app.db.supabase import get_supabase

router = APIRouter(prefix="/self-test", tags=["Self-Test"])


class Answer(BaseModel):
    question_id: str
    choice: str
    seconds: float | None = Field(None, allow_inf_nan=False)


class Submission(BaseModel):
    answers: list[Answer] = Field(..., max_length=20)


def _attempt(sb, module_id: str, student_id: str) -> dict | None:
    rows = (
        sb.table("self_test_attempts").select("*")
        .eq("module_id", module_id).eq("student_id", student_id).execute().data
    )
    return rows[0] if rows else None


def _sets(sb, attempt_id: str) -> list[dict]:
    return sb.table("self_test_sets").select("*").eq("attempt_id", attempt_id).order("set_no").execute().data or []


def _finish(sb, attempt: dict, sets: list[dict]) -> dict:
    """The attempt, with its total saved once every set is marked.

    Called wherever an attempt is read, so one whose last request died between
    marking and totalling is put right the next time anyone looks.
    """
    marked = [s for s in sets if s.get("submitted_at")]
    if attempt.get("completed_at") or len(marked) < core.SETS:
        return attempt
    total = {"score": sum(s["score"] for s in marked), "completed_at": marked[-1]["submitted_at"]}
    sb.table("self_test_attempts").update(total).eq("id", attempt["id"]).is_("completed_at", "null").execute()
    return {**attempt, **total}


@router.get("/{course_id}")
def list_modules(course_id: str, user=Depends(auth_guard)):
    require_enrolment(user, course_id)
    if not is_study_course(course_id):
        raise HTTPException(status_code=404, detail="This course has no Self-Test.")
    sb = get_supabase()
    modules = (
        sb.table("course_modules").select("id, title, position, self_test_open")
        .eq("course_id", course_id).order("position").execute().data or []
    )
    attempts = {
        a["module_id"]: a for a in
        sb.table("self_test_attempts").select("*")
        .eq("course_id", course_id).eq("student_id", user["id"]).execute().data or []
    }
    out = []
    for module in modules:
        attempt, sets = attempts.get(module["id"]), []
        if attempt:
            sets = _sets(sb, attempt["id"])
            attempt = _finish(sb, attempt, sets)
            status = "done" if attempt.get("completed_at") else "in_progress"
        else:
            status = "not_started" if module.get("self_test_open") else "closed"
        out.append({
            "id": module["id"], "title": module["title"], "status": status,
            "sets_done": sum(bool(s.get("submitted_at")) for s in sets),
            "score": attempt.get("score") if attempt else None,
        })
    return {"modules": out}


@router.post("/modules/{module_id}/start")
def start(module_id: UUID, user=Depends(auth_guard)):
    """Start, resume, or fetch the next set: whichever comes next."""
    module_id, sb = str(module_id), get_supabase()
    found = (
        sb.table("course_modules").select("*").eq("id", module_id).execute().data
    )
    if not found:
        raise HTTPException(status_code=404, detail="Module not found")
    module = found[0]
    enrolment = require_enrolment(user, module["course_id"], PARTICIPATING_STATUSES)
    # Turning study mode off stops new attempts, not one already under way.
    if not is_study_course(module["course_id"]) and not _attempt(sb, module_id, user["id"]):
        raise HTTPException(status_code=404, detail="This course has no Self-Test.")
    if not enrolment:  # staff, whose answers would end up in the study data
        raise HTTPException(status_code=403, detail="Only enrolled students can take a Self-Test.")

    attempt = _attempt(sb, module_id, user["id"])
    if not attempt:
        if not module.get("self_test_open"):
            raise HTTPException(status_code=403, detail="This Self-Test is not open yet.")
        try:
            attempt = sb.table("self_test_attempts").insert({
                "course_id": module["course_id"], "module_id": module_id, "student_id": user["id"],
            }).execute().data[0]
        except Exception:  # noqa: BLE001 — a double click got there first, or a real fault
            attempt = _attempt(sb, module_id, user["id"])
            if not attempt:
                raise

    sets = _sets(sb, attempt["id"])
    attempt = _finish(sb, attempt, sets)
    state = {
        "attempt_id": attempt["id"], "module_id": module_id, "title": module["title"], "sets": core.SETS,
        "set_no": sets[-1]["set_no"] if sets else 1, "questions": [],
        "completed": bool(attempt.get("completed_at")), "score": attempt.get("score"),
    }
    if state["completed"]:
        return state

    bank = sb.table("self_test_questions").select("*").eq("module_id", module_id).execute().data
    current = sets[-1] if sets else None
    if not current or current.get("submitted_at"):
        current = _serve_next(sb, attempt["id"], bank, sets)
    by_id = {q["id"]: q for q in bank}
    # Shuffled per person, and the same way each time they come back.
    ids = shuffled_options(current["question_ids"], user["id"], attempt["id"], str(current["set_no"]))
    return {**state, "set_no": current["set_no"], "questions": [
        {"id": i, "prompt": by_id[i]["prompt"], "options": shuffled_options(by_id[i]["options"], user["id"], i)}
        for i in ids
    ]}


def _serve_next(sb, attempt_id: str, bank: list[dict], sets: list[dict]) -> dict:
    set_no = len(sets) + 1
    level = core.next_level(sets[-1]["difficulty"], sets[-1]["score"]) if sets else core.LEVELS[0]
    chosen = core.pick_set(bank, level, {q for s in sets for q in s["question_ids"]})
    try:
        return sb.table("self_test_sets").insert({
            "attempt_id": attempt_id, "set_no": set_no, "difficulty": level,
            "question_ids": [q["id"] for q in chosen],
        }).execute().data[0]
    except Exception:  # noqa: BLE001 — a double click got there first, or a real fault
        served = _sets(sb, attempt_id)
        if len(served) < set_no:
            raise
        return served[set_no - 1]


@router.post("/attempts/{attempt_id}/sets/{set_no}")
def submit(
    attempt_id: UUID, set_no: int, payload: Submission, user=Depends(auth_guard),
    _rl=Depends(rate_limit(max_calls=30, window_seconds=60)),
):
    """Mark a set, once. Sending it again returns the first result."""
    attempt_id, sb = str(attempt_id), get_supabase()
    found = (
        sb.table("self_test_attempts").select("*")
        .eq("id", attempt_id).eq("student_id", user["id"]).execute().data
    )
    if not found:
        raise HTTPException(status_code=404, detail="Self-Test not found")
    # Closing the module or ending study mode does not stop someone finishing;
    # being withdrawn from the course does.
    require_enrolment(user, found[0]["course_id"])

    def this_set() -> dict | None:
        return next((s for s in _sets(sb, attempt_id) if s["set_no"] == set_no), None)

    current = this_set()
    if not current:
        raise HTTPException(status_code=404, detail="Self-Test set not found")
    if not current.get("submitted_at"):
        questions = (
            sb.table("self_test_questions").select("*").in_("id", current["question_ids"]).execute().data
        )
        try:
            score, marked = core.mark(questions, [a.model_dump() for a in payload.answers])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Answer all the questions before submitting.") from exc
        (
            sb.table("self_test_sets")
            .update({"score": score, "answers": marked, "submitted_at": datetime.now(timezone.utc).isoformat()})
            .eq("attempt_id", attempt_id).eq("set_no", set_no).is_("submitted_at", "null").execute()
        )
        current = this_set()  # whichever submit landed first

    attempt = _finish(sb, found[0], _sets(sb, attempt_id))
    return {
        "results": [{k: a[k] for k in ("question_id", "choice", "correct")} for a in current["answers"]],
        "set_score": current["score"],
        "completed": bool(attempt.get("completed_at")), "score": attempt.get("score"),
    }
