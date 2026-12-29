"""Folio passes files directly to the desktop window, even without the user service."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import threading


LIMIT = 100 * 1024
EXECUTABLE = Path(__file__).resolve().parents[1] / 'nanodrop'


def validate(files):
    if not isinstance(files, list) or not 1 <= len(files) <= 256:
        raise ValueError('Choose between 1 and 256 files.')
    for name in files:
        if not isinstance(name, str) or not os.path.isabs(name):
            raise ValueError('Choose local files with absolute paths.')
        name.encode('utf-8')
        if not stat.S_ISREG(os.lstat(name).st_mode) or not os.access(name, os.R_OK):
            raise ValueError('Choose readable regular files.')
    return files


def decode(payload):
    if isinstance(payload, str):
        payload = payload.encode('utf-8')
    if len(payload) > LIMIT:
        raise ValueError('The selection is too large. Choose fewer files.')
    try:
        return validate(json.loads(payload.decode('utf-8')))
    except RecursionError as exc:
        raise ValueError('Invalid file selection.') from exc


def socket_path():
    directory = os.environ.get('XDG_RUNTIME_DIR')
    if not sys.platform.startswith('linux') or not directory or not os.path.isabs(directory):
        return None
    root = Path(directory)
    try:
        info = root.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None
    return root / 'nanodrop-share.sock'


def private_socket(info):
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def same_user(conn):
    _, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return uid == os.getuid()


def serve(server, callback):
    while True:
        try:
            conn, _ = server.accept()
        except OSError:  # shutdown wakes accept when the window closes
            return
        with conn:
            try:
                conn.settimeout(1)
                if same_user(conn):
                    # SOCK_SEQPACKET preserves message boundaries, including an oversize byte.
                    files = decode(conn.recv(LIMIT + 1))
                    conn.sendall(b'no' if callback(files) is False else b'ok')
            except (ValueError, OSError):
                continue


def bind(stack, path):
    import fcntl

    # Only the lock owner can retire a stale socket or remove its own on exit.
    lock = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, lock)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        old = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not private_socket(old):
            return None
        path.unlink()
    server = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
    server.bind(str(path))
    bound = path.lstat()

    def remove():
        try:
            if os.path.samestat(bound, path.lstat()):
                path.unlink()
        except FileNotFoundError:
            pass

    stack.callback(remove)
    path.chmod(0o600)
    server.listen(4)
    return server


@contextmanager
def listen(callback):
    """Yield whether this window owns the endpoint. Return False from callback to refuse."""
    path = socket_path()
    with ExitStack() as stack:
        try:
            server = bind(stack, path) if path else None
        except OSError:
            server = None
        if server is None:
            stack.close()
            yield False
            return
        thread = threading.Thread(target=serve, args=(server, callback), daemon=True)
        thread.start()
        try:
            yield True
        finally:
            server.shutdown(socket.SHUT_RDWR)
            thread.join()


def forward(payload):
    path = socket_path()
    if not path:
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(3)
        try:
            if not private_socket(path.lstat()):
                return False
            conn.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
        if not same_user(conn):
            return False
        conn.sendall(payload)
        if conn.recv(3) != b'ok':
            raise ValueError('Nanodrop could not accept the selection. Try again.')
        return True


def send(files, executable=EXECUTABLE):
    payload = json.dumps(validate(files), ensure_ascii=False, separators=(',', ':'))
    data = payload.encode('utf-8')
    if len(data) > LIMIT:
        raise ValueError('The selection is too large. Choose fewer files.')
    if forward(data):
        return True
    # Folio reaps the action's process group on exit. Give the new window its own session.
    subprocess.Popen([executable], env=dict(os.environ, NANODROP_SHARE=payload), start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return False


def main():
    try:
        forwarded = send(sys.argv[1:])
    except (OSError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}))
        return 1
    if forwarded and os.environ.get('HYPRLAND_INSTANCE_SIGNATURE'):
        try:
            subprocess.run(['omarchy', 'hyprland', 'focus', 'app', 'Nanodrop'], timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass  # The selection was delivered even if the compositor cannot raise the window.
    return 0


if __name__ == '__main__':
    sys.exit(main())
