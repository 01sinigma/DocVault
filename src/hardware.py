"""Hardware profiler, VRAM-aware compute planner, and runtime resource guardrails."""

from __future__ import annotations

import ctypes
import gc
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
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

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ort_providers"] = list(self.ort_providers)
        return data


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

    def cache_key(self) -> tuple[Any, ...]:
        return (
            self.profile,
            self.active_device,
            self.onnx_provider_name,
            self.onnx_threads,
            self.ingest_workers,
            self.ocr_pool_size,
            self.ocr_workers,
            self.embed_batch_size,
            self.rerank_batch_size,
            self.embed_concurrency,
            self.reranker_on_gpu,
            self.ner_on_gpu,
            self.vram_limit_mb,
            self.parse_timeout_sec,
        )


def _run_cmd_text(cmd: list[str], *, timeout: float = 3.0) -> str:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def get_physical_cores(logical: int) -> int:
    safe_logical = max(1, int(logical or 1))
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        out = _run_cmd_text(["sysctl", "-n", "hw.physicalcpu"], timeout=2.0)
        if out.isdigit() and int(out) > 0:
            return min(safe_logical, int(out))
    elif sys_name == "linux":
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
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        total = max(512, int(vm.total // (1024 * 1024)))
        avail = max(0, min(total, int(vm.available // (1024 * 1024))))
        return total, avail
    except Exception:
        pass

    sys_name = platform.system().lower()
    if sys_name == "darwin":
        try:
            total_raw = _run_cmd_text(["sysctl", "-n", "hw.memsize"], timeout=2.0)
            total_mb = int(total_raw) // (1024 * 1024) if total_raw.isdigit() else 0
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
                return total_mb, min(total_mb, max(64, avail_mb))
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
        ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
        timeout=3.0,
    )
    if not out:
        return None
    gpus: list[tuple[str, int, int]] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        name = parts[0]
        try:
            total = int(float(parts[1]))
            free = int(float(parts[2]))
        except ValueError:
            continue
        if total > 0:
            gpus.append((name, total, max(0, free)))
    if not gpus:
        return None
    best = max(gpus, key=lambda item: item[1])
    return {
        "vendor": "nvidia",
        "name": best[0],
        "count": len(gpus),
        "vram_total_mb": best[1],
        "vram_free_mb": best[2],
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
        best: tuple[str, int, int] | None = None
        for idx in range(count):
            props = torch.cuda.get_device_properties(idx)
            total_mb = int(props.total_memory // (1024 * 1024))
            free_mb = total_mb
            try:
                free_b, _ = torch.cuda.mem_get_info(idx)
                free_mb = int(free_b // (1024 * 1024))
            except Exception:
                pass
            cand = (str(props.name), total_mb, max(0, free_mb))
            if best is None or cand[1] > best[1]:
                best = cand
        if best is None:
            return None
        return {
            "vendor": _infer_vendor(best[0]) or "nvidia",
            "name": best[0],
            "count": count,
            "vram_total_mb": best[1],
            "vram_free_mb": best[2],
        }
    except Exception:
        return None


def _probe_linux_amd() -> dict[str, Any] | None:
    if shutil.which("rocm-smi"):
        out = _run_cmd_text(["rocm-smi", "--showmeminfo", "vram", "--csv"], timeout=3.0)
        if out:
            totals: list[int] = []
            used_vals: list[int] = []
            for line in out.splitlines()[1:]:
                nums = re.findall(r"\d+", line)
                if len(nums) >= 2:
                    t_b = int(nums[-2])
                    u_b = int(nums[-1])
                    if t_b > 128 * 1024 * 1024:
                        totals.append(t_b // (1024 * 1024))
                        used_vals.append(u_b // (1024 * 1024))
            if totals:
                best_idx = max(range(len(totals)), key=lambda i: totals[i])
                return {
                    "vendor": "amd",
                    "name": "AMD ROCm GPU",
                    "count": len(totals),
                    "vram_total_mb": totals[best_idx],
                    "vram_free_mb": max(0, totals[best_idx] - used_vals[best_idx]),
                }
    drm_root = Path("/sys/class/drm")
    if drm_root.is_dir():
        best_total = 0
        best_free = 0
        count = 0
        for total_file in sorted(drm_root.glob("card*/device/mem_info_vram_total")):
            try:
                t_b = int(total_file.read_text(encoding="utf-8").strip())
                if t_b < 256 * 1024 * 1024:
                    continue
                count += 1
                used_file = total_file.with_name("mem_info_vram_used")
                u_b = int(used_file.read_text(encoding="utf-8").strip()) if used_file.is_file() else 0
                t_mb = t_b // (1024 * 1024)
                f_mb = max(0, (t_b - u_b) // (1024 * 1024))
                if t_mb > best_total:
                    best_total = t_mb
                    best_free = f_mb
            except Exception:
                continue
        if count > 0 and best_total > 0:
            return {
                "vendor": "amd",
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
        "if ($n -and $m) { $items += \"$n|$([int64]($m / 1MB))\" } }; "
        "if ($items.Count -eq 0) { "
        "Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | ForEach-Object { "
        "if ($_.Name -and $_.AdapterRAM) { $items += \"$($_.Name)|$([int64]($_.AdapterRAM / 1MB))\" } } }; "
        "$items -join \"`n\""
    )
    out = _run_cmd_text(["powershell", "-NoProfile", "-Command", ps_script], timeout=4.0)
    if not out:
        return None
    best: tuple[str, int, str] | None = None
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
        count += 1
        if best is None or mb > best[1]:
            best = (name, mb, vendor)
    if best is None:
        return None
    return {
        "vendor": best[2],
        "name": best[0],
        "count": count,
        "vram_total_mb": best[1],
        "vram_free_mb": best[1],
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
        "vram_total_mb": vram_total_mb,
        "vram_free_mb": int(info["vram_free_mb"]),
        "gpu_runtime_available": runtime_ok,
        "gpu_provider": gpu_provider,
        "gpu_detected_without_runtime": (not runtime_ok and vram_total_mb >= 2048),
    }


_HW_LOCK = threading.Lock()
_HW_CACHE: HardwareProfile | None = None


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
        )
        _HW_CACHE = prof
        return prof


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
        self._sem_locks: dict[tuple[str, int], threading.BoundedSemaphore] = {}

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
        with self._lock:
            self._gpu_oom_count += 1
            if force_open or self._gpu_oom_count >= self._gpu_oom_threshold:
                self._gpu_circuit_open_until = time.monotonic() + self._gpu_cooldown_sec
                self._gpu_circuit_reason = str(reason or "gpu_oom")[:240]
                return True
            return False

    def reset_gpu_circuit(self) -> None:
        with self._lock:
            self._gpu_oom_count = 0
            self._gpu_circuit_open_until = 0.0
            self._gpu_circuit_reason = ""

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
            gc.collect()
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.35)
            with self._lock:
                self._ram_cache_ts = 0.0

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
        total_mb, avail_mb = self._cached_ram(max_age_sec=2.0)
        with self._lock:
            now = time.monotonic()
            circuit_open = self._gpu_circuit_open_until > now
            return {
                "total_ram_mb": total_mb,
                "available_ram_mb": avail_mb,
                "gpu_circuit_open": circuit_open,
                "gpu_circuit_reason": self._gpu_circuit_reason if circuit_open else "",
                "gpu_oom_count": self._gpu_oom_count,
                "ram_throttle_count": self._ram_throttle_count,
                "parse_timeout_count": self._parse_timeout_count,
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


def _gpu_provider_entry(provider_name: str, vram_limit_mb: int) -> list[Any]:
    if provider_name == "CUDAExecutionProvider":
        opts: dict[str, Any] = {
            "device_id": 0,
            "arena_extend_strategy": "kSameAsRequested",
            "cudnn_conv_algo_search": "HEURISTIC",
        }
        if vram_limit_mb > 0:
            opts["gpu_mem_limit"] = str(int(vram_limit_mb) * 1024 * 1024)
        return [(provider_name, opts), "CPUExecutionProvider"]
    if provider_name == "ROCMExecutionProvider":
        opts = {"device_id": 0}
        if vram_limit_mb > 0:
            opts["gpu_mem_limit"] = str(int(vram_limit_mb) * 1024 * 1024)
        return [(provider_name, opts), "CPUExecutionProvider"]
    if provider_name == "DmlExecutionProvider":
        return [(provider_name, {"device_id": 0}), "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def build_compute_plan(
    hw: HardwareProfile,
    cfg: Any | None = None,
    *,
    guard: ResourceGuard | None = None,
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
        onnx_providers = _gpu_provider_entry(onnx_provider_name, vram_limit_mb)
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

    if user_onnx_threads > 0:
        onnx_threads = max(1, min(budget_cores, user_onnx_threads))
    elif active_device == "gpu":
        onnx_threads = max(1, min(4, budget_cores))
    else:
        onnx_threads = max(1, min(12, budget_cores // max(1, embed_concurrency)))

    if user_embed_batch > 0:
        embed_batch = max(4, min(1024, user_embed_batch))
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
