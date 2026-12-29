"""LocalSend v2 HTTPS for phones on ordinary Wi-Fi, explicitly enabled per session."""
import http.client
import ipaddress
import json
import mimetypes
import os
import platform
import secrets
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import archive
import discovery
import transport

API = '/api/localsend/v2/'
GROUP = ('224.0.0.167', 53317)


def local(host):
    ip = ipaddress.ip_address(host)
    return ip.version == 4 and ip.is_private and not ip.is_unspecified


def parse(data):
    try:
        result = json.loads(data)
    except RecursionError as exc:
        raise ValueError('Invalid LocalSend message') from exc
    if not isinstance(result, dict):
        raise ValueError('Expected a LocalSend object')
    return result


class Mobile:
    def __init__(self, engine):
        self.engine = engine
        self.stop = threading.Event()
        self.refresh = threading.Event()
        self.thread = None
        self.session = None
        self.writing = threading.Lock()
        self.info = dict(alias=engine.name, version='2.1', deviceModel=platform.system(),
                         deviceType='desktop', fingerprint=engine.server.fingerprint.upper(),
                         port=engine.server.server_port, protocol='https', download=False)

    def start(self):
        if self.engine.loopback:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, 'SO_REUSEPORT'):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(('', GROUP[1]))
            sock.settimeout(0.4)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
            self.thread = threading.Thread(target=self.listen, args=(sock,), daemon=True)
            self.thread.start()
        except OSError:
            sock.close()
            raise

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
        self.cancel_pending()
        with self.engine.lock:
            for key in list(self.engine.peers):
                if key.startswith('mobile:'):
                    self.engine.peers.pop(key)

    def listen(self, sock):
        joined = set()
        announce_at = reply_at = 0
        with sock:
            while not self.stop.is_set():
                now = time.monotonic()
                if self.refresh.is_set() or now >= announce_at:
                    self.refresh.clear()
                    announce_at = now + 10
                    current = set(discovery.lan_addresses())
                    for ip in current - joined:
                        try:
                            group = socket.inet_aton(GROUP[0]) + socket.inet_aton(ip)
                            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
                            joined.add(ip)
                        except OSError:
                            continue
                    joined.intersection_update(current)
                    self.announce(sock, joined, True)
                    with self.engine.lock:
                        stale = [k for k, v in self.engine.peers.items() if v.get('expires', now + 1) < now]
                        for key in stale:
                            self.engine.lost(key)
                try:
                    data, source = sock.recvfrom(8192)
                    info = parse(data)
                    if self.remember(info, source[0]) and info.get('announce') and now >= reply_at:
                        self.announce(sock, joined, False)
                        reply_at = now + 1
                except (TimeoutError, ValueError):
                    continue
                except OSError:
                    self.stop.wait(0.4)

    def announce(self, sock, addresses, looking):
        packet = json.dumps(dict(self.info, announce=looking)).encode()
        for ip in addresses:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                sock.sendto(packet, GROUP)
            except OSError:
                continue

    def remember(self, info, host):
        fp = info.get('fingerprint')
        port = info.get('port', GROUP[1])
        if (not local(host) or info.get('protocol', 'https') != 'https' or type(port) is not int
                or not 0 < port < 65536 or not isinstance(fp, str) or len(fp) != 64
                or fp.lower() == self.engine.server.fingerprint or not all(c in '0123456789abcdefABCDEF' for c in fp)):
            return False
        name = transport.label(info.get('alias', 'LocalSend'))
        key = 'mobile:' + fp.lower()
        with self.engine.lock:
            if self.stop.is_set() or not self.engine.visible:
                return False
            previous = self.engine.peers.get(key)
            if previous and (previous['host'], previous['port'], previous['name']) == (host, port, name):
                previous['expires'] = time.monotonic() + 40
            elif previous or len(self.engine.peers) < 32:
                self.engine.peers[key] = dict(name=name, key=secrets.token_hex(8), fingerprint=fp.lower(),
                                              host=host, port=port, mobile=True, awdl=False, code='',
                                              expires=time.monotonic() + 40)
                self.engine.emit()
        return True

    def handle(self, handler):
        target = urlsplit(handler.path)
        action = target.path[len(API):]
        host = handler.client_address[0].removeprefix('::ffff:')
        if self.stop.is_set() or not local(host):
            return handler.reply(403)
        if handler.command == 'GET' and action == 'info':
            return handler.json_reply(200, self.info)
        if handler.command != 'POST':
            return handler.reply(404)
        if action in ('register', 'prepare-upload'):
            data = bytearray()
            for chunk in transport.chunks(handler.rfile, handler.headers):
                if len(data) + len(chunk) > transport.MAX_PLIST:
                    return handler.reply(413)
                data.extend(chunk)
            info = parse(data)
            if action == 'register':
                self.remember(info, host)
                return handler.json_reply(200, self.info)
            return self.prepare(handler, host, info)
        query = parse_qs(target.query, max_num_fields=8)
        sid = query.get('sessionId', [''])[0]
        session = self.session
        if not session or session['sid'] != sid or session['host'] != host:
            return handler.reply(403)
        if action == 'cancel':
            session['job'].cancel()
            self.cancel_pending()
            handler.close_connection = True
            return handler.json_reply(200, {})
        if action == 'upload':
            file_id = query.get('fileId', [''])[0]
            token = query.get('token', [''])[0]
            return self.upload(handler, session, file_id, token)
        handler.reply(404)

    def prepare(self, handler, host, info):
        files = info.get('files')
        if not isinstance(files, dict) or not isinstance(info.get('info'), dict):
            return handler.reply(400)
        entries = []
        for key, file in files.items():
            if not key or not isinstance(file, dict) or file.get('id', key) != key:
                return handler.reply(400)
            entries.append(dict(FileName=file.get('fileName'), FileSize=file.get('size')))
        entries = archive.validate(entries)
        name = transport.label(info['info'].get('alias', 'LocalSend'))
        job = self.engine.ask(name, host, entries, handler.connection, self)
        if not job:
            return handler.reply(403)
        with self.writing:
            try:
                self.engine.directory.mkdir(parents=True, exist_ok=True)
                stage = tempfile.TemporaryDirectory(prefix='.nanodrop-', dir=self.engine.directory)
                tokens = {key: secrets.token_hex(24) for key in files}
                sid = secrets.token_hex(24)
                self.session = dict(job=job, sid=sid, host=host, stage=stage, tokens=tokens,
                                    pending=dict(zip(files, entries)), done=0, saved=[])
                self.arm_timer()
                handler.json_reply(200, dict(sessionId=sid, files=tokens))
            except OSError as exc:
                if self.session:
                    self.end('error', str(exc))
                else:
                    self.engine.finish(job, 'error', str(exc))
                raise

    def arm_timer(self):
        session = self.session

        def expire():
            with self.writing:
                if self.session is session and session['timer'] is timer:
                    self.end('expired', '')

        session['timer'] = timer = threading.Timer(75, expire)
        timer.daemon = True
        timer.start()

    def cancel_pending(self):
        if self.writing.acquire(False):
            try:
                if self.session and self.session['job'].cancelled.is_set():
                    self.end('cancelled', '')
            finally:
                self.writing.release()

    def end(self, phase, detail):
        session, self.session = self.session, None
        session['timer'].cancel()
        session['stage'].cleanup()
        self.engine.finish(session['job'], phase, detail)

    def upload(self, handler, session, key, token):
        with self.writing:
            if self.session is not session or key not in session['pending'] or token != session['tokens'][key]:
                return handler.reply(403)
            session['timer'].cancel()
            name, size = session['pending'].pop(key)
            path = Path(session['stage'].name) / name
            job = session['job']
            try:
                job.attach(handler.connection)
                received = 0
                with path.open('xb') as out:
                    for part in transport.chunks(handler.rfile, handler.headers):
                        received += len(part)
                        if received > size:
                            raise ValueError('File exceeds the approved size')
                        out.write(part)
                        job.progress(session['done'] + received)
                if received != size:
                    raise ValueError('Incomplete upload')
                session['done'] += received
                session['saved'].append(path)
                job.progress(session['done'])
                if session['pending']:
                    self.arm_timer()
                else:
                    saved = archive.publish(session['saved'], self.engine.directory)
                    self.end('received', saved[0].name)
            except (ValueError, OSError) as exc:
                self.end('error', str(exc))
                raise
            handler.json_reply(200, {})

    def send(self, peer, paths, job):
        def call(action, data, headers, attach=True):
            conn, fp = transport.connect(peer['host'], peer['port'], self.engine.server.client_context)
            try:
                if fp != peer['fingerprint']:
                    raise ValueError('LocalSend identity changed. Refresh and try again.')
                if attach:
                    job.attach(conn.sock)
                conn.sock.settimeout(95 if attach else 3)
                conn.request('POST', API + action, data, headers)
                response = conn.getresponse()
                if response.status == 403:
                    raise PermissionError('Declined by the other device')
                if response.status == 401:
                    raise ValueError('Disable the LocalSend PIN on the receiver to continue.')
                if response.status not in (200, 204):
                    raise ValueError(f'LocalSend returned HTTP {response.status}')
                return response.read(transport.MAX_PLIST + 1)
            finally:
                conn.close()

        files = {str(i): dict(id=str(i), fileName=name, size=size,
                              fileType=mimetypes.guess_type(name)[0] or 'application/octet-stream')
                 for i, (name, size) in enumerate(job.entries)}
        body = json.dumps(dict(info=self.info, files=files)).encode()
        reply = call('prepare-upload', body, {'Content-Type': 'application/json'})
        if not reply and not job.total:
            return
        accepted = parse(reply)
        sid = accepted.get('sessionId')
        if not isinstance(sid, str) or not sid:
            raise ValueError('Missing LocalSend session')
        try:
            tokens = accepted.get('files')
            if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) for k in files):
                raise ValueError('The receiver did not accept all files')
            job.progress(0)
            done = 0
            for key, path in zip(files, paths):
                size = files[key]['size']
                query = urlencode(dict(sessionId=sid, fileId=key, token=tokens[key]))
                with open(path, 'rb', opener=archive.open_source) as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                        raise ValueError('Source file changed')

                    def parts():
                        left = size
                        while left:
                            part = source.read(min(131072, left))
                            if not part:
                                raise ValueError('Source file truncated')
                            yield part
                            left -= len(part)
                            job.progress(done + size - left)

                    call('upload?' + query, parts(), {'Content-Type': 'application/octet-stream',
                                                      'Content-Length': str(size)})
                done += size
        except (OSError, ValueError, http.client.HTTPException):
            try:
                call('cancel?' + urlencode(dict(sessionId=sid)), b'', {}, False)
            except (OSError, ValueError, http.client.HTTPException):
                pass
            raise
