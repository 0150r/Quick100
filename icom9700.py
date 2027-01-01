"""Control an Icom IC-9700 over its Ethernet port (CI-V inside Icom's UDP protocol).

Standard library only. Only the control and CI-V streams are used, never audio.
"""
import collections
import queue
import socket
import struct
import threading
import time
from contextlib import contextmanager

MAIN, SUB = 0, 1
BAND_NAMES = ("Main", "Sub")

# Quick Data settings
QUICK_MAIN_HZ = 144_040_000
QUICK_SUB_HZ = 432_540_000
# DATA MOD input: 00=MIC 01=ACC 02=MIC,ACC 03=USB 04=MIC,USB 05=LAN
QUICK_DATA_MOD = 0x04


class RadioError(Exception):
    """Something went wrong; the message is suitable for showing to the user."""


class Rejected(RadioError):
    """The radio answered NG (FA) to a CI-V command."""


# --------------------------------------------------------------- UDP transport

IDLE, RETRANSMIT, PROBE, PRESENT, DISCONNECT, READY, PING = 0, 1, 3, 4, 5, 6, 7

# Icom's substitution table for the login fields, indexed from ASCII 32.
_PASSCODE = bytes.fromhex(
    "475d4c42662023464e57453d67766041" "6239592d687e7c657d4929727378216e"
    "5a5e4a3e712c2a543c3a634f43752779" "5b3570486b566f34326c30616d7b2f4b"
    "64382b2e50403f55333725772426746a"
    "28534d69225c443136583b7a515f52")


def passcode(text):
    out = bytearray(16)
    for i, char in enumerate(text[:16]):
        p = ord(char) + i
        if p > 126:
            p = 32 + p % 127
        out[i] = _PASSCODE[p - 32]
    return bytes(out)


class Stream:
    """One UDP stream: handshake, keep-alives, and resending on request."""

    def __init__(self, host):
        self.host = host
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", 0))
        self.sock.settimeout(0.05)
        self.local_port = self.sock.getsockname()[1]
        self.local_id = self.remote_id = bytes(4)
        self.inbox = queue.Queue()
        self.heard = time.monotonic()
        self._lock = threading.Lock()
        self._sent = collections.OrderedDict()
        self._seq = 1
        self._ping_seq = 0
        self._keepalive = False
        self._running = False
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def open(self, port):
        self.sock.connect((self.host, port))
        ip = socket.inet_aton(self.sock.getsockname()[0])
        self.local_id = ip[2:] + struct.pack(">H", self.local_port)
        self._running = True
        self._thread.start()
        reply = self.request(lambda: self.control(PROBE), lambda p: p[4] == PRESENT)
        self.remote_id = reply[8:12]
        self.request(lambda: self.control(READY, 1), lambda p: p[4] == READY)

    def start_keepalive(self):
        self.heard = time.monotonic()
        self._keepalive = True

    def close(self):
        if self._running:
            self.control(DISCONNECT)
            self._running = False
            self._thread.join(1)
        self.sock.close()

    def _header(self, length, kind, seq):
        return struct.pack("<IHH", length, kind, seq) + self.local_id + self.remote_id

    def _raw(self, packet):
        try:
            self.sock.send(packet)
        except OSError:
            pass  # A brief network failure; timeouts report a lasting one.

    def control(self, kind, seq=0):
        self._raw(self._header(16, kind, seq))

    def send(self, body=b""):
        """Send a sequenced packet, kept so the radio can ask for it again."""
        with self._lock:
            packet = self._header(16 + len(body), IDLE, self._seq) + body
            self._sent[self._seq] = packet
            if len(self._sent) > 500:
                self._sent.popitem(last=False)
            self._seq = (self._seq + 1) & 0xFFFF
            self._raw(packet)
        return packet

    def request(self, send, match, tries=6, timeout=0.5):
        """Call send() until a packet satisfying match() arrives."""
        for _ in range(tries):
            send()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    packet = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if match(packet):
                    return packet
        raise RadioError("No answer from %s. Check the address, and that the radio "
                         "is on with Network Control enabled." % self.host)

    def _loop(self):
        last_idle = last_ping = 0
        while self._running:
            try:
                packet = self.sock.recv(4096)
            except socket.timeout:
                packet = b""
            except OSError:
                packet = b""
                time.sleep(0.05)
            if len(packet) >= 16:
                self._receive(packet)
            now = time.monotonic()
            if self._keepalive and now - last_idle >= 0.1:
                self.send()
                last_idle = now
            if self._keepalive and now - last_ping >= 0.5:
                stamp = struct.pack("<BI", 0, int(now * 1000) & 0xFFFFFFFF)
                self._raw(self._header(21, PING, self._ping_seq) + stamp)
                self._ping_seq = (self._ping_seq + 1) & 0xFFFF
                last_ping = now

    def _receive(self, packet):
        kind, seq = struct.unpack_from("<HH", packet, 4)
        if kind == PING:
            if len(packet) >= 21 and packet[16] == 0:
                self._raw(self._header(21, PING, seq) + b"\x01" + packet[17:21])
            return  # Pings do not prove that the CI-V stream is still served.
        self.heard = time.monotonic()
        if kind == RETRANSMIT:
            if len(packet) == 16:
                self._resend(seq)
            for start, end in struct.iter_unpack("<HH", packet[16:16 + (len(packet) - 16) // 4 * 4]):
                for i in range(min(((end - start) & 0xFFFF) + 1, 500)):
                    self._resend((start + i) & 0xFFFF)
        elif kind != IDLE or len(packet) > 16:
            self.inbox.put(packet)

    def _resend(self, seq):
        with self._lock:
            packet = self._sent.get(seq)
        self._raw(packet or self._header(16, IDLE, seq))


class Session:
    """Logs in to the radio and carries CI-V frames."""

    TOKEN_REQUEST = b"\x12\x34"

    def __init__(self, host, username, password, port=50001):
        for label, text in (("Username", username), ("Password", password)):
            if not 1 <= len(text) <= 16 or not all(32 <= ord(c) <= 126 for c in text):
                raise RadioError(label + " must be 1 to 16 plain ASCII characters.")
        try:
            host = socket.gethostbyname(host)
        except (OSError, UnicodeError):
            raise RadioError("Cannot find a radio at '%s'." % host)
        self.token = None
        self._inner = 0
        self._civ_seq = 0
        self._renewed = time.monotonic()
        self.ctl = Stream(host)
        self.civ = Stream(host)
        try:
            self._connect(username, password, port)
        except BaseException:
            self.close()
            raise

    def _auth(self, kind, tail, token=bytes(4)):
        """Send a login/token/stream request; tail is everything from offset 0x20."""
        body = (struct.pack(">IBBH", 16 + len(tail), 1, kind, self._inner) + bytes(2)
                + self.TOKEN_REQUEST + token + tail)
        self._inner += 1
        return self.ctl.send(body)

    def _ask(self, kind, tail, match, token=bytes(4)):
        packet = self._auth(kind, tail, token)
        first = [True]

        def send():  # Already sent once; repeat the identical packet on timeout.
            if not first[0]:
                self.ctl._raw(packet)
            first[0] = False
        return self.ctl.request(send, match, tries=4, timeout=1)

    def _connect(self, username, password, port):
        self.ctl.open(port)
        tail = (bytes(32) + passcode(username) + passcode(password)
                + b"quick100".ljust(16, b"\0") + bytes(16))
        reply = self._ask(0, tail, lambda p: len(p) == 0x60)
        if reply[0x30:0x34] != bytes(4):
            if reply[0x30:0x34] == b"\xff\xff\xff\xfe":
                raise RadioError("The radio rejected the username or password.")
            raise RadioError("The radio refused the login. It may be in use by another program.")
        self.token = reply[0x1C:0x20]
        self.ctl.start_keepalive()

        caps = self._ask(2, bytes(32), lambda p: len(p) >= 0xA8 and (len(p) - 0x42) % 0x66 == 0,
                         self.token)
        identity, name = caps[0x42:0x52], caps[0x52:0x72]
        self.address = caps[0x94] or 0xA2

        # The radio wants audio settings even though that stream is never started.
        tail = (identity + bytes(16) + name + passcode(username) + bytes([1, 0, 4, 0])
                + struct.pack(">IIIII", 8000, 8000, self.civ.local_port,
                              self.civ.local_port + 1, 150) + b"\x01" + bytes(7))
        status = self._ask(3, tail, lambda p: len(p) == 0x50, self.token)
        if status[0x30:0x34] != bytes(4) or status[0x40]:
            raise RadioError("The radio refused the connection. Another program may be "
                             "connected; otherwise wait a minute and retry.")
        self.civ.open(struct.unpack_from(">H", status, 0x42)[0])
        self._open_close(4)
        self.civ.start_keepalive()
        time.sleep(0.25)  # The radio may flush replies meant for a previous client.

    def _open_close(self, magic):
        self.civ.send(b"\xc0\x01\x00" + struct.pack(">HB", self._civ_seq, magic))
        self._civ_seq = (self._civ_seq + 1) & 0xFFFF

    def close(self):
        """Release the session, or the radio stays 'busy' until it times out."""
        if self.civ._keepalive:
            self._open_close(0)
        if self.token:
            self._auth(1, bytes(32), self.token)
            time.sleep(0.3)  # Lets the radio ask for lost packets again.
        self.civ.close()
        self.ctl.close()

    def check(self):
        """Renew the login when due, and raise if the connection is gone."""
        now = time.monotonic()
        if now - self._renewed > 60:
            self._auth(5, bytes(32), self.token)
            self._renewed = now
        while not self.ctl.inbox.empty():
            p = self.ctl.inbox.get()
            if len(p) == 0x50 and p[0x40]:
                raise ConnectionError("The radio closed the connection.")
        if now - min(self.ctl.heard, self.civ.heard) > 5:
            raise ConnectionError("Lost contact with the radio.")

    def send_frame(self, payload):
        frame = b"\xfe\xfe" + bytes([self.address, 0xE0]) + payload + b"\xfd"
        self.civ.send(b"\xc1" + struct.pack("<H", len(frame))
                      + struct.pack(">H", self._civ_seq) + frame)
        self._civ_seq = (self._civ_seq + 1) & 0xFFFF

    def flush(self):
        while not self.civ.inbox.empty():
            self.civ.inbox.get()

    def frames(self, timeout):
        """Yield CI-V payloads addressed to us until the timeout."""
        prefix = b"\xfe\xfe\xe0" + bytes([self.address])
        deadline = time.monotonic() + timeout
        while True:
            try:
                packet = self.civ.inbox.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                return
            if len(packet) > 21 and packet[16] in (0xC0, 0xC1):
                for frame in packet[21:].split(b"\xfd"):
                    if frame.startswith(prefix):
                        yield frame[4:]


# --------------------------------------------------------------- radio commands

def to_bcd(hz):
    return bytes.fromhex("%010d" % hz)[::-1]


def from_bcd(data):
    return int(data[:5][::-1].hex())


def same_band(a, b):
    """The radio's bands (2 m, 70 cm, 23 cm) are far apart."""
    return abs(a - b) < 100_000_000


class Radio:
    def __init__(self, session):
        self.s = session

    def _command(self, payload, read=False, tries=3):
        """Send a command. Returns the reply data after the command for reads."""
        for _ in range(tries):
            self.s.check()
            self.s.flush()
            self.s.send_frame(payload)
            for reply in self.s.frames(0.7):
                if reply == b"\xfa":
                    raise Rejected("The radio rejected command %s." % payload.hex(" ").upper())
                if read and reply.startswith(payload) and len(reply) > len(payload):
                    return reply[len(payload):]
                if not read and reply == b"\xfb":
                    return b""
        raise RadioError("The radio did not answer a CI-V command.")

    def selected(self):
        return self._command(b"\x07\xd2", read=True)[0]

    def select(self, band):
        try:
            self._command(bytes([0x07, 0xD0 + band]))
        except Rejected:
            raise Rejected("Cannot select the %s band. Is Dualwatch on?" % BAND_NAMES[band])
        # Confirm, so a mix-up can never send a setting to the wrong band.
        if self.selected() != band:
            raise RadioError("The radio did not switch to the %s band." % BAND_NAMES[band])

    @contextmanager
    def _preserve_selection(self):
        before = self.selected()
        try:
            yield before
        finally:
            if self.selected() != before:
                self.select(before)

    def _frequency(self):
        return from_bcd(self._command(b"\x03", read=True))

    def _set_frequency(self, hz):
        try:
            self._command(b"\x05" + to_bcd(hz))
        except Rejected:
            raise Rejected("The radio rejected %.6f MHz." % (hz / 1e6))

    def read_both(self):
        """Return [main_hz, sub_hz]. Briefly selects the other band."""
        result = [0, 0]
        with self._preserve_selection() as current:
            result[current] = self._frequency()
            self.select(1 - current)
            result[1 - current] = self._frequency()
        return result

    def read_selected(self):
        """Return (band, hz) without touching the selection, or None if it changed."""
        band = self.selected()
        hz = self._frequency()
        return (band, hz) if self.selected() == band else None

    def step(self, band, delta):
        """Shift one band's frequency and return the resulting frequency."""
        with self._preserve_selection() as current:
            if current != band:
                self.select(band)
            self._set_frequency(self._frequency() + delta)
            return self._frequency()

    def quick_data(self):
        with self._preserve_selection():
            # Main and Sub cannot share a band, so free 2 m if Sub is on it.
            if same_band(self.read_both()[SUB], QUICK_MAIN_HZ):
                self._command(b"\x07\xb0", tries=1)  # Repeating would swap back.
            for band, hz in ((MAIN, QUICK_MAIN_HZ), (SUB, QUICK_SUB_HZ)):
                self.select(band)
                self._command(b"\x07")              # VFO (not memory) mode
                self._set_frequency(hz)
                self._command(b"\x06\x01\x01")      # USB, FIL1
                self._command(b"\x1a\x06\x01\x01")  # Data mode on, FIL1
                self._command(b"\x16\x40\x00")      # Noise Reduction off
            self._command(b"\x1a\x05\x01\x16" + bytes([QUICK_DATA_MOD]))
        result = self.read_both()
        if result != [QUICK_MAIN_HZ, QUICK_SUB_HZ]:
            raise RadioError("Quick Data was sent, but the radio reports other frequencies.")
        return result
