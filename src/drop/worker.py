"""Nanodrop desktop worker. stdin commands and stdout snapshots are JSON lines."""
import concurrent.futures
from collections.abc import Callable
import http.client
import ipaddress
import json
import os
import secrets
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import appleid
import archive
import bluetooth
import contacts
from jobs import Job
import icloud
from discovery import Discovery, lan_addresses
import localsend
import receiving
from radio import Radio
import service
import transport
import wifi


def output(state):
    print(json.dumps(state, ensure_ascii=False, separators=(',', ':')), flush=True)


def address():
    addresses = lan_addresses()
    return addresses[0] if addresses else ''


def code(fingerprint):
    return fingerprint[:4].upper() + ' ' + fingerprint[4:8].upper()


class Engine:
    def __init__(self, loopback=False):
        self.name = transport.label(os.environ.get('NANODROP_NAME') or socket.gethostname().split('.')[0])
        self.directory = Path(os.environ.get('NANODROP_DOWNLOADS') or Path.home() / 'Downloads' / 'Nanodrop').absolute()
        self.identity = secrets.token_hex(6)
        self.radio = Radio(self)
        self.wifi_settings = wifi.settings_available()
        self.lock = threading.RLock()
        self.visible = False
        self.loopback = loopback
        self.server = transport.Server(self, loopback)
        self.pool = concurrent.futures.ThreadPoolExecutor(4)
        self.discovery = None
        self.beacon = None
        self.bluetooth: bluetooth.Session | None = None
        self.mobile = None
        self.peers = {}
        self.probing = {}
        self.discovery_errors = {}
        self.job = None
        self.result = None
        self.warning = ''
        self.lan = False
        self.awdl = ''
        self.ip = self.address_for_wifi()
        self.notice = ''
        self.stopped = threading.Event()
        self.publish: Callable[[dict], None] | None = None
        self.preview_service = loopback and service.available()
        self.settings = None if loopback else contacts.settings()
        self.restricted = False
        self.profile = None
        self.contact_error = ''
        self.expiry = None
        self.cloud = icloud.Import(self)
        self.account = appleid.Account(self)
        if self.settings:
            try:
                self.settings.lstat()
            except FileNotFoundError:
                pass
            except OSError:
                self.restricted = True
                self.contact_error = 'Cannot access Contacts Only settings. Check file permissions.'
            else:
                self._load_identity()

    def _load_identity(self):
        if self.expiry:
            self.expiry.cancel()
        self.restricted = True
        self.profile = None
        self.contact_error = ''
        try:
            self.profile = contacts.load(self.settings)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            self.contact_error = str(exc)[:240]
            return
        self.profile.invalidated = self._expired
        delay = max(0, self.profile.expires - time.time())
        self.expiry = threading.Timer(delay, self._expired, args=(self.profile,))
        self.expiry.daemon = True
        self.expiry.start()

    def _expired(self, profile):
        with self.lock:
            if self.profile is not profile or self.stopped.is_set():
                return
            self.contact_error = 'Apple identity or contacts changed or expired. Check the files and reload.'
            if self.expiry:
                self.expiry.cancel()
            self.profile = None
            self.peers.clear()
            self.probing.clear()
            self.discovery_errors.clear()
            if self.job:
                self.job.cancel()
            self.radio.stop()
            if self.beacon:
                self.beacon.stop()
            self.emit()

    def _privacy(self, cmd):
        if not self.settings:
            return
        action = cmd['action']
        with self.lock:
            if self.job or self.radio.state in ('active', 'starting', 'stopping'):
                raise ValueError('Finish the transfer and turn off AirDrop before changing visibility.')
            if action in ('contacts_card', 'contacts_cloud', 'contacts_clear') and not self.profile:
                raise ValueError('Select your Apple identity first.')
            if action == 'contacts_cloud' and not self.cloud.hashes:
                raise ValueError('Sign in to iCloud Contacts first.')
            was_visible = self.visible
            self.visible = False
            previous = self.profile
            if self.expiry:
                self.expiry.cancel()
        self.pause()
        try:
            if action == 'contacts_off':
                self.account.sign_out()
                self.settings.with_name('receiving.json').unlink(missing_ok=True)
                self.settings.unlink(missing_ok=True)
                self.cloud.clear()
            elif action == 'contacts_import':
                contacts.save(self.settings, Path(cmd['path']).absolute(), None)
            elif action == 'contacts_card':
                contacts.save(self.settings, previous.folder, Path(cmd['path']).absolute())
            elif action in ('contacts_cloud', 'contacts_clear'):
                contacts.save(self.settings, previous.folder, None, self.cloud.hashes if action == 'contacts_cloud' else ())
                self.cloud.clear()
        except OSError as exc:
            self.restricted = True
            self.profile = None
            self.contact_error = f'Cannot save visibility settings. Sharing is paused. {exc}'
            return
        with self.lock:
            self.restricted = action != 'contacts_off'
            self.contact_error = ''
            self.profile = None
            if self.restricted:
                self._load_identity()
        if was_visible:
            self.resume()

    def emit(self):
        with self.lock:
            if self.stopped.is_set():
                return
            state = dict(name=self.name, code=code(self.server.fingerprint), port=self.server.server_port,
                         directory=str(self.directory), ip=self.ip, visible=self.visible,
                         lan=self.lan, awdl=self.awdl, notice=self.notice,
                         warning=self.warning or (next(iter(self.discovery_errors.values()), '')
                                                  if not any(p['awdl'] for p in self.peers.values()) else ''),
                         mobile=self.mobile is not None, asahi=self.radio.driver,
                         bluetooth=bluetooth.snapshot(self),
                         contacts='verified' if self.profile else 'locked' if self.restricted else 'everyone',
                         contact_error=self.contact_error, has_contacts=bool(self.profile and self.profile.known),
                         **{key: bool(self.profile and getattr(self.profile, key)) for key in receiving.OPTIONS},
                         apple=self.account.phase, apple_error=self.account.problem, signed_in=bool(self.account.active),
                         code_sent=self.account.code_sent, firewall=self.radio.firewall,
                         direct=self.radio.direct is not None, channel_blocked=self.radio.blocked,
                         wifi_channel=wifi.channel(self.radio.frequency), external_awdl=bool(self.radio.external),
                         wifi_hint=self.radio.hint, wifi_settings=bool(self.radio.driver) and self.wifi_settings,
                         icloud_supported=True, importing=self.cloud.pending is not None, imported=bool(self.cloud.hashes),
                         icloud_error=self.cloud.error, using_icloud=bool(self.profile and self.profile.icloud),
                         radio=self.radio.state, radio_message=self.radio.message, minutes=self.radio.minutes,
                         peers=list(self.peers.values()), job=self.job.state if self.job else self.result)
            if self.publish:
                self.publish(state)
            else:
                if self.preview_service:
                    state['service'] = 'available'
                output(state)

    def address_for_wifi(self):
        return '127.0.0.1' if self.loopback else address()

    def status(self, lan, awdl_interface, warning):
        with self.lock:
            if not self.visible:
                return
            self.lan, self.awdl, self.warning = lan, awdl_interface, warning
            self.ip = self.address_for_wifi()
            self.emit()

    def start(self, visible=True):
        if self.account.active:
            self.account._due()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        if visible:
            self.resume()
        else:
            self.emit()

    def resume(self):
        if self.visible:
            return
        self.visible = True
        if not self.loopback and (not self.restricted or self.profile):
            self.discovery = Discovery(self.identity, self.server.server_port,
                                       self.found, self.lost, self.status, self.radio, self.restricted)
            self.discovery.start()
        self.emit()

    def pause(self):
        with self.lock:
            if self.job and not self.stopped.is_set():
                return
            self.visible = self.lan = False
            if self.bluetooth:
                self.bluetooth.stop()
            self.radio.stop()
            self.peers.clear()
            self.probing.clear()
            self.discovery_errors.clear()
            self.awdl = self.warning = self.notice = ''
        if self.mobile:
            self.mobile.close()
            self.mobile = None
        if self.discovery:
            self.discovery.close()
            self.discovery = None
        if self.beacon:
            self.beacon.stop()
            self.beacon = None
        self.emit()

    def wake(self):
        if self.loopback or not sys.platform.startswith('linux'):
            return
        with self.lock:
            if not self.visible or (self.beacon and self.beacon.is_alive()):
                return
            from beacon import Beacon
            profile = self.profile
            if self.restricted:
                if not profile:
                    return
                profile.check()
            self.beacon = Beacon(self.alert, profile.record.prefixes() if profile else bytes(8))
            self.beacon.start()

    def radio_ended(self):
        if self.awdl == 'awdl0':
            self.awdl = ''
        if self.beacon:
            self.beacon.stop()
            self.beacon = None
        if self.discovery:
            self.discovery.refresh()
        self.emit()

    def close(self):
        self.stopped.set()
        self.cloud.clear()
        with self.lock:
            self.account.cancel(closing=True)
        if self.account.thread:
            self.account.thread.join(8)
        if self.expiry:
            self.expiry.cancel()
        with self.lock:
            job = self.job
            if job:
                job.cancel()
        self.pause()
        self.server.shutdown()
        self.server.server_close()
        if job:
            job.finished.wait(6)
        self.pool.shutdown(cancel_futures=True)

    def found(self, key, host, port, awdl, manual=False):
        with self.lock:
            if self.restricted and (not awdl or not self.profile):
                return
            if not self.visible or key in self.probing or len(self.probing) >= 20:
                return
            existing = self.peers.get(key)
            if not manual and existing and (existing['host'], existing['port']) == (host, port):
                return
            if len(self.peers) >= 32 and not existing:
                return
            request = object()
            self.probing[key] = request
            self.pool.submit(self.probe, request, key, host, port, awdl, manual, self.profile)

    def probe(self, request, key, host, port, awdl, manual, profile):
        peer, problem = None, ''
        try:
            name, fingerprint = transport.discover(host, port, self.server.client_context if awdl else None, profile)
            if fingerprint != (profile.fingerprint if profile else self.server.fingerprint):
                peer = dict(name=name, host=host, port=port, awdl=awdl, fingerprint=fingerprint,
                            code=code(fingerprint), key=secrets.token_hex(8))
        except (PermissionError, ValueError, KeyError, ssl.SSLError, http.client.HTTPException):
            problem = ('Could not verify a nearby device. Check AirDrop and your Apple contacts.' if profile else
                       'A nearby device declined discovery. Check its AirDrop receiving settings.')
        except OSError:
            problem = 'Nearby device detected. Unlock it, enable AirDrop receiving and select Refresh.'
        finally:
            with self.lock:
                if self.probing.get(key) is request:
                    del self.probing[key]
                    self.peers.pop(key, None)
                    self.discovery_errors.pop(key, None)
                    if awdl and problem:
                        self.discovery_errors[key] = problem
                    if peer:
                        if not any(p['fingerprint'] == peer['fingerprint'] for p in self.peers.values()):
                            self.peers[key] = peer
                        self.notice = ''
                    elif manual:
                        self.notice = 'No other device responded. Check its address and port.'
                    self.emit()

    def lost(self, key):
        with self.lock:
            self.probing.pop(key, None)
            error = self.discovery_errors.pop(key, None)
            if self.peers.pop(key, None) or error:
                self.emit()

    def ask(self, name, host, entries, sock, mobile=None, profile=None, *, own_device=False):
        with self.lock:
            if self.profile is not profile or (self.restricted and not profile):
                return None
            if self.job or not self.visible or (mobile and mobile is not self.mobile):
                return None
            if profile:
                profile.check()
            self.job = job = Job(self, name, entries, True)
            job.state['address'] = host.removeprefix('::ffff:') + ('  ·  LocalSend' if mobile else '')
            job.attach(sock)
            if profile and own_device and profile.auto_accept:
                job.accepted = True
                job.decision.set()
                job.progress(0)
            else:
                self.emit()
        # A sender can cancel while the consent prompt is visible. Do not keep
        # the only transfer slot reserved until timeout after it disconnects.
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline and not job.decision.wait(0.25):
            try:
                if not select.select([sock], [], [], 0)[0]:
                    continue
                # No body is expected before the Ask reply. TLS may signal
                # readability for a control record without any app data.
                timeout = sock.gettimeout()
                try:
                    sock.settimeout(0.05)
                    sock.recv(1)
                finally:
                    sock.settimeout(timeout)
            except TimeoutError:
                continue
            except OSError:
                pass
            job.cancel()
            break
        if not job.accepted or job.cancelled.is_set():
            self.finish(job, 'declined' if job.decision.is_set() else 'expired', '')
            return None
        return job

    def finish(self, job, phase, detail):
        with self.lock:
            if job is not self.job:
                return
            if job.cancelled.is_set() and phase not in ('received', 'sent'):
                phase, detail = 'cancelled', ''
            self.job = None
            self.result = dict(job.state, phase=phase, detail=detail[:240])
            job.finished.set()
            self.emit()

    def deliver(self, job, peer, paths, body):
        try:
            if peer.get('mobile'):
                self.mobile.send(peer, paths, job)
            else:
                transport.send(peer, paths, body, job)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.finish(job, 'error', str(exc) or 'Connection closed. Try again.')
        else:
            self.finish(job, 'sent', '')

    def command(self, cmd):
        action = cmd['action']
        self.notice = ''
        if action in ('apple_login', 'apple_code', 'apple_use', 'apple_cancel', 'apple_renew'):
            self.account.command(cmd)
        elif action in ('icloud_login', 'icloud_cancel'):
            with self.lock:
                if action == 'icloud_login':
                    self.cloud.start(cmd)
                else:
                    self.cloud.clear()
        elif action == 'credit' and not self.loopback:
            import re
            import webbrowser
            repo = cmd.get('repo', '')
            if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_-]+', repo):
                raise ValueError('Invalid project link.')
            if not webbrowser.open('https://github.com/' + repo):
                raise ValueError('Could not open GitHub in your browser.')
        elif action == 'apple_account' and not self.loopback:
            import webbrowser
            if not webbrowser.open('https://account.apple.com/'):
                raise ValueError('Open account.apple.com in your browser to create an app-specific password.')
        elif action in receiving.OPTIONS:
            receiving.configure(self, action, cmd.get('enabled'))
        elif action in ('contacts_import', 'contacts_card', 'contacts_reload', 'contacts_off', 'contacts_cloud', 'contacts_clear'):
            if self.account.busy or self.account.pending:
                raise ValueError('Finish signing in first.')
            if self.account.active and action == 'contacts_import':
                raise ValueError('Sign out before importing a different identity.')
            self._privacy(cmd)
        elif self.restricted and action in ('connect', 'mobile'):
            raise ValueError('LAN and LocalSend are disabled in Contacts Only.')
        elif self.restricted and not self.profile and action in ('send', 'refresh', 'radio_start', 'radio_direct'):
            raise ValueError('Reload your Apple identity before sharing.')
        elif action in ('bluetooth_start', 'bluetooth_allow', 'bluetooth_stop'):
            bluetooth.command(self, cmd)
        elif action == 'wifi_settings' and not self.loopback and self.wifi_settings:
            service.open_wifi()
        elif action in ('allow_awdl', 'remove_awdl'):
            with self.lock:
                if not self.job and not self.loopback:
                    self.radio.configure_firewall(action == 'remove_awdl')
        elif action in ('radio_start', 'radio_direct', 'radio_stop', 'radio_install') and self.visible:
            with self.lock:
                if self.job or self.loopback:
                    return
                if action in ('radio_start', 'radio_direct'):
                    if action == 'radio_start' and self.restricted and cmd.get('find_contacts') is True:
                        self.profile.check()
                        self.radio.start(find_contacts=True)
                    else:
                        self.radio.start(direct=action == 'radio_direct')
                elif action == 'radio_stop':
                    if self.profile and self.profile.keep_airdrop:
                        receiving.configure(self, 'keep_airdrop', False)
                    else:
                        self.radio.stop()
                else:
                    self.radio.install()
        elif action == 'refresh' and self.discovery:
            with self.lock:
                self.radio.refresh()
            self.discovery.refresh()
            if self.mobile:
                self.mobile.refresh.set()
            if self.awdl:
                self.wake()
        elif action == 'mobile' and self.visible:
            with self.lock:
                if self.job:
                    return
                previous = self.mobile
                if previous:
                    self.mobile = None
                else:
                    mobile = localsend.Mobile(self)
                    mobile.start()
                    self.mobile = mobile
            if previous:
                previous.close()
        elif action == 'resume':
            self.resume()
        elif action == 'pause' and not self.job:
            self.pause()
        elif action == 'open':
            self.directory.mkdir(parents=True, exist_ok=True)
            if os.name == 'nt':
                os.startfile(self.directory)
            else:
                subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(self.directory)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        elif action == 'connect' and self.visible:
            try:
                host, port = cmd['address'].strip().rsplit(':', 1)
                ip = ipaddress.IPv4Address(host)
                if not ip.is_private or ip.is_unspecified or not 0 < int(port) <= 65535:
                    raise ValueError
            except ValueError:
                raise ValueError('Enter a local IPv4 address and port, such as 192.168.1.5:8770') from None
            self.notice = 'Connecting…'
            self.found('direct-' + cmd['address'], host, int(port), False, True)
        elif action == 'send' and self.visible:
            paths = [Path(p) for p in cmd['paths']]
            body = transport.offer(self.identity, self.name, paths)
            entries = archive.validate(body['Files'])
            with self.lock:
                if self.job:
                    return
                peer = next((p for p in self.peers.values() if p['key'] == cmd['key']), None)
                if not peer:
                    raise ValueError('Device unavailable. Refresh nearby devices.')
                if self.restricted:
                    if not peer['awdl'] or not self.profile:
                        raise ValueError('Choose a verified AirDrop device.')
                    self.profile.check()
                if peer['awdl']:
                    if self.radio.identity:
                        body['SenderID'] = self.radio.identity
                    if self.beacon:
                        body['SenderIdentityAuthTag'] = self.beacon.tag
                self.job = job = Job(self, peer['name'], entries, False)
                self.pool.submit(self.deliver, job, peer, paths, body)
        elif action in ('accept', 'decline', 'cancel', 'dismiss'):
            with self.lock:
                job = self.job
                if action == 'dismiss' and self.result and cmd['token'] == self.result['token']:
                    self.result = None
                elif job and cmd['token'] == job.token:
                    if action == 'cancel':
                        job.cancel()
                        if self.mobile:
                            self.mobile.cancel_pending()
                    elif not job.decision.is_set() and job.state['phase'] == 'ask':
                        if action == 'accept' and job.profile:
                            job.profile.check()
                        job.accepted = action == 'accept'
                        if job.accepted:
                            job.progress(0)
                        job.decision.set()
        self.emit()

    def alert(self, message):
        self.notice = message
        self.emit()


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stdin.reconfigure(encoding='utf-8')
    loopback = '--loopback' in sys.argv
    if '--daemon' in sys.argv:
        import asyncio
        import background
        asyncio.run(background.run(service.Service(), Engine(loopback)))
        return
    try:
        if not loopback and service.available():
            service.Desktop(service.Service(), Engine, service.Selection(output)).run()
            return
        engine = Engine(loopback)
        if os.environ.get('NANODROP_SHARE'):
            engine.publish = service.Selection(output)
    except ImportError:
        output(dict(fatal='Install Python cryptography, then reopen Nanodrop.'))
        return
    except (OSError, ValueError) as exc:
        output(dict(fatal=str(exc)))
        return
    try:
        engine.start()
        for line in sys.stdin:
            try:
                engine.command(json.loads(line))
                del line
            except (ValueError, KeyError, OSError) as exc:
                engine.alert(str(exc))
    finally:
        engine.close()


if __name__ == '__main__':
    main()
