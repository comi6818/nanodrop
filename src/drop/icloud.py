"""One-shot iCloud Contacts import. This does not issue an AirDrop identity."""
from base64 import b64encode
from http.client import HTTPSConnection, HTTPException
import re
import threading
import time
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

import contacts

DAV = '{DAV:}'
CARD = '{urn:ietf:params:xml:ns:carddav}'
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"'
LIMIT = 16 << 20


class SignInError(ValueError):
    pass


def _url(base, href):
    # A DAV href can be absolute. Never forward Basic auth to arbitrary origins.
    url = urljoin(base, href)
    parts = urlsplit(url)
    if parts.scheme != 'https' or not re.fullmatch(r'(?:p[0-9]+-)?contacts\.icloud\.com(?:\.cn)?(?::443)?', parts.netloc):
        raise SignInError('Unexpected iCloud Contacts address. Sign-in stopped.')
    return url


class CardDAV:
    def __init__(self, email, password, china, cancel):
        email, password = email.strip(), password.strip()
        if not re.fullmatch(r'[^\s@:]+@[^\s@:]+', email) or len(email) > 254:
            raise SignInError('Enter your Apple ID email address.')
        if not re.fullmatch(r'[a-z]{4}(?:-[a-z]{4}){3}', password):
            raise SignInError('Use an app-specific password in the format xxxx-xxxx-xxxx-xxxx.')
        self.root = 'https://contacts.icloud.com.cn/' if china else 'https://contacts.icloud.com/'
        self.auth = 'Basic ' + b64encode(f'{email}:{password}'.encode()).decode('ascii')
        self.cancel = cancel
        self.deadline = time.monotonic() + 60
        self.remaining = LIMIT

    def request(self, url, prop, depth=0, report=False):
        method = 'REPORT' if report else 'PROPFIND'
        tag = 'c:addressbook-query' if report else 'd:propfind'
        body = f'<{tag} {NS}><d:prop>{prop}</d:prop></{tag}>'.encode()
        headers = {'Authorization': self.auth, 'Content-Type': 'application/xml; charset=utf-8',
                   'Depth': str(depth), 'User-Agent': 'Nanodrop/1.0'}
        for _ in range(5):
            remaining = self.deadline - time.monotonic()
            if self.cancel.is_set() or remaining <= 0:
                raise SignInError('iCloud sign-in cancelled or timed out.')
            parts = urlsplit(url)
            conn = HTTPSConnection(parts.hostname, timeout=min(12, remaining))
            try:
                conn.request(method, parts.path or '/', body, headers)
                response = conn.getresponse()
                if response.status in (301, 302, 307, 308) and response.getheader('Location'):
                    url = _url(url, response.getheader('Location'))
                    continue
                if response.status in (401, 403):
                    raise SignInError('iCloud refused access. Check the account, region and app-specific password.')
                if response.status != 207:
                    raise SignInError(f'iCloud Contacts returned HTTP {response.status}. Try again later.')
                data = response.read(self.remaining + 1)
            finally:
                conn.close()
            self.remaining -= len(data)
            if self.remaining < 0:
                raise SignInError('Address book too large. Import a smaller vCard instead.')
            if b'<!DOCTYPE' in data or b'\0' in data:
                raise SignInError('Unexpected iCloud response format.')
            root = ET.fromstring(data)
            if root.tag != DAV + 'multistatus':
                raise SignInError('Invalid iCloud Contacts response.')
            return url, root
        raise SignInError('Too many iCloud redirects. Check the account region.')

    def locate(self, url, prop, key):
        base, root = self.request(url, prop)
        href = root.findtext(f'.//{key}/{DAV}href')
        if not href:
            raise SignInError('No iCloud Contacts address book found. Check the account region.')
        return _url(base, href)

    def download(self):
        principal = self.locate(self.root, '<d:current-user-principal/>', DAV + 'current-user-principal')
        home = self.locate(principal, '<c:addressbook-home-set/>', CARD + 'addressbook-home-set')
        base, root = self.request(home, '<d:resourcetype/>', depth=1)
        books = {_url(base, r.findtext(DAV + 'href')) for r in root.findall(DAV + 'response')
                 if r.find(f'.//{DAV}resourcetype/{CARD}addressbook') is not None and r.findtext(DAV + 'href')}
        hashes = set()
        for book in books:
            _, cards = self.request(book, '<c:address-data/>', depth=1, report=True)
            for card in cards.iter(CARD + 'address-data'):
                hashes.update(contacts.card_hashes(card.text or ''))
                if len(hashes) > 100000:
                    raise SignInError('Too many contacts. Import a smaller vCard instead.')
        if not hashes:
            raise SignInError('No contacts with email addresses or international phone numbers found.')
        return hashes


class Import:
    def __init__(self, engine):
        self.engine = engine
        self.pending = None
        self.hashes = None
        self.error = ''

    def clear(self):
        if self.pending:
            self.pending.set()
        self.pending = self.hashes = None
        self.error = ''

    def start(self, cmd):
        if self.pending or self.engine.loopback:
            return
        self.clear()
        event = threading.Event()
        try:
            request = CardDAV(cmd['email'], cmd.pop('password'), cmd['china'], event)
        except SignInError as exc:
            self.error = str(exc)
            return
        self.pending = event
        threading.Thread(target=self._run, args=(request,), daemon=True, name='iCloud Contacts').start()

    def _run(self, request):
        error, hashes = '', None
        try:
            hashes = request.download()
        except SignInError as exc:
            error = str(exc)
        except (OSError, HTTPException, ET.ParseError, ValueError, UnicodeError):
            error = 'Could not read iCloud Contacts. Check your connection and account region.'
        with self.engine.lock:
            if self.pending is request.cancel:
                self.pending = None
                self.hashes, self.error = hashes, error
                self.engine.emit()
