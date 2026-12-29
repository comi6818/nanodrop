"""Explicit, reversible UFW setup for the Asahi AirDrop listener."""
from pathlib import Path
import subprocess
import threading

UFW = Path('/usr/bin/ufw')
CONFIG = Path('/etc/ufw')
LABEL = 'Nanodrop AWDL'
RULE = ('allow', 'in', 'on', 'awdl0', 'proto', 'tcp', 'from', 'fe80::/10', 'to', 'fe80::/10', 'port', '8771')


def status():
    if not UFW.is_file():
        return 'none'
    try:
        if 'ENABLED=yes' not in (CONFIG / 'ufw.conf').read_text().splitlines():
            return 'none'
        rules = (CONFIG / 'user6.rules').read_text().splitlines()
    except OSError:
        return 'none'
    # Recognize an existing user rule without taking ownership of it.
    for line in rules:
        if not line.startswith('### tuple ### allow '):
            continue
        spec, _, comment = line.partition(' comment=')
        fields = spec.split()[4:]
        if fields == ['tcp', '8771', 'fe80::/10', 'any', 'fe80::/10', 'in_awdl0'] and comment == LABEL.encode().hex():
            return 'allowed'
        if len(fields) == 6:
            proto, port, dst, sport, src, iface = fields
            if (proto in ('tcp', 'any') and port in ('8771', 'any') and sport == 'any'
                    and dst in ('::/0', 'fe80::/10') and src in ('::/0', 'fe80::/10') and iface in ('in', 'in_awdl0')):
                return 'none'
    return 'missing'


def change(radio, remove, pkexec):
    engine = radio.engine
    expected = 'allowed' if remove else 'missing'
    if engine.loopback or radio.firewall != expected or status() != expected:
        return
    radio.firewall = 'pending'

    def apply():
        args = [pkexec, UFW]
        if remove:
            args.append('delete')
        args.extend((*RULE, 'comment', LABEL))
        try:
            code = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=100).returncode
        except (OSError, subprocess.TimeoutExpired):
            code = 1
        with engine.lock:
            radio.firewall = status()
            if code == 126:
                engine.notice = 'Firewall authorization cancelled.'
            elif code or radio.firewall == expected:
                engine.notice = 'Could not confirm the UFW change. Check the IPv6 rules for awdl0.'
            elif remove:
                engine.notice = 'Removed the Nanodrop firewall rule.'
            else:
                engine.notice = 'AirDrop is allowed on awdl0. Reopen the share sheet on your phone.'
                if engine.discovery:
                    engine.discovery.refresh()
            engine.emit()

    threading.Thread(target=apply, daemon=True, name='AirDrop firewall').start()
