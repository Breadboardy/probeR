#!/usr/bin/env python3
"""probeR -- probe a board's connections & shorts over USB.

Talks to an ESP32 running the probeR firmware. The ESP32 is the "hands" on
the board; this program is the "brain" that drives the scan and reports:
  * which pins are connected to which (the connection map / netlist)
  * pins that look tied to ground
  * shorts / opens, by comparing against a saved reference

Modes:
  probeR scan                one scan, animated connection map + stats
  probeR live                keep re-scanning, live display
  probeR save  board.json    scan and save as a golden reference
  probeR compare board.json  scan and diff against the reference (shorts/opens)
  probeR stats               show all-time stats from your scan history

Every real scan is timed, identified by the connected board, and logged to
~/.probeR/history.json so 'probeR stats' can report totals over time.

Options:
  --demo                 run without hardware, using fake data (great for a look)
  --no-anim              disable animations (plain output)
  --speed 1.0            animation speed multiplier (2.0 = twice as fast)
  --port /dev/ttyUSB0    serial port (auto-detected if omitted)
  --baud 115200          baud rate (must match the firmware)
  --labels labels.json   map GPIO numbers to names, e.g. {"13":"D4"}
"""
import argparse
import json
import os
import random
import shlex
import sys
import time


class ProbeError(Exception):
    """A recoverable error -- printed nicely, and never kills the shell."""


STATE_DIR = os.path.expanduser("~/.probeR")
HISTORY = os.path.join(STATE_DIR, "history.json")

# ---------- look & feel ----------

USE_COLOR = sys.stdout.isatty()
ANIM = sys.stdout.isatty()
SPEED = 1.0

GREEN, RED, YEL, CYAN, MAG, DIM, BOLD = "32;1", "31;1", "33;1", "36;1", "35;1", "2", "1"


def c(code, s):
    return "\x1b[%sm%s\x1b[0m" % (code, s) if USE_COLOR else s


def nap(seconds):
    if ANIM:
        time.sleep(seconds / SPEED)


BANNER = r"""
                   _          ____
   _ __  _ __ ___ | |__   ___|  _ \
  | '_ \| '__/ _ \| '_ \ / _ \ |_) |
  | |_) | | | (_) | |_) |  __/  _ <
  | .__/|_|  \___/|_.__/ \___|_| \_\
  |_|   usb board connection & short prober
"""


def banner():
    for line in BANNER.splitlines():
        print(c(CYAN, line))
        nap(0.02)


def spinner_line(text, cycles=8, delay=0.06):
    frames = "|/-\\"
    if not ANIM:
        print("  " + text)
        return
    for i in range(cycles):
        sys.stdout.write("\r  %s %s " % (c(YEL, frames[i % len(frames)]), text))
        sys.stdout.flush()
        nap(delay)
    sys.stdout.write("\r  %s %s\n" % (c(GREEN, "*"), text))
    sys.stdout.flush()


def anim_scanning(pins, labels):
    """Send a 'probe' across the pins; it reports back which are connected."""
    n = len(pins)
    if not ANIM:
        print("  sending probe across %d pins..." % n)
        print("  probe reporting back...")
        return
    sys.stdout.write("  %s sending probe...\n" % c(CYAN, ">>"))
    for i, p in enumerate(pins):
        trail = c(CYAN, "=" * i) + c(GREEN, ">") + c(DIM, "-" * (n - i - 1))
        sys.stdout.write("\r  probe [%s] touching %s      " % (trail, c(YEL, lbl(p, labels))))
        sys.stdout.flush()
        nap(0.09)
    sys.stdout.write("\r  probe [%s] returned          \n" % c(GREEN, "=" * n + ">"))
    sys.stdout.write("  %s probe reporting back...\n" % c(GREEN, "*"))
    sys.stdout.flush()


def anim_wire(a, b, labels, color=GREEN, tag="", width=10):
    """Draw an animated wire growing between two pin labels."""
    dot = c(color, "o")
    left = lbl(a, labels).rjust(6)
    right = lbl(b, labels).ljust(6)
    tagtxt = ("  " + c(color, tag)) if tag else ""
    if not ANIM:
        print("  %s %s%s%s %s%s" % (left, dot, c(color, "=" * width), dot, right, tagtxt))
        return
    for k in range(width + 1):
        wire = c(color, "=" * k) + c(DIM, "." * (width - k))
        sys.stdout.write("\r  %s %s%s%s %s%s   " % (left, dot, wire, dot, right, tagtxt))
        sys.stdout.flush()
        nap(0.025)
    print()


# ---------- serial / firmware I/O ----------

def find_ports():
    from serial.tools import list_ports
    hits = []
    for p in list_ports.comports():
        blob = " ".join(filter(None, (p.description, p.manufacturer, p.device)))
        if any(k in blob for k in ("CH340", "CP210", "USB", "Serial", "UART", "ACM")):
            hits.append(p.device)
    return hits


def connect(port, baud):
    import serial
    if port is None:
        cands = find_ports()
        if not cands:
            raise ProbeError("No serial port found. Plug in the ESP32, or pass --port /dev/ttyUSB0")
        if len(cands) > 1:
            raise ProbeError("Multiple ports found: %s -- pick one with --port" % ", ".join(cands))
        port = cands[0]
    ser = serial.Serial(port, baud, timeout=2)
    time.sleep(2.0)            # ESP32 resets when the port opens; wait for boot
    ser.reset_input_buffer()
    return ser, port


def send(ser, cmd):
    ser.write((cmd + "\n").encode())
    ser.flush()


def readline(ser):
    return ser.readline().decode(errors="replace").strip()


def handshake(ser):
    """Return the firmware version line (e.g. 'probeR-fw v1'), or None."""
    send(ser, "ID")
    deadline = time.time() + 3
    while time.time() < deadline:
        line = readline(ser)
        if "probeR-fw" in line:
            return line
    return None


def query_pins(ser):
    """Ask the firmware which GPIOs it's probing. Returns a list of ints."""
    send(ser, "PINS")
    deadline = time.time() + 2
    while time.time() < deadline:
        line = readline(ser)
        if line.startswith("PINS"):
            return [int(x) for x in line.split()[1:]]
    return []


def port_info(device):
    from serial.tools import list_ports
    for p in list_ports.comports():
        if p.device == device:
            return p
    return None


def board_label(pinfo):
    if not pinfo:
        return "unknown device"
    parts = []
    if pinfo.description and pinfo.description not in ("n/a", ""):
        parts.append(pinfo.description)
    if pinfo.vid is not None:
        parts.append("%04X:%04X" % (pinfo.vid, pinfo.pid or 0))
    return " ".join(parts) or (pinfo.hwid or "serial device")


def hw_panel(port, pinfo, fw, fw_pins):
    print(c(BOLD, "  HARDWARE"))
    print("    port ......... %s" % port)
    print("    device ....... %s" % board_label(pinfo))
    if pinfo and pinfo.hwid and pinfo.hwid != "n/a":
        print("    usb id ....... %s" % pinfo.hwid)
    print("    firmware ..... %s" % (fw or "?"))
    if fw_pins:
        print("    probe pins ... %d  (%s)"
              % (len(fw_pins), " ".join(str(x) for x in fw_pins)))
    print()


def scan(ser):
    """Return {driver_pin: set(pins that sensed the drive)}."""
    send(ser, "SCAN")
    deadline = time.time() + 5
    got_begin = False
    while time.time() < deadline:
        if readline(ser) == "BEGIN":
            got_begin = True
            break
    if not got_begin:
        raise RuntimeError("scan timed out waiting for BEGIN")
    result = {}
    while True:
        line = readline(ser)
        if line == "END":
            break
        if not line:
            continue
        parts = line.split()
        result[int(parts[0])] = set(int(x) for x in parts[1:])
    return result


# ---------- demo (no hardware) ----------

def demo_scan(glitch=False):
    """Fake a scan: 13-14 tied, 26-27-32 a 3-way net, 33 grounded, 25 floating.
    If glitch, add a bogus short (14-25) and drop 26-32 to simulate a fault."""
    res = {
        13: {14, 33}, 14: {13, 33}, 25: {33},
        26: {27, 32, 33}, 27: {26, 32, 33}, 32: {26, 27, 33},
        33: {13, 14, 25, 26, 27, 32},
    }
    if glitch:
        res[14].add(25); res[25].add(14)          # phantom short
        res[26].discard(32); res[32].discard(26)  # broken trace
    return res


# ---------- analysis ----------

def lbl(pin, labels):
    return labels.get(str(pin), "GPIO%d" % pin)


def find_grounded(scanres, pins):
    """A pin sensed LOW by every other driver is almost certainly tied to GND."""
    grounded = set()
    others = len(pins) - 1
    if others <= 0:
        return grounded
    for pin in pins:
        cnt = sum(1 for d, sensed in scanres.items() if d != pin and pin in sensed)
        if cnt == others:
            grounded.add(pin)
    return grounded


def build_edges(scanres, grounded):
    edges = set()
    for driver, sensed in scanres.items():
        for s in sensed:
            if driver in grounded or s in grounded:
                continue
            edges.add(frozenset((driver, s)))
    return edges


def nets_from_edges(pins, edges):
    parent = {p: p for p in pins}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in edges:
        a, b = tuple(e)
        parent[find(a)] = find(b)
    groups = {}
    for p in pins:
        groups.setdefault(find(p), []).append(p)
    return [sorted(g) for g in groups.values() if len(g) > 1]


def analyze(scanres):
    pins = sorted(scanres.keys())
    grounded = find_grounded(scanres, pins)
    edges = build_edges(scanres, grounded)
    nets = nets_from_edges(pins, edges)
    return pins, grounded, edges, nets


# ---------- reporting ----------

def report(pins, grounded, nets, labels, animate=True):
    old = globals()["ANIM"]
    globals()["ANIM"] = old and animate
    try:
        print(c(CYAN, "  pins: ") + ", ".join(lbl(p, labels) for p in pins) + "\n")
        if nets:
            print(c(GREEN, "  CONNECTIONS"))
            for net in nets:
                for a, b in zip(net, net[1:]):
                    anim_wire(a, b, labels, GREEN)
            print()
        else:
            print(c(DIM, "  no connections found between pins\n"))
        if grounded:
            print(c(YEL, "  GROUNDED  (tied to GND)"))
            for p in sorted(grounded):
                print("    %s %s" % (lbl(p, labels).rjust(6), c(YEL, "= GND")))
            print()
    finally:
        globals()["ANIM"] = old


def save_ref(path, pins, grounded, edges):
    data = {
        "pins": pins,
        "grounded": sorted(grounded),
        "edges": sorted(sorted(tuple(e)) for e in edges),
    }
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def compare_ref(path, grounded, edges, labels):
    with open(path) as f:
        ref = json.load(f)
    ref_edges = set(frozenset(e) for e in ref["edges"])
    ref_grounded = set(ref["grounded"])

    new = edges - ref_edges          # appeared -> shorts
    missing = ref_edges - edges      # vanished -> opens
    new_gnd = grounded - ref_grounded
    lost_gnd = ref_grounded - grounded

    ok = not (new or missing or new_gnd or lost_gnd)

    if new:
        print(c(RED, "  [SHORT] new connections not in reference:"))
        for e in sorted(new, key=lambda x: sorted(x)):
            a, b = sorted(tuple(e))
            anim_wire(a, b, labels, RED, tag="SHORT!")
        print()
    if missing:
        print(c(MAG, "  [OPEN] reference connections now missing:"))
        for e in sorted(missing, key=lambda x: sorted(x)):
            a, b = sorted(tuple(e))
            anim_wire(a, b, labels, MAG, tag="broken")
        print()
    if new_gnd:
        print(c(RED, "  [SHORT] newly grounded: ")
              + ", ".join(lbl(p, labels) for p in sorted(new_gnd)))
    if lost_gnd:
        print(c(MAG, "  [OPEN] no longer grounded: ")
              + ", ".join(lbl(p, labels) for p in sorted(lost_gnd)))

    if ok:
        print(c(GREEN, "  OK -- matches reference. No shorts or opens detected."))
    else:
        print(c(YEL, "  ^ differences found vs reference."))
    return len(new) + len(new_gnd), len(missing) + len(lost_gnd)


# ---------- stats ----------

def _bar(value, maxval, width=18):
    filled = 0 if maxval <= 0 else int(round(width * value / maxval))
    filled = max(0, min(width, filled))
    return "#" * filled + "." * (width - filled)


def _sparkbars(vals):
    if not vals:
        return ""
    ramp = " .:-=+*#"
    mx = max(vals) or 1
    return "".join(ramp[min(len(ramp) - 1, int(round((len(ramp) - 1) * v / mx)))]
                   for v in vals)


def scan_stats_panel(pins, grounded, edges, nets, duration_ms, shorts, opens, labels):
    npins = len(pins)
    print(c(BOLD, "  SCAN STATS"))
    rows = [
        ("pins", npins, npins, CYAN),
        ("nets", len(nets), max(1, npins // 2), CYAN),
        ("connections", len(edges), max(1, npins), CYAN),
        ("grounded", len(grounded), max(1, npins), YEL),
    ]
    if shorts:
        rows.append(("shorts", shorts, max(1, len(edges) or 1), RED))
    if opens:
        rows.append(("opens", opens, max(1, len(edges) or 1), MAG))
    for name, val, mx, col in rows:
        print("    %-12s %3d  %s" % (name, val, c(col, _bar(val, mx))))
    print("    %-12s %s" % ("scan time", c(YEL, "%d ms" % duration_ms)))
    deg = {}
    for e in edges:
        for p in e:
            deg[p] = deg.get(p, 0) + 1
    if deg:
        busiest = max(deg, key=deg.get)
        print("    %-12s %s (%d links)"
              % ("busiest pin", lbl(busiest, labels), deg[busiest]))
    print()


def load_history():
    try:
        with open(HISTORY) as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def record_stats(entry):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        hist = load_history()
        hist.append(entry)
        with open(HISTORY, "w") as f:
            json.dump(hist, f, indent=2)
    except OSError:
        pass


def show_history():
    hist = load_history()
    if not hist:
        print(c(DIM, "  no scans recorded yet -- run 'probeR scan' first.\n"))
        return
    total = len(hist)
    hw = [h for h in hist if h.get("source") == "hardware"]
    demo = total - len(hw)
    total_shorts = sum(h.get("shorts", 0) for h in hist)
    total_opens = sum(h.get("opens", 0) for h in hist)
    boards = sorted(set(h.get("board", "") for h in hw if h.get("board")))
    avg_nets = sum(h.get("nets", 0) for h in hist) / total
    avg_ms = sum(h.get("ms", 0) for h in hist) / total
    last = hist[-1]

    print(c(BOLD, "  probeR STATS  (all time)"))
    print("    history file ... %s" % HISTORY)
    print("    total scans .... %d   (%d hardware, %d demo)" % (total, len(hw), demo))
    print("    shorts found ... %s" % c(RED if total_shorts else GREEN, str(total_shorts)))
    print("    opens found .... %s" % c(MAG if total_opens else GREEN, str(total_opens)))
    print("    avg nets/scan .. %.1f" % avg_nets)
    print("    avg scan time .. %.0f ms" % avg_ms)
    if boards:
        print("    boards seen .... %s" % ", ".join(boards))
    print("    last scan ...... %s  (%s)" % (last.get("time", "?"), last.get("mode", "?")))

    recent = hist[-30:]
    print("\n  nets per scan (last %d):" % len(recent))
    print("    " + c(CYAN, _sparkbars([h.get("nets", 0) for h in recent])))
    print("  scan time per scan (last %d):" % len(recent))
    print("    " + c(YEL, _sparkbars([h.get("ms", 0) for h in recent])))
    print()


# ---------- modes ----------

def live(get_scan, labels):
    print(c(DIM, "  live mode -- Ctrl+C to stop"))
    try:
        while True:
            pins, grounded, edges, nets = analyze(get_scan())
            sys.stdout.write("\x1b[2J\x1b[H")
            print(c(CYAN, "  probeR live") + c(DIM, "  -- Ctrl+C to stop   %s\n"
                  % time.strftime("%H:%M:%S")))
            report(pins, grounded, nets, labels, animate=False)
            sys.stdout.flush()
            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\n  stopped.")


def list_boards():
    """Return every real serial port as (device, portinfo). No made-up data."""
    from serial.tools import list_ports
    return [(p.device, p) for p in sorted(list_ports.comports(), key=lambda x: x.device)]


def pick_board(boards):
    """Print found boards and let the user choose one by number."""
    print(c(BOLD, "  BOARDS FOUND"))
    for i, (dev, pinfo) in enumerate(boards, 1):
        print("    %s %-16s %s" % (c(CYAN, "[%d]" % i), dev, c(DIM, board_label(pinfo))))
    print()
    while True:
        try:
            choice = input(c(YEL, "  probe which board? (number, r=rescan, q=quit): ")).strip()
        except EOFError:
            return None
        low = choice.lower()
        if low in ("q", "quit", ""):
            return None
        if low in ("r", "rescan"):
            return "rescan"
        if choice.isdigit() and 1 <= int(choice) <= len(boards):
            return boards[int(choice) - 1]
        print(c(RED, "  not a valid choice."))


def live_stats(ser, labels, port, board, fw):
    """Continuously scan the connected board and redraw a live stat view."""
    print(c(GREEN, "\n  live probing %s -- Ctrl+C to stop\n" % port))
    time.sleep(0.6)
    frames = 0
    ms_hist = []
    net_min = None
    net_max = 0
    try:
        while True:
            t0 = time.time()
            scanres = scan(ser)
            dms = int((time.time() - t0) * 1000)
            frames += 1
            ms_hist.append(dms)
            if len(ms_hist) > 60:
                ms_hist.pop(0)
            pins, grounded, edges, nets = analyze(scanres)
            n = len(nets)
            net_max = max(net_max, n)
            net_min = n if net_min is None else min(net_min, n)

            sys.stdout.write("\x1b[2J\x1b[H")
            print(c(CYAN, "  probeR LIVE")
                  + c(DIM, "   %s   frame %d   Ctrl+C to stop"
                      % (time.strftime("%H:%M:%S"), frames)))
            print("  %s  on %s  (%s)\n" % (c(BOLD, board), port, fw or "?"))
            report(pins, grounded, nets, labels, animate=False)
            scan_stats_panel(pins, grounded, edges, nets, dms, 0, 0, labels)
            avg = sum(ms_hist) / len(ms_hist)
            print("  " + c(DIM, "session: %d scans   nets min/max %d/%d   avg %.0f ms"
                            % (frames, net_min or 0, net_max, avg)))
            print("  " + c(DIM, "scan time ") + c(YEL, _sparkbars(ms_hist)))
            sys.stdout.flush()
            time.sleep(0.3)
    except KeyboardInterrupt:
        print("\n  stopped after %d live scans." % frames)


def run_monitor(labels, baud):
    """Search ports for real boards, let the user pick one, then live-probe it."""
    try:
        import serial  # noqa: F401
    except ImportError:
        raise ProbeError("probeR needs pyserial:  pip install pyserial   (or run ./install.sh)")

    while True:
        spinner_line("scanning USB ports for boards")
        boards = list_boards()
        if not boards:
            print(c(RED, "  no serial boards found. Plug one in, then run 'probeR monitor' again."))
            return
        picked = pick_board(boards)
        if picked is None:
            print("  cancelled.")
            return
        if picked == "rescan":
            continue
        break

    dev, pinfo = picked
    print(c(DIM, "\n  connecting to %s ..." % dev))
    ser, port, fw = open_board(dev, baud)
    board = board_label(pinfo)
    hw_panel(port, pinfo, fw, query_pins(ser))
    live_stats(ser, labels, port, board, fw)


# ---------- connect with first-run flash offer ----------

def _yes(prompt):
    try:
        return input(c(YEL, prompt + " [y/N]: ")).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def open_board(port, baud):
    """Connect + handshake. If a device is present but isn't running probeR
    firmware, offer to flash it right now. Returns (ser, port, firmware)."""
    ser, port = connect(port, baud)
    fw = handshake(ser)
    if fw:
        return ser, port, fw
    print(c(YEL, "  a device is on %s but it's not running probeR firmware." % port))
    if _yes("  flash the probeR firmware to it now?"):
        ser.close()
        run_flash(port, baud)
        print(c(DIM, "\n  reconnecting..."))
        ser, port = connect(port, baud)
        fw = handshake(ser)
        if fw:
            print(c(GREEN, "  firmware is live.\n"))
            return ser, port, fw
    raise ProbeError("no probeR firmware on %s. Flash it with:  probeR flash" % port)


# ---------- gpio reveal (live pin levels) ----------

def read_levels(ser):
    """Ask the firmware for each probe pin's live logic level -> {pin: 'H'/'L'}."""
    send(ser, "READ")
    deadline = time.time() + 2
    while time.time() < deadline:
        line = readline(ser)
        if line.startswith("READ"):
            out = {}
            for tok in line.split()[1:]:
                pin, _, lvl = tok.partition("=")
                if pin.isdigit():
                    out[int(pin)] = lvl or "?"
            return out
    return {}


def demo_levels(pins):
    return {p: random.choice("HL") for p in pins}


def reveal_pins(levels, labels):
    print(c(BOLD, "  GPIO REVEAL  (live logic level of each probe pin)\n"))
    for p in sorted(levels):
        high = levels[p] == "H"
        name = lbl(p, labels).ljust(8)
        if ANIM:
            for f in "|/-\\":
                sys.stdout.write("\r    %s reading %s " % (name, c(YEL, f)))
                sys.stdout.flush()
                nap(0.05)
        col = GREEN if high else DIM
        meter = c(col, ("#" * 10) if high else ("." * 10))
        state = c(GREEN, "HIGH") if high else c(DIM, "low")
        sys.stdout.write("\r    %s [%s] %s        \n" % (name, meter, state))
        sys.stdout.flush()
    print(c(DIM, "\n  H = idle / pulled-up (nothing driving it),  low = tied to GND or driven low\n"))


def run_reveal(args):
    labels = load_labels(args.labels)
    if args.demo:
        print(c(YEL, "  [demo mode -- fake pin levels]\n"))
        levels = demo_levels(sorted(demo_scan().keys()))
    else:
        try:
            import serial  # noqa: F401
        except ImportError:
            raise ProbeError("probeR needs pyserial:  pip install pyserial")
        ser, port, fw = open_board(args.port, args.baud)
        hw_panel(port, port_info(port), fw, query_pins(ser))
        levels = read_levels(ser)
        if not levels:
            raise ProbeError("no pin levels returned -- reflash firmware (needs the READ command).")
    reveal_pins(levels, labels)


# ---------- firmware salvage (read flash off the chip) ----------

def find_esptool():
    import shutil
    import subprocess
    try:
        subprocess.run([sys.executable, "-m", "esptool", "version"],
                       capture_output=True, check=True)
        return [sys.executable, "-m", "esptool"]
    except Exception:
        pass
    exe = shutil.which("esptool.py") or shutil.which("esptool")
    return [exe] if exe else None


def analyze_dump(path, minlen=6, limit=30):
    print(c(BOLD, "\n  PEEKING INSIDE THE DUMP"))
    print(c(DIM, "  (this is COMPILED firmware, not source -- but readable strings reveal a lot)\n"))
    with open(path, "rb") as f:
        data = f.read()
    found, cur = [], bytearray()
    for b in data:
        if 32 <= b < 127:
            cur.append(b)
        else:
            if len(cur) >= minlen:
                s = cur.decode("ascii", "ignore")
                if any(ch.isalpha() for ch in s):
                    found.append(s)
            cur = bytearray()
    seen, uniq = set(), []
    for s in found:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    print("    readable strings: %d unique (showing up to %d)" % (len(uniq), limit))
    for s in uniq[:limit]:
        print("      " + c(CYAN, s[:70]))
    if len(uniq) > limit:
        print(c(DIM, "      ... run  strings %s  to see them all" % path))
    print()


def run_dump(port, baud, outfile):
    import re
    import subprocess
    tool = find_esptool()
    if not tool:
        print(c(RED, "  esptool not found (needed to read the chip's flash). Install it:"))
        print("        sudo apt install esptool        (offline-friendly)")
        print("        pip install esptool")
        return
    if not port:
        cands = find_ports()
        if not cands:
            raise ProbeError("no serial port found. Plug in the board or pass --port")
        if len(cands) > 1:
            raise ProbeError("multiple ports: %s -- pick with --port" % ", ".join(cands))
        port = cands[0]
    outfile = outfile or "firmware_dump.bin"

    print(c(BOLD, "  SALVAGE -- reading firmware off the chip"))
    print("    port ...... %s" % port)
    print("    esptool ... %s" % " ".join(tool))
    print(c(DIM, "    note: recovers the COMPILED binary, NOT your original source code.\n"))

    spinner_line("querying flash chip")
    info = subprocess.run(tool + ["--port", port, "flash_id"],
                          capture_output=True, text=True)
    m = re.search(r"Detected flash size:\s*(\d+)\s*MB", info.stdout + info.stderr)
    size = int(m.group(1)) * 1024 * 1024 if m else 0x400000
    print(c(GREEN, "  flash size: %dMB" % (size // (1024 * 1024))) if m
          else c(YEL, "  couldn't detect flash size; assuming 4MB"))

    print(c(DIM, "\n  reading %d bytes -> %s  (this can take a minute)...\n" % (size, outfile)))
    r = subprocess.run(tool + ["--port", port, "--baud", "921600",
                               "read_flash", "0", hex(size), outfile])
    if r.returncode == 0 and os.path.exists(outfile) and os.path.getsize(outfile) > 0:
        print(c(GREEN, "\n  salvaged %d bytes to %s" % (os.path.getsize(outfile), outfile)))
        analyze_dump(outfile)
    else:
        print(c(RED, "\n  read failed. If the chip has flash encryption or read-out"))
        print(c(RED, "  protection enabled, the firmware can't be salvaged this way."))


# ---------- I2C bus scanner ----------

I2C_NAMES = {
    0x3C: "SSD1306 OLED", 0x3D: "SSD1306 OLED",
    0x27: "PCF8574 LCD backpack", 0x20: "PCF8574 / MCP23017",
    0x68: "MPU6050 / DS3231 RTC", 0x69: "MPU6050 (AD0 high)",
    0x76: "BMP/BME280", 0x77: "BMP/BME280",
    0x40: "PCA9685 / INA219 / HTU21", 0x48: "ADS1115 / PCF8591",
    0x53: "ADXL345", 0x1E: "HMC5883L mag", 0x29: "VL53L0X / TCS34725",
    0x70: "TCA9548A mux",
}


def scan_i2c(ser):
    send(ser, "I2C")
    deadline = time.time() + 3
    while time.time() < deadline:
        line = readline(ser)
        if line.startswith("I2C"):
            return [int(x) for x in line.split()[1:]]
    return []


def run_i2c(args):
    if args.demo:
        print(c(YEL, "  [demo mode -- fake I2C bus]\n"))
        found = [0x3C, 0x68]
    else:
        try:
            import serial  # noqa: F401
        except ImportError:
            raise ProbeError("probeR needs pyserial:  pip install pyserial")
        ser, port, fw = open_board(args.port, args.baud)
        hw_panel(port, port_info(port), fw, query_pins(ser))
        spinner_line("scanning I2C bus (SDA=GPIO21, SCL=GPIO22)")
        found = scan_i2c(ser)
    print(c(BOLD, "  I2C DEVICES"))
    if not found:
        print(c(DIM, "    none found. Check wiring + 4.7k pull-ups on SDA/SCL,"))
        print(c(DIM, "    and that the device is powered (3.3V)."))
    else:
        for a in found:
            print("    %s  %s" % (c(GREEN, "0x%02X" % a),
                                  c(CYAN, I2C_NAMES.get(a, "unknown device"))))
    print()


# ---------- firmware flash (upload the .ino) ----------

def sketch_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "firmware", "probeR_esp32")


def run_flash(port, baud):
    import shutil
    import subprocess
    cli = shutil.which("arduino-cli")
    sketch = sketch_dir()
    if not cli:
        print(c(RED, "  arduino-cli not found (needed to compile + upload firmware)."))
        print("    install it: https://arduino.github.io/arduino-cli/  then run once:")
        print("      arduino-cli core install esp32:esp32")
        print(c(DIM, "    or just open %s in the Arduino IDE and hit Upload." % sketch))
        return
    if not port:
        cands = find_ports()
        if not cands:
            raise ProbeError("no serial port found. Plug in the ESP32 or pass --port")
        if len(cands) > 1:
            raise ProbeError("multiple ports: %s -- pick with --port" % ", ".join(cands))
        port = cands[0]
    fqbn = "esp32:esp32:esp32"
    print(c(BOLD, "  FLASH firmware -> ESP32"))
    print("    sketch ... %s" % sketch)
    print("    port ..... %s\n" % port)
    spinner_line("compiling firmware")
    if subprocess.run([cli, "compile", "--fqbn", fqbn, sketch]).returncode != 0:
        print(c(RED, "  compile failed. Install the core:  arduino-cli core install esp32:esp32"))
        return
    print(c(DIM, "\n  uploading...\n"))
    if subprocess.run([cli, "upload", "-p", port, "--fqbn", fqbn, sketch]).returncode == 0:
        print(c(GREEN, "\n  flashed! Try:  probeR scan"))
    else:
        print(c(RED, "  upload failed (check the cable / port / that the board is in reach)."))


# ---------- wiring diagram export ----------

def write_export(path, grounded, edges, nets, labels):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        lines = ["pin_a,pin_b"]
        for e in sorted(edges, key=lambda x: sorted(x)):
            a, b = sorted(tuple(e))
            lines.append("%s,%s" % (lbl(a, labels), lbl(b, labels)))
        for g in sorted(grounded):
            lines.append("%s,GND" % lbl(g, labels))
        body = "\n".join(lines) + "\n"
    else:  # graphviz .dot
        lines = ["graph probeR {", "  node [shape=box, fontname=monospace];"]
        for net in nets:
            for a, b in zip(net, net[1:]):
                lines.append('  "%s" -- "%s";' % (lbl(a, labels), lbl(b, labels)))
        for g in sorted(grounded):
            lines.append('  "%s" -- "GND";' % lbl(g, labels))
        if grounded:
            lines.append('  "GND" [shape=oval, style=filled, fillcolor=lightgray];')
        lines.append("}")
        body = "\n".join(lines) + "\n"
    with open(path, "w") as f:
        f.write(body)
    print(c(GREEN, "  exported diagram -> %s" % path))
    if ext != ".csv":
        print(c(DIM, "  render it:  dot -Tsvg %s -o diagram.svg   (needs graphviz)" % path))


# ---------- watch / alert mode ----------

def _watch_source(args):
    """Return a get_scan() for watch mode (demo or real hardware)."""
    if args.demo:
        print(c(YEL, "  [demo watch -- random faults injected]\n"))
        return lambda: demo_scan(glitch=random.random() < 0.3)
    try:
        import serial  # noqa: F401
    except ImportError:
        raise ProbeError("probeR needs pyserial:  pip install pyserial")
    ser, port, fw = open_board(args.port, args.baud)
    hw_panel(port, port_info(port), fw, query_pins(ser))
    return lambda: scan(ser)


def run_watch(args):
    labels = load_labels(args.labels)
    get_scan = _watch_source(args)

    ref_edges = ref_grounded = None
    if args.file:
        with open(args.file) as f:
            ref = json.load(f)
        ref_edges = set(frozenset(e) for e in ref["edges"])
        ref_grounded = set(ref["grounded"])
        print(c(DIM, "  watching against reference %s" % args.file))

    print(c(GREEN, "  WATCH -- Ctrl+C to stop\n"))
    frames = 0
    try:
        while True:
            pins, grounded, edges, nets = analyze(get_scan())
            frames += 1
            if ref_edges is None:
                ref_edges, ref_grounded = set(edges), set(grounded)
                print(c(DIM, "  baseline: %d connections captured. Watching...\n" % len(edges)))
                continue
            new = edges - ref_edges
            missing = ref_edges - edges
            new_gnd = grounded - ref_grounded
            lost_gnd = ref_grounded - grounded
            if new or new_gnd:
                sys.stdout.write("\a")   # terminal bell
                print("\x1b[41;97;1m  [ALERT] SHORT @ %s  \x1b[0m" % time.strftime("%H:%M:%S"))
                for e in sorted(new, key=lambda x: sorted(x)):
                    a, b = sorted(tuple(e))
                    print(c(RED, "    %s === %s" % (lbl(a, labels), lbl(b, labels))))
                for p in sorted(new_gnd):
                    print(c(RED, "    %s === GND" % lbl(p, labels)))
                ref_edges, ref_grounded = set(edges), set(grounded)  # re-baseline, no spam
                print()
            elif missing or lost_gnd:
                sys.stdout.write("\a")
                print(c(MAG, "  [change] connection lost @ %s" % time.strftime("%H:%M:%S")))
                for e in sorted(missing, key=lambda x: sorted(x)):
                    a, b = sorted(tuple(e))
                    print(c(MAG, "    %s -/- %s" % (lbl(a, labels), lbl(b, labels))))
                ref_edges, ref_grounded = set(edges), set(grounded)
                print()
            else:
                sys.stdout.write("\r  %s  frame %d   %d connections   "
                                 % (c(GREEN, "OK"), frames, len(edges)))
                sys.stdout.flush()
            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\n  stopped after %d checks." % frames)


# ---------- interactive terminal UI ----------

def print_commands(brief=False):
    print(c(BOLD, "  COMMANDS"))
    rows = [
        ("scan", "probe once: connection map + stats"),
        ("monitor", "find boards, pick one, LIVE stat view"),
        ("live", "continuous re-scan of the connected board"),
        ("pins", "GPIO reveal -- live logic level of each pin"),
        ("i2c", "scan the I2C bus for chips (sensors/displays)"),
        ("watch [file]", "alert (beep+red) the moment a short appears"),
        ("save <file>", "save current wiring as a golden reference"),
        ("compare <file>", "diff vs reference -> flag shorts & opens"),
        ("dump [file]", "salvage firmware binary off the chip"),
        ("flash", "compile + upload the firmware to the ESP32"),
        ("stats", "all-time scan history & trends"),
        ("help", "show this commands page"),
        ("clear", "clear the screen"),
        ("quit", "exit probeR"),
    ]
    for name, desc in rows:
        print("    %s %s" % (c(CYAN, name.ljust(16)), c(DIM, desc)))
    if not brief:
        print(c(DIM, "\n  flags:  --demo  --no-anim  --speed N  --port P  --labels f.json  --export diagram.dot"))
        print(c(DIM, "  examples:   scan --demo     scan --export wiring.dot     watch board.json     i2c"))
    print()


def shell():
    banner()
    print(c(DIM, "  interactive terminal -- type a command, or 'help', or 'quit'\n"))
    print_commands(brief=True)
    parser = build_parser()
    while True:
        try:
            line = input(c(CYAN, "  probeR> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  bye.")
            return
        if not line:
            continue
        low = line.lower()
        if low in ("quit", "exit", "q"):
            print("  bye.")
            return
        if low in ("help", "commands", "?", "h", "menu"):
            print_commands()
            continue
        if low in ("clear", "cls"):
            sys.stdout.write("\x1b[2J\x1b[H")
            banner()
            continue
        try:
            argv = shlex.split(line)
        except ValueError as e:
            print(c(RED, "  parse error: %s" % e))
            continue
        try:
            a = parser.parse_args(argv)
        except SystemExit:
            continue          # bad args or -h: stay in the shell instead of quitting
        if a.mode in (None, "shell"):
            continue
        print()
        execute(a, show_banner=False)


def load_labels(path):
    if not path:
        return {}
    with open(path) as f:
        return json.load(f)


def build_parser():
    ap = argparse.ArgumentParser(prog="probeR", add_help=True,
                                 description="probeR -- USB board connection & short prober")
    ap.add_argument("mode", nargs="?", default=None,
                    choices=["scan", "live", "save", "compare", "stats", "monitor",
                             "pins", "dump", "flash", "i2c", "watch", "shell"],
                    help="what to do (omit to open the interactive terminal)")
    ap.add_argument("file", nargs="?",
                    help="reference file (save/compare/watch) or output file (dump)")
    ap.add_argument("--export", help="write connection map to a .dot or .csv file")
    ap.add_argument("--demo", action="store_true", help="run without hardware (fake data)")
    ap.add_argument("--no-anim", action="store_true", help="disable animations")
    ap.add_argument("--speed", type=float, default=1.0, help="animation speed multiplier")
    ap.add_argument("--port", help="serial port (auto-detected if omitted)")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--labels", help="JSON mapping gpio number -> friendly name")
    return ap


def execute(args, show_banner=True):
    """Run one command. Wraps ProbeError so the shell never dies on a bad command."""
    try:
        _execute(args, show_banner)
    except ProbeError as e:
        print(c(RED, "  " + str(e)))


def _execute(args, show_banner):
    globals()["SPEED"] = max(0.1, args.speed)
    globals()["ANIM"] = (not args.no_anim) and USE_COLOR

    if show_banner:
        banner()

    mode = args.mode

    if mode == "stats":
        show_history()
        return
    if mode == "pins":
        run_reveal(args)
        return
    if mode == "dump":
        run_dump(args.port, args.baud, args.file)
        return
    if mode == "flash":
        run_flash(args.port, args.baud)
        return
    if mode == "i2c":
        run_i2c(args)
        return
    if mode == "watch":
        run_watch(args)
        return

    if mode in ("save", "compare") and not args.file:
        raise ProbeError("%s needs a file, e.g.:  %s board.json" % (mode, mode))

    labels = load_labels(args.labels)

    if mode == "monitor":
        run_monitor(labels, args.baud)
        return

    source = "demo" if args.demo else "hardware"
    board = "demo board"
    fw = None

    # pick a scan source: demo (fake) or real hardware
    if args.demo:
        print(c(YEL, "  [demo mode -- no hardware, using fake data]\n"))

        def get_scan():
            return demo_scan(glitch=(mode == "compare") or
                             (mode == "live" and random.random() < 0.4))
        spinner_line("connecting to probeR firmware (simulated)")
    else:
        try:
            import serial  # noqa: F401
        except ImportError:
            raise ProbeError("probeR needs pyserial:  pip install pyserial   (or run ./install.sh)")
        ser, port, fw = open_board(args.port, args.baud)
        pinfo = port_info(port)
        board = board_label(pinfo)
        hw_panel(port, pinfo, fw, query_pins(ser))

        def get_scan():
            return scan(ser)

    if mode == "live":
        live(get_scan, labels)
        return

    t0 = time.time()
    scanres = get_scan()
    duration_ms = int((time.time() - t0) * 1000)
    anim_scanning(sorted(scanres.keys()), labels)
    print()
    pins, grounded, edges, nets = analyze(scanres)
    report(pins, grounded, nets, labels)

    shorts = opens = 0
    if mode == "save":
        save_ref(args.file, pins, grounded, edges)
        print(c(GREEN, "  saved reference to %s\n" % args.file))
    elif mode == "compare":
        print(c(BOLD, "  --- comparing against %s ---\n" % args.file))
        shorts, opens = compare_ref(args.file, grounded, edges, labels)
        print()

    scan_stats_panel(pins, grounded, edges, nets, duration_ms, shorts, opens, labels)

    if args.export:
        write_export(args.export, grounded, edges, nets, labels)
        print()

    record_stats({
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode, "source": source, "board": board, "firmware": fw,
        "pins": len(pins), "nets": len(nets), "edges": len(edges),
        "grounded": len(grounded), "shorts": shorts, "opens": opens, "ms": duration_ms,
    })


def main():
    args = build_parser().parse_args()
    if args.mode in (None, "shell"):
        shell()
    else:
        execute(args, show_banner=True)


if __name__ == "__main__":
    main()