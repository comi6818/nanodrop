"""AirDrop's portable CPIO writer and streaming DVZip/gzip reader."""

import os
import re
import shutil
import stat
import tempfile
import time
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import nullcontext
from pathlib import Path

_BLOCK = 128 * 1024
_STORED = 1 << 31
_MAX_BLOCK = 1024 * 1024
_MAX_FILE = (1 << 33) - 1  # Eleven octal digits in a portable CPIO header.
_MAX_TOTAL = 16 << 30
_MAX_FILES = 256
_MAX_METADATA = 16 << 20
_TRAILER = "TRAILER!!!"
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
_UNSAFE = re.compile(r'[\x00-\x1f\x7f-\x9f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]')
_NON_FILES = {"public.folder", "public.directory", "public.symlink", "public.symbolic-link",
              "public.volume", "com.apple.alias-file", "com.apple.package", "com.apple.bundle"}
_Entries = list[tuple[str, int]]
_Progress = Callable[[int], None]


def _nfc(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def _check_entries(entries: _Entries) -> None:
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_FILES:
        raise ValueError("Choose between 1 and 256 files")
    seen = set()
    total = 0
    for entry in entries:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise ValueError("Invalid file information")
        name, size = entry
        if (not isinstance(name, str) or not name or len(name) > 255 or len(name.encode()) > 255
                or name.endswith((".", " ")) or name.startswith("._") or name == _TRAILER
                or _UNSAFE.search(name) or _RESERVED.fullmatch(name.partition(".")[0].rstrip())):
            raise ValueError("Invalid or unsafe file name")
        key = _nfc(name).casefold()
        if key in seen:
            raise ValueError("Choose files with distinct names")
        seen.add(key)
        if type(size) is not int or not -1 <= size <= _MAX_FILE:
            raise ValueError("Choose files smaller than 8 GiB each")
        total += max(size, 0)
        if total > _MAX_TOTAL:
            raise ValueError("Choose up to 16 GiB per transfer")


def validate(files: list[dict]) -> _Entries:
    """Validate an Ask plist's Files array. A missing size remains unknown until Upload."""
    if not isinstance(files, list) or not 1 <= len(files) <= _MAX_FILES:
        raise ValueError("Choose between 1 and 256 files")
    entries = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("FileName"), str):
            raise ValueError("Invalid file information")
        name = item["FileName"]
        kind = item.get("FileType", "")
        if (not isinstance(kind, str) or kind.casefold() in _NON_FILES
                or any(item.get(key, False) is not False for key in
                       ("FileIsDirectory", "FileIsSymlink", "FileIsSymbolicLink", "FileIsLink",
                        "FileIsAlias", "FileIsPackage"))):
            raise ValueError("Choose regular files only")
        bom = item.get("FileBomPath", name)
        if not isinstance(bom, str) or _nfc(bom.removeprefix("./")) != _nfc(name):
            raise ValueError("File path does not match the file name")
        size = item.get("FileSize", -1)
        if "FileSize" in item and (type(size) is not int or size < 0):
            raise ValueError("Invalid file size")
        entries.append((name, size))
    _check_entries(entries)
    return entries


def _header(name: str, inode: int, mode: int, size: int, mtime: int) -> bytes:
    path = name.encode() + b"\0"
    return (f"070707000000{inode:06o}{mode:06o}000000000000000001000000"
            f"{mtime & _MAX_FILE:011o}{len(path):06o}{size:011o}").encode() + path


def open_source(path: str, flags: int) -> int:
    # Keep a concurrent replacement by a symlink or FIFO from redirecting or blocking the read.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _cpio(paths: list[Path], entries: _Entries, progress: _Progress) -> Iterator[bytes]:
    root = _header(".", 1, 0o040755, 0, int(time.time()))
    yield root
    headers = len(root)
    done = 0
    for inode, (path, (name, expected)) in enumerate(zip(paths, entries), 2):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Choose regular files only")
        with open(path, "rb", opener=open_source) as source:
            opened = os.fstat(source.fileno())
            if not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
                raise ValueError("Source file replaced")
            size = opened.st_size
            if expected not in (-1, size) or size > _MAX_FILE or done + size > _MAX_TOTAL:
                raise ValueError("Source file size changed or exceeds the limit")
            header = _header("./" + name, inode, 0o100644, size, int(opened.st_mtime))
            headers += len(header)
            yield header
            left = size
            while left:
                data = source.read(min(_BLOCK, left))
                if not data:
                    raise ValueError("Source file truncated")
                left -= len(data)
                done += len(data)
                progress(done)
                yield data
            if source.read(1):
                raise ValueError("Source file size changed")
            if not size:
                progress(done)
    trailer = _header(_TRAILER, 0, 0, 0, 0)
    yield trailer + bytes(-(headers + done + len(trailer)) % 512)


def _blocks(parts: Iterable[bytes]) -> Iterator[bytearray]:
    block = bytearray()
    for part in parts:
        view = memoryview(part)
        while view:
            take = min(len(view), _BLOCK - len(block))
            block.extend(view[:take])
            view = view[take:]
            if len(block) == _BLOCK:
                yield block
                block.clear()
    if block:
        yield block


def pack(paths: list[Path], entries: _Entries, progress: _Progress) -> Iterator[bytes]:
    """Yield complete DVZip blocks, with independent zlib streams or stored data."""
    _check_entries(entries)
    if len(paths) != len(entries):
        raise ValueError("File count changed")
    skip = 0
    for block in _blocks(_cpio(paths, entries, progress)):
        # Avoid compressing every block of already compressed photos and videos.
        if not skip:
            compressed = zlib.compress(block, 1)
            if len(compressed) < len(block):
                yield len(compressed).to_bytes(4, "big") + compressed
                continue
            skip = 8
        else:
            skip -= 1
        yield (_STORED | len(block)).to_bytes(4, "big") + block


class _Reader:
    """Read fixed fields and bounded payload slices across arbitrary chunk boundaries."""

    def __init__(self, chunks: Iterable[bytes | memoryview]):
        self.chunks = iter(chunks)
        self.pending = memoryview(b"")

    def more(self) -> bool:
        while not self.pending:
            try:
                chunk = next(self.chunks)
            except StopIteration:
                return False
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise ValueError("Invalid transfer")
            self.pending = memoryview(chunk)
        return True

    def take(self, size: int) -> memoryview:
        if not self.more():
            raise ValueError("Incomplete transfer")
        data = self.pending[:size]
        self.pending = self.pending[size:]
        return data

    def read(self, size: int) -> bytes:
        data = self.take(size)
        if len(data) == size:
            return bytes(data)
        joined = bytearray(data)
        while len(joined) < size:
            joined.extend(self.take(size - len(joined)))
        return bytes(joined)


def _decode(chunks: Iterable[bytes], wire_limit: int) -> Iterator[bytes | memoryview]:
    stream = _Reader(chunks)
    first = stream.read(2)
    try:
        if first == b"\x1f\x8b":
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decoder.decompress(first)
            while stream.more():
                piece = stream.take(_BLOCK)
                wire_limit -= len(piece)
                if wire_limit < 0 or decoder.eof:
                    raise ValueError("Oversized gzip stream")
                while piece:
                    plain = decoder.decompress(piece, _BLOCK)
                    if decoder.unused_data:
                        raise ValueError("Unexpected trailing gzip data")
                    yield plain
                    piece = decoder.unconsumed_tail
            if not decoder.eof:
                raise ValueError("Incomplete gzip stream")
            return

        word = int.from_bytes(first + stream.read(2), "big")
        while True:
            length = word & ~_STORED
            wire_limit -= 4 + length
            if wire_limit < 0 or length > _MAX_BLOCK + 4096:
                raise ValueError("Oversized DVZip stream")
            if not length:
                if stream.more():
                    raise ValueError("Unexpected trailing DVZip data")
                return
            if word & _STORED:
                while length:
                    data = stream.take(min(_BLOCK, length))
                    length -= len(data)
                    yield data
            else:
                decoder = zlib.decompressobj()
                data = decoder.decompress(stream.read(length), _MAX_BLOCK + 1)
                if len(data) > _MAX_BLOCK or not decoder.eof or decoder.unused_data:
                    raise ValueError("Invalid DVZip block")
                yield data
            if not stream.more():
                return
            word = int.from_bytes(stream.read(4), "big")
    except zlib.error as exc:
        raise ValueError("Damaged compressed data") from exc


def _member(stream: _Reader) -> tuple[str, int, int, int, int | None]:
    magic = stream.read(6)
    checksum = None
    if magic == b"070707":
        fields = stream.read(70)
        if not re.fullmatch(b"[0-7]+", fields):
            raise ValueError("Invalid octal CPIO field")
        mode = int(fields[12:18], 8)
        links = int(fields[30:36], 8)
        length = int(fields[53:59], 8)
        size = int(fields[59:70], 8)
        head_pad = data_pad = 0
    elif magic in (b"070701", b"070702"):
        fields = stream.read(104)
        if not re.fullmatch(b"[a-fA-F0-9]+", fields):
            raise ValueError("Invalid hexadecimal CPIO field")
        mode = int(fields[8:16], 16)
        links = int(fields[32:40], 16)
        size = int(fields[48:56], 16)
        length = int(fields[88:96], 16)
        if magic == b"070702":
            checksum = int(fields[96:104], 16)
        head_pad = -(110 + length) % 4
        data_pad = -size % 4
    else:
        raise ValueError("Unsupported CPIO format")
    if not 2 <= length <= 4096:
        raise ValueError("Invalid CPIO name length")
    raw = stream.read(length)
    if raw[-1] or b"\0" in raw[:-1] or (head_pad and any(stream.read(head_pad))):
        raise ValueError("Invalid CPIO name or padding")
    if stat.S_ISREG(mode) and links > 1:
        raise ValueError("Hard links are not supported")
    return _nfc(raw[:-1].decode()), mode, size, data_pad, checksum


def _extract(stream: _Reader, entries: _Entries, stage: Path, progress: _Progress) -> list[Path]:
    pending = {_nfc(name): (name, size) for name, size in entries}
    files = []
    metadata = set()
    done = discarded = 0
    while True:
        path, mode, size, pad, checksum = _member(stream)
        if path == _TRAILER:
            if size or checksum or pending:
                raise ValueError("Incomplete CPIO file list")
            break
        name = path.removeprefix("./")
        if stat.S_ISDIR(mode) and path in (".", "./", "__MACOSX", "./__MACOSX"):
            if size or checksum or path in metadata:
                raise ValueError("Invalid CPIO directory")
            metadata.add(path)
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("Choose regular files only")
        leaf = name.removeprefix("__MACOSX/")
        sidecar = leaf.startswith("._")
        if sidecar:
            discarded += size
            if ("/" in leaf or "\\" in leaf or name in metadata
                    or discarded > _MAX_METADATA or len(metadata) >= len(entries) + 5):
                raise ValueError("Invalid or oversized AppleDouble metadata")
            metadata.add(name)
            destination = nullcontext()
        else:
            if name not in pending:
                raise ValueError("Duplicate or unexpected file")
            original, expected = pending.pop(name)
            if expected not in (-1, size) or size > _MAX_FILE or done + size > _MAX_TOTAL:
                raise ValueError("Unexpected or oversized file")
            if size > shutil.disk_usage(stage).free:
                raise OSError("Insufficient disk space")
            target = stage / original
            files.append(target)
            destination = target.open("xb")
        actual = 0
        left = size
        with destination as out:
            while left:
                data = stream.take(min(left, _BLOCK))
                left -= len(data)
                if checksum is not None:
                    actual += sum(data)
                if out is not None:
                    out.write(data)
                    done += len(data)
                    progress(done)
            if out is not None and not size:
                progress(done)
        if checksum is not None and actual & 0xFFFFFFFF != checksum:
            raise ValueError("CPIO checksum failed")
        if pad and any(stream.read(pad)):
            raise ValueError("Invalid CPIO padding")
    padding = 0
    while stream.more():
        tail = stream.take(_BLOCK)
        padding += len(tail)
        if padding > _BLOCK or any(tail):
            raise ValueError("Unexpected trailing CPIO data")
    return files


def publish(files: list[Path], directory: Path) -> list[Path]:
    published = []
    try:
        for source in files:
            target = directory / source.name
            for index in range(_MAX_FILES + 1):
                try:
                    # An exclusive link publishes a complete file without following a
                    # pre-existing symlink or racing an existence check and rename.
                    os.link(source, target)
                    published.append(target)
                    break
                except FileExistsError:
                    target = directory / f"{source.stem} ({index + 1}){source.suffix}"
            else:
                raise FileExistsError("Too many files with this name")
        return published
    except BaseException:
        for source, target in zip(files, published):
            try:
                if os.path.samestat(source.stat(), target.lstat()):
                    target.unlink()
            except FileNotFoundError:
                pass
        raise


def unpack(chunks: Iterable[bytes], entries: _Entries, directory: Path, progress: _Progress) -> list[Path]:
    """Validate the whole Upload in private staging before publishing any files."""
    _check_entries(entries)
    payload = _MAX_TOTAL if any(size < 0 for _, size in entries) else sum(size for _, size in entries)
    wire_limit = payload + payload // 4 + _MAX_METADATA + len(entries) * 8192 + _MAX_BLOCK
    stream = _Reader(_decode(chunks, wire_limit))
    with tempfile.TemporaryDirectory(prefix=".nanodrop-", dir=directory) as tmp:
        files = _extract(stream, entries, Path(tmp), progress)
        return publish(files, directory)
