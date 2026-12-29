import gzip
import os
import random
import tempfile
import unittest
import zlib
from pathlib import Path

import archive


def portable(name, data=b"", mode=0o100644, links=1, size=None):
    raw = name.encode() + b"\0"
    fields = (0, 42, mode, 501, 20, links, 0)
    head = b"070707" + b"".join(b"%06o" % value for value in fields)
    return head + b"%011o%06o%011o" % (1, len(raw), len(data) if size is None else size) + raw + data


def newc(name, data=b"", checksum=None):
    raw = name.encode() + b"\0"
    magic = b"070701" if checksum is None else b"070702"
    fields = (7, 0o100644, 501, 20, 1, 1, len(data), 0, 0, 0, 0, len(raw), checksum or 0)
    head = magic + b"".join(b"%08X" % value for value in fields) + raw
    return head + bytes(-len(head) % 4) + data + bytes(-len(data) % 4)


def dvzip(data, stored=False):
    block = data if stored else zlib.compress(data)
    word = len(block) | (0x80000000 if stored else 0)
    return word.to_bytes(4, "big") + block


def split(data, step):
    for start in range(0, len(data), step):
        yield data[start:start + step]


TRAILER = portable("TRAILER!!!", mode=0)


class OfferTests(unittest.TestCase):
    def test_unknown_size_is_distinct_from_empty_file(self):
        self.assertEqual(archive.validate([
            {"FileName": "旅行.jpg", "FileType": "public.jpeg", "FileBomPath": "./旅行.jpg",
             "FileIsDirectory": False},
            {"FileName": "empty", "FileSize": 0},
        ]), [("旅行.jpg", -1), ("empty", 0)])

    def test_bad_offers(self):
        for files in [None, {}, [], [None], [{}], [{"FileName": 3}],
                      [{"FileName": "Foo"}, {"FileName": "foo"}],
                      [{"FileName": "é"}, {"FileName": "e\u0301"}],
                      [{"FileName": str(i), "FileSize": 1 << 32} for i in range(5)]]:
            with self.subTest(files=files), self.assertRaises(ValueError):
                archive.validate(files)
        for fields in [{"FileSize": size} for size in [True, None, 1.5, "1", -1, 1 << 33]] + [
            {"FileIsDirectory": True}, {"FileIsSymbolicLink": True}, {"FileType": "public.folder"},
            {"FileType": "public.symlink"}, {"FileBomPath": "../a"}, {"FileBomPath": "./b"},
        ]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                archive.validate([{"FileName": "a", **fields}])

    def test_unportable_names(self):
        for name in ("", ".", "..", "/x", "./x", "x/y", "../x", "..\\x", "x\0.jpg", "\n", "a\u202eb",
                     "CON.txt", "nul", "COM1", "Lpt².doc", "D:test", "x.", "x ", "._x", "TRAILER!!!",
                     "文" * 86):
            with self.subTest(name=name), self.assertRaises(ValueError):
                archive.validate([{"FileName": name}])


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "received"
        self.dest.mkdir()
        self.received = []

    def receive(self, chunks, entries=None):
        if entries is None:
            entries = [("a", 3)]
        return archive.unpack(chunks, entries, self.dest, self.received.append)

    def test_multiblock_roundtrip(self):
        payloads = {"空文件": b"", "notes": b"x" * 270_000,
                    "随机.bin": random.Random(42).randbytes(420_000)}
        paths = []
        entries = []
        for name, data in payloads.items():
            path = self.root / name
            path.write_bytes(data)
            paths.append(path)
            entries.append((name, len(data)))
        sent = []
        blocks = list(archive.pack(paths, entries, sent.append))
        wire = b"".join(blocks)
        self.assertTrue(any(block[0] & 128 for block in blocks))
        self.assertTrue(any(not block[0] & 128 for block in blocks))
        files = self.receive(split(wire, 503), entries)
        self.assertEqual({p.name: p.read_bytes() for p in files}, payloads)
        for progress in (sent, self.received):
            self.assertEqual(progress, sorted(progress))
            self.assertEqual(progress[-1], 690_000)

    def test_portable_wire_format(self):
        path = self.root / "照片"
        path.write_bytes(b"abc")
        wire = b"".join(archive.pack([path], [(path.name, 3)], self.received.append))
        self.assertEqual(int.from_bytes(wire[:4], "big"), len(wire) - 4)
        cpio = zlib.decompress(wire[4:])
        self.assertEqual(len(cpio), 512)
        for name, mode, blob in [(b".", 0o040755, b""), ("./照片".encode(), 0o100644, b"abc"),
                                 (b"TRAILER!!!", 0, b"")]:
            self.assertEqual(cpio[:6], b"070707")
            self.assertEqual(int(cpio[18:24], 8), mode)
            self.assertEqual(int(cpio[59:65], 8), len(name) + 1)
            self.assertEqual(int(cpio[65:76], 8), len(blob))
            member = name + b"\0" + blob
            self.assertEqual(cpio[76:76 + len(member)], member)
            cpio = cpio[76 + len(member):]
        self.assertFalse(any(cpio))

    def test_apple_metadata_and_normalization(self):
        cpio = (portable(".", mode=0o040755) + portable("./._a", b"\0metadata")
                + portable("./a", b"abc") + portable("__MACOSX/._é", b"more")
                + portable("./e\u0301", b"ok") + TRAILER + bytes(37))
        wire = dvzip(cpio[:37]) + dvzip(cpio[37:250], stored=True) + dvzip(cpio[250:])
        files = self.receive(split(wire, 1), [("a", -1), ("é", 2)])
        self.assertEqual([path.read_bytes() for path in files], [b"abc", b"ok"])
        self.assertEqual(self.received[-1], 5)
        self.assertEqual(len(list(self.dest.iterdir())), 2)

    def test_gzip_newc_and_crc(self):
        blob = b"abc" * 100_000
        cpio = newc("./a", blob, sum(blob)) + newc("b", b"one") + newc("TRAILER!!!")
        files = self.receive([gzip.compress(cpio)], [("a", len(blob)), ("b", 3)])
        self.assertEqual([path.read_bytes() for path in files], [blob, b"one"])
        self.assertEqual(self.received[-1], len(blob) + 3)

    def test_collision_preserves_existing_file_and_symlink(self):
        occupied = self.dest / "a"
        occupied.write_bytes(b"old")
        if os.name != "nt":
            (self.dest / "a (1)").symlink_to(occupied)
        files = self.receive(split(gzip.compress(portable("a", b"abc") + TRAILER), 1))
        self.assertEqual(files[0].read_bytes(), b"abc")
        self.assertEqual(occupied.read_bytes(), b"old")
        if os.name != "nt":
            self.assertTrue((self.dest / "a (1)").is_symlink())

    def test_invalid_members_leave_no_files(self):
        first = portable("a", b"abc")
        for bad in [portable("../b"), portable("./../b"), portable("/b"), portable(".\\b"),
                    portable("unannounced"), portable("b\0x"), portable("b", mode=0o120777),
                    portable("b", mode=0o040755), portable("b", links=2), portable("b", mode=0o010600),
                    newc("b", b"x", checksum=3)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.receive([dvzip(first + bad + TRAILER)], [("a", 3), ("b", -1)])
            self.assertEqual(list(self.dest.iterdir()), [])
        self.assertFalse((self.root / "b").exists())

    def test_reject_missing_unmatched_or_extra_data(self):
        first = portable("a", b"abc")
        for raw in [first, TRAILER, first + first + TRAILER, first + portable("other") + TRAILER,
                    first + TRAILER + b"bad", first + TRAILER + bytes(150_000),
                    portable("a", b"ab") + TRAILER, portable("a", size=1 << 32),
                    first + portable("TRAILER!!!", b"x"), b"070707" + b"X" * 70]:
            with self.subTest(prefix=raw[:32]), self.assertRaises(ValueError):
                self.receive([gzip.compress(raw)])
            self.assertEqual(list(self.dest.iterdir()), [])

    def test_metadata_limit_rejects_before_reading_the_payload(self):
        def oversized_sidecar():
            yield dvzip(portable("._a", size=20 << 20))
            self.fail("Read past an excessive metadata declaration")

        with self.assertRaises(ValueError):
            self.receive(oversized_sidecar())
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_malformed_or_truncated_compression(self):
        raw = portable("a", b"abc") + TRAILER
        gzip_wire = gzip.compress(raw)
        compressed = dvzip(raw)
        damaged = compressed[:-1] + bytes([compressed[-1] ^ 0xff])
        for wire in [b"", b"\0", compressed[:-1], damaged, compressed + b"x", compressed + b"\xff" * 4,
                     dvzip(raw, stored=True)[:-1], gzip_wire[:-1], gzip_wire + b"x", gzip_wire * 2,
                     dvzip(raw + bytes(2 << 20)), b"\x7f\xff\xff\xff"]:
            with self.subTest(wire=wire[:16]), self.assertRaises(ValueError):
                self.receive([wire])
            self.assertEqual(list(self.dest.iterdir()), [])

    def test_cancel_or_io_error_removes_staged_files(self):
        def cancel(done):
            if done > 3:
                raise InterruptedError

        first = portable("a", b"abc")
        second = portable("b", b"more")
        entries = [("a", 3), ("b", 4)]
        with self.assertRaises(InterruptedError):
            archive.unpack([dvzip(first + second + TRAILER)], entries, self.dest, cancel)
        self.assertEqual(list(self.dest.iterdir()), [])

        def broken_source():
            yield dvzip(first)
            raise ConnectionResetError

        with self.assertRaises(ConnectionResetError):
            self.receive(broken_source(), entries)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_cancel_send_stops_before_reading_another_block(self):
        path = self.root / "a"
        path.write_bytes(bytes(400_000))

        def cancel(done):
            self.received.append(done)
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            list(archive.pack([path], [("a", 400_000)], cancel))
        self.assertTrue(0 < self.received[0] < 400_000)

    def test_pack_validates_source_type_and_size(self):
        path = self.root / "a"
        path.write_bytes(b"abc")
        for source, size in [(self.dest, -1), (path, 4), (path, 2)]:
            with self.assertRaises(ValueError):
                list(archive.pack([source], [("a", size)], self.received.append))
        if os.name != "nt":
            link = self.root / "link"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                list(archive.pack([link], [("a", 3)], self.received.append))
