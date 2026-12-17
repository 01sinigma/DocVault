#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
./install.sh --non-interactive --verify
read -r -p "Нажмите Enter, чтобы закрыть окно..."
