"""Opt-in Asahi AWDL via the system's brcmfmac-awdl-dkms radio helper."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import discovery
from direct import Direct
import firewall
import transport
import wifi

HELPER = Path('/usr/lib/omdrop/omdrop-discoverable')
RUN = Path('/run/awdl-discoverable')
MAC = Path('/sys/class/net/awdl0/address')
APPLIED = Path('/run/awdl-up.schedule')
LAUNCHER = Path('/usr/bin/omarchy-launch-tui')
PKEXEC = Path('/usr/bin/pkexec')
BUSY = 'Another app controls AirDrop. Close its sharing session first.'


def _wifi(root):
    return next((d for d in (root / 'class/net').glob('*/device')
                 if (d.parent / 'phy80211').exists() and (d / 'driver').resolve().name == 'brcmfmac'), None)


def _tap_index():
    # OWL creates an Ethernet TAP named awdl0. Never hand it to awdl-up,
    # which can destroy and rebuild a stale Broadcom virtual interface.
    try:
        if int(MAC.with_name('tun_flags').read_text(), 0) & 2:
            return int(MAC.with_name('ifindex').read_text())
    except (OSError, ValueError):
        pass
    return 0


def _frequency(name):
    link = _command('/usr/bin/iw', 'dev', name, 'link', timeout=2)
    match = re.search(rb'\bfreq:\s*(\d+)', link.stdout)
    if link.returncode or (not match and b'Not connected' not in link.stdout):
        raise OSError('Cannot read the Wi-Fi channel. Check Wi-Fi and select Refresh.')
    return int(match[1]) if match else 0


def _applied_channels(schedule):
    # Read the committed sequence, not the defaults for the new network.
    # A schedule chosen for 149 may already contain 44, but not 161.
    try:
        peer, master, shape = APPLIED.read_text().split()
        return frozenset(schedule.slots_for(int(peer), int(master), shape)) - {0}
    except (OSError, ValueError, KeyError) as exc:
        raise OSError('Cannot verify the active AirDrop schedule. Turn AirDrop on again.') from exc

def _channel_issue(channel, schedule, config):
    def setting(name, default):
        try:
            return (config / name).read_text().strip()
        except FileNotFoundError:
            return default

    master = int(setting('master-chan', schedule.default_master(channel)))
    shape = setting('chan-shape', schedule.default_shape(channel))
    peer = int(setting('peer-chan', schedule.default_peer(channel, master, shape)))
    if not schedule.problem(peer, master, shape, channel):
        return ''
    if schedule.band(channel):
        return f'Wi-Fi channel {channel} conflicts with the AWDL schedule. Check /etc/omdrop channel settings.'
    return (f'The built-in radio can’t run AirDrop alongside Wi-Fi on channel {channel}. '
            'Use channel 44 or 149, or run OWL on a separate Wi-Fi adapter.')


def _preflight(radio=None):
    # Reuse the installed helper's policy. It may gain new channels independently of Nanodrop.
    module = HELPER.with_name('awdl_schedule.py')
    if not module.is_file():
        return ''
    try:
        config = Path('/etc/omdrop')
        iface = config / 'infra-iface'
        device = _wifi(Path('/sys'))
        if not device:
            return ''
        name = iface.read_text().strip() if iface.exists() else device.parent.name
        if radio is not None:
            radio.interface = name
        try:
            mhz = _frequency(name)
        except OSError as exc:
            return str(exc)
        if not mhz:
            # The driver needs a channel when creating awdl0. A configured
            # peer-to-peer link can still run after leaving the access point.
            if any(link.awdl and link.name == 'awdl0' for link in discovery._links()):
                return ''
            return 'Connect to Wi-Fi once to create awdl0. Keep Wi-Fi and Bluetooth on for direct transfers. Bluetooth alone cannot carry AirDrop files.'
        channel = wifi.channel(mhz)
        if radio is not None:
            radio.frequency = mhz
        if not channel:
            if radio is not None:
                radio.blocked = True
            return 'This AWDL helper needs a 2.4 or 5 GHz Wi-Fi connection.'
        spec = importlib.util.spec_from_file_location('awdl_schedule', module)
        schedule = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schedule)
        issue = _channel_issue(channel, schedule, config)
        if radio is not None:
            radio.schedule = schedule
        if radio is not None and issue:
            radio.blocked = True
            if any(link.awdl and link.name == 'awdl0' for link in discovery._links()):
                radio.direct = Direct.available(name)
        return issue
    except (OSError, ImportError, AttributeError, TypeError, ValueError, KeyError):
        # Other helper versions still enforce their own checks at start.
        return ''


def detect(root=Path('/sys')):
    if not sys.platform.startswith('linux'):
        return '', 'none'
    try:
        device = root / 'firmware/devicetree/base/compatible'
        if b'apple,arm-platform' not in device.read_bytes().split(b'\0'):
            return '', 'none'
        wifi = _wifi(root)
        if not wifi:
            # The user service can start before brcmfmac registers wlan0.
            # Reserve awdl0 for the helper until the driver can be identified.
            return '', 'none' if os.environ.get('NANODROP_AWDL', '').strip() else 'waiting'
        chip = re.search(r'sd0000(43[0-9]{2})', (wifi / 'modalias').read_text())
        driver = f'BCM{chip[1]} · brcmfmac' if chip else 'brcmfmac'
        if os.environ.get('NANODROP_AWDL', '').strip():
            return driver, 'none'
        params = root / 'module/brcmfmac/parameters'
        if (params / 'awdl').exists():
            if (params / 'awdl').read_text().strip() == '0':
                return driver, 'disabled'
        elif not (params / 'awdl_create_flags').exists():
            return driver, 'unsupported'
        if not os.access(HELPER, os.X_OK):
            return driver, 'setup' if LAUNCHER.is_file() else 'missing'
        return driver, 'ready' if os.access(PKEXEC, os.X_OK) else 'no_polkit'
    except OSError:
        return '', 'none'


def _command(*args, timeout=6):
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise OSError('AirDrop helper timed out. Check the radio status before trying again.') from exc


def _status():
    result = _command(HELPER, 'status', '--json')
    try:
        state = json.loads(result.stdout)
        if not result.returncode and isinstance(state, dict) and isinstance(state.get('visible'), bool):
            return state
    except ValueError:
        pass
    raise OSError('Cannot read AirDrop status. Check brcmfmac-awdl-dkms.')


def _owner():
    # The helper has a global stop command. A replacement or extended window
    # belongs to someone else, even if the interface itself hasn't changed.
    try:
        return (int((RUN / 'supervisor').read_text().split()[0]), int((RUN / 'until').read_text()))
    except (OSError, ValueError, IndexError):
        return None


def _endpoint():
    link = next((link for link in discovery._links() if link.awdl and link.name == 'awdl0'), None)
    if not link:
        raise OSError('awdl0 has no link-local IPv6 address. Check Wi-Fi and try again.')
    return str(link.address), 8771, 0, link.index


class Radio:
    def __init__(self, engine):
        self.engine = engine
        self.driver, self.state = detect()
        self._check_wifi()
        self.firewall = firewall.status() if self.state == 'ready' else 'none'
        self.minutes = 0
        self.identity = ''
        self.find_contacts = False
        self.background = self.last_failure = False
        self.cancel = threading.Event()
        self.thread = None

    def _check_wifi(self):
        self.interface = self.hint = ''
        self.frequency = 0
        self.blocked = False
        self.direct = self.schedule = None
        self.external = _tap_index() if self.state == 'ready' else 0
        self.message = _preflight(self) if self.state == 'ready' and not self.external else ''

    def observe(self, monitor):
        if self.state != 'ready':
            return
        if self.external != _tap_index():
            with self.engine.lock:
                if self.state == 'ready':
                    self._check_wifi()
                    self.engine.emit()
            return
        if not self.interface:
            return
        device = monitor.device(self.interface)
        if not device:
            return
        ap = device.get_active_access_point()
        frequency = ap.get_frequency() if ap else 0
        with self.engine.lock:
            if self.state != 'ready' or not self.engine.visible:
                return
            changed = frequency != self.frequency
            if changed:
                previous = self.frequency
                self._check_wifi()
                if previous == self.frequency:
                    return
                self.engine.ip = self.engine.address_for_wifi()
            hint = ''
            if self.blocked and self.schedule and frequency == self.frequency:
                try:
                    hint = monitor.hint(device, lambda ch: not _channel_issue(ch, self.schedule, Path('/etc/omdrop')))
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            if changed or hint != self.hint:
                self.hint = hint
                self.engine.emit()

    def refresh(self):
        if self.state not in ('starting', 'active', 'stopping'):
            self.driver, self.state = detect()
            self._check_wifi()
        if self.state in ('ready', 'active') and self.firewall != 'pending':
            self.firewall = firewall.status()

    def driver_ready(self):
        with self.engine.lock:
            if self.state == 'waiting' and self.engine.visible:
                self.refresh()
                if self.state != 'waiting':
                    self.engine.emit()

    def configure_firewall(self, remove):
        if self.state in ('ready', 'active'):
            firewall.change(self, remove, PKEXEC)

    def install(self):
        if self.state != 'setup' or self.engine.loopback:
            return
        # The package manager shows the transaction and requests confirmation
        # in the user's terminal. Never pipe a password through the worker.
        process = subprocess.Popen([LAUNCHER, '--title=Nanodrop AirDrop Setup', '/usr/bin/sudo',
                                    '/usr/bin/pacman', '-S', '--needed', 'brcmfmac-awdl-dkms',
                                    'python-dbus', 'python-gobject'],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        threading.Thread(target=process.wait, daemon=True).start()
        self.message = 'Review the packages in Terminal. When installation finishes, select Refresh.'

    def start(self, direct=False, *, find_contacts=False, background=False):
        if self.state != 'ready' or self.engine.loopback:
            return
        if direct and (not self.direct or self.engine.mobile or self.engine.account.busy or self.engine.cloud.pending):
            raise ValueError('Finish sign-in, turn off LocalSend and select Refresh before using direct AirDrop.')
        if self.external != _tap_index():
            self._check_wifi()
            raise ValueError('The AirDrop adapter changed. Check the selected radio and try again.')
        if self.external and not any(link.name == 'awdl0' and link.index == self.external and link.awdl
                                     for link in discovery._links()):
            raise ValueError('OWL needs a link-local IPv6 address on awdl0. Check the adapter and try again.')
        self.find_contacts = find_contacts
        self.background = background
        self.last_failure = False
        if not direct:
            self.direct = None
        self.state, self.message = 'starting', ''
        self.cancel.clear()
        self.thread = threading.Thread(target=self._run, args=(self.direct if direct else None,), name='AirDrop radio')
        self.thread.start()

    def stop(self):
        if self.state in ('starting', 'active'):
            self.state = 'stopping'
            self.cancel.set()

    def _open(self):
        if _tap_index():
            raise OSError('An independent AirDrop adapter appeared. Select Refresh.')
        if _status()['visible']:
            raise OSError(BUSY)
        if self.cancel.is_set():
            return None
        issue = _preflight()
        if issue:
            raise OSError(issue)
        if self.cancel.is_set():
            return None
        if self.background and _command('/usr/bin/pkcheck', '--action-id', 'org.omarchy.omdrop.discover',
                                        '--process', str(os.getpid())).returncode:
            raise OSError('Waiting for an active desktop session to start AirDrop.')
        result = _command(PKEXEC, HELPER, 'start', '600', timeout=360)
        if result.returncode:
            raise OSError({3: 'The Wi-Fi radio did not transmit. Check Wi-Fi and try again.',
                           4: 'Could not start awdl0. Reconnect Wi-Fi, then try again. See /run/awdl-discoverable/log.',
                           5: BUSY, 126: 'AirDrop authorization cancelled.',
                           127: 'AirDrop needs permission to use the Wi-Fi radio.'}.get(
                               result.returncode, 'The system could not start AirDrop.'))
        owner = _owner()
        if not owner or not time.time() < owner[1] <= time.time() + 600:
            raise OSError('Cannot verify the AirDrop session. Check the system radio status.')
        return owner

    def _check_link(self, channels):
        if self.external != _tap_index():
            raise OSError('The AirDrop adapter changed. Turn AirDrop on again.')
        if channels is None:
            return
        frequency = _frequency(self.interface)
        channel = wifi.channel(frequency)
        if frequency and channel not in channels:
            location = f'channel {channel}' if channel else f'{frequency} MHz'
            raise OSError(f'Wi-Fi moved to {location} outside the active AirDrop schedule. '
                          'AirDrop stopped to protect the Wi-Fi connection.')
        if frequency != self.frequency:
            with self.engine.lock:
                self.frequency = frequency
                self.engine.emit()

    def _listen(self, owner):
        engine = self.engine
        channels = None
        if self.external:
            status = {}
            until = int(time.time()) + 600
        else:
            status = _status()
            if not status['visible'] or _owner() != owner:
                raise OSError('The AirDrop session ended before it was ready.')
            until = owner[1]
            if self.interface and hasattr(self.schedule, 'slots_for'):
                channels = _applied_channels(self.schedule)
        self._check_link(channels)
        endpoint = _endpoint()
        if self.external and endpoint[3] != self.external:
            raise OSError('The OWL interface changed. Select Refresh.')
        mac = MAC.read_text().strip().replace(':', '')
        if not re.fullmatch('[0-9a-fA-F]{12}', mac):
            raise OSError('Cannot read the awdl0 service identity.')
        try:
            server = transport.Server(engine, awdl=endpoint)
        except OSError as exc:
            raise OSError('Cannot listen on awdl0 port 8771. Close any other AirDrop receiver.') from exc
        with server:
            # On a TAP, Nanodrop also owns the mDNS announcement. The system
            # helper publishes it itself for the built-in Broadcom interface.
            with engine.lock:
                if self.cancel.is_set():
                    return
                self.state, self.identity = 'active', mac.lower()
                if self.firewall != 'pending':
                    self.firewall = firewall.status()
                if self.find_contacts or (not engine.restricted and (
                        self.external or not Path('/etc/omdrop/ble-wake').exists())):
                    engine.wake()
                if status.get('peer_op') == 'degraded':
                    self.message = 'Wi-Fi peer registration failed. Some devices may be unreachable.'
                self.minutes = max(1, (until - int(time.time()) + 59) // 60)
                engine.discovery.refresh()
                engine.emit()
            server.timeout = 0.4
            monitor = wifi.Monitor() if channels is not None else None
            check = time.monotonic() + 2
            while not self.cancel.is_set():
                now = time.time()
                if now >= until:
                    break
                if time.monotonic() >= check:
                    if owner and _owner() != owner:
                        raise OSError('The system AirDrop session changed. Sharing on awdl0 has stopped.')
                    # Consult the cached AP between scans. Confirm a channel
                    # change with iw before ending the current session.
                    device = monitor.device(self.interface) if monitor else None
                    ap = device.get_active_access_point() if device else None
                    if not ap or ap.get_frequency() != self.frequency:
                        self._check_link(channels)
                    if _endpoint() != endpoint:
                        raise OSError('The Wi-Fi address changed. Turn AirDrop on again.')
                    minutes = (until - int(now) + 59) // 60
                    if minutes != self.minutes:
                        self.minutes = minutes
                        engine.emit()
                    check = time.monotonic() + 2
                server.handle_request()

    def _run(self, direct=None):
        owner, message = None, ''
        try:
            if direct:
                if _status()['visible']:
                    raise OSError(BUSY)
                if not _preflight() or self.cancel.is_set():
                    return
                _endpoint()
                with self.engine.lock:
                    if self.engine.job or self.engine.mobile or self.engine.account.busy or self.engine.cloud.pending:
                        raise OSError('Finish active transfers or sign-in before disconnecting.')
                direct.leave(self.cancel)
                if self.cancel.is_set():
                    return
            if not self.external:
                owner = self._open()
            if (owner or self.external) and not self.cancel.is_set():
                self._listen(owner)
        except (OSError, ValueError) as exc:
            message = str(exc)
        finally:
            with self.engine.lock:
                self.state, self.identity, self.minutes = 'stopping', '', 0
                self.engine.radio_ended()
            if owner and _owner() == owner and time.time() < owner[1]:
                try:
                    if _command(PKEXEC, HELPER, 'stop', timeout=20).returncode:
                        raise OSError
                except OSError:
                    message = 'Receiver closed. The radio may keep advertising until the 10-minute session expires.'
            if direct:
                try:
                    direct.restore()
                except OSError as exc:
                    message = f'{message} {exc}'.strip()
            with self.engine.lock:
                self.state, self.message = 'ready', message
                self.last_failure = bool(message)
                self.background = False
                if direct or self.interface or self.external:
                    self._check_wifi()
                    if message:
                        self.message = message
                self.engine.emit()
