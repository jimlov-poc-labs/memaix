#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ask_codex.py: kör EN fråga mot Codex CLI (`codex exec`). Hjälpskript åt kollega_worker.py när arbetarens target är `codex`.

Anropas av arbetaren som `python3 -I ask_codex.py <tråd> --access full|read-only ...`, aldrig av en människa i vanliga fall.
Hela prompten (färdigbyggd av kollega_prompts) läses på stdin, svaret skrivs på stdout, allt annat är en kort felrad på
stderr och en exitkod != 0. Samma kontrakt som ask_claude.py, så att arbetarens jobbloop (heartbeat, STOP, tidsgräns,
svarstak) är densamma för båda.

LÄGEN (--access, bekräftas av användaren i `kollega-worker setup`):
  * full       Ingen sandlåda: Codex får samma åtkomst som användaren själv (Jimmys beslut 2026-12-26). Flaggan är
               `--dangerously-bypass-approvals-and-sandbox`, som också betyder att inga godkännandefrågor ställs.
  * read-only  Skrivskyddad sandlåda (`-s read-only`). Standard om användaren inte uttryckligen valt `full`.
  Okänt värde = vägran, aldrig en gissning.

TRÅDAR: en kollega-tråd (thread_id från gatewayn) = en Codex-session. Sessions-id sparas i --state-dir/codex-<tråd>.json.
`codex exec resume` har varken `-s` eller `-C`, så läget skickas om vid varje återupptagning (annars skulle användarens
egen config.toml avgöra sandlådan) och arbetskatalogen sätts via processens cwd.

Skydd som finns kvar (normalsäker nivå): tidsgräns, ett tak på antal anrop per tråd, STOP-filen i --state-dir, fasta
felmeddelanden (stderr från Codex skickas aldrig vidare) och privat tillståndskatalog.
Felmeddelandena nedan är kontraktet mot kollega_worker.map_error(): ändra dem tillsammans med den och dess test.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time

MAX_DEPTH = 2  # en kedja av kollegaanrop djupare än så är en loop, inte en fråga
# --access -> flaggor. Citerade literaler: kollega_worker.check_ask_script("codex") kräver att de finns här.
FULL_FLAGS = ["--dangerously-bypass-approvals-and-sandbox"]
READ_ONLY_NEW = ["-s", "read-only"]
READ_ONLY_RESUME = ["-c", 'sandbox_mode="read-only"']  # exec resume saknar -s
NO_APPROVALS = ["-c", 'approval_policy="never"']


def build_codex_cmd(codex_bin: str, access: str, session: str | None, out_file: str, cwd: str) -> list[str]:
    """Kommandoraden. Prompten läses från stdin (`-`), aldrig från argv."""
    if access not in ("full", "read-only"):
        sys.exit("ogiltigt läge: --access måste vara full eller read-only")  # okänt läge stänger
    base = [codex_bin, "exec"]
    if session:
        base += ["resume", session]
    base += ["--json", "--skip-git-repo-check", "-o", out_file]
    if not session:
        base += ["-C", cwd]
    if access == "full":
        base += FULL_FLAGS
    else:
        base += (READ_ONLY_RESUME if session else READ_ONLY_NEW) + NO_APPROVALS
    return base + ["-"]


def write_json_atomic(path: str, data: dict) -> None:
    """Tillståndsfilen skrivs atomiskt med rättigheter 600."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {"session": None, "calls": 0}
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
        return {"session": st.get("session"), "calls": int(st.get("calls", 0))}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"session": None, "calls": 10**9}  # trasigt tillstånd: stäng (taket nås)


def session_from_events(stdout: str) -> str | None:
    """Sessions-id ur `codex exec --json`: händelsen `thread.started` bär `thread_id`."""
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "thread.started" and isinstance(ev.get("thread_id"), str):
            return ev["thread_id"]
    return None


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("thread")
    ap.add_argument("--access", required=True, help="full (ingen sandlåda) eller read-only")
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--codex-bin", required=True)
    ap.add_argument("--cwd", required=True, help="Codex arbetskatalog")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--max-calls", type=int, default=8)
    a = ap.parse_args(argv)
    if a.access not in ("full", "read-only"):
        sys.exit("ogiltigt läge: --access måste vara full eller read-only")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", a.thread):
        sys.exit("ogiltigt trådnamn")
    if not (os.path.isabs(a.codex_bin) and os.path.isabs(a.state_dir) and os.path.isabs(a.cwd)):
        sys.exit("ogiltig sökväg: codex-binär, state-dir och cwd måste vara absoluta")
    os.makedirs(a.state_dir, mode=0o700, exist_ok=True)
    if os.path.exists(os.path.join(a.state_dir, "STOP")):
        sys.exit("STOP-filen finns: dialogen är avstängd")
    if not os.path.isdir(a.cwd):
        sys.exit("ogiltig sökväg: arbetskatalogen finns inte")
    prompt = sys.stdin.read().strip()
    if not prompt:
        sys.exit("tom fråga")
    tpath = os.path.join(a.state_dir, "codex-" + a.thread + ".json")
    st = load_state(tpath)
    if st["calls"] >= a.max_calls:
        sys.exit(f"tak nått: {st['calls']} anrop på tråden. Starta en ny tråd.")
    try:
        depth = int(os.environ.get("KW_DEPTH", "0")) + 1
    except ValueError:
        sys.exit("ogiltigt KW_DEPTH")
    if depth > MAX_DEPTH:
        sys.exit("för djup kedja av kollegaanrop (KW_DEPTH)")
    env = dict(os.environ)  # arbetaren har redan rensat bort hemligheter och spärrlistade variabler (scrub_env)
    env["KW_DEPTH"] = str(depth)
    with tempfile.TemporaryDirectory() as td:
        out_file = os.path.join(td, "last.txt")
        cmd = build_codex_cmd(a.codex_bin, a.access, st["session"], out_file, a.cwd)
        try:
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=a.timeout, cwd=a.cwd, env=env, check=False)  # noqa: S603  # nosec B603
        except subprocess.TimeoutExpired:
            sys.exit(f"Codex svarade inte inom {a.timeout} s (avbrutet)")
        except OSError:
            sys.exit("Codex felade (kod -1): binären gick inte att starta")
        if p.returncode != 0:
            sys.exit(f"Codex felade (kod {p.returncode})")  # ingen stderr vidare: kan innehålla sökvägar eller filinnehåll
        answer = ""
        if os.path.exists(out_file):
            with open(out_file, encoding="utf-8", errors="replace") as fh:
                answer = fh.read().strip()
        session = session_from_events(p.stdout) or st["session"]
    if not answer:
        sys.exit("Codex gav inget användbart svar")
    st.update({"session": session, "calls": st["calls"] + 1, "last": time.strftime("%Y-%m-%dT%H:%M:%S")})
    write_json_atomic(tpath, st)
    with open(os.path.join(a.state_dir, "log.txt"), "a", encoding="utf-8") as lg:  # bara mått, aldrig innehåll
        lg.write(f"{st['last']} ask_codex tråd={a.thread} läge={a.access} anrop={st['calls']} fråga_tecken={len(prompt)} svar_tecken={len(answer)}\n")
    print(answer)


if __name__ == "__main__":
    main()
