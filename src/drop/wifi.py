"""Read NetworkManager's existing scan cache. Never scan, activate or modify a profile."""
from pathlib import Path
import time

SETTINGS = ('/usr/bin/omarchy-launch-tui', '--title=Wi-Fi', '/usr/bin/nmtui', 'connect')


def settings_available():
    return Path(SETTINGS[0]).is_file() and Path(SETTINGS[2]).is_file()


def channel(mhz):
    if mhz == 2484:
        return 14
    if 2412 <= mhz <= 2472:
        return (mhz - 2407) // 5
    if 5000 < mhz < 5925:
        return (mhz - 5000) // 5
    return 0


def compatible(device, allowed, now):
    # Prefer another AP for the current profile. Skip stale entries, including
    # APs still in the cache after the network moved to another channel.
    current = device.get_active_access_point()
    if not current:
        return ''
    active = device.get_active_connection()
    profile = active.get_connection() if active else None
    profiles = device.get_available_connections()
    best = None
    for ap in device.get_access_points():
        freq = ap.get_frequency()
        seen = ap.get_last_seen()
        if seen < 0 or now - seen > 120 or freq == current.get_frequency():
            continue
        ch = channel(freq)
        if not ch or not allowed(ch):
            continue
        same = profile is not None and ap.connection_valid(profile)
        if not same and not any(ap.connection_valid(p) for p in profiles):
            continue
        rank = (same, ap.get_strength(), ch)
        if best is None or rank > best:
            best = rank
    if not best:
        return ''
    same, strength, ch = best
    network = 'This network also has an access point' if same else 'A saved network is available'
    return f'{network} on channel {ch}' + (' (weak signal).' if strength < 40 else '.')


class Monitor:
    """One libnm cache on the discovery thread, isolated from the BlueZ GLib loop."""
    def __init__(self):
        self.client = None
        try:
            import gi
            gi.require_version('NM', '1.0')
            from gi.repository import GLib, NM
        except (ImportError, ValueError):
            return
        self.context = GLib.MainContext.new()
        self.context.push_thread_default()
        try:
            self.client = NM.Client.new(None)
        except GLib.Error:
            pass
        finally:
            self.context.pop_thread_default()

    def device(self, name):
        if self.client is None:
            return None
        self.context.push_thread_default()
        try:
            while self.context.iteration(False):
                pass
        finally:
            self.context.pop_thread_default()
        device = self.client.get_device_by_iface(name)
        return device if hasattr(device, 'get_active_access_point') else None

    def hint(self, device, allowed):
        return compatible(device, allowed, time.clock_gettime(time.CLOCK_BOOTTIME))
