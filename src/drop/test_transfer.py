"""Exercise two independent workers on loopback, including their real IPC protocol."""
import hashlib
import os
from pathlib import Path
import json
import plistlib
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import transport


class Desktop:
    def __init__(self, name, directory):
        self.directory = directory
        self.process = subprocess.Popen(
            [sys.executable, '-B', '-u', str(Path(__file__).with_name('worker.py')), '--loopback'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf8',
            env=dict(os.environ, NANODROP_NAME=name, NANODROP_DOWNLOADS=str(directory)))
        self.events = queue.Queue()
        self.reader = threading.Thread(target=self.read)
        self.reader.start()
        self.port = self.until(lambda s: s['visible'])['port']

    def read(self):
        for line in self.process.stdout:
            self.events.put(json.loads(line))

    def close(self):
        self.process.stdin.close()
        try:
            status = self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise
        finally:
            self.reader.join()
            self.process.stdout.close()
        if status:
            raise AssertionError(f'worker returned {status}')

    def until(self, predicate):
        end = time.monotonic() + 6
        last = None
        while time.monotonic() < end:
            try:
                last = self.events.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty:
                break
            if predicate(last):
                return last
        raise AssertionError(f'Missing event. Last snapshot: {last}')

    def job(self, phase):
        return self.until(lambda s: s['job'] and s['job']['phase'] == phase)['job']

    def command(self, action, **args):
        self.process.stdin.write(json.dumps(dict(action=action, **args)) + '\n')
        self.process.stdin.flush()

    def connect(self, other):
        self.command('connect', address=f'127.0.0.1:{other.port}')
        return self.until(lambda s: s['peers'])['peers'][0]


class DualStack(unittest.TestCase):
    @unittest.skipUnless(socket.has_dualstack_ipv6(), 'IPv6 dual stack unavailable')
    def test_listener_accepts_both_loopback_families(self):
        from worker import Engine
        with tempfile.TemporaryDirectory() as root, patch('contacts.settings', return_value=Path(root) / 'contacts.json'):
            engine = Engine()
        self.addCleanup(engine.server.server_close)
        engine.visible = True
        listener = threading.Thread(target=engine.server.serve_forever, daemon=True)
        listener.start()
        self.addCleanup(engine.server.shutdown)
        for host in ('::1', '127.0.0.1'):
            self.assertEqual(transport.discover(host, engine.server.server_port),
                             (engine.name, engine.server.fingerprint))


class Exchange(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sender = Desktop('Sender', self.root / 'left')
        self.addCleanup(self.sender.close)
        self.receiver = Desktop('Receiver', self.root / 'right')
        self.addCleanup(self.receiver.close)
        self.peer = self.sender.connect(self.receiver)
        self.source = self.root / '海边.png'
        self.source.write_bytes(hashlib.shake_256(b'nanodrop').digest(524329))

    def offer(self):
        self.sender.command('send', key=self.peer['key'], paths=[str(self.source)])
        return self.receiver.job('ask')['token']

    def test_accept_and_return_multi_file(self):
        token = self.offer()
        self.assertFalse(self.receiver.directory.exists())
        self.receiver.command('accept', token=token)
        self.assertEqual(self.receiver.job('received')['done'], self.source.stat().st_size)
        self.sender.job('sent')
        copy = self.receiver.directory / self.source.name
        self.assertEqual(copy.read_bytes(), self.source.read_bytes())
        empty = self.root / 'empty.txt'
        empty.touch()
        reverse = self.receiver.connect(self.sender)
        self.receiver.command('send', key=reverse['key'], paths=[str(copy), str(empty)])
        ask = self.sender.job('ask')
        self.assertEqual(ask['files'], [self.source.name, empty.name])
        self.sender.command('accept', token=ask['token'])
        self.receiver.job('sent')
        self.sender.job('received')
        self.assertEqual((self.sender.directory / copy.name).read_bytes(), self.source.read_bytes())
        self.assertEqual((self.sender.directory / empty.name).read_bytes(), b'')

    def test_decline_cancel_and_bad_address(self):
        self.sender.command('connect', address='bad')
        self.sender.until(lambda s: 'IPv4' in s['notice'])
        token = self.offer()
        self.receiver.command('accept', token='stale')
        self.receiver.command('decline', token=token)
        self.receiver.job('declined')
        self.assertIn('Declined', self.sender.job('error')['detail'])
        self.offer()
        self.sender.command('cancel', token=self.sender.job('waiting')['token'])
        self.sender.job('cancelled')
        self.receiver.job('cancelled')
        self.assertFalse(self.receiver.directory.exists())

    def test_no_upload_without_approval_or_on_another_connection(self):
        def upload():
            conn, _ = transport.connect('127.0.0.1', self.receiver.port)
            try:
                conn.request('POST', '/Upload', b'x', {'Content-Type': 'application/x-dvzip', 'TransferID': 'A'})
                self.assertEqual(conn.getresponse().status, 401)
            finally:
                conn.close()

        upload()
        conn, _ = transport.connect('127.0.0.1', self.receiver.port)
        self.addCleanup(conn.close)
        ask = dict(SenderComputerName='Sender', TransferID={'id': 'A'}, Files=[{'FileName': 'a'}])
        conn.request('POST', '/Ask', plistlib.dumps(ask))
        self.receiver.command('accept', token=self.receiver.job('ask')['token'])
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        upload()
        conn.close()
        self.receiver.job('error')
        self.assertFalse(self.receiver.directory.exists())

    def mobile_request(self, device, path, body=None):
        conn, _ = transport.connect('127.0.0.1', device.port)
        try:
            conn.request('GET' if body is None else 'POST', '/api/localsend/v2/' + path, body)
            response = conn.getresponse()
            return response.status, json.loads(response.read() or '{}')
        finally:
            conn.close()

    def enable_mobile(self):
        self.assertEqual(self.mobile_request(self.receiver, 'info')[0], 404)
        for device in (self.receiver, self.sender):
            device.command('mobile')
            device.until(lambda s: s['mobile'])
        status, info = self.mobile_request(self.receiver, 'info')
        self.assertEqual(status, 200)
        self.assertEqual(info['protocol'], 'https')
        self.assertEqual(self.mobile_request(self.sender, 'register', json.dumps(info).encode())[0], 200)
        peers = self.sender.until(lambda s: any(p.get('mobile') for p in s['peers']))['peers']
        return next(p for p in peers if p.get('mobile'))

    def test_localsend_v2_uploads_the_approved_batch(self):
        peer = self.enable_mobile()
        extra = self.root / 'notes.txt'
        extra.write_bytes(b'notes')
        self.sender.command('send', key=peer['key'], paths=[str(self.source), str(extra)])
        ask = self.receiver.job('ask')
        self.assertIn('LocalSend', ask['address'])
        self.receiver.command('accept', token=ask['token'])
        self.receiver.job('received')
        self.sender.job('sent')
        for path in (self.source, extra):
            self.assertEqual((self.receiver.directory / path.name).read_bytes(), path.read_bytes())
        self.receiver.command('mobile')
        self.receiver.until(lambda s: not s['mobile'])
        self.assertEqual(self.mobile_request(self.receiver, 'info')[0], 404)

    def test_localsend_rejects_wrong_token_and_cleans_partial_batch(self):
        self.enable_mobile()
        conn, _ = transport.connect('127.0.0.1', self.receiver.port)
        self.addCleanup(conn.close)
        files = {key: dict(id=key, fileName=key, size=1) for key in ['a', 'b']}
        body = json.dumps(dict(info=dict(alias='Mobile'), files=files)).encode()
        conn.request('POST', '/api/localsend/v2/prepare-upload', body)
        self.receiver.command('accept', token=self.receiver.job('ask')['token'])
        session = json.loads(conn.getresponse().read())
        query = dict(fileId='a', sessionId=session['sessionId'], token='wrong')
        status, _ = self.mobile_request(self.receiver, 'upload?' + urlencode(query), b'a')
        self.assertEqual(status, 403)
        query['token'] = session['files']['a']
        status, _ = self.mobile_request(self.receiver, 'upload?' + urlencode(query), b'a')
        self.assertEqual(status, 200)
        self.assertFalse((self.receiver.directory / 'a').exists())
        status, _ = self.mobile_request(self.receiver, 'cancel?' + urlencode(query), b'')
        self.assertEqual(status, 200)
        self.receiver.job('cancelled')
        self.assertEqual(list(self.receiver.directory.iterdir()), [])

    def test_pin_mismatch_and_malformed_offer(self):
        conn, _ = transport.connect('127.0.0.1', self.receiver.port)
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            transport.send(dict(self.peer, fingerprint='changed'), [], {}, None)
        try:
            conn.request('POST', '/Ask', plistlib.dumps(dict(Files=[dict(FileName='../bad')])))
            self.assertEqual(conn.getresponse().status, 400)
        finally:
            conn.close()
        self.assertFalse(self.receiver.directory.exists())
