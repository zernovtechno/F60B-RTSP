#!/usr/bin/env python3
"""Structural verification of the modified full_img.fex (initramfs-only mod)."""
import gzip, hashlib, os, struct, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMG = os.path.join(ROOT, "full_img.fex")
ORIG = os.path.join(ROOT, "full_img.orig.fex")


def u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def parse_cpio(buf):
    out = []
    pos = 0
    while pos + 110 <= len(buf):
        hdr = buf[pos:pos + 110]
        assert hdr[:6] == b"070701", "bad cpio magic at %d" % pos
        f = [int(hdr[6 + i * 8:14 + i * 8], 16) for i in range(13)]
        name = buf[pos + 110:pos + 110 + f[11] - 1].decode()
        pos = (pos + 110 + f[11] + 3) & ~3
        data = buf[pos:pos + f[6]]
        pos = (pos + f[6] + 3) & ~3
        if name == "TRAILER!!!":
            break
        out.append(dict(name=name, ino=f[0], mode=f[1], uid=f[2], gid=f[3], mtime=f[5], data=data))
    return out


def boot_parts(img):
    off = 0x40000
    hdr = img[off:off + 2048]
    ks, kaddr, rs, raddr, ss, saddr, tags, pg, dt = struct.unpack_from("<9I", hdr, 8)
    kernel = img[off + pg:off + pg + ks]
    ro = off + pg + ((ks + pg - 1) // pg) * pg
    return hdr, ks, rs, pg, kernel, img[ro:ro + rs]


def main():
    img = open(IMG, "rb").read()
    orig = open(ORIG, "rb").read() if os.path.exists(ORIG) else None
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("  OK   " if cond else "  FAIL ") + msg)
        ok = ok and bool(cond)

    print("== image ==")
    check(len(img) == 0x7C0000, "size 0x7c0000: %#x" % len(img))
    print("  sha256:", hashlib.sha256(img).hexdigest())
    check(img[4:12] == b"eGON.BT0", "boot0 eGON.BT0 magic")
    check(img[0x6004:0x6009] == b"uboot", "boot1 uboot magic")

    print("== boot partition (0x040000) ==")
    hdr, ks, rs, pg, kernel, ram = boot_parts(img)
    check(img[0x40000:0x40008] == b"ANDROID!", "ANDROID! magic")
    check(pg == 2048 and ks == 0x23E770, "page 2048, kernel size unchanged 0x%x" % ks)
    check(img[0x40000 + 576:0x40000 + 596] == hashlib.sha1(kernel + ram).digest()[:20],
          "boot.img id = sha1(kernel+ramdisk)")
    slot = 0x2C0000 - 0x40000
    used = 2048 + ((ks + 2047) // 2048) * 2048 + ((rs + 2047) // 2048) * 2048
    check(used <= slot, "boot.img fits slot: used %d / %d (free %d)" % (used, slot, slot - used))
    try:
        cpio = gzip.decompress(ram)
        check(True, "ramdisk gzip decompresses (%d bytes cpio)" % len(cpio))
        entries = parse_cpio(cpio)
        names = {e["name"]: e for e in entries}
        check("init" in names and "sta.sh" in names and "init.sun8i.rc" in names, "cpio has init, sta.sh, init.sun8i.rc")
        if orig is not None:
            _, _, _, _, okern, oram = boot_parts(orig)
            oentries = parse_cpio(gzip.decompress(oram))
            onames = {e["name"]: e for e in oentries}
            check(kernel == okern, "kernel bytes identical to original")
            check(names["sta.sh"]["data"] == onames["sta.sh"]["data"], "sta.sh byte-identical to original (untouched)")
            same = all(names[n]["data"] == onames[n]["data"] and names[n]["mode"] == onames[n]["mode"]
                       and names[n]["uid"] == onames[n]["uid"] and names[n]["gid"] == onames[n]["gid"]
                       and names[n]["ino"] == onames[n]["ino"] and names[n]["mtime"] == onames[n]["mtime"]
                       for n in onames if n != "init.sun8i.rc")
            check(same, "all other original initramfs entries identical (data/mode/uid/gid/ino/mtime)")
            check(names["init.sun8i.rc"]["data"] == onames["init.sun8i.rc"]["data"] + (
                b"\n# Onboard RTSP server (rtspd.c): waits until wlan0 has an IPv4 address,\n"
                b"# then serves sdv's local H.264 stream as rtsp://<camera-ip>:8554/live\n"
                b"service rtspd /rtspd --wait-if wlan0 --port 8554\n"
                b"    class main\n"
                b"    oneshot\n"), "init.sun8i.rc = original + rtspd service only")
            check(img[0x2C0000:] == orig[0x2C0000:], "rootfs squashfs + data partition byte-identical to original")
        rt = names.get("rtspd")
        check(rt is not None, "/rtspd present in initramfs")
        if rt:
            check(rt["mode"] == 0o100755 and rt["uid"] == 0 and rt["gid"] == 0, "/rtspd is 0755 root:root")
            check(rt["data"][:4] == b"\x7fELF" and rt["data"][4] == 1 and struct.unpack_from("<H", rt["data"], 18)[0] == 40,
                  "/rtspd is ELF32 ARM")
            check(rt["data"] == open(os.path.join(ROOT, "src", "rtspd"), "rb").read(), "/rtspd == src/rtspd")
    except Exception as e:
        check(False, "ramdisk: %s" % e)

    print("RESULT:", "ALL OK" if ok else "FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
