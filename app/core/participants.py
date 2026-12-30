"""Study participants: known by an ID such as P001, never by name or email.

A participant is an ordinary student account whose address is made from the ID.
``.invalid`` is reserved (RFC 2606), so nothing can ever be mailed to it.
"""

from __future__ import annotations

import re

_DOMAIN = "@participants.invalid"
ID_PATTERN = re.compile(r"[A-Za-z]{1,6}[0-9]{3,4}")


def participant_address(pid: str) -> str:
    return pid.strip().lower() + _DOMAIN


def participant_id(email: str | None) -> str | None:
    """The ID behind an address, or None for anyone who is not a participant."""
    local, at, domain = (email or "").lower().partition("@")
    return local.upper() if at + domain == _DOMAIN and ID_PATTERN.fullmatch(local) else None


def display_profile(row: dict) -> dict:
    """A users row as instructors may see it: for a participant, the ID in
    place of the name, and no address. Anyone else is unchanged."""
    pid = participant_id(row.get("email"))
    return {**row, "participant_id": pid, "first_name": pid, "last_name": None, "email": None} if pid else row
