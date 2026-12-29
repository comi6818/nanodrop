"""Independent ephemeral issuers exercise the complete Contacts Only TLS and CMS path."""
from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
import hashlib
import os
from pathlib import Path
import plistlib
import queue
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as fmt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID

import appleid
from beacon import Beacon
import contacts
import transport
from worker import Engine


def issue(name, authority=None, expired=False):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).public_key(key.public_key())
            .issuer_name(authority[0].subject if authority else subject).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=2)).not_valid_after(now + timedelta(days=-1 if expired else 1))
            .add_extension(x509.BasicConstraints(ca=not authority, path_length=None), critical=True)
            .sign(authority[1] if authority else key, hashes.SHA256()))
    return cert, key


def signed(signer, account, address, seconds=7200):
    data = plistlib.dumps(dict(altDsID=account, ValidAsOf=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10),
                               SuggestValidDuration=seconds, ValidatedEmailHashes=[hashlib.sha256(address.encode()).hexdigest()],
                               ValidatedPhoneHashes=[hashlib.sha256(b'+12025550111').digest()]))
    return (pkcs7.PKCS7SignatureBuilder().set_data(data).add_signer(signer[0], signer[1], hashes.SHA256())
            .sign(fmt.Encoding.DER, [pkcs7.PKCS7Options.Binary]))


class Contacts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.issuer = issue('Identity authority')
        self.record_ca = issue('Validation record authority')
        self.signer = issue('AppleIDValidationRecordSigning05', self.record_ca)
        self.alice = self.identity('alice')
        self.bob = self.identity('bob', pem=True)
        self.card = self.root / 'contacts.vcf'
        self.card.write_text('BEGIN:VCARD\r\nVERSION:3.0\r\nitem1.EMAIL;TYPE=HOME:Bob@exam\r\n ple.test\r\nEND:VCARD\r\n')

    def identity(self, account, pem=False, expired=False, device=None):
        folder = self.root / (device or account)
        folder.mkdir()
        cert, key = issue(contacts.PREFIX + account, self.issuer, expired)
        encoding = fmt.Encoding.PEM if pem else fmt.Encoding.DER
        (folder / ('certificate.pem' if pem else 'certificate.der')).write_bytes(cert.public_bytes(encoding))
        keyfile = folder / ('key.pem' if pem else 'key.pk8.der')
        keyfile.write_bytes(key.private_bytes(encoding, fmt.PrivateFormat.PKCS8, fmt.NoEncryption()))
        keyfile.chmod(0o600)
        (folder / 'validation_record.cms').write_bytes(signed(self.signer, account, account + '@example.test'))
        return folder

    def trust(self):
        for name, ca in [('IDENTITY_CA', self.issuer), ('RECORD_CA', self.record_ca)]:
            path = self.root / name
            path.write_bytes(ca[0].public_bytes(fmt.Encoding.PEM))
            context = patch.object(contacts, name, path)
            context.start()
            self.addCleanup(context.stop)

    def engine(self, folder):
        engine = Engine(loopback=True)
        engine.name = folder.name
        engine.settings = folder / 'policy.json'
        engine.directory = folder / 'Downloads'
        engine.events = queue.Queue()
        engine.publish = lambda state: engine.events.put(dict(state['job'])) if state['job'] else None
        engine.start()
        self.addCleanup(engine.close)
        engine.command(dict(action='contacts_import', path=str(folder)))
        self.assertIsNotNone(engine.profile, engine.contact_error)
        return engine

    @staticmethod
    def job(engine, phase):
        while True:
            state = engine.events.get(timeout=5)
            if state['phase'] == phase:
                return state
            if state['phase'] == 'error':
                raise AssertionError(state['detail'])

    def _login(self, valid=True):
        self.trust()
        helper = self.root / 'appleid'
        helper.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
root = pathlib.Path(__file__).parent
folder = pathlib.Path(os.environ['APPLEID_OUT']) / 'identity'
if sys.argv[1] == '--refresh':
    shutil.copyfile(root/'alice'/'validation_record.cms', folder/'validation_record.cms')
    if (root/'invalid').exists():
        (folder/'validation_record.cms').write_bytes(b'unsigned')
    sys.exit(0)
assert json.loads(input())['password'] == 'private password'
print('{"ev":"need_code","sent":false}', flush=True)
assert json.loads(input())['code'] == '123456'
print('{"ev":"status","msg":"login ok"}', flush=True)
shutil.copytree(root/'alice', folder)
if (root/'invalid').exists():
    (folder/'validation_record.cms').write_bytes(b'unsigned')
print('{"ev":"done"}', flush=True)
''')
        helper.chmod(0o700)
        if not valid:
            (self.root / 'invalid').touch()
        for key, value in [('HELPER', helper), ('PODMAN', sys.executable), ('KEYRING', sys.executable),
                           ('provider', lambda *args: nullcontext(0))]:
            override = patch.object(appleid, key, value)
            override.start()
            self.addCleanup(override.stop)
        engine = Engine(loopback=True)
        engine.settings = self.root / 'policy.json'
        engine.loopback = False
        events = queue.Queue()
        engine.publish = events.put
        engine.start(visible=False)
        self.addCleanup(engine.close)
        engine.command(dict(action='apple_login', email='someone@example.test', password='private password'))
        while True:
            state = events.get(timeout=3)
            self.assertNotIn('private password', str(state))
            self.assertNotIn('someone@example.test', str(state))
            if state['apple'] == 'code':
                self.assertFalse(state['code_sent'])
                break
        return engine

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux account client')
    def test_login_requires_verification_and_consent_then_renews_and_signs_out(self):
        engine = self._login()
        engine.command(dict(action='apple_code', code='1234'))
        self.assertIn('six-digit', engine.account.problem)
        engine.command(dict(action='apple_code', code='123456'))
        engine.account.thread.join(4)
        self.assertEqual(engine.account.phase, 'ready', engine.account.problem)
        self.assertFalse(engine.settings.exists())
        self.assertFalse(engine.restricted)
        engine.command(dict(action='apple_use'))
        self.assertTrue(engine.restricted)
        self.assertEqual(engine.profile.record.account, 'alice')
        folder = engine.account.active
        self.assertEqual(appleid.Account(engine).active, folder)
        engine.command(dict(action='auto_accept', enabled=True))
        previous = engine.profile
        engine.command(dict(action='apple_renew'))
        engine.account.thread.join(4)
        self.assertIsNot(previous, engine.profile)
        self.assertTrue(engine.profile.auto_accept)
        self.assertEqual(engine.profile.record.account, 'alice')
        current = engine.profile
        (self.root / 'invalid').touch()
        engine.command(dict(action='apple_renew'))
        engine.account.thread.join(4)
        self.assertIn('verify', engine.account.problem)
        self.assertIs(current, engine.profile)
        current.check()
        self.assertEqual(contacts.load(engine.settings).record.account, 'alice')
        engine.command(dict(action='contacts_off'))
        self.assertFalse(engine.restricted or folder.exists() or engine.settings.exists())
        self.assertFalse(engine.settings.with_name('receiving.json').exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux account client')
    def test_login_rejects_unsigned_result_without_installing_anything(self):
        engine = self._login(valid=False)
        engine.command(dict(action='apple_code', code='123456'))
        engine.account.thread.join(4)
        self.assertIn('verify', engine.account.problem)
        self.assertFalse(engine.settings.exists() or engine.account.pending)
        self.assertEqual(list(engine.account.base.iterdir()), [])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux account client')
    def test_cancel_verification_removes_staged_identity(self):
        engine = self._login()
        engine.command(dict(action='apple_cancel'))
        engine.account.thread.join(4)
        self.assertEqual(engine.account.phase, 'idle')
        self.assertFalse(engine.settings.exists() or engine.account.pending)
        self.assertEqual(list(engine.account.base.iterdir()), [])

    def test_client_rejection_does_not_blame_password_or_expose_server_text(self):
        message = 'Your account information was entered incorrectly. alice@example.test (-20970)'
        for submitted in (False, True):
            error = appleid._failure(message, 'signing', submitted)
            self.assertIn('Apple -20970', error)
            self.assertIn('Import AirDrop Identity', error)
            self.assertNotIn('password', error.lower())
            self.assertNotIn('alice@example.test', error)
            self.assertNotIn('incorrectly', error)

    def test_apple_errors_distinguish_two_factor_delivery_and_redact_details(self):
        for message, phase, sent, expected in (
                ('rejected alice@example.test (-20101)', 'signing', False, 'before a verification code'),
                ('update required (-27952)', 'signing', False, 'newer sign-in client'),
                ('the verification code was refused (HTTP 401)', 'signing', True, 'rejected the verification code'),
                ('the verification code was refused (HTTP 503)', 'signing', True, 'unavailable (HTTP 503)'),
                ('account unavailable', 'signing', True, 'after verification'),
                ('token refused', 'issuing', True, 'Signed in')):
            with self.subTest(message=message):
                error = appleid._failure(message, phase, sent)
                self.assertIn(expected, error)
                self.assertNotIn('alice@example.test', error)

    def test_nearby_device_is_hidden_until_apple_contact_is_verified(self):
        self.trust()
        (self.bob / 'contact_hashes.txt').write_text(hashlib.sha256(b'alice@example.test').hexdigest())
        alice, bob = self.engine(self.alice), self.engine(self.bob)
        results = queue.Queue()
        alice.publish = results.put
        endpoint = ('awdl@phone', '127.0.0.1', bob.server.server_port, True)
        alice.found(*endpoint)
        rejected = results.get(timeout=4)
        self.assertFalse(rejected['peers'])
        self.assertIn('verify', rejected['warning'])
        alice.lost(endpoint[0])
        self.assertFalse(results.get(timeout=4)['warning'])
        alice.publish = lambda _: None
        alice.command(dict(action='contacts_card', path=str(self.card)))
        alice.publish = results.put
        alice.found(*endpoint)
        accepted = results.get(timeout=4)
        self.assertEqual([p['name'] for p in accepted['peers']], ['bob'])
        self.assertFalse(accepted['warning'])
        self.assertIsNone(bob.job)

    def test_different_certificates_same_account_only_auto_accept_after_opt_in(self):
        self.trust()
        sender = self.engine(self.identity('alice', device='Phone'))
        receiver = self.engine(self.alice)
        self.assertNotEqual(sender.profile.fingerprint, receiver.profile.fingerprint)
        sender.peers['peer'] = dict(key='alice', awdl=True, host='127.0.0.1', port=receiver.server.server_port,
                                    name='alice', fingerprint=receiver.profile.fingerprint)
        source = self.root / '工作.txt'
        source.write_bytes(b'personal file')
        sender.command(dict(action='send', key='alice', paths=[source]))
        prompt = self.job(receiver, 'ask')
        receiver.command(dict(action='decline', token=prompt['token']))
        self.job(receiver, 'declined')
        self.assertIn('Declined by the other device', self.job(sender, 'error')['detail'])
        self.assertFalse(receiver.directory.exists())
        receiver.command(dict(action='auto_accept', enabled=True))
        receiver.command(dict(action='keep_airdrop', enabled=True))
        receiver.command(dict(action='contacts_reload'))
        self.assertTrue(receiver.profile.keep_airdrop)
        sender.command(dict(action='send', key='alice', paths=[source]))
        self.job(receiver, 'received')
        self.job(sender, 'sent')
        self.assertEqual((receiver.directory / source.name).read_bytes(), source.read_bytes())
        receiver.command(dict(action='auto_accept', enabled=False))
        self.assertFalse(contacts.load(receiver.settings).auto_accept)
        receiver.command(dict(action='contacts_import', path=str(self.bob)))
        self.assertFalse(receiver.profile.keep_airdrop)

    def test_stopping_background_radio_revokes_renewal_before_shutdown(self):
        self.trust()
        receiver = self.engine(self.alice)
        receiver.command(dict(action='keep_airdrop', enabled=True))
        receiver.radio.state = 'active'
        with patch.object(receiver, 'loopback', False):
            receiver.command(dict(action='radio_stop'))
        self.assertTrue(receiver.radio.cancel.is_set())
        self.assertFalse(receiver.profile.keep_airdrop or contacts.load(receiver.settings).keep_airdrop)

    def test_verified_noncontact_receives_prompt_only_when_allowed_even_if_name_matches(self):
        self.trust()
        sender, receiver = self.engine(self.alice), self.engine(self.bob)
        sender.name = receiver.name
        sender.command(dict(action='contacts_card', path=str(self.card)))
        receiver.command(dict(action='auto_accept', enabled=True))
        port = receiver.server.server_port
        with self.assertRaises(PermissionError):
            transport.discover('127.0.0.1', port, profile=sender.profile)
        receiver.command(dict(action='other_accounts', enabled=True))
        receiver.command(dict(action='contacts_reload'))
        sender.peers['peer'] = dict(key='bob', awdl=True, host='127.0.0.1', port=port, name='bob',
                                    fingerprint=receiver.profile.fingerprint)
        source = self.root / 'photo.jpg'
        source.write_bytes(b'other account')
        sender.command(dict(action='send', key='bob', paths=[source]))
        prompt = self.job(receiver, 'ask')
        receiver.command(dict(action='accept', token='outdated'))
        self.assertFalse(receiver.job.decision.is_set() or receiver.directory.exists())
        receiver.command(dict(action='accept', token=prompt['token']))
        self.job(receiver, 'received')
        self.assertEqual((receiver.directory / source.name).read_bytes(), source.read_bytes())
        receiver.command(dict(action='other_accounts', enabled=False))
        with self.assertRaises(PermissionError):
            transport.discover('127.0.0.1', port, profile=sender.profile)

    def test_verified_transfer_requires_consent_and_rechecks_membership(self):
        self.trust()
        (self.bob / 'contact_hashes.txt').write_text(hashlib.sha256(b'alice@example.test').hexdigest())
        alice, bob = self.engine(self.alice), self.engine(self.bob)
        alice.command(dict(action='contacts_card', path=str(self.card)))
        self.assertNotIn('Bob@', alice.settings.read_text())
        self.assertNotIn('PRIVATE KEY', alice.settings.read_text())
        bob.command(dict(action='auto_accept', enabled=True))
        port = bob.server.server_port
        name, fingerprint = transport.discover('127.0.0.1', port, profile=alice.profile)
        self.assertEqual((name, fingerprint), ('bob', bob.profile.fingerprint))
        alice.peers['peer'] = dict(key='bob', awdl=True, host='127.0.0.1', port=port, name=name, fingerprint=fingerprint)
        source = self.root / '海边.txt'
        source.write_bytes(b'Apple ID transfer')
        # Like sharingd, retire the discovery handler even if TCP stays open.
        handle = transport.Handler.do_POST

        def single_purpose(handler):
            if handler.path == '/Discover':
                handler.discovered = True
            elif getattr(handler, 'discovered', False):
                return handler.reply(400)
            return handle(handler)

        with patch.object(transport.Handler, 'do_POST', single_purpose):
            alice.command(dict(action='send', key='bob', paths=[source]))
            prompt = self.job(bob, 'ask')
        self.assertFalse(bob.directory.exists())
        bob.command(dict(action='accept', token=prompt['token']))
        self.job(alice, 'sent')
        self.job(bob, 'received')
        self.assertEqual((bob.directory / source.name).read_bytes(), source.read_bytes())
        (self.bob / 'contact_hashes.txt').unlink()
        bob.command(dict(action='contacts_reload'))
        with self.assertRaises(PermissionError):
            transport.discover('127.0.0.1', port, profile=alice.profile)
        self.assertIsNone(bob.job)

    def test_rejects_anonymous_unsigned_and_unbound_senders_before_prompt(self):
        self.trust()
        bob = self.engine(self.bob)
        alice = contacts.Identity(self.alice)
        port = bob.server.server_port
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            transport.discover('127.0.0.1', port)
        for blob in (None, b'not signed', bob.profile.blob, alice.blob):
            for endpoint in ('/Discover', '/Ask'):
                with self.subTest(endpoint=endpoint, record=bool(blob)):
                    conn, _ = transport.connect('127.0.0.1', port, alice.client)
                    try:
                        with self.assertRaises(PermissionError):
                            transport.post(conn, endpoint, {'SenderRecordData': blob} if blob else {})
                    finally:
                        conn.close()
        self.assertIsNone(bob.job)
        self.assertFalse(bob.directory.exists())
        with self.assertRaisesRegex(ValueError, 'disabled'):
            bob.command({'action': 'mobile'})
        with self.assertRaisesRegex(ValueError, 'disabled'):
            bob.command({'action': 'connect', 'address': '127.0.0.1:1234'})

    def test_contact_removed_while_consent_pending_disallows_upload(self):
        self.trust()
        hashes_path = self.bob / 'contact_hashes.txt'
        hashes_path.write_text(hashlib.sha256(b'alice@example.test').hexdigest())
        alice, bob = self.engine(self.alice), self.engine(self.bob)
        alice.command(dict(action='contacts_card', path=str(self.card)))
        alice.peers['peer'] = dict(key='bob', awdl=True, host='127.0.0.1', port=bob.server.server_port,
                                   name='bob', fingerprint=bob.profile.fingerprint)
        source = self.root / 'file.txt'
        source.write_bytes(b'pending')
        alice.command(dict(action='send', key='bob', paths=[source]))
        prompt = self.job(bob, 'ask')
        hashes_path.unlink()
        with self.assertRaisesRegex(ValueError, 'changed'):
            bob.command(dict(action='accept', token=prompt['token']))
        self.job(bob, 'cancelled')
        self.assertIsNone(bob.profile)
        self.assertTrue(bob.restricted)
        self.assertFalse(bob.directory.exists())

    def test_icloud_import_requires_explicit_use_and_removal_revokes_access(self):
        self.trust()
        (self.alice / 'contact_hashes.txt').write_text(hashlib.sha256(b'bob@example.test').hexdigest())
        alice, bob = self.engine(self.alice), self.engine(self.bob)
        leaf = x509.load_pem_x509_certificate((self.bob / 'certificate.pem').read_bytes()).public_bytes(fmt.Encoding.DER)
        alice.cloud.hashes = contacts.vcard(self.card)
        self.assertFalse(alice.profile.icloud)
        alice.command(dict(action='contacts_cloud'))
        self.assertTrue(alice.profile.icloud)
        self.assertNotIn('@', alice.settings.read_text())
        self.assertIsNone(alice.cloud.hashes)
        contacts.load(alice.settings).authorize(leaf, bob.profile.blob)
        alice.command(dict(action='contacts_clear'))
        self.assertTrue(alice.restricted)
        with self.assertRaises(PermissionError):
            contacts.load(alice.settings).authorize(leaf, bob.profile.blob)

    def test_missing_identity_after_restart_locks_every_receiver(self):
        self.trust()
        policy = self.root / 'contacts.json'
        contacts.save(policy, self.alice, self.card)
        (self.alice / 'key.pk8.der').unlink()
        with patch.object(contacts, 'settings', return_value=policy):
            engine = Engine()
        self.addCleanup(engine.server.server_close)
        self.assertTrue(engine.restricted and engine.contact_error)
        self.assertIsNone(engine.profile)
        with self.assertRaisesRegex(ValueError, 'disabled'):
            engine.command(dict(action='mobile'))
        engine.resume()
        self.assertIsNone(engine.discovery)

    def test_record_signer_binding_expiry_and_issuer(self):
        with self.assertRaises(ValueError):
            contacts.Identity(self.alice)
        with self.assertRaises(ValueError):
            contacts.verify_record((self.alice / 'validation_record.cms').read_bytes(), 'alice')
        self.trust()
        for signer, account, duration in [(self.signer, 'other', 3600), (self.signer, 'alice', 1),
                                          (issue('Unrelated', self.record_ca), 'alice', 3600),
                                          (issue('AppleIDValidationRecordSigning05', self.issuer), 'alice', 3600)]:
            with self.assertRaises(ValueError):
                contacts.verify_record(signed(signer, account, 'alice@example.test', duration), 'alice')
        with self.assertRaisesRegex(ValueError, 'expired'):
            contacts.Identity(self.identity('expired', expired=True))
        (self.alice / 'key.cng-tpm-v1').touch()
        with self.assertRaisesRegex(ValueError, 'TPM'):
            contacts.Identity(self.alice)

    def test_own_account_ble_prefixes_and_contact_changes(self):
        self.trust()
        profile = contacts.Identity(self.alice, self.card)
        leaf = (self.alice / 'certificate.der').read_bytes()
        profile.authorize(leaf, profile.blob)
        email = hashlib.sha256(b'alice@example.test').digest()[:2]
        phone = hashlib.sha256(b'+12025550111').digest()[:2]
        payload = Beacon(None, profile.record.prefixes()).payload()
        self.assertEqual(payload[11:19], email + phone + bytes(4))
        record = contacts.Record('alice', (email, b'ef'), (phone, b'gh'), profile.record.expires)
        self.assertEqual(record.prefixes(), email + phone + b'efgh')
        self.card.write_text('BEGIN:VCARD\nTEL;TYPE=CELL:tel:+1 (202) 555-0111;ext=2\nEND:VCARD\n')
        self.assertIn(hashlib.sha256(b'+12025550111').digest(), contacts.vcard(self.card))
        with self.assertRaises(ValueError):
            profile.authorize(leaf, profile.blob)
        if os.name == 'posix':
            (self.alice / 'key.pk8.der').chmod(0o644)
            with self.assertRaisesRegex(ValueError, '600'):
                contacts.Identity(self.alice)

    def test_bad_reload_and_expiry_block_until_explicit_change(self):
        self.trust()
        alice = self.engine(self.alice)
        alice._expired(alice.profile)
        self.assertIsNone(alice.profile)
        self.assertTrue(alice.restricted)
        with self.assertRaisesRegex(ValueError, 'Reload'):
            alice.command(dict(action='radio_start'))
        (self.alice / 'validation_record.cms').unlink()
        alice.command(dict(action='contacts_reload'))
        self.assertTrue(alice.contact_error and alice.restricted)
        with self.assertRaises((OSError, ConnectionError)):
            transport.discover('127.0.0.1', alice.server.server_port)
        alice.command(dict(action='contacts_off'))
        self.assertFalse(alice.settings.exists())
        self.assertEqual(transport.discover('127.0.0.1', alice.server.server_port)[0], 'alice')
