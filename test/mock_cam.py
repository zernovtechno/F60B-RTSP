#!/usr/bin/env python3
"""Mock of the camera's sdv network server (TCP 6666 control + UDP 6669 video).

Implements just enough of the awbridge.py protocol to exercise rtspd end-to-end
on the host: login, keepalive ping, start command (0x1FF), BCDE UDP framing
with 1000-byte data chunks and a synthetic H.264 Annex-B stream.
"""
import socket, struct, sys, threading, time, random

SPS = bytes.fromhex("6742001f") + bytes(range(0x10, 0x10 + 24))   # NAL type 7
PPS = bytes.fromhex("68ce3c80")                                   # NAL type 8

TCP_PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 6666
UDP_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 6669
DROP_AFTER = float(sys.argv[3]) if len(sys.argv) > 3 else 0   # close TCP after N s


def log(*a):
    print("[mockcam %s]" % time.strftime("%H:%M:%S"), *a, flush=True)


class Cam:
    def __init__(self):
        self.seq = 0
        self.streaming = False
        self.client = None
        self.client_port = UDP_PORT
        self.lock = threading.Lock()
        self.got = []
        self.keepalives = 0
        self.gen = 0

    def send_msg(self, tcp, kind, payload=b""):
        tcp.sendall(b"\xab\xcd" + struct.pack(">HI", len(payload), kind) + payload)

    def udp_packet(self, kind, body):
        self.seq = (self.seq + 1) & 0xFFFF
        pkt = b"\xbc\xde" + struct.pack(">HHBB", len(body), self.seq, 0, kind) + body
        self.client.sendto(pkt, ("127.0.0.1", self.client_port))

    def send_frame(self, annexb, ms, drop=False):
        """Split frame into 1000-byte data packets; exactly N*1000 works too."""
        hdr = bytearray(16)
        struct.pack_into("<I", hdr, 12, ms)
        self.udp_packet(2, bytes(hdr))
        parts = [annexb[i:i + 1000] for i in range(0, len(annexb), 1000)]
        for i, part in enumerate(parts):
            if drop and i == 1:
                self.seq = (self.seq + 1) & 0xFFFF     # lost packet: seq gap
                continue
            self.udp_packet(1, part)

    def stream_loop(self, gen):
        ms = 1000
        n = 0
        while self.streaming and self.gen == gen:
            if n % 200 == 199:
                payload = b"\x41" + bytes(random.getrandbits(8) for _ in range(2500))
                self.send_frame(b"\0\0\0\1" + payload, ms, drop=True)
            elif n % 50 == 0:
                # exact multiple of 1000 bytes: flushed by the next frame header
                idr = bytes(random.getrandbits(8) for _ in range(5000 - 4 - 1))
                frame = b"\0\0\0\1" + b"\x65" + idr
                assert len(frame) == 5000
                self.send_frame(frame, ms)
            elif n % 30 == 0:
                idr = bytes(random.getrandbits(8) for _ in range(random.choice([3000, 4500, 6000])))
                frame = b"\0\0\0\1" + SPS + b"\0\0\0\1" + PPS + b"\0\0\0\1" + b"\x65" + idr
                self.send_frame(frame, ms)
            else:
                payload = bytes(random.getrandbits(8) for _ in range(random.choice([1400, 2500, 500])))
                frame = b"\0\0\0\1" + b"\x41" + payload
                self.send_frame(frame, ms)
            ms += 33
            n += 1
            time.sleep(0.033)
        log("stream loop stopped")

    def handle(self, tcp):
        buf = b""
        log("tcp connection from", tcp.getpeername())
        if DROP_AFTER:
            def dropper():
                time.sleep(DROP_AFTER)
                log("simulating camera link drop")
                try:
                    tcp.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                tcp.close()
            threading.Thread(target=dropper, daemon=True).start()
        while True:
            try:
                d = tcp.recv(65536)
            except OSError:
                break
            if not d:
                break
            buf += d
            while len(buf) >= 8:
                if buf[:2] != b"\xab\xcd":
                    buf = buf[1:]
                    continue
                size, kind = struct.unpack(">HI", buf[2:8])
                if len(buf) < 8 + size:
                    break
                body, buf = buf[8:8 + size], buf[8 + size:]
                self.got.append(kind)
                if kind == 0x110 and len(body) >= 129:
                    self.client_port = UDP_PORT + body[128]
                    log("login: client udp port offset %d -> %d" % (body[128], self.client_port))
                if kind == 0x112:
                    self.send_msg(tcp, 0x112)
                elif kind == 0x1FF:
                    log("start streaming requested")
                    self.streaming = True
                    self.gen += 1
                    threading.Thread(target=self.stream_loop, args=(self.gen,), daemon=True).start()
            if not self.streaming:
                continue
        log("tcp connection closed; kinds seen:", [hex(k) for k in sorted(set(self.got))])
        self.streaming = False

    def keepalive_loop(self):
        while True:
            try:
                d, a = self.client.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            self.keepalives += 1
            if self.keepalives <= 3 or self.keepalives % 20 == 0:
                log("keepalive #%d from %s: %s" % (self.keepalives, a, d.hex()))

    def run(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", TCP_PORT))
        s.listen(4)
        self.client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.client.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.client.bind(("127.0.0.1", UDP_PORT))
        self.client.settimeout(1)
        threading.Thread(target=self.keepalive_loop, daemon=True).start()
        log("listening on tcp", TCP_PORT, "udp (camera side)", UDP_PORT)
        while True:
            c, a = s.accept()
            threading.Thread(target=self.handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    Cam().run()
