#!/usr/bin/env bash
# Rebuild the Arch package from this checkout's HEAD and upgrade the installed
# package, restarting the user service if it was running. Mirrors the "Upgrade"
# steps in README.md.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd -- "$here/../.." && pwd)"
unit="factory-graph.service"

if ! git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "error: $repo is not a git checkout" >&2
  exit 1
fi

commit="$(git -C "$repo" rev-parse --short HEAD)"
echo "Packaging HEAD $commit: $(git -C "$repo" log -1 --format=%s HEAD)"
if [[ -n "$(git -C "$repo" status --porcelain)" ]]; then
  echo "warning: checkout is dirty; only committed HEAD is packaged." >&2
fi

# Stop the running service before replacing its files.
was_active=0
need_restart=0
if systemctl --user is-active --quiet "$unit"; then
  was_active=1
  need_restart=1
  echo "Stopping $unit..."
  systemctl --user stop "$unit"
fi

recover() {
  local rc=$?
  if (( rc != 0 && need_restart == 1 )); then
    echo "Update failed; restarting the previously running $unit..." >&2
    systemctl --user daemon-reload || true
    systemctl --user reset-failed "$unit" 2>/dev/null || true
    systemctl --user start "$unit" || true
  fi
  trap - EXIT
  exit "$rc"
}
trap recover EXIT

cd "$here"
echo "Building package from $here..."
makepkg -Cf

pkg="$(makepkg --packagelist | tail -n 1)"
if [[ ! -f "$pkg" ]]; then
  echo "error: built package not found at $pkg" >&2
  exit 1
fi

echo "Installing $(basename "$pkg")..."
if (( EUID == 0 )); then
  pacman -U "$pkg"
else
  sudo pacman -U "$pkg"
fi

systemctl --user daemon-reload
if (( was_active == 1 )); then
  need_restart=0
  systemctl --user reset-failed "$unit" 2>/dev/null || true
  echo "Starting $unit..."
  systemctl --user start "$unit"
else
  echo "$unit was not running; left stopped."
fi

echo "Updated to $(basename "$pkg") (HEAD $commit)."
