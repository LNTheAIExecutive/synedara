"""multipart/form-data uploads for the Console (guide Phase 7.6), read as a stream: each file part goes to its
own 0600 file in a folder the caller made, never whole into memory, with limits on every part. A refused
upload leaves no file behind. File names are kept for display only (no path part), never used as paths.
"""
import email.message
import email.parser
import os
from pathlib import Path

CHUNK = 64 * 1024
MAX_PARTS = 200
MAX_HEADER_BYTES = 16 * 1024
DEFAULT_FIELD_BYTES = 1024 * 1024


class UploadError(ValueError):
    pass


class Upload:
    def __init__(self, name, filename, path, size):
        self.name, self.filename, self.path, self.size = name, filename, path, size


class _Reader:
    def __init__(self, rfile, length):
        self.rfile, self.left, self.buf = rfile, length, b""

    def fill(self):
        if self.left <= 0:
            raise UploadError("the upload ended early")
        data = self.rfile.read(min(CHUNK, self.left))
        if not data:
            raise UploadError("the upload ended early")
        self.left -= len(data)
        self.buf += data

    def exact(self, count):
        while len(self.buf) < count:
            self.fill()
        data, self.buf = self.buf[:count], self.buf[count:]
        return data

    def until(self, marker, limit, emit, what):
        """Everything before `marker` (consumed) is passed to `emit`; more than `limit` bytes is refused."""
        total = 0
        while True:
            found = self.buf.find(marker)
            if found >= 0:
                piece, self.buf = self.buf[:found], self.buf[found + len(marker):]
            else:
                cut = max(0, len(self.buf) - len(marker) + 1)  # a marker may straddle the next read
                piece, self.buf = self.buf[:cut], self.buf[cut:]
            total += len(piece)
            if total > limit:
                raise UploadError(f"{what} is larger than {limit} bytes")
            if piece:
                emit(piece)
            if found >= 0:
                return total
            self.fill()

    def drain(self):
        while self.left > 0:
            data = self.rfile.read(min(CHUNK, self.left))
            if not data:
                return
            self.left -= len(data)


def boundary_of(content_type):
    message = email.message.Message()
    message["Content-Type"] = content_type or ""
    boundary = message.get_param("boundary")
    if message.get_content_type() != "multipart/form-data" or not isinstance(boundary, str) or not boundary \
            or len(boundary) > 200:
        raise UploadError("not a multipart/form-data upload with a boundary")
    return boundary.encode("ascii", errors="strict")


def read(rfile, length, content_type, folder, *, max_file_bytes, max_field_bytes=DEFAULT_FIELD_BYTES):
    """(fields {name: text}, files {name: [Upload]}). Raises UploadError; then no file is left in `folder`."""
    written = []
    try:
        return _read(rfile, length, boundary_of(content_type), Path(folder), max_file_bytes, max_field_bytes, written)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise


def _read(rfile, length, boundary, folder, max_file_bytes, max_field_bytes, written):
    reader = _Reader(rfile, length)
    fields, files, field_bytes = {}, {}, 0
    reader.until(b"--" + boundary, 1024, lambda piece: None, "the preamble")
    for _ in range(MAX_PARTS + 1):
        tail = reader.exact(2)
        if tail == b"--":
            reader.drain()
            return fields, files
        if tail != b"\r\n":
            raise UploadError("a malformed upload (after a boundary)")
        if len(fields) + sum(map(len, files.values())) >= MAX_PARTS:
            break
        head = bytearray()
        reader.until(b"\r\n\r\n", MAX_HEADER_BYTES, head.extend, "a part's header")
        headers = email.parser.HeaderParser().parsestr(head.decode("utf-8", errors="replace") + "\r\n\r\n")
        name = headers.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            raise UploadError("a part without a name")
        filename = headers.get_filename()
        delimiter = b"\r\n--" + boundary
        if filename is None:
            value = bytearray()
            field_bytes += reader.until(delimiter, max_field_bytes - field_bytes, value.extend, "the form's fields")
            try:
                fields[name] = value.decode("utf-8").replace("\r\n", "\n")
            except UnicodeDecodeError:
                raise UploadError(f"field {name}: not UTF-8 text")
            continue
        shown = filename.replace("\\", "/").rsplit("/", 1)[-1]
        path = folder / f"upload-{len(written):03d}"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        written.append(path)
        with os.fdopen(fd, "wb") as sink:
            size = reader.until(delimiter, max_file_bytes, sink.write, f"file {shown or name}")
        if not shown and size == 0:  # a file input left empty
            path.unlink()
            written.remove(path)
            continue
        files.setdefault(name, []).append(Upload(name, shown, path, size))
    raise UploadError(f"more than {MAX_PARTS} parts")
