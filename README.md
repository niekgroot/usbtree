# usbtree

A command-line tool for **macOS and Windows** that shows how your USB devices are connected, at what speed, and how much bus bandwidth each one has reserved.

![usbtree on Windows](windows/screenshot.png)

## Why this exists

usbtree was created to understand **how devices connect to their host, what path each one takes, and where the bandwidth and throughput limits are.**

A device that looks plugged straight into a laptop often isn't. Docks, monitors and cable hubs contain several hubs of their own. Every hop along the way limits the device:

- **The path.** Each device sits at the end of a chain: host controller → root port → one or more hubs → device. In the screenshot, the Brio 300 webcam goes through three hubs, starting at the dock's, before it reaches the host (`loc 1-1.3.4.1`). Device Manager and System Information show a flat list or a hard-to-follow tree; usbtree draws the whole path.
- **The USB 2 and USB 3 paths are separate.** A USB 3 hub or dock is really two hubs: one on the USB 3 side and one on the USB 2 *companion* side. A device that only speaks USB 2 (webcams, audio, HID, serial adapters) takes the 480 Mb/s path, even when the dock's cable is 5 or 10 Gb/s. In the screenshot, the dock's Ethernet and the WD drive use the USB 3 path. The cameras, audio and serial adapter all share the USB 2 path on the same physical port.
- **Shared links.** Everything below a root port shares that port's link. In the screenshot, ten devices share one 480 Mb/s path, and the webcam alone reserves about half of the bandwidth those devices are allowed to reserve.
- **Reserved bandwidth.** Webcams, audio interfaces, capture devices and HID devices reserve a fixed share of the bus up front: USB's interrupt and isochronous transfers. On a high-speed link only 80 % of the bus can be reserved this way. Once it's used up, the next device fails to start, with errors like "not enough bandwidth", a camera that won't open, or audio that drops out. It doesn't matter how much raw capacity seems to be free.
- **Transaction translators.** Full- and low-speed devices behind a USB 2 hub (keyboards, mice, USB audio, many dock audio chips) share one 12 Mb/s budget per transaction translator (TT), not the hub's 480 Mb/s.

usbtree puts all of this in one view, so you can see why a setup is struggling and which device to move to another port.

## Example: two webcams on one port

**Before** (first screenshot, top of this page): a Logitech Brio 300 and a Brio 100 both connect through the dock on laptop port 1. Every device below that port shares one USB 2 path with a periodic budget of 384 Mb/s (80 % of 480 Mb/s).

- The Brio 300 is streaming and reserves **196 Mb/s**, so the port 1 domain is already at **51 %**.
- The Brio 100 (`loc 1-1.4.2.1`) has only its 8 kb/s status endpoint reserved. Its video stream also needs about 196 Mb/s. Both cameras together would need **392 Mb/s, more than the 384 Mb/s budget**, so only one of them can stream at a time.

**After** (below): the hub chain carrying the Brio 300 is moved from the dock to laptop port 3, a root port of its own.

![After: second webcam on its own root port](windows/screenshot-2.png)

- Port 1 domain: the Brio 100 now streams, **196 Mb/s = 51 %** of budget.
- Port 3 domain: the Brio 300 streams, **196 Mb/s = 51 %** of budget.

Both cameras still run at the same 480 Mb/s high speed and stay on the same controller (Bus 1). Nothing about the devices changed. What changed is that each root port is a **separate bandwidth domain** with its own 384 Mb/s periodic budget, so the two cameras no longer compete for the same one. The total reserved bandwidth is the same; it is just split across two domains. Moving the camera to another port *on the same dock* would not have helped, because everything on the dock reaches the laptop through port 1.

It's useful when a webcam, audio interface or capture device won't start, drops out, or reports "not enough bandwidth".

## What it shows

- **The tree:** every controller, hub and device, with the port it's plugged into.
- **For each device:** vendor/product ID, negotiated speed (Low 1.5 Mb/s up to Super+ 10 Gb/s), address and location.
- **Reserved bandwidth for each device:** how much of the link its interrupt and isochronous endpoints claim. Webcams, audio and capture devices reserve the most. Storage and network adapters use bulk transfers, which reserve nothing; they show as *best-effort*.
- **Bandwidth domains:** for each controller, a bar for every group of devices that shares one pool of bandwidth, showing how full it is:
  - each **root port**, and everything plugged in below it
  - each **transaction translator (TT)** in a USB 2.0 hub. Full- and low-speed devices behind that hub (keyboards, mice, USB audio) share one 12 Mb/s budget per TT, even though the hub runs at 480 Mb/s. A *multi-TT* hub has a TT per port; a *single-TT* hub shares one TT across all ports.
- **Failed connections (Windows):** ports where a device was refused, for example *NOT ENOUGH BANDWIDTH*, *not enough power* or *over-current*.

USB 3 hubs show up twice, once on a USB 3 port and once on its USB 2 *companion* port. That's how USB 3 works: USB 2 devices plugged into the hub use the USB 2 side.

## Getting started

### Windows

Needs Python 3.8 or newer (`winget install Python.Python.3.12`). No admin rights, drivers or extra packages are needed.

```
cd usbtree\windows
.\usbtree.cmd
```

`usbtree.py` is one self-contained file. You can copy it, on its own, onto any PC and run `py usbtree.py`.

### macOS

Needs Python 3 and the Xcode command line tools (`xcode-select --install`). On first run, a small native helper (`usbdump.c`) is compiled automatically. macOS only exposes USB descriptors to native code, so the helper is needed.

```
cd usbtree/macos
./usbtree
```

## Options

| Option | Shows |
|---|---|
| *(none)* | tree, speeds, reserved bandwidth and domains |
| `-v` | also interfaces, drivers and every endpoint with its reservation |
| `-a` | also empty root ports |
| `-B` | tree and speeds only, no bandwidth |
| `--json` | the analysed tree as JSON |
| `--raw` | the raw collected data, to save or attach to a bug report |
| `--input FILE` | analyse a saved `--raw` file instead of this machine (works across platforms) |
| `--color never` | plain output, e.g. for pasting into a ticket |

## Reading the numbers

- **"reserved: 196 Mb/s (40.8% of own link)"**: the device's periodic endpoints claim 196 Mb/s of payload, which is 40.8 % of its own link's capacity.
- **Domain bars** compare the total reserved in that domain against the *periodic budget*. USB only lets periodic transfers use part of the bus: 80 % at high speed and 90 % at full, low and SuperSpeed. When a bar nears 100 %, the next webcam or audio device on that port or TT will fail to start.
- Reservations follow the same rules as the USB controller: the endpoint's packet size and burst/multiplier, every service interval, with intervals rounded down to a power of two.

## Limitations

- Figures are **payload only**. Protocol overhead (tokens, handshakes, bit stuffing, split transactions) is not included, so real bus time is a bit higher.
- Neither macOS nor Windows exposes the controller's own bandwidth table, so the numbers are worked out from each device's descriptors.
- **Reserved, not used:** the tool shows what devices have claimed, not live traffic. Neither OS provides per-device traffic counters.
- On Windows, the active alternate setting of each interface is inferred from the device's open endpoints, and 20 Gb/s (Gen 2x2) links show as 10 Gb/s.
- Reading descriptors on Windows briefly wakes suspended devices, as USBView does.

## How it works

| | macOS | Windows |
|---|---|---|
| Topology | IOKit registry (IOUSB plane) | SetupAPI + USB hub IOCTLs, the same calls USBView uses |
| Descriptors | `IOUSBDeviceInterface`, without opening or claiming the device | `IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION` |
| Active alternate settings | `IOUSBHostInterface` registry entries | inferred from open pipes |
| Language | Python + small C helper | pure Python (`ctypes`) |

Both scripts contain an identical analysis and rendering core, so each platform stays a single folder you can copy on its own.

## Development

`tests/check.sh` runs on a Mac without any USB hardware. It checks that:
- the shared core is identical in both scripts
- both versions give the same output for a synthetic device tree
- the Windows collector parses mocked hub IOCTL responses correctly

Run it after changing either script.
