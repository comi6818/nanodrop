"""AirDrop lookup on an active Asahi Broadcom radio session."""
from ipaddress import IPv6Address
import socket
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from discovery import _Link


def registered(link: '_Link') -> set[IPv6Address]:
    # omdrop's peer watcher pins one EUI-64 neighbor per firmware peer and
    # removes it on eviction. Never use ordinary NDP entries or another NIC.
    try:
        rows = subprocess.check_output(['ip', '-6', 'neigh', 'show', 'dev', 'awdl0', 'nud', 'permanent'],
                                       stderr=subprocess.DEVNULL, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return set()
    addresses: set[IPv6Address] = set()
    for row in rows.splitlines():
        fields = row.split()
        if len(fields) < 4 or fields[1] != b'lladdr' or fields[-1] != b'PERMANENT':
            continue
        try:
            addr = IPv6Address(fields[0].decode('ascii'))
            mac = bytes.fromhex(fields[2].replace(b':', b'').decode('ascii'))
        except ValueError:
            continue
        if len(mac) != 6 or mac[0] & 1 or addr == link.address:
            continue
        eui = bytes([mac[0] ^ 2]) + mac[1:3] + b'\xff\xfe' + mac[3:]
        if addr.packed == b'\xfe\x80' + bytes(6) + eui:
            addresses.add(addr)
    return addresses


def ask(sock: socket.socket, index: int, address: IPv6Address, packet: bytes) -> None:
    # A direct question from the private port gives stateful firewalls a
    # matching outbound flow for the reply. A stale peer must not stop mDNS.
    try:
        sock.sendto(packet, (str(address), 5353, 0, index))
    except OSError:
        pass
