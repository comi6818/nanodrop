"""Run the actual background worker with private directories and loopback-only transfers."""
from pathlib import Path
import asyncio
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import service
from test_transfer import Desktop
from worker import Engine


@unittest.skipUnless(sys.platform.startswith('linux'), 'systemd user service')
class BackgroundTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inbox = self.root / 'Downloads'
        env = patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), XDG_CONFIG_HOME=str(self.root / 'config'),
                         NANODROP_DOWNLOADS=str(self.inbox), NANODROP_NAME='Desk')
        env.start()
        self.addCleanup(env.stop)
        self.service = service.Service()
        self.process = None
        self.addCleanup(self.stop)

    def start(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ready:
            path = str(self.root / 'ready')
            Path(path).unlink(missing_ok=True)
            ready.bind(path)
            ready.settimeout(5)
            self.process = subprocess.Popen([sys.executable, '-B', str(self.service.worker), '--daemon', '--loopback'],
                                            env=dict(os.environ, NOTIFY_SOCKET=path), stdin=subprocess.DEVNULL)
            self.assertEqual(ready.recv(128), b'READY=1')
        self.assertEqual(self.service.socket.stat().st_mode & 0o777, 0o600)

    def stop(self):
        if self.process:
            self.process.terminate()
            try:
                self.assertEqual(self.process.wait(timeout=6), 0)
            finally:
                if self.process.poll() is None:
                    self.process.kill()
                    self.process.wait()
                self.process = None
            self.assertFalse(self.service.socket.exists())

    def connect(self):
        conn = socket.socket(socket.AF_UNIX)
        self.addCleanup(conn.close)
        conn.settimeout(5)
        conn.connect(str(self.service.socket))
        reader = conn.makefile('rb')
        self.addCleanup(reader.close)
        return conn, reader

    def test_background_renews_only_while_verified_visible_and_idle(self):
        from background import Background

        async def exercise():
            engine = Engine(loopback=True)
            self.addCleanup(engine.server.server_close)
            service_worker = Background(self.service, engine)
            engine.radio.state = 'ready'
            engine.radio.blocked = False
            engine.radio.start = Mock()
            engine.visible = True
            engine.profile = Mock(keep_airdrop=True, auto_accept=False, other_accounts=False)
            engine.loopback = False
            engine.emit()
            await asyncio.sleep(0)
            self.assertIsNotNone(service_worker.retry)
            service_worker.retry.cancel()
            service_worker.maintain()
            engine.radio.start.assert_called_once_with(background=True)
            engine.radio.start.reset_mock()
            for field, value in [('visible', False), ('profile', None), ('loopback', True), ('job', object())]:
                with patch.object(engine, field, value):
                    service_worker.maintain()
            engine.radio.blocked = True
            service_worker.maintain()
            engine.radio.blocked = False
            engine.profile.keep_airdrop = False
            service_worker.maintain()
            engine.radio.start.assert_not_called()
            engine.emit()
            await asyncio.sleep(0)
            self.assertIsNone(service_worker.retry)

        asyncio.run(exercise())

    def test_share_selection_reaches_gui_and_stays_out_of_daemon(self):
        import share
        output = []
        selected = self.root / '夏 #1%.txt'
        selected.touch()
        with patch.dict(os.environ, NANODROP_SHARE=json.dumps([str(selected)])):
            selection = service.Selection(output.append)
        selection({'visible': True})
        initial = output[-1]
        self.assertEqual(initial['selection'], [selected.as_uri()])
        with share.listen(selection.select):
            second = self.root / 'another.txt'
            second.touch()
            self.assertTrue(share.forward(json.dumps([str(second)]).encode()))
        bridge = service.Desktop(self.service, None, selection)
        bridge.command(json.dumps(dict(action='selection_consumed', serial=initial['selection_id'])))
        selection({'visible': False})
        self.assertEqual(output[-1]['selection'], [second.as_uri()])
        bridge.command(json.dumps(dict(action='selection_consumed', serial=output[-1]['selection_id'])))
        selection({'job': {'phase': 'sending'}})
        self.assertNotIn('selection', output[-1])
        self.assertFalse(selection.select([str(selected)]))

    def test_network_settings_stay_on_foreground_desktop(self):
        bridge = service.Desktop(self.service, None, lambda state: None)
        bridge.last = {'wifi_settings': True}
        client, server = socket.socketpair()
        with client, server, patch.object(service, 'open_wifi') as show:
            bridge.remote = client
            bridge.command(b'{"action":"wifi_settings"}')
            show.assert_called_once_with()
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.recv(1)

    def test_detached_offer_requires_explicit_approval_after_window_reopens(self):
        self.start()
        conn, reader = self.connect()
        initial = json.loads(reader.readline())
        reader.close()
        conn.close()
        sender = Desktop('Phone', self.root / 'phone')
        self.addCleanup(sender.close)
        sender.command('connect', address=f"127.0.0.1:{initial['port']}")
        peer = sender.until(lambda state: state['peers'])['peers'][0]
        path = self.root / '工作.txt'
        path.write_bytes(b'background transfer')
        sender.command('send', key=peer['key'], paths=[str(path)])
        sender.job('waiting')
        conn, reader = self.connect()
        while True:
            state = json.loads(reader.readline())
            self.assertEqual(state['code'], initial['code'])
            if state['job']:
                break
        self.assertEqual(state['job']['phase'], 'ask')
        self.assertFalse(self.inbox.exists())
        conn.sendall(b'{"action":"prepare_stop"}\n')
        self.assertEqual(json.loads(reader.readline())['notice'], service.BUSY)
        conn.sendall((json.dumps(dict(action='accept', token=state['job']['token'])) + '\n').encode())
        sender.job('sent')
        self.assertEqual((self.inbox / path.name).read_bytes(), path.read_bytes())

    def test_pause_survives_restart_and_handoff_can_be_aborted(self):
        self.start()
        conn, reader = self.connect()
        self.assertTrue(json.loads(reader.readline())['visible'])
        conn.sendall(b'{"action":"pause"}\n')
        self.assertFalse(json.loads(reader.readline())['visible'])
        self.stop()
        self.start()
        conn, reader = self.connect()
        self.assertFalse(json.loads(reader.readline())['visible'])
        conn.sendall(b'{"action":"resume"}\n')
        self.assertTrue(json.loads(reader.readline())['visible'])
        self.assertFalse(self.service.paused.exists())
        conn.sendall(b'{"action":"prepare_stop"}\n')
        while True:
            result = json.loads(reader.readline())
            if 'handoff' in result:
                break
        self.assertTrue(result['handoff'])
        reader.close()
        conn.shutdown(socket.SHUT_WR)
        self.assertEqual(conn.recv(1), b'')
        _, reader = self.connect()
        self.assertTrue(json.loads(reader.readline())['visible'])

    def test_window_routes_commands_and_returns_to_foreground_when_disabled(self):
        events = queue.Queue()
        bridge = service.Desktop(self.service, lambda: Engine(loopback=True), events.put)
        self.addCleanup(bridge.detach)
        state = 'available'

        def control(*args):
            nonlocal state
            if args[0] == 'show':
                return ('LoadState=not-found\nActiveState=inactive\n' if state == 'available' else
                        f'LoadState=loaded\nActiveState={state}\nFragmentPath={self.service.unit}\n')
            if args[0] == 'daemon-reload':
                state = 'inactive' if self.service.unit.exists() else 'available'
            if args[0] == 'enable':
                self.start()
                state = 'active'
            if args[0] == 'disable':
                self.stop()
                state = 'inactive'

        with patch.object(self.service, 'ctl', control):
            bridge.attach()
            port = events.get_nowait()['port']
            bridge.command(b'{"action":"service_install"}')
            self.assertEqual(events.get_nowait()['service'], 'off')
            self.assertIsNone(self.process)
            self.assertEqual(bridge.local.server.server_port, port)
            bridge.command(b'{"action":"service_on"}')
            bridge.remote.settimeout(5)
            bridge.receive()
            self.assertEqual(events.get_nowait()['service'], 'running')
            bridge.command(b'{"action":"service_off"}')
            bridge.receive()
            self.assertEqual(events.get_nowait()['service'], 'off')
            self.assertTrue(bridge.local.visible)
            bridge.command(b'{"action":"service_remove"}')
            self.assertEqual(events.get_nowait()['service'], 'available')
            self.assertFalse(self.service.unit.exists())

    def test_foreign_unit_is_never_overwritten_or_removed(self):
        self.service.unit.parent.mkdir(parents=True)
        self.service.unit.write_text('[Unit]\nDescription=Custom\n')
        with patch.object(self.service, 'ctl', return_value='ActiveState=inactive\n'):
            for method in (self.service.install, self.service.remove, self.service.disable):
                with self.assertRaisesRegex(OSError, 'custom service'):
                    method()
        self.assertEqual(self.service.unit.read_text(), '[Unit]\nDescription=Custom\n')

    def test_rejected_start_restores_foreground_without_resuming_paused_sharing(self):
        bridge = service.Desktop(self.service, lambda: Engine(loopback=True), lambda state: None)
        self.addCleanup(bridge.detach)
        with patch.object(self.service, 'status', return_value='off'), \
                patch.object(self.service, 'enable', side_effect=OSError('not authorized')):
            bridge.attach(False)
            bridge.command(b'{"action":"service_on"}')
            self.assertFalse(bridge.local.visible)
            self.assertEqual(bridge.message, 'not authorized')
