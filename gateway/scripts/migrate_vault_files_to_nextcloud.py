#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI: copy, compare and reverse a project's user files between its vault and its Nextcloud (single master file store).

    python scripts/migrate_vault_files_to_nextcloud.py PROJECT                       # dry run: reads, reports, writes nothing
    python scripts/migrate_vault_files_to_nextcloud.py PROJECT --apply               # vault -> Nextcloud, create-only, read back
    python scripts/migrate_vault_files_to_nextcloud.py PROJECT --compare             # both sides, sha256 per file; saves the record
    python scripts/migrate_vault_files_to_nextcloud.py PROJECT --reverse             # Nextcloud -> vault, dry run
    python scripts/migrate_vault_files_to_nextcloud.py PROJECT --reverse --apply     # ... for real (frozen project only)

Never deletes anything, and every call to Nextcloud is paced (4 a second at most). The default is always a dry run.
A project that is already on the Nextcloud file store is refused by the forward modes; --reverse needs it to be.
Activation and rollback are NOT done here: they are the owner's `file_store_switch` action in the gateway
(docs/DESIGN-SINGLE-MASTER-FILE-STORE.md section 9.5, the runbook). Run on the host that has MEMAIX_CONFIG_DIR/acl.yaml.
Exit code 0 only when the report is clean (no conflict / verify_failed / error / too_large; compare green; reverse clean);
2 when the request itself was refused."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from memaix_gateway import config, files_migrate
from memaix_gateway.acl import Acl
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.file_store_state import StateStore
from memaix_gateway.paths import data_dir
from memaix_gateway.search.nc_sync import RateGate

_ACTIVE = "file_store_active"
_FREEZE = "file_store_freeze"
_BAD = {"conflict", "verify_failed", "error", "too_large", "unroutable"}


def _backend(files: dict) -> WebDavFilesAdapter:
    return WebDavFilesAdapter(files["url"], files.get("user", ""), config.secret(files.get("password_ref")) or "")


def _refuse(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def _forward(vault: Path, backend, args, pace, out) -> int:
    report = files_migrate.migrate(vault, backend, apply=args.apply, pace=pace)
    out(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if _BAD & set(report["counts"]) else 0


def _compare(vault: Path, backend, project: str, state: StateStore, pace, out) -> int:
    report = files_migrate.compare(vault, backend, pace=pace)
    state.save_compare(project, report, datetime.now(timezone.utc))
    out(json.dumps({k: v for k, v in report.items() if k != "manifest"}, indent=2, ensure_ascii=False))
    return 0 if report["green"] else 1


def _reverse(vault: Path, backend, project: str, acl_project: dict, args, state: StateStore, pace, out) -> int:
    if acl_project.get(_ACTIVE) is not True:
        return _refuse("--reverse is for a project that is on the Nextcloud file store")
    if args.apply and acl_project.get(_FREEZE) is not True:
        return _refuse("freeze the project first (file_store_switch action freeze): --reverse --apply writes into the vault")
    if "manifest" not in state.get(project):  # an empty manifest (an empty vault) is a manifest
        return _refuse("there is no manifest on record for this project (it is written by a green --compare or compare)")
    report = files_migrate.reverse(vault, backend, state.manifest(project), apply=args.apply, pace=pace)
    out(json.dumps(report, indent=2, ensure_ascii=False))
    clean = all(r["status"] in files_migrate.CLEAN_STATUSES for r in report["files"]) and not report["gone_changed"]
    return 0 if clean else 1


def main(argv: list[str] | None = None, *, backend_factory=_backend, state: StateStore | None = None, out=print, pace=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("project")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="compare both sides and save the result")
    mode.add_argument("--reverse", action="store_true", help="Nextcloud -> vault (rollback after writes)")
    args = ap.parse_args(argv)

    acl = Acl.from_config(config.load()["acl"])
    files = acl.resource(args.project, "files")
    vault = acl.resource(args.project, "vault")
    if not files or not vault:
        return _refuse(f"project {args.project!r} needs both a vault and a linked files resource")
    project = acl.projects[args.project]
    active = project.get(_ACTIVE) is True
    if active and not args.reverse:
        return _refuse("the project is already on the Nextcloud file store: use --reverse, or roll it back first")
    if args.compare and args.apply:
        return _refuse("--compare never writes: leave out --apply")
    store = state or StateStore(data_dir() / "file-store")
    gate = pace if pace is not None else RateGate().wait
    backend, root = backend_factory(files), Path(vault)
    if args.compare:
        return _compare(root, backend, args.project, store, gate, out)
    if args.reverse:
        return _reverse(root, backend, args.project, project, args, store, gate, out)
    return _forward(root, backend, args, gate, out)


if __name__ == "__main__":
    raise SystemExit(main())
