#!/usr/bin/env python3
"""usbtree (Windows) - show the USB topology as a tree, with link speeds and the
periodic (interrupt + isochronous) bandwidth each device has reserved.

Pure Python (3.8+, standard library only). It uses ctypes to call the same
SetupAPI and USB hub IOCTLs that Microsoft's USBView uses. No admin rights
or compiler needed.
Active alternate settings are inferred from each device's open pipes.
See ../README.md for how the bandwidth figures are derived and their limits.
"""
import struct
import sys

# ============================================================================
# BEGIN SHARED CORE
# This block is identical in macos/usbtree and windows/usbtree.py
# (tests/check.sh verifies). Edit both copies together.
#
# The platform collectors produce a neutral "model":
#   {"format": "usbtree-model", "controllers": [controller...]}
#   controller: name, bus, location, detail, ports[{port,label,location}], children[device]
#   device: name, vendor, vid, pid, serial, location, port, port_label, address,
#           speed (0=LS 1=FS 2=HS 3=SS 4=SS+ 5=SS+2x2), link_bps, dev_class,
#           dev_protocol, is_hub, drivers[], iface_drivers{num:[...]}, configs[hex],
#           current_config, active_alts{num:alt} | null, open_pipes[...] | null,
#           error, status, children[device]
# ============================================================================

LOW, FULL, HIGH, SUPER, SUPERPLUS, SUPERPLUS2 = range(6)
SPEED_NAME = {LOW: "Low", FULL: "Full", HIGH: "High", SUPER: "Super",
              SUPERPLUS: "Super+", SUPERPLUS2: "Super+ 2x2"}
SPEED_BPS = {LOW: 1_500_000, FULL: 12_000_000, HIGH: 480_000_000,
             SUPER: 5_000_000_000, SUPERPLUS: 10_000_000_000,
             SUPERPLUS2: 20_000_000_000}
# Fraction of the bus that may be allocated to periodic transfers
PERIODIC_LIMIT = {LOW: 0.90, FULL: 0.90, HIGH: 0.80, SUPER: 0.90,
                  SUPERPLUS: 0.90, SUPERPLUS2: 0.90}
EP_TYPES = ("control", "isoch", "bulk", "interrupt")
CLASS_NAMES = {
    0x00: "per-interface", 0x01: "Audio", 0x02: "CDC", 0x03: "HID", 0x05: "Physical",
    0x06: "Image", 0x07: "Printer", 0x08: "Mass Storage", 0x09: "Hub",
    0x0A: "CDC-Data", 0x0B: "Smart Card", 0x0D: "Content Security", 0x0E: "Video",
    0x0F: "Healthcare", 0x10: "Audio/Video", 0x11: "Billboard", 0x12: "USB-C Bridge",
    0x3C: "I3C", 0xDC: "Diagnostic", 0xE0: "Wireless", 0xEF: "Misc",
    0xFE: "App-specific", 0xFF: "Vendor",
}
SPEED_COLOR = {LOW: "90", FULL: "33", HIGH: "36", SUPER: "34", SUPERPLUS: "35", SUPERPLUS2: "35"}


def link_payload_Bps(speed, link_bps=None):
    """Payload bytes/s a link can carry (8b/10b for Gen1, 128b/132b for Gen2 removed)."""
    bps = link_bps or SPEED_BPS[speed]
    if speed >= SUPERPLUS:
        return bps * 128 / 132 / 8
    if speed == SUPER:
        return bps * 8 / 10 / 8
    return bps / 8


class Style:
    def __init__(self, on):
        self.on = on

    def __call__(self, text, code):
        return f"\033[{code}m{text}\033[0m" if self.on else text


def fmt_rate(Bps):
    bits = Bps * 8
    for unit, div in (("Gb/s", 1e9), ("Mb/s", 1e6), ("kb/s", 1e3)):
        if bits >= div:
            return f"{bits / div:.3g} {unit}"
    return f"{bits:.0f} b/s"


def fmt_speed(speed, link_bps=None):
    bps = link_bps or SPEED_BPS.get(speed)
    if not bps:
        return "?"
    return f"{bps / 1e9:g} Gb/s" if bps >= 1e9 else f"{bps / 1e6:g} Mb/s"


def fmt_interval(seconds):
    return f"{seconds * 1e3:g} ms" if seconds >= 1e-3 else f"{seconds * 1e6:g} µs"


def fmt_pct(frac):
    pct = frac * 100
    if pct == 0:
        return "0%"
    return "<0.1%" if pct < 0.1 else f"{pct:.1f}%"


def usage_bar(frac, width, S):
    # box-drawing characters: they render at a consistent width in Windows Terminal too
    filled = min(width, round(frac * width))
    col = "32" if frac < 0.5 else "33" if frac < 0.85 else "31"
    return S("━" * filled, col) + S("─" * (width - filled), "90")

# ---------------------------------------------------------------- descriptors

def parse_config(raw):
    """Parse a configuration descriptor blob into interfaces/alt settings/endpoints."""
    cfg = {"value": None, "max_power_units": 0, "attributes": 0, "interfaces": {}}
    alt = ep = None
    i = 0
    while i + 2 <= len(raw):
        ln, typ = raw[i], raw[i + 1]
        if ln < 2 or i + ln > len(raw):
            break
        d = raw[i:i + ln]
        if typ == 0x02 and ln >= 9:
            cfg["value"], cfg["attributes"], cfg["max_power_units"] = d[5], d[7], d[8]
        elif typ == 0x04 and ln >= 9:
            alt = {"number": d[2], "alt": d[3], "class": d[5], "subclass": d[6],
                   "protocol": d[7], "endpoints": []}
            cfg["interfaces"].setdefault(d[2], {})[d[3]] = alt
            ep = None
        elif typ == 0x05 and ln >= 7 and alt is not None:
            ep = {"address": d[2], "attributes": d[3], "type": EP_TYPES[d[3] & 3],
                  "wMaxPacketSize": d[4] | d[5] << 8, "bInterval": d[6],
                  "ss": None, "ssp_bytes": None}
            alt["endpoints"].append(ep)
        elif typ == 0x30 and ln >= 6 and ep is not None:
            ep["ss"] = {"bMaxBurst": d[2], "bmAttributes": d[3],
                        "wBytesPerInterval": d[4] | d[5] << 8}
        elif typ == 0x31 and ln >= 8 and ep is not None:
            ep["ssp_bytes"] = int.from_bytes(d[4:8], "little")
        i += ln
    return cfg


def endpoint_reservation(ep, speed):
    """(bytes_per_interval, interval_seconds, detail) for a periodic endpoint, else None."""
    t = ep["attributes"] & 3
    if t not in (1, 3):
        return None
    wmax = ep["wMaxPacketSize"]
    maxp = wmax & 0x7FF
    b_int = ep["bInterval"]
    if speed in (LOW, FULL):
        if t == 1:  # FS isoch: 2^(bInterval-1) frames
            frames = 2 ** (min(max(b_int, 1), 16) - 1)
        else:       # interrupt: bInterval frames, rounded down to a power of two by xHCI
            frames = 1 << (max(b_int, 1).bit_length() - 1)
        return maxp, frames * 1e-3, f"{maxp} B"
    interval = (2 ** (min(max(b_int, 1), 16) - 1)) * 125e-6
    if speed == HIGH:
        mult = ((wmax >> 11) & 3) + 1
        return maxp * mult, interval, f"{maxp} B" + (f" ×{mult}" if mult > 1 else "")
    ss = ep["ss"]
    if ep["ssp_bytes"] is not None and ss and ss["bmAttributes"] & 0x80:
        return ep["ssp_bytes"], interval, f"{ep['ssp_bytes']} B/int"
    if ss:
        burst = ss["bMaxBurst"] + 1
        mult = (ss["bmAttributes"] & 3) + 1 if t == 1 else 1
        bpi = ss["wBytesPerInterval"] or maxp * burst * mult
        detail = f"{maxp} B ×{burst} burst" + (f" ×{mult}" if mult > 1 else "") + f" ({bpi} B/int)"
        return bpi, interval, detail
    return maxp, interval, f"{maxp} B (no SS companion)"

# ---------------------------------------------------------------- model

class Device:
    def __init__(self, n, parent):
        self.parent = parent
        self.name = n.get("name") or "?"
        self.vendor = n.get("vendor") or ""
        self.vid = n.get("vid") or 0
        self.pid = n.get("pid") or 0
        self.serial = n.get("serial")
        self.location = str(n.get("location") or "?")
        self.address = n.get("address")
        self.port = n.get("port")
        self.port_label = n.get("port_label") or (f"port {self.port}" if self.port else "port ?")
        speed = n.get("speed")
        self.speed = speed if speed in SPEED_NAME else None
        self.link_bps = n.get("link_bps")
        self.dev_class = n.get("dev_class") or 0
        self.dev_protocol = n.get("dev_protocol") or 0
        self.is_hub = bool(n.get("is_hub", self.dev_class == 9))
        self.drivers = n.get("drivers") or []
        self.iface_drivers = {int(k): v for k, v in (n.get("iface_drivers") or {}).items()}
        self.error = n.get("error")
        self.status = n.get("status")
        self.children = [Device(c, self) for c in n.get("children") or []]
        self.config = self._active_config(n)
        self.alt_source = None
        self.interfaces = []     # (num, alt, class, [endpoint entries])
        self.endpoints = []
        if self.config:
            self._collect(n)
        self.reserved_Bps = sum(e["Bps"] for e in self.endpoints)

    def _active_config(self, n):
        cfgs = [parse_config(bytes.fromhex(b)) for b in n.get("configs") or [] if b]
        if not cfgs:
            return None
        cur = n.get("current_config")
        return next((c for c in cfgs if cur is not None and c["value"] == cur), cfgs[0])

    def _active_alts(self, n):
        if n.get("active_alts") is not None:
            self.alt_source = "reported"
            return {int(k): v for k, v in n["active_alts"].items()}
        pipes = n.get("open_pipes")
        if pipes is None:
            self.alt_source = "assumed"
            return {}
        # Infer each interface's alternate setting from the endpoints that are open.
        self.alt_source = "pipes"
        exact = {(p["address"], p["wMaxPacketSize"], p["bInterval"]) for p in pipes}
        addrs = {p["address"] for p in pipes}
        active = {}
        for num, alts in self.config["interfaces"].items():
            cands = []
            for altno, alt in alts.items():
                eps = [(e["address"], e["wMaxPacketSize"], e["bInterval"]) for e in alt["endpoints"]]
                # identical-looking alts: a multi-TT hub is run in multi-TT mode (alt with protocol 2)
                pref = int(self.is_hub and self.dev_protocol == 2 and alt["protocol"] == 2)
                if not eps:
                    cands.append((0, pref, -altno, altno))
                elif all(x in exact for x in eps):
                    cands.append((2 * len(eps), pref, -altno, altno))
                elif all(x[0] in addrs for x in eps):
                    cands.append((2 * len(eps) - 1, pref, -altno, altno))
            active[num] = max(cands)[3] if cands else min(alts)
        return active

    def _collect(self, n):
        active = self._active_alts(n)
        speed = self.speed if self.speed is not None else HIGH
        for num, alts in sorted(self.config["interfaces"].items()):
            alt = alts.get(active.get(num, 0)) or alts[min(alts)]
            entries = []
            for ep in alt["endpoints"]:
                e = {"iface": num, "alt": alt["alt"], "ep": ep, "Bps": 0.0,
                     "detail": None, "interval": None}
                res = endpoint_reservation(ep, speed)
                if res:
                    bpi, interval, detail = res
                    e.update(Bps=bpi / interval, detail=detail, interval=interval)
                entries.append(e)
            self.interfaces.append((num, alt["alt"], alt["class"], entries))
            self.endpoints.extend(entries)

    @property
    def speed_name(self):
        return SPEED_NAME.get(self.speed, "?")

    @property
    def link_Bps(self):
        return link_payload_Bps(self.speed, self.link_bps) if self.speed is not None else None

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def tt_hub(self):
        """For LS/FS devices: nearest upstream high-speed hub and the port the branch hangs off."""
        if self.speed not in (LOW, FULL):
            return None, None
        child, p = self, self.parent
        while p is not None:
            if p.speed == HIGH and p.is_hub:
                return p, child.port
            child, p = p, p.parent
        return None, None


class Controller:
    def __init__(self, n):
        self.name = n.get("name") or "?"
        self.bus = n.get("bus")
        self.location = n.get("location")
        self.detail = n.get("detail")
        self.ports = n.get("ports") or []
        self.children = [Device(c, None) for c in n.get("children") or []]


def compute_domains(ctrl):
    """Group periodic reservations into bandwidth domains.

    * Each root port is its own domain, at the speed of the device attached to it.
    * Each high-speed hub's transaction translator is a full-speed domain shared by the LS/FS
      devices behind it (one per hub for single-TT hubs, one per port for multi-TT hubs).
    """
    domains = {}

    def dom(key, label, speed, link_bps):
        if key not in domains:
            cap = link_payload_Bps(speed, link_bps)
            domains[key] = {"label": label, "speed": speed, "capacity_Bps": cap,
                            "budget_Bps": cap * PERIODIC_LIMIT[speed], "used_time": 0.0,
                            "used_Bps": 0.0, "devices": 0}
        return domains[key]

    for top in ctrl.children:
        if top.speed is None:
            continue
        rlabel = f"{top.port_label} ({top.speed_name}-speed)"
        for d in top.walk():
            if not d.reserved_Bps or d.speed is None:
                continue
            r = dom(("root", top.location), rlabel, top.speed, top.link_bps)
            if d.speed in (LOW, FULL) and top.speed in (LOW, FULL):
                # LS on an FS segment takes 8x the bus time of the same FS payload
                r["used_time"] += d.reserved_Bps / link_payload_Bps(d.speed)
            else:
                r["used_time"] += d.reserved_Bps / r["capacity_Bps"]
            r["used_Bps"] += d.reserved_Bps
            r["devices"] += 1
            hub, port = d.tt_hub()
            if hub is not None:
                multi = hub.dev_protocol == 2
                key = ("tt", hub.location, port if multi else None)
                label = f"TT of “{hub.name}”" + (f" port {port}" if multi else " (single TT)")
                t = dom(key, label, FULL, None)
                t["used_time"] += d.reserved_Bps / link_payload_Bps(d.speed)
                t["used_Bps"] += d.reserved_Bps
                t["devices"] += 1
    for v in domains.values():
        v["used_frac_of_budget"] = v["used_time"] / PERIODIC_LIMIT[v["speed"]]
    return domains

# ---------------------------------------------------------------- rendering

def render(controllers, args, out):
    S = Style(args.color)
    for ci, ctrl in enumerate(controllers):
        if ci:
            out.write("\n")
        extra = [x for x in (ctrl.detail, ctrl.location and f"location {ctrl.location}") if x]
        out.write(S(f"Bus {ctrl.bus}  {ctrl.name}", "1")
                  + (S("  (" + ", ".join(extra) + ")", "2") if extra else "") + "\n")
        items = [(d.location, d) for d in ctrl.children]
        if args.all_ports:
            used = {d.location for d in ctrl.children}
            items += [(p.get("location"), p) for p in ctrl.ports if p.get("location") not in used]
            items.sort(key=lambda x: _natural(x[0]))
        if not items:
            out.write(S("  (no devices)", "2") + "\n")
        for i, (_, d) in enumerate(items):
            last = i == len(items) - 1
            if isinstance(d, dict):
                out.write(("└─ " if last else "├─ ") + S(f"{d.get('label')}  (empty)", "2") + "\n")
            else:
                render_device(d, "", last, args, S, out)
        if args.bandwidth:
            domains = compute_domains(ctrl)
            if domains:
                out.write(S("  Periodic bandwidth domains:", "1") + "\n")
                for v in domains.values():
                    frac = v["used_frac_of_budget"]
                    col = "32" if frac < 0.5 else "33" if frac < 0.85 else "31"
                    out.write(f"    {usage_bar(frac, 20, S)} {S(fmt_pct(frac).rjust(6), col)}  "
                              f"{v['label']}: {fmt_rate(v['used_Bps'])} reserved of "
                              f"{fmt_rate(v['budget_Bps'])} periodic budget "
                              f"({int(PERIODIC_LIMIT[v['speed']] * 100)}% of "
                              f"{fmt_rate(v['capacity_Bps'])}), {v['devices']} device(s)\n")


def _natural(s):
    import re
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]


def render_device(d, prefix, last, args, S, out):
    branch, cont = ("└─ ", "   ") if last else ("├─ ", "│  ")
    sub = prefix + cont + ("│  " if d.children else "   ")
    if d.status:
        out.write(prefix + branch + S(d.port_label, "2") + " ─ " + S(f"{d.name}  [{d.status}]", "31") + "\n")
    else:
        sp = d.speed
        speed_txt = S(f"{d.speed_name} {fmt_speed(sp, d.link_bps)}" if sp is not None else "speed ?",
                      SPEED_COLOR.get(sp, "0"))
        name = d.name
        if d.vendor and not name.lower().startswith(d.vendor.lower()):
            name = f"{d.vendor} {name}"
        kind = ""
        if d.is_hub:
            kind = " [hub" + (", multi-TT" if sp == HIGH and d.dev_protocol == 2 else "") + "]"
        line = f"{S(d.port_label, '2')} ─ {S(name, '1')}{kind}  {d.vid:04x}:{d.pid:04x}  {speed_txt}"
        if d.address is not None:
            line += S(f"  addr {d.address}", "2")
        line += S(f"  loc {d.location}", "2")
        out.write(prefix + branch + line + "\n")
        if args.bandwidth:
            out.write(sub + bandwidth_line(d, S) + "\n")
        if args.verbose:
            render_details(d, sub, S, out)
    for i, c in enumerate(d.children):
        render_device(c, prefix + cont, i == len(d.children) - 1, args, S, out)


def bandwidth_line(d, S):
    if d.config is None:
        why = d.error or "no configuration descriptor"
        return S(f"bandwidth: unavailable ({why})", "33")
    periodic = [e for e in d.endpoints if e["Bps"]]
    best = [e for e in d.endpoints if not e["Bps"]]
    if not periodic:
        txt = "reserved: none"
    else:
        frac = d.reserved_Bps / d.link_Bps if d.link_Bps else 0
        col = "32" if frac < 0.3 else "33" if frac < 0.6 else "31"
        txt = (f"reserved: {S(fmt_rate(d.reserved_Bps), col)} "
               f"({fmt_pct(frac)} of own link, {len(periodic)} periodic EP)")
    if best:
        txt += f"  best-effort: {len(best)} bulk/ctrl EP"
    if d.alt_source == "assumed":
        txt += S("  [alt settings assumed]", "33")
    power = d.config["max_power_units"] * (8 if d.speed is not None and d.speed >= SUPER else 2)
    txt += S(f"  max power {power} mA", "2")
    return S("bandwidth ", "2") + txt


def render_details(d, prefix, S, out):
    if d.serial:
        out.write(prefix + S(f"serial {d.serial}", "2") + "\n")
    if d.drivers:
        out.write(prefix + S("driver " + ", ".join(d.drivers), "2") + "\n")
    for num, alt, cls, eps in d.interfaces:
        drv = ", ".join(d.iface_drivers.get(num, []))
        out.write(prefix + S(f"if {num}.{alt} {CLASS_NAMES.get(cls, f'0x{cls:02x}')}"
                             + ("  (no endpoints)" if not eps else "")
                             + (f"  → {drv}" if drv else ""), "2") + "\n")
        for e in eps:
            ep = e["ep"]
            desc = f"  ep 0x{ep['address']:02x} {'IN ' if ep['address'] & 0x80 else 'OUT'} {ep['type']:<9}"
            if e["Bps"]:
                desc += f" {e['detail']} every {fmt_interval(e['interval'])} = {fmt_rate(e['Bps'])}"
            else:
                desc += f" maxp {ep['wMaxPacketSize'] & 0x7FF} B"
            out.write(prefix + S(desc, "2") + "\n")


def to_json(controllers):
    def dev(d):
        return {
            "name": d.name, "vendor": d.vendor, "vid": d.vid, "pid": d.pid, "serial": d.serial,
            "location": d.location, "address": d.address, "port": d.port, "speed": d.speed_name,
            "link_bps": d.link_bps or SPEED_BPS.get(d.speed), "hub": d.is_hub,
            "status": d.status, "error": d.error, "reserved_bytes_per_s": d.reserved_Bps,
            "alt_settings_source": d.alt_source,
            "endpoints": [{
                "interface": e["iface"], "alt": e["alt"], "address": e["ep"]["address"],
                "type": e["ep"]["type"], "wMaxPacketSize": e["ep"]["wMaxPacketSize"],
                "bInterval": e["ep"]["bInterval"], "interval_s": e["interval"],
                "reserved_bytes_per_s": e["Bps"],
            } for e in d.endpoints],
            "children": [dev(c) for c in d.children],
        }
    return [{
        "bus": c.bus, "name": c.name, "location": c.location, "detail": c.detail,
        "devices": [dev(d) for d in c.children],
        "domains": [dict(v, speed=SPEED_NAME[v["speed"]]) for v in compute_domains(c).values()],
    } for c in controllers]


def run(collect_live, convert_raw):
    """Shared CLI. collect_live(args) -> raw data; convert_raw(raw) -> model."""
    import argparse
    import json
    import os
    import sys
    ap = argparse.ArgumentParser(
        description="Show the USB tree with link speeds and reserved periodic bandwidth.")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="show interfaces, drivers and per-endpoint reservations")
    ap.add_argument("-a", "--all-ports", action="store_true", help="also list empty root ports")
    ap.add_argument("-B", "--no-bandwidth", dest="bandwidth", action="store_false",
                    help="hide bandwidth information")
    ap.add_argument("--json", action="store_true", help="print the analysed tree as JSON")
    ap.add_argument("--raw", action="store_true", help="print the raw collected data (for bug reports)")
    ap.add_argument("--dump-model", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--input", metavar="FILE",
                    help="read saved --raw output (or a model) instead of the live system")
    ap.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    args = ap.parse_args()
    args.color = (args.color == "always" or
                  (args.color == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR")))
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    if args.input:
        with open(args.input, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        raw = collect_live(args)
    if args.raw:
        json.dump(raw, sys.stdout, indent=1)
        print()
        return
    model = raw if raw.get("format") == "usbtree-model" else convert_raw(raw)
    if args.dump_model:
        json.dump(model, sys.stdout, indent=1)
        print()
        return
    controllers = [Controller(c) for c in model.get("controllers", [])]
    if args.json:
        json.dump(to_json(controllers), sys.stdout, indent=2)
        print()
        return
    render(controllers, args, sys.stdout)

# ============================================================================
# END SHARED CORE
# ============================================================================

# ---------------------------------------------------------------- Windows collector

GUID_DEVINTERFACE_USB_HOST_CONTROLLER = "3ABF6F2D-71C4-462A-8A92-1E6861E6AF27"


def _ctl(function):  # CTL_CODE(FILE_DEVICE_USB, function, METHOD_BUFFERED, FILE_ANY_ACCESS)
    return (0x22 << 16) | (function << 2)


IOCTL_USB_GET_ROOT_HUB_NAME = _ctl(258)
IOCTL_USB_GET_NODE_INFORMATION = _ctl(258)
IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION = _ctl(260)
IOCTL_USB_GET_NODE_CONNECTION_NAME = _ctl(261)
IOCTL_USB_GET_NODE_CONNECTION_DRIVERKEY_NAME = _ctl(264)
IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX = _ctl(274)
IOCTL_USB_GET_PORT_CONNECTOR_PROPERTIES = _ctl(278)
IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2 = _ctl(279)

CONNECTION_STATUS = {
    0: None, 1: "connected", 2: "enumeration failed", 3: "general failure",
    4: "over-current", 5: "not enough power", 6: "NOT ENOUGH BANDWIDTH",
    7: "hub nested too deeply", 8: "in legacy hub", 9: "enumerating", 10: "reset",
}
CM_DRP_DEVICEDESC, CM_DRP_SERVICE, CM_DRP_DRIVER = 0x01, 0x05, 0x0A
CM_DRP_FRIENDLYNAME, CM_DRP_LOCATION_INFORMATION = 0x0D, 0x0E
PIPE_INFO_SIZE = 11          # packed USB_ENDPOINT_DESCRIPTOR (7) + ULONG ScheduleOffset
CONN_INFO_HEADER = 35        # packed USB_NODE_CONNECTION_INFORMATION_EX up to PipeList
MAX_PIPES = 64


class WinUSB:
    def __init__(self):
        import ctypes
        import uuid
        from ctypes import wintypes as wt
        self.ct, self.wt = ctypes, wt
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.sa = ctypes.WinDLL("setupapi", use_last_error=True)
        self.cm = ctypes.WinDLL("cfgmgr32")

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                        ("Data4", ctypes.c_ubyte * 8)]

        class SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("ClassGuid", GUID), ("DevInst", wt.DWORD),
                        ("Reserved", ctypes.c_size_t)]

        class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("InterfaceClassGuid", GUID), ("Flags", wt.DWORD),
                        ("Reserved", ctypes.c_size_t)]

        self.GUID, self.DEVINFO, self.IFDATA = GUID, SP_DEVINFO_DATA, SP_DEVICE_INTERFACE_DATA

        def guid(s):
            u = uuid.UUID(s)
            g = GUID(u.fields[0], u.fields[1], u.fields[2])
            g.Data4[:] = list(u.bytes[8:])
            return g
        self.guid = guid

        HDEV = ctypes.c_void_p
        P = ctypes.POINTER
        sa, k32, cm = self.sa, self.k32, self.cm
        sa.SetupDiGetClassDevsW.argtypes = [P(GUID), wt.LPCWSTR, wt.HWND, wt.DWORD]
        sa.SetupDiGetClassDevsW.restype = HDEV
        sa.SetupDiEnumDeviceInterfaces.argtypes = [HDEV, P(SP_DEVINFO_DATA), P(GUID), wt.DWORD,
                                                   P(SP_DEVICE_INTERFACE_DATA)]
        sa.SetupDiEnumDeviceInterfaces.restype = wt.BOOL
        sa.SetupDiGetDeviceInterfaceDetailW.argtypes = [HDEV, P(SP_DEVICE_INTERFACE_DATA),
                                                        ctypes.c_void_p, wt.DWORD, P(wt.DWORD),
                                                        P(SP_DEVINFO_DATA)]
        sa.SetupDiGetDeviceInterfaceDetailW.restype = wt.BOOL
        sa.SetupDiEnumDeviceInfo.argtypes = [HDEV, wt.DWORD, P(SP_DEVINFO_DATA)]
        sa.SetupDiEnumDeviceInfo.restype = wt.BOOL
        sa.SetupDiDestroyDeviceInfoList.argtypes = [HDEV]
        k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    wt.DWORD, wt.HANDLE]
        k32.CreateFileW.restype = wt.HANDLE
        k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                        ctypes.c_void_p, wt.DWORD, P(wt.DWORD), ctypes.c_void_p]
        k32.DeviceIoControl.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        cm.CM_Get_DevNode_Registry_PropertyW.argtypes = [wt.DWORD, wt.ULONG, P(wt.ULONG),
                                                         ctypes.c_void_p, P(wt.ULONG), wt.ULONG]
        cm.CM_Get_Device_IDW.argtypes = [wt.DWORD, ctypes.c_wchar_p, wt.ULONG, wt.ULONG]
        cm.CM_Get_Child.argtypes = [P(wt.DWORD), wt.DWORD, wt.ULONG]
        cm.CM_Get_Sibling.argtypes = [P(wt.DWORD), wt.DWORD, wt.ULONG]
        self.INVALID = ctypes.c_void_p(-1).value
        self.driverkey_map = self._driverkey_map()

    # ---- SetupAPI / cfgmgr32
    def devprop(self, devinst, prop):
        ct, wt = self.ct, self.wt
        size = wt.ULONG(0)
        self.cm.CM_Get_DevNode_Registry_PropertyW(devinst, prop, None, None, ct.byref(size), 0)
        if not size.value:
            return None
        buf = ct.create_string_buffer(size.value + 2)
        if self.cm.CM_Get_DevNode_Registry_PropertyW(devinst, prop, None, buf, ct.byref(size), 0):
            return None
        return buf.raw[:size.value].decode("utf-16-le", "replace").split("\0")[0] or None

    def device_id(self, devinst):
        buf = self.ct.create_unicode_buffer(512)
        return buf.value if self.cm.CM_Get_Device_IDW(devinst, buf, 512, 0) == 0 else ""

    def children(self, devinst):
        ct, wt = self.ct, self.wt
        out, child = [], wt.DWORD()
        if self.cm.CM_Get_Child(ct.byref(child), devinst, 0) != 0:
            return out
        while True:
            out.append(child.value)
            nxt = wt.DWORD()
            if self.cm.CM_Get_Sibling(ct.byref(nxt), child.value, 0) != 0:
                return out
            child = nxt

    def _driverkey_map(self):
        """Driver key ("{36fc9e60-...}\\0012") -> devinst, for every present device."""
        ct = self.ct
        DIGCF_PRESENT, DIGCF_ALLCLASSES = 0x2, 0x4
        h = self.sa.SetupDiGetClassDevsW(None, None, None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
        m = {}
        if h in (None, self.INVALID):
            return m
        try:
            i = 0
            info = self.DEVINFO()
            info.cbSize = ct.sizeof(self.DEVINFO)
            while self.sa.SetupDiEnumDeviceInfo(h, i, ct.byref(info)):
                key = self.devprop(info.DevInst, CM_DRP_DRIVER)
                if key:
                    m[key.lower()] = info.DevInst
                i += 1
        finally:
            self.sa.SetupDiDestroyDeviceInfoList(h)
        return m

    def host_controllers(self):
        ct, wt = self.ct, self.wt
        DIGCF_PRESENT, DIGCF_DEVICEINTERFACE = 0x2, 0x10
        g = self.guid(GUID_DEVINTERFACE_USB_HOST_CONTROLLER)
        h = self.sa.SetupDiGetClassDevsW(ct.byref(g), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
        out = []
        if h in (None, self.INVALID):
            return out
        try:
            i = 0
            did = self.IFDATA()
            did.cbSize = ct.sizeof(self.IFDATA)
            while self.sa.SetupDiEnumDeviceInterfaces(h, None, ct.byref(g), i, ct.byref(did)):
                i += 1
                need = wt.DWORD(0)
                self.sa.SetupDiGetDeviceInterfaceDetailW(h, ct.byref(did), None, 0, ct.byref(need), None)
                buf = ct.create_string_buffer(need.value + 4)
                # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize: 8 on 64-bit, 6 on 32-bit
                struct.pack_into("<I", buf, 0, 8 if ct.sizeof(ct.c_void_p) == 8 else 6)
                info = self.DEVINFO()
                info.cbSize = ct.sizeof(self.DEVINFO)
                if self.sa.SetupDiGetDeviceInterfaceDetailW(h, ct.byref(did), buf, need.value, None,
                                                            ct.byref(info)):
                    out.append((ct.wstring_at(ct.addressof(buf) + 4), info.DevInst))
        finally:
            self.sa.SetupDiDestroyDeviceInfoList(h)
        return out

    # ---- device I/O
    def open(self, path):
        GENERIC_WRITE, FILE_SHARE_WRITE, OPEN_EXISTING = 0x40000000, 0x2, 3
        h = self.k32.CreateFileW(path, GENERIC_WRITE, FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
        return None if h in (None, self.INVALID) else h

    def close(self, h):
        self.k32.CloseHandle(h)

    def ioctl(self, h, code, inbuf, outsize):
        ct, wt = self.ct, self.wt
        buf = ct.create_string_buffer(max(outsize, len(inbuf)))
        buf.raw = inbuf + bytes(len(buf) - len(inbuf))
        ret = wt.DWORD(0)
        if not self.k32.DeviceIoControl(h, code, buf, len(inbuf), buf, len(buf), ct.byref(ret), None):
            return None
        return buf.raw[:ret.value]

    def name_ioctl(self, h, code, port=None):
        if port is None:   # USB_ROOT_HUB_NAME / USB_HCD_DRIVERKEY_NAME: ActualLength, Name[]
            raw, off = self.ioctl(h, code, bytes(4), 2048), 4
        else:              # USB_NODE_CONNECTION_(DRIVERKEY_)NAME: ConnectionIndex, ActualLength, Name[]
            raw, off = self.ioctl(h, code, struct.pack("<II", port, 0), 2048), 8
        if not raw or len(raw) <= off:
            return None
        return raw[off:].decode("utf-16-le", "replace").split("\0")[0] or None

    def get_descriptor(self, hub, port, dtype, index, windex, length):
        req = struct.pack("<IBBHHH", port, 0x80, 6, (dtype << 8) | index, windex, length)
        raw = self.ioctl(hub, IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION, req + bytes(length),
                         12 + length)
        return raw[12:] if raw and len(raw) > 12 else None

    def get_string(self, hub, port, index, lang):
        if not index:
            return None
        d = self.get_descriptor(hub, port, 3, index, lang, 255)
        if not d or len(d) < 2 or d[1] != 3:
            return None
        return d[2:d[0]].decode("utf-16-le", "replace").strip("\0 ").strip() or None

    def get_configs(self, hub, port, nconfigs):
        out = []
        for idx in range(max(nconfigs, 1)):
            head = self.get_descriptor(hub, port, 2, idx, 0, 9)
            if not head or len(head) < 4:
                continue
            total = struct.unpack_from("<H", head, 2)[0]
            full = self.get_descriptor(hub, port, 2, idx, 0, total)
            if full:
                out.append(full[:total].hex())
        return out

    # ---- topology walk
    def walk_hub(self, hub_name, location_prefix, top):
        h = self.open("\\\\.\\" + hub_name)
        if not h:
            return [], [], f"cannot open hub {hub_name}"
        try:
            info = self.ioctl(h, IOCTL_USB_GET_NODE_INFORMATION, bytes(76), 76)
            if not info or len(info) < 7:
                return [], [], "IOCTL_USB_GET_NODE_INFORMATION failed"
            nports = info[6]
            devices, ports = [], []
            for p in range(1, nports + 1):
                loc = f"{location_prefix}-{p}" if top else f"{location_prefix}.{p}"
                label = self.port_label(h, p) if top else f"port {p}"
                ports.append({"port": p, "label": label, "location": loc})
                dev = self.read_port(h, p, loc, label)
                if dev:
                    devices.append(dev)
            return devices, ports, None
        finally:
            self.close(h)

    def port_label(self, hub, p):
        bits = [f"port {p}"]
        v2 = self.ioctl(hub, IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2,
                        struct.pack("<IIII", p, 16, 0x7, 0), 16)
        if v2 and len(v2) >= 12:
            protos = struct.unpack_from("<I", v2, 8)[0]
            names = [n for bit, n in ((1, "1.1"), (2, "2.0"), (4, "3.x")) if protos & bit]
            if names:
                bits.append("USB " + "/".join(names))
        cp = self.ioctl(hub, IOCTL_USB_GET_PORT_CONNECTOR_PROPERTIES,
                        struct.pack("<IIIHH", p, 0, 0, 0, 0) + bytes(4), 512)
        if cp and len(cp) >= 16:
            _, _, props, _, companion = struct.unpack_from("<IIIHH", cp)
            if props & 0x8:
                bits.append("Type-C")
            if not props & 0x1:
                bits.append("internal")
            if companion:
                bits.append(f"companion {companion}")
        return " · ".join(bits)

    def read_port(self, h, p, loc, label):
        size = CONN_INFO_HEADER + MAX_PIPES * PIPE_INFO_SIZE
        raw = self.ioctl(h, IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX,
                         struct.pack("<I", p) + bytes(size - 4), size)
        if not raw or len(raw) < CONN_INFO_HEADER:
            return None
        status = struct.unpack_from("<I", raw, 31)[0]
        if status == 0:
            return None
        node = {"location": loc, "port": p, "port_label": label, "children": []}
        if status != 1:
            node.update(name="(device)", status=CONNECTION_STATUS.get(status, f"status {status}"))
            return node

        dd = raw[4:22]
        (_, _, bcd_usb, dcls, _, dproto, _, vid, pid, _, i_mfg, i_prod, i_ser,
         ncfg) = struct.unpack("<BBHBBBBHHHBBBB", dd)
        cur_cfg, speed, is_hub = raw[22], raw[23], bool(raw[24])
        address, npipes = struct.unpack_from("<HI", raw, 25)
        pipes = []
        for i in range(min(npipes, (len(raw) - CONN_INFO_HEADER) // PIPE_INFO_SIZE)):
            o = CONN_INFO_HEADER + i * PIPE_INFO_SIZE
            _, _, addr, attrs, wmax, interval = struct.unpack_from("<BBBBHB", raw, o)
            pipes.append({"address": addr, "attributes": attrs, "wMaxPacketSize": wmax,
                          "bInterval": interval})

        # The legacy Speed field reports SuperSpeed devices as High; the V2 flags tell the truth.
        v2 = self.ioctl(h, IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2,
                        struct.pack("<IIII", p, 16, 0x7, 0), 16)
        if v2 and len(v2) >= 16:
            flags = struct.unpack_from("<I", v2, 12)[0]
            if flags & 0x4:
                speed = SUPERPLUS
            elif flags & 0x1:
                speed = SUPER

        langs = self.get_descriptor(h, p, 3, 0, 0, 255)
        lang = struct.unpack_from("<H", langs, 2)[0] if langs and len(langs) >= 4 else 0x0409
        name = self.get_string(h, p, i_prod, lang)
        vendor = self.get_string(h, p, i_mfg, lang)
        serial = self.get_string(h, p, i_ser, lang)

        drivers, iface_drivers = [], {}
        key = self.name_ioctl(h, IOCTL_USB_GET_NODE_CONNECTION_DRIVERKEY_NAME, p)
        devinst = self.driverkey_map.get(key.lower()) if key else None
        if devinst is not None:
            desc = self.devprop(devinst, CM_DRP_FRIENDLYNAME) or self.devprop(devinst, CM_DRP_DEVICEDESC)
            svc = self.devprop(devinst, CM_DRP_SERVICE)
            name = name or desc
            if svc or desc:
                drivers.append(f"{svc or '?'} ({desc})" if desc else svc)
            for child in self.children(devinst):
                inst = self.device_id(child).upper()
                if "&MI_" not in inst:
                    continue
                try:
                    num = int(inst.split("&MI_")[1][:2], 16)
                except ValueError:
                    continue
                csvc = self.devprop(child, CM_DRP_SERVICE)
                cdesc = self.devprop(child, CM_DRP_FRIENDLYNAME) or self.devprop(child, CM_DRP_DEVICEDESC)
                iface_drivers.setdefault(num, []).append(
                    f"{csvc or '?'} ({cdesc})" if cdesc else (csvc or "?"))

        node.update({
            "name": name or "(unnamed device)", "vendor": vendor, "vid": vid, "pid": pid,
            "serial": serial, "address": address, "speed": speed, "link_bps": None,
            "dev_class": dcls, "dev_protocol": dproto, "is_hub": is_hub,
            "bcd_usb": f"{bcd_usb >> 8:x}.{(bcd_usb >> 4) & 0xF:x}{bcd_usb & 0xF:x}",
            "drivers": drivers, "iface_drivers": iface_drivers,
            "configs": self.get_configs(h, p, ncfg), "current_config": cur_cfg,
            "active_alts": None, "open_pipes": pipes,
        })
        if not node["configs"]:
            node["error"] = "configuration descriptor request failed"
        if is_hub:
            sub = self.name_ioctl(h, IOCTL_USB_GET_NODE_CONNECTION_NAME, p)
            if sub:
                node["children"], _, err = self.walk_hub(sub, loc, False)
                if err:
                    node["error"] = err
        return node

    def collect(self):
        ctrls = []
        for idx, (path, devinst) in enumerate(self.host_controllers(), 1):
            name = (self.devprop(devinst, CM_DRP_FRIENDLYNAME)
                    or self.devprop(devinst, CM_DRP_DEVICEDESC) or "USB host controller")
            ctrl = {"name": name, "bus": str(idx),
                    "location": self.devprop(devinst, CM_DRP_LOCATION_INFORMATION),
                    "detail": self.devprop(devinst, CM_DRP_SERVICE), "ports": [], "children": []}
            h = self.open(path)
            if h:
                try:
                    root = self.name_ioctl(h, IOCTL_USB_GET_ROOT_HUB_NAME)
                finally:
                    self.close(h)
                if root:
                    ctrl["children"], ctrl["ports"], err = self.walk_hub(root, str(idx), True)
                    if err:
                        ctrl["detail"] = f"{ctrl['detail']}; {err}"
            ctrls.append(ctrl)
        return {"format": "usbtree-model", "controllers": ctrls}


def enable_ansi():
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        h = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            k32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


def collect_live(args):
    if sys.platform != "win32":
        sys.exit("usbtree: this is the Windows version; use macos/usbtree on macOS")
    return WinUSB().collect()


if __name__ == "__main__":
    if sys.platform == "win32":
        enable_ansi()
    try:
        run(collect_live, lambda raw: raw)
    except BrokenPipeError:
        pass
