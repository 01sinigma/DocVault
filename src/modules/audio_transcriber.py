"""Module: audio_transcriber — 100% local offline audio metadata & optional Whisper transcription."""

from __future__ import annotations

import importlib.util
import platform
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any, Callable

from ..model_lifecycle import TTLLazyModel

_WHISPER_CACHE_LOCK = threading.Lock()
_FASTER_WHISPER_CACHE: dict[tuple[str, str, str, bool], TTLLazyModel[Any]] = {}


def _get_cached_faster_whisper(
    model_size: str,
    compute_type: str,
    download_root: str | None,
    *,
    local_files_only: bool,
    ttl_seconds: float,
) -> TTLLazyModel[Any]:
    key = (str(model_size), str(compute_type), str(download_root or ""), bool(local_files_only))
    with _WHISPER_CACHE_LOCK:
        lazy = _FASTER_WHISPER_CACHE.get(key)
        if lazy is None:
            def _load() -> Any:
                from faster_whisper import WhisperModel  # type: ignore

                kwargs: dict[str, Any] = {
                    "device": "auto",
                    "compute_type": compute_type,
                    "download_root": download_root,
                    "local_files_only": local_files_only,
                }
                try:
                    return WhisperModel(model_size, **kwargs)
                except TypeError:
                    kwargs.pop("local_files_only", None)
                    return WhisperModel(model_size, **kwargs)

            lazy = TTLLazyModel(
                name=f"whisper:{model_size}",
                loader=_load,
                ttl_seconds=max(30.0, float(ttl_seconds or 180.0)),
            )
            _FASTER_WHISPER_CACHE[key] = lazy
        return lazy


def _has_local_mlx_whisper_cache(model_size: str, cache_dir: Path | None = None) -> bool:
    repo_dir_name = f"models--mlx-community--whisper-{model_size}-mlx"
    candidates: list[Path] = [Path.home() / ".cache" / "huggingface" / "hub" / repo_dir_name]
    if cache_dir is not None:
        candidates.append(Path(cache_dir) / repo_dir_name)
        candidates.append(Path(cache_dir) / f"whisper-{model_size}-mlx")
    for cand in candidates:
        try:
            if cand.is_dir() and any(cand.iterdir()):
                return True
        except OSError:
            continue
    return False

AUDIO_EXTENSIONS: frozenset[str] = frozenset({".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac", ".webm"})
AUDIO_MEDIA_TYPES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".webm": "audio/webm",
}


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS (or HH:MM:SS for >= 1 hour)."""
    total = max(0, int(round(float(seconds or 0.0))))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def detect_audio_backend() -> dict[str, Any]:
    """Detect installed local offline transcription engines without loading weights."""
    is_mac_arm = platform.system() == "Darwin" and platform.machine().lower() in {"arm64", "aarch64"}
    has_mlx = importlib.util.find_spec("mlx_whisper") is not None
    has_faster = importlib.util.find_spec("faster_whisper") is not None
    has_ffprobe = shutil.which("ffprobe") is not None
    has_afinfo = shutil.which("afinfo") is not None
    if is_mac_arm and has_mlx:
        preferred = "mlx_whisper"
    elif has_faster:
        preferred = "faster_whisper"
    elif has_mlx:
        preferred = "mlx_whisper"
    else:
        preferred = "metadata_only"
    return {
        "preferred_backend": preferred,
        "whisper_available": bool(has_mlx or has_faster),
        "mlx_whisper_installed": has_mlx,
        "faster_whisper_installed": has_faster,
        "ffprobe_available": has_ffprobe,
        "afinfo_available": has_afinfo,
    }


def probe_audio_duration_sec(path: Path) -> float:
    """Return audio duration in seconds using stdlib wave (.wav), ffprobe, or macOS afinfo."""
    ext = path.suffix.lower()
    if ext == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate()
                if rate > 0:
                    return round(frames / float(rate), 2)
        except Exception:
            pass
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return round(max(0.0, float(proc.stdout.strip())), 2)
        except Exception:
            pass
    afinfo = shutil.which("afinfo")
    if afinfo:
        try:
            proc = subprocess.run([afinfo, str(path)], capture_output=True, text=True, timeout=10, check=False)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if "estimated duration" in line.lower():
                        parts = line.split(":")
                        if len(parts) >= 2:
                            val = parts[1].strip().split()[0]
                            return round(max(0.0, float(val)), 2)
        except Exception:
            pass
    return 0.0


def _build_metadata_markdown(path: Path, duration_sec: float, note: str = "") -> str:
    dur_str = format_timestamp(duration_sec) if duration_sec > 0 else "unknown"
    size_kb = round(path.stat().st_size / 1024.0, 1) if path.is_file() else 0.0
    base = (
        f"# {path.stem}\n\n"
        f"- **Type:** Audio recording (`{path.suffix.lower()}`)\n"
        f"- **Duration:** {dur_str}\n"
        f"- **Size:** {size_kb} KB\n"
    )
    if note:
        return f"{base}\n> {note}\n"
    return base


def transcribe_audio_file(
    path: Path,
    cfg: Any = None,
    *,
    transcriber_fn: Callable[[Path], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Transcribe an audio file locally offline, or gracefully return metadata-only Markdown."""
    duration_sec = probe_audio_duration_sec(path)
    enabled = True
    model_size = "small"
    language = "auto"
    compute_type = "int8"
    max_duration = 7200
    cache_dir = None
    allow_download = False
    ttl_seconds = 180.0
    if cfg is not None:
        if hasattr(cfg, "is_module_enabled"):
            enabled = bool(cfg.is_module_enabled("audio_local"))
        model_size = str(getattr(cfg, "audio_model_size", "small") or "small")
        language = str(getattr(cfg, "audio_language", "auto") or "auto")
        compute_type = str(getattr(cfg, "audio_compute_type", "int8") or "int8")
        max_duration = int(getattr(cfg, "audio_max_duration_sec", 7200) or 7200)
        cache_dir = getattr(cfg, "audio_cache_dir", None)
        ttl_seconds = float(getattr(cfg, "model_idle_ttl_sec", 180) or 180)
        raw_cfg = getattr(cfg, "raw", None)
        if isinstance(raw_cfg, dict):
            allow_download = bool((raw_cfg.get("audio") or {}).get("allow_download", False))

    if not enabled:
        return {
            "ok": True,
            "backend": "disabled",
            "language": "",
            "duration_sec": duration_sec,
            "segments": [],
            "markdown": _build_metadata_markdown(
                path,
                duration_sec,
                "Local audio transcription module is disabled in settings. Enable modules.audio_local to transcribe.",
            ),
            "warning": "audio_module_disabled",
        }

    if duration_sec > max_duration > 0:
        return {
            "ok": True,
            "backend": "metadata_only",
            "language": "",
            "duration_sec": duration_sec,
            "segments": [],
            "markdown": _build_metadata_markdown(
                path,
                duration_sec,
                f"Audio duration exceeds configured max_duration_sec ({max_duration}s); stored playable file without full transcription.",
            ),
            "warning": "audio_too_long",
        }

    segments: list[dict[str, Any]] = []
    backend_used = "metadata_only"
    detected_lang = "" if language == "auto" else language

    try:
        if transcriber_fn is not None:
            raw_segs = transcriber_fn(path) or []
            for s in raw_segs:
                txt = str(s.get("text") or "").strip()
                if not txt:
                    continue
                segments.append(
                    {
                        "start_sec": float(s.get("start_sec", s.get("start", 0.0)) or 0.0),
                        "end_sec": float(s.get("end_sec", s.get("end", 0.0)) or 0.0),
                        "text": txt,
                    }
                )
            backend_used = "custom"
        else:
            rt = detect_audio_backend()
            used_mlx = False
            if rt["preferred_backend"] == "mlx_whisper" and (
                allow_download or _has_local_mlx_whisper_cache(model_size, cache_dir)
            ):
                import mlx_whisper  # type: ignore

                kwargs: dict[str, Any] = {}
                if language and language != "auto":
                    kwargs["language"] = language
                res = mlx_whisper.transcribe(str(path), path_or_hf_repo=f"mlx-community/whisper-{model_size}-mlx", **kwargs)
                detected_lang = str(res.get("language") or detected_lang)
                for s in res.get("segments") or []:
                    txt = str(s.get("text") or "").strip()
                    if txt:
                        segments.append({"start_sec": float(s.get("start") or 0.0), "end_sec": float(s.get("end") or 0.0), "text": txt})
                backend_used = "mlx_whisper"
                used_mlx = True
            if not used_mlx and rt.get("faster_whisper_installed"):
                dl_root = str(cache_dir) if cache_dir else None
                lazy_model = _get_cached_faster_whisper(
                    model_size,
                    compute_type,
                    dl_root,
                    local_files_only=not allow_download,
                    ttl_seconds=ttl_seconds,
                )
                with lazy_model.acquire() as model:
                    lang_arg = None if not language or language == "auto" else language
                    seg_iter, info = model.transcribe(str(path), language=lang_arg, vad_filter=True)
                    detected_lang = str(getattr(info, "language", "") or detected_lang)
                    if duration_sec <= 0:
                        duration_sec = round(float(getattr(info, "duration", 0.0) or 0.0), 2)
                    for s in seg_iter:
                        txt = str(getattr(s, "text", "") or "").strip()
                        if txt:
                            segments.append({"start_sec": float(s.start or 0.0), "end_sec": float(s.end or 0.0), "text": txt})
                backend_used = "faster_whisper"
    except Exception as exc:
        return {
            "ok": True,
            "backend": "metadata_only",
            "language": detected_lang,
            "duration_sec": duration_sec,
            "segments": [],
            "markdown": _build_metadata_markdown(path, duration_sec),
            "warning": f"audio_transcription_failed:{type(exc).__name__}",
        }

    if not segments and backend_used == "metadata_only":
        return {
            "ok": True,
            "backend": "metadata_only",
            "language": "",
            "duration_sec": duration_sec,
            "segments": [],
            "markdown": _build_metadata_markdown(path, duration_sec),
            "warning": (
                "Audio archived & playable offline. Install faster-whisper "
                "(or mlx-whisper on Apple Silicon) for automatic local transcription."
            ),
        }

    lines = [
        f"# {path.stem}",
        "",
        f"- **Type:** Audio transcript (`{path.suffix.lower()}`)",
        f"- **Duration:** {format_timestamp(duration_sec) if duration_sec > 0 else 'unknown'}",
        f"- **Engine:** `{backend_used}`" + (f" · **Language:** `{detected_lang}`" if detected_lang else ""),
        "",
        "## Transcript",
        "",
    ]
    for s in segments:
        lines.append(f"- **[{format_timestamp(s['start_sec'])}]** {s['text']}")
    return {
        "ok": True,
        "backend": backend_used,
        "language": detected_lang,
        "duration_sec": duration_sec,
        "segments": segments,
        "markdown": "\n".join(lines).strip() + "\n",
        "warning": "",
    }
