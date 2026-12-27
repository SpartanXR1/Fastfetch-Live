#!/usr/bin/env python3
"""fflive - live fastfetch-like system monitor for terminal.

Shows live-updating CPU frequency, CPU usage, RAM/video memory, and storage.
No external dependencies (stdlib only).
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import shutil
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import tty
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
    shell: str = ""
    de: str = ""
    wm: str = ""
    term: str = ""
    packages: str = ""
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
    # Prefer host os-release when running inside flatpak
    for path in ("/run/host/etc/os-release", "/etc/os-release"):
        text = _read_text(path)
        if not text:
            continue
        info = {}
        for line in text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip()] = v.strip().strip('"')
        name = info.get("PRETTY_NAME") or info.get("NAME")
        if name:
            return name
    return platform_uname().get("sysname", "Linux")


def _run_cmd(cmd: List[str], timeout: float = 1.5) -> Optional[str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return None


def _run_cmd_host(cmd: List[str], timeout: float = 1.5) -> Optional[str]:
    # In flatpak, try host command via flatpak-spawn
    out = _run_cmd(cmd, timeout=timeout)
    if out is not None:
        return out
    if shutil.which("flatpak-spawn"):
        return _run_cmd(["flatpak-spawn", "--host"] + cmd, timeout=timeout)
    return None


def read_shell() -> str:
    sh = os.environ.get("SHELL", "")
    if sh:
        sh = os.path.basename(sh)
    return sh


def read_de_wm() -> Tuple[str, str]:
    de = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("DESKTOP_SESSION") or ""
    wm = os.environ.get("XDG_SESSION_TYPE") or ""
    # Try to get WM name more specifically
    wm_name = os.environ.get("XDG_SESSION_DESKTOP") or ""
    if de and wm_name and wm_name.lower() not in de.lower():
        wm = wm_name
    elif wm_name:
        wm = wm_name
    return de, wm


def read_terminal() -> str:
    t = os.environ.get("TERM_PROGRAM") or os.environ.get("TERMINAL") or os.environ.get("TERM") or ""
    return t


_packages_cache: Dict[str, object] = {"value": "", "ts": 0.0}


def read_packages() -> str:
    parts: List[str] = []

    # pacman (native)
    out = _run_cmd_host(["pacman", "-Qq"], timeout=2)
    if out is not None:
        n = len([l for l in out.splitlines() if l.strip()])
        if n > 0:
            parts.append(f"{n} (pacman)")

    # AUR/foreign (pacman -Qm)
    out = _run_cmd_host(["pacman", "-Qm"], timeout=2)
    if out is not None:
        n = len([l for l in out.splitlines() if l.strip()])
        if n > 0:
            parts.append(f"{n} (aur)")

    # flatpak
    out = _run_cmd_host(["flatpak", "list", "--app", "--columns=application"], timeout=2)
    if out is not None:
        n = len([l for l in out.splitlines() if l.strip()])
        if n > 0:
            parts.append(f"{n} (flatpak)")

    # snap
    out = _run_cmd_host(["snap", "list"], timeout=2)
    if out is not None:
        lines = [l for l in out.splitlines() if l.strip()]
        # snap list has header
        n = max(0, len(lines) - 1)
        if n > 0:
            parts.append(f"{n} (snap)")

    return ", ".join(parts)


def read_packages_cached(ttl: float = 60.0) -> str:
    now = time.time()
    ts = float(_packages_cache.get("ts", 0.0) or 0.0)
    if now - ts < ttl and _packages_cache.get("value"):
        return str(_packages_cache["value"])
    val = read_packages()
    _packages_cache["value"] = val
    _packages_cache["ts"] = now
    return val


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
    snap.shell = read_shell()
    snap.de, snap.wm = read_de_wm()
    snap.term = read_terminal()
    snap.packages = read_packages_cached()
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
# -------------------------
# Rendering
# -------------------------

ARCH_LOGO = []  # kept for compatibility (no longer used)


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
    def bold_green(self, t: str) -> str: return self._wrap("1;32", t)


def color_for_pct(st: Style, p: float, text: str) -> str:
    if p < 60:
        return st.green(text)
    if p < 85:
        return st.yellow(text)
    return st.red(text)


def color_bar(st: Style, used: float, total: float, width: int = 22) -> str:
    b = bar(used, total, width=width)
    p = pct(used, total)
    return color_for_pct(st, p, b)


def fmt_pct(st: Style, used: float, total: float) -> str:
    p = pct(used, total)
    return color_for_pct(st, p, f"{p:5.1f}%")


def build_info_lines(snap: Snapshot, st: Style) -> List[str]:
    lines: List[str] = []
    title_user = st.bold_cyan(snap.username) if snap.username else ""
    title_host = st.bold_cyan(snap.hostname) if snap.hostname else ""
    if title_user and title_host:
        lines.append(f"{title_user}{st.dim('@')}{title_host}")
    else:
        lines.append(title_host or title_user or st.bold_cyan("fflive"))

    sep = "─" * max(28, len(snap.username) + 1 + len(snap.hostname) + 2)
    lines.append(st.dim(sep))

    def kv(label: str, value: str) -> str:
        return f"{st.bold_cyan(label.ljust(10))} {value}"

    lines.append(kv("OS", snap.os_name))
    lines.append(kv("Kernel", snap.kernel))
    lines.append(kv("Uptime", format_uptime(snap.uptime_s)))
    if snap.packages:
        lines.append(kv("Packages", snap.packages))
    if snap.shell:
        lines.append(kv("Shell", snap.shell))
    if snap.de:
        lines.append(kv("DE/WM", snap.de))
    if snap.term:
        lines.append(kv("Terminal", snap.term))
    lines.append("")
    cores = f"{snap.cpu_cores}C/{snap.cpu_threads}T" if snap.cpu_cores != snap.cpu_threads else f"{snap.cpu_cores} cores"
    lines.append(kv("CPU", f"{snap.cpu_model} {st.dim('(' + cores + ')')}"))
    lines.append("")

    avg_mhz = avg_freq_mhz(snap.cpu_freqs_khz)
    freq_str = f"{st.bold_white(format_freq_mhz(avg_mhz))}"
    if snap.cpu_freq_min_mhz and snap.cpu_freq_max_mhz:
        freq_str += st.dim(f"  [{snap.cpu_freq_min_mhz:.0f}-{snap.cpu_freq_max_mhz:.0f} MHz]")
    if snap.cpu_freqs_khz:
        per = " ".join(str(int(k/1000)) for k in snap.cpu_freqs_khz)
        freq_str += st.dim(f"  ({per})")
    lines.append(kv("Freq", freq_str))

    cpu_p = snap.cpu_usage_total
    cpu_bar_s = color_bar(st, cpu_p, 100.0, width=24)
    lines.append(kv("CPU Uso", f"{cpu_bar_s} {fmt_pct(st, cpu_p, 100.0)}"))
    if snap.cpu_usage_per_core:
        core_parts = []
        for i, c in enumerate(snap.cpu_usage_per_core):
            core_parts.append(f"{st.dim(str(i))}:{color_for_pct(st, c, f'{c:4.0f}%')}")
        chunk = 4
        for j in range(0, len(core_parts), chunk):
            prefix = " " * 11 if j > 0 else " " * 11
            lines.append(f"{prefix}{'  '.join(core_parts[j:j+chunk])}")

    la1, la5, la15 = snap.loadavg
    lines.append(kv("Load", f"{la1:.2f}  {la5:.2f}  {la15:.2f}"))
    lines.append("")

    mu, mt = mem_used(snap.mem)
    ram_bar_s = color_bar(st, mu, mt, width=24)
    lines.append(kv("RAM", f"{ram_bar_s} {fmt_pct(st, mu, mt)}  {st.dim(human_bytes(mu) + ' / ' + human_bytes(mt))}"))

    su, stt = swap_used(snap.mem)
    if stt > 0:
        swap_bar_s = color_bar(st, su, stt, width=24)
        lines.append(kv("Swap", f"{swap_bar_s} {fmt_pct(st, su, stt)}  {st.dim(human_bytes(su) + ' / ' + human_bytes(stt))}"))
    else:
        lines.append(kv("Swap", st.dim("no disponible")))

    lines.append("")
    g = snap.gpu
    lines.append(kv("GPU", g.name))
    if g.freq_mhz is not None:
        if g.freq_max_mhz and g.freq_max_mhz > 0:
            gbar = color_bar(st, g.freq_mhz, g.freq_max_mhz, width=24)
            gf = f"{gbar} {st.bold_white(str(g.freq_mhz) + ' MHz')}{st.dim(' / ' + str(g.freq_max_mhz) + ' MHz')}"
        else:
            gf = f"{g.freq_mhz} MHz"
        lines.append(kv("GPU Freq", gf))
    else:
        lines.append(kv("GPU Freq", st.dim("no disponible")))

    if g.mem_bytes:
        label = g.mem_label or "VRAM"
        lines.append(kv("VRAM", f"{human_bytes(g.mem_bytes)}  {st.dim('(' + label + ')')}"))
    else:
        label = g.mem_label or "Compartida con RAM"
        lines.append(kv("VRAM", st.dim(label)))

    lines.append("")
    for d in snap.disks:
        dbar = color_bar(st, d.used, d.total, width=24)
        mount = d.mount
        src = f" {st.dim('(' + d.source + ')')}" if d.source else ""
        lines.append(kv("Disco", f"{dbar} {fmt_pct(st, d.used, d.total)}  {st.dim(human_bytes(d.used) + ' / ' + human_bytes(d.total))}  {st.bold_white(mount)}{src}"))

    lines.append("")
    lines.append(st.dim("  ESC / q / Ctrl+C para salir  •  fflive"))
    return lines
# -------------------------
# Terminal / image helpers
# -------------------------
# -------------------------
# Terminal / image helpers
# -------------------------

DEFAULT_IMAGE = "/home/spartan/Descargas/fflive.jpeg"


def get_term_size() -> Tuple[int, int, int, int]:
    """Return (rows, cols, xpix, ypix). Zeros if unknown."""
    try:
        buf = struct.pack('HHHH', 0, 0, 0, 0)
        res = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, buf)
        rows, cols, xpix, ypix = struct.unpack('HHHH', res)
        return rows, cols, xpix, ypix
    except Exception:
        pass
    try:
        size = shutil.get_terminal_size((120, 40))
        return size.lines, size.columns, 0, 0
    except Exception:
        return 40, 120, 0, 0


def cell_pixel_size() -> Tuple[int, int]:
    """Return (cell_w, cell_h) in pixels. Fallback to 10x20."""
    rows, cols, xpix, ypix = get_term_size()
    if cols > 0 and rows > 0 and xpix > 0 and ypix > 0:
        return max(1, xpix // cols), max(1, ypix // rows)
    return 10, 20


def sixel_cell_span(pixel_width: int, pixel_height: int) -> Tuple[int, int]:
    cw, ch = cell_pixel_size()
    cols = max(1, (pixel_width + cw - 1) // cw)
    rows = max(1, (pixel_height + ch - 1) // ch)
    return cols, rows


def image_aspect(path: str) -> Optional[float]:
    """Try to read JPEG/PNG aspect ratio. Returns width/height or None."""
    try:
        with open(path, 'rb') as f:
            data = f.read(65536)
        # JPEG SOF
        if data[:2] == b'\xff\xd8':
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xff:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xc0, 0xc1, 0xc2):
                    h = struct.unpack('>H', data[i + 5:i + 7])[0]
                    w = struct.unpack('>H', data[i + 7:i + 9])[0]
                    if h > 0:
                        return w / h
                if marker == 0xd8 or marker == 0xd9 or (0xd0 <= marker <= 0xd7):
                    i += 2
                    continue
                seglen = struct.unpack('>H', data[i + 2:i + 4])[0]
                i += 2 + seglen
        # PNG
        if data[:8] == b'\x89PNG\r\n\x1a\n' and data[12:16] == b'IHDR':
            w, h = struct.unpack('>II', data[16:24])
            if h > 0:
                return w / h
    except Exception:
        pass
    return None


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s)


def visible_len(s: str) -> int:
    return len(strip_ansi(s))


def compose_frame(info_lines: List[str], st: Style) -> List[str]:
    return list(info_lines)


def render_snapshot_lines(snap: Snapshot, st: Style, width: int = 0) -> List[str]:
    return build_info_lines(snap, st)


# -------------------------
# Main
# -------------------------



def render_halfblock(path: str, cols: int, rows: int) -> Optional[List[str]]:
    # Render image as ANSI half-block lines with truecolor. Stable for side-by-side updates.
    if not path or not os.path.exists(path):
        return None
    pw = max(2, cols)
    ph = max(2, rows * 2)  # 2 pixel rows per terminal row
    cmd = [
        'ffmpeg', '-v', 'error', '-i', path,
        '-vf', f'scale={pw}:{ph}:flags=lanczos',
        '-frames:v', '1',
        '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=10)
        if r.returncode != 0 or not r.stdout:
            return None
        px = r.stdout
        expected = pw * ph * 3
        if len(px) < expected:
            return None
        lines: List[str] = []
        for y in range(0, ph, 2):
            parts: List[str] = []
            for x in range(pw):
                top = (y * pw + x) * 3
                bot_y = y + 1
                if bot_y < ph:
                    bot = (bot_y * pw + x) * 3
                    tr, tg, tb = px[top], px[top+1], px[top+2]
                    br, bg, bb = px[bot], px[bot+1], px[bot+2]
                else:
                    tr, tg, tb = px[top], px[top+1], px[top+2]
                    br, bg, bb = 0, 0, 0
                parts.append(f"\033[38;2;{tr};{tg};{tb};48;2;{br};{bg};{bb}m\u2580")
            parts.append("\033[0m")
            lines.append(''.join(parts))
        return lines
    except Exception:
        return None
def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return sys.stdout.isatty()


def _enter_cbreak(fd: int):
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    return old


def _restore_term(fd: int, old) -> None:
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        pass


def run_live(interval: float, once: bool, no_color: bool, image_path: str) -> int:
    color = _supports_color() and not no_color
    st = Style(enabled=color)

    # initial CPU stat sample
    prev_stat = read_cpu_stat()
    time.sleep(0.2 if once else min(0.3, interval))

    if once:
        snap, _cur = collect_snapshot(prev_stat)
        for line in build_info_lines(snap, st):
            print(line)
        return 0

    if not sys.stdout.isatty():
        # non-tty fallback
        while True:
            snap, cur_stat = collect_snapshot(prev_stat)
            prev_stat = cur_stat
            for line in build_info_lines(snap, st):
                print(line)
            print("---")
            time.sleep(interval)

    # Live TTY mode: raw ANSI, image once, update only values
    fd = sys.stdin.fileno()
    old_term = _enter_cbreak(fd)

    rows, cols, _xpix, _ypix = get_term_size()

    # Decide image size in terminal cells (half-block: 2 vertical pixels per row)
    max_img_cols = max(18, min(38, cols - 74))
    aspect = image_aspect(image_path) or (700 / 1358)  # width/height
    img_cols_target = max_img_cols
    img_rows_target = max(10, int((img_cols_target / aspect) / 2))
    max_rows_avail = max(10, rows - 2)
    if img_rows_target > max_rows_avail:
        img_rows_target = max_rows_avail
        img_cols_target = max(10, int(img_rows_target * 2 * aspect))

    image_lines = render_halfblock(image_path, img_cols_target, img_rows_target) if image_path else None
    if image_lines:
        img_cols_span = img_cols_target
        img_rows_span = len(image_lines)
    else:
        img_cols_span = 0
        img_rows_span = 0
    info_col = (img_cols_span + 4) if image_lines else 2  # 1-based

    stop = {"flag": False}

    def _handle(_sig, _frame):
        stop["flag"] = True

    old_int = signal.getsignal(signal.SIGINT)
    old_term_sig = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    # hide cursor, clear screen
    sys.stdout.write("\033[?25l\033[2J\033[H")
    sys.stdout.flush()

    prev_info: List[str] = []
    first = True

    try:
        while not stop["flag"]:
            snap, cur_stat = collect_snapshot(prev_stat)
            prev_stat = cur_stat
            info = build_info_lines(snap, st)

            if first:
                # Draw image once (half-block ANSI), then full panel
                out: List[str] = []
                out.append("\033[?2026h")
                if image_lines:
                    for i, img_line in enumerate(image_lines):
                        out.append(f"\033[{i+1};1H")
                        out.append(img_line)
                for i, line in enumerate(info):
                    row = i + 1
                    out.append(f"\033[{row};{info_col}H\033[K")
                    out.append(line)
                total_rows = max(len(info), img_rows_span)
                for i in range(len(info), total_rows):
                    out.append(f"\033[{i+1};{info_col}H\033[K")
                out.append(f"\033[{max(len(info), img_rows_span) + 1};1H")
                out.append("\033[?2026l")
                sys.stdout.write("".join(out))
                sys.stdout.flush()
                first = False
                prev_info = list(info)
            else:
                # Update only changed info lines (values/graphs only) - never touch image
                out: List[str] = []
                for i, line in enumerate(info):
                    old_line = prev_info[i] if i < len(prev_info) else None
                    if line == old_line:
                        continue
                    row = i + 1
                    out.append(f"\033[{row};{info_col}H\033[K")
                    out.append(line)
                # if new lines appeared
                for i in range(len(prev_info), len(info)):
                    row = i + 1
                    out.append(f"\033[{row};{info_col}H\033[K")
                    out.append(info[i])
                if out:
                    out.insert(0, "\033[?2026h")
                    out.append(f"\033[{max(len(info), img_rows_span) + 1};1H")
                    out.append("\033[?2026l")
                    sys.stdout.write("".join(out))
                    sys.stdout.flush()
                prev_info = list(info)

            # wait interval, read keypress for 'q'
            end = time.time() + interval
            while time.time() < end:
                if stop["flag"]:
                    break
                # non-blocking read
                r, _, _ = select.select([sys.stdin], [], [], 0.1)
                if r:
                    try:
                        ch = sys.stdin.read(1)
                    except Exception:
                        ch = ""
                    if ch in ("q", "Q", "\x03"):
                        stop["flag"] = True
                        break
                    if ch == "\x1b":
                        # Bare ESC quits; if followed by more chars it's an escape sequence
                        r2, _, _ = select.select([sys.stdin], [], [], 0.05)
                        if not r2:
                            stop["flag"] = True
                            break
                        # consume escape sequence
                        try:
                            while select.select([sys.stdin], [], [], 0)[0]:
                                sys.stdin.read(1)
                        except Exception:
                            pass
                # else timeout loop
    finally:
        sys.stdout.write("\033[?2026l\033[?25h\033[0m")
        # move cursor below frame
        final_row = max(len(prev_info), img_rows_span) + 2
        sys.stdout.write(f"\033[{final_row};1H\n")
        sys.stdout.flush()
        _restore_term(fd, old_term)
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term_sig)

    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fflive",
        description="Live system monitor (CPU freq, RAM, VRAM, disk) with image.",
    )
    p.add_argument("-i", "--interval", type=float, default=1.0,
                   help="Refresh interval in seconds (default: 1.0)")
    p.add_argument("--once", action="store_true",
                   help="Print one snapshot and exit (no live refresh)")
    p.add_argument("--no-color", action="store_true",
                   help="Disable ANSI colors")
    p.add_argument("--image", default=DEFAULT_IMAGE,
                   help=f"Image path (default: {DEFAULT_IMAGE})")
    p.add_argument("--no-image", action="store_true",
                   help="Disable image rendering")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    interval = args.interval
    if interval < 0.2:
        interval = 0.2
    image = "" if args.no_image else args.image
    return run_live(interval=interval, once=args.once, no_color=args.no_color, image_path=image)


if __name__ == "__main__":
    raise SystemExit(main())
