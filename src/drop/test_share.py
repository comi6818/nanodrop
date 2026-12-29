"""Use a private runtime directory and no desktop processes or live transfer engine."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import share


@unittest.skipUnless(sys.platform.startswith('linux'), 'Folio desktop integration')
class ShareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HYPRLAND_INSTANCE_SIGNATURE', None)
        first = self.root / "-Été '$(false)' &.txt"
        second = self.root / 'second\nline.txt'
        first.touch()
        second.touch()
        self.files = [str(first), str(second)]
        self.socket = self.root / 'nanodrop-share.sock'
        self.executable = self.root / 'no-gui'

    def test_folio_invokes_packaged_action_through_plugin_symlink(self):
        src = Path(__file__).resolve().parents[1]
        package = self.root / 'Nanodrop installed' / 'bin'
        plugin = package / 'folio/nanodrop'
        plugin.mkdir(parents=True)
        (package / 'drop').mkdir()
        shutil.copy(src / 'drop/share.py', package / 'drop')
        shutil.copy(src / 'folio/nanodrop/manifest.json', plugin)
        link = self.root / 'plugins/nanodrop'
        link.parent.mkdir()
        link.symlink_to(plugin)
        action, = json.loads((link / 'manifest.json').read_text())['actions']
        received = []
        with share.listen(lambda files: received.append((files, threading.current_thread()))):
            result = subprocess.run([*action['command'], *self.files], cwd=link, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        (files, worker), = received
        self.assertEqual(files, self.files)
        self.assertIsNot(worker, threading.current_thread())
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.socket.exists())

    def test_no_window_launches_independent_process_with_selection(self):
        with patch.object(subprocess, 'Popen') as launch:
            self.assertFalse(share.send(self.files, self.executable))
        args, kwargs = launch.call_args
        self.assertEqual(args, ([self.executable],))
        self.assertIsNone(kwargs.get('cwd'))
        self.assertTrue(kwargs['start_new_session'])
        self.assertEqual(share.decode(kwargs['env']['NANODROP_SHARE']), self.files)

    def test_only_owner_can_remove_socket(self):
        received = []
        with share.listen(received.append) as owner:
            self.assertTrue(owner)
            self.assertEqual(self.socket.stat().st_mode & 0o777, 0o600)
            with share.listen(self.fail) as other:
                self.assertFalse(other)
                self.assertTrue(share.send(self.files[:1], self.executable))
            self.assertTrue(share.send(self.files, self.executable))
        self.assertEqual(received, [self.files[:1], self.files])
        self.assertFalse(self.socket.exists())

    def test_recover_stale_socket_and_preserve_replacement(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as stale:
            stale.bind(str(self.socket))
            self.socket.chmod(0o600)
        received = []
        with share.listen(received.append) as owner:
            self.assertTrue(owner)
            share.send(self.files, self.executable)
            self.socket.unlink()
            self.socket.write_text('replacement')
        self.assertEqual(received, [self.files])
        with share.listen(self.fail) as owner:
            self.assertFalse(owner)
        self.assertEqual(self.socket.read_text(), 'replacement')

    def test_untrusted_runtime_never_receives_files(self):
        with share.listen(self.fail):
            self.root.chmod(0o755)
            with patch.object(subprocess, 'Popen') as launch:
                self.assertFalse(share.send(self.files, self.executable))
                launch.assert_called_once()
        with share.listen(self.fail) as owner:
            self.assertFalse(owner)

    def test_refusal_does_not_launch_another_window(self):
        with share.listen(lambda files: False), self.assertRaises(ValueError):
            share.send(self.files, self.executable)

    def test_reject_bad_selections_before_launch(self):
        link = self.root / 'link'
        link.symlink_to(self.files[0])
        fifo = self.root / 'fifo'
        os.mkfifo(fifo)
        long_file = self.root / ('a' * 200) / ('é' * 100)
        long_file.parent.mkdir()
        long_file.touch()
        invalid = [[], [None], [str(link)], [str(fifo)], [str(self.root)], ['relative'],
                   [str(self.root / 'missing')], [self.files[0] + '\0'], self.files * 129,
                   [str(long_file)] * 256]
        with patch.object(subprocess, 'Popen') as launch:
            for files in invalid:
                with self.subTest(first=files[:1]), self.assertRaises((OSError, ValueError)):
                    share.send(files, self.executable)
            launch.assert_not_called()

    def test_bad_packets_do_not_disable_handoff(self):
        received = []
        valid = json.dumps(self.files).encode()
        with share.listen(received.append):
            for packet in (b'not json', b'\xff', b'[]', b'["relative"]', b'[' * 2000,
                           valid.ljust(share.LIMIT + 1), json.dumps(self.files * 129).encode()):
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
                    client.settimeout(2)
                    client.connect(str(self.socket))
                    client.sendall(packet)
                    self.assertEqual(client.recv(3), b'')
            self.assertTrue(share.forward(valid.ljust(share.LIMIT)))
        self.assertEqual(received, [self.files])
