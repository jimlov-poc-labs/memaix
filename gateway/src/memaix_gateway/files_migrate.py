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
from .connectors.adapters.files_webdav import MAX_DOWNLOAD_BYTES, FileExists

_SKIP_NAMES = {".gitkeep"}
# Larger files cannot be read back for verification, so they are never uploaded.
MAX_MIGRATE_BYTES = MAX_DOWNLOAD_BYTES


def _rel_parts(rel: str) -> tuple[str, ...]:
    return tuple(c for c in rel.split("/") if c)


def vault_user_files(vault: Path) -> list[str]:
    """Vault-relative paths of the user files (posix style), sorted."""
    out: list[str] = []
    for f in vault_fs.iter_files(vault, vault, recursive=True, user_facing=True):
        if f.is_symlink() or not f.is_file() or f.name in _SKIP_NAMES:
            continue  # a symlink would migrate as a duplicate of its target
        rel = f.relative_to(vault.resolve()).as_posix()
        parts = _rel_parts(rel)
        if vault_fs.is_owner_write_only(parts) or vault_fs.is_profile(parts):
            continue  # owner state and per-user profiles (shared/om-<user>.md) stay in the vault
        out.append(rel)
    return sorted(out)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def migrate(vault: Path, backend, *, apply: bool = False) -> dict:
    """Copy user files to *backend* (a WebDavFilesAdapter). Returns a report:
    {"apply": bool, "files": [{"path","size","status"}], "counts": {status: n}}.
    Statuses: would_migrate (dry run), migrated, already (identical exists),
    conflict (different content exists, not touched), too_large, verify_failed, error."""
    vault = Path(vault).resolve()
    results: list[dict] = []
    for rel in vault_user_files(vault):
        entry: dict[str, object] = {"path": rel, "size": None, "status": ""}
        results.append(entry)
        try:
            target = vault_fs.check(vault, vault / rel, user_facing=True)
            size = target.stat().st_size
            entry["size"] = size
            if size > MAX_MIGRATE_BYTES:
                entry["status"] = "too_large"  # cannot be verified by read-back: use the web upload
                continue
            if not apply:
                entry["status"] = "would_migrate"
                continue
            data = target.read_bytes()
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
