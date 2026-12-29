"""Nanodrop DNS-SD on IPv4 LANs and native AirDrop DNS-SD on AWDL."""

import ctypes as c
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address
import os
import re
import select
import socket
import struct
import sys
import threading
import time
from urllib.parse import quote_from_bytes

import awdl as broadcom


_PORT = 5353
_LAN = (b'_nanodrop', b'_tcp', b'local')
_AWDL = (b'_airdrop', b'_tcp', b'local')
_A, _PTR, _TXT, _AAAA, _SRV, _NSEC, _ANY = 1, 12, 16, 28, 33, 47, 255
_IN, _UNIQUE = 1, 0x8001
_MAX_PACKET = 9000
_MAX_PEERS = 256


@dataclass(frozen=True)
class _Link:
    name: str
    index: int
    address: IPv4Address | IPv6Address
    network: IPv4Network | None = None

    @property
    def awdl(self):
        return self.address.version == 6

    @property
    def group(self):
        return ('ff02::fb', _PORT, 0, self.index) if self.awdl else ('224.0.0.251', _PORT)

    def accepts(self, address, source):
        if address.version != self.address.version or address.is_unspecified or address.is_multicast:
            return False
        if address == self.address or address.is_loopback != self.address.is_loopback:
            return False
        if self.awdl:
            return address.is_link_local and source[3] == self.index
        return address in self.network and (self.network.prefixlen >= 31 or address not in
                                            (self.network.network_address, self.network.broadcast_address))


def _sockaddr(ptr):
    # BSD sockaddr starts with length, family. On Linux and Windows it starts with sa_family_t.
    family = c.c_ubyte.from_address(ptr + 1).value if sys.platform == 'darwin' else c.c_ushort.from_address(ptr).value
    if family == socket.AF_INET:
        return IPv4Address(c.string_at(ptr + 4, 4))
    if family == socket.AF_INET6:
        raw = c.string_at(ptr + 8, 16)
        if sys.platform == 'darwin' and raw[:2] == b'\xfe\x80':
            raw = raw[:2] + b'\0\0' + raw[4:]  # Darwin embeds the scope in link-local addresses.
        return IPv6Address(raw)


def _unix_addresses():
    class IfAddr(c.Structure):
        _fields_ = [('next', c.c_void_p), ('name', c.c_char_p), ('flags', c.c_uint),
                    ('addr', c.c_void_p), ('mask', c.c_void_p)]

    libc = c.CDLL(None, use_errno=True)
    head = c.c_void_p()
    if libc.getifaddrs(c.byref(head)):
        raise OSError(c.get_errno(), os.strerror(c.get_errno()))
    try:
        ptr = head.value
        while ptr:
            entry = IfAddr.from_address(ptr)
            ptr = entry.next
            if not entry.addr or not (entry.flags & 1) or entry.flags & 8:  # IFF_UP, IFF_LOOPBACK
                continue
            addr = _sockaddr(entry.addr)
            if addr is None or (addr.version == 4 and entry.flags & 16):  # Skip IPv4 point-to-point tunnels.
                continue
            prefix = 0
            if addr.version == 4 and entry.mask:
                mask = int.from_bytes(c.string_at(entry.mask + 4, 4), 'big')
                prefix = mask.bit_count()
            name = os.fsdecode(entry.name)
            try:
                index = socket.if_nametoindex(name)
            except OSError:  # Interface disappeared while reading this snapshot.
                continue
            yield name, index, addr, prefix
    finally:
        libc.freeifaddrs(head)


def _windows_addresses():
    # GetAdaptersAddresses provides both the user-visible alias and the IPv6 scope index.
    u32, ptr = c.c_uint32, c.c_void_p

    class SocketAddress(c.Structure):
        _fields_ = [('addr', ptr), ('length', c.c_int)]

    class Unicast(c.Structure):
        _fields_ = [('header', u32 * 2), ('next', ptr), ('socket', SocketAddress),
                    ('origins_state_lifetimes', u32 * 6), ('prefix', c.c_ubyte)]

    class Adapter(c.Structure):
        _fields_ = [('length', u32), ('index', u32), ('next', ptr), ('id', ptr),
                    ('first', ptr), ('other_lists_and_names', ptr * 5), ('name', c.c_wchar_p),
                    ('mac', c.c_ubyte * 8), ('mac_size_flags_mtu', u32 * 3),
                    ('kind', u32), ('state', u32), ('index6', u32)]

    size = u32(15000)
    while True:
        buf = c.create_string_buffer(size.value)
        result = c.windll.iphlpapi.GetAdaptersAddresses(0, 14, None, buf, c.byref(size))
        if result != 111:  # ERROR_BUFFER_OVERFLOW supplies the necessary buffer size.
            break
    if result == 232:  # ERROR_NO_DATA
        return
    if result:
        raise c.WinError(result)
    at = c.addressof(buf)
    while at:
        adapter = Adapter.from_address(at)
        at = adapter.next
        if adapter.state != 1 or adapter.kind == 24:
            continue
        item = adapter.first
        while item:
            row = Unicast.from_address(item)
            item = row.next
            addr = _sockaddr(row.socket.addr)
            if addr is not None:
                index = adapter.index6 if addr.version == 6 else adapter.index
                yield adapter.name, index, addr, row.prefix


def _links(*, skip_awdl0=False):
    override = os.environ.get('NANODROP_AWDL', '').strip().lower()
    addresses = _windows_addresses if os.name == 'nt' else _unix_addresses
    lan, awdl = [], []
    for name, index, addr, prefix in addresses():
        label = name.lower()
        native = label.startswith(('awdl', 'owl'))
        matches = label == override if override else native
        if not index or addr.is_loopback or addr.is_unspecified or addr.is_multicast:
            continue
        if addr.version == 6 and matches and addr.is_link_local:
            if not (skip_awdl0 and label == 'awdl0'):
                awdl.append(_Link(name, index, addr))
        elif addr.version == 4 and addr.is_private and not (matches or native) and 0 < prefix <= 32:
            lan.append(_Link(name, index, addr, IPv4Network((addr, prefix), strict=False)))
    lan.sort(key=lambda link: (not link.name.lower().startswith(('wl', 'wi-fi', 'en0')), link.index))
    awdl.sort(key=lambda link: (link.name.lower() != 'awdl0', link.index, link.address))
    return lan + awdl[:1]


def lan_addresses() -> list[str]:
    """Return the local IPv4 addresses on interfaces eligible for LAN discovery."""
    try:
        return list(dict.fromkeys(str(link.address) for link in _links() if not link.awdl))
    except OSError:
        return []


def _open_socket(link, private=False):
    sock = socket.socket(socket.AF_INET6 if link.awdl else socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if not private:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, 'SO_REUSEPORT'):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        if link.awdl:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            if private or os.name == 'nt':
                sock.bind((str(link.address), 0 if private else _PORT, 0, link.index))
            else:
                sock.bind(('::', _PORT))
            if not private:
                group = IPv6Address(link.group[0]).packed + struct.pack('=I', link.index)
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, group)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, link.index)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS, 255)
        else:
            sock.bind(('', _PORT))
            group = IPv4Address(link.group[0]).packed + link.address.packed
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, link.address.packed)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255 if os.name == 'nt' else b'\xff')
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 255)
        sock.setblocking(False)
        return sock
    except OSError:
        sock.close()
        raise


def _name(labels):
    return b''.join(bytes([len(label)]) + label for label in labels) + b'\0'


def _read_name(packet, offset):
    labels, end, length = [], None, 1
    for _ in range(128):
        size = packet[offset]
        if size & 0xc0 == 0xc0:
            target = ((size & 63) << 8) | packet[offset + 1]
            if target < 12 or target >= offset:
                raise ValueError('Invalid DNS pointer')
            end = end or offset + 2
            offset = target
        elif size:
            length += size + 1
            if size > 63 or length > 255:
                raise ValueError('Invalid DNS name')
            labels.append(packet[offset + 1:offset + 1 + size].lower())
            offset += size + 1
        else:
            return tuple(labels), end or offset + 1
    raise ValueError('DNS name too long')


def _parse(packet):
    ident, flags, qd, an, ns, ar = struct.unpack_from('!6H', packet)
    if flags & 0x780f or qd + an + ns + ar > 512:
        raise ValueError('Invalid DNS message')
    offset = 12
    questions, records = [], []
    for _ in range(qd):
        name, offset = _read_name(packet, offset)
        kind, cls = struct.unpack_from('!HH', packet, offset)
        offset += 4
        if cls & 0x7fff in (_IN, _ANY):
            questions.append((name, kind, cls))
    if not flags & 0x8000:
        return ident, questions, None
    for _ in range(an + ns + ar):
        name, offset = _read_name(packet, offset)
        kind, cls, ttl, size = struct.unpack_from('!HHIH', packet, offset)
        start = offset + 10
        offset = start + size
        if offset > len(packet):
            raise ValueError('Incomplete DNS record')
        if cls & 0x7fff != _IN or kind not in (_PTR, _SRV):
            continue
        target, end = _read_name(packet, start + (6 if kind == _SRV else 0))
        if end != offset or not target:
            raise ValueError('Invalid DNS record')
        port = struct.unpack_from('!H', packet, start + 4)[0] if kind == _SRV else None
        records.append((name, kind, ttl, target, port))
    return ident, questions, records


def _question(name, kind, cls):
    return _name(name) + struct.pack('!HH', kind, cls)


def _record(name, kind, cls, ttl, data):
    return _name(name) + struct.pack('!HHIH', kind, cls, ttl, len(data)) + data


@dataclass
class _Peer:
    ptr_until: float = 0
    srv_until: float = 0
    port: int = 0
    seen: float = 0


class _Channel:
    def __init__(self, link, identity, port, *, browse_only=False):
        self.link, self.port = link, port
        self.service = _AWDL if link.awdl else _LAN
        self.instance = (identity,) + self.service
        self.host = (identity, b'local')
        self.peers = {}
        self.announcement = None if browse_only else self._response()
        self.registered = set()
        self.next_read = self.wake_until = 0
        self.next_query = self.next_announce = self.next_reply = self.next_expire = 0
        self.step = 0
        self.sock = _open_socket(link)
        self.private = None
        if link.awdl:
            try:
                self.private = _open_socket(link, private=True)
            except OSError:
                pass  # QU on port 5353 and multicast still work without an ephemeral port.

    def _response(self, goodbye=False, ident=0, questions=()):
        service_ttl, host_ttl = (4500, 120) if self.link.awdl else (30, 30)
        if questions:
            service_ttl = host_ttl = 10  # RFC 6762 legacy unicast
        if goodbye:
            service_ttl = host_ttl = 0
        cls = _IN if questions else _UNIQUE
        host = _name(self.host)
        text = b'flags=1019' if self.link.awdl else b'version=1'
        records = [
            _record(self.service, _PTR, _IN, service_ttl, _name(self.instance)),
            _record(self.instance, _SRV, cls, host_ttl, struct.pack('!HHH', 0, 0, self.port) + host),
            _record(self.instance, _TXT, cls, service_ttl, bytes([len(text)]) + text),
            _record(self.host, _AAAA if self.link.awdl else _A, cls, host_ttl, self.link.address.packed),
        ]
        if self.link.awdl:
            records.append(_record(self.host, _NSEC, cls, host_ttl, host + b'\0\4\0\0\0\x08'))
        header = struct.pack('!6H', ident, 0x8400, len(questions), len(records), 0, 0)
        return header + b''.join(_question(*q) for q in questions) + b''.join(records)

    def _reply(self, ident, questions, source, now):
        if now < self.next_reply:
            return
        types = {self.service: (_PTR, _ANY), self.instance: (_SRV, _TXT, _ANY),
                 self.host: (_A, _AAAA, _ANY)}
        asked = [q for q in questions if q[1] in types.get(q[0], ())]
        if not asked:
            return
        self.next_reply = now + 0.1
        if source[1] != _PORT:
            self.sock.sendto(self._response(ident=ident, questions=asked[:4]), source)
        elif any(cls & 0x8000 for _, _, cls in asked):
            self.sock.sendto(self.announcement, source)
        else:
            self.sock.sendto(self.announcement, self.link.group)

    def _update(self, address, records, now):
        # Pin both records and the TLS endpoint to the actual responder. DNS names and
        # A/AAAA records must never redirect an automatic probe to another machine.
        for name, kind, ttl, target, port in records:
            if kind == _PTR and name != self.service:
                continue
            instance = target if kind == _PTR else name
            if instance[1:] != self.service or instance == self.instance:
                continue
            if not self.link.awdl and not re.fullmatch(b'[0-9a-f]{12}', instance[0]):
                continue
            key = address, instance
            if not ttl or port == 0:
                self.peers.pop(key, None)
                continue
            peer = self.peers.get(key)
            if peer is None:
                if len(self.peers) >= _MAX_PEERS:
                    continue
                peer = self.peers[key] = _Peer()
            until = now + min(ttl, 15 if self.link.awdl else 30)
            if kind == _PTR:
                peer.ptr_until = until
            else:
                peer.srv_until, peer.port = until, port
            peer.seen = now

    def receive(self, sock, local, now):
        packet, source = sock.recvfrom(_MAX_PACKET + 1)
        self.process(packet, source, local, now, sock is self.sock)

    def process(self, packet, source, local, now, responder=True):
        address = IPv6Address(source[0].split('%')[0]) if self.link.awdl else IPv4Address(source[0])
        if len(packet) > _MAX_PACKET or address in local or not self.link.accepts(address, source):
            return
        try:
            ident, questions, records = _parse(packet)
        except (ValueError, struct.error, IndexError):
            return
        if records is None:
            if responder and self.announcement:
                self._reply(ident, questions, source, now)
        elif source[1] == _PORT:
            self._update(address, records, now)

    def tick(self, now, refresh):
        if self.announcement is None and (refresh or now >= self.next_read):
            if refresh or not self.next_read:
                self.wake_until = now + 12
            self.registered = broadcom.registered(self.link)
            if self.registered:
                # Keep direct questions scoped to each responder, including
                # when a PTR arrived but its matching SRV was blocked.
                for addr in self.registered:
                    questions = [_question(self.service, _PTR, _UNIQUE)]
                    for (source, instance), peer in self.peers.items():
                        if source == addr and peer.ptr_until > now >= peer.srv_until:
                            questions.append(_question(instance, _SRV, _UNIQUE))
                            break
                    packet = struct.pack('!6H', 0, 0, len(questions), 0, 0, 0) + b''.join(questions)
                    broadcom.ask(self.private or self.sock, self.link.index, addr, packet)
            self.next_read = now + (2 if now < self.wake_until else 5)
        if now >= self.next_expire:
            for key, peer in list(self.peers.items()):
                if max(peer.ptr_until, peer.srv_until) <= now:
                    del self.peers[key]
            self.next_expire = now + 1
        if self.announcement and (refresh or now >= self.next_announce):
            self.sock.sendto(self.announcement, self.link.group)
            self.next_announce = now + (2 if self.link.awdl else 10)
        if refresh or now >= self.next_query:
            # Rotate QU, legacy unicast and QM because the OS may share UDP/5353.
            mode = self.step % 4 if self.link.awdl else 3
            cls = _UNIQUE if mode != 3 else _IN
            questions = [_question(self.service, _PTR, cls)]
            size = 12 + len(questions[0])
            for (_, instance), peer in self.peers.items():
                if peer.ptr_until > now >= peer.srv_until:
                    question = _question(instance, _SRV, cls)
                    size += len(question)
                    if size > 1200:
                        break
                    questions.append(question)
            packet = struct.pack('!6H', 0, 0, len(questions), 0, 0, 0) + b''.join(questions)
            sock = self.private if mode == 1 and self.private else self.sock
            sock.sendto(packet, self.link.group)
            self.step += 1
            self.next_query = now + (1 if self.link.awdl else 5)

    def endpoints(self, now):
        # Prefer a live SRV port. Keep the same key across blocked, delayed
        # and expired mDNS replies so a verified Send target stays selected.
        pending = self.registered.copy() if self.registered and self.peers else self.registered
        for (addr, instance), peer in self.peers.items():
            if min(peer.ptr_until, peer.srv_until) > now:
                key = ('awdl:' if self.link.awdl else 'lan:') + quote_from_bytes(instance[0], safe='')
                host = f'{addr}%{self.link.index}' if self.link.awdl else str(addr)
                if self.announcement is None:
                    key = 'awdl@' + host
                    if pending:
                        pending.discard(addr)
                yield key, peer.seen, (host, peer.port, self.link.awdl)
        if pending:
            for addr in pending:
                host = f'{addr}%{self.link.index}'
                yield 'awdl@' + host, now, (host, 8770, True)

    def close(self):
        try:
            if self.announcement:
                self.sock.sendto(self._response(goodbye=True), self.link.group)
        except OSError:
            pass
        self.sock.close()
        if self.private:
            self.private.close()


class Discovery:
    """One worker owns the sockets and calls found, lost and status without locks."""

    def __init__(self, identity: str, port: int, found, lost, status, radio=None, restricted=False):
        if not re.fullmatch('[0-9a-fA-F]{12}', identity) or not 1 <= port <= 65535:
            raise ValueError('Invalid device identity or port')
        self._identity, self._port = identity.lower().encode(), port
        self._found, self._lost, self._status = found, lost, status
        self._radio = radio
        self._restricted = restricted
        self._channels, self._visible = {}, {}
        self._last_status = None
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._thread = threading.Thread(target=self._run, name='DNS-SD', daemon=True)

    def start(self):
        self._thread.start()

    def refresh(self):
        self._refresh.set()

    def close(self):
        self._stop.set()
        self._refresh.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join()

    def _scan(self):
        # The Broadcom helper leaves awdl0 up after a session. Never announce
        # on it independently, including during installation or a restart.
        if self._radio and self._radio.state == 'waiting':
            self._radio.driver_ready()
        state = self._radio.state if self._radio else 'none'
        managed = state != 'none'
        tap = self._radio.external if state == 'active' else 0
        external = self._radio.identity.encode() if tap else b''
        try:
            links = _links(skip_awdl0=managed and state != 'active')
            if tap:
                links = [link for link in links if link.name != 'awdl0' or (external and link.index == tap)]
            if self._restricted:
                links = [link for link in links if link.awdl]
        except OSError as exc:
            return f'Cannot read network interfaces ({exc})'
        for link in list(self._channels):
            browse = bool(managed and not external and link.name == 'awdl0')
            if link not in links or browse != (self._channels[link].announcement is None):
                self._channels.pop(link).close()
        warning = ''
        if os.environ.get('NANODROP_AWDL') and not any(link.awdl for link in links):
            warning = 'The selected AWDL interface has no link-local IPv6 address'
        for link in links:
            if link not in self._channels:
                try:
                    if external and link.name == 'awdl0':
                        self._channels[link] = _Channel(link, external, 8771)
                    else:
                        self._channels[link] = _Channel(link, self._identity, self._port,
                                                        browse_only=bool(managed and link.name == 'awdl0'))
                except OSError as exc:
                    warning = f'Cannot start discovery on {link.name} ({exc})'
        return warning

    def _publish(self, now, warning, refresh):
        lan = any(not link.awdl for link in self._channels)
        awdl = next((link.name for link in self._channels if link.awdl), '')
        status = (lan, awdl, warning or ('' if lan or awdl or self._restricted else 'No active network interfaces'))
        if status != self._last_status or refresh:
            self._last_status = status
            self._status(*status)
        current, wake_until = {}, 0
        for channel in self._channels.values():
            wake_until = max(wake_until, channel.wake_until)
            for key, seen, endpoint in channel.endpoints(now):
                # Keep the selected path while it's reachable, even if another NIC replies later.
                preferred = self._visible[key][1] if key in self._visible else None
                if (key not in current or endpoint == preferred or
                        (current[key][1] != preferred and seen > current[key][0])):
                    current[key] = seen, endpoint
        for key in self._visible.keys() - current.keys():
            del self._visible[key]
            self._lost(key)
        for key, (seen, endpoint) in current.items():
            previous = self._visible.get(key)
            interval = 2 if key.startswith('awdl@') and now < wake_until else 15
            if previous and previous[1] != endpoint:
                self._lost(key)
            if not previous or previous[1] != endpoint or refresh or seen - previous[0] >= interval:
                self._visible[key] = now, endpoint
                self._found(key, *endpoint)

    def _run(self):
        next_scan, warning = 0, ''
        monitor = None
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                refresh = self._refresh.is_set()
                if refresh or now >= next_scan:
                    self._refresh.clear()
                    warning = self._scan()
                    if self._radio and self._radio.state == 'ready':
                        if monitor is None:
                            from wifi import Monitor
                            monitor = Monitor()
                        self._radio.observe(monitor)
                    next_scan = now + 5
                readers = {}
                for link, channel in list(self._channels.items()):
                    try:
                        channel.tick(now, refresh)
                    except OSError as exc:
                        self._channels.pop(link).close()
                        warning = f'Cannot send discovery messages on {link.name} ({exc})'
                        continue
                    readers[channel.sock] = channel
                    if channel.private:
                        readers[channel.private] = channel
                self._publish(now, warning, refresh)
                if not readers:
                    self._refresh.wait(0.25)
                    continue
                ready, _, _ = select.select(list(readers), [], [], 0.25)
                if ready:
                    local = {link.address for link in self._channels}
                    for sock in ready:
                        try:
                            readers[sock].receive(sock, local, time.monotonic())
                        except OSError as exc:
                            warning = f'Cannot exchange discovery messages on {readers[sock].link.name} ({exc})'
        finally:
            for channel in self._channels.values():
                channel.close()
            self._channels.clear()
