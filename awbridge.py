#!/usr/bin/env python3
"""Rekam A320: window with a Record button, plus the live view as RTSP.

    python awbridge.py [camera address]

    rtsp://<this computer>:8554/live
"""
import argparse, base64, queue, random, re, select, socket
import struct, threading, time
import tkinter as tk
from tkinter import messagebox, ttk


START = b"\0\0\0\1"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- frame fan-out
class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.subs = {}
        self.sps = self.pps = None
        self.ready = threading.Event()
        self.last_ts, self.offset = 0, 0

    def subscribe(self):
        s = {"q": queue.Queue(maxsize=90), "need_key": True}
        with self.lock:
            self.subs[id(s)] = s
        return s

    def unsubscribe(self, s):
        with self.lock:
            self.subs.pop(id(s), None)

    def resync(self):
        with self.lock:
            for s in self.subs.values():
                s["need_key"] = True

    def publish(self, data, cam_ms):
        for nal in re.split(b"\0\0\0?\1", data):
            if nal:
                self._nal(nal, cam_ms)

    def _nal(self, nal, cam_ms):
        kind = nal[0] & 31
        if kind == 7:
            self.sps = nal
            return
        if kind == 8:
            self.pps = nal
            if self.sps:
                self.ready.set()
            return
        if not self.ready.is_set():
            return
        ts = cam_ms + self.offset
        if not 0 <= ts - self.last_ts < 2000:      # camera restarted its clock
            self.offset = self.last_ts + 33 - cam_ms
            ts = cam_ms + self.offset
        self.last_ts = ts
        with self.lock:
            for s in self.subs.values():
                if s["need_key"] and kind != 5:
                    continue
                nals = [self.sps, self.pps, nal] if kind == 5 else [nal]
                try:
                    s["q"].put_nowait((ts, nals))
                    s["need_key"] = False
                except queue.Full:                 # slow viewer: skip to a key frame
                    s["need_key"] = True


HUB = Hub()


# ---------------------------------------------------------------- camera side
def msg(kind, payload=b""):
    return b"\xab\xcd" + struct.pack(">HI", len(payload), kind) + payload


class Assembler:
    """UDP packet: BC DE, length, sequence, client, type (2 = frame header, 1 = data)."""

    def __init__(self):
        self.seq, self.buf, self.ms = None, None, 0

    def feed(self, p):
        if len(p) < 8 or p[:2] != b"\xbc\xde":
            return
        size, seq, _, kind = struct.unpack(">HHBB", p[2:8])
        body = p[8:8 + size]
        if self.seq is not None and seq != (self.seq + 1) & 0xFFFF:
            self.buf = None
            HUB.resync()
        self.seq = seq
        if kind == 2:
            self.flush()                           # frame of exactly N*1000 bytes
            self.buf = bytearray()
            self.ms = struct.unpack_from("<I", body, 12)[0] if size >= 16 else 0
        elif kind == 1 and self.buf is not None:
            self.buf += body
            if size < 1000:
                self.flush()

    def flush(self):
        if self.buf:
            HUB.publish(bytes(self.buf), self.ms)
        self.buf = None


CMD_RECORD, REPLY_RECORD = 0xA03A, 0xA03B
CMD_CARD, REPLY_CARD = 0xA02A, 0xA02B


class Camera(threading.Thread):
    """One connection to the camera (reconnects until stop() is called).

    Talks to the window only through self.events; the window asks for
    recording through self.commands.
    """

    def __init__(self, ip):
        super().__init__(daemon=True)
        self.ip = ip
        self.events, self.commands = queue.Queue(), queue.Queue()
        self.stopping = threading.Event()
        self.recording = False

    def stop(self):
        self.stopping.set()

    def run(self):
        while not self.stopping.is_set():
            try:
                self.session()
            except OSError as e:
                log("camera:", e)
                self.events.put(("lost", str(e)))
            HUB.resync()
            self.stopping.wait(3)

    def session(self):
        with socket.create_connection((self.ip, 6666), timeout=5) as tcp, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            udp.bind((tcp.getsockname()[0], 6669))
            tcp.sendall(msg(0x110, b"admin".ljust(129, b"\0")) + msg(0x112))
            t = time.localtime()
            clock = struct.pack("<6I", t.tm_sec, t.tm_min, t.tm_hour,
                                t.tm_mday, t.tm_mon, t.tm_year).ljust(36, b"\0")
            setup = [msg(0x1B39, struct.pack("<I", 0x1B39)), msg(0xA03E, b"\1\0\0\0"),
                     msg(0xA034, bytes(4)), msg(0xA011, clock), msg(CMD_CARD, bytes(4))]
            start = last_video = time.time()
            step = 0
            next_alive = next_ping = next_udp = 0
            next_card = None
            pending = None                      # (wanted state, deadline)
            asm, buf = Assembler(), b""
            while not self.commands.empty():    # forget clicks made while offline
                self.commands.get()
            log("connected to camera", self.ip)
            while not self.stopping.is_set():
                now = time.time()
                if step == 0 and now - start > 0.7:
                    tcp.sendall(b"".join(setup))
                    step = 1
                if step == 1 and now - start > 2.3:
                    tcp.sendall(msg(0x1FF, bytes(8)))
                    step, last_video = 2, now
                    self.events.put(("connected", None))
                if step and now >= next_alive:
                    tcp.sendall(msg(0x1B39, struct.pack("<I", 0x1B39)))
                    next_alive = now + 2.5
                if now >= next_ping:
                    tcp.sendall(msg(0x112))
                    next_ping = now + 5
                if step == 2 and now >= next_udp:
                    udp.sendto(bytes.fromhex("bcde000000000005"), (self.ip, 6669))
                    next_udp = now + 3

                if step == 2 and pending is None and not self.commands.empty():
                    wanted = self.commands.get()
                    tcp.sendall(msg(CMD_RECORD, struct.pack("<I", wanted)))
                    pending = (wanted, now + 8)
                if pending and now > pending[1]:
                    pending = None
                    self.events.put(("error", "Камера не ответила на команду записи"))
                if next_card and now >= next_card:
                    tcp.sendall(msg(CMD_CARD, bytes(4)))
                    next_card = now + 10 if self.recording else None

                # do not drop the connection over a video pause while recording
                if step == 2 and not self.recording and pending is None and now - last_video > 10:
                    raise OSError("нет видео 10 с (не открыт ли диалог на экране камеры?)")

                for s in select.select([tcp, udp], [], [], 0.2)[0]:
                    if s is udp:
                        try:
                            data, addr = udp.recvfrom(65535)
                        except ConnectionResetError:
                            continue
                        if addr[0] == self.ip:
                            asm.feed(data)
                            last_video = now
                        continue
                    data = tcp.recv(65536)
                    if not data:
                        raise OSError("камера закрыла соединение")
                    buf += data
                    while len(buf) >= 8:
                        size, kind = struct.unpack(">HI", buf[2:8])
                        if len(buf) < 8 + size:
                            break
                        body, buf = buf[8:8 + size], buf[8 + size:]
                        if kind == 0x112:
                            tcp.sendall(msg(0x113))
                        elif kind == REPLY_RECORD and pending and size >= 4:
                            wanted, pending = pending[0], None
                            code = struct.unpack("<I", body[:4])[0]
                            if code == 0:
                                self.recording = bool(wanted)
                                self.events.put(("recording", self.recording))
                                last_video, next_card = now, now + 1
                            else:
                                self.events.put(("error", "Камера отклонила команду (код %d)" % code))
                        elif kind == REPLY_CARD and size >= 12:
                            free, _, total = struct.unpack("<3I", body[:12])
                            self.events.put(("card", (free, total)))


# ---------------------------------------------------------------- RTSP server
def rtp_payloads(nal, limit=1400):
    if len(nal) <= limit:
        yield nal
        return
    head, body = nal[0], nal[1:]
    for i in range(0, len(body), limit - 2):
        flags = (0x80 if i == 0 else 0) | (0x40 if i + limit - 2 >= len(body) else 0)
        yield bytes([(head & 0xE0) | 28, flags | (head & 31)]) + body[i:i + limit - 2]


def rtsp_client(conn, addr):
    rf = conn.makefile("rb")
    send_lock = threading.Lock()
    stop = threading.Event()
    session = "%08x" % random.getrandbits(32)
    udp = dest = channel = sub = None

    def reply(cseq, code="200 OK", headers=(), body=b""):
        text = "RTSP/1.0 %s\r\nCSeq: %s\r\n" % (code, cseq)
        text += "".join(h + "\r\n" for h in headers)
        if body:
            text += "Content-Length: %d\r\n" % len(body)
        with send_lock:
            conn.sendall(text.encode() + b"\r\n" + body)

    def pump(s):
        seq, ssrc = random.getrandbits(16), random.getrandbits(32)
        try:
            while not stop.is_set():
                try:
                    ts, nals = s["q"].get(timeout=0.5)
                except queue.Empty:
                    continue
                for n, nal in enumerate(nals):
                    parts = list(rtp_payloads(nal))
                    for i, part in enumerate(parts):
                        mark = 0x80 if n == len(nals) - 1 and i == len(parts) - 1 else 0
                        pkt = struct.pack(">BBHII", 0x80, mark | 96, seq & 0xFFFF,
                                          (ts * 90) & 0xFFFFFFFF, ssrc) + part
                        seq += 1
                        if udp:
                            udp.sendto(pkt, dest)
                        else:
                            with send_lock:
                                conn.sendall(struct.pack(">BBH", 36, channel, len(pkt)) + pkt)
        except OSError:
            stop.set()

    try:
        while not stop.is_set():
            first = rf.read(1)
            if not first:
                break
            if first == b"$":                      # RTCP from an interleaved client
                _, size = struct.unpack(">BH", rf.read(3))
                rf.read(size)
                continue
            request = (first + rf.readline()).decode("latin1").split()
            headers = {}
            while True:
                line = rf.readline().decode("latin1").strip()
                if not line:
                    break
                k, _, v = line.partition(":")
                headers[k.lower()] = v.strip()
            rf.read(int(headers.get("content-length", 0)))
            if len(request) < 2:
                continue
            method, url, cseq = request[0], request[1], headers.get("cseq", "0")

            if method == "OPTIONS":
                reply(cseq, headers=["Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"])
            elif method == "DESCRIBE":
                if not HUB.ready.wait(10):
                    reply(cseq, "503 Service Unavailable")
                    continue
                ip = conn.getsockname()[0]
                sdp = ("v=0\r\no=- 0 0 IN IP4 %s\r\ns=Rekam A320\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
                       "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
                       "a=fmtp:96 packetization-mode=1;profile-level-id=%s;sprop-parameter-sets=%s,%s\r\n"
                       "a=control:track1\r\n") % (
                           ip, HUB.sps[1:4].hex(), base64.b64encode(HUB.sps).decode(),
                           base64.b64encode(HUB.pps).decode())
                reply(cseq, headers=["Content-Type: application/sdp",
                                     "Content-Base: %s/" % url.rstrip("/")], body=sdp.encode())
            elif method == "SETUP":
                transport = headers.get("transport", "")
                tcp_m = re.search(r"interleaved=(\d+)", transport)
                udp_m = re.search(r"client_port=(\d+)-(\d+)", transport)
                if "TCP" in transport:
                    channel = int(tcp_m.group(1)) if tcp_m else 0
                    answer = "RTP/AVP/TCP;unicast;interleaved=%d-%d" % (channel, channel + 1)
                elif udp_m:
                    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    udp.bind(("", 0))
                    dest = (addr[0], int(udp_m.group(1)))
                    port = udp.getsockname()[1]
                    answer = "RTP/AVP;unicast;client_port=%s-%s;server_port=%d-%d" % (
                        udp_m.group(1), udp_m.group(2), port, port + 1)
                else:
                    reply(cseq, "461 Unsupported Transport")
                    continue
                reply(cseq, headers=["Transport: " + answer, "Session: " + session])
            elif method == "PLAY":
                reply(cseq, headers=["Session: " + session])
                if sub is None and (udp or channel is not None):
                    sub = HUB.subscribe()
                    threading.Thread(target=pump, args=(sub,), daemon=True).start()
                    log("RTSP viewer", addr[0])
            elif method == "TEARDOWN":
                reply(cseq, headers=["Session: " + session])
                break
            else:
                reply(cseq, headers=["Session: " + session])
    except (OSError, ValueError, struct.error):
        pass
    finally:
        stop.set()
        if sub:
            HUB.unsubscribe(sub)
        if udp:
            udp.close()
        conn.close()


def rtsp_server(srv):
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=rtsp_client, args=(conn, addr), daemon=True).start()


# ---------------------------------------------------------------- window
class App:
    def __init__(self, root, ip, rtsp_port):
        self.root, self.camera = root, None
        self.started = None             # time.monotonic() of the confirmed start
        root.title("Rekam A320")
        root.resizable(False, False)
        box = ttk.Frame(root, padding=16)
        box.grid()

        ttk.Label(box, text="Адрес камеры").grid(row=0, column=0, sticky="w")
        self.ip = ttk.Entry(box, width=18)
        self.ip.insert(0, ip)
        self.ip.grid(row=0, column=1, padx=8)
        self.connect_btn = ttk.Button(box, text="Подключить", command=self.toggle_connection)
        self.connect_btn.grid(row=0, column=2, sticky="ew")

        self.status = ttk.Label(box, text="Не подключено", wraplength=360)
        self.status.grid(row=1, column=0, columnspan=3, pady=(12, 0))
        self.timer = ttk.Label(box, text="00:00:00", font=("TkFixedFont", 32))
        self.timer.grid(row=2, column=0, columnspan=3, pady=8)
        self.record_btn = ttk.Button(box, text="● Запись", command=self.toggle_record, state="disabled")
        self.record_btn.grid(row=3, column=0, columnspan=3, sticky="ew", ipady=8)
        self.card = ttk.Label(box, text="SD-карта: —")
        self.card.grid(row=4, column=0, columnspan=3, pady=(8, 12))

        ttk.Label(box, text="RTSP").grid(row=5, column=0, sticky="w")
        url = ttk.Entry(box)
        url.insert(0, "rtsp://localhost:%d/live" % rtsp_port)
        url.configure(state="readonly")
        url.grid(row=5, column=1, columnspan=2, sticky="ew", padx=(8, 0))

        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()
        if ip:
            self.toggle_connection()

    def toggle_connection(self):
        if self.camera is None:
            ip = self.ip.get().strip()
            if not ip:
                return
            self.camera = Camera(ip)
            self.camera.start()
            self.ip.configure(state="disabled")
            self.connect_btn.configure(text="Отключить")
            self.status.configure(text="Подключение…")
            return
        if self.camera.recording and not messagebox.askyesno(
                "Идёт запись", "Отключиться, не останавливая запись? Камера может продолжить писать."):
            return
        self.camera.stop()
        self.camera.join(6)
        self.camera, self.started = None, None
        self.ip.configure(state="normal")
        self.connect_btn.configure(text="Подключить")
        self.record_btn.configure(text="● Запись", state="disabled")
        self.status.configure(text="Не подключено")
        self.timer.configure(text="00:00:00")
        self.card.configure(text="SD-карта: —")

    def toggle_record(self):
        self.record_btn.configure(state="disabled")     # until the camera answers
        self.camera.commands.put(0 if self.camera.recording else 1)

    def handle(self, event, value):
        if event == "connected":
            if self.camera.recording:           # state after a reconnect is unknown
                self.status.configure(text="Связь восстановлена. Проверьте на камере, идёт ли запись")
                self.record_btn.configure(text="■ Стоп", state="normal")
            else:
                self.status.configure(text="Подключено")
                self.record_btn.configure(text="● Запись", state="normal")
        elif event == "lost":
            self.record_btn.configure(state="disabled")
            text = "Нет связи: %s. Повторяю…" % value
            if self.camera.recording:
                text += " Состояние записи неизвестно, посмотрите на камеру."
            self.status.configure(text=text)
        elif event == "recording":
            self.started = time.monotonic() if value else None
            self.record_btn.configure(text="■ Стоп" if value else "● Запись", state="normal")
            self.status.configure(text="Идёт запись" if value else "Запись остановлена")
        elif event == "error":
            self.record_btn.configure(state="normal")
            self.status.configure(text=value)
        elif event == "card":
            self.card.configure(text="SD-карта: свободно %d из %d МБ" % value)

    def poll(self):
        while self.camera and not self.camera.events.empty():
            self.handle(*self.camera.events.get())
        if self.started is not None:
            s = int(time.monotonic() - self.started)
            self.timer.configure(text="%02d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60))
        self.root.after(200, self.poll)

    def close(self):
        if self.camera and self.camera.recording:
            answer = messagebox.askyesnocancel("Идёт запись", "Остановить запись перед выходом?")
            if answer is None:
                return
            if answer:
                self.camera.commands.put(0)
                self.wait_stop(time.monotonic() + 9)
                return
        self.finish()

    def wait_stop(self, deadline):
        if not self.camera.recording:
            self.finish()
        elif time.monotonic() > deadline:
            messagebox.showwarning("Запись", "Остановка не подтверждена. Проверьте камеру.")
        else:
            self.root.after(200, self.wait_stop, deadline)

    def finish(self):
        if self.camera:
            self.camera.stop()
            self.camera.join(6)
        self.root.destroy()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("camera", nargs="?", default="", help="camera IP address")
    ap.add_argument("--rtsp-port", type=int, default=8554)
    args = ap.parse_args()

    root = tk.Tk()
    try:
        server = socket.create_server(("", args.rtsp_port))
    except OSError as e:
        root.withdraw()
        messagebox.showerror("Rekam A320", "Порт %d занят: %s" % (args.rtsp_port, e))
        return
    threading.Thread(target=rtsp_server, args=(server,), daemon=True).start()
    App(root, args.camera, args.rtsp_port)
    root.mainloop()


if __name__ == "__main__":
    main()
