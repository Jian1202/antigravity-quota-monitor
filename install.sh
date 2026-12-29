#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/.gemini/config/plugins/quota-monitor"

mkdir -p "${TARGET_DIR}"

for file in plugin.json hooks.json README.md; do
  if [[ -f "${SOURCE_DIR}/${file}" ]]; then
    cp -f "${SOURCE_DIR}/${file}" "${TARGET_DIR}/${file}"
  fi
done

for dir in assets rules skills scripts; do
  if [[ -d "${SOURCE_DIR}/${dir}" ]]; then
    rm -rf "${TARGET_DIR:?}/${dir}"
    cp -R "${SOURCE_DIR}/${dir}" "${TARGET_DIR}/${dir}"
  fi
done

chmod +x "${TARGET_DIR}/scripts/quota_monitor.py"

if command -v python >/dev/null 2>&1; then
  PY_BIN="python"
elif command -v python3 >/dev/null 2>&1; then
  PY_BIN="python3"
  sed -i.bak 's/"python -X utf8/"python3 -X utf8/g' "${TARGET_DIR}/hooks.json" && rm -f "${TARGET_DIR}/hooks.json.bak"
else
  echo "Warning: Python 3.10+ not found in PATH." >&2
  exit 0
fi

echo "Installed quota-monitor plugin to: ${TARGET_DIR}"
echo "Existing data/ directory (if any) was preserved."

"${PY_BIN}" -X utf8 "${TARGET_DIR}/scripts/quota_monitor.py" doctor || true
