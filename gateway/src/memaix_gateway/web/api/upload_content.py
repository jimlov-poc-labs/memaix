# SPDX-License-Identifier: AGPL-3.0-or-later
"""Content checks shared by every client-controlled binary write: the script
upload (files_upload.py) and the MCP tool nc_files_write_binary.

Allowed types, one extension per file name:
  images/pdf     png jpg jpeg webp gif pdf   (magic bytes)
  ZIP packages   docx xlsx pptx epub         (ZIP signature + central directory)
  text           csv txt md                  (strict UTF-8, no NUL)

ZIP packages are judged from the ZIP central directory only: nothing is ever
unpacked, to disk or to memory. The one exception is the 20-byte, stored
``mimetype`` entry of an EPUB. Every check fails closed: a broken, truncated or
odd archive is refused, and so is anything this module did not expect (a bare
except turns into a refusal).

The size and ratio limits only apply to the sizes the archive DECLARES in its
own headers. An archive can lie about them, so these limits are no protection
against a bomb that lies: whatever opens or converts the file later needs its
own caps. Likewise the content of parts (embedded OLE objects, external links,
nested Office files, hyperlinks, HTML) is not scanned; only known
active-content names are refused.

Every refusal is a ContentRejected with a stable ``code`` and ONE fixed English
sentence for that code. The only caller-controlled text in a sentence is the
extension or file name, reduced to a safe character set and clipped."""

from __future__ import annotations

import codecs
import io
import re
import struct
import unicodedata
import zipfile
from typing import BinaryIO, NamedTuple

MAX_ENTRIES = 2000
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_RATIO = 100
RATIO_FLOOR_BYTES = 1024 * 1024  # below this a high ratio is harmless
MAX_CENTRAL_DIR_BYTES = 2 * 1024 * 1024
_EOCD_SIG = b"PK\x05\x06"
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_LOCATOR_SIZE = 20
_EOCD_STRUCT = struct.Struct("<4s4H2LH")  # signature, disk fields, entries, cd size, cd offset, comment len
_EOCD_TAIL_BYTES = _EOCD_STRUCT.size + 0xFFFF
_ZIP64_MARK = 0xFFFF
_ALLOWED_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_ZIP_LOCAL_HEADER = b"PK\x03\x04"
_CONTENT_TYPES = "[Content_Types].xml"
_EPUB_MIMETYPE_NAME = "mimetype"
_EPUB_MIMETYPE = b"application/epub+zip"
_OLE_OBJECT_PREFIX = "oleobject"
_DRIVE = re.compile(r"^[A-Za-z]:")
_SAFE_TEXT = re.compile(r"[^A-Za-z0-9._-]")

IMAGE_EXTENSIONS = ("png", "jpg", "jpeg", "webp", "gif", "pdf")
OFFICE_EXTENSIONS = frozenset({"docx", "xlsx", "pptx"})
ZIP_EXTENSIONS = OFFICE_EXTENSIONS | {"epub"}
TEXT_EXTENSIONS = frozenset({"csv", "txt", "md"})
ALLOWED_ORDER = (*IMAGE_EXTENSIONS, "docx", "xlsx", "pptx", "csv", "txt", "md", "epub")
ALLOWED_EXTENSIONS = frozenset(ALLOWED_ORDER)
ALLOWED_TEXT = ", ".join(ALLOWED_ORDER)

_EXEC_EXTENSIONS = frozenset(
    {
        "exe", "dll", "bat", "cmd", "com", "scr", "js", "vbs", "ps1", "msi", "jar", "sh", "ocx", "lnk",
        "hta", "wsf", "vbe", "jse", "pif", "cpl", "reg",
    }
)
_SEGMENT_CODES = {"vbaproject.bin": "zip_macro", "activex": "zip_activex", "macrosheets": "zip_macrosheet"}

_REJ = "The .{ext} file was rejected: "
_RESAVE = " Save it again from the program that made it."
_UTF8_HINT = "Re-save it as UTF-8."
MESSAGES = {
    "empty": "The file is empty.",
    "bad_path": "The file path is not acceptable. Use a relative path without '..', hidden folders or backslashes.",
    "name_empty": "The file name is missing before the extension (.{ext}). Give the file a name.",
    "ext_none": "The file name has no extension. Allowed types: {allowed}.",
    "ext_multi": "The file name has more than one extension ({name}); use a single extension. Allowed types: {allowed}.",
    "ext_not_allowed": "File type .{ext} is not allowed. Allowed types: {allowed}.",
    "name_trailing": "The file name ends with a space or a dot. Remove it and try again.",
    "text_binary_type": "Files of type .{ext} cannot be written as text; use nc_files_write_binary (base64).",
    "text_ext_not_allowed": "Files of type .{ext} cannot be written as text. Allowed text types: {text_allowed}.",
    "text_ext_none": "The file name has no extension. Allowed text types: {text_allowed}.",
    "name_colon": "The file name must not contain ':'.",
    "rename_type": "Renaming a file to a different type is not allowed; upload it again with the correct type.",
    "rename_target": "Renaming to .{ext} is not allowed; allowed types: {rename_allowed}.",
    "rename_target_none": "Renaming to a name without an extension is not allowed; allowed types: {rename_allowed}.",
    "rename_legacy": "A .{ext} file can only be renamed to the same type (.{ext}).",
    "rename_legacy_none": "A file without an extension can only be renamed to a name without an extension.",
    "magic": "The content does not look like a .{ext} (the file header does not match).",
    "too_large_web": "The file is too large (max 10 MiB for the web upload).",
    "too_large_mcp": "File too large for MCP (max 5 MiB); use the web upload (max 10 MiB).",
    "text_nul": "The .{ext} file contains a NUL character. Remove it or save the file as plain UTF-8 text.",
    "text_utf8": "The .{ext} file is not valid UTF-8 (invalid byte at position {pos}). " + _UTF8_HINT,
    "text_utf8_end": "The .{ext} file ends in the middle of a character, so it is not valid UTF-8. " + _UTF8_HINT,
    "zip_corrupt": _REJ + "it is corrupt or incomplete, or it is not a ZIP package." + _RESAVE,
    "zip_zip64": _REJ + "it uses the ZIP64 format, which is not supported." + _RESAVE,
    "zip_wrong_kind": _REJ + "it is a ZIP archive but not a real .{ext} document (required parts are missing)." + _RESAVE,
    "zip_macro": _REJ + "it contains a macro (vbaProject.bin). Remove macros or save without macros.",
    "zip_activex": _REJ + "it contains ActiveX controls. Remove them.",
    "zip_macrosheet": _REJ + "it contains Excel macro sheets. Remove them or save without macros.",
    "zip_ole": _REJ + "it embeds an OLE object (embeddings/*.bin). Remove embedded objects.",
    "zip_executable": _REJ + "it contains an executable or script file (.{part_ext}). Remove it and save again.",
    "zip_too_many": _REJ + "the archive has more than 2000 entries.",
    "zip_too_big": _REJ + "it is too large when unpacked (over 200 MiB).",
    "zip_ratio": _REJ + "it is compressed suspiciously hard (ratio over 100), which is typical for a zip bomb.",
    "zip_encrypted": _REJ + "it is encrypted or password protected. Remove the password and save again.",
    "zip_unsafe_name": _REJ + "it contains a part with an unsafe name (for example '..' or an absolute path).",
    "zip_duplicates": _REJ + "it contains two parts with the same name (ignoring upper and lower case).",
    "zip_compression": _REJ + "it uses a compression method that is not supported." + _RESAVE,
    "epub_mimetype": _REJ + "the first entry must be an uncompressed 'mimetype' file containing 'application/epub+zip'.",
    "epub_container": _REJ + "META-INF/container.xml is missing, so it is not a valid EPUB." + _RESAVE,
}


class ContentRejected(ValueError):
    """A file the upload rules refuse. ``code`` is stable, ``message`` the one
    fixed sentence for that code (also the str() of the exception)."""

    def __init__(self, code: str, **fields: object):
        fields.setdefault("allowed", ALLOWED_TEXT)
        fields.setdefault("text_allowed", TEXT_WRITE_LIST)
        fields.setdefault("rename_allowed", RENAME_ALLOWED_LIST)
        self.code = code
        self.message = MESSAGES[code].format(**fields)
        super().__init__(self.message)


def _safe(text: str, limit: int = 40) -> str:
    """Caller-controlled text reduced to [A-Za-z0-9._-] and clipped."""
    return _SAFE_TEXT.sub("?", text)[:limit]


def _fold(text: str) -> str:
    """NFC + lower case, the form names are compared in."""
    return unicodedata.normalize("NFC", text).lower()


# ---------------------------------------------------------------------------
# Name, magic bytes
# ---------------------------------------------------------------------------


def _tail_extension(name: str) -> str:
    """Lower-case text after the last dot of *name* (no trailing dots or spaces), or ''."""
    core = _fold(name).rstrip(" .")
    return core.rsplit(".", 1)[-1] if "." in core else ""


def extension_of(rel: str) -> str:
    """The one allowed extension of the file name, lower-case. Raises
    ContentRejected for no extension, a second extension (x.png.exe, x.exe.png),
    one outside the allowlist, or a name ending in a space or dot."""
    name = rel.rsplit("/", 1)[-1]
    core = name.rstrip(" .")
    if core != name and _tail_extension(core) in ALLOWED_EXTENSIONS:
        _refuse_trailing(name)  # Windows would drop the dot or space: not the name that was checked
    name = core  # the cleaned name is what the messages show
    if name.count(".") == 0:
        raise ContentRejected("ext_none")
    if name.count(".") > 1:
        raise ContentRejected("ext_multi", name=_safe(name))
    stem, ext = name.rsplit(".", 1)
    ext = ext.lower()
    if not stem:
        raise ContentRejected("name_empty", ext=_safe(ext, 12))
    if ext not in ALLOWED_EXTENSIONS:
        raise ContentRejected("ext_not_allowed", ext=_safe(ext, 12))
    return ext


def magic_matches(ext: str, head: bytes) -> bool:
    if ext == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == "gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == "pdf":
        return head.startswith(b"%PDF-")
    if ext in ZIP_EXTENSIONS:
        return head.startswith(_ZIP_LOCAL_HEADER)  # the archive itself is checked by check_zip_archive
    # csv/txt/md have no magic; their bytes are checked as UTF-8. Anything else: no.
    return ext in TEXT_EXTENSIONS


def check_magic(ext: str, head: bytes) -> None:
    if not magic_matches(ext, head):
        raise ContentRejected("magic", ext=_safe(ext, 12))


# ---------------------------------------------------------------------------
# ZIP packages (docx, xlsx, pptx, epub)
# ---------------------------------------------------------------------------


class _Kind(NamedTuple):
    main_part: str
    missing_code: str
    banned_ext: frozenset[str]
    needs_content_types: bool


_OFFICE_BANNED = _EXEC_EXTENSIONS
_KINDS = {
    "docx": _Kind("word/document.xml", "zip_wrong_kind", _OFFICE_BANNED, True),
    "xlsx": _Kind("xl/workbook.xml", "zip_wrong_kind", _OFFICE_BANNED, True),
    "pptx": _Kind("ppt/presentation.xml", "zip_wrong_kind", _OFFICE_BANNED, True),
    # an EPUB has no need for any binary blob or script
    "epub": _Kind("META-INF/container.xml", "epub_container", _EXEC_EXTENSIONS | {"bin"}, False),
}


def _unsafe_name(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or ":" in name or _DRIVE.match(name):
        return True
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return True
    return ".." in name.split("/")


def _is_ole_binary(segments: list[str]) -> bool:
    """oleObject*.bin anywhere, or any .bin below an embeddings/ folder."""
    leaf = _fold(segments[-1]).rstrip(" .")
    if not leaf.endswith(".bin"):
        return False
    return leaf.startswith(_OLE_OBJECT_PREFIX) or "embeddings" in (_fold(s).rstrip(" .") for s in segments[:-1])


class _ArchiveCheck:
    """One archive check; every refusal is a ContentRejected."""

    def __init__(self, fileobj: BinaryIO, ext: str):
        self.fileobj = fileobj
        self.ext = ext
        self.kind = _KINDS[ext]

    def reject(self, code: str, **fields: object) -> ContentRejected:
        return ContentRejected(code, ext=self.ext, **fields)

    # -- end-of-central-directory, before zipfile parses anything ----------

    def _eocd_tail(self) -> bytes:
        self.fileobj.seek(0, 2)
        size = self.fileobj.tell()
        self.fileobj.seek(max(0, size - _EOCD_TAIL_BYTES))
        return self.fileobj.read()

    def check_directory(self) -> None:
        tail = self._eocd_tail()
        pos = tail.rfind(_EOCD_SIG)
        if pos < 0 or len(tail) - pos < _EOCD_STRUCT.size:
            raise self.reject("zip_corrupt")
        if tail[max(0, pos - _ZIP64_LOCATOR_SIZE) : pos].startswith(_ZIP64_LOCATOR_SIG):
            raise self.reject("zip_zip64")  # zipfile would take the numbers from the zip64 record instead
        fields = _EOCD_STRUCT.unpack_from(tail, pos)
        entries, cd_size = fields[4], fields[5]
        if entries == _ZIP64_MARK or cd_size == 0xFFFFFFFF:
            raise self.reject("zip_zip64")
        if entries == 0:
            raise self.reject("zip_corrupt")
        if entries > MAX_ENTRIES or cd_size > MAX_CENTRAL_DIR_BYTES:
            raise self.reject("zip_too_many")

    # -- per entry ----------------------------------------------------------

    def _check_segment(self, segment: str) -> None:
        # Windows ignores trailing dots and spaces, so 'evil.exe ' is 'evil.exe'.
        low = _fold(segment).rstrip(" .")
        code = _SEGMENT_CODES.get(low)
        if code:
            raise self.reject(code)
        part_ext = low.rsplit(".", 1)[-1] if "." in low else ""
        if part_ext in self.kind.banned_ext:
            raise self.reject("zip_executable", part_ext=part_ext)

    def _check_name(self, name: str) -> None:
        if _unsafe_name(name):
            raise self.reject("zip_unsafe_name")
        segments = name.split("/")
        for segment in segments:
            self._check_segment(segment)
        if _is_ole_binary(segments):
            raise self.reject("zip_ole")

    def _check_entry(self, info: zipfile.ZipInfo) -> None:
        self._check_name(info.filename)
        if info.flag_bits & 0x1:
            raise self.reject("zip_encrypted")
        if info.compress_type not in _ALLOWED_COMPRESSION:
            raise self.reject("zip_compression")
        if info.file_size > RATIO_FLOOR_BYTES and info.file_size > MAX_RATIO * max(info.compress_size, 1):
            raise self.reject("zip_ratio")

    # -- whole archive ------------------------------------------------------

    def _check_names_unique(self, infos: list[zipfile.ZipInfo]) -> None:
        names = [i.filename for i in infos]
        if len(names) > MAX_ENTRIES:
            raise self.reject("zip_too_many")
        if len({_fold(n) for n in names}) != len(names):
            raise self.reject("zip_duplicates")  # also names differing only in case or Unicode form

    def _check_totals(self, infos: list[zipfile.ZipInfo]) -> None:
        total = sum(i.file_size for i in infos)
        packed = sum(i.compress_size for i in infos)
        if total > MAX_UNCOMPRESSED_BYTES:
            raise self.reject("zip_too_big")
        if total > RATIO_FLOOR_BYTES and total > MAX_RATIO * max(packed, 1):
            raise self.reject("zip_ratio")

    def _check_required_parts(self, infos: list[zipfile.ZipInfo]) -> None:
        names = {i.filename for i in infos}  # exact spelling, not folded
        if self.kind.needs_content_types and _CONTENT_TYPES not in names:
            raise self.reject(self.kind.missing_code)
        if self.kind.main_part not in names:
            raise self.reject(self.kind.missing_code)

    def _check_epub_mimetype(self, archive: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> None:
        first = min(infos, key=lambda i: i.header_offset)  # the entry that comes first in the file
        ok = (
            first.header_offset == 0
            and first.filename == _EPUB_MIMETYPE_NAME
            and first.compress_type == zipfile.ZIP_STORED
            and first.file_size == len(_EPUB_MIMETYPE)
        )
        if not ok or archive.read(first) != _EPUB_MIMETYPE:  # stored and 20 bytes: nothing to unpack
            raise self.reject("epub_mimetype")

    def run(self) -> None:
        self.check_directory()
        self.fileobj.seek(0)
        with zipfile.ZipFile(self.fileobj) as archive:  # reads the central directory only
            infos = archive.infolist()
            self._check_names_unique(infos)
            for info in infos:
                self._check_entry(info)
            self._check_totals(infos)
            self._check_required_parts(infos)
            if self.ext == "epub":
                self._check_epub_mimetype(archive, infos)


def check_zip_archive(fileobj: BinaryIO, ext: str) -> None:
    """Raise ContentRejected unless *fileobj* (seekable) is a plausible, safe
    package of kind *ext* (docx, xlsx, pptx, epub). Leaves the position at 0."""
    try:
        if ext not in _KINDS:
            raise ContentRejected("ext_not_allowed", ext=_safe(ext, 12))
        _ArchiveCheck(fileobj, ext).run()
    except ContentRejected:
        raise
    except Exception:  # noqa: BLE001
        raise ContentRejected("zip_corrupt", ext=_safe(ext, 12)) from None
    finally:
        try:
            fileobj.seek(0)
        except (OSError, ValueError):
            pass


# ---------------------------------------------------------------------------
# csv / txt / md
# ---------------------------------------------------------------------------


class Utf8TextCheck:
    """Incremental strict-UTF-8 and no-NUL check over a chunked body."""

    def __init__(self, ext: str) -> None:
        self._ext = _safe(ext, 12)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._seen = 0  # bytes fed so far

    def feed(self, chunk: bytes) -> None:
        if b"\x00" in chunk:
            raise ContentRejected("text_nul", ext=self._ext)
        pending = len(self._decoder.getstate()[0])  # bytes of an unfinished character from the last chunk
        try:
            self._decoder.decode(chunk)
        except UnicodeDecodeError as exc:
            position = self._seen - pending + exc.start + 1
            raise ContentRejected("text_utf8", ext=self._ext, pos=position) from None
        self._seen += len(chunk)

    def finish(self) -> None:
        try:
            self._decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            raise ContentRejected("text_utf8_end", ext=self._ext) from None


# ---------------------------------------------------------------------------
# Whole file in memory (the MCP path)
# ---------------------------------------------------------------------------


def validate_bytes(name: str, data: bytes) -> str:
    """The same rules the web upload applies, on an already decoded file.
    Returns the extension; raises ContentRejected."""
    ext = extension_of(name)
    if not data:
        raise ContentRejected("empty")
    check_magic(ext, data[:16])
    if ext in ZIP_EXTENSIONS:
        check_zip_archive(io.BytesIO(data), ext)
    elif ext in TEXT_EXTENSIONS:
        text = Utf8TextCheck(ext)
        text.feed(data)
        text.finish()
    return ext


# ---------------------------------------------------------------------------
# Text writes and renames (files_write, nc_files_write, files_move, nc_files_move)
# ---------------------------------------------------------------------------

# A text write is allowlisted: only these extensions may be written as text, so a text write cannot be used to
# plant html, scripts, executables or files without an extension. Every text path uses check_text_write.
ALLOWED_TEXT_EXTENSIONS = ("md", "txt", "csv", "tsv", "json", "yaml", "yml", "xml", "rst", "log")
TEXT_WRITE_LIST = ", ".join(ALLOWED_TEXT_EXTENSIONS)
# The types a rename may end in: the upload types and the text types, each once.
RENAME_ALLOWED_LIST = ", ".join(dict.fromkeys((*ALLOWED_ORDER, *ALLOWED_TEXT_EXTENSIONS)))
_APPROVED_EXTENSIONS = ALLOWED_EXTENSIONS | frozenset(ALLOWED_TEXT_EXTENSIONS)
# Names that need binary content (or are ZIP/archive packages) keep their own message: use nc_files_write_binary.
TEXT_PATH_REFUSED = frozenset(IMAGE_EXTENSIONS) | {
    "docx", "xlsx", "pptx", "epub", "docm", "xlsm", "pptm", "dotm", "xlsb", "odt", "ods", "odp", "zip", "jar",
}
_TEXT_FAMILY = "text"
_TYPE_FAMILIES = {"jpg": "jpeg", "jpeg": "jpeg", **dict.fromkeys(ALLOWED_TEXT_EXTENSIONS, _TEXT_FAMILY)}


def _base_name(path: object) -> str:
    """Last path segment of *path*; anything that is not text has no name (fails closed in the callers)."""
    return path.rsplit("/", 1)[-1] if isinstance(path, str) else ""


def _refuse_trailing(name: str) -> None:
    """A name ending in a space or dot is refused: other layers would drop it, so it is not the name that was checked."""
    if name != name.rstrip(" ."):
        raise ContentRejected("name_trailing")


def check_text_write(path: str, content: object) -> None:
    """The one check every text write path calls with the name it is about to write. Only the allowlisted text
    types (ALLOWED_TEXT_EXTENSIONS) pass; names that need binary content keep their own message; the text must not
    hold NUL. A name that ends in a space or dot, has nothing before the extension, or is not text is refused.
    Raises ContentRejected."""
    name = _base_name(path)
    if not name:
        raise ContentRejected("bad_path")
    _refuse_trailing(name)
    ext = _tail_extension(name)
    if ext in TEXT_PATH_REFUSED:
        raise ContentRejected("text_binary_type", ext=_safe(ext, 12))
    if not ext:
        raise ContentRejected("text_ext_none")
    if ext not in ALLOWED_TEXT_EXTENSIONS:
        raise ContentRejected("text_ext_not_allowed", ext=_safe(ext, 12))
    if not _fold(name).rsplit(".", 1)[0]:
        raise ContentRejected("name_empty", ext=_safe(ext, 12))
    if isinstance(content, str) and "\x00" in content:
        raise ContentRejected("text_nul", ext=_safe(ext, 12))


def _type_family(ext: str) -> str:
    return _TYPE_FAMILIES.get(ext, ext)


def _check_rename_target(new: str) -> None:
    """The target of a rename of an approved file must be an approved type (text or upload)."""
    if new not in _APPROVED_EXTENSIONS:
        raise ContentRejected("rename_target", ext=_safe(new, 12)) if new else ContentRejected("rename_target_none")


def _refuse_odd_new_name(name: str, ext: str) -> None:
    """A colon (an NTFS stream name such as x.exe:.md) or nothing before the extension (.md) is no file name."""
    if ":" in name:
        raise ContentRejected("name_colon")
    if ext and not _fold(name).rsplit(".", 1)[0]:
        raise ContentRejected("name_empty", ext=_safe(ext, 12))


def check_rename(src: str, dst: str) -> None:
    """Rules for renaming a FILE (folders are not checked). A file never changes into a different type (pdf to docx,
    txt to epub, py to md ...): the new name would claim content nobody checked. An approved file (upload or text
    type) may only get an approved extension. A file with an unapproved extension that already exists (py, html, no
    extension ...) may still be moved, and renamed to the SAME extension only. Unchanged names always pass (a move
    into another folder, the undo of a move). Raises ContentRejected."""
    old_name, new_name = _base_name(src), _base_name(dst)
    if old_name == new_name:
        return
    _refuse_trailing(new_name)
    old, new = _tail_extension(old_name), _tail_extension(new_name)
    _refuse_odd_new_name(new_name, new)
    if new in _APPROVED_EXTENSIONS and _type_family(new) != _type_family(old):
        raise ContentRejected("rename_type")
    if old in _APPROVED_EXTENSIONS:
        _check_rename_target(new)
    elif new != old:
        raise ContentRejected("rename_legacy", ext=_safe(old, 12)) if old else ContentRejected("rename_legacy_none")
