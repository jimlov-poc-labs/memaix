# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_* tools — local-vault backend for Fas 1 (stdio).

All functions call acl.enforce() before touching the filesystem.
Path traversal is blocked via resolve() + relative_to() guard.
"""

from __future__ import annotations

import posixpath
from pathlib import Path

from .. import vault_fs
from ..acl import Acl

# Kept as a name here for callers/tests; the limit itself lives in vault_fs.
MAX_WRITE_BYTES = vault_fs.MAX_WRITE_BYTES


def _vault(acl: Acl, project: str) -> Path:
    vd = acl.resource(project, "vault")
    if not vd:
        raise ValueError(f"project {project!r} has no vault configured")
    return Path(vd)


def _safe(vault: Path, rel: str) -> Path:
    """Resolve rel inside vault via the shared vault_fs check (ValueError).

    user_facing: also refuses per-user/system state at the vault root.
    """
    if not isinstance(rel, str):
        raise ValueError("invalid path")
    return vault_fs.check(vault, vault / rel.lstrip("/"), user_facing=True)


def single_file_store(acl: Acl, project: str) -> bool:
    """True when the project keeps user files only in its linked Nextcloud.

    Needs both the explicit `single_file_store: true` flag and a `files`
    resource, so a stray flag can never leave a project with nowhere to write."""
    return acl.resource(project, "single_file_store") is True and bool(acl.resource(project, "files"))


def _is_state_path(rel: str) -> bool:
    """Vault-relative path inside owner-managed state (memory/, backlog/, pm/, ...)."""
    norm = posixpath.normpath("/".join(c for c in rel.split("/") if c not in ("", ".")))
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        return False
    return vault_fs.is_owner_write_only(tuple(norm.split("/")))


def list_files(acl: Acl, user_id: str, project: str, path: str = "/") -> list[dict]:
    """List files and directories at path inside project vault."""
    acl.enforce(user_id, project, "collaborator")
    vault = _vault(acl, project)
    target = _safe(vault, path)
    if not target.exists():
        return []
    if target.is_file():
        return [{"name": target.name, "type": "file", "size": target.stat().st_size}]
    return sorted(
        [
            {
                "name": p.name,
                "type": "dir" if p.is_dir() else "file",
                "size": p.stat().st_size if p.is_file() else None,
            }
            for p in vault_fs.iter_dir(vault, target, user_facing=True)
        ],
        key=lambda e: (e["type"] == "file", e["name"]),
    )


def read_file(acl: Acl, user_id: str, project: str, path: str) -> str:
    """Read text content of a file inside project vault."""
    acl.enforce(user_id, project, "collaborator")
    vault = _vault(acl, project)
    target = _safe(vault, path)
    if not target.is_file():
        raise FileNotFoundError(f"not a file: {path!r}")
    return vault_fs.read_text(vault, target, user_facing=True)


def write_file(acl: Acl, user_id: str, project: str, path: str, content: str) -> str:
    """Write text content to a file inside project vault."""
    acl.enforce(user_id, project, "collaborator")
    if single_file_store(acl, project) and not _is_state_path(path):
        raise ValueError(
            "this project keeps its files in Nextcloud only: use nc_files_write "
            "(text) or nc_files_write_binary (PDF etc.) instead of files_write"
        )
    vault = _vault(acl, project)
    target = _safe(vault, path)
    # Owner-only targets (backlog/, pm/, memory/, the onboarding prompt). The
    # dedicated tools take collaborator but validate their input; a raw write
    # skips that, so files_write is deliberately stricter than they are. Admin
    # has implicit owner (acl.enforce). Anything but a clean pass means "not owner".
    try:
        acl.enforce(user_id, project, "owner")
        is_owner = True
    except Exception:  # AccessDenied or anything unexpected: fail closed
        is_owner = False
    vault_fs.write_text(vault, target, content, user_facing=True, owner=is_owner)
    return f"ok: {path}"


def search_files(
    acl: Acl, user_id: str, project: str, query: str, path: str = "/"
) -> list[dict]:
    """Case-insensitive line search across all text files under path."""
    acl.enforce(user_id, project, "collaborator")
    vault = _vault(acl, project)
    target = _safe(vault, path)
    lq = query.lower()
    results: list[dict] = []
    candidates = vault_fs.iter_files(vault, target, recursive=True, user_facing=True) if target.is_dir() else [target]
    for f in candidates:
        if not f.is_file():
            continue
        try:
            text = vault_fs.read_text(vault, f, user_facing=True)
        except (UnicodeDecodeError, OSError):
            continue
        hits = [
            {"line": i + 1, "text": line}
            for i, line in enumerate(text.splitlines())
            if lq in line.lower()
        ]
        if hits:
            results.append({"path": str(f.relative_to(vault.resolve())), "matches": hits})
    return results
