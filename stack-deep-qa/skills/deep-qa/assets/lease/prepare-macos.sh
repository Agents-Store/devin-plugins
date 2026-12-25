#!/usr/bin/env bash
# Runs on a leased Mac, as its login user, over ssh (lease.py prepare copies the plugin here and runs it). It makes the Mac ready to boot an iOS
# simulator and install the pinned tools: the Xcode licence, Xcode's first launch and the iOS simulator runtime.
#
#   prepare-macos.sh --sudo-n       sudo asks for no password (a Namespace Mac): every sudo call is `sudo -n`
#   prepare-macos.sh --sudo-stdin   the first line of standard input is the sudo password (a Scaleway Mac mini): it goes to `sudo -S` and nowhere else,
#                                   never to an argument, an environment variable of another process or a file
#
# Every other command gets /dev/null as standard input, so that nothing but this script reads the password line.
set -euo pipefail

MODE="${1:-}"
case "$MODE" in
  --sudo-n) ;;
  --sudo-stdin) IFS= read -r SUDO_PASSWORD ;;
  *) echo "usage: prepare-macos.sh --sudo-n | --sudo-stdin" >&2; exit 2 ;;
esac

sudo_run() {
  if [ "$MODE" = "--sudo-n" ]; then
    sudo -n "$@" < /dev/null
  else
    printf '%s\n' "$SUDO_PASSWORD" | sudo -S -p '' "$@"
  fi
}

# 1. the licence: Xcode refuses every command until it is accepted
sudo_run xcodebuild -license accept

# 2. the first launch: the packages Xcode installs once, which a simulator needs
sudo_run xcodebuild -runFirstLaunch

# 3. the iOS simulator runtime, unless one is there already (a Namespace image ships one; the download is several GB)
if xcrun simctl list runtimes available < /dev/null 2>/dev/null | grep -q '^iOS '; then
  echo "an iOS simulator runtime is present: xcodebuild -downloadPlatform iOS skipped"
else
  xcodebuild -downloadPlatform iOS < /dev/null
fi

xcodebuild -version < /dev/null
xcrun simctl list runtimes available < /dev/null
