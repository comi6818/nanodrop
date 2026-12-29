"""Adafruit BLE File Transfer v4. One virtual directory per approved phone."""
from contextlib import contextmanager
import os
from pathlib import Path
import select
import stat
import struct
import tempfile
import unicodedata

import archive
from jobs import Job


class ProtocolError(ValueError):
    pass


def selection(paths):
    files, entries = {}, []
    for path in map(Path, paths):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size >= 1 << 32:
            raise ValueError('Bluetooth requires regular files smaller than 4 GiB each.')
        files[path.name] = path, info
        entries.append(dict(FileName=path.name, FileSize=info.st_size))
    if entries:
        archive.validate(entries)
    return files


class Transfer:
    def __init__(self, engine, files, peer, reader, notify, mtu):
        self.engine, self.files, self.peer = engine, files, peer
        self.reader, self.notify = reader, notify
        self.payload = min(512, mtu - 3)
        self.job = None

    def take(self, size):
        result = bytearray()
        while len(result) < size:
            readable, _, _ = select.select([self.reader, self.notify], [], [], 60 if self.job else 600)
            if not readable:
                raise TimeoutError('Bluetooth transfer timed out.')
            if self.notify in readable:
                raise ConnectionError('Bluetooth device disconnected.')
            part = self.reader.recv(size - len(result))
            if not part:
                raise ConnectionError('Bluetooth device disconnected.')
            result.extend(part)
        return result

    def send(self, data):
        for index in range(0, len(data), self.payload):
            if self.job and self.job.cancelled.is_set():
                raise InterruptedError('Cancelled')
            self.notify.sendall(data[index:index + self.payload])

    def run(self):
        while True:
            command, _, length = struct.unpack('<BBH', self.take(4))
            if length > 256:
                raise ProtocolError('Bluetooth file name is too long.')
            if command == 0x50:
                self.listing(self.take(length))
            elif command == 0x10:
                self.download(length)
            elif command == 0x20:
                self.upload(length)
            elif command in (0x30, 0x40, 0x60):
                # Reject delete, mkdir and rename without touching the filesystem.
                if command == 0x60:
                    other, = struct.unpack('<H', self.take(2))
                    if other > 256:
                        raise ProtocolError('Invalid Bluetooth path.')
                    length += other + 1
                elif command == 0x40:
                    length += 12
                self.take(length)
                self.send(bytes([command + 1, 2]).ljust(16 if command == 0x40 else 2, b'\0'))
            else:
                raise ProtocolError('Unexpected Bluetooth transfer command.')

    def listing(self, path):
        count = len(self.files)
        if path not in (b'/', b''):
            return self.send(b'\x51\x03' + bytes(26))
        for index, (name, (_, info)) in enumerate(self.files.items()):
            raw = name.encode()
            self.send(struct.pack('<BBHIIIQI', 0x51, 1, len(raw), index, count, 0,
                                  max(0, info.st_mtime_ns), info.st_size) + raw)
        self.send(struct.pack('<BBHIIIQI', 0x51, 1, 0, count, count, 0, 0, 0))

    def filename(self, length):
        value = self.take(length).decode().removeprefix('/')
        return unicodedata.normalize('NFC', value)

    @contextmanager
    def tracking(self, job):
        self.job = job
        try:
            yield
        except (OSError, ValueError) as exc:
            self.engine.finish(job, 'error', str(exc))
            raise
        finally:
            self.job = None

    def download(self, length):
        offset, wanted = struct.unpack('<II', self.take(8))
        name = self.filename(length)
        match = next((entry for key, entry in self.files.items()
                      if unicodedata.normalize('NFC', key) == name), None)
        error = b'\x11\x03' + bytes(14)
        if not match or offset or not wanted:
            return self.send(error)
        path, info = match
        size = info.st_size
        with self.engine.lock:
            if self.engine.job or not self.engine.visible or self.engine.restricted:
                return self.send(error)
            self.engine.job = job = Job(self.engine, self.peer, [(name, size)], False)
            job.state['address'] = 'Bluetooth'
            job.attach(self.reader)
        with self.tracking(job), os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
            current = os.fstat(file.fileno())
            if (not os.path.samestat(info, current) or current.st_size != size
                    or current.st_mtime_ns != info.st_mtime_ns):
                raise ProtocolError('Selected file changed. Start Bluetooth sharing again.')
            while True:
                data = file.read(min(size - offset, wanted, self.payload - 16))
                if not data and offset < size:
                    raise ProtocolError('Selected file changed during transfer.')
                self.send(struct.pack('<BBxxIII', 0x11, 1, offset, size, len(data)) + data)
                offset += len(data)
                job.progress(offset)
                if offset == size:
                    self.engine.finish(job, 'sent', '')
                    return
                command, status, requested, wanted = struct.unpack('<BBxxII', self.take(12))
                if command != 0x12 or status != 1 or requested != offset or not wanted:
                    raise ProtocolError('Invalid Bluetooth read offset.')

    def upload(self, length):
        offset, modified, size = struct.unpack('<IQI', self.take(16))
        error = b'\x21\x02' + bytes(18)
        try:
            name = self.filename(length)
            entries = archive.validate([dict(FileName=name, FileSize=size)])
        except ValueError:
            return self.send(error)
        if offset:
            return self.send(error)
        job = self.engine.ask(self.peer, 'Bluetooth', entries, self.reader)
        if not job:
            return self.send(error)
        folder = self.engine.directory
        with self.tracking(job):
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.nanodrop-', dir=folder) as tmp:
                path = Path(tmp) / name
                with path.open('xb') as file:
                    while offset < size:
                        space = min(self.payload - 12, size - offset)
                        self.send(struct.pack('<BBxxIQI', 0x21, 1, offset, modified, space))
                        cmd, status, start, count = struct.unpack('<BBxxII', self.take(12))
                        if cmd != 0x22 or status != 1 or start != offset or not 0 < count <= space:
                            raise ProtocolError('Invalid Bluetooth write offset or length.')
                        file.write(self.take(count))
                        offset += count
                        job.progress(offset)
                with self.engine.lock:
                    if job.cancelled.is_set():
                        raise InterruptedError('Cancelled')
                    saved, = archive.publish([path], folder)
                    self.engine.finish(job, 'received', saved.name)
            self.send(struct.pack('<BBxxIQI', 0x21, 1, size, modified, 0))
