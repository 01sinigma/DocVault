#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OS_NAME="$(uname -s)"
if [ "$OS_NAME" = "Darwin" ] && [ -d ".venv-mac" ]; then
  VENV_DIR=".venv-mac"
elif [ -d ".venv-linux" ]; then
  VENV_DIR=".venv-linux"
elif [ -d ".venv" ]; then
  VENV_DIR=".venv"
else
  echo "Окружение (.venv-mac / .venv-linux) не найдено. Сначала запустите ./install.sh"
  exit 1
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
export LITEPARSE_MODEL_DIR="$ROOT_DIR/models/ocria-nano"
export PYTHONUTF8=1

PIDS=()
cleanup() {
  echo ""
  echo "Остановка сервисов..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  echo "[backup] Сброс SQLite WAL и резервная копия перед извлечением флешки..."
  python -m src.ingest --backup || true
}
trap cleanup EXIT INT TERM

ACTIVE_PROFILE="$(python -c 'from src.config import HarnessConfig; print(HarnessConfig.load().active_llm_profile_name)')"
ARCH_NAME="$(uname -m)"
if [ "$OS_NAME" = "Darwin" ]; then
  if [ "$ARCH_NAME" = "arm64" ] || [ "$ARCH_NAME" = "aarch64" ]; then
    PLAT_DIR="mac-arm64"
  else
    PLAT_DIR="mac-x64"
  fi
elif [ "$ARCH_NAME" = "aarch64" ] || [ "$ARCH_NAME" = "arm64" ]; then
  PLAT_DIR="linux-arm64"
else
  PLAT_DIR="linux-x64"
fi

if [ "$ACTIVE_PROFILE" = "local_gguf" ]; then
  GGUF_PATH="$(python -c 'from src.config import HarnessConfig; c=HarnessConfig.load(); p=c.active_llm_profile; print(c.llm_dir / p["hf_filename"])')"
  LLAMA_BIN=""
  for cand in "$ROOT_DIR/models/llm/bin/$PLAT_DIR/llama-server" "$ROOT_DIR/models/llm/llama-server-mac" "$ROOT_DIR/models/llm/llama-server-linux" "$ROOT_DIR/models/llm/llama-server"; do
    if [ -x "$cand" ]; then
      LLAMA_BIN="$cand"
      break
    fi
  done
  if [ -z "$LLAMA_BIN" ]; then
    LLAMA_BIN="$(command -v llama-server || true)"
  fi
  if [ -n "$LLAMA_BIN" ] && [ -f "$GGUF_PATH" ]; then
    echo "[llm] Запуск локальной упрощённой модели Qwen2.5-3B ($GGUF_PATH)..."
    mkdir -p "$ROOT_DIR/data/logs"
    "$LLAMA_BIN" -m "$GGUF_PATH" --port 8080 -t 4 -c 8192 >"$ROOT_DIR/data/logs/llama_server.log" 2>&1 &
    PIDS+=($!)
  else
    echo "[llm] Внимание: профиль local_gguf активен, но llama-server или GGUF не найдены."
  fi
fi

echo "[watch] Запуск слежения за папками INBOX_DROP_HERE/ и data/inbox/ ..."
python -m src.ingest --watch &
PIDS+=($!)

if [ "${HARNESS_NO_BROWSER:-0}" != "1" ]; then
  (sleep 1.5 && (command -v open >/dev/null 2>&1 && open "http://127.0.0.1:8765" || (command -v xdg-open >/dev/null 2>&1 && xdg-open "http://127.0.0.1:8765"))) >/dev/null 2>&1 &
fi

echo "[ui] Запуск веб-интерфейса: http://127.0.0.1:8765"
python -m src.web_ui
