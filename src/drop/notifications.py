"""Desktop consent and transfer results for the background service."""
import asyncio
from contextlib import asynccontextmanager, suppress
from html import escape
import sys


_NOTIFY = ('notify-send', '--app-name=Nanodrop')


def _text(value, limit=64):
    # Keep sender-controlled markup, newlines and bidi overrides out of the prompt.
    clean = ''.join(c if c.isprintable() else ' ' for c in value[:limit])
    return escape(' '.join(clean.split()), quote=False) + ('…' if len(value) > limit else '')


def _files(job):
    names = job['files']
    label = _text(names[0]) if names else ''
    if len(names) > 1:
        label += f' and {len(names) - 1} more'
    total = job['total']
    if total > 0:
        label += f' ({total:,} bytes)'
    return label


def _stop(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()


@asynccontextmanager
async def _process(*args, capture=False):
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        yield process
    finally:
        _stop(process)
        await process.wait()


async def _withdraw(number):
    # Stopping notify-send alone leaves the shell's buttons visible.
    async with _process('busctl', '--user', '--timeout=1s', 'call', 'org.freedesktop.Notifications',
                        '/org/freedesktop/Notifications', 'org.freedesktop.Notifications',
                        'CloseNotification', 'u', str(number)) as process:
        await asyncio.wait_for(process.wait(), 2)


class Notifications:
    def __init__(self, engine):
        self.engine = engine
        self.tasks = set()
        self.request = None
        self.listener = None
        self.result = None
        self.closed = False

    def _start(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task):
        self.tasks.remove(task)
        try:
            task.result()
        except (OSError, ValueError, asyncio.TimeoutError) as exc:
            print(f'Cannot handle transfer notification: {exc}', file=sys.stderr)

    def _clear(self):
        self.request = None
        if self.listener:
            _stop(self.listener)
            self.listener = None

    def update(self, job, contacts, attached):
        if self.closed:
            return
        phase = job['phase'] if job else None
        request = job['token'] if phase == 'ask' else None
        if request != self.request:
            self._clear()
            self.request = request
            if request:
                sender = 'Verified Apple ID · Device name' if contacts == 'verified' else 'Unverified sender'
                body = f"{sender} {_text(job['peer'])}\n{_files(job)}"
                self._start(self._ask(request, body))
        if phase in ('received', 'error') and job['token'] != self.result:
            # A later detach must not replay a result already shown in the app.
            self.result = job['token']
            if not attached:
                title = 'Files received' if phase == 'received' else 'Transfer failed'
                detail = _text(job.get('detail', ''), 128) or _files(job)
                self._start(self._show(title, f"{_text(job['peer'])}\n{detail}"))

    async def _show(self, title, body):
        async with _process(*_NOTIFY, '--', title, body) as process:
            if await asyncio.wait_for(process.wait(), 2):
                raise OSError('notify-send failed')

    async def _ask(self, token, body):
        if token != self.request:
            return
        # Read the ID immediately, even with stdout piped and no action yet.
        async with _process('stdbuf', '-oL', *_NOTIFY, '--print-id', '--expire-time=75000',
                            '--action=accept=Accept', '--action=decline=Decline', '--',
                            'Incoming file request', body, capture=True) as process:
            line = await asyncio.wait_for(process.stdout.readline(), 2)
            if not line.strip().isdigit():
                raise OSError('notify-send did not return a notification ID')
            number = int(line)
            try:
                # While the ID was in flight the sender or the app may have acted.
                if token != self.request:
                    return
                self.listener = process
                output, _ = await asyncio.wait_for(process.communicate(), 75)
                action = output.strip()
                if token == self.request and process.returncode == 0 and action in (b'accept', b'decline'):
                    await asyncio.to_thread(self.engine.command, dict(action=action.decode(), token=token))
            finally:
                if self.listener is process:
                    self.listener = None
                await _withdraw(number)

    async def close(self):
        self.closed = True
        self._clear()
        await asyncio.gather(*self.tasks, return_exceptions=True)
