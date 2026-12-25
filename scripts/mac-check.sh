#!/usr/bin/env sh
# The macOS checks of .github/workflows/ci.yml, by name:
#
#   release                  scripts/release-check.sh
#   homebrew-formula         the published formula: audit, install from source, test
#   homebrew-current-source  the same formula, built from this checkout
#
# For machines CI may change: GitHub's Mac, which is thrown away, and the Mac
# mini (.github/actions/mac-mini), which gives each run an empty home, a temp
# folder and a Homebrew of its own, and deletes all three afterwards. A run on
# the mini may be killed at any point and started again from the top.
set -eu

ROOT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT_DIR"

fail() {
  echo "mac-check: $*" >&2
  exit 1
}

[ "$(uname -s)" = "Darwin" ] || fail "requires macOS"
[ "${CI:-}" = "true" ] || fail "only for CI: it installs into Homebrew"

if [ "${MAC_MINI:-}" = "1" ]; then
  # Of a killed run two folders stay for the next: this one, so all the work is
  # done in a copy and nothing here is ever written, and MAC_KEEP, for downloads.
  copy="$(mktemp -d "$TMPDIR/checkout.XXXXXX")"
  cp -Rc "$ROOT_DIR/." "$copy"
  cd "$copy"
  export PIP_CACHE_DIR="$MAC_KEEP/pip"
fi

throwaway_homebrew() {
  command -v brew >/dev/null 2>&1 || fail "Homebrew is not installed"
  if [ "${MAC_MINI:-}" = "1" ]; then
    [ "$(brew --prefix)" != "/opt/homebrew" ] || fail "this is the Mac mini's own Homebrew; ask for one of the job's own (homebrew: \"true\")"
    export HOMEBREW_CACHE="$MAC_KEEP/homebrew"
  fi
  export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ENV_HINTS=1 HOMEBREW_NO_INSTALL_CLEANUP=1
}

case "${1:-}" in
  release)
    exec ./scripts/release-check.sh
    ;;
  homebrew-formula)
    throwaway_homebrew
    brew tap-new local/autopsy
    # Newer Homebrew refuses formulae from untrusted taps; older releases have no trust command.
    brew trust local/autopsy || true
    cp Formula/autopsy-memory.rb "$(brew --repository)/Library/Taps/local/homebrew-autopsy/Formula/autopsy-memory.rb"
    brew style local/autopsy/autopsy-memory
    brew audit --formula --strict local/autopsy/autopsy-memory
    brew install --build-from-source local/autopsy/autopsy-memory
    brew test --force local/autopsy/autopsy-memory
    ;;
  homebrew-current-source)
    throwaway_homebrew
    AUTOPSY_HOMEBREW_CURRENT_INSTALL=1 ./scripts/homebrew-current-check.sh
    ;;
  *)
    fail "which check? release, homebrew-formula or homebrew-current-source"
    ;;
esac

echo "mac-check: $1 ok"
