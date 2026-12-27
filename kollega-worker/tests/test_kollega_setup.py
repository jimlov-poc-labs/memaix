# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tester för konfig, claude-upptäckt, hemlighetsfil, tjänstefiler, --check, stop och setup-guiden.

Allt är offline och rör aldrig riktiga hem- eller tillståndskataloger: varje test kör mot en tmp-katalog som "hem", och
launchctl/systemctl/claude/security ersätts av en inspelande `runner`. Ingen riktig tjänst installeras och inget nät används.
Kör: python3 -m pytest kollega-worker/tests -q
"""
import json
import os
import plistlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kollega_worker as kw  # noqa: E402

SECRET = "s3cr3t-v4lue-never-in-files"


def make_exe(path, body="#!/bin/sh\necho 2.1.0\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)
    return str(path)


class Runner:
    """Ersätter subprocess.run: spelar in varje kommando och svarar `claude --version` med en version."""

    def __init__(self, version_rc=0, fail_prefix=None):
        self.calls, self.envs, self.version_rc, self.fail_prefix = [], [], version_rc, fail_prefix

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        self.envs.append(kwargs.get("env"))
        if cmd[-1] == "--version":
            return SimpleNamespace(returncode=self.version_rc, stdout="2.1.0 (Claude Code)\n" if self.version_rc == 0 else "", stderr="")
        if self.fail_prefix and cmd[: len(self.fail_prefix)] == self.fail_prefix:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def good_transport(method, url, headers, body, timeout):
    assert url.endswith("/oauth2/token")
    return 200, b'{"access_token":"AT","expires_in":300}'


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)  # a set value (as on CI runners) would redirect the config dir
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture()
def good_cfg(tmp_path):
    """En komplett, giltig installation på disk (konfigkatalog, hemlighet, claude-stub) inne i tmp_path."""
    claude = make_exe(tmp_path / "bin" / "claude")
    cfgdir = tmp_path / "conf"
    cfgdir.mkdir(mode=0o700)
    secret = cfgdir / "secret"
    kw.write_secret_file(str(secret), SECRET)
    cfg = kw.Config(base_url="https://gw.example", client_id="worker-1", secret_file=str(secret), state_dir=str(tmp_path / "state" / "kollega-worker"),
                    claude_bin=claude, path=f"{os.path.dirname(claude)}:/usr/bin:/bin", config_path=str(cfgdir / "config.json"))
    kw.write_config(cfg)
    return cfg


# ----------------------------------------------------------------------------- konfigvalidering

def valid_data(tmp_path):
    return {"base_url": "https://gw.example", "client_id": "w1", "secret_file": str(tmp_path / "s"), "claude_bin": str(tmp_path / "claude"),
            "state_dir": str(tmp_path / "st")}


def test_valid_config_loads_and_gets_a_default_path(tmp_path):
    cfg = kw.validate_config(valid_data(tmp_path), "/x/config.json")
    assert cfg.path.startswith(str(tmp_path))
    assert cfg.stop_file == str(tmp_path / "st" / "STOP")


@pytest.mark.parametrize("missing", ["base_url", "client_id", "secret_file", "claude_bin"])
def test_config_missing_a_required_field_is_refused(tmp_path, missing):
    data = valid_data(tmp_path)
    del data[missing]
    with pytest.raises(kw.Refuse):
        kw.validate_config(data, "/x")


@pytest.mark.parametrize("key,bad", [
    ("base_url", "http://gw.example"), ("base_url", "ftp://gw.example"), ("claude_bin", "claude"), ("secret_file", "relative/secret"),
    ("state_dir", "relative"), ("client_id", "has space"), ("client_id", "x" * 300), ("path", "/usr/bin:relative"), ("path", "/usr/bin::/bin"),
    ("token_url", "http://idp.example/token"), ("client_id", 5), ("extra", "x"),
])
def test_config_with_unsafe_or_wrong_values_is_refused(tmp_path, key, bad):
    data = {**valid_data(tmp_path), key: bad}
    with pytest.raises(kw.Refuse):
        kw.validate_config(data, "/x")


@pytest.mark.parametrize("mode", [0o666, 0o662, 0o620, 0o602])
def test_config_file_writable_by_others_is_refused(tmp_path, mode):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(valid_data(tmp_path)))
    os.chmod(path, mode)
    with pytest.raises(kw.Refuse):
        kw.load_config(str(path), environ={})


def test_config_file_symlink_garbage_and_wrong_type_are_refused(tmp_path):
    real = tmp_path / "real.json"
    real.write_text(json.dumps(valid_data(tmp_path)))
    os.chmod(real, 0o600)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(kw.Refuse):
        kw.load_config(str(link), environ={})
    real.write_text("{not json")
    with pytest.raises(kw.Refuse):
        kw.load_config(str(real), environ={})
    real.write_text("[1,2]")
    with pytest.raises(kw.Refuse):
        kw.load_config(str(real), environ={})


def test_missing_config_without_env_is_refused_and_env_can_fill_it_in(tmp_path):
    with pytest.raises(kw.Refuse):
        kw.load_config(str(tmp_path / "nope.json"), environ={})
    env = {"KOLLEGA_BASE_URL": "https://gw.example", "KOLLEGA_CLIENT_ID": "w1", "KOLLEGA_CLAUDE_BIN": str(tmp_path / "claude"),
           "KOLLEGA_STATE_DIR": str(tmp_path / "st")}
    cfg = kw.load_config(str(tmp_path / "nope.json"), environ=env)
    assert cfg.client_id == "w1"


def test_env_overrides_the_file(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(valid_data(tmp_path)))
    os.chmod(path, 0o600)
    cfg = kw.load_config(str(path), environ={"KOLLEGA_CLIENT_ID": "other"})
    assert cfg.client_id == "other"


# ----------------------------------------------------------------------------- hemlighetsfil och atomisk skrivning

def test_secret_is_written_with_mode_600_even_under_umask_0(tmp_path):
    old = os.umask(0)
    try:
        kw.write_secret_file(str(tmp_path / "d" / "secret"), SECRET)
    finally:
        os.umask(old)
    assert os.stat(tmp_path / "d" / "secret").st_mode & 0o777 == 0o600
    assert os.stat(tmp_path / "d").st_mode & 0o777 == 0o700
    assert kw.check_secret_file(str(tmp_path / "d" / "secret")) == SECRET


def test_secret_write_is_atomic_failure_keeps_the_old_file_and_leaves_no_temp(tmp_path, monkeypatch):
    path = str(tmp_path / "secret")
    kw.write_secret_file(path, "old-value")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(kw.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        kw.write_secret_file(path, "new-value")
    assert kw.check_secret_file(path) == "old-value"
    assert os.listdir(tmp_path) == ["secret"]


def test_secret_write_replaces_an_existing_loose_file_with_a_600_one(tmp_path):
    path = tmp_path / "secret"
    path.write_text("x")
    os.chmod(path, 0o644)
    kw.write_secret_file(str(path), SECRET)
    assert os.stat(path).st_mode & 0o777 == 0o600


@pytest.mark.parametrize("bad", ["", "two\nlines", "cr\rhere"])
def test_secret_write_refuses_empty_or_multiline(tmp_path, bad):
    with pytest.raises(kw.Refuse):
        kw.write_secret_file(str(tmp_path / "secret"), bad)
    assert not (tmp_path / "secret").exists()


def test_read_secret_refuses_loose_file_and_missing_file_off_macos(good_cfg):
    os.chmod(good_cfg.secret_file, 0o640)
    with pytest.raises(kw.Refuse):
        kw.read_secret(good_cfg)
    os.remove(good_cfg.secret_file)
    with pytest.raises(kw.Refuse):
        kw.read_secret(good_cfg, platform_name="linux")


def test_read_secret_falls_back_to_the_keychain_on_macos_only_without_a_file(good_cfg):
    os.remove(good_cfg.secret_file)
    seen = []

    def runner(cmd, **kwargs):
        seen.append(cmd)
        return SimpleNamespace(returncode=0, stdout="fran-nyckelringen\n", stderr="")

    assert kw.read_secret(good_cfg, runner=runner, platform_name="darwin") == "fran-nyckelringen"
    assert seen[0][0] == "/usr/bin/security"
    failing = SimpleNamespace(returncode=44, stdout="", stderr="")
    with pytest.raises(kw.Refuse):
        kw.read_secret(good_cfg, runner=lambda *a, **k: failing, platform_name="darwin")


# ----------------------------------------------------------------------------- claude-binären

def test_check_claude_bin_accepts_a_sane_binary(tmp_path):
    ok = make_exe(tmp_path / "ok" / "claude")
    assert kw.check_claude_bin(ok) == ok


def test_check_claude_bin_refuses_relative_missing_non_executable_and_world_writable(tmp_path):
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin("claude")
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(str(tmp_path / "missing"))
    plain = tmp_path / "plain"
    plain.write_text("x")
    os.chmod(plain, 0o644)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(str(plain))  # inte körbar
    loose = make_exe(tmp_path / "loose" / "claude")
    os.chmod(loose, 0o777)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(loose)


def test_check_claude_bin_judges_the_symlink_target(tmp_path):
    target = make_exe(tmp_path / "lib" / "cli.js")
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(target)
    assert kw.check_claude_bin(str(link)) == str(link)
    os.chmod(target, 0o777)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(str(link))


# ----------------------------------------------------------------------------- nvm- och PATH-upptäckt

def test_discovery_finds_nvm_newest_first_and_other_common_places(home):
    old = make_exe(home / ".nvm/versions/node/v18.19.0/bin/claude")
    new = make_exe(home / ".nvm/versions/node/v20.20.0/bin/claude")
    single_digit = make_exe(home / ".nvm/versions/node/v9.0.0/bin/claude")
    volta = make_exe(home / ".volta/bin/claude")
    local = make_exe(home / ".local/bin/claude")
    found = kw.discover_claude(str(home), {"PATH": "/usr/bin:/bin"})
    assert found.index(new) < found.index(old) < found.index(single_digit)  # numerisk, inte alfabetisk sortering
    assert {volta, local} <= set(found)


def test_discovery_prefers_path_honours_nvm_dir_and_ignores_non_executables(home, tmp_path):
    on_path = make_exe(tmp_path / "pathbin" / "claude")
    custom_nvm = make_exe(tmp_path / "customnvm/versions/node/v22.1.0/bin/claude")
    dead = home / ".local/bin/claude"
    dead.parent.mkdir(parents=True)
    dead.write_text("x")
    os.chmod(dead, 0o644)
    found = kw.discover_claude(str(home), {"PATH": f"{tmp_path / 'pathbin'}:/usr/bin", "NVM_DIR": str(tmp_path / "customnvm")})
    assert found[0] == on_path
    assert custom_nvm in found
    assert str(dead) not in found
    assert len(found) == len(set(found))


def test_discovery_finds_nothing_in_an_empty_home(home):
    found = kw.discover_claude(str(home), {"PATH": "/nonexistent"})
    assert not [p for p in found if p.startswith(str(home))]


def test_service_path_puts_the_dir_where_claude_was_found_first_not_its_realpath(tmp_path):
    realdir = tmp_path / "lib"
    shim = tmp_path / "nvm" / "bin" / "claude"
    shim.parent.mkdir(parents=True)
    make_exe(realdir / "cli.js")
    shim.symlink_to(realdir / "cli.js")
    make_exe(shim.parent / "node")
    path = kw.service_path_for(str(shim), {"PATH": f"{shim.parent}:/usr/bin"}, "darwin")
    parts = path.split(":")
    assert parts[0] == str(shim.parent)
    assert str(realdir) not in parts
    # /opt/homebrew/bin och /usr/local/bin är med bara om de finns och är betrodda (inte skrivbara för en delad grupp) på den här maskinen.
    assert parts[-2:] == ["/usr/bin", "/bin"]
    assert len(parts) == len(set(parts))
    assert all(os.path.isabs(p) for p in parts)


def test_service_path_adds_the_node_dir_when_node_lives_elsewhere(tmp_path):
    claude = make_exe(tmp_path / "a" / "claude")
    node = make_exe(tmp_path / "b" / "node")
    path = kw.service_path_for(claude, {"PATH": f"{os.path.dirname(node)}:/usr/bin"}, "linux")
    assert path.split(":")[:2] == [os.path.dirname(claude), os.path.dirname(node)]


def test_nvm_trap_claude_is_a_node_script_and_only_works_when_node_is_on_the_service_path(tmp_path):
    """Själva fällan, med riktiga processer: ett `#!/usr/bin/env node`-skript. Utan node i PATH misslyckas --version; med
    service_path_for() (som tar med katalogen) lyckas den. Det är den skillnaden launchd/systemd gör."""
    nvm_bin = tmp_path / "nvm" / "bin"
    claude = make_exe(nvm_bin / "claude", "#!/usr/bin/env node\n")
    make_exe(nvm_bin / "node", '#!/bin/sh\necho "2.1.9 (fake node)"\n')
    with pytest.raises(kw.Refuse):
        kw.claude_version(claude, "/usr/bin:/bin", str(tmp_path))
    svc_path = kw.service_path_for(claude, {"PATH": f"{nvm_bin}:/usr/bin"})
    assert kw.claude_version(claude, svc_path, str(tmp_path)).startswith("2.1.9")


def test_claude_version_runs_in_a_minimal_env_and_fails_closed(tmp_path):
    runner = Runner()
    assert kw.claude_version("/c/claude", "/p", str(tmp_path), runner).startswith("2.1.0")
    assert runner.envs[0] == {"PATH": "/p", "HOME": str(tmp_path)}
    with pytest.raises(kw.Refuse):
        kw.claude_version("/c/claude", "/p", str(tmp_path), Runner(version_rc=1))

    def raises(*a, **k):
        raise subprocess.TimeoutExpired("claude", 30)

    with pytest.raises(kw.Refuse):
        kw.claude_version("/c/claude", "/p", str(tmp_path), raises)


def test_choose_claude_skips_broken_candidates_and_fails_when_none_work(tmp_path):
    bad = make_exe(tmp_path / "bad" / "claude")
    good = make_exe(tmp_path / "good" / "claude")
    seen = []

    class Picky(Runner):
        def __call__(self, cmd, **kwargs):
            if cmd[0] == bad:
                return SimpleNamespace(returncode=127, stdout="", stderr="")
            return super().__call__(cmd, **kwargs)

    chosen, path = kw.choose_claude([bad, good], {"PATH": "/usr/bin"}, str(tmp_path), "linux", Picky(), seen.append)
    assert chosen == good
    assert path.startswith(os.path.dirname(good))
    with pytest.raises(kw.Refuse):
        kw.choose_claude([], {"PATH": "/usr/bin"}, str(tmp_path), "linux", Picky(), seen.append)


# ----------------------------------------------------------------------------- tjänstefiler

def test_launchd_plist_has_absolute_paths_the_service_path_and_no_secret(good_cfg, tmp_path):
    raw = kw.render_launchd_plist(good_cfg, "/usr/bin/python3", "/opt/kw/kollega_worker.py", str(tmp_path))
    data = plistlib.loads(raw)
    assert data["ProgramArguments"] == ["/usr/bin/python3", "-I", "/opt/kw/kollega_worker.py", "--target", "claude", "run"]
    assert data["EnvironmentVariables"]["PATH"] == good_cfg.path
    assert data["EnvironmentVariables"]["KOLLEGA_CONFIG"] == good_cfg.config_path
    assert data["KeepAlive"] is True
    assert SECRET.encode() not in raw
    assert good_cfg.base_url.encode() not in raw  # bas-URL ligger i konfigen, inte i tjänstefilen
    assert all(os.path.isabs(v) for v in (data["StandardOutPath"], data["StandardErrorPath"]))


def test_launchd_plist_escapes_odd_paths_and_refuses_relative_ones(good_cfg):
    odd = "/Users/a & b/<x>/kollega_worker.py"
    data = plistlib.loads(kw.render_launchd_plist(good_cfg, "/usr/bin/python3", odd, "/Users/a"))
    assert data["ProgramArguments"][2] == odd
    with pytest.raises(kw.Refuse):
        kw.render_launchd_plist(good_cfg, "python3", "/opt/kw/kollega_worker.py", "/Users/a")


def test_systemd_unit_has_absolute_paths_escapes_percent_and_holds_no_secret(good_cfg):
    cfg = kw.Config(**{**good_cfg.__dict__, "path": "/opt/100%/bin:/usr/bin"})
    unit = kw.render_systemd_unit(cfg, "/usr/bin/python3", "/opt/kw dir/kollega_worker.py", "/home/u")
    assert 'ExecStart="/usr/bin/python3" "-I" "/opt/kw dir/kollega_worker.py" "--target" "claude" "run"' in unit
    assert 'Environment="PATH=/opt/100%%/bin:/usr/bin"' in unit
    assert "Restart=always" in unit
    assert "NoNewPrivileges=yes" in unit
    assert SECRET not in unit
    assert good_cfg.base_url not in unit


@pytest.mark.parametrize("script", ['/opt/a"b/kollega_worker.py', "/opt/a\nExecStartPre=/bin/evil", "/opt/a\\b/k.py"])
def test_systemd_unit_refuses_paths_that_could_inject_directives(good_cfg, script):
    with pytest.raises(kw.Refuse):
        kw.render_systemd_unit(good_cfg, "/usr/bin/python3", script, "/home/u")


def test_install_service_macos_writes_the_plist_and_runs_launchctl_in_order(good_cfg, home):
    runner = Runner()
    notes = kw.install_service(good_cfg, "darwin", str(home), runner=runner, python="/usr/bin/python3", script="/opt/kw/kollega_worker.py", uid=501)
    path = home / "Library/LaunchAgents" / (kw.LABEL + ".plist")
    assert plistlib.loads(path.read_bytes())["Label"] == kw.LABEL
    assert [c[:2] for c in runner.calls] == [["launchctl", "bootout"], ["launchctl", "bootstrap"], ["launchctl", "kickstart"]]
    assert runner.calls[1] == ["launchctl", "bootstrap", "gui/501", str(path)]
    assert any("launchd" in n for n in notes)


def test_install_service_linux_writes_the_unit_starts_it_and_prints_linger_advice(good_cfg, home):
    runner = Runner()
    notes = kw.install_service(good_cfg, "linux", str(home), runner=runner, python="/usr/bin/python3", script="/opt/kw/kollega_worker.py")
    unit = home / ".config/systemd/user" / kw.UNIT
    assert "ExecStart=" in unit.read_text()
    # `enable --now` startar inte om en redan körande tjänst: ny hemlighet/konfig skulle aldrig laddas. Därför `restart` efteråt.
    assert runner.calls == [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", kw.UNIT],
                            ["systemctl", "--user", "restart", kw.UNIT]]
    assert any("loginctl enable-linger" in n for n in notes)
    assert not any("enable-linger" in " ".join(c) for c in runner.calls)  # vi kör inte sudo-kommandot åt användaren


def test_install_service_without_start_runs_no_service_commands(good_cfg, home):
    runner = Runner()
    kw.install_service(good_cfg, "linux", str(home), runner=runner, start=False, python="/usr/bin/python3", script="/opt/kw/k.py")
    assert runner.calls == []


def test_install_service_with_a_failing_start_is_an_error(good_cfg, home):
    failing = Runner(fail_prefix=["systemctl", "--user", "enable"])
    with pytest.raises(kw.Refuse):
        kw.install_service(good_cfg, "linux", str(home), runner=failing, python="/usr/bin/python3", script="/opt/kw/k.py")


@pytest.mark.parametrize("platform_name,first", [("darwin", "launchctl"), ("linux", "systemctl")])
def test_uninstall_service_stops_and_removes_the_file_and_leaves_config_and_secret(good_cfg, home, platform_name, first):
    kw.install_service(good_cfg, platform_name, str(home), runner=Runner(), python="/usr/bin/python3", script="/opt/kw/k.py")
    path = kw.service_file_path(platform_name, str(home))
    assert os.path.exists(path)
    runner = Runner()
    kw.uninstall_service(platform_name, str(home), runner=runner)
    assert not os.path.exists(path)
    assert runner.calls[0][0] == first
    assert os.path.exists(good_cfg.secret_file)
    assert os.path.exists(good_cfg.config_path)


@pytest.fixture()
def installed(tmp_path):
    """En installation som `setup` skulle ha lämnat den: hemlighet på standardplatsen, markör i tillståndskatalogen."""
    xdg = tmp_path / "xdg"
    cfgdir = xdg / "kollega-worker"
    cfgdir.mkdir(parents=True, mode=0o700)
    claude = make_exe(tmp_path / "bin" / "claude")
    state = tmp_path / "xstate" / "kollega-worker"
    secret = str(cfgdir / "secret")
    kw.write_secret_file(secret, SECRET)
    cfg = kw.Config(base_url="https://gw.example", client_id="worker-1", secret_file=secret, state_dir=str(state), claude_bin=claude,
                    path=f"{os.path.dirname(claude)}:/usr/bin:/bin", config_path=str(cfgdir / "config.json"))
    kw.write_config(cfg)
    os.makedirs(cfg.sandbox_dir, mode=0o700)
    kw.write_state_marker(cfg.state_dir)
    return SimpleNamespace(cfg=cfg, env={"XDG_CONFIG_HOME": str(xdg)}, tmp=tmp_path)


def test_purge_removes_config_secret_and_state(installed):
    kw.purge_files(installed.cfg, installed.env)
    assert not os.path.exists(installed.cfg.state_dir)
    assert not os.path.exists(installed.cfg.secret_file)
    assert not os.path.exists(installed.cfg.config_path)


def test_purge_never_removes_a_state_dir_with_another_name(installed, tmp_path):
    keep = tmp_path / "precious"
    keep.mkdir()
    (keep / "file").write_text("x")
    kw.write_state_marker(str(keep))  # även med markör: fel namn raderas aldrig
    other = kw.Config(**{**installed.cfg.__dict__, "state_dir": str(keep)})
    notes = kw.purge_files(other, installed.env)
    assert (keep / "file").exists()
    assert any("inget raderades" in n for n in notes)


def test_purge_deletes_nothing_without_the_marker_file(installed):
    os.remove(os.path.join(installed.cfg.state_dir, kw.STATE_MARKER))
    notes = kw.purge_files(installed.cfg, installed.env)
    assert os.path.isdir(installed.cfg.state_dir)
    assert os.path.exists(installed.cfg.secret_file)
    assert os.path.exists(installed.cfg.config_path)
    assert any("inget raderades" in n for n in notes)


def test_purge_refuses_a_forged_marker(installed):
    marker = os.path.join(installed.cfg.state_dir, kw.STATE_MARKER)
    with open(marker, "w", encoding="utf-8") as fh:
        fh.write("något annat\n")
    kw.purge_files(installed.cfg, installed.env)
    assert os.path.isdir(installed.cfg.state_dir)


def test_purge_never_deletes_an_unrelated_file_named_as_secret_file(installed, tmp_path):
    """Fall 1: en felkonfigurerad secret_file som pekar på en helt annan fil raderas inte (bara standardplatsen får gå)."""
    other = tmp_path / "important.txt"
    other.write_text("spara mig")
    cfg = kw.Config(**{**installed.cfg.__dict__, "secret_file": str(other)})
    notes = kw.purge_files(cfg, installed.env)
    assert other.read_text() == "spara mig"
    assert any("standardplatsen" in n for n in notes)
    assert not os.path.exists(cfg.state_dir)  # det som ÄR vårt (markerad katalog) togs bort


def test_purge_never_deletes_a_foreign_directory_that_happens_to_be_named_kollega_worker(tmp_path, installed):
    """Fall 2: en främmande katalog som heter kollega-worker men saknar vår markör rörs inte."""
    foreign = tmp_path / "elsewhere" / "kollega-worker"
    foreign.mkdir(parents=True)
    (foreign / "data.db").write_text("kundens data")
    cfg = kw.Config(**{**installed.cfg.__dict__, "state_dir": str(foreign)})
    kw.purge_files(cfg, installed.env)
    assert (foreign / "data.db").read_text() == "kundens data"


def test_purge_never_follows_a_symlink_or_a_trailing_slash_to_the_target(installed, tmp_path):
    """Fall 3: en symlänk (eller en avslutande /) som pekar på en markerad katalog får inte få purge att radera målet."""
    target = tmp_path / "real-target" / "kollega-worker"
    target.mkdir(parents=True)
    (target / "data.db").write_text("viktigt")
    kw.write_state_marker(str(target))
    link = tmp_path / "linkdir"
    link.symlink_to(target.parent)
    dotdot = str(target.parent / ".." / "real-target" / "kollega-worker")
    for state in (str(link / "kollega-worker"), str(link / "kollega-worker") + "/", str(target) + "/", str(target) + "//", dotdot):
        cfg = kw.Config(**{**installed.cfg.__dict__, "state_dir": state})
        kw.purge_files(cfg, installed.env)
        assert (target / "data.db").read_text() == "viktigt", state
    link2 = tmp_path / "kollega-worker"
    link2.symlink_to(target)  # själva state_dir är en symlänk
    kw.purge_files(kw.Config(**{**installed.cfg.__dict__, "state_dir": str(link2)}), installed.env)
    assert (target / "data.db").read_text() == "viktigt"


def test_purge_does_not_delete_a_symlinked_secret_or_config(installed, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("kvar")
    os.remove(installed.cfg.secret_file)
    os.symlink(victim, installed.cfg.secret_file)
    kw.purge_files(installed.cfg, installed.env)
    assert victim.read_text() == "kvar"


# ----------------------------------------------------------------------------- --check

def ready(cfg):
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)


def by_name(results):
    return {name: status for name, status, _ in results}


def test_check_passes_on_a_good_install_and_never_touches_the_job_queue(good_cfg, tmp_path):
    ready(good_cfg)
    urls = []

    def transport(method, url, headers, body, timeout):
        urls.append((method, url))
        return 200, b'{"access_token":"AT","expires_in":300}'

    results = kw.run_check(good_cfg, transport=transport, runner=Runner(), home=str(tmp_path / "home"))
    assert "FAIL" not in by_name(results).values()
    assert urls == [("POST", "https://gw.example/oauth2/token")]  # aldrig /api/kollega/next: ett jobb får inte claimas
    assert kw.print_check(results) == 0


def test_check_output_never_contains_the_secret(good_cfg, tmp_path, capsys):
    ready(good_cfg)
    kw.print_check(kw.run_check(good_cfg, transport=good_transport, runner=Runner(), home=str(tmp_path)))
    assert SECRET not in capsys.readouterr().out


def test_check_fails_closed_on_loose_secret_permissions(good_cfg, tmp_path):
    ready(good_cfg)
    os.chmod(good_cfg.secret_file, 0o644)
    results = kw.run_check(good_cfg, transport=good_transport, runner=Runner(), home=str(tmp_path))
    status = by_name(results)
    assert status["hemlighetsfil (600)"] == "FAIL"
    assert status["gateway (token-utbyte)"] == "FAIL"  # utan hemlighet prövas inget mot nätet
    assert kw.print_check(results) == 1


def test_check_fails_when_claude_does_not_answer(good_cfg, tmp_path):
    ready(good_cfg)
    results = kw.run_check(good_cfg, transport=good_transport, runner=Runner(version_rc=1), home=str(tmp_path))
    assert by_name(results)["claude-binär"] == "FAIL"
    assert kw.print_check(results) == 1


def test_check_fails_when_the_gateway_rejects_the_token_request(good_cfg, tmp_path):
    ready(good_cfg)
    results = kw.run_check(good_cfg, transport=lambda *a: (401, b""), runner=Runner(), home=str(tmp_path))
    assert by_name(results)["gateway (token-utbyte)"] == "FAIL"
    assert kw.print_check(results) == 1


def test_check_fails_when_the_network_is_down(good_cfg, tmp_path):
    ready(good_cfg)

    def down(*a):
        raise OSError("network unreachable")

    results = kw.run_check(good_cfg, transport=down, runner=Runner(), home=str(tmp_path))
    assert by_name(results)["gateway (token-utbyte)"] == "FAIL"


def test_check_fails_when_the_safety_flags_are_missing_from_ask_claude(good_cfg, tmp_path, monkeypatch):
    ready(good_cfg)

    def refuse():
        raise kw.Refuse("ask_claude.py saknar säkerhetsflaggor")

    monkeypatch.setattr(kw, "check_ask_script", refuse)
    results = kw.run_check(good_cfg, transport=good_transport, runner=Runner(), home=str(tmp_path))
    assert by_name(results)["ask_claude (säkerhetsflaggor)"] == "FAIL"


def test_check_with_no_config_fails_and_stops_early(tmp_path, monkeypatch):
    monkeypatch.setenv("KOLLEGA_CONFIG", str(tmp_path / "missing.json"))
    for var in kw.ENV_OVERRIDES.values():
        monkeypatch.delenv(var, raising=False)
    results = kw.run_check()
    assert by_name(results)["konfig"] == "FAIL"
    assert "gateway (token-utbyte)" not in by_name(results)
    assert kw.print_check(results) == 1


def test_check_warns_but_passes_when_stop_is_present(good_cfg, tmp_path):
    ready(good_cfg)
    open(good_cfg.stop_file, "w", encoding="utf-8").close()
    results = kw.run_check(good_cfg, transport=good_transport, runner=Runner(), home=str(tmp_path))
    assert by_name(results)["STOP-fil"] == "WARN"
    assert kw.print_check(results) == 0


def test_dash_dash_check_is_the_same_as_check(monkeypatch):
    called = []
    monkeypatch.setattr(kw, "run_check", lambda: called.append(1) or [("x", "FAIL", "")])
    assert kw.main(["--check"]) == 1
    assert called == [1]


# ----------------------------------------------------------------------------- STOP / resume

@pytest.fixture()
def sandbox_for(good_cfg):
    os.makedirs(good_cfg.sandbox_dir, mode=0o700, exist_ok=True)
    return good_cfg.sandbox_dir


def test_stop_creates_the_stop_file_with_private_dir_and_resume_removes_it(tmp_path):
    state = str(tmp_path / "st")
    assert kw.cmd_stop(state) == 0
    assert os.path.exists(os.path.join(state, "STOP"))
    assert os.stat(state).st_mode & 0o777 == 0o700
    assert kw.cmd_resume(state) == 0
    assert not os.path.exists(os.path.join(state, "STOP"))
    assert kw.cmd_resume(state) == 0  # idempotent


def test_stop_works_even_when_the_config_is_broken(tmp_path):
    broken = tmp_path / "config.json"
    broken.write_text("{nope")
    os.chmod(broken, 0o600)
    env = {"KOLLEGA_CONFIG": str(broken), "XDG_STATE_HOME": str(tmp_path / "xs")}
    assert kw.resolve_state_dir_leniently(env) == str(tmp_path / "xs" / "kollega-worker")


def test_a_stop_file_makes_a_job_refuse_to_start(good_cfg, sandbox_for):
    open(good_cfg.stop_file, "w", encoding="utf-8").close()

    class Gw:
        def call(self, *a, **k):
            return 200, {}

    job = {"id": "a" * 32, "topic": "t1", "question": "q", "target": "claude", "mode": "ask", "sender_role": "web", "claim_token": "x" * 12}
    assert kw.run_job(Gw(), job, sandbox_for, "s", good_cfg, runner=lambda *a, **k: pytest.fail("får inte köras")) == "stopped"


# ----------------------------------------------------------------------------- setup-guiden (allt injicerat, tmp som hem)

EXTRA_ENV: dict = {}  # extra miljövariabler till cmd_setup (sätts med monkeypatch.setitem i enskilda tester)


def setup_args(**over):
    base = {"claude_bin": "", "base_url": "", "client_id": "", "secret_stdin": False, "no_start": False, "audience": "", "token_url": ""}
    return SimpleNamespace(**{**base, **over})


def run_setup(home, platform_name="darwin", args=None, transport=good_transport, runner=None, inputs=("https://gw.example", "worker-1", ""),
              claude=True, secret=SECRET):
    if claude:
        make_exe(home / ".nvm/versions/node/v20.20.0/bin/claude")
    out, runner = [], runner or Runner()
    feed = iter(inputs)
    code = kw.cmd_setup(args or setup_args(), environ={"PATH": "/usr/bin:/bin", **EXTRA_ENV}, home=str(home), platform_name=platform_name, runner=runner,
                        input_fn=lambda prompt: next(feed), secret_fn=lambda: secret, transport=transport, say=out.append)
    return code, out, runner


def test_setup_end_to_end_on_macos_writes_private_files_installs_and_starts(home):
    code, _, runner = run_setup(home, "darwin")
    assert code == 0
    conf = home / ".config/kollega-worker"
    assert os.stat(conf / "secret").st_mode & 0o777 == 0o600
    assert os.stat(conf / "config.json").st_mode & 0o777 == 0o600
    cfg = kw.load_config(str(conf / "config.json"), environ={})
    assert cfg.claude_bin == str(home / ".nvm/versions/node/v20.20.0/bin/claude")
    assert cfg.path.split(":")[0] == str(home / ".nvm/versions/node/v20.20.0/bin")
    plist = plistlib.loads((home / "Library/LaunchAgents" / (kw.LABEL + ".plist")).read_bytes())
    assert plist["EnvironmentVariables"]["PATH"] == cfg.path
    assert [c for c in runner.calls if c[0] == "launchctl"][-1][:2] == ["launchctl", "kickstart"]
    assert (home / ".local/state/kollega-worker/cwd").is_dir()


def test_setup_never_puts_the_secret_in_any_file_but_the_secret_file_nor_in_argv_env_or_output(home):
    code, out, runner = run_setup(home, "linux")
    assert code == 0
    assert all(SECRET not in " ".join(c) for c in runner.calls)
    assert all(SECRET not in json.dumps(e or {}) for e in runner.envs)
    assert all(SECRET not in line for line in out)
    holders = [str(p) for p in home.rglob("*") if p.is_file() and SECRET.encode() in p.read_bytes()]
    assert holders == [str(home / ".config/kollega-worker/secret")]


def test_setup_end_to_end_on_linux_installs_a_systemd_user_unit_and_mentions_linger(home):
    code, out, runner = run_setup(home, "linux")
    assert code == 0
    assert (home / ".config/systemd/user" / kw.UNIT).exists()
    systemctl = [c for c in runner.calls if c[0] == "systemctl"]
    assert systemctl[-1] == ["systemctl", "--user", "restart", kw.UNIT]
    assert any("enable-linger" in line for line in out)


def test_setup_stops_before_installing_a_service_when_the_check_fails(home):
    code, out, runner = run_setup(home, "darwin", transport=lambda *a: (401, b""))
    assert code == 1
    assert not (home / "Library/LaunchAgents").exists()
    assert not [c for c in runner.calls if c[0] == "launchctl"]
    assert any("avbröts" in line for line in out)


def test_setup_refuses_plain_http_and_writes_nothing(home):
    code, _, _ = run_setup(home, "linux", inputs=("http://gw.example", "worker-1", ""))
    assert code == 1
    assert not (home / ".config").exists()


def test_setup_without_a_working_claude_fails_and_writes_nothing(home):
    code, out, _ = run_setup(home, "linux", claude=False)
    assert code == 1
    assert not (home / ".config").exists()
    assert any("claude" in line for line in out)


def test_setup_with_a_claude_that_fails_in_the_minimal_env_is_rejected(home):
    code, _, _ = run_setup(home, "linux", runner=Runner(version_rc=1))
    assert code == 1
    assert not (home / ".config").exists()


def test_setup_refuses_an_unsupported_platform(home):
    assert run_setup(home, "win32")[0] == 1


def test_setup_secret_stdin_requires_the_other_values_as_flags(home):
    assert run_setup(home, "linux", args=setup_args(secret_stdin=True))[0] == 1


def test_setup_no_start_writes_the_unit_but_runs_no_service_commands(home):
    code, _, runner = run_setup(home, "linux", args=setup_args(no_start=True))
    assert code == 0
    assert (home / ".config/systemd/user" / kw.UNIT).exists()
    assert not [c for c in runner.calls if c[0] == "systemctl"]


def test_setup_rerun_replaces_the_secret_atomically_and_keeps_600(home):
    run_setup(home, "linux")
    code, _, _ = run_setup(home, "linux", secret="a-new-secret", args=setup_args(no_start=True))
    assert code == 0
    assert kw.check_secret_file(str(home / ".config/kollega-worker/secret")) == "a-new-secret"


def test_read_secret_interactive_uses_getpass_on_a_tty_and_a_line_otherwise():
    class Tty:
        def isatty(self):
            return True

        def readline(self):
            pytest.fail("får inte läsa stdin på en terminal")

    class Pipe:
        def isatty(self):
            return False

        def readline(self):
            return "  fran-pipe \n"

    assert kw.read_secret_interactive(Tty(), getpass_fn=lambda prompt: " tyst ") == "tyst"
    assert kw.read_secret_interactive(Pipe()) == "fran-pipe"


def test_uninstall_command_without_purge_keeps_data(good_cfg, home, monkeypatch):
    kw.install_service(good_cfg, "linux", str(home), runner=Runner(), python="/usr/bin/python3", script="/opt/kw/k.py")
    monkeypatch.setenv("KOLLEGA_CONFIG", good_cfg.config_path)
    assert kw.cmd_uninstall(SimpleNamespace(purge=False), "linux", str(home), Runner(), lambda line: None) == 0
    assert os.path.exists(good_cfg.secret_file)


def test_purge_with_an_unreadable_config_deletes_nothing(good_cfg, home, monkeypatch):
    monkeypatch.setenv("KOLLEGA_CONFIG", good_cfg.config_path)
    os.chmod(good_cfg.config_path, 0o666)
    assert kw.cmd_uninstall(SimpleNamespace(purge=True), "linux", str(home), Runner(), lambda line: None) == 1
    assert os.path.exists(good_cfg.secret_file)


def test_python_version_gate():
    kw.check_python((3, 9, 0))
    with pytest.raises(kw.Refuse):
        kw.check_python((3, 8, 18))


# ----------------------------------------------------------------------------- audience och token_url (granskning varv 1)

def recording_transport(seen):
    def transport(method, url, headers, body, timeout):
        seen.append((url, body.decode() if body else ""))
        return 200, b'{"access_token":"AT","expires_in":300}'
    return transport


def test_setup_asks_for_the_audience_saves_it_and_uses_it_in_the_check(home):
    """Gatewayn kräver `aud` i token (auth/token.py): setup måste fråga efter, spara och använda den i --check."""
    seen: list = []
    code, _, _ = run_setup(home, "linux", transport=recording_transport(seen), inputs=("https://gw.example", "worker-1", "https://gw.example/mcp"))
    assert code == 0
    cfg = kw.load_config(str(home / ".config/kollega-worker/config.json"), environ={})
    assert cfg.audience == "https://gw.example/mcp"
    assert "audience=https%3A%2F%2Fgw.example%2Fmcp" in seen[0][1]


def test_setup_blank_audience_answer_defaults_to_the_base_url(home):
    code, _, _ = run_setup(home, "linux")
    assert code == 0
    assert kw.load_config(str(home / ".config/kollega-worker/config.json"), environ={}).audience == "https://gw.example"


def test_setup_secret_stdin_has_no_prompt_so_it_uses_the_flag_or_the_base_url(home):
    code, _, _ = run_setup(home, "linux", args=setup_args(secret_stdin=True, base_url="https://gw.example", client_id="w", audience="https://aud.example"),
                           inputs=())
    assert code == 0
    assert kw.load_config(str(home / ".config/kollega-worker/config.json"), environ={}).audience == "https://aud.example"


def test_setup_reads_audience_and_token_url_from_the_environment(home, monkeypatch):
    seen: list = []
    monkeypatch.setitem(EXTRA_ENV, "KOLLEGA_AUDIENCE", "https://env-aud.example")
    monkeypatch.setitem(EXTRA_ENV, "KOLLEGA_TOKEN_URL", "https://auth.example/token")
    code, _, _ = run_setup(home, "linux", transport=recording_transport(seen), inputs=("https://gw.example", "worker-1"))
    assert code == 0
    cfg = kw.load_config(str(home / ".config/kollega-worker/config.json"), environ={})
    assert (cfg.audience, cfg.token_url) == ("https://env-aud.example", "https://auth.example/token")
    assert seen[0][0] == "https://auth.example/token"


def test_setup_rerun_keeps_audience_and_token_url_instead_of_deleting_them(home):
    first = setup_args(audience="https://aud.example", token_url="https://auth.example/token")
    assert run_setup(home, "linux", args=first, transport=recording_transport([]))[0] == 0
    seen: list = []
    code, _, _ = run_setup(home, "linux", args=setup_args(no_start=True), transport=recording_transport(seen), inputs=("", ""))  # bara Enter
    assert code == 0
    cfg = kw.load_config(str(home / ".config/kollega-worker/config.json"), environ={})
    assert (cfg.audience, cfg.token_url, cfg.base_url, cfg.client_id) == ("https://aud.example", "https://auth.example/token", "https://gw.example", "worker-1")
    assert seen[0][0] == "https://auth.example/token"
    assert "audience=https%3A%2F%2Faud.example" in seen[0][1]


def test_setup_refuses_an_audience_with_control_characters_and_writes_no_service(home):
    code, _, runner = run_setup(home, "linux", args=setup_args(audience="https://a\nb"))
    assert code == 1
    assert not [c for c in runner.calls if c[0] == "systemctl"]


def test_setup_writes_the_state_marker_that_purge_requires(home):
    assert run_setup(home, "linux")[0] == 0
    assert kw.marker_ok(str(home / ".local/state/kollega-worker"))
