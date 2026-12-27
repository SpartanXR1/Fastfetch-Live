#!/usr/bin/env python3
"""fflive - live fastfetch-like system monitor for terminal.

Shows live-updating CPU frequency, CPU usage, RAM/video memory, and storage.
No external dependencies (stdlib only).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# -------------------------
# Formatting / pure helpers
# -------------------------

def human_bytes(n: float) -> str:
    """Human readable binary bytes."""
    if n < 0:
        n = 0
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            if u == "B":
                return f"{int(v)} B"
            return f"{v:.1f} {u}"
        v /= 1024
    return f"{v:.1f} PiB"


def pct(used: float, total: float) -> float:
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, (used / total) * 100.0))


def bar(used: float, total: float, width: int = 20) -> str:
    """Return a text bar using block chars. No color."""
    width = max(1, width)
    p = pct(used, total) / 100.0
    filled = int(round(p * width))
    filled = max(0, min(width, filled))
    return "█" * filled + "░" * (width - filled)


def format_freq_mhz(mhz: float) -> str:
    if mhz >= 1000:
        # show as MHz but keep it readable; also show GHz in parens? keep simple
        return f"{mhz:.0f} MHz"
    return f"{mhz:.0f} MHz"


def avg_freq_mhz(freqs_khz: List[float]) -> float:
    if not freqs_khz:
        return 0.0
    return (sum(freqs_khz) / len(freqs_khz)) / 1000.0


# -------------------------
# Parsing
# -------------------------

def parse_meminfo(text: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            val = int(parts[0])
        except ValueError:
            continue
        # meminfo values are kB
        unit = parts[1].lower() if len(parts) > 1 else ""
        if unit == "kb":
            val *= 1024
        out[key.strip()] = val
    return out


def mem_used(m: Dict[str, int]) -> Tuple[int, int]:
    total = int(m.get("MemTotal", 0))
    avail = int(m.get("MemAvailable", m.get("MemFree", 0)))
    used = max(0, total - avail)
    return used, total


def swap_used(m: Dict[str, int]) -> Tuple[int, int]:
    total = int(m.get("SwapTotal", 0))
    free = int(m.get("SwapFree", 0))
    used = max(0, total - free)
    return used, total


# -------------------------
# System readers
# -------------------------

def _read_text(path: str) -> Optional[str]:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def _read_int(path: str) -> Optional[int]:
    t = _read_text(path)
    if t is None:
        return None
    t = t.strip()
    if not t:
        return None
    try:
        return int(float(t))
    except ValueError:
        return None


def read_cpu_model() -> str:
    text = _read_text("/proc/cpuinfo") or ""
    for line in text.splitlines():
        if line.lower().startswith("model name"):
            _, val = line.split(":", 1)
            return re.sub(r"\s+", " ", val.strip())
    # fallback
    return platform_uname().get("processor") or "Unknown CPU"


def platform_uname() -> Dict[str, str]:
    u = os.uname()
    return {
        "sysname": u.sysname,
        "nodename": u.nodename,
        "release": u.release,
        "version": u.version,
        "machine": u.machine,
    }


def read_cpu_freqs_khz() -> List[int]:
    freqs: List[int] = []
    # prefer per-cpu cpufreq
    cpu_dir = Path("/sys/devices/system/cpu")
    for p in sorted(cpu_dir.glob("cpu[0-9]*/cpufreq/scaling_cur_freq")):
        v = _read_int(str(p))
        if v is not None and v > 0:
            freqs.append(v)
    if freqs:
        return freqs
    # fallback: /proc/cpuinfo
    text = _read_text("/proc/cpuinfo") or ""
    for line in text.splitlines():
        if line.lower().startswith("cpu mhz"):
            try:
                mhz = float(line.split(":", 1)[1].strip())
                freqs.append(int(mhz * 1000))
            except ValueError:
                pass
    return freqs


def read_cpu_freq_limits_mhz() -> Tuple[Optional[float], Optional[float]]:
    # min/max from cpu0
    base = "/sys/devices/system/cpu/cpu0/cpufreq"
    mn = _read_int(f"{base}/scaling_min_freq")
    mx = _read_int(f"{base}/scaling_max_freq")
    return (mn / 1000.0 if mn else None, mx / 1000.0 if mx else None)


def read_loadavg() -> Tuple[float, float, float]:
    text = _read_text("/proc/loadavg") or "0 0 0"
    parts = text.split()
    try:
        return float(parts[0]), float(parts[1]), float(parts[2])
    except Exception:
        return 0.0, 0.0, 0.0


def read_uptime_seconds() -> float:
    text = _read_text("/proc/uptime") or "0"
    try:
        return float(text.split()[0])
    except Exception:
        return 0.0


def format_uptime(seconds: float) -> str:
    s = int(max(0, seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h or d:
        parts.append(f"{h}h")
    parts.append(f"{m}m")
    return " ".join(parts)


def read_meminfo() -> Dict[str, int]:
    text = _read_text("/proc/meminfo") or ""
    return parse_meminfo(text)


# CPU usage from /proc/stat deltas

def read_cpu_stat() -> List[Tuple[str, List[int]]]:
    """Return list of (name, values) for cpu and cpuN lines."""
    text = _read_text("/proc/stat") or ""
    rows: List[Tuple[str, List[int]]] = []
    for line in text.splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        name = parts[0]
        try:
            vals = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        rows.append((name, vals))
    return rows


def cpu_usage_percents(prev: List[Tuple[str, List[int]]], cur: List[Tuple[str, List[int]]]) -> Dict[str, float]:
    """Compute usage % per cpu line between two samples."""
    prev_map = {name: vals for name, vals in prev}
    out: Dict[str, float] = {}
    for name, vals in cur:
        p = prev_map.get(name)
        if not p or len(p) < 4 or len(vals) < 4:
            continue
        # user,nice,system,idle,iowait,irq,softirq,steal,...
        def total(v: List[int]) -> int:
            return sum(v)
        def idle(v: List[int]) -> int:
            # idle + iowait
            i = v[3] if len(v) > 3 else 0
            iw = v[4] if len(v) > 4 else 0
            return i + iw
        dt = total(vals) - total(p)
        di = idle(vals) - idle(p)
        if dt <= 0:
            out[name] = 0.0
        else:
            out[name] = max(0.0, min(100.0, (1.0 - (di / dt)) * 100.0))
    return out


def count_cpu_cores() -> Tuple[int, int]:
    # physical cores and logical threads
    logical = os.cpu_count() or 1
    # try to get physical cores
    physical_ids = set()
    core_ids = set()
    cpu_dir = Path("/sys/devices/system/cpu")
    found = False
    for p in cpu_dir.glob("cpu[0-9]*/topology"):
        found = True
        try:
            pkg = (p / "physical_package_id").read_text().strip()
            core = (p / "core_id").read_text().strip()
            core_ids.add((pkg, core))
        except Exception:
            pass
    physical = len(core_ids) if core_ids else logical
    return physical, logical

# -------------------------
# GPU
# -------------------------

@dataclass
class GpuInfo:
    name: str = "Unknown GPU"
    driver: str = ""
    freq_mhz: Optional[int] = None
    freq_max_mhz: Optional[int] = None
    freq_min_mhz: Optional[int] = None
    mem_bytes: Optional[int] = None  # preallocated/aperture if known
    mem_label: str = ""


def read_gpu_info() -> GpuInfo:
    info = GpuInfo()
    # Name from lspci
    name = _read_lspci_gpu_name()
    if name:
        info.name = name

    # Find drm card
    card = _find_drm_card()
    if not card:
        return info

    # driver
    drv = Path(card) / "device" / "driver"
    if drv.exists():
        try:
            info.driver = drv.resolve().name
        except Exception:
            pass

    # Intel i915 freq
    for fname, attr in [("gt_act_freq_mhz", "freq_mhz"), ("gt_cur_freq_mhz", "freq_mhz")]:
        v = _read_int(os.path.join(card, fname))
        if v is not None:
            setattr(info, attr, v)
            break
    for fname, attr in [("gt_max_freq_mhz", "freq_max_mhz"), ("gt_RP0_freq_mhz", "freq_max_mhz")]:
        v = _read_int(os.path.join(card, fname))
        if v is not None and getattr(info, attr) is None:
            setattr(info, attr, v)
    for fname, attr in [("gt_min_freq_mhz", "freq_min_mhz"), ("gt_RPn_freq_mhz", "freq_min_mhz")]:
        v = _read_int(os.path.join(card, fname))
        if v is not None and getattr(info, attr) is None:
            setattr(info, attr, v)

    # AMD gpu_busy_percent / vram info
    busy = _read_int(os.path.join(card, "device", "gpu_busy_percent"))
    # (not used now, but could be)

    # Memory: discrete VRAM (amdgpu/nouveau) or intel aperture
    mem_total = _read_int(os.path.join(card, "device", "mem_info_vram_total"))
    if mem_total:
        info.mem_bytes = mem_total
        info.mem_label = "VRAM"
    else:
        # Intel integrated: try to read prefetchable BAR size from lspci
        mem = _read_lspci_vram_aperture()
        if mem:
            info.mem_bytes = mem
            info.mem_label = "Apertura GPU (compartida)"
        else:
            info.mem_label = "Compartida con RAM"
    return info


def _find_drm_card() -> Optional[str]:
    # prefer card with gt_act_freq_mhz or device/driver
    drm = Path("/sys/class/drm")
    candidates = sorted(drm.glob("card[0-9]*"))
    # prefer one that has intel freq files
    for c in candidates:
        if (c / "gt_act_freq_mhz").exists() or (c / "gt_cur_freq_mhz").exists():
            return str(c)
    # prefer one with device/driver
    for c in candidates:
        if (c / "device" / "driver").exists():
            return str(c)
    return str(candidates[0]) if candidates else None


def _read_lspci_gpu_name() -> Optional[str]:
    # Avoid subprocess if possible? but lspci is standard. Use /sys class info fallback.
    # Try reading from /sys/class/drm/*/device/label or vendor/device
    # Fallback to lspci
    try:
        import subprocess
        r = subprocess.run(["lspci", "-mm", "-nn"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                # look for VGA/3D/Display (class field may include PCI id like [0300])
                if ("VGA compatible controller" in line or "3D controller" in line or "Display controller" in line):
                    # lspci -mm -nn: slot "class" "vendor" "device" "subsys vendor" "subsys device"
                    m = re.findall(r'"([^"]*)"', line)
                    if len(m) >= 3:
                        vendor = m[1]
                        device = m[2]
                        # clean up vendor name a bit
                        vendor = vendor.replace(" Corporation", "").replace(" Technologies Inc.", "").replace(" [AMD/ATI]", "").replace(" Limited", "")
                        # strip PCI ids like [8086] or [8086:1616]
                        vendor = re.sub(r"\s*\[[0-9a-fA-F]{4}(?::[0-9a-fA-F]{4})?\]", "", vendor).strip()
                        device = re.sub(r"\s*\[[0-9a-fA-F]{4}(?::[0-9a-fA-F]{4})?\]", "", device).strip()
                        name = f"{vendor} {device}".strip()
                        return name
    except Exception:
        pass
    # fallback: sysfs modalias/label
    card = _find_drm_card()
    if card:
        label = _read_text(os.path.join(card, "device", "label"))
        if label:
            return label.strip()
    return None


def _read_lspci_vram_aperture() -> Optional[int]:
    try:
        import subprocess
        # find VGA/Display controller slot
        slot = None
        r = subprocess.run(["lspci", "-mm"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if "VGA compatible controller" in line or "3D controller" in line or "Display controller" in line:
                    slot = line.split()[0].strip()
                    break
        if not slot:
            slot = "00:02.0"
        r = subprocess.run(["lspci", "-v", "-s", slot], capture_output=True, text=True, timeout=2)
        if r.returncode != 0:
            return None
        # look for prefetchable memory size (avoid matching 'non-prefetchable')
        for line in r.stdout.splitlines():
            if "non-prefetchable" in line:
                continue
            m = re.search(r"Memory.*prefetchable.*\[size=(\d+)([KMG])\]", line)
            if m:
                n = int(m.group(1))
                unit = m.group(2)
                mult = {"K": 1024, "M": 1024**2, "G": 1024**3}[unit]
                return n * mult
    except Exception:
        pass
    return None

# -------------------------
# Storage
# -------------------------

@dataclass
class DiskUsage:
    mount: str
    fstype: str
    total: int
    used: int
    free: int
    source: str = ""


def read_disks() -> List[DiskUsage]:
    mounts = _read_text("/proc/mounts") or ""
    seen_sources = set()
    out: List[DiskUsage] = []
    skip_fs = {"tmpfs", "devtmpfs", "proc", "sysfs", "cgroup", "cgroup2", "pstore",
               "bpf", "tracefs", "debugfs", "hugetlbfs", "mqueue", "configfs",
               "securityfs", "fusectl", "autofs", "efivarfs", "binfmt_misc",
               "ramfs", "nsfs", "overlay"}
    # prefer showing /, /home, /boot and other real mountpoints
    priority = {"/": 0, "/home": 1, "/boot": 2}
    rows = []
    for line in mounts.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        source, mount, fstype = parts[0], parts[1], parts[2]
        if fstype in skip_fs:
            continue
        if not source.startswith("/dev/"):
            # allow some network? skip for now
            continue
        # dedupe by source+mount to avoid showing same btrfs subvol twice? 
        # but btrfs subvolumes share space - better show unique by (source, total)
        key = (source, mount)
        rows.append((source, mount, fstype))

    # compute usages; for btrfs same source means same filesystem - dedupe by source
    seen = set()
    for source, mount, fstype in rows:
        if source in seen:
            continue
        try:
            st = os.statvfs(mount)
        except Exception:
            continue
        total = st.f_frsize * st.f_blocks
        free = st.f_frsize * st.f_bavail
        used = max(0, total - free)
        if total <= 0:
            continue
        seen.add(source)
        out.append(DiskUsage(mount=mount, fstype=fstype, total=total, used=used, free=free, source=source))
    # sort by priority then mount
    out.sort(key=lambda d: (priority.get(d.mount, 99), d.mount))
    return out


# -------------------------
# Snapshot
# -------------------------

@dataclass
class Snapshot:
    hostname: str = ""
    username: str = ""
    os_name: str = ""
    kernel: str = ""
    uptime_s: float = 0.0
    cpu_model: str = ""
    cpu_cores: int = 0
    cpu_threads: int = 0
    cpu_freqs_khz: List[int] = field(default_factory=list)
    cpu_freq_min_mhz: Optional[float] = None
    cpu_freq_max_mhz: Optional[float] = None
    cpu_usage_total: float = 0.0
    cpu_usage_per_core: List[float] = field(default_factory=list)
    loadavg: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    mem: Dict[str, int] = field(default_factory=dict)
    gpu: GpuInfo = field(default_factory=GpuInfo)
    disks: List[DiskUsage] = field(default_factory=list)


def read_os_name() -> str:
    text = _read_text("/etc/os-release") or ""
    info = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip().strip('"')
    return info.get("PRETTY_NAME") or info.get("NAME") or platform_uname().get("sysname", "Linux")


def collect_snapshot(prev_cpu_stat: Optional[List[Tuple[str, List[int]]]] = None) -> Tuple[Snapshot, List[Tuple[str, List[int]]]]:
    u = platform_uname()
    cpu_stat = read_cpu_stat()
    cpu_usage = cpu_usage_percents(prev_cpu_stat, cpu_stat) if prev_cpu_stat else {}

    snap = Snapshot()
    snap.hostname = u.get("nodename", "")
    snap.username = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    snap.os_name = read_os_name()
    snap.kernel = u.get("release", "")
    snap.uptime_s = read_uptime_seconds()
    snap.cpu_model = read_cpu_model()
    snap.cpu_cores, snap.cpu_threads = count_cpu_cores()
    snap.cpu_freqs_khz = read_cpu_freqs_khz()
    snap.cpu_freq_min_mhz, snap.cpu_freq_max_mhz = read_cpu_freq_limits_mhz()
    snap.loadavg = read_loadavg()
    snap.mem = read_meminfo()
    snap.gpu = read_gpu_info()
    snap.disks = read_disks()

    snap.cpu_usage_total = cpu_usage.get("cpu", 0.0)
    # per-core in order cpu0..cpuN
    per_core = []
    i = 0
    while True:
        name = f"cpu{i}"
        if name in cpu_usage:
            per_core.append(cpu_usage[name])
            i += 1
            continue
        # maybe missing
        if any(n == f"cpu{i+1}" for n, _ in cpu_stat):
            per_core.append(0.0)
            i += 1
            continue
        break
    # if we couldn't detect, fall back to all cpuN entries present
    if not per_core:
        per_core = [v for k, v in sorted(((k, v) for k, v in cpu_usage.items() if k != "cpu"), key=lambda x: int(x[0][3:]) if x[0][3:].isdigit() else 999)]
    snap.cpu_usage_per_core = per_core
    return snap, cpu_stat

# -------------------------
# Rendering
# -------------------------

ARCH_LOGO = [
    "                  -`                    ",
    "                 .o+`                   ",
    "                `ooo/                   ",
    "               `+oooo:                  ",
    "              `+oooooo:                 ",
    "              -+oooooo+:                ",
    "            `/:-:++oooo+:               ",
    "           `/++++/+++++++:              ",
    "          `/++++++++++++++:             ",
    "         `/+++ooooooooooooo/`           ",
    "        ./ooosssso++osssssso+`          ",
    "       .oossssso-````/ossssss+`         ",
    "      -osssssso.      :ssssssso.        ",
    "     :osssssss/        osssso+++.       ",
    "    /ossssssss/        +ssssooo/-       ",
    "  `/ossssso+/:-        -:/+osssso+-     ",
    " `+sso+:-`                 `.-/+oso:    ",
    "`++:.                           `-/+/   ",
    ".`                                 `/   ",
]


class Style:
    def __init__(self, enabled: bool):
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, t: str) -> str: return self._wrap("1", t)
    def dim(self, t: str) -> str: return self._wrap("2", t)
    def cyan(self, t: str) -> str: return self._wrap("36", t)
    def green(self, t: str) -> str: return self._wrap("32", t)
    def yellow(self, t: str) -> str: return self._wrap("33", t)
    def red(self, t: str) -> str: return self._wrap("31", t)
    def blue(self, t: str) -> str: return self._wrap("34", t)
    def magenta(self, t: str) -> str: return self._wrap("35", t)
    def bold_cyan(self, t: str) -> str: return self._wrap("1;36", t)
    def bold_white(self, t: str) -> str: return self._wrap("1;37", t)


def color_for_pct(st: Style, p: float, text: str) -> str:
    if p < 60:
        return st.green(text)
    if p < 85:
        return st.yellow(text)
    return st.red(text)


def color_bar(st: Style, used: float, total: float, width: int = 20) -> str:
    b = bar(used, total, width=width)
    p = pct(used, total)
    return color_for_pct(st, p, b)


def fmt_pct(st: Style, used: float, total: float) -> str:
    p = pct(used, total)
    return color_for_pct(st, p, f"{p:5.1f}%")


def build_info_lines(snap: Snapshot, st: Style) -> List[str]:
    # Build info lines (label, value) pairs
    lines: List[str] = []
    title = f"{st.bold_cyan(snap.username + '@' + snap.hostname) if snap.username else st.bold_cyan(snap.hostname)}"
    lines.append(title)
    lines.append(st.dim("-" * max(20, len(snap.username) + 1 + len(snap.hostname))))

    def kv(label: str, value: str) -> str:
        return f"{st.bold_cyan(label + ':')} {value}"

    lines.append(kv("OS", snap.os_name))
    lines.append(kv("Kernel", snap.kernel))
    lines.append(kv("Uptime", format_uptime(snap.uptime_s)))
    cores = f"{snap.cpu_cores} cores / {snap.cpu_threads} threads" if snap.cpu_cores != snap.cpu_threads else f"{snap.cpu_cores} cores"
    lines.append(kv("CPU", f"{snap.cpu_model} ({cores})"))

    # CPU frequency
    avg_mhz = avg_freq_mhz(snap.cpu_freqs_khz)
    freq_str = format_freq_mhz(avg_mhz)
    if snap.cpu_freq_min_mhz and snap.cpu_freq_max_mhz:
        freq_str += st.dim(f"  [{snap.cpu_freq_min_mhz:.0f}-{snap.cpu_freq_max_mhz:.0f} MHz]")
    # per-core freqs compact
    if snap.cpu_freqs_khz:
        per = " ".join(str(int(k/1000)) for k in snap.cpu_freqs_khz)
        freq_str += st.dim(f"  ({per} MHz)")
    lines.append(kv("Freq", freq_str))

    # CPU usage
    cpu_p = snap.cpu_usage_total
    cpu_bar = color_bar(st, cpu_p, 100.0, width=22)
    lines.append(kv("CPU Uso", f"{cpu_bar} {fmt_pct(st, cpu_p, 100.0)}"))
    if snap.cpu_usage_per_core:
        # compact per-core bars
        core_parts = []
        for i, c in enumerate(snap.cpu_usage_per_core):
            core_parts.append(f"{st.dim(str(i))}:{color_for_pct(st, c, f'{c:4.0f}%')}")
        # wrap cores in chunks of 4
        chunk = 4
        for j in range(0, len(core_parts), chunk):
            prefix = "        " if j > 0 else ""
            lines.append(f"{prefix}{'  '.join(core_parts[j:j+chunk])}")

    la1, la5, la15 = snap.loadavg
    lines.append(kv("Load", f"{la1:.2f}  {la5:.2f}  {la15:.2f}"))

    # RAM
    mu, mt = mem_used(snap.mem)
    ram_bar = color_bar(st, mu, mt, width=22)
    lines.append(kv("RAM", f"{ram_bar} {fmt_pct(st, mu, mt)}  {st.dim(human_bytes(mu) + ' / ' + human_bytes(mt))}"))

    # Swap
    su, stt = swap_used(snap.mem)
    if stt > 0:
        swap_bar = color_bar(st, su, stt, width=22)
        lines.append(kv("Swap", f"{swap_bar} {fmt_pct(st, su, stt)}  {st.dim(human_bytes(su) + ' / ' + human_bytes(stt))}"))
    else:
        lines.append(kv("Swap", st.dim("no disponible")))

    # GPU
    g = snap.gpu
    lines.append(kv("GPU", g.name))
    if g.freq_mhz is not None:
        # bar relative to max
        if g.freq_max_mhz and g.freq_max_mhz > 0:
            gbar = color_bar(st, g.freq_mhz, g.freq_max_mhz, width=22)
            gf = f"{gbar} {st.bold(str(g.freq_mhz))} MHz" + st.dim(f" / {g.freq_max_mhz} MHz")
        else:
            gf = f"{g.freq_mhz} MHz"
        if g.freq_min_mhz and g.freq_max_mhz:
            gf += st.dim(f"  (min {g.freq_min_mhz})")
        lines.append(kv("GPU Freq", gf))
    else:
        lines.append(kv("GPU Freq", st.dim("no disponible")))

    # Video memory
    if g.mem_bytes:
        label = g.mem_label or "VRAM"
        lines.append(kv("VRAM", f"{human_bytes(g.mem_bytes)}  {st.dim('(' + label + ')')}"))
    else:
        label = g.mem_label or "Compartida con RAM"
        lines.append(kv("VRAM", st.dim(label)))

    # Disks
    for i, d in enumerate(snap.disks):
        dbar = color_bar(st, d.used, d.total, width=22)
        mount = d.mount
        src = f" {st.dim('(' + d.source + ')')}" if d.source else ""
        lines.append(kv("Disco", f"{dbar} {fmt_pct(st, d.used, d.total)}  {st.dim(human_bytes(d.used) + ' / ' + human_bytes(d.total))}  {st.bold_white(mount)}{src}"))

    # Footer
    lines.append("")
    lines.append(st.dim("fflive  •  Ctrl+C para salir  •  refresco en vivo"))
    return lines


def logo_width() -> int:
    return max((len(l) for l in ARCH_LOGO), default=0)


def compose_frame(info_lines: List[str], st: Style) -> List[str]:
    """Compose full frame (logo + info). Used for first draw / --once."""
    logo = list(ARCH_LOGO)
    lw = logo_width()
    logo_colored = [st.cyan(l) for l in logo]
    out: List[str] = []
    total_lines = max(len(logo_colored), len(info_lines))
    for i in range(total_lines):
        left = logo_colored[i] if i < len(logo_colored) else " " * lw
        right = info_lines[i] if i < len(info_lines) else ""
        if right:
            out.append(f"{left}  {right}")
        else:
            out.append(left.rstrip())
    return out


def render_snapshot_lines(snap: Snapshot, st: Style, width: int = 0) -> List[str]:
    return compose_frame(build_info_lines(snap, st), st)


def render_snapshot(snap: Snapshot, st: Style, width: int = 0) -> str:
    return "\n".join(render_snapshot_lines(snap, st, width=width))

# -------------------------
# Main
# -------------------------

def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return sys.stdout.isatty()


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s)


def run_live_curses(interval: float, no_color: bool) -> int:
    # Live mode using curses for flicker-free differential updates.
    import curses

    def _main(stdscr):
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(100)  # ms, for responsive quit
        has_colors = curses.has_colors() and not no_color
        if has_colors:
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except Exception:
                bg = curses.COLOR_BLACK
            # pair ids
            curses.init_pair(1, curses.COLOR_CYAN, bg)    # logo / labels
            curses.init_pair(2, curses.COLOR_GREEN, bg)   # ok
            curses.init_pair(3, curses.COLOR_YELLOW, bg)  # warn
            curses.init_pair(4, curses.COLOR_RED, bg)     # bad
            curses.init_pair(5, curses.COLOR_WHITE, bg)   # text


        def cpair(pct_val: Optional[float]) -> int:
            if not has_colors or pct_val is None:
                return 0
            if pct_val < 60:
                return curses.color_pair(2)
            if pct_val < 85:
                return curses.color_pair(3)
            return curses.color_pair(4)

        def safe_add(y: int, x: int, text: str, attr: int = 0):
            h, w = stdscr.getmaxyx()
            if y < 0 or y >= h or x < 0 or x >= w:
                return
            # clip
            avail = w - x - 1
            if avail <= 0:
                return
            t = text[:avail]
            try:
                stdscr.addnstr(y, x, t, avail, attr)
            except curses.error:
                pass

        prev_stat = read_cpu_stat()
        # initial sample
        time.sleep(0.2)
        logo = list(ARCH_LOGO)
        lw = logo_width()
        info_col = lw + 2

        # draw logo once
        stdscr.erase()
        for i, line in enumerate(logo):
            safe_add(i, 0, line, curses.color_pair(1) | curses.A_BOLD if has_colors else 0)
        stdscr.noutrefresh()
        curses.doupdate()

        last_info_plain: List[str] = []
        while True:
            snap, cur_stat = collect_snapshot(prev_stat)
            prev_stat = cur_stat
            # build plain info lines (no ANSI) for curses
            st_plain = Style(enabled=False)
            info = build_info_lines(snap, st_plain)

            # draw/update only info column
            max_rows = max(len(logo), len(info))
            for i in range(max_rows):
                text = info[i] if i < len(info) else ""
                old = last_info_plain[i] if i < len(last_info_plain) else None
                if text == old:
                    continue
                # clear info area on this row then draw
                h, w = stdscr.getmaxyx()
                avail = max(0, w - info_col - 1)
                if avail <= 0:
                    continue
                safe_add(i, info_col, " " * avail, 0)

                # draw with basic coloring: label in cyan, rest default; bars colored by pct
                if i < len(info):
                    # render with simple coloring rules
                    raw = info[i]
                    # split "Label: value" on first ': '
                    known_labels = {"OS","Kernel","Uptime","CPU","Freq","CPU Uso","Load","RAM","Swap","GPU","GPU Freq","VRAM","Disco"}
                    if ": " in raw:
                        label, value = raw.split(": ", 1)
                    else:
                        label, value = "", raw
                    if label.strip() in known_labels:
                        safe_add(i, info_col, label + ":", curses.color_pair(1) | curses.A_BOLD if has_colors else 0)
                        val_x = info_col + len(label) + 2
                        # colorize bars/percents heuristically
                        attr = 0
                        if label.strip() in ("CPU Uso", "RAM", "Swap", "Disco"):
                            m = re.search(r"(\d+\.?\d*)%", value)
                            if m:
                                attr = cpair(float(m.group(1)))
                        elif label.strip() == "GPU Freq" and snap.gpu.freq_mhz is not None and snap.gpu.freq_max_mhz:
                            attr = cpair(pct(snap.gpu.freq_mhz, snap.gpu.freq_max_mhz))
                        safe_add(i, val_x, value, attr)
                    else:
                        # title, separator, footer, per-core detail lines
                        attr = 0
                        if i == 0:
                            attr = curses.color_pair(1) | curses.A_BOLD if has_colors else curses.A_BOLD
                        elif raw.startswith("-"):
                            attr = curses.color_pair(1) if has_colors else 0
                        elif "fflive" in raw:
                            attr = curses.A_DIM if has_colors else 0
                        elif re.search(r"\d+:\s*\d+%", raw):
                            # per-core usage line: color each percentage
                            # simple: print as-is (plain) to avoid complex parsing
                            attr = 0
                        safe_add(i, info_col, raw, attr)

            # clear any leftover rows from previous longer frame
            for i in range(len(info), len(last_info_plain)):
                h, w = stdscr.getmaxyx()
                avail = max(0, w - info_col - 1)
                if avail > 0:
                    safe_add(i, info_col, " " * avail, 0)

            stdscr.noutrefresh()
            curses.doupdate()
            last_info_plain = info

            # wait for interval, but allow quit with q / Ctrl+C
            end = time.time() + interval
            while time.time() < end:
                try:
                    ch = stdscr.getch()
                except KeyboardInterrupt:
                    return 0
                if ch in (ord('q'), ord('Q')):
                    return 0
                if ch == curses.KEY_RESIZE:
                    stdscr.erase()
                    for i, line in enumerate(logo):
                        safe_add(i, 0, line, curses.color_pair(1) | curses.A_BOLD if has_colors else 0)
                    last_info_plain = []  # force redraw
                    break
                time.sleep(0.05)

    try:
        curses.wrapper(_main)
    except KeyboardInterrupt:
        pass
    return 0


def run_live(interval: float, once: bool, no_color: bool) -> int:
    color = _supports_color() and not no_color
    st = Style(enabled=color)

    # initial CPU stat sample
    prev_stat = read_cpu_stat()
    # small initial delay to get a meaningful CPU usage delta
    time.sleep(min(0.3, interval) if not once else 0.2)

    # --once: plain output (no curses)
    if once:
        snap, _cur = collect_snapshot(prev_stat)
        print("\n".join(compose_frame(build_info_lines(snap, st), st)))
        return 0

    # Live TTY: use curses for flicker-free differential updates
    if sys.stdout.isatty():
        return run_live_curses(interval=interval, no_color=no_color)

    # Non-TTY live fallback: simple redraw
    stop = {"flag": False}

    def _handle(_sig, _frame):
        stop["flag"] = True

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)
    try:
        prev_info: List[str] = []
        while not stop["flag"]:
            snap, cur_stat = collect_snapshot(prev_stat)
            prev_stat = cur_stat
            info = build_info_lines(snap, st)
            for line in compose_frame(info, st):
                print(line)
            print("---")
            prev_info = info
            end = time.time() + interval
            while time.time() < end:
                if stop["flag"]:
                    break
                time.sleep(min(0.1, end - time.time()))
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fflive",
        description="Fastfetch-like live system monitor (CPU freq, RAM, VRAM, disk).",
    )
    p.add_argument("-i", "--interval", type=float, default=1.0,
                   help="Refresh interval in seconds (default: 1.0)")
    p.add_argument("--once", action="store_true",
                   help="Print one snapshot and exit (no live refresh)")
    p.add_argument("--no-color", action="store_true",
                   help="Disable ANSI colors")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    interval = args.interval
    if interval < 0.2:
        interval = 0.2
    return run_live(interval=interval, once=args.once, no_color=args.no_color)


if __name__ == "__main__":
    raise SystemExit(main())
