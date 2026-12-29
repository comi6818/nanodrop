"""Exercise the BLE protocol at the same per-connection FD boundary BlueZ uses."""
import os
from pathlib import Path
import queue
import select
import struct
import sys
import tempfile
import time
import unittest

import bluetooth
import glider
import service
from worker import Engine


@unittest.skipUnless(sys.platform.startswith('linux'), 'BlueZ peripheral')
class Bluetooth(unittest.TestCase):
    device = '/org/bluez/hci0/dev_11_22_33_44_55_66'

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / '夏.txt'
        self.source.write_bytes(bytes(range(256)) * 5)
        self.engine = Engine(loopback=True)
        self.addCleanup(self.engine.server.server_close)
        self.engine.directory = self.root / 'inbox'
        self.events = queue.Queue()
        self.engine.publish = self.events.put
        self.engine.visible = True

    def connect(self, mtu=185, allow=True, receive_only=False):
        selected = glider.selection([] if receive_only else [self.source])
        self.session = self.engine.bluetooth = bluetooth.Session(self.engine, selected)
        self.session.ready()
        self.phone = self.session.subscribe(self.device, mtu)
        self.phone.settimeout(3)
        self.addCleanup(self.close)
        if allow:
            self.session.allowed.set()

    def close(self):
        self.session.stop()
        self.session.worker.join(3)
        self.phone.close()
        self.session.notify.close()
        self.assertFalse(self.session.worker.is_alive())

    def send(self, data):
        for pos in range(0, len(data), 11):
            self.session.write(self.device, data[pos:pos + 11])

    def read(self, size):
        data = bytearray()
        while len(data) < size:
            part = self.phone.recv(512)
            self.assertTrue(part)
            data.extend(part)
        self.assertEqual(len(data), size)
        return data

    def job(self, phase):
        while True:
            job = self.events.get(timeout=3)['job']
            if job and job['phase'] == phase:
                return job

    def offer(self, name, size):
        name = name.encode()
        self.send(struct.pack('<BxHIQI', 0x20, len(name), 0, 123, size) + name)

    def decide(self, action):
        request = self.job('ask')
        self.assertEqual(request['address'], 'Bluetooth')
        self.engine.command(dict(action=action, token=request['token']))

    def test_encrypted_channel_only_authorized_device_sees_selection(self):
        self.connect(allow=False)
        other = self.device + 'AA'
        with self.assertRaises(ValueError):
            self.session.subscribe(other, 185)
        with self.assertRaises(ValueError):
            self.session.write(other, b'\x50\0\1\0/')
        with self.assertRaises(ValueError):
            service.freeze(self.engine)
        self.send(b'\x50\0\1\0/')
        self.engine.loopback = False
        self.engine.command(dict(action='bluetooth_allow', token='old'))
        self.assertFalse(self.session.allowed.is_set())
        self.assertFalse(select.select([self.phone], [], [], 0)[0])
        self.engine.command(dict(action='bluetooth_allow', token=self.session.token))
        name = self.source.name.encode()
        entry = self.read(28 + len(name))
        self.assertEqual(struct.unpack_from('<BBHIII', entry), (0x51, 1, len(name), 0, 1, 0))
        self.assertEqual(entry[28:], name)
        self.assertEqual(struct.unpack_from('<III', self.read(28), 4), (1, 1, 0))
        self.engine.pause()
        self.assertTrue(self.session.stopping.is_set())

    def test_empty_download(self):
        self.source.write_bytes(b'')
        self.connect()
        name = self.source.name.encode()
        self.send(struct.pack('<BxHII', 0x10, len(name), 0, 128) + name)
        self.assertEqual(self.read(16), b'\x11\x01' + bytes(14))
        self.assertEqual(self.job('sent')['done'], 0)

    def test_download_fragmented_at_minimum_mtu(self):
        self.connect(23)
        name = ('/' + self.source.name).encode()
        self.send(struct.pack('<BxHII', 0x10, len(name), 0, 512) + name)
        received = bytearray()
        while True:
            packet = self.phone.recv(512)
            cmd, status, offset, size, count = struct.unpack_from('<BBxxIII', packet)
            self.assertEqual((cmd, status, offset, count), (0x11, 1, len(received), len(packet) - 16))
            self.assertLessEqual(len(packet), 20)
            received.extend(packet[16:])
            if len(received) == size:
                break
            self.send(struct.pack('<BBxxII', 0x12, 1, len(received), 512))
        self.assertEqual(received, self.source.read_bytes())
        self.assertEqual(self.job('sent')['done'], len(received))

    def test_incoming_consent_pacing_and_exclusive_publication(self):
        self.connect(receive_only=True)
        self.send(b'\x50\0\1\0/')
        self.assertEqual(self.read(28), b'\x51\x01' + bytes(26))
        self.offer('/test.dat', 8)
        self.decide('decline')
        self.assertEqual(self.read(20)[1], 2)
        refused = self.job('declined')
        self.assertFalse(self.engine.directory.exists())
        self.offer('/test.dat', 0)
        self.decide('accept')
        self.assertEqual(self.read(20)[1], 1)
        received = self.job('received')
        self.assertNotEqual(received['token'], refused['token'])
        self.assertEqual(received['detail'], 'test.dat')
        data = self.source.read_bytes()
        self.offer('/test.dat', len(data))
        self.decide('accept')
        offset = 0
        while True:
            cmd, status, current, stamp, space = struct.unpack('<BBxxIQI', self.read(20))
            self.assertEqual((cmd, status, current, stamp), (0x21, 1, offset, 123))
            if not space:
                break
            self.assertLessEqual(space, 170)
            self.assertLessEqual(offset + space, len(data))
            self.send(struct.pack('<BBxxII', 0x22, 1, offset, space) + data[offset:offset + space])
            offset += space
        self.assertEqual(self.job('received')['detail'], 'test (1).dat')
        self.assertEqual((self.engine.directory / 'test.dat').read_bytes(), b'')
        self.assertEqual((self.engine.directory / 'test (1).dat').read_bytes(), data)

    def test_no_local_read_overwrite_or_traversal(self):
        self.connect()
        for name in (b'/../other', b'/a/b', b'/missing', b'//absolute'):
            self.send(struct.pack('<BxHII', 0x10, len(name), 0, 12) + name)
            self.assertEqual(self.read(16)[1], 3)
        self.offer('/../other', 1)
        self.assertEqual(self.read(20)[1], 2)
        path = self.source.name.encode()
        self.send(struct.pack('<BxH', 0x30, len(path)) + path)
        self.assertEqual(self.read(2), b'\x31\x02')
        self.assertTrue(self.source.exists())
        replacement = self.root / 'other'
        replacement.write_bytes(b'secret')
        os.replace(replacement, self.source)
        self.send(struct.pack('<BxHII', 0x10, len(path), 0, 128) + path)
        self.assertIn('changed', self.job('error')['detail'])
        self.assertFalse(select.select([self.phone], [], [], 0)[0])

    def test_invalid_offset_drops_partial_upload(self):
        self.connect()
        self.offer('/x', 100)
        self.decide('accept')
        self.read(20)
        self.send(struct.pack('<BBxxII', 0x22, 1, 1, 2) + b'xx')
        self.assertIn('offset', self.job('error')['detail'])
        self.assertEqual(list(self.engine.directory.iterdir()), [])

    def test_cancel_stalled_upload_and_disconnect(self):
        self.connect()
        self.offer('/x', 100)
        self.decide('accept')
        self.read(20)
        self.engine.command(dict(action='cancel', token=self.job('receiving')['token']))
        self.job('cancelled')
        self.assertEqual(list(self.engine.directory.iterdir()), [])

    def test_connection_expiry_and_snapshot_isolation(self):
        self.engine.command(dict(action='bluetooth_start', paths=[]))
        self.assertIsNone(self.engine.bluetooth)
        self.engine.loopback = False
        self.engine.restricted = True
        self.engine.command(dict(action='bluetooth_start', paths=[]))
        self.assertIsNone(self.engine.bluetooth)
        self.engine.restricted = False
        self.connect(allow=False)
        self.session.deadline = time.monotonic() - 1
        self.assertFalse(self.session.tick())
        self.assertTrue(self.session.stopping.is_set())

    def test_disconnected_phone_releases_pending_consent(self):
        self.connect()
        self.offer('/x', 100)
        self.job('ask')
        self.phone.close()
        self.assertFalse(self.session.tick())
        self.session.worker.join(2)
        self.assertIsNone(self.engine.job)
        self.assertFalse(self.engine.directory.exists())
