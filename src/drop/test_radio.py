"""Exercise the system-helper boundary without privileges or radio traffic."""
import os
from pathlib import Path
import plistlib
import queue
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from beacon import Beacon
import firewall
import radio
import transport
from worker import Engine


class Asahi(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.helper = self.root / 'omdrop-discoverable'
        self.helper.touch(mode=0o755)
        self.mac = self.root / 'address'
        self.mac.write_text('02:aa:ab:cd:ef:ff\n')
        for context in (patch.object(radio, 'RUN', self.root), patch.object(radio, 'MAC', self.mac),
                        patch.object(radio, 'HELPER', self.helper), patch.object(radio, 'PKEXEC', self.helper),
                        patch.object(radio, 'LAUNCHER', self.helper), patch.dict(os.environ, NANODROP_AWDL='')):
            context.start()
            self.addCleanup(context.stop)

    @unittest.skipUnless(os.name == 'posix', 'sysfs detection needs Unix symlinks')
    def test_aurora_built_in_driver_setup_and_override(self):
        tree = self.root / 'firmware/devicetree/base'
        tree.mkdir(parents=True)
        (tree / 'compatible').write_bytes(b'apple,j514m\0apple,arm-platform\0')
        with patch.object(radio.sys, 'platform', 'linux'):
            self.assertEqual(radio.detect(self.root), ('', 'waiting'))
        wlan = self.root / 'class/net/wlan0'
        device = wlan / 'device'
        device.mkdir(parents=True)
        (wlan / 'phy80211').mkdir()
        (device / 'driver').symlink_to(self.root / 'brcmfmac')
        (device / 'modalias').write_text('pci:v000014E4d00004434sv0000106Bsd00004388bc02sc80i00')
        param = self.root / 'module/brcmfmac/parameters/awdl'
        param.parent.mkdir(parents=True)
        with patch.object(radio.sys, 'platform', 'linux'):
            self.assertEqual(radio.detect(self.root)[1], 'unsupported')
            param.write_text('0\n')
            self.assertEqual(radio.detect(self.root)[1], 'disabled')
            param.write_text('1\n')
            self.assertEqual(radio.detect(self.root), ('BCM4388 · brcmfmac', 'ready'))
            with patch.object(radio, 'HELPER', self.root / 'missing'):
                self.assertEqual(radio.detect(self.root)[1], 'setup')
            os.environ['NANODROP_AWDL'] = 'owl0'
            self.assertEqual(radio.detect(self.root)[1], 'none')

    def test_background_service_detects_wifi_after_login_before_advertising(self):
        with patch.object(radio, 'detect', return_value=('', 'waiting')) as detect, \
                patch.object(radio.wifi, 'settings_available', return_value=True), \
                patch.object(firewall, 'status', return_value='allowed'), \
                patch.object(radio.discovery, '_links', return_value=[]) as links:
            engine = Engine(loopback=True)
            self.addCleanup(engine.server.server_close)
            engine.visible = True
            engine.publish = Mock()
            browser = radio.discovery.Discovery(engine.identity, 8771, None, None, None, engine.radio)
            browser._scan()
            links.assert_called_once_with(skip_awdl0=True)
            engine.publish.assert_not_called()
            detect.return_value = ('BCM4388 · brcmfmac', 'ready')
            browser._scan()
            event = engine.publish.call_args.args[0]
            self.assertEqual((event['radio'], event['firewall']), ('ready', 'allowed'))
            self.assertTrue(event['wifi_settings'])
            self.assertIn('BCM4388', event['asahi'])
            self.assertFalse(browser._channels)
            engine.radio.state = 'none'
            engine.radio.refresh()
            self.assertEqual(engine.radio.state, 'ready')

    def test_channel_refusal_precedes_authorization_and_rechecks_after_switch(self):
        session = radio.Radio(None)
        self.helper.with_name('awdl_schedule.py').write_text(
            'def default_master(ch): return 6\n'
            'def default_shape(ch): return "dense"\n'
            'def default_peer(ch, master, shape): return 44\n'
            'def problem(peer, master, shape, ch): return ch not in (peer, master)\n'
            'def band(ch): return ch in [6, 44]\n')
        link = subprocess.CompletedProcess([], 0, b'Connected to AP\n\tfreq: 5260.0\n')
        with patch.object(radio, '_wifi', return_value=Path('/net/wlan0/device')), \
                patch.object(radio, '_status', return_value={'visible': False}), \
                patch.object(radio, '_command', return_value=link) as run:
            with self.assertRaisesRegex(OSError, 'channel 52.*44'):
                session._open()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[-1], 'link')
            link.stdout = b'Not connected.'
            with patch.object(radio.discovery, '_links', return_value=[]) as links:
                self.assertIn('Connect to Wi-Fi', radio._preflight())
                from types import SimpleNamespace
                links.return_value = [SimpleNamespace(awdl=True, name='awdl0')]
                self.assertEqual(radio._preflight(), '')
            for mhz in (2437, 5220):
                link.stdout = f'Connected to AP\n\tfreq: {mhz}\n'.encode()
                self.assertEqual(radio._preflight(), '')

    def test_live_roam_preserves_association_and_checks_latest_channel_before_start(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.visible = True
        engine.publish = Mock()
        session = engine.radio
        session.state = 'ready'
        self.helper.with_name('awdl_schedule.py').write_text(
            'def default_master(ch): return 149\n'
            'def default_shape(ch): return "dense"\n'
            'def default_peer(ch, master, shape): return ch if ch in (44, 161) else 44\n'
            'def problem(peer, master, shape, ch): return ch not in (peer, master)\n'
            'def band(ch): return ch in [44, 149, 161]\n')
        monitor = Mock()
        ap = monitor.device.return_value.get_active_access_point.return_value
        monitor.hint.side_effect = lambda dev, allowed: 'channel 161' if allowed(161) and not allowed(52) else ''
        link = subprocess.CompletedProcess([], 0, b'Connected to AP\n freq: 5260.0\n')
        with patch.object(radio, '_wifi', return_value=Path('/net/wlan0/device')), \
                patch.object(radio, '_status', return_value={'visible': False}), \
                patch.object(radio.discovery, '_links', return_value=[]), \
                patch.object(radio, '_command', return_value=link) as run, \
                patch.object(radio.Direct, 'leave') as leave:
            session._check_wifi()
            for mhz, blocked in [(5260, True), (5805, False), (5260, True), (5745, False)]:
                link.stdout = f'Connected to AP\n freq: {mhz}.0\n'.encode()
                ap.get_frequency.return_value = mhz
                session.observe(monitor)
                state = engine.publish.call_args.args[0]
                self.assertEqual(state['channel_blocked'], blocked)
                self.assertEqual(state['wifi_hint'], 'channel 161' if blocked else '')
                self.assertEqual('channel 52' in state['radio_message'], blocked)
            link.stdout = b'Connected to AP\n freq: 5260.0\n'
            with self.assertRaisesRegex(OSError, 'channel 52'):
                session._open()
            self.assertTrue(all(c.args[-1] == 'link' for c in run.call_args_list))
            link.stdout = b'Connected to AP\n freq: 5805.0\n'
            with patch.object(radio, '_owner', return_value=(789, int(time.time()) + 500)):
                self.assertEqual(session._open()[0], 789)
                self.assertEqual(run.call_args.args, (radio.PKEXEC, self.helper, 'start', '600'))
            leave.assert_not_called()

    def test_roaming_checks_committed_slots_and_never_changes_wifi(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.publish = Mock()
        session = engine.radio
        session.interface, session.frequency = 'wlan0', 5745
        schedule = Mock()
        schedule.slots_for.side_effect = lambda p, m, shape: [p, 0, 149, m] * 4
        applied = self.root / 'schedule'
        applied.write_text('44 149 dense\n')
        with patch.object(radio, 'APPLIED', applied), patch.object(radio, '_command') as run:
            channels = radio._applied_channels(schedule)
            self.assertEqual(channels, {44, 149})
            for mhz in (5745, 5220):
                run.return_value = subprocess.CompletedProcess([], 0, f'freq: {mhz}.0'.encode())
                session._check_link(channels)
            self.assertEqual(engine.publish.call_args.args[0]['wifi_channel'], 44)
            for mhz, ch in [(5260, 'channel 52'), (5500, 'channel 100'), (5805, 'channel 161'), (6215, '6215 MHz')]:
                run.return_value = subprocess.CompletedProcess([], 0, f'freq: {mhz}.0'.encode())
                with self.assertRaisesRegex(OSError, f'{ch} outside'):
                    session._check_link(channels)
            run.return_value = subprocess.CompletedProcess([], 1, b'')
            with self.assertRaisesRegex(OSError, 'Cannot read'):
                session._check_link(channels)
            self.assertTrue(all(call.args == ('/usr/bin/iw', 'dev', 'wlan0', 'link') for call in run.call_args_list))
            applied.write_text('incomplete\n')
            with self.assertRaisesRegex(OSError, 'Cannot verify'):
                radio._applied_channels(schedule)

    def test_schedule_change_during_authorization_closes_only_our_airdrop_window(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.publish = Mock()
        session = engine.radio
        session.state = 'starting'
        session.interface, session.frequency = 'wlan0', 5745
        session.schedule = Mock()
        owner = (888, int(time.time()) + 599)
        with patch.object(session, '_open', return_value=owner), patch.object(radio, '_owner', return_value=owner), \
                patch.object(radio, '_status', return_value={'visible': True}), \
                patch.object(radio, '_applied_channels', return_value={44, 149}), \
                patch.object(radio, '_frequency', return_value=5260), patch.object(radio, '_command') as run, \
                patch.object(engine, 'wake') as wake:
            run.return_value.returncode = 0
            session._run()
            self.assertIn('channel 52', session.message)
            self.assertEqual(session.state, 'ready')
            run.assert_called_once_with(radio.PKEXEC, self.helper, 'stop', timeout=20)
            wake.assert_not_called()

    @unittest.skipUnless(socket.has_ipv6, 'IPv6 unavailable')
    def test_owl_on_separate_adapter_keeps_channel_52_and_only_wakes_contacts_on_request(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.visible, engine.loopback, engine.restricted = True, False, True
        engine.discovery = Mock()
        engine.profile = Mock(keep_airdrop=False, auto_accept=False, other_accounts=False)
        engine.profile.record.prefixes.return_value = b'abcdefgh'
        events = queue.Queue()
        engine.publish = events.put
        session = engine.radio
        session.state, session.blocked, session.frequency = 'ready', True, 5260
        (self.root / 'ifindex').write_text('7\n')
        flags = self.root / 'tun_flags'
        flags.write_text('0x1001\n')
        self.assertEqual(radio._tap_index(), 0)
        flags.write_text('0x1002\n')
        monitor = Mock()
        from types import SimpleNamespace
        link = SimpleNamespace(name='awdl0', index=7, awdl=True)
        with patch.object(radio, '_command') as command, patch.object(radio, '_endpoint', return_value=('::1', 0, 0, 7)), \
                patch.object(radio.discovery, '_links', return_value=[link]), \
                patch.object(Beacon, 'start') as wake, patch.object(radio.Direct, 'leave') as leave:
            session.observe(monitor)
            self.assertTrue(events.get(timeout=1)['external_awdl'])
            self.assertFalse(session.blocked)
            for find in (False, True):
                engine.command(dict(action='radio_start', find_contacts=find))
                try:
                    while (snapshot := events.get(timeout=2))['radio'] != 'active':
                        self.assertFalse(snapshot['radio_message'])
                    self.assertEqual(snapshot['minutes'], 10)
                    self.assertEqual(wake.call_count, int(find))
                    if find:
                        self.assertEqual(engine.beacon.prefixes, b'abcdefgh')
                        flags.unlink()
                        with self.assertRaisesRegex(OSError, 'adapter changed'):
                            session._check_link(None)
                finally:
                    engine.command(dict(action='radio_stop'))
                    session.thread.join(3)
                self.assertFalse(session.thread.is_alive())
                self.assertEqual(session.state, 'ready')
            self.assertFalse(session.external)
            command.assert_not_called()
            leave.assert_not_called()

    def test_only_recent_compatible_saved_access_points_are_suggested(self):
        device = Mock()
        current, other = object(), object()
        device.get_active_connection.return_value.get_connection.return_value = current
        device.get_available_connections.return_value = [current, other]

        def access_point(freq, profile, strength, seen=990):
            ap = Mock()
            ap.get_frequency.return_value = freq
            ap.get_strength.return_value = strength
            ap.get_last_seen.return_value = seen
            ap.connection_valid.side_effect = lambda p: p is profile
            return ap

        device.get_active_access_point.return_value = access_point(5260, current, 74)
        aps = [access_point(5260, current, 88), access_point(5220, current, 95, 501),
               access_point(5745, None, 79), access_point(5805, other, 32)]
        device.get_access_points.return_value = aps
        hint = radio.wifi.compatible(device, {44, 149, 161}.__contains__, 1000)
        self.assertIn('channel 161 (weak signal)', hint)
        aps.append(access_point(5220, current, 29))
        self.assertIn('This network', radio.wifi.compatible(device, {44, 161}.__contains__, 1000))
        self.assertEqual(radio.wifi.compatible(device, {149}.__contains__, 1000), '')
        self.assertEqual(radio.wifi.channel(6215), 0)

    def test_background_radio_never_prompts_for_interactive_authorization(self):
        session = radio.Radio(None)
        session.background = True
        with patch.object(radio, '_status', return_value={'visible': False}), \
                patch.object(radio, '_command', return_value=subprocess.CompletedProcess([], 1)) as command:
            with self.assertRaisesRegex(OSError, 'active desktop'):
                session._open()
            command.assert_called_once_with('/usr/bin/pkcheck', '--action-id', 'org.omarchy.omdrop.discover',
                                            '--process', str(os.getpid()))

    def test_session_refuses_existing_window_and_reports_start_failures(self):
        session = radio.Radio(None)
        with patch.object(radio, '_command', return_value=subprocess.CompletedProcess([], 0, b'{"visible":true}')) as run:
            with self.assertRaisesRegex(OSError, 'Another app'):
                session._open()
            self.assertEqual(run.call_count, 1)
        with patch.object(radio, '_status', return_value={'visible': False}):
            for code, message in [(3, 'transmit'), (4, 'awdl0'), (5, 'Another app'), (126, 'cancelled'), (127, 'permission')]:
                with self.subTest(code=code), patch.object(radio, '_command', return_value=subprocess.CompletedProcess([], code)):
                    with self.assertRaisesRegex(OSError, message):
                        session._open()
            with patch.object(radio, '_command', return_value=subprocess.CompletedProcess([], 0)):
                with self.assertRaisesRegex(OSError, 'Cannot verify'):
                    session._open()

    def test_cancelled_start_does_not_stop_a_replacement_or_extended_session(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        session = engine.radio
        for replacement, extended in [(False, True), (True, False), (False, False)]:
            with self.subTest(replaced=replacement, extended=extended):
                until = int(time.time()) + 300
                (self.root / 'supervisor').write_text('700\n' if replacement else '699\n')
                (self.root / 'until').write_text(str(until + int(extended)))
                session.cancel.set()
                with patch.object(session, '_open', return_value=(699, until)), patch.object(radio, '_command') as stop, \
                        patch('worker.output'):
                    stop.return_value.returncode = 0
                    session._run()
                    self.assertEqual(stop.call_count, int(not replacement and not extended))
                    self.assertEqual(session.state, 'ready')

    def test_interface_lost_after_start_closes_only_the_owned_window(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        session = engine.radio
        until = int(time.time()) + 300
        (self.root / 'supervisor').write_text('813\n')
        (self.root / 'until').write_text(str(until))
        with patch.object(radio, '_status', side_effect=[{'visible': False}, {'visible': True}]), \
                patch.object(radio, '_command', return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(radio.discovery, '_links', return_value=[]), patch('worker.output'):
            session._run()
            self.assertIn('no link-local IPv6', session.message)
            self.assertEqual(run.call_args.args[-1], 'stop')
            self.assertEqual(session.state, 'ready')

    def test_ufw_is_scoped_and_never_removes_foreign_rules(self):
        (self.root / 'ufw.conf').write_text('ENABLED=yes\n')
        rules = self.root / 'user6.rules'
        rules.write_text('### tuple ### allow tcp 8771 ::/0 any ::/0 in_wlan0\n')
        owned = '### tuple ### allow tcp 8771 fe80::/10 any fe80::/10 in_awdl0'
        with patch.object(firewall, 'CONFIG', self.root), patch.object(firewall, 'UFW', self.helper):
            engine = Engine(loopback=True)
            self.addCleanup(engine.server.server_close)
            events = queue.Queue()
            engine.publish = events.put
            engine.radio.state = 'ready'
            engine.radio.firewall = firewall.status()
            self.assertEqual(engine.radio.firewall, 'missing')
            with patch.object(firewall.subprocess, 'run') as run:
                engine.command(dict(action='allow_awdl'))
                run.assert_not_called()
                engine.loopback = False
                rules.write_text(owned + '\n')
                self.assertEqual(firewall.status(), 'none')
                engine.radio.firewall = 'allowed'
                engine.command(dict(action='remove_awdl'))
                run.assert_not_called()
                rules.write_text('')
                engine.radio.firewall = firewall.status()

                def apply(args, **kwargs):
                    rules.write_text('' if 'delete' in args else owned + ' comment=' + firewall.LABEL.encode().hex())
                    return subprocess.CompletedProcess(args, 0)

                run.side_effect = apply
                for action, expected in [('allow_awdl', 'allowed'), ('remove_awdl', 'missing')]:
                    events = queue.Queue()
                    engine.publish = events.put
                    engine.command(dict(action=action))
                    while events.get(timeout=2)['firewall'] != expected:
                        pass
                    args = run.call_args.args[0]
                    self.assertEqual(args[args.index('allow'):], ['allow', 'in', 'on', 'awdl0', 'proto', 'tcp',
                                     'from', 'fe80::/10', 'to', 'fe80::/10', 'port', '8771', 'comment', 'Nanodrop AWDL'])
                    self.assertEqual('delete' in args, action == 'remove_awdl')

    def test_snapshots_never_install_or_start_helpers(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.visible = True
        with patch('worker.output'), patch('subprocess.Popen') as launch:
            for state, action in [('setup', 'radio_install'), ('ready', 'radio_start')]:
                engine.radio.state = state
                engine.command({'action': action})
                self.assertEqual(engine.radio.state, state)
            launch.assert_not_called()

    @unittest.skipUnless(socket.has_ipv6, 'IPv6 unavailable')
    def test_scoped_receiver_shares_tls_identity_and_requires_consent(self):
        from types import SimpleNamespace
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.directory = self.root / 'inbox'
        events = queue.Queue()
        engine.visible, engine.loopback = True, False
        engine.discovery = SimpleNamespace(refresh=threading.Event().set)
        session = engine.radio
        session.state = 'ready'
        until = int(time.time()) + 600
        (self.root / 'supervisor').write_text('788\n')
        (self.root / 'until').write_text(str(until))
        listeners = queue.Queue()
        server = transport.Server

        def bind(owner, awdl):
            listener = server(owner, awdl=awdl)
            listeners.put(listener)
            return listener

        def wait_for(field, expected):
            deadline = time.monotonic() + 4
            while True:
                state = events.get(timeout=max(0, deadline - time.monotonic()))
                if state.get(field) == expected:
                    return state

        def emit(state):
            events.put(dict(state, phase=(state.get('job') or {}).get('phase')))

        with patch.object(radio, '_status', side_effect=[{'visible': False}, {'visible': True}]), \
                patch.object(radio, '_command', return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(radio, '_endpoint', return_value=('::1', 0, 0, 0)), \
                patch.object(transport, 'Server', bind), patch('worker.output', emit), patch.object(Beacon, 'start') as wake:
            engine.command({'action': 'radio_start'})
            try:
                active = wait_for('radio', 'active')
                self.assertEqual(active['minutes'], 10)
                wake.assert_called_once()
                port = listeners.get(timeout=1).server_port
                self.assertEqual(transport.discover('::1', port, engine.server.client_context),
                                 (engine.name, engine.server.fingerprint))
                self.assertEqual(session.identity, '02aaabcdefff')
                path = self.root / 'sample.txt'
                path.write_bytes(b'AirDrop over scoped TLS')
                body = transport.offer('001122334455', 'Phone', [path])
                result = queue.Queue()

                def send():
                    from jobs import Job
                    job = Job(engine, 'Desktop', [(path.name, path.stat().st_size)], False)
                    peer = dict(host='::1', port=port, awdl=True, fingerprint=engine.server.fingerprint)
                    try:
                        transport.send(peer, [path], body, job)
                        result.put('sent')
                    except Exception as exc:
                        result.put(str(exc))

                sender = threading.Thread(target=send, daemon=True)
                sender.start()
                prompt = wait_for('phase', 'ask')['job']
                self.assertFalse(engine.directory.exists())
                engine.command(dict(action='accept', token=prompt['token']))
                self.assertEqual(result.get(timeout=4), 'sent')
                wait_for('phase', 'received')
                self.assertEqual((engine.directory / path.name).read_bytes(), path.read_bytes())
            finally:
                engine.command({'action': 'radio_stop'})
                session.cancel.set()
                session.thread.join(timeout=3)
            self.assertEqual(session.state, 'ready')
            self.assertEqual(run.call_args.args[-1], 'stop')
            with self.assertRaises(OSError):
                socket.create_connection(('::1', port), timeout=1)

    def test_unnamed_iphone_and_ble_tag_match_offer(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.visible = True
        engine.radio.identity = '02aaabcdefff'
        engine.beacon = Beacon(None)
        peer = dict(name='Phone', awdl=True, key='nearby')
        engine.peers['awdl:01'] = peer
        with patch.object(transport, 'connect') as connect, patch.object(transport, 'post') as post:
            connect.return_value = (connect, 'cfedaa1234')
            post.return_value = plistlib.dumps({'StatusCode': 100})
            name, _ = transport.discover('::1', 8771, engine.server.client_context)
            self.assertEqual(name, 'AirDrop device · CFEDAA')
            self.assertEqual(post.call_args.args[-1]['DeviceSupportFlags'], 111611)
        with patch.object(engine.pool, 'submit') as submit, patch('worker.output'):
            engine.command(dict(action='send', key='nearby', paths=[str(self.mac)]))
            offer = submit.call_args.args[-1]
            self.assertEqual(offer['SenderID'], '02aaabcdefff')
            self.assertEqual(engine.beacon.payload(), b'\x05\x12\x40' + offer['SenderIdentityAuthTag'] + bytes(4) + b'\x03' + bytes(9))
