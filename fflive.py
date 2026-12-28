#!/usr/bin/env python3
"""fflive - live fastfetch-like system monitor for terminal.

Shows live-updating CPU frequency, CPU usage, RAM/video memory, and storage.
No external dependencies (stdlib only).
"""

from __future__ import annotations

__version__ = "0.0.15"

import argparse
import fcntl
import os
import re
import shutil
import select
import signal
import struct
import subprocess
import tempfile
import sys
import termios
import time
import tty
import unicodedata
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


def human_bytes_si(n: float) -> str:
    """Human readable SI bytes (matches fastfetch size.binaryPrefix=si)."""
    if n < 0:
        n = 0
    units = ["B", "kB", "MB", "GB", "TB", "PB"]
    v = float(n)
    for u in units:
        if v < 1000 or u == units[-1]:
            if u == "B":
                return f"{int(v)} B"
            if v >= 100:
                return f"{v:.0f} {u}"
            return f"{v:.2f} {u}" if v < 10 else f"{v:.1f} {u}"
        v /= 1000
    # fallback
    return f"{v:.1f} PB"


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
            name = re.sub(r"\s+", " ", val.strip())
            # Clean like fastfetch: remove trailing "CPU @ X.XXGHz" marketing string
            name = re.sub(r"\s+CPU\s*@\s*[0-9.]+\s*[GM]Hz\s*$", "", name, flags=re.IGNORECASE)
            name = re.sub(r"\s+@\s*[0-9.]+\s*[GM]Hz\s*$", "", name, flags=re.IGNORECASE)
            name = re.sub(r"\((R|TM)\)", lambda m: f"({m.group(1)})", name)  # keep (R)(TM)
            name = re.sub(r"\s{2,}", " ", name).strip()
            return name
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
    temp_c: Optional[float] = None


_gpu_static_cache: Dict[str, object] = {}


def read_gpu_info() -> GpuInfo:
    info = GpuInfo()
    if not _gpu_static_cache:
        name = _read_lspci_gpu_name()
        card = _find_drm_card()
        driver = ""
        mem_bytes = None
        mem_label = "Compartida con RAM"
        if card:
            drv = Path(card) / "device" / "driver"
            if drv.exists():
                try:
                    driver = drv.resolve().name
                except Exception:
                    driver = ""
            mem_total = _read_int(os.path.join(card, "device", "mem_info_vram_total"))
            if mem_total:
                mem_bytes = mem_total
                mem_label = "VRAM"
            else:
                mem = _read_lspci_vram_aperture()
                if mem:
                    mem_bytes = mem
                    mem_label = "Apertura GPU (compartida)"
        _gpu_static_cache.update({
            "name": name or "",
            "card": card or "",
            "driver": driver,
            "mem_bytes": mem_bytes,
            "mem_label": mem_label,
        })

    info.name = str(_gpu_static_cache.get("name") or "")
    card = str(_gpu_static_cache.get("card") or "")
    info.driver = str(_gpu_static_cache.get("driver") or "")
    info.mem_bytes = _gpu_static_cache.get("mem_bytes")  # type: ignore[assignment]
    info.mem_label = str(_gpu_static_cache.get("mem_label") or "Compartida con RAM")
    if not card:
        return info

    # Dynamic: freq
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

    # Dynamic: temperature
    try:
        hwmon_dir = Path(card) / "device" / "hwmon"
        for hw in sorted(hwmon_dir.glob("hwmon*")):
            for t in hw.glob("temp*_input"):
                val = _read_int(str(t))
                if val is None:
                    continue
                c = val / 1000.0 if val > 200 else float(val)
                if 0 < c < 150:
                    info.temp_c = c
                    break
            if info.temp_c is not None:
                break
    except Exception:
        pass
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
                        vendor_clean = vendor.replace(" Corporation", "").replace(" Technologies Inc.", "").replace(" [AMD/ATI]", "").replace(" Limited", "")
                        vendor_clean = re.sub(r"\s*\[[0-9a-fA-F]{4}(?::[0-9a-fA-F]{4})?\]", "", vendor_clean).strip()
                        # Prefer the marketing name inside brackets like [HD Graphics 5500]
                        bracket = re.search(r"\[([^\]]*(?:Graphics|GeForce|Radeon|UHD|Iris|Arc|Vega|Navi|RTX|GTX|Quadro)[^\]]*)\]", device, re.IGNORECASE)
                        device_clean = re.sub(r"\s*\[[0-9a-fA-F]{4}(?::[0-9a-fA-F]{4})?\]", "", device).strip()
                        if bracket:
                            dev_name = bracket.group(1).strip()
                            # If vendor is Intel and name doesn't already include it, keep it clean like fastfetch
                            if "Intel" in vendor:
                                return dev_name
                            return f"{vendor_clean} {dev_name}".strip()
                        name = f"{vendor_clean} {device_clean}".strip()
                        name = re.sub(r"\s+", " ", name)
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


@dataclass
class BatteryInfo:
    percent: Optional[float] = None
    status: str = ""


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
    os_arch: str = ""
    host: str = ""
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
    cpu_temp: Optional[float] = None
    loadavg: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    mem: Dict[str, int] = field(default_factory=dict)
    gpu: GpuInfo = field(default_factory=GpuInfo)
    disks: List[DiskUsage] = field(default_factory=list)
    displays: List[str] = field(default_factory=list)
    local_ip: str = ""
    locale: str = ""
    battery: Optional[BatteryInfo] = None
    processes: Optional[int] = None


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


def read_os_arch() -> str:
    return platform_uname().get("machine", "")


def read_host() -> str:
    # Match fastfetch: product_name (product_version)
    name = (_read_text("/sys/devices/virtual/dmi/id/product_name") or "").strip()
    version = (_read_text("/sys/devices/virtual/dmi/id/product_version") or "").strip()
    if name and version and version.lower() not in name.lower():
        return f"{name} ({version})"
    return name or version or ""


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
    wm_name = os.environ.get("XDG_SESSION_DESKTOP") or os.environ.get("XDG_CURRENT_DESKTOP") or ""
    session_type = os.environ.get("XDG_SESSION_TYPE") or ""

    # Try to detect niri/sway/hyprland etc and version
    wm_pretty = ""
    # niri
    niri_ver = _run_cmd_host(["niri", "--version"], timeout=1)
    if niri_ver:
        # e.g. "niri 26.04 (09681d4d)" or similar
        m = re.search(r"niri\s+([0-9][^\s(]*)", niri_ver)
        ver = m.group(1) if m else ""
        wm_pretty = f"niri {ver}".strip() if ver else "niri"
        if session_type:
            proto = session_type.capitalize() if session_type.lower() in ("wayland", "x11") else session_type
            wm_pretty = f"{wm_pretty} ({proto})"
        return de, wm_pretty

    # fallback
    wm = wm_name or session_type
    if wm and session_type and session_type.lower() not in wm.lower():
        wm = f"{wm} ({session_type.capitalize()})"
    return de, wm


def read_terminal() -> str:
    # Try to detect the actual terminal emulator name
    term_prog = os.environ.get("TERM_PROGRAM") or ""
    if term_prog:
        return term_prog
    # Walk parent process names as a fallback
    try:
        ppid = os.getppid()
        for _ in range(6):
            comm = _read_text(f"/proc/{ppid}/comm")
            if not comm:
                break
            comm = comm.strip()
            if comm and comm not in ("python", "python3", "fflive", "sh", "bash", "zsh", "fish", "sudo"):
                # common terminal names
                if any(x in comm.lower() for x in ["konsole", "kitty", "alacritty", "foot", "wezterm", "gnome-terminal", "xfce4-terminal", "tilix", "st", "xterm", "opencode"]):
                    return comm
            stat = _read_text(f"/proc/{ppid}/stat") or ""
            m = re.search(r"\)\s+\S+\s+(\d+)", stat)
            if not m:
                break
            ppid = int(m.group(1))
            if ppid <= 1:
                break
    except Exception:
        pass
    return os.environ.get("TERMINAL") or os.environ.get("TERM") or ""


_packages_cache: Dict[str, object] = {"value": "", "ts": 0.0}


def read_packages() -> str:
    parts: List[str] = []

    # appimages (rough count in common locations)
    appimages = 0
    for d in [Path.home() / "Applications", Path.home() / ".local/bin", Path.home() / "Descargas", Path.home() / "Downloads"]:
        try:
            if d.is_dir():
                appimages += sum(1 for p in d.iterdir() if p.is_file() and p.name.lower().endswith(".appimage"))
        except Exception:
            pass
    if appimages:
        parts.append(f"{appimages} (appimage)")

    # flatpak system/user (count all packages like fastfetch)
    for kind, flag in [("flatpak-system", "--system"), ("flatpak-user", "--user")]:
        out = _run_cmd_host(["flatpak", "list", flag, "--columns=application"], timeout=2)
        if out is not None:
            n = len([l for l in out.splitlines() if l.strip()])
            if n > 0:
                parts.append(f"{n} ({kind})")

    # pacman (native) - fastfetch counts all pacman packages
    out = _run_cmd_host(["pacman", "-Qq"], timeout=2)
    if out is not None:
        n = len([l for l in out.splitlines() if l.strip()])
        if n > 0:
            parts.append(f"{n} (pacman)")

    # snap
    out = _run_cmd_host(["snap", "list"], timeout=2)
    if out is not None:
        lines = [l for l in out.splitlines() if l.strip()]
        n = max(0, len(lines) - 1)
        if n > 0:
            parts.append(f"{n} (snap)")

    return ", ".join(parts)


def read_packages_cached(ttl: float = 300.0) -> str:
    now = time.time()
    ts = float(_packages_cache.get("ts", 0.0) or 0.0)
    if now - ts < ttl and _packages_cache.get("value"):
        return str(_packages_cache["value"])
    cache_path = os.path.join(tempfile.gettempdir(), "fflive-packages-cache.txt")
    # disk cache (speeds up startup)
    try:
        st = os.stat(cache_path)
        if now - st.st_mtime < ttl:
            val = Path(cache_path).read_text(encoding="utf-8", errors="ignore").strip()
            if val:
                _packages_cache["value"] = val
                _packages_cache["ts"] = now
                return val
    except Exception:
        pass
    val = read_packages()
    _packages_cache["value"] = val
    _packages_cache["ts"] = now
    try:
        Path(cache_path).write_text(val, encoding="utf-8")
    except Exception:
        pass
    return val


def read_cpu_temp() -> Optional[float]:
    # Try hwmon coretemp/k10temp/etc
    base = Path("/sys/class/hwmon")
    candidates = []
    try:
        for hw in base.glob("hwmon*"):
            name = (_read_text(str(hw / "name")) or "").strip().lower()
            # prefer coretemp/k10temp/cpu_thermal
            prio = 1
            if name in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"):
                prio = 0
            for temp in hw.glob("temp*_input"):
                label = (_read_text(str(temp).replace("_input", "_label")) or "").strip().lower()
                val = _read_int(str(temp))
                if val is None:
                    continue
                # millideg C
                c = val / 1000.0 if val > 200 else float(val)
                if c <= 0 or c > 150:
                    continue
                lprio = prio
                if "package" in label or "tctl" in label or "tdie" in label:
                    lprio = prio - 1
                candidates.append((lprio, c))
    except Exception:
        pass
    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]
    # thermal zones
    try:
        for tz in Path("/sys/class/thermal").glob("thermal_zone*"):
            ttype = (_read_text(str(tz / "type")) or "").strip().lower()
            val = _read_int(str(tz / "temp"))
            if val is None:
                continue
            c = val / 1000.0 if val > 200 else float(val)
            if c <= 0 or c > 150:
                continue
            if any(k in ttype for k in ("x86_pkg_temp", "cpu", "package", "acpitz", "soc")):
                return c
    except Exception:
        pass
    return None


def read_displays() -> List[str]:
    displays: List[str] = []

    # Helper to format one display
    def fmt_display(w: int, h: int, hz: float, scale: Optional[float], inches: Optional[int], typ: str) -> str:
        s = f"{w}x{h}"
        if scale and abs(scale - 1.0) > 0.01:
            scale_s = f"{scale:g}"
            s += f" @ {scale_s}x"
        if inches:
            s += f' in {inches}"'
        hz_s = str(int(round(hz))) if abs(hz - round(hz)) < 0.2 else f"{hz:.3f}".rstrip("0").rstrip(".")
        s += f", {hz_s} Hz"
        if typ:
            s += f" [{typ}]"
        return s

    # Try niri msg outputs (best on niri)
    out = _run_cmd_host(["niri", "msg", "outputs"], timeout=2)
    if out:
        name = None
        make = model = connector = ""
        phys_w = phys_h = None
        scale = None
        cur_w = cur_h = cur_hz = None
        def _push():
            nonlocal name, make, model, connector, phys_w, phys_h, scale, cur_w, cur_h, cur_hz
            if cur_w and cur_h and cur_hz:
                inches = None
                if phys_w and phys_h:
                    diag_mm = (phys_w**2 + phys_h**2) ** 0.5
                    inches = int(round(diag_mm / 25.4))
                typ = "Built-in" if (connector or "").startswith(("eDP", "LVDS", "DSI")) else "External"
                displays.append(fmt_display(cur_w, cur_h, cur_hz, scale, inches, typ))
        for line in out.splitlines():
            m = re.match(r'^Output\s+"[^"]*"\s+\(([^)]+)\)', line)
            if m:
                if name is not None:
                    _push()
                connector = m.group(1).strip()
                name = connector
                phys_w = phys_h = None
                scale = None
                cur_w = cur_h = cur_hz = None
                continue
            m = re.search(r"Current mode:\s*(\d+)x(\d+)\s*@\s*([0-9.]+)\s*Hz", line)
            if m:
                cur_w, cur_h, cur_hz = int(m.group(1)), int(m.group(2)), float(m.group(3))
                continue
            m = re.search(r"Physical size:\s*(\d+)x(\d+)\s*mm", line)
            if m:
                phys_w, phys_h = int(m.group(1)), int(m.group(2))
                continue
            m = re.search(r"Scale:\s*([0-9.]+)", line)
            if m:
                try:
                    scale = float(m.group(1))
                except Exception:
                    scale = None
                continue
        if name is not None:
            _push()
        if displays:
            # Match fastfetch feel: built-in first
            displays.sort(key=lambda s: 0 if "[Built-in]" in s else 1)
            return displays

    # Try wlr-randr (Wayland wlroots/niri)
    out = _run_cmd_host(["wlr-randr"], timeout=2)
    if out:
        name = None
        scale = None
        phys_w = phys_h = None
        for line in out.splitlines():
            if not line.startswith(" ") and line.strip():
                name = line.split()[0].strip()
                scale = None
                phys_w = phys_h = None
                continue
            m = re.search(r"Physical size:\s*(\d+)x(\d+)\s*mm", line)
            if m:
                phys_w, phys_h = int(m.group(1)), int(m.group(2))
                continue
            m = re.search(r"Scale:\s*([0-9.]+)", line)
            if m:
                try:
                    scale = float(m.group(1))
                except Exception:
                    scale = None
                continue
            if name and "current" in line.lower():
                m = re.search(r"(\d+)\s*x\s*(\d+)\s*px,\s*([0-9.]+)\s*Hz", line)
                if m:
                    w, h, hz = int(m.group(1)), int(m.group(2)), float(m.group(3))
                    inches = None
                    if phys_w and phys_h:
                        diag_mm = (phys_w**2 + phys_h**2) ** 0.5
                        inches = int(round(diag_mm / 25.4))
                    typ = "Built-in" if name.startswith(("eDP", "LVDS", "DSI")) else "External"
                    displays.append(fmt_display(w, h, hz, scale, inches, typ))
                    name = None
        if displays:
            displays.sort(key=lambda s: 0 if "[Built-in]" in s else 1)
            return displays

    # Fallback: sysfs drm
    try:
        for p in sorted(Path("/sys/class/drm").glob("card*-*")):
            status = (_read_text(str(p / "status")) or "").strip()
            if status != "connected":
                continue
            modes = (_read_text(str(p / "modes")) or "").strip().splitlines()
            if not modes:
                continue
            mode = modes[0].strip()
            m = re.match(r"(\d+)x(\d+)", mode)
            if not m:
                continue
            w, h = int(m.group(1)), int(m.group(2))
            # refresh rate? not directly in modes; try current mode timing
            hz = 60.0
            # connector type
            conn = p.name.split("-", 1)[1] if "-" in p.name else ""
            typ = "Built-in" if conn.startswith(("eDP", "LVDS", "DSI")) else "External"
            inches = None
            pw = _read_int(str(p / "mmWidth"))
            ph = _read_int(str(p / "mmHeight"))
            if pw and ph and pw > 0 and ph > 0:
                inches = int(round(((pw**2 + ph**2) ** 0.5) / 25.4))
            displays.append(fmt_display(w, h, hz, None, inches, typ))
    except Exception:
        pass
    return displays


def read_local_ip() -> str:
    # default route interface IPv4
    out = _run_cmd_host(["ip", "-4", "route", "show", "default"], timeout=1.5)
    iface = None
    if out:
        m = re.search(r"\bdev\s+(\S+)", out)
        if m:
            iface = m.group(1)
    if iface:
        out2 = _run_cmd_host(["ip", "-4", "-o", "addr", "show", "dev", iface], timeout=1.5)
        if out2:
            m2 = re.search(r"inet\s+(\S+)", out2)
            if m2:
                return m2.group(1)
    # fallback: any non-loopback
    out = _run_cmd_host(["ip", "-4", "-o", "addr", "show", "scope", "global"], timeout=1.5)
    if out:
        m = re.search(r"inet\s+(\S+)", out)
        if m:
            return m.group(1)
    return ""


def read_locale() -> str:
    for k in ("LC_ALL", "LC_MESSAGES", "LANG"):
        v = os.environ.get(k)
        if v and v not in ("C", "POSIX"):
            return v
    # try locale.conf
    for path in ("/etc/locale.conf", os.path.expanduser("~/.config/locale.conf")):
        t = _read_text(path) or ""
        for line in t.splitlines():
            if line.startswith("LANG="):
                return line.split("=", 1)[1].strip().strip('"')
    return ""


def read_battery() -> Optional[BatteryInfo]:
    base = Path("/sys/class/power_supply")
    try:
        for p in sorted(base.glob("BAT*")):
            typ = (_read_text(str(p / "type")) or "").strip().lower()
            if typ != "battery":
                continue
            cap = _read_int(str(p / "capacity"))
            status = (_read_text(str(p / "status")) or "").strip()
            if cap is None and not status:
                continue
            cap_f = float(max(0, min(100, cap))) if cap is not None else None
            return BatteryInfo(percent=cap_f, status=status)
    except Exception:
        pass
    return None


def read_process_count() -> Optional[int]:
    try:
        return sum(1 for name in os.listdir("/proc") if name.isdigit())
    except Exception:
        return None


_static_cache: Dict[str, object] = {}


def _collect_static() -> Dict[str, object]:
    if _static_cache:
        return _static_cache
    u = platform_uname()
    hostname = u.get("nodename", "") or ""
    username = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    os_arch = read_os_arch()
    os_name = read_os_name()
    os_name_full = f"{os_name} {os_arch}".strip() if os_arch and os_arch not in os_name else os_name
    host = read_host()
    kernel = f"{u.get('sysname', 'Linux')} {u.get('release', '')}".strip()
    shell = read_shell()
    if shell:
        sh_ver = _run_cmd_host([shell, "--version"], timeout=1)
        if sh_ver:
            m = re.search(r"(\d+\.\d+(?:\.\d+)?)", sh_ver)
            if m and m.group(1) not in shell:
                shell = f"{shell} {m.group(1)}"
    de, wm = read_de_wm()
    if de and wm and de.lower() in wm.lower():
        de = ""
    if de and de.lower() in ("niri", "sway", "hyprland", "i3", "bspwm", "dwm", "awesome", "qtile", "xmonad"):
        de = ""
    term = read_terminal()
    cpu_model = read_cpu_model()
    cpu_cores, cpu_threads = count_cpu_cores()
    cpu_freq_min_mhz, cpu_freq_max_mhz = read_cpu_freq_limits_mhz()
    displays = read_displays()
    locale = read_locale()
    _static_cache.update({
        "hostname": hostname,
        "username": username,
        "os_arch": os_arch,
        "os_name": os_name_full,
        "host": host,
        "kernel": kernel,
        "shell": shell,
        "de": de,
        "wm": wm,
        "term": term,
        "cpu_model": cpu_model,
        "cpu_cores": cpu_cores,
        "cpu_threads": cpu_threads,
        "cpu_freq_min_mhz": cpu_freq_min_mhz,
        "cpu_freq_max_mhz": cpu_freq_max_mhz,
        "displays": displays,
        "locale": locale,
    })
    return _static_cache


def collect_snapshot(prev_cpu_stat: Optional[List[Tuple[str, List[int]]]] = None) -> Tuple[Snapshot, List[Tuple[str, List[int]]]]:
    cpu_stat = read_cpu_stat()
    cpu_usage = cpu_usage_percents(prev_cpu_stat, cpu_stat) if prev_cpu_stat else {}

    stc = _collect_static()
    snap = Snapshot()
    snap.hostname = str(stc.get("hostname", ""))
    snap.username = str(stc.get("username", ""))
    snap.os_arch = str(stc.get("os_arch", ""))
    snap.os_name = str(stc.get("os_name", ""))
    snap.host = str(stc.get("host", ""))
    snap.kernel = str(stc.get("kernel", ""))
    snap.uptime_s = read_uptime_seconds()
    snap.shell = str(stc.get("shell", ""))
    snap.de = str(stc.get("de", ""))
    snap.wm = str(stc.get("wm", ""))
    snap.term = str(stc.get("term", ""))
    snap.packages = read_packages_cached()
    snap.cpu_model = str(stc.get("cpu_model", ""))
    snap.cpu_cores = int(stc.get("cpu_cores", 0) or 0)
    snap.cpu_threads = int(stc.get("cpu_threads", 0) or 0)
    snap.cpu_freqs_khz = read_cpu_freqs_khz()
    snap.cpu_freq_min_mhz = stc.get("cpu_freq_min_mhz")  # type: ignore[assignment]
    snap.cpu_freq_max_mhz = stc.get("cpu_freq_max_mhz")  # type: ignore[assignment]
    snap.cpu_temp = read_cpu_temp()
    snap.loadavg = read_loadavg()
    snap.mem = read_meminfo()
    snap.gpu = read_gpu_info()
    snap.disks = read_disks()
    snap.displays = list(stc.get("displays") or [])
    snap.local_ip = read_local_ip()
    snap.locale = str(stc.get("locale", ""))
    snap.battery = read_battery()
    snap.processes = read_process_count()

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
    """ANSI true-color helpers and semantic Tokyo Night palette."""

    COLORS = {
        "system": "#7aa2f7",   # azul
        "cpu": "#7dcfff",      # cian
        "gpu": "#bb9af7",      # violeta
        "memory": "#9ece6a",   # verde
        "swap": "#c0a7e8",     # lavanda
        "storage": "#e0af68",  # ámbar
        "battery": "#e0af68", # ámbar
        "network": "#2ac3de", # turquesa
        "process": "#7aa2f7",
        "muted": "#565f89",
    }

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def _fg(self, hex_color: str, text: str) -> str:
        if not self.enabled:
            return text
        hex_color = hex_color.lstrip("#")
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)
        return f"\033[38;2;{r};{g};{b}m{text}\033[0m"

    def _fg_bold(self, hex_color: str, text: str) -> str:
        if not self.enabled:
            return text
        hex_color = hex_color.lstrip("#")
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)
        return f"\033[1;38;2;{r};{g};{b}m{text}\033[0m"

    def color(self, name: str, text: str, bold: bool = False) -> str:
        """Aplica un color semántico sin duplicar la lógica ANSI."""
        color = self.COLORS.get(name, self.COLORS["system"])
        return self._fg_bold(color, text) if bold else self._fg(color, text)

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

    # Paleta base Tokyo Night.
    def key(self, t: str) -> str: return self.color("system", t)
    def title_user(self, t: str) -> str: return self._fg_bold("#bb9af7", t)
    def title_host(self, t: str) -> str: return self._fg_bold("#7aa2f7", t)
    def title_at(self, t: str) -> str: return self._fg("#c0caf5", t)
    def sep(self, t: str) -> str: return self._fg("#565f89", t)
    def output(self, t: str) -> str: return self._fg("#c0caf5", t)
    def value(self, t: str) -> str: return self._fg("#c0caf5", t)
    def section(self, t: str) -> str: return self._fg_bold("#7dcfff", t)
    def muted(self, t: str) -> str: return self.color("muted", t)

def _pct_color(st: Style, p: float) -> str:
    if p < 60:
        return "#9ece6a"
    if p < 85:
        return "#e0af68"
    return "#f7768e"


def color_for_pct(st: Style, p: float, text: str) -> str:
    if not st.enabled:
        return text
    return st._fg(_pct_color(st, p), text)


def render_bar(st: Style, used: float, total: float, width: int = 16) -> str:
    """Two-tone bar: filled colored by pct, empty dim."""
    width = max(1, width)
    p100 = pct(used, total)
    filled = int(round((p100 / 100.0) * width))
    filled = max(0, min(width, filled))
    elapsed = "█" * filled
    remaining = "░" * (width - filled)
    if not st.enabled:
        return elapsed + remaining
    return st._fg(_pct_color(st, p100), elapsed) + st._fg("#3b4261", remaining)


def color_bar(st: Style, used: float, total: float, width: int = 22) -> str:
    # Back-compat name
    return render_bar(st, used, total, width=width)


def fmt_pct(st: Style, used: float, total: float) -> str:
    p = pct(used, total)
    return color_for_pct(st, p, f"{p:5.1f}%")


def _fmt_bar_pct(st: Style, used: float, total: float, width: int = 18) -> str:
    """Bar + percentage like fastfetch: ' ━━━━━━━─────────  (45%)'"""
    p100 = pct(used, total)
    bar_s = render_bar(st, used, total, width=width)
    pct_s = color_for_pct(st, p100, f"({p100:.0f}%)")
    return f" {bar_s}  {pct_s}"


def _fmt_bar_used_total(st: Style, used: float, total: float, width: int = 18) -> str:
    """Bar + used/total + (pct) like fastfetch memory/disk."""
    p100 = pct(used, total)
    bar_s = render_bar(st, used, total, width=width)
    pct_s = color_for_pct(st, p100, f"({p100:.0f}%)")
    return f" {bar_s}  {human_bytes_si(used)} / {human_bytes_si(total)} {pct_s}"

def _fmt_bar_used_total_compact(st: Style, used: float, total: float, width: int = 8) -> str:
    """Formato compacto de uso/total para terminales con poco ancho."""
    p100 = pct(used, total)
    bar_s = render_bar(st, used, total, width=width)

    def short_size(value: float) -> str:
        return (
            human_bytes_si(value)
            .replace(" GB", "G")
            .replace(" MB", "M")
            .replace(" KB", "K")
            .replace(" bytes", "B")
        )

    pct_s = color_for_pct(st, p100, f"({p100:.0f}%)")
    return f" {bar_s} {short_size(used)}/{short_size(total)} {pct_s}"


def _truncate_terminal_text(value: str, max_width: int) -> str:
    """Recorta una línea por celdas de terminal y conserva sus secuencias ANSI."""
    if max_width <= 0:
        return ""
    if visible_len(value) <= max_width:
        return value

    result: List[str] = []
    used = 0
    index = 0
    active_sgr = False
    while index < len(value):
        if value[index] == "\x1b" and index + 1 < len(value) and value[index + 1] == "[":
            end = index + 2
            while end < len(value) and not value[end].isalpha():
                end += 1
            if end < len(value):
                end += 1
            sequence = value[index:end]
            result.append(sequence)
            if sequence.endswith("m"):
                active_sgr = sequence != "\033[0m"
            index = end
            continue

        char = value[index]
        char_width = _char_width(char)
        if used + char_width > max_width - 1:
            break
        result.append(char)
        used += char_width
        index += 1

    result.append("…")
    if active_sgr:
        result.append("\033[0m")
    return "".join(result)


def _fmt_uptime_compact(seconds: float) -> str:
    """Uptime abreviado para evitar que las etiquetas invadan otras columnas."""
    total_minutes = max(0, int(seconds)) // 60
    days, rem = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _fmt_uptime_short(seconds: float) -> str:
    s = int(max(0, seconds))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} day{'s' if d != 1 else ''}")
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if m or not parts:
        parts.append(f"{m} min{'s' if m != 1 else ''}")
    # match fastfetch short-ish feel: "22 mins" / "1 hour, 5 mins"
    # but keep simple
    if len(parts) == 1:
        return parts[0]
    if d and h and m:
        return f"{d} days, {h} hours, {m} mins"
    if d and h:
        return f"{d} days, {h} hours"
    if d and m:
        return f"{d} days, {m} mins"
    if h and m:
        return f"{h} hours, {m} mins"
    return ", ".join(parts)


def _icon_label(
    st: Style,
    icon: str,
    label: str,
    width: int = 14,
    color: Optional[str] = None,
) -> str:
    """Renderiza una etiqueta alineada con el color de su recurso."""
    text = f"{icon} {label}"
    pad = max(0, width - visible_len(text))
    padded = text + (" " * pad)
    return st.color(color, padded) if color else st.key(padded)


def _bar_width_for(available: int) -> int:
    """Mantiene los puntos de adaptación originales de las gráficas."""
    if available >= 90:
        return 14
    if available >= 72:
        return 10
    if available >= 56:
        return 8
    return 6


def _build_info_lines_original(
    snap: Snapshot,
    st: Style,
    show_exit_hint: bool = False,
    bar_width: int = 18,
    available_width: int = 120,
    compact: Optional[bool] = None,
) -> List[str]:
    """Construye el panel; el modo compacto reduce el texto, nunca agrupa filas."""
    lines: List[str] = []
    if compact is None:
        compact = available_width <= 78
    bw = max(6, bar_width)
    # Etiquetas más cortas en compacto para que quepa más información.
    label_width = 10 if compact else 14
    value_separator = " › " if compact else "  ›  "

    # Título
    user = snap.username or "user"
    host = snap.hostname or "host"
    title = f"{st.title_user(user)}{st.title_at('@')}{st.title_host(host)}"
    lines.append(title)

    if not compact:
        sep_len = max(14, visible_len(user) + 1 + visible_len(host))
        lines.append(st.sep("─" * min(sep_len, max(1, available_width))))

    def kv(
        icon: str,
        label: str,
        value: str,
        color: Optional[str] = None,
        value_color: Optional[str] = None,
        formatted: bool = False,
    ) -> str:
        label_s = _icon_label(st, icon, label, width=label_width, color=color)
        separator_s = st.sep(value_separator)
        prefix = f"{label_s}{separator_s}"
        if value_color and not formatted:
            value_s = st.color(value_color, value)
        elif not formatted:
            value_s = st.value(value)
        else:
            value_s = value
        return f"{prefix}{value_s}"


    # Sistema: cada dato permanece en su propia fila; solo se acortan valores largos.
    lines.append(st.section("▸ Sistema"))
    if not compact:
        lines.append(st.muted("·" * min(14, available_width)))
    lines.append("")
    lines.append(kv("", "Sistema", snap.os_name, color="system"))
    if snap.host:
        lines.append(kv("󰌢", "Equipo", snap.host, color="system"))
    kernel = snap.kernel
    if compact:
        kernel = kernel.replace("Linux ", "", 1)
    lines.append(kv("", "Kernel", kernel, color="system"))
    uptime = _fmt_uptime_compact(snap.uptime_s) if compact else _fmt_uptime_short(snap.uptime_s)
    lines.append(kv("", "Activo", uptime, color="system"))
    if snap.packages:
        pkgs = snap.packages
        if compact:
            pkgs = pkgs.replace(" (flatpak-system)", " fp-sys").replace(" (flatpak-user)", " fp-user").replace(" (pacman)", " pac")
        lines.append(kv("󰏖", "Paquetes", pkgs, color="system"))
    # Mantener una fila por dato: evita que Shell/Terminal o Escritorio/WM
    # compartan una línea y que el segundo campo se desplace al ajustarse.
    if snap.shell:
        lines.append(kv("", "Shell", snap.shell, color="system"))
    if snap.term:
        lines.append(kv("", "Terminal", snap.term, color="system"))
    if snap.de:
        lines.append(kv("", "Escritorio", snap.de, color="system"))
    if snap.wm:
        wm = snap.wm
        if compact:
            wm = wm.replace(" (Wayland)", "").replace(" (X11)", "")
        lines.append(kv("", "WM", wm, color="system"))
    for disp in snap.displays:
        d = disp
        if compact:
            d = re.sub(r'\s*@\s*([0-9.]+)x\s*', r' @\1x ', d)
            d = d.replace(" [Built-in]", " [int]").replace(" [External]", " [ext]")
            d = re.sub(r'\s+', ' ', d).strip()
        lines.append(kv("󰍹", "Pantalla", d, color="system"))

    lines.append("")
    lines.append(st.section("▸ Recursos"))
    if not compact and bw > 10:
        lines.append(st.muted("·" * min(14, available_width)))
    lines.append("")

    # CPU
    cpu_val = snap.cpu_model
    if compact:
        cpu_val = cpu_val.replace("(R)", "").replace("(TM)", "")
        cpu_val = re.sub(r"\s+", " ", cpu_val).strip()
        if snap.cpu_threads:
            cpu_val += f" · {snap.cpu_threads}T"
    elif snap.cpu_threads:
        cpu_val += f" ({snap.cpu_threads})"

    freq = avg_freq_mhz(snap.cpu_freqs_khz)
    if freq > 0:
        cpu_val += f" · {freq / 1000.0:.1f}GHz" if compact else f" @ {freq / 1000.0:.2f} GHz"
    if snap.cpu_temp is not None:
        cpu_val += f" · {snap.cpu_temp:.0f}°C" if compact else f" - {snap.cpu_temp:.1f}°C"
    lines.append(kv("", "CPU", cpu_val, color="cpu", value_color="cpu"))

    # Carga CPU
    cpu_bar_s = _fmt_bar_pct(st, snap.cpu_usage_total, 100.0, width=bw)
    lines.append(kv("󰓅", "Load CPU", cpu_bar_s, color="cpu", formatted=True))

    # GPU
    gpu = snap.gpu
    gpu_val = gpu.name
    if gpu.driver:
        gpu_val += f" ({gpu.driver})"
    if gpu.freq_mhz is not None:
        gpu_val += f" @ {gpu.freq_mhz / 1000.0:.1f}GHz" if compact else f" @ {gpu.freq_mhz / 1000.0:.2f} GHz"
    if gpu.temp_c is not None:
        gpu_val += f" · {gpu.temp_c:.0f}°C"
    lines.append(kv("󰾲", "GPU", gpu_val, color="gpu", value_color="gpu"))

    # RAM y Swap
    mem_used_value, mem_total_value = mem_used(snap.mem)
    if compact:
        ram_bar = _fmt_bar_used_total_compact(st, mem_used_value, mem_total_value, width=bw)
    else:
        ram_bar = _fmt_bar_used_total(st, mem_used_value, mem_total_value, width=bw)
    lines.append(kv("", "RAM", ram_bar, color="memory", formatted=True))

    swap_used_value, swap_total_value = swap_used(snap.mem)
    if swap_total_value > 0:
        if compact:
            swap_bar = _fmt_bar_used_total_compact(st, swap_used_value, swap_total_value, width=bw)
        else:
            swap_bar = _fmt_bar_used_total(st, swap_used_value, swap_total_value, width=bw)
        lines.append(kv("󰓡", "Swap", swap_bar, color="swap", formatted=True))
    else:
        lines.append(kv("󰓡", "Swap", "Desactivada", color="swap"))

    # Disco
    shown_disks = [disk for disk in snap.disks if disk.mount == "/"] or snap.disks[:1]
    for disk in shown_disks:
        if compact:
            disk_bar = _fmt_bar_used_total_compact(st, disk.used, disk.total, width=bw)
        else:
            disk_bar = _fmt_bar_used_total(st, disk.used, disk.total, width=bw)
        disk_name = os.path.basename(disk.source) if disk.source else disk.mount
        lines.append(kv("", "Disco", f"{disk_bar} {disk_name}", color="storage", formatted=True))

    # Batería
    battery = snap.battery
    if battery and battery.percent is not None:
        status_map = {
            "Charging": "Cargando",
            "Discharging": "Descargando",
            "Not charging": "Sin cargar",
            "Full": "Llena",
        }
        status = status_map.get(battery.status, battery.status or "Desconocido")
        if compact:
            status = {"Cargando": "Carg", "Descargando": "Desc", "Sin cargar": "Sin c", "Llena": "Full"}.get(status, status)
        percent = battery.percent
        battery_color = "#9ece6a" if percent >= 40 else ("#e0af68" if percent >= 20 else "#f7768e")
        filled = max(0, min(bw, int(round((percent / 100.0) * bw))))
        elapsed = "█" * filled
        remaining = "░" * (bw - filled)
        if st.enabled:
            bar_s = st._fg(battery_color, elapsed) + st._fg("#3b4261", remaining)
            pct_s = st._fg(battery_color, f"({percent:.0f}%)")
        else:
            bar_s = elapsed + remaining
            pct_s = f"({percent:.0f}%)"
        battery_value = f" {bar_s} {status} {pct_s}"
        lines.append(kv("", "Batería", battery_value, color="battery", formatted=True))

    # Procesos, red e idioma
    if snap.processes is not None:
        lines.append(kv("", "Procesos", str(snap.processes), color="process"))

    if bw > 10 and not compact:
        lines.append("")
    # Red e idioma también conservan la misma columna que el resto del panel.
    if snap.local_ip:
        lines.append(kv("󰩟", "Red", snap.local_ip, color="network", value_color="network"))
    if snap.locale:
        lines.append(kv("", "Idioma", snap.locale, color="system"))

    if show_exit_hint:
        if bw > 10 and not compact:
            lines.append("")
        lines.append(st.muted("ESC para salir" if compact else "Presiona ESC para salir"))

    return lines

# -------------------------
# Terminal / image helpers
# -------------------------
# -------------------------
# Terminal / image helpers
# -------------------------

def build_info_lines(
    snap: Snapshot,
    st: Style,
    show_exit_hint: bool = False,
    bar_width: int = 8,
    available_width: int = 120,
    compact: Optional[bool] = None,
) -> List[str]:
    """Panel con las secciones encerradas en cuadros de bordes redondeados."""
    width = max(24, min(available_width, 43))
    inner = width - 4
    blue, violet = "#7aa2f7", "#bb9af7"
    green, amber, red = "#9ece6a", "#e0af68", "#f7768e"
    border, text = "#a9b1d6", "#c0caf5"

    def row(icon: str, label: str, value: str, color: str = blue) -> str:
        return f"{st._fg(color, icon + ' ' + label + ':')} {value}"

    def box(title: str, content: List[str]) -> List[str]:
        head = f"[ {title} ]"
        fill = max(1, width - len(head) - 4)
        out = [st._fg(border, "╭ ") + st._fg_bold(text, head) + " "
               + st._fg(border, "─" * fill + "╮")]
        side = st._fg(border, "│")
        for item in [""] + content:
            for part in _wrap_ansi_with_continuation(item, inner, inner - 2, 2):
                part = _truncate_terminal_text(part, inner)
                pad = " " * max(0, inner - visible_len(part))
                out.append(f"{side} {part}{pad} {side}")
        out.append(st._fg(border, "╰" + "─" * (width - 2) + "╯"))
        return out

    def size(n: float) -> str:
        return human_bytes_si(n).replace(" ", "").rstrip("B")

    def gauge(percent: float, color: str, cells: int = 8) -> str:
        filled = max(0, min(cells, int(round(percent / 100.0 * cells))))
        return ("[" + st._fg(color, "█" * filled)
                + st._fg("#3b4261", "░" * (cells - filled)) + "]")

    def usage(icon: str, label: str, color: str, used: float, total: float) -> str:
        p = pct(used, total)
        level = _pct_color(st, p)
        return (f"{st._fg(color, f'{icon} {label + chr(58):<7}')}{gauge(p, level)} "
                f"{st._fg(level, f'{p:>2.0f}%')} {st.sep('|')} "
                f"{st.value(f'{size(used)} / {size(total)}')}")

    # Sistema
    system: List[str] = []
    if snap.host:
        system.append(row("󰌢", "Equipo", st.value(snap.host)))
    system.append(row("\uf013", "Kernel", st.value(snap.kernel.replace("Linux ", "", 1))))
    system.append("")
    system.append(row("\uf017", "Activo", st.value(_fmt_uptime_compact(snap.uptime_s))))
    shell = snap.shell
    if snap.term:
        shell = f"{shell} ({snap.term})".strip()
    system.append(row("\uf120", "Shell", st.value(shell)))
    system.append("")
    wm = snap.wm.replace(" (Wayland)", "").replace(" (X11)", "")
    if wm:
        system.append(row("\uf2d0", "WM", st.value(wm)))
    if snap.packages:
        pkgs = (snap.packages.replace(" (flatpak-system)", " fp")
                .replace(" (flatpak-user)", " fp-u").replace(" (pacman)", " pac"))
        system.append(row("󰏖", "Paquetes", st.value(pkgs)))
    if snap.displays:
        parsed = []
        for disp in snap.displays:
            m = re.match(r'(\d+x\d+)(?: @ ([0-9.]+)x)?(?: in (\d+)")?, ([0-9.]+) Hz', disp)
            if m:
                res, scale, inches, hz = m.groups()
                short = res + (f"@{scale}x" if scale else "")
                short += f' ({inches}")' if inches else ""
                parsed.append((short, hz))
            else:
                parsed.append((disp, ""))
        rates = {hz for _, hz in parsed}
        if len(rates) == 1 and "" not in rates:
            screens = " • ".join(d for d, _ in parsed) + f" [{rates.pop()}Hz]"
        else:
            screens = " • ".join(f"{d} [{hz}Hz]" if hz else d for d, hz in parsed)
        system.append(row("󰍹", "Pantallas", st.value(screens)))

    # Recursos
    cpu = re.sub(r"\((R|TM)\)|\bCPU\b|\bProcessor\b", "", snap.cpu_model)
    cpu = re.sub(r"^\s*Intel\s+Core\s+", "", cpu)
    cpu = re.sub(r"\s+", " ", cpu).strip()
    if snap.cpu_threads:
        cpu += f" ({snap.cpu_threads}T)"
    freq = avg_freq_mhz(snap.cpu_freqs_khz)
    if freq > 0:
        cpu += f" @ {freq / 1000.0:.1f}GHz"
    if snap.cpu_temp is not None:
        cpu += f" [{snap.cpu_temp:.0f}°C]"
    resources = [
        row("\uf2db", "CPU", st.value(cpu)),
        "  " + st.value(f"(Load: {snap.cpu_usage_total:.0f}%)"),
        "",
    ]

    gpu = snap.gpu.name
    if snap.gpu.driver:
        gpu += f" ({snap.gpu.driver})"
    if snap.gpu.freq_mhz is not None:
        gpu += f" @ {snap.gpu.freq_mhz / 1000.0:.1f}GHz"
    if snap.gpu.temp_c is not None:
        gpu += f" [{snap.gpu.temp_c:.0f}°C]"
    resources += [row("󰾲", "GPU", st.value(gpu), violet), ""]

    resources.append(usage("\uefc5", "RAM", green, *mem_used(snap.mem)))
    swap_u, swap_t = swap_used(snap.mem)
    if swap_t > 0:
        resources.append(usage("󰓡", "Swap", blue, swap_u, swap_t))
    else:
        resources.append(row("󰓡", "Swap", st.value("Desactivada")))
    for disk in [d for d in snap.disks if d.mount == "/"] or snap.disks[:1]:
        name = os.path.basename(disk.source) if disk.source else disk.mount
        resources.append(usage("󰋊", "Disco", amber, disk.used, disk.total))
        resources.append("  " + st.value(f"[{name}]"))
    resources.append("")

    bat = snap.battery
    if bat and bat.percent is not None:
        estado = {"Charging": "Cargando", "Discharging": "Descargando",
                  "Not charging": "Sin cargar", "Full": "Full"}.get(bat.status, bat.status)
        color = green if bat.percent >= 40 else (amber if bat.percent >= 20 else red)
        resources.append(row("\uf240", "Batería",
                             f"{gauge(bat.percent, color, 10)} "
                             f"{st._fg(color, f'{bat.percent:.0f}% {estado}')}", amber))
    last = []
    if snap.processes is not None:
        last.append(row("\uf022", "Procesos", st.value(str(snap.processes))))
    if snap.local_ip:
        net = f"{st._fg(blue, 'Red:')} {st.value(snap.local_ip)}"
        last.append(net)
    if last:
        resources.append(f" {st.sep('•')} ".join(last))
    if snap.locale:
        resources.append(row("\uf1ab", "Idioma", st.value(snap.locale)))

    title = (st._fg_bold("#7dcfff", snap.username or "user") + st.title_at("@")
             + st._fg_bold("#7dcfff", snap.hostname or "host") + st.sep(" |  ")
             + st._fg(blue, "\uf303 ") + st._fg_bold(text, snap.os_name))
    lines = [title, st.sep("─" * width), ""]
    lines += box("SISTEMA", system)
    lines.append("")
    lines += box("RECURSOS", resources)
    if show_exit_hint:
        lines += ["", st.muted("ESC para salir")]

    return [_truncate_terminal_text(line, width) for line in lines]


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


def _sixel_encode_rgba(pixels: bytes, width: int, height: int) -> bytes:
    # Encode RGBA pixels as sixel (6x6x6 color cube).
    def q(v): return min(5, v * 6 // 256)
    def to_idx(r, g, b): return q(r) * 36 + q(g) * 6 + q(b)
    def pal_rgb(idx):
        rq = idx // 36
        gq = (idx % 36) // 6
        bq = idx % 6
        return int(rq * 100 / 5), int(gq * 100 / 5), int(bq * 100 / 5)

    n = width * height
    idxs = [0] * n
    used = set()
    for y in range(height):
        row_off = y * width
        for x in range(width):
            off = (row_off + x) * 4
            r, g, b, a = pixels[off:off + 4]
            if a < 32:
                r, g, b = 0, 0, 0
            i = to_idx(r, g, b)
            idxs[row_off + x] = i
            used.add(i)

    out: List[str] = []
    out.append('\x1bPq')
    out.append(f'"1;1;{width};{height}')
    for i in sorted(used):
        rr, gg, bb = pal_rgb(i)
        out.append(f'#{i};2;{rr};{gg};{bb}')

    for band_y in range(0, height, 6):
        if band_y > 0:
            out.append('-')
        first = True
        band_colors = set()
        for dy in range(6):
            y = band_y + dy
            if y >= height:
                break
            row_off = y * width
            for x in range(width):
                band_colors.add(idxs[row_off + x])
        for color in sorted(band_colors):
            bits = bytearray(width)
            any_set = False
            for dy in range(6):
                y = band_y + dy
                if y >= height:
                    break
                mask = 1 << dy
                row_off = y * width
                for x in range(width):
                    if idxs[row_off + x] == color:
                        bits[x] |= mask
                        any_set = True
            if not any_set:
                continue
            if not first:
                out.append('$')
            out.append(f'#{color}')
            i = 0
            while i < width:
                v = bits[i]
                j = i + 1
                while j < width and bits[j] == v and (j - i) < 255:
                    j += 1
                count = j - i
                ch = chr(63 + v)
                if count > 3:
                    out.append(f'!{count}{ch}')
                elif count == 3:
                    out.append(ch * 3)
                elif count == 2:
                    out.append(ch * 2)
                else:
                    out.append(ch)
                i = j
            first = False
    out.append('\x1b\\')
    return ''.join(out).encode('ascii', errors='ignore')


def render_kitty_raw(path: str, cols: int, rows: int) -> Optional[bytes]:
    """Render image via kitty graphics protocol (raw RGBA chunks)."""
    if not path or not os.path.exists(path):
        return None
    try:
        import base64
        # get RGBA pixels via ffmpeg at target pixel size
        cw, ch = cell_pixel_size()
        px_w = max(32, cols * cw)
        px_h = max(32, rows * ch)
        cmd = [
            'ffmpeg', '-v', 'error', '-i', path,
            '-vf', f'scale={px_w}:{px_h}:flags=lanczos',
            '-frames:v', '1',
            '-f', 'rawvideo', '-pix_fmt', 'rgba', '-'
        ]
        r = subprocess.run(cmd, capture_output=True, timeout=10)
        if r.returncode != 0 or not r.stdout:
            return None
        raw = r.stdout[:px_w * px_h * 4]
        b64 = base64.standard_b64encode(raw).decode('ascii')
        # chunked kitty transmission (a=T transmit+display, f=32 RGBA, t=d direct)
        out = []
        chunk_size = 4096
        pos = 0
        first = True
        while pos < len(b64):
            chunk = b64[pos:pos+chunk_size]
            pos += chunk_size
            m = 1 if pos < len(b64) else 0
            if first:
                out.append(f"\033_Ga=T,f=32,s={px_w},v={px_h},c={cols},r={rows},C=1,t=d,m={m};{chunk}\033\\")
                first = False
            else:
                out.append(f"\033_Gm={m};{chunk}\033\\")
        if not out:
            return None
        return "".join(out).encode('ascii')
    except Exception:
        return None


def _kitty_supported() -> bool:
    return bool(
        os.environ.get("KITTY_WINDOW_ID")
        or os.environ.get("KONSOLE_VERSION")
        or os.environ.get("WEZTERM_EXECUTABLE")
        or os.environ.get("GHOSTTY_RESOURCES_DIR")
        or os.environ.get("TERM") == "xterm-kitty"
    )


def render_kitty(path: str, cols: int, rows: int) -> Optional[bytes]:
    """Render image via kitty graphics protocol (best quality, original)."""
    if not path or not os.path.exists(path):
        return None
    place = f"--place={cols}x{rows}@0x0"
    # Prefer kitten icat when available
    cmds = [
        ["kitten", "icat", "--transfer-mode=file", "--align=left", place, "--scale-up", path],
        ["kitty", "+kitten", "icat", "--transfer-mode=file", "--align=left", place, "--scale-up", path],
    ]
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=10)
            if r.returncode == 0 and r.stdout:
                return r.stdout
        except Exception:
            continue
    # Raw protocol when terminal is known to support kitty graphics
    if _kitty_supported():
        raw = render_kitty_raw(path, cols, rows)
        if raw:
            return raw
    return None


def render_sixel(path: str, pixel_width: int, pixel_height: int) -> Optional[bytes]:
    # Render image as sixel bytes using ffmpeg + built-in encoder.
    if not path or not os.path.exists(path):
        return None
    # decode & scale with ffmpeg to raw RGBA
    cmd = [
        'ffmpeg', '-v', 'error', '-i', path,
        '-vf', f'scale={pixel_width}:{pixel_height}:flags=lanczos',
        '-frames:v', '1',
        '-f', 'rawvideo', '-pix_fmt', 'rgba', '-'
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=10)
        if r.returncode != 0 or not r.stdout:
            return None
        expected = pixel_width * pixel_height * 4
        if len(r.stdout) < expected:
            return None
        return _sixel_encode_rgba(r.stdout[:expected], pixel_width, pixel_height)
    except Exception:
        return None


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


def _char_width(ch: str) -> int:
    o = ord(ch)
    if o < 32 or (0x7F <= o < 0xA0):
        return 0
    if unicodedata.combining(ch):
        return 0
    # Los iconos Nerd Font del area privada Unicode ocupan normalmente
    # una celda en Kitty y en la mayoria de emuladores modernos. Contarlos
    # como dos provoca que cada etiqueta calcule mal su columna de valores.
    # Los caracteres realmente anchos (CJK, etc.) se detectan debajo.
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def visible_len(s: str) -> int:
    return sum(_char_width(ch) for ch in strip_ansi(s))


def wrap_ansi(s: str, max_w: int) -> list[str]:
    """Wrap string to max visible width, preserving ANSI escape codes.
    Prefers word breaks when possible."""
    if max_w <= 0:
        return [s]
    if visible_len(s) <= max_w:
        return [s]

    out: list[str] = []
    cur: list[str] = []
    vis = 0
    active_sgr = ""
    i = 0
    while i < len(s):
        if s[i] == "\x1b" and i + 1 < len(s) and s[i + 1] == "[":
            j = i + 2
            while j < len(s) and not s[j].isalpha():
                j += 1
            if j < len(s):
                j += 1
            code = s[i:j]
            cur.append(code)
            if code.endswith("m"):
                active_sgr = "" if code == "\033[0m" else code
            i = j
            continue

        ch = s[i]
        ch_w = _char_width(ch)
        if vis + ch_w > max_w and vis > 0:
            break_idx = None
            for k in range(len(cur) - 1, -1, -1):
                item = cur[k]
                if len(item) == 1 and item == " ":
                    break_idx = k
                    break
            if break_idx is not None:
                left = cur[:break_idx]
                right = cur[break_idx + 1:]
                while right and right[0] == " ":
                    right.pop(0)
                sgr = ""
                for item in left:
                    if item.startswith("\x1b[") and item.endswith("m"):
                        sgr = "" if item == "\033[0m" else item
                if sgr:
                    left.append("\033[0m")
                out.append("".join(left))
                cur = []
                active_sgr = sgr
                if active_sgr:
                    cur.append(active_sgr)
                cur.extend(right)
                vis = 0
                for item in right:
                    if item.startswith("\x1b["):
                        continue
                    vis += _char_width(item) if len(item) == 1 else visible_len(item)
                continue
            else:
                if active_sgr:
                    cur.append("\033[0m")
                out.append("".join(cur))
                cur = []
                if active_sgr:
                    cur.append(active_sgr)
                vis = 0
                continue

        cur.append(ch)
        vis += ch_w
        i += 1

    if cur:
        out.append("".join(cur))
    return out or [""]


def fit_info_lines(lines: List[str], max_width: int) -> List[str]:
    """Wrap info lines so no line exceeds max visible width.

    Continuation lines are indented to align under the value column when a
    '>' separator is present.
    """
    if max_width <= 0:
        return list(lines)
    out: List[str] = []
    for line in lines:
        if visible_len(line) <= max_width:
            out.append(line)
            continue
        plain = strip_ansi(line)
        sep_idx = plain.find("›")
        if sep_idx >= 0:
            # align continuation under the value column (after "› ")
            cont_indent = visible_len(plain[: sep_idx + 2])
        else:
            cont_indent = 2
        # No reducir la sangría a dos espacios: eso desalineaba las líneas
        # continuadas precisamente en terminales estrechas.
        cont_indent = min(cont_indent, max(0, max_width - 1))
        rest_width = max(1, max_width - cont_indent)
        first_width = max_width
        wrapped = _wrap_ansi_with_continuation(line, first_width, rest_width, cont_indent)
        for index, wrapped_line in enumerate(wrapped):
            if index > 0 and sep_idx >= 0:
                # Normalizar la sangría después de cada salto. El algoritmo
                # de ajuste puede conservar un espacio del punto de corte;
                # se elimina para que todas las continuaciones comiencen
                # exactamente en la columna del valor.
                wrapped_line = (" " * cont_indent) + wrapped_line.lstrip(" ")
            out.append(_truncate_terminal_text(wrapped_line, max_width))
    # Seguridad: recortar cualquier exceso sin volver a envolver la línea,
    # porque un segundo ajuste podría alterar la columna de continuación.
    return [_truncate_terminal_text(line, max_width) for line in out]


def _wrap_ansi_with_continuation(s: str, first_width: int, rest_width: int, indent: int) -> List[str]:
    """Wrap ANSI string: first line gets first_width, rest get rest_width with indent spaces.
    Prefers breaking at spaces (no mid-word splits) when possible."""
    out: List[str] = []
    cur: list[str] = []
    vis = 0
    active_sgr = ""
    limit = first_width
    i = 0
    while i < len(s):
        if s[i] == "\x1b" and i + 1 < len(s) and s[i + 1] == "[":
            j = i + 2
            while j < len(s) and not s[j].isalpha():
                j += 1
            if j < len(s):
                j += 1
            code = s[i:j]
            cur.append(code)
            if code.endswith("m"):
                active_sgr = "" if code == "\033[0m" else code
            i = j
            continue

        ch = s[i]
        ch_w = _char_width(ch)
        if vis + ch_w > limit and vis > 0:
            # Prefer word break: find last space in cur
            break_idx = None
            for k in range(len(cur) - 1, -1, -1):
                item = cur[k]
                if len(item) == 1 and item == " ":
                    break_idx = k
                    break
            if break_idx is not None:
                left = cur[:break_idx]
                right = cur[break_idx + 1:]  # skip space
                while right and right[0] == " ":
                    right.pop(0)
                # recompute active_sgr at break
                sgr = ""
                for item in left:
                    if item.startswith("\x1b[") and item.endswith("m"):
                        sgr = "" if item == "\033[0m" else item
                if sgr:
                    left.append("\033[0m")
                out.append("".join(left))
                # new line with indent + sgr + remainder
                cur = []
                if indent > 0:
                    cur.append(" " * indent)
                active_sgr = sgr
                if active_sgr:
                    cur.append(active_sgr)
                cur.extend(right)
                # recompute vis of remainder
                vis = 0
                for item in right:
                    if item.startswith("\x1b["):
                        continue
                    vis += _char_width(item) if len(item) == 1 else visible_len(item)
                limit = rest_width
                # don't consume current char yet; re-check it against new line
                continue
            else:
                # no space to break on: hard break
                if active_sgr:
                    cur.append("\033[0m")
                out.append("".join(cur))
                cur = []
                if indent > 0:
                    cur.append(" " * indent)
                if active_sgr:
                    cur.append(active_sgr)
                vis = 0
                limit = rest_width
                continue

        cur.append(ch)
        vis += ch_w
        i += 1

    if cur:
        out.append("".join(cur))
    return out or [""]

def compose_frame(info_lines: List[str], st: Style) -> List[str]:
    return list(info_lines)


def render_snapshot_lines(snap: Snapshot, st: Style, width: int = 0) -> List[str]:
    return build_info_lines(snap, st)


# -------------------------
# Main
# -------------------------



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


def run_live(interval: float, once: bool, no_color: bool, image_path: str, image_protocol: str = "auto") -> int:
    color = _supports_color() and not no_color
    st = Style(enabled=color)

    def _build_info(
        snap: Snapshot,
        available_width: int,
        show_exit_hint: bool = False,
        compact: Optional[bool] = None,
    ) -> List[str]:
        width = max(10, available_width)
        if compact is None:
            compact = get_term_size()[0] <= 34 or width <= 78
        return build_info_lines(
            snap,
            st,
            show_exit_hint=show_exit_hint,
            bar_width=_bar_width_for(width),
            available_width=width,
            compact=compact,
        )

    # initial CPU stat sample
    prev_stat = read_cpu_stat()
    time.sleep(0.1 if once else min(0.15, interval))

    if once:
        snap, _cur = collect_snapshot(prev_stat)
        cols_now = get_term_size()[1]
        available = max(10, cols_now - 2)
        for line in fit_info_lines(_build_info(snap, available), available):
            print(line)
        return 0

    if not sys.stdout.isatty():
        # non-tty fallback
        while True:
            snap, cur_stat = collect_snapshot(prev_stat)
            prev_stat = cur_stat
            cols_now = get_term_size()[1]
            available = max(10, cols_now - 2)
            for line in fit_info_lines(_build_info(snap, available), available):
                print(line)
            print("---")
            time.sleep(interval)

    # Live TTY mode: raw ANSI, image once, update only values
    fd = sys.stdin.fileno()
    old_term = _enter_cbreak(fd)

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
    sixel_data: Optional[bytes] = None
    img_cols_span = 0
    img_rows_span = 0
    info_col = 2
    info_row_start = 1
    force_stacked = False
    last_rows, last_cols = 0, 0

    try:
        while not stop["flag"]:
            rows_now, cols_now, _, _ = get_term_size()
            if last_rows and (rows_now, cols_now) != (last_rows, last_cols):
                # Responsive redraw on terminal resize
                first = True
                prev_info = []
                img_cols_span = 0
                img_rows_span = 0
                info_col = 2
                info_row_start = 1
                force_stacked = False
                # clear text and kitty graphics
                sys.stdout.write("\033[2J\033[H\033_Ga=d,d=A\033\\")
                sys.stdout.flush()
            last_rows, last_cols = rows_now, cols_now

            snap, cur_stat = collect_snapshot(prev_stat)
            prev_stat = cur_stat
            # Mantener el mismo ancho de panel durante todo el ciclo de vida
            # del renderizado. Antes, el primer frame se construía con el ancho
            # reservado junto a la imagen y los siguientes con el ancho total;
            # fit_info_lines() terminaba creando filas distintas y dejaba
            # encabezados antiguos visibles.
            if first:
                available = max(10, cols_now - 2)
            else:
                # Mantener la distribución elegida en el primer frame.
                # No reconstruir automáticamente el panel tras el primer
                # refresco: ese segundo renderizado provocaba que el título
                # y las primeras filas aparecieran duplicados al inicio.
                # La distribución solo se recalcula cuando cambia el tamaño
                # de la terminal (caso gestionado arriba).
                available = max(10, cols_now - info_col - 2)

            # La información viva siempre se genera con el ancho real que
            # ocupará. Así compact/normal y el número de filas no alternan
            # entre el primer frame y las actualizaciones posteriores.
            info = _build_info(snap, available, show_exit_hint=True)
            _provisional_avail = max(10, cols_now - 2)
            image_reference_rows = len(_build_info_lines_original(
                snap,
                st,
                show_exit_hint=True,
                bar_width=_bar_width_for(_provisional_avail),
                available_width=_provisional_avail,
                compact=False,
            ))
            if not first:
                info = fit_info_lines(info, available)

            if first:
                # Size image to match the full info height
                # If terminal is too narrow for side-by-side, skip image (responsive)
                if image_path and cols_now >= 58 and not force_stacked:
                    rows_now, cols_now, _xp, _yp = get_term_size()
                    aspect = image_aspect(image_path) or (700 / 1358)  # width/height
                    cw, ch = cell_pixel_size()
                    img_rows_target = max(6, image_reference_rows)
                    max_rows_avail = max(6, rows_now - 2)
                    img_rows_target = min(img_rows_target, max_rows_avail)
                    # compute cols from aspect using cell ratio
                    img_cols_target = max(10, int(img_rows_target * aspect * (ch / max(1, cw))))
                    # Responsive: reserve enough width for info so it doesn't get cut.
                    min_info_width = 52 if cols_now >= 110 else (44 if cols_now >= 90 else (34 if cols_now >= 72 else 26))
                    max_img_cols = max(8, cols_now - min_info_width - 4)
                    if img_cols_target > max_img_cols:
                        img_cols_target = max_img_cols
                        img_rows_target = max(6, int(img_cols_target / max(0.01, aspect) * (cw / max(1, ch))))

                    image_payload: Optional[bytes] = None
                    image_mode = ""
                    proto = image_protocol

                    def _try_kitty():
                        p = render_kitty(image_path, img_cols_target, img_rows_target)
                        if p:
                            return p, "kitty", img_cols_target, img_rows_target
                        # force raw kitty when explicitly requested
                        if proto == "kitty":
                            p = render_kitty_raw(image_path, img_cols_target, img_rows_target)
                            if p:
                                return p, "kitty", img_cols_target, img_rows_target
                        return None, "", 0, 0

                    def _try_sixel():
                        img_height_px = max(32, img_rows_target * ch)
                        img_width_px = max(32, int(img_height_px * aspect))
                        p = render_sixel(image_path, img_width_px, img_height_px)
                        if p:
                            sc, sr = sixel_cell_span(img_width_px, img_height_px)
                            return p, "sixel", sc, sr
                        return None, "", 0, 0

                    if proto == "kitty":
                        image_payload, image_mode, img_cols_span, img_rows_span = _try_kitty()
                    elif proto == "sixel":
                        image_payload, image_mode, img_cols_span, img_rows_span = _try_sixel()
                    else:
                        # auto: Kitty graphics primero y Sixel como alternativa nativa.
                        image_payload, image_mode, img_cols_span, img_rows_span = _try_kitty()
                        if not image_payload:
                            image_payload, image_mode, img_cols_span, img_rows_span = _try_sixel()

                    if image_payload:
                        info_col = img_cols_span + 4
                    else:
                        # La imagen nunca se reemplaza por bloques Unicode pixelados.
                        img_cols_span = 0
                        img_rows_span = 0
                        info_col = 2

                    if first and image_payload:
                        available = max(10, cols_now - info_col - 2)
                        info = fit_info_lines(_build_info(snap, available, show_exit_hint=True), available)
                        out: List[str] = ["\033[?2026h", "\033[1;1H"]
                        sys.stdout.write("".join(out))
                        sys.stdout.flush()
                        try:
                            sys.stdout.buffer.write(image_payload)
                            sys.stdout.buffer.flush()
                        except Exception:
                            sys.stdout.write(image_payload.decode('ascii', errors='ignore'))
                            sys.stdout.flush()
                        # Continuar la misma transacción sincronizada; no
                        # volver a activar DECSET 2026 dentro del mismo frame.
                        out = []
                        for i, line in enumerate(info):
                            row = i + 1
                            clear_col = 1 if info_col <= 2 else info_col
                            out.append(f"\033[{row};{clear_col}H\033[K")
                            out.append(line)
                        total_rows = max(len(info), img_rows_span)
                        for i in range(len(info), total_rows):
                            clear_col = 1 if info_col <= 2 else info_col
                            out.append(f"\033[{i+1};{clear_col}H\033[K")
                        out.append(f"\033[{max(len(info), img_rows_span) + 1};1H")
                        out.append("\033[?2026l")
                        sys.stdout.write("".join(out))
                        sys.stdout.flush()
                        first = False
                        prev_info = list(info)
                    elif first and not image_payload:
                        # no image, just draw info
                        available = max(10, cols_now - info_col - 2)
                        info = fit_info_lines(_build_info(snap, available, show_exit_hint=True), available)
                        out: List[str] = []
                        out.append("\033[?2026h")
                        for i, line in enumerate(info):
                            row = i + 1
                            clear_col = 1 if info_col <= 2 else info_col
                            out.append(f"\033[{row};{clear_col}H\033[K")
                            out.append(line)
                        out.append("\033[?2026l")
                        sys.stdout.write("".join(out))
                        sys.stdout.flush()
                        first = False
                        prev_info = list(info)
                else:
                    # En terminales demasiado estrechas se prioriza el texto sin rasterizar la imagen.
                    img_cols_span = 0
                    img_rows_span = 0
                    info_col = 2
                    info_row_start = 1
                    available = max(10, cols_now - 4)
                    info = fit_info_lines(_build_info(snap, available, show_exit_hint=True), available)
                    out: List[str] = ["\033[?2026h"]
                    for i, line in enumerate(info):
                        out.append(f"\033[{i+1};1H\033[K")
                        out.append(line)
                    total_rows = max(len(info), len(prev_info))
                    for i in range(len(info), total_rows):
                        out.append(f"\033[{i+1};1H\033[K")
                    out.append(f"\033[{max(len(info), 1) + 1};1H")
                    out.append("\033[?2026l")
                    sys.stdout.write("".join(out))
                    sys.stdout.flush()
                    first = False
                    prev_info = list(info)
                    force_stacked = False
            else:
                # Update only changed info lines (values/graphs only) - never touch image
                out: List[str] = []
                max_lines = max(len(info), len(prev_info))
                for i in range(max_lines):
                    new_line = info[i] if i < len(info) else ""
                    old_line = prev_info[i] if i < len(prev_info) else None
                    if new_line == old_line:
                        continue
                    row = info_row_start + i
                    clear_col = 1 if info_col <= 2 else info_col
                    out.append(f"\033[{row};{clear_col}H\033[K")
                    out.append(new_line)
                if out:
                    out.insert(0, "\033[?2026h")
                    out.append(f"\033[{info_row_start + max(len(info), 1) - 1 + 1};1H")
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
        final_row = (info_row_start - 1) + max(len(prev_info), 1) + 2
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
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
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
    p.add_argument("--protocol", choices=["auto", "kitty", "sixel"], default="auto",
                   help="Image protocol (default: auto)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    interval = args.interval
    if interval < 0.2:
        interval = 0.2
    image = "" if args.no_image else args.image
    return run_live(interval=interval, once=args.once, no_color=args.no_color, image_path=image, image_protocol=args.protocol)


if __name__ == "__main__":
    raise SystemExit(main())
