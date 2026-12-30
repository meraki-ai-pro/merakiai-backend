"""Modules of a structured course (sql/033).

A course is free-flowing unless its instructor makes it structured. Modules are
never locked: they decide what the tutor teaches from, not what a student may
open.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException

from app.db.supabase import get_supabase

logger = logging.getLogger(__name__)

MIGRATION_HINT = "Modules need database migration 033 (sql/033_course_modules.sql)."
MAX_MODULES = 60


def list_modules(course_id: str) -> list[dict]:
    """The course's modules in teaching order, whether or not it is structured."""
    return (
        get_supabase().table("course_modules").select("id, title, position")
        .eq("course_id", course_id).order("position").order("created_at").execute().data or []
    )


def modules_for_student(course_id: str) -> list[dict]:
    """What a student may choose from: nothing on a free-flowing course."""
    try:
        course = get_supabase().table("courses").select("is_structured").eq("id", course_id).execute().data
        return list_modules(course_id) if course and course[0].get("is_structured") else []
    except Exception as exc:  # noqa: BLE001 — sql/033 not applied: every course is free-flowing
        logger.debug("Modules unavailable for course=%s: %s", course_id, exc)
        return []


def add_modules(course_id: str, count: int = 1, title: str | None = None) -> list[dict]:
    existing = list_modules(course_id)
    if len(existing) + count > MAX_MODULES:
        raise HTTPException(status_code=400, detail=f"A course can have at most {MAX_MODULES} modules.")
    start = max((m["position"] for m in existing), default=0)
    get_supabase().table("course_modules").insert([
        {"course_id": course_id, "position": start + n,
         "title": title or f"Module {len(existing) + n}"}
        for n in range(1, count + 1)
    ]).execute()
    return list_modules(course_id)


def require_module(course_id: str, module_id: str) -> None:
    """400 unless the module is on this course: the foreign key alone would
    accept another course's module."""
    if module_id not in {m["id"] for m in list_modules(course_id)}:
        raise HTTPException(status_code=400, detail="That module is not on this course.")
