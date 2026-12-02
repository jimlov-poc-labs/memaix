# SPDX-License-Identifier: AGPL-3.0-or-later
"""Indexing — chunk vault content and keep the EmbeddingStore in sync.

See docs/FEATURE-SEMANTIC-SEARCH.md §6.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .. import frontmatter as fm
from .. import vault_fs

# Directories/files that must never be indexed (internal state, secrets, VCS).
_SKIP_DIR_PARTS = {"_system", ".git", "pm"}
_SKIP_FILE_NAMES = {".memaix.db", ".gitignore"}
_MEMORY = "memory"
_BACKLOG = "backlog"


def chunk_text(text: str, size: int = 800, overlap: int = 120) -> list[str]:
    """Split *text* into ~size-char chunks, preferring to break at a newline
    near the end of each window. Returns [] for empty/whitespace-only text."""
    text = text or ""
    if not text.strip():
        return []
    if len(text) <= size:
        return [text.strip()]

    chunks: list[str] = []
    n = len(text)
    start = 0
    while start < n:
        end = min(start + size, n)
        if end < n:
            back_limit = max(start, end - int(size * 0.2))
            nl = text.rfind("\n", back_limit, end)
            if nl != -1 and nl > start:
                end = nl
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)  # always make forward progress
    return chunks


def index_upsert(
    store, embedder, project: str, source_type: str, ref: str, title: str, text: str,
    *, chunk_chars: int = 800, chunk_overlap: int = 120, updated_at: str | None = None,
) -> int:
    """(Re)index one source document. Returns the number of chunks written. *updated_at*: the document's own
    modification time (ISO), default now."""
    pieces = chunk_text(text, chunk_chars, chunk_overlap)
    if not pieces:
        store.delete(project, source_type, ref)
        return 0
    vectors = embedder.embed(pieces) if embedder is not None else [None] * len(pieces)
    chunks = [
        {"chunk_ix": i, "title": title, "text": piece, "vector": vec}
        for i, (piece, vec) in enumerate(zip(pieces, vectors))
    ]
    store.replace_chunks(project, source_type, ref, chunks, updated_at=updated_at)
    return len(chunks)


def index_delete(store, project: str, source_type: str, ref: str) -> None:
    store.delete(project, source_type, ref)


def _is_skippable(vault: Path, path: Path) -> bool:
    if path.name in _SKIP_FILE_NAMES or path.name.startswith("."):
        return True
    if vault_fs.is_blocked(vault, path, user_facing=True):
        return True
    parts = path.relative_to(vault).parts
    return any(p in _SKIP_DIR_PARTS or p.lower().startswith(".memaix") for p in parts)


def _read_text(path: Path, vault: Path) -> str | None:
    """File text, or None if it cannot be read as text or is off limits."""
    try:
        return vault_fs.read_text(vault, path, user_facing=True)
    except (UnicodeDecodeError, OSError, ValueError):
        return None


def _index_memory_dir(store, embedder, project: str, vault: Path) -> tuple[int, int]:
    memory_dir = vault / _MEMORY
    chunks = sources = 0
    if not memory_dir.is_dir():
        return chunks, sources
    for p in vault_fs.iter_files(vault, memory_dir, recursive=True, user_facing=True):
        if not p.is_file() or _is_skippable(vault, p):
            continue
        text = _read_text(p, vault)
        if text is None:
            continue
        rel = str(p.relative_to(memory_dir))
        chunks += index_upsert(store, embedder, project, _MEMORY, rel, rel, text)
        sources += 1
    return chunks, sources


def _scalar_str(value, default: str) -> str:
    """Frontmatter value as a non-empty string; lists, dicts, None -> default.

    A template such as `title: [short title]` parses as a YAML list, which
    must never reach an SQL parameter.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return default
    text = str(value).strip()
    return text or default


def _index_backlog_dir(store, embedder, project: str, vault: Path) -> tuple[int, int]:
    backlog_dir = vault / _BACKLOG
    chunks = sources = 0
    if not backlog_dir.is_dir():
        return chunks, sources
    for p in vault_fs.iter_files(vault, backlog_dir, "*.md", user_facing=True):
        text = _read_text(p, vault)
        if text is None:
            continue
        try:
            meta, body = fm.split(text)
        except yaml.YAMLError:
            meta, body = {}, text  # broken frontmatter must not abort the reindex
        title = _scalar_str(meta.get("title"), p.stem)
        ref = _scalar_str(meta.get("id"), p.stem)
        chunks += index_upsert(store, embedder, project, _BACKLOG, ref, title, f"{title}\n{body}")
        sources += 1
    return chunks, sources


def _purge_reserved_file_rows(store, project: str) -> None:
    """Drop 'file' rows an older version indexed from reserved paths."""
    for ref in store.refs(project, "file"):
        if vault_fs.is_reserved_rel(ref):
            store.delete(project, "file", ref)


def _index_other_files(store, embedder, project: str, vault: Path) -> tuple[int, int]:
    chunks = sources = 0
    if not vault.is_dir():
        return chunks, sources
    for p in vault_fs.iter_files(vault, vault, recursive=True, user_facing=True):
        if not p.is_file() or _is_skippable(vault, p):
            continue
        parts = p.relative_to(vault).parts
        if parts and parts[0] in (_MEMORY, _BACKLOG):
            continue  # already covered by the memory/backlog passes
        text = _read_text(p, vault)
        if text is None:
            continue
        rel = str(p.relative_to(vault))
        chunks += index_upsert(store, embedder, project, "file", rel, rel, text)
        sources += 1
    return chunks, sources


def reindex_project(store, embedder, acl, project: str, *, nc_active: bool = False) -> dict:
    """Walk a project's vault (memory/, backlog/*.md, other text files) and
    (re)index everything. Returns {"chunks": total, "sources": count}.

    *nc_active*: the project's files live in Nextcloud (single master file store). Its vault copies are then NOT
    indexed as 'file' (the Nextcloud sync does that under the same refs), so only memory and backlog are walked."""
    vault_str = acl.resource(project, "vault")
    if not vault_str:
        raise ValueError(f"project {project!r} has no vault configured")
    vault = Path(vault_str)
    _purge_reserved_file_rows(store, project)
    total_chunks = 0
    sources = 0
    passes = (_index_memory_dir, _index_backlog_dir) if nc_active else (_index_memory_dir, _index_backlog_dir, _index_other_files)
    for index_pass in passes:
        chunks, n = index_pass(store, embedder, project, vault)
        total_chunks += chunks
        sources += n
    return {"chunks": total_chunks, "sources": sources}
