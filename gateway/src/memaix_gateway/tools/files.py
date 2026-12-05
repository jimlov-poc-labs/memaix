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
from ..web.api.upload_content import check_text_write
from .nc_trash import PROTECTED_OVERWRITE_MSG, is_protected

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


_STATE_DIRS = ("memory", "backlog", "pm")
_ONBOARDING = ("shared", "onboarding-interview.md")


def single_file_store(acl: Acl, project: str) -> bool:
    """True when the project keeps user files only in its linked Nextcloud.

    Needs a `files` resource and `single_file_store: true`. A flag that is not
    a YAML boolean ("true", 1, ...) fails closed with an error instead of
    silently leaving the guard off."""
    if not acl.resource(project, "files"):
        return False  # nowhere else to write: a stray flag must not block everything
    flag = acl.resource(project, "single_file_store")
    if flag is None or flag is False:
        return False
    if flag is True:
        return True
    raise ValueError("single_file_store in acl.yaml must be a YAML boolean (true or false)")


def _is_exact_state(parts: tuple[str, ...]) -> bool:
    """Exact, case-sensitive match for owner-managed state: memory/, backlog/, pm/
    and the onboarding prompt. Deliberately narrower than vault_fs.is_owner_write_only,
    which over-blocks (folding, 8.3 names) and so must never be used to *allow* a write."""
    if len(parts) >= 2 and parts[0] in _STATE_DIRS:
        return True
    return parts == _ONBOARDING


def _guard_single_store(acl: Acl, project: str, vault: Path, path: str, target: Path) -> None:
    """Refuse user files in the vault of a single-store project. The state exception
    must hold for both the lexical path and the resolved vault-relative path."""
    if not single_file_store(acl, project):
        return
    norm = posixpath.normpath("/".join(c for c in path.split("/") if c not in ("", ".")) or ".")
    lexical = () if norm in (".", "..") or norm.startswith("../") else tuple(norm.split("/"))
    resolved = target.relative_to(vault.resolve()).parts
    if not (_is_exact_state(lexical) and _is_exact_state(resolved)):
        raise ValueError(
            "this project keeps its files in Nextcloud only: use nc_files_write "
            "(text) or nc_files_write_binary (PDF etc.) instead of files_write"
        )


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


def _protected_spelling(vault: Path, path: str, target: Path) -> bool:
    """True if any spelling of the target (as given, lexical, resolved) is a protected
    path (decisions/ or agent/ first, or a -approved / -draft-N name)."""
    given = path.lstrip("/")
    return any(is_protected("/".join(rel)) for rel in vault_fs.write_spellings(vault, given, target))


def write_file(
    acl: Acl, user_id: str, project: str, path: str, content: str, protected: bool = False, *, recheck=None
) -> str:
    """Write text content to a file inside project vault. A protected path
    (decisions/, agent/, *-approved*, *-draft-N*) may be created freely but an
    EXISTING file there is only overwritten with protected=true.

    `recheck` (file_store.VaultStore only) is called inside the vault lock, right before the
    write, so a layer switch made while this call waited for the lock is seen. Default None:
    behaviour unchanged."""
    acl.enforce(user_id, project, "collaborator")
    if not isinstance(protected, bool):
        raise ValueError("protected must be true or false")
    check_text_write(path, content)  # same rule as every text write: no binary-only names, no NUL in md/txt/csv
    vault = _vault(acl, project)
    target = _safe(vault, path)
    _guard_single_store(acl, project, vault, path, target)
    # Owner-only targets (backlog/, pm/, memory/, the onboarding prompt). The
    # dedicated tools take collaborator but validate their input; a raw write
    # skips that, so files_write is deliberately stricter than they are. Admin
    # has implicit owner (acl.enforce). Anything but a clean pass means "not owner".
    try:
        acl.enforce(user_id, project, "owner")
        is_owner = True
    except Exception:  # AccessDenied or anything unexpected: fail closed
        is_owner = False
    exclusive = not protected and _protected_spelling(vault, path, target)
    try:
        with vault_fs.vault_lock(vault.resolve()):  # the same lock as files_move / files_delete / trash_restore
            if recheck is not None:
                recheck()
            vault_fs.write_text(vault, target, content, user_facing=True, owner=is_owner, exclusive=exclusive)
    except vault_fs.ExclusiveExists:
        raise ValueError(PROTECTED_OVERWRITE_MSG) from None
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
