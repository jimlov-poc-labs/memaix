#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI: migrate a project's vault user files to its Nextcloud (dry run by default).

    python scripts/migrate_vault_files_to_nextcloud.py PROJECT            # dry run
    python scripts/migrate_vault_files_to_nextcloud.py PROJECT --apply    # copy + verify

Never deletes anything. Run on the host that has MEMAIX_CONFIG_DIR/acl.yaml.
Exit code 0 only if no file is conflict / verify_failed / error / too_large."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from memaix_gateway import config
from memaix_gateway.acl import Acl
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.files_migrate import migrate


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("project")
    ap.add_argument("--apply", action="store_true", help="actually copy (default: dry run)")
    args = ap.parse_args(argv)

    acl = Acl.from_config(config.load()["acl"])
    files = acl.resource(args.project, "files")
    vault = acl.resource(args.project, "vault")
    if not files or not vault:
        print(f"project {args.project!r} needs both a vault and a linked files resource", file=sys.stderr)
        return 2
    backend = WebDavFilesAdapter(files["url"], files.get("user", ""), config.secret(files.get("password_ref")) or "")
    report = migrate(Path(vault), backend, apply=args.apply)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    bad = {"conflict", "verify_failed", "error", "too_large"} & set(report["counts"])
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
