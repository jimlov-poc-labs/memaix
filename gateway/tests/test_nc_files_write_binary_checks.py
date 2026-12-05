# SPDX-License-Identifier: AGPL-3.0-or-later
"""nc_files_write_binary (MCP) applies the same content rules as the web upload,
on the decoded bytes, before anything is written, and says what was stopped and
why in one fixed English sentence."""

from __future__ import annotations

import base64
import io
import os
import zipfile

import pytest

from memaix_gateway.acl import Acl
from memaix_gateway.tools import nc_files as t_nc
from memaix_gateway.web.api import upload_content as uc

ALLOWED = "png, jpg, jpeg, webp, gif, pdf, docx, xlsx, pptx, csv, txt, md, epub"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
GIF = b"GIF89a" + b"\x00" * 16
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 16
PDF = b"%PDF-1.7\n" + b"\x00" * 16
MAIN = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}


class Recorder:
    def __init__(self):
        self.writes: list[tuple[str, bytes]] = []

    def write_binary(self, path, data, *, create_only=False):
        self.writes.append((path, data))
        return "ok"


@pytest.fixture()
def acl():
    return Acl(users={"alice": {"grants": {"p": "owner"}}}, projects={"p": {"vault": "/nonexistent"}})


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def zipped(entries: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def office(kind: str, extra: dict[str, bytes] | None = None) -> bytes:
    return zipped({"[Content_Types].xml": b"<Types/>", MAIN[kind]: b"<d/>", **(extra or {})})


def epub(extra: dict[str, bytes] | None = None, *, mimetype: bytes = b"application/epub+zip", compress_mimetype=False,
         mimetype_first=True, container=True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        def put_mime():
            kind = zipfile.ZIP_DEFLATED if compress_mimetype else zipfile.ZIP_STORED
            zf.writestr(zipfile.ZipInfo("mimetype"), mimetype, compress_type=kind)

        if mimetype_first:
            put_mime()
        if container:
            zf.writestr("META-INF/container.xml", b"<container/>")
        zf.writestr("OEBPS/content.opf", b"<package/>")
        zf.writestr("OEBPS/ch1.xhtml", b"<html/>")
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
        if not mimetype_first:
            put_mime()
    return buf.getvalue()


def write(acl, rec, path, data):
    return t_nc.nc_files_write_binary(acl, "alice", "p", path, b64(data), _files=rec)


def refused(acl, rec, path, data) -> str:
    with pytest.raises(ValueError) as caught:
        write(acl, rec, path, data)
    assert rec.writes == []  # nothing reached the storage
    return str(caught.value)


ALLOWED_FILES = [
    ("a.png", PNG), ("a.jpg", JPG), ("a.JPEG", JPG), ("a.webp", WEBP), ("a.gif", GIF), ("a.pdf", PDF),
    ("a.docx", office("docx")), ("a.xlsx", office("xlsx")), ("a.pptx", office("pptx")),
    ("a.csv", b"a,b\n1,2\n"), ("a.txt", "här å".encode()), ("a.md", b"\xef\xbb\xbf# Title\n"),
    ("a.epub", epub()),
]


@pytest.mark.parametrize("name,data", ALLOWED_FILES, ids=[n for n, _ in ALLOWED_FILES])
def test_allowed_files_are_written_unchanged(acl, name, data):
    rec = Recorder()
    out = write(acl, rec, f"docs/{name}", data)
    assert rec.writes == [(f"docs/{name}", data)]
    assert out["size"] == len(data)


def test_allowed_list_is_the_same_as_the_web_upload():
    assert ALLOWED == uc.ALLOWED_TEXT
    assert set(ALLOWED.split(", ")) == uc.ALLOWED_EXTENSIONS


REFUSALS = [
    ("x.exe", b"MZ\x00\x00", f"File type .exe is not allowed. Allowed types: {ALLOWED}."),
    ("x.epub.exe", epub(), f"The file name has more than one extension (x.epub.exe); use a single extension. Allowed types: {ALLOWED}."),
    ("x.docx.exe", office("docx"), f"The file name has more than one extension (x.docx.exe); use a single extension. Allowed types: {ALLOWED}."),
    ("x.exe.docx", office("docx"), f"The file name has more than one extension (x.exe.docx); use a single extension. Allowed types: {ALLOWED}."),
    ("x", PDF, f"The file name has no extension. Allowed types: {ALLOWED}."),
    ("x.", PDF, f"The file name has no extension. Allowed types: {ALLOWED}."),
    ("x.bin", b"abc", f"File type .bin is not allowed. Allowed types: {ALLOWED}."),
    ("x.zip", office("docx"), f"File type .zip is not allowed. Allowed types: {ALLOWED}."),
    ("x.docm", office("docx"), f"File type .docm is not allowed. Allowed types: {ALLOWED}."),
    ("a.png", PDF, "The content does not look like a .png (the file header does not match)."),
    ("a.docx", PNG, "The content does not look like a .docx (the file header does not match)."),
    ("a.pdf", b"hello", "The content does not look like a .pdf (the file header does not match)."),
    ("a.txt", b"abc\xffdef", "The .txt file is not valid UTF-8 (invalid byte at position 4). Re-save it as UTF-8."),
    ("a.md", b"x" * 10 + b"\xc3", "The .md file ends in the middle of a character, so it is not valid UTF-8. Re-save it as UTF-8."),
    ("a.csv", b"a,b\n\x00,2\n", "The .csv file contains a NUL character. Remove it or save the file as plain UTF-8 text."),
    ("a.docx", office("docx", {"word/vbaProject.bin": b"x"}),
     "The .docx file was rejected: it contains a macro (vbaProject.bin). Remove macros or save without macros."),
    ("a.xlsx", office("xlsx", {"xl/embeddings/oleObject1.bin": b"x"}),
     "The .xlsx file was rejected: it embeds an OLE object (embeddings/*.bin). Remove embedded objects."),
    ("a.xlsx", office("xlsx", {"xl/macrosheets/sheet1.xml": b"x"}),
     "The .xlsx file was rejected: it contains Excel macro sheets. Remove them or save without macros."),
    ("a.docx", office("docx", {"word/activeX/activeX1.xml": b"x"}),
     "The .docx file was rejected: it contains ActiveX controls. Remove them."),
    ("a.pptx", office("pptx", {"ppt/evil.exe": b"x"}),
     "The .pptx file was rejected: it contains an executable or script file (.exe). Remove it and save again."),
    ("a.docx", office("docx", {"word/../../evil.xml": b"x"}),
     "The .docx file was rejected: it contains a part with an unsafe name (for example '..' or an absolute path)."),
    ("a.docx", office("docx", {f"word/m/{i}.xml": b"x" for i in range(2001)}),
     "The .docx file was rejected: the archive has more than 2000 entries."),
    ("a.docx", office("docx", {"word/zeros.xml": b"\x00" * (4 * 1024 * 1024)}),
     "The .docx file was rejected: it is compressed suspiciously hard (ratio over 100), which is typical for a zip bomb."),
    ("a.docx", zipped({"hello.txt": b"hi"}),
     "The .docx file was rejected: it is a ZIP archive but not a real .docx document (required parts are missing). "
     "Save it again from the program that made it."),
    ("a.docx", office("docx")[:-9],
     "The .docx file was rejected: it is corrupt or incomplete, or it is not a ZIP package. "
     "Save it again from the program that made it."),
    ("a.epub", epub(compress_mimetype=True),
     "The .epub file was rejected: the first entry must be an uncompressed 'mimetype' file containing 'application/epub+zip'."),
    ("a.epub", epub(mimetype=b"application/zip"),
     "The .epub file was rejected: the first entry must be an uncompressed 'mimetype' file containing 'application/epub+zip'."),
    ("a.epub", epub(mimetype_first=False),
     "The .epub file was rejected: the first entry must be an uncompressed 'mimetype' file containing 'application/epub+zip'."),
    ("a.epub", epub(container=False),
     "The .epub file was rejected: META-INF/container.xml is missing, so it is not a valid EPUB. "
     "Save it again from the program that made it."),
    ("a.epub", epub({"OEBPS/app.js": b"alert(1)"}),
     "The .epub file was rejected: it contains an executable or script file (.js). Remove it and save again."),
    ("a.epub", epub({"OEBPS/blob.bin": b"x"}),
     "The .epub file was rejected: it contains an executable or script file (.bin). Remove it and save again."),
    ("a.epub", epub({"OEBPS/x.exe.": b"x"}),
     "The .epub file was rejected: it contains an executable or script file (.exe). Remove it and save again."),
]


@pytest.mark.parametrize("name,data,message", REFUSALS, ids=[f"{n}-{i}" for i, (n, _, _) in enumerate(REFUSALS)])
def test_refusal_message_is_exact_and_nothing_is_written(acl, name, data, message):
    assert refused(acl, Recorder(), f"docs/{name}", data) == message


def test_empty_content_is_refused(acl):
    rec = Recorder()
    with pytest.raises(ValueError) as caught:
        t_nc.nc_files_write_binary(acl, "alice", "p", "docs/a.pdf", "", _files=rec)
    assert str(caught.value) == "The file is empty."
    assert rec.writes == []


def test_too_large_message_points_to_the_web_upload(acl):
    rec = Recorder()
    big = b64(PDF + b"\x00" * t_nc.MAX_MCP_BINARY_BYTES)
    with pytest.raises(ValueError) as caught:
        t_nc.nc_files_write_binary(acl, "alice", "p", "docs/a.pdf", big, _files=rec)
    assert str(caught.value) == "File too large for MCP (max 5 MiB); use the web upload (max 10 MiB)."
    assert rec.writes == []


def test_encrypted_entry_message(acl):
    blob = bytearray(office("docx"))
    pos = blob.find(b"PK\x01\x02")
    while pos != -1:
        blob[pos + 8] |= 0x01
        pos = blob.find(b"PK\x01\x02", pos + 1)
    msg = refused(acl, Recorder(), "docs/a.docx", bytes(blob))
    assert msg == "The .docx file was rejected: it is encrypted or password protected. Remove the password and save again."


def test_messages_never_echo_paths_or_unsafe_text(acl):
    rec = Recorder()
    msg = refused(acl, rec, "secret/dir/<script>%.exe", b"x")
    assert "secret" not in msg
    assert "<" not in msg
    msg2 = refused(acl, rec, "d/" + "a" * 300 + ".b.c", b"x")
    assert len(msg2) < 400


def test_incompressible_office_still_passes(acl):
    rec = Recorder()
    write(acl, rec, "docs/a.xlsx", office("xlsx", {"xl/media/big.xml": os.urandom(300 * 1024)}))
    assert len(rec.writes) == 1


def test_epub_with_fonts_images_and_css_passes(acl):
    rec = Recorder()
    extra = {
        "OEBPS/style.css": b"p{}", "OEBPS/toc.ncx": b"<ncx/>", "OEBPS/cover.png": PNG, "OEBPS/p.jpg": JPG,
        "OEBPS/f.woff2": b"wOF2", "OEBPS/f.ttf": b"\x00\x01", "OEBPS/f.otf": b"OTTO", "OEBPS/i.svg": b"<svg/>",
        "OEBPS/g.gif": GIF, "OEBPS/w.webp": WEBP, "OEBPS/a.txt": b"x",
    }
    write(acl, rec, "docs/book.epub", epub(extra))
    assert len(rec.writes) == 1


def test_epub_mimetype_not_first_in_file_is_refused_even_if_listed_first(acl):
    # the stored 20-byte mimetype sits second in the file: header_offset != 0
    assert refused(acl, Recorder(), "docs/a.epub", epub(mimetype_first=False)).startswith("The .epub file was rejected: the first entry")


@pytest.mark.parametrize("part", ["hta", "wsf", "vbe", "jse", "pif", "cpl", "reg", "HTA", "reg."])
def test_more_script_extensions_refused_in_office_and_epub(acl, part):
    shown = part.lower().rstrip(".")
    expect = f"was rejected: it contains an executable or script file (.{shown}). Remove it and save again."
    assert refused(acl, Recorder(), "docs/a.docx", office("docx", {f"word/x.{part}": b"x"})).endswith(expect)
    assert refused(acl, Recorder(), "docs/a.epub", epub({f"OEBPS/x.{part}": b"x"})).endswith(expect)


@pytest.mark.parametrize("name", ["word/a:b.xml", "word/a.xml:evil.exe", "c:word/x.xml", "word/x:.xml"])
def test_colon_in_part_name_refused(acl, name):
    msg = refused(acl, Recorder(), "docs/a.docx", office("docx", {name: b"x"}))
    assert msg.endswith("it contains a part with an unsafe name (for example '..' or an absolute path).")


@pytest.mark.parametrize("name", ["a.PNG ", "a.png.", "a.png . ", "a.Png  "])
def test_trailing_space_or_dot_gets_a_clear_message(name):
    with pytest.raises(uc.ContentRejected) as caught:
        uc.extension_of("dir/" + name)
    assert str(caught.value) == "The file name ends with a space or a dot. Remove it and try again."


def test_error_text_shows_the_cleaned_extension():
    with pytest.raises(uc.ContentRejected) as caught:
        uc.extension_of("x.EXE ")
    assert str(caught.value) == f"File type .exe is not allowed. Allowed types: {ALLOWED}."
