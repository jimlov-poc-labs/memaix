# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_write / nc_files_write / nc_files_write_binary through the file store router (PR 4).

(1) Gate off, or on without the project's marker: every write tool is what it was, argument for argument,
and the new arguments (create_only, if_match) are refused rather than ignored. (2) Gate on and the project
active: the router picks the layer, protection and size come before the call, the policy hook runs, a write is
sent once, and the read cache is dropped in every outcome."""

# ruff: noqa: F811, F401
from __future__ import annotations

import base64

import pytest
import requests

from memaix_gateway import file_store, server
from memaix_gateway import file_store_cache as cache_mod
from memaix_gateway.acl import AccessDenied
from memaix_gateway.file_events import FileEventStore
from memaix_gateway.tools import files as t_files
from memaix_gateway.tools import files_routed
from memaix_gateway.tools import nc_files as t_nc
from tests.test_file_store_read_paths import (
    ACTIVE,
    ETAG1,
    GATE_OFF_STATES,
    GATE_ON,
    env,
    on,
)


@pytest.fixture(autouse=True)
def _clean_hooks():
    file_store.clear_policy_hooks()
    yield
    file_store.clear_policy_hooks()


def _writes(env):
    return [c for c in env.backend.calls if c[0] in ("write", "write_binary")]


# ------------------------------------------------------------------ gate off: unchanged


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_files_write_is_the_legacy_write(env, state):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)
    for path in ("docs/new.md", "docs/v.md", "memory/n.md", "decisions/x-approved.md", "../x", "a\\b", 7):
        server._rate_limiter._windows.clear()
        try:
            expected = ("ok", t_files.write_file(env.acl, "alice", "proj", path, "body"))
        except Exception as exc:  # noqa: BLE001
            expected = ("err", type(exc), str(exc))
        for leftover in env.vault.rglob("*"):
            if leftover.name in ("new.md", "n.md", "x-approved.md"):
                leftover.unlink()
        try:
            got = ("ok", server.files_write("proj", path, "body"))
        except Exception as exc:  # noqa: BLE001
            got = ("err", type(exc), str(exc))
        assert got == expected
    assert env.backend.calls == []


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_refuses_the_new_arguments_instead_of_ignoring_them(env, state):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)
    with pytest.raises(ValueError, match="need a project on the Nextcloud file store"):
        server.files_write("proj", "docs/new.md", "x", create_only=True)
    with pytest.raises(ValueError, match="need a project on the Nextcloud file store"):
        server.files_write("proj", "docs/new.md", "x", if_match=ETAG1)
    with pytest.raises(ValueError, match="need a project on the Nextcloud file store"):
        server.nc_files_write("proj", "docs/new.md", "x", if_match=ETAG1)
    assert not (env.vault / "docs" / "new.md").exists()
    assert env.backend.calls == []


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_nc_files_write_is_the_legacy_call(env, state):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)
    assert server.nc_files_write("proj", "docs/n.md", "hi") == "ok: docs/n.md"
    assert env.backend.calls == [("write", "docs/n.md")]
    assert env.backend.write_kwargs == [{"create_only": False, "if_match": None}]
    env.backend.calls.clear()
    with pytest.raises(ValueError, match="already exists"):
        server.nc_files_write("proj", "docs/n.md", "again", create_only=True)


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_never_touches_the_router_the_hook_or_the_cache(env, monkeypatch, state):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)

    def boom(*_a, **_k):
        raise AssertionError("router, hook or cache used with the gate off")

    monkeypatch.setattr(file_store, "route", boom)
    monkeypatch.setattr(file_store, "check_policy", boom)
    monkeypatch.setattr(files_routed, "NcStore", boom)
    monkeypatch.setattr(cache_mod.DEFAULT_CACHE, "invalidate", boom)
    try:
        server.files_write("proj", "docs/new.md", "x")  # a flagged project keeps its old "use nc_files_write" guard
    except ValueError as exc:
        assert "use nc_files_write" in str(exc)
    server.nc_files_write("proj", "docs/n.md", "x")
    server.nc_files_write_binary("proj", "docs/n.txt", "aGk=")
    assert [c[0] for c in env.backend.calls] == ["write", "write_binary"]


@pytest.mark.parametrize("gate", ["true", 1, "yes", [], {}])
def test_a_gate_that_is_not_exactly_true_is_the_legacy_path(env, gate):
    env.cfg["file_store_routing"] = gate
    env.mark(**ACTIVE)
    with pytest.raises(ValueError, match="use nc_files_write"):  # the old guard of a flagged project, as before
        server.files_write("proj", "docs/g.md", "x")
    assert server.files_write("proj", "memory/g.md", "x") == "ok: memory/g.md"
    assert server.nc_files_write("proj", "docs/g.md", "x") == "ok: docs/g.md"
    assert env.backend.calls == [("write", "docs/g.md")]


def test_unreadable_config_is_the_legacy_path(env, monkeypatch):
    import memaix_gateway.config as config_mod

    def broken():
        raise OSError("unreadable")

    monkeypatch.setattr(config_mod, "load", broken)
    env.mark(**ACTIVE)
    assert server.files_write("proj", "memory/g.md", "x") == "ok: memory/g.md"
    assert env.backend.calls == []


def test_flagged_but_inactive_project_still_gets_the_old_guard_text(env):
    env.cfg.update(GATE_ON)
    env.mark(single_file_store=True)
    with pytest.raises(ValueError, match="use nc_files_write"):
        server.files_write("proj", "docs/new.md", "x")
    assert env.backend.calls == []


def test_reader_is_refused_by_the_acl_first(env, monkeypatch):
    env.cfg.update(GATE_ON)
    env.mark(**ACTIVE)
    monkeypatch.setenv("MEMAIX_USER", "bob")
    for call in (
        lambda: server.files_write("proj", "docs/new.md", "x"),
        lambda: server.nc_files_write("proj", "docs/new.md", "x"),
        lambda: server.nc_files_write_binary("proj", "docs/n.txt", "aGk="),
    ):
        with pytest.raises(AccessDenied):
            call()
    assert env.backend.calls == []


# ------------------------------------------------------------------ routed: Nextcloud


def test_files_write_goes_to_nextcloud_once(on):
    assert server.files_write("proj", "docs/new.md", "hello") == "ok: docs/new.md"
    assert _writes(on) == [("write", "docs/new.md")]
    assert on.backend.write_kwargs == [{"create_only": False, "if_match": None}]
    assert not (on.vault / "docs" / "new.md").exists()


def test_nc_files_write_routed_goes_to_nextcloud_with_its_own_defaults(on):
    assert server.nc_files_write("proj", "docs/new.md", "hello") == "ok: docs/new.md"
    assert on.backend.write_kwargs == [{"create_only": False, "if_match": None}]


def test_create_only_sends_if_none_match_and_an_existing_file_is_refused(on):
    with pytest.raises(ValueError, match="^already exists$"):
        server.files_write("proj", "docs/a.md", "x", create_only=True)
    assert on.backend.write_kwargs == [{"create_only": True, "if_match": None}]
    assert on.backend.files["docs/a.md"] == "alpha line"


def test_if_match_is_passed_verbatim_and_a_changed_file_is_refused(on):
    server.files_write("proj", "docs/a.md", "new", if_match=ETAG1)
    assert on.backend.write_kwargs[-1] == {"create_only": False, "if_match": ETAG1}
    assert on.backend.files["docs/a.md"] == "new"
    with pytest.raises(ValueError, match="changed since you read it"):
        server.files_write("proj", "docs/a.md", "newer", if_match=ETAG1)  # the etag is now "etag-2"
    assert on.backend.files["docs/a.md"] == "new"


@pytest.mark.parametrize("bad", ["", "  ", "*", '"x"\ny', "a" * 300, 5, ["x"], b"x"])
def test_an_if_match_that_is_not_a_clean_etag_is_refused_before_any_call(on, bad):
    with pytest.raises(ValueError, match="invalid argument"):
        server.files_write("proj", "docs/a.md", "x", if_match=bad)
    assert on.backend.calls == []


def test_create_only_with_if_match_is_refused(on):
    with pytest.raises(ValueError, match="invalid argument"):
        server.files_write("proj", "docs/a.md", "x", create_only=True, if_match=ETAG1)
    assert on.backend.calls == []


@pytest.mark.parametrize("bad", ["yes", 1, None, "false"])
def test_create_only_and_protected_must_be_real_booleans(on, bad):
    with pytest.raises(ValueError, match="invalid argument"):
        server.files_write("proj", "docs/a.md", "x", create_only=bad)
    with pytest.raises(ValueError, match="invalid argument"):
        server.files_write("proj", "docs/a.md", "x", protected=bad)
    assert on.backend.calls == []


def test_a_protected_existing_file_needs_protected_true(on):
    on.backend.files["decisions/d-approved.md"] = "old"
    with pytest.raises(ValueError, match="protected"):
        server.files_write("proj", "decisions/d-approved.md", "new")
    assert on.backend.write_kwargs == [{"create_only": True, "if_match": None}]
    assert on.backend.files["decisions/d-approved.md"] == "old"
    server.files_write("proj", "decisions/d-approved.md", "new", protected=True)
    assert on.backend.write_kwargs[-1] == {"create_only": False, "if_match": None}
    assert on.backend.files["decisions/d-approved.md"] == "new"


def test_a_new_protected_file_is_created_without_protected(on):
    server.files_write("proj", "agent/new-draft-1.md", "x")
    assert on.backend.files["agent/new-draft-1.md"] == "x"


def test_if_match_on_a_protected_path_needs_protected_true(on):
    on.backend.files["decisions/d-approved.md"] = "old"
    with pytest.raises(ValueError, match="protected"):
        server.files_write("proj", "decisions/d-approved.md", "new", if_match=ETAG1)
    assert _writes(on) == []
    server.files_write("proj", "decisions/d-approved.md", "new", protected=True, if_match=ETAG1)
    assert on.backend.write_kwargs == [{"create_only": False, "if_match": ETAG1}]


def test_a_state_path_is_written_to_the_vault_by_its_owner_and_never_to_nextcloud(on):
    assert server.files_write("proj", "memory/n.md", "note") == "ok: memory/n.md"
    assert (on.vault / "memory" / "n.md").read_text() == "note"
    assert server.nc_files_write("proj", "memory/n2.md", "note") == "ok: memory/n2.md"
    assert (on.vault / "memory" / "n2.md").exists()
    assert on.backend.calls == []


def test_if_match_on_a_vault_path_is_refused_not_ignored(on):
    with pytest.raises(ValueError, match="not supported by this file store"):
        server.files_write("proj", "memory/n.md", "note", if_match=ETAG1)
    assert not (on.vault / "memory" / "n.md").exists()


def test_create_only_on_a_vault_path_refuses_an_existing_file(on):
    server.files_write("proj", "memory/c.md", "one", create_only=True)
    with pytest.raises(ValueError, match="already exists"):
        server.files_write("proj", "memory/c.md", "two", create_only=True)
    assert (on.vault / "memory" / "c.md").read_text() == "one"


@pytest.mark.parametrize("bad", ["Memory/x.md", "MEMORY~1/x.md", ".trash/x", "docs/.trash/x", "_system/x", "../x", "a\\b", "", "docs//x", "x\x00y"])
def test_lookalikes_reserved_and_unclean_paths_are_refused_without_any_call(on, bad):
    with pytest.raises(ValueError):
        server.files_write("proj", bad, "x")
    with pytest.raises(ValueError):
        server.nc_files_write("proj", bad, "x")
    assert on.backend.calls == []
    assert not any(p.name == "x" for p in on.vault.rglob("x"))


def test_a_non_string_path_or_content_is_refused(on):
    with pytest.raises(ValueError, match="^invalid path$"):
        server.files_write("proj", 7, "x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        server.files_write("proj", "docs/a.md", 7)  # type: ignore[arg-type]
    assert on.backend.calls == []


def test_oversized_text_is_refused_before_any_call(on):
    with pytest.raises(ValueError, match="^too large$"):
        server.files_write("proj", "docs/big.md", "x" * (file_store.MAX_WRITE_BYTES + 1))
    with pytest.raises(ValueError, match="^too large$"):
        server.nc_files_write("proj", "docs/big.md", "é" * file_store.MAX_WRITE_BYTES)  # counted in UTF-8 bytes
    assert on.backend.calls == []


def test_a_frozen_project_refuses_every_write_path_and_nothing_is_sent(on):
    on.mark(file_store_freeze=True)
    for call in (
        lambda: server.files_write("proj", "docs/new.md", "x"),
        lambda: server.files_write("proj", "memory/n.md", "x"),
        lambda: server.nc_files_write("proj", "docs/new.md", "x"),
        lambda: server.nc_files_write_binary("proj", "docs/n.txt", "aGk="),
    ):
        with pytest.raises(ValueError, match="frozen for maintenance"):
            call()
    assert on.backend.calls == []
    assert not (on.vault / "memory" / "n.md").exists()


def test_another_projects_markers_do_not_leak(on):
    on.mark("other", single_file_store=True)  # flagged, not active: old guard text
    with pytest.raises(ValueError, match="use nc_files_write"):
        server.files_write("other", "docs/new.md", "x")


# ------------------------------------------------------------------ unclear outcomes


def test_a_timeout_after_sending_is_uncertain_and_the_write_is_not_repeated(on):
    on.backend.write_error = requests.ReadTimeout("read timed out: https://nc.example.com/secret/path")
    with pytest.raises(ValueError) as ei:
        server.files_write("proj", "docs/a.md", "x")
    text = str(ei.value)
    assert text.startswith("uncertain: 'docs/a.md':")
    assert "://" not in text
    assert "memaix-proj" not in text
    assert len(_writes(on)) == 1


def test_an_unclear_outcome_still_drops_the_cache_of_the_path_and_its_folders(on):
    server.files_list("proj", "docs")
    server.files_stat("proj", "docs/a.md")
    server.files_stat("proj", "docs")
    on.backend.calls.clear()
    on.backend.write_error = requests.ReadTimeout("t")
    with pytest.raises(ValueError, match="^uncertain"):
        server.files_write("proj", "docs/a.md", "x")
    server.files_list("proj", "docs")
    server.files_stat("proj", "docs/a.md")
    server.files_stat("proj", "docs")
    refetched = {c for c in on.backend.calls if c[0] in ("list", "stat")}
    assert {("list", "docs"), ("stat", "docs/a.md"), ("stat", "docs")} <= refetched


def test_a_never_sent_failure_is_unavailable_and_one_call(on):
    on.backend.write_error = requests.ConnectTimeout("connect timed out")
    with pytest.raises(ValueError, match="^unavailable: 'docs/a.md': file storage unavailable$"):
        server.files_write("proj", "docs/a.md", "x")
    assert len(_writes(on)) == 1


def test_an_error_text_never_carries_a_url_or_an_account(on):
    on.backend.write_error = requests.ConnectionError("HTTPSConnectionPool(host='nc.example.com'): url /remote.php/dav/files/memaix-proj/x")
    with pytest.raises(ValueError) as ei:
        server.files_write("proj", "docs/a.md", "x")
    assert "remote.php" not in str(ei.value)
    assert "nc.example.com" not in str(ei.value)


# ------------------------------------------------------------------ cache invalidation


def test_a_write_drops_the_listing_of_the_folder_and_every_ancestor(on):
    on.backend.files["a/b/c/old.md"] = "x"
    for p in ("a/b/c", "a/b", "a", ""):
        server.files_list("proj", p)
    server.files_write("proj", "a/b/c/new.md", "n")
    on.backend.calls.clear()
    for p in ("a/b/c", "a/b", "a", ""):
        server.files_list("proj", p)
    assert [c[1] for c in on.backend.calls if c[0] == "list"] == ["a/b/c", "a/b", "a", "/"]


def test_a_write_drops_the_stat_of_the_path_the_folder_and_every_ancestor(on):
    on.backend.files["a/b/c/old.md"] = "x"
    paths = ("a/b/c/old.md", "a/b/c", "a/b", "a")
    for p in paths:
        server.files_stat("proj", p)
    server.files_write("proj", "a/b/c/old.md", "n")
    on.backend.calls.clear()
    for p in paths:
        server.files_stat("proj", p)
    assert [c[1] for c in on.backend.calls if c[0] == "stat"] == list(paths)


def test_the_cache_key_is_normalised_so_a_decomposed_name_drops_the_composed_entry(on):
    composed, decomposed = "docs/café.md", "docs/café.md"
    on.backend.files[composed] = "x"
    server.files_stat("proj", composed)
    on.backend.calls.clear()
    server.files_write("proj", decomposed, "y")
    on.backend.calls.clear()
    server.files_stat("proj", composed)
    assert [c[0] for c in on.backend.calls] == ["stat"]


def test_a_cached_read_is_not_served_after_our_own_write(on):
    assert server.files_read("proj", "docs/a.md") == "alpha line"
    server.files_write("proj", "docs/a.md", "rewritten")
    assert server.files_read("proj", "docs/a.md") == "rewritten"


# ------------------------------------------------------------------ policy hook


def test_the_default_policy_list_is_empty():
    assert file_store._POLICY_HOOKS == []


def test_a_denying_hook_stops_the_write_with_zero_requests(on):
    file_store.register_policy_hook(lambda ctx: file_store.PolicyVerdict("deny", "no"))
    for call in (
        lambda: server.files_write("proj", "docs/new.md", "x"),
        lambda: server.nc_files_write("proj", "docs/new.md", "x"),
        lambda: server.files_write("proj", "memory/n.md", "x"),
        lambda: server.nc_files_write_binary("proj", "docs/n.txt", "aGk="),
    ):
        with pytest.raises(ValueError, match="^the file policy refuses this write$"):
            call()
    assert on.backend.calls == []
    assert not (on.vault / "memory" / "n.md").exists()


@pytest.mark.parametrize("hook", [lambda ctx: 1 / 0, lambda ctx: None, lambda ctx: "allow", lambda ctx: file_store.PolicyVerdict("maybe")])
def test_a_broken_hook_denies(on, hook):
    file_store.register_policy_hook(hook)
    with pytest.raises(ValueError, match="file policy refuses"):
        server.files_write("proj", "docs/new.md", "x")
    assert on.backend.calls == []


def test_a_warning_hook_lets_the_write_through_and_never_changes_the_answer(on, caplog):
    file_store.register_policy_hook(lambda ctx: file_store.PolicyVerdict("warn", "careful"))
    with caplog.at_level("WARNING"):
        assert server.files_write("proj", "docs/new.md", "x") == "ok: docs/new.md"
    assert len(_writes(on)) == 1
    assert any("policy warning" in r.getMessage() for r in caplog.records)


def test_the_hook_sees_the_cleaned_path_the_size_and_the_layer_and_asks_for_no_extra_request(on):
    seen = []

    def hook(ctx):
        seen.append(ctx)
        return file_store.PolicyVerdict("allow")

    file_store.register_policy_hook(hook)
    server.files_write("proj", "/docs//new.md".replace("//", "/"), "héj", create_only=True)
    ctx = seen[0]
    assert (ctx.project, ctx.user, ctx.op, ctx.rel, ctx.size, ctx.is_new, ctx.layer) == (
        "proj", "alice", "write", "docs/new.md", 4, True, "nextcloud",
    )
    assert [c[0] for c in on.backend.calls] == ["write"]  # no stat to feed the hook


def test_the_hook_runs_after_the_router_so_a_refused_path_never_reaches_it(on):
    seen = []
    file_store.register_policy_hook(lambda ctx: seen.append(ctx) or file_store.PolicyVerdict("allow"))
    with pytest.raises(ValueError):
        server.files_write("proj", "Memory/x.md", "x")
    assert seen == []


# ------------------------------------------------------------------ nc_files_write_binary / generate_report guard


def test_binary_write_to_nextcloud_works_and_drops_the_cache(on):
    server.files_list("proj", "docs")
    on.backend.calls.clear()
    out = server.nc_files_write_binary("proj", "docs/n.txt", "aGk=")
    assert out["size"] == 2
    assert _writes(on) == [("write_binary", "docs/n.txt")]
    server.files_list("proj", "docs")
    assert [c for c in on.backend.calls if c[0] == "list"] == [("list", "docs")]


@pytest.mark.parametrize("bad", ["memory/x.pdf", "Memory/x.pdf", ".trash/x.pdf", "../x.pdf", "_system/x.pdf", "shared/om-jimmy.md"])
def test_binary_write_refuses_state_lookalike_and_reserved_paths(on, bad):
    with pytest.raises(ValueError):
        server.nc_files_write_binary("proj", bad, PDF_B64)
    assert on.backend.calls == []


def test_binary_write_failure_still_drops_the_cache(on):
    server.files_stat("proj", "docs/a.md")
    on.backend.calls.clear()
    with pytest.raises(ValueError, match="already exists"):
        server.nc_files_write_binary("proj", "docs/a.md", "aGk=", create_only=True)
    server.files_stat("proj", "docs/a.md")
    assert [c[0] for c in on.backend.calls] == ["write_binary", "stat"]


def test_guarded_report_checks_the_router_before_the_expensive_work(on):
    ran = []

    def fake_report(acl, user, project, path, *tail, **kw):
        ran.append(path)
        return {"path": path, "bytes": 1}

    call = files_routed.guarded(fake_report)
    with pytest.raises(ValueError):
        call(on.acl, "alice", "proj", "memory/r.odt")
    assert ran == []
    assert call(on.acl, "alice", "proj", "docs/r.odt") == {"path": "docs/r.odt", "bytes": 1}
    assert ran == ["docs/r.odt"]


def test_guarded_is_the_legacy_call_with_the_gate_off(env):
    seen = []

    def legacy(acl, user, project, path, *tail, **kw):
        seen.append((path, tail, kw))
        return "legacy"

    assert files_routed.guarded(legacy)(env.acl, "alice", "proj", "memory/r.odt", 1, 2, k=3) == "legacy"
    assert seen == [("memory/r.odt", (1, 2), {"k": 3})]


def test_guarded_checks_the_acl_first(env):
    with pytest.raises(AccessDenied):
        files_routed.guarded(lambda *a, **k: "x")(env.acl, "bob", "other", "docs/x")


# ------------------------------------------------------------------ file events


@pytest.fixture()
def events(tmp_path, monkeypatch):
    db = tmp_path / "events.db"
    FileEventStore._clear_instances()
    monkeypatch.setenv("MEMAIX_FILE_EVENTS_DB", str(db))
    monkeypatch.setattr(server, "_file_event_store", None)
    return db


def test_a_routed_write_is_recorded_with_size_and_no_content(on, events):
    server.files_write("proj", "docs/new.md", "héj", create_only=True)
    server.nc_files_write("proj", "docs/n2.md", "abc")
    rows = server._get_file_events().list("proj")
    assert [(r["tool"], r["op"], r["path"], r["bytes"], r["ok"], r["source"], r["user"]) for r in rows] == [
        ("nc_files_write", "write", "docs/n2.md", 3, 1, "gateway", "alice"),
        ("files_write", "create", "docs/new.md", 4, 1, "gateway", "alice"),
    ]
    assert "abc" not in repr(rows) and "héj" not in repr(rows)


def test_a_refused_or_failed_write_is_recorded_as_not_ok(on, events):
    with pytest.raises(ValueError):
        server.files_write("proj", "Memory/x.md", "x")
    on.backend.write_error = requests.ReadTimeout("t")
    with pytest.raises(ValueError):
        server.files_write("proj", "docs/a.md", "x")
    rows = server._get_file_events().list("proj")
    assert [(r["path"], r["ok"]) for r in rows] == [("docs/a.md", 0), ("Memory/x.md", 0)]


def test_a_binary_write_records_the_decoded_size(on, events):
    server.nc_files_write_binary("proj", "docs/n.txt", "aGk=")
    row = server._get_file_events().list("proj")[0]
    assert (row["tool"], row["op"], row["bytes"]) == ("nc_files_write_binary", "create", 2)


@pytest.mark.parametrize("state", sorted(GATE_OFF_STATES))
def test_gate_off_writes_no_event_and_opens_no_database(env, events, state):
    cfg, marks = GATE_OFF_STATES[state]
    env.cfg.update(cfg)
    env.mark(**marks)
    server.nc_files_write("proj", "docs/n.md", "x")
    with pytest.raises(ValueError):
        server.files_write("proj", "../x", "x")
    assert not events.exists()


def test_a_broken_event_store_never_breaks_or_masks_the_write(on, monkeypatch):
    def boom():
        raise RuntimeError("disk full")

    monkeypatch.setattr(server, "_get_file_events", boom)
    assert server.files_write("proj", "docs/new.md", "x") == "ok: docs/new.md"
    on.backend.write_error = requests.ReadTimeout("t")
    with pytest.raises(ValueError, match="^uncertain"):  # the original error, not the recording failure
        server.files_write("proj", "docs/a.md", "x")


# ------------------------------------------------------------------ search index


def test_routed_writes_are_indexed_as_file_under_the_cleaned_path(on):
    server.files_write("proj", "docs/new.md", "findable text")
    server.nc_files_write("proj", "docs/n2.md", "also findable")
    store = server._get_search_store()
    assert sorted(store.refs("proj", "file")) == ["docs/n2.md", "docs/new.md"]
    assert store.refs("proj", "nc_file") == []


def test_a_state_path_written_through_nc_files_write_is_never_indexed_as_nc_file(on):
    server.nc_files_write("proj", "memory/n2.md", "state text")
    store = server._get_search_store()
    assert store.refs("proj", "nc_file") == []
    assert store.refs("proj", "file") == ["memory/n2.md"]


def test_a_refused_path_is_not_indexed_at_all(on):
    with pytest.raises(ValueError):
        server.nc_files_write("proj", "Memory/x.md", "x")
    store = server._get_search_store()
    assert store.refs("proj", "nc_file") == [] and store.refs("proj", "file") == []


def test_gate_off_nc_files_write_is_still_indexed_as_nc_file(env):
    server.nc_files_write("proj", "docs/n.md", "text")
    store = server._get_search_store()
    assert store.refs("proj", "nc_file") == ["docs/n.md"]
    assert store.refs("proj", "file") == []


# ------------------------------------------------------------------ every writer is accounted for


def test_every_call_site_that_writes_to_nextcloud_is_on_the_list():
    """Design 10.1: no module writes a user file without the router. A new caller of write_file / write_binary /
    put_stream on a backend must be added here on purpose (and guarded: store, `guarded` or `nc_write_guard`)."""
    import pathlib
    import re

    src = pathlib.Path(file_store.__file__).parent
    pattern = re.compile(r"(?<!t_files_routed)\.(write_file|write_binary|put_stream)\b")
    found = sorted(
        str(p.relative_to(src)) for p in src.rglob("*.py")
        if "connectors/adapters" not in str(p) and pattern.search(p.read_text())
    )
    assert found == [
        "file_store.py",  # NcStore._put: the store routes, checks protection and size, runs the hook
        "files_migrate.py",  # admin migration (PR 8: own router check and rollback)
        "tools/files_routed.py",  # the legacy shims: the old call, argument for argument, only with the gate off
        "tools/nc_docgen.py",  # wrapped by files_routed.guarded in server.py
        "tools/nc_files.py",  # nc_files_write (routed in server.py) and nc_files_write_binary (guarded)
        "web/api/files_upload.py",  # nc_write_guard around put_stream
    ]
    guards = pathlib.Path(server.__file__).read_text()
    assert "t_files_routed.guarded(t_nc_files.nc_files_write_binary" in guards
    assert "t_files_routed.guarded(t_nc_docgen.nc_generate_report" in guards
    assert "nc_write_guard" in (src / "web/api/files_upload.py").read_text()
    assert t_nc.nc_files_write_binary and t_files_routed_exports()


def t_files_routed_exports() -> bool:
    return all(hasattr(files_routed, n) for n in ("guarded", "nc_write_guard", "dispatch"))


# ------------------------------------------------------------------ review round: one spelling, ACL noise, if_match lists

PDF_B64 = base64.b64encode(b"%PDF-1.7\nhi").decode()  # a real PDF header: the content check runs before the router
COMPOSED, DECOMPOSED = "docs/caf\u00e9.pdf", "docs/cafe\u0301.pdf"


def test_binary_write_uses_the_cleaned_nfc_spelling(on):
    server.nc_files_write_binary("proj", DECOMPOSED, PDF_B64)
    assert _writes(on) == [("write_binary", COMPOSED)]


def test_guarded_hands_the_cleaned_path_to_the_wrapped_tool(on):
    seen = []
    files_routed.guarded(lambda acl, user, project, path, *t, **k: seen.append(path))(on.acl, "alice", "proj", DECOMPOSED)
    assert seen == [COMPOSED]


def test_guard_gate_off_hands_the_path_over_untouched(env):
    with files_routed.nc_write_guard(env.acl, "alice", "proj", DECOMPOSED) as target:
        assert target == DECOMPOSED


def test_text_write_and_binary_write_use_the_same_spelling(on):
    decomposed, composed = DECOMPOSED[:-3] + "txt", COMPOSED[:-3] + "txt"  # a text write may not be named .pdf any more
    server.files_write("proj", decomposed, "x")
    server.nc_files_write_binary("proj", decomposed, base64.b64encode(b"hi").decode(), create_only=False)
    assert {c[1] for c in _writes(on)} == {composed}


@pytest.mark.parametrize("tool", ["files_write", "nc_files_write", "nc_files_write_binary"])
def test_a_reader_leaves_no_file_event(on, events, monkeypatch, tool):
    monkeypatch.setenv("MEMAIX_USER", "bob")
    args = ("docs/new.pdf", "aGk=") if tool.endswith("binary") else ("docs/new.md", "x")
    with pytest.raises(AccessDenied):
        getattr(server, tool)("proj", *args)
    assert not events.exists() or server._get_file_events().list("proj") == []


def test_a_refusal_for_a_writer_is_still_logged(on, events):
    with pytest.raises(ValueError):
        server.files_write("proj", "Memory/x.md", "x")
    assert [r["ok"] for r in server._get_file_events().list("proj")] == [0]


@pytest.mark.parametrize("bad", ["a,*", "*", "a,b", '"a","b"', 'W/"a",*'])
def test_an_if_match_with_a_comma_or_a_star_is_refused(on, bad):
    with pytest.raises(ValueError, match="invalid argument"):
        server.files_write("proj", "docs/a.md", "x", if_match=bad)
    assert on.backend.calls == []
