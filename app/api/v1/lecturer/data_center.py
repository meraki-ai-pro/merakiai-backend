"""Data Center: every course dataset an instructor may need, as Excel, by date range.

Each workbook is laid out for reading, not only for analysis: a Summary sheet
(what this is, the period, and a row per student where that makes sense), the
data itself as a filterable table, and a Column guide in plain words.

One endpoint, one dataset per call. Each dataset filters on the timestamp that
says when the thing happened (a session's start, an answer's submission, an
enrolment's date), so "1–30 September" means what the instructor expects.

Dates are whole days in UTC: ``start`` from 00:00, ``end`` up to 23:59:59.
Either may be omitted for an open range.
"""

from __future__ import annotations

import base64
import io
import re
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Literal

from fastapi import APIRouter, Depends, HTTPException

from app.core import self_test
from app.core.auth import assert_course_owner, lecturer_guard
from app.core.participants import display_profile
from app.db.supabase import get_supabase

router = APIRouter(prefix="/courses/{course_id}/data", tags=["Instructor – Data Center"])

Dataset = Literal["students", "sessions", "conversations", "exam_results", "mastery", "activities", "engagement", "feedback",
                  "self_tests", "self_test_answers"]

# Hard ceiling per download. A pilot course is far below it; past it the file
# says it was cut rather than silently being incomplete.
MAX_ROWS = 50_000
_PAGE = 1000


def day_bounds(start: date | None, end: date | None) -> tuple[str | None, str | None]:
    """ISO bounds for whole UTC days, ``end`` inclusive."""
    if start and end and end < start:
        raise HTTPException(status_code=400, detail="The end date is before the start date.")
    lo = datetime.combine(start, time.min, tzinfo=timezone.utc).isoformat() if start else None
    hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc).isoformat() if end else None
    return lo, hi


def _fetch(build: Callable[[], object], ts_column: str, lo: str | None, hi: str | None) -> list[dict]:
    """All rows of a query, paged, filtered to [lo, hi) on ts_column."""
    rows: list[dict] = []
    while len(rows) < MAX_ROWS:
        q = build()
        if lo:
            q = q.gte(ts_column, lo)
        if hi:
            q = q.lt(ts_column, hi)
        page = q.order(ts_column).range(len(rows), len(rows) + _PAGE - 1).execute().data or []
        rows.extend(page)
        if len(page) < _PAGE:
            break
    return rows[:MAX_ROWS]


def _in_batches(ids: list[str], fn: Callable[[list[str]], list[dict]], size: int = 150) -> list[dict]:
    out: list[dict] = []
    for i in range(0, len(ids), size):
        out.extend(fn(ids[i:i + size]))
    return out


def _people(sb, ids: set[str]) -> dict[str, dict]:
    """Display details for these users, with soft-deleted accounts marked.

    A deleted student (app/core/lifecycle.py) is waiting to be purged; their
    rows must not leave the system in a download meanwhile. See _live().
    Study participants come back as their ID, with no name or address.
    """
    if not ids:
        return {}
    rows = _in_batches(sorted(ids), lambda b: sb.table("users").select(
        "id, email, first_name, last_name, deleted_at").in_("id", b).execute().data or [])
    return {r["id"]: display_profile(r) for r in rows}


def _live(rows: list[dict], key: str, people: dict[str, dict]) -> list[dict]:
    """Drop rows that belong to a soft-deleted account."""
    return [r for r in rows if not (people.get(r.get(key)) or {}).get("deleted_at")]


def _name(p: dict | None) -> str:
    p = p or {}
    return " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)


def _course_sessions(sb, course_id: str) -> dict[str, dict]:
    rows = []
    while True:
        page = sb.table("sessions").select("id, user_id, title, current_mode").eq(
            "course_id", course_id).range(len(rows), len(rows) + _PAGE - 1).execute().data or []
        rows.extend(page)
        if len(page) < _PAGE:
            return {r["id"]: r for r in rows}


# ── Datasets ────────────────────────────────────────────────────────────────
# Each returns (header, rows). Student identity is email + name, never a uuid
# alone: the file is read by a person, often in a spreadsheet.

def _students(sb, course_id, lo, hi):
    rows = _fetch(lambda: sb.table("enrolments").select("student_id, status, enrolled_at, completed_at, withdrawn_at, extra_time_minutes")
                  .eq("course_id", course_id), "enrolled_at", lo, hi)
    people = _people(sb, {r["student_id"] for r in rows})
    rows = _live(rows, "student_id", people)
    return (["student_id", "email", "name", "status", "enrolled_at", "completed_at", "withdrawn_at", "extra_time_minutes"],
            [[r["student_id"], people.get(r["student_id"], {}).get("email"), _name(people.get(r["student_id"])), r["status"],
              r.get("enrolled_at"), r.get("completed_at"), r.get("withdrawn_at"), r.get("extra_time_minutes")] for r in rows])


def _sessions(sb, course_id, lo, hi):
    rows = _fetch(lambda: sb.table("sessions").select("id, user_id, title, current_mode, prefers_video, started_at, archived_at")
                  .eq("course_id", course_id), "started_at", lo, hi)
    people = _people(sb, {r["user_id"] for r in rows})
    rows = _live(rows, "user_id", people)
    from app.api.v1.lecturer.analytics import _session_turns, BREAK_MINUTES
    turns = _session_turns(sb, [r["id"] for r in rows])
    metrics = {}
    for r in rows:
        ts = turns.get(r["id"], [])
        metrics[r["id"]] = [ts[-1].isoformat() if ts else r.get("started_at"), len(ts),
            round(sum(min((b - a).total_seconds() / 60, BREAK_MINUTES) for a, b in zip(ts, ts[1:])), 1) if len(ts) > 1 else None]
    return (["session_id", "student_id", "email", "name", "title", "mode", "format", "started_at", "archived", "last_activity_at", "questions_asked", "time_on_task"],
            [[r["id"], r["user_id"], people.get(r["user_id"], {}).get("email"), _name(people.get(r["user_id"])), r.get("title"),
              r.get("current_mode"), "video" if r.get("prefers_video") else "text", r.get("started_at"),
              "yes" if r.get("archived_at") else "no", *metrics[r["id"]]] for r in rows])


def _conversations(sb, course_id, lo, hi):
    sessions = _course_sessions(sb, course_id)
    rows = _in_batches(list(sessions), lambda b: _fetch(
        lambda: sb.table("conversations").select("session_id, user_id, mode, user_input, tutor_response, response_format, sources, created_at")
        .in_("session_id", b), "created_at", lo, hi))
    rows = [r for r in rows if not str(r.get("user_input") or "").startswith("(system)")]
    rows.sort(key=lambda r: r.get("created_at") or "")
    people = _people(sb, {r["user_id"] for r in rows if r.get("user_id")})
    rows = _live(rows, "user_id", people)
    return (["session_id", "session_title", "student_id", "email", "name", "mode", "format", "asked_at", "sources_cited", "student_message", "tutor_answer"],
            [[r["session_id"], sessions.get(r["session_id"], {}).get("title"), r.get("user_id"), people.get(r.get("user_id"), {}).get("email"),
              _name(people.get(r.get("user_id"))), r.get("mode"), r.get("response_format"), r.get("created_at"),
              "; ".join(str(x.get("title") or x.get("filename") or x.get("source") or "") if isinstance(x, dict) else str(x) for x in (r.get("sources") or [])),
              "" if str(r.get("user_input") or "").startswith("(system)") else r.get("user_input"),
              r.get("tutor_response")] for r in rows])


def _exam_results(sb, course_id, lo, hi):
    papers = {p["id"]: p for p in sb.table("assessments").select("id, title, kind").eq("course_id", course_id).execute().data or []}
    rows = _in_batches(list(papers), lambda b: _fetch(
        lambda: sb.table("assessment_attempts").select("assessment_id, question_id, student_id, student_answer, score, is_correct, needs_review, time_spent_seconds, created_at")
        .in_("assessment_id", b), "created_at", lo, hi))
    questions = {q["id"]: q for q in _in_batches(list(papers), lambda b: sb.table("assessment_questions").select(
        "id, prompt, points, topic, order_index").in_("assessment_id", b).execute().data or [])}
    people = _people(sb, {r["student_id"] for r in rows})
    rows = _live(rows, "student_id", people)
    rows.sort(key=lambda r: (r.get("created_at") or "", questions.get(r["question_id"], {}).get("order_index") or 0))
    return (["exam", "kind", "student_id", "email", "name", "question_no", "question", "topic", "answer", "score", "out_of",
             "correct", "awaiting_review", "seconds_on_question", "submitted_at"],
            [[papers[r["assessment_id"]]["title"], papers[r["assessment_id"]]["kind"], r["student_id"],
              people.get(r["student_id"], {}).get("email"), _name(people.get(r["student_id"])),
              (questions.get(r["question_id"], {}).get("order_index") or 0) + 1,
              questions.get(r["question_id"], {}).get("prompt"), questions.get(r["question_id"], {}).get("topic"),
              r.get("student_answer"), r.get("score"), questions.get(r["question_id"], {}).get("points"),
              {True: "yes", False: "no"}.get(r.get("is_correct"), ""), "yes" if r.get("needs_review") else "no",
              r.get("time_spent_seconds"), r.get("created_at")] for r in rows])


def _mastery(sb, course_id, lo, hi):
    rows = _fetch(lambda: sb.table("mastery_states").select("student_id, topic, mastery_score, attempts_count, correct_count, last_practised_at, updated_at")
                  .eq("course_id", course_id), "updated_at", lo, hi)
    people = _people(sb, {r["student_id"] for r in rows})
    rows = _live(rows, "student_id", people)
    return (["student_id", "email", "name", "topic", "mastery_percent", "attempts", "correct", "last_practised_at", "updated_at"],
            [[r["student_id"], people.get(r["student_id"], {}).get("email"), _name(people.get(r["student_id"])), r.get("topic"),
              round(float(r.get("mastery_score") or 0) * 100, 1), r.get("attempts_count"), r.get("correct_count"),
              r.get("last_practised_at"), r.get("updated_at")] for r in rows])


def _activities(sb, course_id, lo, hi):
    from app.core import assignments

    rows = _fetch(lambda: sb.table("student_assignments").select("id, student_id, kind, title, required, created_at")
                  .eq("course_id", course_id), "created_at", lo, hi)
    status: dict[str, str] = {}
    for sid in {r["student_id"] for r in rows}:
        status.update({a["id"]: a["status"] for a in assignments.for_student(sid, course_id)})
    people = _people(sb, {r["student_id"] for r in rows})
    rows = _live(rows, "student_id", people)
    return (["student_id", "email", "name", "activity_id", "activity", "kind", "required", "status", "assigned_at"],
            [[r["student_id"], people.get(r["student_id"], {}).get("email"), _name(people.get(r["student_id"])), r["id"], r["title"], r["kind"],
              "yes" if r["required"] else "no", status.get(r["id"], "not published"), r["created_at"]] for r in rows])


def _engagement(sb, course_id, lo, hi):
    rows = _fetch(lambda: sb.table("events").select("user_id, event_type, topic, session_id, created_at")
                  .eq("course_id", course_id), "created_at", lo, hi)
    people = _people(sb, {r["user_id"] for r in rows if r.get("user_id")})
    rows = _live(rows, "user_id", people)
    return (["event", "student_id", "email", "name", "topic", "session_id", "at"],
            [[r["event_type"], r.get("user_id"), people.get(r.get("user_id"), {}).get("email"), _name(people.get(r.get("user_id"))),
              r.get("topic"), r.get("session_id"), r["created_at"]] for r in rows])


def _feedback(sb, course_id, lo, hi):
    rows = _fetch(lambda: sb.table("feedback_responses").select("user_id, role_at_time, feedback_type, rating, nps_score, mode, free_text, created_at")
                  .eq("course_id", course_id), "created_at", lo, hi)
    people = _people(sb, {r["user_id"] for r in rows if r.get("user_id")})
    rows = _live(rows, "user_id", people)
    return (["student_id", "email", "name", "role", "type", "rating", "nps", "mode", "comment", "at"],
            [[r.get("user_id"), people.get(r.get("user_id"), {}).get("email"), _name(people.get(r.get("user_id"))), r.get("role_at_time"),
              r.get("feedback_type"), r.get("rating"), r.get("nps_score"), r.get("mode"), r.get("free_text"),
              r["created_at"]] for r in rows])


def _self_test_attempts(sb, course_id, lo=None, hi=None):
    """Attempts with their ``who`` (Participant ID) and ``module`` title filled in."""
    rows = _fetch(lambda: sb.table("self_test_attempts").select("id, module_id, student_id, started_at")
                  .eq("course_id", course_id), "started_at", lo, hi)
    people = _people(sb, {r["student_id"] for r in rows})
    modules = {m["id"]: m["title"] for m in
               sb.table("course_modules").select("id, title").eq("course_id", course_id).execute().data or []}
    return [{**r, "module": modules.get(r["module_id"]),
             "who": (people.get(r["student_id"]) or {}).get("participant_id") or "Not a participant"}
            for r in _live(rows, "student_id", people)]


# These two never carry a name or an address, whoever the student is.

def _self_tests(sb, course_id, lo, hi):
    attempts = _self_test_attempts(sb, course_id, lo, hi)
    marked: dict[str, list[dict]] = {}
    for s in _in_batches([a["id"] for a in attempts], lambda b: sb.table("self_test_sets").select(
            "attempt_id, set_no, difficulty, score, submitted_at").in_("attempt_id", b).order("set_no").execute().data or []):
        if s.get("submitted_at"):
            marked.setdefault(s["attempt_id"], []).append(s)
    rows = []
    for a in attempts:
        sets = marked.get(a["id"], [])
        # From the sets, not the saved total, which a dropped connection can leave unsaved.
        done = len(sets) == self_test.SETS
        by_no = {s["set_no"]: s for s in sets}
        row = [a["student_id"], a["who"], a["module"], "Finished" if done else "In progress", a["started_at"],
               sets[-1]["submitted_at"] if done else None, sum(s["score"] for s in sets) if done else None,
               self_test.SETS * self_test.SET_SIZE]
        for n in range(1, self_test.SETS + 1):
            s = by_no.get(n)
            row += [s["difficulty"].capitalize(), s["score"]] if s else [None, None]
        for level in self_test.LEVELS:
            at_level = [s["score"] for s in sets if s["difficulty"] == level]
            row += [sum(at_level), len(at_level) * self_test.SET_SIZE]
        rows.append(row)
    return (["student_id", "participant_id", "module", "self_test_status", "started_at", "finished_at", "total_score", "out_of",
             *(f"set_{n}_{part}" for n in range(1, self_test.SETS + 1) for part in ("level", "score")),
             *(f"{level}_{part}" for level in self_test.LEVELS for part in ("correct", "attempted"))], rows)


def _self_test_answers(sb, course_id, lo, hi):
    attempts = {a["id"]: a for a in _self_test_attempts(sb, course_id)}
    sets = [s for s in _in_batches(list(attempts), lambda b: _fetch(
        lambda: sb.table("self_test_sets").select("attempt_id, set_no, difficulty, submitted_at, answers").in_("attempt_id", b),
        "submitted_at", lo, hi)) if s.get("submitted_at")]
    questions = {q["id"]: q for q in _in_batches(sorted({a["module_id"] for a in attempts.values()}), lambda b: sb.table(
        "self_test_questions").select("id, difficulty, position, prompt, correct_answer").in_("module_id", b).execute().data or [], size=15)}
    rows = []
    for s in sorted(sets, key=lambda s: (attempts[s["attempt_id"]]["started_at"], s["attempt_id"], s["set_no"])):
        a = attempts[s["attempt_id"]]
        for n, answer in enumerate(s["answers"], start=1):
            q = questions.get(answer["question_id"], {})
            rows.append([a["student_id"], a["who"], a["module"], s["set_no"], n, s["difficulty"].capitalize(),
                         f"{q['difficulty'].capitalize()} {q['position']}" if q else None,
                         "Yes" if answer["correct"] else "No", answer.get("seconds"), s["submitted_at"],
                         q.get("prompt"), answer["choice"], q.get("correct_answer")])
    return (["student_id", "participant_id", "module", "set", "question_in_set", "question_level", "bank_question", "is_correct",
             "seconds_to_answer", "submitted_at", "question_text", "answer_given", "correct_answer"], rows[:MAX_ROWS])


DATASETS: dict[str, Callable] = {
    "students": _students, "sessions": _sessions, "conversations": _conversations,
    "exam_results": _exam_results, "mastery": _mastery, "activities": _activities,
    "engagement": _engagement, "feedback": _feedback,
    "self_tests": _self_tests, "self_test_answers": _self_test_answers,
}


_HEADERS = {
    "last_activity_at": "Last activity (UTC)", "questions_asked": "Questions asked", "time_on_task": "Time on task (minutes)",
    "activity_id": "Activity ID", "sources_cited": "Sources cited",
    "student_id": "Student ID", "email": "Email", "name": "Student name",
    "session_id": "Session ID", "title": "Session title", "mode": "Mode", "format": "Format",
    "status": "Status", "enrolled_at": "Enrolled on (UTC)", "extra_time_minutes": "Extra time (minutes)",
    "completed_at": "Completed on (UTC)", "withdrawn_at": "Withdrawn on (UTC)",
    "started_at": "Started (UTC)", "asked_at": "Asked at (UTC)", "at": "Happened at (UTC)",
    "updated_at": "Last updated (UTC)", "last_practised_at": "Last practised (UTC)",
    "assigned_at": "Assigned on (UTC)", "submitted_at": "Submitted at (UTC)",
    "student_message": "Student message", "tutor_answer": "Tutor answer", "comment": "Comment",
    "mastery_percent": "Mastery (%)", "attempts": "Review answers counted", "correct": "Correct answers",
    "required": "Required before other study", "kind": "Activity type", "activity": "Activity",
    "session_title": "Session title",
    "participant_id": "Participant ID", "self_test_status": "Self-Test status", "finished_at": "Finished at (UTC)",
    "question_level": "Level", "is_correct": "Correct",
    "nps": "Recommendation score (0 to 10)", "rating": "Rating", "event": "Event",
}
_LABELS = {"gs": "Guided scenario", "application": "Review", "practice": "Review", "todo": "Assigned", "done": "Completed",
           "closed": "Not completed before closing", "not published": "Not opened yet",
           "lesson": "Mini-lesson", "paper": "Practice paper", "yes": "Yes", "no": "No",
           "source.drawer_opened": "Source opened", "video.completed": "Video watched through",
           "assessment.submitted": "Assessment submitted", "turn.completed": "Question answered",
           "session.started": "Session started", "citation.clicked": "Citation clicked",
           "board.narration_played": "Narration played", "board.slide_viewed": "Slide viewed",
           "video.progress": "Video watched in part", "mastery.updated": "Mastery updated",
           "misconception.detected": "Misconception detected",
           "retrieval.empty": "Nothing found in course material",
           "retrieval.weak": "Weak match in course material",
           "retrieval.chunks": "Course material searched",
           "retrieval.rewritten": "Question reworded to search again",
           "enrolment.created": "Joined the course", "enrolment.changed": "Enrolment status changed"}
# Needed to match rows across files, but not to read them: kept at the far right.
_IDS = ("student_id", "session_id", "activity_id")
_LONG_TEXT = {"student_message", "tutor_answer", "comment", "answer", "question_text", "answer_given", "correct_answer"}


def format_dataset(dataset: str, header: list[str], rows: list[list]) -> tuple[list[str], list[list]]:
    """Apply the guide without inventing unavailable measurements or labels."""
    keys = [k for k in ("name", "email") if k in header]
    keys += [k for k in header if k not in keys and k not in _LONG_TEXT and k not in _IDS]
    if dataset == "mastery":
        keys.insert(keys.index("mastery_percent") + 1, "level")
    keys += [k for k in header if k in _LONG_TEXT]
    keys += [k for k in _IDS if k in header]
    formatted = []
    for values in rows:
        record = dict(zip(header, values))
        if dataset == "mastery":
            score = float(record.get("mastery_percent") or 0)
            record["level"] = "Secure" if score >= 70 else "Developing" if score >= 40 else "Struggling"
        output = []
        for key in keys:
            value = record.get(key)
            if value is not None and (key.endswith("_at") or key == "at"):
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                # A real date, so Excel can sort and filter by it. Excel has no
                # time zones; every date column says UTC in its heading.
                value = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
            elif key in {"mode", "format", "status", "required", "archived", "kind", "event", "role", "type"} and isinstance(value, str):
                value = _LABELS.get(value, value.replace("_", " ").replace(".", " ").capitalize())
            output.append(value)
        formatted.append(output)
    labels = [_HEADERS.get(k, k.replace("_", " ").capitalize()) for k in keys]
    if dataset == "feedback" and "at" in keys:
        labels[keys.index("at")] = "Given at (UTC)"
    return labels, formatted


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value):
    """A cell Excel or Sheets will show as text, never run as a formula.

    Student answers and messages are free text; one starting with "=" (say
    =HYPERLINK(...)) would otherwise execute when the instructor opens the
    file. OWASP CSV-injection guidance: prefix a single quote. Numbers are
    left alone, so -3 stays a number.
    """
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


# ── Workbook ────────────────────────────────────────────────────────────────

_TITLES = {
    "students": ("Students", "Everyone who has joined the course, with their status."),
    "sessions": ("Study sessions", "One row per study session with the tutor."),
    "conversations": ("Questions & answers", "One row per question a student asked, with the tutor's answer."),
    "exam_results": ("Assessment answers", "One row per answer a student gave."),
    "mastery": ("Topic mastery", "How well each student is doing on each topic."),
    "activities": ("Assigned activities", "Lessons and practice you assigned, and whether they were done."),
    "engagement": ("Activity log", "One row per action recorded on the course."),
    "feedback": ("Feedback", "Ratings and comments left about the course."),
    "self_tests": ("Self-Test results", "One row per participant per module."),
    "self_test_answers": ("Self-Test answers", "One row per question a participant answered."),
}

# Only where the heading does not already say it.
_GUIDE = {
    "Status": "Active: studying now. Completed: finished, still has access. Withdrawn: no longer has access.",
    "Extra time (minutes)": "The student's usual extra minutes on timed assessments.",
    "Mode": "Learn: the tutor teaches. Review: the tutor asks questions. Guided scenarios count as Review.",
    "Format": "Whether the tutor answered in text or by video.",
    "Archived": "Yes when the student has filed the session away.",
    "Questions asked": "Messages the student sent in the session.",
    "Time on task (minutes)": "Time between one question and the next. A pause longer than 15 minutes counts as 15. Blank when only one question was asked.",
    "Sources cited": "Course files the answer drew on.",
    "Mastery (%)": "Recent answers count more than old ones, so this is not the share of answers that were correct.",
    "Level": "Secure: 70% and above. Developing: 40% to 69%. Struggling: below 40%.",
    "Review answers counted": "Graded answers behind the mastery figure. Fewer than five is a weak signal.",
    "Required before other study": "Yes when the student had to finish it before studying anything else.",
    "Recommendation score (0 to 10)": "How likely the student is to recommend Meraki. 10 is most likely.",
    "Participant ID": "The ID the participant signs in with. \"Not a participant\" is any other account, such as a tester; leave those rows out of the analysis.",
    "Self-Test status": "Finished: all 25 questions answered. In progress: stopped part-way, so there is no total.",
    "Total score": "Out of 25. Participants who did well met harder questions, so compare the per-level columns too.",
    "Bank question": "Which of the module's questions this was. The same reference is the same question for everyone.",
    "Seconds to answer": "From the five questions appearing to the participant's last choice on this one, so it includes time spent on the others.",
    "Student ID": "Meraki's internal reference. Use it to match a student across files.",
    "Session ID": "Meraki's internal reference. Use it to match a session across files.",
    "Activity ID": "Meraki's internal reference for the activity.",
}

_FILLS = {"Secure": "D1FAE5", "Completed": "D1FAE5", "Developing": "FEF3C7", "Struggling": "FEE2E2",
          "Not completed before closing": "FEE2E2"}
_LONG_LABELS = {_HEADERS.get(k, k.capitalize()) for k in _LONG_TEXT}


def student_summary(dataset: str, header: list[str], rows: list[list]) -> tuple[list[str], list[list]] | None:
    """One row per student from formatted rows, or None where that says nothing new."""
    if dataset not in ("sessions", "mastery", "engagement", "activities"):
        return None
    col = {label: i for i, label in enumerate(header)}
    by_student: dict[str, list[list]] = {}
    for row in rows:
        # By id: two students may share a name.
        by_student.setdefault(row[col["Student ID"]], []).append(row)
    groups = sorted(by_student.values(), key=lambda g: str(g[0][col["Student name"]] or g[0][col["Email"]] or "").lower())
    who = lambda g: [g[0][col["Student name"]], g[0][col["Email"]]]  # noqa: E731

    if dataset == "sessions":
        asked, minutes, last = col["Questions asked"], col["Time on task (minutes)"], col["Last activity (UTC)"]
        return (["Student name", "Email", "Sessions", "Questions asked", "Time on task (minutes)", "Last activity (UTC)"],
                [[*who(g), len(g), sum(r[asked] or 0 for r in g), round(sum(r[minutes] or 0 for r in g), 1),
                  max((r[last] for r in g if r[last]), default=None)] for g in groups])
    if dataset == "mastery":
        topics = sorted({r[col["Topic"]] for r in rows if r[col["Topic"]]}, key=str.lower)
        return (["Student name", "Email", *(f"{t} (%)" for t in topics)],
                [[*who(g), *({r[col["Topic"]]: r[col["Mastery (%)"]] for r in g}.get(t) for t in topics)] for g in groups])
    column = col["Event" if dataset == "engagement" else "Status"]
    kinds = sorted({r[column] for r in rows if r[column]})
    return (["Student name", "Email", *kinds],
            [[*who(g), *(Counter(r[column] for r in g)[k] for k in kinds)] for g in groups])


def build_workbook(dataset: str, course_name: str, period: str, header: list[str], rows: list[list]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties
    from openpyxl.worksheet.table import Table, TableStyleInfo

    from app.core.mastery import band

    title, about = _TITLES[dataset]
    wrap, top = Alignment(wrap_text=True, vertical="top"), Alignment(vertical="top")
    head_font, head_fill = Font(name="Calibri", bold=True, color="FFFFFF"), PatternFill("solid", start_color="1D4ED8")
    wb = Workbook()

    def put(ws, row: int, column: int, value):
        cell = ws.cell(row=row, column=column)
        if isinstance(value, str):
            cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
            # Never a formula: student text starting with "=" must show as
            # typed, not run. No stray apostrophe needed, unlike in a CSV.
            cell.data_type = "s"
        else:
            cell.value = value
        if isinstance(value, datetime):
            cell.number_format = "d mmm yyyy, hh:mm"
        return cell

    def table(ws, name: str, at: int, head: list[str], body: list[list]):
        """A banded, filterable Excel table starting on row ``at``."""
        for c, label in enumerate(head, 1):
            # Styled directly as well as by the table: Google Sheets and
            # LibreOffice drop Excel's table styles.
            cell = put(ws, at, c, label)
            cell.alignment, cell.font, cell.fill = wrap, head_font, head_fill
            letter = get_column_letter(c)
            ws.column_dimensions[letter].width = (
                60 if label in _LONG_LABELS else 26 if label in ("Student name", "Email", "Session title", "Topic", "Activity")
                else 38 if label.endswith(" ID") and label != "Participant ID" else 18)
        for r, row in enumerate(body, at + 1):
            for c, value in enumerate(row, 1):
                cell = put(ws, r, c, value)
                cell.alignment = wrap if head[c - 1] in _LONG_LABELS else top
                if isinstance(value, str) and value in _FILLS:
                    cell.fill = PatternFill("solid", start_color=_FILLS[value])
        if body:
            tab = Table(displayName=name, ref=f"A{at}:{get_column_letter(len(head))}{at + len(body)}")
            tab.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
            ws.add_table(tab)
        # Prints sideways, all columns on the page, headings repeated.
        ws.page_setup.orientation, ws.page_setup.fitToHeight = "landscape", 0
        ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        ws.print_title_rows = f"{at}:{at}"
        ws.freeze_panes = ws.cell(row=at + 1, column=2 if head[0] in ("Student name", "Participant ID") else 1)

    summary = wb.active
    summary.title = "Summary"
    put(summary, 1, 1, f"{course_name} — {title}").font = Font(name="Calibri", bold=True, size=14)
    put(summary, 2, 1, about)
    put(summary, 3, 1, f"Period: {period}")
    put(summary, 4, 1, f"Rows: {len(rows):,}" + (
        f" (cut at {MAX_ROWS:,} rows; narrow the date range for the rest)" if len(rows) >= MAX_ROWS else ""))
    per_student = student_summary(dataset, header, rows) if rows else None
    if per_student:
        put(summary, 6, 1, "By student").font = Font(name="Calibri", bold=True, size=12)
        table(summary, "ByStudent", 7, *per_student)
        if dataset == "mastery":
            for row in summary.iter_rows(min_row=8, min_col=3):
                for cell in row:
                    if cell.value is not None:
                        cell.fill = PatternFill("solid", start_color=_FILLS[band(cell.value / 100).capitalize()])
    else:
        summary.column_dimensions["A"].width = 60

    data = wb.create_sheet(title)
    table(data, "CourseData", 1, header, rows)
    if not rows:
        put(data, 2, 1, "Nothing in this period.")

    guide = wb.create_sheet("Column guide")
    table(guide, "ColumnGuide", 1, ["Column", "What it means"],
          [[h, _GUIDE[h]] for h in header if h in _GUIDE and not (h == "Level" and dataset != "mastery")]
          + [["Dates and times", "All in UTC, which is the same as the time in Ghana."]])
    guide.column_dimensions["A"].width, guide.column_dimensions["B"].width = 32, 100

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.get("/{dataset}")
def download(
    course_id: str, dataset: Dataset, start: date | None = None, end: date | None = None,
    user=Depends(lecturer_guard),
):
    """One dataset as an Excel workbook: ``{filename, rows, xlsx}``, xlsx in base64."""
    assert_course_owner(user, course_id)
    lo, hi = day_bounds(start, end)
    sb = get_supabase()
    course = (sb.table("courses").select("name, owner_id").eq("id", course_id).execute().data or [{}])[0]
    header, rows = DATASETS[dataset](sb, course_id, lo, hi)
    if dataset != "feedback":  # feedback names the writer's role, so theirs is not mistaken for a student's
        who = header.index("student_id")
        rows = [r for r in rows if not r[who] or r[who] != course.get("owner_id")]
    header, rows = format_dataset(dataset, header, rows)
    span = f"_{start or 'start'}_to_{end or 'now'}" if (start or end) else ""
    name = course.get("name") or course_id
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    label = "activity-log" if dataset == "engagement" else dataset.replace("_", "-")
    day = lambda d: f"{d.day} {d:%b %Y}"  # noqa: E731
    period = f"{day(start) if start else 'the beginning'} to {day(end) if end else 'today'}" if (start or end) else "All time"
    return {"filename": f"{slug}_{label}{span}.xlsx", "rows": len(rows),
            "xlsx": base64.b64encode(build_workbook(dataset, name, period, header, rows)).decode()}
