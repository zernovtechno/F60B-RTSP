## [README.md на русском](./READMERUS.md)
# Onboard RTSP Server & Wi-Fi STA Mod for Rekam A320 / F60 (Allwinner V3)

Custom firmware modification for the budget **Rekam A320 / F60** action camera powered by the **Allwinner V3 (`sun8iw8p1`)** SoC. This project adds Wi-Fi Station (**STA**) client mode and a lightweight, standalone **onboard RTSP server (`rtspd`)** on port `:8554`, eliminating the need for the proprietary XDV mobile app or an external PC bridge.

---

## 1. Use Cases & Installation

### 1.1 SD Card Preparation
For reliable firmware flashing and Wi-Fi STA script execution, use the following SD card configuration:
* **Capacity:** microSD card **up to 32–64 GB** (larger capacities may fail to initialize properly in the bootloader/camera updater).
* **File System:** **FAT32** with a **64 KB** cluster/allocation unit size (can be formatted via the camera menu or on a PC).

### 1.2 Flashing the Firmware (`full_img.fex`)
`full_img.fex` is a ready-to-flash firmware image (with no external container header) that can be installed directly via the camera's built-in menu without disassembly or a hardware programmer:

1. Copy the desired firmware image to the **root directory of the SD card** and ensure it is named **`full_img.fex`**.
2. Insert the SD card into the powered-off camera (ensure the battery is charged or external power is connected) and turn it on.
3. Navigate to the camera menu: **Settings → Firmware Version** (*Настройки → Версия ПО*).
4. While on the Firmware Version screen, press the **Up** button on the camera body to trigger the update prompt.
5. Select **Yes** (*Да*) and wait for the flashing process and automatic reboot to complete.
6. Once rebooted, delete `full_img.fex` from the SD card to prevent accidental re-flashing.

### 1.3 Firmware Variants & Scenarios

Three firmware variants are available in this project (clean reference copies are stored in `backup/`):

#### Option A. Full Mod with Wi-Fi STA & Onboard RTSP (Main Build, `full_img.fex`)
* **Use Case:** The camera automatically connects to your home/office Wi-Fi router and serves a standard RTSP stream directly to VLC, FFmpeg, Frigate, Home Assistant, OBS, or any NVR without intermediaries.
* **SD Card Setup:** Create a `sta/` folder in the root of the SD card and place your network configuration files inside (`camera.conf` and `wpa_supplicant`).
* **Accessing the Stream:** Once booted and connected to Wi-Fi, open:
  ```text
  rtsp://<CAMERA_IP>:8554/live
  ```
  *(In stock Access Point mode, the stream is also reachable at `rtsp://192.168.100.1:8554/live`).*

#### Option B. Intermediate Firmware with Wi-Fi STA Only (`backup/full_img_no_rtsp.fex`)
* **Use Case:** Ideal if you want the camera to join an existing Wi-Fi network as a client, while offloading RTSP streaming/restreaming to a PC.
* **Installation & Setup:** Rename `full_img_no_rtsp.fex` to `full_img.fex`, flash it via the camera menu, and configure the `sta/` folder on the SD card.
* **Accessing the Stream:** Run the Python bridge script `awbridge.py` on your PC, passing the camera's local IP address:
  ```bash
  python awbridge.py <CAMERA_IP>
  ```
  The script handles the proprietary XDV handshake (`TCP 6666` / `UDP 6669`) and hosts a local RTSP server on the PC.

#### Option C. Stock Factory Firmware (`backup/full_img_no_sta.fex`)
* **Use Case:** Restores the camera to its original factory state (Wi-Fi Access Point mode only, compatible with the stock XDV mobile app).
* **Installation:** Rename `full_img_no_sta.fex` to `full_img.fex` and flash it through the camera menu.

---

## 2. Architecture & Reverse Engineering Findings

### 2.1 Firmware Partition Layout (`full_img.fex`)
The image is an exact **8,126,464-byte (`0x7C0000`)** SPI NOR / NAND layout without a wrapper header:

| Offset | Size | Partition | Content & Format |
| :--- | :--- | :--- | :--- |
| `0x000000` | 16 KiB | `boot0` | First-stage bootloader (`eGON.BT0`, BROM) |
| `0x006000` | ~220 KiB | `boot1` | U-Boot `2011.09-rc1` (Allwinner) |
| `0x040000` | 2.5 MiB | `boot` | Android `boot.img` (`ANDROID!`, page 2048, `zImage` + gzip cpio `initramfs`) |
| `0x2C0000` | 4.5 MiB | `system` | SquashFS 4.0 (XZ, 128 KiB blocks, `uid/gid 1008`), mounted at `/system` |
| `0x740000` | 512 KiB | `data` | JFFS2 (menu settings / `sunxi.db`), mounted at `/data` |

* **OS Environment:** U-Boot boots **Linux 3.4.39** (`Cortex-A7 / VFPv4`) running **Camdroid / Android 4.2.2 bionic** (64 MB total RAM).
* **Boot Sequence:** `init.sun8i.rc` loads camera sensor kernel modules (`vfe_*`, `imx175`, etc.) and launches `/system/bin/sdv` (the MiniGUI camera application) alongside `/sta.sh` (which switches Wi-Fi into STA mode using `/mnt/extsd/sta/camera.conf`).

### 2.2 Proprietary Camera Protocol (`sdv` + `libaw_net.so`)
Disassembling the ARM Thumb-2 code in `/system/lib/libaw_net.so` (`AWNetwork` / `CNetManage` / `TcpServer` / `UdpClient`) revealed how the video stream is controlled and transmitted:

1. **TCP Control (`127.0.0.1:6666`):** `TcpServer::run` binds port `6666` on `INADDR_ANY`, making it accessible locally via `loopback`. Packet framing: `AB CD | u16 BE len | u32 BE kind | payload (LE)`.
2. **Login & Dynamic UDP Port (`kind 0x110`):** 129-byte payload. `CheckLogin` validates `"admin"` at the start of the buffer and reads **`payload[128]`** as a port offset for video delivery: `port = 6669 + payload[128]`.
3. **Handshake & Keepalives:** After login (`0x110`) and ping (`0x112` ↔ `0x113`), initialization commands (`0x1B39`, `0xA03E`, `0xA034`, `0xA011`, `0xA02A`) and stream start (`0x1FF`) are sent. Keeping the stream alive requires periodic TCP `0x1B39` (every 2.5 s), TCP `0x112` (every 5 s), and UDP heartbeats (`BC DE 00 00 00 00 00 05`) to port `6669` (every 3 s).
4. **UDP Video Stream:** The CedarX/VE hardware encoder outputs Annex-B H.264 (SPS/PPS/IDR/P) via `CNetManage::pushVideoData`: `BC DE | u16 BE size | u16 BE seq | u8 client | u8 kind | body`.
   * `kind 2` — frame header (16 bytes, camera timestamp `u32 LE` at offset 12).
   * `kind 1` — 1000-byte payload chunks (any chunk `< 1000` bytes terminates the frame).

### 2.3 Onboard RTSP Server Implementation (`rtspd`)
To avoid repacking the `system` SquashFS partition, the static binary `/rtspd` (~46 KB) resides directly inside `initramfs` (`boot.img`) and is launched by `init.sun8i.rc` via `/rtspd --wait-if wlan0 --port 8554`:

```text
  [sdv + libaw_net.so] ── TCP 127.0.0.1:6666 (control) ────► [  /rtspd  ]
                       ◄─ UDP 127.0.0.1:6670 (Annex-B H.264) ── [ (initramfs)] ──► RTSP :8554
```

* Sends `payload[128] = 1` on login so `sdv` streams video to `127.0.0.1:6670`, avoiding any port collision with `sdv`'s own socket on `6669`.
* Reassembles H.264 frames, tracks `seq` ordering, resyncs on the next IDR frame upon packet loss, and prepends SPS/PPS NAL units before every IDR frame.
* Uses a 32-slot reference-counted frame ring buffer (zero-copy across connected viewers) to keep memory footprint minimal on the 64 MB RAM target.
* Implements standard RTSP methods (`OPTIONS`, `DESCRIBE`, `SETUP` over UDP or TCP interleaved, `PLAY`, `TEARDOWN`, `GET_PARAMETER` / `SET_PARAMETER`) and RFC 6184 RTP/H.264 packetization (FU-A at 1400 B, 90 kHz clock).

---

## 3. Repository Structure

```text
├── awbridge.py                 # PC bridge (XDV UDP/TCP -> RTSP) for firmware without onboard rtspd
├── backup/                     # Reference images & unpacked firmware files (do not modify!)
│   ├── full_img_no_sta.fex     # Original stock factory firmware (Wi-Fi AP mode only)
│   ├── full_img_no_rtsp.fex    # Intermediate firmware (Wi-Fi STA enabled, no onboard RTSP)
│   └── ... (7 files)          # Unpacked internal components from the original firmware image
├── src/
│   ├── rtspd.c                 # Single-file C source for the onboard RTSP server (pthreads, no stdio bloat)
│   └── rtspd                   # Cross-compiled static ARM EABI5 binary (46,368 bytes)
├── ramdisk/                    # initramfs tree (original rootfs entries + /rtspd + modified init.sun8i.rc)
├── tools/
│   ├── build_rtspd.sh          # Cross-compiles rtspd.c using Zig
│   ├── build_boot.py           # Builds gzip cpio initramfs and repacks boot.img preserving inodes/modes
│   ├── repack_firmware.py      # Injects the updated boot partition into full_img.fex at offset 0x040000
│   ├── verify_image.py         # Verifies partition alignment, headers, and exact image size (8,126,464 bytes)
│   ├── repack.sh               # End-to-end build script: compile -> boot.img -> full_img.fex -> verify
│   └── unpack.py               # Utility to extract partitions (initramfs, squashfs) from full_img.fex
└── test/                       # Host-side end-to-end tests with a mock sdv server and RTSP clients
```

---

## 4. Toolchain & Building

* **Cross-Compilation (`Zig 0.13`):** Uses Zig's bundled `clang` + `musl` to produce a standalone static `ARM EABI5` binary natively on Windows or Linux without requiring Android NDK or WSL:
  ```bash
  zig cc -target arm-linux-musleabihf -static -no-pie -fno-pie -Os -s \
      -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables \
      -Wl,--gc-sections -ffunction-sections -fdata-sections -pthread \
      -o src/rtspd src/rtspd.c
  ```
* **Firmware Repacking (`Python 3`):** Scripts in `tools/` pack the `initramfs` cpio archive with original permissions, recalculate the `boot.img` SHA-1 checksum, and write the partition cleanly at `0x040000` inside `full_img.fex` while preserving the exact `8,126,464`-byte image size.
