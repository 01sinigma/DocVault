"""Hardware profiler, VRAM-aware compute planner, and runtime resource guardrails."""

from __future__ import annotations

import ctypes
import gc
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_VALID_PROFILES = ("auto", "max", "balanced", "eco")
_VALID_DEVICES = ("auto", "cpu", "gpu")
_GPU_PROVIDER_PRIORITY = ("CUDAExecutionProvider", "ROCMExecutionProvider", "DmlExecutionProvider")
_VIRTUAL_GPU_MARKERS = (
    "microsoft basic",
    "microsoft remote",
    "virtualbox",
    "vmware",
    "hyper-v",
    "paravirtual",
    "qxl",
    "llvmpipe",
    "software",
    "citrix",
    "vnc",
)
_OOM_MARKERS = (
    "out of memory",
    "bfcarena",
    "cuda_error_out_of_memory",
    "cuda error",
    "cublas",
    "cudnn",
    "directml",
    "dml",
    "rocm",
    "hip error",
    "failed to allocate",
    "not enough memory",
    "bad_alloc",
    "available memory",
    "memory allocation",
)


@dataclass(frozen=True)
class HardwareProfile:
    os_name: str
    arch: str
    is_mac: bool
    is_apple_silicon: bool
    logical_cores: int
    physical_cores: int
    total_ram_mb: int
    available_ram_mb: int
    ort_providers: tuple[str, ...]
    gpu_detected: bool
    gpu_vendor: str
    gpu_name: str
    gpu_count: int
    vram_total_mb: int
    vram_free_mb: int
    gpu_runtime_available: bool
    gpu_provider: str
    gpu_detected_without_runtime: bool
    vram_tier: str
    gpu_device_id: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ort_providers"] = list(self.ort_providers)
        return data


@dataclass(frozen=True)
class LiveTelemetry:
    total_ram_mb: int
    available_ram_mb: int
    cpu_load_ratio: float
    on_battery: bool
    low_power_mode: bool
    vram_free_mb: int
    pressure_level: str
    sampled_at: float


@dataclass(frozen=True)
class ComputePlan:
    profile: str
    requested_device: str
    active_device: str
    vram_tier: str
    onnx_providers: list[Any]
    onnx_provider_name: str
    onnx_threads: int
    ingest_workers: int
    ocr_pool_size: int
    ocr_workers: int
    embed_batch_size: int
    rerank_batch_size: int
    embed_concurrency: int
    reranker_on_gpu: bool
    ner_on_gpu: bool
    vram_limit_ratio: float
    vram_limit_mb: int
    min_free_ram_mb: int
    large_file_mb: int
    large_file_concurrency: int
    parse_timeout_sec: float
    gpu_oom_fallback: bool
    batch_cooldown_ms: int
    reserve_cores: int
    budget_cores: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def provider_head(providers: list[Any]) -> str:
    if not providers:
        return "CPUExecutionProvider"
    first = providers[0]
    return str(first[0] if isinstance(first, (tuple, list)) else first)


def effective_onnx_providers(
    providers: list[Any],
    *,
    gpu_oom_fallback: bool = True,
    guard: ResourceGuard | None = None,
) -> list[Any]:
    if provider_head(providers) == "CPUExecutionProvider":
        return ["CPUExecutionProvider"]
    rg = guard if guard is not None else get_resource_guard()
    if gpu_oom_fallback and not rg.is_gpu_allowed():
        return ["CPUExecutionProvider"]
    return list(providers)


def _run_cmd_text(cmd: list[str], *, timeout: float = 3.0) -> str:
    if not cmd:
        return ""
    try:
        run_cmd = list(cmd)
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            exe = str(run_cmd[0])
            if exe and "\\" not in exe and "/" not in exe:
                ps_resolved = ""
                if exe.lower() in {"powershell", "powershell.exe"}:
                    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
                    ps_path = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
                    if ps_path.is_file():
                        ps_resolved = str(ps_path)
                if ps_resolved:
                    run_cmd[0] = ps_resolved
                else:
                    resolved_raw = shutil.which(exe)
                    if not resolved_raw:
                        return ""
                    resolved = Path(resolved_raw).resolve()
                    cwd_resolved = Path.cwd().resolve()
                    if resolved.parent == cwd_resolved or resolved.is_relative_to(cwd_resolved):
                        return ""
                    run_cmd[0] = str(resolved)
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            run_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **kwargs,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def _apply_linux_cpu_quota(logical: int) -> int:
    capped = max(1, int(logical or 1))
    if hasattr(os, "sched_getaffinity"):
        try:
            aff = len(os.sched_getaffinity(0))
            if aff > 0:
                capped = min(capped, aff)
        except OSError:
            pass
    v2_max = Path("/sys/fs/cgroup/cpu.max")
    if v2_max.is_file():
        try:
            parts = v2_max.read_text(encoding="utf-8", errors="ignore").strip().split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                quota = int(parts[0])
                period = int(parts[1])
                if quota > 0 and period > 0:
                    capped = min(capped, max(1, math.ceil(quota / period)))
            return capped
        except OSError:
            pass
    v1_quota = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    v1_period = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if v1_quota.is_file() and v1_period.is_file():
        try:
            quota = int(v1_quota.read_text(encoding="utf-8", errors="ignore").strip())
            period = int(v1_period.read_text(encoding="utf-8", errors="ignore").strip())
            if quota > 0 and period > 0:
                capped = min(capped, max(1, math.ceil(quota / period)))
        except (OSError, ValueError):
            pass
    return capped


def _clamp_linux_cgroup_memory_mb(total_mb: int, avail_mb: int) -> tuple[int, int]:
    if platform.system().lower() != "linux":
        return total_mb, avail_mb
    host_total_bytes = max(1, int(total_mb)) * 1024 * 1024
    for max_path, cur_path in (
        (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory.current")),
        (Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"), Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")),
    ):
        if not max_path.is_file():
            continue
        try:
            max_raw = max_path.read_text(encoding="utf-8", errors="ignore").strip()
            if not max_raw.isdigit():
                continue
            limit_b = int(max_raw)
            if not (0 < limit_b < host_total_bytes):
                continue
            cg_total_mb = max(64, limit_b // (1024 * 1024))
            cg_avail_mb = min(avail_mb, cg_total_mb)
            if cur_path.is_file():
                cur_raw = cur_path.read_text(encoding="utf-8", errors="ignore").strip()
                if cur_raw.isdigit():
                    cg_avail_mb = max(0, (limit_b - int(cur_raw)) // (1024 * 1024))
            return cg_total_mb, max(0, min(cg_total_mb, min(avail_mb, cg_avail_mb)))
        except OSError:
            continue
    return total_mb, avail_mb


def get_physical_cores(logical: int) -> int:
    safe_logical = max(1, int(logical or 1))
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        out = _run_cmd_text(["sysctl", "-n", "hw.physicalcpu"], timeout=2.0)
        if out.isdigit() and int(out) > 0:
            return min(safe_logical, int(out))
    elif sys_name == "linux":
        sys_cpu = Path("/sys/devices/system/cpu")
        if sys_cpu.is_dir():
            for topo_name in ("core_cpus_list", "thread_siblings_list"):
                groups: set[str] = set()
                for topo_file in sorted(sys_cpu.glob(f"cpu[0-9]*/topology/{topo_name}")):
                    try:
                        val = topo_file.read_text(encoding="utf-8", errors="ignore").strip()
                        if val:
                            groups.add(val)
                    except OSError:
                        continue
                if groups:
                    return min(safe_logical, len(groups))
        try:
            pairs: set[tuple[str, str]] = set()
            phys_id = ""
            core_id = ""
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                low = line.lower()
                if low.startswith("physical id"):
                    phys_id = line.split(":", 1)[1].strip()
                elif low.startswith("core id"):
                    core_id = line.split(":", 1)[1].strip()
                    pairs.add((phys_id, core_id))
            if pairs:
                return min(safe_logical, len(pairs))
        except Exception:
            pass
    elif sys_name == "windows":
        try:
            out = _run_cmd_text(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum",
                ],
                timeout=3.0,
            )
            if out.isdigit() and int(out) > 0:
                return min(safe_logical, int(out))
        except Exception:
            pass
    return max(1, safe_logical // 2)


def get_system_memory_mb() -> tuple[int, int]:
    """Return (total_ram_mb, available_ram_mb) using psutil when present or OS-native APIs."""
    global _MAC_MEMSIZE_MB
    sys_name = platform.system().lower()
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        total = max(512, int(vm.total // (1024 * 1024)))
        avail = max(0, min(total, int(vm.available // (1024 * 1024))))
        if sys_name == "linux":
            total, avail = _clamp_linux_cgroup_memory_mb(total, avail)
        return total, avail
    except Exception:
        pass

    if sys_name == "darwin":
        try:
            total_mb = _MAC_MEMSIZE_MB
            if total_mb <= 0:
                with _MAC_MEMSIZE_LOCK:
                    total_mb = _MAC_MEMSIZE_MB
                    if total_mb <= 0:
                        total_raw = _run_cmd_text(["sysctl", "-n", "hw.memsize"], timeout=2.0)
                        if total_raw.isdigit():
                            total_mb = int(total_raw) // (1024 * 1024)
                            if total_mb > 0:
                                _MAC_MEMSIZE_MB = total_mb
            vm_out = _run_cmd_text(["vm_stat"], timeout=2.0)
            page_size = 4096
            m_ps = re.search(r"page size of (\d+) bytes", vm_out)
            if m_ps:
                page_size = int(m_ps.group(1))
            free_pages = 0
            for key in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
                m = re.search(rf"{re.escape(key)}:\s+(\d+)\.", vm_out)
                if m:
                    free_pages += int(m.group(1))
            if total_mb > 0:
                avail_mb = (free_pages * page_size) // (1024 * 1024)
                if avail_mb <= 0:
                    avail_mb = total_mb // 2
                return total_mb, min(total_mb, max(128, avail_mb))
        except Exception:
            pass
    elif sys_name == "linux":
        try:
            total_kb = 0
            avail_kb = 0
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        total_kb = int(parts[1])
                elif line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        avail_kb = int(parts[1])
            if total_kb > 0:
                total_mb = max(512, total_kb // 1024)
                avail_mb = (avail_kb // 1024) if avail_kb > 0 else (total_mb // 2)
                avail_mb = min(total_mb, max(64, avail_mb))
                return _clamp_linux_cgroup_memory_mb(total_mb, avail_mb)
        except Exception:
            pass
    elif sys_name == "windows":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                total_mb = max(512, int(stat.ullTotalPhys // (1024 * 1024)))
                avail_mb = max(64, min(total_mb, int(stat.ullAvailPhys // (1024 * 1024))))
                return total_mb, avail_mb
        except Exception:
            pass
    return 8192, 4096


def _get_ort_providers() -> tuple[str, ...]:
    try:
        import onnxruntime as ort  # type: ignore

        return tuple(str(p) for p in ort.get_available_providers())
    except Exception:
        return ("CPUExecutionProvider",)


def _infer_vendor(name: str) -> str:
    low = (name or "").lower()
    if any(k in low for k in ("nvidia", "geforce", "rtx", "gtx", "quadro", "tesla", "a100", "h100", "l40")):
        return "nvidia"
    if any(k in low for k in ("amd", "radeon", "rx ", "instinct", "firepro", "vega")):
        return "amd"
    if any(k in low for k in ("intel", "arc ", "iris", "uhd")):
        return "intel"
    if "apple" in low:
        return "apple"
    return "none"


def _probe_nvidia_smi() -> dict[str, Any] | None:
    if not shutil.which("nvidia-smi"):
        return None
    out = _run_cmd_text(
        ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.free", "--format=csv,noheader,nounits"],
        timeout=3.0,
    )
    if not out:
        return None
    gpus: list[tuple[int, str, int, int]] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            dev_id = int(parts[0])
            name = parts[1]
            total = int(float(parts[2]))
            free = int(float(parts[3]))
        except ValueError:
            continue
        if total > 0:
            gpus.append((max(0, dev_id), name, total, max(0, free)))
    if not gpus:
        return None
    best = max(gpus, key=lambda item: item[2])
    return {
        "vendor": "nvidia",
        "device_id": best[0],
        "name": best[1],
        "count": len(gpus),
        "vram_total_mb": best[2],
        "vram_free_mb": best[3],
    }


def _probe_torch_cuda() -> dict[str, Any] | None:
    if "torch" not in sys.modules:
        return None
    try:
        import torch  # type: ignore

        if not torch.cuda.is_available():
            return None
        count = int(torch.cuda.device_count())
        if count <= 0:
            return None
        best: tuple[int, str, int, int] | None = None
        for idx in range(count):
            props = torch.cuda.get_device_properties(idx)
            total_mb = int(props.total_memory // (1024 * 1024))
            free_mb = total_mb
            try:
                free_b, _ = torch.cuda.mem_get_info(idx)
                free_mb = int(free_b // (1024 * 1024))
            except Exception:
                pass
            cand = (idx, str(props.name), total_mb, max(0, free_mb))
            if best is None or cand[2] > best[2]:
                best = cand
        if best is None:
            return None
        return {
            "vendor": _infer_vendor(best[1]) or "nvidia",
            "device_id": best[0],
            "name": best[1],
            "count": count,
            "vram_total_mb": best[2],
            "vram_free_mb": best[3],
        }
    except Exception:
        return None


def _probe_linux_amd() -> dict[str, Any] | None:
    if shutil.which("rocm-smi"):
        out = _run_cmd_text(["rocm-smi", "--showmeminfo", "vram", "--csv"], timeout=3.0)
        if out:
            device_ids: list[int] = []
            totals: list[int] = []
            used_vals: list[int] = []
            for line in out.splitlines()[1:]:
                nums = re.findall(r"\d+", line)
                if len(nums) >= 2:
                    t_b = int(nums[-2])
                    u_b = int(nums[-1])
                    if t_b > 128 * 1024 * 1024:
                        dev_id = int(nums[0]) if len(nums) >= 3 else len(totals)
                        device_ids.append(max(0, dev_id))
                        totals.append(t_b // (1024 * 1024))
                        used_vals.append(u_b // (1024 * 1024))
            if totals:
                best_idx = max(range(len(totals)), key=lambda i: totals[i])
                return {
                    "vendor": "amd",
                    "device_id": device_ids[best_idx],
                    "name": "AMD ROCm GPU",
                    "count": len(totals),
                    "vram_total_mb": totals[best_idx],
                    "vram_free_mb": max(0, totals[best_idx] - used_vals[best_idx]),
                }
    drm_root = Path("/sys/class/drm")
    if drm_root.is_dir():
        best_dev_id = 0
        best_total = 0
        best_free = 0
        count = 0
        for total_file in sorted(drm_root.glob("card*/device/mem_info_vram_total")):
            try:
                rt_status_file = total_file.with_name("power") / "runtime_status"
                if rt_status_file.is_file():
                    if rt_status_file.read_text(encoding="utf-8", errors="ignore").strip().lower() == "suspended":
                        continue
                t_b = int(total_file.read_text(encoding="utf-8").strip())
                if t_b < 256 * 1024 * 1024:
                    continue
                dev_idx = count
                count += 1
                used_file = total_file.with_name("mem_info_vram_used")
                u_b = int(used_file.read_text(encoding="utf-8").strip()) if used_file.is_file() else 0
                t_mb = t_b // (1024 * 1024)
                f_mb = max(0, (t_b - u_b) // (1024 * 1024))
                if t_mb > best_total:
                    best_dev_id = dev_idx
                    best_total = t_mb
                    best_free = f_mb
            except Exception:
                continue
        if count > 0 and best_total > 0:
            return {
                "vendor": "amd",
                "device_id": best_dev_id,
                "name": "AMD GPU",
                "count": count,
                "vram_total_mb": best_total,
                "vram_free_mb": best_free,
            }
    return None


def _probe_windows_gpus() -> dict[str, Any] | None:
    ps_script = (
        "$items = @(); "
        "$reg = 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}\\0*'; "
        "Get-ItemProperty -Path $reg -ErrorAction SilentlyContinue | ForEach-Object { "
        "$n = $_.'DriverDesc'; $m = $_.'HardwareInformation.qwMemorySize'; "
        "if ($n -and $null -ne $m) { "
        "$bytes = [uint64]0; "
        "if ($m -is [byte[]]) { "
        "if ($m.Length -ge 8) { $bytes = [BitConverter]::ToUInt64($m, 0) } "
        "elseif ($m.Length -ge 4) { $bytes = [uint64][BitConverter]::ToUInt32($m, 0) } "
        "} else { try { $bytes = [uint64]$m } catch { $bytes = [uint64]0 } }; "
        "if ($bytes -gt 0) { $items += \"$n|$([uint64][Math]::Floor($bytes / 1MB))\" } } }; "
        "if ($items.Count -eq 0) { "
        "Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | ForEach-Object { "
        "if ($_.Name -and $null -ne $_.AdapterRAM) { "
        "try { $raw = [int64]$_.AdapterRAM; "
        "$bytes = if ($raw -lt 0) { [uint64]($raw + 4294967296) } else { [uint64]$raw }; "
        "if ($bytes -gt 0) { $items += \"$($_.Name)|$([uint64][Math]::Floor($bytes / 1MB))\" } } catch {} } } }; "
        "$items -join \"`n\""
    )
    out = _run_cmd_text(["powershell", "-NoProfile", "-Command", ps_script], timeout=4.0)
    if not out:
        return None
    best: tuple[int, str, int, str] | None = None
    count = 0
    for line in out.splitlines():
        if "|" not in line:
            continue
        name, raw_mb = line.rsplit("|", 1)
        name = name.strip()
        low = name.lower()
        if not name or any(marker in low for marker in _VIRTUAL_GPU_MARKERS):
            continue
        try:
            mb = int(raw_mb.strip())
        except ValueError:
            continue
        if mb < 256:
            continue
        vendor = _infer_vendor(name)
        dev_idx = count
        count += 1
        if best is None or mb > best[2]:
            best = (dev_idx, name, mb, vendor)
    if best is None:
        return None
    return {
        "vendor": best[3],
        "device_id": best[0],
        "name": best[1],
        "count": count,
        "vram_total_mb": best[2],
        "vram_free_mb": best[2],
    }


def _classify_vram_tier(is_mac: bool, gpu_active: bool, vram_total_mb: int) -> str:
    if is_mac:
        return "mac_cpu_max"
    if not gpu_active or vram_total_mb < 2048:
        return "cpu_only"
    if vram_total_mb < 4096:
        return "gpu_low"
    if vram_total_mb < 8192:
        return "gpu_mid"
    if vram_total_mb < 16384:
        return "gpu_high"
    return "gpu_ultra"


def _detect_discrete_gpu(is_mac: bool, ort_providers: tuple[str, ...]) -> dict[str, Any]:
    if is_mac:
        arch = platform.machine().lower()
        is_arm = arch in {"arm64", "aarch64"}
        return {
            "gpu_detected": is_arm,
            "gpu_vendor": "apple" if is_arm else "none",
            "gpu_name": "Apple Silicon GPU" if is_arm else "",
            "gpu_count": 1 if is_arm else 0,
            "gpu_device_id": 0,
            "vram_total_mb": 0,
            "vram_free_mb": 0,
            "gpu_runtime_available": False,
            "gpu_provider": "",
            "gpu_detected_without_runtime": False,
        }

    sys_name = platform.system().lower()
    info = _probe_nvidia_smi() or _probe_torch_cuda()
    if info is None and sys_name == "linux":
        info = _probe_linux_amd()
    elif info is None and sys_name == "windows":
        info = _probe_windows_gpus()

    if info is None:
        return {
            "gpu_detected": False,
            "gpu_vendor": "none",
            "gpu_name": "",
            "gpu_count": 0,
            "gpu_device_id": 0,
            "vram_total_mb": 0,
            "vram_free_mb": 0,
            "gpu_runtime_available": False,
            "gpu_provider": "",
            "gpu_detected_without_runtime": False,
        }

    vendor = str(info["vendor"])
    vram_total_mb = int(info["vram_total_mb"])
    gpu_provider = ""
    if vendor == "nvidia":
        if "CUDAExecutionProvider" in ort_providers:
            gpu_provider = "CUDAExecutionProvider"
        elif sys_name == "windows" and "DmlExecutionProvider" in ort_providers:
            gpu_provider = "DmlExecutionProvider"
    elif vendor == "amd":
        if "ROCMExecutionProvider" in ort_providers:
            gpu_provider = "ROCMExecutionProvider"
        elif sys_name == "windows" and "DmlExecutionProvider" in ort_providers:
            gpu_provider = "DmlExecutionProvider"
    elif vendor == "intel":
        if sys_name == "windows" and "DmlExecutionProvider" in ort_providers:
            gpu_provider = "DmlExecutionProvider"
    else:
        for prov in _GPU_PROVIDER_PRIORITY:
            if prov in ort_providers:
                gpu_provider = prov
                break

    runtime_ok = bool(gpu_provider)
    return {
        "gpu_detected": True,
        "gpu_vendor": vendor,
        "gpu_name": str(info["name"]),
        "gpu_count": int(info["count"]),
        "gpu_device_id": max(0, int(info.get("device_id", 0) or 0)),
        "vram_total_mb": vram_total_mb,
        "vram_free_mb": int(info["vram_free_mb"]),
        "gpu_runtime_available": runtime_ok,
        "gpu_provider": gpu_provider,
        "gpu_detected_without_runtime": (not runtime_ok and vram_total_mb >= 2048),
    }


@dataclass(frozen=True)
class _RawTelemetry:
    total_ram_mb: int
    available_ram_mb: int
    cpu_load_ratio: float
    on_battery: bool
    low_power_mode: bool
    vram_free_mb: int
    sampled_at: float


_HW_LOCK = threading.Lock()
_HW_CACHE: HardwareProfile | None = None
_MAC_MEMSIZE_LOCK = threading.Lock()
_MAC_MEMSIZE_MB = 0
_CPU_DELTA_LOCK = threading.Lock()
_CPU_LAST_SAMPLE: tuple[int, int] | None = None
_POWER_CACHE_LOCK = threading.Lock()
_POWER_CACHE_TS = 0.0
_POWER_CACHE: tuple[bool, bool] = (False, False)
_VRAM_CACHE_LOCK = threading.Lock()
_VRAM_CACHE_TS = 0.0
_VRAM_CACHE_MB = 0
_TELEMETRY_LOCK = threading.Lock()
_RAW_TELEMETRY_CACHE: _RawTelemetry | None = None
_CAL_CACHE_LOCK = threading.Lock()
_CAL_CACHE_KEY: tuple[str, int, int] | None = None
_CAL_CACHE_DATA: dict[str, Any] | None = None
_CALIBRATION_LOCK = threading.Lock()
_CALIBRATION_RUNNING = False


def is_calibration_running() -> bool:
    return _CALIBRATION_RUNNING


def _sample_cpu_delta_ratio() -> float | None:
    global _CPU_LAST_SAMPLE
    sys_name = platform.system().lower()
    sample: tuple[int, int] | None = None
    if sys_name == "linux":
        try:
            for line in Path("/proc/stat").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("cpu "):
                    vals = [int(x) for x in line.split()[1:9]]
                    if len(vals) >= 4:
                        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                        total = sum(vals)
                        sample = (idle, total)
                    break
        except (OSError, ValueError):
            sample = None
    elif sys_name == "windows":
        try:
            class _FileTime(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", ctypes.c_uint32),
                    ("dwHighDateTime", ctypes.c_uint32),
                ]

            idle_ft = _FileTime()
            kernel_ft = _FileTime()
            user_ft = _FileTime()
            if ctypes.windll.kernel32.GetSystemTimes(  # type: ignore[attr-defined]
                ctypes.byref(idle_ft),
                ctypes.byref(kernel_ft),
                ctypes.byref(user_ft),
            ):
                idle = (idle_ft.dwHighDateTime << 32) | idle_ft.dwLowDateTime
                kernel = (kernel_ft.dwHighDateTime << 32) | kernel_ft.dwLowDateTime
                user = (user_ft.dwHighDateTime << 32) | user_ft.dwLowDateTime
                sample = (idle, kernel + user)
        except Exception:
            sample = None
    if sample is None:
        return None
    with _CPU_DELTA_LOCK:
        prev = _CPU_LAST_SAMPLE
        _CPU_LAST_SAMPLE = sample
    if prev is None:
        return None
    d_idle = sample[0] - prev[0]
    d_total = sample[1] - prev[1]
    if d_total <= 0:
        return None
    return max(0.0, (d_total - d_idle) / d_total)


def _sample_cpu_load_ratio(logical_cores: int) -> float:
    cores = max(1, int(logical_cores or 1))
    ratio = 0.0
    psutil_ok = False
    try:
        import psutil  # type: ignore

        ratio = float(psutil.cpu_percent(interval=None)) / 100.0
        psutil_ok = True
    except Exception:
        ratio = 0.0
    if not psutil_ok:
        delta_ratio = _sample_cpu_delta_ratio()
        if delta_ratio is not None:
            ratio = delta_ratio
        elif hasattr(os, "getloadavg"):
            try:
                ratio = float(os.getloadavg()[0]) / cores
            except OSError:
                ratio = 0.0
    return round(max(0.0, min(4.0, ratio)), 4)


def _sample_power_state(*, max_age_sec: float = 15.0) -> tuple[bool, bool]:
    global _POWER_CACHE_TS, _POWER_CACHE
    now = time.monotonic()
    with _POWER_CACHE_LOCK:
        if _POWER_CACHE_TS > 0.0 and (now - _POWER_CACHE_TS) < max_age_sec:
            return _POWER_CACHE

    on_battery = False
    low_power_mode = False
    battery_known = False
    try:
        import psutil  # type: ignore

        batt = psutil.sensors_battery()
        if batt is not None and batt.power_plugged is not None:
            on_battery = not bool(batt.power_plugged)
            battery_known = True
            if on_battery and batt.percent is not None and 0 < batt.percent <= 20:
                low_power_mode = True
    except Exception:
        pass

    sys_name = platform.system().lower()
    if sys_name == "darwin":
        if not battery_known:
            batt_out = _run_cmd_text(["pmset", "-g", "batt"], timeout=1.5)
            if batt_out:
                on_battery = "Battery Power" in batt_out
        pm_out = _run_cmd_text(["pmset", "-g"], timeout=1.5)
        if pm_out:
            low_power_mode = low_power_mode or bool(re.search(r"lowpowermode\s+1", pm_out, re.I))
    elif sys_name == "linux":
        if not battery_known:
            ps_root = Path("/sys/class/power_supply")
            if ps_root.is_dir():
                found_ac = False
                any_online = False
                for online_file in sorted(ps_root.glob("*/online")):
                    name_low = online_file.parent.name.lower()
                    if "usb" in name_low or "bat" in name_low:
                        continue
                    type_file = online_file.with_name("type")
                    if type_file.is_file():
                        try:
                            ps_type = type_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
                            if ps_type in {"battery", "usb"}:
                                continue
                        except Exception:
                            continue
                    try:
                        val = online_file.read_text(encoding="utf-8", errors="ignore").strip()
                        found_ac = True
                        if val == "1":
                            any_online = True
                    except Exception:
                        continue
                if found_ac:
                    on_battery = not any_online
                if not on_battery:
                    for status_file in sorted(ps_root.glob("BAT*/status")):
                        try:
                            if status_file.read_text(encoding="utf-8", errors="ignore").strip().lower() == "discharging":
                                on_battery = True
                                break
                        except OSError:
                            continue
        profile_file = Path("/sys/firmware/acpi/platform_profile")
        if profile_file.is_file():
            try:
                if profile_file.read_text(encoding="utf-8", errors="ignore").strip().lower() == "low-power":
                    low_power_mode = True
            except OSError:
                pass
    elif sys_name == "windows":
        try:
            class _SystemPowerStatus(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_ubyte),
                    ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte),
                    ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            sps = _SystemPowerStatus()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):  # type: ignore[attr-defined]
                if not battery_known and sps.ACLineStatus in (0, 1):
                    on_battery = sps.ACLineStatus == 0
                    battery_known = True
                if sps.SystemStatusFlag == 1 or (on_battery and 0 < sps.BatteryLifePercent <= 20):
                    low_power_mode = True
        except Exception:
            pass

    result = (on_battery, low_power_mode)
    with _POWER_CACHE_LOCK:
        _POWER_CACHE = result
        _POWER_CACHE_TS = time.monotonic()
    return result


def _sample_live_vram_free_mb(hw: HardwareProfile, *, max_age_sec: float = 3.0) -> int:
    global _VRAM_CACHE_TS, _VRAM_CACHE_MB
    if hw.is_mac or not hw.gpu_detected or not hw.gpu_runtime_available:
        return 0
    now = time.monotonic()
    with _VRAM_CACHE_LOCK:
        if _VRAM_CACHE_TS > 0.0 and (now - _VRAM_CACHE_TS) < max_age_sec:
            return _VRAM_CACHE_MB

    info = _probe_torch_cuda() or _probe_nvidia_smi()
    if info is None and hw.os_name.lower() == "linux":
        info = _probe_linux_amd()
    free_mb = max(0, int(info["vram_free_mb"])) if info is not None else max(0, int(hw.vram_free_mb))
    with _VRAM_CACHE_LOCK:
        _VRAM_CACHE_MB = free_mb
        _VRAM_CACHE_TS = time.monotonic()
    return free_mb


def classify_pressure(
    available_ram_mb: int,
    min_free_ram_mb: int,
    cpu_load_ratio: float,
    on_battery: bool,
    low_power_mode: bool,
    gpu_active: bool,
    vram_free_mb: int,
) -> str:
    min_ram = max(0, int(min_free_ram_mb))
    if available_ram_mb < min_ram:
        return "critical"
    if (
        available_ram_mb < int(min_ram * 1.6)
        or cpu_load_ratio >= 0.85
        or (gpu_active and 0 < vram_free_mb < 1024)
    ):
        return "high"
    if (
        on_battery
        or low_power_mode
        or cpu_load_ratio >= 0.65
        or available_ram_mb < int(min_ram * 2.2)
    ):
        return "elevated"
    return "normal"


def sample_live_telemetry(
    hw: HardwareProfile | None = None,
    *,
    min_free_ram_mb: int = 1536,
    max_age_sec: float = 1.5,
    force: bool = False,
) -> LiveTelemetry:
    global _RAW_TELEMETRY_CACHE
    min_ram = max(0, int(min_free_ram_mb))
    with _TELEMETRY_LOCK:
        now = time.monotonic()
        raw = _RAW_TELEMETRY_CACHE
        hw_eff = hw if hw is not None else detect_hardware()
        gpu_active = bool(not hw_eff.is_mac and hw_eff.gpu_runtime_available and _GUARD.is_gpu_allowed())
        if force or raw is None or (now - raw.sampled_at) >= max_age_sec:
            total_ram_mb, avail_ram_mb = get_system_memory_mb()
            cpu_load_ratio = _sample_cpu_load_ratio(hw_eff.logical_cores)
            on_battery, low_power_mode = _sample_power_state()
            vram_free_mb = _sample_live_vram_free_mb(hw_eff) if gpu_active else 0
            raw = _RawTelemetry(
                total_ram_mb=total_ram_mb,
                available_ram_mb=avail_ram_mb,
                cpu_load_ratio=cpu_load_ratio,
                on_battery=on_battery,
                low_power_mode=low_power_mode,
                vram_free_mb=vram_free_mb,
                sampled_at=time.monotonic(),
            )
            _RAW_TELEMETRY_CACHE = raw

    pressure = classify_pressure(
        raw.available_ram_mb,
        min_ram,
        raw.cpu_load_ratio,
        raw.on_battery,
        raw.low_power_mode,
        gpu_active,
        raw.vram_free_mb,
    )
    return LiveTelemetry(
        total_ram_mb=raw.total_ram_mb,
        available_ram_mb=raw.available_ram_mb,
        cpu_load_ratio=raw.cpu_load_ratio,
        on_battery=raw.on_battery,
        low_power_mode=raw.low_power_mode,
        vram_free_mb=raw.vram_free_mb,
        pressure_level=pressure,
        sampled_at=raw.sampled_at,
    )


def detect_hardware(force_refresh: bool = False) -> HardwareProfile:
    global _HW_CACHE
    with _HW_LOCK:
        if _HW_CACHE is not None and not force_refresh:
            return _HW_CACHE
        os_name = platform.system()
        arch = platform.machine()
        is_mac = os_name.lower() == "darwin"
        is_apple_silicon = is_mac and arch.lower() in {"arm64", "aarch64"}
        logical = max(1, int(os.cpu_count() or 1))
        if os_name.lower() == "linux":
            logical = _apply_linux_cpu_quota(logical)
        physical = get_physical_cores(logical)
        total_ram_mb, avail_ram_mb = get_system_memory_mb()
        ort_providers = _get_ort_providers()
        gpu = _detect_discrete_gpu(is_mac=is_mac, ort_providers=ort_providers)
        vram_tier = _classify_vram_tier(
            is_mac=is_mac,
            gpu_active=bool(gpu["gpu_runtime_available"]),
            vram_total_mb=int(gpu["vram_total_mb"]),
        )
        prof = HardwareProfile(
            os_name=os_name,
            arch=arch,
            is_mac=is_mac,
            is_apple_silicon=is_apple_silicon,
            logical_cores=logical,
            physical_cores=physical,
            total_ram_mb=total_ram_mb,
            available_ram_mb=avail_ram_mb,
            ort_providers=ort_providers,
            gpu_detected=bool(gpu["gpu_detected"]),
            gpu_vendor=str(gpu["gpu_vendor"]),
            gpu_name=str(gpu["gpu_name"]),
            gpu_count=int(gpu["gpu_count"]),
            vram_total_mb=int(gpu["vram_total_mb"]),
            vram_free_mb=int(gpu["vram_free_mb"]),
            gpu_runtime_available=bool(gpu["gpu_runtime_available"]),
            gpu_provider=str(gpu["gpu_provider"]),
            gpu_detected_without_runtime=bool(gpu["gpu_detected_without_runtime"]),
            vram_tier=vram_tier,
            gpu_device_id=max(0, int(gpu.get("gpu_device_id", 0) or 0)),
        )
        _HW_CACHE = prof
        return prof


class AdaptiveConcurrencyController:
    """Dynamic AIMD concurrency limiter driven by live RAM, CPU, VRAM, and power telemetry."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._current_limit: int = 0
        self._in_flight: int = 0
        self._heavy_in_flight: int = 0
        self._last_increase_ts: float = 0.0
        self._aimd_adjustments: int = 0
        self._last_telemetry: LiveTelemetry | None = None

    @staticmethod
    def recommended_limit(plan: ComputePlan, tel: LiveTelemetry) -> int:
        max_w = max(1, int(plan.ingest_workers))
        live_ram_cap = (
            1
            if tel.available_ram_mb < plan.min_free_ram_mb
            else max(1, int((tel.available_ram_mb - plan.min_free_ram_mb) // 900) + 1)
        )
        if tel.pressure_level == "critical":
            return 1
        if tel.pressure_level == "high":
            return max(1, min(max_w // 2, live_ram_cap))
        if tel.low_power_mode:
            return max(1, min(2, live_ram_cap, max_w))
        if tel.on_battery and plan.profile == "auto":
            return max(1, min(max(2, max_w // 2), live_ram_cap, max_w))
        if tel.pressure_level == "elevated":
            return max(1, min(max(2, int(max_w * 0.75)), live_ram_cap, max_w))
        return max(1, min(max_w, live_ram_cap))

    def adjust(self, plan: ComputePlan, tel: LiveTelemetry, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        target = self.recommended_limit(plan, tel)
        with self._cond:
            self._last_telemetry = tel
            if self._current_limit <= 0:
                self._current_limit = target
                self._last_increase_ts = ts
            elif target < self._current_limit:
                self._current_limit = target
                self._last_increase_ts = ts
                self._aimd_adjustments += 1
            elif (
                target > self._current_limit
                and tel.pressure_level in {"normal", "elevated"}
                and (ts - self._last_increase_ts) >= 2.0
            ):
                self._current_limit = min(target, self._current_limit + 1)
                self._last_increase_ts = ts
                self._aimd_adjustments += 1
                self._cond.notify_all()
            return self._current_limit

    def on_pressure_event(self) -> None:
        with self._cond:
            if self._current_limit > 0:
                self._current_limit = max(1, self._current_limit // 2)
            self._last_increase_ts = time.monotonic()
            self._aimd_adjustments += 1
            self._cond.notify_all()

    def reset_limit(self) -> None:
        with self._cond:
            self._current_limit = 0
            self._last_increase_ts = 0.0
            self._last_telemetry = None
            self._cond.notify_all()

    @contextmanager
    def dynamic_slot(
        self,
        plan: ComputePlan,
        *,
        is_heavy: bool = False,
        telemetry_fn: Any | None = None,
    ) -> Iterator[int]:
        sample = (
            telemetry_fn
            if telemetry_fn is not None
            else (lambda: sample_live_telemetry(min_free_ram_mb=plan.min_free_ram_mb))
        )
        while True:
            tel = sample()
            with self._cond:
                self.adjust(plan, tel)
                heavy_cap = max(
                    1,
                    min(
                        self._current_limit,
                        plan.ocr_pool_size if plan.ocr_pool_size > 0 else max(1, self._current_limit // 2),
                    ),
                )
                if self._in_flight == 0 or (
                    self._in_flight < self._current_limit
                    and (not is_heavy or self._heavy_in_flight < heavy_cap)
                ):
                    self._in_flight += 1
                    if is_heavy:
                        self._heavy_in_flight += 1
                    granted_limit = self._current_limit
                    break
                self._cond.wait(timeout=0.5)
        try:
            yield granted_limit
        finally:
            with self._cond:
                self._in_flight = max(0, self._in_flight - 1)
                if is_heavy:
                    self._heavy_in_flight = max(0, self._heavy_in_flight - 1)
                self._cond.notify_all()

    def effective_embed_batch_size(self, plan: ComputePlan) -> int:
        with self._cond:
            tel = self._last_telemetry
        if tel is None:
            tel = sample_live_telemetry(min_free_ram_mb=plan.min_free_ram_mb)
        if tel.pressure_level in {"high", "critical"}:
            return max(8, plan.embed_batch_size // 2)
        return plan.embed_batch_size


class ResourceGuard:
    """Thread-safe runtime protection: GPU circuit breaker, RAM throttle, and concurrency gates."""

    def __init__(self, *, gpu_oom_threshold: int = 2, gpu_cooldown_sec: float = 300.0) -> None:
        self._lock = threading.Lock()
        self._gpu_oom_threshold = max(1, int(gpu_oom_threshold))
        self._gpu_cooldown_sec = float(gpu_cooldown_sec)
        self._gpu_oom_count = 0
        self._gpu_circuit_open_until = 0.0
        self._gpu_circuit_reason = ""
        self._ram_throttle_count = 0
        self._parse_timeout_count = 0
        self._ram_cache_ts = 0.0
        self._ram_cache: tuple[int, int] = (8192, 4096)
        self._active_min_free_ram_mb = 1536
        self._sem_locks: dict[tuple[str, int], threading.BoundedSemaphore] = {}
        self._controller = AdaptiveConcurrencyController()

    @property
    def active_ingest_slots(self) -> int:
        with self._controller._cond:
            return self._controller._in_flight

    @property
    def dynamic_workers_limit(self) -> int:
        with self._controller._cond:
            return self._controller._current_limit

    @staticmethod
    def is_oom_error(exc: BaseException) -> bool:
        if isinstance(exc, MemoryError):
            return True
        msg = f"{type(exc).__name__}: {exc}".lower()
        return any(tok in msg for tok in _OOM_MARKERS)

    def is_gpu_allowed(self) -> bool:
        with self._lock:
            if self._gpu_circuit_open_until <= 0.0:
                return True
            if time.monotonic() >= self._gpu_circuit_open_until:
                self._gpu_circuit_open_until = 0.0
                self._gpu_oom_count = 0
                self._gpu_circuit_reason = ""
                return True
            return False

    def record_gpu_oom(self, reason: str, *, force_open: bool = False) -> bool:
        """Record a GPU OOM or fatal provider failure; returns True if circuit breaker is now open."""
        opened = False
        with self._lock:
            self._gpu_oom_count += 1
            if force_open or self._gpu_oom_count >= self._gpu_oom_threshold:
                self._gpu_circuit_open_until = time.monotonic() + self._gpu_cooldown_sec
                self._gpu_circuit_reason = str(reason or "gpu_oom")[:240]
                opened = True
        self._controller.on_pressure_event()
        return opened

    def reset_gpu_circuit(self) -> None:
        with self._lock:
            self._gpu_oom_count = 0
            self._gpu_circuit_open_until = 0.0
            self._gpu_circuit_reason = ""

    def reset_controller(self) -> None:
        self._controller.reset_limit()

    def record_parse_timeout(self) -> None:
        with self._lock:
            self._parse_timeout_count += 1

    def _cached_ram(self, *, max_age_sec: float = 1.5) -> tuple[int, int]:
        now = time.monotonic()
        with self._lock:
            if self._ram_cache_ts > 0.0 and (now - self._ram_cache_ts) < max_age_sec:
                return self._ram_cache
        sample = get_system_memory_mb()
        with self._lock:
            self._ram_cache = sample
            self._ram_cache_ts = time.monotonic()
        return sample

    def check_ram_pressure(self, min_free_ram_mb: int) -> tuple[bool, int]:
        """Return (is_under_pressure, available_ram_mb)."""
        _, avail = self._cached_ram()
        return (avail < max(0, int(min_free_ram_mb))), avail

    def wait_for_ram_headroom(self, min_free_ram_mb: int, max_wait_sec: float = 12.0) -> bool:
        threshold = max(0, int(min_free_ram_mb))
        if threshold <= 0:
            return True
        deadline = time.monotonic() + max(0.1, float(max_wait_sec))
        throttled = False
        while True:
            under_pressure, _ = self.check_ram_pressure(threshold)
            if not under_pressure:
                return True
            if not throttled:
                throttled = True
                with self._lock:
                    self._ram_throttle_count += 1
                self._controller.on_pressure_event()
            gc.collect()
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.35)
            with self._lock:
                self._ram_cache_ts = 0.0

    @contextmanager
    def dynamic_slot(self, plan: ComputePlan, *, is_heavy: bool = False) -> Iterator[int]:
        with self._lock:
            self._active_min_free_ram_mb = max(0, int(plan.min_free_ram_mb))
        with self._controller.dynamic_slot(plan, is_heavy=is_heavy) as limit:
            yield limit

    def _get_semaphore(self, bucket: str, limit: int) -> threading.BoundedSemaphore:
        size = max(1, int(limit))
        key = (bucket, size)
        with self._lock:
            sem = self._sem_locks.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(size)
                self._sem_locks[key] = sem
            return sem

    @contextmanager
    def large_file_gate(self, file_size_bytes: int, threshold_mb: int, concurrency: int) -> Iterator[None]:
        thresh_b = max(1, int(threshold_mb)) * 1024 * 1024
        if file_size_bytes < thresh_b:
            yield
            return
        sem = self._get_semaphore("large_file", concurrency)
        sem.acquire()
        try:
            yield
        finally:
            sem.release()

    @contextmanager
    def inference_slot(self, concurrency: int) -> Iterator[None]:
        sem = self._get_semaphore("inference", concurrency)
        sem.acquire()
        try:
            yield
        finally:
            sem.release()

    def status(self) -> dict[str, Any]:
        with self._lock:
            min_ram = self._active_min_free_ram_mb
        tel = sample_live_telemetry(min_free_ram_mb=min_ram, max_age_sec=2.0)
        with self._controller._cond:
            dyn_limit = self._controller._current_limit
            active_slots = self._controller._in_flight
            aimd_adj = self._controller._aimd_adjustments
        with self._lock:
            now = time.monotonic()
            circuit_open = self._gpu_circuit_open_until > now
            return {
                "total_ram_mb": tel.total_ram_mb,
                "available_ram_mb": tel.available_ram_mb,
                "gpu_circuit_open": circuit_open,
                "gpu_circuit_reason": self._gpu_circuit_reason if circuit_open else "",
                "gpu_oom_count": self._gpu_oom_count,
                "ram_throttle_count": self._ram_throttle_count,
                "parse_timeout_count": self._parse_timeout_count,
                "cpu_load_ratio": tel.cpu_load_ratio,
                "on_battery": tel.on_battery,
                "low_power_mode": tel.low_power_mode,
                "vram_free_mb": tel.vram_free_mb,
                "pressure_level": tel.pressure_level,
                "dynamic_workers_limit": dyn_limit,
                "active_ingest_slots": active_slots,
                "aimd_adjustments": aimd_adj,
            }


_GUARD = ResourceGuard()


def get_resource_guard() -> ResourceGuard:
    return _GUARD


def _cfg_perf(cfg: Any | None, key: str, default: Any) -> Any:
    if cfg is None:
        return default
    raw_perf = getattr(cfg, "raw", {}).get("performance", {}) if isinstance(getattr(cfg, "raw", None), dict) else {}
    if key in raw_perf and raw_perf[key] is not None:
        return raw_perf[key]
    return getattr(cfg, key, default)


def _gpu_provider_entry(provider_name: str, vram_limit_mb: int, device_id: int = 0) -> list[Any]:
    dev_id = max(0, int(device_id or 0))
    if provider_name == "CUDAExecutionProvider":
        opts: dict[str, Any] = {
            "device_id": dev_id,
            "arena_extend_strategy": "kSameAsRequested",
            "cudnn_conv_algo_search": "HEURISTIC",
        }
        if vram_limit_mb > 0:
            opts["gpu_mem_limit"] = str(int(vram_limit_mb) * 1024 * 1024)
        return [(provider_name, opts), "CPUExecutionProvider"]
    if provider_name == "ROCMExecutionProvider":
        opts = {"device_id": dev_id}
        if vram_limit_mb > 0:
            opts["gpu_mem_limit"] = str(int(vram_limit_mb) * 1024 * 1024)
        return [(provider_name, opts), "CPUExecutionProvider"]
    if provider_name == "DmlExecutionProvider":
        return [(provider_name, {"device_id": dev_id}), "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


_CALIBRATION_SAMPLES = (
    "passage: Rechnung Nr. 2026-0412 vom 15.04.2026 ueber einen Gesamtbetrag von 1.240,50 EUR inkl. MwSt.",
    "passage: Mietvertrag fuer die Wohnung in der Berliner Strasse 18, Kaltmiete 980 EUR monatlich ab 01.05.2026.",
    "passage: Договор аренды помещения № 44/26 от 12 марта 2026 года, ежемесячная оплата 85 000 рублей.",
    "passage: Счет на оплату услуг технической поддержки за первый квартал, итоговая сумма 42 500 руб.",
    "passage: Jobcenter Bescheid zur Bewilligung von Leistungen nach SGB II, Bedarfsgemeinschaft 41200BG00987.",
    "passage: Tax return summary for fiscal year 2025: total taxable income 68,400 USD, withheld tax 14,220 USD.",
    "passage: Медицинская выписка: контрольный анализ крови, повторный прием терапевта назначен на 28.05.2026.",
    "passage: Employment contract addendum updating remote work allowance and annual paid leave to 30 days.",
    "passage: Страховой полис гражданской ответственности № OS-774123, срок действия до 31.12.2026.",
    "passage: Bank statement excerpt showing SEPA direct debit DE89370400440532013000 for electricity utility.",
    "passage: Протокол осмотра оборудования: выявлен износ уплотнительных колец, рекомендована замена.",
    "passage: Quarterly financial balance sheet with operating cash flow of 125,000 EUR and net margin 14.2%.",
    "passage: Уведомление о расторжении подписки на облачное хранилище, дата отключения 30 июня 2026 года.",
    "passage: Supplier purchase order PO-8821 for 250 industrial sensors, delivery terms DAP Munich warehouse.",
    "passage: Выписка из реестра недвижимости: кадастровый номер 77:01:0004012:1548, общая площадь 64,2 кв. м.",
    "passage: Legal compliance memo covering GDPR retention schedules, encryption at rest, and audit logging.",
)


def _normalized_profile(cfg: Any | None) -> str:
    profile = str(_cfg_perf(cfg, "profile", _cfg_perf(cfg, "performance_profile", "auto")) or "auto").strip().lower()
    return profile if profile in _VALID_PROFILES else "auto"


def _strict_int_in_range(val: Any, lo: int, hi: int) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi


def _safe_pos_int(val: Any, lo: int, hi: int) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, n)) if n > 0 else None


def _is_valid_calibration(data: Any) -> bool:
    if not isinstance(data, dict) or data.get("ok") is not True:
        return False
    prov = data.get("best_provider")
    if not isinstance(prov, str) or not prov.strip():
        return False
    if not _strict_int_in_range(data.get("best_onnx_threads"), 1, 64):
        return False
    if not _strict_int_in_range(data.get("best_embed_batch_size"), 4, 1024):
        return False
    if not _strict_int_in_range(data.get("best_embed_concurrency"), 1, 8):
        return False
    return True


def _sanitize_error(msg: str) -> str:
    try:
        from .logging_utils import _mask_string

        return _mask_string(msg)
    except Exception:
        return msg


def _build_calibration_payload(count: int = 32) -> list[str]:
    n = len(_CALIBRATION_SAMPLES)
    out: list[str] = []
    for i in range(count):
        parts = [_CALIBRATION_SAMPLES[(i + j) % n].removeprefix("passage: ") for j in range(4)]
        out.append("passage: " + " ".join(parts))
    return out


def verify_fastembed_provider(model: Any, expected_provider: str) -> bool:
    if not expected_provider or model is None:
        return True
    candidates: list[Any] = [model]
    for attr in ("model", "_model", "session", "_session"):
        nxt = getattr(model, attr, None)
        if nxt is not None:
            candidates.append(nxt)
    for obj in list(candidates):
        for attr in ("model", "_model", "session", "_session"):
            nxt = getattr(obj, attr, None)
            if nxt is not None:
                candidates.append(nxt)
    session: Any = None
    for obj in candidates:
        if callable(getattr(obj, "get_providers", None)):
            session = obj
            break
    if session is None:
        return True
    try:
        providers = session.get_providers()
    except Exception:
        return True
    if not isinstance(providers, (list, tuple)):
        return True
    return expected_provider in [str(p) for p in providers]


def hardware_fingerprint(hw: HardwareProfile, cfg: Any | None = None) -> dict[str, Any]:
    return {
        "os_name": hw.os_name,
        "arch": hw.arch,
        "physical_cores": hw.physical_cores,
        "logical_cores": hw.logical_cores,
        "total_ram_mb": hw.total_ram_mb,
        "gpu_provider": hw.gpu_provider,
        "gpu_name": hw.gpu_name,
        "vram_total_mb": hw.vram_total_mb,
        "profile": _normalized_profile(cfg),
        "embedding_model": str(getattr(cfg, "embedding_model_name", "") or ""),
    }


def _calibration_path(cfg: Any) -> Path | None:
    if cfg is None:
        return None
    logs_dir = getattr(cfg, "logs_dir", None)
    if not logs_dir:
        return None
    return Path(logs_dir) / "hw_calibration.json"


def load_cached_calibration(cfg: Any | None, *, hw: HardwareProfile | None = None) -> dict[str, Any] | None:
    global _CAL_CACHE_KEY, _CAL_CACHE_DATA
    path = _calibration_path(cfg)
    if path is None:
        return None
    path_str = str(path)
    try:
        if path.is_symlink() or not path.is_file():
            with _CAL_CACHE_LOCK:
                if _CAL_CACHE_KEY is not None and _CAL_CACHE_KEY[0] == path_str:
                    _CAL_CACHE_KEY = None
                    _CAL_CACHE_DATA = None
            return None
        st = path.stat()
    except OSError:
        with _CAL_CACHE_LOCK:
            if _CAL_CACHE_KEY is not None and _CAL_CACHE_KEY[0] == path_str:
                _CAL_CACHE_KEY = None
                _CAL_CACHE_DATA = None
        return None

    key = (path_str, st.st_mtime_ns, st.st_size)
    with _CAL_CACHE_LOCK:
        if _CAL_CACHE_KEY == key:
            data = _CAL_CACHE_DATA
        else:
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                data = parsed if _is_valid_calibration(parsed) else None
            except Exception:
                data = None
            _CAL_CACHE_KEY = key
            _CAL_CACHE_DATA = data
    if data is None:
        return None
    if data.get("fingerprint") != hardware_fingerprint(hw or detect_hardware(), cfg):
        return None
    return dict(data)


def _run_hardware_calibration_locked(cfg: Any, *, force: bool = False) -> dict[str, Any]:
    from .crypto_vault import vault_file_lock

    cal_path = _calibration_path(cfg)
    lock_ctx = vault_file_lock(cal_path.with_name(".hw_calibration.lock"), timeout=30.0) if cal_path is not None else nullcontext()
    with lock_ctx:
        if not force:
            cached = load_cached_calibration(cfg)
            if cached is not None:
                return cached

        cache_dir_raw = getattr(cfg, "embedder_cache_dir", None) if cfg is not None else None
        cache_dir = Path(cache_dir_raw) if cache_dir_raw else None
        has_onnx = (
            cache_dir is not None
            and cache_dir.is_dir()
            and any(p.is_file() and p.suffix.lower() == ".onnx" and p.stat().st_size > 0 for p in cache_dir.rglob("*"))
        )
        if not has_onnx:
            return {"ok": False, "skipped": True, "reason": "embedder_not_cached"}

        hw = detect_hardware()
        plan = build_compute_plan(hw, cfg, guard=_GUARD, calibration={"ok": False})
        model_name = str(getattr(cfg, "embedding_model_name", "") or "")
        fp = hardware_fingerprint(hw, cfg)

        budget = max(1, int(plan.budget_cores))
        raw_threads = {
            max(1, hw.physical_cores // 2),
            max(2, budget // 2),
            max(2, int(budget * 0.75)),
            budget,
        }
        cpu_threads = sorted({max(1, min(budget, t)) for t in raw_threads})[:4]
        cpu_bs = min(48, max(24, plan.embed_batch_size))
        candidates: list[tuple[str, list[Any], int, int]] = [
            ("CPUExecutionProvider", ["CPUExecutionProvider"], thr, cpu_bs) for thr in cpu_threads
        ]
        if not hw.is_mac and plan.requested_device != "cpu" and hw.gpu_runtime_available and hw.gpu_provider:
            candidates.append(
                (
                    hw.gpu_provider,
                    _gpu_provider_entry(hw.gpu_provider, plan.vram_limit_mb, device_id=hw.gpu_device_id),
                    max(1, min(4, budget)),
                    plan.embed_batch_size,
                )
            )

        try:
            from fastembed import TextEmbedding  # type: ignore

            from .embedder import ensure_model_registered

            ensure_model_registered(model_name)
        except Exception as exc:
            return {"ok": False, "skipped": True, "reason": _sanitize_error(f"fastembed_unavailable: {str(exc)[:180]}")}

        samples = _build_calibration_payload(32)
        results: list[dict[str, Any]] = []
        for prov_name, prov_arg, thr, bs in candidates:
            model: Any = None
            try:
                try:
                    model = TextEmbedding(
                        model_name=model_name,
                        cache_dir=str(cache_dir),
                        providers=prov_arg,
                        threads=thr,
                        local_files_only=True,
                    )
                except TypeError:
                    model = TextEmbedding(
                        model_name=model_name,
                        cache_dir=str(cache_dir),
                        providers=prov_arg,
                        threads=thr,
                    )
                if prov_name != "CPUExecutionProvider" and not verify_fastembed_provider(model, prov_name):
                    results.append(
                        {
                            "provider": prov_name,
                            "onnx_threads": thr,
                            "batch_size": bs,
                            "ok": False,
                            "error": "silent_cpu_fallback",
                        }
                    )
                    continue
                list(model.embed(samples[:2], batch_size=min(2, bs)))
                t0 = time.perf_counter()
                list(model.embed(samples, batch_size=bs))
                elapsed = time.perf_counter() - t0
                tps = round(len(samples) / max(elapsed, 1e-4), 2)
                results.append(
                    {
                        "provider": prov_name,
                        "onnx_threads": thr,
                        "batch_size": bs,
                        "elapsed_sec": round(elapsed, 4),
                        "throughput_texts_per_sec": tps,
                        "ok": True,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "provider": prov_name,
                        "onnx_threads": thr,
                        "batch_size": bs,
                        "ok": False,
                        "error": _sanitize_error(str(exc)[:240]),
                    }
                )
            finally:
                if model is not None:
                    del model
                gc.collect()

        successful = [r for r in results if r.get("ok") is True]
        if not successful:
            return {
                "ok": False,
                "reason": "all_candidates_failed",
                "fingerprint": fp,
                "candidates": results,
            }

        best = max(successful, key=lambda r: float(r["throughput_texts_per_sec"]))
        best_provider = str(best["provider"])
        best_onnx_threads = int(best["onnx_threads"])
        best_embed_batch_size = int(best["batch_size"])
        if (
            (best_provider == "CPUExecutionProvider" and best_onnx_threads >= max(4, int(budget * 0.7)))
            or best_provider == "DmlExecutionProvider"
        ):
            best_embed_concurrency = 1
        else:
            best_embed_concurrency = plan.embed_concurrency

        payload: dict[str, Any] = {
            "ok": True,
            "best_provider": best_provider,
            "best_onnx_threads": best_onnx_threads,
            "best_embed_batch_size": best_embed_batch_size,
            "best_embed_concurrency": best_embed_concurrency,
            "throughput_texts_per_sec": float(best["throughput_texts_per_sec"]),
            "calibrated_at": datetime.now(timezone.utc).isoformat(),
            "fingerprint": fp,
            "candidates": results,
        }
        persisted = False
        if cal_path is not None:
            tmp_path = cal_path.with_name(
                f".{cal_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            try:
                cal_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
                if os.name != "nt":
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                for attempt in range(5):
                    try:
                        os.replace(tmp_path, cal_path)
                        persisted = True
                        break
                    except PermissionError:
                        if os.name == "nt" and attempt < 4:
                            time.sleep(0.05)
                            continue
                        raise
            except OSError as exc:
                payload["persist_error"] = _sanitize_error(str(exc)[:240])
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        payload["persisted"] = persisted
        return payload


def run_hardware_calibration(cfg: Any, *, force: bool = False) -> dict[str, Any]:
    global _CALIBRATION_RUNNING
    with _CALIBRATION_LOCK:
        _CALIBRATION_RUNNING = True
        try:
            return _run_hardware_calibration_locked(cfg, force=force)
        finally:
            _CALIBRATION_RUNNING = False


def build_compute_plan(
    hw: HardwareProfile,
    cfg: Any | None = None,
    *,
    guard: ResourceGuard | None = None,
    calibration: dict[str, Any] | None = None,
) -> ComputePlan:
    rg = guard or _GUARD
    profile = str(_cfg_perf(cfg, "profile", _cfg_perf(cfg, "performance_profile", "auto")) or "auto").strip().lower()
    if profile not in _VALID_PROFILES:
        profile = "auto"

    requested_device = str(_cfg_perf(cfg, "device", _cfg_perf(cfg, "performance_device", "auto")) or "auto").strip().lower()
    if requested_device not in _VALID_DEVICES:
        requested_device = "auto"

    ingest_sequential = bool(_cfg_perf(cfg, "ingest_sequential", False))
    user_max_workers = int(_cfg_perf(cfg, "max_workers", 0) or 0)
    user_ocr_workers = int(_cfg_perf(cfg, "ocr_workers", 0) or 0)
    user_ocr_pool = int(_cfg_perf(cfg, "ocr_pool_size", 0) or 0)
    user_onnx_threads = int(_cfg_perf(cfg, "onnx_threads", 0) or 0)
    user_embed_batch = int(_cfg_perf(cfg, "embed_batch_size", 0) or 0)
    user_rerank_batch = int(_cfg_perf(cfg, "rerank_batch_size", 0) or 0)
    user_vram_ratio = float(_cfg_perf(cfg, "vram_limit_ratio", 0.0) or 0.0)
    user_min_free_ram = int(_cfg_perf(cfg, "min_free_ram_mb", 1536) or 1536)
    large_file_mb = max(5, int(_cfg_perf(cfg, "large_file_mb", 25) or 25))
    parse_timeout_sec = max(15.0, float(_cfg_perf(cfg, "parse_timeout_sec", 180) or 180))
    gpu_oom_fallback = bool(_cfg_perf(cfg, "gpu_oom_fallback", True))

    logical = max(1, int(hw.logical_cores))
    if profile == "eco":
        reserve_cores = max(2, logical // 2) if logical >= 4 else (1 if logical >= 2 else 0)
        worker_cap = 2
        pool_cap = 1
        cooldown_ms = 50
    elif profile == "balanced":
        reserve_cores = max(2, logical // 4) if logical >= 6 else (1 if logical >= 2 else 0)
        worker_cap = 4
        pool_cap = 2
        cooldown_ms = 0
    elif profile == "max":
        reserve_cores = 1 if logical >= 4 else 0
        worker_cap = 12
        pool_cap = 4
        cooldown_ms = 0
    else:  # auto
        reserve_cores = 2 if logical >= 8 else (1 if logical >= 4 else 0)
        worker_cap = 8
        pool_cap = 3
        cooldown_ms = 0

    budget_cores = max(1, logical - reserve_cores)

    can_use_gpu = (
        not hw.is_mac
        and requested_device != "cpu"
        and hw.gpu_runtime_available
        and hw.vram_total_mb >= 2048
        and bool(hw.gpu_provider)
        and rg.is_gpu_allowed()
    )
    active_device = "gpu" if can_use_gpu else "cpu"
    vram_tier = _classify_vram_tier(hw.is_mac, active_device == "gpu", hw.vram_total_mb)

    if active_device == "gpu":
        is_dml = hw.gpu_provider == "DmlExecutionProvider"
        if vram_tier == "gpu_low":
            default_ratio = 0.50 if profile == "eco" else (0.55 if profile == "balanced" else (0.60 if profile == "auto" else 0.65))
            embed_batch = 32 if profile in {"eco", "balanced"} else 64
            rerank_batch = 16
            embed_concurrency = 1
            reranker_on_gpu = hw.vram_total_mb >= 3072
            ner_on_gpu = False
        elif vram_tier == "gpu_mid":
            default_ratio = 0.55 if profile == "eco" else (0.65 if profile == "balanced" else (0.70 if profile == "auto" else 0.75))
            embed_batch = 48 if profile == "eco" else (64 if profile == "balanced" else (96 if profile == "auto" else 128))
            rerank_batch = 16 if profile == "eco" else (24 if profile in {"balanced", "auto"} else 32)
            embed_concurrency = 1 if (is_dml or profile == "eco") else 2
            reranker_on_gpu = True
            ner_on_gpu = hw.vram_total_mb >= 6144
        elif vram_tier == "gpu_high":
            default_ratio = 0.60 if profile == "eco" else (0.72 if profile == "balanced" else (0.78 if profile == "auto" else 0.82))
            embed_batch = 64 if profile == "eco" else (128 if profile == "balanced" else (192 if profile == "auto" else 256))
            rerank_batch = 24 if profile == "eco" else (32 if profile == "balanced" else (48 if profile == "auto" else 64))
            embed_concurrency = 1 if (is_dml or profile == "eco") else 2
            reranker_on_gpu = True
            ner_on_gpu = True
        else:  # gpu_ultra
            default_ratio = 0.65 if profile == "eco" else (0.75 if profile == "balanced" else (0.80 if profile == "auto" else 0.85))
            embed_batch = 128 if profile == "eco" else (256 if profile == "balanced" else (384 if profile == "auto" else 512))
            rerank_batch = 32 if profile == "eco" else (64 if profile == "balanced" else (96 if profile == "auto" else 128))
            embed_concurrency = 1 if is_dml else (1 if profile == "eco" else (2 if profile == "balanced" else 3))
            reranker_on_gpu = True
            ner_on_gpu = True

        ratio = max(0.30, min(0.90, user_vram_ratio if user_vram_ratio > 0 else default_ratio))
        vram_limit_mb = max(512, int(hw.vram_total_mb * ratio))
        onnx_provider_name = hw.gpu_provider
        onnx_providers = _gpu_provider_entry(onnx_provider_name, vram_limit_mb, device_id=hw.gpu_device_id)
    else:
        ratio = 0.0
        vram_limit_mb = 0
        onnx_provider_name = "CPUExecutionProvider"
        onnx_providers = ["CPUExecutionProvider"]
        embed_batch = 16 if profile == "eco" else (32 if profile == "balanced" else (48 if profile == "auto" else 64))
        rerank_batch = 8 if profile == "eco" else (16 if profile in {"balanced", "auto"} else 24)
        embed_concurrency = 1 if budget_cores < 6 or profile == "eco" else 2
        reranker_on_gpu = False
        ner_on_gpu = False

    eff_cal: dict[str, Any] | None = None
    if calibration is not None:
        if isinstance(calibration, dict) and calibration.get("ok") is True:
            if "fingerprint" not in calibration or calibration.get("fingerprint") == hardware_fingerprint(hw, cfg):
                eff_cal = calibration
    elif cfg is not None and hasattr(cfg, "logs_dir") and not os.environ.get("PYTEST_CURRENT_TEST"):
        eff_cal = load_cached_calibration(cfg, hw=hw)

    if (
        eff_cal is not None
        and eff_cal.get("best_provider") == "CPUExecutionProvider"
        and requested_device == "auto"
        and active_device == "gpu"
    ):
        active_device = "cpu"
        vram_tier = _classify_vram_tier(hw.is_mac, False, hw.vram_total_mb)
        onnx_provider_name = "CPUExecutionProvider"
        onnx_providers = ["CPUExecutionProvider"]
        ratio = 0.0
        vram_limit_mb = 0
        reranker_on_gpu = False
        ner_on_gpu = False
        embed_batch = 16 if profile == "eco" else (32 if profile == "balanced" else (48 if profile == "auto" else 64))
        rerank_batch = 8 if profile == "eco" else (16 if profile in {"balanced", "auto"} else 24)
        embed_concurrency = 1 if budget_cores < 6 or profile == "eco" else 2

    cal_matches_provider = eff_cal is not None and eff_cal.get("best_provider") == onnx_provider_name
    if cal_matches_provider and profile != "eco":
        cal_conc = _safe_pos_int(eff_cal.get("best_embed_concurrency"), 1, 4)
        if cal_conc is not None:
            embed_concurrency = cal_conc

    ram_worker_cap = max(1, int(max(1024, hw.total_ram_mb - 2048) // 1536))
    if ingest_sequential:
        ingest_workers = 1
    elif user_max_workers > 0:
        ingest_workers = max(1, min(16, user_max_workers, max(1, ram_worker_cap + 1)))
    else:
        ingest_workers = max(1, min(budget_cores, ram_worker_cap, worker_cap))

    if user_ocr_pool < 0 or os.environ.get("PYTEST_CURRENT_TEST") or hw.total_ram_mb < 4096:
        ocr_pool_size = 0
    elif user_ocr_pool > 0:
        ocr_pool_size = max(0, min(8, user_ocr_pool, max(1, ingest_workers)))
    else:
        ocr_pool_size = max(1, min(ingest_workers, max(1, budget_cores // 3), pool_cap))

    if user_ocr_workers > 0:
        ocr_workers = max(1, min(budget_cores, user_ocr_workers))
    else:
        ocr_workers = max(1, budget_cores // max(1, ocr_pool_size))

    cal_thr = _safe_pos_int(eff_cal.get("best_onnx_threads"), 1, budget_cores) if cal_matches_provider else None
    if user_onnx_threads > 0:
        onnx_threads = max(1, min(budget_cores, user_onnx_threads))
    elif cal_thr is not None:
        onnx_threads = cal_thr
    elif active_device == "gpu":
        onnx_threads = max(1, min(4, budget_cores))
    else:
        onnx_threads = max(1, min(12, budget_cores // max(1, embed_concurrency)))

    if user_embed_batch > 0:
        embed_batch = max(4, min(1024, user_embed_batch))
    elif cal_matches_provider and profile != "eco":
        cal_bs = _safe_pos_int(eff_cal.get("best_embed_batch_size"), 4, 1024)
        if cal_bs is not None:
            embed_batch = cal_bs
    if user_rerank_batch > 0:
        rerank_batch = max(2, min(256, user_rerank_batch))

    min_free_ram_mb = min(max(128, user_min_free_ram), max(256, int(hw.total_ram_mb * 0.25)))
    large_file_concurrency = 2 if (hw.total_ram_mb >= 24576 and ingest_workers >= 4) else 1

    return ComputePlan(
        profile=profile,
        requested_device=requested_device,
        active_device=active_device,
        vram_tier=vram_tier,
        onnx_providers=onnx_providers,
        onnx_provider_name=onnx_provider_name,
        onnx_threads=onnx_threads,
        ingest_workers=ingest_workers,
        ocr_pool_size=ocr_pool_size,
        ocr_workers=ocr_workers,
        embed_batch_size=embed_batch,
        rerank_batch_size=rerank_batch,
        embed_concurrency=embed_concurrency,
        reranker_on_gpu=reranker_on_gpu,
        ner_on_gpu=ner_on_gpu,
        vram_limit_ratio=round(ratio, 3),
        vram_limit_mb=vram_limit_mb,
        min_free_ram_mb=min_free_ram_mb,
        large_file_mb=large_file_mb,
        large_file_concurrency=large_file_concurrency,
        parse_timeout_sec=parse_timeout_sec,
        gpu_oom_fallback=gpu_oom_fallback,
        batch_cooldown_ms=cooldown_ms,
        reserve_cores=reserve_cores,
        budget_cores=budget_cores,
    )


def get_compute_plan(cfg: Any | None = None, *, force_refresh_hw: bool = False) -> ComputePlan:
    hw = detect_hardware(force_refresh=force_refresh_hw)
    return build_compute_plan(hw, cfg=cfg, guard=_GUARD)
