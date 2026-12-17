#!/bin/zsh
# Install, upgrade or roll back the telemetry archive job on this Mac.
#
#   services/telemetry-archive/install.sh            install this checkout's HEAD
#   services/telemetry-archive/install.sh <commit>   install (or roll back to) that commit
#
# Each commit is unpacked once into releases/<sha>; `current` points at the one launchd runs.
set -euo pipefail

label="com.ampersand.gms-mcp-telemetry-archive"
repo="$(git -C "${0:A:h}" rev-parse --show-toplevel)"
sha="$(git -C "${repo}" rev-parse --verify "${1:-HEAD}^{commit}")"
home_dir="${HOME}/.local/share/gms-mcp-telemetry-archive"
release="${home_dir}/releases/${sha}"
plist="${HOME}/Library/LaunchAgents/${label}.plist"
log="${HOME}/Library/Logs/gms-mcp-telemetry-archive.log"

if ! git -C "${repo}" cat-file -e "${sha}:services/telemetry-archive/telemetry_archive.py" 2>/dev/null; then
  echo "Commit ${sha} has no services/telemetry-archive." >&2
  exit 1
fi

if [[ ! -d "${release}" ]]; then
  mkdir -p "${home_dir}/releases"
  staging="$(mktemp -d "${home_dir}/releases/.staging.XXXXXX")"
  git -C "${repo}" archive "${sha}" services/telemetry-archive | tar -x -C "${staging}"
  echo "${sha}" > "${staging}/services/telemetry-archive/VERSION"
  mv "${staging}/services/telemetry-archive" "${release}"
  rmdir "${staging}/services" "${staging}"
fi

ln -sfhn "releases/${sha}" "${home_dir}/current"

cat > "${plist}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${home_dir}/current/run.sh</string>
  </array>
  <!-- Daily: a run finds every unarchived week, so a missed or failed run is caught up the next day. -->
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>3</integer>
    <key>Minute</key>
    <integer>30</integer>
  </dict>
  <key>RunAtLoad</key>
  <false/>
  <key>StandardOutPath</key>
  <string>${log}</string>
  <key>StandardErrorPath</key>
  <string>${log}</string>
  <key>WorkingDirectory</key>
  <string>${home_dir}</string>
</dict>
</plist>
PLIST
plutil -lint "${plist}" >/dev/null

domain="gui/$(id -u)"
launchctl bootout "${domain}/${label}" 2>/dev/null || true
launchctl bootstrap "${domain}" "${plist}"
echo "Installed telemetry archive ${sha} (${release}); launchd runs it daily at 03:30."
