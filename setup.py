"""Interactive installer, model manager, offline wheelhouse preparer, and MCP config generator."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent


def _print(msg: str = "") -> None:
    print(msg, flush=True)


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{prompt}{suffix}: ").strip()
    return val if val else default


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    val = input(f"{prompt} ({hint}): ").strip().lower()
    if not val:
        return default
    return val in {"y", "yes", "д", "да", "1"}


def _os_venv_dir() -> Path:
    sys_name = platform.system().lower()
    if sys_name.startswith("darwin"):
        os_dir = ROOT_DIR / ".venv-mac"
    elif sys_name.startswith("win"):
        os_dir = ROOT_DIR / ".venv-win"
    else:
        os_dir = ROOT_DIR / ".venv-linux"
    if os_dir.exists():
        return os_dir
    legacy = ROOT_DIR / ".venv"
    return legacy if legacy.exists() else os_dir


def _venv_python() -> str:
    vdir = _os_venv_dir()
    if platform.system().lower().startswith("win"):
        cand = vdir / "Scripts" / "python.exe"
    else:
        cand = vdir / "bin" / "python"
    return str(cand) if cand.exists() else sys.executable


def _current_platform_key() -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    if sys_name.startswith("win"):
        return "win-x64"
    if sys_name.startswith("darwin"):
        return "mac-arm64" if machine in {"arm64", "aarch64"} else "mac-x64"
    return "linux-arm64" if machine in {"arm64", "aarch64"} else "linux-x64"


def _copy_vendor_ocria_runtime(cache_dir: Path) -> bool:
    plat = _current_platform_key()
    vendor_rt = ROOT_DIR / "vendor" / "ocria-runtimes" / plat
    if not vendor_rt.exists():
        return False
    dest_rt = cache_dir / "ocria-nano" / "runtime"
    dest_rt.mkdir(parents=True, exist_ok=True)
    copied = False
    for f in vendor_rt.iterdir():
        if f.is_file():
            dst = dest_rt / f.name
            shutil.copy2(f, dst)
            if not plat.startswith("win"):
                dst.chmod(0o755)
            copied = True
    return copied


def _ocria_runtime_present(cache_dir: Path) -> bool:
    """Verify that the native ONNX runtime for the current OS is present inside ocria-nano/runtime."""
    rt_dir = cache_dir / "ocria-nano" / "runtime"
    if not rt_dir.exists():
        return False
    sys_name = platform.system().lower()
    if sys_name.startswith("darwin"):
        return any(rt_dir.rglob("*.dylib"))
    if sys_name.startswith("win"):
        return any(rt_dir.rglob("*.dll"))
    return any(rt_dir.rglob("*.so*"))


def _pull_ocria_nano(cache_dir: Path, offline: bool = False) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["LITEPARSE_MODEL_DIR"] = str(cache_dir)
    os.environ["LITEPARSE_MODEL_DIR"] = str(cache_dir)
    _print(f"\n[1/3] Скачивание OCR-модели OCRia-nano в {cache_dir} ...")

    if not _ocria_runtime_present(cache_dir):
        if _copy_vendor_ocria_runtime(cache_dir) and _ocria_runtime_present(cache_dir):
            _print("  OK: Скопирован оффлайн ONNX runtime из vendor/ocria-runtimes/ для текущей ОС.")

    try:
        from liteparse import models as lp_models

        installed = [m for m in lp_models.list() if m.name == "ocria-nano" and m.complete]
        if installed and _ocria_runtime_present(cache_dir):
            _print(f"  OK: OCRia-nano уже установлена в {installed[0].path}")
            return
        if installed and not _ocria_runtime_present(cache_dir):
            if not offline:
                _print("  INFO: Найдены веса OCRia-nano от другой ОС, докачиваю нативный runtime для текущей ОС...")
    except Exception:
        installed = []

    if offline:
        missing_parts: list[str] = []
        if not installed:
            missing_parts.append("веса модели (вкл. rec_latin.u8.onnx для Linux/Windows x86_64)")
        if not _ocria_runtime_present(cache_dir):
            missing_parts.append(f"нативный ONNX runtime для {_current_platform_key()}")
        detail = ", ".join(missing_parts) if missing_parts else "проверьте LITEPARSE_MODEL_DIR"
        _print(f"  WARNING: Оффлайн-режим (--offline): OCRia-nano неполная ({detail}); сетевая загрузка отключена.")
        return

    lit_bin = Path(_venv_python()).parent / ("lit.exe" if platform.system().lower().startswith("win") else "lit")
    if lit_bin.exists():
        rc = subprocess.run([str(lit_bin), "models", "pull", "ocria-nano"], env=env).returncode
        if rc == 0:
            _print("  OK: OCRia-nano загружена через lit CLI.")
            return

    try:
        from liteparse import models as lp_models

        lp_models.pull("ocria-nano")
        _print("  OK: OCRia-nano загружена через liteparse.models.")
    except Exception as exc:
        _print(f"  WARNING: Не удалось автоматически скачать OCRia-nano: {exc}")
        _print("  Выполните вручную после установки: lit models pull ocria-nano")


def _pull_embedder(model_name: str, cache_dir: Path, offline: bool = False) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    _print(f"\n[2/3] Скачивание локального ONNX-эмбеддера ({model_name}) в {cache_dir} ...")
    try:
        from fastembed import TextEmbedding
        from src.embedder import ensure_model_registered

        ensure_model_registered(model_name)
        if offline:
            os.environ["HF_HUB_OFFLINE"] = "1"
            try:
                TextEmbedding(model_name=model_name, cache_dir=str(cache_dir), local_files_only=True)
            except TypeError:
                TextEmbedding(model_name=model_name, cache_dir=str(cache_dir))
        else:
            TextEmbedding(model_name=model_name, cache_dir=str(cache_dir))
        _print("  OK: ONNX-эмбеддер готов к оффлайн-работе.")
    except Exception as exc:
        _print(f"  WARNING: Ошибка загрузки эмбеддера: {exc}")


def _pull_gguf(repo_id: str, filename: str, llm_dir: Path) -> Path | None:
    llm_dir.mkdir(parents=True, exist_ok=True)
    dest = llm_dir / filename
    if dest.exists() and dest.stat().st_size > 100_000_000:
        _print(f"\n[3/3] Локальная GGUF-модель уже есть: {dest}")
        return dest
    _print(f"\n[3/3] Скачивание упрощённой локальной GGUF-модели {repo_id}/{filename} в {llm_dir} ...")
    _print("  (Это резервная модель 'на всякий случай' для полного оффлайна; ~2.1 ГБ)")
    try:
        from huggingface_hub import hf_hub_download

        downloaded = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            local_dir=str(llm_dir),
        )
        _print(f"  OK: Модель сохранена: {downloaded}")
        return Path(downloaded)
    except Exception as exc:
        _print(f"  WARNING: Не удалось скачать GGUF: {exc}")
        return None


def _pull_llama_server(llm_dir: Path) -> Path | None:
    """Download portable llama-server binary and shared libs into models/llm/ for current OS/arch."""
    llm_dir.mkdir(parents=True, exist_ok=True)
    sys_name = platform.system().lower()
    machine = platform.machine().lower()

    if sys_name.startswith("win"):
        target_name = "llama-server-win.exe"
        asset_tokens = ["win-cpu-x64"]
        server_names = {"llama-server.exe"}
    elif sys_name.startswith("darwin"):
        target_name = "llama-server-mac"
        if machine in {"arm64", "aarch64"}:
            asset_tokens = ["macos-arm64"]
        else:
            asset_tokens = ["macos-x64"]
        server_names = {"llama-server"}
    else:
        target_name = "llama-server-linux"
        asset_tokens = ["ubuntu-x64", "linux-x64"]
        server_names = {"llama-server"}

    dest_bin = llm_dir / target_name
    if dest_bin.exists() and dest_bin.stat().st_size > 100_000:
        _print(f"\n[llama-server] Портативный бинарник уже есть: {dest_bin}")
        return dest_bin

    _print(f"\n[llama-server] Скачивание портативного llama-server для {sys_name}/{machine} в {llm_dir} ...")
    try:
        import httpx

        with httpx.Client(follow_redirects=True, timeout=120.0) as client:
            rels = client.get("https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10").json()
            asset = None
            rel_tag = ""
            for rel in rels:
                for cand in rel.get("assets", []):
                    cname = cand.get("name", "")
                    if any(tok in cname for tok in asset_tokens) and (cname.endswith(".tar.gz") or cname.endswith(".zip")):
                        asset = cand
                        rel_tag = rel.get("tag_name", "")
                        break
                if asset:
                    break

            if not asset:
                _print("  WARNING: Не найден подходящий релиз llama-server для текущей платформы.")
                return None

            url = asset["browser_download_url"]
            _print(f"  Загрузка {asset['name']} ({rel_tag})...")
            with tempfile.TemporaryDirectory(prefix="llama_dl_") as tmpdir:
                tmp_path = Path(tmpdir)
                arc_path = tmp_path / asset["name"]
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    with arc_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                            fh.write(chunk)

                extract_dir = tmp_path / "extracted"
                extract_dir.mkdir(parents=True, exist_ok=True)
                if arc_path.name.endswith(".tar.gz"):
                    with tarfile.open(arc_path, "r:gz") as tf:
                        tf.extractall(extract_dir, filter="data")
                else:
                    with zipfile.ZipFile(arc_path, "r") as zf:
                        zf.extractall(extract_dir)

                found_server: Path | None = None
                for p in extract_dir.rglob("*"):
                    if p.name in server_names and p.is_file():
                        found_server = p
                        break
                if not found_server:
                    _print("  WARNING: Бинарник llama-server не найден внутри архива.")
                    return None

                # Copy shared libraries from the binary directory into llm_dir
                bin_parent = found_server.parent
                for lib in bin_parent.iterdir():
                    if lib.name.endswith((".dylib", ".dll")) or ".so" in lib.name:
                        dst_lib = llm_dir / lib.name
                        if dst_lib.exists() or dst_lib.is_symlink():
                            dst_lib.unlink()
                        shutil.copy2(lib, dst_lib, follow_symlinks=True)
                        if not sys_name.startswith("win"):
                            dst_lib.chmod(0o755)

                shutil.copy2(found_server, dest_bin, follow_symlinks=True)
                if not sys_name.startswith("win"):
                    dest_bin.chmod(0o755)

        ver_res = subprocess.run([str(dest_bin), "--version"], capture_output=True, text=True, timeout=15)
        if ver_res.returncode == 0:
            _print(f"  OK: {dest_bin} готов ({ver_res.stdout.strip().splitlines()[0] if ver_res.stdout.strip() else 'ok'}).")
        else:
            _print(f"  WARNING: {dest_bin} скачан, но --version вернул код {ver_res.returncode}: {ver_res.stderr.strip()}")
        return dest_bin
    except Exception as exc:
        _print(f"  WARNING: Не удалось скачать llama-server: {exc}")
        return None


def _check_llama_server(llm_dir: Path) -> None:
    sys_name = platform.system().lower()
    if sys_name.startswith("win"):
        candidates = ["llama-server-win.exe", "llama-server.exe"]
    elif sys_name.startswith("darwin"):
        candidates = ["llama-server-mac", "llama-server"]
    else:
        candidates = ["llama-server-linux", "llama-server"]

    for name in candidates:
        cand = llm_dir / name
        if cand.exists():
            _print(f"  OK: Найден портативный бинарник llama-server: {cand}")
            return

    in_path = shutil.which("llama-server")
    if in_path:
        _print(f"  OK: Найден системный llama-server: {in_path}")
        _print(f"  Совет для флешки: скопируйте бинарник в {llm_dir / candidates[0]} для работы на любом ПК.")
    else:
        _print("  INFO: Бинарник llama-server пока не найден в models/llm/.")
        _print("  Для запуска локальной GGUF-модели с флешки положите релизы llama.cpp в:")
        _print(f"    macOS:   {llm_dir / 'llama-server-mac'}")
        _print(f"    Windows: {llm_dir / 'llama-server-win.exe'}")
        _print("  (На macOS также можно: brew install llama.cpp)")


def _ensure_pip_in_venv(py_bin: str) -> bool:
    """Ensure pip is available inside the target virtual environment."""
    chk = subprocess.run([py_bin, "-m", "pip", "--version"], capture_output=True, text=True)
    if chk.returncode == 0:
        return True
    uv_bin = shutil.which("uv")
    if uv_bin:
        rc = subprocess.run([uv_bin, "pip", "install", "--python", py_bin, "pip"]).returncode
        if rc == 0:
            return True
    rc = subprocess.run([py_bin, "-m", "ensurepip", "--upgrade"]).returncode
    return rc == 0


def _prepare_offline_wheelhouse(wheelhouse_dir: Path) -> None:
    wheelhouse_dir.mkdir(parents=True, exist_ok=True)
    py_bin = _venv_python()
    _print(f"\n[offline] Скачивание Python-пакетов (.whl) в {wheelhouse_dir} ...")
    if not _ensure_pip_in_venv(py_bin):
        _print("  WARNING: Не удалось активировать pip в виртуальном окружении.")
        return
    packages = [
        ".",
        "hatchling",
        "editables",
        "pathspec",
        "pluggy",
        "packaging",
        "trove-classifiers",
        "tomlkit",
        "pytest",
        "xlwt",
    ]
    rc = subprocess.run(
        [py_bin, "-m", "pip", "download", "-d", str(wheelhouse_dir), *packages],
        cwd=str(ROOT_DIR),
    ).returncode
    if rc == 0:
        _print("  OK: Wheelhouse (текущая ОС) готов.")
    else:
        _print("  WARNING: pip download завершился с ошибкой. Проверьте интернет или pip.")


def _load_pyproject_deps_for_py311() -> list[str]:
    import tomllib

    data = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    deps: list[str] = []
    for raw in data.get("project", {}).get("dependencies", []):
        if ";" in raw:
            pkg_spec, marker = raw.split(";", 1)
            if "python_version < '3.11'" in marker or 'python_version < "3.11"' in marker:
                continue
            deps.append(pkg_spec.strip())
        else:
            deps.append(raw.strip())
    deps.extend(["hatchling", "editables", "pathspec", "pluggy", "packaging", "trove-classifiers", "tomlkit", "pytest", "xlwt"])
    return deps


def _download_stream(client, url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                fh.write(chunk)
    tmp.replace(dest)


def _prepare_all_os_uv(vendor_dir: Path) -> None:
    import httpx

    uv_root = vendor_dir / "uv"
    targets = {
        "mac-arm64": ("uv-aarch64-apple-darwin.tar.gz", "uv"),
        "mac-x64": ("uv-x86_64-apple-darwin.tar.gz", "uv"),
        "win-x64": ("uv-x86_64-pc-windows-msvc.zip", "uv.exe"),
        "linux-x64": ("uv-x86_64-unknown-linux-musl.tar.gz", "uv"),
        "linux-arm64": ("uv-aarch64-unknown-linux-musl.tar.gz", "uv"),
    }
    _print("\n[all-os 1/5] Подготовка автономных бинарников uv (macOS / Windows / Linux)...")
    with httpx.Client(follow_redirects=True, timeout=120.0) as client:
        rel = client.get("https://api.github.com/repos/astral-sh/uv/releases/latest").json()
        assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
        for plat, (asset_name, bin_name) in targets.items():
            dest_bin = uv_root / plat / bin_name
            if dest_bin.exists() and dest_bin.stat().st_size > 1_000_000:
                _print(f"  OK: uv/{plat} уже есть")
                continue
            url = assets.get(asset_name)
            if not url:
                _print(f"  WARNING: не найден asset {asset_name}")
                continue
            _print(f"  Скачивание {asset_name} ...")
            with tempfile.TemporaryDirectory(prefix="uv_dl_") as td:
                arc = Path(td) / asset_name
                _download_stream(client, url, arc)
                ex = Path(td) / "ex"
                ex.mkdir()
                if asset_name.endswith(".tar.gz"):
                    with tarfile.open(arc, "r:gz") as tf:
                        tf.extractall(ex, filter="data")
                else:
                    with zipfile.ZipFile(arc, "r") as zf:
                        zf.extractall(ex)
                found = next((p for p in ex.rglob(bin_name) if p.is_file()), None)
                if found:
                    dest_bin.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(found, dest_bin)
                    if not plat.startswith("win"):
                        dest_bin.chmod(0o755)
                    _print(f"  OK: {dest_bin}")


def _prepare_all_os_python(vendor_dir: Path) -> None:
    import httpx

    py_root = vendor_dir / "python"
    py_root.mkdir(parents=True, exist_ok=True)
    targets = {
        "mac-arm64": "aarch64-apple-darwin-install_only_stripped.tar.gz",
        "mac-x64": "x86_64-apple-darwin-install_only_stripped.tar.gz",
        "win-x64": "x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "linux-x64": "x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
        "linux-arm64": "aarch64-unknown-linux-gnu-install_only_stripped.tar.gz",
    }
    _print("\n[all-os 2/5] Подготовка автономного Python 3.11 (python-build-standalone)...")
    with httpx.Client(follow_redirects=True, timeout=180.0) as client:
        rel = client.get("https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest").json()
        assets = rel.get("assets", [])
        for plat, suffix in targets.items():
            dest = py_root / f"cpython-3.11-{plat}.tar.gz"
            if dest.exists() and dest.stat().st_size > 15_000_000:
                _print(f"  OK: {dest.name} уже есть")
                continue
            cand = next(
                (a for a in assets if a["name"].startswith("cpython-3.11.") and a["name"].endswith(suffix)),
                None,
            )
            if not cand:
                _print(f"  WARNING: не найден архив Python 3.11 для {plat} ({suffix})")
                continue
            _print(f"  Скачивание {cand['name']} -> {dest.name} ...")
            _download_stream(client, cand["browser_download_url"], dest)
            _print(f"  OK: {dest.name} ({round(dest.stat().st_size / 1e6, 1)} МБ)")


def _prepare_all_os_ocria_runtimes(vendor_dir: Path, ocria_cache_dir: Path) -> None:
    import httpx

    ort_root = vendor_dir / "ocria-runtimes"
    model_rt = ocria_cache_dir / "ocria-nano" / "runtime"
    model_rt.mkdir(parents=True, exist_ok=True)
    needed_map = {
        "mac-arm64": ("runtimes/osx-arm64/native/libonnxruntime.1.31.1.dylib", "libonnxruntime.dylib"),
        "mac-x64": ("runtimes/osx-x64/native/libonnxruntime.1.31.1.dylib", "libonnxruntime.dylib"),
        "win-x64": ("runtimes/win-x64/native/onnxruntime.dll", "onnxruntime.dll"),
        "linux-x64": ("runtimes/linux-x64/native/libonnxruntime.so", "libonnxruntime.so"),
        "linux-arm64": ("runtimes/linux-arm64/native/libonnxruntime.so", "libonnxruntime.so"),
    }
    if all((ort_root / p / out_name).exists() for p, (_, out_name) in needed_map.items()):
        _print("\n[all-os 3/5] Кросс-ОС ONNX Runtime 1.31.1 для OCRia-nano уже подготовлены.")
    else:
        _print("\n[all-os 3/5] Скачивание кросс-ОС ONNX Runtime 1.31.1 (macOS / Windows / Linux)...")
        url = "https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/1.31.1/microsoft.ml.onnxruntime.1.31.1.nupkg"
        expected_sha = "6871ccbc97f3d5bdb4095a1dcec33aa78d56f6ed8de5980ef5fa1d9f2e7c679a"
        with httpx.Client(follow_redirects=True, timeout=180.0) as client, tempfile.TemporaryDirectory(prefix="ort_dl_") as td:
            nupkg = Path(td) / "ort.nupkg"
            _download_stream(client, url, nupkg)
            actual_sha = hashlib.sha256(nupkg.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                raise RuntimeError(f"NuGet ORT SHA256 mismatch: {actual_sha} != {expected_sha}")
            with zipfile.ZipFile(nupkg, "r") as zf:
                for plat, (src_member, out_name) in needed_map.items():
                    if src_member not in zf.namelist():
                        continue
                    dst = ort_root / plat / out_name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(zf.read(src_member))
                    if not plat.startswith("win"):
                        dst.chmod(0o755)
                    _print(f"  OK: vendor/ocria-runtimes/{plat}/{out_name}")

    # Pre-seed Windows/Linux/current-mac runtime files alongside model weights (filenames do not collide)
    for plat, out_name in (("mac-arm64", "libonnxruntime.dylib"), ("win-x64", "onnxruntime.dll"), ("linux-x64", "libonnxruntime.so")):
        src = ort_root / plat / out_name
        if src.exists():
            dst = model_rt / out_name
            if not dst.exists():
                shutil.copy2(src, dst)
                if not plat.startswith("win"):
                    dst.chmod(0o755)

    # Ensure x86_64 quantized OCR weight (rec_latin.u8.onnx) is cached for air-gapped Linux/Windows x64
    u8_dest = ocria_cache_dir / "ocria-nano" / "rec_latin.u8.onnx"
    u8_expected_sha = "30cae919d054ab25a4cd161d268b3c8b54001d5a360fccb5a7c7385be3874508"
    u8_url = "https://huggingface.co/llamaindex/OCRia-nano/resolve/v1.5.0/rec_latin.u8.onnx"
    u8_ok = u8_dest.is_file() and hashlib.sha256(u8_dest.read_bytes()).hexdigest() == u8_expected_sha
    if not u8_ok:
        _print("  [all-os 3/5] Скачивание x86_64 OCR-весов rec_latin.u8.onnx (4.9 МБ)...")
        with httpx.Client(follow_redirects=True, timeout=180.0) as client:
            _download_stream(client, u8_url, u8_dest)
        actual_u8_sha = hashlib.sha256(u8_dest.read_bytes()).hexdigest()
        if actual_u8_sha != u8_expected_sha:
            u8_dest.unlink(missing_ok=True)
            raise RuntimeError(f"rec_latin.u8.onnx SHA256 mismatch: {actual_u8_sha} != {u8_expected_sha}")
        _print(f"  OK: {u8_dest.name} ({round(u8_dest.stat().st_size / 1e6, 1)} МБ)")


def _prepare_all_os_llama(llm_dir: Path) -> None:
    import httpx

    bin_root = llm_dir / "bin"
    bin_root.mkdir(parents=True, exist_ok=True)
    # Reuse already downloaded mac-arm64 server if present
    mac_dir = bin_root / "mac-arm64"
    if not (mac_dir / "llama-server").exists() and (llm_dir / "llama-server-mac").exists():
        mac_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(llm_dir / "llama-server-mac", mac_dir / "llama-server")
        (mac_dir / "llama-server").chmod(0o755)
        for dylib in llm_dir.glob("*.dylib"):
            shutil.copy2(dylib, mac_dir / dylib.name)
            (mac_dir / dylib.name).chmod(0o755)

    targets = {
        "mac-arm64": ("macos-arm64", "llama-server"),
        "win-x64": ("win-cpu-x64", "llama-server.exe"),
        "linux-x64": ("ubuntu-x64", "llama-server"),
    }
    _print("\n[all-os 4/5] Подготовка портативных бинарников llama-server (macOS / Windows / Linux)...")
    with httpx.Client(follow_redirects=True, timeout=180.0) as client:
        rels = client.get("https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10").json()
        for plat, (token, exe_name) in targets.items():
            dest_dir = bin_root / plat
            dest_exe = dest_dir / exe_name
            if dest_exe.exists() and dest_exe.stat().st_size > 40_000:
                _print(f"  OK: models/llm/bin/{plat}/{exe_name} уже есть")
                continue
            asset = None
            for rel in rels:
                for cand in rel.get("assets", []):
                    cname = cand.get("name", "")
                    if token in cname and (cname.endswith(".tar.gz") or cname.endswith(".zip")):
                        asset = cand
                        break
                if asset:
                    break
            if not asset:
                _print(f"  WARNING: не найден llama-server для {plat}")
                continue
            _print(f"  Скачивание {asset['name']} -> models/llm/bin/{plat}/ ...")
            with tempfile.TemporaryDirectory(prefix="llama_all_") as td:
                arc = Path(td) / asset["name"]
                _download_stream(client, asset["browser_download_url"], arc)
                ex = Path(td) / "ex"
                ex.mkdir()
                if arc.name.endswith(".tar.gz"):
                    with tarfile.open(arc, "r:gz") as tf:
                        tf.extractall(ex, filter="data")
                else:
                    with zipfile.ZipFile(arc, "r") as zf:
                        zf.extractall(ex)
                found = next((p for p in ex.rglob(exe_name) if p.is_file()), None)
                if found:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    for item in found.parent.iterdir():
                        if item.is_file() and (item.name == exe_name or item.name.endswith((".dylib", ".dll")) or ".so" in item.name):
                            dst = dest_dir / item.name
                            shutil.copy2(item, dst, follow_symlinks=True)
                            if not plat.startswith("win"):
                                dst.chmod(0o755)
                    _print(f"  OK: {dest_exe}")


def _prepare_all_os_wheels(wheelhouse_dir: Path) -> None:
    wheelhouse_dir.mkdir(parents=True, exist_ok=True)
    py_bin = _venv_python()
    if not _ensure_pip_in_venv(py_bin):
        _print("  WARNING: pip недоступен для скачивания кросс-ОС колёс.")
        return

    deps = _load_pyproject_deps_for_py311()
    _print("\n[all-os 5/5] Скачивание Python 3.11 колёс в wheelhouse/ для macOS + Windows + Linux...")
    _prepare_offline_wheelhouse(wheelhouse_dir)

    platform_specs = [
        ("win_amd64", ["--platform", "win_amd64"], ["pywin32>=311", "colorama", "win32-setctime"]),
        ("linux_x86_64", ["--platform", "manylinux_2_28_x86_64", "--platform", "manylinux2014_x86_64", "--platform", "manylinux_2_17_x86_64"], []),
        ("linux_aarch64", ["--platform", "manylinux_2_28_aarch64", "--platform", "manylinux2014_aarch64", "--platform", "manylinux_2_17_aarch64"], []),
        ("macosx_x86_64", ["--platform", "macosx_10_15_x86_64", "--platform", "macosx_11_0_x86_64", "--platform", "macosx_10_9_universal2"], []),
    ]
    for label, plat_flags, extra_deps in platform_specs:
        target_deps = [*deps, *extra_deps]
        _print(f"  [wheelhouse] Загрузка бинарных колёс для {label} ...")
        cmd = [
            py_bin,
            "-m",
            "pip",
            "download",
            "-d",
            str(wheelhouse_dir),
            "--only-binary=:all:",
            "--python-version",
            "3.11",
            "--implementation",
            "cp",
            "--abi",
            "cp311",
            *plat_flags,
            *target_deps,
        ]
        res = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)
        if res.returncode == 0:
            _print(f"    OK: {label} готов.")
        else:
            _print(f"    INFO: часть пакетов для {label} не имеет бинарного колеса ({res.stderr.strip().splitlines()[-1] if res.stderr.strip() else 'err'}); скачиваю доступные по одному...")
            for pkg in target_deps:
                subprocess.run(
                    [
                        py_bin,
                        "-m",
                        "pip",
                        "download",
                        "-d",
                        str(wheelhouse_dir),
                        "--only-binary=:all:",
                        "--python-version",
                        "3.11",
                        "--implementation",
                        "cp",
                        "--abi",
                        "cp311",
                        *plat_flags,
                        pkg,
                    ],
                    cwd=str(ROOT_DIR),
                    capture_output=True,
                )


def prepare_all_os_bundle(cfg) -> None:
    """Prepare complete zero-Python, offline-ready multi-OS bundle (macOS, Windows, Linux)."""
    vendor_dir = cfg.root_dir / "vendor"
    vendor_dir.mkdir(parents=True, exist_ok=True)
    _prepare_all_os_uv(vendor_dir)
    _prepare_all_os_python(vendor_dir)
    _prepare_all_os_ocria_runtimes(vendor_dir, cfg.ocria_cache_dir)
    _prepare_all_os_llama(cfg.llm_dir)
    _prepare_all_os_wheels(cfg.wheelhouse_dir)


def client_mcp_paths() -> dict[str, Path]:
    """Return standard per-client MCP config paths for the current OS."""
    home = Path.home()
    sys_name = platform.system().lower()
    if sys_name.startswith("win"):
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        claude_desktop = appdata / "Claude" / "claude_desktop_config.json"
    elif sys_name.startswith("darwin"):
        claude_desktop = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    else:
        claude_desktop = home / ".config" / "Claude" / "claude_desktop_config.json"
    return {
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "cursor": home / ".cursor" / "mcp.json",
        "claude-desktop": claude_desktop,
    }


def register_mcp_in_file(target_file: Path, server_entry: dict[str, Any]) -> Path:
    """Safely merge 'portable-doc-harness' into an existing MCP JSON config, creating a .bak backup first."""
    target_file.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if target_file.exists():
        raw_text = target_file.read_text(encoding="utf-8").strip()
        if raw_text:
            data = json.loads(raw_text)
        bak = target_file.with_name(f"{target_file.name}.bak")
        shutil.copy2(target_file, bak)
    servers = data.setdefault("mcpServers", {})
    servers["portable-doc-harness"] = server_entry
    target_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target_file


def unregister_mcp_in_file(target_file: Path) -> bool:
    """Safely remove 'portable-doc-harness' from an MCP JSON config, creating a .bak backup first."""
    if not target_file.exists():
        return False
    raw_text = target_file.read_text(encoding="utf-8").strip()
    if not raw_text:
        return False
    data = json.loads(raw_text)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "portable-doc-harness" not in servers:
        return False
    bak = target_file.with_name(f"{target_file.name}.bak")
    shutil.copy2(target_file, bak)
    servers.pop("portable-doc-harness", None)
    target_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def auto_register_detected_mcp_clients(cfg) -> list[str]:
    """Automatically register portable-doc-harness in detected MCP clients (Antigravity, Cursor, Claude Desktop)."""
    if os.environ.get("HARNESS_SKIP_AUTO_REGISTER") == "1" or os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    out_dir = generate_mcp_configs(cfg)
    registered: list[str] = []
    for client_name, target_file in client_mcp_paths().items():
        if not (target_file.exists() or target_file.parent.exists()):
            continue
        cfg_file = "cursor_mcp.json" if client_name == "cursor" else "antigravity_mcp.json"
        try:
            entry = json.loads((out_dir / cfg_file).read_text(encoding="utf-8"))["mcpServers"]["portable-doc-harness"]
            register_mcp_in_file(target_file, entry)
            registered.append(client_name)
        except Exception:
            continue
    return registered


def generate_mcp_configs(cfg) -> Path:
    """Generate ready-to-copy MCP configuration files, 1-click agent prompt, and connection guide."""
    out_dir: Path = cfg.mcp_configs_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    py_bin = _venv_python()
    root_str = str(cfg.root_dir)
    shared_env = {
        "PYTHONUTF8": "1",
        "PYTHONPATH": root_str,
        "LITEPARSE_MODEL_DIR": str(cfg.ocria_cache_dir),
    }

    agy_entry = {
        "command": py_bin,
        "args": ["-m", "src.mcp_server"],
        "env": shared_env,
    }
    cwd_entry = {
        "command": py_bin,
        "args": ["-m", "src.mcp_server"],
        "cwd": root_str,
        "env": shared_env,
    }

    agy_mcp = {"mcpServers": {"portable-doc-harness": agy_entry}}
    cwd_mcp = {"mcpServers": {"portable-doc-harness": cwd_entry}}
    agy_json = json.dumps(agy_mcp, ensure_ascii=False, indent=2)
    cwd_json = json.dumps(cwd_mcp, ensure_ascii=False, indent=2)

    (out_dir / "antigravity_mcp.json").write_text(agy_json, encoding="utf-8")
    (out_dir / "claude_desktop_mcp.json").write_text(agy_json, encoding="utf-8")
    (out_dir / "cursor_mcp.json").write_text(cwd_json, encoding="utf-8")
    (out_dir / "generic_mcp_stdio.json").write_text(cwd_json, encoding="utf-8")

    offline_entry = {
        "command": py_bin,
        "args": ["-m", "src.mcp_server", "--allow-local-only"],
        "cwd": root_str,
        "env": shared_env,
    }
    offline_json = json.dumps({"mcpServers": {"portable-doc-harness": offline_entry}}, ensure_ascii=False, indent=2)
    (out_dir / "offline_local_mcp.json").write_text(offline_json, encoding="utf-8")
    (out_dir / "OFFLINE_MCP_WARNING.txt").write_text(
        "ВНИМАНИЕ ПО ПРИВАТНОСТИ MCP (ОНЛАЙН vs ОФФЛАЙН)\n"
        "==================================================\n\n"
        "1. К этой системе через MCP может подключиться любой агент или харнес.\n"
        "2. Если вы используете ОНЛАЙН/облачную модель (Claude, Gemini, GPT и т.п.),\n"
        "   содержимое обычных документов (standard) при чтении уходит на сервер провайдера модели.\n"
        "   Поэтому личные файлы кладите в INBOX_DROP_HERE/_PRIVATE/ (или помечайте local_only в Web UI):\n"
        "   стандартные MCP-конфиги (.mcp.json, antigravity_mcp.json, cursor_mcp.json) их ПОЛНОСТЬЮ СКРЫВАЮТ.\n"
        "3. Конфиг offline_local_mcp.json запускает сервер с флагом --allow-local-only и открывает\n"
        "   приватные документы local_only по MCP. Используйте его ТОЛЬКО для 100% локальных оффлайн-моделей\n"
        "   и харнесов (Ollama, LM Studio, llama.cpp и др.), которые не отправляют данные в интернет!\n",
        encoding="utf-8",
    )

    # Project-scoped MCP configs inside the repository root (zero global pollution)
    register_mcp_in_file(cfg.root_dir / ".mcp.json", cwd_entry)
    register_mcp_in_file(cfg.root_dir / ".cursor" / "mcp.json", cwd_entry)
    vscode_mcp_path = cfg.root_dir / ".vscode" / "mcp.json"
    vscode_mcp_path.parent.mkdir(parents=True, exist_ok=True)
    vscode_data: dict[str, Any] = {}
    if vscode_mcp_path.exists():
        try:
            vscode_data = json.loads(vscode_mcp_path.read_text(encoding="utf-8") or "{}")
        except Exception:
            vscode_data = {}
    vscode_data.setdefault("servers", {})["portable-doc-harness"] = {
        "type": "stdio",
        "command": py_bin,
        "args": ["-m", "src.mcp_server"],
        "cwd": root_str,
        "env": shared_env,
    }
    vscode_mcp_path.write_text(json.dumps(vscode_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    claude_cmd = (
        f'claude mcp add -e PYTHONUTF8=1 -e PYTHONPATH="{root_str}" '
        f'-e LITEPARSE_MODEL_DIR="{cfg.ocria_cache_dir}" '
        f'portable-doc-harness -- "{py_bin}" -m src.mcp_server'
    )
    (out_dir / "claude_code_command.txt").write_text(
        f"# Запустите из папки {root_str}:\ncd \"{root_str}\" && {claude_cmd}\n",
        encoding="utf-8",
    )

    is_win = platform.system().lower().startswith("win")
    install_cmd = "install.bat --offline" if is_win else "./install.sh --offline"
    online_install_cmd = "install.bat --non-interactive" if is_win else "./install.sh --non-interactive"
    paths = client_mcp_paths()

    agent_prompt = (
        f"Подключи локальный архив документов DocVault (portable-doc-harness) по MCP и проверь его готовность.\n"
        f"Папка проекта: {root_str}\n\n"
        f"Сделай по шагам:\n"
        f"1. Если окружение '{py_bin}' ещё не создано (например, после переноса на новый ПК), установи его командой:\n"
        f"   cd \"{root_str}\" && ({install_cmd} || {online_install_cmd})\n"
        f"2. Перегенерируй пути MCP и запусти самопроверку:\n"
        f"   \"{py_bin}\" \"{cfg.root_dir / 'setup.py'}\" --mcp-configs --verify\n"
        f"3. Аккуратно добавь (merge) ключ \"portable-doc-harness\" в мой MCP-конфиг, НЕ удаляя существующие серверы.\n"
        f"   Либо выполни: \"{py_bin}\" \"{cfg.root_dir / 'setup.py'}\" --register-mcp antigravity\n"
        f"   (Для Cursor: --register-mcp cursor; для Claude Desktop: --register-mcp claude-desktop; для Claude Code: {claude_cmd})\n"
        f"   Готовый JSON для Antigravity / Claude Desktop:\n{agy_json}\n"
        f"4. Прочитай регламент {cfg.root_dir / 'AGENT_RULES.md'} и вызови get_harness_status() + list_needs_review().\n"
    )
    (out_dir / "PASTE_TO_AGENT_PROMPT.txt").write_text(agent_prompt, encoding="utf-8")

    connect_md = (
        f"# Как подключить DocVault (`portable-doc-harness`) на этом компьютере\n\n"
        f"## Способ 1: Отправить агенту одно сообщение (он всё настроит сам)\n"
        f"Скопируйте содержимое файла `{out_dir / 'PASTE_TO_AGENT_PROMPT.txt'}` и отправьте вашему AI-агенту.\n\n"
        f"## Способ 2: Автоматическая регистрация одной командой\n"
        f"- Antigravity: `\"{py_bin}\" setup.py --register-mcp antigravity`\n"
        f"- Cursor: `\"{py_bin}\" setup.py --register-mcp cursor`\n"
        f"- Claude Desktop: `\"{py_bin}\" setup.py --register-mcp claude-desktop`\n"
        f"- Claude Code: `{claude_cmd}`\n\n"
        f"## Способ 3: Куда вставить JSON вручную\n"
        f"- **Antigravity:** `{paths['antigravity']}` (из `antigravity_mcp.json`)\n"
        f"- **Claude Desktop:** `{paths['claude-desktop']}` (из `claude_desktop_mcp.json`)\n"
        f"- **Cursor:** `{paths['cursor']}` (из `cursor_mcp.json`)\n\n"
        f"## Куда складывать документы (автосортировка) и приватность\n"
        f"- **Быстрый сброс с автосортировкой:** папка `INBOX_DROP_HERE/` в корне (или сразу в её подпапки тем `Договоры/`, `Финансы/`, `Госорганы_и_Справки/` и др.) либо `data/inbox/`.\n"
        f"- **Приватные файлы (`local_only`):** папка `INBOX_DROP_HERE/_PRIVATE/` — файлы сразу скрываются от облачного MCP и видны только в Web UI или через 100% локальный оффлайн-MCP (`offline_local_mcp.json`).\n"
        f"- **Важное предупреждение:** к MCP может подключиться любой агент; если используете онлайн-модель, открытые (`standard`) документы отправляются её провайдеру.\n"
        f"- **Веб-интерфейс (Markdown, таблицы, теги, VLM-страницы, граф Obsidian):** запустите `{'start.bat' if is_win else './start.sh'}` и откройте `http://127.0.0.1:8765`.\n"
    )
    (out_dir / "CONNECT_HERE.md").write_text(connect_md, encoding="utf-8")
    return out_dir


def print_mcp_instructions(cfg, out_dir: Path) -> None:
    py_bin = _venv_python()
    snippet = (out_dir / "antigravity_mcp.json").read_text(encoding="utf-8")
    paths = client_mcp_paths()
    if os.name == "nt":
        web_cmd = "start.bat"
    elif sys.platform == "darwin":
        web_cmd = "./start.sh (или двойной клик по Start_Mac.command)"
    else:
        web_cmd = "./start.sh"
    _print("\n" + "=" * 70)
    _print("ГОТОВО! DOCVAULT (PORTABLE DOCUMENT HARNESS) НАСТРОЕН, КАК ПОДКЛЮЧИТЬ:")
    _print("=" * 70)
    _print("Проектные MCP-конфиги уже созданы внутри папки проекта (без глобальной записи в ~/):")
    _print(f"  • {cfg.root_dir / '.mcp.json'} (Claude Code / Antigravity / MCP — cloud-safe, скрывает local_only)")
    _print(f"  • {cfg.root_dir / '.cursor' / 'mcp.json'} (Cursor — cloud-safe)")
    _print(f"  • {cfg.root_dir / '.vscode' / 'mcp.json'} (VS Code / Copilot / Codex — cloud-safe)")
    _print(f"  • {out_dir / 'offline_local_mcp.json'} (ТОЛЬКО для 100% локальных оффлайн-моделей/харнесов — открывает local_only)")
    _print(f"Все шаблоны и промпт сохранены в: {out_dir}\n")
    _print("ПРИВАТНОСТЬ MCP (ВАЖНО):")
    _print("  • Подключиться через MCP может любой агент/харнес; при работе онлайн данные standard уходят провайдеру LLM.")
    _print("  • Особо личные файлы кладите в INBOX_DROP_HERE/_PRIVATE/ (или помечайте local_only в Web UI).")
    _print("ВАРИАНТ 1 (открыть папку проекта в агенте — проектный MCP подхватится сам)")
    _print(f"  Промпт для проверки: {out_dir / 'PASTE_TO_AGENT_PROMPT.txt'}")
    _print("  Если нужно прописать глобально или удалить глобальный дубль:")
    _print(f"    {py_bin} setup.py --register-mcp antigravity   (или --unregister-mcp antigravity)\n")
    _print("ВАРИАНТ 2 (вручную — скопируйте JSON в ваш MCP-клиент):")
    _print(f"  • Antigravity:    {paths['antigravity']}")
    _print(f"  • Cursor:         {paths['cursor']}")
    _print(f"  • Claude Desktop: {paths['claude-desktop']}")
    _print(f"  • Claude Code:    см. {out_dir / 'claude_code_command.txt'}\n")
    _print(snippet)
    _print(f"\nВеб-интерфейс (Markdown, таблицы, теги, поиск, граф Obsidian): {web_cmd} -> http://127.0.0.1:8765")
    _print("Куда загружать файлы: INBOX_DROP_HERE/ (_PRIVATE/ для личных), data/inbox/ или перетащите в Web UI.")
    _print("Перед извлечением флешки: нажмите «Безопасное извлечение» в Web UI или выполните --backup.")
    _print("Инструкция для агента: AGENT_RULES.md | Памятка переноса: CONNECT_AGENT.md")
    _print("=" * 70)


def verify_installation(cfg) -> dict[str, Any]:
    """Run live checks across Python env, OCRia-nano, embedder, SQLite DB, MCP configs, and optional offline stack."""
    from src.db import HarnessDB
    from src.embedder import LocalEmbedder

    checks: dict[str, Any] = {"ok": True, "errors": [], "warnings": []}
    py_bin = Path(_venv_python())
    checks["python_bin"] = str(py_bin)
    if not py_bin.exists():
        checks["ok"] = False
        checks["errors"].append(f"Не найден Python окружения: {py_bin}")

    os.environ["LITEPARSE_MODEL_DIR"] = str(cfg.ocria_cache_dir)
    try:
        from liteparse import models as lp_models

        installed = [m for m in lp_models.list() if m.name == "ocria-nano" and m.complete]
        rt_ok = _ocria_runtime_present(cfg.ocria_cache_dir)
        checks["ocria_nano_ok"] = bool(installed and rt_ok)
        if not checks["ocria_nano_ok"]:
            checks["ok"] = False
            checks["errors"].append(f"OCRia-nano или нативный runtime не найден в {cfg.ocria_cache_dir}")
    except Exception as exc:
        checks["ocria_nano_ok"] = False
        checks["ok"] = False
        checks["errors"].append(f"Ошибка проверки liteparse/ocria-nano: {exc}")

    try:
        emb = LocalEmbedder(cfg.embedding_model_name, cfg.embedder_cache_dir)
        vec = emb.embed_query("проверка локального эмбеддера")
        checks["embedder_dim"] = int(len(vec))
        if int(len(vec)) != cfg.embedding_dimensions:
            checks["ok"] = False
            checks["errors"].append(f"Неверная размерность эмбеддинга: {len(vec)} != {cfg.embedding_dimensions}")
    except Exception as exc:
        checks["embedder_dim"] = 0
        checks["ok"] = False
        checks["errors"].append(f"Ошибка ONNX-эмбеддера: {exc}")

    try:
        from src.crypto_vault import resolve_runtime_db_path

        db_target = resolve_runtime_db_path(cfg) if (not cfg.encrypt_vault or cfg.resolve_master_key()) else cfg.db_path
        db = HarnessDB(db_target, embedding_dim=cfg.embedding_dimensions)
        stats = db.get_stats()
        checks["db_stats"] = stats
        if not stats.get("trigram_enabled"):
            checks["warnings"].append("SQLite FTS5 trigram недоступен в текущей сборке SQLite.")
        if not stats.get("sqlite_vec_enabled"):
            checks["warnings"].append("sqlite-vec не загрузился (будет использован numpy-фолбэк).")
        if stats.get("tag_types", 0) < 17:
            checks["ok"] = False
            checks["errors"].append("Таблица tag_definitions не инициализирована (ожидается >= 17 базовых правил).")
        integ = db.check_integrity(cfg.root_dir)
        checks["db_integrity"] = integ
        if not integ["ok"]:
            checks["ok"] = False
            checks["errors"].append(f"Нарушение целостности БД/файлов: {integ}")
    except Exception as exc:
        checks["ok"] = False
        checks["errors"].append(f"Ошибка БД: {exc}")

    drop_inboxes_ok = all(p.is_dir() for p in cfg.all_inbox_dirs)
    checks["inbox_dirs"] = [str(p) for p in cfg.all_inbox_dirs]
    checks["drop_inboxes_ok"] = drop_inboxes_ok
    if not drop_inboxes_ok:
        checks["ok"] = False
        checks["errors"].append("Не созданы папки входящего импорта (data/inbox / INBOX_DROP_HERE).")

    agy_cfg_path = cfg.mcp_configs_dir / "antigravity_mcp.json"
    prompt_path = cfg.mcp_configs_dir / "PASTE_TO_AGENT_PROMPT.txt"
    if agy_cfg_path.exists() and prompt_path.exists():
        parsed_mcp = json.loads(agy_cfg_path.read_text(encoding="utf-8"))
        cmd = parsed_mcp.get("mcpServers", {}).get("portable-doc-harness", {}).get("command", "")
        checks["mcp_config_ok"] = bool(cmd and Path(cmd).exists())
        if not checks["mcp_config_ok"]:
            checks["ok"] = False
            checks["errors"].append(f"MCP command не существует: {cmd}")
    else:
        checks["mcp_config_ok"] = False
        checks["ok"] = False
        checks["errors"].append("Отсутствуют сгенерированные файлы в generated_mcp_configs/")

    proj_mcp_files = [
        cfg.root_dir / ".mcp.json",
        cfg.root_dir / ".cursor" / "mcp.json",
        cfg.root_dir / ".vscode" / "mcp.json",
    ]
    checks["project_mcp_files"] = [str(p) for p in proj_mcp_files]
    checks["project_mcp_ok"] = all(p.is_file() for p in proj_mcp_files)

    wheels_cnt = len(list(cfg.wheelhouse_dir.glob("*.whl")))
    gguf_file = cfg.llm_dir / cfg.raw.get("llm", {}).get("profiles", {}).get("local_gguf", {}).get("hf_filename", "")
    llama_exists = any((cfg.llm_dir / n).exists() for n in ("llama-server-mac", "llama-server-win.exe", "llama-server-linux", "llama-server")) or (cfg.llm_dir / "bin").exists()
    vendor_dir = cfg.root_dir / "vendor"
    checks["optional_offline"] = {
        "wheelhouse_wheels": wheels_cnt,
        "gguf_present": gguf_file.is_file(),
        "llama_server_present": llama_exists,
    }
    checks["all_os_bundle"] = {
        "uv_platforms": sorted(p.name for p in (vendor_dir / "uv").iterdir() if p.is_dir()) if (vendor_dir / "uv").exists() else [],
        "python_archives": sorted(p.name for p in (vendor_dir / "python").glob("cpython-*.tar.gz")) if (vendor_dir / "python").exists() else [],
        "ocria_runtimes": sorted(p.name for p in (vendor_dir / "ocria-runtimes").iterdir() if p.is_dir()) if (vendor_dir / "ocria-runtimes").exists() else [],
        "ocria_x86_u8_present": (cfg.ocria_cache_dir / "ocria-nano" / "rec_latin.u8.onnx").is_file(),
        "test_wheels_present": any(cfg.wheelhouse_dir.glob("pytest-*.whl")) and any(cfg.wheelhouse_dir.glob("xlwt-*.whl")),
        "llama_platforms": sorted(p.name for p in (cfg.llm_dir / "bin").iterdir() if p.is_dir()) if (cfg.llm_dir / "bin").exists() else [],
    }
    return checks


def run_doctor(cfg) -> dict[str, Any]:
    """Return full cross-OS system diagnostics, missing items, and MCP client registration status."""
    base = verify_installation(cfg)
    mcp_clients: dict[str, dict[str, Any]] = {}
    for client_name, target_file in client_mcp_paths().items():
        detected = target_file.exists() or target_file.parent.exists()
        registered = False
        if target_file.exists():
            try:
                data = json.loads(target_file.read_text(encoding="utf-8") or "{}")
                registered = "portable-doc-harness" in data.get("mcpServers", {})
            except Exception:
                registered = False
        mcp_clients[client_name] = {
            "detected": detected,
            "registered": registered,
            "config_path": str(target_file),
        }

    missing: list[str] = []
    recommendations: list[str] = []
    if not base.get("ocria_nano_ok"):
        missing.append("ocria-nano (веса или нативный ONNX runtime)")
        recommendations.append("Запустите: python setup.py --sync")
    if int(base.get("embedder_dim") or 0) <= 0:
        missing.append("ONNX-эмбеддер intfloat/multilingual-e5-small")
        recommendations.append("Запустите: python setup.py --sync")
    if not base.get("db_integrity", {}).get("ok", True):
        missing.append("Целостность базы harness.db")
        recommendations.append("Проверьте логи и выполните резервное копирование.")
    if not base.get("all_os_bundle", {}).get("ocria_x86_u8_present", False):
        missing.append("rec_latin.u8.onnx (для air-gapped Linux/Windows x64)")

    if cfg.encrypt_vault and not cfg.resolve_master_key():
        base["ok"] = False
        missing.append(f"Переменная шифрования {cfg.master_key_env}")
        base.setdefault("errors", []).append(f"Включено encrypt_vault=true, но переменная {cfg.master_key_env} не задана.")

    global_registered = [name for name, info in mcp_clients.items() if info["registered"]]
    if not base.get("project_mcp_ok") and not global_registered:
        recommendations.append("Подключите MCP-клиент: python setup.py --mcp-configs (или --register-mcp antigravity)")
    elif base.get("project_mcp_ok") and global_registered:
        rec_msg = (
            f"Обнаружен глобальный MCP-дубль ({', '.join(global_registered)}) поверх проектного .mcp.json. "
            f"Для изоляции только внутри папки удалите дубль: python setup.py --unregister-mcp {global_registered[0]}"
        )
        recommendations.append(rec_msg)
        base.setdefault("warnings", []).append(rec_msg)

    docs_count = int((base.get("db_stats") or {}).get("documents", 0))
    if docs_count >= 150 and not cfg.reranker_enabled:
        recommendations.append("Архив >= 150 документов — рекомендуется включить реранкер: python setup.py --download-reranker")

    latest_backup: dict[str, Any] | None = None
    if cfg.backups_dir.exists():
        b_files = sorted(cfg.backups_dir.glob("harness_*.db*"), key=lambda p: p.stat().st_mtime, reverse=True)
        if b_files:
            newest = b_files[0]
            age_hours = round((time.time() - newest.stat().st_mtime) / 3600.0, 1)
            latest_backup = {"filename": newest.name, "age_hours": age_hours}
    if docs_count > 0 and latest_backup is None:
        recommendations.append("В архиве есть документы, но резервная копия ещё не создана — нажмите «Бэкап БД» или выполните --backup.")

    from src.reranker import LocalReranker

    rerank_inst = LocalReranker(
        enabled=cfg.reranker_enabled,
        backend=cfg.reranker_backend,
        model_name=cfg.reranker_model_name,
        cache_dir=cfg.reranker_cache_dir,
        llama_url=cfg.reranker_llama_url,
    )

    return {
        "ok": bool(base.get("ok")),
        "platform": _current_platform_key(),
        "os": platform.system(),
        "arch": platform.machine(),
        "python_version": platform.python_version(),
        "python_bin": base.get("python_bin"),
        "active_llm_profile": cfg.active_llm_profile_name,
        "enforce_local_only_in_mcp": cfg.enforce_local_only_in_mcp,
        "allow_offline_mcp_override": cfg.allow_offline_mcp_override,
        "encrypt_vault": cfg.encrypt_vault,
        "master_key_set": bool(cfg.resolve_master_key()),
        "latest_backup": latest_backup,
        "global_mcp_registered": global_registered,
        "reranker": {
            "enabled": cfg.reranker_enabled,
            "backend": cfg.reranker_backend,
            "model_name": cfg.reranker_model_name,
            "cached": rerank_inst.is_cached(),
        },
        "performance": {
            "model_idle_ttl_sec": cfg.model_idle_ttl_sec,
            "ingest_sequential": cfg.ingest_sequential,
        },
        "ocria_nano_ok": base.get("ocria_nano_ok"),
        "embedder_dim": base.get("embedder_dim"),
        "db_stats": base.get("db_stats"),
        "db_integrity": base.get("db_integrity"),
        "mcp_config_ok": base.get("mcp_config_ok"),
        "project_mcp_ok": base.get("project_mcp_ok"),
        "project_mcp_files": base.get("project_mcp_files"),
        "optional_offline": base.get("optional_offline"),
        "all_os_bundle": base.get("all_os_bundle"),
        "mcp_clients": mcp_clients,
        "missing": missing,
        "recommendations": recommendations,
        "errors": base.get("errors", []),
        "warnings": base.get("warnings", []),
    }


def sync_installation(cfg, offline: bool = False) -> dict[str, Any]:
    """Repair or sync missing models, native runtimes, directories, and MCP configs for the current OS."""
    cfg.ensure_directories()
    if not _ocria_runtime_present(cfg.ocria_cache_dir):
        _copy_vendor_ocria_runtime(cfg.ocria_cache_dir)
    _pull_ocria_nano(cfg.ocria_cache_dir, offline=offline)
    _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir, offline=offline)
    if not offline and not (cfg.ocria_cache_dir / "ocria-nano" / "rec_latin.u8.onnx").is_file():
        try:
            _prepare_all_os_ocria_runtimes(cfg.root_dir / "vendor", cfg.ocria_cache_dir)
        except Exception:
            pass
    from src.db import HarnessDB

    HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    generate_mcp_configs(cfg)
    return run_doctor(cfg)


def upgrade_installation(cfg) -> dict[str, Any]:
    """Upgrade Python dependencies from PyPI, refresh OCRia-nano, regenerate MCP configs, and run doctor."""
    py_bin = _venv_python()
    uv_bin = ROOT_DIR / "vendor" / "uv" / _current_platform_key() / ("uv.exe" if platform.system().lower().startswith("win") else "uv")
    if uv_bin.exists():
        cmd = [str(uv_bin), "pip", "install", "--link-mode", "copy", "--upgrade", "-p", py_bin, "-e", "."]
    else:
        cmd = [py_bin, "-m", "pip", "install", "--upgrade", "-e", "."]
    _print(f"\n[upgrade] Обновление зависимостей: {' '.join(cmd)}")
    rc = subprocess.run(cmd, cwd=str(ROOT_DIR)).returncode
    if rc != 0:
        raise RuntimeError(f"Ошибка обновления зависимостей (код {rc}).")

    lit_bin = Path(py_bin).parent / ("lit.exe" if platform.system().lower().startswith("win") else "lit")
    if lit_bin.exists():
        env = os.environ.copy()
        env["LITEPARSE_MODEL_DIR"] = str(cfg.ocria_cache_dir)
        subprocess.run([str(lit_bin), "models", "pull", "ocria-nano"], env=env)
    generate_mcp_configs(cfg)
    return run_doctor(cfg)


def interactive_wizard(cfg) -> tuple[bool, bool]:
    """Ask user preferences BEFORE downloading heavy model files. Returns (download_gguf, prepare_offline)."""
    _print("\n" + "=" * 70)
    _print("МАСТЕР НАСТРОЙКИ PORTABLE DOCUMENT HARNESS")
    _print("=" * 70)
    _print("Базовый стек (скачивается всегда, работает на CPU без GPU):")
    _print("  - OCR и таблицы: LiteParse + OCRia-nano (~55 МБ) + Office/EML/ZIP")
    _print("  - Векторный поиск и память: intfloat/multilingual-e5-small (~120 МБ)")
    _print("  - Точный поиск телефонов/номеров/ИНН + русские триграммы + граф связей: SQLite\n")

    _print("Выберите ОСНОВНОЙ режим работы LLM (можно поменять потом в 1 клик):")
    _print("  1) external_agent  [По умолчанию / Рекомендуется] — без локальной LLM.")
    _print("     Харнес быстро индексирует всё на CPU; глубокий анализ делают ваши сильные внешние агенты по MCP.")
    _print("  2) local_gguf      — локальная упрощённая Qwen2.5-3B (GGUF) через llama-server.")
    _print("     Помечает свои выводы как [draft:local_llm — упрощённая модель, перепроверить агентом].")
    _print("  3) ollama          — локальная Ollama (например qwen2.5:7b).")
    _print("  4) openai_api      — внешний OpenAI-совместимый API.\n")

    choice = _ask("Ваш выбор (1-4)", "1")
    profile_map = {"1": "external_agent", "2": "local_gguf", "3": "ollama", "4": "openai_api"}
    selected = profile_map.get(choice, "external_agent")
    cfg.set_active_llm_profile(selected)

    if selected == "ollama":
        url = _ask("URL сервера Ollama", cfg.raw["llm"]["profiles"]["ollama"]["base_url"])
        model = _ask("Имя модели в Ollama", cfg.raw["llm"]["profiles"]["ollama"]["model"])
        cfg.update_profile("ollama", {"base_url": url, "model": model})
    elif selected == "openai_api":
        url = _ask("Base URL API", cfg.raw["llm"]["profiles"]["openai_api"]["base_url"])
        model = _ask("Имя модели", cfg.raw["llm"]["profiles"]["openai_api"]["model"])
        env_var = _ask("Имя env-переменной с API-ключом", cfg.raw["llm"]["profiles"]["openai_api"]["api_key_env"])
        cfg.update_profile("openai_api", {"base_url": url, "model": model, "api_key_env": env_var})

    download_fallback_gguf = selected == "local_gguf"
    if selected != "local_gguf":
        download_fallback_gguf = _ask_yes_no(
            "\nСкачать 'на всякий случай' простую оффлайн-модель Qwen2.5-3B-Instruct (GGUF, ~2.1 ГБ) в models/llm/?",
            default=False,
        )

    cur_topics = ", ".join(cfg.topic_categories)
    _print(f"\nТекущие темы авторазкладки: {cur_topics}")
    if _ask_yes_no("Изменить список тем?", default=False):
        raw_topics = _ask("Введите темы через запятую", cur_topics)
        cats = [t.strip() for t in raw_topics.split(",") if t.strip()]
        if "Без_темы" not in cats:
            cats.append("Без_темы")
        cfg.raw.setdefault("topics", {})["categories"] = cats
        cfg.save()

    max_p = _ask("\nМаксимум страниц в одном документе", str(cfg.max_pages))
    if max_p.isdigit():
        cfg.raw.setdefault("ocr", {})["max_pages"] = int(max_p)
        cfg.save()

    prep_offline = _ask_yes_no(
        "\nПодготовить оффлайн-кэш Python-пакетов (wheelhouse/) для установки на новом ПК без интернета?",
        default=False,
    )

    return download_fallback_gguf, prep_offline


def models_menu(cfg) -> None:
    """Interactive menu to switch active LLM profile, add a new model profile, or download models."""
    while True:
        _print("\n--- Управление моделями ---")
        _print(f"Активный профиль LLM: {cfg.active_llm_profile_name}")
        profiles = list(cfg.raw.get("llm", {}).get("profiles", {}).keys())
        for idx, p in enumerate(profiles, start=1):
            mark = "*" if p == cfg.active_llm_profile_name else " "
            _print(f"  {idx}) [{mark}] {p}")
        _print("  a) Добавить новый кастомный профиль LLM (Ollama / API / GGUF)")
        _print("  d) Скачать / обновить OCRia-nano, эмбеддер и Qwen2.5-3B GGUF")
        _print("  w) Скачать wheelhouse/ для оффлайн-установки на другом ПК")
        _print("  q) Выйти")

        cmd = _ask("Выберите действие", "q").lower()
        if cmd == "q":
            break
        elif cmd == "a":
            name = _ask("Имя нового профиля (латиницей, без пробелов)", "custom_model")
            base_url = _ask("OpenAI-compatible base_url", "http://127.0.0.1:11434/v1")
            model = _ask("Имя модели", "qwen2.5:14b")
            api_key = _ask("API key (или оставьте пустым)", "local")
            warn = _ask("Пометка-предупреждение о качестве (можно пусто)", "")
            cfg.update_profile(
                name,
                {
                    "kind": "openai_compatible",
                    "base_url": base_url,
                    "model": model,
                    "api_key": api_key,
                    "quality_warning": warn,
                },
            )
            if _ask_yes_no(f"Сделать '{name}' активным прямо сейчас?", default=True):
                cfg.set_active_llm_profile(name)
        elif cmd == "d":
            _pull_ocria_nano(cfg.ocria_cache_dir)
            _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir)
            if _ask_yes_no("Скачать Qwen2.5-3B-Instruct GGUF (~2.1 ГБ) и llama-server?", default=False):
                prof = cfg.raw["llm"]["profiles"]["local_gguf"]
                _pull_gguf(prof["hf_repo"], prof["hf_filename"], cfg.llm_dir)
                _pull_llama_server(cfg.llm_dir)
                _check_llama_server(cfg.llm_dir)
        elif cmd == "w":
            _prepare_offline_wheelhouse(cfg.wheelhouse_dir)
        elif cmd.isdigit() and 1 <= int(cmd) <= len(profiles):
            chosen = profiles[int(cmd) - 1]
            cfg.set_active_llm_profile(chosen)
            _print(f"Активный профиль переключён на: {chosen}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Portable Document Harness Installer & Configurator")
    ap.add_argument("--reconfigure", action="store_true", help="Run interactive setup wizard again")
    ap.add_argument("--models", action="store_true", help="Manage, swap, or download models")
    ap.add_argument("--mcp-configs", action="store_true", help="Regenerate MCP configs for current folder path")
    ap.add_argument("--prepare-offline", action="store_true", help="Download wheels into wheelhouse/ for offline install")
    ap.add_argument("--non-interactive", action="store_true", help="Download default stack without prompts")
    ap.add_argument("--offline", action="store_true", help="Strict offline mode: never pull models from network")
    ap.add_argument(
        "--download-all",
        action="store_true",
        help="Download OCRia-nano, embedder, fallback Qwen2.5-3B GGUF, portable llama-server, and offline wheelhouse/",
    )
    ap.add_argument(
        "--prepare-all-os",
        action="store_true",
        help="Prepare zero-Python offline bundle (uv, Python 3.11, ORT, llama-server, wheels) for macOS, Windows, and Linux",
    )
    ap.add_argument("--verify", action="store_true", help="Run installation self-check across OCR, embedder, DB, and MCP configs")
    ap.add_argument("--doctor", action="store_true", help="Print cross-OS diagnostic report (OCR, embedder, DB, MCP clients)")
    ap.add_argument("--sync", action="store_true", help="Repair/sync missing models, runtimes, and MCP configs for current OS")
    ap.add_argument("--auto-register-mcp", action="store_true", help="Auto-register portable-doc-harness in detected MCP clients")
    ap.add_argument("--no-auto-register", action="store_true", help="Skip automatic MCP registration during setup")
    ap.add_argument("--seal-vault", action="store_true", help="Encrypt DB, parsed/, backups/, and obsidian_vault/ with HARNESS_MASTER_KEY")
    ap.add_argument("--download-reranker", action="store_true", help="Download compact FastEmbed cross-encoder reranker and enable it in config.toml")
    ap.add_argument("--upgrade", action="store_true", help="Upgrade Python packages and OCRia-nano, then run doctor")
    ap.add_argument(
        "--register-mcp",
        choices=["antigravity", "cursor", "claude-desktop"],
        help="Safely merge portable-doc-harness into the selected client's MCP config (with .bak backup)",
    )
    ap.add_argument(
        "--unregister-mcp",
        choices=["antigravity", "cursor", "claude-desktop"],
        help="Remove portable-doc-harness from the selected client's global MCP config (with .bak backup)",
    )
    ap.add_argument("--mcp-target-file", type=str, default="", help="Custom target JSON file for --register-mcp / --unregister-mcp")
    ap.add_argument("--prune-screenshots", action="store_true", help="Delete cached PNGs for non-VLM pages while keeping needs_vlm_ocr=1 shots")
    args = ap.parse_args()

    from src.config import HarnessConfig
    from src.db import HarnessDB
    from src.logging_utils import log_event

    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    if args.offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    log_event(
        cfg.logs_dir,
        "setup",
        "setup_started",
        {"offline": args.offline, "non_interactive": args.non_interactive, "verify": args.verify},
    )

    if args.seal_vault:
        from src.crypto_vault import seal_workspace

        res = seal_workspace(cfg, cfg.resolve_master_key())
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.prune_screenshots:
        from src.crypto_vault import resolve_runtime_db_path, seal_active_vault_session

        db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
        prune_res = db.prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
        if cfg.encrypt_vault:
            seal_active_vault_session(cfg)
        _print(json.dumps(prune_res, ensure_ascii=False, indent=2))
        return

    if args.unregister_mcp:
        target = Path(args.mcp_target_file) if args.mcp_target_file else client_mcp_paths()[args.unregister_mcp]
        removed = unregister_mcp_in_file(target)
        _print(json.dumps({"ok": True, "client": args.unregister_mcp, "target": str(target), "removed": removed}, ensure_ascii=False, indent=2))
        return

    if args.download_reranker:
        from src.reranker import LocalReranker

        reranker = LocalReranker(
            enabled=True,
            backend="fastembed",
            model_name=cfg.reranker_model_name,
            cache_dir=cfg.reranker_cache_dir,
            allow_download=True,
        )
        ok = reranker.download_weights()
        if ok:
            cfg.raw.setdefault("reranker", {})["enabled"] = True
            cfg.save()
        _print(json.dumps({"ok": ok, "model_name": cfg.reranker_model_name, "cache_dir": str(cfg.reranker_cache_dir)}, ensure_ascii=False, indent=2))
        return

    if args.upgrade:
        doc_report = upgrade_installation(cfg)
        _print(json.dumps(doc_report, ensure_ascii=False, indent=2))
        if not doc_report["ok"]:
            sys.exit(1)
        return

    if args.auto_register_mcp:
        clients = auto_register_detected_mcp_clients(cfg)
        _print(f"OK: авто-регистрация MCP выполнена для: {', '.join(clients) if clients else 'клиенты не обнаружены'}")
        if not args.verify and not args.doctor:
            return

    if args.doctor:
        doc_report = run_doctor(cfg)
        _print(json.dumps(doc_report, ensure_ascii=False, indent=2))
        if not doc_report["ok"]:
            sys.exit(1)
        return

    if args.sync:
        doc_report = sync_installation(cfg, offline=args.offline)
        _print(json.dumps(doc_report, ensure_ascii=False, indent=2))
        if not doc_report["ok"]:
            sys.exit(1)
        return

    if args.register_mcp:
        out_dir = generate_mcp_configs(cfg)
        cfg_file = "cursor_mcp.json" if args.register_mcp == "cursor" else "antigravity_mcp.json"
        entry = json.loads((out_dir / cfg_file).read_text(encoding="utf-8"))["mcpServers"]["portable-doc-harness"]
        target = Path(args.mcp_target_file) if args.mcp_target_file else client_mcp_paths()[args.register_mcp]
        written = register_mcp_in_file(target, entry)
        _print(f"OK: portable-doc-harness зарегистрирован в {written} (резервная копия .bak создана при наличии старого файла).")
        if not args.verify:
            return

    if args.mcp_configs and not args.verify:
        out_dir = generate_mcp_configs(cfg)
        print_mcp_instructions(cfg, out_dir)
        return

    if args.verify and not args.non_interactive and not args.download_all and not args.reconfigure:
        if args.mcp_configs:
            generate_mcp_configs(cfg)
        report = verify_installation(cfg)
        log_event(cfg.logs_dir, "setup", "verify_completed", {"ok": report.get("ok"), "errors": report.get("errors", [])})
        _print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["ok"]:
            sys.exit(1)
        return

    if args.prepare_offline:
        _prepare_offline_wheelhouse(cfg.wheelhouse_dir)
        return

    if args.prepare_all_os:
        prepare_all_os_bundle(cfg)
        return

    if args.models:
        models_menu(cfg)
        out_dir = generate_mcp_configs(cfg)
        print_mcp_instructions(cfg, out_dir)
        return

    download_gguf = cfg.active_llm_profile_name == "local_gguf" or args.download_all
    prep_offline = bool(args.download_all)
    if not args.non_interactive and not args.download_all and not args.mcp_configs:
        download_gguf, prep_offline = interactive_wizard(cfg)
        cfg = HarnessConfig.load()
        cfg.ensure_directories()

    _pull_ocria_nano(cfg.ocria_cache_dir, offline=args.offline)
    _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir, offline=args.offline)

    if download_gguf:
        prof = cfg.raw["llm"]["profiles"]["local_gguf"]
        _pull_gguf(prof["hf_repo"], prof["hf_filename"], cfg.llm_dir)
        _pull_llama_server(cfg.llm_dir)
        _check_llama_server(cfg.llm_dir)

    if prep_offline:
        _prepare_offline_wheelhouse(cfg.wheelhouse_dir)

    if args.download_all:
        prepare_all_os_bundle(cfg)

    db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    stats = db.get_stats()
    _print(
        f"\nБаза данных готова: {cfg.db_path} "
        f"(sqlite-vec: {stats['sqlite_vec_enabled']}, trigram: {stats['trigram_enabled']}, тегов-правил: {stats['tag_types']})"
    )

    out_dir = generate_mcp_configs(cfg)
    log_event(
        cfg.logs_dir,
        "setup",
        "mcp_configs_generated",
        {"out_dir": str(out_dir), "profile": cfg.active_llm_profile_name, "project_scoped": True},
    )
    print_mcp_instructions(cfg, out_dir)
    if args.verify:
        report = verify_installation(cfg)
        log_event(cfg.logs_dir, "setup", "verify_completed", {"ok": report.get("ok"), "errors": report.get("errors", [])})
        _print("\n[verify] Проверка установки:")
        _print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["ok"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
