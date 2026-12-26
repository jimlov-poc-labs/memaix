#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""kollega_worker.py: arbetaren som låter ChatGPT (på webben) fråga Claude Code på DIN dator eller server.

Vad den gör: hämtar frågor från din Memaix-gateway (long-poll, bara UTGÅENDE https-anrop, ingen port öppnas) och kör varje
fråga mot ask_claude.py, som startar `claude -p` UTAN verktyg. Svaret (högst 16 KB) postas tillbaka. Ett jobb i taget.
Samma fil är också kommandoraden: `kollega-worker setup | --check | stop | resume | uninstall | run`.

FILEN ÄR MEDVETET EN ENDA FIL: tjänsten startas med `python3 -I`, och -I tar bort skriptkatalogen ur sys.path, så en
modul bredvid hade inte gått att importera under launchd/systemd. Ändra inte till flera moduler utan att lösa det.
Samma skäl gäller ask_claude.py, som därför inte importerar något av oss.

SÄKERHETSMODELL (granskning 2026-12-13; spärrarna nedan ska alla vara sanna samtidigt, annars körs ingenting):
  1. Claude körs utan verktyg (`--no-tools`), i en egen TOM arbetskatalog, med `--setting-sources ""` och
     `--permission-prompts none`. Det är inte `--cwd` som skyddar filer, det är att det inte finns några verktyg.
  2. ask_claude.py startas med `python3 -I`, och arbetaren vägrar starta om det skriptet saknar säkerhetsflaggorna
     (inklusive spärrarna mot `@/sökväg`-expansion och snedstrecksfrågor) eller är skrivbart för andra (check_ask_script).
     Varje kommando kontrolleras en sista gång (assert_safe_cmd), och claude-binären och dess katalogkedja kontrolleras
     före VARJE jobb (ClaudeGuard), inte bara vid start.
  3. Klienthemligheten läses bara ur en fil med rättigheter 600 (eller macOS-nyckelringen), aldrig ur argv, miljö eller logg.
     Miljön som claude ärver är en allowlist (scrub_env), inte ett filter: inga proxy-, node- eller länkarvariabler.
     Gatewayn nås utan att följa omdirigeringar (en 3xx är ett fel, aldrig en ny adress som får vår Authorization).
  4. Konfigfilen avgör vart hemligheten skickas och vilken binär som körs: den måste ägas av dig och inte vara skrivbar för andra.
  5. Svaret klipps till 16 KB, fel blir korta fasta koder (stderr från claude vidarebefordras aldrig).
  6. STOP-filen i tillståndskatalogen stänger av allt direkt, även pågående jobb. Saknad eller trasig indata stänger alltid.
  7. Ett jobb åt gången; heartbeat var 30:e sekund; förlorad lease eller kill switch i gatewayn dödar processgruppen.

Konfig: JSON-fil (standard ~/.config/kollega-worker/config.json, byt med KOLLEGA_CONFIG). Miljövariablerna KOLLEGA_BASE_URL,
KOLLEGA_CLIENT_ID, KOLLEGA_TOKEN_URL, KOLLEGA_AUDIENCE, KOLLEGA_SECRET_FILE, KOLLEGA_STATE_DIR och KOLLEGA_CLAUDE_BIN
åsidosätter filen. Hemligheten ligger ALDRIG i konfigen, bara dess filsökväg.
Python 3.9 eller nyare, bara standardbiblioteket.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import glob
import hashlib
import http.client
import json
import os
import plistlib
import re
import secrets as _secrets
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

DIR = os.path.dirname(os.path.abspath(__file__))
ASK = os.path.join(DIR, "ask_claude.py")
VERSION = "0.1.0"
APP = "kollega-worker"
LABEL = "org.memaix.kollega-worker"  # launchd-etikett
UNIT = "kollega-worker.service"  # systemd-enhet

MAX_ANSWER_BYTES = 16 * 1024
CLAUDE_TIMEOUT_S = 900
HEARTBEAT_S = 30
SESSION_TTL_S = 3600  # samma som gatewayns innehålls-TTL
POLL_WAIT_S = 25
MIN_PYTHON = (3, 9)
ID_RE = re.compile(r"[0-9a-f]{32}")
TOPIC_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CLIENT_ID_RE = re.compile(r"[\x21-\x7e]{1,200}")
# Allt som ser ut som en hemlighet tas bort ur miljön som claude ärver (inklusive våra egna KOLLEGA_*-variabler).
SECRETISH = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|BW_|^KOLLEGA_)", re.I)
# Citerade literaler (inte bara ordet): ett ord i en docstring ska inte kunna uppfylla kontrollen. Se ask_claude.py.
REQUIRED_ASK_MARKERS = ('"--tools"', '"--setting-sources"', '"--permission-prompts"', '"none"', "--no-tools",
                        '"--disable-slash-commands"', '"--settings"', """'{"permissions":{"deny":["Read"]}}'""",
                        'env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] = "1"')
# Miljön claude får ärva. MÅSTE vara identisk med ask_claude.ENV_ALLOWLIST (testet test_env_allowlists_are_in_sync).
ENV_ALLOWLIST = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TERM",
                 "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")
ENV_ALLOW_PREFIXES = ("LC_",)
STATE_MARKER = ".kollega-worker-state"  # skrivs bara av setup; purge raderar inget utan den
STATE_MARKER_TEXT = "kollega-worker state dir v1: skapad av `kollega-worker setup`. Utan den här filen raderar `uninstall --purge` ingenting.\n"
TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/=-]{1,4096}")  # en åtkomsttoken med radbrytning eller blanksteg är trasig indata
DEFAULT_SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
CONFIG_KEYS = ("base_url", "client_id", "secret_file", "state_dir", "claude_bin", "path", "token_url", "audience")
# Miljövariabel per konfignyckel: KOLLEGA_<NYCKEL> (KOLLEGA_BASE_URL, KOLLEGA_SECRET_FILE ...). `path` styrs bara av konfigen.
ENV_OVERRIDES = {key: "KOLLEGA_" + key.upper() for key in CONFIG_KEYS if key != "path"}


class Refuse(Exception):
    """Startvägran eller osäker konfiguration. Meddelandet är fast text, aldrig innehåll (och aldrig en hemlighet)."""


# ----------------------------------------------------------------------------- konfiguration

@dataclass(frozen=True)
class Config:
    """Allt arbetaren behöver veta. Byggs bara av load_config(), som validerar och vägrar vid minsta tvekan."""
    base_url: str
    client_id: str
    secret_file: str
    state_dir: str
    claude_bin: str
    path: str  # PATH som claude körs med (och som tjänsten startas med): måste hitta både claude och node
    config_path: str
    token_url: str = ""
    audience: str = ""

    @property
    def stop_file(self) -> str:
        return os.path.join(self.state_dir, "STOP")

    @property
    def sandbox_dir(self) -> str:
        return os.path.join(self.state_dir, "cwd")

    @property
    def projects_dir(self) -> str:
        """Där Claude Code sparar sessionsavskrifter (H4: arbetaren rensar sina egna efter TTL)."""
        return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"), "projects")


def default_config_dir(environ: Optional[Mapping[str, str]] = None, home: Optional[str] = None) -> str:
    env = os.environ if environ is None else environ
    base = env.get("XDG_CONFIG_HOME") or os.path.join(home or os.path.expanduser("~"), ".config")
    return os.path.join(base, APP)


def default_state_dir(environ: Optional[Mapping[str, str]] = None, home: Optional[str] = None) -> str:
    env = os.environ if environ is None else environ
    base = env.get("XDG_STATE_HOME") or os.path.join(home or os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, APP)


def default_config_path(environ: Optional[Mapping[str, str]] = None, home: Optional[str] = None) -> str:
    env = os.environ if environ is None else environ
    return env.get("KOLLEGA_CONFIG") or os.path.join(default_config_dir(env, home), "config.json")


def default_secret_path(environ: Optional[Mapping[str, str]] = None, home: Optional[str] = None) -> str:
    return os.path.join(default_config_dir(environ, home), "secret")


def check_owned_not_writable(path: str, what: str) -> os.stat_result:
    """Gemensam kontroll: vanlig fil (ingen symlänk), ägd av oss, ej skrivbar för grupp/andra."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise Refuse(f"{what} saknas eller går inte att läsa") from exc
    if not stat.S_ISREG(st.st_mode):
        raise Refuse(f"{what} är inte en vanlig fil")
    if st.st_uid != os.getuid():
        raise Refuse(f"{what} ägs av någon annan")
    if st.st_mode & 0o022:
        raise Refuse(f"{what} är skrivbar för andra")
    return st


def _validate_path_list(value: str) -> None:
    parts = value.split(":")
    if not value or any(not p or not os.path.isabs(p) or re.search(r"[\x00-\x1f\x7f\"'\\]", p) for p in parts):
        raise Refuse("path måste vara en lista av absoluta kataloger")


def validate_config(data: dict, config_path: str) -> Config:
    """Fail closed: okända nycklar, saknade fält, fel typer och osäkra värden ger Refuse, aldrig en gissad standard."""
    unknown = set(data) - set(CONFIG_KEYS)
    if unknown:
        raise Refuse("konfigen innehåller okända nycklar")
    for key, value in data.items():
        if not isinstance(value, str):
            raise Refuse(f"konfigvärdet {key} måste vara text")
    for key in ("base_url", "client_id", "secret_file", "claude_bin"):
        if not data.get(key):
            raise Refuse(f"konfigen saknar {key}")
    _require_https(data["base_url"], "base_url")
    if data.get("token_url"):
        _require_https(data["token_url"], "token_url")
    if not CLIENT_ID_RE.fullmatch(data["client_id"]):
        raise Refuse("client_id har ogiltiga tecken")
    state_dir = data.get("state_dir") or default_state_dir()
    for key, value in (("secret_file", data["secret_file"]), ("claude_bin", data["claude_bin"]), ("state_dir", state_dir)):
        if not os.path.isabs(value) or re.search(r"[\x00-\x1f\x7f]", value):
            raise Refuse(f"{key} måste vara en absolut sökväg")
    path = data.get("path") or ":".join((os.path.dirname(data["claude_bin"]),) + DEFAULT_SYSTEM_PATH)
    _validate_path_list(path)
    return Config(base_url=data["base_url"], client_id=data["client_id"], secret_file=data["secret_file"], state_dir=state_dir,
                  claude_bin=data["claude_bin"], path=path, config_path=config_path, token_url=data.get("token_url", ""),
                  audience=data.get("audience", ""))


def load_config(path: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> Config:
    """Läser konfigfilen (måste vara vår, ej skrivbar för andra) och lägger miljövariabler ovanpå. Saknas filen
    får miljön ensam duga, men då krävs fortfarande alla obligatoriska fält."""
    env = os.environ if environ is None else environ
    path = path or default_config_path(env)
    data: dict = {}
    if os.path.lexists(path):
        check_owned_not_writable(path, "konfigfilen")
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (OSError, ValueError) as exc:
            raise Refuse("konfigfilen är inte giltig JSON") from exc
        if not isinstance(loaded, dict):
            raise Refuse("konfigfilen måste vara ett JSON-objekt")
        data = loaded
    for key, var in ENV_OVERRIDES.items():
        if env.get(var):
            data[key] = env[var]
    data.setdefault("secret_file", default_secret_path(env))
    return validate_config(data, path)


def atomic_write(path: str, data: bytes, mode: int) -> None:
    """Skriver en fil atomiskt: temporärfil i SAMMA katalog skapad med O_EXCL och rätt rättigheter från första byten
    (aldrig en stund med vidare rättigheter), fsync, sedan os.replace. Mode sätts med fchmod så att umask inte spelar roll."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = os.path.join(directory, f".{os.path.basename(path)}.{_secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.remove(tmp)
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_secret_file(path: str, value: str) -> None:
    if not value or "\n" in value or "\r" in value:
        raise Refuse("hemligheten är tom eller innehåller radbrytning")
    atomic_write(path, (value + "\n").encode("utf-8"), 0o600)


# ----------------------------------------------------------------------------- säkerhetskontroller

def check_secret_file(path: str) -> str:
    """Hemlighetsfilen måste vara en vanlig fil (ingen symlänk), ägd av oss, med rättigheter 600 (ingen grupp/andra-bit)."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise Refuse("hemlighetsfilen är inte en vanlig fil")
    if st.st_uid != os.getuid():
        raise Refuse("hemlighetsfilen ägs av någon annan")
    if st.st_mode & 0o077:
        raise Refuse("hemlighetsfilen har för vida rättigheter (kräver 600)")
    with open(path, encoding="utf-8") as fh:
        value = fh.read().strip()
    if not value:
        raise Refuse("hemlighetsfilen är tom")
    return value


def read_secret(cfg: Config, runner: Callable = subprocess.run, platform_name: str = sys.platform) -> str:
    """Hemligheten ur filen; saknas filen på macOS tas den ur nyckelringen (konto kollega, tjänst kollega-worker).
    På andra system, eller om båda saknas, vägrar vi. Hemligheten kommer på stdout från `security`, aldrig argv."""
    if os.path.lexists(cfg.secret_file):
        return check_secret_file(cfg.secret_file)
    if platform_name != "darwin":
        raise Refuse("hemlighetsfilen saknas")
    try:
        out = runner(["/usr/bin/security", "find-generic-password", "-a", "kollega", "-s", "kollega-worker", "-w"],
                     capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refuse("ingen hemlighetsfil och ingen nyckelring") from exc
    value = out.stdout.strip()
    if out.returncode != 0 or not value:
        raise Refuse("hemligheten saknas")
    return value


def check_ask_script(path: str = ASK) -> None:
    """Vägrar köra om ask_claude.py saknar säkerhetsflaggorna (se REQUIRED_ASK_MARKERS) eller går att skriva för andra."""
    st = os.stat(path)
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise Refuse("ask_claude.py ägs av någon annan eller är skrivbar för andra")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if any(marker not in text for marker in REQUIRED_ASK_MARKERS):
        raise Refuse("ask_claude.py saknar säkerhetsflaggor")


def _private_group(gid: int) -> bool:
    """Sant om gruppen är vår egen primärgrupp utan andra medlemmar (Ubuntus "user private group", umask 002).
    En grupp som delas med andra, t.ex. `admin` eller `staff`, räknas som andra och duger inte som skrivrätt."""
    if gid != os.getgid():
        return False
    try:
        import grp  # bara Unix; paketet stöder inte Windows
        members = grp.getgrgid(gid).gr_mem
    except (ImportError, KeyError):
        return False
    return all(m == getpass.getuser() for m in members)


def _check_dir_entry(path: str, strict: bool, what: str) -> None:
    """En katalog i kedjan. `strict` (katalogen som håller binären/PATH-posten): ingen skrivrätt för grupp eller andra.
    Förfäder: andra får inte skriva (utom med sticky bit, som /tmp), och grupp bara om gruppen är vår privata eller ägaren root."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise Refuse(f"{what}: en katalog i kedjan går inte att läsa") from exc
    if st.st_uid not in (0, os.getuid()):
        raise Refuse(f"{what}: en katalog i kedjan ägs av någon annan")
    if stat.S_ISLNK(st.st_mode):
        return  # länken själv är ägarkontrollerad ovan; målets kedja kontrolleras separat via realpath
    if not stat.S_ISDIR(st.st_mode):
        raise Refuse(f"{what}: en post i kedjan är inte en katalog")
    group_ok = _private_group(st.st_gid)
    if strict:
        if st.st_mode & 0o002 or (st.st_mode & 0o020 and not group_ok):
            raise Refuse(f"{what}: katalogen är skrivbar för andra")
        return
    if st.st_mode & stat.S_ISVTX:
        return  # sticky bit (som /tmp): andra kan skapa poster men inte byta ut eller ta bort våra
    if st.st_mode & 0o002:
        raise Refuse(f"{what}: en katalog i kedjan är skrivbar för andra")
    if st.st_mode & 0o020 and not group_ok and st.st_uid != 0:
        raise Refuse(f"{what}: en katalog i kedjan är skrivbar för en delad grupp")


def check_dir_chain(directory: str, what: str) -> None:
    """Hela kedjan upp till / för en katalog, både som den är skriven och efter att symlänkar lösts upp (en 0777-katalog
    någonstans i kedjan låter vem som helst byta ut binären under oss). Bladkatalogen är strikt, förfäderna något mildare."""
    if not os.path.isabs(directory):
        raise Refuse(f"{what}: kräver absolut sökväg")
    for leaf in dict.fromkeys((os.path.normpath(directory), os.path.realpath(directory))):
        cur = leaf
        while True:
            _check_dir_entry(cur, strict=(cur == leaf), what=what)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent


def _chain_dirs(path: str, what: str) -> list:
    """Katalogerna som håller varje led i en symlänkskedja (claude -> .../cli.js -> ...), inklusive målet. Länkarna själva
    måste ägas av oss eller root. Max 40 led (cykel = vägran)."""
    dirs, cur = [], path
    for _ in range(40):
        dirs.append(os.path.dirname(cur))
        if not os.path.islink(cur):
            return dirs
        if os.lstat(cur).st_uid not in (0, os.getuid()):
            raise Refuse(f"{what}: en symlänk ägs av någon annan")
        cur = os.path.normpath(os.path.join(os.path.dirname(cur), os.readlink(cur)))
    raise Refuse(f"{what}: för många symlänkar")


def check_claude_bin(path: str) -> str:
    """claude-binären: absolut sökväg, en körbar vanlig fil (efter att symlänkar lösts upp), ägd av oss eller root och
    inte skrivbar för grupp/andra, OCH varje katalog i kedjan (för varje symlänksled och målet) måste vara betrodd
    (check_dir_chain). Under nvm är den en symlänk till ett node-skript; det är målet som kontrolleras."""
    if not os.path.isabs(path):
        raise Refuse("claude-binären måste anges med absolut sökväg")
    real = os.path.realpath(path)
    try:
        st = os.stat(real)
    except OSError as exc:
        raise Refuse("claude-binären finns inte") from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(real, os.X_OK):
        raise Refuse("claude-binären är inte en körbar fil")
    if st.st_uid not in (os.getuid(), 0) or st.st_mode & 0o022:
        raise Refuse("claude-binären ägs av någon annan eller är skrivbar för andra")
    try:
        chain = _chain_dirs(path, "claude-binären")
    except OSError as exc:
        raise Refuse("claude-binären går inte att granska") from exc
    for directory in dict.fromkeys(chain + [os.path.dirname(real)]):
        check_dir_chain(directory, "claude-binären")
    return path


def check_service_path(path: str) -> None:
    """Varje post i PATH som claude körs med måste vara en betrodd katalog: annars kan en planterad `node` (eller annat som
    `claude` startar) i en skrivbar katalog köras i stället för den riktiga."""
    for entry in path.split(":"):
        check_dir_chain(entry, f"PATH-posten {entry}")


def trusted_dirs(path: str) -> list:
    """De poster i en PATH-sträng som klarar check_dir_chain. Används vid setup så att `which` aldrig hittar något i en
    opålitlig katalog och så att tjänstens PATH bara innehåller betrodda kataloger."""
    out = []
    for entry in path.split(":"):
        try:
            if entry and os.path.isabs(entry):
                check_dir_chain(entry, "PATH")
                out.append(entry)
        except Refuse:
            continue
    return out


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ClaudeGuard:
    """Låser fast VILKEN claude som godkändes vid start (realpath, inode, storlek, ändringstid och sha256) och kontrollerar före
    varje jobb att den är densamma och att hela kedjan fortfarande är betrodd. Ändras binären (t.ex. en uppdatering) vägrar
    arbetaren jobb tills tjänsten startats om, hellre än att köra något som inte godkändes."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.fingerprint = self._measure()

    def _measure(self) -> tuple:
        check_claude_bin(self.cfg.claude_bin)
        check_service_path(self.cfg.path)
        real = os.path.realpath(self.cfg.claude_bin)
        st = os.stat(real)
        return (real, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, _sha256_file(real))

    def verify(self) -> None:
        if self._measure() != self.fingerprint:
            raise Refuse("claude-binären har ändrats sedan start")


def check_sandbox(path: str, home: Optional[str] = None) -> str:
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Refuse("arbetskatalogen är inte en privat vanlig katalog")
    if os.path.realpath(path) == os.path.realpath(home or os.path.expanduser("~")):
        raise Refuse("arbetskatalogen får inte vara hemkatalogen")
    for name in (".claude", "CLAUDE.md", ".git", ".mcp.json"):
        if os.path.lexists(os.path.join(path, name)):
            raise Refuse("arbetskatalogen ska vara tom (ingen .claude eller CLAUDE.md)")
    return os.path.realpath(path)


def check_state_dir(path: str) -> None:
    """Tillståndskatalogen (STOP, sessioner, loggar) ska vara en privat vanlig katalog, inte en symlänk."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Refuse("tillståndskatalogen är inte en privat vanlig katalog")


def build_cmd(topic: str, sandbox: str, cfg: Config) -> list[str]:
    return [sys.executable, "-I", ASK, topic, "--prefix", "gpt", "--no-tools", "--source", "ChatGPT (webben)",
            "--cwd", sandbox, "--state-dir", cfg.state_dir, "--claude-bin", cfg.claude_bin,
            "--timeout", str(CLAUDE_TIMEOUT_S), "--max-calls", "8"]


def assert_safe_cmd(cmd: list[str], sandbox: str, cfg: Config) -> None:
    """Sista spärren före körning: varje säkerhetsflagga måste finnas med rätt värde, annars körs inget."""
    if len(cmd) < 3 or cmd[1] != "-I" or cmd[2] != ASK:
        raise Refuse("kommandot saknar -I eller pekar fel")
    if "--no-tools" not in cmd or "--allow-dir" in cmd or "--web" in cmd:
        raise Refuse("kommandot saknar --no-tools")
    for flag, want in (("--prefix", "gpt"), ("--cwd", sandbox), ("--state-dir", cfg.state_dir), ("--claude-bin", cfg.claude_bin)):
        if flag not in cmd or cmd[cmd.index(flag) + 1 : cmd.index(flag) + 2] != [want]:
            raise Refuse(f"kommandot saknar {flag}")


def scrub_env(env: dict, secret: str = "", path: Optional[str] = None) -> dict:  # nosec B107 -- tom standard, inte en hemlighet
    """Miljön som ask_claude.py (och därmed claude) ärver: en ALLOWLIST, så att NODE_OPTIONS, LD_PRELOAD, DYLD_*,
    ANTHROPIC_BASE_URL, proxyvariabler och liknande aldrig följer med. Dessutom bort: allt som ser ut som nyckel/token/hemlighet
    och varje variabel som innehåller klienthemligheten. KW_DEPTH (loopskyddet) släpps igenom till ask_claude.py.
    PATH sätts från konfigen så att körningen är densamma oavsett hur arbetaren startades."""
    allowed = set(ENV_ALLOWLIST) | {"KW_DEPTH"}
    out = {k: v for k, v in env.items()
           if (k in allowed or k.startswith(ENV_ALLOW_PREFIXES)) and not SECRETISH.search(k) and not (secret and secret in v)}
    out["PATH"] = path or env.get("PATH", ":".join(DEFAULT_SYSTEM_PATH))
    return out


def clip_answer(text: str, limit: int = MAX_ANSWER_BYTES) -> str:
    data = text.strip().encode("utf-8")
    if len(data) <= limit:
        return data.decode("utf-8")
    return data[:limit].decode("utf-8", errors="ignore")


def map_error(stderr: str, returncode: int, timed_out: bool = False) -> str:
    """Kort felkod. Texten från ask_claude används bara för att välja kod och skickas aldrig vidare.
    Strängarna här måste matcha felmeddelandena i ask_claude.py (testet test_map_error_matches_ask_claude_messages)."""
    if timed_out or "svarade inte inom" in stderr:
        return "timeout"
    if "STOP-filen" in stderr:
        return "stopped"
    if "tak nått" in stderr:
        return "topic_limit"
    if "ogiltig" in stderr or "tom fråga" in stderr:
        return "bad_input"
    if "för djup kedja" in stderr:
        return "too_deep"
    return "claude_failed"


# ----------------------------------------------------------------------------- städning (H4: sessionsavskrifter)

def project_slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def cleanup_sessions(sandbox: str, projects: str, state: str, now: Optional[float] = None, ttl: int = SESSION_TTL_S) -> int:
    """Rensar bara egna spår: state claude-gpt-*.json och sessionsfiler i projects/<slug av just sandboxen>,
    äldre än TTL. Kontrollerar den upplösta sökvägen innan något raderas."""
    now = time.time() if now is None else now
    removed = 0
    pdir = os.path.join(projects, project_slug(os.path.realpath(sandbox)))
    pdir_ok = os.path.isdir(pdir) and not os.path.islink(pdir) and os.path.dirname(os.path.realpath(pdir)) == os.path.realpath(projects)
    if os.path.isdir(state):
        for name in os.listdir(state):
            full = os.path.join(state, name)
            if not re.fullmatch(r"claude-gpt-[A-Za-z0-9._-]{1,60}\.json", name) or os.path.islink(full):
                continue
            if now - os.lstat(full).st_mtime < ttl:
                continue
            try:
                with open(full, encoding="utf-8") as fh:
                    sid = json.load(fh).get("session")
            except (OSError, ValueError):
                sid = None
            if pdir_ok and isinstance(sid, str) and re.fullmatch(r"[0-9a-f-]{36}", sid):
                removed += _rm(os.path.join(pdir, sid + ".jsonl"))
                removed += _rm(os.path.join(pdir, sid), tree=True)
            removed += _rm(full)
    if pdir_ok:
        for name in os.listdir(pdir):
            full = os.path.join(pdir, name)
            if not os.path.islink(full) and now - os.lstat(full).st_mtime >= ttl:
                removed += _rm(full, tree=os.path.isdir(full))
    return removed


def _rm(path: str, tree: bool = False) -> int:
    try:
        if os.path.islink(path):
            return 0
        if tree and os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.isfile(path):
            os.remove(path)
        else:
            return 0
        return 1
    except OSError:
        return 0



# ----------------------------------------------------------------------------- gateway-klient

def _require_https(url: str, name: str) -> None:
    if any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in url):
        raise Refuse(f"{name} måste vara https")  # backslash, blanksteg eller kontrolltecken: tolkas olika av olika parsers
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if not host or parsed.username is not None or parsed.password is not None:
        raise Refuse(f"{name} måste vara https")
    if parsed.scheme == "https" or (parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        return
    raise Refuse(f"{name} måste vara https")


USER_AGENT = "kollega-worker/1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Följer ALDRIG en omdirigering. urllib skickar annars med Authorization till den nya adressen, och en 302 på token-anropet
    skulle då ge klienthemligheten till en annan värd. Returnerar None => urllib lyfter svaret som ett HTTPError (3xx)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def safe_text(value: object, limit: int = 80) -> str:
    """Text som är säker att skriva i en logg: bara synliga ASCII-tecken (inga radbrytningar som kan förfalska loggrader)."""
    return re.sub(r"[^\x20-\x7e]", "?", str(value))[:limit]


class Gateway:
    """Tunn HTTP-klient. `transport(method, url, headers, body, timeout) -> (status, bytes)` byts ut i test."""

    def __init__(self, base_url: str, client_id: str, secret: str, transport=None, token_url: str | None = None, audience: str = ""):
        _require_https(base_url, "KOLLEGA_BASE_URL")
        if token_url:
            _require_https(token_url, "KOLLEGA_TOKEN_URL")
        self.base = base_url.rstrip("/")
        self.client_id, self._secret, self.audience = client_id, secret, audience
        self.token_url = token_url or self.base + "/oauth2/token"
        self._ctx = ssl.create_default_context()
        # Egen opener: ingen omdirigering, och ingen proxy ur miljön (en proxy skulle se Authorization-huvudet).
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=self._ctx), _NoRedirect())
        self._transport = transport or self._urllib
        self._token, self._exp = "", 0.0

    def _urllib(self, method, url, headers, body, timeout):
        headers = {"User-Agent": USER_AGENT, **headers}  # Cloudflare nekar standard-UA för Python-urllib
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:  # noqa: S310  # nosec B310 -- schemat är redan låst till https (eller http mot loopback) av _require_https()
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except http.client.HTTPException as exc:
            raise ConnectionError("http protocol error") from exc
        if 300 <= status < 400:
            raise ConnectionError("redirect refused")  # gatewayn ska aldrig omdirigera; en 3xx är ett fel, aldrig ett nytt mål
        return status, raw

    def _bearer(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        basic = base64.b64encode(f"{urllib.parse.quote(self.client_id, safe='')}:{urllib.parse.quote(self._secret, safe='')}".encode()).decode()
        form = {"grant_type": "client_credentials"}
        if self.audience:
            form["audience"] = self.audience
        status, raw = self._transport("POST", self.token_url, {"Authorization": "Basic " + basic,
                                      "Content-Type": "application/x-www-form-urlencoded"}, urllib.parse.urlencode(form).encode(), 20)
        if status != 200:
            raise ConnectionError(f"token {status}")
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not TOKEN_RE.fullmatch(data["access_token"]):
                raise ConnectionError("token response without a usable access_token")  # tom, radbrytning eller konstiga tecken
            expires_in = int(data.get("expires_in", 300))
        except (ValueError, TypeError) as exc:  # not JSON, or expires_in null/garbage: back off, don't die
            raise ConnectionError("unusable token response") from exc
        self._token, self._exp = data["access_token"], time.time() + expires_in
        return self._token

    def call(self, method: str, path: str, payload: dict | None = None, timeout: float = 15) -> tuple[int, dict]:
        headers = {"Authorization": "Bearer " + self._bearer()}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, raw = self._transport(method, self.base + path, headers, body, timeout)
        if status in (401, 403):
            self._token = ""  # nosec B105 -- tömmer cachad token, ingen hårdkodad hemlighet; hämta ny token vid nästa varv
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            return status, {}
        return status, (parsed if isinstance(parsed, dict) else {})  # ett 200-svar som inte är ett objekt är obrukbart, inte ett krasch


# ----------------------------------------------------------------------------- ett jobb

def _encodable(text: str) -> bool:
    """Frågan skickas som UTF-8 till ask_claude.py. En ensam surrogat (\\ud800) går inte att koda och skulle kasta EFTER att
    processen startats, så det avgörs här, före start."""
    try:
        text.encode("utf-8")
    except UnicodeError:
        return False
    return True


def job_envelope_ok(job: dict) -> bool:
    """Räcker för att kunna posta ett FEL på jobbet (giltigt id och claim_token), även om resten är trasigt."""
    return (isinstance(job.get("id"), str) and bool(ID_RE.fullmatch(job["id"]))
            and isinstance(job.get("claim_token"), str) and 8 <= len(job["claim_token"]) <= 200)


def valid_job(job: dict) -> bool:
    q = job.get("question")
    return (job_envelope_ok(job) and isinstance(job.get("topic"), str)
            and bool(TOPIC_RE.fullmatch(job["topic"])) and isinstance(q, str) and 0 < len(q) <= 8000 and _encodable(q))


def _kill(proc) -> None:
    """Kill claude AND its children: the process group (started with start_new_session). Fallback: proc.kill()."""
    if proc.returncode is not None:
        return  # redan avslutad och städad: pid kan vara återanvänt, skicka ingen signal
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 1:
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return  # already gone
        except PermissionError:
            pass
    proc.kill()



def run_job(gw: Gateway, job: dict, sandbox: str, secret: str, cfg: Config, runner=subprocess.Popen, heartbeat_s: float = HEARTBEAT_S,
            guard: Optional[ClaudeGuard] = None) -> str:
    """Kör ett jobb och postar svar eller felkod. Returnerar den kod som postades ("ok" eller felkod).
    Före varje start: STOP-filen, frågan går att koda, ask_claude.py och claude-binären (med hela kedjan) är fortfarande
    betrodda och oförändrade, och kommandot har alla säkerhetsflaggor. Faller något av det postas en FAST felkod; arbetaren
    kraschar aldrig av ett enskilt jobb."""
    path = "/api/kollega/answer/" + job["id"]
    token = job["claim_token"]
    if os.path.exists(cfg.stop_file):
        return post(gw, path, token, "error", "stopped")
    if not valid_job(job):
        return post(gw, path, token, "error", "bad_input")
    try:
        check_ask_script()
        (guard or ClaudeGuard(cfg)).verify()  # utan guard: åtminstone full kedjekontroll nu (ingen jämförelse med start)
        cmd = build_cmd(job["topic"], sandbox, cfg)
        assert_safe_cmd(cmd, sandbox, cfg)
    except (Refuse, OSError):
        print("jobb nekat: säkerhetskontroll föll (claude/ask_claude/kommando)", file=sys.stderr, flush=True)
        return post(gw, path, token, "error", "claude_untrusted")
    try:
        proc = runner(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                      cwd=sandbox, start_new_session=True, env=scrub_env(dict(os.environ), secret, cfg.path))
    except OSError:
        return post(gw, path, token, "error", "claude_failed")  # processen gick inte att starta alls
    lost = threading.Event()
    done = threading.Event()

    def beat():
        while not done.wait(heartbeat_s):
            if os.path.exists(cfg.stop_file):  # före nätanropet: STOP gäller även när gatewayn inte nås
                lost.set()
                _kill(proc)
                return
            try:
                status, body = gw.call("POST", path, {"claim_token": token, "status": "working"})
            except (OSError, ValueError, http.client.HTTPException):  # ConnectionError ingår i OSError
                continue  # nätfel: försök igen nästa tick, leasen bär en stund
            if done.is_set():
                return  # jobbet blev klart under anropet: processen är redan städad
            if status == 409 or (status == 503 and isinstance(body, dict) and body.get("error") == "disabled"):
                lost.set()  # lease borta, kill switch eller STOP-fil: avbryt pågående körning
                _kill(proc)
                return

    t = threading.Thread(target=beat, daemon=True)
    t.start()
    timed_out = False
    hung = False
    try:
        out, err = proc.communicate(job["question"], timeout=CLAUDE_TIMEOUT_S + 30)
    except (UnicodeError, OSError, ValueError):  # t.ex. bruten pipe: döda processgruppen och rapportera, kraschar inte arbetaren
        _kill(proc)
        out, err, hung = "", "", True
    except subprocess.TimeoutExpired:
        _kill(proc)
        timed_out = True
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err, hung = "", "", True  # processen dör inte: rapportera fel i stället för att hänga
    finally:
        done.set()
        t.join(timeout=5)
    if lost.is_set():
        return "lease_lost"  # gatewayn har ogiltigförklarat jobbet: posta inget
    if hung:
        return post(gw, path, token, "error", "claude_failed")
    if timed_out or proc.returncode != 0 or not (out or "").strip():
        return post(gw, path, token, "error", map_error(err or "", proc.returncode or 1, timed_out))
    return post(gw, path, token, "ok", clip_answer(out))




def post(gw: Gateway, path: str, token: str, status: str, text: str) -> str:
    for attempt in range(3):  # samma svar kan postas igen: gatewayn svarar idempotent
        try:
            code, _ = gw.call("POST", path, {"claim_token": token, "status": status, "answer": text}, timeout=30)
        except (OSError, ValueError, http.client.HTTPException):
            time.sleep(2 ** attempt)
            continue
        if code == 200 or code == 409:
            break
        time.sleep(2 ** attempt)
    return "ok" if status == "ok" else text




# ----------------------------------------------------------------------------- huvudloop

def poll_once(gw: Gateway, sandbox: str, secret: str, backoff: float, cfg: Config, sleep=time.sleep,
              guard: Optional[ClaudeGuard] = None) -> float:
    """Ett varv i huvudloopen. Returnerar nästa backoff. Allt utom 200 med giltigt jobb och 204 ger paus, så att
    401/403/oväntade koder aldrig blir en tät loop mot gatewayn."""
    try:
        status, body = gw.call("GET", f"/api/kollega/next?wait={POLL_WAIT_S}", timeout=POLL_WAIT_S + 15)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"poll-fel: {type(exc).__name__}: {safe_text(exc)}", file=sys.stderr, flush=True)
        sleep(backoff)
        return min(backoff * 2, 60.0)
    if status == 200 and valid_job(body):
        run_job(gw, body, sandbox, secret, cfg, guard=guard)
        return 1.0
    if status == 200 and job_envelope_ok(body):
        post(gw, "/api/kollega/answer/" + body["id"], body["claim_token"], "error", "bad_input")  # trasigt jobb: svara nej, låt det inte ligga
        return 1.0
    if status == 204:
        return 1.0
    print(f"poll: oväntad status {status}", file=sys.stderr, flush=True)
    sleep(30 if status in (503, 429) else backoff)
    return min(backoff * 2, 60.0)


def preflight(cfg: Config) -> tuple:
    """Alla startkontroller på ett ställe (används av `run` och `--check`). Kastar Refuse vid första felet.
    Returnerar (sandbox, hemlighet)."""
    check_ask_script()
    check_claude_bin(cfg.claude_bin)
    check_service_path(cfg.path)
    check_state_dir(cfg.state_dir)
    sandbox = check_sandbox(cfg.sandbox_dir)
    return sandbox, read_secret(cfg)


def make_gateway(cfg: Config, secret: str, transport=None) -> Gateway:
    return Gateway(cfg.base_url, cfg.client_id, secret, transport=transport, token_url=cfg.token_url or None, audience=cfg.audience)


def cmd_run() -> int:
    """Tjänstens huvudloop. Vägrar starta (exit 2) vid minsta osäkerhet; tjänstehanteraren startar om med paus."""
    try:
        check_python()
        cfg = load_config()
        sandbox, secret = preflight(cfg)
        guard = ClaudeGuard(cfg)
        gw = make_gateway(cfg, secret)
    except Refuse as exc:
        print(f"vägrar starta: {exc}", file=sys.stderr)
        return 2
    backoff, last_cleanup = 1.0, 0.0
    while True:
        if time.time() - last_cleanup > 600:
            cleanup_sessions(sandbox, cfg.projects_dir, cfg.state_dir)
            last_cleanup = time.time()
        if os.path.exists(cfg.stop_file):
            time.sleep(30)
            continue
        backoff = poll_once(gw, sandbox, secret, backoff, cfg, guard=guard)


# ----------------------------------------------------------------------------- stopp / återuppta

def stop_dirs(environ: Optional[Mapping[str, str]] = None) -> tuple:
    """Var STOP ska ligga: (kataloger, konfig_läsbar). Går konfigen att läsa används dess state_dir. Gör den inte det
    (trasig, osäkra rättigheter ...) vet vi inte vilken katalog den RUNNANDE arbetaren använder, så STOP läggs i standardkatalogen
    och i KOLLEGA_STATE_DIR om den är satt, och anroparen får veta att konfigen inte gick att läsa (så att det syns)."""
    env = os.environ if environ is None else environ
    try:
        return [load_config(environ=env).state_dir], True
    except Refuse:
        dirs = [default_state_dir(env)]
        if env.get("KOLLEGA_STATE_DIR") and env["KOLLEGA_STATE_DIR"] not in dirs:
            dirs.append(env["KOLLEGA_STATE_DIR"])
        return dirs, False


def resolve_state_dir_leniently(environ: Optional[Mapping[str, str]] = None) -> str:
    """Första katalogen ur stop_dirs (bakåtkompatibelt namn för enkla anrop)."""
    return stop_dirs(environ)[0][0]


def cmd_stop(state_dir: str) -> int:
    """Kill switch: lägger STOP-filen. Arbetaren hämtar inga nya jobb och avbryter ett pågående inom ~30 s."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(state_dir, "STOP"), os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    print(f"STOP lagd i {state_dir}. Arbetaren tar inga fler frågor. Återuppta med: kollega-worker resume")
    return 0


def cmd_stop_all(environ: Optional[Mapping[str, str]] = None, say: Callable = print) -> int:
    """`stop` som kommandot kör det. Lyckas bara (exit 0) om konfigen gick att läsa, så att STOP säkert ligger där arbetaren
    letar. Annars läggs STOP i reservkatalogerna men felet syns och exit blir 1: stoppa då tjänsten i sig (launchctl/systemctl)."""
    dirs, config_ok = stop_dirs(environ)
    code = 0
    for d in dirs:
        try:
            cmd_stop(d)
        except OSError as exc:
            say(f"kunde inte lägga STOP i {d}: {safe_text(exc)}")
            code = 1
    if not config_ok:
        say("VARNING: konfigen gick inte att läsa, så STOP kan ligga i fel katalog (reservkatalogen ovan). Kontrollera med --check och "
            "stoppa tjänsten själv (macOS: launchctl bootout, Linux: systemctl --user stop kollega-worker) om du är osäker.")
        return 1
    return code


def cmd_resume(state_dir: str) -> int:
    path = os.path.join(state_dir, "STOP")
    if os.path.lexists(path):
        os.remove(path)
    print("STOP borttagen. Arbetaren tar frågor igen (om tjänsten körs).")
    return 0


def cmd_resume_all(environ: Optional[Mapping[str, str]] = None) -> int:
    """`resume` tar bort STOP överallt där `stop` kan ha lagt den (samma kataloger)."""
    for d in stop_dirs(environ)[0]:
        cmd_resume(d)
    return 0


# ----------------------------------------------------------------------------- hitta claude (nvm, volta, homebrew ...)

def _version_key(path: str) -> tuple:
    """Sorteringsnyckel för .../v20.20.0/...: nyaste noden först (nvm lägger varje version i egen katalog)."""
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", path)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def discover_claude(home: str, environ: Mapping[str, str]) -> list:
    """Alla plausibla `claude`-sökvägar, i prioritetsordning: PATH först, sedan vanliga installationsplatser. Anrop till
    `claude --version` avgör senare vilka som faktiskt fungerar; här listas bara det som finns som körbar fil."""
    found: list = []
    on_path = shutil.which("claude", path=":".join(trusted_dirs(environ.get("PATH", ""))))  # bara betrodda PATH-kataloger
    if on_path:
        found.append(on_path)
    nvm = environ.get("NVM_DIR") or os.path.join(home, ".nvm")
    for pattern in (os.path.join(nvm, "versions", "node", "*", "bin", "claude"),
                    os.path.join(home, ".local", "share", "fnm", "node-versions", "*", "installation", "bin", "claude"),
                    os.path.join(home, "Library", "Application Support", "fnm", "node-versions", "*", "installation", "bin", "claude")):
        found += sorted(glob.glob(pattern), key=_version_key, reverse=True)
    found += [os.path.join(home, ".volta", "bin", "claude"), os.path.join(home, ".asdf", "shims", "claude"),
              os.path.join(home, ".local", "bin", "claude"), os.path.join(home, ".claude", "local", "claude"),
              os.path.join(home, ".npm-global", "bin", "claude"), os.path.join(home, ".bun", "bin", "claude"),
              "/opt/homebrew/bin/claude", "/usr/local/bin/claude", "/usr/bin/claude"]
    seen: set = set()
    result = []
    for p in found:
        if p not in seen and os.path.isfile(p) and os.access(p, os.X_OK):
            seen.add(p)
            result.append(p)
    return result


def service_path_for(claude_path: str, environ: Mapping[str, str], platform_name: str = sys.platform) -> str:
    """PATH för tjänsten. Katalogen där claude hittades kommer FÖRST (inte dess realpath): under nvm är `claude` ett
    node-skript (`#!/usr/bin/env node`) och node ligger i samma katalog. Finns node någon annanstans (volta, homebrew)
    läggs även dess katalog till. Sedan standardkatalogerna. Allt absolut, inga dubbletter."""
    dirs = [os.path.dirname(claude_path)]
    # `node` letas bara i betrodda kataloger: en planterad node i en skrivbar PATH-katalog får aldrig köras under setup.
    node = shutil.which("node", path=":".join(trusted_dirs(environ.get("PATH", ""))))
    if node:
        dirs.append(os.path.dirname(node))
    if platform_name == "darwin":
        dirs.append("/opt/homebrew/bin")
    dirs += list(DEFAULT_SYSTEM_PATH)
    out: list = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return ":".join(trusted_dirs(":".join(out)) or out[:1])  # ej betrodda poster (skrivbara av andra) tas bort ur tjänstens PATH


def claude_version(claude_bin: str, path: str, home: str, runner: Callable = subprocess.run) -> str:
    """Kör `claude --version` med en MINIMAL miljö (bara PATH och HOME), alltså som tjänsten kommer att se den, inte som
    din skal-session ser den. Det är så nvm-fällan (node saknas i PATH under launchd) upptäcks. Returnerar versionstexten."""
    try:
        out = runner([claude_bin, "--version"], capture_output=True, text=True, timeout=30, check=False,
                     env={"PATH": path, "HOME": home}, cwd=home)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refuse("claude --version gick inte att köra") from exc
    text = (out.stdout or "").strip()
    if out.returncode != 0 or not text:
        raise Refuse("claude --version misslyckades (saknas node i PATH?)")
    return text.splitlines()[0][:80]


# ----------------------------------------------------------------------------- tjänstefiler (launchd / systemd --user)

def check_python(version_info: tuple = tuple(sys.version_info)[:3]) -> None:
    if tuple(version_info[:2]) < MIN_PYTHON:
        raise Refuse(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} eller nyare krävs")


def render_launchd_plist(cfg: Config, python: str, script: str, home: str) -> bytes:
    """macOS launchd-plist. Genereras med plistlib (korrekt XML-escaping). Innehåller ABSOLUTA sökvägar och en PATH som hittar
    claude och node, men ingen hemlighet och ingen bas-URL: allt det ligger i konfigfilen och hemlighetsfilen."""
    for value in (python, script, home, cfg.config_path, cfg.state_dir, cfg.path):
        if not os.path.isabs(value.split(":")[0]):
            raise Refuse("tjänstefilen kräver absoluta sökvägar")
    data = {
        "Label": LABEL,
        "ProgramArguments": [python, "-I", script, "run"],
        "EnvironmentVariables": {"PATH": cfg.path, "HOME": home, "KOLLEGA_CONFIG": cfg.config_path},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": os.path.join(cfg.state_dir, "worker.out.log"),
        "StandardErrorPath": os.path.join(cfg.state_dir, "worker.err.log"),
    }
    return plistlib.dumps(data)


def _systemd_quote(value: str, exec_line: bool = False) -> str:
    """Citerar ett värde för en systemd-enhetsfil. `%` expanderas som specifier överallt och dubblas. `$` expanderas bara i
    ExecStart= (där `$$` blir ett `$`); i Environment= är `$` ett vanligt tecken och får INTE dubblas, annars blir sökvägen fel.
    Citattecken, backslash och styrtecken nekas helt i stället för att escapas (inga sådana sökvägar är värda risken)."""
    if re.search(r"[\x00-\x1f\x7f\"\\]", value):
        raise Refuse("sökvägen innehåller tecken som inte går att skriva säkert i en systemd-enhet")
    value = value.replace("%", "%%")
    if exec_line:
        value = value.replace("$", "$$")
    return '"' + value + '"'


def render_systemd_unit(cfg: Config, python: str, script: str, home: str) -> str:
    for value in (python, script, home, cfg.config_path, cfg.state_dir, cfg.path):
        if not os.path.isabs(value.split(":")[0]):
            raise Refuse("tjänstefilen kräver absoluta sökvägar")
    exec_start = " ".join(_systemd_quote(x, exec_line=True) for x in (python, "-I", script, "run"))
    return (
        "# Genererad av `kollega-worker setup`. Innehåller inga hemligheter. Ändra konfigen i config.json, inte här.\n"
        "[Unit]\n"
        "Description=kollega-worker: låter ChatGPT fråga Claude Code (utan verktyg)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        f"ExecStart={exec_start}\n"
        f"Environment={_systemd_quote('PATH=' + cfg.path)}\n"
        f"Environment={_systemd_quote('HOME=' + home)}\n"
        f"Environment={_systemd_quote('KOLLEGA_CONFIG=' + cfg.config_path)}\n"
        "Restart=always\n"
        "RestartSec=30\n"
        "NoNewPrivileges=yes\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def service_file_path(platform_name: str, home: str, environ: Optional[Mapping[str, str]] = None) -> str:
    if platform_name == "darwin":
        return os.path.join(home, "Library", "LaunchAgents", LABEL + ".plist")
    env = os.environ if environ is None else environ
    return os.path.join(env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "systemd", "user", UNIT)


def _run_quiet(runner: Callable, cmd: list, ignore_failure: bool = False) -> None:
    """Kör ett tjänstehanteringskommando. Misslyckas det är det ett fel, utom när vi städar upp (ignore_failure)."""
    out = runner(cmd, capture_output=True, text=True, timeout=60, check=False)
    if out.returncode != 0 and not ignore_failure:
        raise Refuse(f"kommandot misslyckades: {' '.join(cmd[:3])}")


def install_service(cfg: Config, platform_name: str, home: str, runner: Callable = subprocess.run, start: bool = True,
                    python: Optional[str] = None, script: Optional[str] = None, uid: Optional[int] = None) -> list:
    """Skriver tjänstefilen och (om start) laddar och startar den. Returnerar meddelanden att visa för användaren."""
    python = python or os.path.abspath(sys.executable)
    script = script or os.path.abspath(__file__)
    path = service_file_path(platform_name, home)
    uid = os.getuid() if uid is None else uid
    notes = []
    if platform_name == "darwin":
        atomic_write(path, render_launchd_plist(cfg, python, script, home), 0o644)
        if start:
            domain = f"gui/{uid}"
            _run_quiet(runner, ["launchctl", "bootout", f"{domain}/{LABEL}"], ignore_failure=True)
            _run_quiet(runner, ["launchctl", "bootstrap", domain, path])
            _run_quiet(runner, ["launchctl", "kickstart", "-k", f"{domain}/{LABEL}"])
        notes.append(f"launchd-tjänst installerad: {path}")
    else:
        atomic_write(path, render_systemd_unit(cfg, python, script, home).encode("utf-8"), 0o644)
        if start:
            _run_quiet(runner, ["systemctl", "--user", "daemon-reload"])
            _run_quiet(runner, ["systemctl", "--user", "enable", UNIT])
            # `enable --now` startar inte om en tjänst som REDAN kör, så ny hemlighet/konfig skulle aldrig laddas. `restart`
            # startar en stoppad tjänst och startar om en körande: rätt i båda fallen.
            _run_quiet(runner, ["systemctl", "--user", "restart", UNIT])
        notes.append(f"systemd --user-enhet installerad: {path}")
        notes.append("Linux: för att tjänsten ska köra även när du inte är inloggad och starta vid boot, kör själv (kräver sudo):\n"
                     "    sudo loginctl enable-linger \"$USER\"")
    return notes


NOT_LOADED_HINTS = ("could not find", "not loaded", "no such", "not found", "does not exist", "no such process", "not-found")


def _stop_service(runner: Callable, cmd: list) -> None:
    """Stoppar tjänsten. Att den inte var laddad/installerad är OK (inget att stoppa); varje annat fel är ett fel, så att vi
    aldrig säger "stoppad" om kommandot i själva verket misslyckades."""
    out = runner(cmd, capture_output=True, text=True, timeout=60, check=False)
    if out.returncode == 0:
        return
    text = ((out.stderr or "") + (out.stdout or "")).lower()
    if any(hint in text for hint in NOT_LOADED_HINTS):
        return
    raise Refuse(f"kunde inte stoppa tjänsten (kommandot {' '.join(cmd[:2])} gav kod {out.returncode}); tjänstefilen togs inte bort")


def uninstall_service(platform_name: str, home: str, runner: Callable = subprocess.run, uid: Optional[int] = None) -> list:
    """Stoppar och tar bort tjänsten. Rör varken konfig, hemlighet eller tillstånd (det gör bara --purge).
    Misslyckas stoppet (annat än "fanns inte") kastas Refuse och tjänstefilen LÄMNAS, så att tjänsten inte blir en föräldralös process."""
    path = service_file_path(platform_name, home)
    uid = os.getuid() if uid is None else uid
    if platform_name == "darwin":
        _stop_service(runner, ["launchctl", "bootout", f"gui/{uid}/{LABEL}"])
    else:
        _stop_service(runner, ["systemctl", "--user", "disable", "--now", UNIT])
    removed = os.path.lexists(path)
    if removed:
        os.remove(path)
    if platform_name != "darwin":
        _run_quiet(runner, ["systemctl", "--user", "daemon-reload"], ignore_failure=True)
    return [f"tjänsten stoppad och {'tjänstefilen borttagen' if removed else 'ingen tjänstefil fanns'}: {path}"]


def _clean_path(path: str) -> bool:
    """Sökvägen är absolut, normaliserad (ingen avslutande / eller ../) och har ingen symlänk i kedjan."""
    return os.path.isabs(path) and os.path.normpath(path) == path and os.path.realpath(path) == path


def marker_ok(state_dir: str) -> bool:
    """Markörfilen som setup skriver i tillståndskatalogen: vanlig fil, ingen symlänk, ägd av oss, rätt innehåll."""
    marker = os.path.join(state_dir, STATE_MARKER)
    try:
        st = os.lstat(marker)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > 1024:
            return False
        with open(marker, encoding="utf-8") as fh:
            return fh.read() == STATE_MARKER_TEXT
    except (OSError, ValueError):
        return False


def purge_files(cfg: Config, environ: Optional[Mapping[str, str]] = None) -> list:
    """--purge: raderar BARA det setup själv skapat, och ingenting annat. Alla villkor måste vara sanna, annars lämnas allt kvar:
      * tillståndskatalogen heter kollega-worker, är en riktig katalog med en ren sökväg (ingen avslutande /, ingen symlänk i
        kedjan) och innehåller markörfilen som setup skriver (STATE_MARKER). Utan markör raderas ingenting alls.
      * hemlighetsfilen raderas bara om den ligger på standardplatsen setup skapar (default_secret_path), aldrig en godtycklig
        fil som en felkonfigurerad `secret_file` pekar på.
      * konfigfilen raderas bara om den är en vanlig fil (ingen symlänk) med ren sökväg.
    Varje vägran står i resultatet så att det syns."""
    notes: list = []
    state = cfg.state_dir
    if not (os.path.basename(state) == APP and _clean_path(state) and os.path.isdir(state) and marker_ok(state)):
        return ["inget raderades: tillståndskatalogen är inte en kollega-worker-katalog som setup skapat (saknar markör, fel namn, "
                "avslutande / eller symlänk i sökvägen)"]
    for label, path, allowed in (("konfig", cfg.config_path, True),
                                 ("hemlighet", cfg.secret_file, cfg.secret_file == default_secret_path(environ))):
        if not allowed:
            notes.append(f"{label}filen lämnades kvar: den ligger inte på standardplatsen som setup skapar")
        elif _clean_path(path) and os.path.isfile(path):
            os.remove(path)
            notes.append(f"borttagen: {path}")
        elif os.path.lexists(path):
            notes.append(f"{label}filen lämnades kvar: ingen ren vanlig fil (symlänk eller oren sökväg)")
    cleanup_sessions(cfg.sandbox_dir, cfg.projects_dir, state, ttl=0)
    shutil.rmtree(state)
    notes.append(f"borttagen: {state}")
    return notes


# ----------------------------------------------------------------------------- --check

def _then(action: Callable, detail: str) -> Callable:
    """Gör en kontroll som bara kastar eller inte (returnerar None) till en som returnerar sin detaljtext."""
    def inner() -> str:
        action()
        return detail
    return inner


def run_check(cfg: Optional[Config] = None, transport=None, runner: Callable = subprocess.run, home: Optional[str] = None) -> list:
    """Kontrollerar hela kedjan utan att köra något jobb. Returnerar [(namn, status, detalj)] där status är OK, WARN eller FAIL.
    Fail closed: första fel i konfigen stoppar de beroende stegen, och minsta FAIL ger exitkod 1. Anropar ALDRIG
    /api/kollega/next (det kan ta ett köat jobb); anslutningen prövas bara med ett token-utbyte, så ACL-behörigheten
    är obevisad tills första riktiga frågan."""
    results: list = []
    home = home or os.path.expanduser("~")

    def step(name: str, fn: Callable):
        try:
            detail = fn()
        except (Refuse, ConnectionError, OSError, ValueError, http.client.HTTPException, ssl.SSLError) as exc:
            results.append((name, "FAIL", f"{type(exc).__name__}: {safe_text(exc, 100)}"))
            return None
        results.append((name, "OK", detail or ""))
        return detail

    step("python", _then(check_python, ".".join(map(str, sys.version_info[:3]))))
    if cfg is None:
        holder: list = []
        step("konfig", _then(lambda: holder.append(load_config()), "ok"))
        if not holder:
            return results
        cfg = holder[0]
    else:
        results.append(("konfig", "OK", "ok"))
    step("ask_claude (säkerhetsflaggor)", _then(lambda: check_ask_script(), "flaggor på plats"))  # lambda: slår upp namnet vid anrop (testbart)
    step("tillståndskatalog", _then(lambda: check_state_dir(cfg.state_dir), "privat"))
    step("arbetskatalog (tom, privat)", lambda: check_sandbox(cfg.sandbox_dir, home) and "ok")
    secret_holder: list = []
    step("hemlighetsfil (600)", _then(lambda: secret_holder.append(read_secret(cfg)), "ok"))
    step("claude-binär", lambda: check_claude_bin(cfg.claude_bin) and claude_version(cfg.claude_bin, cfg.path, home, runner))
    if secret_holder:
        step("gateway (token-utbyte)", lambda: make_gateway(cfg, secret_holder[0], transport)._bearer() and "token utfärdad")
    else:
        results.append(("gateway (token-utbyte)", "FAIL", "hoppad: hemligheten kunde inte läsas"))
    results.append(("STOP-fil", "WARN" if os.path.exists(cfg.stop_file) else "OK",
                    "STOP finns: arbetaren är pausad (kollega-worker resume)" if os.path.exists(cfg.stop_file) else "ingen"))
    return results


def print_check(results: list) -> int:
    for name, status, detail in results:
        print(f"[{status:4}] {name}: {detail}")
    failed = [r for r in results if r[1] == "FAIL"]
    print("RESULTAT: " + ("FEL, arbetaren ska inte startas" if failed else "OK (inget jobb kördes)"))
    return 1 if failed else 0


# ----------------------------------------------------------------------------- setup (guide)

def ask_line(prompt: str, default: str = "", input_fn: Callable = input) -> str:
    suffix = f" [{default}]" if default else ""
    return (input_fn(f"{prompt}{suffix}: ").strip() or default)


def read_secret_interactive(stdin=sys.stdin, getpass_fn: Callable = getpass.getpass, from_stdin: bool = False) -> str:
    """Hemligheten från terminalen utan eko (getpass), eller en rad från stdin vid --secret-stdin / ingen terminal.
    Tas aldrig från argv eller miljö, och skrivs aldrig ut."""
    if from_stdin or not stdin.isatty():
        return stdin.readline().strip()
    return getpass_fn("Klienthemlighet (visas inte): ").strip()


def choose_claude(candidates: list, environ: Mapping[str, str], home: str, platform_name: str, runner: Callable, say: Callable) -> tuple:
    """Första kandidaten som svarar på `claude --version` med tjänstens minimala miljö vinner."""
    for cand in candidates:
        path = service_path_for(cand, environ, platform_name)
        try:
            check_claude_bin(cand)
            version = claude_version(cand, path, home, runner)
        except Refuse as exc:
            say(f"  hoppar över {cand}: {exc}")
            continue
        say(f"  hittade claude: {cand} ({version})")
        return cand, path
    raise Refuse("hittade ingen fungerande claude. Installera Claude Code, logga in en gång (kör `claude`), eller ange --claude-bin")


AUDIENCE_RE = re.compile(r"[\x21-\x7e]{1,300}")


def read_existing_settings(config_path: str) -> dict:
    """Det en tidigare `setup` skrev (base_url, client_id, audience, token_url), för att bevara det vid omkörning. Saknas filen
    eller är den osäker/trasig returneras {}: setup frågar då på nytt i stället för att lita på den."""
    try:
        check_owned_not_writable(config_path, "konfigfilen")
        with open(config_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (Refuse, OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: data[k] for k in ("base_url", "client_id", "audience", "token_url") if isinstance(data.get(k), str)}


def write_state_marker(state_dir: str) -> None:
    """Markören som låter `uninstall --purge` veta att katalogen är vår. Skrivs bara av setup."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    atomic_write(os.path.join(state_dir, STATE_MARKER), STATE_MARKER_TEXT.encode("utf-8"), 0o600)


def write_config(cfg: Config) -> None:
    data = {k: getattr(cfg, k) for k in ("base_url", "client_id", "secret_file", "state_dir", "claude_bin", "path", "token_url", "audience")
            if getattr(cfg, k)}
    atomic_write(cfg.config_path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), 0o600)


def cmd_setup(args: argparse.Namespace, environ: Optional[Mapping[str, str]] = None, home: Optional[str] = None, platform_name: str = sys.platform,
              runner: Callable = subprocess.run, input_fn: Callable = input, secret_fn: Optional[Callable] = None,
              transport=None, say: Callable = print) -> int:
    """Guiden. Ordning (varje steg vägrar hellre än gissar):
    1 Python/OS · 2 hitta claude och bekräfta med `claude --version` i tjänstens minimala miljö · 3 fråga bas-URL, klient-id och
    hemlighet · 4 skriv hemlighetsfil (600, atomiskt) och konfig · 5 kör --check INNAN något startas (fail closed: en arbetare som inte
    kan autentisera ska inte installeras som tjänst) · 6 skriv och starta tjänsten."""
    env = dict(os.environ) if environ is None else environ
    home = home or os.path.expanduser("~")
    try:
        check_python()
        if platform_name not in ("darwin", "linux"):
            raise Refuse("bara macOS och Linux stöds")
        say("1/6 Letar efter claude ...")
        candidates = [args.claude_bin] if args.claude_bin else discover_claude(home, env)
        claude_bin, svc_path = choose_claude(candidates, env, home, platform_name, runner, say)
        if args.secret_stdin and not (args.base_url and args.client_id):
            raise Refuse("--secret-stdin kräver också --base-url och --client-id (stdin går åt till hemligheten)")
        say("2/6 Anslutning till din Memaix-gateway")
        existing = read_existing_settings(default_config_path(env, home))  # omkörning: bevara det som redan är satt
        base_url = args.base_url or ask_line("Gatewayns bas-URL (https://...)", existing.get("base_url", ""), input_fn=input_fn)
        _require_https(base_url, "bas-URL")
        client_id = args.client_id or ask_line("Arbetarens klient-id", existing.get("client_id", ""), input_fn=input_fn)
        token_url = args.token_url or env.get("KOLLEGA_TOKEN_URL") or existing.get("token_url", "")
        audience = args.audience or env.get("KOLLEGA_AUDIENCE") or existing.get("audience", "")
        if not audience and args.secret_stdin:
            audience = base_url  # stdin är upptagen av hemligheten, så ingen fråga: gatewayn kräver aud, standard = bas-URL
            say("   audience: ingen angiven, använder bas-URL (ange --audience om gatewayn kräver något annat)")
        elif not audience:
            audience = ask_line("Audience (aud) som gatewayn kräver", base_url, input_fn=input_fn)
        if not AUDIENCE_RE.fullmatch(audience):
            raise Refuse("audience har ogiltiga tecken")
        secret_path = os.path.join(default_config_dir(env, home), "secret")
        cfg = Config(base_url=base_url, client_id=client_id, secret_file=secret_path, state_dir=default_state_dir(env, home),
                     claude_bin=claude_bin, path=svc_path, config_path=default_config_path(env, home), token_url=token_url,
                     audience=audience)
        validate_config({k: getattr(cfg, k) for k in CONFIG_KEYS if getattr(cfg, k)}, cfg.config_path)
        say("3/6 Hemlighet")
        secret = secret_fn() if secret_fn else read_secret_interactive(from_stdin=args.secret_stdin)
        write_secret_file(cfg.secret_file, secret)
        say(f"   skrev {cfg.secret_file} (rättigheter 600)")
        say("4/6 Konfig")
        write_config(cfg)
        write_state_marker(cfg.state_dir)
        say(f"   skrev {cfg.config_path}")
        say("5/6 Kontroll (--check), inget jobb körs")
        if print_check(run_check(cfg, transport=transport, runner=runner, home=home)) != 0:
            say("Setup avbröts före tjänsteinstallationen. Rätta felet ovan och kör `kollega-worker setup` igen.")
            return 1
        say("6/6 Tjänst")
        for note in install_service(cfg, platform_name, home, runner=runner, start=not args.no_start):
            say("   " + note)
    except Refuse as exc:
        say(f"setup avbröts: {exc}")
        return 1
    say("Klart. Logga in i Claude Code en gång om du inte gjort det (kör `claude`), annars svarar arbetaren med claude_failed.")
    say("Stäng av direkt när som helst: kollega-worker stop")
    return 0


def cmd_uninstall(args: argparse.Namespace, platform_name: str = sys.platform, home: Optional[str] = None,
                  runner: Callable = subprocess.run, say: Callable = print) -> int:
    home = home or os.path.expanduser("~")
    try:
        notes = uninstall_service(platform_name, home, runner=runner)
    except Refuse as exc:
        say(f"uninstall avbröts: {exc}")
        return 1
    for note in notes:
        say(note)
    if args.purge:
        try:
            cfg = load_config()
        except Refuse as exc:
            say(f"--purge: konfigen kunde inte läsas ({exc}); inget raderades")
            return 1
        for note in purge_files(cfg):
            say(note)
    else:
        say("Konfig, hemlighet och tillstånd lämnades kvar. Ta bort dem också med: kollega-worker uninstall --purge")
    return 0


# ----------------------------------------------------------------------------- kommandorad

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="kollega-worker", description="Låter ChatGPT fråga Claude Code på din maskin (utan verktyg).")
    ap.add_argument("--version", action="version", version=f"kollega-worker {VERSION}")
    sub = ap.add_subparsers(dest="command")
    setup = sub.add_parser("setup", help="guide: hitta claude, skriv konfig och hemlighet, installera och starta tjänsten")
    setup.add_argument("--claude-bin", default="", help="absolut sökväg till claude (hoppar över sökningen)")
    setup.add_argument("--base-url", default="")
    setup.add_argument("--client-id", default="")
    setup.add_argument("--audience", default="", help="aud som gatewayn kräver i token (standard: bas-URL; bevaras vid omkörning)")
    setup.add_argument("--token-url", default="", help="token-adress om den inte är <bas-URL>/oauth2/token (https)")
    setup.add_argument("--secret-stdin", action="store_true", help="läs hemligheten som en rad på stdin")
    setup.add_argument("--no-start", action="store_true", help="skriv tjänstefilen men starta inte")
    sub.add_parser("check", help="kontrollera hela kedjan utan att köra ett jobb")
    sub.add_parser("stop", help="kill switch: lägg STOP-filen")
    sub.add_parser("resume", help="ta bort STOP-filen")
    un = sub.add_parser("uninstall", help="stoppa och ta bort tjänsten")
    un.add_argument("--purge", action="store_true", help="ta även bort konfig, hemlighet och tillstånd")
    sub.add_parser("run", help="huvudloopen (det tjänsten kör)")
    return ap


def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--check"]:
        argv = ["check"]  # --check är det dokumenterade skrivsättet; check är samma sak
    args = build_parser().parse_args(argv)
    if args.command == "setup":
        return cmd_setup(args)
    if args.command == "check":
        return print_check(run_check())
    if args.command == "stop":
        return cmd_stop_all()
    if args.command == "resume":
        return cmd_resume_all()
    if args.command == "uninstall":
        return cmd_uninstall(args)
    if args.command == "run":
        return cmd_run()
    build_parser().print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
