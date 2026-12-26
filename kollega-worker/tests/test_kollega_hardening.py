# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tester för härdningen efter granskningsvarv 1: omdirigeringar, claude-binärens förtroendekedja (före varje jobb), spärrarna i
preflight/ask-kontrollen, trasig indata från gatewayn, stop/uninstall som inte ljuger och systemd-citering.

Allt är offline (loopback-servrar och låtsas-claude), och varje test är skrivet så att en muterad (borttagen) spärr fäller det.
Kör: python3 -m pytest kollega-worker/tests -q
"""
import http.server
import json
import os
import shutil
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kollega_worker as kw  # noqa: E402

JOB = {"id": "b" * 32, "topic": "t1", "question": "Vad är 2+2?", "claim_token": "tok-" + "x" * 12}  # gitleaks:allow (påhittad testdata)


def make_exe(path, body="#!/bin/sh\necho 2.1.0\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)
    return str(path)


class FakeGateway:
    def __init__(self):
        self.posts = []

    def call(self, method, path, payload=None, timeout=15):
        self.posts.append((method, path, payload))
        return 200, {"status": "ok"}

    def finals(self):
        return [p[2] for p in self.posts if p[2] and p[2]["status"] != "working"]


def never_run(*a, **k):
    pytest.fail("processen får inte startas")


@pytest.fixture()
def cfg(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    claude = make_exe(tmp_path / "bin" / "claude")
    return kw.Config(base_url="https://gw.example", client_id="worker-1", secret_file=str(tmp_path / "conf" / "secret"), state_dir=str(state),
                     claude_bin=claude, path=f"{tmp_path / 'bin'}:/usr/bin:/bin", config_path=str(tmp_path / "conf" / "config.json"))


@pytest.fixture()
def sandbox(cfg):
    os.makedirs(cfg.sandbox_dir, mode=0o700)
    return cfg.sandbox_dir


@pytest.fixture()
def ready_cfg(cfg):
    """En Config där hela preflight går igenom (hemlighet 600 på plats)."""
    kw.write_secret_file(cfg.secret_file, "hemlig-testvarde")
    return cfg


# ----------------------------------------------------------------------------- 3. omdirigeringar nekas, för ALLA anrop

class Recorder(http.server.BaseHTTPRequestHandler):
    hits: list = []

    def do_GET(self):
        self.hits.append((self.command, self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    do_POST = do_GET

    def log_message(self, *args):
        pass


def serve(handler):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture()
def servers():
    """Två loopback-servrar: `origin` (gatewayn) svarar med 302 till `target`; `target` ska aldrig få ett enda anrop."""
    Recorder.hits = []
    target = serve(Recorder)
    target_url = f"http://127.0.0.1:{target.server_port}/stulet"
    state = {"redirect_token": False}

    class Origin(http.server.BaseHTTPRequestHandler):
        def respond(self):
            if self.path.startswith("/oauth2/token") and not state["redirect_token"]:
                body = b'{"access_token":"AT-123","expires_in":300}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(302)
            self.send_header("Location", target_url)
            self.end_headers()

        do_GET = do_POST = respond

        def log_message(self, *args):
            pass

    origin = serve(Origin)
    yield SimpleNamespace(origin=f"http://127.0.0.1:{origin.server_port}", state=state, hits=Recorder.hits)
    origin.shutdown()
    target.shutdown()


def test_a_redirect_on_the_token_call_never_sends_the_client_secret_elsewhere(servers):
    servers.state["redirect_token"] = True
    gw = kw.Gateway(servers.origin, "worker-1", "klienthemlighet", audience="aud")
    with pytest.raises(ConnectionError):
        gw._bearer()
    assert servers.hits == []  # målet fick inget anrop alls, alltså inte heller Authorization-huvudet


@pytest.mark.parametrize("method,path,payload", [("GET", "/api/kollega/next?wait=0", None),
                                                 ("POST", "/api/kollega/answer/" + "a" * 32, {"claim_token": "t", "status": "ok", "answer": "x"}),
                                                 ("POST", "/api/kollega/answer/" + "a" * 32, {"claim_token": "t", "status": "working"})])
def test_a_redirect_on_poll_answer_or_heartbeat_is_an_error_and_the_target_is_never_called(servers, method, path, payload):
    gw = kw.Gateway(servers.origin, "worker-1", "klienthemlighet")
    with pytest.raises(ConnectionError):
        gw.call(method, path, payload)
    assert servers.hits == []


def test_the_gateway_opener_has_no_proxy_and_a_redirect_handler_that_refuses(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://evil.example:3128")
    gw = kw.Gateway("https://gw.example", "c", "s")
    kinds = [type(h).__name__ for h in gw._opener.handlers]
    assert "_NoRedirect" in kinds
    assert "HTTPRedirectHandler" not in kinds  # den vanliga (som följer omdirigeringar) är ersatt
    assert "ProxyHandler" not in kinds  # ingen proxy ur miljön: den skulle se Authorization-huvudet
    assert kw._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example/") is None


def test_a_3xx_from_any_transport_path_is_an_error_not_a_normal_status(monkeypatch):
    gw = kw.Gateway("https://gw.example", "c", "s")

    class Resp:
        status = 301

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""

    monkeypatch.setattr(gw._opener, "open", lambda *a, **k: Resp())
    with pytest.raises(ConnectionError):
        gw._urllib("GET", "https://gw.example/x", {}, None, 1)


# ----------------------------------------------------------------------------- 4. claude-binärens förtroendekedja

def test_a_symlink_in_a_world_writable_dir_to_a_system_binary_is_refused(tmp_path):
    evil = tmp_path / "evil"
    evil.mkdir()
    os.chmod(evil, 0o777)
    link = evil / "claude"
    link.symlink_to("/bin/echo")
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(str(link))


def test_a_real_binary_in_a_world_writable_directory_is_refused(tmp_path):
    exe = make_exe(tmp_path / "wide" / "claude")
    os.chmod(tmp_path / "wide", 0o777)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(exe)


def test_a_clean_link_whose_target_lives_in_a_world_writable_dir_is_refused(tmp_path):
    exe = make_exe(tmp_path / "wide" / "cli.js")
    os.chmod(tmp_path / "wide", 0o777)
    (tmp_path / "ok").mkdir()
    link = tmp_path / "ok" / "claude"
    link.symlink_to(exe)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(str(link))


def test_a_world_writable_ancestor_without_sticky_bit_is_refused_but_a_sticky_one_is_fine(tmp_path):
    outer = tmp_path / "outer"
    exe = make_exe(outer / "inner" / "claude")
    os.chmod(outer, 0o777)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(exe)
    os.chmod(outer, 0o1777)  # som /tmp: andra kan skapa poster men inte byta ut våra
    assert kw.check_claude_bin(exe) == exe


def test_a_binary_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    exe = make_exe(tmp_path / "bin" / "claude")
    kw.check_claude_bin(exe)
    monkeypatch.setattr(kw, "check_dir_chain", lambda directory, what: None)  # bara filens egen ägarkontroll prövas här
    monkeypatch.setattr(kw.os, "getuid", lambda: os.stat(exe).st_uid + 4242)  # "vi" är någon annan än ägaren
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(exe)


def test_a_directory_in_the_chain_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    exe = make_exe(tmp_path / "bin" / "claude")
    monkeypatch.setattr(kw.os, "getuid", lambda: os.stat(exe).st_uid + 4242)
    with pytest.raises(kw.Refuse):
        kw.check_dir_chain(str(tmp_path / "bin"), "test")


def test_a_group_writable_directory_is_refused_when_the_group_is_shared(tmp_path, monkeypatch):
    exe = make_exe(tmp_path / "bin" / "claude")
    os.chmod(tmp_path / "bin", 0o775)
    monkeypatch.setattr(kw, "_private_group", lambda gid: False)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(exe)
    monkeypatch.setattr(kw, "_private_group", lambda gid: True)  # Ubuntus privata användargrupp (umask 002) är OK
    assert kw.check_claude_bin(exe) == exe


def test_every_entry_in_the_service_path_must_be_trusted(tmp_path):
    good = tmp_path / "good"
    bad = tmp_path / "bad"
    good.mkdir()
    bad.mkdir()
    os.chmod(bad, 0o777)
    kw.check_service_path(f"{good}:/usr/bin")
    with pytest.raises(kw.Refuse):
        kw.check_service_path(f"{good}:{bad}:/usr/bin")


def test_trusted_dirs_drops_unsafe_relative_and_missing_entries(tmp_path):
    good = tmp_path / "good"
    bad = tmp_path / "bad"
    good.mkdir()
    bad.mkdir()
    os.chmod(bad, 0o777)
    assert kw.trusted_dirs(f"{bad}:relativ:{tmp_path}/saknas:{good}:") == [str(good)]


def test_setup_never_picks_up_or_runs_a_planted_node_from_an_untrusted_path_dir(tmp_path):
    evil = tmp_path / "evil"
    make_exe(evil / "node", "#!/bin/sh\ntouch " + str(tmp_path / "PWNED") + "\n")
    os.chmod(evil, 0o777)
    claude = make_exe(tmp_path / "good" / "claude")
    path = kw.service_path_for(claude, {"PATH": f"{evil}:/usr/bin:/bin"}, "linux")
    assert str(evil) not in path.split(":")
    assert not (tmp_path / "PWNED").exists()


def test_discovery_ignores_a_claude_on_an_untrusted_path_dir(tmp_path):
    evil = tmp_path / "evil"
    make_exe(evil / "claude")
    os.chmod(evil, 0o777)
    home = tmp_path / "home"
    home.mkdir()
    assert str(evil / "claude") not in kw.discover_claude(str(home), {"PATH": str(evil)})


def test_choose_claude_skips_a_candidate_in_an_untrusted_directory(tmp_path):
    evil = make_exe(tmp_path / "evil" / "claude")
    os.chmod(tmp_path / "evil", 0o777)
    said = []
    with pytest.raises(kw.Refuse):
        kw.choose_claude([evil], {"PATH": "/usr/bin"}, str(tmp_path), "linux", lambda *a, **k: pytest.fail("får inte köras"), said.append)
    assert any("hoppar över" in line for line in said)


# ----------------------------------------------------------------------------- 4b. kontrollen sker före VARJE jobb

def test_guard_detects_a_swapped_binary_between_start_and_a_job(cfg):
    guard = kw.ClaudeGuard(cfg)
    guard.verify()
    replacement = cfg.claude_bin + ".new"
    make_exe(replacement, "#!/bin/sh\necho annan binär\n")
    os.replace(replacement, cfg.claude_bin)
    with pytest.raises(kw.Refuse):
        guard.verify()


def test_guard_detects_changed_content_with_the_same_size_and_mtime(cfg):
    guard = kw.ClaudeGuard(cfg)
    st = os.stat(cfg.claude_bin)
    with open(cfg.claude_bin, "r+", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\necho 9.9.9\n")  # lika lång som originalet
    os.utime(cfg.claude_bin, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert os.stat(cfg.claude_bin).st_size == st.st_size
    with pytest.raises(kw.Refuse):
        guard.verify()


def test_a_job_is_refused_with_a_fixed_code_when_the_binary_dir_becomes_writable_after_start(cfg, sandbox):
    guard = kw.ClaudeGuard(cfg)
    os.chmod(os.path.dirname(cfg.claude_bin), 0o777)
    gw = FakeGateway()
    assert kw.run_job(gw, JOB, sandbox, "s", cfg, runner=never_run, guard=guard) == "claude_untrusted"
    (final,) = gw.finals()
    assert final["status"] == "error"
    assert final["answer"] == "claude_untrusted"


def test_a_job_is_refused_when_the_binary_was_swapped_after_start(cfg, sandbox):
    guard = kw.ClaudeGuard(cfg)
    replacement = cfg.claude_bin + ".new"
    make_exe(replacement, "#!/bin/sh\necho annan\n")
    os.replace(replacement, cfg.claude_bin)
    gw = FakeGateway()
    assert kw.run_job(gw, JOB, sandbox, "s", cfg, runner=never_run, guard=guard) == "claude_untrusted"


def test_a_job_is_refused_when_a_path_entry_turns_unsafe(cfg, sandbox, tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    cfg2 = kw.Config(**{**cfg.__dict__, "path": f"{extra}:{cfg.path}"})
    guard = kw.ClaudeGuard(cfg2)
    os.chmod(extra, 0o777)
    assert kw.run_job(FakeGateway(), JOB, sandbox, "s", cfg2, runner=never_run, guard=guard) == "claude_untrusted"


def test_a_job_without_a_guard_still_gets_the_full_chain_check(cfg, sandbox):
    os.chmod(os.path.dirname(cfg.claude_bin), 0o777)
    assert kw.run_job(FakeGateway(), JOB, sandbox, "s", cfg, runner=never_run) == "claude_untrusted"


def test_a_job_is_refused_when_ask_claude_lost_its_safety_flags(cfg, sandbox, monkeypatch):
    def broken():
        raise kw.Refuse("ask_claude.py saknar säkerhetsflaggor")

    monkeypatch.setattr(kw, "check_ask_script", broken)
    assert kw.run_job(FakeGateway(), JOB, sandbox, "s", cfg, runner=never_run) == "claude_untrusted"


def test_assert_safe_cmd_is_the_last_line_of_defence_in_run_job(cfg, sandbox, monkeypatch):
    """Om build_cmd av något skäl tappar --no-tools får processen inte startas (mutation: assert_safe_cmd borttagen)."""
    good = kw.build_cmd

    def without_no_tools(topic, sb, c):
        return [x for x in good(topic, sb, c) if x != "--no-tools"]

    monkeypatch.setattr(kw, "build_cmd", without_no_tools)
    gw = FakeGateway()
    assert kw.run_job(gw, JOB, sandbox, "s", cfg, runner=never_run) == "claude_untrusted"
    assert gw.finals()[0]["answer"] == "claude_untrusted"


def test_assert_safe_cmd_refuses_each_missing_or_wrong_flag(cfg, sandbox):
    cmd = kw.build_cmd("t1", sandbox, cfg)
    kw.assert_safe_cmd(cmd, sandbox, cfg)
    for broken in ([x for x in cmd if x != "--no-tools"], cmd + ["--web"], cmd + ["--allow-dir", "/"], [cmd[0], *cmd[2:]],
                   [("/tmp" if x == sandbox else x) for x in cmd], [("/bin/sh" if x == cfg.claude_bin else x) for x in cmd]):
        with pytest.raises(kw.Refuse):
            kw.assert_safe_cmd(broken, sandbox, cfg)


# ----------------------------------------------------------------------------- 4c. preflight kör alla spärrar (utan run_check)

def test_preflight_passes_on_a_good_install(ready_cfg):
    sandbox, secret = kw.preflight(ready_cfg)
    assert secret == "hemlig-testvarde"
    assert os.path.isdir(sandbox)


def test_preflight_refuses_when_the_ask_script_check_fails(ready_cfg, monkeypatch):
    def broken(*a):
        raise kw.Refuse("saknar flaggor")

    monkeypatch.setattr(kw, "check_ask_script", broken)
    with pytest.raises(kw.Refuse):
        kw.preflight(ready_cfg)


def test_preflight_refuses_an_untrusted_claude_binary_dir(ready_cfg, monkeypatch):
    # PATH-kontrollen stängs av här så att det är check_claude_bin ensam som måste fälla (annars fångar den andra spärren samma sak).
    monkeypatch.setattr(kw, "check_service_path", lambda path: None)
    os.chmod(os.path.dirname(ready_cfg.claude_bin), 0o777)
    with pytest.raises(kw.Refuse):
        kw.preflight(ready_cfg)


def test_preflight_refuses_a_binary_owned_by_someone_else(ready_cfg, monkeypatch):
    # Katalogkedjans egen ägarkontroll stängs av så att det är binärens ägarkontroll ensam som fäller.
    monkeypatch.setattr(kw, "check_dir_chain", lambda directory, what: None)
    monkeypatch.setattr(kw.os, "getuid", lambda: os.stat(ready_cfg.claude_bin).st_uid + 4242)
    with pytest.raises(kw.Refuse):
        kw.check_claude_bin(ready_cfg.claude_bin)
    monkeypatch.undo()
    assert kw.check_claude_bin(ready_cfg.claude_bin) == ready_cfg.claude_bin


def test_preflight_refuses_an_untrusted_service_path_entry(ready_cfg, tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir()
    os.chmod(bad, 0o777)
    cfg2 = kw.Config(**{**ready_cfg.__dict__, "path": f"{bad}:{ready_cfg.path}"})
    with pytest.raises(kw.Refuse):
        kw.preflight(cfg2)


def test_preflight_refuses_a_loose_secret_and_a_loose_state_dir(ready_cfg):
    os.chmod(ready_cfg.secret_file, 0o644)
    with pytest.raises(kw.Refuse):
        kw.preflight(ready_cfg)
    os.chmod(ready_cfg.secret_file, 0o600)
    os.chmod(ready_cfg.state_dir, 0o755)
    with pytest.raises(kw.Refuse):
        kw.preflight(ready_cfg)


def test_cmd_run_refuses_to_start_and_exits_2_when_preflight_fails(ready_cfg, monkeypatch, capsys):
    monkeypatch.setattr(kw, "load_config", lambda *a, **k: ready_cfg)
    os.chmod(os.path.dirname(ready_cfg.claude_bin), 0o777)
    assert kw.cmd_run() == 2
    assert "vägrar starta" in capsys.readouterr().err


# ----------------------------------------------------------------------------- 1-2. ask-kontrollen kräver spärrarna mot @ och /

ASK_FLAGS = ['"--disable-slash-commands"', '"--settings"', """'{"permissions":{"deny":["Read"]}}'""",
             'env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] = "1"']


def test_the_real_ask_script_passes_the_check_and_has_every_required_marker():
    kw.check_ask_script()
    text = open(kw.ASK, encoding="utf-8").read()
    for marker in kw.REQUIRED_ASK_MARKERS:
        assert marker in text


@pytest.mark.parametrize("flag", ASK_FLAGS + ['"--tools"', '"--setting-sources"', '"--permission-prompts"'])
def test_the_ask_check_refuses_a_script_missing_a_single_marker(tmp_path, flag):
    text = open(kw.ASK, encoding="utf-8").read()
    assert flag in kw.REQUIRED_ASK_MARKERS
    broken = tmp_path / "ask_claude.py"
    broken.write_text(text.replace(flag, "BORTTAGEN"), encoding="utf-8")
    os.chmod(broken, 0o644)
    with pytest.raises(kw.Refuse):
        kw.check_ask_script(str(broken))


def test_a_flag_that_is_only_mentioned_in_prose_does_not_satisfy_the_check(tmp_path):
    """Markörerna är citerade literaler: ett ord i en docstring räcker inte (Simons anmärkning om substring-kontrollen)."""
    text = open(kw.ASK, encoding="utf-8").read()
    for flag in ASK_FLAGS:
        text = text.replace(flag, "BORTTAGEN")
    text = '"""nämner --disable-slash-commands, --settings och CLAUDE_CODE_DISABLE_ATTACHMENTS bara i prosa"""\n' + text
    prose = tmp_path / "ask_claude.py"
    prose.write_text(text, encoding="utf-8")
    os.chmod(prose, 0o644)
    with pytest.raises(kw.Refuse):
        kw.check_ask_script(str(prose))


# ----------------------------------------------------------------------------- risker: trasig indata från gatewayn

class Scripted:
    def __init__(self, status, body):
        self.status, self.body, self.posts = status, body, []

    def call(self, method, path, payload=None, timeout=15):
        if method == "GET":
            return self.status, self.body
        self.posts.append((path, payload))
        return 200, {}


@pytest.mark.parametrize("body", [[], "text", 42, None, [JOB]])
def test_a_200_response_that_is_not_an_object_does_not_crash_the_worker(cfg, sandbox, body):
    gw = kw.Gateway("https://gw.example", "c", "s", transport=lambda m, u, h, b, t: (200, json.dumps(body).encode()))
    gw._token, gw._exp = "AT", 10**12
    slept = []
    nxt = kw.poll_once(gw, sandbox, "s", 1.0, cfg, sleep=slept.append)
    assert nxt >= 1.0  # backar av i stället för att kasta AttributeError


def test_gateway_call_turns_a_non_object_body_into_an_empty_object():
    gw = kw.Gateway("https://gw.example", "c", "s", transport=lambda m, u, h, b, t: (200, b"[1,2]"))
    gw._token, gw._exp = "AT", 10**12
    assert gw.call("GET", "/x") == (200, {})


def test_a_lone_surrogate_in_the_question_is_answered_with_bad_input_before_any_process_starts(cfg, sandbox):
    job = {**JOB, "question": "hej \ud800 hopp"}
    gw = FakeGateway()
    assert kw.run_job(gw, job, sandbox, "s", cfg, runner=never_run) == "bad_input"
    assert gw.finals()[0]["answer"] == "bad_input"
    assert not kw.valid_job(job)


def test_a_broken_job_with_a_valid_envelope_is_answered_not_left_to_expire(cfg, sandbox):
    gw = Scripted(200, {**JOB, "question": "x\ud800"})
    kw.poll_once(gw, sandbox, "s", 1.0, cfg)
    ((path, payload),) = gw.posts
    assert path == "/api/kollega/answer/" + JOB["id"]
    assert payload["status"] == "error"
    assert payload["answer"] == "bad_input"


def test_a_job_without_a_usable_envelope_is_not_answered(cfg, sandbox):
    gw = Scripted(200, {"question": "x", "topic": "t1"})
    kw.poll_once(gw, sandbox, "s", 1.0, cfg, sleep=lambda s: None)
    assert gw.posts == []


def test_a_process_that_cannot_be_started_is_reported_not_crashing(cfg, sandbox):
    def cannot_start(*a, **k):
        raise OSError("exec format error")

    gw = FakeGateway()
    assert kw.run_job(gw, JOB, sandbox, "s", cfg, runner=cannot_start) == "claude_failed"


def test_a_broken_pipe_while_sending_the_question_kills_the_group_and_reports(cfg, sandbox, monkeypatch):
    killed = []
    monkeypatch.setattr(kw, "_kill", lambda proc: killed.append(proc))

    class BrokenPipeProc:
        returncode = None
        pid = 0

        def communicate(self, inp=None, timeout=None):
            raise BrokenPipeError("pipe")

    gw = FakeGateway()
    assert kw.run_job(gw, JOB, sandbox, "s", cfg, runner=lambda *a, **k: BrokenPipeProc(), heartbeat_s=60) == "claude_failed"
    assert len(killed) == 1


# ----------------------------------------------------------------------------- risker: token med radbrytning, loggar

@pytest.mark.parametrize("token", ["abc\nINJECTED", "abc def", "abc\r", "", "å"])
def test_a_token_with_a_newline_or_odd_characters_is_refused(token):
    body = json.dumps({"access_token": token, "expires_in": 300}).encode()
    gw = kw.Gateway("https://gw.example", "c", "s", transport=lambda m, u, h, b, t: (200, body))
    with pytest.raises(ConnectionError):
        gw._bearer()


def test_a_normal_jwt_shaped_token_is_accepted():
    body = json.dumps({"access_token": "eyJhbGciOi.eyJzdWIi_-.c2ln+/=", "expires_in": 300}).encode()
    gw = kw.Gateway("https://gw.example", "c", "s", transport=lambda m, u, h, b, t: (200, body))
    assert gw._bearer().startswith("eyJ")


def test_error_text_with_line_breaks_cannot_forge_log_lines(cfg, sandbox, capsys):
    class Failing:
        def call(self, *a, **k):
            raise ConnectionError("fel\n[FALSK] logg-rad med \x1b[31mfärg")

    kw.poll_once(Failing(), sandbox, "s", 1.0, cfg, sleep=lambda s: None)
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1
    assert "\x1b" not in err
    assert kw.safe_text("a\nb\x00c") == "a?b?c"


def test_check_detail_cannot_carry_line_breaks(ready_cfg):
    def transport(*a):
        raise ConnectionError("rad1\nrad2")

    results = kw.run_check(ready_cfg, transport=transport, runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="2.1.0\n", stderr=""))
    gateway_detail = [d for n, s, d in results if n.startswith("gateway")][0]
    assert "\n" not in gateway_detail


# ----------------------------------------------------------------------------- risker: stop / uninstall ljuger inte

def test_stop_with_a_broken_config_and_its_own_state_dir_reports_failure_and_uses_the_fallback(tmp_path):
    cfgfile = tmp_path / "config.json"
    cfgfile.write_text("{trasig", encoding="utf-8")
    os.chmod(cfgfile, 0o600)
    custom = tmp_path / "egen-state"
    env = {"KOLLEGA_CONFIG": str(cfgfile), "KOLLEGA_STATE_DIR": str(custom), "XDG_STATE_HOME": str(tmp_path / "xs")}
    said = []
    assert kw.cmd_stop_all(env, say=said.append) == 1  # felet syns: inte ett "lyckades"
    assert (tmp_path / "xs" / "kollega-worker" / "STOP").exists()  # reserv: standardkatalogen
    assert (custom / "STOP").exists()  # och den katalog miljön pekar ut
    assert any("VARNING" in line for line in said)


def test_stop_with_a_good_config_succeeds_and_puts_stop_where_the_worker_looks(ready_cfg, tmp_path):
    kw.write_config(ready_cfg)
    env = {"KOLLEGA_CONFIG": ready_cfg.config_path}
    assert kw.cmd_stop_all(env, say=lambda line: None) == 0
    assert os.path.exists(ready_cfg.stop_file)
    assert kw.cmd_resume_all(env) == 0
    assert not os.path.exists(ready_cfg.stop_file)


def test_resume_removes_stop_from_the_fallback_dirs_too(tmp_path):
    cfgfile = tmp_path / "config.json"
    cfgfile.write_text("{trasig", encoding="utf-8")
    os.chmod(cfgfile, 0o600)
    env = {"KOLLEGA_CONFIG": str(cfgfile), "XDG_STATE_HOME": str(tmp_path / "xs")}
    kw.cmd_stop_all(env, say=lambda line: None)
    assert (tmp_path / "xs" / "kollega-worker" / "STOP").exists()
    kw.cmd_resume_all(env)
    assert not (tmp_path / "xs" / "kollega-worker" / "STOP").exists()


def failing_runner(returncode=1, stderr="boom"):
    return lambda cmd, **k: SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)


@pytest.mark.parametrize("platform_name", ["darwin", "linux"])
def test_uninstall_does_not_claim_stopped_when_the_stop_command_fails(ready_cfg, tmp_path, platform_name):
    home = tmp_path / "home"
    home.mkdir()
    kw.install_service(ready_cfg, platform_name, str(home), runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
                       python="/usr/bin/python3", script="/opt/kw/k.py")
    path = kw.service_file_path(platform_name, str(home))
    said = []
    code = kw.cmd_uninstall(SimpleNamespace(purge=False), platform_name, str(home), failing_runner(), said.append)
    assert code == 1
    assert os.path.exists(path)  # tjänstefilen kvar: tjänsten kan fortfarande köra
    assert not any("stoppad" in line for line in said)


@pytest.mark.parametrize("platform_name,message", [("darwin", "Could not find service"), ("linux", "Unit kollega-worker.service not loaded.")])
def test_uninstall_treats_a_service_that_was_not_loaded_as_fine(ready_cfg, tmp_path, platform_name, message):
    home = tmp_path / "home"
    home.mkdir()
    said = []
    assert kw.cmd_uninstall(SimpleNamespace(purge=False), platform_name, str(home), failing_runner(113, message), said.append) == 0
    assert any("stoppad" in line for line in said)


# ----------------------------------------------------------------------------- risker: systemd-citering

def test_dollar_is_doubled_only_in_execstart_not_in_environment(ready_cfg):
    cfg2 = kw.Config(**{**ready_cfg.__dict__, "config_path": "/home/a$b/config.json"})
    unit = kw.render_systemd_unit(cfg2, "/usr/bin/python3", "/opt/k$w/kollega_worker.py", "/home/a$b")
    lines = unit.splitlines()
    assert 'ExecStart="/usr/bin/python3" "-I" "/opt/k$$w/kollega_worker.py" "run"' in lines
    assert 'Environment="HOME=/home/a$b"' in lines
    assert 'Environment="KOLLEGA_CONFIG=/home/a$b/config.json"' in lines


def test_percent_is_doubled_everywhere_in_the_unit(ready_cfg):
    unit = kw.render_systemd_unit(ready_cfg, "/usr/bin/python3", "/opt/k%w/k.py", "/home/a%b")
    assert "/opt/k%%w/k.py" in unit
    assert 'Environment="HOME=/home/a%%b"' in unit


# ----------------------------------------------------------------------------- hjälpare och miljö

def test_scrub_env_also_drops_a_variable_that_contains_the_client_secret():
    out = kw.scrub_env({"PATH": "/bin", "LANG": "has-s3cret-inside", "HOME": "/h"}, "s3cret")
    assert "LANG" not in out


def test_the_worker_blocks_proxy_and_loader_variables_before_ask_claude_runs(cfg, sandbox, monkeypatch):
    seen = {}

    class Spy:
        returncode = 0
        pid = 0

        def communicate(self, inp=None, timeout=None):
            return "svar", ""

    def runner(cmd, **kwargs):
        seen.update(kwargs["env"])
        return Spy()

    for name in ("HTTPS_PROXY", "NODE_OPTIONS", "LD_PRELOAD", "ANTHROPIC_BASE_URL", "DYLD_INSERT_LIBRARIES"):
        monkeypatch.setenv(name, "x")
    assert kw.run_job(FakeGateway(), JOB, sandbox, "s", cfg, runner=runner, heartbeat_s=60) == "ok"
    assert set(seen) <= set(kw.ENV_ALLOWLIST) | {"KW_DEPTH"} | {k for k in seen if k.startswith("LC_")}
    assert seen["PATH"] == cfg.path


def test_shutil_which_is_never_asked_to_search_the_ambient_path_when_nothing_is_trusted(tmp_path, monkeypatch):
    """shutil.which med en tom path-sträng får inte falla tillbaka på miljöns PATH."""
    bad = tmp_path / "bad"
    make_exe(bad / "node")
    os.chmod(bad, 0o777)
    monkeypatch.setenv("PATH", str(bad))
    claude = make_exe(tmp_path / "good" / "claude")
    assert str(bad) not in kw.service_path_for(claude, {"PATH": str(bad)}, "linux").split(":")
    assert shutil.which("node", path="") is None
