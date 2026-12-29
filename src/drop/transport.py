"""AirDrop plist exchange, consent and uploads over TLS."""
import datetime
import hashlib
import http.client
import ipaddress
import json
import plistlib
import re
import socket
import ssl
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import archive

MAX_PLIST = 2 << 20
MODEL = 'MacBookPro18,3'


def server_context():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'AirDrop receiver')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=365))
            .sign(key, hashes.SHA256()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    client = client_context()
    with tempfile.TemporaryDirectory() as tmp:
        pem = Path(tmp) / 'identity.pem'
        pem.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()) +
                        cert.public_bytes(serialization.Encoding.PEM))
        ctx.load_cert_chain(pem)
        client.load_cert_chain(pem)
    return ctx, client, cert.fingerprint(hashes.SHA256()).hex()


def client_context():
    # Everyone peers use self-signed identities. Pin the exact leaf seen on
    # /Discover before transmitting even the names of the selected files.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def connect(host, port, context=None):
    ipaddress.ip_address(host.split('%')[0])
    conn = http.client.HTTPSConnection(host, port, timeout=5, context=context or client_context())
    conn.connect()
    return conn, hashlib.sha256(conn.sock.getpeercert(True)).hexdigest()


def post(conn, path, body):
    conn.request('POST', path, plistlib.dumps(body, fmt=plistlib.FMT_BINARY), {
        'Content-Type': 'application/octet-stream', 'User-Agent': 'AirDrop/1.0',
        'Connection': 'keep-alive'})
    response = conn.getresponse()
    if response.status in (401, 403):
        raise PermissionError('Declined by the other device')
    if response.status != 200:
        raise ValueError(f'{path} returned HTTP {response.status}')
    data = response.read(MAX_PLIST + 1)
    if len(data) > MAX_PLIST:
        raise ValueError('Oversized reply')
    return data


def _identify(conn, profile, apple=True):
    data = {'DeviceSupportFlags': 111611} if apple else {}
    if profile:
        profile.check()
        leaf = conn.sock.getpeercert(True)
        data['SenderRecordData'] = profile.blob
    info = decode(post(conn, '/Discover', data))
    if profile:
        profile.authorize(leaf, info.get('ReceiverRecordData'))
    return info


def discover(host, port, context=None, profile=None):
    conn, fingerprint = connect(host, port, profile.client if profile else context)
    try:
        info = _identify(conn, profile, bool(context or profile))
        if (context or profile) and not info.get('ReceiverComputerName'):
            return f'AirDrop device · {fingerprint[:6].upper()}', fingerprint
        return label(info['ReceiverComputerName']), fingerprint
    finally:
        conn.close()


def label(value):
    if not isinstance(value, str):
        raise ValueError('Invalid device name')
    return ''.join(c for c in value if c.isprintable()).strip()[:52] or 'Unknown device'


def decode(data):
    try:
        result = plistlib.loads(data)
    except (plistlib.InvalidFileException, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError('Invalid AirDrop response') from exc
    if not isinstance(result, dict):
        raise ValueError('Expected a property list')
    return result


def offer(identity, name, paths):
    files = []
    types = {'.png': 'public.png', '.jpg': 'public.jpeg', '.jpeg': 'public.jpeg',
             '.heic': 'public.heic', '.pdf': 'com.adobe.pdf', '.mp4': 'public.mpeg-4',
             '.mov': 'com.apple.quicktime-movie', '.txt': 'public.plain-text'}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError('Choose regular files only')
        files.append(dict(FileName=path.name, FileBomPath='./' + path.name,
                          FileSize=path.stat().st_size, FileIsDirectory=False,
                          FileType=types.get(path.suffix.lower(), 'public.data'),
                          ConvertMediaFormats=False, ShouldConvertMediaFormats=False))
    return dict(TransferID={'id': str(uuid.uuid4()).upper()}, TransferType={'files': {}},
                SenderID=identity, SenderComputerName=name, SenderModelName=MODEL,
                BundleID='com.apple.finder', Items=[], Files=files, ConvertMediaFormats=False)


def send(peer, paths, body, job):
    profile = job.profile if job else None

    def pinned_connection():
        context = profile.client if profile else job.engine.server.client_context if peer.get('awdl') else None
        conn, fingerprint = connect(peer['host'], peer['port'], context)
        if fingerprint != peer['fingerprint']:
            conn.close()
            raise ValueError('Device identity changed. Refresh and verify its code.')
        job.attach(conn.sock)
        return conn

    conn = pinned_connection()
    try:
        if profile:
            # Recheck membership before disclosing file names, even for a cached device.
            _identify(conn, profile)
            # sharingd can retire the discovery handler while leaving TCP open.
            # Keep Ask and Upload together on a fresh, equally pinned session.
            conn.close()
            conn = pinned_connection()
            profile.check()
            body['SenderRecordData'] = profile.blob
        conn.sock.settimeout(95)
        post(conn, '/Ask', body)
        if profile:
            profile.check()
        if conn.sock is None:
            conn = pinned_connection()
        conn.sock.settimeout(45)
        job.progress(0)
        headers = {'Content-Type': 'application/x-dvzip', 'User-Agent': 'AirDrop/1.0',
                   'TotalBytes': str(job.total), 'TransferID': body['TransferID']['id'],
                   'Connection': 'keep-alive', 'Transfer-Encoding': 'chunked'}
        conn.request('POST', '/Upload', archive.pack(paths, job.entries, job.progress),
                     headers, encode_chunked=True)
        if conn.getresponse().status != 200:
            raise ValueError('The receiver could not save the files')
    finally:
        conn.close()


class Server(ThreadingHTTPServer):
    request_queue_size = 16

    def __init__(self, engine, loopback=False, awdl=None):
        self.engine = engine
        self.slots = threading.BoundedSemaphore(16)
        self.awdl = awdl
        if awdl:
            self.context = engine.server.context
            self.address_family = socket.AF_INET6
        else:
            self.context, self.client_context, self.fingerprint = server_context()
            if not loopback and socket.has_dualstack_ipv6():
                self.address_family = socket.AF_INET6
        super().__init__(awdl or ('127.0.0.1' if loopback else '', 0), Handler)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, int(bool(self.awdl)))
        # Avoid HTTPServer's reverse DNS lookup on startup.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address[:2]

    def verify_request(self, request, address):
        ip = ipaddress.ip_address(address[0])
        ip = getattr(ip, 'ipv4_mapped', None) or ip
        return (ip.is_private or ip.is_link_local) and self.slots.acquire(False)

    def process_request_thread(self, request, address):
        try:
            request.settimeout(6)
            with self.engine.lock:
                profile = self.engine.profile
                if self.engine.restricted and (not profile or not self.engine.visible):
                    return
            if profile:
                # Never expose the Apple identity on the ordinary LAN listener.
                if not self.awdl and not self.engine.loopback:
                    local = request.getsockname()
                    if len(local) != 4 or not ipaddress.ip_address(local[0]).is_link_local or not self.engine.awdl:
                        return
                    if local[3] != socket.if_nametoindex(self.engine.awdl):
                        return
                profile.check()
            context = profile.server if profile else self.context
            with context.wrap_socket(request, server_side=True) as secure:
                secure.settimeout(30)
                self.finish_request(secure, address)
        except (OSError, ValueError, http.client.HTTPException):
            pass  # Discovery clients routinely disconnect after a probe.
        finally:
            self.shutdown_request(request)
            self.slots.release()


def chunks(stream, headers):
    encoding = headers.get('Transfer-Encoding', '').lower()
    length = headers.get('Content-Length')
    if encoding and (length is not None or encoding != 'chunked'):
        raise ValueError('Invalid body framing')
    if not encoding and (not length or not length.isdecimal()):
        raise ValueError('Missing length')
    while True:
        if encoding:
            line = stream.readline(32)
            if not re.fullmatch(rb'[0-9a-fA-F]{1,16}\r\n', line):
                raise ValueError('Invalid chunk')
            size = int(line, 16)
        else:
            size = int(length)
        left = size
        while left:
            block = stream.read(min(131072, left))
            if not block:
                raise ValueError('Truncated upload')
            left -= len(block)
            yield block
        if encoding and stream.read(2) != b'\r\n':
            raise ValueError('Missing chunk delimiter')
        if not encoding or size == 0:
            return


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    job = None
    transfer_id = ''

    def log_message(self, *args):
        pass

    def json_reply(self, status, value):
        self.reply(status, json.dumps(value).encode(), 'application/json')

    def reply(self, status, data=b'', content_type='application/octet-stream'):
        if status != 200:
            self.close_connection = True
        self.send_response_only(status)
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        if status >= 400:
            # An upload can already be in flight. Closing with unread TCP data
            # can reset the connection before the client sees the rejection.
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(0.25)
            try:
                self.connection.recv(65536)
            except OSError:
                pass

    def do_HEAD(self):
        self.reply(200)

    def do_GET(self):
        if self.path.startswith('/api/localsend/v2/'):
            return self.do_POST()
        self.reply(200, b'\n')

    def do_POST(self):
        engine = self.server.engine
        profile = engine.profile
        if engine.restricted and (not profile or self.connection.context is not profile.server):
            return self.reply(403)
        if not engine.visible or (self.server.awdl and engine.radio.state != 'active' and not self.job):
            return self.reply(403)
        try:
            if self.path.startswith('/api/localsend/v2/'):
                mobile = engine.mobile
                if self.server.awdl or not mobile or self.job:
                    return self.reply(404)
                return mobile.handle(self)
            if self.path == '/Upload':
                return self.upload(engine)
            if self.path not in ('/Ask', '/Discover') or self.job:
                return self.reply(400)
            buf = bytearray()
            for block in chunks(self.rfile, self.headers):
                if len(buf) + len(block) > MAX_PLIST:
                    return self.reply(413)
                buf.extend(block)
            info = dict(ReceiverComputerName=engine.name, ReceiverModelName=MODEL)
            if profile or self.path == '/Ask':
                body = decode(bytes(buf))
            own_device = False
            if profile:
                try:
                    own_device = profile.authorize(self.connection.getpeercert(True), body.get('SenderRecordData'),
                                                   incoming=True)
                except (ValueError, OSError):
                    return self.reply(401)
                info['ReceiverRecordData'] = profile.blob
            if self.path == '/Discover':
                info['StatusCode'] = 100
            else:
                tid = body.get('TransferID', '')
                self.transfer_id = tid.get('id', '') if isinstance(tid, dict) else tid
                if not isinstance(self.transfer_id, str):
                    return self.reply(400)
                entries = archive.validate(body.get('Files'))
                sender = label(body.get('SenderComputerName', 'Unknown device'))
                self.job = engine.ask(sender, self.client_address[0], entries, self.connection,
                                      profile=profile, own_device=own_device)
                if self.job is None:
                    return self.reply(401)
            self.reply(200, plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        except (ValueError, TypeError, KeyError, OSError) as exc:
            if self.job:
                engine.finish(self.job, 'error', str(exc))
            self.reply(400)

    def upload(self, engine):
        # Approval belongs exclusively to this TLS connection and one manifest.
        if not self.job or self.headers.get('TransferID', self.transfer_id) != self.transfer_id:
            return self.reply(401)
        if self.headers.get_content_type() not in ('application/x-dvzip', 'application/x-cpio'):
            return self.reply(415)
        job = self.job
        if job.profile:
            job.profile.check()
        job.progress(0)
        engine.directory.mkdir(parents=True, exist_ok=True)
        paths = archive.unpack(chunks(self.rfile, self.headers), job.entries,
                               engine.directory, job.progress)
        self.job = None
        engine.finish(job, 'received', paths[0].name)
        self.reply(200)

    def finish(self):
        if self.job:
            self.server.engine.finish(self.job, 'error', 'Transfer interrupted. Try again.')
        super().finish()
