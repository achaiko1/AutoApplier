"""GPU / VRAM (nvidia-smi), system RAM and CPU, sampled at most every 10 seconds. Every probe is optional:
missing tools just leave a field empty."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from typing import Optional

_lock = threading.Lock()
_cache: tuple[float, dict] = (0.0, {})
_cpu_prev: Optional[tuple[float, float]] = None  # (idle, total)


def _gpu() -> dict:
    exe = shutil.which("nvidia-smi")
    if not exe and os.name == "nt":
        cand = os.path.expandvars(r"%SystemRoot%\System32\nvidia-smi.exe")
        exe = cand if os.path.isfile(cand) else None
    if not exe:
        return {}
    try:
        cp = subprocess.run([exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        parts = [x.strip() for x in cp.stdout.strip().splitlines()[0].split(",")]
        num = lambda x: float(x) if x.replace(".", "", 1).isdigit() else None
        used, total = num(parts[2]), num(parts[3])
        return {"gpu_name": parts[0], "gpu_util_pct": num(parts[1]), "vram_used_mib": used, "vram_total_mib": total,
                "vram_free_mib": round(total - used, 0) if used is not None and total else None,
                "gpu_temp_c": num(parts[4]), "gpu_power_w": num(parts[5]) if len(parts) > 5 else None}
    except Exception:
        return {}


def _ram_cpu() -> dict:
    global _cpu_prev
    try:
        import psutil  # type: ignore
        vm = psutil.virtual_memory()
        return {"ram_used_pct": vm.percent, "ram_total_gib": round(vm.total / 2**30, 1),
                "cpu_pct": psutil.cpu_percent(interval=None)}
    except Exception:
        pass
    out: dict = {}
    if os.name == "nt":
        try:
            import ctypes

            class MEM(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MEM()
            m.dwLength = ctypes.sizeof(MEM)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            out = {"ram_used_pct": float(m.dwMemoryLoad), "ram_total_gib": round(m.ullTotalPhys / 2**30, 1)}
            ft = [ctypes.c_ulonglong() for _ in range(3)]
            if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(x) for x in ft)):
                idle, kernel, user = (x.value for x in ft)
                total = kernel + user  # kernel time includes idle time
                if _cpu_prev and total > _cpu_prev[1]:
                    out["cpu_pct"] = round(100 * (1 - (idle - _cpu_prev[0]) / (total - _cpu_prev[1])), 1)
                _cpu_prev = (idle, total)
        except Exception:
            pass
        return out
    try:
        info = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0])
        out = {"ram_used_pct": round(100 * (1 - info["MemAvailable"] / info["MemTotal"]), 1),
               "ram_total_gib": round(info["MemTotal"] / 2**20, 1)}
        with open("/proc/stat") as fh:
            vals = [int(x) for x in fh.readline().split()[1:]]
        idle, total = vals[3] + vals[4], sum(vals)
        if _cpu_prev and total > _cpu_prev[1]:
            out["cpu_pct"] = round(100 * (1 - (idle - _cpu_prev[0]) / (total - _cpu_prev[1])), 1)
        _cpu_prev = (idle, total)
    except Exception:
        pass
    return out


def snapshot(max_age: float = 10.0) -> dict:
    global _cache
    with _lock:
        at, data = _cache
        if time.monotonic() - at < max_age and data:
            return data
        data = _gpu() | _ram_cpu()
        _cache = (time.monotonic(), data)
        return data
