"""AirDrop Contacts Only, using a local Apple-issued identity, never an account password."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import ssl
import subprocess
import sys
import tempfile
import time

import receiving

# Apple's Application Integration CA issues the TLS identities. Integration 2
# signs the validation records. Neither CA is added to the OS trust store.
IDENTITY_CA = Path(__file__).with_name('apple-aai-ca.pem')
RECORD_CA = Path(__file__).with_name('apple-aai2-ca.pem')
PREFIX = 'com.apple.idms.appleid.prd.'
MAX_RECORD = 256 * 1024


def _read(path, limit=MAX_RECORD):
    with path.open('rb') as src:
        data = src.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Identity or contact file is too large.')
    return data


def _cn(cert):
    from cryptography.x509.oid import NameOID
    names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(names) != 1:
        raise ValueError('Invalid Apple certificate name.')
    return names[0].value


def _account(cert):
    name = _cn(cert)
    if not name.startswith(PREFIX) or not name[len(PREFIX):].strip():
        raise ValueError('Expected an Apple ID AirDrop certificate.')
    return name[len(PREFIX):]


def _hash(value):
    if isinstance(value, bytes) and len(value) == 32:
        return value
    if isinstance(value, str) and re.fullmatch('[0-9a-fA-F]{64}', value):
        return bytes.fromhex(value)
    raise ValueError('Invalid contact hash.')


@dataclass(frozen=True)
class Record:
    account: str
    emails: tuple
    phones: tuple
    expires: float

    def prefixes(self):
        # Give the receiver up to four identifiers to match, with the primary
        # email and phone in the first two slots of the Apple advertisement.
        slots = (self.emails[:1], self.phones[:1], self.emails[1:2], self.emails[2:3])
        spare = iter(self.emails[3:] + self.phones[1:])
        return b''.join((slot[0] if slot else next(spare, bytes(2)))[:2] for slot in slots)


def verify_record(blob, account):
    from cryptography import x509
    if not isinstance(blob, bytes) or not 0 < len(blob) <= MAX_RECORD:
        raise ValueError('Missing or oversized Apple validation record.')
    with tempfile.TemporaryDirectory() as tmp:
        signer = Path(tmp) / 'signer.pem'
        try:
            result = subprocess.run(['openssl', 'cms', '-verify', '-binary', '-inform', 'DER',
                                     '-CAfile', str(RECORD_CA), '-no-CApath', '-no-CAstore', '-partial_chain',
                                     '-purpose', 'any', '-signer', str(signer)], input=blob, timeout=4,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError('Contacts Only requires the OpenSSL 3 or newer command-line tools.') from exc
        if result.returncode:
            raise ValueError('Apple validation record signature could not be verified.')
        signers = x509.load_pem_x509_certificates(_read(signer))
        if len(signers) != 1 or not re.fullmatch(r'AppleIDValidationRecordSigning[0-9]+', _cn(signers[0])):
            raise ValueError('Unexpected validation record signer.')
    try:
        body = plistlib.loads(result.stdout)
        if not isinstance(body, dict) or body.get('altDsID') != account:
            raise ValueError('Apple validation record does not match the TLS identity.')
        start = body['ValidAsOf'].replace(tzinfo=timezone.utc).timestamp()
        lifetime = float(body['SuggestValidDuration'])
        emails = tuple(map(_hash, body.get('ValidatedEmailHashes', [])))
        phones = tuple(map(_hash, body.get('ValidatedPhoneHashes', [])))
    except (KeyError, AttributeError, TypeError, OverflowError, RecursionError, plistlib.InvalidFileException) as exc:
        raise ValueError('Invalid Apple validation record.') from exc
    if not math.isfinite(lifetime) or not start <= time.time() < start + lifetime:
        raise ValueError('Apple validation record expired or not yet valid. Renew it and reload.')
    return Record(account, emails, phones, start + lifetime)


def vcard(path):
    hashes = card_hashes(_read(path, 8 << 20).decode('utf-8-sig'))
    if not hashes:
        raise ValueError('Choose a UTF-8 vCard with email addresses or international numbers starting with +.')
    return hashes


def card_hashes(text):
    # Only unambiguous international phone numbers are matched. Never guess a country code.
    values = set()
    inside = False
    for line in re.sub(r'\r?\n[ \t]', '', text).splitlines():
        key, _, raw = line.partition(':')
        field = key.split(';')[0].rsplit('.', 1)[-1].upper()
        raw = raw.strip()
        if field in ('BEGIN', 'END') and raw.upper() == 'VCARD':
            inside = field == 'BEGIN'
        elif inside and field == 'EMAIL':
            email = re.sub('^mailto:', '', raw, flags=re.I)
            if re.fullmatch(r'[^\s@]+@[^\s@]+', email):
                values.update((email, email.lower()))
        elif inside and field == 'TEL':
            number = re.sub('^tel:', '', raw.split(';')[0], flags=re.I)
            number = re.sub(r'[ ().-]', '', number)
            if re.fullmatch(r'\+[1-9][0-9]{6,14}', number):
                values.update((number, number[1:]))
    return {hashlib.sha256(value.encode()).digest() for value in values}


@contextmanager
def _key_file():
    # On Asahi, load the PEM directly from anonymous memory via /proc.
    if hasattr(os, 'memfd_create') and Path('/proc/self/fd').is_dir():
        with os.fdopen(os.memfd_create('nanodrop-tls'), 'wb') as out:
            yield out, Path('/proc/self/fd') / str(out.fileno())
    else:
        with tempfile.TemporaryDirectory() as tmp:
            pem = Path(tmp) / 'tls.pem'
            with pem.open('xb') as out:
                pem.chmod(0o600)
                yield out, pem

def _credentials(folder):
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization as fmt
    if os.path.lexists(folder / 'key.cng-tpm-v1'):
        raise ValueError('A Windows TPM identity cannot be imported as a software key.')
    if (folder / 'certificate.der').exists():
        cert = x509.load_der_x509_certificate(_read(folder / 'certificate.der'))
        key_path, load = folder / 'key.pk8.der', fmt.load_der_private_key
    else:
        cert = x509.load_pem_x509_certificate(_read(folder / 'certificate.pem'))
        key_path, load = folder / 'key.pem', fmt.load_pem_private_key
    if os.name == 'posix' and (key_path.stat().st_uid != os.getuid() or key_path.stat().st_mode & 0o077):
        raise ValueError('Your private key must belong to you and be readable only by you (mode 600).')
    issuer = x509.load_pem_x509_certificate(IDENTITY_CA.read_bytes())
    try:
        cert.verify_directly_issued_by(issuer)
        key = load(_read(key_path), password=None)
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError) as exc:
        raise ValueError('Check the Apple certificate and matching unencrypted private key.') from exc
    now = datetime.now(timezone.utc)
    for item in (cert, issuer):
        if not item.not_valid_before_utc <= now < item.not_valid_after_utc:
            raise ValueError('Apple certificate expired or not yet valid. Renew it and reload.')
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname = False
    with _key_file() as (out, pem):
        out.write(key.private_bytes(fmt.Encoding.PEM, fmt.PrivateFormat.PKCS8, fmt.NoEncryption()))
        out.write(cert.public_bytes(fmt.Encoding.PEM))
        out.write(issuer.public_bytes(fmt.Encoding.PEM))
        out.flush()
        for ctx in (server, client):
            ctx.load_cert_chain(pem)
            ctx.load_verify_locations(cafile=str(IDENTITY_CA))
            ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            ctx.verify_mode = ssl.CERT_REQUIRED
    return cert, issuer, key_path, server, client


def _stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


class Identity:
    auto_accept = False
    keep_airdrop = False
    other_accounts = False

    def __init__(self, folder, card=None, cloud=None):
        from cryptography.hazmat.primitives import hashes
        self.folder, self.card = folder, card
        self.invalidated = None
        cert, issuer, key, self.server, self.client = _credentials(folder)
        self.fingerprint = cert.fingerprint(hashes.SHA256()).hex()
        self.blob = _read(folder / 'validation_record.cms')
        self.record = verify_record(self.blob, _account(cert))
        self.expires = min(self.record.expires, cert.not_valid_after_utc.timestamp(), issuer.not_valid_after_utc.timestamp())
        paths = [key, folder / ('certificate.der' if key.suffix == '.der' else 'certificate.pem'),
                 folder / 'validation_record.cms']
        self.known = set()
        self.icloud = bool(cloud)
        if cloud is not None:
            # Clearing iCloud must not restore a different list from the identity folder.
            self.known = {_hash(value) for value in cloud}
        elif card:
            paths.append(card)
            self.known = vcard(card)
        elif (folder / 'contact_hashes.txt').exists():
            path = folder / 'contact_hashes.txt'
            paths.append(path)
            self.known = {_hash(line.strip()) for line in _read(path, 8 << 20).decode().splitlines() if line.strip()}
        self.files = {path: _stamp(path) for path in paths}

    def check(self):
        try:
            if time.time() < self.expires and all(_stamp(p) == stamp for p, stamp in self.files.items()):
                return
        except OSError:
            pass
        if self.invalidated:
            self.invalidated(self)
        raise ValueError('Apple identity or contacts changed or expired. Reload before sharing.')

    def authorize(self, der, blob, *, incoming=False):
        # TLS has already verified the peer chain and possession of the matching key.
        from cryptography import x509
        self.check()
        peer = verify_record(blob, _account(x509.load_der_x509_certificate(der)))
        if peer.account != self.record.account and self.known.isdisjoint(peer.emails + peer.phones):
            if not incoming or not self.other_accounts:
                raise PermissionError('This Apple account is not in your contacts.')
        self.check()
        return peer.account == self.record.account


def settings():
    if sys.platform == 'win32':
        base = Path(os.environ['LOCALAPPDATA'])
    elif sys.platform == 'darwin':
        base = Path.home() / 'Library/Application Support'
    else:
        base = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return base / 'nanodrop' / 'contacts.json'


def save(path, folder, card, cloud=None):
    # Never persist the account, password, raw address book or identity key.
    data = dict(folder=str(folder), card=str(card) if card else '')
    if cloud is not None:
        data['icloud'] = [value.hex() for value in cloud]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w') as out:
        json.dump(data, out)
    try:
        os.replace(out.name, path)
    finally:
        Path(out.name).unlink(missing_ok=True)


def load(path):
    from cryptography import x509
    data = json.loads(_read(path, 8 << 20))
    if not isinstance(data, dict) or not isinstance(data.get('folder'), str) or not Path(data['folder']).is_absolute():
        raise ValueError('Invalid Contacts Only settings. Select your identity again.')
    if not isinstance(data.get('card', ''), str):
        raise ValueError('Invalid vCard settings. Select your identity again.')
    if not hasattr(x509.Certificate, 'not_valid_after_utc'):
        raise ValueError('Contacts Only requires Python cryptography 42 or newer.')
    if 'icloud' in data and not isinstance(data['icloud'], list):
        raise ValueError('Invalid iCloud contacts. Select your identity again.')
    identity = Identity(Path(data['folder']), Path(data['card']) if data.get('card') else None, data.get('icloud'))
    identity.files[path] = _stamp(path)
    receiving.load(path, identity)
    return identity
