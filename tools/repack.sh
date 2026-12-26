#!/usr/bin/env bash
# Rebuild the modified full_img.fex (initramfs-only change; rootfs untouched).
#
#   tools/repack.sh            rebuild binary + initramfs + image + verify
#   tools/repack.sh --no-build reuse the existing src/rtspd
#
# Inputs:
#   full_img.orig.fex   pristine original firmware image (backup)
#   ramdisk/            initramfs tree: original files + modified init.sun8i.rc
#   src/rtspd           the ARM RTSP server binary (copied to ramdisk/rtspd)
#
# Outputs:
#   work_boot.img, work_ramdisk_new.gz, full_img.fex
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python}"

if [ "${1:-}" != "--no-build" ]; then
    bash tools/build_rtspd.sh
fi

cp src/rtspd ramdisk/rtspd
$PY tools/build_boot.py
$PY tools/repack_firmware.py
$PY tools/verify_image.py
