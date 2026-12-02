# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: F811, F401
"""The freeze must be real BEFORE activation (design 9.2 steps 3-6): with the gate on and `file_store_freeze: true` on a
project that is not on the Nextcloud file store yet, every write path is refused with the fixed `frozen` text and nothing
reaches Nextcloud or the vault. Gate off: the flag alone changes nothing (the legacy tools are byte for byte what they were)."""

from __future__ import annotations

import base64

import pytest

from memaix_gateway import file_store, server
from memaix_gateway.tools import files_routed
from tests.test_file_store_move_delete import _clean_hooks, world  # noqa: F401 - fixtures
from tests.test_file_store_read_paths import GATE_ON, env  # noqa: F401 - fixtures

FROZEN = file_store._MESSAGES["frozen"]
WRITES = ("PUT", "MOVE", "MKCOL", "DELETE", "COPY")
BAD_FREEZE = file_store._MESSAGES["invalid_config"]

CALLS = {
    "files_write": lambda: server.files_write("proj", "docs/new.md", "text"),
    "nc_files_write": lambda: server.nc_files_write("proj", "new.md", "text"),
    "nc_files_write_binary": lambda: server.nc_files_write_binary("proj", "new.bin", base64.b64encode(b"hi").decode()),
    "nc_generate_report": lambda: server.nc_generate_report("proj", "report.odt"),
    "files_move": lambda: server.files_move("proj", "docs/v.md", "docs/z.md"),
    "files_delete": lambda: server.files_delete("proj", "docs/v.md", "why"),
    "nc_files_move": lambda: server.nc_files_move("proj", "top.md", "z.md"),
    "nc_files_delete": lambda: server.nc_files_delete("proj", "top.md", "why"),
    "trash_restore": lambda: server.trash_restore("proj", "0123456789abcdef"),
}


def _vault_state(world):
    return {p.relative_to(world.vault).as_posix(): p.read_bytes() for p in world.vault.rglob("*") if p.is_file()}


@pytest.fixture()
def frozen(world):
    world.cfg.update(GATE_ON)
    world.mark(single_file_store=True, file_store_freeze=True)  # flagged and frozen, NOT active
    return world


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_every_write_tool_is_refused_for_a_frozen_project_that_is_not_active(frozen, tool):
    vault_before = _vault_state(frozen)
    with pytest.raises(ValueError) as err:
        CALLS[tool]()
    assert str(err.value) == FROZEN
    assert not [m for m in frozen.nc.dav_methods() if m in WRITES]
    assert _vault_state(frozen) == vault_before


def test_the_web_upload_guard_is_refused_too(frozen):
    with pytest.raises(files_routed.WriteRefused) as err, files_routed.nc_write_guard(frozen.acl, "alice", "proj", "up.md"):
        pytest.fail("the guard let a frozen project through")
    assert str(err.value) == FROZEN


def test_reads_still_work_while_frozen(frozen):
    assert server.files_read("proj", "docs/v.md") == "vault line"
    assert server.nc_files_read("proj", "docs/a.md")
    assert server.nc_files_list("proj", "/")


@pytest.mark.parametrize("junk", ["true", 1, "yes", [], {}])
def test_a_freeze_flag_that_is_not_a_boolean_refuses_writes_instead_of_guessing(world, junk):
    world.cfg.update(GATE_ON)
    world.mark(single_file_store=True, file_store_freeze=junk)
    with pytest.raises(ValueError) as err:
        server.nc_files_write("proj", "new.md", "text")
    assert str(err.value) == BAD_FREEZE
    assert not [m for m in world.nc.dav_methods() if m in WRITES]


@pytest.mark.parametrize("cfg", [{}, {"file_store_routing": False}, {"file_store_routing": "true"}, {"file_store_routing": 1}])
def test_gate_off_the_freeze_flag_changes_nothing(world, cfg):
    """Same call, same result, as for a project that has no flag at all."""
    world.cfg.clear()
    world.cfg.update(cfg)
    world.mark(single_file_store=True)
    server._rate_limiter._windows.clear()
    plain = server.nc_files_write("proj", "plain.md", "text")
    world.mark(file_store_freeze=True)
    server._rate_limiter._windows.clear()
    with_flag = server.nc_files_write("proj", "flagged.md", "text")
    assert plain.replace("plain.md", "X") == with_flag.replace("flagged.md", "X")
    assert [m for m in world.nc.dav_methods() if m == "PUT"]


def test_gate_on_and_not_frozen_writes_as_before(world):
    world.cfg.update(GATE_ON)
    world.mark(single_file_store=True)
    assert server.nc_files_write("proj", "new.md", "text")
    assert "PUT" in world.nc.dav_methods()


def test_a_frozen_flag_on_an_unflagged_project_with_the_gate_on_also_stops_writes(world):
    """Fail closed: the freeze is the owner's explicit wish, whatever else the project has set."""
    world.cfg.update(GATE_ON)
    world.mark(file_store_freeze=True)
    with pytest.raises(ValueError) as err:
        server.nc_files_write("proj", "new.md", "text")
    assert str(err.value) == FROZEN


def test_unfreezing_lets_writes_through_again(frozen):
    frozen.mark(file_store_freeze=False)
    assert server.nc_files_write("proj", "new.md", "text")
