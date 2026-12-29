"""WirDrop JSON client, local device provider, and verified identity activation."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

import contacts

# Multi-architecture OCI index. The container receives no account input or session files.
IMAGE = 'ghcr.io/fdkevin0/anisette-server-rs@sha256:e55a5e75c6f989f2ba8c04d8154eaad7cacc909a6878b44a963affdfc1337727'
PODMAN = '/usr/bin/podman'
KEYRING = '/usr/bin/secret-tool'
ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT.parent / 'zig-out/bin/appleid' if ROOT.name == 'src' else ROOT / 'appleid'
DAY = 86400


class LoginError(Exception):
    pass


def _control(*args, timeout=15):
    return subprocess.run(args, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True)


@contextmanager
def provider(folder, cancel):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = 'nanodrop-' + secrets.token_hex(10)
    cmd = [PODMAN, 'run', '--rm', '--name', name, '--timeout=1200', '--pull=missing',
           '--userns=keep-id:uid=10001,gid=10001', '--security-opt=no-new-privileges', '--cap-drop=all',
           '--publish=127.0.0.1::6969', '--volume', f'{folder}:/data', IMAGE, '--backend', 'windows']
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as child:
        try:
            deadline = time.monotonic() + 300
            while child.poll() is None and time.monotonic() < deadline and not cancel.wait(0.4):
                result = _control(PODMAN, 'port', name, '6969/tcp')
                match = re.fullmatch(r'127\.0\.0\.1:(\d+)', result.stdout.strip())
                if not result.returncode and match:
                    port = int(match[1])
                    if _control(PODMAN, 'inspect', '--format={{.State.Running}}', name).stdout.strip() == 'true':
                        yield port
                        return
            raise LoginError('Could not start device authentication. Check rootless Podman and access to ghcr.io.')
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(3)
                except subprocess.TimeoutExpired:
                    child.kill()
            _control(PODMAN, 'rm', '--force', '--ignore', name)


def _headers(port, cancel):
    # A published port can precede the first provisioning response. Nothing
    # from the login request is sent over this connection.
    deadline = time.monotonic() + 100
    while time.monotonic() < deadline and not cancel.is_set():
        conn = HTTPConnection('127.0.0.1', port, timeout=20)
        try:
            conn.request('GET', '/')
            response = conn.getresponse()
            if response.status != 200:
                break
            obj = json.loads(response.read(32768))
            if isinstance(obj, dict) and obj.get('X-Apple-I-MD') and obj.get('X-Mme-Device-Id'):
                return obj
            break
        except (ConnectionError, HTTPException):
            cancel.wait(0.5)
        finally:
            conn.close()
    raise LoginError('Local device authentication failed. Check Podman and the connection to Apple.')


def _remove(folder):
    if (folder / 'session.plist').exists() or (folder / 'contacts.token').exists():
        result = _control(KEYRING, 'clear', 'application', 'nanodrop', 'session', folder.name)
        if result.returncode:
            raise LoginError('Unlock the system keyring to remove the saved session.')
    shutil.rmtree(folder)


def _failure(message, phase, submitted):
    # Only surface a known category and numeric status. Server text may contain account data.
    status = re.search(r'\bHTTP (\d{3})\b', message)
    number = re.search(r'\((-\d{3,6})\)$', message)
    suffix = f' (HTTP {status[1]})' if status else f' (Apple {number[1]})' if number else ''
    if 'keyring' in message:
        return 'Unlock your system keyring and sign in again.'
    if 'missing device header' in message:
        return 'The local device provider returned incomplete authentication data.'
    if phase == 'issuing':
        return 'Signed in, but Apple did not issue a usable AirDrop identity' + suffix + '.'
    if 'server didn\'t answer' in message or 'error sending request' in message:
        return 'Could not reach Apple. Check the connection and system clock.'
    if status and status[1].startswith('5'):
        return 'Apple’s verification service is unavailable' + suffix + '. Try again later.'
    if 'verification code was refused' in message:
        return 'Apple rejected the verification code' + suffix + '. Sign in again for a new code.'
    if number and number[1] == '-20970':
        return 'Apple declined the client request (Apple -20970). You can use Import AirDrop Identity instead.'
    if number and number[1] == '-27952':
        return 'Apple requires a newer sign-in client (Apple -27952). Import an AirDrop identity instead.'
    if submitted:
        return 'Apple could not complete sign-in after verification' + suffix + '.'
    hint = ' Check your Apple Account and password.' if number and number[1] == '-20101' else ''
    return 'Apple sign-in failed before a verification code was requested' + suffix + '.' + hint


class Account:
    deferred = False
    def __init__(self, engine):
        self.engine = engine
        self.phase = 'idle' if sys.platform.startswith('linux') else 'off'
        self.problem = ''
        self.pending = self.active = self.process = self.thread = self.timer = None
        self.renewing = False
        self.cancelled = threading.Event()
        self.answer = threading.Event()
        self.code = ''
        self.code_sent = True
        if engine.settings and self.phase != 'off':
            try:
                folder = Path(json.loads(contacts._read(engine.settings, 8 << 20))['folder'])
                if (folder.name == 'identity' and folder.parent.parent == self.base and
                        re.fullmatch('[a-f0-9]{32}', folder.parent.name) and not folder.parent.is_symlink()):
                    self.active = folder.parent
            except (OSError, ValueError, TypeError, KeyError):
                pass  # The engine reports any invalid settings and keeps sharing locked.

    @property
    def base(self):
        return self.engine.settings.parent / 'apple'

    @property
    def busy(self):
        return self.phase in ('preparing', 'signing', 'code', 'issuing', 'renewing', 'stopping')

    def _phase(self, phase):
        with self.engine.lock:
            if self.cancelled.is_set():
                raise LoginError('Sign-in cancelled.')
            self.phase = phase
            self.engine.emit()

    def schedule(self):
        if self.timer:
            self.timer.cancel()
        if not self.active or self.engine.stopped.is_set() or self.engine.loopback:
            return
        # WirDrop's --refresh checks the 10-day record and 30-day certificate margins.
        self.timer = threading.Timer(12 * 3600, self._due)
        self.timer.daemon = True
        self.timer.start()

    def _due(self):
        with self.engine.lock:
            engine = self.engine
            if not self.active or engine.stopped.is_set():
                return
            self.schedule()
            if self.busy:
                return
            if engine.job or engine.radio.state in ('starting', 'active', 'stopping'):
                if engine.profile and engine.profile.keep_airdrop:
                    self.deferred = True
                return
            self.deferred = False
            try:
                status = json.loads((self.active / 'identity/status.json').read_bytes())
                if (status['cert_not_after'] > time.time() + 30 * DAY and
                        status['record_valid_as_of'] + status['record_valid_seconds'] > time.time() + 10 * DAY):
                    return
            except (ValueError, OSError, TypeError, KeyError):
                pass
            self._start(None)

    def _start(self, request):
        self.problem = ''
        if not all(os.access(p, os.X_OK) for p in (PODMAN, KEYRING, HELPER)):
            self.problem = 'Direct sign-in needs the Linux appleid helper, Podman and libsecret (secret-tool).'
            return
        self.cancelled.clear()
        self.answer.clear()
        self.renewing = request is None
        self.phase = 'preparing' if request else 'renewing'
        self.thread = threading.Thread(target=self._run, args=(request,), name='Apple sign-in', daemon=True)
        self.thread.start()

    def cancel(self, closing=False):
        if closing and self.timer:
            self.timer.cancel()
        if self.renewing and not closing:
            return
        self.problem = ''
        if self.busy:
            self.phase = 'stopping'
            self.code = ''
            self.cancelled.set()
            self.answer.set()
            child = self.process
            if child:
                self._terminate(child)
        elif self.pending:
            self.phase = 'stopping'
            self.thread = threading.Thread(target=self._discard, args=(self.pending,), daemon=False)
            self.thread.start()

    def _discard(self, folder):
        try:
            _remove(folder)
        except (LoginError, OSError, subprocess.TimeoutExpired):
            self.problem = 'Could not clear the saved session. Unlock the system keyring and try again.'
        else:
            self.pending = None
        with self.engine.lock:
            self.phase = 'ready' if self.pending else 'idle'
            self.engine.emit()

    def command(self, cmd):
        action = cmd['action']
        engine = self.engine
        with engine.lock:
            if action == 'apple_cancel':
                self.cancel()
                return
            if self.phase == 'off' or engine.loopback:
                return
            if action == 'apple_code' and self.phase == 'code':
                code = cmd.pop('code', '').strip()
                if not re.fullmatch('[0-9]{6}', code):
                    self.problem = 'Enter the six-digit verification code.'
                    return
                self.code, self.phase, self.problem = code, 'signing', ''
                self.answer.set()
                return
            if self.busy or engine.job or engine.radio.state in ('starting', 'active', 'stopping'):
                raise ValueError('Finish sharing or signing in first.')
            if action == 'apple_login' and not self.active and not self.pending:
                account, password = cmd.pop('email', '').strip(), cmd.pop('password', '')
                if not account or not password:
                    self.problem = 'Enter your Apple Account and password.'
                    return
                self._start(dict(email=account, password=password))
            elif action == 'apple_renew' and self.active:
                self._start(None)
            elif action == 'apple_use' and self.pending:
                folder = self.pending / 'identity'
                contacts.Identity(folder).check()
            else:
                return
        if action == 'apple_use':
            engine._privacy(dict(action='contacts_import', path=str(folder)))
            with engine.lock:
                if engine.profile and engine.profile.folder == folder:
                    self.active, self.pending, self.phase = self.pending, None, 'idle'
                    self.schedule()

    def sign_out(self):
        if not self.active:
            return
        try:
            _remove(self.active)
        except (LoginError, OSError, subprocess.TimeoutExpired) as exc:
            raise OSError('Cannot remove the Apple session. Unlock the system keyring and try again.') from exc
        self.active = None
        self.problem = ''
        self.schedule()

    @staticmethod
    def _terminate(child):
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _exchange(self, folder, request, port, session=None):
        # No credentials in argv, environment, logs or snapshots.
        env = {**os.environ, 'APPLEID_OUT': str(folder), 'NANODROP_SESSION': session or folder.name}
        if request is None:
            env['APPLEID_FORCE'] = '1'
        with subprocess.Popen([HELPER, '--json' if request else '--refresh'], env=env, umask=0o077,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, encoding='utf-8', start_new_session=True) as child:
            def send(obj):
                child.stdin.write(json.dumps(obj) + '\n')
                child.stdin.flush()

            timer = threading.Timer(900, self._terminate, args=(child,))
            timer.daemon = True
            timer.start()
            result = None
            submitted = False
            try:
                with self.engine.lock:
                    self.process = child
                    if self.cancelled.is_set():
                        raise LoginError('Sign-in cancelled.')
                if request:
                    self._phase('signing')
                    send(request)
                    request.clear()
                for line in child.stdout:
                    obj = json.loads(line)
                    event = obj['ev']
                    if event == 'device':
                        send(_headers(port, self.cancelled))
                    elif event == 'need_code' and request is not None:
                        self.answer.clear()
                        self.code_sent = obj.get('sent', True)
                        self._phase('code')
                        if not self.answer.wait(180) or self.cancelled.is_set():
                            raise LoginError('Verification expired. Sign in again.')
                        send(dict(code=self.code))
                        submitted = True
                        self.code = ''
                    elif event == 'status' and obj.get('msg') == 'login ok':
                        self._phase('issuing')
                    elif event == 'error':
                        raise LoginError(_failure(obj.get('msg', ''), self.phase, submitted))
                    elif event in ('later', 'done'):
                        result = event
                if child.wait() or (request is not None and not result):
                    raise LoginError('Apple session unavailable. Check the keyring and sign in again.')
                return result
            finally:
                timer.cancel()
                self._terminate(child)
                self.process = None
                self.code = ''

    def _renew(self, folder, port):
        # A rejected response must not overwrite the last working identity.
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            stage = Path(temp)
            for item in ('session.plist', 'gs-token.txt'):
                if (folder / item).is_file():
                    shutil.copyfile(folder / item, stage / item)
            old, new = folder / 'identity', stage / 'identity'
            new.mkdir(mode=0o700)
            files = ('certificate.der', 'key.pk8.der', 'intermediate.der', 'validation_record.cms', 'hashes.txt', 'status.json')
            for name in files:
                if (old / name).is_file():
                    shutil.copy2(old / name, new / name)
            self._exchange(stage, None, port, session=folder.name)
            verified = contacts.Identity(new)
            with self.engine.lock:
                engine = self.engine
                if self.cancelled.is_set():
                    return
                if engine.profile and verified.record.account != engine.profile.record.account:
                    raise LoginError('The renewed identity belongs to a different account.')
                if engine.job or engine.radio.state in ('starting', 'active', 'stopping'):
                    raise LoginError('Finish sharing before renewing your identity.')
                for name in files:
                    if (new / name).is_file():
                        os.replace(new / name, old / name)
                if (stage / 'gs-token.txt').is_file():
                    os.replace(stage / 'gs-token.txt', folder / 'gs-token.txt')
                engine._load_identity()
                engine.peers.clear()
                engine.probing.clear()
                if engine.profile and engine.visible and not engine.discovery:
                    engine.visible = False
                    engine.resume()

    def _run(self, request):
        fresh = request is not None
        folder = self.base / secrets.token_hex(16) if fresh else self.active
        error = ''
        try:
            if fresh:
                folder.mkdir(mode=0o700, parents=True)
            with provider(self.base / 'device', self.cancelled) as port:
                if not fresh:
                    return self._renew(folder, port)
                if self._exchange(folder, request, port) == 'later':
                    if self.cancelled.wait(15):
                        return
                    self._exchange(folder, None, port)
            identity = contacts.Identity(folder / 'identity')
            identity.check()
            with self.engine.lock:
                if not self.cancelled.is_set():
                    self.pending, self.phase = folder, 'ready'
        except LoginError as exc:
            error = str(exc)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            error = 'Could not verify the Apple identity.' if isinstance(exc, ValueError) else 'Apple sign-in failed. Check Podman, the keyring and your connection.'
        finally:
            if request:
                request.clear()
            if fresh and folder != self.pending and folder.exists():
                try:
                    _remove(folder)
                except (OSError, LoginError, subprocess.TimeoutExpired):
                    error = 'Could not remove session data. Check the keyring.'
            with self.engine.lock:
                self.renewing = False
                self.problem = '' if self.cancelled.is_set() else error
                if self.phase != 'stopping' or self.cancelled.is_set():
                    self.phase = 'ready' if self.pending else 'idle'
                self.engine.emit()
