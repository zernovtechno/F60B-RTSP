## [README.md на русском](./READMERUS.md)
# RTSP Server & Wi-Fi STA Mod for Rekam A320 / F60B 4K (Allwinner V3)

Custom firmware modification for the budget **Rekam A320 / F60B 4K** action camera powered by the **Allwinner V3 (`sun8iw8p1`)** SoC. This project adds Wi-Fi Station (**STA**) client mode and a built-in **onboard RTSP server** on port `:8554`, eliminating the need for the proprietary XDV mobile app or an external PC bridge. It also includes an archive of firmware images: Wi-Fi STA without RTSP, and the original stock dump.

---

## 1. Use Cases & Installation

These firmware images are compatible with cameras similar to the Rekam A320 (built on the F60B platform), such as the Digma DiCAM 310. Please note that each camera model uses its own display and camera sensor drivers, so these builds may not work out of the box on every device. This repository is provided for educational and reference purposes — you can use these files and tools to modify your own camera's firmware for Wi-Fi STA mode or an onboard RTSP server.  
[Discussion thread for these cameras on 4PDA.](https://4pda.to/forum/index.php?showtopic=759392&st=1400)

### 1.1 SD Card Preparation
For reliable firmware flashing and Wi-Fi STA script execution, use the following SD card configuration:
* **Capacity:** microSD card **up to 32–64 GB** (larger capacities may fail to initialize properly).
* **File System:** **FAT32** with a cluster size strictly set to **64 KB** (required for Wi-Fi STA mode to work properly).

### 1.2 Flashing the Firmware (`full_img.fex`)
`full_img.fex` is a ready-to-flash memory image that can be installed via the camera's built-in menu without disassembly or a hardware programmer:

0. Create a backup of **YOUR OWN** camera's firmware using the `backup-script-zipcompress` utility included in this repository at `/backup/script/backup.cmd`. [Backup instructions on 4PDA](https://4pda.to/forum/index.php?showtopic=759392&st=920#entry84040508).
1. Copy the desired firmware variant (described below) to the **root directory of the SD card** and make sure it is named **`full_img.fex`**.
2. Insert the SD card into the powered-off camera (ideally with a charged battery or external power connected) and turn it on.
3. Use the Power/Mode button to navigate to **Settings**, press the **Shutter (OK)** button to enter Settings, scroll to System Settings, go down to **Firmware Version**, press **OK**, then press **Up** and confirm the firmware update. [Flashing guide on 4PDA](https://4pda.to/forum/index.php?showtopic=759392&st=900#entry83940618).
4. While on the Firmware Version screen, press the **Up** button on the camera body to bring up the update confirmation prompt.
5. Select **Yes** and wait for the flashing process and automatic reboot to finish.
6. After rebooting, delete `full_img.fex` from the SD card to prevent accidental re-flashing.

### 1.3 Firmware Variants & Scenarios

Three firmware variants are available in this project (reference copies are stored in `backup/`):

#### Option A. Full Mod with Wi-Fi STA & Onboard RTSP (Main Build, `full_img.fex` in repo root)
* **Use Case:** The camera automatically connects to your router (2.4 GHz Wi-Fi Access Point) and serves a standard RTSP stream directly to VLC, FFmpeg, Frigate, Home Assistant, OBS, or any NVR without intermediaries.
* **SD Card Setup:** Create a `sta/` folder in the root of the SD card and place your network configuration (`camera.conf` with Wi-Fi credentials) and the `wpa_supplicant` binary inside. Without the configuration and `wpa_supplicant`, the camera will not join a network and will fall back to starting its own Wi-Fi Access Point.
* **Accessing the Stream:** Once booted and connected to Wi-Fi, the video stream is available at:
  ```text
  rtsp://<CAMERA_IP>:8554/live
  ```
  *(In stock Access Point mode, the camera also serves this stream at `rtsp://192.168.100.1:8554/live`).*

#### Option B. Intermediate Firmware with Wi-Fi STA Only (`backup/full_img_no_rtsp.fex`)
* **Use Case:** Ideal if you want the camera to join a Wi-Fi router as a client, while avoiding the load of the onboard RTSP daemon or handling stream restreaming/processing on a PC.
* **Installation & Setup:** Rename `full_img_no_rtsp.fex` to `full_img.fex`, flash it via the camera menu, and configure the `sta/` folder on the SD card.
* **Accessing the Stream:** Run the Python bridge script `awbridge.py` on your PC, passing the camera's local IP address:
  ```bash
  python awbridge.py <CAMERA_IP>
  ```
  The script performs the proprietary XDV handshake (`TCP 6666` / `UDP 6669`) and hosts a local RTSP server on the PC.

#### Option C. Original Factory Firmware (`backup/full_img_no_sta.fex`)
* **Use Case:** Restores the camera to its stock state (Wi-Fi Access Point mode only, for use with the stock XDV mobile app).
* **Installation:** Rename `full_img_no_sta.fex` to `full_img.fex` and flash it through the camera menu.
* **Note:** *This is a backup from my specific camera unit and is not guaranteed to work on yours.*

---

## 2. Architecture & Reverse Engineering Findings

### 2.1 Firmware Partition Map (`full_img.fex`)
The image has a strictly fixed size of **8,126,464 bytes (`0x7C0000`)** and contains the SPI NOR / NAND partition layout:

| Offset | Size | Partition | Content & Format |
| :--- | :--- | :--- | :--- |
| `0x000000` | 16 KiB | `boot0` | First-stage bootloader (`eGON.BT0`, BROM) |
| `0x006000` | ~220 KiB | `boot1` | U-Boot `2011.09-rc1` (Allwinner) |
| `0x040000` | 2.5 MiB | `boot` | Android `boot.img` (`ANDROID!`, page 2048, `zImage` + gzip cpio `initramfs`) |
| `0x2C0000` | 4.5 MiB | `system` | SquashFS 4.0 (XZ, 128 KiB blocks, `uid/gid 1008`), mounted at `/system` |
| `0x740000` | 512 KiB | `data` | JFFS2 (menu settings / `sunxi.db`), mounted at `/data` |

* **OS Boot:** U-Boot boots **Linux 3.4.39** (`Cortex-A7 / VFPv4`) with **Camdroid / Android 4.2.2 bionic** userland (64 MB RAM).
* **Initialization:** `init.sun8i.rc` loads camera sensor modules (`vfe_*`, `imx175`, etc.) and launches the stock camera app `/system/bin/sdv` along with `/sta.sh` to switch Wi-Fi into Station (STA) mode using `/mnt/extsd/sta/camera.conf` on the SD card.

### 2.2 Proprietary Camera Protocol (`sdv` + `libaw_net.so`)
Disassembling the ARM Thumb-2 code in `/system/lib/libaw_net.so` (`AWNetwork` / `CNetManage` / `TcpServer` / `UdpClient`) revealed how the video stream works:

1. **TCP Control (`127.0.0.1:6666`):** `TcpServer::run` listens on port `6666` (`INADDR_ANY`), allowing local connections via `loopback`. Packet format: `AB CD | u16 BE len | u32 BE kind | payload (LE)`.
2. **Authentication & Port Selection (`kind 0x110`):** 129-byte payload. `CheckLogin` checks the `"admin"` string at the start of the buffer and reads **`payload[128]`** as the UDP port offset for video streaming: `port = 6669 + payload[128]`.
3. **Handshake & Keepalives:** After login (`0x110`) and ping (`0x112` ↔ `0x113`), initialization commands (`0x1B39`, `0xA03E`, `0xA034`, `0xA011`, `0xA02A`) and stream start (`0x1FF`) are sent. Keeping the stream active requires periodic TCP `0x1B39` (every 2.5 s), TCP `0x112` (every 5 s), and UDP heartbeats (`BC DE 00 00 00 00 00 05`) to port `6669` (every 3 s).
4. **UDP Video Stream:** The CedarX/VE hardware encoder outputs Annex-B H.264 (SPS/PPS/IDR/P) via `CNetManage::pushVideoData`: `BC DE | u16 BE size | u16 BE seq | u8 client | u8 kind | body`.
   * `kind 2` — frame header (16 bytes, camera timestamp `u32 LE` at offset 12).
   * `kind 1` — 1000-byte frame chunks (a chunk `< 1000` bytes terminates the frame).

### 2.3 Onboard RTSP Server (`rtspd`)
To avoid rebuilding the `system` SquashFS partition, the static binary `/rtspd` (~46 KB) is placed directly inside `initramfs` (`boot.img`) and started via `init.sun8i.rc` using `/rtspd --wait-if wlan0 --port 8554`:

```text
  [sdv + libaw_net.so] ── TCP 127.0.0.1:6666 (control) ────► [  /rtspd  ]
                       ◄─ UDP 127.0.0.1:6670 (Annex-B H.264) ── [ (initramfs)] ──► RTSP :8554
```

* Sends `payload[128] = 1` during login, routing the camera's local UDP stream to `127.0.0.1:6670` (avoiding port conflicts with `sdv`'s stock socket on port `6669`).
* Reassembles H.264 frames, tracks `seq` ordering, resyncs on the next IDR frame if packets are lost, and prepends SPS/PPS before every keyframe.
* Stores frames in a 32-slot reference-counted ring buffer (zero-copy across viewers) for minimal RAM usage.
* Supports standard RTSP commands (`OPTIONS`, `DESCRIBE`, `SETUP` over UDP and TCP interleaved, `PLAY`, `TEARDOWN`, `GET_PARAMETER` / `SET_PARAMETER`) and RTP/H.264 packetization (RFC 6184, FU-A 1400 bytes, 90 kHz clock).

---

## 3. Repository Structure

#### *Note: The system layout and source code below correspond to the RTSP version (`full_img.fex`)*

```text
├── awbridge.py                 # PC bridge (XDV UDP/TCP -> RTSP) for firmware without onboard rtspd
├── backup/                     # Reference images, backup script & unpacked structures (do not modify!)
│   ├── full_img_no_sta.fex     # Original stock factory firmware (Wi-Fi AP mode only)
│   ├── full_img_no_rtsp.fex    # Intermediate firmware (Wi-Fi STA enabled, no onboard RTSP)
│   ├── script/backup.cmd       # ADB backup utility to dump your own camera's firmware
│   └── ... (7 files)           # Unpacked internal components from the original firmware image
├── src/
│   ├── rtspd.c                 # C source code for the onboard RTSP server (pthreads, no heavy stdio)
│   └── rtspd                   # Cross-compiled static ARM binary (46,368 bytes)
├── ramdisk/                    # initramfs tree (original files + /rtspd + modified init.sun8i.rc)
├── extract/                    # Unpacked camera system filesystem (all files, including Rekam images & sounds)
├── tools/
│   ├── build_rtspd.sh          # Cross-compiles rtspd.c via Zig
│   ├── build_boot.py           # Builds initramfs (gzip cpio) and new Android boot.img preserving permissions/inodes
│   ├── repack_firmware.py      # Injects the updated boot partition into full_img.fex at exact offset
│   ├── verify_image.py         # Verifies integrity, headers, and final image size (8,126,464 bytes)
│   ├── repack.sh               # Master rebuild script: compile -> boot.img -> full_img.fex -> verify
│   └── unpack.py               # Utility to unpack partitions (initramfs, squashfs) from full_img.fex for analysis
└── test/                       # Host-side end-to-end tests with a mock sdv and RTSP clients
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
* **Full Image Rebuild:**
  ```bash
  bash tools/repack.sh
  ```

---

## 5. References & Credits

* **Community findings from the 4PDA thread: [F60B 4K WiFi Action Camera Discussion](https://4pda.to)**
* **`wpa_supplicant` binary sourced from the [SJCAM SJ4000 Air Reverse Engineering Project](https://github.com)**
* **Most of the reverse engineering and code generation was carried out by Claude Sonnet 5.6 (medium) and DeepSeek-v4.1-flash-1214 (+pro)**

### [My article on the modification process (in Russian)](https://vk.ru/@zernovyt-rtsp-na-f60b-claude-deepseek-i-ya)
