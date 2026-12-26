#!/usr/bin/env python3
"""Assemble the modified full_img.fex.

Only the `boot` partition (0x040000..0x2C0000) is replaced with work_boot.img
(kernel unchanged, initramfs with /rtspd + the rtspd service).  The rootfs
squashfs, boot0, boot1 and the jffs2 data partition stay byte-identical to the
original image - nothing in /system is touched, so the original sta.sh, sdv,
modules and every other rootfs file are exactly the known-good originals.
"""
import hashlib, os, shutil, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORIG = os.path.join(ROOT, "full_img.orig.fex")
FEX = os.path.join(ROOT, "full_img.fex")
BOOT_OFF, BOOT_SIZE = 0x40000, 0x2C0000 - 0x40000


def main():
    if not os.path.exists(ORIG):
        shutil.copyfile(FEX, ORIG)
        print("backed up original image to", ORIG)
    orig = open(ORIG, "rb").read()
    img = bytearray(orig)
    boot = open(os.path.join(ROOT, "work_boot.img"), "rb").read()
    assert len(img) == 0x7C0000, hex(len(img))
    assert len(boot) == BOOT_SIZE, hex(len(boot))
    img[BOOT_OFF:BOOT_OFF + BOOT_SIZE] = boot

    # everything outside the boot partition must be identical to the original
    assert img[:BOOT_OFF] == orig[:BOOT_OFF], "boot0/boot1 changed!"
    assert img[0x2C0000:] == orig[0x2C0000:], "rootfs/data changed!"
    open(FEX, "wb").write(img)
    print("original  sha256:", hashlib.sha256(orig).hexdigest())
    print("modified  sha256:", hashlib.sha256(img).hexdigest())
    print("wrote", FEX)


if __name__ == "__main__":
    main()
