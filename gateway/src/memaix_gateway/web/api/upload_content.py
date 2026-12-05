# SPDX-License-Identifier: AGPL-3.0-or-later
"""Content checks for the script upload (files_upload.py) beyond magic bytes.

Office files (docx/xlsx/pptx) are ZIP archives. They are judged from the ZIP
central directory only: nothing is ever unpacked, to disk or to memory. Every
check fails closed: a broken, truncated or odd archive is refused, and so is
anything this module did not expect (a bare except turns into a refusal).

The size and ratio limits only apply to the sizes the archive DECLARES in its
own headers. An archive can lie about them, so these limits are no protection
against a bomb that lies: whatever opens or converts the file later needs its
own caps. Likewise the content of parts (embedded OLE objects, external links,
nested Office files, hyperlinks) is not scanned; only known active-content
names are refused.

csv/txt must be strict UTF-8 (a BOM is fine) without NUL bytes; the check runs
chunk by chunk while the body streams in."""

from __future__ import annotations

import codecs
import re
import struct
import unicodedata
import zipfile
from typing import BinaryIO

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
_CONTENT_TYPES = "[Content_Types].xml"
_MAIN_PARTS = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
OFFICE_EXTENSIONS = frozenset(_MAIN_PARTS)
TEXT_EXTENSIONS = frozenset({"csv", "txt"})
_BANNED_SEGMENT_EXT = frozenset(
    {"exe", "dll", "bat", "cmd", "com", "scr", "js", "vbs", "ps1", "msi", "jar", "sh", "ocx", "lnk"}
)
_BANNED_SEGMENT_NAMES = frozenset({"vbaproject.bin", "activex", "macrosheets"})
_OLE_OBJECT_PREFIX = "oleobject"
_DRIVE = re.compile(r"^[A-Za-z]:")


class ContentRejected(ValueError):
    """The file content is not acceptable for its extension."""


# ---------------------------------------------------------------------------
# Office (ZIP)
# ---------------------------------------------------------------------------


def _fold(text: str) -> str:
    """NFC + lower case, the form names are compared in."""
    return unicodedata.normalize("NFC", text).lower()


def _segment_is_banned(segment: str) -> bool:
    # Windows ignores trailing dots and spaces, so 'evil.exe ' is 'evil.exe'.
    low = _fold(segment).rstrip(" .")
    if low in _BANNED_SEGMENT_NAMES:
        return True
    return "." in low and low.rsplit(".", 1)[-1] in _BANNED_SEGMENT_EXT


def _is_ole_binary(segments: list[str]) -> bool:
    """oleObject*.bin anywhere, or any .bin below an embeddings/ folder."""
    leaf = _fold(segments[-1]).rstrip(" .")
    if not leaf.endswith(".bin"):
        return False
    return leaf.startswith(_OLE_OBJECT_PREFIX) or "embeddings" in (_fold(s).rstrip(" .") for s in segments[:-1])


def _bad_entry_name(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or _DRIVE.match(name):
        return True
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return True
    segments = name.split("/")
    if ".." in segments or any(_segment_is_banned(seg) for seg in segments):
        return True
    return _is_ole_binary(segments)


def _bad_entry(info: zipfile.ZipInfo) -> bool:
    if _bad_entry_name(info.filename) or info.flag_bits & 0x1:
        return True
    if info.compress_type not in _ALLOWED_COMPRESSION:
        return True
    return info.file_size > RATIO_FLOOR_BYTES and info.file_size > MAX_RATIO * max(info.compress_size, 1)


def _within_size_limits(infos: list[zipfile.ZipInfo]) -> bool:
    total = sum(i.file_size for i in infos)
    packed = sum(i.compress_size for i in infos)
    if total > MAX_UNCOMPRESSED_BYTES:
        return False
    return not (total > RATIO_FLOOR_BYTES and total > MAX_RATIO * max(packed, 1))


def _declared_directory(fileobj: BinaryIO) -> tuple[int, int] | None:
    """(entry count, central directory size) from the end-of-central-directory
    record, read from the tail of the file, or None when it is absent, ZIP64
    (locator in front of the EOCD, or saturated fields) or malformed."""
    fileobj.seek(0, 2)
    size = fileobj.tell()
    fileobj.seek(max(0, size - _EOCD_TAIL_BYTES))
    tail = fileobj.read()
    pos = tail.rfind(_EOCD_SIG)
    if pos < 0 or len(tail) - pos < _EOCD_STRUCT.size:
        return None
    if tail[max(0, pos - _ZIP64_LOCATOR_SIZE) : pos].startswith(_ZIP64_LOCATOR_SIG):
        return None  # zipfile would take the numbers from the zip64 record instead
    _sig, _disk, _cd_disk, _on_disk, entries, cd_size, _cd_off, _comment = _EOCD_STRUCT.unpack_from(tail, pos)
    if entries == _ZIP64_MARK or cd_size == 0xFFFFFFFF:
        return None
    return entries, cd_size


def _directory_is_sane(fileobj: BinaryIO) -> bool:
    declared = _declared_directory(fileobj)
    if declared is None:
        return False
    entries, cd_size = declared
    return 0 < entries <= MAX_ENTRIES and cd_size <= MAX_CENTRAL_DIR_BYTES


def _entries_fit_kind(infos: list[zipfile.ZipInfo], ext: str) -> bool:
    names = [i.filename for i in infos]
    if len(names) > MAX_ENTRIES or len({_fold(n) for n in names}) != len(names):
        return False  # too many, or duplicates (also differing only in case or Unicode form)
    return _CONTENT_TYPES in names and _MAIN_PARTS[ext] in names  # exact spelling


def _office_ok(fileobj: BinaryIO, ext: str) -> bool:
    if ext not in _MAIN_PARTS or not _directory_is_sane(fileobj):
        return False
    fileobj.seek(0)
    with zipfile.ZipFile(fileobj) as archive:  # reads the central directory only
        infos = archive.infolist()
        if not _entries_fit_kind(infos, ext) or any(_bad_entry(i) for i in infos):
            return False
        return _within_size_limits(infos)


def check_office_archive(fileobj: BinaryIO, ext: str) -> None:
    """Raise ContentRejected unless *fileobj* (seekable) is a plausible, safe
    OOXML package of kind *ext*. Never reads any entry's data. Leaves the file
    position at 0."""
    try:
        ok = _office_ok(fileobj, ext)
    except Exception:  # noqa: BLE001
        ok = False
    finally:
        try:
            fileobj.seek(0)
        except (OSError, ValueError):
            pass
    if not ok:
        raise ContentRejected("not an acceptable office archive")


# ---------------------------------------------------------------------------
# csv / txt
# ---------------------------------------------------------------------------


class Utf8TextCheck:
    """Incremental strict-UTF-8 and no-NUL check over a chunked body."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")

    def feed(self, chunk: bytes) -> None:
        if b"\x00" in chunk:
            raise ContentRejected("NUL byte in text file")
        try:
            self._decoder.decode(chunk)
        except UnicodeDecodeError as exc:
            raise ContentRejected("not valid UTF-8") from exc

    def finish(self) -> None:
        try:
            self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise ContentRejected("truncated UTF-8") from exc
