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
    assert "█" in b
    assert "░" in b
    # 50% of 10 = 5 filled
    assert b.count("█") == 5
    assert b.count("░") == 5


def test_bar_clamps():
    assert fflive.bar(-5, 100, width=10).count("█") == 0
    assert fflive.bar(200, 100, width=10).count("░") == 0
    assert fflive.bar(50, 0, width=10).count("█") == 0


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
