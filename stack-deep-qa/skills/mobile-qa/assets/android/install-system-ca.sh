#!/system/bin/sh
# Puts one CA certificate into the system trust store of a running Android 14+ emulator, for the length of its boot.
# `traffic_cmd.py ca-install` pushes this file and the certificate to random names on the device's shared storage, runs it as root
# (adb root, a google_apis image) and removes both afterwards.
#
#   sh install-system-ca.sh CERT_PEM TARGET_NAME
#
#   CERT_PEM     the certificate, PEM, already on the device
#   TARGET_NAME  <subject_hash_old>.0, as the system store names a file
#
# The copy of the store lives in a folder that `mktemp -d` makes on the device and that is removed when the script ends, whatever way it ends.
# Android 14 reads the system store from the immutable conscrypt APEX, so the store is rebuilt in a tmpfs over the old location and bind-mounted
# over the APEX path in the mount namespaces of the zygotes and of every app process they started (the method of the HTTP Toolkit article,
# TOOLS 5.6). Nothing of it survives a reboot. The last line printed is `deep-qa-ca: installed`; any other last line is a failure.
set -e

CERT="$1"
NAME="$2"
STORE=/system/etc/security/cacerts
APEX=/apex/com.android.conscrypt/cacerts

fail() {
    echo "deep-qa-ca: failed: $1"
    exit 1
}

[ -n "$CERT" ] && [ -n "$NAME" ] || fail "usage"
[ "$(id -u)" = "0" ] || fail "not root"
[ -f "$CERT" ] || fail "no certificate"
[ -d "$APEX" ] || fail "no conscrypt apex store"

WORK=$(mktemp -d) || fail "work folder"
trap 'rm -rf "$WORK"' EXIT
cp "$APEX"/* "$WORK"/ || fail "copy of the apex store"

mount -t tmpfs tmpfs "$STORE" || fail "tmpfs over the system store"
cp "$WORK"/* "$STORE"/ || fail "copy back"
cp "$CERT" "$STORE/$NAME" || fail "certificate copy"
chown root:root "$STORE"/* || fail "chown"
chmod 644 "$STORE"/* || fail "chmod"
chcon u:object_r:system_file:s0 "$STORE"/* || fail "chcon"

ZYGOTE=$(pidof zygote || true)
ZYGOTE64=$(pidof zygote64 || true)
[ -n "$ZYGOTE$ZYGOTE64" ] || fail "no zygote"

PROC=/proc

# An app process can end between the list of the zygote's children and the bind (the live run: "bind mount into 2088" while the package installer and Maestro's driver
# started and stopped): a process whose folder under /proc is gone is skipped; a process that is still there and cannot be bound (no namespace file, a refusal) is a failure.
bind() {
    [ -d "$PROC/$1" ] || return 0
    nsenter --mount=/proc/"$1"/ns/mnt -- /bin/mount --bind "$STORE" "$APEX" || { [ -d "$PROC/$1" ] || return 0; fail "bind mount into $1"; }
}

for Z in $ZYGOTE $ZYGOTE64; do
    bind "$Z"
    for P in $(ps -A -o PID,PPID | while read CHILD PARENT; do [ "$PARENT" = "$Z" ] && echo "$CHILD"; done); do
        bind "$P"
    done
done

echo "deep-qa-ca: installed"
