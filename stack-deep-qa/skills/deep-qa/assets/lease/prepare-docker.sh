#!/usr/bin/env bash
# Runs on a leased Ubuntu 24.04 (noble) machine, as its login user, over ssh: `lease.py prepare --purpose docker-host` copies this one file here and runs it. Nothing else of the
# plugin is copied (remote.py is the only thing that does that).
#
# It makes the machine a Docker host and nothing more:
#   - Docker Engine and the Compose plugin from Docker's own apt repository, at the versions pinned below, after the repository's key has been checked against the pinned fingerprint;
#   - python3 (3.10 at least) and git;
#   - Node.js and npm at the release pinned below (the official tarball of nodejs.org, checked against a pinned sha256 before it is unpacked): the plugin's own tool installs (the MCP Inspector) run `npm ci` on the machine;
#   - the login user in the docker group;
#   - ufw on, with ssh the only port that is open.
# The Docker daemon is left on its local socket. This script never gives it a network address, never writes its configuration file and never starts it by hand.
#
# Pins: the lines below and the `docker-engine` and `node` entries of tools.lock.json must say the same (tests/test_lease.py checks it). A pin changes in both places or in neither.
# Every command that needs root is `sudo -n`: a machine that asks for a password fails here, it does not wait. apt-get goes through apt_get below.
# The group the login joins is seen only by a session that starts later: lease.py opens a new ssh session and runs `docker version` there.
set -euo pipefail

ETC=/etc
KEYRING_DIR="$ETC/apt/keyrings"
KEYRING="$KEYRING_DIR/docker.gpg"
SOURCES_FILE="$ETC/apt/sources.list.d/docker.sources"

ENGINE_VERSION='5:29.10.2-1~ubuntu.24.04~noble'
CONTAINERD_VERSION='2.4.3-1~ubuntu.24.04~noble'
BUILDX_VERSION='0.39.1-1~ubuntu.24.04~noble'
COMPOSE_VERSION='5.8.1-1~ubuntu.24.04~noble'
KEY_FINGERPRINT='9DC858229FC7DD38854AE2D88D81803C0EBFCD88'
REPOSITORY='https://download.docker.com/linux/ubuntu'
KEY_URL='https://download.docker.com/linux/ubuntu/gpg'
SUITE='noble'
COMPONENT='stable'

NODE_VERSION='24.24.0'
NODE_BASE_URL='https://nodejs.org/dist'
NODE_SHA256_X64='dde10a3a9dc4b3a942ecd0aef322dd9ed3ad869eebe7988cfba8101efd6ea937'
NODE_SHA256_ARM64='b6f6681e3560e4d61ffbcd6686e25640624276f4b6b28015647bbeee0fb9a5a8'
NODE_HOME="/usr/local/lib/nodejs"
NODE_BIN="${NODE_BIN:-/usr/local/bin}"     # the folder of the node, npm and npx links; the default is the one on a machine, a test points it at its stubs
MARKER_FILE="/usr/local/lib/qa-docker-host"

fail() {
  printf 'prepare-docker: %s\n' "$*" >&2
  exit 1
}

# Every apt-get call goes through here. `sudo -n` resets the environment, so the variables that keep apt from asking (a debconf prompt, needrestart) are set with `env` after it, and the
# dpkg lock is waited for: on a fresh image unattended-upgrades or cloud-init often holds it for minutes. LC_ALL=C keeps apt's messages in English whatever locale the login has, because
# apt_update below recognises a lock by its English text.
apt_get() {
  sudo -n env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a LC_ALL=C apt-get -o DPkg::Lock::Timeout=300 "$@"
}

# The package-lists lock is not covered by that option, so `update` is tried again, but only when its own output names a lock; any other failure (a signature, the network) fails at once.
# --error-on=any makes a half-fetched index an error. There is no sleep after the last try.
apt_update() {
  local attempt output
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if output="$(apt_get update -qq --error-on=any 2>&1)"; then
      return 0
    fi
    printf '%s\n' "$output" >&2
    case "$output" in
      *"Could not get lock"* | *"Unable to acquire the dpkg frontend lock"* | *"Unable to lock directory"*) ;;
      *) fail "apt-get update failed, and not because of a lock" ;;
    esac
    [ "$attempt" -lt 10 ] || break
    sleep 15
  done
  fail "apt-get update still met a lock after ten tries"
}

# ---- the machine is the one this script was written for (the path is a variable so that a test can point it at a fixture)
os_release="${DEEP_QA_OS_RELEASE:-$ETC/os-release}"
# shellcheck source=/dev/null
os_id="$(. "$os_release" && printf '%s' "${ID:-}")"
# shellcheck source=/dev/null
os_codename="$(. "$os_release" && printf '%s' "${VERSION_CODENAME:-}")"
[ "$os_id" = ubuntu ] && [ "$os_codename" = "$SUITE" ] || fail "this script is for Ubuntu 24.04 ($SUITE); this machine is ${os_id:-unknown} ${os_codename:-unknown}"

# ---- the login shell is bash: `remote.py exec` sends `exec -- WORDS` over ssh, and that form is bash's (dash has no `exec --`), so a login on another shell would fail on its first command, long after the rent
login_shell="$(getent passwd "$(id -un)" | cut -d: -f7)" || login_shell=""
case "${login_shell##*/}" in
  bash) ;;
  *) fail "the login shell of $(id -un) is ${login_shell:-unknown}, not bash: remote.py runs its commands through the login shell and needs bash" ;;
esac

# ---- what the script itself needs, from the distribution
apt_update
apt_get install -y -qq --no-install-recommends ca-certificates curl gnupg git python3 ufw
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || fail "python3 is older than 3.10"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# ---- Node.js and npm: the official tarball of the pinned release, its sha256 checked before a byte of it is unpacked (Ubuntu's own `nodejs` is another, older release: apt is not used)
case "$(dpkg --print-architecture)" in
  amd64) node_arch=x64; node_sha256="$NODE_SHA256_X64" ;;
  arm64) node_arch=arm64; node_sha256="$NODE_SHA256_ARM64" ;;
  *) fail "Node ${NODE_VERSION}: no build is pinned for the architecture $(dpkg --print-architecture)" ;;
esac
node_name="node-v${NODE_VERSION}-linux-${node_arch}"
curl -fsSL --proto '=https' --tlsv1.2 --max-time 300 "$NODE_BASE_URL/v${NODE_VERSION}/${node_name}.tar.gz" -o "$work/node.tar.gz"
node_found="$(sha256sum "$work/node.tar.gz" | awk '{ print $1 }')"
[ "$node_found" = "$node_sha256" ] || fail "Node ${NODE_VERSION}: the download has the sha256 ${node_found:-none}, not the pinned one"
sudo -n install -d -m 0755 "$NODE_HOME" "$NODE_BIN"
sudo -n tar -xzf "$work/node.tar.gz" -C "$NODE_HOME" --no-same-owner
for node_tool in node npm npx; do
  sudo -n ln -sfn "$NODE_HOME/$node_name/bin/$node_tool" "$NODE_BIN/$node_tool"
done
node_first="$(command -v node)" || node_first=""
[ "$node_first" = "$NODE_BIN/node" ] || fail "the first node on PATH is ${node_first:-missing}, not the pinned $NODE_BIN/node: another install shadows the pin"
[ "$("$NODE_BIN/node" --version)" = "v${NODE_VERSION}" ] || fail "Node is $("$NODE_BIN/node" --version 2>/dev/null || echo missing), pinned v${NODE_VERSION}"
npm_version="$(npm --version)" && [ -n "$npm_version" ] || fail "npm does not answer after the Node install"

# ---- the repository key: exactly one primary key, with exactly the pinned fingerprint, before anything trusts it
export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
curl -fsSL --proto '=https' --tlsv1.2 --max-time 60 "$KEY_URL" -o "$work/docker.asc"
key_lines="$(gpg --batch --show-keys --with-colons "$work/docker.asc")"
primary_keys="$(printf '%s\n' "$key_lines" | grep -c '^pub:' || true)"
[ "$primary_keys" -eq 1 ] || fail "the repository key file holds $primary_keys primary keys, not one"
found_fingerprint="$(printf '%s\n' "$key_lines" | awk -F: '/^fpr:/ { print $10; exit }')"
[ "$found_fingerprint" = "$KEY_FINGERPRINT" ] || fail "the repository key has the fingerprint ${found_fingerprint:-none}, not the pinned one"
gpg --batch --dearmor --output "$work/docker.gpg" "$work/docker.asc"
sudo -n install -d -m 0755 "$KEYRING_DIR"
sudo -n install -m 0644 "$work/docker.gpg" "$KEYRING"

# ---- the repository, signed by that key and no other
sudo -n tee "$SOURCES_FILE" >/dev/null <<EOF
Types: deb
URIs: $REPOSITORY
Suites: $SUITE
Components: $COMPONENT
Architectures: $(dpkg --print-architecture)
Signed-By: $KEYRING
EOF
apt_update

# ---- the pinned versions, held so that an upgrade of the machine cannot move them
apt_get install -y -qq --no-install-recommends \
  "docker-ce=$ENGINE_VERSION" "docker-ce-cli=$ENGINE_VERSION" "containerd.io=$CONTAINERD_VERSION" \
  "docker-buildx-plugin=$BUILDX_VERSION" "docker-compose-plugin=$COMPOSE_VERSION"
sudo -n apt-mark hold docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null

# ---- the login may use the engine; the group is seen from the next session on (the package starts the daemon itself)
sudo -n groupadd -f docker
sudo -n usermod -aG docker "$(id -un)"

# ---- the firewall: everything in is refused, ssh is allowed before the firewall is switched on
# (a port that Docker publishes is not filtered by ufw: the plugin publishes only on the machine's loopback, and the check below looks at what listens)
sudo -n ufw --force reset >/dev/null
sudo -n ufw default deny incoming
sudo -n ufw default allow outgoing
sudo -n ufw allow 22/tcp
sudo -n ufw --force enable
firewall="$(sudo -n ufw status verbose)"
printf '%s\n' "$firewall" | grep -q '^Status: active' || fail "the firewall is not active"
open_rules="$(printf '%s\n' "$firewall" | grep 'ALLOW' | grep -v '^22/tcp' || true)"
[ -z "$open_rules" ] || fail "the firewall allows more than ssh"

# ---- the engine answers, and what it says is what is pinned
for _ in $(seq 1 30); do
  sudo -n docker info >/dev/null 2>&1 && break
  sleep 2
done
sudo -n docker info >/dev/null || fail "the Docker daemon does not answer"
want_engine="${ENGINE_VERSION#*:}"
want_engine="${want_engine%%-*}"
want_compose="${COMPOSE_VERSION%%-*}"
for package in docker-ce docker-ce-cli; do
  have="$(dpkg-query -W -f='${Version}' "$package")"
  [ "$have" = "$ENGINE_VERSION" ] || fail "$package is $have, pinned $ENGINE_VERSION"
done
have="$(dpkg-query -W -f='${Version}' docker-compose-plugin)"
[ "$have" = "$COMPOSE_VERSION" ] || fail "docker-compose-plugin is $have, pinned $COMPOSE_VERSION"
server="$(sudo -n docker version --format '{{.Server.Version}}')"
client="$(sudo -n docker version --format '{{.Client.Version}}')"
compose="$(sudo -n docker compose version --short)"
compose="${compose#v}"
[ "$server" = "$want_engine" ] || fail "the Docker server is ${server:-unknown}, pinned $want_engine"
[ "$client" = "$want_engine" ] || fail "the Docker client is ${client:-unknown}, pinned $want_engine"
[ "$compose" = "$want_compose" ] || fail "Docker Compose is ${compose:-unknown}, pinned $want_compose"

# ---- nothing but sshd listens on a network address (the engine answers on its local socket only). A check that cannot run is a failure, not a pass.
# Allowed: sshd; systemd on a port that ends in :22, even when sshd is listed beside it (ssh.socket holds the sockets of a socket-activated sshd until the first connection); and the system resolver on its two loopback addresses
# (systemd-resolve, the name ss cuts at 15 characters; a stock Ubuntu prints the first address with a `%lo` suffix). Everything else is refused, whatever its name.
listeners="$(sudo -n ss -ltnp)" || fail "the check of what listens could not run"
unexpected="$(printf '%s\n' "$listeners" | awk '
  $1 != "LISTEN" { next }
  $6 ~ /"sshd"/ { next }
  $6 ~ /"systemd"/ && $4 ~ /:22$/ { next }
  $6 ~ /"systemd-resolve"/ && $4 ~ /^127\.0\.0\.5[34](%lo)?:53$/ { next }
  { print $4, ($6 == "" ? "(no process)" : $6) }')"
[ -z "$unexpected" ] || fail "something other than sshd listens on a network address: $unexpected"

# ---- the marker that tells the plugin's tool installer this machine is a prepared Docker host: only there does it install the browser's libraries through apt
printf 'docker-host\n' | sudo -n tee "$MARKER_FILE" >/dev/null

printf 'docker engine %s, compose %s, %s, node %s, npm %s, ssh the only open port; docker is ready\n' "$server" "$compose" "$(python3 -V)" "${NODE_VERSION}" "$npm_version"
