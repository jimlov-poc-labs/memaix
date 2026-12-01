# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: F811
"""The gate must never break a tool while it is not exactly `true` (PR 3 review): unreadable or
broken config, a missing gate, `false` and a non-boolean all leave the legacy path untouched. Only an
exact `true` makes broken project markers fail closed."""

from __future__ import annotations

import logging

import pytest
import yaml

import memaix_gateway.config as config_mod
from memaix_gateway import server
from tests.test_file_store_read_paths import (  # noqa: F401 - fixtures and helpers
    ACTIVE,
    SpyNc,
    _arg_sets,
    _legacy_calls,
    _outcome,
    env,
    on,
)

TOOLS = ["files_list", "files_read", "files_search", "nc_files_list", "nc_files_read", "nc_files_search"]
SECRET = "TOPSECRETVALUE"


def _boom_yaml():
    raise yaml.YAMLError(f"mapping values are not allowed here {SECRET}")


def _list_config():
    return {"brand": {}, "memaix": ["not", "a", "mapping"], "acl": {}}


def _break(monkeypatch, kind, env):
    if kind == "yaml":
        monkeypatch.setattr(config_mod, "load", _boom_yaml)
    elif kind == "list":
        monkeypatch.setattr(config_mod, "load", _list_config)
    else:
        env.cfg.update({"file_store_routing": {"true": "true", "false": False, "one": 1, "secret": SECRET}.get(kind)})
        if kind == "missing":
            env.cfg.clear()


BROKEN = ["yaml", "list", "true", "false", "one", "secret", "missing"]


@pytest.mark.parametrize("kind", BROKEN)
@pytest.mark.parametrize("tool", TOOLS)
def test_a_gate_that_is_not_exactly_true_leaves_every_tool_on_the_legacy_path(env, monkeypatch, kind, tool):
    env.mark(**ACTIVE)
    _break(monkeypatch, kind, env)
    legacy = _legacy_calls(env)[tool]
    for args in _arg_sets(tool):
        server._rate_limiter._windows.clear()
        assert _outcome(getattr(server, tool), "proj", *args) == _outcome(legacy, "proj", *args)


@pytest.mark.parametrize("kind", ["yaml", "list", "true", "one", "secret"])
def test_a_broken_or_non_boolean_gate_logs_a_warning_without_config_content(env, monkeypatch, caplog, kind):
    env.mark(**ACTIVE)
    _break(monkeypatch, kind, env)
    with caplog.at_level(logging.WARNING):
        server.files_list("proj", "docs")
    assert any("file store" in r.getMessage() for r in caplog.records)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("kind", ["false", "missing"])
def test_a_plain_off_gate_logs_nothing(env, monkeypatch, caplog, kind):
    _break(monkeypatch, kind, env)
    with caplog.at_level(logging.WARNING):
        server.files_list("proj", "docs")
    assert caplog.records == []


@pytest.mark.parametrize("kind", ["yaml", "list", "true", "secret"])
def test_files_stat_gives_a_fixed_text_not_a_raw_exception(env, monkeypatch, kind):
    _break(monkeypatch, kind, env)
    with pytest.raises(ValueError, match="^file store configuration is invalid$") as e:
        server.files_stat("proj", "docs/v.md")
    assert SECRET not in str(e.value)


@pytest.mark.parametrize("kind", ["false", "missing"])
def test_files_stat_with_the_gate_off_is_a_vault_stat(env, monkeypatch, kind):
    _break(monkeypatch, kind, env)
    assert server.files_stat("proj", "docs/v.md")["type"] == "file"


@pytest.mark.parametrize("tool", TOOLS)
def test_gate_true_with_a_broken_marker_still_fails_closed(env, tool):
    env.cfg["file_store_routing"] = True
    env.mark(single_file_store=True, file_store_active="yes")
    args = ("hello", "/") if tool.endswith("search") else ("docs",)
    with pytest.raises(ValueError, match="^file store configuration is invalid$"):
        getattr(server, tool)("proj", *args)


# ---- list of a missing folder is never cached; silent drops are counted -------------


def test_a_missing_folder_is_not_cached_as_empty(on):
    assert server.files_list("proj", "later") == []
    on.backend.files["later/x.md"] = "now here"
    assert [r["name"] for r in server.files_list("proj", "later")] == ["x.md"]


def test_a_missing_folder_asks_the_server_every_time(on):
    server.files_list("proj", "nope")
    server.files_list("proj", "nope")
    assert [c for c in on.backend.calls if c[0] == "stat"] == [("stat", "nope"), ("stat", "nope")]


def test_unusable_server_names_are_counted_in_a_warning_without_the_names(on, caplog):
    on.backend.extra_rows = [
        {"name": "a/b", "type": "file", "size": 1, "etag": None, "modified": None},
        {"name": "x\x00y", "type": "file", "size": 1, "etag": None, "modified": None},
        {"name": "memory", "type": "dir", "size": None, "etag": None, "modified": None},
    ]
    with caplog.at_level(logging.WARNING):
        server.files_list("proj", "/")
    assert "2 unusable" in caplog.text
    assert "x\x00y" not in caplog.text


def test_shadowed_names_stay_silent(on, caplog):
    on.backend.extra_rows = [{"name": "memory", "type": "dir", "size": None, "etag": None, "modified": None}]
    with caplog.at_level(logging.WARNING):
        server.files_list("proj", "/")
    assert caplog.records == []
