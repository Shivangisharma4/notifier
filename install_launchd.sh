#!/usr/bin/env bash
set -euo pipefail

WORKSPACE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_PATH="${WORKSPACE_DIR}/launchd/com.langchain.bug-watcher.plist.template"
TARGET_PATH="${HOME}/Library/LaunchAgents/com.langchain.bug-watcher.plist"
ENV_FILE="${ENV_FILE:-${WORKSPACE_DIR}/.env}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3)}"
LOG_DIR="${WORKSPACE_DIR}/logs"

if [[ ! -f "${TEMPLATE_PATH}" ]]; then
  echo "Template not found: ${TEMPLATE_PATH}" >&2
  exit 1
fi

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Env file not found: ${ENV_FILE}" >&2
  echo "Create it first from .env.example" >&2
  exit 1
fi

mkdir -p "${HOME}/Library/LaunchAgents" "${LOG_DIR}"

escaped_workspace="$(printf '%s' "${WORKSPACE_DIR}" | sed 's/[\/&]/\\&/g')"
escaped_env_file="$(printf '%s' "${ENV_FILE}" | sed 's/[\/&]/\\&/g')"
escaped_python_bin="$(printf '%s' "${PYTHON_BIN}" | sed 's/[\/&]/\\&/g')"
escaped_log_dir="$(printf '%s' "${LOG_DIR}" | sed 's/[\/&]/\\&/g')"

sed \
  -e "s/__WORKSPACE__/${escaped_workspace}/g" \
  -e "s/__ENV_FILE__/${escaped_env_file}/g" \
  -e "s/__PYTHON_BIN__/${escaped_python_bin}/g" \
  -e "s/__LOG_DIR__/${escaped_log_dir}/g" \
  "${TEMPLATE_PATH}" > "${TARGET_PATH}"

if launchctl list | grep -q "com.langchain.bug-watcher"; then
  launchctl unload "${TARGET_PATH}" || true
fi

launchctl load -w "${TARGET_PATH}"

echo "Installed and started: ${TARGET_PATH}"
echo "Logs:"
echo "  ${LOG_DIR}/watcher.out.log"
echo "  ${LOG_DIR}/watcher.err.log"
