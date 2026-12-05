# SPDX-License-Identifier: AGPL-3.0-or-later
"""nc_files_* tools — Nextcloud (WebDAV) file access via the connector
framework (FEATURE-NEXTCLOUD-BACKEND.md §4).

Deliberately a separate tool surface from files_* (tools/files.py, the
local vault) rather than a second backend behind the same tools — the two
have different resource keys and there's no ambiguity about which storage
a call reaches. `_files` accepts a connectors.base.FilesBackend duck type,
built by server.py via the connector registry.
"""

from __future__ import annotations

import base64
import hashlib

from ..acl import Acl
from ..connectors.adapters.files_webdav import (
    MAX_TEXT_READ_BYTES,
    FileExists,
    FileTooLarge,
    clean_path,
    encode_text,
)
from ..web.api.upload_content import ContentRejected, check_text_write, extension_of, validate_bytes
from .nc_trash import PROTECTED_OVERWRITE_MSG, is_protected

# Binary payloads travel as base64 inside the MCP call, so they are capped far
# below the web UI's limits. Larger files go through the web upload.
MAX_MCP_BINARY_BYTES = 5 * 1024 * 1024


def _must_create(path: str, create_only: bool, protected) -> bool:
    """True when the write has to be create-only because the path is protected and
    the caller did not pass protected=true: the server's If-None-Match decides, so there is no
    check-then-write race. A path that cannot be validated cannot be judged unprotected,
    so it is written create-only too (fail closed); the write itself refuses it anyway."""
    if not isinstance(protected, bool):
        raise ValueError("protected must be true or false")
    if create_only or protected:
        return create_only
    try:
        return is_protected(clean_path(path))
    except ValueError:
        return True


def nc_files_list(acl: Acl, user_id: str, project: str, path: str = "/", *, _files) -> list[dict]:
    acl.enforce(user_id, project, "collaborator")
    return _files.list_files(path)


def nc_files_read(acl: Acl, user_id: str, project: str, path: str, *, _files) -> str:
    acl.enforce(user_id, project, "collaborator")
    try:
        return _files.read_file(path)
    except FileTooLarge:
        raise ValueError(
            f"file too large for nc_files_read (max {MAX_TEXT_READ_BYTES} bytes); use nc_files_read_binary"
        ) from None


def nc_files_download(acl: Acl, user_id: str, project: str, path: str, *, _files) -> bytes:
    """Raw file bytes for the web UI's download — not an MCP tool. Any member
    may download, same as reading the project's files in the web UI."""
    acl.enforce(user_id, project, "reader")
    return _files.read_binary(path)


def _exists_error(path: str, create_only: bool) -> ValueError:
    if create_only:
        return ValueError(f"already exists: {path} (create_only refuses to overwrite)")
    return ValueError(PROTECTED_OVERWRITE_MSG)


def nc_files_write(
    acl: Acl, user_id: str, project: str, path: str, content: str, create_only: bool = False, protected: bool = False,
    *, _files,
) -> str:
    """Write text. create_only refuses to overwrite an existing file; so does a
    protected path (decisions/, agent/, *-approved*, *-draft-N*) unless protected=true."""
    acl.enforce(user_id, project, "collaborator")
    check_text_write(path, content)  # no binary-only names as text, no NUL in md/txt/csv
    encode_text(content)  # fail closed on non-text or oversized content before anything else happens
    must_create = _must_create(path, create_only, protected)
    try:
        if must_create:
            return _files.write_file(path, content, create_only=True)
        return _files.write_file(path, content)
    except FileExists:
        raise _exists_error(path, create_only) from None


def _check_binary_name(path: str) -> None:
    """The extension rule of the web upload on the name as sent AND as the path
    is cleaned for writing, so a spelling trick cannot pass one and use the other."""
    extension_of(path)
    extension_of(clean_path(path))


def _decode_base64(content_base64: object) -> bytes:
    if not isinstance(content_base64, str):
        raise ValueError("content_base64 must be a string")
    if len(content_base64) > (MAX_MCP_BINARY_BYTES * 4) // 3 + len(content_base64) // 60 + 16:
        raise ContentRejected("too_large_mcp")
    compact = "".join(content_base64.split())  # line-wrapped base64 is fine
    if not compact:
        raise ContentRejected("empty")
    try:
        data = base64.b64decode(compact, validate=True)
    except ValueError:  # binascii.Error is a ValueError
        raise ValueError(
            "content_base64 must be standard base64 (RFC 4648 alphabet, with = padding; whitespace is ignored)"
        ) from None
    if len(data) > MAX_MCP_BINARY_BYTES:
        raise ContentRejected("too_large_mcp")
    return data


def nc_files_write_binary(
    acl: Acl, user_id: str, project: str, path: str, content_base64: str, create_only: bool = True,
    protected: bool = False, *, _files,
) -> dict:
    """Write a binary file given as base64. Allowed types (one extension only): png, jpg, jpeg, webp,
    gif, pdf, docx, xlsx, pptx, csv, txt, md, epub, max 5 MiB. The decoded bytes get the same checks as the
    web upload before anything reaches Nextcloud: header, Office/EPUB package contents (no macros,
    OLE objects or executables), strict UTF-8 for text. A refusal is a ValueError whose message says what
    was stopped and why. Never overwrites unless create_only=False is passed explicitly. Returns size
    and sha256 so the caller can verify with nc_files_read_binary."""
    acl.enforce(user_id, project, "collaborator")
    must_create = _must_create(path, create_only, protected)
    _check_binary_name(path)
    data = _decode_base64(content_base64)
    validate_bytes(clean_path(path), data)  # fail closed: anything doubtful is refused before the write
    try:
        _files.write_binary(path, data, create_only=must_create)
    except FileExists:
        raise _exists_error(path, create_only) from None
    return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def nc_files_read_binary(acl: Acl, user_id: str, project: str, path: str, *, _files) -> dict:
    """Read a file as base64 with size and sha256 (for verified read-back)."""
    acl.enforce(user_id, project, "collaborator")
    try:
        data = _files.read_binary(path, max_bytes=MAX_MCP_BINARY_BYTES)
    except FileTooLarge:
        raise ValueError(f"file too large for MCP (max {MAX_MCP_BINARY_BYTES} bytes); use the web download") from None
    return {
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_base64": base64.b64encode(data).decode("ascii"),
    }


def nc_files_search(acl: Acl, user_id: str, project: str, query: str, path: str = "/", *, _files) -> list[dict]:
    acl.enforce(user_id, project, "collaborator")
    return _files.search_files(query, path)


DEFAULT_SHARE_DAYS = 7
MAX_SHARE_DAYS = 90


def nc_share_link(
    acl: Acl, user_id: str, project: str, path: str, expire_days: int = DEFAULT_SHARE_DAYS,
    password: str | None = None, *, _files,
) -> dict:
    """Create a public, read-only Nextcloud link for a file or folder.

    Anyone holding the URL can read it without signing in, so: owner only,
    always read-only, always expiring (default 7 days, max 90), optional
    password. The password is never echoed back."""
    acl.enforce(user_id, project, "owner")
    if not isinstance(expire_days, int) or isinstance(expire_days, bool) or not 1 <= expire_days <= MAX_SHARE_DAYS:
        raise ValueError(f"expire_days must be between 1 and {MAX_SHARE_DAYS}")
    if not hasattr(_files, "create_share_link"):
        raise ValueError("this files backend cannot create share links")
    res = _files.create_share_link(path, expire_days=expire_days, password=password or None)
    return {
        "path": path, "url": res["url"], "expires": res["expires"],
        "read_only": True, "password_protected": bool(password),
    }
