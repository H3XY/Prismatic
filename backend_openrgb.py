"""
Everything else: motherboards, RAM, graphics cards, coolers, fans, LED strips
and peripherals from hundreds of models, through OpenRGB (https://openrgb.org).

OpenRGB is a separate, free program that knows how to talk to that hardware
(including the low-level drivers RAM and graphics cards need, which don't
belong in Prismatic). When its SDK server is running, Prismatic connects to it
on this PC and sends it colors. Works in the background.

Written from the published SDK protocol description. Prismatic speaks protocol
version 4 and newer servers step down to it. All integers are little-endian;
colors are 4 bytes: red, green, blue, unused.

One worker thread owns the socket. The render loop only leaves the newest
frame for each device, so slow hardware (RAM, GPU) can't hold it up.
"""
import hashlib
import select
import socket
import struct
import threading
import time

import devices as dv

HOST, PORT = "127.0.0.1", 6742
PROTOCOL = 4
MAX_PACKET = 16 * 1024 * 1024

REQUEST_COUNT, REQUEST_DATA, REQUEST_VERSION, SET_CLIENT_NAME = 0, 1, 40, 50
DEVICE_LIST_UPDATED, RESIZE_ZONE, UPDATE_LEDS, SET_CUSTOM_MODE = 100, 1000, 1050, 1100

# OpenRGB device type -> (kind used for effects and drawing, label, frames per second)
# Hardware on the slow internal bus gets fewer updates.
TYPES = {
    0: ("motherboard", "Motherboard", 15), 1: ("ram", "Memory", 10), 2: ("gpu", "Graphics card", 10),
    3: ("cooler", "Cooler", 25), 4: ("strip", "LED strip", 25), 5: ("keyboard", "Keyboard", 30),
    6: ("mouse", "Mouse", 30), 7: ("mousepad", "Mousepad", 30), 8: ("other", "Headset", 25),
    9: ("other", "Headset stand", 25), 10: ("other", "Gamepad", 25), 11: ("other", "Light", 15),
    12: ("other", "Speaker", 25), 14: ("other", "Storage", 10), 15: ("case", "Case", 25),
    16: ("other", "Microphone", 25), 17: ("other", "Accessory", 25), 18: ("other", "Keypad", 25),
}
DESK_KINDS = ("keyboard", "mouse", "mousepad")
LIVE_MODES = ("direct", "custom")  # modes made for software control; others may write to the device's memory
EMPTY_CELL = 0xFFFFFFFF


def _key_names():
    """OpenRGB key name -> Chroma SDK (row, col), so effects target the right keys."""
    k = {"escape": (0, 1), "print screen": (0, 15), "scroll lock": (0, 16), "pause/break": (0, 17),
         "`": (1, 1), "-": (1, 12), "=": (1, 13), "backspace": (1, 14), "insert": (1, 15), "home": (1, 16),
         "page up": (1, 17), "num lock": (1, 18), "number pad /": (1, 19), "number pad *": (1, 20), "number pad -": (1, 21),
         "tab": (2, 1), "[": (2, 12), "]": (2, 13), "\\ (ansi)": (2, 14), "\\": (2, 14), "delete": (2, 15), "end": (2, 16),
         "page down": (2, 17), "number pad 7": (2, 18), "number pad 8": (2, 19), "number pad 9": (2, 20), "number pad +": (2, 21),
         "caps lock": (3, 1), ";": (3, 11), "'": (3, 12), "enter": (3, 14), "enter (ansi)": (3, 14),
         "number pad 4": (3, 18), "number pad 5": (3, 19), "number pad 6": (3, 20),
         "left shift": (4, 1), ",": (4, 10), ".": (4, 11), "/": (4, 12), "right shift": (4, 14), "up arrow": (4, 16),
         "number pad 1": (4, 18), "number pad 2": (4, 19), "number pad 3": (4, 20), "number pad enter": (4, 21),
         "left control": (5, 1), "left windows": (5, 2), "left alt": (5, 3), "space": (5, 7), "right alt": (5, 11),
         "right fn": (5, 12), "menu": (5, 13), "right control": (5, 14), "left arrow": (5, 15), "down arrow": (5, 16),
         "right arrow": (5, 17), "number pad 0": (5, 19), "number pad .": (5, 20)}
    k.update({f"f{i + 1}": (0, 3 + i) for i in range(12)})
    k.update({str((i + 1) % 10): (1, 2 + i) for i in range(10)})
    k.update({c: (2, 2 + i) for i, c in enumerate("qwertyuiop")})
    k.update({c: (3, 2 + i) for i, c in enumerate("asdfghjkl")})
    k.update({c: (4, 3 + i) for i, c in enumerate("zxcvbnm")})
    return k


KEY_NAMES = _key_names()


# ------------------------------------------------------------------ reading device descriptions
class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def _take(self, fmt):
        v = struct.unpack_from(fmt, self.data, self.pos)
        self.pos += struct.calcsize(fmt)
        return v[0] if len(v) == 1 else v

    def u16(self):
        return self._take("<H")

    def u32(self):
        return self._take("<I")

    def skip(self, n):
        if self.pos + n > len(self.data):
            raise ValueError("truncated device description")
        self.pos += n

    def text(self):
        n = self.u16()
        start = self.pos
        self.skip(n)
        return self.data[start:start + n].split(b"\0")[0].decode("utf-8", "replace")


def parse_controller(data, version):
    r = Reader(data)
    r.u32()  # data size
    c = {"type": r.u32(), "name": r.text()}
    c["vendor"] = r.text() if version >= 1 else ""
    c["description"], c["version"], c["serial"], c["location"] = r.text(), r.text(), r.text(), r.text()
    n_modes = r.u16()
    r.u32()  # active mode
    c["modes"] = []
    for _ in range(n_modes):
        c["modes"].append(r.text())
        # value, flags, speed min/max, [brightness min/max], colors min/max, speed, [brightness], direction, color mode
        r.skip(4 * (12 if version >= 3 else 9))
        r.skip(4 * r.u16())
    c["zones"], start = [], 0
    for _ in range(r.u16()):
        z = {"name": r.text(), "type": r.u32(), "min": r.u32(), "max": r.u32(), "count": r.u32(), "matrix": None}
        if r.u16():
            h, wd = r.u32(), r.u32()
            if h * wd > 100000:
                raise ValueError("unreasonable matrix size")
            z["matrix"] = (h, wd, [r.u32() for _ in range(h * wd)])
        if version >= 4:
            for _ in range(r.u16()):  # segments
                r.text()
                r.skip(12)
        z["start"] = start
        start += z["count"]
        c["zones"].append(z)
    c["leds"] = []
    for _ in range(r.u16()):
        c["leds"].append(r.text())
        r.u32()
    return c


# ------------------------------------------------------------------ devices
def build_leds(ctrl, kind, frame):
    """Place every LED: matrix zones as a grid, other zones as one row each.
    Returns (leds, preview styles)."""
    x, y, w, h = frame
    n = len(ctrl["leds"])
    uv = [(0.5, 0.5)] * n
    zones = [z for z in ctrl["zones"] if z["count"]]
    for zi, z in enumerate(zones):
        top, height = zi / len(zones), 1 / len(zones)
        if z["matrix"]:
            rows, cols, cells = z["matrix"]
            for i, cell in enumerate(cells):
                led = z["start"] + cell
                if cell != EMPTY_CELL and led < n:
                    uv[led] = ((i % cols + 0.5) / cols, top + (i // cols + 0.5) / rows * height)
        else:
            for i in range(z["count"]):
                if z["start"] + i < n:
                    uv[z["start"] + i] = ((i + 0.5) / z["count"], top + height / 2)
    leds, styles = [], []
    for i, (u, v) in enumerate(uv):
        key = None
        if kind == "keyboard":
            key = KEY_NAMES.get(ctrl["leds"][i].lower().replace("key: ", "", 1).strip())
        if key:
            u, v = (key[1] + 0.5) / 22, (key[0] + 0.5) / 6
        leds.append(dv.Led(x + u * w, y + v * h, u, v, key))
        styles.append("key" if key else "dot")
    return leds, styles


def device_id(ctrl):
    ident = "|".join((str(ctrl["type"]), ctrl["name"], ctrl["serial"], ctrl["location"]))
    return "openrgb:" + hashlib.sha1(ident.encode("utf-8")).hexdigest()[:10]


class OpenRGBDevice(dv.Device):
    def __init__(self, backend, index, ctrl, frame):
        kind, label, fps = TYPES[ctrl["type"]]
        leds, self._styles = build_leds(ctrl, kind, frame)
        super().__init__(device_id(ctrl), kind, ctrl["name"] or label, ctrl["vendor"] or label, "OpenRGB", leds)
        self.type_label = label
        self.backend, self.index, self.frame = backend, index, frame
        self.interval = 1 / fps
        # Zones whose LED count the user has to set (fans and strips on motherboard headers)
        self.zones = [{"index": i, "name": z["name"], "count": z["count"], "min": z["min"], "max": z["max"]}
                      for i, z in enumerate(ctrl["zones"]) if z["min"] != z["max"]]
        self.pending = None  # newest frame, waiting for the worker
        self.sent = None
        self.sent_at = 0.0
        self.claimed = False  # switched to its live-control mode yet?

    @property
    def available(self):
        return self.backend.connected

    def send(self, colors, bright):
        frame = bytearray()
        for c in colors:
            frame += bytes((max(0, min(255, int(c[0] * bright))), max(0, min(255, int(c[1] * bright))),
                            max(0, min(255, int(c[2] * bright))), 0))
        self.pending = bytes(frame)

    def preview_layout(self):
        return {"frame": self.frame, "shape": self.kind, "dots": list(enumerate(self._styles))}


# ------------------------------------------------------------------ backend
class OpenRGBBackend:
    name = "OpenRGB"

    def __init__(self, app_name, zone_sizes=None, port=PORT):
        self.app_name, self.port = app_name, port
        self.zone_sizes = {k: dict(v) for k, v in (zone_sizes or {}).items()}  # device id -> {zone index: LED count}
        self.enabled = True
        self.connected = False
        self.status = "Looking for OpenRGB…"
        self.skipped = []  # names of devices with no live-control mode
        self._devices = []
        self._driving = set()  # device ids the engine is using; only those are touched
        self._sock = None
        self._version = 0
        self._resizes = []
        self._list_changed = False
        self._stop = threading.Event()

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="openrgb").start()

    def stop(self):
        self._stop.set()

    def devices(self):
        return list(self._devices) if self.connected and self.enabled else []

    def set_driving(self, ids):
        self._driving = set(ids)

    def resize_zone(self, dev_id, zone_index, count):
        """Set how many LEDs hang off a header. Returns the count used, or None."""
        for d in self._devices:
            if d.id == dev_id:
                for z in d.zones:
                    if z["index"] == zone_index:
                        count = max(z["min"], min(z["max"], int(count)))
                        self._resizes.append((d.index, zone_index, count))
                        self.zone_sizes.setdefault(dev_id, {})[str(zone_index)] = count
                        return count
        return None

    # protocol ----------------------------------------------------------
    def _send(self, packet, body=b"", index=0):
        self._sock.sendall(struct.pack("<4sIII", b"ORGB", index, packet, len(body)) + body)

    def _read(self, n):
        buf = bytearray()
        while len(buf) < n:
            part = self._sock.recv(min(65536, n - len(buf)))
            if not part:
                raise ConnectionError("OpenRGB closed the connection")
            buf += part
        return bytes(buf)

    def _receive(self):
        magic, _, packet, size = struct.unpack("<4sIII", self._read(16))
        if magic != b"ORGB" or size > MAX_PACKET:
            raise ConnectionError("unexpected reply")
        body = self._read(size)
        if packet == DEVICE_LIST_UPDATED:
            self._list_changed = True
        return packet, body

    def _ask(self, packet, body=b"", index=0):
        self._send(packet, body, index)
        while True:  # notifications can arrive ahead of the reply
            got, reply = self._receive()
            if got == packet:
                return reply

    def _connect(self):
        self._sock = socket.create_connection((HOST, self.port), timeout=2)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock.settimeout(5)
        reply = self._ask(REQUEST_VERSION, struct.pack("<I", PROTOCOL))
        self._version = min(PROTOCOL, struct.unpack("<I", reply[:4])[0])
        self._send(SET_CLIENT_NAME, self.app_name.encode("utf-8") + b"\0")

    def _load_devices(self):
        count = struct.unpack("<I", self._ask(REQUEST_COUNT)[:4])[0]
        self._list_changed = False  # changes announced before this reply are already in it
        found, skipped, seen, inner = [], [], set(), 0
        for i in range(min(count, 256)):
            body = struct.pack("<I", self._version) if self._version >= 1 else b""
            try:
                ctrl = parse_controller(self._ask(REQUEST_DATA, body, i), self._version)
            except (struct.error, ValueError):
                continue  # one odd device shouldn't hide the rest
            if ctrl["type"] not in TYPES:
                continue
            if not any(m.strip().lower() in LIVE_MODES for m in ctrl["modes"]):
                skipped.append(ctrl["name"])
                continue
            kind = TYPES[ctrl["type"]][0]
            if kind in DESK_KINDS:
                frame = dv.DESK[kind]
            else:  # everything else lines up in rows below the desk
                frame = dv.inner_frame(inner)
                inner += 1
            dev = OpenRGBDevice(self, i, ctrl, frame)
            while dev.id in seen:
                dev.id += "x"  # identical twins that report no serial or location
            seen.add(dev.id)
            found.append(dev)
            for z in dev.zones:  # put back LED counts set earlier
                want = self.zone_sizes.get(dev.id, {}).get(str(z["index"]))
                if want is not None and want != z["count"] and z["min"] <= want <= z["max"]:
                    self._resizes.append((i, z["index"], want))
        self._devices, self.skipped = found, skipped

    def _apply_resizes(self):
        done, self._resizes = self._resizes, []
        for index, zone, count in done:
            self._send(RESIZE_ZONE, struct.pack("<ii", zone, count), index)
        return bool(done)

    def _push_frames(self):
        now = time.time()
        for d in self._devices:
            if d.id not in self._driving:
                d.pending = None
                d.claimed = False
                continue
            frame = d.pending
            if frame is None or now - d.sent_at < d.interval or (frame == d.sent and now - d.sent_at < 10):
                continue
            if not d.claimed:
                self._send(SET_CUSTOM_MODE, b"", d.index)
                d.claimed = True
            self._send(UPDATE_LEDS, struct.pack("<IH", 6 + len(frame), len(frame) // 4) + frame, d.index)
            d.sent, d.sent_at = frame, now

    def _close(self):
        self.connected = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._devices, self.skipped = [], []

    def _update_status(self):
        n = len(self._devices)
        self.status = f"Connected · {n} device{'s' if n != 1 else ''}" if n else "Connected, but OpenRGB found no devices"
        if self.skipped:
            self.status += f" ({len(self.skipped)} can't be controlled live)"

    def _run(self):
        while not self._stop.is_set():
            if not self.enabled:
                self._close()
                self.status = "Turned off"
                self._stop.wait(1)
                continue
            try:
                self._connect()
                self._load_devices()
                self.connected = True
                self._update_status()
                resized = 0
                while not self._stop.is_set() and self.enabled:
                    if self._apply_resizes():
                        resized += 1
                        self._list_changed = resized < 20  # the layout changed: read it again
                    elif resized and not self._list_changed:
                        resized = 0
                    if self._list_changed:
                        self._load_devices()
                        self._update_status()
                    self._push_frames()
                    while select.select([self._sock], [], [], 0.01)[0]:
                        self._receive()
            except (OSError, ConnectionError, struct.error) as e:
                was = self.connected
                self._close()
                self.status = ("Lost connection to OpenRGB — reconnecting…" if was
                               else "Not running — start OpenRGB with its SDK server on"
                               if isinstance(e, (ConnectionRefusedError, socket.timeout, TimeoutError))
                               else f"Couldn't talk to OpenRGB ({type(e).__name__})")
                self._stop.wait(4)
        self._close()
