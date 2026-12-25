#!/usr/bin/env bash
# Runs on a leased Debian-family machine (the pinned image is 24.04), as its login user, over ssh (lease.py prepare copies the plugin here and runs it; so does remote.py prepare-android).
# It installs what the Android emulator and the pinned tools need from the distribution, and puts the login in the kvm group.
# The group is seen only by a session that starts after this script: the caller reconnects before it tests /dev/kvm.
# It can be run again and again: a package that is installed and a group the login is in are left alone, so a second run calls neither apt-get, groupadd nor usermod.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

# The emulator, the SDK, its system image and the builds need room: a machine with less free disk than this stops here, before anything is installed.
# remote.py (MIN_FREE_GB) asks for the same number, in its own check that follows this script.
MIN_FREE_GB=40
free_kb="$(df -Pk "$HOME" | awk 'NR==2 {print $4}')"
if [ "${free_kb:-0}" -lt $((MIN_FREE_GB * 1024 * 1024)) ]; then
  echo "prepare-linux: only $(( ${free_kb:-0} / 1024 / 1024 )) GB free on the home disk, and the Android parts need at least ${MIN_FREE_GB} GB: pick an offer with a bigger disk" >&2
  exit 20
fi

# Without the libx11 and xcb libraries the emulator fails on libX11-xcb; unzip and python3-venv serve provision.py.
PACKAGES=(
  libx11-xcb1 libxcb-cursor0 libxdamage1 libxcomposite1 libxcursor1 libxi6 libxtst6 libxkbfile1
  libxkbcommon0 libxkbcommon-x11-0 libnss3 libpulse0 libasound2t64 libgl1 libegl1 libdbus-1-3
  unzip python3-venv
)

missing=()
for package in "${PACKAGES[@]}"; do
  if [ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" != "install ok installed" ]; then
    missing+=("$package")
  fi
done
if [ "${#missing[@]}" -gt 0 ]; then
  sudo -n apt-get update -qq
  sudo -n apt-get install -y -qq --no-install-recommends "${missing[@]}"
fi

if ! getent group kvm >/dev/null; then
  sudo -n groupadd kvm
fi
login="$(id -un)"
members="$(getent group kvm | cut -d: -f4)"
case ",${members}," in
  *",${login},"*) ;;
  *) sudo -n usermod -aG kvm "$login" ;;
esac
