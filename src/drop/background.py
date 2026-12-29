"""The user service owns discovery, transfers and approvals between UI connections."""
import asyncio
import fcntl
import json
import os
import signal
import socket
import stat
import struct

from notifications import Notifications
from service import freeze


def ready():
    address = os.environ.get('NOTIFY_SOCKET')
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b'READY=1', '\0' + address[1:] if address.startswith('@') else address)


class Background:
    def __init__(self, service, engine):
        self.service = service
        self.engine = engine
        self.loop = asyncio.get_running_loop()
        self.engine.publish = self.publish
        self.client = None
        self.notifications = None if engine.loopback else Notifications(engine)
        self.retry = None
        self.closing = False

    def publish(self, state):
        # Serialize under the engine lock, before the next progress update mutates the job.
        job = state.get('job')
        packet = (json.dumps(state, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        self.loop.call_soon_threadsafe(self.deliver, packet, dict(job) if job else None, state['contacts'],
                                       state['keep_airdrop'] and state['visible'] and state['radio'] == 'ready')

    def maintain(self):
        self.retry = None
        if self.closing:
            return
        engine = self.engine
        with engine.lock:
            radio = engine.radio
            if (engine.loopback or engine.stopped.is_set() or not engine.visible or not engine.profile
                    or not engine.profile.keep_airdrop or radio.state != 'ready'):
                return
            if not engine.job and engine.account.deferred:
                engine.account._due()
            if engine.job or engine.account.busy or engine.account.pending or radio.blocked:
                return
            try:
                engine.profile.check()
                radio.start(background=True)
            except (ValueError, OSError) as exc:
                radio.last_failure = True
                radio.message = str(exc)
            engine.emit()

    def deliver(self, packet, job, contacts, keep):
        if self.closing:
            return
        if self.client:
            if self.client.transport.get_write_buffer_size() > 1024 * 1024:
                self.client.close()
            else:
                self.client.write(packet)
        if self.notifications:
            self.notifications.update(job, contacts, self.client is not None)
        if keep and not self.retry:
            # The helper owns a bounded lease even if the daemon crashes. Give
            # it time to release the previous lease and back off on failure.
            delay = 60 if self.engine.radio.last_failure else 1
            self.retry = self.loop.call_later(delay, self.maintain)
        elif not keep and self.retry:
            self.retry.cancel()
            self.retry = None

    async def handle(self, reader, writer):
        sock = writer.get_extra_info('socket')
        _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if self.closing or uid != os.getuid() or self.client:
            writer.write(b'{"fatal":"Nanodrop is already open in another window."}\n')
            writer.close()
            return
        self.client = writer
        handoff = None
        try:
            self.engine.emit()
            while line := await reader.readline():
                try:
                    cmd = json.loads(line)
                    action = cmd['action']
                    if action == 'prepare_stop':
                        handoff = freeze(self.engine)
                        writer.write((json.dumps(dict(handoff=handoff)) + '\n').encode())
                        await writer.drain()
                        await reader.read()
                        return
                    if action in ('pause', 'resume'):
                        with self.engine.lock:
                            if self.engine.job:
                                continue
                            self.service.set_visible(action == 'resume')
                            if action == 'pause':
                                self.engine.visible = False
                    await asyncio.to_thread(self.engine.command, cmd)
                    del line, cmd
                except (OSError, ValueError, KeyError) as exc:
                    self.engine.alert(str(exc))
        except (ConnectionError, ValueError):
            pass
        finally:
            self.client = None
            with self.engine.lock:
                self.engine.cloud.clear()
                self.engine.account.cancel()
            writer.close()
            if not self.closing:
                if handoff is not None:
                    with self.engine.lock:
                        self.engine.visible = handoff
                self.engine.emit()

    async def run(self):
        done = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.loop.add_signal_handler(sig, done.set)
        path = self.service.socket
        # Hold a process lock before removing any stale socket left after a crash.
        with path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.exists() and stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(path))
                path.chmod(0o600)
                sock.setblocking(False)
                try:
                    self.engine.start(not self.service.paused.exists())
                    async with await asyncio.start_unix_server(self.handle, sock=sock, limit=1024 * 1024) as server:
                        try:
                            ready()
                            await done.wait()
                        finally:
                            # Server.wait_closed() waits for connected controllers on Python 3.12+.
                            self.closing = True
                            server.close()
                            if self.client:
                                self.client.transport.abort()
                finally:
                    if self.retry:
                        self.retry.cancel()
                    if self.notifications:
                        await self.notifications.close()
                    path.unlink(missing_ok=True)
                    await asyncio.to_thread(self.engine.close)


async def run(service, engine):
    await Background(service, engine).run()
