from __future__ import annotations

import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, EmailStr, Field

from app.core import audit
from app.core.auth import admin_guard, require_mfa_if_enrolled
from app.core.enrolment import generate_invite_code
from app.core.participants import participant_address, participant_id
from app.db.supabase import get_supabase

logger = logging.getLogger(__name__)

# Characters that have special meaning in PostgREST filter strings.
# Stripping them prevents filter-injection through the search parameter.
_POSTGREST_METACHAR_RE = re.compile(r"[,.()\[\]{}]")

router = APIRouter(prefix="/users", tags=["Admin – Users"])

# Supabase Auth has no "ban forever"; a century is the conventional stand-in.
from app.core.lifecycle import BAN_FOREVER as _BAN_FOREVER  # noqa: E402

# Ordering is for display and coarse comparison only. 'lecturer' is not
# "more than a student" in an authority sense — it is a different capability
# set, scoped to owned courses — so assignment rules live in _ASSIGNABLE_BY
# rather than being derived from these numbers.
_ROLE_HIERARCHY = {"user": 0, "lecturer": 1, "admin": 2, "super_admin": 3}

# Roles that confer platform-wide authority.
_PRIVILEGED_ROLES = frozenset({"admin", "super_admin"})

# Who may hand out which role (Roadmap §B.1: only super_admin promotes to
# admin/super_admin — previously an admin could mint another admin).
_ASSIGNABLE_BY = {
    "admin": frozenset({"user", "lecturer"}),
    "super_admin": frozenset({"user", "lecturer", "admin", "super_admin"}),
}


class RoleUpdatePayload(BaseModel):
    role: str


class UserCreatePayload(BaseModel):
    email: EmailStr
    # Set by the super admin and shared with the person, who can change it from
    # their account page. An invite email would depend on Supabase SMTP, which
    # this deployment does not rely on for anything else.
    password: str = Field(..., min_length=8, max_length=128)
    role: str = "user"
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    university_name: str = Field("", max_length=200)
    region: str = Field("", max_length=100)
    country: str = Field("", max_length=100)


class ParticipantsPayload(BaseModel):
    course_id: str
    prefix: str = Field(..., pattern=r"^[A-Za-z]{1,6}$")
    count: int = Field(..., ge=1, le=50)


class UserUpdatePayload(BaseModel):
    """Every field optional: only what is sent changes."""
    email: EmailStr | None = None
    password: str | None = Field(None, min_length=8, max_length=128)
    first_name: str | None = Field(None, min_length=1, max_length=100)
    last_name: str | None = Field(None, min_length=1, max_length=100)
    university_name: str | None = Field(None, max_length=200)
    region: str | None = Field(None, max_length=100)
    country: str | None = Field(None, max_length=100)


def _require_super_admin(user: dict, action: str) -> None:
    if user["role"] != "super_admin":
        raise HTTPException(status_code=403, detail=f"Only super admins can {action}")


@router.get("")
def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    role: str | None = None,
    search: str | None = None,
    include_deleted: bool = False,
    _user=Depends(admin_guard),
):
    sb = get_supabase()
    offset = (page - 1) * page_size

    def _query(columns: str, filter_deleted: bool):
        q = sb.table("users").select(columns, count="exact")
        if role:
            q = q.eq("role", role)
        if filter_deleted:
            q = q.is_("deleted_at", "null")
        if search:
            # H-5: strip PostgREST metacharacters and cap length before interpolating
            # into the filter string to prevent filter-tree injection.
            safe_search = _POSTGREST_METACHAR_RE.sub("", search)[:100]
            q = q.or_(
                f"email.ilike.%{safe_search}%,"
                f"first_name.ilike.%{safe_search}%,"
                f"last_name.ilike.%{safe_search}%"
            )
        return q.order("created_at", desc=True).range(offset, offset + page_size - 1).execute()

    columns = "id, email, role, first_name, last_name, university_name, region, country, created_at"
    try:
        res = _query(columns + ", deleted_at", filter_deleted=not include_deleted)
    except Exception:
        # sql/016 not applied: nobody can have been soft-deleted yet.
        res = _query(columns, filter_deleted=False)

    return {
        "users": res.data or [],
        "total": res.count or 0,
        "page": page,
        "page_size": page_size,
    }


@router.get("/{user_id}")
async def get_user_detail(user_id: str, _user=Depends(admin_guard)):
    # Fetch profile first — no point running the parallel queries if user not found
    profile = await asyncio.to_thread(
        lambda: get_supabase().table("users").select("*").eq("id", user_id).single().execute().data
    )
    if not profile:
        raise HTTPException(status_code=404, detail="User not found")

    # M-14: run all 5 independent follow-up queries concurrently instead of sequentially
    (sessions_res, conversations_res, reviews_res, logins_res, feedback_res) = await asyncio.gather(
        asyncio.to_thread(lambda: get_supabase().table("sessions").select("id", count="exact").eq("user_id", user_id).limit(0).execute()),
        asyncio.to_thread(lambda: get_supabase().table("conversations").select("id", count="exact").eq("user_id", user_id).limit(0).execute()),
        asyncio.to_thread(lambda: get_supabase().table("review_summaries").select("overall_score").eq("user_id", user_id).limit(500).execute()),
        asyncio.to_thread(lambda: get_supabase().table("platform_sessions").select("login_at").eq("user_id", user_id).order("login_at", desc=True).limit(1).execute()),
        asyncio.to_thread(lambda: get_supabase().table("user_feedback").select("feedback_type, message, created_at").eq("user_id", user_id).order("created_at", desc=True).limit(50).execute()),
    )

    scores    = [r["overall_score"] for r in (reviews_res.data or []) if r["overall_score"] is not None]
    avg_score = round(sum(scores) / len(scores), 2) if scores else None

    return {
        "profile": profile,
        "stats": {
            "total_sessions":      sessions_res.count or 0,
            "total_conversations": conversations_res.count or 0,
            "total_reviews":       len(reviews_res.data or []),
            "avg_review_score":    avg_score,
            "last_login":          logins_res.data[0]["login_at"] if logins_res.data else None,
        },
        "recent_feedback": feedback_res.data or [],
    }


@router.patch("/{user_id}/role")
def update_user_role(
    user_id: str,
    payload: RoleUpdatePayload,
    user=Depends(admin_guard),
    _mfa=Depends(require_mfa_if_enrolled),
):
    new_role = payload.role
    if new_role not in _ROLE_HIERARCHY:
        raise HTTPException(status_code=400, detail=f"Invalid role: {new_role!r}")

    # Prevent self-demotion
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="Cannot change your own role")

    sb = get_supabase()

    current = sb.table("users").select("role").eq("id", user_id).execute().data
    if not current:
        raise HTTPException(status_code=404, detail="User not found")
    current_role = current[0]["role"]

    # Admin rights are super-admin territory in BOTH directions — granting them
    # and taking them away. Checking only the target role would let an admin
    # demote a super_admin, which is an escalation by removal.
    touches_admin = _PRIVILEGED_ROLES & {new_role, current_role}
    if touches_admin and user["role"] != "super_admin":
        raise HTTPException(
            status_code=403,
            detail="Only a super admin may grant or revoke admin roles",
        )

    if new_role not in _ASSIGNABLE_BY.get(user["role"], frozenset()):
        raise HTTPException(status_code=403, detail=f"You may not assign the role {new_role!r}")

    res = sb.table("users").update({"role": new_role}).eq("id", user_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="User not found")
    return {"status": "ok", "user_id": user_id, "new_role": new_role}


@router.post("")
def create_user(
    payload: UserCreatePayload,
    request: Request,
    user=Depends(admin_guard),
    _mfa=Depends(require_mfa_if_enrolled),
):
    """Create a student, lecturer or admin account, ready to sign in."""
    _require_super_admin(user, "create accounts")
    if payload.role not in _ROLE_HIERARCHY:
        raise HTTPException(status_code=400, detail=f"Invalid role: {payload.role!r}")

    sb = get_supabase()
    profile = {
        "first_name": payload.first_name.strip(),
        "last_name": payload.last_name.strip(),
        "university_name": payload.university_name.strip(),
        "region": payload.region.strip(),
        "country": payload.country.strip(),
    }
    user_id = _create_sign_in(sb, payload.email, payload.password, profile)
    _save_profile(sb, user_id, {**profile, "email": payload.email, "role": payload.role})

    # Same as signup: a class list imported before this account existed has
    # invitations waiting on the address.
    try:
        sb.rpc("accept_enrolment_invitations", {"p_user_id": user_id, "p_email": payload.email}).execute()
    except Exception:  # noqa: BLE001 — sql/013 may not be applied
        pass

    audit.record(
        actor=user, action="user.create", resource_type="user", resource_id=user_id,
        new_values={"email": payload.email, "role": payload.role}, request=request,
    )
    return {"status": "ok", "user_id": user_id, "email": payload.email, "role": payload.role}


def _create_sign_in(sb, email: str, password: str, profile: dict) -> str:
    try:
        return sb.auth.admin.create_user({
            "email": email,
            "password": password,
            # The super admin vouches for the address; no confirmation email.
            "email_confirm": True,
            "user_metadata": {"first_name": profile["first_name"], "last_name": profile["last_name"]},
        }).user.id
    except Exception as exc:  # noqa: BLE001
        message = str(exc).lower()
        if "already" in message or "registered" in message or "exists" in message:
            raise HTTPException(status_code=409, detail="An account with this email already exists")
        raise HTTPException(status_code=400, detail="Could not create the account") from exc


def _save_profile(sb, user_id: str, row: dict) -> None:
    # The auth trigger normally creates the profile row; fill it in. Without
    # the trigger, insert it — users requires an active avatar, which signup
    # otherwise assigns on first sign-in.
    if not sb.table("users").update(row).eq("id", user_id).execute().data:
        bundles = sb.table("avatar_voice_bundles").select("avatar_id, is_active").execute().data or []
        avatar = next((b["avatar_id"] for b in bundles if b.get("is_active")), None)
        sb.table("users").insert({**row, "id": user_id, "avatar_id": avatar}).execute()


@router.post("/participants")
def create_participants(
    payload: ParticipantsPayload,
    request: Request,
    user=Depends(admin_guard),
    _mfa=Depends(require_mfa_if_enrolled),
):
    """Issue Participant IDs on a course. The reply is the only place the
    passwords ever appear; a lost one is reset like any other account's."""
    _require_super_admin(user, "create participants")
    sb = get_supabase()
    if not sb.table("courses").select("id").eq("id", payload.course_id).limit(1).execute().data:
        raise HTTPException(status_code=404, detail="Course not found")

    prefix = payload.prefix.upper()
    # Deleted accounts count too, so an ID never comes to mean a second person.
    # Newest first: the highest number is always among the latest.
    rows = (sb.table("users").select("email").like("email", participant_address(prefix + "%"))
            .order("created_at", desc=True).limit(1000).execute().data or [])
    taken = [int(pid[len(prefix):]) for r in rows
             if (pid := participant_id(r["email"])) and pid.rstrip("0123456789") == prefix]
    first = max(taken, default=0) + 1
    if first + payload.count - 1 > 9999:
        raise HTTPException(status_code=400, detail=f"Not enough numbers left for {prefix}. Use another prefix.")

    # A few at a time: fifty in a row could outlast the browser's patience, and
    # the passwords would be lost with the reply.
    with ThreadPoolExecutor(max_workers=5) as pool:
        made = list(pool.map(lambda n: _create_participant(f"{prefix}{n:03d}", payload.course_id),
                             range(first, first + payload.count)))
    created = [m for m in made if m["password"]]
    failed = [m["participant_id"] for m in made if not m["password"]]
    audit.record(
        actor=user, action="participants.create", resource_type="course", resource_id=payload.course_id,
        course_id=payload.course_id,
        new_values={"participant_ids": [c["participant_id"] for c in created], "failed": failed}, request=request,
    )
    return {"created": created, "failed": failed}


def _create_participant(pid: str, course_id: str) -> dict:
    """One enrolled account, or, with ``password`` None, nothing left behind."""
    sb = get_supabase()  # one client per thread
    password = generate_invite_code(10)
    profile = {"first_name": pid, "last_name": "", "university_name": "", "region": "", "country": ""}
    try:
        user_id = _create_sign_in(sb, participant_address(pid), password, profile)
    except HTTPException as exc:
        logger.warning("Participant %s not created: %s", pid, exc.detail)
        return {"participant_id": pid, "password": None}
    try:
        _save_profile(sb, user_id, {**profile, "email": participant_address(pid), "role": "user"})
        sb.table("enrolments").insert({"course_id": course_id, "student_id": user_id, "status": "active"}).execute()
    except Exception:  # noqa: BLE001
        logger.exception("Participant %s could not be enrolled; removing the account", pid)
        try:
            sb.auth.admin.delete_user(user_id)
        except Exception:  # noqa: BLE001
            logger.exception("Participant %s could not be removed either", pid)
        password = None
    return {"participant_id": pid, "password": password}


@router.patch("/{user_id}")
def update_user(
    user_id: str,
    payload: UserUpdatePayload,
    request: Request,
    user=Depends(admin_guard),
    _mfa=Depends(require_mfa_if_enrolled),
):
    """Edit an account's details, email or password. Role has its own endpoint."""
    _require_super_admin(user, "edit accounts")
    sb = get_supabase()
    target = _load_target(sb, user_id)

    changes = payload.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to update")

    auth_changes = {k: changes.pop(k) for k in ("email", "password") if k in changes}
    if auth_changes:
        try:
            sb.auth.admin.update_user_by_id(user_id, auth_changes)
        except Exception as exc:  # noqa: BLE001
            if "email" in auth_changes and "already" in str(exc).lower():
                raise HTTPException(status_code=409, detail="That email is already in use") from exc
            raise HTTPException(status_code=400, detail="Could not update sign-in details") from exc
    if "email" in auth_changes:
        changes["email"] = auth_changes["email"]
    if changes:
        sb.table("users").update(changes).eq("id", user_id).execute()

    audit.record(
        actor=user, action="user.update", resource_type="user", resource_id=user_id,
        old_values={"email": target.get("email")},
        # Never the password itself — only that it was reset.
        new_values={**changes, **({"password": "reset"} if "password" in auth_changes else {})},
        request=request,
    )
    return {"status": "ok", "user_id": user_id}


def _load_target(sb, user_id: str) -> dict:
    rows = sb.table("users").select("id, role, email, deleted_at").eq("id", user_id).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")
    return rows[0]


@router.delete("/{user_id}")
def soft_delete_user(
    user_id: str,
    request: Request,
    user=Depends(admin_guard),
    _mfa=Depends(require_mfa_if_enrolled),
):
    """Remove an account without destroying it.

    The profile, sessions, attempts and feedback all stay, so research data and
    audit history survive and the account can be restored. What stops the
    person is the auth ban: Supabase refuses their sign-in and token refresh,
    so an access token already issued lapses within the hour.

    This replaced a hard delete of the auth user, which cascaded through
    public.users and took everything the account had ever produced with it.
    """
    if user["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="Only super admins can delete users")
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")

    sb = get_supabase()
    target = _load_target(sb, user_id)
    if target["role"] == "super_admin":
        # Otherwise two super admins can lock each other out; demote first.
        raise HTTPException(
            status_code=400, detail="Demote a super admin before deleting their account"
        )
    if target.get("deleted_at"):
        return {"status": "ok", "user_id": user_id, "deleted_at": target["deleted_at"]}

    # Ban first: if it fails, nothing has changed and the admin can retry.
    # The reverse order would show "deleted" for someone who can still sign in.
    sb.auth.admin.update_user_by_id(user_id, {"ban_duration": _BAN_FOREVER})

    deleted_at = datetime.now(timezone.utc).isoformat()
    sb.table("users").update({"deleted_at": deleted_at, "deleted_by": user["id"]}).eq(
        "id", user_id
    ).execute()

    audit.record(
        actor=user, action="user.soft_delete", resource_type="user", resource_id=user_id,
        old_values={"email": target.get("email"), "role": target.get("role")},
        request=request,
    )
    return {"status": "ok", "user_id": user_id, "deleted_at": deleted_at}


@router.post("/{user_id}/restore")
def restore_user(
    user_id: str,
    request: Request,
    user=Depends(admin_guard),
    _mfa=Depends(require_mfa_if_enrolled),
):
    if user["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="Only super admins can restore users")

    sb = get_supabase()
    _load_target(sb, user_id)

    sb.auth.admin.update_user_by_id(user_id, {"ban_duration": "none"})
    sb.table("users").update({"deleted_at": None, "deleted_by": None}).eq("id", user_id).execute()

    audit.record(
        actor=user, action="user.restore", resource_type="user", resource_id=user_id,
        request=request,
    )
    return {"status": "ok", "user_id": user_id}
