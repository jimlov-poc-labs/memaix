# SPDX-License-Identifier: AGPL-3.0-or-later
"""Move a project's user files from the local vault to its linked Nextcloud.

For projects that adopt `single_file_store` (docs/FEATURE-NEXTCLOUD-BACKEND.md).
Owner-managed state (memory/, backlog/, pm/, onboarding) and per-user/system
files stay in the vault: they are not user files.

Safety rules, in order:
  * Dry run by default: nothing is written unless apply=True.
  * Never overwrites: a file that already exists in Nextcloud with different
    content is reported as `conflict` and left alone.
  * Every written file is read back and its sha256 compared before it counts
    as migrated.
  * The vault source is never deleted or changed. Removing it is a separate,
    human decision after the report is clean.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from . import vault_fs
from .connectors.adapters.files_webdav import FileExists

_SKIP_NAMES = {".gitkeep"}


def _rel_parts(rel: str) -> tuple[str, ...]:
    return tuple(c for c in rel.split("/") if c)


def vault_user_files(vault: Path) -> list[str]:
    """Vault-relative paths of the user files (posix style), sorted."""
    out: list[str] = []
    for f in vault_fs.iter_files(vault, vault, recursive=True, user_facing=True):
        if not f.is_file() or f.name in _SKIP_NAMES:
            continue
        rel = f.relative_to(vault.resolve()).as_posix()
        if vault_fs.is_owner_write_only(_rel_parts(rel)):
            continue
        out.append(rel)
    return sorted(out)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def migrate(vault: Path, backend, *, apply: bool = False) -> dict:
    """Copy user files to *backend* (a WebDavFilesAdapter). Returns a report:
    {"apply": bool, "files": [{"path","size","status"}], "counts": {status: n}}.
    Statuses: would_migrate (dry run), migrated, already (identical exists),
    conflict (different content exists, not touched), verify_failed, error."""
    vault = Path(vault).resolve()
    results: list[dict] = []
    for rel in vault_user_files(vault):
        target = vault_fs.check(vault, vault / rel, user_facing=True)
        data = target.read_bytes()
        entry = {"path": rel, "size": len(data), "status": ""}
        results.append(entry)
        if not apply:
            entry["status"] = "would_migrate"
            continue
        try:
            try:
                backend.write_binary("/" + rel, data, create_only=True)
            except FileExists:
                same = _sha(backend.read_binary("/" + rel)) == _sha(data)
                entry["status"] = "already" if same else "conflict"
                continue
            entry["status"] = "migrated" if _sha(backend.read_binary("/" + rel)) == _sha(data) else "verify_failed"
        except Exception as exc:  # one bad file must not hide the rest of the report
            entry["status"] = "error"
            entry["error"] = type(exc).__name__
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"apply": apply, "files": results, "counts": counts}
