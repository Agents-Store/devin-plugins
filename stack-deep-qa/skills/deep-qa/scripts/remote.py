"""Run the plugin's own commands on a leased Docker host, and bring the run back.

A Docker host (`lease.py create --purpose docker-host`) is a rented machine whose Docker engine is never reached from here: no `DOCKER_HOST=ssh://`, no tunnel, no port on this server. The
work runs ON the lease. This script moves the project and the plugin there, runs the plugin's commands there over ssh, and fetches the run folder when it is done. The guard, its ledger
and the sandbox all run on the lease, so every port stays there.

    remote.py push    --lease ID --project DIR [--state] [--while-running] [--allow-env-file PATH]     the project's `git archive HEAD` and the plugin (`git archive HEAD`, or its regular files when installed without git), through `tar | ssh`
    remote.py secrets --lease ID (--names A,B | --env-file F) [--yes]   the named variables of THIS command's environment, or the values of a file in `.deep-qa/env/`, into `secrets.env` (mode 0600) over ssh stdin
    remote.py exec    --lease ID [--timeout S] [--with-secrets] -- CMD...   CMD ({PLUGIN}, {SECRETS} words replaced) in the remote project, stdin closed, every output line cleaned, the exit code passed through
    remote.py put     --lease ID --file LOCAL --to NAME       one small plain file (at most 1 MiB, no credential in it) to `.deep-qa/inputs/NAME` of the remote project
    remote.py get     --lease ID --path REL [--out NAME]      one file below `.deep-qa/runs/<run>/` or directly in `.deep-qa/inputs/` (at most 64 MiB) into `.deep-qa/remote/<lease>/files/`, bytes unchanged
    remote.py pull    --lease ID --run RUN [--numbered]       the run folder, into a new folder of the project's `.deep-qa/remote/<lease>`, safely unpacked, its ledger verified; `--numbered` never refuses a copy that is there: `<run>`, `<run>.2`, `<run>.3`, ...
    remote.py rescue  --lease ID --env-file KEY                the rescue timer's command (`lease.py create` arms it 20 minutes before the deletion deadline): every run folder of the machine into the state home's `deep-qa/rescue/<lease>/`, outside the project, by the code of `pull`, within 10 minutes; needs no project
    remote.py status  --lease ID                              the lease record, the remote disk and the count of labelled containers
    remote.py prepare-android --lease ID                      the Android parts of a Docker host made with `--with-android`, from the plugin copy there: libraries script, virtualization check, the pinned tools, emulator preflight
    remote.py authorize-hop   --lease ID --run RUN --ports P,P   one restricted line (one key, standard input) in the login's `authorized_keys`, so a rented Mac can forward to the run's sandbox ports; no tunnel or socket here
    remote.py revoke-hop      --lease ID --run RUN            takes that one line out again (the line is found by its marker and nothing else is touched)

The remote layout is `~/deep-qa-run/<lease>/{project,plugin,secrets.env,pushed.json}` under the login user. `pushed.json` is the evidence of a pushed copy (`lease.pushed_copy_sha`): `push` removes it before the project is replaced
and writes it after the copy is whole, beside `project/` and never inside it, so that `build_app.py` run through `exec` can build the copy without git, and only a copy that `push` made.

- Every subcommand refuses a lease that is not in the local lease records, is not a Docker host, is deleted (exit 4) or is past its deadline (exit 4).
- ssh is built only by `lease.ssh_argv` (and the tar copy by `lease.PUSH`): the same options as every other lease call, the lease's private known-hosts file, one key, no agent, no forward.
- `push` puts the line `.deep-qa/` last in the root `.dockerignore` of the copy on the machine (made when the project has none) and in every `*.dockerignore` file of it (one whose last pattern is that line already is left as it is), so a
  build there never copies the state folder into an image; only the archive is changed, never the local project. The summary lists them as `ignore_lines`; a link named like an ignore file is not followed and is listed in `ignore_skipped`.
- `push` asks the machine first how many containers carry the label `deep-qa.run` (a sandbox's services and the tool containers; a machine whose Docker does not answer counts as none). A push replaces the project's folder, so the bind mounts of a sandbox that is up would
  point at deleted folders: with one or more up, `push` stops with exit 4 before anything is sent, naming the run and the count, and says to run `sandbox.py down` on the machine first or to pass `--while-running`; with that flag it sends anyway and the summary and the ledger note
  carry `sandbox_running: N`.
- `push` lists the tracked env files that travel in the copy (a regular file whose lower-case base name starts with `.env` or ends in `.env`, or holds `.env.`, except one that ends in `.example`, `.sample`, `.template` or `.dist`): `env_files_in_copy` (names, at most `MAX_LISTED_IGNORE`) and
  `env_files_in_copy_total` in the summary, and one line on standard error. It reads each of them (at most `MAX_ENV_SCAN_BYTES`, a link is not followed) and refuses with exit 2 before anything is sent one that holds a value with the shape of a live credential (`secrets_scrub.production_shape`),
  naming the file and the shape's label, never the value; `--allow-env-file PATH` (repeatable, the path as git holds it) lets one named file through and is listed as `env_files_allowed`. Values reach a machine only through `secrets`.
- `push` sends only what `git archive HEAD` holds, and refuses a project with untracked files. `.deep-qa/` never travels with the project; `--state` sends `.deep-qa/scope.yml` and the
  plain files of `.deep-qa/env/` except `pilot.env` (the Compose file and the seed of a pilot), all mode 0600 in a 0700 folder, and nothing else from `.deep-qa/`, so the run and its confirmation are made
  on the lease (`exec -- ... state.py new-run`, `qa_guard.py scope confirm`) in the controller's own session. The files of `env/` are plain files of a safe name and at most `MAX_SCOPE_BYTES` each, at most
  `MAX_ENV_FILES` of them, never a link or a folder; any other dot-name is skipped, but an env-like name (it ends in `.env` or holds `.env.`: `pilot.env.bak`, `local.env`, `.env`, a leftover `.pilot.env.<hex>.tmp` of an interrupted `pilot_env.py`) is refused (exit 2) before anything is sent: remove it by hand.
- `secrets` is a consent step: without `--yes` it prints the names it would send and exits 3. A value that has the shape of a live credential (`secrets_scrub.production_shaped`) is
  refused, and so is a name that changes how a command runs (`PATH`, `LD_*`, `GIT_*`, `DOCKER_*`, `SSH_*`, `DEEP_QA_*`, `SCW_*`, ...). Values travel on ssh's standard input only, never in an argument, a log or the ledger. A value that the strict env file form of `sandbox.py up --env-file` cannot hold (a single quote, a line break, a NUL) is refused with exit 2 before anything is sent, so the file `secrets` writes is always one that `up --env-file` accepts.
  `--env-file F` reads names and values from one plain file directly inside the project's `.deep-qa/env/` (no link on the path, at most `MAX_ENV_FILE_BYTES`, at most `MAX_ENV_FILE_NAMES` names; the lines are
  `NAME=value` or `NAME='value'`, `#` starts a comment) instead of the environment; the same refusals and the same `--yes` apply, and `--names` and `--env-file` exclude each other.
- `exec` takes an argument list and quotes every word with `shlex.quote`; it never hands a raw string to the remote shell. The word `{PLUGIN}` inside an argument is replaced by the
  remote plugin's path first (`DEEP_QA_PLUGIN` holds it too); the word `{SECRETS}` is replaced by the absolute path of the lease's `secrets.env` (a path, never a value: for `sandbox.py up --env-file {SECRETS}`,
  which reads the file itself), and the command is not run (exit 98) when that file is missing. All that the target and the remote machine print is untrusted: each line goes through `termtext.clean`, and one of 64 KiB or more is replaced by a marker line that says to fetch the file with `get`. The output is masked in the structured mode (`secrets_scrub.scrub(..., structured=True)`): a line that is JSON stays JSON, every string under a secret-sounding key is hidden, and a number in JSON syntax is kept.
  `--timeout S` (default 3600, `0` = none) runs the command under `timeout -k 30 S` on the machine; this side stops waiting S + 120 s after it; a cut command exits 124 and the last line on standard error says so. A reader that went away (`| head`) ends the command quietly with exit 141. The note about a role's variable that is not set is printed only with `--with-secrets`.
  Every command carries an id in its environment (`DEEP_QA_EXEC_ID`, a fresh random hex word, inherited by everything it starts). It is what reaches the command on the machine from this side: when the limit fired (a process that left the command's group or session is not in `timeout`'s group), when this side stopped waiting, when the reader went away and when this process is interrupted or told to stop (SIGTERM, SIGHUP, Ctrl-C), one more ssh call ends every process of the login that holds the id and every descendant of those by parent id (the plugin's tool runners start Hurl, ZAP or Maestro with a scrubbed environment that holds no id, but they are children of a process that does; TERM, up to five seconds, then KILL). A tool in a session of its own whose parent is gone, or one in a container, is reached by neither. The call is best effort and never changes the exit code; a command that ends by itself costs none. Only a caller that is killed with SIGKILL leaves the command to run on until its own `--timeout`. When this side stopped waiting (the machine's `timeout` never fired), the last line says `this side stopped waiting after N s; ...` and, when the stop found nothing, that the command may still be running on the machine and ends at its own `--timeout` (0 means never) or at its next write; the ledger note carries `cut` and, when the stop ended processes, `ended: N`.
  A word with a `*`, `?`, `<`, `>`, `|` or `;` in it gets one note on standard error (`exec runs no shell`; for a glob, a pipe or a redirect run `exec -- sh -c '...'`); a word that follows `-c` or `-e` (`sh -c '...'`, `python3 -c '...'`: a script or an expression, the syntax is meant) gets none, and nothing else changes.
- `pull` leaves the derived folders of the run out at the source (`DERIVED_FOLDERS`: the web project's `node_modules` is a link to the provisioned install, made by `pw_project.py init`),
  and the run's `secrets/` folder (`SECRET_FOLDERS`, matched by its path below the run folder: the role tokens `api_cmd.py login` made on the machine; a token dies with the lease and is never copied),
  unpacks with explicit member checks (absolute and `..` paths, names twice and the size caps are refused; a link, a device or another entry that is not a plain file or folder is skipped, never
  created), into a new folder that must not exist, and verifies the pulled ledger with the guard's own `ledger.verify`. Its summary names what was left out and what was skipped. A chain that does not verify writes `incomplete.json`
  beside the run and exits 5.
- `pull --numbered` is the form for a copy taken while the run goes on (every 30 minutes of a long run, from the controller's own loop: this script has no scheduler). It never refuses a copy that is there: the first copy is `<run>`, the next ones `<run>.2`, `<run>.3`, ... (one above the highest number
  that exists, so a number is never used twice, even when a copy was moved away; past `.999999` it refuses with exit 4), each unpacked and verified exactly like a plain pull and each with its own verdict in its own summary and its own ledger note (`dir`, `copy`); an earlier copy is never changed. Without `--numbered` an
  existing copy is still refused (exit 2, and the message names `--numbered`). Once a run has a periodic copy, its last pull (RS5) is `--numbered` too: a plain pull would be refused. The summary names the folder (`dir`) and carries two fields about the copies that were there when the pull began: `earlier_copy`, the newest
  one that is complete (`{"dir", "age_seconds", "complete": true}`, the age counting from the time of its pull; `null` when there is none), and `earlier_incomplete`, how many copies hold `incomplete.json` and are not counted (a pull of a live run can read a torn ledger tail: exit 5, the folder is kept under its number, marked). The age is
  that of the previous copy at the start of this pull: it does not stop this pull, it tells the loop how stale its last good copy was (a small age means a person pulled by hand and the loop may lengthen its period).
- `rescue` is `pull` run by a timer for a controller that never returns: it needs no project (the lease's key file in the state home names the machine; the host key is the copy pinned beside it), copies every run folder of the machine into `<state home>/deep-qa/rescue/<lease>/<run>` (`<run>.2` for a second rescue) through the same archive checks, with the secrets folder left out, and ends by itself after `RESCUE_CAP_S` (600 seconds) and never in the last minute before the deadline.

- `put` and `get` move one file each, over the same ssh call. `put` refuses (exit 2) a link, a file over 1 MiB, one under `.deep-qa/env/`, and text that has a live-credential shape or holds a secret value of the project; the content travels on standard input. `get` takes only a path of plain names below `.deep-qa/runs/<run>/`
  or directly in `.deep-qa/inputs/` (exit 2 otherwise); the machine refuses a link on the path, a folder, a missing file and one over 64 MiB (exit 4). The saved file is not masked again.

- `prepare-android` prepares a Docker host that was created with `--with-android`, from the plugin copy that `push` left on it. It refuses (exit 4, nothing run) a lease whose record lacks `android: true`, the shown licence plan or the lock's
  `licence_sha256` (the test of `lease.py prepare --surface android`), and a machine without the plugin ("push first"). Each step is one ssh command under `timeout`: `prepare-linux.sh` (30 min), then, in a NEW ssh session (the `kvm` group is seen only by a session that starts after the script), a check that
  `/dev/kvm` is readable and writable, that the CPU flags hold `vmx` or `svm` and that the home disk has `MIN_FREE_GB` (40) GB free; then `provision.py install --tool T --yes` for each pinned tool of the android surface, in the lock's order (60 min each; `--yes` only
  there: the licence was agreed at create), then the surface's image tools that run on this machine (`lease.prepare_tools(..., docker_host=True)`: the MobSF image), then `device.py preflight --backend local-kvm` (the emulator's own checks, nothing is started) unless a run folder on the machine holds the record of a live `local-kvm` emulator (a second `prepare-android`): the preflight expects a machine with no emulator, so it is skipped with a line on standard error, and the summary and the note carry `preflight: skipped`. A machine with no virtualization stops before any download. A failed step names itself, shows what it said (the machine hidden), exits 4 and
  leaves the machine and its deadline alone: deleting it is the controller's choice. The summary (`deep-qa/remote-android-prepared@1`) and the ledger note hold the names of the tools, `kvm: rw` and `accel: ok`; no address, no login. The emulator itself is started later, with
  `exec -- python3 {PLUGIN}/skills/mobile-qa/scripts/device.py up --run RUN --backend local-kvm`; it is detached from the session that starts it.

- `authorize-hop` and `revoke-hop` serve `device.py up --backend mac-ssh --sandbox-lease` (see `skills/mobile-qa/references/ios-mac.md`): a rented Mac reaches a sandbox that runs on this Docker host because the Mac dials the host itself, with a key it made. `authorize-hop` reads ONE line from standard
  input (one `ssh-ed25519` public key, no options, at most one comment word; anything else is exit 2 and no ssh call), refuses (exit 2) a port that the run's sandbox on the machine does not publish (`sandbox.py ports --run RUN --json` there) and appends the line
  `restrict,port-forwarding,permitopen="127.0.0.1:P",...,command="/bin/false" ssh-ed25519 KEY deepqa-hop-<run>-<lease>` to the login's `~/.ssh/authorized_keys` (one `permitopen` per port: the key's local forwards go to those loopback ports only; no pty, no agent, no X11 and no command, the command is `/bin/false`. The line has no `permitlisten`, so the key may still request remote (`-R`) forwards: sshd keeps those on the lease's loopback (`GatewayPorts no`), and the lease is deleted after the session). An older line with the same marker
  is replaced; every other line is kept as it is. `revoke-hop` removes the lines that end in that marker. Neither opens a tunnel or a socket on this machine; neither is a consent step. The summary (`deep-qa/remote-hop@1`) and the ledger note name the lease, the run and the ports; never the key, the address or the login.

Exit codes: 0 ok; 2 bad input or a lease that is refused; 3 `secrets` without `--yes`; 4 a refusal (deleted or expired lease, an unsafe archive) or a failed remote step; 5 unreadable state or a
ledger that does not verify. `exec` returns the remote command's own code instead (255 is ssh's own failure; 97 and 98 are this script's: no project folder, no `secrets.env`; 124 a command that `--timeout` stopped; 141 the output's reader went away).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import hashlib
import io
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cmdkit  # noqa: E402
import envfile  # noqa: E402
from cmdkit import Stop  # noqa: E402
import common  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402
import importkit  # noqa: E402
import lease  # noqa: E402
import ledger  # noqa: E402
import pilot  # noqa: E402
from masking import State, hide_rest, mask_text, plain_text  # noqa: E402
import secrets_scrub  # noqa: E402
import state as state_mod  # noqa: E402
import termtext  # noqa: E402

PLACEHOLDER = "{PLUGIN}"                       # inside an `exec` argument: the remote plugin's absolute path, put in before the word is quoted
SECRETS_PLACEHOLDER = "{SECRETS}"              # inside an `exec` argument: the absolute path of the lease's `secrets.env`, for a command that reads the file itself (`sandbox.py up --env-file`)
PLUGIN_VAR = "DEEP_QA_PLUGIN"
EXEC_ID_VAR = "DEEP_QA_EXEC_ID"                # every `exec` command runs with its own id in its environment: what `_stop_exec` finds the command's processes by
STOP_TIMEOUT_S = 40.0                          # the call that ends a command on the machine (a TERM, up to 5 s of waiting, a KILL)
PROJECT = "project"
PLUGIN = "plugin"
SECRETS_FILE = "secrets.env"
INCOMPLETE = "incomplete.json"
SCHEMA_INCOMPLETE = "deep-qa/remote-incomplete@1"
SCHEMA_PULL = "deep-qa/remote-pull@1"
PLUGIN_ROOT = Path(__file__).resolve().parents[3]       # the plugin that is sent: `skills/deep-qa/scripts/remote.py` is three folders below it

MAX_ARCHIVE_BYTES = 512 * 1024 ** 2            # push: the most one `git archive` may hold
MAX_SCOPE_BYTES = 1024 * 1024
MAX_PULL_FILE_BYTES = 256 * 1024 ** 2          # pull: the most one file of the run may hold,
MAX_PULL_TOTAL_BYTES = 2 * 1024 ** 3           # the most all of them may hold,
MAX_PULL_MEMBERS = 50_000                      # the most entries the archive may have,
MAX_NAME_CHARS = 1024
MAX_DEPTH = 40
PUSH_TIMEOUT_S = 900.0
PULL_TIMEOUT_S = 1800.0
SMALL_TIMEOUT_S = 120.0
LINE_CAP = 64 * 1024                           # `exec` reads its output in lines of at most this many bytes
DEFAULT_TIMEOUT_S = 3600                       # `exec --timeout`: the limit a command gets unless it names its own (0 = none)
MAX_TIMEOUT_S = 7 * 24 * 3600
KILL_AFTER_S = 30                              # the machine's `timeout -k`: the time between the stop signal and the kill
GRACE_S = 120.0                                # the controller stops waiting this long after the limit (a machine whose `timeout` never fired)
CUT_CODE = 124                                 # `timeout`'s own exit code for a command it stopped
MAX_PUT_BYTES = 1024 * 1024                    # `put`: the biggest file that is sent
MAX_GET_BYTES = 64 * 1024 ** 2                 # `get`: the biggest file that is fetched
GIT_FOLDER = ".git"                            # `put` refuses a path with this component, in any case
INPUTS_FOLDER = "inputs"                       # `.deep-qa/inputs/` of the remote project: where `put` leaves a file
FILES_FOLDER = "files"                         # `.deep-qa/remote/<lease>/files/`: where `get` saves a file
CHUNK = 1024 * 1024
ERROR_CAP = 64 * 1024                          # of a failed step's standard error, this much is kept
MIN_FREE_GB = 40                               # prepare-android: the free disk the home folder needs before the SDK and its system image are downloaded (a guess; the same number is `prepare-linux.sh`'s floor)
KVM_DEVICE = "/dev/kvm"                        # prepare-android: the machine's own paths, put into its check (a test points them at fakes)
CPUINFO_PATH = "/proc/cpuinfo"
SCHEMA_ANDROID = "deep-qa/remote-android-prepared@1"
LIBRARIES_SCRIPT = "skills/deep-qa/assets/lease/prepare-linux.sh"      # below the machine's plugin copy
PROVISION_SCRIPT = "skills/deep-qa/scripts/provision.py"
DEVICE_SCRIPT = "skills/mobile-qa/scripts/device.py"
LIBRARIES_TIMEOUT_S = 1800                     # each step of prepare-android runs under `timeout -k KILL_AFTER_S` of its own limit
VIRTUALIZATION_TIMEOUT_S = 120
INSTALL_TIMEOUT_S = 3600
PREFLIGHT_TIMEOUT_S = 600
FAILURE_TAIL_CHARS = 600                       # of a failed step's standard error, this much is shown (cleaned, scrubbed, the machine hidden)
NO_KVM_CODE, NO_FLAG_CODE, NO_DISK_CODE = 11, 12, 13   # the exit codes of the virtualization check
# Folders the plugin derives on the machine, never results: `pw_project.py init` links `web/project/node_modules` to the provisioned `web-node` install (a link out of the run folder, and an install if
# it were a copy). `pull` leaves a folder of this name out of the archive at the source and names it in its summary.
DERIVED_FOLDERS = ("node_modules",)
SECRET_FOLDERS = ("secrets",)          # plan 6, B5: `runs/<run>/secrets/` holds the role tokens a login made on this machine; matched by path below the run folder, never copied
NUMBERED_TRIES = 5                             # `pull --numbered`: how often a number that another pull took in the meantime is moved on
MAX_COPY_NUMBER = pilot.MAX_COPY_NUMBER        # the names of the copies (`<run>`, `<run>.2`, ...) are `pilot.copy_parts`'s: one grammar for the folders that are made here and those that `pilot.py` reads
MAX_LISTED = 50                                # of what a pull left out or skipped, this many are named in its summary (the total is given too)

SCHEMA_RESCUE = "deep-qa/remote-rescue@1"
RESCUE_CAP_S = lease.RESCUE_CAP_S              # `rescue`: it ends within this long, whatever the machine does (the timer's unit says the same in its own `RuntimeMaxSec`)
RESCUE_SLACK_S = 60.0                          # and it never runs into the last minute before the lease's deletion deadline
MAX_RESCUE_RUNS = 20                           # the most run folders one rescue copies (newest first)
SCHEMA_HOP = "deep-qa/remote-hop@1"
HOP_MARKER = "deepqa-hop-%s-%s"                # `authorized_keys` comment of the one line `authorize-hop` writes (run, lease): the only thing `revoke-hop` looks for
MAX_HOP_PORTS = 16
MAX_HOP_KEY_CHARS = 4096                       # of standard input: one public key line is about 100
_HOP_KEY_RE = re.compile(r"ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [A-Za-z0-9._@-]{1,64})?", re.ASCII)
_HOP_PORT_RE = re.compile(r"[1-9][0-9]{0,4}", re.ASCII)
_ED25519_HEAD = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)
_HOME_RE = re.compile(r"/[A-Za-z0-9._/+@=-]{1,300}", re.ASCII)
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.ASCII)
MAX_NAMES = 50
MAX_ENV_FILE_NAMES = envfile.MAX_NAMES                       # `secrets --env-file`: a Compose stack names more variables than `--names` is meant for
MAX_ENV_FILE_BYTES = envfile.MAX_BYTES
MAX_ENV_FILES = 50                             # `push --state`: the most files of `.deep-qa/env/` that travel
ENV_FOLDER = "env"
PILOT_ENV = "pilot.env"                        # written by pilot_env.py; reaches the machine only through `secrets --env-file`
_ENV_FILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_FILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)                     # `put --to` and `get --out`: one plain file name
_GET_PART_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]{0,99}", re.ASCII)                    # one component of `get --path`
MAX_GET_PATH_CHARS = 1000
# the one line of the plugin's own scripts that says a role's variable is not set: it names variables and holds no value, so `exec` relays it as it is
_UNSET_NOTE_RE = re.compile(r"secrets_scrub: the scope names (?:\$\{[A-Za-z_][A-Za-z0-9_]{0,63}\}(?:, )?){1,50} but (?:it is|they are) not set: (?:its|their) value is not hidden\n?", re.ASCII)
# A secret is exported into the one command that asks for it, so a name that changes how that command runs is a way to run something else: the list is `envfile.refused`'s, shared with `pilot_env.py` and
# `sandbox.py up --env-file`, and the key of the lease's own ssh login (`DEEP_QA_SSH_KEY`, a `DEEP_QA_` name) is on it. `exec --with-secrets` applies the same list on the machine (`SECRETS_LOADER`).


def _name_refused(name: str) -> bool:
    return envfile.refused(name) or name.upper() == lease.SSH_KEY_VAR.upper()

# ---------------------------------------------------------------- patchable seams (a test never starts ssh)

SPAWN: Callable[..., Any] = subprocess.Popen   # starts every ssh process of this script, `argv` being what `lease.ssh_argv` built; the copy of `push` goes through `lease.PUSH`


# ---------------------------------------------------------------- the lease

def _vouched(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str]) -> None:
    """Stop 4 unless the address and the login of the lease's record are the ones of the lease's key file in the state home: `lease.vouch_record`, the one check that `kvm.py`, `macssh.py` and `lease.py prepare` make too."""
    lease.vouch_record(root, rec, environ)


def _lease(root: Path, lease_id: str, environ: Optional[Mapping[str, str]] = None) -> dict:
    """The record of a Docker host that may be used now. Exit 2 for an id that is not in the local records or a lease that is not a Docker host; exit 4 for one that is deleted, past its deadline or whose address and login
    are not those of the lease's key file in the state home (`_vouched`). `environ` is the command's environment (the state home comes from it)."""
    rec = lease.get_record(root, lease_id, need_server=True)
    if rec.get("kind") != lease.KIND_METAL or rec.get("purpose") != "docker-host" or rec.get("engine") != "ssh":
        raise Stop(2, "lease %s is not a Docker host (create it with `lease.py create --purpose docker-host`)" % plain_text(lease_id, 40))
    if rec.get("deleted_at"):
        raise Stop(4, "lease %s is deleted" % plain_text(lease_id, 40))
    deadline = lease.parse_stamp(rec.get("deadline_at"))
    if deadline is None:
        raise Stop(4, "lease %s has no readable deadline: it is refused" % plain_text(lease_id, 40))
    if lease.CLOCK() >= deadline:
        raise Stop(4, "lease %s is past its deadline: its machine is being deleted" % plain_text(lease_id, 40))
    _vouched(root, rec, os.environ if environ is None else environ)
    return rec


def _base(lease_id: str) -> str:
    """The lease's folder on the machine, relative to the login's home (where an ssh command starts)."""
    return "%s/%s" % (lease.REMOTE_DIR, lease_id)


def _ssh_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return {k: environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in environ}


def _argv(root: Optional[Path], rec: Mapping[str, Any], environ: Mapping[str, str], command: str) -> List[str]:
    facts = rec.get("rescue_facts")                         # `rescue` has no project and no lease record: the key file's facts reach the machine
    if facts is not None:
        return lease.ssh_argv_from_facts(facts, command)
    return lease.ssh_argv(rec, environ, command, root)


def _remote_text(data: bytes, limit: int = 200) -> str:
    """What the machine printed, as one line a reader can trust: cleaned of escape sequences, cut, and with the project's secret values hidden."""
    text = termtext.clean(data[-ERROR_CAP:]).text
    try:
        return secrets_scrub.scrub(plain_text(text.strip()[-limit:], limit))
    except secrets_scrub.NoProject:                         # `rescue` has no project: only the shapes of credentials are hidden (the lease's own key is never put into any text)
        return mask_text(plain_text(text.strip()[-limit:], limit))


def _ssh(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, *, data: Optional[bytes] = None,
         timeout: float = SMALL_TIMEOUT_S) -> Tuple[int, bytes, bytes]:
    """One ssh call with `command` as the remote command line: `(code, standard output, standard error)`. `data` goes to the remote standard input (a value never goes in an argument); with none the
    remote standard input is closed. A call that outlasts `timeout` is killed (code 124)."""
    argv = _argv(root, rec, environ, command)
    proc = SPAWN(argv, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env(environ))
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return 124, b"", b"the call timed out"
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc.returncode, out or b"", err or b""


def _step(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, what: str, *, data: Optional[bytes] = None, timeout: float = SMALL_TIMEOUT_S) -> bytes:
    """`_ssh` that must succeed: its standard output, or Stop 4 naming `what` and the cleaned end of its standard error."""
    code, out, err = _ssh(root, rec, environ, command, data=data, timeout=timeout)
    if code != 0:
        shown = _remote_text(err)
        raise Stop(4, "%s failed (exit %d)%s" % (what, code, ": " + shown if shown else ""))
    return out


def _note(root: Path, rec: Mapping[str, Any], detail: Mapping[str, Any]) -> None:
    """The ledger note of one step, on the lease's run and on no surface (infrastructure, like the sandbox's). A note the guard cannot write is a warning: the step has happened either way."""
    try:
        common.note(root, str(rec["run_id"]), dict(detail), surface=None)
    except common.LedgerNoteError:
        cmdkit.warn("the ledger note could not be written")


def _emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


# ---------------------------------------------------------------- git

def _git_env(plain: bool = False) -> Dict[str, str]:
    """The environment of a git call. `plain` pins the language of git's messages to English (`LC_ALL=C`, no `LANGUAGE`), for the one call whose stderr the code reads for its words."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    if plain:
        env.pop("LANG", None)
        env.update(LC_ALL="C", LANGUAGE="")
    return env


def _git(folder: Path, *args: str, timeout: float = 300.0, plain: bool = False) -> Tuple[int, bytes, bytes]:
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", *args]
    try:
        done = subprocess.run(argv, cwd=str(folder), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=_git_env(plain))
    except FileNotFoundError:
        raise Stop(2, "git is not installed: the project and the plugin are sent as `git archive HEAD`") from None
    except subprocess.TimeoutExpired:
        raise Stop(4, "git did not finish in time") from None
    return done.returncode, done.stdout, done.stderr


def _head(folder: Path, what: str) -> str:
    code, out, _err = _git(folder, "rev-parse", "--verify", "HEAD")
    sha = out.decode("ascii", "replace").strip()
    if code != 0 or _SHA_RE.fullmatch(sha) is None:
        raise Stop(2, "%s is not a git work tree with a commit: only a commit is sent" % what)
    return sha


def _untracked(project: Path) -> List[str]:
    """The files of the project that git does not track and does not ignore (the state folder is not counted: it never travels with the project)."""
    code, out, err = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".", ":(exclude).deep-qa")
    if code != 0:
        raise Stop(2, "git status failed in the project: %s" % plain_text(err.decode("utf-8", "replace").strip()[-200:], 200))
    found = []
    for entry in out.split(b"\0"):
        if entry.startswith(b"?? "):
            found.append(plain_text(entry[3:].decode("utf-8", "replace"), 120))
    return found


def _archive(folder: Path, target: Path, *pathspec: str) -> int:
    code, _out, err = _git(folder, "archive", "--format=tar", "-o", str(target), "HEAD", *(("--",) + pathspec if pathspec else ()))
    if code != 0:
        raise Stop(4, "git archive failed: %s" % plain_text(err.decode("utf-8", "replace").strip()[-200:], 200))
    size = os.stat(str(target)).st_size
    if size > MAX_ARCHIVE_BYTES:
        raise Stop(2, "the archive is larger than %d MiB: a project and a plugin that big are not copied" % (MAX_ARCHIVE_BYTES >> 20))
    return size


# ---------------------------------------------------------------- the state folder out of the build contexts

STATE_IGNORE_LINE = ".deep-qa/"
IGNORE_SUFFIX = ".dockerignore"
MAX_IGNORE_BYTES = 1024 * 1024
MAX_LISTED_IGNORE = 50                         # of the ignore files a push changed or left alone, this many are named in its summary (the total is given too)
MAX_ENV_SCAN_BYTES = 1024 * 1024               # a tracked env file of this size or less is read for the shape of a live credential; a bigger one is listed and not read
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")      # a tracked env file with such an ending is a template: not listed, not read
_RUNNING_COMMAND = "docker ps --filter label=deep-qa.run --format '{{.Label \"deep-qa.run\"}}' 2>/dev/null | sort | uniq -c"      # the run labels of the machine's containers, with their counts (`status` counts the same label); a Docker that does not answer prints nothing
_RUNNING_LINE_RE = re.compile(r"[ ]*([0-9]{1,6})(?: ([^\n]*))?")          # a label of any length, or none: a container that has the label but no value still counts as up (the label is cut for display only)


def _last_pattern(text: str) -> Optional[str]:
    """The last line of an ignore file that is neither blank nor a comment, stripped; None when there is none."""
    last: Optional[str] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            last = stripped
    return last


def _ignore_the_state(source: Path, target: Path) -> Tuple[List[str], List[str]]:
    """Copy the project archive `source` to `target`, with `.deep-qa/` as the last line of the root `.dockerignore` (made when the project has none) and of every `*.dockerignore` file of the copy, so a build on
    the machine never puts the guard's state folder (`push --state` puts `scope.yml` and `env/` there) into an image. A file whose last pattern is that line already is left as it is. Only the archive is
    changed: the local project never is. A link or another entry that is not a plain file named like an ignore file, or one over `MAX_IGNORE_BYTES`, is not followed or changed: it is listed as skipped
    (the sandbox on the machine refuses such an ignore file when it checks the build). Returns `(paths changed or made, paths skipped)`."""
    changed: List[str] = []
    skipped: List[str] = []
    seen_root = False
    with tarfile.open(str(source), "r:") as src, tarfile.open(str(target), "w", format=tarfile.PAX_FORMAT) as dst:
        for member in src:
            name = posixpath.normpath(member.name)
            if posixpath.basename(name).endswith(IGNORE_SUFFIX):
                if name == IGNORE_SUFFIX:
                    seen_root = True
                if not member.isreg() or member.size > MAX_IGNORE_BYTES:
                    skipped.append(name)
                else:
                    handle = src.extractfile(member)
                    data = handle.read() if handle is not None else b""
                    if _last_pattern(data.decode("utf-8", "replace")) != STATE_IGNORE_LINE:
                        data += (b"" if not data or data.endswith(b"\n") else b"\n") + STATE_IGNORE_LINE.encode() + b"\n"
                        member.size = len(data)
                        changed.append(name)
                    dst.addfile(member, io.BytesIO(data))
                    continue
            if member.isreg():
                dst.addfile(member, src.extractfile(member))
            else:
                dst.addfile(member)
        if not seen_root:
            made = tarfile.TarInfo(IGNORE_SUFFIX)
            body = (STATE_IGNORE_LINE + "\n").encode()
            made.size, made.mode, made.mtime = len(body), 0o644, 0
            dst.addfile(made, io.BytesIO(body))
            changed.append(IGNORE_SUFFIX)
    return changed, skipped


# ---------------------------------------------------------------- the plugin without git

PLUGIN_SKIP_DIRS = frozenset((".git", "__pycache__"))
PLUGIN_SKIP_SUFFIX = (".pyc",)
PLUGIN_TRACKED_FILE = "skills/deep-qa/scripts/remote.py"     # the plugin's own checkout tracks this file; an install copied out of a marketplace has no `.git`, or sits in somebody else's repository


_NOT_A_CHECKOUT = (b"did not match", b"not a git repository")      # what `git ls-files --error-unmatch` says for a file it does not track, and for a folder that is in no repository (a marketplace copy)


def _plugin_is_checkout(folder: Path) -> bool:
    """True when the plugin's own checkout tracks `PLUGIN_TRACKED_FILE`. A file git does not track, or a folder that is in no repository (an install copied out of a marketplace), is not a checkout; any other failure
    (`dubious ownership`, a broken repository) stops the push, because reading it as an install would send a different tree than the one the owner means."""
    code, _out, err = _git(folder, "ls-files", "--error-unmatch", "--", PLUGIN_TRACKED_FILE, plain=True)       # the words below are git's English ones, whatever the login's language
    if code == 0:
        return True
    lowered = err.lower()
    if code == 1 or any(text in lowered for text in _NOT_A_CHECKOUT):
        return False
    raise Stop(2, "git cannot tell whether the plugin is a checkout: %s" % plain_text(err.decode("utf-8", "replace").strip() or "exit %d" % code, 200))


def _plugin_files(folder: Path) -> List[Tuple[str, str]]:
    """`(relative path, absolute path)` of every regular file of an installed plugin, sorted; `.git`, `__pycache__` and `*.pyc` are skipped. A link, a device or any other kind of entry is refused."""
    found: List[Tuple[str, str]] = []
    for here, dirs, files in os.walk(str(folder), followlinks=False):
        kept = []
        for name in sorted(dirs):
            full = os.path.join(here, name)
            if name in PLUGIN_SKIP_DIRS:
                continue
            if os.path.islink(full):
                raise Stop(2, "refused: the plugin folder holds a link (%s): only regular files are sent" % plain_text(os.path.relpath(full, str(folder)), 120))
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            full = os.path.join(here, name)
            rel = os.path.relpath(full, str(folder)).replace(os.sep, "/")
            if name.endswith(PLUGIN_SKIP_SUFFIX):
                continue
            info = os.lstat(full)
            if not stat.S_ISREG(info.st_mode):
                raise Stop(2, "refused: the plugin folder holds %s that is not a regular file: only regular files are sent" % plain_text(rel, 120))
            found.append((rel, full))
    found.sort()
    return found


def _pack_plugin(folder: Path, target: Path) -> Tuple[str, int]:
    """A tar archive of an installed plugin without `.git`, and its identity: `sha256:` plus the sha256 of the canonical listing, which is the JSON array of `[path, mode, sha256 of the content]`
    of every file, sorted by path, the mode being 0755 for a file that anyone can execute and 0644 otherwise. Two installs of the same content have the same identity."""
    listing: List[List[str]] = []
    total = 0
    with tarfile.open(str(target), "w", format=tarfile.PAX_FORMAT) as archive:
        for rel, full in _plugin_files(folder):
            try:
                fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            except OSError:
                raise Stop(2, "refused: %s of the plugin folder cannot be read as a plain file" % plain_text(rel, 120)) from None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise Stop(2, "refused: %s of the plugin folder is not a regular file" % plain_text(rel, 120))
                total += info.st_size
                if total > MAX_ARCHIVE_BYTES:
                    raise Stop(2, "the plugin is larger than %d MiB: it is not copied" % (MAX_ARCHIVE_BYTES >> 20))
                with os.fdopen(os.dup(fd), "rb") as handle:
                    data = handle.read()
            finally:
                os.close(fd)
            mode = 0o755 if info.st_mode & 0o111 else 0o644
            listing.append([rel, "%04o" % mode, hashlib.sha256(data).hexdigest()])
            member = tarfile.TarInfo(rel)
            member.size, member.mode, member.mtime, member.uid, member.gid, member.uname, member.gname = len(data), mode, 0, 0, 0, "", ""
            archive.addfile(member, io.BytesIO(data))
    identity = "sha256:" + hashlib.sha256(json.dumps(listing, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()
    return identity, os.stat(str(target)).st_size


# ---------------------------------------------------------------- push

def _read_scope(project: Path) -> bytes:
    """`.deep-qa/scope.yml` of the project: a plain file (never a link), at most `MAX_SCOPE_BYTES`."""
    paths.check_state_dir(project)
    path = paths.scope_file(project)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Stop(2, "--state: the project has no .deep-qa/scope.yml (a link or a missing file does not count)") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SCOPE_BYTES:
            raise Stop(2, "--state: .deep-qa/scope.yml is not a plain file of at most %d bytes" % MAX_SCOPE_BYTES)
        chunks = []
        while True:
            block = os.read(fd, CHUNK)
            if not block:
                break
            chunks.append(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _env_like(name: str) -> bool:
    lowered = name.lower()
    return lowered.endswith(".env") or ".env." in lowered


def _read_env_files(project: Path) -> List[Tuple[str, bytes]]:
    """The plain files of `.deep-qa/env/` that travel with `--state`: every one except `pilot.env` and the names that start with a dot. Any other file whose lowercase name ends in `.env` or holds `.env.`
    (`pilot.env.bak`, `local.env`, `.env`) is `Stop(2)` before anything is sent: it may hold values that `--state` must never carry. A link, a folder, an odd name, a file over `MAX_SCOPE_BYTES` or more than
    `MAX_ENV_FILES` files is `Stop(2)`: nothing is sent."""
    paths.check_state_dir(project)
    folder = paths.state_dir(project) / ENV_FOLDER
    try:
        info = os.lstat(str(folder))
    except FileNotFoundError:
        return []
    except OSError:
        raise Stop(2, "--state: .deep-qa/env cannot be looked at") from None
    if not stat.S_ISDIR(info.st_mode):
        raise Stop(2, "--state: .deep-qa/env is a link or not a folder")
    try:
        with os.scandir(str(folder)) as scan:
            names = sorted(entry.name for entry in scan)
    except OSError:
        raise Stop(2, "--state: .deep-qa/env cannot be read") from None
    found: List[Tuple[str, bytes]] = []
    for name in names:
        if name != PILOT_ENV and _env_like(name):
            raise Stop(2, "--state: .deep-qa/env/%s looks like an env file (its name ends in .env or holds .env.): values go to a lease only through `secrets --env-file` from pilot.env, so rename or remove it; nothing was sent"
                       % plain_text(name, 60))
        if name == PILOT_ENV or name.startswith("."):
            continue
        if _ENV_FILE_NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--state: .deep-qa/env holds a file whose name is not plain (%s): letters, digits, `.`, `_` and `-` only" % plain_text(name, 60))
        if len(found) >= MAX_ENV_FILES:
            raise Stop(2, "--state: .deep-qa/env holds more than %d files" % MAX_ENV_FILES)
        try:
            found.append((name, importkit.read_plain(folder / name, MAX_SCOPE_BYTES, base=project)))
        except importkit.Skip:
            raise Stop(2, "--state: .deep-qa/env/%s is not a plain file of at most %d bytes (a link or a folder does not count)" % (name, MAX_SCOPE_BYTES)) from None
    return found


def _scope_tar(target: Path, data: bytes, env_files: Sequence[Tuple[str, bytes]] = ()) -> int:
    """A tar archive of `scope.yml` and, when there are any, `env/<file>` (mode 0600; the folder `env` 0700), owned by nobody in particular."""
    with tarfile.open(str(target), "w") as archive:
        member = tarfile.TarInfo("scope.yml")
        member.size, member.mode, member.mtime, member.uid, member.gid, member.uname, member.gname = len(data), 0o600, 0, 0, 0, "", ""
        archive.addfile(member, io.BytesIO(data))
        if env_files:
            folder = tarfile.TarInfo(ENV_FOLDER)
            folder.type, folder.mode, folder.mtime, folder.uid, folder.gid, folder.uname, folder.gname = tarfile.DIRTYPE, 0o700, 0, 0, 0, "", ""
            archive.addfile(folder)
            for name, body in env_files:
                member = tarfile.TarInfo("%s/%s" % (ENV_FOLDER, name))
                member.size, member.mode, member.mtime, member.uid, member.gid, member.uname, member.gname = len(body), 0o600, 0, 0, 0, "", ""
                archive.addfile(member, io.BytesIO(body))
    return os.stat(str(target)).st_size


def _send(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], tar_file: Path, command: str, what: str) -> None:
    code, message = lease.PUSH(["cat", str(tar_file)], _argv(root, rec, environ, command), PUSH_TIMEOUT_S, _ssh_env(environ))
    if code != 0:
        raise Stop(4, "sending %s to the machine failed: %s" % (what, plain_text(message, 200)))


def _tracked_env_files(project_tar: Path) -> List[str]:
    """The regular files of the copy that are env files: the lower-case base name starts with `.env` or is `_env_like`, and does not end in `.example`, `.sample`, `.template` or `.dist` (names only, sorted, as the archive holds them)."""
    found: List[str] = []
    with tarfile.open(str(project_tar), "r:") as archive:
        for member in archive:
            if not member.isreg():
                continue
            base = posixpath.basename(member.name).lower()
            if base.endswith(ENV_TEMPLATE_SUFFIXES):
                continue
            if base.startswith(".env") or _env_like(base):
                found.append(member.name)
    return sorted(found)


def _live_shaped_env_files(project_tar: Path, names: Sequence[str]) -> List[Tuple[str, str]]:
    """Of the env files `names` of the copy, those of at most `MAX_ENV_SCAN_BYTES` that hold a value with the shape of a live credential: `(name, label)`, the label of `secrets_scrub.production_shape` (never any of the value)."""
    wanted = set(names)
    shaped: List[Tuple[str, str]] = []
    with tarfile.open(str(project_tar), "r:") as archive:
        for member in archive:
            if member.name not in wanted or not member.isreg() or member.size > MAX_ENV_SCAN_BYTES:
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            label = secrets_scrub.production_shape(handle.read(MAX_ENV_SCAN_BYTES).decode("utf-8", "replace"))
            if label is not None:
                shaped.append((member.name, label))
    return sorted(shaped)


def _running_containers(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str]) -> Dict[str, int]:
    """The containers of this machine that carry the run label (`deep-qa.run`: a sandbox's services and the tool containers), as `{run label: count}`. A machine whose Docker does not answer has none; a failed ssh call is `Stop(4)`."""
    code, out, err = _ssh(root, rec, environ, _RUNNING_COMMAND)
    if code in (255, 124):
        raise Stop(4, "asking the machine about its containers failed (exit %d)%s" % (code, ": " + _remote_text(err) if _remote_text(err) else ""))
    found: Dict[str, int] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        match = _RUNNING_LINE_RE.fullmatch(line.rstrip())
        if match is not None:
            label = plain_text(match.group(2) or "", 40) or "(no label)"
            found[label] = found.get(label, 0) + int(match.group(1))
    return found


def cmd_push(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    project = Path(os.path.abspath(args.project))
    if not project.is_dir():
        raise Stop(2, "--project is not a directory")
    project_sha = _head(project, "the project")
    checkout = _plugin_is_checkout(PLUGIN_ROOT)
    plugin_sha = _head(PLUGIN_ROOT, "the plugin") if checkout else None
    loose = _untracked(project)
    if loose:
        raise Stop(2, "refused: %d file(s) of the project are neither tracked nor ignored, and only `git archive HEAD` is sent: commit them or ignore them (%s%s)"
                   % (len(loose), ", ".join(loose[:5]), ", ..." if len(loose) > 5 else ""))
    scope = _read_scope(project) if args.state else None
    env_files = _read_env_files(project) if args.state else []
    base = _base(args.lease)
    run_dir = paths.run_dir(root, str(rec["run_id"]))
    try:
        state_mod.check_engine(run_dir, args.lease, "ssh")                    # before anything leaves: a run bound to another engine is refused here, a run without a plan too
    except state_mod.InputError as exc:
        raise Stop(2, str(exc))
    except ValueError:
        raise Stop(2, "the run %s has no readable plan.json: make the run again with state.py new-run" % plain_text(str(rec["run_id"]), 40)) from None
    sent = 0
    with tempfile.TemporaryDirectory(prefix="deepqa-push-") as scratch:
        folder = Path(scratch)
        project_tar, plugin_tar, scope_tar = folder / "project.tar", folder / "plugin.tar", folder / "scope.tar"
        _archive(project, project_tar, ".", ":(exclude).deep-qa")
        ignore_changed, ignore_skipped = _ignore_the_state(project_tar, folder / "project-ignored.tar")
        os.replace(str(folder / "project-ignored.tar"), str(project_tar))
        sent += os.stat(str(project_tar)).st_size
        env_names = _tracked_env_files(project_tar)
        allowed = sorted({posixpath.normpath(name.strip().lstrip("/")) if name.strip() else "" for name in args.allow_env_file} - {""})      # a name as the archive holds it: relative, no `./`
        refused = [(name, label) for name, label in _live_shaped_env_files(project_tar, env_names) if name not in allowed]
        if refused:
            name, label = refused[0]
            raise Stop(2, "refused: the tracked file %s has the shape of a live credential (%s)%s: remove it from git or replace the value; to send it anyway name it with --allow-env-file; nothing was sent"
                       % (plain_text(name, 120), label, " and %d more file(s) have one (%s)" % (len(refused) - 1, ", ".join(plain_text(n, 120) for n, _l in refused[1:6])) if len(refused) > 1 else ""))
        allowed_found = [name for name in allowed if name in env_names]
        for name in allowed:
            if name not in env_names:
                cmdkit.warn("--allow-env-file %s names no env file of the pushed copy: it allows nothing" % plain_text(name, 120))
        if checkout:
            sent += _archive(PLUGIN_ROOT, plugin_tar)
        else:
            plugin_sha, plugin_size = _pack_plugin(PLUGIN_ROOT, plugin_tar)
            sent += plugin_size
        up = _running_containers(root, rec, environ)
        running = sum(up.values())
        if running and not args.while_running:
            raise Stop(4, "refused: the sandbox of this lease is up (%d container(s) of run %s); a push would leave its bind mounts on deleted folders: run sandbox.py down on the machine first, or pass --while-running to push anyway"
                       % (running, ", ".join(sorted(up)[:5]) + (", ..." if len(up) > 5 else "")))
        if env_names:
            cmdkit.warn("the pushed copy holds %d tracked env file(s): check that none carries a real value; values reach the machine through remote.py secrets" % len(env_names))
        proof = json.dumps({"schema": lease.PUSH_EVIDENCE_SCHEMA, "lease": args.lease, "project": PROJECT, "project_sha": project_sha}, sort_keys=True, separators=(",", ":"))
        _send(root, rec, environ, project_tar,                           # the evidence of the old copy goes first and the new one is written last: a copy that was not sent whole has none (`lease.pushed_copy_sha`)
              "mkdir -p {b}/{p} && rm -f {b}/{e} {b}/{e}.new && find {b}/{p} -mindepth 1 -maxdepth 1 ! -name .deep-qa -exec rm -rf {{}} + && tar -xf - -C {b}/{p}"
              " && (umask 077 && printf %s {j} > {b}/{e}.new) && mv -f {b}/{e}.new {b}/{e}".format(b=base, p=PROJECT, e=lease.PUSH_EVIDENCE, j=shlex.quote(proof)), "the project")
        _send(root, rec, environ, plugin_tar, "rm -rf {b}/{g} && mkdir -p {b}/{g} && tar -xf - -C {b}/{g}".format(b=base, g=PLUGIN), "the plugin")
        if scope is not None:
            sent += _scope_tar(scope_tar, scope, env_files)
            folder_state = "{b}/{p}/.deep-qa".format(b=base, p=PROJECT)
            _send(root, rec, environ, scope_tar,
                  "umask 077 && mkdir -p {d} && chmod 700 {d} && rm -rf {d}/{e} && tar -xf - -C {d} --no-same-permissions && chmod 600 {d}/scope.yml"
                  " && if [ -d {d}/{e} ]; then chmod 700 {d}/{e} && find {d}/{e} -type f -exec chmod 600 {{}} +; fi".format(d=folder_state, e=ENV_FOLDER), "the scope")
    try:
        state_mod.bind_engine(run_dir, args.lease, "ssh")                      # only now: every archive was sent
    except state_mod.InputError as exc:
        raise Stop(2, str(exc))
    except ValueError:
        raise Stop(2, "the run %s has no readable plan.json: make the run again with state.py new-run" % plain_text(str(rec["run_id"]), 40)) from None
    detail = {"remote": "push", "lease": args.lease, "project_sha": project_sha, "plugin_sha": plugin_sha, "bytes": sent, "state": scope is not None, "ignore_lines": len(ignore_changed)}
    if ignore_skipped:
        detail["ignore_skipped"] = len(ignore_skipped)
    if env_files:
        detail["env_files"] = len(env_files)
    if running:
        detail["sandbox_running"] = running
    if allowed_found:
        detail["env_files_allowed"] = [plain_text(name, 120) for name in allowed_found[:MAX_LISTED_IGNORE]]      # the override of a safety refusal is in the audit trail, not only in the summary
    _note(root, rec, detail)
    shown: Dict[str, Any] = {"lease": args.lease, "project_sha": project_sha, "plugin_sha": plugin_sha, "bytes": sent,
                             "ignore_lines": [plain_text(path, 120) for path in ignore_changed[:MAX_LISTED_IGNORE]]}      # the files of the copy that got the `.deep-qa/` line
    if len(ignore_changed) > MAX_LISTED_IGNORE:
        shown["ignore_lines_total"] = len(ignore_changed)
    if ignore_skipped:
        shown["ignore_skipped"] = [plain_text(path, 120) for path in ignore_skipped[:MAX_LISTED_IGNORE]]            # links and the like: not followed, not changed
    if scope is not None:
        shown["state"] = ["scope.yml"] + ["%s/%s" % (ENV_FOLDER, name) for name, _body in env_files]
    if env_names:
        shown["env_files_in_copy"] = [plain_text(name, 120) for name in env_names[:MAX_LISTED_IGNORE]]
        shown["env_files_in_copy_total"] = len(env_names)
    if allowed_found:
        shown["env_files_allowed"] = [plain_text(name, 120) for name in allowed_found[:MAX_LISTED_IGNORE]]
    if running:
        shown["sandbox_running"] = running
    _emit(shown)
    return 0


# ---------------------------------------------------------------- secrets

def _env_file_values(root: Path, given: str) -> Dict[str, str]:
    """The `NAME=value` pairs of one plain file directly inside the project's `.deep-qa/env/` (no link on the path), in file order. A value is the text after the first `=`, or the text between one pair of single
    quotes (`pilot_env.py` writes those); a blank line and a line that starts with `#` are skipped. A name twice, a line that is no assignment or a file over the caps is `Stop(2)`, never quoting the line."""
    real_root = Path(os.path.realpath(str(root)))
    absolute = Path(os.path.abspath(given))
    path = Path(os.path.realpath(str(absolute.parent))) / absolute.name
    if path.parent != real_root / paths.STATE_DIR / ENV_FOLDER:
        raise Stop(2, "--env-file must be a file directly inside the project's .deep-qa/%s/" % ENV_FOLDER)
    try:
        text = importkit.read_plain(path, MAX_ENV_FILE_BYTES, base=real_root).decode("utf-8")
    except importkit.Skip:
        raise Stop(2, "--env-file is not a plain file of at most %d bytes (a link on the path does not count)" % MAX_ENV_FILE_BYTES) from None
    except UnicodeDecodeError:
        raise Stop(2, "--env-file is not UTF-8 text") from None
    try:
        return envfile.parse(text, max_names=MAX_ENV_FILE_NAMES)
    except envfile.EnvFileError as exc:
        raise Stop(2, "--env-file %s" % exc) from None


def cmd_secrets(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    if args.env_file is not None:
        values = _env_file_values(root, args.env_file)
        names = list(values)
    else:
        names = args.names.split(",") if args.names else []
        if not names or len(names) > MAX_NAMES or len(set(names)) != len(names) or any(_NAME_RE.fullmatch(n) is None for n in names):
            raise Stop(2, "--names is a comma-separated list of 1 to %d distinct variable names" % MAX_NAMES)
        values = {}
    for name in names:
        if _name_refused(name):
            raise Stop(2, "refused: %s is a credential of this plugin's own or a setting that changes how a command runs (shell, loader, interpreter, git, docker, ssh): it never goes to a rented machine" % name)
    if args.env_file is None:
        missing = [n for n in names if not environ.get(n)]
        if missing:
            raise Stop(2, "not set in this command's environment: %s" % ", ".join(missing))
        values = {n: environ[n] for n in names}
    shaped = [(n, secrets_scrub.production_shape(values[n])) for n in names]
    shaped = [(n, label) for n, label in shaped if label is not None]
    if shaped:
        raise Stop(2, "refused: %s ha%s the shape of a live credential (%s): no production secret goes to a rented machine"
                   % (", ".join(n for n, _l in shaped), "s" if len(shaped) == 1 else "ve", ", ".join(sorted({label for _n, label in shaped}))))
    try:
        lines = [envfile.line_for(name, values[name]) for name in names]                   # a value that the strict form cannot hold is refused here, before anything is sent
    except envfile.EnvFileError as exc:
        raise Stop(2, "refused: %s" % exc) from None
    text = "".join(line + "\n" for line in lines)
    if not args.yes:
        _emit({"lease": args.lease, "address": rec["ip"], "would_send": names, "consent": "needed: run it again with --yes to send these to the machine at that address"})
        cmdkit.warn("nothing was sent: --yes is the consent to put these %d value(s) on the rented machine at %s (the address its key file in the state home vouches for)" % (len(names), rec["ip"]))
        return 3
    target = "%s/%s" % (_base(args.lease), SECRETS_FILE)
    _step(root, rec, environ, "umask 077 && mkdir -p {b} && cat > {t}.new && chmod 600 {t}.new && mv -f {t}.new {t}".format(b=_base(args.lease), t=target),
          "writing secrets.env", data=text.encode("utf-8"))
    _note(root, rec, {"remote": "secrets", "lease": args.lease, "names": names})
    _emit({"lease": args.lease, "sent": names})
    return 0


# ---------------------------------------------------------------- exec

# What `exec --with-secrets` runs on the machine in place of `. secrets.env`: the file is read line by line and only a line `NAME=value` whose name is plain and passes the shared list (`envfile.refused`, as the
# `case` patterns PATTERNS, the name in upper case) is evaluated, with `set -a` on, so an older `secrets.env` that holds a proxy, a trust store or a loader name exports none of them. A line that is no assignment
# is never evaluated. Each skipped name is named on standard error (names only), and a count of the lines that were no assignment. POSIX shell only; one line, so that `exec_command` can join it with `; `.
SECRETS_LOADER = (
    'set -a; sk=; bad=0; while IFS= read -r l || [ -n "$l" ]; do '
    'case "$l" in ""|"#"*) continue;; esac; '
    'case "$l" in *=*) ;; *) bad=$((bad+1)); continue;; esac; '
    'n=${l%%=*}; '
    'case "$n" in ""|[0-9]*|*[!A-Za-z0-9_]*) bad=$((bad+1)); continue;; esac; '
    'u=$(printf %s "$n" | tr a-z A-Z); '
    'case "$u" in PATTERNS) sk="$sk $n"; continue;; esac; '
    'eval "$l"; done < SECRETS_FILE; set +a; '
    '[ -z "$sk" ] || printf "%s\\n" "deep-qa: --with-secrets did not export these names, which change how a command runs:$sk" >&2; '
    '[ "$bad" -eq 0 ] || printf "%s\\n" "deep-qa: --with-secrets skipped $bad line(s) of secrets.env that are no NAME=value" >&2')


def _word(text: str, plugin: str, secrets: str = "") -> str:
    return shlex.quote(text.replace(PLACEHOLDER, plugin).replace(SECRETS_PLACEHOLDER, secrets))


def exec_command(lease_id: str, home: str, argv: Sequence[str], with_secrets: bool, timeout: int = 0, exec_id: Optional[str] = None) -> str:
    """The one command line the remote shell gets for `exec`: the plugin's path put into the words that name it, then every word quoted, behind `exec --` so that no word of `argv` is read as an option of `exec`. Nothing of `argv` is ever left for the shell to read.
    With a `timeout` (seconds) the command runs under `timeout -k KILL_AFTER_S timeout`; without `--with-secrets` the machine's scripts are told not to print the note about a role's variable that is not set (there is no value to hide: none was loaded).
    With an `exec_id` (hex) the command's environment holds `DEEP_QA_EXEC_ID=<id>`, which every process it starts inherits: `_stop_exec` ends them by it."""
    base = "%s/%s" % (home, _base(lease_id))
    plugin = "%s/%s" % (base, PLUGIN)
    parts = ["%s=%s; export %s" % (PLUGIN_VAR, shlex.quote(plugin), PLUGIN_VAR), "cd %s || exit 97" % shlex.quote("%s/%s" % (base, PROJECT))]
    if not with_secrets:
        parts.insert(1, "%s=0; export %s" % (secrets_scrub.UNSET_NOTE_ENV, secrets_scrub.UNSET_NOTE_ENV))
    if exec_id is not None:
        if re.fullmatch(r"[0-9a-f]{8,64}", exec_id, re.ASCII) is None:
            raise ValueError("an exec id is hexadecimal")
        parts.insert(1, "%s=%s; export %s" % (EXEC_ID_VAR, exec_id, EXEC_ID_VAR))
    secrets_path = "%s/%s" % (base, SECRETS_FILE)
    secrets = shlex.quote(secrets_path)
    if with_secrets:
        parts.append("[ -r %s ] || exit 98; %s" % (secrets, SECRETS_LOADER.replace("PATTERNS", envfile.shell_case_patterns()).replace("SECRETS_FILE", secrets)))
    elif any(SECRETS_PLACEHOLDER in w for w in argv):
        parts.append("[ -r %s ] || exit 98" % secrets)                    # a command that is given the file's path needs the file; its own error would not say which one is missing
    limit = "timeout -k %d %d " % (KILL_AFTER_S, timeout) if timeout > 0 else ""
    parts.append("exec -- " + limit + " ".join(_word(w, plugin, secrets_path) for w in argv))      # `--` first: bash's `exec` takes options (`-c`, `-l`, `-a NAME`), and a command word that starts with `-` must never be read as one
    return "; ".join(parts)


def _remote_home(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str]) -> str:
    out = _step(root, rec, environ, 'printf %s "$HOME"', "reading the login's home folder")
    home = out.decode("utf-8", "replace")
    if _HOME_RE.fullmatch(home) is None:
        raise Stop(4, "the machine's home folder is not a plain absolute path")
    return home


def _pump(pipe: Any, sink: Any, lock: threading.Lock, root: Path, stream: str = "stdout", on_broken: Optional[Callable[[], None]] = None) -> None:
    """Copy `pipe` to `sink` line by line: each line cleaned of escape sequences and with the project's secret values hidden (`secrets_scrub.scrub(..., structured=True, state=...)`: a line that is JSON is JSON
    after it, a document printed over many lines is read as one, and every string under a secret-sounding key is hidden). A line is cleaned and scrubbed whole: one of `LINE_CAP` bytes or more is never printed in pieces (a value or an escape sequence could
    straddle the cut), it is read to its end and replaced by one marker line that says how much was dropped and how to fetch the file. The masker never sees a dropped line, so the stream is put in the state in which every line that follows is hidden (`masking.hide_rest`). A reader that has gone away (`| head`) ends the copy: `on_broken` is called."""
    state: State = []                          # the open brackets of the JSON that was printed so far: a secret-named array that opens on one line is still one on the next
    while True:
        chunk = pipe.readline(LINE_CAP)
        if not chunk:
            return
        if len(chunk) >= LINE_CAP and not chunk.endswith(b"\n"):
            dropped = len(chunk)
            while True:
                more = pipe.readline(LINE_CAP)
                if not more:
                    break
                dropped += len(more) - (1 if more.endswith(b"\n") else 0)
                if more.endswith(b"\n"):
                    break
            text = "[deep-qa: a line of %s of %d bytes or more was dropped: %d bytes; to read the file, fetch it with `remote.py get`]\n" % (stream, LINE_CAP, dropped)
            hide_rest(state)                   # the masker never saw that line, so it cannot know what the line opened (`api_keys: [` and 70 KB): every line that follows on this stream is hidden
        else:
            text = termtext.clean(chunk).text
            if _UNSET_NOTE_RE.fullmatch(text) is None:
                text = secrets_scrub.scrub(text, root, structured=True, state=state)
            if not text.endswith("\n"):
                text += "\n"
        try:
            with lock:
                sink.write(text)
                sink.flush()
        except BrokenPipeError:
            if on_broken is not None:
                on_broken()
            return


def _silence(stream: Any) -> None:
    """Point the descriptor of `stream` at /dev/null, so that the flush at the end of the process has nowhere to fail (a reader that closed the pipe)."""
    try:
        target = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(target, stream.fileno())
        finally:
            os.close(target)
    except (OSError, ValueError, AttributeError):
        pass


def _timeout_arg(text: str) -> int:
    try:
        value = int(text, 10) if re.fullmatch(r"[0-9]{1,12}", text, re.ASCII) else -1
    except ValueError:
        value = -1
    if value < 0 or value > MAX_TIMEOUT_S:
        raise argparse.ArgumentTypeError("--timeout is a whole number of seconds from 0 (no limit) to %d" % MAX_TIMEOUT_S)
    return value


# The processes of one `exec` command on the machine: every process of the login whose environment holds the command's id (`DEEP_QA_EXEC_ID`, set by `exec_command`; a child inherits it, also one that left the
# command's process group or session, which `timeout`'s group signal does not reach; one `grep -z` over the environments, so a busy machine is not forked over), and every descendant of those by parent id: the
# plugin's tool runners start their tools with a scrubbed environment (no `DEEP_QA_*`), so a Hurl, ZAP or Maestro child holds no id, but it is still a child (or grandchild) of a process that does. The tree is read once,
# before the first signal, so that ending a parent does not hide its children (they would be adopted by init). TERM first, up to five seconds, then KILL. It prints `ended=N` (the processes it found) and always exits 0; the script
# is passed as one word with the id after it, so nothing of this side is ever read as shell text. Its own processes do not hold the id in their environment. A tool that was started in a session of its own and whose parent
# is gone, or one that runs in a container, is reached by neither the id nor the tree.
_STOP_SCRIPT = (
    'id="$1"; roots=$(grep -lzx "' + EXEC_ID_VAR + '=$id" /proc/[0-9]*/environ 2>/dev/null | sed \'s|^/proc/||; s|/environ$||\'); '
    'pids=$(ps -e -o pid= -o ppid= 2>/dev/null | awk -v roots="$roots" -v me="$$" \'BEGIN{n=split(roots,r," "); for(i=1;i<=n;i++) want[r[i]]=1} '
    '{par[$1]=$2; ord[++m]=$1} END{do{ch=0; for(i=1;i<=m;i++){p=ord[i]; if(!(p in want) && (par[p] in want)){want[p]=1; ch=1}}}while(ch); '
    'for(p in want) if(p!=me) print p}\'); [ -n "$pids" ] || pids="$roots"; n=0; for p in $pids; do n=$((n+1)); done; '
    'if [ "$n" -gt 0 ]; then kill -TERM $pids 2>/dev/null; i=0; alive="$pids"; '
    'while [ "$i" -lt 10 ]; do alive=""; for p in $pids; do kill -0 "$p" 2>/dev/null && ! grep -q "^State:.Z" "/proc/$p/status" 2>/dev/null && alive="$alive $p"; done; [ -z "$alive" ] && break; sleep 0.5; i=$((i+1)); done; '
    '[ -n "$alive" ] && kill -KILL $alive 2>/dev/null; fi; echo "ended=$n"; exit 0')
_ENDED_RE = re.compile(r"ended=([0-9]{1,6})")


def _stop_exec(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], exec_id: str) -> Optional[int]:
    """End the processes of the `exec` command with this id on the machine: how many it found, or None when the call itself failed (best effort: nothing is raised, so that the caller's own outcome is not hidden)."""
    try:
        code, out, _err = _ssh(root, rec, environ, "bash -c %s _ %s" % (shlex.quote(_STOP_SCRIPT), shlex.quote(exec_id)), timeout=STOP_TIMEOUT_S)
    except (OSError, ValueError):
        return None
    found = _ENDED_RE.search(out.decode("utf-8", "replace")) if code == 0 else None
    return int(found.group(1)) if found is not None else None


_SHELL_SYNTAX = frozenset("*?<>|;")
_CODE_FLAG_RE = re.compile(r"-[ce]+", re.ASCII)       # `-c`, `-e` and a cluster of only those two (`-ec`), no other word that happens to end in c or e (`-name`, `-lc`) (`sh -c`, `python3 -c`, `node -e`, `sed -e`): the word after it is a script or an expression, in which the syntax is meant


def _shell_syntax_note(words: Sequence[str]) -> Optional[str]:
    """The one note for a command with a word that holds `*`, `?`, `<`, `>`, `|` or `;`: `exec` runs no shell, so such a word reaches the program as it is. A word that follows `-c` or `-e` is a script or an expression (`sh -c '...'`, `python3 -c '...'`): the syntax in it is meant, and it gets no note."""
    for index, word in enumerate(words):
        if index and _CODE_FLAG_RE.fullmatch(words[index - 1]) is not None:
            continue
        if any(ch in word for ch in _SHELL_SYNTAX):
            return ("[deep-qa: exec runs no shell: a `*`, `?`, `<`, `>`, `|` or `;` in a word reaches the program as it is; for a glob, a pipe or a redirect run a shell: exec -- sh -c '...' "
                    "(write the literal run id inside the script: no `$VAR` of this side is set there)]")
    return None


def cmd_exec(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    words = list(args.command)
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        raise Stop(2, "exec needs a command after --")
    limit_s = int(args.timeout)
    home = _remote_home(root, rec, environ)
    exec_id = secrets.token_hex(8)
    command = exec_command(args.lease, home, words, args.with_secrets, limit_s, exec_id)
    note = _shell_syntax_note(words)
    if note is not None:
        cmdkit.warn(note)
    started = time.monotonic()
    proc = SPAWN(_argv(root, rec, environ, command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env(environ))
    lock = threading.Lock()
    broken = threading.Event()

    def reader_gone() -> None:
        broken.set()
        try:
            proc.terminate()
        except OSError:
            pass

    pumps = [threading.Thread(target=_pump, args=(proc.stdout, sys.stdout, lock, root, "stdout", reader_gone), daemon=True),
             threading.Thread(target=_pump, args=(proc.stderr, sys.stderr, lock, root, "stderr", reader_gone), daemon=True)]
    abandoned = False
    ended: Optional[int] = None
    try:
        for thread in pumps:
            thread.start()
        try:
            code = proc.wait(timeout=limit_s + GRACE_S if limit_s else None)
        except subprocess.TimeoutExpired:
            abandoned = True
            proc.kill()
            code = proc.wait()
        elapsed = time.monotonic() - started
        code = code if code >= 0 else 128 - code
        cut = bool(limit_s) and elapsed >= limit_s - 1 and (abandoned or code == CUT_CODE or code == 137)       # `timeout` exits 124 for a command it stopped, 137 when it had to kill it
        if cut or broken.is_set():                              # before the output is waited for: a process of the command that left its group, or one that no `timeout` reached, still holds it open
            ended = _stop_exec(root, rec, environ, exec_id)     # the limit fired or the reader went away: what `timeout` could not reach is ended by the command's id
        for thread in pumps:
            thread.join(10.0 if (abandoned or cut or broken.is_set()) else None)
    except BaseException:                                       # an interrupt, a caller's timeout (SIGTERM is turned into SystemExit): the command on the machine must not outlive its caller
        proc.kill()
        proc.wait()
        _stop_exec(root, rec, environ, exec_id)
        raise
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    if broken.is_set():                                         # the reader went away: the command goes with it, even a quiet one that would not write again (it was ended above)
        code = 141
        _silence(sys.stdout)
        _silence(sys.stderr)
    elif cut:
        code = CUT_CODE
        with lock:
            if abandoned:
                if ended:
                    sys.stderr.write("[deep-qa: this side stopped waiting after %d s; %d process(es) of the command were ended on the machine]\n" % (int(elapsed), ended))
                else:
                    sys.stderr.write("[deep-qa: this side stopped waiting after %d s; the command may still be running on the machine: it ends at its own --timeout (0 means never) or at its next write]\n" % int(elapsed))
            else:
                sys.stderr.write("[deep-qa: the command was stopped after %d s]\n" % limit_s)
                if ended:
                    sys.stderr.write("[deep-qa: %d process(es) that left the command's process group were ended too]\n" % ended)
            sys.stderr.flush()
    detail = {"remote": "exec", "lease": args.lease, "command": plain_text(os.path.basename(words[0].replace(PLACEHOLDER, "")), 60), "words": len(words), "secrets": bool(args.with_secrets), "exit": code}
    if cut and not broken.is_set():
        detail["cut"] = True
        if ended:
            detail["ended"] = ended
    _note(root, rec, detail)
    return code


# ---------------------------------------------------------------- pull

def _ensure_private_dir(path: Path) -> None:
    """A real folder (never a link) of mode 0700, created when it is not there."""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        os.mkdir(str(path), 0o700)
        return
    if not stat.S_ISDIR(info.st_mode):
        raise Stop(5, "%s is a link or not a folder" % plain_text(path.name, 60))


def _download(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, target: Path, *, limit: Optional[int] = None, what: str = "fetching the run folder",
              too_big: Optional[str] = None, explain: Optional[Mapping[int, str]] = None, timeout: Optional[float] = None, accept: Sequence[int] = (0,)) -> int:
    """The standard output of `command` into `target`, at most `limit` bytes (default: `MAX_PULL_TOTAL_BYTES` + the archive's own overhead); the size, or Stop 4. `what` names the step in a failure,
    `too_big` is the refusal for a stream over the limit, and `explain` gives a plain reason for the exit codes the command itself uses. A call that outlasts `timeout` (default `PULL_TIMEOUT_S`) is killed.
    Only the exit codes in `accept` (default: 0) are a success; `pull` also accepts tar's 1, and every other code, a tar exit 2 included, is Stop 4."""
    limit = MAX_PULL_TOTAL_BYTES + MAX_PULL_MEMBERS * 1024 if limit is None else limit
    proc = SPAWN(_argv(root, rec, environ, command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env(environ))
    errors: List[bytes] = []

    def drain() -> None:
        errors.append(proc.stderr.read(ERROR_CAP) or b"")
        while proc.stderr.read(CHUNK):
            pass

    reader = threading.Thread(target=drain, daemon=True)
    timer = threading.Timer(PULL_TIMEOUT_S if timeout is None else max(0.0, timeout), proc.kill)
    total = 0
    try:
        reader.start()
        timer.start()
        with open(str(target), "wb") as handle:
            while True:
                block = proc.stdout.read(CHUNK)
                if not block:
                    break
                total += len(block)
                if total > limit:
                    proc.kill()
                    raise Stop(4, too_big or "refused: the run folder on the machine is larger than %d MiB" % (MAX_PULL_TOTAL_BYTES >> 20))
                handle.write(block)
        code = proc.wait()
        reader.join()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        timer.cancel()
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    if code not in accept:
        shown = _remote_text(errors[0] if errors else b"")
        if explain and code in explain:
            raise Stop(4, "%s failed: %s" % (what, explain[code]))
        raise Stop(4, "%s failed (exit %d)%s" % (what, code, ": " + shown if shown else ""))
    return total


PULL_NO_FOLDER = 97                    # the exit code of `_pull_command` when the runs folder is not there (`tar` itself never exits with it)
TAR_CHANGED = 1                        # GNU tar's exit 1: "some files differ" (a file changed as it was read, or went away); the archive is still written, whole, so it is checked and not refused by its exit code
_PULL_EXPLAIN = {PULL_NO_FOLDER: "the run folder is not on the machine (run `push` first)"}


def _pull_command(lease_id: str, run_id: str) -> str:
    """The remote command that writes the run folder as a tar archive on standard output, without the derived folders (`tar` matches a name below any folder, `--no-anchored`)."""
    excluded = " ".join(["--exclude=%s" % shlex.quote(name) for name in DERIVED_FOLDERS]
                        + ["--exclude=%s" % shlex.quote("%s/%s" % (run_id, name)) for name in SECRET_FOLDERS])
    return "cd {b}/{p}/.deep-qa/runs || exit {no}; tar -cf - {x} --warning=no-file-changed -- {r}".format(b=_base(lease_id), p=PROJECT, x=excluded, r=run_id, no=PULL_NO_FOLDER)


LEFT_OUT_STATUS = "deep-qa-left-out-status="


def _left_out(root: Optional[Path], rec: Mapping[str, Any], environ: Mapping[str, str], lease_id: str, run_id: str, timeout: Optional[float] = None) -> Tuple[List[str], bool]:
    """`(paths, known)`: what `_pull_command` leaves out of the run folder, as paths below it (what the machine says is data: only a path that starts with the run id is kept, cleaned and cut), and whether the
    listing worked. A listing that failed (no runs folder, a `find` that stopped) is `known` False, and the summary says `left_out_unknown`: an empty list then does not mean that nothing was left out."""
    names = " -o ".join(["-name %s" % shlex.quote(name) for name in DERIVED_FOLDERS]
                        + ["-path %s" % shlex.quote("%s/%s" % (run_id, name)) for name in SECRET_FOLDERS])
    command = "cd {b}/{p}/.deep-qa/runs 2>/dev/null && find {r} \\( {n} \\) -prune -print 2>/dev/null; echo {s}$?".format(b=_base(lease_id), p=PROJECT, r=run_id, n=names, s=LEFT_OUT_STATUS)
    found: List[str] = []
    known = False
    for line in _step(root, rec, environ, command, "listing the derived folders of the run", timeout=SMALL_TIMEOUT_S if timeout is None else max(1.0, timeout)).decode("utf-8", "replace").splitlines():
        if line.startswith(run_id + "/"):
            found.append(plain_text(line[len(run_id) + 1:], 120))
        elif line.strip() == LEFT_OUT_STATUS + "0":
            known = True
    return sorted(found), known


def _listed(items: Sequence[Any]) -> List[Any]:
    return list(items[:MAX_LISTED])


def _member_parts(name: str, run_id: str) -> Tuple[str, ...]:
    """The path of an archive member below the run folder, as a tuple of names; Stop 4 for anything that is not a plain relative path inside `<run id>/`."""
    if not name or len(name) > MAX_NAME_CHARS or name.startswith("/") or "\\" in name:
        raise Stop(4, "refused: the archive holds an absolute path or an unusable name")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or parts[0] != run_id or len(parts) > MAX_DEPTH:
        raise Stop(4, "refused: the archive holds a path outside the run folder")
    for part in parts:
        if part == ".." or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in part):
            raise Stop(4, "refused: the archive holds a path with .. or a control character")
    return tuple(parts[1:])


def _kind_word(member: "tarfile.TarInfo") -> str:
    if member.issym() or member.islnk():
        return "link"
    if member.ischr() or member.isblk():
        return "device"
    if member.isfifo():
        return "fifo"
    return "other"


def _check_archive(archive: "tarfile.TarFile", run_id: str) -> Tuple[List[Tuple["tarfile.TarInfo", Tuple[str, ...]]], List[Dict[str, str]]]:
    """`(members, skipped)`, checked before anything is written. Members: regular files and folders, plain paths below the run folder, no name twice, the size caps. Skipped: a link, a device,
    a fifo or any other entry that is not a plain file or folder, as `{"path", "kind"}`: it is never created here, whatever it points at. A path that is not plain is refused whatever the entry is."""
    found: List[Tuple["tarfile.TarInfo", Tuple[str, ...]]] = []
    skipped: List[Dict[str, str]] = []
    seen = set()
    total = 0
    count = 0
    for member in archive:
        count += 1
        if count > MAX_PULL_MEMBERS:
            raise Stop(4, "refused: the archive holds more than %d entries" % MAX_PULL_MEMBERS)
        parts = _member_parts(member.name, run_id)
        if parts in seen:
            raise Stop(4, "refused: the archive holds one name twice (%s)" % plain_text("/".join(parts), 80))
        seen.add(parts)
        if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            skipped.append({"path": plain_text("/".join(parts) or run_id, 120), "kind": _kind_word(member)})
            continue
        if member.isreg():
            if parts == (INCOMPLETE,):
                raise Stop(4, "refused: %s is this script's own marker, not a name a run may have" % INCOMPLETE)
            if member.size > MAX_PULL_FILE_BYTES:
                raise Stop(4, "refused: a file of the run is larger than %d MiB (%s)" % (MAX_PULL_FILE_BYTES >> 20, plain_text("/".join(parts), 80)))
            total += member.size
            if total > MAX_PULL_TOTAL_BYTES:
                raise Stop(4, "refused: the run folder holds more than %d MiB" % (MAX_PULL_TOTAL_BYTES >> 20))
        found.append((member, parts))
    if not found:
        raise Stop(4, "the machine sent no run folder")
    return found, skipped


def _unpack(archive: "tarfile.TarFile", members: Sequence[Tuple["tarfile.TarInfo", Tuple[str, ...]]], stage: Path) -> Tuple[int, int]:
    """Write the checked members below `stage`: new files only (`O_EXCL`, never through a link), mode 0600 for files and 0700 for folders, whatever the archive says. `(files, bytes)`."""
    files = written = 0
    for member, parts in members:
        target = stage.joinpath(*parts)
        if member.isdir():
            os.makedirs(str(target), mode=0o700, exist_ok=True)
            continue
        os.makedirs(str(target.parent), mode=0o700, exist_ok=True)
        source = archive.extractfile(member)
        if source is None:
            raise Stop(4, "refused: an entry of the archive has no content")
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            left = member.size
            while left > 0:
                block = source.read(min(CHUNK, left))
                if not block:
                    raise Stop(4, "refused: the archive is cut short")
                handle.write(block)
                left -= len(block)
                written += len(block)
        files += 1
    return files, written


def _copies_of(parent: Path, run_id: str) -> List[Tuple[int, str]]:
    """The copies of `run_id` in `parent`, as `(number, name)`: `<run>` is number 1, `<run>.<N>` is number N (`pilot.copy_parts` is the one grammar). Any other name (a dot-named staging folder, `<run>.notes`, a number
    that is too long) is not a copy. A `parent` that is not there has none; one that cannot be read is Stop 5."""
    found: List[Tuple[int, str]] = []
    try:
        names = [entry.name for entry in os.scandir(str(parent))]
    except FileNotFoundError:
        return found
    except OSError:
        raise Stop(5, "cannot read the folder of the pulled runs") from None
    for name in names:
        parts = pilot.copy_parts(name)
        if parts is not None and parts[0] == run_id:
            found.append((parts[1], name))
    return sorted(found)


def _numbered_destination(parent: Path, run_id: str) -> Path:
    """The place of the next numbered copy: `<run>` when there is none, else `<run>.<N>` with N one above the highest number there is, so a number is not used twice even when a copy was moved away. Stop 4 when that
    number is past `MAX_COPY_NUMBER` (a name `_copies_of` could not see again)."""
    copies = _copies_of(parent, run_id)
    top = max([number for number, _name in copies] + [0])
    if top >= MAX_COPY_NUMBER:
        raise Stop(4, "no free copy number for run %s: the copies already reach .%d (move some away)" % (run_id, MAX_COPY_NUMBER))
    return parent / (run_id if top == 0 else "%s.%d" % (run_id, top + 1))


def _earlier_copies(root: Path, parent: Path, run_id: str) -> Tuple[Optional[Dict[str, Any]], int]:
    """`(the newest complete copy, the number of copies that are not complete)` of the run that are already here. A copy is complete when it holds no `incomplete.json` (its ledger verified when it was pulled): a copy that
    failed verification is never the earlier copy. The newest is `{"dir", "age_seconds", "complete"}` (its folder's modification time is the time of its pull: `cmd_pull` sets it), or None."""
    newest: Optional[Tuple[float, str]] = None
    incomplete = 0
    for _number, name in _copies_of(parent, run_id):
        try:
            info = os.lstat(str(parent / name))
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        if pilot.marked_incomplete(parent / name):
            incomplete += 1
        elif newest is None or info.st_mtime > newest[0]:
            newest = (info.st_mtime, name)
    if newest is None:
        return None, incomplete
    return {"dir": os.path.relpath(str(parent / newest[1]), str(root)), "age_seconds": max(0, int(time.time() - newest[0])), "complete": True}, incomplete


def _fetch_run(root: Optional[Path], rec: Mapping[str, Any], environ: Mapping[str, str], lease_id: str, run_id: str, parent: Path, destination: Path, numbered: bool,
               shown_as: Callable[[Path], str], *, listing_timeout: Optional[float] = None, download_timeout: Optional[float] = None) -> Dict[str, Any]:
    """One run folder of the machine into `destination` (a folder of `parent`, made complete or not at all): the archive that `_pull_command` writes, fetched into a dot-named staging folder, checked
    (`_check_archive`), unpacked (`_unpack`), its ledger verified (`_verify`; a chain that does not verify gets `incomplete.json`) and renamed into place. The one path of `pull` and of `rescue`, so that
    both leave the secrets folder out, never overwrite, never create a link and never trust a name the machine chose. `shown_as` is how a path is named in a refusal. Returns the
    destination (it moves on when another copy took the number: `numbered`), the counts, the chain, whether it verified, and what was left out and skipped, and `undated` (the copy's time could not be set to this pull's)."""
    undated = False
    stage = Path(tempfile.mkdtemp(prefix=".pull-%s-" % run_id, dir=str(parent)))              # a dot name: no run lookup sees it, and it is renamed into place only when complete
    try:
        archive_file = stage / ".archive.tar"
        left_out, left_out_known = _left_out(root, rec, environ, lease_id, run_id, listing_timeout)
        _download(root, rec, environ, _pull_command(lease_id, run_id), archive_file, timeout=download_timeout, explain=_PULL_EXPLAIN, accept=(0, TAR_CHANGED))
        content = stage / "run"
        os.mkdir(str(content), 0o700)
        try:
            archive = tarfile.open(str(archive_file), "r:")
        except (tarfile.TarError, OSError):
            raise Stop(4, "refused: what the machine sent is not a tar archive") from None
        with archive:
            try:
                members, skipped = _check_archive(archive, run_id)
                files, size = _unpack(archive, members, content)
            except (tarfile.TarError, OSError) as exc:
                raise Stop(4, "refused: the archive does not unpack safely (%s)" % type(exc).__name__) from None
        os.unlink(str(archive_file))
        chain = _verify(content)
        complete = chain["ok"]
        if not complete:
            write_json_atomic(content / INCOMPLETE, {"schema": SCHEMA_INCOMPLETE, "lease": lease_id, "run": run_id, "reason": chain["message"], "entries": chain["entries"],
                                                      "bad_seq": chain["bad_seq"]})
        for attempt in range(NUMBERED_TRIES if numbered else 1):
            try:
                os.rename(str(content), str(destination))
                break
            except OSError:                                                        # for a numbered pull: another pull took the number in the meantime, the next one is looked up again
                if not numbered or attempt + 1 >= NUMBERED_TRIES:
                    raise Stop(4, "could not put the pulled run in place: %s" % shown_as(destination)) from None
                destination = _numbered_destination(parent, run_id)
        try:
            os.utime(str(destination))                                             # the folder's time is the time of this pull, not of the newest file inside
        except OSError:
            undated = True                                                         # the verdict (the ledger check) does not depend on it; the age of this copy as an earlier copy does, so it is said
    finally:
        shutil.rmtree(str(stage), ignore_errors=True)
    return {"destination": destination, "files": files, "bytes": size, "chain": chain, "complete": complete, "left_out": left_out, "left_out_known": left_out_known, "skipped": skipped, "undated": undated}


def cmd_pull(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    if paths.RUN_ID_RE.fullmatch(args.run) is None:
        raise Stop(2, "invalid run id")
    folder = paths.state_dir(root) / "remote"
    parent = folder / args.lease / "runs"
    numbered = bool(getattr(args, "numbered", False))
    destination = _numbered_destination(parent, args.run) if numbered else parent / args.run
    try:
        taken = importkit.present(destination)
    except importkit.Skip:                                    # a place that cannot be looked at is not one that is free
        raise Stop(5, "cannot check whether %s exists" % os.path.relpath(str(destination), str(root))) from None
    if taken:
        raise Stop(2, "%s already exists: a pulled run is never overwritten (move it away to pull it again, or pull with --numbered to keep one more copy)" % os.path.relpath(str(destination), str(root)))
    earlier, earlier_incomplete = _earlier_copies(root, parent, args.run)
    for level in (folder, folder / args.lease, parent):
        _ensure_private_dir(level)
    got = _fetch_run(root, rec, environ, args.lease, args.run, parent, destination, numbered, lambda path: os.path.relpath(str(path), str(root)))
    destination, files, size, chain, complete, left_out, skipped, undated = (got[k] for k in ("destination", "files", "bytes", "chain", "complete", "left_out", "skipped", "undated"))
    shown = {"schema": SCHEMA_PULL, "lease": args.lease, "run": args.run, "dir": os.path.relpath(str(destination), str(root)), "files": files, "bytes": size,
             "ledger": {"ok": chain["ok"], "entries": chain["entries"], "message": chain["message"]}, "complete": complete,
             "left_out": _listed(left_out), "left_out_total": len(left_out), "skipped": _listed(skipped), "skipped_total": len(skipped), "earlier_copy": earlier, "earlier_incomplete": earlier_incomplete}
    if not got["left_out_known"]:
        shown["left_out_unknown"] = True                                           # the listing failed: an empty `left_out` is then no statement that nothing was left out
        cmdkit.warn("the listing of what the pull leaves out failed: left_out_unknown")
    if undated:
        shown["dated_by"] = "run"                                                  # only when it happened: the copy's time could not be set to this pull's, so a later pull's age for it comes from the run's own times
        cmdkit.warn("the time of the pulled copy could not be set to the time of this pull: a later pull will read its age from the run's own times")
    _note(root, rec, {"remote": "pull", "lease": args.lease, "run": args.run, "files": files, "bytes": size, "complete": complete, "left_out": len(left_out), "skipped": len(skipped),
                         "dir": shown["dir"], "copy": pilot.copy_parts(destination.name)[1]})
    _emit(shown)
    if skipped:
        cmdkit.warn("pull of run %s skipped %d entr%s that %s not a plain file or folder (nothing was created for %s): %s"
                    % (args.run, len(skipped), "y" if len(skipped) == 1 else "ies", "is" if len(skipped) == 1 else "are", "it" if len(skipped) == 1 else "them",
                       plain_text(", ".join("%s (%s)" % (e["path"], e["kind"]) for e in skipped[:5]) + (", ..." if len(skipped) > 5 else ""), 400)))
    if not complete:
        cmdkit.warn("the pulled ledger of run %s does not verify (%s): %s/%s marks the run incomplete; its findings are not to be trusted"
                    % (args.run, plain_text(chain["message"], 120), shown["dir"], INCOMPLETE))
        return 5
    return 0


def _verify(content: Path) -> Dict[str, Any]:
    """The guard's own `ledger.verify` on the pulled ledger. A run always has at least its `run.start`, so a missing or empty ledger is not a clean one."""
    path = content / "ledger.jsonl"
    try:
        result = ledger.verify(path)
        message, entries, ok, bad = result.message, result.entries, result.ok, result.bad_seq
    except Exception as exc:                  # a ledger that cannot even be read is a ledger that does not verify
        message, entries, ok, bad = "the ledger could not be read (%s)" % type(exc).__name__, 0, False, None
    if ok and entries == 0:
        ok, message = False, "the run has no ledger entries"
    try:
        os.unlink(str(content / "ledger.jsonl.lock"))                  # the lock `verify` took; the pulled run is a copy to read, not a ledger to append to
    except OSError:
        pass
    return {"ok": ok, "entries": entries, "message": message, "bad_seq": bad}


# ---------------------------------------------------------------- rescue: the timer's copy of the run folders

def _rescue_runs(rec: Mapping[str, Any], environ: Mapping[str, str], left: float) -> List[str]:
    """The run folders on the machine, newest first (at most `MAX_RESCUE_RUNS`): the names that `paths.RUN_ID_RE` accepts, from one listing of `<base>/project/.deep-qa/runs` (what the machine says is data)."""
    command = "cd {b}/{p}/.deep-qa/runs 2>/dev/null && ls -1 2>/dev/null; true".format(b=_base(rec["id"]), p=PROJECT)
    text = _step(None, rec, environ, command, "listing the run folders of the machine", timeout=max(1.0, min(SMALL_TIMEOUT_S, left))).decode("utf-8", "replace")
    names = sorted({line for line in text.splitlines() if paths.RUN_ID_RE.fullmatch(line)}, reverse=True)
    return names[:MAX_RESCUE_RUNS]


def _rescue_private(base: Path) -> Path:
    """`<state home>/deep-qa/rescue/<lease>`'s parent levels, made as real folders of mode 0700 (Stop 5 for a link or a file in the way); the state home itself is the user's own."""
    os.makedirs(str(base), mode=0o700, exist_ok=True)
    return base


def cmd_rescue(args: argparse.Namespace, root: Optional[Path], environ: Mapping[str, str]) -> int:
    """What the rescue timer runs (`lease.arm_rescue`): copy every run folder of the machine into `<state home>/deep-qa/rescue/<lease>/<run>` before the deletion deadline, then exit. It needs no project: the
    key file in the state home names the machine (address, login, key path) and the host key is the copy pinned beside it. Each run goes through `_fetch_run`, the code of `pull`: the same archive, the same
    checks, the secrets folder left out, nothing overwritten (a second rescue writes `<run>.2`), and `incomplete.json` for a ledger that does not verify. It ends within `RESCUE_CAP_S` and never later than
    `RESCUE_SLACK_S` before the lease's deadline: the copy must not make the machine outlive its hour. Exit 0 when every run was copied and verified (or there was nothing to do), 5 when a
    ledger does not verify, 4 when a run failed or the cap cut the copy, 2 for a key file that is not the lease's own."""
    started = time.monotonic()
    lease_id = args.lease
    key_file = lease.validated_key_file(args.env_file, lease_id, environ)
    try:
        values = lease.read_env_file(key_file)
    except FileNotFoundError:
        _emit({"schema": SCHEMA_RESCUE, "lease": lease_id, "runs": [], "cut": False, "skipped": "no key file: the lease is finished"})
        return 0
    deadline = lease.parse_stamp(values.get("DEEP_QA_LEASE_DEADLINE"))
    if deadline is None:
        raise Stop(4, "the key file of lease %s has no readable deadline: nothing is copied" % plain_text(lease_id, 40))
    budget = min(float(RESCUE_CAP_S), deadline - lease.CLOCK() - RESCUE_SLACK_S)
    if budget <= 0:
        _emit({"schema": SCHEMA_RESCUE, "lease": lease_id, "runs": [], "cut": False, "skipped": "past its deadline (or in the last minute before it): the machine is being deleted"})
        return 0
    facts = lease.rescue_facts(values, key_file, lease_id)
    if facts is None:
        raise Stop(4, "the key file of lease %s has no address, login or key path for the machine (a lease made before the rescue timer): nothing is copied" % plain_text(lease_id, 40))
    project = lease._root_of(values.get("DEEP_QA_LEASE_ROOT", ""))
    folder = lease.rescue_folder(environ, lease_id)
    if project is not None and lease._is_inside(folder, Path(project)):
        raise Stop(4, "refused: the state home is inside the project that made the lease: a rescued copy is never kept there")
    end = started + budget
    rec = {"id": lease_id, "rescue_facts": facts}
    levels = [folder.parent.parent, folder.parent, folder]
    _rescue_private(levels[0].parent)
    for level in levels:
        _ensure_private_dir(level)
    shown: Dict[str, Any] = {"schema": SCHEMA_RESCUE, "lease": lease_id, "runs": [], "cut": False}
    worst = 0

    def left() -> float:
        return end - time.monotonic()

    def cut() -> None:
        shown["cut"] = True

    try:
        runs = _rescue_runs(rec, environ, left())
    except Stop as exc:
        if left() <= 0:
            cut()
        shown["error"] = plain_text(exc.message, 200)
        runs = []
        worst = 4
    for run in runs:
        if left() <= 0:
            cut()
            break
        entry: Dict[str, Any] = {"run": run, "copied": False, "complete": False}
        try:
            destination = _numbered_destination(folder, run)
            got = _fetch_run(None, rec, environ, lease_id, run, folder, destination, True, lambda path: path.name, listing_timeout=left(), download_timeout=left())
        except Stop as exc:
            if left() <= 0:
                cut()
                entry["error"] = "cut by the %d-second cap" % int(budget)
            else:
                entry["error"] = plain_text(exc.message, 200)
            shown["runs"].append(entry)
            worst = worst or 4
            if shown["cut"]:
                break
            continue
        chain = got["chain"]
        entry.update({"copied": True, "complete": got["complete"], "dir": os.path.relpath(str(got["destination"]), str(folder.parent.parent.parent)), "files": got["files"], "bytes": got["bytes"],
                      "ledger": {"ok": chain["ok"], "entries": chain["entries"], "message": chain["message"]}, "left_out": _listed(got["left_out"]), "left_out_total": len(got["left_out"]),
                      "skipped_total": len(got["skipped"])})
        if not got["left_out_known"]:
            entry["left_out_unknown"] = True
        shown["runs"].append(entry)
        if not got["complete"]:
            worst = 5 if worst != 4 else worst
    _emit(shown)
    if shown["cut"]:
        cmdkit.warn("the rescue of lease %s stopped at its cap of %d seconds: the run folders listed as copied are in %s" % (plain_text(lease_id, 40), int(budget), os.path.relpath(str(folder), str(folder.parent.parent.parent))))
        return 4
    if worst == 5:
        cmdkit.warn("a rescued ledger of lease %s does not verify: its folder holds %s, and its findings are not to be trusted" % (plain_text(lease_id, 40), INCOMPLETE))
    elif worst:
        cmdkit.warn("the rescue of lease %s did not copy every run folder: %s" % (plain_text(lease_id, 40), plain_text("; ".join("%s: %s" % (e["run"], e["error"]) for e in shown["runs"] if e.get("error")) or shown.get("error", ""), 300)))
    return worst


# ---------------------------------------------------------------- put and get: one file across

def _file_name(given: str, option: str) -> str:
    if _FILE_NAME_RE.fullmatch(given or "") is None or given.endswith("."):
        raise Stop(2, "%s is one plain file name: 1 to 100 letters, digits, dots, underscores or dashes, starting with a letter or a digit" % option)
    return given


def cmd_put(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    name = _file_name(args.to, "--to")
    given = os.path.abspath(args.file)
    resolved = Path(os.path.realpath(os.path.dirname(given))) / os.path.basename(given)
    real_root = Path(os.path.realpath(str(root)))
    if real_root != resolved.parent and real_root not in resolved.parents:
        raise Stop(2, "refused: --file is a file of the project under test (a file outside it, such as a credentials file of the home folder, never travels to a rented machine)")
    if any(part.lower() == GIT_FOLDER for part in resolved.relative_to(real_root).parts):              # `.git/config` may hold a remote URL with a token; the path is the resolved one, so a link to a git folder counts
        raise Stop(2, "refused: --file is inside a %s folder (its config may hold a remote URL with a token): git data never travels in a file" % GIT_FOLDER)
    env_folder = real_root / paths.STATE_DIR / ENV_FOLDER
    if resolved.parent == env_folder or env_folder in resolved.parents:
        raise Stop(2, "refused: a file of .deep-qa/%s/ holds credentials and never travels in a file" % ENV_FOLDER)
    try:
        data = importkit.read_plain(Path(given), MAX_PUT_BYTES)
    except importkit.Skip:
        raise Stop(2, "--file is not a plain file of at most %d bytes (a link does not count)" % MAX_PUT_BYTES) from None
    text = data.decode("utf-8", "replace")
    label = secrets_scrub.production_shape(text)
    if label is not None:
        raise Stop(2, "refused: the file has the shape of a live credential (%s): no production secret goes to a rented machine" % label)
    if secrets_scrub.scrub_values(text, root) != text:
        raise Stop(2, "refused: the file holds a secret value of this project (a role's or a target's): a secret value never travels in a file")
    base = _base(args.lease)
    command = ("umask 077; cd {b}/{p} || exit 97; if [ -L .deep-qa ] || [ -L .deep-qa/{i} ]; then exit 91; fi; mkdir -p .deep-qa/{i} || exit 1; "
               "if [ -d .deep-qa/{i}/{n} ]; then exit 1; fi; "                    # `mv` would move the file into a folder of that name, not replace it
               "t=$(mktemp .deep-qa/{i}/.put.XXXXXX) || exit 1; if cat > \"$t\" && chmod 600 \"$t\" && mv -f \"$t\" .deep-qa/{i}/{n}; then exit 0; fi; rm -f \"$t\"; exit 1"
               ).format(b=base, p=PROJECT, i=INPUTS_FOLDER, n=shlex.quote(name))
    _step(root, rec, environ, command, "putting the file", data=data)
    shown = {"lease": args.lease, "path": ".deep-qa/%s/%s" % (INPUTS_FOLDER, name), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    _note(root, rec, {"remote": "put", "lease": args.lease, "name": name, "bytes": len(data)})
    _emit(shown)
    return 0


def _get_parts(given: str) -> List[str]:
    """The components of `--path` of `get`: a file directly in `.deep-qa/inputs/`, or one anywhere below `.deep-qa/runs/<run>/`; anything else (an absolute path, a `..`, an empty component, a name with a character outside the plain set) is Stop 2."""
    parts = given.split("/") if isinstance(given, str) and 0 < len(given) <= MAX_GET_PATH_CHARS else []
    if not parts or len(parts) > MAX_DEPTH or any(_GET_PART_RE.fullmatch(p) is None or p in (".", "..") for p in parts):
        raise Stop(2, "--path is a relative path of plain names (letters, digits, dots, underscores, dashes) without `..`")
    if parts[:2] == [paths.STATE_DIR, "runs"] and len(parts) >= 4 and paths.RUN_ID_RE.fullmatch(parts[2]) is not None:
        if any(part in SECRET_FOLDERS for part in parts[3:]):            # `pull` leaves `runs/<run>/secrets/` out and `get` is no way round that: the role tokens a login made never leave the machine
            raise Stop(2, "--path names a secrets folder of the run (%s): its files are never copied, by `get` as by `pull`" % ", ".join(SECRET_FOLDERS))
        return parts
    if parts[:2] == [paths.STATE_DIR, INPUTS_FOLDER] and len(parts) == 3:
        return parts
    raise Stop(2, "--path must be a file below .deep-qa/runs/<run>/ or directly in .deep-qa/%s/ of the remote project" % INPUTS_FOLDER)


_GET_EXPLAIN = {90: "a link on the path is not followed", 91: "the folder is not there", 92: "it is not a regular file (missing, a folder or a device)",
                93: "the file is larger than %d MiB" % (MAX_GET_BYTES >> 20), 97: "the remote project folder is not there (run `push` first)"}


def _get_command(lease_id: str, parts: Sequence[str]) -> str:
    checks = []
    for n in range(1, len(parts)):
        folder = shlex.quote("/".join(parts[:n]))
        checks.append("if [ -L {f} ]; then exit 90; fi; if [ ! -d {f} ]; then exit 91; fi;".format(f=folder))
    target = shlex.quote("/".join(parts))
    checks.append("if [ -L {t} ]; then exit 90; fi; if [ ! -f {t} ]; then exit 92; fi; if [ \"$(wc -c < {t})\" -gt {m} ]; then exit 93; fi;".format(t=target, m=MAX_GET_BYTES))
    return "cd {b}/{p} || exit 97; {c} exec head -c {n} -- {t}".format(b=_base(lease_id), p=PROJECT, c=" ".join(checks), n=MAX_GET_BYTES + 1, t=target)


def cmd_get(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    parts = _get_parts(args.path)
    name = _file_name(args.out if args.out is not None else parts[-1], "--out" if args.out is not None else "the file's own name (give --out)")
    folder = paths.state_dir(root) / "remote"
    files = folder / args.lease / FILES_FOLDER
    for level in (folder, folder / args.lease, files):
        _ensure_private_dir(level)
    final = files / name
    try:
        if stat.S_ISDIR(os.lstat(str(final)).st_mode):
            raise Stop(2, "%s is a folder: choose another --out" % name)
    except FileNotFoundError:
        pass
    fd, temp = tempfile.mkstemp(prefix=".get-", dir=str(files))
    os.close(fd)
    try:
        total = _download(root, rec, environ, _get_command(args.lease, parts), Path(temp), limit=MAX_GET_BYTES, what="fetching the file", explain=_GET_EXPLAIN,
                          too_big="refused: the file on the machine is larger than %d MiB" % (MAX_GET_BYTES >> 20))
        digest = hashlib.sha256()
        with open(temp, "rb") as handle:
            for block in iter(lambda: handle.read(CHUNK), b""):
                digest.update(block)
        os.replace(temp, str(final))                         # a link that stood at `final` is replaced by the file, never written through
    finally:
        try:
            os.unlink(temp)                                  # what is left of a failed download; nothing stands there after a rename
        except FileNotFoundError:
            pass
    shown = {"lease": args.lease, "path": os.path.relpath(str(final), str(root)), "bytes": total, "sha256": digest.hexdigest()}
    _note(root, rec, {"remote": "get", "lease": args.lease, "path": plain_text("/".join(parts), 200), "bytes": total})
    _emit(shown)
    return 0


# ---------------------------------------------------------------- status

_STATUS_COMMAND = (
    "d={d}; [ -d \"$d\" ] || d=.; df -Pk \"$d\" 2>/dev/null | awk 'NR==2 {{print \"disk_total_kb=\" $2; print \"disk_free_kb=\" $4}}'; "
    "for k in run tool; do if o=$(docker ps -q --filter \"label=deep-qa.$k\" 2>/dev/null); then n=$(printf %s \"$o\" | grep -c .); else n=unknown; fi; echo \"containers_$k=$n\"; done"
)
_STATUS_LINE_RE = re.compile(r"(disk_total_kb|disk_free_kb|containers_run|containers_tool)=([0-9]{1,15}|unknown)")


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease, environ)
    out = _step(root, rec, environ, _STATUS_COMMAND.format(d=lease.REMOTE_DIR), "reading the machine's state")
    found: Dict[str, Optional[int]] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        match = _STATUS_LINE_RE.fullmatch(line.strip())
        if match is not None:
            found[match.group(1)] = None if match.group(2) == "unknown" else int(match.group(2))
    deadline = lease.parse_stamp(rec.get("deadline_at"))
    record = {k: rec.get(k) for k in ("id", "kind", "zone", "run_id", "offer", "purpose", "engine", "surface", "created_at", "deadline_at", "prepared_at") if rec.get(k) is not None}
    if deadline is not None:
        record["minutes_left"] = max(0, int((deadline - lease.CLOCK()) // 60))
    _emit({"lease": record,
           "disk": {"total_kb": found.get("disk_total_kb"), "free_kb": found.get("disk_free_kb")},
           "containers": {"run": found.get("containers_run"), "tool": found.get("containers_tool")}})
    return 0


# ---------------------------------------------------------------- prepare-android

def _timed(seconds: int, words: Sequence[str]) -> str:
    """One remote command line: `words` quoted one by one, under `timeout -k KILL_AFTER_S seconds`. Nothing is left for the remote shell to read."""
    return "timeout -k %d %d %s" % (KILL_AFTER_S, seconds, " ".join(shlex.quote(w) for w in words))


def _virtualization_check() -> str:
    """The script of the check that runs in a NEW ssh session after the libraries script: the login can read and write `/dev/kvm` (the group the script added), the CPU's flags hold `vmx` or `svm`, and the home
    disk has `MIN_FREE_GB` free. One exit code each, so that nothing the machine prints is relayed."""
    return ("test -r {dev} && test -w {dev} || exit {kvm}; "
            "grep -Eq '^flags[[:space:]]*:.*[[:space:]](vmx|svm)([[:space:]]|$)' {cpu} || exit {flag}; "
            "free=$(df -Pk \"$HOME\" | awk 'NR==2 {{print $4}}'); [ \"${{free:-0}}\" -ge {floor} ] || exit {disk}"
            ).format(dev=shlex.quote(KVM_DEVICE), cpu=shlex.quote(CPUINFO_PATH), floor=MIN_FREE_GB * 1024 * 1024, kvm=NO_KVM_CODE, flag=NO_FLAG_CODE, disk=NO_DISK_CODE)


def _virtualization_reason(code: int) -> Optional[str]:
    if code == NO_KVM_CODE:
        return "this machine has no usable virtualization (%s is not readable and writable for the login): delete it and pick another offer" % KVM_DEVICE
    if code == NO_FLAG_CODE:
        return "this machine has no usable virtualization (no `vmx`/`svm` flag in %s: this CPU cannot run the emulator): delete it and pick another offer" % CPUINFO_PATH
    if code == NO_DISK_CODE:
        return "this machine has too little free disk (the home disk needs %d GB free for the SDK and its system image): delete it and pick an offer with a bigger disk" % MIN_FREE_GB
    return None


def _android_failed(root: Path, rec: Mapping[str, Any], what: str, code: int, err: bytes, reason: Optional[str] = None) -> Stop:
    """The stop of a failed step: it names the step and its exit code, shows what the step said (the machine hidden, the project's secret values hidden), says that the machine is NOT deleted and what the controller may do. A
    ledger note holds the step's name and nothing else. ssh's own failure (255) and a call that was cut (124) show no text: it would name the host."""
    _note(root, rec, {"remote": "prepare-android", "lease": rec["id"], "failed": what})
    if reason is None:
        shown = "" if code in (255, 124) else lease.hide_machine(_remote_text(err, FAILURE_TAIL_CHARS), rec)
        reason = shown or ("ssh could not reach the machine" if code == 255 else "")
    detail = (": " + reason) if reason else ""
    return Stop(4, "prepare-android: %s failed (exit %d)%s. The machine is not deleted and its deadline stays armed: `lease.py delete --lease %s` removes it, "
                   "or fix the cause and run prepare-android again" % (what, code, detail, rec["id"]))


# The look at the emulator's own record, before the preflight: `device.py up` writes `device.json` into the run folder (`emulator_pid`, `backend`), and the preflight expects a machine with no emulator on it
# (its ports are taken). The remote shell expands one fixed pattern (`<project>/.deep-qa/runs/*/device.json`) into the script's arguments, so the script itself walks no folder. One record of a `local-kvm`
# emulator whose process is alive is the proof: the script prints `emulator-up` and nothing else. A damaged record, a pid that is gone or a record of another backend is none.
_EMULATOR_LOOK = (
    "import json, os, sys\n"
    "for path in sys.argv[1:]:\n"
    "    try:\n"
    "        with open(path, encoding='utf-8') as handle:\n"
    "            record = json.load(handle)\n"
    "        pid = int(record['emulator_pid'])\n"
    "        if record.get('backend') == 'local-kvm' and pid > 1:\n"
    "            os.kill(pid, 0)\n"
    "            print('emulator-up')\n"
    "            break\n"
    "    except (OSError, ValueError, KeyError, TypeError):\n"
    "        pass\n")
EMULATOR_LOOK_TIMEOUT_S = 60


def _emulator_is_up(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], project: str) -> bool:
    """True when a run folder on the machine holds the record of a local emulator whose process is alive. A failing look is no proof (the preflight then runs and says what it finds)."""
    command = "timeout -k %d %d python3 -c %s %s/.deep-qa/runs/*/device.json" % (KILL_AFTER_S, EMULATOR_LOOK_TIMEOUT_S, shlex.quote(_EMULATOR_LOOK), shlex.quote(project))     # the pattern after the quoted project is the one thing the remote shell expands
    code, out, _err = _ssh(root, rec, environ, command, timeout=EMULATOR_LOOK_TIMEOUT_S + GRACE_S)
    return code == 0 and out.decode("utf-8", "replace").strip() == "emulator-up"


def cmd_prepare_android(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    """Prepare the Android parts on a Docker host that was created with `--with-android`, from the plugin copy that `push` left there: the libraries script, a check of the virtualization in a new session, each pinned tool in
    lock order, the emulator preflight. Nothing is deleted when a step fails: the controller chooses."""
    rec = _lease(root, args.lease, environ)
    if rec.get("android") is not True:
        raise Stop(4, "lease %s was not created with --with-android: the Android parts are not prepared on it" % plain_text(args.lease, 40))
    try:
        lock = lease.load_lock()
    except lease.LockError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)
    refusal = lease.licence_refusal(rec, lock)
    if refusal is not None:
        raise Stop(4, refusal)
    tools = lease.prepare_tools(lock, "android", docker_host=True)         # the containers run on this machine: the image tools are installed here, after the others
    plugin = "%s/%s" % (_base(args.lease), PLUGIN)
    project = "%s/%s" % (_base(args.lease), PROJECT)
    scripts = {name: "%s/%s" % (plugin, name) for name in (LIBRARIES_SCRIPT, PROVISION_SCRIPT, DEVICE_SCRIPT)}
    code, _out, err = _ssh(root, rec, environ, " && ".join("test -f %s" % shlex.quote(path) for path in scripts.values()))
    if code == 1:
        raise Stop(4, "the plugin is not on the machine: run `remote.py push --lease %s --project <project>` first" % args.lease)
    if code != 0:
        raise _android_failed(root, rec, "the look for the plugin on the machine", code, err)

    def run(what: str, words: Sequence[str], seconds: int) -> None:
        code, _out, err = _ssh(root, rec, environ, _timed(seconds, words), timeout=seconds + GRACE_S)
        if code != 0:
            raise _android_failed(root, rec, what, code, err)

    run("the libraries script", ["bash", scripts[LIBRARIES_SCRIPT]], LIBRARIES_TIMEOUT_S)
    code, _out, err = _ssh(root, rec, environ, _timed(VIRTUALIZATION_TIMEOUT_S, ["bash", "-c", _virtualization_check()]), timeout=VIRTUALIZATION_TIMEOUT_S + GRACE_S)   # a new ssh process: the kvm group is seen only now
    if code != 0:
        raise _android_failed(root, rec, "the machine check", code, err, _virtualization_reason(code))
    for tool in tools:
        run("installing %s" % tool, ["python3", "-B", scripts[PROVISION_SCRIPT], "install", "--tool", tool, "--yes"], INSTALL_TIMEOUT_S)
    summary = {"schema": SCHEMA_ANDROID, "lease": args.lease, "tools": tools, "kvm": "rw", "accel": "ok"}
    if _emulator_is_up(root, rec, environ, project):            # a second prepare while the emulator runs: its ports and memory are in use by design, so the preflight would fail on the emulator itself
        cmdkit.warn("the emulator on this machine is up (its record says so): the preflight was skipped, it expects a machine with no emulator on it")
        summary["preflight"] = "skipped"
    else:
        run("the preflight", ["python3", "-B", scripts[DEVICE_SCRIPT], "--root", project, "preflight", "--backend", "local-kvm"], PREFLIGHT_TIMEOUT_S)
    _note(root, rec, {"remote": "prepare-android", **{key: value for key, value in summary.items() if key != "schema"}})
    sys.stdout.write(secrets_scrub.scrub_document(summary, root) + "\n")
    return 0


# ---------------------------------------------------------------- the hop (plan 6, B7): a rented Mac reaches the sandbox because the Mac dials this machine

# The two scripts run on the lease with `bash -c SCRIPT _ MARKER`; the one new line comes on standard input. `awk` keeps every line that does not end in the marker, exactly as it is.
_HOP_AUTHORIZE_SCRIPT = (
    'set -eu; umask 077; marker="$1"; IFS= read -r new || exit 64; d="$HOME/.ssh"; f="$d/authorized_keys"; '
    'mkdir -p "$d"; chmod 700 "$d"; touch "$f"; chmod 600 "$f"; t=$(mktemp "$d/.deepqa-hop.XXXXXX"); trap \'rm -f "$t"\' EXIT; '
    'n=$(awk -v m="$marker" \'$NF == m {c++} END {print c+0}\' "$f"); awk -v m="$marker" \'$NF != m\' "$f" > "$t"; printf \'%s\\n\' "$new" >> "$t"; '
    'chmod 600 "$t"; mv -f "$t" "$f"; trap - EXIT; echo "replaced=$n"')
_HOP_REVOKE_SCRIPT = (
    'set -eu; umask 077; marker="$1"; d="$HOME/.ssh"; f="$d/authorized_keys"; [ -f "$f" ] || { echo "removed=0"; exit 0; }; '
    'n=$(awk -v m="$marker" \'$NF == m {c++} END {print c+0}\' "$f"); '
    'if [ "$n" -gt 0 ]; then t=$(mktemp "$d/.deepqa-hop.XXXXXX"); trap \'rm -f "$t"\' EXIT; awk -v m="$marker" \'$NF != m\' "$f" > "$t"; chmod 600 "$t"; mv -f "$t" "$f"; trap - EXIT; fi; echo "removed=$n"')


def hop_marker(run_id: str, lease_id: str) -> str:
    return HOP_MARKER % (run_id, lease_id)


def parse_hop_ports(text: str) -> List[int]:
    """`--ports 41001,41002` as a list of distinct ports (at most `MAX_HOP_PORTS`, 1 to 65535, plain digits); Stop 2 otherwise."""
    found: List[int] = []
    for word in (text or "").split(","):
        if _HOP_PORT_RE.fullmatch(word) is None or int(word) > 65535:
            raise Stop(2, "--ports takes plain port numbers (1 to 65535) separated by commas")
        if int(word) in found:
            raise Stop(2, "--ports names a port twice")
        found.append(int(word))
    if not found or len(found) > MAX_HOP_PORTS:
        raise Stop(2, "--ports takes one to %d ports" % MAX_HOP_PORTS)
    return found


def parse_hop_key(text: str) -> str:
    """The base64 part of ONE `ssh-ed25519` public key line (an optional single comment word is dropped): the line has no options, no second line and no other key type; the decoded key has the ed25519 layout. Stop 2 otherwise."""
    body = text.rstrip("\n")
    match = _HOP_KEY_RE.fullmatch(body)
    if match is None:
        raise Stop(2, "standard input must hold one ssh-ed25519 public key on one line (no options, no other key type, no second line)")
    try:
        raw = base64.b64decode(match.group(1), validate=True)
    except ValueError:
        raw = b""
    if len(raw) != len(_ED25519_HEAD) + 32 or not raw.startswith(_ED25519_HEAD):
        raise Stop(2, "standard input does not hold an ed25519 public key")
    return match.group(1)


def hop_line(blob: str, ports: Sequence[int], marker: str) -> str:
    """The one line of the login's key file. It allows local forwards (`-L`) to the named loopback ports only (`permitopen`), and no pty, agent, X11 or command (`restrict`, forced command `/bin/false`). It has no `permitlisten`, so the key may still request remote
    (`-R`) forwards: sshd keeps those on the lease's loopback (`GatewayPorts no`), and the lease is deleted after the session."""
    opens = ",".join('permitopen="127.0.0.1:%d"' % port for port in ports)
    return 'restrict,port-forwarding,%s,command="/bin/false" ssh-ed25519 %s %s' % (opens, blob, marker)


def _hop_failed(rec: Mapping[str, Any], what: str, code: int, err: bytes) -> Stop:
    """The stop of a failed hop step: the step's name and exit code, and what the machine said with the machine hidden (hidden first, cut after) and the project's secret values hidden; nothing for ssh's own failure (255) or a cut call (124)."""
    reason = ""
    if code in (255, 124):
        reason = "ssh could not reach the machine" if code == 255 else "the call timed out"
    else:
        text = lease.hide_machine(termtext.clean(err[-ERROR_CAP:]).text, rec)
        reason = secrets_scrub.scrub(plain_text(text.strip()[-FAILURE_TAIL_CHARS:], FAILURE_TAIL_CHARS))
    return Stop(4, "%s failed (exit %d)%s" % (what, code, ": " + reason if reason else ""))


def _hop_ssh(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, what: str, *, data: Optional[bytes] = None) -> bytes:
    code, out, err = _ssh(root, rec, environ, command, data=data)
    if code != 0:
        raise _hop_failed(rec, what, code, err)
    return out


def lease_published_ports(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], run_id: str) -> List[int]:
    """The host ports that run `run_id`'s sandbox publishes on the machine, read there with `sandbox.py ports --run RUN --json` (sorted). Stop 4 when it cannot be read or publishes none."""
    home = _hop_ssh(root, rec, environ, 'printf %s "$HOME"', "reading the login's home folder").decode("utf-8", "replace")
    if _HOME_RE.fullmatch(home) is None:
        raise Stop(4, "the machine's home folder is not a plain absolute path")
    command = exec_command(str(rec["id"]), home, ["python3", "-B", "%s/skills/deep-qa/scripts/sandbox.py" % PLACEHOLDER, "ports", "--run", run_id, "--json"], False, int(SMALL_TIMEOUT_S))
    out = _hop_ssh(root, rec, environ, command, "reading the ports of run %s's sandbox" % run_id)
    try:
        services = json.loads(out.decode("utf-8", "replace"))["services"]
        found = sorted({int(port) for by_target in services.values() for port in by_target.values()})
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop(4, "the sandbox's ports on the machine are not readable")
    if not found:
        raise Stop(4, "run %s's sandbox publishes no port on the machine" % run_id)
    return found


def authorize_hop(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], run_id: str, ports: Sequence[int], blob: str) -> bool:
    """Append the restricted line for `blob` and `ports` (see `hop_line` for exactly what it allows, `-R` included) to the login's `authorized_keys` (an older line with the same marker is replaced); `True` when one was replaced. Exit 2 for a port the run's sandbox does not publish."""
    published = lease_published_ports(root, rec, environ, run_id)
    for port in ports:
        if port not in published:
            raise Stop(2, "port %d is not published by run %s's sandbox on the machine" % (port, run_id))
    marker = hop_marker(run_id, str(rec["id"]))
    line = hop_line(blob, ports, marker)
    out = _hop_ssh(root, rec, environ, "bash -c %s _ %s" % (shlex.quote(_HOP_AUTHORIZE_SCRIPT), shlex.quote(marker)), "putting the hop's key into authorized_keys", data=(line + "\n").encode("ascii"))
    return out.strip() != b"replaced=0"


def revoke_hop(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], run_id: str) -> bool:
    """Take the lines that end in the hop's marker out of the login's `authorized_keys`; `True` when there were some. Every other line stays as it is, and a missing file is not created."""
    marker = hop_marker(run_id, str(rec["id"]))
    out = _hop_ssh(root, rec, environ, "bash -c %s _ %s" % (shlex.quote(_HOP_REVOKE_SCRIPT), shlex.quote(marker)), "taking the hop's key out of authorized_keys")
    return out.strip() != b"removed=0"


def check_run_id(run_id: str, what: str = "--run") -> str:
    """`run_id` when it has the shape of a run id; Stop 2 naming `what` otherwise."""
    if paths.RUN_ID_RE.fullmatch(run_id or "") is None:
        raise Stop(2, "%s is not a run id" % what)
    return run_id


def usable_lease(root: Path, lease_id: str, environ: Optional[Mapping[str, str]] = None) -> dict:
    """The record of a Docker host that may be used now (`_lease`): exit 2 for an unknown lease or one that is not a Docker host, exit 4 for a deleted one, one past its deadline or one whose address is not vouched for by its key file."""
    return _lease(root, lease_id, environ)


def _hop_run(run_id: str) -> str:
    return check_run_id(run_id)


def _hop_key_from_stdin() -> str:
    try:
        text = sys.stdin.read(MAX_HOP_KEY_CHARS + 1)
    except (UnicodeDecodeError, OSError):
        raise Stop(2, "standard input is not readable text")
    if len(text) > MAX_HOP_KEY_CHARS:
        raise Stop(2, "standard input is too long for one public key")
    return parse_hop_key(text)


def cmd_authorize_hop(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_id = _hop_run(args.run)
    ports = parse_hop_ports(args.ports)
    blob = _hop_key_from_stdin()
    rec = _lease(root, args.lease, environ)
    replaced = authorize_hop(root, rec, environ, run_id, ports, blob)
    _note(root, rec, {"remote": "authorize-hop", "lease": rec["id"], "run": run_id, "ports": ports, "replaced": replaced})
    summary = {"schema": SCHEMA_HOP, "action": "authorize", "lease": rec["id"], "run": run_id, "ports": ports, "marker": hop_marker(run_id, str(rec["id"])), "replaced": replaced}
    sys.stdout.write(secrets_scrub.scrub_document(summary, root) + "\n")
    return 0


def cmd_revoke_hop(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_id = _hop_run(args.run)
    rec = _lease(root, args.lease, environ)
    removed = revoke_hop(root, rec, environ, run_id)
    _note(root, rec, {"remote": "revoke-hop", "lease": rec["id"], "run": run_id, "removed": removed})
    summary = {"schema": SCHEMA_HOP, "action": "revoke", "lease": rec["id"], "run": run_id, "marker": hop_marker(run_id, str(rec["id"])), "removed": removed}
    sys.stdout.write(secrets_scrub.scrub_document(summary, root) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="remote.py", description="run the plugin's commands on a leased Docker host over ssh, and bring the run back", allow_abbrev=False)
    parser.add_argument("--root", help="project that holds the lease records (default: the current directory)")
    sub = parser.add_subparsers(dest="command_name", required=True)

    def add(name: str, func: Callable[..., int], help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, allow_abbrev=False)
        p.add_argument("--lease", required=True, help="the Docker host's lease id (a record of this project, not deleted, before its deadline)")
        p.set_defaults(func=func)
        return p

    p = add("push", cmd_push, "send the project's and the plugin's `git archive HEAD` to the machine")
    p.add_argument("--project", required=True, help="the project to send (a git work tree; untracked files are refused)")
    p.add_argument("--state", action="store_true", help="also send .deep-qa/scope.yml and the plain files of .deep-qa/env/ except pilot.env (mode 0600), and nothing else from .deep-qa/; a file there whose name ends in .env or holds .env. (a backup, a leftover tmp of pilot_env.py, even a dot-name) is refused with exit 2 before anything is sent: remove it by hand")
    p.add_argument("--while-running", action="store_true", help="push even when containers of this lease's sandbox are up (their bind mounts then point at deleted folders: run `sandbox.py down` on the machine first); the summary says how many were up")
    p.add_argument("--allow-env-file", action="append", default=[], metavar="PATH", help="a tracked env file of the project (its path as git holds it, e.g. config/prod.env) that may be sent although it has the shape of a live credential; repeatable, one file each")
    p = add("secrets", cmd_secrets, "write the named variables of this environment to the machine's secrets.env (needs --yes)")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--names", help="comma-separated variable names, read from this command's environment (at most %d)" % MAX_NAMES)
    which.add_argument("--env-file", metavar="FILE", help="a plain file directly inside the project's .deep-qa/env/ (NAME=value lines, at most %d names): the names and values are read from it, never from "
                                                          "the command line or the environment" % MAX_ENV_FILE_NAMES)
    p.add_argument("--yes", action="store_true", help="the human's consent to put these values on the rented machine")
    p = add("exec", cmd_exec, "run a command in the remote project (the word {PLUGIN} is the remote plugin's path, {SECRETS} the path of the lease's secrets.env)")
    p.add_argument("--with-secrets", action="store_true", help="load the machine's secrets.env into the command's environment")
    p.add_argument("--timeout", type=_timeout_arg, default=DEFAULT_TIMEOUT_S, metavar="SECONDS", help="stop the command after this many seconds (default %d; 0 = no limit): it runs under `timeout -k %d`, and a cut command exits %d" % (DEFAULT_TIMEOUT_S, KILL_AFTER_S, CUT_CODE))
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    p = add("rescue", cmd_rescue, "the rescue timer's command: copy every run folder of the machine into the state home (`deep-qa/rescue/<lease>/`), outside the project, then exit; needs no project: --env-file is the deadline's key file")
    p.add_argument("--env-file", required=True, metavar="FILE", help="the lease's key file in the state home (<state home>/deep-qa/leases/<project hash>/<lease>.env): it names the machine, and nothing in it is printed")
    p = add("put", cmd_put, "send one small plain file (at most 1 MiB) to .deep-qa/inputs/NAME of the remote project")
    p.add_argument("--file", required=True, help="the local file: a plain file, not a link, not under .deep-qa/env/, with no secret in it")
    p.add_argument("--to", required=True, metavar="NAME", help="its one plain file name on the machine")
    p = add("get", cmd_get, "fetch one file of a run folder or of .deep-qa/inputs/ of the remote project (at most 64 MiB) into .deep-qa/remote/<lease>/files/")
    p.add_argument("--path", required=True, help="a file below .deep-qa/runs/<run>/ or directly in .deep-qa/inputs/, relative to the remote project")
    p.add_argument("--out", metavar="NAME", help="the saved file's name (default: the file's own name)")
    p = add("pull", cmd_pull, "fetch a run folder into a new folder of .deep-qa/remote/<lease> and verify its ledger")
    p.add_argument("--run", required=True)
    p.add_argument("--numbered", action="store_true", help="never refuse an existing copy: write <run> first, then <run>.2, <run>.3, ... (each verified like a plain pull; the summary names the folder)")
    add("status", cmd_status, "the lease record, the machine's disk and its labelled containers")
    add("prepare-android", cmd_prepare_android, "prepare the Android parts on a Docker host made with --with-android, from the plugin copy there (push first): libraries, a virtualization check, the pinned tools, the emulator preflight")
    p = add("authorize-hop", cmd_authorize_hop, "put one restricted line (one ed25519 public key read from standard input; local forwards to the named loopback ports only, no pty, agent, X11 or command; remote -R forwards are not blocked, sshd keeps them on the lease's loopback) into the login's authorized_keys")
    p.add_argument("--run", required=True, help="the run whose sandbox on the machine publishes the ports")
    p.add_argument("--ports", required=True, metavar="P,P", help="the sandbox's published host ports the key may forward to (at most %d)" % MAX_HOP_PORTS)
    p = add("revoke-hop", cmd_revoke_hop, "take the line that authorize-hop wrote for this run out of authorized_keys (the line is found by its marker)")
    p.add_argument("--run", required=True)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    with secrets_scrub.unset_note(False):                 # this process holds no role values by design: the note that a variable is not set is the machine's to print, and only with --with-secrets
        try:
            args = build_parser().parse_args(None if argv is None else list(argv))
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
        if args.command_name == "rescue":
            return _standalone(args)
        return cmdkit.run_main(build_parser, argv)


def _standalone(args: argparse.Namespace) -> int:
    """`rescue` as the timer runs it: no project root, no `.deep-qa` check (its working folder is `/`), the same exit codes as `cmdkit.run_main`."""
    try:
        with cmdkit.unwind_on_signals():
            return int(args.func(args, None, os.environ))
    except Stop as exc:
        cmdkit.warn(exc.message)
        return exc.code
    except ValueError as exc:
        cmdkit.warn(str(exc))
        return 2
    except OSError as exc:
        cmdkit.warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
