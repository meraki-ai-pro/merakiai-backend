"""Modules of a structured course: add, rename, reorder, delete."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from app.ai.rag.visibility import invalidate as invalidate_visibility
from app.core import audit, course_modules
from app.core.auth import assert_course_owner, lecturer_guard
from app.db.supabase import get_supabase

router = APIRouter(prefix="/courses/{course_id}/modules", tags=["Instructor – Modules"])

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ModulesAdd(BaseModel):
    # Either one named module, or several called "Module 1", "Module 2"…
    title: Title | None = None
    count: int = Field(1, ge=1, le=course_modules.MAX_MODULES)


class ModuleRename(BaseModel):
    title: Title


class ModuleOrder(BaseModel):
    module_ids: list[UUID] = Field(..., max_length=course_modules.MAX_MODULES)


def _one(course_id: str, module_id: UUID) -> dict:
    found = next((m for m in course_modules.list_modules(course_id) if m["id"] == str(module_id)), None)
    if not found:
        raise HTTPException(status_code=404, detail="Module not found")
    return found


@router.get("")
def list_course_modules(course_id: str, user=Depends(lecturer_guard)):
    assert_course_owner(user, course_id)
    try:
        return {"modules": course_modules.list_modules(course_id)}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=course_modules.MIGRATION_HINT) from exc


@router.post("")
def add_course_modules(course_id: str, payload: ModulesAdd, request: Request, user=Depends(lecturer_guard)):
    assert_course_owner(user, course_id)
    count = 1 if payload.title else payload.count
    modules = course_modules.add_modules(course_id, count, payload.title)
    audit.record(
        actor=user, action="module.create", resource_type="course_module",
        resource_id=course_id, course_id=course_id,
        new_values={"count": count, "title": payload.title}, request=request,
    )
    return {"modules": modules}


@router.put("/order")
def order_course_modules(course_id: str, payload: ModuleOrder, request: Request, user=Depends(lecturer_guard)):
    assert_course_owner(user, course_id)
    current = {m["id"]: m["position"] for m in course_modules.list_modules(course_id)}
    wanted = [str(m) for m in payload.module_ids]
    if sorted(wanted) != sorted(current):
        raise HTTPException(status_code=409, detail="The modules changed. Refresh and try again.")
    sb = get_supabase()
    for position, module_id in enumerate(wanted, start=1):
        if current[module_id] != position:
            sb.table("course_modules").update({"position": position}).eq("id", module_id).execute()
    audit.record(
        actor=user, action="module.reorder", resource_type="course_module",
        resource_id=course_id, course_id=course_id, new_values={"order": wanted}, request=request,
    )
    return {"modules": course_modules.list_modules(course_id)}


@router.patch("/{module_id}")
def rename_course_module(
    course_id: str, module_id: UUID, payload: ModuleRename, request: Request, user=Depends(lecturer_guard)
):
    assert_course_owner(user, course_id)
    before = _one(course_id, module_id)
    get_supabase().table("course_modules").update({"title": payload.title}).eq("id", str(module_id)).execute()
    audit.record(
        actor=user, action="module.rename", resource_type="course_module",
        resource_id=str(module_id), course_id=course_id,
        old_values={"title": before["title"]}, new_values={"title": payload.title}, request=request,
    )
    return {"modules": course_modules.list_modules(course_id)}


@router.delete("/{module_id}")
def delete_course_module(course_id: str, module_id: UUID, request: Request, user=Depends(lecturer_guard)):
    """The module's files, assessments and chats stay on the course (sql/033)."""
    assert_course_owner(user, course_id)
    before = _one(course_id, module_id)
    try:
        get_supabase().table("course_modules").delete().eq("id", str(module_id)).execute()
    except Exception as exc:
        course_modules.refuse_if_self_tested(exc, "this module's")
        raise
    invalidate_visibility(course_id)
    audit.record(
        actor=user, action="module.delete", resource_type="course_module",
        resource_id=str(module_id), course_id=course_id,
        old_values={"title": before["title"]}, request=request,
    )
    return {"modules": course_modules.list_modules(course_id)}
