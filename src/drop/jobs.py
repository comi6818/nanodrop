"""Shared transfer consent, cancellation and progress."""
import secrets
import socket
import threading
import time


class Job:
    def __init__(self, engine, sender, entries, incoming):
        self.engine = engine
        self.profile = engine.profile
        self.entries = entries
        self.total = sum(size for _, size in entries) if all(n >= 0 for _, n in entries) else 0
        self.token = secrets.token_hex(8)
        self.sock = None
        self.accepted = False
        self.decision = threading.Event()
        self.finished = threading.Event()
        self.cancelled = threading.Event()
        self.last = 0
        self.state = dict(token=self.token, phase='ask' if incoming else 'waiting', peer=sender,
                          files=[name for name, _ in entries], total=self.total, done=0)
        self.phase = 'receiving' if incoming else 'sending'

    def attach(self, sock):
        self.sock = sock
        if self.cancelled.is_set():
            raise InterruptedError('Cancelled')

    def cancel(self):
        self.cancelled.set()
        self.decision.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def progress(self, done):
        if self.cancelled.is_set():
            raise InterruptedError('Cancelled')
        now = time.monotonic()
        if now - self.last < 0.125 and done != self.total:
            return
        self.last = now
        with self.engine.lock:
            self.state.update(phase=self.phase, done=done)
            self.engine.emit()
