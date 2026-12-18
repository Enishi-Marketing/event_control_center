#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

usage() {
  echo "Usage: scripts/prepare_staff_release.sh --version X.Y.Z"
}

if [[ "$#" = 1 && ( "$1" = --help || "$1" = -h ) ]]; then
  usage
  exit 0
fi
if [[ "$#" != 2 || "$1" != --version || ! "$2" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  usage >&2
  exit 2
fi

requested_version="$2"
export PYTHON_BIN="${PYTHON_BIN:-.venv/bin/python}"
mkdir -p build
lock_dir="$PWD/build/.staff-release.lock"
if ! mkdir "$lock_dir" 2>/dev/null; then
  echo "Could not acquire $lock_dir. Check for another preparation in this checkout." >&2
  exit 1
fi
trap 'rmdir "$lock_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
log_dir="$(mktemp -d "$PWD/build/staff-release-v${requested_version}.XXXXXX")"

run_step() {
  local description="$1" log="$log_dir/$2.log"
  shift 2
  if "$@" >"$log" 2>&1; then
    echo "$description passed. Log: $log"
  else
    echo "$description failed. Log: $log" >&2
    tail -n 25 "$log" >&2
    return 1
  fi
}

run_step "Python tests" tests "$PYTHON_BIN" -m unittest discover -s tests -v
if [[ "$(tr -d '[:space:]' < VERSION)" = "$requested_version" ]]; then
  run_step "Swift production build and staff DMG" package scripts/package_staff_dmg.sh
else
  run_step "Swift production build and staff DMG" package scripts/release_macos_app.sh --version "$requested_version"
fi
run_step "Sparkle signing and asset verification" signing scripts/prepare_github_release.sh
echo "ECC v$requested_version assets verified in $PWD/build/github-release."
