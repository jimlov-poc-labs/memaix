# SPDX-License-Identifier: AGPL-3.0-or-later
"""file_store_switch (PR 8): freeze / compare / status / resume_sync for an owner, activate and rollback only after a
person approved them in the web outbox. Everything fails closed and every refusal leaves acl.yaml byte for byte as it was.
Nothing here activates a real project: a temp acl.yaml, a fake Nextcloud, a fake sync."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from memaix_gateway import file_store, gitvault, vault_fs
from memaix_gateway import files_migrate as fm
from memaix_gateway.acl import AccessDenied, Acl
from memaix_gateway.file_store_state import StateStore
from memaix_gateway.outbox.queue import ActionQueue
from memaix_gateway.tools import file_store_switch as sw
from memaix_gateway.web.acl_writer import AclWriter
from tests.fake_migrate_backend import FakeBackend

PROJECT = "proj"
# Relative to the real clock: the real outbox stamps created_at with the real time, so a fixed date goes stale.
NOW = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
SECRETS = ("https://nc.example", "memaix-proj", "file:/cfg/secrets/nc-proj")
BASE = {
    "users": {
        "alice": {"grants": {PROJECT: "owner", "other": "owner", "proj2": "owner"}},
        "bob": {"grants": {PROJECT: "collaborator"}},
        "carl": {"grants": {PROJECT: "reader"}},
        "olga": {"grants": {"other": "owner"}},
        "root": {"admin": True},
    },
    "projects": {},
}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


class Mono:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeSync:
    def __init__(self) -> None:
        self.paused: str | None = None
        self.is_stopped = False
        self.throttled = 0
        self.resumed: list[str] = []
        self.index_reset: list[str] = []
        self.resume_error: Exception | None = None

    def paused_reason(self, project: str) -> str | None:
        return "auth" if self.is_stopped else self.paused

    def stopped(self) -> bool:
        return self.is_stopped

    def throttle(self) -> None:
        self.throttled += 1

    def resume(self, project: str) -> None:
        if self.resume_error is not None:
            raise self.resume_error
        self.paused = None
        self.resumed.append(project)

    def reset_project_index(self, project: str) -> None:
        self.index_reset.append(project)


class Rig:
    def __init__(self, tmp_path) -> None:
        self.tmp = tmp_path
        self.vault = tmp_path / "vault"
        (self.vault / "docs").mkdir(parents=True)
        (self.vault / "memory").mkdir()
        (self.vault / "README.md").write_text("# book")
        (self.vault / "docs" / "a.md").write_text("alpha")
        (self.vault / "memory" / "note.md").write_text("state")
        gitvault.init(self.vault)
        gitvault.commit(self.vault, ["README.md", "docs/a.md", "memory/note.md"], "init")
        data = json.loads(json.dumps(BASE))
        data["projects"] = {
            PROJECT: {
                "vault": str(self.vault), "single_file_store": True,
                "files": {"url": SECRETS[0] + "/remote.php/dav/files/memaix-proj/", "user": SECRETS[1], "password_ref": SECRETS[2]},
            },
            "other": {"vault": str(tmp_path / "other")},
            "proj2": {
                "vault": str(tmp_path / "vault2"), "single_file_store": True, "file_store_active": True,
                "files": {"url": SECRETS[0] + "/remote.php/dav/files/memaix-proj2/", "user": "memaix-proj2", "password_ref": SECRETS[2]},
            },
        }
        self.path = tmp_path / "acl.yaml"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        self.nc = FakeBackend()
        self.sync = FakeSync()
        self.state = StateStore(tmp_path / "fs")
        self.queue = ActionQueue.for_path(tmp_path / "outbox.db")
        self.clock = Clock()
        self.mono = Mono()
        self.cfg: dict = {"file_store_routing": True}
        self.reloads = 0
        self.updates = 0
        self.writer = AclWriter(self.path)
        real_update = self.writer.update

        def counting_update(fn):
            self.updates += 1
            return real_update(fn)

        self.writer.update = counting_update  # type: ignore[method-assign]
        self.legacy = 0
        self.deps = sw.Deps(
            writer=self.writer, reload=self._reload, files_for=lambda p: self.nc, sync=self.sync, state=self.state,
            outbox=self.queue, memaix_cfg=lambda: self.cfg, acl_now=self.acl, legacy_trash=lambda p: self.legacy,
            clock=self.clock, token=lambda: "ab" * 16, limits=sw.Limits(self.mono),
        )

    def _reload(self) -> None:
        self.reloads += 1

    def acl(self) -> Acl:
        return Acl.from_config(yaml.safe_load(self.path.read_text(encoding="utf-8")))

    def project(self) -> dict:
        return yaml.safe_load(self.path.read_text(encoding="utf-8"))["projects"][PROJECT]

    def raw(self) -> bytes:
        return self.path.read_bytes()

    def request(self, action: object, user: str = "alice", project: str = PROJECT):
        return sw.request(self.acl(), user, project, action, deps=self.deps)

    def execute(self, action: str, approver: str = "alice", *, row: dict | None = None, confirmed: bool = True, project: str = PROJECT):
        row = row or self.queued(action)
        bound = {k: v for k, v in (row.get("args") or {}).items() if k != "action"}
        return sw.execute(
            self.acl(), "alice", project, action, deps=self.deps, approved_by=approver, expires_at=row["expires_at"],
            created_at=row["created_at"], _confirmed=confirmed, **bound,
        )

    def queued(self, action: str) -> dict:
        self.mono.t += 100  # clear the per-project cooldown of a rollback request
        out = self.request(action)
        return self.queue.get(out["action_id"])

    # -- states
    def freeze(self) -> None:
        self.request("freeze")

    def copy_and_compare(self) -> dict:
        fm.migrate(self.vault, self.nc, apply=True)
        self.mono.t += 100
        return self.request("compare")

    def ready(self) -> None:
        self.freeze()
        assert self.copy_and_compare()["green"] is True

    def activate(self) -> dict:
        return self.execute("activate")

    def activated(self) -> None:
        self.ready()
        self.activate()
        self.reloads = 0
        self.updates = 0
        self.nc.calls.clear()


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


def refused(call, code: str) -> None:
    with pytest.raises(sw.SwitchRefused) as err:
        call()
    assert err.value.code == code
    assert str(err.value) == sw.MESSAGES[code]


# =================================================================== the request: who and what


@pytest.mark.parametrize("action", [None, 5, "", "ACTIVATE", "activate ", "nuke", ["activate"], {"a": 1}])
def test_an_unknown_action_is_refused_before_anything_happens(rig, action):
    before = rig.raw()
    with pytest.raises(ValueError):
        rig.request(action)
    assert rig.raw() == before
    assert rig.queue.list([PROJECT]) == []


@pytest.mark.parametrize("user", ["bob", "carl", "olga", "nobody"])
@pytest.mark.parametrize("action", sorted(sw.ACTIONS))
def test_only_an_owner_may_ask_for_anything(rig, user, action):
    before = rig.raw()
    with pytest.raises(AccessDenied):
        rig.request(action, user=user)
    assert rig.raw() == before
    assert rig.queue.list([PROJECT]) == []
    assert rig.nc.calls == []


def test_a_disabled_owner_and_an_unknown_project_are_denied(rig):
    rig.writer.set_user_disabled("alice", True)
    with pytest.raises(AccessDenied):
        rig.request("status")
    with pytest.raises(AccessDenied):
        rig.request("status", user="root", project="nope")


def test_the_activate_and_rollback_actions_are_the_only_ones_that_need_approval():
    assert sw.APPROVAL_ACTIONS == frozenset({"activate", "rollback"})
    assert sw.DIRECT_ACTIONS == frozenset({"status", "compare", "freeze", "unfreeze", "resume_sync"})
    assert sw.ACTIONS == sw.APPROVAL_ACTIONS | sw.DIRECT_ACTIONS


# =================================================================== status


def test_status_says_where_the_project_stands_and_no_secret(rig):
    out = rig.request("status")
    assert out["project"] == PROJECT
    assert out["gate_on"] is True
    assert out["mode"] == "vault"
    assert out["active"] is False
    assert out["frozen"] is False
    assert out["compare"] is None
    for secret in SECRETS:
        assert secret not in json.dumps(out)
    assert rig.nc.calls == []


def test_status_with_a_garbled_marker_is_an_error_not_a_guess(rig):
    rig.writer.set_project_field(PROJECT, "file_store_active", "true")
    with pytest.raises(sw.SwitchRefused):
        rig.request("status")


def test_status_reports_the_last_comparison_and_its_age(rig):
    rig.ready()
    rig.clock.advance(minutes=5)
    out = rig.request("status")
    assert out["compare"]["green"] is True
    assert out["compare"]["age_s"] == 300
    assert "manifest" not in out["compare"]


# =================================================================== freeze / unfreeze


def test_freeze_sets_the_flag_once_and_reloads(rig):
    out = rig.request("freeze")
    assert out["frozen"] is True
    assert rig.project()["file_store_freeze"] is True
    assert rig.reloads == 1
    assert rig.request("freeze")["frozen"] is True  # idempotent
    assert rig.project()["file_store_freeze"] is True


def test_unfreeze_removes_the_flag(rig):
    rig.freeze()
    out = rig.request("unfreeze")
    assert out["frozen"] is False
    assert "file_store_freeze" not in rig.project()


def test_freeze_needs_a_file_area_and_the_single_store_flag(rig):
    rig.writer.set_project_field(PROJECT, "single_file_store", False)
    before = rig.raw()
    refused(lambda: rig.request("freeze"), sw.NOT_READY)
    assert rig.raw() == before


def test_freeze_never_touches_nextcloud_and_never_the_marker(rig):
    rig.request("freeze")
    assert rig.nc.calls == []
    assert "file_store_active" not in rig.project()


def test_freeze_is_not_a_way_to_activate(rig):
    rig.request("freeze")
    assert file_store.file_store_mode(rig.acl(), PROJECT, rig.cfg) == file_store.LAYER_VAULT
    assert file_store.is_frozen(rig.acl(), PROJECT) is True


# =================================================================== compare


def test_compare_is_a_read_only_comparison_and_saves_the_record(rig):
    rig.freeze()
    fm.migrate(rig.vault, rig.nc, apply=True)
    rig.nc.calls.clear()
    rig.request("compare")
    rec = rig.state.get(PROJECT)
    assert rec["compare"]["green"] is True
    assert rec["compare"]["at"] == NOW.isoformat()
    assert rec["manifest"] == fm.vault_manifest(rig.vault).shas
    assert "write" not in rig.nc.methods()
    assert rig.nc.files == {"README.md": b"# book", "docs/a.md": b"alpha"}


def test_compare_paces_every_call_through_the_shared_gate(rig):
    rig.freeze()
    fm.migrate(rig.vault, rig.nc, apply=True)
    rig.nc.calls.clear()
    rig.request("compare")
    assert rig.sync.throttled == len(rig.nc.calls)


def test_compare_twice_in_a_row_is_refused_without_a_call(rig):
    rig.request("compare")
    rig.nc.calls.clear()
    refused(lambda: rig.request("compare"), sw.TOO_SOON)
    assert rig.nc.calls == []
    rig.mono.t += sw.COMPARE_COOLDOWN_S + 1
    assert rig.request("compare")["green"] is False  # empty Nextcloud: red, but it ran


def test_compare_is_red_when_nextcloud_lacks_a_file_and_says_what(rig):
    out = rig.request("compare")
    assert out["green"] is False
    assert sorted(out["missing_in_nc"]) == ["README.md", "docs/a.md"]
    assert "manifest" not in out


def test_compare_refuses_a_project_that_is_already_active(rig):
    rig.activated()
    refused(lambda: rig.request("compare"), sw.ALREADY_ACTIVE)
    assert rig.nc.calls == []


def test_compare_over_the_inline_cap_is_red_not_a_long_request(rig, monkeypatch):
    monkeypatch.setattr(sw, "MAX_INLINE_FILES", 1)
    out = rig.request("compare")
    assert out["green"] is False
    assert any(e["kind"] == "too_many_files" for e in out["errors"])


def test_compare_includes_the_old_vault_trash_count(rig):
    rig.legacy = 3
    assert rig.request("compare")["legacy_trash"] == 3


# =================================================================== activate: the request


def test_activate_is_queued_never_run_by_the_request(rig):
    rig.ready()
    before = rig.raw()
    out = rig.request("activate")
    assert out["pending"] is True
    assert out["action_id"]
    assert rig.raw() == before
    assert rig.reloads == 1  # the freeze only
    row = rig.queue.get(out["action_id"])
    cmp = rig.state.get(PROJECT)["compare"]
    assert (row["tool"], row["args"], row["project"], row["status"], row["memaix_user"]) == (
        "file_store_switch", {"action": "activate", "vault_digest": cmp["vault_digest"], "root_etag": cmp["root_etag"]},
        PROJECT, "pending", "alice",
    )
    created = datetime.fromisoformat(row["created_at"])
    assert timedelta(hours=23, minutes=59) < datetime.fromisoformat(row["expires_at"]) - created <= timedelta(hours=24, seconds=5)
    assert "Aktivera" in row["preview"]


def test_the_activate_preview_has_the_numbers_and_no_secret(rig):
    rig.ready()
    text = rig.queue.get(rig.request("activate")["action_id"])["preview"]
    assert "2" in text
    for secret in SECRETS:
        assert secret not in text


def test_a_second_activate_request_returns_the_waiting_one(rig):
    rig.ready()
    first = rig.request("activate")
    second = rig.request("activate")
    assert first["action_id"] == second["action_id"]
    assert len(rig.queue.list([PROJECT], "pending")) == 1


def test_activate_is_refused_early_when_it_could_not_succeed(rig):
    refused(lambda: rig.request("activate"), sw.NOT_FROZEN)
    rig.freeze()
    refused(lambda: rig.request("activate"), sw.NO_COMPARE)
    rig.cfg = {}
    refused(lambda: rig.request("activate"), sw.GATE_OFF)
    assert rig.queue.list([PROJECT]) == []


def test_activate_request_for_an_active_project_is_refused(rig):
    rig.activated()
    refused(lambda: rig.request("activate"), sw.ALREADY_ACTIVE)


# =================================================================== activate: the approved action


def test_activate_flips_the_marker_in_one_acl_write_and_reloads(rig):
    rig.ready()
    rig.updates = rig.reloads = 0
    out = rig.activate()
    project = rig.project()
    assert project["file_store_active"] is True
    assert project["single_file_store"] is True
    assert "file_store_freeze" not in project
    assert rig.updates == 1
    assert rig.reloads == 1
    assert out["active"] is True
    assert file_store.file_store_mode(rig.acl(), PROJECT, rig.cfg) == file_store.LAYER_NEXTCLOUD
    assert rig.state.get(PROJECT)["activation"]["by"] == "alice"


def test_activate_queues_the_index_switch_after_the_flip(rig):
    rig.ready()
    rig.activate()
    assert rig.sync.index_reset == [PROJECT]


def test_activate_holds_the_vault_lock_while_it_flips(rig):
    rig.ready()
    held = []
    real = rig.writer.update

    def spy(fn):
        held.append(vault_fs.vault_lock(rig.vault.resolve()).locked())
        return real(fn)

    rig.writer.update = spy  # type: ignore[method-assign]
    rig.activate()
    assert held == [True]
    assert not vault_fs.vault_lock(rig.vault.resolve()).locked()


def test_the_lock_is_released_after_a_refusal_too(rig):
    rig.ready()
    rig.cfg = {}
    with pytest.raises(sw.SwitchRefused):
        rig.activate()
    assert not vault_fs.vault_lock(rig.vault.resolve()).locked()


def test_activate_runs_the_health_probe_before_it_flips(rig):
    rig.ready()
    rig.nc.calls.clear()
    rig.activate()
    kinds = [c[0] for c in rig.nc.calls]
    assert kinds.count("stat") == 1  # the root ETag
    assert kinds[-3:] == ["quota", "probe_put", "probe_get"] or {"quota", "probe_put", "probe_get"} <= set(kinds)
    assert rig.sync.throttled >= 4


def test_activate_never_deletes_or_changes_a_vault_copy(rig):
    rig.ready()
    before = {p.relative_to(rig.vault).as_posix(): p.read_bytes() for p in rig.vault.rglob("*") if p.is_file() and ".git/" not in p.as_posix()}
    rig.activate()
    after = {p.relative_to(rig.vault).as_posix(): p.read_bytes() for p in rig.vault.rglob("*") if p.is_file() and ".git/" not in p.as_posix()}
    assert after == before


def test_activate_without_confirmation_does_nothing(rig):
    rig.ready()
    row = rig.queued("activate")
    before = rig.raw()
    with pytest.raises(PermissionError):
        rig.execute("activate", row=row, confirmed=False)
    assert rig.raw() == before


@pytest.mark.parametrize("approver", ["bob", "carl", "olga", "nobody", "", None, 5])
def test_the_approver_must_be_an_owner(rig, approver):
    rig.ready()
    row = rig.queued("activate")
    before = rig.raw()
    with pytest.raises((sw.SwitchRefused, AccessDenied)):
        rig.execute("activate", approver, row=row)
    assert rig.raw() == before
    assert rig.state.get(PROJECT).get("activation") is None


def test_an_expired_or_forged_request_is_refused(rig):
    rig.ready()
    row = rig.queued("activate")
    before = rig.raw()
    rig.clock.advance(hours=25)
    refused(lambda: rig.execute("activate", row=row), sw.EXPIRED)
    rig.clock.now = NOW
    for bad in (None, "", "not a date", "2026-12-02T11:00:00"):  # the last one has no time zone
        with pytest.raises(sw.SwitchRefused):
            sw.execute(
                rig.acl(), "alice", PROJECT, "activate", deps=rig.deps, approved_by="alice", expires_at=bad,
                created_at=row["created_at"], _confirmed=True,
            )
    with pytest.raises(sw.SwitchRefused):
        sw.execute(
            rig.acl(), "alice", PROJECT, "activate", deps=rig.deps, approved_by="alice", expires_at=row["expires_at"],
            created_at=None, _confirmed=True,
        )
    assert rig.raw() == before


def test_the_executor_refuses_the_direct_actions_and_unknown_ones(rig):
    for action in ("status", "freeze", "compare", "unfreeze", "resume_sync", "nuke", None):
        with pytest.raises(ValueError):
            sw.execute(
                rig.acl(), "alice", PROJECT, action, deps=rig.deps, approved_by="alice", expires_at=NOW.isoformat(),
                created_at=NOW.isoformat(), _confirmed=True,
            )


def test_activate_refused_when_the_gate_is_off(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.cfg = {"file_store_routing": False}
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.GATE_OFF)
    assert rig.raw() == before
    rig.cfg = {"file_store_routing": "true"}
    refused(lambda: rig.execute("activate", row=row), sw.GATE_OFF)
    assert rig.raw() == before


def test_activate_refused_when_not_frozen(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.request("unfreeze")
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.NOT_FROZEN)
    assert rig.raw() == before


def test_activate_refused_when_already_active(rig):
    rig.activated()
    row = {"expires_at": (NOW + timedelta(hours=1)).isoformat(), "created_at": NOW.isoformat()}
    refused(lambda: rig.execute("activate", row=row), sw.ALREADY_ACTIVE)


@pytest.mark.parametrize("junk", ["true", 1, "yes", [], {}])
def test_a_garbled_flag_in_acl_yaml_refuses(rig, junk):
    rig.ready()
    row = rig.queued("activate")
    rig.writer.set_project_field(PROJECT, "file_store_active", junk)
    before = rig.raw()
    with pytest.raises(sw.SwitchRefused):
        rig.execute("activate", row=row)
    assert rig.raw() == before


def test_activate_refused_without_a_record_or_with_a_red_one(rig):
    rig.freeze()
    row = {"expires_at": (NOW + timedelta(hours=1)).isoformat(), "created_at": NOW.isoformat()}
    refused(lambda: rig.execute("activate", row=row), sw.NO_COMPARE)
    rig.request("compare")  # empty Nextcloud: red
    refused(lambda: rig.execute("activate", row=row), sw.COMPARE_RED)
    assert "file_store_active" not in rig.project()


def test_activate_refused_when_the_record_is_damaged(rig):
    rig.ready()
    row = rig.queued("activate")
    (rig.tmp / "fs" / f"{PROJECT}.json").write_text("{not json")
    refused(lambda: rig.execute("activate", row=row), sw.NO_COMPARE)


def test_activate_refused_when_the_comparison_is_stale(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.clock.advance(minutes=31)
    row = {"expires_at": row["expires_at"], "created_at": row["created_at"]}
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.COMPARE_STALE)
    assert rig.raw() == before


def test_a_comparison_dated_in_the_future_is_not_fresh(rig):
    rig.ready()
    row = rig.queued("activate")
    path = rig.tmp / "fs" / f"{PROJECT}.json"
    data = json.loads(path.read_text())
    data["compare"]["at"] = (NOW + timedelta(minutes=10)).isoformat()
    path.write_text(json.dumps(data))
    refused(lambda: rig.execute("activate", row=row), sw.COMPARE_STALE)


def test_activate_refused_when_the_vault_changed_after_the_comparison(rig):
    rig.ready()
    row = rig.queued("activate")
    (rig.vault / "docs" / "a.md").write_text("edited after the comparison")
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.VAULT_CHANGED)
    assert rig.raw() == before
    assert rig.nc.calls == [] or all(c[0] != "probe_put" for c in rig.nc.calls)


def test_activate_refused_when_nextcloud_changed_after_the_comparison(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.nc.etag = '"root-2"'
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.NEXTCLOUD_CHANGED)
    assert rig.raw() == before
    assert all(c[0] != "probe_put" for c in rig.nc.calls)


def test_activate_refused_when_nextcloud_cannot_be_asked(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.nc.etag = None
    refused(lambda: rig.execute("activate", row=row), sw.NEXTCLOUD_CHANGED)


@pytest.mark.parametrize("what", ["wrong_read", "login_refused"])
def test_activate_refused_when_the_health_probe_fails(rig, what):
    rig.ready()
    row = rig.queued("activate")
    if what == "wrong_read":
        rig.nc.probe_ok = False
    else:
        rig.nc.refuse_login = True
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.HEALTH_FAILED)
    assert rig.raw() == before
    assert rig.sync.index_reset == []


def test_activate_refused_when_the_vault_is_not_backed_up(rig):
    rig.ready()
    row = rig.queued("activate")
    (rig.vault / "memory" / "uncommitted.md").write_text("new state")
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.BACKUP_MISSING)
    assert rig.raw() == before


def test_activate_refused_when_the_vault_has_no_git_history(rig, tmp_path):
    rig.ready()
    row = rig.queued("activate")
    import shutil

    shutil.rmtree(rig.vault / ".git")
    refused(lambda: rig.execute("activate", row=row), sw.BACKUP_MISSING)


def test_activate_refused_while_the_sync_is_paused_or_stopped_and_sends_nothing(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.nc.calls.clear()
    rig.sync.paused = "auth"
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.SYNC_PAUSED)
    rig.sync.paused = None
    rig.sync.is_stopped = True
    refused(lambda: rig.execute("activate", row=row), sw.SYNC_PAUSED)
    assert rig.nc.calls == []
    assert rig.raw() == before


def test_a_change_to_the_acl_during_the_checks_is_caught_inside_the_write(rig):
    """Someone unfreezes between the checks and the write: the write re-checks on the file as it is then."""
    rig.ready()
    row = rig.queued("activate")
    real = rig.nc.probe_get

    def probe_get_and_unfreeze():
        rig.writer.set_project_field(PROJECT, "file_store_freeze", False)
        return real()

    rig.nc.probe_get = probe_get_and_unfreeze  # type: ignore[method-assign]
    refused(lambda: rig.execute("activate", row=row), sw.NOT_FROZEN)
    assert "file_store_active" not in rig.project()
    assert rig.sync.index_reset == []


def test_activate_flips_nothing_if_the_gate_closes_during_the_checks(rig):
    rig.ready()
    row = rig.queued("activate")
    real = rig.nc.probe_get

    def probe_get_and_close_the_gate():
        rig.cfg = {}
        return real()

    rig.nc.probe_get = probe_get_and_close_the_gate  # type: ignore[method-assign]
    refused(lambda: rig.execute("activate", row=row), sw.GATE_OFF)
    assert "file_store_active" not in rig.project()


def test_a_failing_index_switch_does_not_undo_the_activation_but_says_so(rig):
    rig.ready()

    def boom(project):
        raise RuntimeError("db locked https://nc.example")

    rig.sync.reset_project_index = boom  # type: ignore[method-assign]
    out = rig.activate()
    assert out["active"] is True
    assert out["index"] == "failed"
    assert "nc.example" not in json.dumps(out)
    assert rig.project()["file_store_active"] is True


def test_the_result_names_what_to_do_next_without_secrets(rig):
    rig.ready()
    out = rig.activate()
    assert out["next"]
    for secret in SECRETS:
        assert secret not in json.dumps(out)


def test_activate_is_per_project_other_projects_are_untouched(rig):
    rig.ready()
    other_before = yaml.safe_load(rig.raw())["projects"]["other"]
    rig.activate()
    assert yaml.safe_load(rig.raw())["projects"]["other"] == other_before


# =================================================================== rollback


def test_rollback_request_needs_an_active_frozen_project(rig):
    refused(lambda: rig.request("rollback"), sw.NOT_ACTIVE)
    rig.activated()
    refused(lambda: rig.request("rollback"), sw.NOT_FROZEN)
    rig.request("freeze")
    out = rig.request("rollback")
    assert out["pending"] is True
    assert "Återställ" in rig.queue.get(out["action_id"])["preview"]


def test_the_rollback_preview_warns_about_later_writes(rig):
    rig.activated()
    rig.request("freeze")
    text = rig.queue.get(rig.request("rollback")["action_id"])["preview"]
    assert "omvänd" in text.lower()


def _active_frozen(rig) -> dict:
    rig.activated()
    rig.request("freeze")
    return rig.queued("rollback")


def test_rollback_removes_the_marker_and_the_freeze_and_keeps_every_vault_copy(rig):
    row = _active_frozen(rig)
    before = {p.relative_to(rig.vault).as_posix(): p.read_bytes() for p in rig.vault.rglob("*") if p.is_file() and ".git/" not in p.as_posix()}
    rig.updates = rig.reloads = 0
    out = rig.execute("rollback", row=row)
    project = rig.project()
    assert "file_store_active" not in project
    assert "file_store_freeze" not in project
    assert project["single_file_store"] is True
    assert rig.updates == 1 and rig.reloads == 1
    assert out["active"] is False
    assert file_store.file_store_mode(rig.acl(), PROJECT, rig.cfg) == file_store.LAYER_VAULT
    after = {p.relative_to(rig.vault).as_posix(): p.read_bytes() for p in rig.vault.rglob("*") if p.is_file() and ".git/" not in p.as_posix()}
    assert after == before


def test_rollback_holds_the_vault_lock_and_flips_once(rig):
    row = _active_frozen(rig)
    held = []
    real = rig.writer.update

    def spy(fn):
        held.append(vault_fs.vault_lock(rig.vault.resolve()).locked())
        return real(fn)

    rig.writer.update = spy  # type: ignore[method-assign]
    rig.execute("rollback", row=row)
    assert held == [True]


def test_rollback_refused_when_nextcloud_has_newer_content_until_a_reverse_ran(rig):
    row = _active_frozen(rig)
    rig.nc.put("docs/a.md", b"written after the activation")
    before = rig.raw()
    refused(lambda: rig.execute("rollback", row=row), sw.REVERSE_NEEDED)
    assert rig.raw() == before
    manifest = rig.state.manifest(PROJECT)
    assert fm.reverse(rig.vault, rig.nc, manifest, apply=True)["clean"] is True
    rig.execute("rollback", row=row)
    assert "file_store_active" not in rig.project()
    assert (rig.vault / "docs" / "a.md").read_bytes() == b"written after the activation"


def test_rollback_refused_for_a_new_file_in_nextcloud(rig):
    row = _active_frozen(rig)
    rig.nc.put("notes/new.md", b"made in nextcloud")
    refused(lambda: rig.execute("rollback", row=row), sw.REVERSE_NEEDED)


def _gone(rig) -> dict:
    """The project is active and frozen, and somebody deleted docs/a.md in Nextcloud afterwards."""
    rig.activated()
    rig.request("freeze")
    del rig.nc.files["docs/a.md"]
    return rig.queued("rollback")


def test_rollback_accepts_a_file_deleted_in_nextcloud_when_the_vault_copy_is_still_the_manifests(rig):
    """The way out of the dead end: the file comes back from the vault copy, which is never deleted."""
    row = _gone(rig)
    rig.execute("rollback", row=row)
    assert "file_store_active" not in rig.project()
    assert (rig.vault / "docs" / "a.md").read_text() == "alpha"


def test_the_rollback_preview_lists_what_will_come_back_and_how_many(rig):
    row = _gone(rig)
    assert "docs/a.md" in row["preview"]
    assert "1" in row["preview"]


def test_the_rollback_preview_names_at_most_twenty_files(rig):
    rig.activated()
    rig.request("freeze")
    for i in range(30):
        (rig.vault / "bulk").mkdir(exist_ok=True)
        (rig.vault / "bulk" / f"f{i:02d}.md").write_text(str(i))
    gitvault.commit(rig.vault, ["bulk"], "bulk")
    rig.state.save_compare(PROJECT, {"green": True, "manifest": fm.vault_manifest(rig.vault).shas}, rig.clock())
    fm.migrate(rig.vault, rig.nc, apply=True)
    for i in range(30):
        del rig.nc.files[f"bulk/f{i:02d}.md"]
    text = rig.queued("rollback")["preview"]
    assert "30" in text
    assert "bulk/f19.md" in text
    assert "bulk/f20.md" not in text


def test_the_preview_shows_a_name_with_control_or_bidi_characters_safely(rig):
    rig.activated()
    rig.request("freeze")
    odd = "docs/a\u202eb.md"
    (rig.vault / odd).write_text("x")
    rig.state.save_compare(PROJECT, {"green": True, "manifest": fm.vault_manifest(rig.vault).shas}, rig.clock())
    del rig.nc.files["docs/a.md"]
    text = rig.queued("rollback")["preview"]
    assert "\u202e" not in text


def test_rollback_refused_when_a_gone_files_vault_copy_was_changed(rig):
    rig.activated()
    rig.request("freeze")
    del rig.nc.files["docs/a.md"]
    (rig.vault / "docs" / "a.md").write_text("edited in the vault after the activation")
    refused(lambda: rig.queued("rollback"), sw.REVERSE_NEEDED)


def test_a_file_deleted_after_the_rollback_was_queued_is_not_something_the_owner_accepted(rig):
    row = _active_frozen(rig)
    del rig.nc.files["docs/a.md"]
    before = rig.raw()
    refused(lambda: rig.execute("rollback", row=row), sw.EXPIRED)
    assert rig.raw() == before


def test_rollback_refused_when_nextcloud_cannot_be_listed(rig):
    from memaix_gateway.connectors.adapters import files_webdav as dav

    row = _active_frozen(rig)
    rig.nc.tree_error = dav.TreeTooLarge("x")
    before = rig.raw()
    refused(lambda: rig.execute("rollback", row=row), sw.NEXTCLOUD_UNREADABLE)
    assert rig.raw() == before


def test_rollback_refused_when_there_are_too_many_files_to_check_inline(rig, monkeypatch):
    row = _active_frozen(rig)
    monkeypatch.setattr(sw, "MAX_INLINE_FILES", 1)
    refused(lambda: rig.execute("rollback", row=row), sw.TOO_MANY_FILES)


def test_rollback_refused_when_not_frozen_or_not_active(rig):
    rig.activated()
    row = {
        "expires_at": (NOW + timedelta(hours=1)).isoformat(), "created_at": NOW.isoformat(),
        "args": {"gone_digest": sw._gone_digest([])},
    }
    refused(lambda: rig.execute("rollback", row=row), sw.NOT_FROZEN)
    rig.request("freeze")
    rig.execute("rollback", row=row)
    refused(lambda: rig.execute("rollback", row=row), sw.NOT_ACTIVE)


@pytest.mark.parametrize("approver", ["bob", "carl", "olga", "nobody", None])
def test_rollback_approver_must_be_an_owner(rig, approver):
    row = _active_frozen(rig)
    before = rig.raw()
    with pytest.raises((sw.SwitchRefused, AccessDenied)):
        rig.execute("rollback", approver, row=row)
    assert rig.raw() == before


def test_rollback_without_confirmation_or_when_expired_does_nothing(rig):
    row = _active_frozen(rig)
    before = rig.raw()
    with pytest.raises(PermissionError):
        rig.execute("rollback", row=row, confirmed=False)
    rig.clock.advance(hours=25)
    refused(lambda: rig.execute("rollback", row=row), sw.EXPIRED)
    assert rig.raw() == before


def test_rollback_does_not_need_the_gate_to_be_on(rig):
    """The way back must work even when someone closed the gate first."""
    row = _active_frozen(rig)
    rig.cfg = {}
    rig.execute("rollback", row=row)
    assert "file_store_active" not in rig.project()


def test_rollback_tells_the_owner_to_reindex_and_says_the_index_is_cleared(rig):
    row = _active_frozen(rig)
    out = rig.execute("rollback", row=row)
    assert "search_reindex" in out["next"]


# =================================================================== resume_sync


def test_resume_when_nothing_is_paused_sends_nothing(rig):
    rig.activated()
    out = rig.request("resume_sync")
    assert out["resumed"] is False
    assert out["reason"] == "not_paused"
    assert rig.nc.calls == []


def test_resume_sends_exactly_one_login_and_lifts_the_pause_only_if_it_works(rig):
    rig.activated()
    rig.sync.paused = "auth"
    out = rig.request("resume_sync")
    assert out["resumed"] is True
    assert [c[0] for c in rig.nc.calls] == ["quota"]
    assert rig.sync.resumed == [PROJECT]


def test_resume_after_a_refused_login_keeps_the_pause_and_never_tries_again_soon(rig):
    rig.activated()
    rig.sync.paused = "auth"
    rig.nc.refuse_login = True
    out = rig.request("resume_sync")
    assert out["resumed"] is False
    assert out["reason"] == "login_refused"
    assert rig.sync.resumed == []
    rig.nc.calls.clear()
    rig.nc.refuse_login = False
    for _ in range(5):
        refused(lambda: rig.request("resume_sync"), sw.COOLDOWN)
    assert rig.nc.calls == []
    rig.mono.t += sw.RESUME_COOLDOWN_S + 1
    assert rig.request("resume_sync")["resumed"] is True


def test_resume_refused_while_all_syncing_is_stopped_until_a_restart(rig):
    rig.activated()
    rig.sync.is_stopped = True
    refused(lambda: rig.request("resume_sync"), sw.SYNC_STOPPED)
    assert rig.nc.calls == []
    assert rig.sync.resumed == []


def test_resume_for_a_project_that_is_not_active_is_refused(rig):
    refused(lambda: rig.request("resume_sync"), sw.NOT_ACTIVE)
    assert rig.nc.calls == []


def test_resume_when_nextcloud_is_unreachable_keeps_the_pause_and_is_not_a_refused_login(rig):
    rig.activated()
    rig.sync.paused = "auth"
    rig.nc.quota_info = lambda: (_ for _ in ()).throw(OSError("down https://nc.example"))  # type: ignore[method-assign]
    out = rig.request("resume_sync")
    assert out["resumed"] is False
    assert out["reason"] == "unreachable"
    assert "nc.example" not in json.dumps(out)
    assert rig.sync.resumed == []


def test_resume_is_paced_by_the_shared_gate(rig):
    rig.activated()
    rig.sync.paused = "auth"
    rig.sync.throttled = 0
    rig.request("resume_sync")
    assert rig.sync.throttled == 1


def test_a_resume_that_cannot_be_saved_leaves_the_pause_and_says_so(rig):
    rig.activated()
    rig.sync.paused = "auth"
    rig.sync.resume_error = RuntimeError("disk full")
    out = rig.request("resume_sync")
    assert out["resumed"] is False
    assert out["reason"] == "not_saved"
    assert rig.sync.paused == "auth"


# =================================================================== review round 1


def _new_comparison_after_queueing(rig, *, vault_change: bool) -> None:
    if vault_change:
        (rig.vault / "docs" / "a.md").write_text("alpha, new")
        rig.nc.put("docs/a.md", b"alpha, new")
    rig.nc.etag = '"root-2"'
    rig.mono.t += 100
    assert rig.request("compare")["green"] is True


@pytest.mark.parametrize("vault_change", [True, False])
def test_an_approval_is_bound_to_the_comparison_it_was_asked_for(rig, vault_change):
    rig.ready()
    row = rig.queued("activate")
    assert row["args"]["vault_digest"] and row["args"]["root_etag"]
    _new_comparison_after_queueing(rig, vault_change=vault_change)
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=row), sw.EXPIRED)
    assert rig.raw() == before
    assert "file_store_active" not in rig.project()


def test_a_waiting_request_is_not_reused_once_the_comparison_has_moved_on(rig):
    rig.ready()
    first = rig.request("activate")
    _new_comparison_after_queueing(rig, vault_change=True)
    (rig.vault / "docs").mkdir(exist_ok=True)
    second = rig.request("activate")
    assert second["action_id"] != first["action_id"]
    assert rig.request("activate")["action_id"] == second["action_id"]


@pytest.mark.parametrize("missing", ["vault_digest", "root_etag", "both"])
def test_activate_without_the_binding_is_refused(rig, missing):
    rig.ready()
    row = rig.queued("activate")
    args = dict(row["args"])
    for key in ("vault_digest", "root_etag"):
        if missing in (key, "both"):
            args.pop(key)
    stripped = {**row, "args": args}
    before = rig.raw()
    refused(lambda: rig.execute("activate", row=stripped), sw.EXPIRED)
    assert rig.raw() == before


def test_the_approved_request_still_works_when_nothing_moved(rig):
    rig.ready()
    row = rig.queued("activate")
    rig.mono.t += 100
    rig.request("compare")  # the same state again: same digest, same ETag
    assert rig.execute("activate", row=row)["active"] is True


def test_freeze_with_the_gate_off_is_refused_not_answered_frozen(rig):
    rig.cfg = {}
    before = rig.raw()
    refused(lambda: rig.request("freeze"), sw.GATE_OFF)
    assert rig.raw() == before
    rig.cfg = {"file_store_routing": "true"}
    refused(lambda: rig.request("freeze"), sw.GATE_OFF)


def test_unfreeze_still_works_with_the_gate_off(rig):
    rig.freeze()
    rig.cfg = {}
    assert rig.request("unfreeze")["frozen"] is False


def test_one_refused_login_stops_a_resume_for_every_project_for_a_minute(rig):
    rig.activated()
    rig.sync.paused = "auth"
    rig.nc.refuse_login = True
    assert rig.request("resume_sync")["reason"] == "login_refused"
    rig.nc.calls.clear()
    refused(lambda: rig.request("resume_sync", project="proj2"), sw.COOLDOWN)
    assert rig.nc.calls == []
    rig.mono.t += sw.RESUME_GLOBAL_COOLDOWN_S + 1
    rig.nc.refuse_login = False
    assert rig.request("resume_sync", project="proj2")["resumed"] is True
    assert [c[0] for c in rig.nc.calls] == ["quota"]


# =================================================================== review round 2


def test_a_rollback_request_has_the_same_cooldown_as_a_comparison(rig):
    _active_frozen(rig)
    rig.mono.t += 100
    rig.request("rollback")
    rig.nc.calls.clear()
    refused(lambda: rig.request("rollback"), sw.TOO_SOON)
    assert rig.nc.calls == []
    rig.mono.t += sw.COMPARE_COOLDOWN_S + 1
    assert rig.request("rollback")["pending"] is True


def test_two_rollback_requests_at_once_are_not_both_let_into_nextcloud(rig):
    rig.activated()
    rig.request("freeze")
    rig.mono.t += 100
    seen = []

    def during_the_reads():
        rig.nc.on_read = None
        try:
            rig.request("rollback")
        except sw.SwitchRefused as exc:
            seen.append(exc.code)

    rig.nc.on_read = during_the_reads
    rig.request("rollback")
    assert seen == [sw.TOO_SOON]  # the slot is blocked before the reads start: the second request never reaches Nextcloud


def test_a_held_rollback_slot_refuses_with_busy_and_sends_nothing(rig):
    rig.activated()
    rig.request("freeze")
    rig.mono.t += 100
    with rig.deps.limits.exclusive((sw.ROLLBACK, PROJECT)):
        refused(lambda: rig.request("rollback"), sw.BUSY)
    assert rig.nc.calls == []


def _lose_manifest(rig) -> None:
    path = rig.tmp / "fs" / f"{PROJECT}.json"
    data = json.loads(path.read_text())
    data.pop("manifest")
    path.write_text(json.dumps(data))


def test_rollback_refused_without_a_manifest_when_the_vault_has_files(rig):
    rig.activated()
    rig.request("freeze")
    row = rig.queued("rollback")
    _lose_manifest(rig)
    del rig.nc.files["docs/a.md"]  # invisible without a manifest
    before = rig.raw()
    refused(lambda: rig.execute("rollback", row=row), sw.NO_COMPARE)
    assert rig.raw() == before
    refused(lambda: rig.queued("rollback"), sw.NO_COMPARE)


def test_rollback_refused_with_an_empty_manifest_when_the_vault_has_files(rig):
    rig.activated()
    rig.request("freeze")
    path = rig.tmp / "fs" / f"{PROJECT}.json"
    data = json.loads(path.read_text())
    data["manifest"] = {}
    path.write_text(json.dumps(data))
    refused(lambda: rig.queued("rollback"), sw.NO_COMPARE)


def test_rollback_without_a_manifest_is_fine_when_the_vault_has_no_user_files(rig):
    """A project that project_create activated with an empty vault never had a manifest."""
    rig.activated()
    rig.request("freeze")
    _lose_manifest(rig)
    for rel in ("README.md", "docs/a.md"):
        (rig.vault / rel).unlink()
    rig.nc.files.clear()
    rig.execute("rollback", row=rig.queued("rollback"))
    assert "file_store_active" not in rig.project()


@pytest.mark.parametrize(
    "char", ["\u200e", "\u200f", "\u061c", "\u200b", "\u2028", "\u2029", "\ufeff", "\x85", "\U000e0041", "\u202e", "\u2066"],
)
def test_the_preview_escapes_invisible_and_direction_characters(rig, char):
    rig.activated()
    rig.request("freeze")
    odd = f"docs/a{char}b.md"
    (rig.vault / odd).write_text("x")
    rig.state.save_compare(PROJECT, {"green": True, "manifest": fm.vault_manifest(rig.vault).shas}, rig.clock())
    fm.migrate(rig.vault, rig.nc, apply=True)
    del rig.nc.files[odd]
    text = rig.queued("rollback")["preview"]
    assert char not in text
    assert f"<U+{ord(char):04X}>" in text


def test_ordinary_non_ascii_names_are_shown_as_they_are(rig):
    rig.activated()
    rig.request("freeze")
    name = "docs/åäö-日本.md"
    (rig.vault / name).write_text("x")
    rig.state.save_compare(PROJECT, {"green": True, "manifest": fm.vault_manifest(rig.vault).shas}, rig.clock())
    fm.migrate(rig.vault, rig.nc, apply=True)
    del rig.nc.files[name]
    assert name in rig.queued("rollback")["preview"]


def test_the_gone_digest_separates_names_with_a_nul_like_the_vault_digest():
    import hashlib

    assert sw._gone_digest(["b", "a"]) == hashlib.sha256(b"a\0b").hexdigest()
    assert sw._gone_digest(["a\nb"]) != sw._gone_digest(["a", "b"])


def test_project_name_patterns_do_not_accept_a_trailing_newline():
    from memaix_gateway import mailbox_admin, nextcloud_provision

    for pattern in (nextcloud_provision._NAME, mailbox_admin._PROJECT_RE):
        assert pattern.fullmatch("itsq")
        assert not pattern.fullmatch("itsq\n")
        assert not pattern.pattern.endswith("$")
