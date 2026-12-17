#!/bin/zsh
# launchd entry point: load the job's settings and run the installed release of the archive job.
set -euo pipefail

here="${0:A:h}"
env_file="${HOME}/.config/gms-mcp/telemetry-archive.env"

if [[ ! -f "${env_file}" ]]; then
  echo "Missing env file: ${env_file}" >&2
  exit 1
fi

set -a
source "${env_file}"
set +a

export PATH="/opt/homebrew/bin:${HOME}/bin:/usr/bin:/bin"
version="$(cat "${here}/VERSION" 2>/dev/null || echo unversioned)"
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) telemetry archive ${version} starting $*"
exec python3 "${here}/telemetry_archive.py" "$@"
