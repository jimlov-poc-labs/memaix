# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dispatch a queued action to the real tool once it has been approved."""

from __future__ import annotations

from typing import Callable


def _default_dispatch() -> dict[str, Callable]:
    # Imported lazily to avoid a circular import: tools.email/tools.calendar
    # import outbox.policy/outbox.queue/outbox.preview at module scope, so
    # outbox.execute must only import them back inside a function.
    from .. import server as t_server  # the executor needs the trash store and the storage backends the server builds
    from ..tools import access as t_access
    from ..tools import calendar as t_calendar
    from ..tools import email as t_email

    return {
        "trash_purge": t_server._execute_trash_purge,
        "file_store_switch": t_server._execute_file_store_switch,
        "email_send": t_email.email_send,
        "calendar_create": t_calendar.calendar_create,
        "calendar_update": t_calendar.calendar_update,
        "project_member_set": t_access.project_member_set,
        "user_invite": t_access.user_invite,
        "user_reset_link": t_access.user_reset_link,
    }


# Tools whose executor needs to know WHO approved (not who queued): the approver and the action's expiry are
# passed as _approved_by/_expires_at/_created_at from the claimed row (decided_by, expires_at, created_at).
_APPROVER_AWARE = frozenset({"trash_purge", "file_store_switch"})

_LINK_KEYS = ("invite_url", "reset_url")


def redact_links(result: dict) -> dict:
    """The copy of `result` that may be stored: one-time sign-in links are
    shown to the approver in the approve response and never persisted."""
    stored = {k: v for k, v in result.items() if k not in _LINK_KEYS}
    if len(stored) != len(result):
        stored["link_shown_once"] = True
    return stored


def _error_text(exc: Exception) -> str:
    """The text of a refusal WE wrote (any exception class defined in this package, AccessError and AccessDenied
    included, or a plain ValueError/PermissionError), else a fixed text with the class name only: a library error (a
    ValueError subclass such as requests.InvalidURL or pydantic's ValidationError) names the URL or the input."""
    kind = type(exc)
    if kind in (ValueError, PermissionError) or kind.__module__.startswith("memaix_gateway"):
        return str(exc)
    return f"the action failed unexpectedly ({kind.__name__})"


def execute_pending(acl, action: dict, *, tools: dict[str, Callable] | None = None) -> dict:
    """Run the tool behind a queued action with `_confirmed=True`.

    Returns the tool's result on success. On failure, returns
    {"error": str(exc)} — the caller (outbox_approve in server.py) is
    responsible for persisting the resulting status via ActionQueue.record_result.
    """
    dispatch = tools if tools is not None else _default_dispatch()
    tool_name = action["tool"]
    fn = dispatch.get(tool_name)
    if fn is None:
        return {"error": f"no executor registered for tool: {tool_name!r}"}

    extra = (
        {
            "_approved_by": action.get("decided_by"), "_expires_at": action.get("expires_at"), "_created_at": action.get("created_at"),
        }
        if tool_name in _APPROVER_AWARE else {}
    )
    try:
        return fn(
            acl,
            action["memaix_user"],
            action["project"],
            **action["args"],
            **extra,
            _confirmed=True,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to caller as a result dict
        return {"error": _error_text(exc)}

