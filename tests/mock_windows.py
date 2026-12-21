#!/usr/bin/env python3
"""Exercise the Windows collector's hub walk and struct parsing with fake IOCTL responses,
laid out per the packed usbioctl.h structures. Runs on any OS."""
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "windows"))
import usbtree as w  # noqa: E402


def dev_desc(cls, proto, vid, pid, bcd=0x0200, ncfg=1):
    return struct.pack("<BBHBBBBHHHBBBB", 18, 1, bcd, cls, 0, proto, 64, vid, pid, 0x100, 1, 2, 0, ncfg)


def config(*parts):
    body = b"".join(parts)
    return struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), 1, 1, 0, 0x80, 50) + body


def iface(num, alt, cls, neps):
    return struct.pack("<9B", 9, 4, num, alt, neps, cls, 0, 0, 0)


def ep(addr, typ, maxp, interval):
    return struct.pack("<BBBBHB", 7, 5, addr, typ, maxp, interval)


# Root hub: port 1 = HS multi-TT hub, port 2 = SS camera, port 3 = not enough bandwidth, 4 empty.
# Hub port 2 = FS mouse.
CAM_CFG = config(iface(0, 0, 0x0e, 0), iface(1, 0, 0x0e, 0), iface(1, 1, 0x0e, 1),
                 ep(0x81, 5, 1024, 1) + struct.pack("<BBBBH", 6, 0x30, 3, 0, 4096))
HUB_CFG = config(iface(0, 0, 9, 1), ep(0x81, 3, 1, 12))
MOUSE_CFG = config(iface(0, 0, 3, 1), ep(0x81, 3, 4, 10))
DEVICES = {
    ("ROOT", 1): dict(desc=dev_desc(9, 2, 0x05e3, 0x0610), speed=2, hub=True, cfg=HUB_CFG,
                      pipes=[ep(0x81, 3, 1, 12)], name="USB2.1 Hub", child="HUB1"),
    ("ROOT", 2): dict(desc=dev_desc(0xEF, 1, 0x2935, 0x0007, 0x0320), speed=2, ss=True,
                      cfg=CAM_CFG, pipes=[ep(0x81, 5, 1024, 1)], name="4K Capture"),
    ("ROOT", 3): dict(status=6),
    ("HUB1", 2): dict(desc=dev_desc(0, 0, 0x046d, 0xc077), speed=1, cfg=MOUSE_CFG,
                      pipes=[ep(0x81, 3, 4, 10)], name="Optical Mouse"),
}
NPORTS = {"ROOT": 4, "HUB1": 4}


class FakeWin(w.WinUSB):
    def __init__(self):  # skip ctypes setup
        self.driverkey_map = {}

    def open(self, path):
        return path.split("\\")[-1]

    def close(self, h):
        pass

    def devprop(self, devinst, prop):
        return None

    def ioctl(self, h, code, inbuf, outsize):
        if code == w.IOCTL_USB_GET_NODE_INFORMATION:
            return struct.pack("<IBBB", 0, 9, 0x29, NPORTS[h]) + bytes(outsize - 7)
        port = struct.unpack_from("<I", inbuf)[0]
        d = DEVICES.get((h, port))
        if code == w.IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX:
            if d is None:
                return struct.pack("<I", port) + bytes(31)  # status 0 = no device
            if "status" in d:
                return struct.pack("<I18sBBBHII", port, bytes(18), 0, 0, 0, 0, 0, d["status"])
            pipes = b"".join(p + struct.pack("<I", 0) for p in d["pipes"])
            return struct.pack("<I18sBBBHII", port, d["desc"], 1, d["speed"], d.get("hub", False),
                               7, len(d["pipes"]), 1) + pipes
        if code == w.IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2:
            flags = 0x3 if d and d.get("ss") else 0
            return struct.pack("<IIII", port, 16, 0x7 if h == "ROOT" else 0x3, flags)
        if code == w.IOCTL_USB_GET_PORT_CONNECTOR_PROPERTIES:
            return struct.pack("<IIIHH", port, 18, 0x9, 0, port + 4) + bytes(2)
        if code == w.IOCTL_USB_GET_NODE_CONNECTION_NAME:
            return struct.pack("<II", port, 0) + (d["child"] + "\0").encode("utf-16-le")
        if code == w.IOCTL_USB_GET_NODE_CONNECTION_DRIVERKEY_NAME:
            return None
        if code == w.IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION:
            _, _, _, wvalue, _, length = struct.unpack_from("<IBBHHH", inbuf)
            dtype, idx = wvalue >> 8, wvalue & 0xFF
            if dtype == 2:
                data = d["cfg"][:length]
            elif dtype == 3 and idx == 0:
                data = struct.pack("<BBH", 4, 3, 0x0409)
            elif dtype == 3:
                s = (d["name"] if idx == 2 else "Vendor").encode("utf-16-le")
                data = struct.pack("<BB", 2 + len(s), 3) + s
            else:
                return None
            return inbuf[:12] + data
        raise AssertionError(f"unexpected ioctl {code:#x}")


model = {"format": "usbtree-model", "controllers": []}
fw = FakeWin()
children, ports, err = fw.walk_hub("ROOT", "1", True)
assert err is None, err
model["controllers"].append({"name": "Fake xHCI", "bus": "1", "location": None,
                             "detail": "USBXHCI", "ports": ports, "children": children})
ctrl = w.Controller(model["controllers"][0])
hub, cam, bad = ctrl.children
assert hub.is_hub and hub.speed == w.HIGH and hub.children[0].name == "Optical Mouse"
assert hub.children[0].location == "1-1.2" and hub.children[0].speed == w.FULL
assert cam.speed == w.SUPER and cam.vendor == "Vendor"
assert cam.interfaces[1][1] == 1, "alt setting 1 should be inferred from the open isoch pipe"
assert abs(cam.reserved_Bps - 4096 / 125e-6) < 1, cam.reserved_Bps
assert bad.status == "NOT ENOUGH BANDWIDTH"
assert "Type-C" in ports[0]["label"] and "companion 5" in ports[0]["label"], ports[0]["label"]


class A:
    color, all_ports, bandwidth, verbose = False, True, True, True


w.render([ctrl], A, sys.stdout)
