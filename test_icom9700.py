"""Tests against a simulated IC-9700 on localhost. Run: python3 -m unittest"""
import random
import socket
import struct
import threading
import unittest

from icom9700 import (MAIN, SUB, Radio, RadioError, Rejected, Session, from_bcd, passcode,
                      same_band, to_bcd)

BANDS = ((144_000_000, 148_000_000), (430_000_000, 450_000_000), (1240_000_000, 1300_000_000))


class FakeRadio:
    def __init__(self, main=145_000_000, sub=435_000_000, loss=0.0):
        self.freq = [main, sub]
        self.mode = [b"\x05\x01", b"\x05\x01"]
        self.data = [b"\x00\x00", b"\x00\x00"]
        self.nr = [1, 1]
        self.sel = MAIN
        self.mod = None
        self.loss = loss
        self.rng = random.Random(1)
        self.log = []
        self.released = False
        self.dualwatch = True
        self.running = True
        self.socks, self.threads = [], []
        for role in ("ctl", "civ"):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            s.settimeout(0.05)
            self.socks.append(s)
            self.threads.append(threading.Thread(target=self.serve, args=(s, role), daemon=True))
        self.port, self.civ_port = (s.getsockname()[1] for s in self.socks)
        for t in self.threads:
            t.start()

    def stop(self):
        self.running = False
        for t in self.threads:
            t.join()
        for s in self.socks:
            s.close()

    def serve(self, s, role):
        got, high, out_seq = set(), 0, 1
        while self.running:
            try:
                p, peer = s.recvfrom(4096)
            except socket.timeout:
                continue
            length, kind, seq = struct.unpack_from("<IHH", p)
            assert length == len(p)

            def send(kind, seq, body=b""):
                s.sendto(struct.pack("<IHH", 16 + len(body), kind, seq) + b"RADI" + p[8:12] + body, peer)
            if kind == 3:
                send(4, 0)
            elif kind == 6:
                send(6, 1)
            elif kind == 7 and p[16] == 0:
                send(7, seq, b"\x01" + p[17:21])
            elif kind == 0:
                if self.rng.random() < self.loss:
                    continue
                if seq in got:
                    continue
                for missing in range(high + 1, seq):
                    if missing not in got:
                        send(1, missing)
                got.add(seq)
                high = max(high, seq)
                if len(p) == 16:
                    send(0, out_seq)
                    out_seq += 1
                    continue
                replies = self.auth(p) if role == "ctl" else self.civ(p)
                for body in replies:
                    if role == "civ" and self.rng.random() < self.loss:
                        continue
                    send(0, out_seq, body)
                    out_seq += 1

    def auth(self, p):
        kind = p[0x15]
        if kind == 0:
            ok = p[0x40:0x50] == passcode("user") and p[0x50:0x60] == passcode("secret")
            body = bytearray(0x50)
            body[0x0C:0x10] = b"TOKN"
            body[0x20:0x24] = bytes(4) if ok else b"\xff\xff\xff\xfe"
            return [bytes(body)]
        assert p[0x1C:0x20] == b"TOKN"
        if kind == 2:
            body = bytearray(0xA8 - 16)
            body[0x32:0x42] = b"IDENTITYIDENTITY"
            body[0x42:0x49] = b"IC-9700"
            body[0x84] = 0xA2
            return [bytes(body)]
        if kind == 3:
            assert len(p) == 0x90 and p[0x20:0x30] == b"IDENTITYIDENTITY"
            assert p[0x40:0x47] == b"IC-9700"
            body = bytearray(0x40)
            struct.pack_into(">H", body, 0x32, self.civ_port)
            return [bytes(body)]
        if kind == 1:
            self.released = True
        return []

    def civ(self, p):
        if p[16] == 0xC0:
            return []
        n, = struct.unpack_from("<H", p, 17)
        frame = p[21:]
        assert n == len(frame) and frame[:4] == b"\xfe\xfe\xa2\xe0" and frame[-1] == 0xFD
        self.log.append(frame[4:-1])
        reply = b"\xfe\xfe\xe0\xa2" + self.execute(frame[4:-1]) + b"\xfd"
        return [b"\xc1" + struct.pack("<H", len(reply)) + bytes(2) + reply]

    def execute(self, c):
        ok, ng = b"\xfb", b"\xfa"
        if c == b"\x07\xd2":
            return c + bytes([self.sel])
        if c in (b"\x07\xd0", b"\x07\xd1"):
            if c[1] == 0xD1 and not self.dualwatch:
                return ng
            self.sel = c[1] - 0xD0
        elif c == b"\x07\xb0":
            for pair in (self.freq, self.mode, self.data, self.nr):
                pair.reverse()
        elif c == b"\x03":
            return c + to_bcd(self.freq[self.sel])
        elif c[0] == 5:
            hz = from_bcd(c[1:])
            if not any(a <= hz <= b for a, b in BANDS) or same_band(hz, self.freq[1 - self.sel]):
                return ng
            self.freq[self.sel] = hz
        elif c[0] == 6:
            self.mode[self.sel] = c[1:]
        elif c[:2] == b"\x1a\x06":
            self.data[self.sel] = c[2:]
        elif c[:2] == b"\x16\x40":
            self.nr[self.sel] = c[2]
        elif c[:4] == b"\x1a\x05\x01\x16":
            self.mod = c[4]
        elif c != b"\x07":
            return ng
        return ok


class RadioTest(unittest.TestCase):
    def connect(self, password="secret", **kwargs):
        self.fake = FakeRadio(**kwargs)
        self.addCleanup(self.fake.stop)
        session = Session("127.0.0.1", "user", password, self.fake.port)
        self.addCleanup(session.close)
        return Radio(session)

    def check_quick(self, radio):
        self.assertEqual(radio.quick_data(), [144_040_000, 432_540_000])
        f = self.fake
        self.assertEqual(f.freq, [144_040_000, 432_540_000])
        self.assertEqual(f.mode, [b"\x01\x01"] * 2)
        self.assertEqual(f.data, [b"\x01\x01"] * 2)
        self.assertEqual(f.nr, [0, 0])
        self.assertEqual(f.mod, 4)

    def test_encoding(self):
        self.assertEqual(to_bcd(144_040_000).hex(), "0000044401")
        self.assertEqual(from_bcd(to_bcd(1_296_123_456)), 1_296_123_456)

    def test_read_both_keeps_selection(self):
        radio = self.connect()
        for band in (MAIN, SUB):
            self.fake.sel = band
            self.assertEqual(radio.read_both(), [145_000_000, 435_000_000])
            self.assertEqual(self.fake.sel, band)

    def test_step(self):
        radio = self.connect()
        self.assertEqual(radio.step(MAIN, 25), 145_000_025)
        self.assertEqual(radio.step(SUB, -500), 434_999_500)
        self.assertEqual(self.fake.freq, [145_000_025, 434_999_500])
        self.assertEqual(self.fake.sel, MAIN)

    def test_step_past_band_edge(self):
        radio = self.connect(sub=430_000_000)
        with self.assertRaises(Rejected):
            radio.step(SUB, -10)
        self.assertEqual(self.fake.sel, MAIN)

    def test_polling_never_changes_selection(self):
        radio = self.connect()
        self.fake.log.clear()
        self.assertEqual(radio.read_selected(), (MAIN, 145_000_000))
        self.assertEqual(set(self.fake.log), {b"\x07\xd2", b"\x03"})

    def test_quick_data_from_any_bands(self):
        two, seventy, twentythree = 145_000_000, 435_000_000, 1_296_000_000
        for main, sub in ((two, seventy), (seventy, two), (two, twentythree),
                          (twentythree, two), (seventy, twentythree), (twentythree, seventy)):
            with self.subTest(main=main, sub=sub):
                self.check_quick(self.connect(main=main, sub=sub))

    def test_sub_unavailable(self):
        radio = self.connect()
        self.fake.dualwatch = False
        with self.assertRaisesRegex(Rejected, "Dualwatch"):
            radio.step(SUB, 10)
        self.assertEqual(self.fake.freq, [145_000_000, 435_000_000])

    def test_packet_loss(self):
        radio = self.connect(loss=0.1)
        self.check_quick(radio)
        for _ in range(5):
            radio.step(SUB, 10)
        self.assertEqual(self.fake.freq[MAIN], 144_040_000)

    def test_wrong_password(self):
        with self.assertRaisesRegex(RadioError, "password"):
            self.connect(password="wrong")

    def test_close_releases_session(self):
        self.connect().s.close()
        self.assertTrue(self.fake.released)

    def test_lost_radio_is_noticed(self):
        radio = self.connect()
        self.fake.stop()
        radio.s.civ.heard -= 10
        with self.assertRaises(ConnectionError):
            radio.selected()


if __name__ == "__main__":
    unittest.main()
