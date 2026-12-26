#!/usr/bin/env python3
"""RTSP client test for rtspd: DESCRIBE/SETUP/PLAY over UDP and TCP, checks
SDP parameters, RTP header fields, FU-A depacketization and AU boundaries."""
import base64, re, socket, struct, sys, time

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8554
MODE = sys.argv[2] if len(sys.argv) > 2 else "udp"


def recv_reply(f):
    status = f.readline().decode()
    headers = {}
    while True:
        line = f.readline().decode()
        if line in ("\r\n", "\n", ""):
            break
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    body = b""
    if "content-length" in headers:
        body = f.read(int(headers["content-length"]))
    return status.strip(), headers, body


def req(f, cseq, method, url, extra=()):
    s = "%s %s RTSP/1.0\r\nCSeq: %d\r\n" % (method, url, cseq)
    for h in extra:
        s += h + "\r\n"
    s += "\r\n"
    f.write(s.encode())
    f.flush()
    return recv_reply(f)


def depack(pkts):
    """pkts: list of (marker, ts, payload). Returns list of (ts, [nals]) AUs."""
    aus = []
    cur = []
    cur_ts = None
    fu = None
    for mark, ts, pl in pkts:
        if cur_ts is None:
            cur_ts = ts
        if ts != cur_ts:
            raise AssertionError("timestamp changed mid-AU: %d -> %d" % (cur_ts, ts))
        t = pl[0] & 0x1F
        if t == 28:
            fu_hdr = pl[1]
            s_bit, e_bit = fu_hdr & 0x80, fu_hdr & 0x40
            if s_bit:
                fu = bytearray([(pl[0] & 0xE0) | (fu_hdr & 0x1F)])
            assert fu is not None, "FU-A continuation without start"
            fu += pl[2:]
            if e_bit:
                cur.append(bytes(fu))
                fu = None
        else:
            assert fu is None, "single NAL inside FU-A"
            cur.append(pl)
        if mark:
            aus.append((ts, cur))
            cur = []
            cur_ts = None
    assert fu is None and not cur, "incomplete AU at end"
    return aus


def run_udp():
    c = socket.create_connection((HOST, PORT), timeout=5)
    f = c.makefile("rwb")
    st, h, _ = req(f, 1, "OPTIONS", "rtsp://%s:%d/live" % (HOST, PORT))
    assert st.startswith("RTSP/1.0 200"), st
    assert "DESCRIBE" in h.get("public", ""), h
    st, h, body = req(f, 2, "DESCRIBE", "rtsp://%s:%d/live" % (HOST, PORT), ["Accept: application/sdp"])
    assert st.startswith("RTSP/1.0 200"), st
    sdp = body.decode()
    print("SDP:\n" + sdp)
    assert "m=video 0 RTP/AVP 96" in sdp
    assert "a=rtpmap:96 H264/90000" in sdp
    m = re.search(r"sprop-parameter-sets=([^;\r]+)", sdp)
    assert m, "no sprop-parameter-sets"
    sps_b64, pps_b64 = m.group(1).split(",")
    sps = base64.b64decode(sps_b64)
    pps = base64.b64decode(pps_b64)
    assert sps[0] & 0x1f == 7 and pps[0] & 0x1f == 8
    assert sps == bytes.fromhex("6742001f") + bytes(range(0x10, 0x28)), sps.hex()
    assert pps == bytes.fromhex("68ce3c80")
    assert "profile-level-id=42001f" in sdp, sdp

    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.bind(("127.0.0.1", 0))
    u.settimeout(5)
    cp = u.getsockname()[1]
    st, h, _ = req(f, 3, "SETUP", "rtsp://%s:%d/live/track1" % (HOST, PORT),
                   ["Transport: RTP/AVP;unicast;client_port=%d-%d" % (cp, cp + 1)])
    assert st.startswith("RTSP/1.0 200"), st
    print("SETUP:", h)
    assert "server_port=" in h["transport"] and "Session:" in str(h) or "session" in h
    session = h["session"]
    st, h, _ = req(f, 4, "PLAY", "rtsp://%s:%d/live" % (HOST, PORT), ["Session: " + session, "Range: npt=0.000-"])
    assert st.startswith("RTSP/1.0 200"), st

    pkts = []
    seqs = []
    marks = 0
    t0 = time.time()
    while time.time() - t0 < 6 and marks < 60:
        try:
            d, _ = u.recvfrom(65535)
        except socket.timeout:
            break
        assert d[0] == 0x80 and (d[1] & 0x7f) == 96, d[:4].hex()
        seq, ts, ssrc = struct.unpack(">HII", d[2:12])
        mark = d[1] >> 7
        pkts.append((mark, ts, d[12:]))
        seqs.append(seq)
        marks += mark
    print("received %d RTP packets (%d AUs)" % (len(pkts), marks))
    assert len(pkts) > 50
    # sequence numbers consecutive
    for a, b in zip(seqs, seqs[1:]):
        assert (b - a) & 0xFFFF == 1, (a, b)
    aus = depack(pkts)
    print("reassembled %d AUs; first AU NAL types: %s" % (len(aus), [n[0] & 0x1f for n in aus[0][1]]))
    assert [n[0] & 0x1f for n in aus[0][1]][:2] == [7, 8], "first AU must start with SPS,PPS"
    assert aus[0][1][0] == sps and aus[0][1][1] == pps
    assert 5 in [n[0] & 0x1f for n in aus[0][1]], "first AU must contain IDR"
    for i, (ts, nals) in enumerate(aus):
        types = [n[0] & 0x1f for n in nals]
        if 5 in types:
            assert types[:2] == [7, 8], "keyframe AU %d lacks SPS/PPS: %s" % (i, types[:4])
        else:
            assert 7 not in types and 8 not in types, "non-key AU has SPS/PPS: %s" % types[:4]
    # check timestamps increase by 33*90=2970 per AU (allow occasional resync jump)
    dts = [b[0] - a[0] for a, b in zip(aus, aus[1:])]
    print("first timestamp deltas:", dts[:8])
    assert dts[0] == 2970, dts[:8]
    # verify at least one FU-A was exercised
    big = [p for p in pkts if (p[2][0] & 0x1f) == 28]
    print("FU-A fragments:", len(big))
    assert len(big) > 0
    st, h, _ = req(f, 5, "TEARDOWN", "rtsp://%s:%d/live" % (HOST, PORT), ["Session: " + session])
    assert st.startswith("RTSP/1.0 200"), st
    f.close(); c.close(); u.close()
    print("UDP test OK")


def run_tcp():
    c = socket.create_connection((HOST, PORT), timeout=5)
    f = c.makefile("rwb")
    st, h, _ = req(f, 1, "DESCRIBE", "rtsp://%s:%d/live" % (HOST, PORT))
    assert st.startswith("RTSP/1.0 200"), st
    st, h, _ = req(f, 2, "SETUP", "rtsp://%s:%d/live/track1" % (HOST, PORT),
                   ["Transport: RTP/AVP/TCP;unicast;interleaved=0-1"])
    assert st.startswith("RTSP/1.0 200"), st
    assert "interleaved=0-1" in h["transport"], h
    st, h, _ = req(f, 3, "PLAY", "rtsp://%s:%d/live" % (HOST, PORT), ["Session: " + h["session"]])
    assert st.startswith("RTSP/1.0 200"), st
    pkts = []
    marks = 0
    t0 = time.time()
    while time.time() - t0 < 6 and marks < 60:
        b = f.read(1)
        if not b:
            break
        assert b == b"$", b
        ch, sz = struct.unpack(">BH", f.read(3))
        assert ch == 0, ch
        d = f.read(sz)
        assert d[0] == 0x80 and (d[1] & 0x7f) == 96
        pkts.append((d[1] >> 7, struct.unpack(">I", d[4:8])[0], d[12:]))
        marks += d[1] >> 7
    print("TCP interleaved: received %d RTP packets (%d AUs)" % (len(pkts), marks))
    assert len(pkts) > 50
    aus = depack(pkts)
    assert [n[0] & 0x1f for n in aus[0][1]][:2] == [7, 8]
    f.close(); c.close()
    print("TCP test OK")


if __name__ == "__main__":
    if MODE == "udp":
        run_udp()
    else:
        run_tcp()
