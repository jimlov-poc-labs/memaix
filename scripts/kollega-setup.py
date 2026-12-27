#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""kollega-setup: the owner's one-time SERVER-side steps for the colleague relay (docs/KOLLEGARELA.md), in one command.

Run it in the Memaix directory on the server (where docker-compose.yml and config/ are):

    python3 scripts/kollega-setup.py --owner jimmy --dry-run     # show what would change, touch nothing
    python3 scripts/kollega-setup.py --owner jimmy               # do it   (also: make kollega-setup ARGS="--owner jimmy")
    python3 scripts/kollega-setup.py --owner jimmy --target codex  # a second worker, for the Codex target

What it does (and nothing else):
  1. creates the worker's Hydra client (grant client_credentials, short token lifetime, audience = the gateway's
     address) with `docker compose exec hydra hydra create oauth2-client`. Hydra GENERATES the secret; this script
     reads it from Hydra's JSON output and writes it to a file with mode 600 (never to the terminal, never into
     argv, never into a config file or the log);
  2. adds the worker to config/acl.yaml (project `kollega`, user `kollega-worker` with only `collaborator`, the service
     client with only the two worker pseudo-tools, and the owner's explicit `owner` grant on `kollega`);
  3. adds a `kollega:` section to config/memaix.yaml with `enabled: false` (the feature stays OFF) and the worker. No
     `clients:` are written: new clients are approved with a click in the web UI (pairing, /app/kollega);
  4. prints the command to run on the worker machine and how to switch the relay on.

Safe to run again: whatever already exists is left alone (a worker already listed for the target means no new Hydra
client and no new secret file). Existing entries that CONFLICT with what we would write (e.g. the user `kollega-worker`
with another role) stop the run before anything is changed. Both files are edited as text, so your comments and layout
survive; the result is parsed again and must equal "old data + our additions", otherwise nothing is written. A copy of
each changed file is kept next to it as `<name>.bak-kollega`. The gateway is NOT restarted: acl.yaml is read at start,
the script tells you to do it.

Needs only the standard library plus PyYAML (the same dependency as bootstrap.py)."""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import os
import re
import shlex
import subprocess  # noqa: S404  (list argv, never a shell)
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

WORKER_USER = "kollega-worker"
PROJECT = "kollega"
WORKER_TOOLS = ["kollega_worker_poll", "kollega_worker_answer"]
TARGETS = ("claude", "codex")
HYDRA_ADMIN = "http://localhost:4445"  # inside the hydra container
TOKEN_LIFESPAN = "10m"  # short: a stolen worker token is useless quickly (the worker fetches a new one itself)
PLACEHOLDER_ID = "<new-hydra-client-id>"  # stands in for the real id in --dry-run
SAFE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
YAML_WORDS = {"y", "n", "yes", "no", "on", "off", "true", "false", "null", "~"}

Runner = Callable[[list[str]], subprocess.CompletedProcess]


class SetupError(Exception):
    """A refusal with a plain message. Raised BEFORE anything is changed whenever possible."""


def import_yaml():
    try:
        import yaml
    except ImportError as exc:
        raise SetupError("PyYAML saknas. Installera det ('apt install python3-yaml' eller 'pip install pyyaml') och kör igen.") from exc
    return yaml


# ---- what we want, and what is missing ------------------------------------------------------------------------

def wanted_acl(owner: str, client_id: str) -> dict:
    return {
        "projects": {PROJECT: {}},
        "users": {
            WORKER_USER: {"grants": {PROJECT: "collaborator"}},  # no password, no oauth subject, nothing but this
            owner: {"grants": {PROJECT: "owner"}},  # the explicit grant (admin alone is not enough for the relay)
        },
        "service_clients": {client_id: {"acts_as": WORKER_USER, "tools": list(WORKER_TOOLS), "projects": [PROJECT]}},
    }


def missing(old: Any, want: Any, where: str = "") -> tuple[dict, list[str]]:
    """What of ``want`` is not in ``old`` yet (a nested dict), plus conflicts: a key that exists with another value.
    Leaves (strings, lists) must match exactly; dicts merge. Nothing present is ever overwritten."""
    add: dict = {}
    conflicts: list[str] = []
    for key, value in want.items():
        here = f"{where}/{key}"
        if not isinstance(old, dict) or key not in old:
            add[key] = value
        elif isinstance(value, dict) and isinstance(old[key], dict):
            sub, sub_conflicts = missing(old[key], value, here)
            if sub:
                add[key] = sub
            conflicts += sub_conflicts
        elif old[key] != value and not (value == {} and old[key] is None):
            conflicts.append(f"{here}: finns redan med ett annat värde")
    return add, conflicts


def insertions(old: Any, add: dict, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], str, Any]]:
    """Turn the missing tree into (path to an EXISTING mapping, new key, value) steps, as deep as the old data reaches."""
    out: list[tuple[tuple[str, ...], str, Any]] = []
    for key, value in add.items():
        if isinstance(old, dict) and isinstance(old.get(key), dict) and isinstance(value, dict):
            out += insertions(old[key], value, (*path, key))
        else:
            out.append((path, key, value))
    return out


# ---- editing YAML as text (comments and layout survive) -------------------------------------------------------

def y_key(key: str) -> str:
    return key if SAFE_KEY.fullmatch(key) and key.lower() not in YAML_WORDS else json.dumps(key)


def render(key: str, value: Any, indent: int) -> list[str]:
    pad = " " * indent
    if isinstance(value, dict) and value:
        lines = [f"{pad}{y_key(key)}:"]
        for k, v in value.items():
            lines += render(k, v, indent + 2)
        return lines
    flow = "{}" if value == {} else json.dumps(value)  # JSON scalars and flow lists are valid YAML
    return [f"{pad}{y_key(key)}: {flow}"]


def _content(line: str) -> bool:
    return bool(line.strip()) and not line.lstrip().startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def insert_entry(text: str, path: tuple[str, ...], key: str, value: Any) -> str:
    """Add ``key: value`` as the FIRST child of the mapping at ``path`` (``()`` = top level, appended at the end).
    Only block mappings are edited; anything else raises SetupError so the caller can ask for a manual edit."""
    lines = text.split("\n")
    if not path:
        body = lines[:-1] if lines and lines[-1] == "" else lines
        tail = render(key, value, 0)
        return "\n".join([*body, "", *tail]) + "\n"
    lo, hi, indent = 0, len(lines), 0
    for depth, name in enumerate(path):
        pattern = re.compile(rf"^{' ' * indent}(?:{re.escape(name)}|{re.escape(json.dumps(name))}):[ \t]*(\{{\}})?[ \t]*(#.*)?$")
        found = next((i for i in range(lo, hi) if pattern.match(lines[i])), None)
        if found is None:
            raise SetupError(f"kan inte hitta '{name}:' som ett vanligt block i filen")
        if pattern.match(lines[found]).group(1):  # `name: {}`  ->  `name:` so children can follow
            lines[found] = re.sub(r"[ \t]*\{\}", "", lines[found], count=1)
        end = next((i for i in range(found + 1, hi) if _content(lines[i]) and _indent(lines[i]) <= indent), hi)
        child = next((_indent(lines[i]) for i in range(found + 1, end) if _content(lines[i])), indent + 2)
        lo, hi, indent = found + 1, end, child
        if depth == len(path) - 1:
            lines[lo:lo] = render(key, value, indent)
    return "\n".join(lines)


def edit_file(text: str, old: Any, want: dict) -> tuple[str, dict, list[str]]:
    """Apply every missing entry of ``want`` to ``text``. Returns (new text, what was added, conflicts)."""
    yaml = import_yaml()
    add, conflicts = missing(old, want)
    if conflicts:
        return text, add, conflicts
    new_text = text
    for path, key, value in insertions(old, add):
        new_text = insert_entry(new_text, path, key, value)
    expected = copy.deepcopy(old if isinstance(old, dict) else {})
    for path, key, value in insertions(old, add):  # the same additions, applied to the DATA
        node = expected
        for part in path:
            node = node[part]
        node[key] = value
    if yaml.safe_load(new_text) != expected:
        raise SetupError("det redigerade resultatet stämmer inte med förväntat innehåll; inget skrevs (lägg till raderna för hand)")
    return new_text, add, []


# ---- Hydra, secret file, files ---------------------------------------------------------------------------------

def run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=90, check=False, stdin=subprocess.DEVNULL)  # noqa: S603


def create_hydra_client(runner: Runner, compose: list[str], audience: str, target: str) -> tuple[str, str]:
    """Create the worker client; returns (client_id, secret). Hydra generates the secret, so it is never in our argv."""
    argv = [
        *compose, "exec", "-T", "hydra", "hydra", "create", "oauth2-client", "--endpoint", HYDRA_ADMIN,
        "--name", f"kollega-worker-{target}", "--grant-type", "client_credentials",
        "--audience", audience.rstrip("/"), "--audience", audience.rstrip("/") + "/",
        "--token-endpoint-auth-method", "client_secret_basic",
        "--client-credentials-grant-access-token-lifespan", TOKEN_LIFESPAN, "--format", "json",
    ]
    done = runner(argv)
    if done.returncode != 0:
        raise SetupError("Hydra-klienten kunde inte skapas (körs hydra? prova 'docker compose ps'). Hydras felutskrift visas inte här.")
    try:
        data = json.loads(done.stdout)
        client_id, secret = str(data["client_id"]), str(data["client_secret"])
    except (ValueError, KeyError, TypeError) as exc:
        raise SetupError("Hydra svarade inte med client_id och client_secret som väntat") from exc
    if not client_id or not secret:
        raise SetupError("Hydra svarade utan client_id eller client_secret")
    return client_id, secret


def delete_hydra_client(runner: Runner, compose: list[str], client_id: str) -> None:
    runner([*compose, "exec", "-T", "hydra", "hydra", "delete", "oauth2-client", "--endpoint", HYDRA_ADMIN, client_id])


def write_secret_file(path: Path, secret: str) -> None:
    """Create the secret file, mode 600 from the first byte; refuse to overwrite an existing file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(secret + "\n")


def write_in_place(path: Path, text: str) -> None:
    """Rewrite the file IN PLACE (same inode, same owner and mode), after keeping a copy of the first original.

    Not `os.replace`: docker bind-mounts config/acl.yaml into the login-app as a single file, i.e. by inode, so a
    replaced file would leave it reading the old version forever (the same reason AclWriter writes in place). A
    crash in the middle leaves the `.bak-kollega` copy to restore from."""
    backup = path.with_name(path.name + ".bak-kollega")
    if not backup.exists():  # keep the FIRST original, a rerun must not overwrite it
        backup.write_bytes(path.read_bytes())
        backup.chmod(path.stat().st_mode & 0o777)
    with open(path, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(text)
        fh.truncate()
        fh.flush()
        os.fsync(fh.fileno())


# ---- the run -----------------------------------------------------------------------------------------------------

def existing_worker(kollega: Any, target: str) -> str:
    """The client id of a worker already configured for exactly this target ('' if none)."""
    if not isinstance(kollega, dict):
        return ""
    workers = kollega.get("workers")
    if isinstance(workers, dict):
        for cid, targets in workers.items():
            if isinstance(targets, list) and targets == [target]:
                return str(cid)
    legacy = kollega.get("worker_client_id")
    return str(legacy) if target == "claude" and isinstance(legacy, str) and legacy else ""


def plan(config_dir: Path, owner: str, target: str, client_id: str) -> dict:
    """Compute (without writing) the new texts of both files. ``client_id`` may be a placeholder."""
    yaml = import_yaml()
    acl_path, mem_path = config_dir / "acl.yaml", config_dir / "memaix.yaml"
    for path in (acl_path, mem_path):
        if not path.is_file():
            raise SetupError(f"{path} saknas (kör 'make init' först)")
    acl_text, mem_text = acl_path.read_text(), mem_path.read_text()
    acl_old, mem_old = yaml.safe_load(acl_text) or {}, yaml.safe_load(mem_text) or {}
    if not isinstance(acl_old, dict) or not isinstance(mem_old, dict):
        raise SetupError("acl.yaml eller memaix.yaml är inte en YAML-mapping")
    if owner not in (acl_old.get("users") or {}):
        raise SetupError(f"användaren '{owner}' finns inte under users: i acl.yaml (ange rätt --owner)")
    known_owner = (mem_old.get("kollega") or {}).get("owner_user") if isinstance(mem_old.get("kollega"), dict) else None
    if known_owner and known_owner != owner:
        raise SetupError(f"kollega.owner_user är redan '{known_owner}', inte '{owner}'. Reläet har exakt en ägare; ändra det för hand om du vill byta.")
    mem_want: dict = {"kollega": {"owner_user": owner, "workers": {client_id: [target]}}}
    if "kollega" not in mem_old:
        mem_want["kollega"] = {"enabled": False, **mem_want["kollega"]}  # OFF by default; an existing flag is never touched
    acl_new, acl_add, acl_conf = edit_file(acl_text, acl_old, wanted_acl(owner, client_id))
    mem_new, mem_add, mem_conf = edit_file(mem_text, mem_old, mem_want)
    conflicts = [f"acl.yaml {c}" for c in acl_conf] + [f"memaix.yaml {c}" for c in mem_conf]
    if conflicts:
        raise SetupError("Konflikt med det som redan finns, inget ändrades:\n  " + "\n  ".join(conflicts))
    auth = mem_old.get("auth") or {}
    audience = str(auth.get("resource_server_url") or auth.get("issuer") or (mem_old.get("server") or {}).get("public_url") or "")
    base = str((mem_old.get("server") or {}).get("public_url") or audience)
    if not audience.startswith("https://") and not audience.startswith("http://localhost"):
        raise SetupError("kunde inte avgöra gatewayens adress (auth.resource_server_url i memaix.yaml saknas eller är inte https)")
    return {
        "acl": (acl_path, acl_text, acl_new), "memaix": (mem_path, mem_text, mem_new), "audience": audience, "base": base,
        "enabled": bool((mem_old.get("kollega") or {}).get("enabled") is True) if isinstance(mem_old.get("kollega"), dict) else False,
    }


def show_diff(plan_: dict) -> None:
    for key in ("acl", "memaix"):
        path, old, new = plan_[key]
        diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"{path} (nu)", f"{path} (efter)", lineterm=""))
        print("\n".join(diff) if diff else f"{path}: oförändrad")


def main(argv: list[str] | None = None, *, runner: Runner = run) -> int:
    ap = argparse.ArgumentParser(description="Kollegarelä: serversidans engångssteg (Hydra-klient, acl.yaml, memaix.yaml).")
    ap.add_argument("--owner", required=True, help="reläets ägare: en användare som finns i acl.yaml")
    ap.add_argument("--target", choices=TARGETS, default="claude", help="vilken arbetare (en körning per target)")
    ap.add_argument("--config-dir", default="config", help="katalogen med acl.yaml och memaix.yaml (standard: config)")
    ap.add_argument("--secret-file", default="", help="var hemligheten skrivs, rättigheter 600 (standard: ./kollega-worker-<target>.secret)")
    ap.add_argument("--compose", default="docker compose", help="kommandot för Docker Compose (standard: 'docker compose')")
    ap.add_argument("--dry-run", action="store_true", help="visa ändringarna, rör ingenting (inte Hydra, inte filerna)")
    args = ap.parse_args(argv)
    config_dir = Path(args.config_dir)
    compose = shlex.split(args.compose)
    secret_path = Path(args.secret_file or f"kollega-worker-{args.target}.secret")
    try:
        mem_file = config_dir / "memaix.yaml"
        mem_old = import_yaml().safe_load(mem_file.read_text()) if mem_file.is_file() else {}
        have = existing_worker((mem_old or {}).get("kollega"), args.target)
        created = False
        if args.dry_run or have:
            client_id = have or PLACEHOLDER_ID
        else:
            if secret_path.exists():
                raise SetupError(f"{secret_path} finns redan; flytta eller ta bort den (eller ange --secret-file) och kör igen")
            # Dry check FIRST: a conflict or a missing file stops us before Hydra is touched.
            audience = plan(config_dir, args.owner, args.target, PLACEHOLDER_ID)["audience"]
            client_id, secret = create_hydra_client(runner, compose, audience, args.target)
            created = True
            try:
                write_secret_file(secret_path, secret)
            except OSError as exc:
                delete_hydra_client(runner, compose, client_id)
                raise SetupError("hemlighetsfilen kunde inte skapas; Hydra-klienten togs bort igen") from exc
            del secret
        try:
            plan_ = plan(config_dir, args.owner, args.target, client_id)
            if args.dry_run:
                print("DRY-RUN: inget ändras. En ny Hydra-klient skulle skapas" + (" (finns redan: hoppar över)" if have else "") + ".")
                show_diff(plan_)
                return 0
            written: list[tuple[Path, str]] = []
            try:
                for key in ("acl", "memaix"):
                    path, old, new = plan_[key]
                    if new != old:
                        write_in_place(path, new)
                        written.append((path, old))
            except BaseException:
                for path, old in written:  # a half-done pair would point acl.yaml at a client we are about to delete
                    write_in_place(path, old)
                raise
        except BaseException:
            if created:  # leave nothing half-done: no orphan Hydra client, no secret file
                delete_hydra_client(runner, compose, client_id)
                secret_path.unlink(missing_ok=True)
            raise
    except SetupError as exc:
        print(f"kollega-setup: {exc}", file=sys.stderr)
        return 2
    print_next_steps(plan_, client_id, args.target, secret_path if created else None, config_dir)
    return 0


def print_next_steps(plan_: dict, client_id: str, target: str, secret_path: Path | None, config_dir: Path) -> None:
    flag = "" if target == "claude" else f"--target {target} "
    print(f"Klart. Arbetaren ({target}) har Hydra-klienten {client_id}; filerna i {config_dir}/ är uppdaterade (kopior: *.bak-kollega).")
    print("\n1. Starta om gatewayn så att acl.yaml läses:  docker compose restart gateway   (görs inte av det här skriptet)")
    if secret_path is not None:
        print(f"\n2. Hemligheten ligger i {secret_path} (rättigheter 600, visas aldrig här).")
        print("   Flytta den till arbetsmaskinen, t.ex. med scp, och radera den här efteråt.")
    else:
        print("\n2. Arbetaren fanns redan i konfigen: ingen ny klient och ingen ny hemlighet skapades.")
    print("\n3. På arbetsmaskinen (där du är inloggad i Claude Code/Codex), med hemlighetsfilen på plats:")
    audience = plan_["audience"].rstrip("/")
    print(f"   kollega-worker {flag}setup --base-url {plan_['base']} --client-id {client_id} --audience {audience} \\")
    print("       --secret-stdin < <hemlighetsfilen>")
    print("\n4. Slå på reläet när du är redo: sätt 'enabled: true' under kollega: i memaix.yaml (gäller direkt).")
    if plan_["enabled"]:
        print("   (kollega.enabled är redan true.)")
    print("   Koppla sedan ChatGPT/Claude Code/Codex som vanligt och låt klienten göra ett anrop.")
    print("   Godkänn den med en roll under 'Kollegarelä' i webbgränssnittet.")


if __name__ == "__main__":
    sys.exit(main())
