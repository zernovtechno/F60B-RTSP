#!/usr/bin/env python3
"""Rebuild the boot.img (kernel + gzip'd initramfs) inside full_img.fex.

Reads the original full_img.fex for the boot partition header, kernel and the
original initramfs entry list (metadata and inode numbers are preserved), then
rebuilds the cpio from ../ramdisk/, adds /rtspd (the RTSP server binary),
gzips it with the same header as the original and writes work_boot.img
(exactly the 0x280000-byte boot partition slot).

The only changes vs the original initramfs:
  * init.sun8i.rc gets the `service rtspd /rtspd --wait-if wlan0 --port 8554`
    definition,
  * new regular file /rtspd (0755, root:root).
sta.sh and every other file stay byte-identical to the original.
"""
import gzip, hashlib, io, os, struct, sys, time, zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORIG = os.path.join(ROOT, "full_img.orig.fex")
FEX = os.path.join(ROOT, "full_img.fex")
RAMDIR = os.path.join(ROOT, "ramdisk")
BOOT_OFF = 0x40000
BOOT_SIZE = 0x2C0000 - 0x40000
PAGE = 2048


def parse_cpio(buf):
    entries = []
    pos = 0
    while pos + 110 <= len(buf):
        hdr = buf[pos:pos + 110]
        if hdr[:6] != b"070701":
            raise SystemExit("bad cpio magic at %d" % pos)
        f = [int(hdr[6 + i * 8:14 + i * 8], 16) for i in range(13)]
        ino, mode, uid, gid, nlink, mtime, filesize, devmaj, devmin, rdevmaj, rdevmin, namesize, chk = f
        name = buf[pos + 110:pos + 110 + namesize - 1].decode()
        pos = (pos + 110 + namesize + 3) & ~3
        data = buf[pos:pos + filesize]
        pos = (pos + filesize + 3) & ~3
        if name == "TRAILER!!!":
            break
        entries.append(dict(ino=ino, mode=mode, uid=uid, gid=gid, nlink=nlink, mtime=mtime,
                            devmaj=devmaj, devmin=devmin, rdevmaj=rdevmaj, rdevmin=rdevmin,
                            name=name, data=data))
    return entries


def build_cpio(entries, extra):
    out = io.BytesIO()
    for e in entries + extra:
        name = e["name"]
        nb = name.encode() + b"\0"
        if (e["mode"] & 0o170000) == 0o040000:      # directory
            data = b""
        elif (e["mode"] & 0o170000) == 0o120000:    # symlink
            data = os.readlink(os.path.join(RAMDIR, name)).encode()
        else:
            data = open(os.path.join(RAMDIR, name), "rb").read()
        fields = [e["ino"], e["mode"], e["uid"], e["gid"], e["nlink"], e["mtime"],
                  len(data), e["devmaj"], e["devmin"], e["rdevmaj"], e["rdevmin"],
                  len(nb), 0]
        out.write(b"070701" + b"".join(b"%08X" % v for v in fields))
        out.write(nb)
        while out.tell() % 4:
            out.write(b"\0")
        out.write(data)
        while out.tell() % 4:
            out.write(b"\0")
    # trailer
    nb = b"TRAILER!!!\0"
    fields = [0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(nb), 0]
    out.write(b"070701" + b"".join(b"%08X" % v for v in fields))
    out.write(nb)
    while out.tell() % 4:
        out.write(b"\0")
    return out.getvalue()


def gzip_like_original(data):
    """gzip header 1f8b 08 00 mtime=0 xfl=2 os=3, raw deflate level 9."""
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = co.compress(data) + co.flush()
    hdr = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\x03"
    return hdr + body + struct.pack("<II", zlib.crc32(data) & 0xffffffff, len(data) & 0xffffffff)


def main():
    src = ORIG if os.path.exists(ORIG) else FEX
    img = open(src, "rb").read()
    hdr = bytearray(img[BOOT_OFF:BOOT_OFF + PAGE])
    ks, kaddr, rs, raddr, ss, saddr, tags, pg, dt = struct.unpack_from("<9I", hdr, 8)
    assert pg == PAGE and dt == 0 and ss == 0
    kernel = img[BOOT_OFF + PAGE:BOOT_OFF + PAGE + ks]
    rd_off = BOOT_OFF + PAGE + ((ks + pg - 1) // pg) * pg
    old_rd = img[rd_off:rd_off + rs]
    old_cpio = gzip.decompress(old_rd)
    entries = parse_cpio(old_cpio)
    print("original initramfs: %d entries, %d bytes gz" % (len(entries), rs))

    # sanity: all original files present on disk; sta.sh must be the original one
    for e in entries:
        p = os.path.join(RAMDIR, e["name"])
        if not os.path.lexists(p):
            raise SystemExit("missing in ramdisk/: " + e["name"])
    sta = open(os.path.join(RAMDIR, "sta.sh"), "rb").read()
    orig_sta = [e["data"] for e in entries if e["name"] == "sta.sh"][0]
    if sta != orig_sta:
        raise SystemExit("ramdisk/sta.sh differs from the original - refusing (STA must stay untouched)")

    # new entry: /rtspd (the RTSP server binary, mode 0100755 root:root)
    rtspd_path = os.path.join(RAMDIR, "rtspd")
    if not os.path.exists(rtspd_path):
        raise SystemExit("ramdisk/rtspd missing (copy src/rtspd there first)")
    rtspd = open(rtspd_path, "rb").read()
    next_ino = max(e["ino"] for e in entries) + 1
    extra = [dict(ino=next_ino, mode=0o100755, uid=0, gid=0, nlink=1,
                  mtime=int(time.time()), devmaj=0, devmin=0, rdevmaj=0, rdevmin=0,
                  name="rtspd", data=rtspd)]

    new_cpio = build_cpio(entries, extra)
    new_gz = gzip_like_original(new_cpio)
    slack = BOOT_SIZE - (PAGE + ((ks + pg - 1) // pg) * pg)
    print("new initramfs: %d bytes cpio, %d bytes gz (old %d, slot %d, slack %d)" %
          (len(new_cpio), len(new_gz), rs, slack, slack - len(new_gz)))

    struct.pack_into("<I", hdr, 16, len(new_gz))            # ramdisk_size
    sha = hashlib.sha1(kernel + new_gz).digest()            # standard mkbootimg id
    hdr[576:596] = sha
    hdr[596:608] = b"\0" * 12

    kpad = ((ks + pg - 1) // pg) * pg
    rpad = ((len(new_gz) + pg - 1) // pg) * pg
    total = PAGE + kpad + rpad
    if total > BOOT_SIZE:
        raise SystemExit("boot image too large: %d > %d (short by %d)" % (total, BOOT_SIZE, total - BOOT_SIZE))
    out = bytes(hdr) + kernel + b"\0" * (kpad - ks) + new_gz + b"\0" * (rpad - len(new_gz))
    out += b"\0" * (BOOT_SIZE - len(out))
    assert len(out) == BOOT_SIZE
    open(os.path.join(ROOT, "work_boot.img"), "wb").write(out)
    open(os.path.join(ROOT, "work_ramdisk_new.gz"), "wb").write(new_gz)
    print("wrote work_boot.img (%d bytes, used %d, free %d)" % (len(out), total, BOOT_SIZE - total))


if __name__ == "__main__":
    main()
