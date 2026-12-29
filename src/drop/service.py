"""Linux desktop bridge. Keep exactly one transfer engine across window lifetimes."""
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import threading

import wifi


MARKER = '# Managed by Nanodrop v1\n'
BUSY = 'Finish the transfer and turn off AirDrop, Bluetooth sharing and LocalSend before switching services.'


def available():
    return (sys.platform.startswith('linux') and shutil.which('systemctl') and
            os.environ.get('XDG_RUNTIME_DIR') and (Path(os.environ['XDG_RUNTIME_DIR']) / 'systemd/private').exists())


def open_wifi():
    process = subprocess.Popen(wifi.SETTINGS, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    threading.Thread(target=process.wait, daemon=True).start()


def quote(value):
    text = str(value)
    if any(ord(c) < 32 for c in text):
        raise ValueError('Invalid path in the background service configuration.')
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


class Service:
    def __init__(self):
        config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
        self.unit = config / 'systemd/user/nanodrop.service'
        self.socket = Path(os.environ['XDG_RUNTIME_DIR']) / 'nanodrop.sock'
        self.paused = config / 'nanodrop/paused'
        self.worker = Path(__file__).resolve().with_name('worker.py')

    def contents(self):
        # ':' disables systemd's $ENV expansion in ExecStart. Paths are never shell commands.
        argv = f':{quote(sys.executable)} -B -u {quote(self.worker)} --daemon'
        env = ''.join(f'Environment={quote(k + "=" + os.environ[k])}\n'
                      for k in ('NANODROP_NAME', 'NANODROP_DOWNLOADS', 'NANODROP_AWDL') if os.environ.get(k))
        return (MARKER + '[Unit]\nDescription=Nanodrop background sharing\nAfter=network.target\n\n'
                '[Service]\nType=notify\nUMask=0077\n' + env + f'ExecStart={argv}\n'
                'Restart=on-failure\nRestartSec=3\nTimeoutStartSec=12\nTimeoutStopSec=15\n\n'
                '[Install]\nWantedBy=default.target\n')

    def ctl(self, *args):
        try:
            result = subprocess.run(['systemctl', '--user', '--no-ask-password', *args],
                                    capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise OSError('The user service manager timed out. Check the service status.') from exc
        if result.returncode:
            raise OSError(result.stderr.strip()[:240] or 'Could not contact the user service manager.')
        return result.stdout

    def status(self):
        props = dict(line.split('=', 1) for line in self.ctl('show', '-p', 'LoadState,ActiveState,FragmentPath,UnitFileState',
                                                            self.unit.name).splitlines() if '=' in line)
        if self.unit.is_symlink() or (props.get('FragmentPath') and Path(props['FragmentPath']) != self.unit):
            raise OSError('A different nanodrop.service already exists. Check your systemd user services.')
        if not self.unit.exists():
            if props.get('LoadState') != 'not-found' or props.get('ActiveState') != 'inactive':
                raise OSError('A different nanodrop.service is loaded. Check your systemd user services.')
            return 'available'
        with self.unit.open() as file:
            if file.readline() != MARKER:
                raise OSError('Nanodrop will not change an existing custom service.')
        if props.get('ActiveState') in ('active', 'activating', 'reloading', 'deactivating'):
            return 'running'
        return 'failed' if props.get('UnitFileState') in ('enabled', 'enabled-runtime') else 'off'

    def install(self):
        if self.status() != 'available':
            raise OSError('The service is already installed.')
        data = self.contents()
        self.unit.parent.mkdir(parents=True, exist_ok=True)
        with self.unit.open('x') as file:
            file.write(data)
        try:
            self.ctl('daemon-reload')
        except OSError:
            self.unit.unlink()
            raise

    def remove(self):
        if self.status() != 'off':
            raise OSError('Turn off background sharing before uninstalling.')
        self.unit.unlink()
        self.paused.unlink(missing_ok=True)
        self.ctl('daemon-reload')

    def enable(self, visible):
        if self.status() not in ('off', 'failed'):
            raise OSError('Check the background service status and try again.')
        self.set_visible(visible)
        try:
            self.ctl('enable', '--now', self.unit.name)
        except OSError:
            self.ctl('disable', '--now', self.unit.name)
            raise

    def disable(self):
        if self.status() in ('running', 'failed'):
            self.ctl('disable', '--now', self.unit.name)

    def set_visible(self, visible):
        if visible:
            self.paused.unlink(missing_ok=True)
        else:
            self.paused.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.paused.touch(mode=0o600)


def freeze(engine):
    # Atomically reject new requests before handing the listener to the other process.
    with engine.lock:
        if engine.account.busy or engine.account.pending:
            raise ValueError('Finish signing in before switching services.')
        if engine.job or engine.mobile or engine.bluetooth or engine.radio.state in ('active', 'starting', 'stopping'):
            raise ValueError(BUSY)
        visible = engine.visible
        engine.visible = False
    return visible


class Selection:
    """Keep the newest Folio selection across coalesced UI snapshots, outside the daemon."""
    def __init__(self, output):
        self.output = output
        self.lock = threading.Lock()
        self.state = None
        self.paths = []
        self.serial = 0
        payload = os.environ.pop('NANODROP_SHARE', '')
        if payload:
            import share
            self.select(share.decode(payload))

    def select(self, paths):
        with self.lock:
            if self.state:
                job = self.state.get('job')
                if (self.state.get('fatal') or self.state.get('apple') not in (None, 'idle', 'off')
                        or self.state.get('importing') or self.state.get('imported')
                        or self.state.get('bluetooth', {}).get('state') not in (None, 'none', 'off')
                        or (job and job['phase'] in ('ask', 'waiting', 'receiving', 'sending'))):
                    return False
            self.paths = [Path(p).as_uri() for p in paths]
            self.serial += 1
            if self.state:
                self._publish()

    def consumed(self, serial):
        with self.lock:
            if serial == self.serial:
                self.paths = []

    def __call__(self, state):
        with self.lock:
            self.state = state
            self._publish()

    def _publish(self):
        if self.paths:
            self.output(dict(self.state, selection=self.paths, selection_id=self.serial))
        else:
            self.output(self.state)


class Desktop:
    def __init__(self, service, factory, output):
        self.service, self.factory, self.output = service, factory, output
        self.remote = self.local = None
        self.state = 'available'
        self.message = ''
        self.last = {}
        self.pending = b''

    def publish(self, state):
        self.last = state
        self.output(dict(state, service=self.state, service_message=self.message))

    def attach(self, visible=True):
        try:
            self.state = self.service.status()
        except OSError as exc:
            self.state, self.message = 'unavailable', str(exc)
        if self.state == 'running':
            client = socket.socket(socket.AF_UNIX)
            try:
                client.connect(str(self.service.socket))
            except OSError:
                client.close()
                self.state = 'disconnected'
                self.message = 'Cannot reach the background service. Retry after it starts.'
                self.publish(dict(fatal='Background service unavailable.'))
            else:
                self.remote = client
                self.pending = b''
            return
        if self.state == 'failed' and self.service.paused.exists():
            visible = False
        self.local = self.factory()
        self.local.publish = self.publish
        self.local.start(visible)

    def detach(self):
        if self.remote:
            self.remote.close()
            self.remote = None
        if self.local:
            self.local.close()
            self.local = None

    def switch(self, action):
        self.message = ''
        if self.remote and action == 'service_off':
            self.remote.sendall(b'{"action":"prepare_stop"}\n')
            return
        if action == 'service_retry' and self.state == 'disconnected':
            self.detach()
            self.attach(self.last.get('visible', True))
            return
        if not self.local:
            return
        if action == 'service_on':
            visible = freeze(self.local)
            self.detach()
            try:
                self.service.enable(visible)
            except OSError as exc:
                self.message = str(exc)
            self.attach(visible)
            return
        if action == 'service_install':
            self.service.install()
        elif action == 'service_remove':
            self.service.remove()
        elif action == 'service_off' and self.state == 'failed':
            self.service.disable()
        self.state = self.service.status()
        self.local.emit()

    def receive(self):
        try:
            data = self.remote.recv(65536)
        except ConnectionError:
            data = b''
        if not data:
            self.detach()
            self.message = 'Background service disconnected. Check its status before continuing.'
            self.state = 'disconnected'
            self.publish(dict(fatal='Background service disconnected.'))
            return
        self.pending += data
        while b'\n' in self.pending:
            line, self.pending = self.pending.split(b'\n', 1)
            state = json.loads(line)
            if 'handoff' in state:
                try:
                    self.service.disable()
                except OSError as exc:
                    self.message = str(exc)
                self.detach()
                self.attach(state['handoff'])
                return
            self.publish(state)

    def command(self, line):
        try:
            cmd = json.loads(line)
            if cmd['action'] == 'selection_consumed':
                self.output.consumed(cmd['serial'])
            elif cmd['action'].startswith('service_'):
                self.switch(cmd['action'])
            elif cmd['action'] == 'wifi_settings' and self.last.get('wifi_settings'):
                open_wifi()
            elif self.local:
                self.local.command(cmd)
            elif self.remote:
                self.remote.sendall(line + b'\n')
        except (OSError, KeyError, ValueError) as exc:
            self.message = str(exc)
            self.publish(self.last)

    def run(self):
        import share
        with share.listen(self.output.select):
            self._run()

    def _run(self):
        buffer = b''
        try:
            self.attach()
            while True:
                inputs = [sys.stdin] if not self.remote else [sys.stdin, self.remote]
                ready, _, _ = select.select(inputs, [], [])
                if self.remote in ready:
                    self.receive()
                if sys.stdin in ready:
                    data = os.read(sys.stdin.fileno(), 65536)
                    if not data:
                        return
                    buffer += data
                    while b'\n' in buffer:
                        line, buffer = buffer.split(b'\n', 1)
                        self.command(line)
                        del line
                    del data
        finally:
            self.detach()
