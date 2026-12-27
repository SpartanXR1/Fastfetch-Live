import importlib.util
import io
import os
import sys
import types
from pathlib import Path

# Load module from project root
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fflive", ROOT / "fflive.py")
fflive = importlib.util.module_from_spec(spec)
sys.modules["fflive"] = fflive
spec.loader.exec_module(fflive)


def test_human_bytes_binary():
    assert fflive.human_bytes(0) == "0 B"
    assert fflive.human_bytes(1023) == "1023 B"
    assert fflive.human_bytes(1024) == "1.0 KiB"
    assert fflive.human_bytes(1536) == "1.5 KiB"
    assert fflive.human_bytes(1024**3) == "1.0 GiB"


def test_bar_basic():
    b = fflive.bar(50, 100, width=10)
    assert fflive.strip_ansi(b)
    # 50% of 10 = 5 filled
    plain = fflive.strip_ansi(b)
    assert len(plain) == 10
    assert plain.count("█") == 5
    assert plain.count("░") == 5


def test_bar_clamps():
    assert fflive.strip_ansi(fflive.bar(-5, 100, width=10)).count("█") == 0
    assert fflive.strip_ansi(fflive.bar(200, 100, width=10)).count("░") == 0
    assert fflive.strip_ansi(fflive.bar(50, 0, width=10)).count("█") == 0


def test_parse_meminfo():
    sample = """MemTotal:        8025692 kB
MemFree:          663500 kB
MemAvailable:    2091248 kB
Buffers:              24 kB
Cached:          2567004 kB
SwapCached:         1912 kB
SwapTotal:       8025084 kB
SwapFree:        8000000 kB
"""
    m = fflive.parse_meminfo(sample)
    assert m["MemTotal"] == 8025692 * 1024
    assert m["MemAvailable"] == 2091248 * 1024
    assert m["SwapTotal"] == 8025084 * 1024
    assert m["SwapFree"] == 8000000 * 1024


def test_mem_used():
    m = {"MemTotal": 8000, "MemAvailable": 2000, "SwapTotal": 4000, "SwapFree": 1000}
    used, total = fflive.mem_used(m)
    assert used == 6000
    assert total == 8000


def test_swap_used():
    m = {"MemTotal": 8000, "MemAvailable": 2000, "SwapTotal": 4000, "SwapFree": 1000}
    used, total = fflive.swap_used(m)
    assert used == 3000
    assert total == 4000


def test_parse_cpu_freq_khz():
    # average of given freqs
    freqs = [2400000, 2600000, 2500000, 2500000]
    assert fflive.avg_freq_mhz(freqs) == 2500.0


def test_format_freq():
    assert fflive.format_freq_mhz(2893.2) == "2893 MHz"
    assert fflive.format_freq_mhz(950.0) == "950 MHz"


def test_pct():
    assert fflive.pct(50, 100) == 50.0
    assert fflive.pct(1, 0) == 0.0


def test_render_snapshot_lines_returns_list():
    snap = fflive.Snapshot(
        hostname="h", username="u", os_name="Arch Linux", os_arch="x86_64", kernel="Linux 6.0", host="80JK (Flex 3-1470)",
        uptime_s=120, cpu_model="Intel(R) Core(TM) i7-5500U", cpu_cores=2, cpu_threads=4,
        cpu_freqs_khz=[2400000, 2500000], cpu_freq_min_mhz=500.0, cpu_freq_max_mhz=3000.0,
        cpu_usage_total=10.0, cpu_usage_per_core=[10.0, 20.0],
        loadavg=(0.1, 0.2, 0.3),
        mem={"MemTotal": 8*1024**3, "MemAvailable": 4*1024**3, "SwapTotal": 2*1024**3, "SwapFree": 2*1024**3},
        gpu=fflive.GpuInfo(name="HD Graphics 5500", driver="i915", freq_mhz=950, freq_max_mhz=950, mem_label="Compartida con RAM"),
        disks=[fflive.DiskUsage(mount="/", fstype="btrfs", total=100, used=40, free=60, source="/dev/sda2")],
        shell="zsh 5.9", term="konsole", wm="niri 26.04 (Wayland)",
        packages="867 (pacman)", local_ip="192.168.0.9/24", locale="es_HN.UTF-8",
        displays=["1920x1080 @ 60 Hz [Built-in]"], cpu_temp=50.0,
        battery=fflive.BatteryInfo(percent=85, status="Discharging"),
    )
    lines = fflive.render_snapshot_lines(snap, fflive.Style(enabled=False))
    assert isinstance(lines, list)
    assert len(lines) > 5
    joined = "\n".join(lines)
    # fastfetch-like labels/info
    assert "Sistema" in joined
    assert "Equipo" in joined
    assert "Kernel" in joined
    assert "Activo" in joined
    assert "CPU" in joined
    assert "Carga CPU" in joined
    assert "RAM" in joined
    assert "Swap" in joined
    assert "Disco /" in joined
    assert "Red" in joined
    assert "Idioma" in joined
    assert "Recursos" in joined
    assert "█" in joined or "░" in joined
    assert "u@h" in joined
    assert "Batería" in joined


def test_wrap_ansi_no_ansi():
    lines = fflive.wrap_ansi("abcdefghij", 4)
    assert lines == ["abcd", "efgh", "ij"]


def test_wrap_ansi_keeps_all_text():
    s = "A" * 20
    lines = fflive.wrap_ansi(s, 6)
    assert "".join(fflive.strip_ansi(x) for x in lines) == s
    assert len(lines) == 4


def test_wrap_ansi_with_ansi():
    s = "\033[31mhello world\033[0m"
    lines = fflive.wrap_ansi(s, 5)
    assert "".join(fflive.strip_ansi(x) for x in lines) == "hello world"
    assert len(lines) == 3


def test_wrap_ansi_short_unchanged():
    s = "hi"
    assert fflive.wrap_ansi(s, 10) == ["hi"]


def test_fit_info_lines_wraps_long_line():
    lines = ["short", "A" * 30, "ok"]
    out = fflive.fit_info_lines(lines, max_width=10)
    assert out[0] == "short"
    assert out[-1] == "ok"
    # long line was wrapped, no info lost
    assert "".join(fflive.strip_ansi(x) for x in out[1:-1]) == "A" * 30
    assert all(fflive.visible_len(x) <= 10 for x in out)
