"""Keep the Wi-Fi radio on while temporarily leaving one NetworkManager access point."""
import os
from pathlib import Path
import re
import uuid
import subprocess
import sys

NM = '/usr/bin/nmcli'
RUN = '/usr/bin/systemd-run'
CTL = '/usr/bin/systemctl'


def _run(*args, timeout=5):
    try:
        return subprocess.run(args, env={**os.environ, 'LC_ALL': 'C'}, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise OSError('NetworkManager did not respond in time.') from exc


def _state(device):
    result = _run(NM, '-g', 'GENERAL.STATE,GENERAL.CON-UUID,GENERAL.AUTOCONNECT,GENERAL.TYPE',
                  'device', 'show', device)
    values = result.stdout.splitlines()
    if result.returncode or len(values) != 4 or values[3] != 'wifi':
        raise OSError('Could not read the Wi-Fi connection. Select Refresh.')
    return values[0].split(' ', 1)[0], values[1], values[2] == 'yes'


def _restore(device, profile):
    # Disconnect disables automatic activation on this device. Respect a new
    # connection, an in-progress activation, or a user turning the radio off.
    state, _, auto = _state(device)
    if state != '30' or auto:
        return
    try:
        result = _run(NM, '--wait', '25', 'connection', 'up', 'uuid', profile, 'ifname', device, timeout=30)
        if result.returncode:
            raise OSError('Could not rejoin the previous Wi-Fi network. Reconnect in Wi-Fi settings.')
    finally:
        if not _state(device)[2]:
            if _run(NM, 'device', 'set', device, 'autoconnect', 'yes').returncode:
                raise OSError('Enable automatic connection in Wi-Fi settings.')


class Direct:
    def __init__(self, device, profile):
        self.device = device
        self.profile = profile
        self.timer = None
        self.leaving = False

    @classmethod
    def available(cls, device):
        if not all(os.access(path, os.X_OK) for path in (NM, RUN, CTL)):
            return None
        try:
            state, profile, auto = _state(device)
        except OSError:
            return None
        if state == '100' and auto and re.fullmatch('[a-f0-9-]{36}', profile):
            return cls(device, profile)
        return None

    def leave(self, cancel):
        if _state(self.device) != ('100', self.profile, True):
            raise OSError('The Wi-Fi connection changed. Select Refresh and try again.')
        # If the app crashes, restore independently after the longest helper
        # authorization (6 min), sharing window (10 min), and teardown.
        unit = 'nanodrop-rejoin-' + uuid.uuid4().hex
        result = _run(RUN, '--user', '--quiet', '--collect', '--unit=' + unit,
                      '--on-active=17min', '--timer-property=AccuracySec=5s',
                      sys.executable, '-B', str(Path(__file__).resolve()), self.device, self.profile)
        if result.returncode:
            raise OSError('Could not schedule Wi-Fi recovery. The network was left connected.')
        self.timer = unit + '.timer'
        if cancel.is_set():
            return
        if _state(self.device) != ('100', self.profile, True):
            raise OSError('The Wi-Fi connection changed. Select Refresh and try again.')
        self.leaving = True
        result = _run(NM, '--wait', '10', 'device', 'disconnect', self.device, timeout=14)
        if result.returncode or _state(self.device)[0] != '30':
            raise OSError('Could not leave the Wi-Fi network. Check NetworkManager permissions.')

    def restore(self):
        if self.timer:
            if self.leaving:
                _restore(self.device, self.profile)
                self.leaving = False
            _run(CTL, '--user', 'stop', self.timer)
            self.timer = None


if __name__ == '__main__':
    _restore(*sys.argv[1:])
