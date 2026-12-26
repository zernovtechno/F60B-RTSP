#!/usr/bin/env python3
"""Multi-viewer + late join + camera link drop test for rtspd."""
import socket, struct, sys, time, threading
sys.path.insert(0, __file__.rsplit("\\", 1)[0] if "\\" in __file__ else ".")
from rtsp_client_test import depack

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8554


def open_viewer(mode="udp"):
    c = socket.create_connection((HOST, PORT), timeout=5)
    c.settimeout(12)
    f = c.makefile("rwb")

    def req(cseq, method, url, extra=()):
        s = "%s %s RTSP/1.0\r\nCSeq: %d\r\n" % (method, url, cseq)
        for h in extra:
            s += h + "\r\n"
        f.write((s + "\r\n").encode()); f.flush()
        st = f.readline().decode()
        hd = {}
        while True:
            l = f.readline().decode()
            if l in ("\r\n", "\n", ""):
                break
            k, _, v = l.partition(":")
            hd[k.strip().lower()] = v.strip()
        body = f.read(int(hd["content-length"])) if "content-length" in hd else b""
        return st, hd, body

    st, h, body = req(1, "DESCRIBE", "rtsp://%s:%d/live" % (HOST, PORT))
    assert st.startswith("RTSP/1.0 200"), st
    if mode == "udp":
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind(("127.0.0.1", 0)); u.settimeout(12)
        cp = u.getsockname()[1]
        st, h, _ = req(2, "SETUP", "rtsp://%s:%d/live/track1" % (HOST, PORT),
                       ["Transport: RTP/AVP;unicast;client_port=%d-%d" % (cp, cp + 1)])
        assert st.startswith("RTSP/1.0 200"), st
        st, h, _ = req(3, "PLAY", "rtsp://%s:%d/live" % (HOST, PORT), ["Session: " + h["session"]])
        assert st.startswith("RTSP/1.0 200"), st

        def read_au():
            pkts = []
            while True:
                d, _ = u.recvfrom(65535)
                assert d[0] == 0x80 and (d[1] & 0x7f) == 96
                mark = d[1] >> 7
                pkts.append((mark, struct.unpack(">I", d[4:8])[0], d[12:]))
                if mark:
                    return depack(pkts)[0]
        return read_au, (f, c, u)
    else:
        st, h, _ = req(2, "SETUP", "rtsp://%s:%d/live/track1" % (HOST, PORT),
                       ["Transport: RTP/AVP/TCP;unicast;interleaved=0-1"])
        assert st.startswith("RTSP/1.0 200"), st
        st, h, _ = req(3, "PLAY", "rtsp://%s:%d/live" % (HOST, PORT), ["Session: " + h["session"]])
        assert st.startswith("RTSP/1.0 200"), st

        def read_au():
            pkts = []
            while True:
                assert f.read(1) == b"$"
                ch, sz = struct.unpack(">BH", f.read(3))
                assert ch == 0
                d = f.read(sz)
                mark = d[1] >> 7
                pkts.append((mark, struct.unpack(">I", d[4:8])[0], d[12:]))
                if mark:
                    return depack(pkts)[0]
        return read_au, (f, c)


def types_of(au):
    return [n[0] & 0x1f for n in au[1]]


# viewer A joins first (UDP)
ra, ha = open_viewer("udp")
first = ra()
assert types_of(first)[:2] == [7, 8], types_of(first)[:4]
print("viewer A first AU ok:", types_of(first)[:4])

time.sleep(1.5)
# viewer B (UDP) and C (TCP) join late
rb, hb = open_viewer("udp")
rc, hc = open_viewer("tcp")

res = {}
def run(name, fn, n=25):
    aus = [fn() for _ in range(n)]
    res[name] = aus
    print("viewer %s: %d AUs, first types %s, last types %s" %
          (name, len(aus), types_of(aus[0])[:4], types_of(aus[-1])[:4]))

t0 = time.time()
th = [threading.Thread(target=run, args=("A", ra)), threading.Thread(target=run, args=("B", rb)),
      threading.Thread(target=run, args=("C", rc))]
for t in th: t.start()
for t in th: t.join()
assert types_of(res["B"][0])[:2] == [7, 8], "late joiner B must start on keyframe with SPS/PPS"
assert types_of(res["C"][0])[:2] == [7, 8], "late joiner C must start on keyframe with SPS/PPS"
print("late join OK in %.1fs" % (time.time() - t0))

# wait past the camera link drop (mock closes TCP 8s after its start)
time.sleep(7.0)
# confirm all three viewers recover and get AUs again
def drain_until_recover(fn, name, timeout=20):
    t1 = time.time()
    got = 0
    while time.time() - t1 < timeout:
        try:
            au = fn()
            got += 1
            if got >= 15:
                print("viewer %s recovered: %d AUs after reconnect" % (name, got))
                return True
        except (socket.timeout, OSError, AssertionError):
            pass
    print("viewer %s FAILED to recover" % name)
    return False

# drain a bit first so the reader is not blocked in an old read
ok = True
for name, fn in (("A", ra), ("B", rb), ("C", rc)):
    ok = drain_until_recover(fn, name) and ok
assert ok
print("MULTI TEST OK")
