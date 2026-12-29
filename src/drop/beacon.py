"""Brief BLE wake for Everyone or an explicit contact search with AWDL present."""
import secrets
import threading


class Beacon(threading.Thread):
    def __init__(self, alert, prefixes=bytes(8)):
        super().__init__(daemon=True)
        self.alert = alert
        self.prefixes = prefixes
        self.tag = secrets.token_bytes(3)
        self.loop = None
        self.stopping = threading.Event()

    def payload(self):
        return b'\x05\x12\x40' + self.tag + bytes(4) + b'\x03' + self.prefixes + b'\x00'

    def stop(self):
        self.stopping.set()
        if self.loop:
            self.loop.quit()

    def run(self):
        try:
            import dbus
            import dbus.service
            from dbus.mainloop.glib import DBusGMainLoop
            from gi.repository import GLib
        except ImportError:
            self.alert('Bluetooth wake needs python-dbus and PyGObject. Open AirDrop on the other device.')
            return

        path = '/dev/nanodrop/wake'
        interface = 'org.bluez.LEAdvertisement1'
        manager = 'org.bluez.LEAdvertisingManager1'
        loop = self.loop = GLib.MainLoop()
        payload = self.payload()

        class Advertisement(dbus.service.Object):
            @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
            def GetAll(self, requested):
                if requested != interface:
                    return {}
                return {'Type': 'broadcast', 'ManufacturerData': dbus.Dictionary(
                    {dbus.UInt16(0x004C): dbus.ByteArray(payload)}, signature='qv')}

            @dbus.service.method(interface, in_signature='', out_signature='')
            def Release(self):
                loop.quit()

        def unavailable(*_):
            self.alert('Bluetooth wake unavailable. Open AirDrop on the other device.')
            loop.quit()

        bus = None
        timer = None
        try:
            bus = dbus.SystemBus(private=True, mainloop=DBusGMainLoop())
            objects = dbus.Interface(bus.get_object('org.bluez', '/'),
                                     'org.freedesktop.DBus.ObjectManager').GetManagedObjects(timeout=3)
            adapter = next((p for p, interfaces in objects.items() if manager in interfaces), None)
            if not adapter:
                return unavailable()
            ad = Advertisement(bus, path)
            api = dbus.Interface(bus.get_object('org.bluez', adapter), manager)
            api.RegisterAdvertisement(dbus.ObjectPath(path), {}, reply_handler=lambda: None,
                                      error_handler=unavailable, timeout=5)
            timer = GLib.timeout_source_new_seconds(12)
            timer.set_callback(lambda *_: loop.quit())
            timer.attach()
            if not self.stopping.is_set():
                loop.run()
            ad.remove_from_connection()
        except dbus.DBusException:
            unavailable()
        finally:
            if timer:
                timer.destroy()
            if bus:
                bus.close()  # BlueZ unregisters adverts owned by a disconnected client.
