import hashlib
import queue
import threading
import unittest
from unittest.mock import patch

import icloud
from worker import Engine


class Response:
    def __init__(self, status, data='', location=None):
        self.status, self.data, self.location = status, data.encode(), location

    def getheader(self, name):
        return self.location if name == 'Location' else None

    def read(self, limit):
        return self.data[:limit]


def multi(prop):
    return Response(207, f'<d:multistatus {icloud.NS}><d:response><d:href>/book/</d:href>'
                         f'<d:propstat><d:prop>{prop}</d:prop></d:propstat></d:response></d:multistatus>')


class SignIn(unittest.TestCase):
    def setUp(self):
        self.email = 'user@example.test'
        self.secret = 'abcd-efgh-ijkl-mnop'
        self.request = icloud.CardDAV(self.email, self.secret, True, threading.Event())

    def test_china_principal_redirect_and_private_card_filter(self):
        with patch.object(icloud, 'HTTPSConnection') as connection:
            client = connection.return_value
            client.getresponse.side_effect = [
                Response(301, location='https://p12-contacts.icloud.com.cn:443/account/'),
                multi('<d:current-user-principal><d:href>/me/</d:href></d:current-user-principal>'),
                multi('<c:addressbook-home-set><d:href>/home/</d:href></c:addressbook-home-set>'),
                multi('<d:resourcetype><c:addressbook/></d:resourcetype>'),
                multi('<c:address-data>BEGIN:VCARD\nFN:Alex\nEMAIL:alex@example.test\nEND:VCARD</c:address-data>')]
            self.assertEqual(self.request.download(), {hashlib.sha256(b'alex@example.test').digest()})
            self.assertEqual(connection.call_args_list[0].args[0], 'contacts.icloud.com.cn')
            self.assertEqual(connection.call_args.args[0], 'p12-contacts.icloud.com.cn')
            self.assertEqual([call.args[:2] for call in client.request.call_args_list],
                             [('PROPFIND', '/'), ('PROPFIND', '/account/'), ('PROPFIND', '/me/'),
                              ('PROPFIND', '/home/'), ('REPORT', '/book/')])
            self.assertTrue(client.request.call_args.args[3]['Authorization'].startswith('Basic '))

    def test_never_sends_credentials_off_icloud_or_over_http(self):
        for url in ('https://contacts.icloud.com.attacker.test/', 'http://contacts.icloud.com/',
                    '//contacts.icloud.com@attacker.test/', 'https://contacts.icloud.com:444/'):
            with self.subTest(url=url), patch.object(icloud, 'HTTPSConnection') as connection:
                connection.return_value.getresponse.return_value = Response(302, location=url)
                with self.assertRaisesRegex(icloud.SignInError, 'Unexpected'):
                    self.request.download()
                self.assertEqual(connection.call_count, 1)

    def test_cancelled_import_does_not_publish_or_change_permissions(self):
        engine = Engine(loopback=True)
        self.addCleanup(engine.server.server_close)
        engine.loopback = False
        events = queue.Queue()
        engine.publish = events.put
        running, release = threading.Event(), threading.Event()
        def fetch():
            running.set()
            release.wait(3)
            return {bytes(32)}
        with patch.object(icloud.CardDAV, 'download', side_effect=fetch):
            engine.command(dict(action='icloud_login', email=self.email, password=self.secret, china=False))
            self.assertTrue(running.wait(2))
            self.assertTrue(events.get(timeout=2)['importing'])
            engine.command(dict(action='icloud_cancel'))
            release.set()
            state = events.get(timeout=2)
            self.assertFalse(state['imported'] or state['importing'])
            self.assertEqual(state['contacts'], 'everyone')
            self.assertNotIn(self.secret, str(state))
            self.assertNotIn(self.email, str(state))
            with self.assertRaisesRegex(ValueError, 'identity'):
                engine.settings = 'unused'
                engine.command(dict(action='contacts_cloud'))

    def test_declined_sign_in_and_normal_password_do_not_leak_secrets(self):
        with patch.object(icloud, 'HTTPSConnection') as connection:
            with self.assertRaisesRegex(icloud.SignInError, 'app-specific'):
                icloud.CardDAV(self.email, 'a normal password', False, threading.Event())
            connection.assert_not_called()
            connection.return_value.getresponse.return_value = Response(401, self.secret)
            with self.assertRaisesRegex(icloud.SignInError, 'refused') as failed:
                self.request.download()
            self.assertNotIn(self.secret, str(failed.exception))
