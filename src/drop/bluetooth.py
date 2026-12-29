"""Opt-in, single-phone Bluetooth sharing for Linux. No IP transport."""
import secrets
import select
import socket
import sys
import threading
import time

import glider

SERVICE = '0000febb-0000-1000-8000-00805f9b34fb'
VERSION = 'adaf0100-4669-6c65-5472-616e73666572'
DATA = 'adaf0200-4669-6c65-5472-616e73666572'
ROOT = '/dev/nanodrop/glider'
GATT = 'org.bluez.GattManager1'
ADS = 'org.bluez.LEAdvertisingManager1'
AD = 'org.bluez.LEAdvertisement1'
CHAR = 'org.bluez.GattCharacteristic1'
OBJECTS = 'org.freedesktop.DBus.ObjectManager'


def snapshot(engine):
    if not sys.platform.startswith('linux'):
        return {}
    session = engine.bluetooth
    if not session:
        return dict(state='off')
    return dict(state=session.state, peer=session.peer, token=session.token, files=list(session.files))


def command(engine, cmd):
    with engine.lock:
        if engine.loopback or not engine.visible or engine.restricted or engine.job or not sys.platform.startswith('linux'):
            return
        session = engine.bluetooth
        if cmd['action'] == 'bluetooth_start' and not session:
            engine.bluetooth = Session(engine, glider.selection(cmd['paths']))
            engine.bluetooth.start()
        elif session and cmd.get('token') == session.token:
            if cmd['action'] == 'bluetooth_stop':
                session.stop()
            elif cmd['action'] == 'bluetooth_allow' and session.state == 'confirm':
                session.state = 'connected'
                session.allowed.set()


class Session(threading.Thread):
    def __init__(self, engine, files):
        super().__init__(name='Bluetooth files', daemon=True)
        self.engine, self.files = engine, files
        self.state = 'starting'
        self.token = secrets.token_hex(12)
        self.peer = self.device = self.message = ''
        self.stopping = threading.Event()
        self.allowed = threading.Event()
        self.writer: socket.socket | None = None
        self.notify: socket.socket | None = None
        self.worker: threading.Thread | None = None
        self.deadline = time.monotonic() + 15

    def stop(self, message=''):
        with self.engine.lock:
            if self.stopping.is_set():
                return
            self.message = message
            self.stopping.set()
            self.allowed.set()
            if self.writer:
                self.writer.close()

    def ready(self):
        with self.engine.lock:
            if self.state == 'starting':
                self.state = 'waiting'
                self.deadline = time.monotonic() + 600
                self.engine.emit()

    def subscribe(self, device, mtu):
        with self.engine.lock:
            if self.device or self.stopping.is_set() or mtu < 23:
                raise ValueError('Bluetooth session unavailable.')
            self.device = device
            self.peer = device.rsplit('/dev_', 1)[-1].replace('_', ':')
            self.state = 'confirm'
            self.deadline = time.monotonic() + 75
            self.notify, remote = socket.socketpair(type=socket.SOCK_SEQPACKET)
            self.notify.settimeout(5)
            reader, self.writer = socket.socketpair()
            self.writer.setblocking(False)
            self.worker = threading.Thread(target=self.serve, args=(reader, mtu), daemon=True)
            self.worker.start()
            self.engine.emit()
            return remote

    def write(self, device, value):
        if not self.writer or device != self.device or self.stopping.is_set():
            raise ValueError('Bluetooth device does not own this connection.')
        try:
            self.writer.sendall(value)
        except OSError:
            self.stop('Bluetooth device sent too much data. Reconnect to try again.')
            raise

    def serve(self, reader, mtu):
        with reader:
            self.allowed.wait()
            if self.stopping.is_set():
                return
            try:
                glider.Transfer(self.engine, self.files, self.peer, reader, self.notify, mtu).run()
            except (OSError, ValueError) as exc:
                self.stop(str(exc))
            finally:
                self.stop()

    def tick(self):
        if self.stopping.is_set():
            return False
        if self.state != 'connected' and time.monotonic() >= self.deadline:
            self.stop('Bluetooth sharing timed out.')
        elif self.notify and select.select([self.notify], [], [], 0)[0]:
            self.stop('Bluetooth device disconnected.')
        return not self.stopping.is_set()

    def run(self):
        try:
            import dbus
            import dbus.service
            from dbus.mainloop.glib import DBusGMainLoop
            from gi.repository import GLib
        except ImportError:
            self.stop('Install python-dbus and python-gobject to share over Bluetooth.')
        else:
            bus = None
            try:
                bus = dbus.SystemBus(private=True, mainloop=DBusGMainLoop())
                _register(self, bus, dbus, GLib)
            except dbus.DBusException as exc:
                self.stop('Bluetooth unavailable. Check BlueZ and Bluetooth power. ' + exc.get_dbus_name())
            finally:
                if bus:
                    bus.close()
        finally:
            self.stop()
            if self.worker:
                self.worker.join()
            if self.notify:
                self.notify.close()
            with self.engine.lock:
                if self.engine.bluetooth is self:
                    self.engine.bluetooth = None
                    if self.message:
                        self.engine.notice = self.message
                    self.engine.emit()


def _register(session, bus, dbus, GLib):
    owner = bus.get_name_owner('org.bluez')
    objects = dbus.Interface(bus.get_object(owner, '/'), OBJECTS).GetManagedObjects(timeout=4)
    adapter = next((path for path, attrs in objects.items() if GATT in attrs and ADS in attrs
                    and attrs.get('org.bluez.Adapter1', {}).get('Powered')), None)
    if not adapter:
        return session.stop('Turn on a Bluetooth adapter with BLE peripheral support.')
    manager = bus.get_object(owner, adapter)
    loop = GLib.MainLoop()
    service = dbus.ObjectPath(ROOT + '/service')
    version = dbus.ObjectPath(service + '/version')
    data = dbus.ObjectPath(service + '/data')
    advert = dbus.ObjectPath('/dev/nanodrop/advert')

    def authorize(sender, options):
        device = str(options.get('device', ''))
        if (sender != owner or not device.startswith(adapter + '/dev_') or options.get('link') != 'LE'
                or options.get('offset') or options.get('prepare-authorize')):
            raise dbus.DBusException('Invalid connection', name='org.bluez.Error.NotAuthorized')
        return device

    class Application(dbus.service.Object):
        @dbus.service.method(OBJECTS, in_signature='', out_signature='a{oa{sa{sv}}}')
        def GetManagedObjects(self):
            return {
                service: {'org.bluez.GattService1': {'Primary': True, 'UUID': SERVICE}},
                version: {CHAR: {'Service': service, 'UUID': VERSION, 'Flags': ['encrypt-read']}},
                data: {CHAR: {'Service': service, 'UUID': DATA, 'NotifyAcquired': False,
                              'Flags': ['encrypt-write', 'write-without-response', 'encrypt-notify']}},
            }

    class Version(dbus.service.Object):
        @dbus.service.method(CHAR, in_signature='a{sv}', out_signature='ay', sender_keyword='sender')
        def ReadValue(self, options, sender=None):
            authorize(sender, options)
            return dbus.ByteArray(b'\x04\x00\x00\x00')

    class Channel(dbus.service.Object):
        # A per-connection FD prevents another subscriber receiving file bytes.
        # Never fall back to broadcasting PropertiesChanged notifications.
        @dbus.service.method(CHAR, in_signature='a{sv}', out_signature='hq', sender_keyword='sender')
        def AcquireNotify(self, options, sender=None):
            device = authorize(sender, options)
            mtu = int(options['mtu'])
            try:
                with session.subscribe(device, mtu) as remote:
                    return dbus.types.UnixFd(remote), dbus.UInt16(mtu)
            except (ValueError, OSError) as exc:
                raise dbus.DBusException(str(exc), name='org.bluez.Error.Failed') from exc

        @dbus.service.method(CHAR, in_signature='aya{sv}', out_signature='', sender_keyword='sender', byte_arrays=True)
        def WriteValue(self, value, options, sender=None):
            device = authorize(sender, options)
            try:
                session.write(device, value)
            except (ValueError, OSError) as exc:
                raise dbus.DBusException(str(exc), name='org.bluez.Error.NotAuthorized') from exc

    class Advertisement(dbus.service.Object):
        @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
        def GetAll(self, interface):
            if interface == AD:
                return {'Type': 'peripheral', 'ServiceUUIDs': [SERVICE], 'LocalName': 'Nanodrop', 'Discoverable': True}
            return {}

        @dbus.service.method(AD, in_signature='', out_signature='', sender_keyword='sender')
        def Release(self, sender=None):
            if sender == owner:
                session.stop('Bluetooth advertising ended.')

    exported = [Application(bus, ROOT), Version(bus, version), Channel(bus, data), Advertisement(bus, advert)]

    def failed(exc):
        session.stop('Cannot start Bluetooth sharing. ' + exc.get_dbus_name())

    def advertise():
        if not session.stopping.is_set():
            dbus.Interface(manager, ADS).RegisterAdvertisement(advert, {}, reply_handler=session.ready,
                                                               error_handler=failed, timeout=6)

    def tick(*_):
        if session.tick():
            return True
        loop.quit()
        return False

    timer = GLib.timeout_source_new(200)
    timer.set_callback(tick)
    timer.attach()
    try:
        dbus.Interface(manager, GATT).RegisterApplication(dbus.ObjectPath(ROOT), {}, reply_handler=advertise,
                                                         error_handler=failed, timeout=6)
        loop.run()
    finally:
        timer.destroy()
        for obj in exported:
            obj.remove_from_connection()
