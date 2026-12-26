#!/usr/bin/env bash
# Cross-compile rtspd for the Allwinner V3 (sun8iw8p1) target.
#
# Target ABI (verified from the stock binaries in the rootfs):
#   ARMv7-A, 32-bit, little-endian, EABI5 (Thumb-2), kernel 3.4, Android 4.2.2
#   bionic userspace (/system/bin/linker, libc.so).
# rtspd is linked statically against musl and placed in the gzip'd initramfs
# (/rtspd), so it has no dependency on the old bionic linker/libc and the
# rootfs squashfs stays completely untouched.
#
# Size matters: the boot partition has only 32 KiB of slack after the kernel
# and the original initramfs, so the binary must stay ~46 KB raw (~27 KB gz).
# Hence -Os, section GC, no stack protector/unwind tables, and no stdio/sscanf/
# localtime in rtspd.c (see the tiny formatter inside it).
#
# Host toolchain: Zig 0.13 (bundles clang + musl for arm-linux-musleabihf and
# runs natively on Windows/Linux/macOS).  An arm-linux-musleabihf-gcc works the
# same way on Linux.
#
#   usage: tools/build_rtspd.sh [output-binary]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/src/rtspd}"
ZIG="${ZIG:-$ROOT/zig/zig-windows-x86_64-0.13.0/zig.exe}"

if [ -x "$ZIG" ]; then
    "$ZIG" cc -target arm-linux-musleabihf \
        -static -no-pie -fno-pie -Os -s \
        -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables \
        -Wl,--gc-sections -ffunction-sections -fdata-sections \
        -pthread -o "$OUT" "$ROOT/src/rtspd.c"
else
    CC="${CROSS_CC:-arm-linux-musleabihf-gcc}"
    "$CC" -static -Os -s -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables \
        -Wl,--gc-sections -ffunction-sections -fdata-sections \
        -pthread -o "$OUT" "$ROOT/src/rtspd.c"
fi

echo "built $OUT ($(wc -c < "$OUT") bytes)"
file "$OUT" 2>/dev/null || true
