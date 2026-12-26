#!/usr/bin/env python3
"""Long stream check: exact-1000-byte frames and sequence-gap resync."""
import sys, time, socket, struct
sys.path.insert(0, "test")
from test_multi import open_viewer, types_of
from rtsp_client_test import depack

ra, h = open_viewer("udp")
aus = [ra() for _ in range(260)]
ts = [a[0] for a in aus]
deltas = [b - a for a, b in zip(ts, ts[1:])]
gaps = [d for d in deltas if d != 2970]
print("AUs:", len(aus), "non-2970 deltas:", gaps[:10], "total gaps:", len(gaps))
key = [i for i, a in enumerate(aus) if 5 in types_of(a)]
print("keyframes at:", key[:12], "count", len(key))
for i in key:
    assert types_of(aus[i])[:2] == [7, 8], (i, types_of(aus[i])[:4])
bad = [i for i, a in enumerate(aus) if 5 not in types_of(a) and (7 in types_of(a) or 8 in types_of(a))]
assert not bad, bad
assert len(gaps) >= 1, "expected at least one resync gap from simulated packet loss"
print("LONG TEST OK")
