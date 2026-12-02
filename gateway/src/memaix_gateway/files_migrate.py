# SPDX-License-Identifier: AGPL-3.0-or-later
"""Move a project's user files between the local vault and its linked Nextcloud (single master file store).

For projects that adopt `single_file_store` (docs/FEATURE-NEXTCLOUD-BACKEND.md, docs/DESIGN-SINGLE-MASTER-FILE-STORE.md
section 9). Owner-managed state (memory/, backlog/, pm/, onboarding) and per-user/system files stay in the vault: they
are not user files.

Four functions, none of them reachable from an MCP tool by itself (file_store_switch and the operator script call them):

* `migrate`   vault -> Nextcloud. Dry run by default: it reads Nextcloud and reports (collisions, files, bytes, sha256
              match) but writes nothing. With apply=True it copies with create_only and reads every file back.
* `compare`   reads BOTH sides and compares the set, the count and the sha256 of every file. Green only at 100 %.
* `reverse`   Nextcloud -> vault (the rollback after the first write). Dry run by default. Rewrites a vault file only
              while its sha256 is still the manifest's; otherwise `conflict`, untouched.
* the collision audit that both reports share.

Safety rules, in order:
  * Dry run by default: nothing is written unless apply=True.
  * Never overwrites in Nextcloud: a file that exists there with different content is `conflict` and left alone.
  * Every written file is read back and its sha256 compared before it counts.
  * A vault copy is never deleted. `reverse` replaces one only while it is unchanged since the manifest, and never
    writes a Nextcloud name that the router would give to the vault (memory/, backlog/, shared/om-*.md ...).
  * Every call to Nextcloud goes through `pace` first (the gateway's shared rate gate); a failed listing or read is an
    error row, never an empty tree.
  * Reports carry paths from the vault and from Nextcloud but never server text, URLs or accounts.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from . import file_store, vault_fs
from .connectors.adapters.files_webdav import MAX_DOWNLOAD_BYTES, FileExists, FileTooLarge, NotFound

_SKIP_NAMES = {".gitkeep"}
# Larger files cannot be read back for verification, so they are never uploaded.
MAX_MIGRATE_BYTES = MAX_DOWNLOAD_BYTES
MAX_COMPARE_FILES = 1000  # more than this is red: split the project, a comparison reads every file on both sides
MAX_COMPARE_BYTES = 200 * 1024 * 1024
MAX_TREE = 5000  # Nextcloud entries (files and folders) listed in one run

S_WOULD_MIGRATE = "would_migrate"
S_MIGRATED = "migrated"
S_ALREADY = "already"
S_CONFLICT = "conflict"
S_TOO_LARGE = "too_large"
S_VERIFY_FAILED = "verify_failed"
S_ERROR = "error"
S_UNROUTABLE = "unroutable"
S_UNCHANGED = "unchanged"
S_WOULD_RESTORE = "would_restore"
S_RESTORED = "restored"
S_WOULD_CREATE = "would_create"
S_CREATED = "created"
S_SKIPPED = "skipped"
CLEAN_STATUSES = frozenset({S_UNCHANGED, S_RESTORED, S_CREATED, S_SKIPPED})

COLLISION_SHADOWED = "shadowed_in_nextcloud"  # a Nextcloud name the router gives to the vault (state) or refuses
COLLISION_NFC_TWINS = "nfc_twins_in_vault"  # two vault names that are one name in Nextcloud (it normalises to NFC)
COLLISION_UNROUTABLE = "unroutable_vault_file"  # a vault file the router would not send to Nextcloud

_SHA_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_PATH = "path"
_KIND = "kind"
_STATUS = "status"
Pace = Callable[[], None]


def _no_pace() -> None:
    return None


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


class _Paced:
    """The Nextcloud calls of this module, each preceded by `pace()`: the one place that keeps a migration under the
    gateway's request rate (Nextcloud's brute-force and rate protection must never see a burst from us)."""

    def __init__(self, backend, pace: Pace | None) -> None:
        self._backend = backend
        self._pace = pace or _no_pace

    def walk_tree(self, path: str, **kw):
        self._pace()
        return self._backend.walk_tree(path, **kw)

    def read_binary(self, path: str, max_bytes: int | None = None) -> bytes:
        self._pace()
        return self._backend.read_binary(path, max_bytes)

    def write_binary(self, path: str, data: bytes, *, create_only: bool = False) -> str:
        self._pace()
        return self._backend.write_binary(path, data, create_only=create_only)

    def stat_info(self, path: str):
        self._pace()
        return self._backend.stat_info(path)


# ------------------------------------------------------------------ the vault side


class VaultManifest(NamedTuple):
    shas: dict[str, str]  # path -> sha256
    sizes: dict[str, int]
    too_large: list[str]
    errors: list[str]


def vault_manifest(vault: Path) -> VaultManifest:
    """sha256 and size of every vault user file. A file over MAX_MIGRATE_BYTES is listed in `too_large` and has no sha;
    one that cannot be read is listed in `errors`: the manifest never silently lacks a file."""
    vault = Path(vault).resolve()
    shas: dict[str, str] = {}
    sizes: dict[str, int] = {}
    too_large: list[str] = []
    errors: list[str] = []
    for rel in vault_user_files(vault):
        try:
            target = vault_fs.check(vault, vault / rel, user_facing=True)
            size = target.stat().st_size
            if size > MAX_MIGRATE_BYTES:
                too_large.append(rel)
                continue
            shas[rel] = _sha(target.read_bytes())
            sizes[rel] = size
        except (OSError, ValueError):
            errors.append(rel)
    return VaultManifest(shas, sizes, too_large, errors)


def vault_digest(shas: dict[str, str]) -> str:
    """One hash over every path and sha256: changes when any vault user file is added, removed or edited."""
    body = "\n".join(f"{p}\0{shas[p]}" for p in sorted(shas))
    return _sha(body.encode("utf-8"))


def _vault_sha(vault: Path, rel: str) -> str | None:
    """sha256 of a vault file, None when it does not exist. Anything else that goes wrong raises."""
    try:
        target = vault_fs.check(vault, vault / rel, user_facing=True)
    except vault_fs.VaultPathError:
        raise ValueError("blocked path") from None
    if not target.exists():
        return None
    if not target.is_file() or target.stat().st_size > MAX_MIGRATE_BYTES:
        raise ValueError("not a plain file within the size cap")
    return _sha(target.read_bytes())


# ------------------------------------------------------------------ collisions


def _nfc_twins(vault_files: list[str]) -> list[dict]:
    groups: dict[str, list[str]] = {}
    for rel in vault_files:
        groups.setdefault(unicodedata.normalize("NFC", rel), []).append(rel)
    return [{_KIND: COLLISION_NFC_TWINS, _PATH: sorted(g)[0]} for g in groups.values() if len(g) > 1]


def _shadowed(nc_paths: list[str]) -> list[dict]:
    """Nextcloud entries the router gives to the vault or refuses. Only the shallowest is named: the files below a
    shadowed folder are shadowed with it."""
    flagged: set[str] = set()
    out: list[dict] = []
    for path in sorted(nc_paths, key=lambda p: (p.count("/"), p)):
        if file_store.nextcloud_owns(path):
            continue
        if any(path.startswith(f + "/") for f in flagged):
            continue
        flagged.add(path)
        out.append({_KIND: COLLISION_SHADOWED, _PATH: path})
    return out


def collision_audit(vault_files: list[str], nc_paths: list[str] | None) -> list[dict]:
    """Everything that would make a name mean two things, or nothing, once Nextcloud is the master: NFC twins and
    unroutable names in the vault, and (when the Nextcloud tree is known) Nextcloud names the router shadows."""
    out = _nfc_twins(vault_files)
    out += [{_KIND: COLLISION_UNROUTABLE, _PATH: r} for r in vault_files if not file_store.nextcloud_owns(r)]
    if nc_paths is not None:
        out += _shadowed(nc_paths)
    return out


def _nc_entries(nc: _Paced) -> list[dict]:
    """Every file and folder in Nextcloud (strict: a failed or truncated listing raises, it is never an empty tree)."""
    return nc.walk_tree("", allow_root=True, max_entries=MAX_TREE)


def _count(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r[_STATUS]] = counts.get(r[_STATUS], 0) + 1
    return counts


# ------------------------------------------------------------------ migrate (vault -> Nextcloud)


def _remote_state(nc: _Paced, rel: str, sha: str) -> str | None:
    """None when Nextcloud has no such file, else `already` (same sha256) or `conflict`."""
    try:
        remote = nc.read_binary("/" + rel)
    except NotFound:
        return None
    return S_ALREADY if _sha(remote) == sha else S_CONFLICT


def _copy_one(nc: _Paced, rel: str, data: bytes) -> str:
    try:
        nc.write_binary("/" + rel, data, create_only=True)
    except FileExists:
        return _remote_state(nc, rel, _sha(data)) or S_ERROR
    return S_MIGRATED if _sha(nc.read_binary("/" + rel)) == _sha(data) else S_VERIFY_FAILED


def _migrate_one(vault: Path, nc: _Paced, rel: str, apply: bool) -> dict:
    entry: dict[str, object] = {_PATH: rel, "size": None, "sha256": None, _STATUS: ""}
    try:
        if not file_store.nextcloud_owns(rel):
            entry[_STATUS] = S_UNROUTABLE  # the router would not send it to Nextcloud: never copied
            return entry
        target = vault_fs.check(vault, vault / rel, user_facing=True)
        size = target.stat().st_size
        entry["size"] = size
        if size > MAX_MIGRATE_BYTES:
            entry[_STATUS] = S_TOO_LARGE  # cannot be verified by read-back: use the web upload
            return entry
        data = target.read_bytes()
        entry["sha256"] = _sha(data)
        if apply:
            entry[_STATUS] = _copy_one(nc, rel, data)
        else:
            entry[_STATUS] = _remote_state(nc, rel, _sha(data)) or S_WOULD_MIGRATE
    except Exception as exc:  # noqa: BLE001
        entry[_STATUS] = S_ERROR  # one bad file must not hide the rest of the report
        entry["error"] = type(exc).__name__
    return entry


def _scan_collisions(nc: _Paced, vault_files: list[str]) -> tuple[list[dict], bool]:
    """(collisions, checked). A listing that fails leaves `checked` False: the caller must not read silence as clean."""
    try:
        paths = [e[_PATH] for e in _nc_entries(nc)]
    except Exception:  # noqa: BLE001
        return collision_audit(vault_files, None), False
    return collision_audit(vault_files, paths), True


def migrate(vault: Path, backend, *, apply: bool = False, pace: Pace | None = None) -> dict:
    """Copy user files to *backend* (a WebDavFilesAdapter). Returns a report:
    {"apply", "files": [{"path","size","sha256","status"}], "counts": {status: n}, "files_total", "bytes",
     "sha256_match", "collisions", "collisions_checked"}.
    The dry run (default) READS Nextcloud and writes nothing. Statuses: would_migrate (dry run, absent in Nextcloud),
    migrated, already (identical exists), conflict (different content exists, not touched), too_large,
    verify_failed, unroutable, error."""
    vault = Path(vault).resolve()
    nc = _Paced(backend, pace)
    plan = vault_user_files(vault)
    results = [_migrate_one(vault, nc, rel, apply) for rel in plan]
    collisions, checked = ([], False) if apply else _scan_collisions(nc, plan)
    return {
        "apply": apply, "files": results, "counts": _count(results), "files_total": len(results),
        "bytes": sum(int(r["size"] or 0) for r in results),
        "sha256_match": sum(1 for r in results if r[_STATUS] in (S_ALREADY, S_MIGRATED)),
        "collisions": collisions, "collisions_checked": checked,
    }


# ------------------------------------------------------------------ compare (both sides)


def _root_etag(nc: _Paced) -> str | None:
    try:
        info = nc.stat_info("")
    except Exception:  # noqa: BLE001
        return None
    etag = (info or {}).get("etag")
    return etag if isinstance(etag, str) and etag else None


class _Compared(NamedTuple):
    matching: int
    missing: list[str]
    differing: list[str]
    errors: list[dict]


def _compare_one(nc: _Paced, rel: str, sha: str) -> str:
    """"match", "missing" or "differ"; any other failure raises."""
    state = _remote_state(nc, rel, sha)
    if state is None:
        return "missing"
    return "match" if state == S_ALREADY else "differ"


def _compare_all(nc: _Paced, shas: dict[str, str]) -> _Compared:
    matching, missing, differing, errors = 0, [], [], []
    for rel in sorted(shas):
        try:
            verdict = _compare_one(nc, rel, shas[rel])
        except Exception as exc:  # noqa: BLE001
            errors.append({_KIND: "read_failed", _PATH: rel, "error": type(exc).__name__})
            continue
        if verdict == "match":
            matching += 1
        elif verdict == "missing":
            missing.append(rel)
        else:
            differing.append(rel)
    return _Compared(matching, missing, differing, errors)


def _etag_errors(before: str | None, after: str | None) -> list[dict]:
    if before is None or after is None:
        return [{_KIND: "root_etag_unreadable", _PATH: ""}]
    return [] if before == after else [{_KIND: "nextcloud_changed", _PATH: ""}]


def _limit_errors(files: int, size: int, max_files: int, max_bytes: int) -> list[dict]:
    out: list[dict] = []
    if files > max_files:
        out.append({_KIND: "too_many_files", _PATH: ""})
    if size > max_bytes:
        out.append({_KIND: "too_many_bytes", _PATH: ""})
    return out


def compare(
    vault: Path, backend, *, pace: Pace | None = None, max_files: int = MAX_COMPARE_FILES,
    max_bytes: int = MAX_COMPARE_BYTES, legacy_trash: int = 0,
) -> dict:
    """Read BOTH sides and compare the set, the count and the sha256 of every vault user file (not only what was just
    written). `green` is True only when nothing is missing, nothing differs, there is no collision, no file is over
    the cap, nothing failed to read and the root ETag could be read. Files that exist only in Nextcloud are listed
    (`extra_in_nc`) but do not make it red. `legacy_trash` (old vault trash entries) is passed through for the report.
    Writes nothing, on either side."""
    vault = Path(vault).resolve()
    nc = _Paced(backend, pace)
    manifest = vault_manifest(vault)
    errors = [{_KIND: "vault_unreadable", _PATH: p} for p in manifest.errors]
    errors += _limit_errors(len(manifest.shas), sum(manifest.sizes.values()), max_files, max_bytes)
    plan = sorted([*manifest.shas, *manifest.too_large])
    etag = _root_etag(nc)  # before the files are read, and once more after: a change in between makes it red
    nc_paths: list[str] | None = None
    nc_files: list[str] = []
    try:
        entries = _nc_entries(nc)
        nc_paths = [e[_PATH] for e in entries]
        nc_files = [e[_PATH] for e in entries if e["type"] == "file"]
    except Exception as exc:  # noqa: BLE001
        errors.append({_KIND: "tree_unreadable", _PATH: "", "error": type(exc).__name__})
    result = _Compared(0, [], [], [])
    if not errors:  # a comparison over the caps would read every file for nothing
        result = _compare_all(nc, manifest.shas)
        errors += result.errors
    errors += _etag_errors(etag, _root_etag(nc))
    collisions = collision_audit(plan, nc_paths)
    extra = sorted(p for p in nc_files if p not in manifest.shas and file_store.nextcloud_owns(p) and p not in manifest.too_large)
    green = not (errors or collisions or result.missing or result.differing or manifest.too_large)
    return {
        "green": green, "vault_files": len(plan), "bytes": sum(manifest.sizes.values()), "nc_files": len(nc_files),
        "matching": result.matching, "missing_in_nc": result.missing, "differing": result.differing, "extra_in_nc": extra,
        "collisions": collisions, "too_large": sorted(manifest.too_large), "errors": errors, "root_etag": etag,
        "vault_digest": vault_digest(manifest.shas), "manifest": dict(manifest.shas), "legacy_trash": int(legacy_trash),
    }


# ------------------------------------------------------------------ reverse (Nextcloud -> vault)


def validate_manifest(manifest: object) -> dict[str, str]:
    """The manifest as {path: sha256}; anything else raises (a reverse without a manifest could overwrite anything)."""
    if not isinstance(manifest, dict):
        raise ValueError("the manifest must be a mapping of path to sha256")
    for path, sha in manifest.items():
        if not isinstance(path, str) or not path or not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise ValueError("the manifest has an entry that is not a path with a sha256")
    return dict(manifest)


def _decide_reverse(manifest_sha: str | None, local: str | None, remote: str) -> str:
    """What reverse does with one Nextcloud file. A vault file is only ever replaced while it is still the
    manifest's; a path the manifest does not know is only created when the vault has nothing there."""
    if local == remote:
        return S_UNCHANGED
    if manifest_sha is None:
        return S_WOULD_CREATE if local is None else S_CONFLICT
    if local is None or local != manifest_sha:
        return S_CONFLICT
    return S_WOULD_RESTORE


def _write_back(vault: Path, rel: str, data: bytes, status: str, manifest_sha: str | None) -> str:
    """Perform a would_restore / would_create, then read the vault copy back. Runs under the vault lock."""
    try:
        if status == S_WOULD_RESTORE:
            if _vault_sha(vault, rel) != manifest_sha:  # re-check right before replacing
                return S_CONFLICT
            vault_fs.write_bytes(vault, rel, data)
        else:
            vault_fs.write_bytes(vault, rel, data, exclusive=True)
    except vault_fs.ExclusiveExists:
        return S_CONFLICT
    done = S_RESTORED if status == S_WOULD_RESTORE else S_CREATED
    return done if _vault_sha(vault, rel) == _sha(data) else S_VERIFY_FAILED


def _reverse_one(vault: Path, nc: _Paced, rel: str, shas: dict[str, str], apply: bool) -> dict:
    row: dict[str, object] = {_PATH: rel, "size": None, _STATUS: ""}
    if not file_store.nextcloud_owns(rel):
        row[_STATUS] = S_SKIPPED  # a name the router gives to the vault state: never written back
        return row
    try:
        data = nc.read_binary("/" + rel)
        row["size"] = len(data)
        status = _decide_reverse(shas.get(rel), _vault_sha(vault, rel), _sha(data))
        if apply and status in (S_WOULD_RESTORE, S_WOULD_CREATE):
            status = _write_back(vault, rel, data, status, shas.get(rel))
        row[_STATUS] = status
    except FileTooLarge:
        row[_STATUS] = S_TOO_LARGE
    except Exception as exc:  # noqa: BLE001
        row[_STATUS] = S_ERROR
        row["error"] = type(exc).__name__
    return row


class TooManyFiles(ValueError):
    """The Nextcloud tree holds more files than the caller allows to be read in one run (nothing was read)."""


def _gone_changed(vault: Path, shas: dict[str, str], gone: list[str], hold_lock: bool) -> list[str]:
    """Of the files Nextcloud no longer has: those whose vault copy is missing or is no longer the manifest's. The
    others will simply be there again after a rollback (their vault copy was never touched)."""
    changed = []
    with vault_fs.vault_lock(vault) if hold_lock else contextlib.nullcontext():
        for rel in gone:
            try:
                same = _vault_sha(vault, rel) == shas[rel]
            except ValueError:
                same = False
            if not same:
                changed.append(rel)
    return changed


def reverse(
    vault: Path, backend, manifest: object, *, apply: bool = False, pace: Pace | None = None, max_files: int | None = None,
    hold_lock: bool = True,
) -> dict:
    """Copy Nextcloud's current files back to the vault (the rollback after the first write). Dry run by default.
    Statuses: unchanged, would_restore/restored (the vault copy was still the manifest's), would_create/created (new in
    Nextcloud, nothing in the vault), conflict (the vault copy changed, or is gone, or a new file would land on
    another one: untouched), skipped (a name that belongs to vault state), too_large, verify_failed, error.
    `gone_in_nc` lists manifest files Nextcloud no longer has: their vault copies stay. `clean` is True only when an
    applied run left nothing but unchanged/restored/created/skipped. The Nextcloud listing must succeed (it raises
    otherwise), and with *max_files* more files than that raise TooManyFiles before any is read. Holds the vault lock
    throughout, unless the caller already holds it (hold_lock=False: the lock is not re-entrant)."""
    shas = validate_manifest(manifest)
    vault = Path(vault).resolve()
    nc = _Paced(backend, pace)
    remote = sorted(e[_PATH] for e in _nc_entries(nc) if e["type"] == "file")
    if max_files is not None and len(remote) > max_files:
        raise TooManyFiles("too many files to check in one run")
    with vault_fs.vault_lock(vault) if hold_lock else contextlib.nullcontext():
        rows = [_reverse_one(vault, nc, rel, shas, apply) for rel in remote]
    clean = apply and all(r[_STATUS] in CLEAN_STATUSES for r in rows)
    gone = sorted(set(shas) - set(remote))
    return {
        "apply": apply, "files": rows, "counts": _count(rows), "gone_in_nc": gone, "clean": clean,
        "gone_changed": _gone_changed(vault, shas, gone, hold_lock),
    }
