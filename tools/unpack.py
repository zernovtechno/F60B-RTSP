#!/usr/bin/env python3
"""Unpack full_img.fex (original firmware) into the working tree.

Creates:
  work_ramdisk.gz        raw gzip'd initramfs from boot.img
  ramdisk/               unpacked initramfs (cpio newc)
  work_rootfs.squashfs   rootfs squashfs slice
  extract/               rootfs extracted with 7-Zip (preserves Windows symlinks)
  sq_list.txt            `unsquashfs -ll` listing of the original rootfs
  work_meta.json         offsets/sizes of the partitions

Run from the project root:  python tools/unpack.py
"""
import gzip, json, os, shutil, struct, subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEX = os.path.join(ROOT, "full_img.orig.fex") if os.path.exists(os.path.join(ROOT, "full_img.orig.fex")) else os.path.join(ROOT, "full_img.fex")
SEVENZ = "/c/Program Files/7-Zip/7z.exe"
UNSQUASHFS = "/c/msys64/usr/bin/unsquashfs.exe"

BOOT_OFF = 0x40000
ROOT_OFF = 0x2C0000
DATA_OFF = 0x740000


def unpack_cpio(buf, outdir):
    pos = 0
    while pos + 110 <= len(buf):
        hdr = buf[pos:pos + 110]
        assert hdr[:6] == b"070701", "bad cpio"
        f = [int(hdr[6 + i * 8:14 + i * 8], 16) for i in range(13)]
        mode, filesize, namesize = f[1], f[6], f[11]
        name = buf[pos + 110:pos + 110 + namesize - 1].decode()
        pos = (pos + 110 + namesize + 3) & ~3
        data = buf[pos:pos + filesize]
        pos = (pos + filesize + 3) & ~3
        if name == "TRAILER!!!":
            break
        p = os.path.join(outdir, name)
        if mode & 0o170000 == 0o040000:
            os.makedirs(p, exist_ok=True)
        elif mode & 0o170000 == 0o120000:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if os.path.lexists(p):
                os.unlink(p)
            os.symlink(data.decode(), p)
        else:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(data)


def main():
    img = open(FEX, "rb").read()
    hdr = img[BOOT_OFF:BOOT_OFF + 2048]
    ks, kaddr, rs, raddr, ss, saddr, tags, pg, dt = struct.unpack_from("<9I", hdr, 8)
    ram = img[BOOT_OFF + pg + ((ks + pg - 1) // pg) * pg:][:rs]
    open(os.path.join(ROOT, "work_ramdisk.gz"), "wb").write(ram)
    cpio = gzip.decompress(ram)
    shutil.rmtree(os.path.join(ROOT, "ramdisk"), ignore_errors=True)
    os.makedirs(os.path.join(ROOT, "ramdisk"))
    unpack_cpio(cpio, os.path.join(ROOT, "ramdisk"))
    print("initramfs: %d entries" % len(os.listdir(os.path.join(ROOT, "ramdisk"))))

    sb = struct.unpack_from("<IIIIIHHHHHHQQQQQQQQ", img, ROOT_OFF)
    used = sb[12]
    sq = os.path.join(ROOT, "work_rootfs.squashfs")
    open(sq, "wb").write(img[ROOT_OFF:ROOT_OFF + used])
    print("rootfs squashfs: %d bytes (inodes %d, xz, block %d)" % (used, sb[1], sb[3]))

    ex = os.path.join(ROOT, "extract")
    shutil.rmtree(ex, ignore_errors=True)
    os.makedirs(ex)
    subprocess.run([SEVENZ, "x", "-y", "-o" + ex, sq], check=True, stdout=subprocess.DEVNULL)
    print("extracted rootfs with 7-Zip ->", ex)

    out = subprocess.run([UNSQUASHFS, "-ll", sq], capture_output=True, text=True)
    open(os.path.join(ROOT, "sq_list.txt"), "w", encoding="utf-8", newline="\n").write(out.stdout)
    print("wrote sq_list.txt")

    json.dump({"boot_off": BOOT_OFF, "kernel_size": ks, "ramdisk_size": rs, "page": pg,
               "rootfs_off": ROOT_OFF, "rootfs_bytes": used, "data_off": DATA_OFF},
              open(os.path.join(ROOT, "work_meta.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
