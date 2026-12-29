import os
from ipaddress import IPv4Address, IPv4Network, IPv6Address
from queue import Queue
import socket
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import discovery as d


SELF = b'abcdef123456'
PEER = b'123456abcdef'


def response(*records):
    return struct.pack('!6H', 0, 0x8400, 0, len(records), 0, 0) + b''.join(records)


def query(name, kind, cls=1, ident=0):
    return struct.pack('!6H', ident, 0, 1, 0, 0, 0) + d._question(name, kind, cls)


class LoopLink(d._Link):
    @property
    def group(self):
        return '127.0.0.1', self.index


class DiscoveryTests(unittest.TestCase):
    def local_socket(self, link=None, private=False):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.bind(('127.0.0.1', 0))
        sock.settimeout(2)
        return sock

    def setUp(self):
        self.sink = self.local_socket()
        port = self.sink.getsockname()[1]
        self.lan = LoopLink('lan0', port, IPv4Address('192.168.1.2'), IPv4Network('192.168.1.0/24'))
        self.awdl = LoopLink('awdl0', port, IPv6Address('fe80::123'))
        sockets = patch.object(d, '_open_socket', self.local_socket)
        sockets.start()
        self.addCleanup(sockets.stop)

    def test_contacts_only_never_announces_on_lan(self):
        worker = d.Discovery(SELF.decode(), 5555, None, None, None, restricted=True)
        with patch.object(d, '_links', return_value=[self.lan, self.awdl]):
            worker._scan()
            self.assertEqual(list(worker._channels), [self.awdl])
            for channel in worker._channels.values():
                channel.close()

    def test_native_service_and_scope(self):
        remote = d._Channel(self.awdl, PEER, 8771)
        packet = remote.announcement
        self.assertIn(b'\x08_airdrop\x04_tcp\x05local\0', packet)
        self.assertIn(b'\x0aflags=1019', packet)
        self.assertIn(struct.pack('!HHIH', 28, 0x8001, 120, 16) + self.awdl.address.packed, packet)
        self.assertTrue(packet.endswith(b'\0\x04\0\0\0\x08'))  # NSEC lists only AAAA
        local = d._Channel(self.awdl, SELF, 5555)
        scope = self.awdl.index
        for addr, index in [('fe80::1', scope + 1), ('fe80::123', scope), ('2001:db8::1', scope)]:
            local.process(packet, (addr, 5353, 0, index), set(), 12)
        self.assertEqual(list(local.endpoints(13)), [])
        source = ('fe80::1', 5353, 0, scope)
        local.process(packet, source, set(), 14)
        # An advertised address cannot redirect the TLS probe away from the responder.
        self.assertEqual(list(local.endpoints(15)), [
            ('awdl:123456abcdef', 14, (f'fe80::1%{scope}', 8771, True))])
        local.process(remote._response(goodbye=True), source, set(), 16)
        self.assertEqual(list(local.endpoints(16)), [])

    def test_owl_advertises_the_scoped_receiver_only_while_active(self):
        radio = SimpleNamespace(state='active', external=self.awdl.index, identity=PEER.decode())
        worker = d.Discovery(SELF.decode(), 5555, None, None, None, radio, restricted=True)
        with patch.object(d, '_links', side_effect=lambda skip_awdl0: [self.lan] if skip_awdl0 else [self.lan, self.awdl]):
            worker._scan()
            channel, = worker._channels.values()
            channel.tick(1, True)
            packet = self.sink.recv(2048)
            self.assertIn(PEER, packet)
            self.assertIn(struct.pack('!HHH', 0, 0, 8771) + d._name((PEER, b'local')), packet)
            self.assertNotIn(SELF, packet)
            radio.state = 'ready'
            worker._scan()
            self.assertFalse(worker._channels)

    def test_managed_radio_browses_without_competing_with_system_advertiser(self):
        radio = SimpleNamespace(state='ready', external=0)
        worker = d.Discovery(SELF.decode(), 5555, None, None, None, radio)
        rows = [('awdl0', self.awdl.index, self.awdl.address, 64), ('owl0', 7, IPv6Address('fe80::7'), 64)]
        api = '_windows_addresses' if os.name == 'nt' else '_unix_addresses'
        with patch.object(d, api, lambda: rows), patch.dict(os.environ, NANODROP_AWDL=''):
            self.assertEqual(d._links(skip_awdl0=True)[0].name, 'owl0')
            rows.pop()
            worker._scan()
            self.assertFalse(worker._channels)
            radio.state = 'active'
            worker._scan()
            channel, = worker._channels.values()
            # Send through a local socket only, including the multicast query.
            channel.link = self.awdl
            with patch.object(d.broadcom, 'registered', return_value=set()):
                channel.tick(1, True)
            self.assertEqual(d._parse(self.sink.recv(2048))[1][0][:2], (d._AWDL, 12))
            source = ('fe80::1', 5353, 0, self.awdl.index)
            channel.process(query(d._AWDL, 12), source, set(), 2)
            remote = d._Channel(self.awdl, PEER, 8771)
            channel.process(remote.announcement, source, set(), 3)
            self.assertEqual(list(channel.endpoints(4))[0][2][1], 8771)
            radio.state = 'stopping'
            worker._scan()
            self.assertFalse(worker._channels)
            self.sink.setblocking(False)
            with self.assertRaises(BlockingIOError):
                self.sink.recv(2048)

    def test_blocked_mdns_uses_only_registered_awdl_peers_and_retracts_on_eviction(self):
        addr = 'fe80::e09d:3ff:fe6c:5823'
        neighbor = f'{addr} lladdr e2:9d:03:6c:58:23 PERMANENT\n'.encode()
        rows = (neighbor + neighbor.replace(b'PERMANENT', b'FAILED').replace(b'23', b'24') +
                neighbor.replace(b'fe80:', b'2001:') + neighbor.replace(b'5823', b'5824') +
                b'fe80::1 lladdr invalid PERMANENT\n')
        radio = SimpleNamespace(state='active', external=0)
        found, lost = [], []
        browser = d.Discovery(SELF.decode(), 5555, lambda *peer: found.append(peer), lost.append,
                              lambda *_: None, radio, restricted=True)
        scope = self.awdl.index
        host = f'{addr}%{scope}'
        with patch.object(d, '_links', return_value=[self.awdl]), \
                patch.object(d.broadcom.subprocess, 'check_output', return_value=rows) as ip:
            browser._scan()
            channel, = browser._channels.values()
            self.addCleanup(channel.close)
            channel.private.close()
            channel.private = Mock()

            def step(now, refresh=False):
                channel.tick(now, refresh)
                browser._publish(now, '', refresh)

            step(1, True)
            self.assertEqual(found, [('awdl@' + host, host, 8770, True)])
            packet, target = channel.private.sendto.call_args.args
            self.assertEqual(target, (addr, 5353, 0, scope))
            self.assertEqual(d._parse(packet)[1], [(d._AWDL, 12, 0x8001)])
            def sendto(_, to):
                if to != self.awdl.group:
                    raise OSError('Neighbor disappeared')
            channel.private.sendto.side_effect = sendto
            instance = (PEER,) + d._AWDL
            channel.process(response(d._record(d._AWDL, 12, 1, 120, d._name(instance))),
                            (addr, 5353, 0, scope), set(), 1)
            step(2)
            self.assertEqual(len(found), 1)
            step(3)
            self.assertEqual(found, [found[0], found[0]])  # A waking phone can refuse the first probe.
            packet, target = channel.private.sendto.call_args.args
            self.assertIn((instance, 33, 0x8001), d._parse(packet)[1])
            remote = d._Channel(self.awdl, PEER, 8877)
            channel.process(remote.announcement, (addr, 5353, 0, scope), set(), 4)
            step(4)
            self.assertEqual(found[-1], (found[0][0], host, 8877, True))
            self.assertEqual(len(browser._visible), 1)
            step(20)
            self.assertEqual(found[-1], found[0])
            ip.return_value = b''
            lost.clear()
            step(26)
            self.assertEqual(lost, [found[0][0]])
            self.assertFalse(browser._visible)
            ip.return_value = neighbor
            self.assertFalse(d.broadcom.registered(LoopLink('awdl0', scope, IPv6Address(addr))))
            ip.side_effect = FileNotFoundError()
            step(27, True)
            self.assertFalse(browser._visible)

    def test_lan_does_not_probe_foreign_services_self_or_other_subnets(self):
        local = d._Channel(self.lan, SELF, 5555)
        remote = d._Channel(self.lan, PEER, 8888)
        source = ('192.168.1.5', 5353)
        packets = [local.announcement, d._Channel(self.awdl, PEER, 8771).announcement,
                   d._Channel(self.lan, b'example', 80).announcement]
        for packet in packets:
            local.process(packet, source, set(), 10)
        for host in ['192.168.1.2', '192.168.1.0', '192.168.1.255', '192.168.2.9', '127.0.0.1', '8.8.8.8']:
            local.process(remote.announcement, (host, 5353), set(), 10)
        local.process(remote.announcement, source, {IPv4Address(source[0])}, 10)
        local.process(remote.announcement, (source[0], 42000), set(), 10)
        self.assertEqual(list(local.endpoints(11)), [])
        local.process(remote.announcement, source, set(), 11)
        self.assertEqual(list(local.endpoints(12)), [('lan:123456abcdef', 11, (source[0], 8888, False))])
        self.assertEqual(list(local.endpoints(41)), [])

    def test_compressed_split_records_require_the_same_responder_and_live_ttls(self):
        local = d._Channel(self.lan, SELF, 5555)
        # SRV and PTR use different packets and compressed target names.
        name = (PEER.upper(),) + d._LAN
        ptr = d._record(d._LAN, 12, 1, 3, b'\x0c' + PEER + b'\xc0\x0c')
        srv = d._record(name, 33, 0x8001, 20, struct.pack('!HHH', 0, 0, 8771) + b'\x03mac\x05local\0')
        a, b = ('192.168.1.5', 5353), ('192.168.1.6', 5353)
        local.process(response(ptr), a, set(), 1)
        local.process(response(srv), b, set(), 1)
        self.assertEqual(list(local.endpoints(1)), [])
        local.tick(1, False)
        self.sink.recv(2048)  # initial announcement
        _, questions, _ = d._parse(self.sink.recv(2048))
        self.assertIn(((PEER,) + d._LAN, 33, 1), questions)
        local.process(response(srv), a, set(), 2)
        self.assertEqual(list(local.endpoints(3)), [('lan:123456abcdef', 2, (a[0], 8771, False))])
        self.assertEqual(list(local.endpoints(4)), [])
        local.process(response(ptr), b, set(), 5)
        self.assertEqual(list(local.endpoints(5)), [('lan:123456abcdef', 5, (b[0], 8771, False))])

    def test_truncation_and_pointer_cycles_do_not_publish_partial_results(self):
        local = d._Channel(self.lan, SELF, 5555)
        source = ('192.168.1.6', 5353)
        packet = d._Channel(self.lan, PEER, 8888).announcement
        for i in range(len(packet)):
            local.process(packet[:i], source, set(), 1)
        for name in [b'\xc0\x0c', b'\x01a\xc0\x0c', b'\xc0\xff', b'\x40']:
            local.process(response(name + bytes(12)), source, set(), 1)
        self.assertEqual(list(local.endpoints(2)), [])
        local.process(packet, source, set(), 3)
        self.assertEqual(list(local.endpoints(4))[0][2], (source[0], 8888, False))

    def test_query_modes_and_legacy_transaction_id(self):
        local = d._Channel(self.awdl, SELF, 5555)
        local.tick(1, False)
        self.sink.recv(2048)
        packet, sender = self.sink.recvfrom(2048)
        self.assertEqual(d._parse(packet)[1], [(d._AWDL, 12, 0x8001)])
        self.assertEqual(sender, local.sock.getsockname())
        local.tick(2, False)
        self.assertEqual(self.sink.recvfrom(2048)[1], local.private.getsockname())
        other = self.local_socket()
        pkt = query(local.host, 28, ident=27)
        local.process(pkt, ('fe80::2', 5353, 0, self.awdl.index), set(), 3)
        self.assertEqual(self.sink.recv(2048), local.announcement)
        other.sendto(pkt, local.sock.getsockname())
        packet, source = local.sock.recvfrom(2048)
        local._reply(*d._parse(packet)[:2], source, 4)
        ident, questions, records = d._parse(other.recv(2048))
        self.assertEqual((ident, questions), (27, [(local.host, 28, 1)]))
        self.assertIn((local.instance, 33, 10, local.host, 5555), records)

    def test_adapter_selection_and_override(self):
        rows = [('lo0', 1, IPv4Address('127.0.0.1'), 8), ('Wi-Fi', 3, self.lan.address, 24),
                ('owl0', 4, IPv6Address('fe80::4'), 64), ('awdl0', 5, IPv6Address('fe80::5'), 64),
                ('Special Link', 6, IPv6Address('fe80::6'), 64), ('ether', 2, IPv6Address('fe80::2'), 64)]
        api = '_windows_addresses' if os.name == 'nt' else '_unix_addresses'
        with patch.object(d, api, lambda: rows), patch.dict(os.environ, NANODROP_AWDL=''):
            self.assertEqual(d.lan_addresses(), ['192.168.1.2'])
            self.assertEqual([link.name for link in d._links()], ['Wi-Fi', 'awdl0'])
            rows.pop(3)
            self.assertEqual(d._links()[-1].name, 'owl0')
            os.environ['NANODROP_AWDL'] = 'special link'
            self.assertEqual(d._links()[-1].index, 6)
            os.environ['NANODROP_AWDL'] = 'absent'
            self.assertEqual([link.name for link in d._links()], ['Wi-Fi'])

    def test_worker_finds_peer_and_retracts_it_when_interface_disappears(self):
        # Every socket is bound to loopback, and all group sends go to one local test socket.
        links = []
        lan = LoopLink('test0', self.lan.index, IPv4Address('127.0.0.2'), IPv4Network('127.0.0.0/8'))
        status, found, lost = Queue(), Queue(), Queue()
        worker = d.Discovery(SELF.decode(), 5555, lambda *args: found.put(args), lost.put,
                             lambda *args: status.put(args))
        with patch.object(d, '_links', lambda **kwargs: list(links)), patch.object(d, '_PORT', self.lan.index), \
                patch.dict(os.environ, NANODROP_AWDL=''):
            worker.start()
            try:
                self.assertEqual(status.get(timeout=2)[:2], (False, ''))
                links.append(lan)
                worker.refresh()
                self.assertEqual(status.get(timeout=2), (True, '', ''))
                packet, target = self.sink.recvfrom(2048)
                self.assertIn(b'_nanodrop', packet)
                self.assertEqual(d._parse(self.sink.recv(2048))[1], [(d._LAN, 12, 1)])
                remote = d._Channel(lan, PEER, 8888)
                self.sink.sendto(remote.announcement, target)
                self.assertEqual(found.get(timeout=2), ('lan:123456abcdef', '127.0.0.1', 8888, False))
                links.clear()
                worker.refresh()
                self.assertEqual(status.get(timeout=2)[:2], (False, ''))
                self.assertEqual(lost.get(timeout=2), 'lan:123456abcdef')
                self.assertTrue(all(record[2] == 0 for record in d._parse(self.sink.recv(2048))[2]))
            finally:
                worker.close()
