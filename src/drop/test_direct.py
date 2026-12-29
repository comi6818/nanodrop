"""NetworkManager lifecycle tests use a private command fixture, never the host radio."""
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

import direct
import radio
from worker import Engine


class DirectSession(unittest.TestCase):
    def setUp(self):
        self.profile = '13370000-0000-0000-0000-000000000001'
        self.device = 'wlan0'
        self.state = '100'
        self.auto = True
        self.calls = []
        self.cancel = threading.Event()
        self.fail = None
        commands = patch.object(direct, '_run', self.command)
        commands.start()
        self.addCleanup(commands.stop)
        with patch.object(direct.os, 'access', return_value=True):
            self.session = direct.Direct.available(self.device)

    def command(self, *args, **kwargs):
        if args[1] == '-g':
            result = f'{self.state} (network)\n{self.profile}\n{"yes" if self.auto else "no"}\nwifi\n'
            return subprocess.CompletedProcess(args, 0, result)
        if args[0] == direct.RUN:
            self.assertIn('--on-active=17min', args)
            self.assertEqual(args[-2:], (self.device, self.profile))
            op = 'schedule'
        elif args[0] == direct.CTL:
            op = 'stop'
        elif 'disconnect' in args:
            self.assertEqual(args[-1], self.device)
            self.state, self.auto = '30', False
            op = 'disconnect'
        elif 'up' in args:
            self.assertEqual(args[-4:], ('uuid', self.profile, 'ifname', self.device))
            op = 'connect'
            if self.fail != op:
                self.state, self.auto = '100', True
        else:
            self.assertEqual(args[-2:], ('autoconnect', 'yes'))
            self.auto = True
            op = 'auto'
        self.calls.append(op)
        if self.fail == 'timeout' and op == 'disconnect':
            raise OSError('timed out')
        return subprocess.CompletedProcess(args, int(self.fail == op))

    def test_no_disconnect_before_recovery_is_armed_or_after_network_change(self):
        self.fail = 'schedule'
        with self.assertRaisesRegex(OSError, 'schedule Wi-Fi recovery'):
            self.session.leave(self.cancel)
        self.session.restore()
        self.assertEqual(self.calls, ['schedule'])
        self.profile = 'another-network'
        with self.assertRaisesRegex(OSError, 'connection changed'):
            self.session.leave(self.cancel)
        self.assertTrue(self.auto)
        self.assertNotIn('disconnect', self.calls)

    def test_cancellation_and_user_switch(self):
        self.cancel.set()
        self.session.leave(self.cancel)
        self.session.restore()
        self.assertEqual(self.calls, ['schedule', 'stop'])
        self.cancel.clear()
        self.session.leave(self.cancel)
        self.state, self.auto = '100', True
        self.profile = 'different'
        self.session.restore()
        self.assertEqual(self.calls[-3:], ['schedule', 'disconnect', 'stop'])

    def test_failed_rejoin_restores_autoconnect(self):
        self.session.leave(self.cancel)
        self.fail = 'connect'
        with self.assertRaisesRegex(OSError, 'Reconnect'):
            self.session.restore()
        self.assertTrue(self.auto)
        self.assertEqual(self.calls[-2:], ['connect', 'auto'])

    def test_disconnected_watchdog_reconnects_once(self):
        self.session.leave(self.cancel)
        direct._restore(self.device, self.profile)
        direct._restore(self.device, self.profile)
        self.assertEqual(self.calls, ['schedule', 'disconnect', 'connect'])

    def test_radio_restores_wifi_on_expiry_denial_and_disconnect_timeout(self):
        for error in (None, 'denied', 'timeout'):
            with self.subTest(error=error):
                self.fail = error
                self.calls.clear()
                engine = Engine(loopback=True)
                self.addCleanup(engine.server.server_close)
                engine.publish = Mock()
                session = engine.radio
                session.state = 'starting'
                with patch.object(radio, '_preflight', return_value='Channel conflict'), \
                        patch.object(radio, '_endpoint'), patch.object(radio, '_status', return_value={'visible': False}), \
                        patch.object(session, '_open', return_value=(1, 0), side_effect=OSError('denied') if error else None), \
                        patch.object(session, '_listen') as listen, patch.object(radio, '_owner', return_value=None), \
                        patch.object(session, 'refresh'):
                    session._run(self.session)
                    self.assertEqual(listen.called, error is None)
                    self.assertEqual(session.state, 'ready')
                    self.assertEqual(self.calls, ['schedule', 'disconnect', 'connect', 'stop'])

    def test_preview_and_active_transfers_do_not_leave_network(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.publish = Mock()
        engine.visible = True
        engine.radio.state = 'ready'
        engine.radio.direct = self.session
        with patch.object(engine.radio, 'start') as start:
            engine.command({'action': 'radio_direct'})
            engine.loopback = False
            engine.job = Mock(state={'phase': 'sending'})
            engine.command({'action': 'radio_direct'})
            start.assert_not_called()
            engine.job = None
            engine.command({'action': 'radio_direct'})
            start.assert_called_once_with(direct=True)
