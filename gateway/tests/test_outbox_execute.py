# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for outbox.execute.execute_pending."""

from __future__ import annotations

from memaix_gateway.outbox.execute import execute_pending


def test_execute_pending_calls_tool_with_confirmed_true():
    calls = []

    def fake_email_send(acl, user, project, **kwargs):
        calls.append((acl, user, project, kwargs))
        return {"status": "sent"}

    action = {
        "memaix_user": "alice", "project": "proj", "tool": "email_send",
        "args": {"to": "x@y.com", "subject": "s", "body": "b", "cc": None},
    }
    result = execute_pending("acl-stub", action, tools={"email_send": fake_email_send})
    assert result == {"status": "sent"}
    acl, user, project, kwargs = calls[0]
    assert (acl, user, project) == ("acl-stub", "alice", "proj")
    assert kwargs["_confirmed"] is True
    assert kwargs["to"] == "x@y.com"


def test_execute_pending_catches_exception():
    def failing(acl, user, project, **kwargs):
        raise RuntimeError("smtp down")

    action = {"memaix_user": "alice", "project": "proj", "tool": "email_send", "args": {}}
    result = execute_pending("acl-stub", action, tools={"email_send": failing})
    assert result == {"error": "the action failed unexpectedly (RuntimeError)"}  # never the exception's own text


def test_execute_pending_unknown_tool_returns_error():
    action = {"memaix_user": "alice", "project": "proj", "tool": "mystery_tool", "args": {}}
    result = execute_pending("acl-stub", action, tools={})
    assert "error" in result


def test_execute_pending_default_dispatch_covers_gated_tools():
    from memaix_gateway.outbox.execute import _default_dispatch

    dispatch = _default_dispatch()
    assert set(dispatch) == {
        "email_send", "calendar_create", "calendar_update",
        "project_member_set", "user_invite", "user_reset_link", "trash_purge", "file_store_switch",
    }


def test_redact_links_strips_signin_urls_and_marks_it():
    from memaix_gateway.outbox.execute import redact_links

    out = redact_links({"user": "n", "invite_url": "u1", "reset_url": "u2"})
    assert out == {"user": "n", "link_shown_once": True}


def test_redact_links_leaves_other_results_untouched():
    from memaix_gateway.outbox.execute import redact_links

    assert redact_links({"status": "sent"}) == {"status": "sent"}
    assert redact_links({"error": "x"}) == {"error": "x"}


def test_an_unexpected_exception_is_reported_as_a_class_name_never_its_text():
    from memaix_gateway.outbox.execute import execute_pending

    def boom(*a, **k):
        raise RuntimeError("secret https://nc.example/remote.php/dav/files/memaix-p/ pw")

    out = execute_pending(None, {"tool": "x", "memaix_user": "u", "project": "p", "args": {}}, tools={"x": boom})
    assert "secret" not in out["error"] and "nc.example" not in out["error"]
    assert "RuntimeError" in out["error"]


def test_the_fixed_texts_of_known_refusals_still_reach_the_caller():
    from memaix_gateway.outbox.execute import execute_pending

    def refuse(*a, **k):
        raise ValueError("the request has expired or is not valid: ask again")

    out = execute_pending(None, {"tool": "x", "memaix_user": "u", "project": "p", "args": {}}, tools={"x": refuse})
    assert out == {"error": "the request has expired or is not valid: ask again"}
