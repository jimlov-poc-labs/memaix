# SPDX-License-Identifier: AGPL-3.0-or-later
"""scripts/kollega-setup.py: the owner's server-side steps. Everything runs on temp copies of the config with a FAKE
Hydra runner: no Docker, no network. (The real `hydra create oauth2-client` flags are NOT proven by these tests.)"""

from __future__ import annotations

import importlib.util
import json
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "kollega-setup.py"
spec = importlib.util.spec_from_file_location("kollega_setup", SCRIPT)
ks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ks)

CLIENT = "11111111-2222-3333-4444-555555555555"
SECRET = "".join(["s3cr", "et-from-", "hydra-", "0000"])  # built at runtime: not a real secret, keeps scanners quiet

ACL = """# the access list (hand edited)
users:
  jimmy:
    # admin comment
    admin: true
    password_hash: "x"
    grants:
      acme: owner
projects:
  acme:
    vault: /srv/vaults/acme
"""
MEMAIX = """# main config
server:
  public_url: "https://mcp.example.com"
auth:
  issuer: "https://mcp.example.com"
  resource_server_url: "https://mcp.example.com"
onboarding:
  enabled: true
"""


class FakeHydra:
    """Stands in for `docker compose exec hydra hydra ...`. Records argv, answers like Hydra's JSON output."""

    def __init__(self, fail: bool = False, body: str | None = None):
        self.calls: list[list[str]] = []
        self.fail, self.body = fail, body

    def __call__(self, argv):
        self.calls.append(argv)
        if "delete" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        out = self.body if self.body is not None else json.dumps({"client_id": CLIENT, "client_secret": SECRET})
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture()
def cfg(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    (d / "acl.yaml").write_text(ACL)
    (d / "memaix.yaml").write_text(MEMAIX)
    return d


def run(cfg, hydra, *extra, owner="jimmy", secret=None):
    secret = secret or cfg.parent / "worker.secret"
    return ks.main(["--owner", owner, "--config-dir", str(cfg), "--secret-file", str(secret), *extra], runner=hydra)


def load(cfg):
    return yaml.safe_load((cfg / "acl.yaml").read_text()), yaml.safe_load((cfg / "memaix.yaml").read_text())


def test_a_fresh_run_writes_everything_and_keeps_comments(cfg):
    hydra = FakeHydra()
    assert run(cfg, hydra) == 0
    acl, mem = load(cfg)
    assert acl["projects"]["kollega"] == {}
    assert acl["users"]["kollega-worker"] == {"grants": {"kollega": "collaborator"}}  # nothing else: no password, no admin
    assert acl["users"]["jimmy"]["grants"] == {"kollega": "owner", "acme": "owner"}
    assert acl["service_clients"][CLIENT] == {
        "acts_as": "kollega-worker", "tools": ["kollega_worker_poll", "kollega_worker_answer"], "projects": ["kollega"],
    }
    assert mem["kollega"] == {"enabled": False, "owner_user": "jimmy", "workers": {CLIENT: ["claude"]}}
    assert acl["users"]["jimmy"]["password_hash"] == "x"  # old data untouched
    text = (cfg / "acl.yaml").read_text()
    assert "# the access list (hand edited)" in text
    assert "# admin comment" in text
    assert (cfg / "memaix.yaml").read_text().startswith("# main config")
    assert (cfg / "acl.yaml.bak-kollega").read_text() == ACL


def test_the_secret_goes_to_a_600_file_and_never_to_output_argv_or_config(cfg, capsys, tmp_path):
    hydra = FakeHydra()
    assert run(cfg, hydra) == 0
    secret_file = tmp_path / "worker.secret"
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert secret_file.read_text().strip() == SECRET
    shown = capsys.readouterr()
    assert SECRET not in shown.out + shown.err
    assert all(SECRET not in " ".join(call) for call in hydra.calls)
    assert SECRET not in (cfg / "acl.yaml").read_text() + (cfg / "memaix.yaml").read_text()
    assert not any(SECRET in p.read_text() for p in cfg.iterdir() if p.is_file())


def test_the_hydra_call_is_client_credentials_with_both_audience_forms(cfg):
    hydra = FakeHydra()
    run(cfg, hydra)
    (argv,) = hydra.calls
    assert argv[:7] == ["docker", "compose", "exec", "-T", "hydra", "hydra", "create"]
    assert argv[argv.index("--grant-type") + 1] == "client_credentials"
    auds = [argv[i + 1] for i, a in enumerate(argv) if a == "--audience"]
    assert auds == ["https://mcp.example.com", "https://mcp.example.com/"]
    assert "--client-credentials-grant-access-token-lifespan" not in argv  # not supported by this Hydra version
    assert "--secret" not in argv


def test_a_second_run_changes_nothing_and_creates_no_second_client(cfg, tmp_path):
    hydra = FakeHydra()
    assert run(cfg, hydra) == 0
    before = {p.name: p.read_text() for p in cfg.iterdir() if p.is_file()}
    assert run(cfg, hydra) == 0
    assert len(hydra.calls) == 1
    assert {p.name: p.read_text() for p in cfg.iterdir() if p.is_file()} == before
    assert (tmp_path / "worker.secret").read_text().strip() == SECRET  # the secret file was not rewritten


def test_dry_run_shows_a_diff_and_touches_nothing(cfg, capsys, tmp_path):
    hydra = FakeHydra()
    assert run(cfg, hydra, "--dry-run") == 0
    out = capsys.readouterr().out
    assert hydra.calls == []
    assert not (tmp_path / "worker.secret").exists()
    assert (cfg / "acl.yaml").read_text() == ACL
    assert (cfg / "memaix.yaml").read_text() == MEMAIX
    assert not list(cfg.glob("*.bak-kollega"))
    assert "+  kollega-worker:" in out
    assert "enabled: false" in out


def test_the_feature_stays_off_and_an_existing_enabled_flag_is_not_touched(cfg):
    (cfg / "memaix.yaml").write_text(MEMAIX + "kollega:\n  enabled: true\n  owner_user: jimmy\n")
    assert run(cfg, FakeHydra()) == 0
    _, mem = load(cfg)
    assert mem["kollega"]["enabled"] is True
    assert mem["kollega"]["workers"] == {CLIENT: ["claude"]}


def test_a_second_target_gets_its_own_client_and_entry(cfg, tmp_path):
    assert run(cfg, FakeHydra()) == 0
    other = "99999999-8888-7777-6666-555555555555"
    hydra = FakeHydra(body=json.dumps({"client_id": other, "client_secret": SECRET + "2"}))
    assert run(cfg, hydra, "--target", "codex", secret=tmp_path / "codex.secret") == 0
    acl, mem = load(cfg)
    assert mem["kollega"]["workers"] == {CLIENT: ["claude"], other: ["codex"]}
    assert set(acl["service_clients"]) == {CLIENT, other}


def test_a_conflict_with_existing_entries_stops_before_hydra_is_touched(cfg):
    # The worker user already exists with ANOTHER role on kollega: we must not overwrite it.
    text = ACL.replace("projects:\n", "  kollega-worker:\n    grants:\n      kollega: owner\nprojects:\n")
    (cfg / "acl.yaml").write_text(text)
    hydra = FakeHydra()
    assert run(cfg, hydra) == 2
    assert hydra.calls == []
    assert (cfg / "acl.yaml").read_text() == text


def test_the_owner_must_exist_and_one_owner_only(cfg):
    assert run(cfg, FakeHydra(), owner="ghost") == 2
    (cfg / "memaix.yaml").write_text(MEMAIX + "kollega:\n  owner_user: anna\n")
    hydra = FakeHydra()
    assert run(cfg, hydra) == 2
    assert hydra.calls == []


def test_a_failed_hydra_call_changes_no_file(cfg, tmp_path):
    assert run(cfg, FakeHydra(fail=True)) == 2
    assert (cfg / "acl.yaml").read_text() == ACL
    assert not (tmp_path / "worker.secret").exists()


def test_garbage_from_hydra_is_refused(cfg, tmp_path):
    assert run(cfg, FakeHydra(body="not json")) == 2
    assert run(cfg, FakeHydra(body=json.dumps({"client_id": CLIENT}))) == 2  # no secret in the answer
    assert (cfg / "memaix.yaml").read_text() == MEMAIX


def test_an_existing_secret_file_is_never_overwritten(cfg, tmp_path):
    (tmp_path / "worker.secret").write_text("keep me")
    hydra = FakeHydra()
    assert run(cfg, hydra) == 2
    assert hydra.calls == []
    assert (tmp_path / "worker.secret").read_text() == "keep me"


def test_a_failed_config_write_rolls_back_the_client_and_the_secret_file(cfg, tmp_path, monkeypatch):
    hydra = FakeHydra()
    monkeypatch.setattr(ks, "write_in_place", lambda path, text: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        run(cfg, hydra)
    assert any("delete" in call for call in hydra.calls)
    assert not (tmp_path / "worker.secret").exists()


def test_files_with_flow_style_blocks_are_edited_or_refused_never_corrupted(cfg):
    (cfg / "acl.yaml").write_text("users: {jimmy: {admin: true}}\nprojects: {}\n")
    code = run(cfg, FakeHydra())
    text = (cfg / "acl.yaml").read_text()
    assert code == 2  # a non-empty flow mapping is not edited as text; the user is told
    assert text == "users: {jimmy: {admin: true}}\nprojects: {}\n"


def test_empty_blocks_are_filled_in(cfg):
    (cfg / "acl.yaml").write_text("users:\n  jimmy:\n    admin: true\nprojects: {}\n")
    assert run(cfg, FakeHydra()) == 0
    acl, _ = load(cfg)
    assert acl["projects"] == {"kollega": {}}
    assert acl["users"]["jimmy"]["grants"] == {"kollega": "owner"}


def test_no_secret_or_shell_in_the_script_itself():
    source = SCRIPT.read_text()
    assert "shell=True" not in source
    assert '"--secret"' not in source  # never an argv flag that would carry the secret


def test_write_secret_file_itself_refuses_to_overwrite(tmp_path):
    target = tmp_path / "s"
    target.write_text("old")
    with pytest.raises(FileExistsError):
        ks.write_secret_file(target, "new")
    assert target.read_text() == "old"


def test_a_text_edit_that_does_not_reproduce_the_expected_data_is_never_written(cfg, monkeypatch):
    # Simulate a buggy edit: the inserted text loses the service client. The re-parse check must catch it.
    real = ks.insert_entry
    # (Only when the REAL client id is in play, so the dry check before Hydra still passes and a client does get created.)
    monkeypatch.setattr(
        ks, "insert_entry", lambda text, path, key, value: real(text, path, key, {} if CLIENT in json.dumps(value) else value)
    )
    hydra = FakeHydra()
    assert run(cfg, hydra) == 2
    assert (cfg / "acl.yaml").read_text() == ACL
    assert not list(cfg.glob("*.bak-kollega"))
    assert any("delete" in call for call in hydra.calls)  # and the client created for it is removed again


def test_files_are_rewritten_in_place_same_inode_same_mode(cfg):
    # docker bind-mounts acl.yaml by inode (login-app): a replaced file would leave it reading the old version.
    (cfg / "acl.yaml").chmod(0o640)
    before = {n: ((cfg / n).stat().st_ino, (cfg / n).stat().st_mode) for n in ("acl.yaml", "memaix.yaml")}
    assert run(cfg, FakeHydra()) == 0
    assert {n: ((cfg / n).stat().st_ino, (cfg / n).stat().st_mode) for n in ("acl.yaml", "memaix.yaml")} == before
    assert "kollega" in (cfg / "acl.yaml").read_text()


def test_if_the_second_file_fails_the_first_is_restored_and_the_client_removed(cfg, tmp_path, monkeypatch):
    hydra = FakeHydra()
    real = ks.write_in_place
    calls = []

    def flaky(path, text):
        calls.append(path.name)
        if path.name == "memaix.yaml" and len(calls) == 2:  # the first attempt on the second file only
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(ks, "write_in_place", flaky)
    with pytest.raises(OSError, match="disk full"):
        run(cfg, hydra)
    assert (cfg / "acl.yaml").read_text() == ACL  # restored, not pointing at a deleted client
    assert (cfg / "memaix.yaml").read_text() == MEMAIX
    assert any("delete" in call for call in hydra.calls)
    assert not (tmp_path / "worker.secret").exists()
