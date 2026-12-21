#!/usr/bin/env python3
"""Generate a synthetic usbdump JSON with known descriptors, for testing usbtree
without real hardware:  python3 tests/make_fixture.py > tests/fixture.json
                        ./usbtree --input tests/fixture.json -v
"""
import json
import struct


def cfg(*ifaces, value=1, power=50):
    body = b"".join(ifaces)
    n_if = len({b[2] for b in split(body) if b[1] == 4})
    head = struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), n_if, value, 0, 0x80, power)
    return (head + body).hex()


def split(blob):
    i = 0
    while i < len(blob):
        yield blob[i:i + blob[i]]
        i += blob[i]


def iface(num, alt, cls, *eps, sub=0, proto=0):
    return struct.pack("<BBBBBBBBB", 9, 4, num, alt, len(eps), cls, sub, proto, 0) + b"".join(eps)


def ep(addr, typ, maxp, interval, ss=None, ssp=None):
    d = struct.pack("<BBBBHB", 7, 5, addr, typ, maxp, interval)
    if ss:
        burst, attrs, bpi = ss
        d += struct.pack("<BBBBH", 6, 0x30, burst, attrs, bpi)
    if ssp:
        d += struct.pack("<BBHI", 8, 0x31, 0, ssp)
    return d


def dev(name, vid, pid, speed, loc, port, cls=0, proto=0, configs=(), ifaces=(), children=(),
        link=None, addr=1):
    props = {"kUSBProductString": name, "idVendor": vid, "idProduct": pid, "locationID": loc,
             "bDeviceClass": cls, "bDeviceProtocol": proto, "kUSBCurrentConfiguration": 1}
    if link:
        props["UsbLinkSpeed"] = link
    return {
        "kind": "device", "id": loc, "name": name, "class": "IOUSBHostDevice", "props": props,
        "port": {"name": f"port{port}", "class": "AppleUSB20HubPort", "props": {"PortNumber": port}},
        "interfaces": [{"name": "IOUSBHostInterface", "class": "IOUSBHostInterface",
                        "props": {"bInterfaceNumber": n, "bAlternateSetting": a, "bInterfaceClass": c},
                        "drivers": d} for n, a, c, d in ifaces],
        "drivers": ["AppleUSBHostCompositeDevice"] if not cls else ["AppleUSB20Hub"],
        "ports": [], "usb": {"speed": speed, "address": addr, "current_config": 1,
                             "configs": list(configs)},
        "children": list(children),
    }


LOW, FULL, HIGH, SUPER = 0, 1, 2, 3

mouse = dev("Optical Mouse", 0x046d, 0xc077, FULL, 0x01110000, 1,
            configs=[cfg(iface(0, 0, 3, ep(0x81, 3, 8, 10)))],
            ifaces=[(0, 0, 3, ["AppleUserUSBHostHIDDevice"])], addr=3)
audio = dev("USB Audio Codec", 0x08bb, 0x2902, FULL, 0x01120000, 2,
            configs=[cfg(iface(0, 0, 1, sub=1),
                         iface(1, 0, 1, sub=2), iface(1, 1, 1, ep(0x01, 0x09, 192, 1), sub=2),
                         iface(2, 0, 1, sub=2), iface(2, 1, 1, ep(0x82, 0x05, 192, 1), sub=2))],
            ifaces=[(0, 0, 1, ["AppleUSBAudioDevice"]), (1, 1, 1, []), (2, 0, 1, [])], addr=4)
webcam = dev("HD Webcam", 0x046d, 0x085c, HIGH, 0x01130000, 3,
             configs=[cfg(iface(0, 0, 0x0e, ep(0x83, 3, 16, 8), sub=1),
                          iface(1, 0, 0x0e, sub=2),
                          iface(1, 6, 0x0e, ep(0x81, 0x05, 0x1400, 1), sub=2))],  # 1024 x3
             ifaces=[(0, 0, 0x0e, []), (1, 6, 0x0e, [])], addr=5)
hs_hub = dev("USB2.1 Hub", 0x05e3, 0x0610, HIGH, 0x01100000, 1, cls=9, proto=2,
             configs=[cfg(iface(0, 0, 9, ep(0x81, 3, 1, 12), proto=1),
                          iface(0, 1, 9, ep(0x81, 3, 1, 12), proto=2))],
             ifaces=[(0, 1, 9, [])], children=[mouse, audio, webcam], addr=2)

capture = dev("4K Capture", 0x2935, 0x0007, SUPER, 0x02210000, 1, link=5_000_000_000,
              configs=[cfg(iface(0, 0, 0x0e, ep(0x82, 3, 64, 8, ss=(0, 0, 64)), sub=1),
                           iface(1, 0, 0x0e, sub=2),
                           iface(1, 1, 0x0e, ep(0x81, 0x05, 1024, 1, ss=(15, 1, 32768)), sub=2))],
              ifaces=[(0, 0, 0x0e, ["AppleUSBVideo"]), (1, 1, 0x0e, [])], addr=7)
disk = dev("SSD Enclosure", 0x152d, 0x0583, SUPER, 0x02220000, 2, link=5_000_000_000,
           configs=[cfg(iface(0, 0, 8, ep(0x81, 2, 1024, 0, ss=(15, 0, 0)),
                              ep(0x02, 2, 1024, 0, ss=(15, 0, 0)), sub=6, proto=0x62))],
           ifaces=[(0, 0, 8, ["IOUSBMassStorageUASDriver"])], addr=8)
ss_hub = dev("USB3.0 Hub", 0x05e3, 0x0626, SUPER, 0x02200000, 2, cls=9, proto=3,
             link=5_000_000_000,
             configs=[cfg(iface(0, 0, 9, ep(0x81, 3, 2, 8, ss=(0, 0, 2))))],
             ifaces=[(0, 0, 9, [])], children=[capture, disk], addr=6)
kbd = dev("Keyboard", 0x413c, 0x2113, LOW, 0x00100000, 1,
          configs=[cfg(iface(0, 0, 3, ep(0x81, 3, 8, 24)))],
          ifaces=[(0, 0, 3, ["AppleUserUSBHostHIDDevice"])], addr=1)


def ctrl(loc, children):
    return {"kind": "controller", "id": loc, "name": "AppleT8112USBXHCI", "class": "AppleT8112USBXHCI",
            "props": {"locationID": loc, "UsbHostControllerProtocolRevision": "3.1"},
            "ports": [
                {"name": "hs", "class": "AppleUSB20XHCIARMPort",
                 "props": {"PortNumber": 1, "locationID": loc | 0x100000,
                           "name": {"$data": f"usb-drd{loc >> 24}-port-hs".encode().hex() + "00"},
                           "usb-c-port-number": {"$data": "01000000"}}},
                {"name": "ss", "class": "AppleUSB30XHCIARMPort",
                 "props": {"PortNumber": 1, "locationID": loc | 0x200000,
                           "name": {"$data": f"usb-drd{loc >> 24}-port-ss".encode().hex() + "00"},
                           "usb-c-port-number": {"$data": "01000000"}}}],
            "children": children}


for d in (hs_hub, ss_hub):
    d["port"] = None  # root port nodes are looked up via controller ports in real data
hs_hub["port"] = ctrl(0x01000000, [])["ports"][0]
ss_hub["port"] = ctrl(0x02000000, [])["ports"][1]
kbd["port"] = ctrl(0x00000000, [])["ports"][0]

print(json.dumps({"version": 1, "controllers": [
    ctrl(0x00000000, [kbd]),
    ctrl(0x01000000, [hs_hub]),
    ctrl(0x02000000, [ss_hub]),
]}, indent=1))
