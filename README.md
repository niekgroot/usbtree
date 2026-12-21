# usbtree

CLI for macOS and Windows that draws the USB topology as a tree and shows:

- for each device: the link speed, address and location
- the **periodic bandwidth each device reserves** (interrupt and isochronous endpoints of the active configuration and alternate settings)
- per **bandwidth domain** (each root port, plus each high-speed hub's transaction translator), the share of the periodic budget in use
- on Windows, ports where a device failed to enumerate, for example with **"not enough bandwidth"**

| Platform | Run | Needs |
|---|---|---|
| macOS | `macos/usbtree` | Python 3, Xcode command line tools (the small `usbdump.c` IOKit helper is compiled automatically on first run) |
| Windows | `windows\usbtree.cmd` or `py windows\usbtree.py` | Python 3.8+ only. `usbtree.py` is a single self-contained file you can copy anywhere. No admin rights needed. |

```
usbtree            # tree + bandwidth
usbtree -v         # + interfaces, drivers, per-endpoint reservations
usbtree -a         # + empty root ports
usbtree --json     # analysed tree as JSON
usbtree --raw      # raw collected data (attach this when something looks wrong)
usbtree --input saved.json   # analyse saved --raw output from any machine
```

`--raw` output from one machine can be analysed on another machine with `--input`, including across platforms.

## How it works

- **macOS:** `usbdump.c` walks the IOUSB registry plane and reads each device's configuration descriptors through `IOUSBDeviceInterface`, without opening or claiming the device. The active alternate setting of each interface comes from the registry.
- **Windows:** `ctypes` calls SetupAPI and the USB hub IOCTLs (the same calls USBView uses). Configuration and string descriptors are read through `IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION`. Windows doesn't report the active alternate setting, so it is inferred from the device's open pipes. SuperSpeed is detected with `IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2`, because the older call reports SuperSpeed devices as high speed. Drivers come from the device's devnode and its per-interface `MI_xx` children.
- **Both:** a shared analysis core works out the reservations the way an xHCI controller does:
  - LS/FS: `wMaxPacketSize` per frame. Interrupt intervals are rounded down to a power of two.
  - HS: `wMaxPacketSize × (1 + mult)` every 2^(bInterval-1) × 125 µs.
  - SS/SS+: `wBytesPerInterval` from the SuperSpeed endpoint companion, or `dwBytesPerInterval` from the SSP isochronous companion.
- The periodic limits used are 90 % of the frame for FS/LS, 80 % of the microframe for HS, and 90 % for SuperSpeed.

## Limitations

- Figures are **payload only**. Token, handshake, bit-stuffing and split-transaction overhead are not included, so real bus time is a bit higher.
- Neither OS exposes the xHCI controller's own bandwidth table, so the numbers are worked out from descriptors, not read back from the controller.
- Bulk and control transfers reserve nothing, so they are listed as best effort.
- Neither OS has per-device traffic counters, so actual usage can't be shown.
- On Windows, SuperSpeedPlus is shown as 10 Gb/s; Gen 2x2 (20 Gb/s) links are not told apart.
- Reading string and configuration descriptors on Windows briefly wakes selectively suspended devices, as USBView does.

## Development

The analysis/rendering core is duplicated between `macos/usbtree` and `windows/usbtree.py`, so each platform stays a single file. Edit both copies together. `tests/check.sh` verifies that they are identical, then runs:
- both versions against a synthetic fixture
- the Windows collector against mocked hub IOCTLs

No USB hardware is needed for any of this.
