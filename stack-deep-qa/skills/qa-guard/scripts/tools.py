"""Which scanner or attack tool a command line runs, and the least action class it needs.

`tool_of` looks through the usual wrappers (`env`, `sudo`, `timeout`, `npx`, `uvx`, `python -m`,
`docker run`, ...) to the program that really runs and returns its lower-case basename. Shells
are not unwrapped: a command line handed to `bash -c` is the shell's business and the guard
treats the shell itself as the tool (see `SHELLS`). `TOOL_MIN_CLASS` is the table of attack
tools and of the developer tools (the mobile `adb`, `emulator`, `xcrun`, `maestro`, the mitmproxy family; the plan 5 `inspector`, `mcp-inspector`, `mcpdo`, `conformance`, `mcp-proxy`, `tui-test`, `tmux`, `bats`); `adb_class`
reads an `adb` command by its subcommand, `xcrun_class` an `xcrun simctl` command by its subcommand, `inspector_class`, `tmux_class` and `tui_test_class` the words after theirs, and `required_class` is the strictest class of any table tool named on the command line, and None
when none is named. A short name that is also an ordinary word (`AMBIGUOUS_NAMES`) counts where a command
starts (`command_names`) and as a whole argv word anywhere (a launcher this module does not know hides the command);
only inside a longer string is it prose.

Two kinds of word are data and not a tool: every argument of the plugin's own read-only importers (`READ_ONLY_SCRIPTS`: they
read files and send nothing, and `--tool nuclei` is only a label; only the file of this plugin counts, found by its real path and matched against the eleven exact paths under
the plugin root (`IMPORTER_PATHS`), never a script of the same name elsewhere, not even under `skills/`; and only in a closed form: the importer run directly, or
`python[3] [plain flags] IMPORTER ...` with no wrapper, no `NAME=value` prefix, no flag that takes a value and no `--option`), and the value of a container's path option (`docker run -v
DIR:/zap/wrk`, `-w`, `--mount`: ZAP's working folder is named like a load tool).

A command that runs a command string `tool_of` cannot read (a container command that is a shell,
`npx -c`, an `env -S` string that does not parse, a wrapper chain past the unwrap cap) is reported
as a shell, so the guard refuses it as a shell wrapper instead of waving it through.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import stat
import sys
from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Tuple

CLASS_RANK = {"observe": 0, "mutate": 1, "active-scan": 2, "exploit": 3}

# plan 6, task 11 A3 T1 (gap 34): the plain HTTP clients. They are table tools with the floor `observe`; `http_client_class` reads the method and the body and raises the class to `mutate`.
# They are not in `DEV_TOOLS` (the hook's set: it asks about a developer tool in a project under test, which it must not do for a plain `curl`). `http`, `https`, `xh` and `httpie` are also
# ordinary words: they count where a command starts only.
HTTP_CLIENTS: FrozenSet[str] = frozenset(("curl", "wget", "http", "https", "xh", "xhs", "httpie"))
HTTPIE_FAMILY: FrozenSet[str] = frozenset(("http", "https", "xh", "xhs", "httpie"))           # the clients that read a body from standard input when it is not a terminal
HTTP_AMBIGUOUS: FrozenSet[str] = HTTPIE_FAMILY

TOOL_MIN_CLASS: Dict[str, str] = {
    "zap-baseline.py": "observe",
    **{name: "active-scan" for name in (
        "zap.sh", "zap", "zap-full-scan.py", "zap-api-scan.py", "nuclei", "schemathesis", "st", "cats",
        "nikto", "wapiti", "ffuf", "gobuster", "feroxbuster", "nmap", "masscan", "garak", "wfuzz", "dirb")},
    **{name: "exploit" for name in (
        "sqlmap", "dalfox", "sstimap", "sstimap.py", "commix", "commix.py", "ssrfmap", "ssrfmap.py",
        "strix", "shannon", "hydra", "msfconsole")},
    **{name: "load" for name in ("k6", "slowhttptest", "siege", "vegeta", "locust", "wrk")},
    # plan 4: the developer tools of the mobile half. The class is the floor; `adb` is read by its subcommand (`adb_class`).
    "adb": "observe",
    "emulator": "observe",
    "xcrun": "observe",
    "maestro": "mutate",
    **{name: "observe" for name in ("mitmproxy", "mitmdump", "mitmweb")},
    # plan 5: the MCP, command-line and terminal tools. The names are the `bin` maps of the pinned packages (`npm view`: `inspector`, `mcp-inspector` and `mcpdo` of
    # `@modelcontextprotocol/inspector@2.19.0`, `conformance` of `@modelcontextprotocol/conformance@0.2.0-alpha.12`, `mcp-proxy` of `mcp-proxy@6.11.8`, `bats` of bats-core;
    # `@microsoft/tui-test@0.1.1` has no `bin`: its command is the release archive's `tui-test`). The class is the floor; the readers below raise it
    # (`inspector_class`, `tmux_class`, `tui_test_class`). `mcpdo` starts a local daemon and has no reader: it is `mutate`.
    "inspector": "observe",
    "mcp-inspector": "observe",
    "mcpdo": "mutate",
    "conformance": "active-scan",
    "mcp-proxy": "mutate",
    "tui-test": "observe",
    "tmux": "observe",
    "bats": "mutate",
    **{name: "observe" for name in HTTP_CLIENTS},
}

# The mobile developer tools of the table: the guard reads `adb` by its subcommand, and the hook asks about them only in a project under test.
DEV_TOOLS: FrozenSet[str] = frozenset(("adb", "emulator", "xcrun", "maestro", "mitmproxy", "mitmdump", "mitmweb",
                                       "inspector", "mcp-inspector", "mcpdo", "mcp-proxy", "tui-test", "tmux", "bats"))

# Names that are also ordinary words (`st`, `cats`, `zap`): they raise the class only at a command position.
AMBIGUOUS_NAMES: FrozenSet[str] = frozenset((
    "st", "cats", "zap", "k6", "siege", "locust", "hydra", "shannon", "strix", "wrk", "vegeta", "emulator",
    "inspector", "conformance", "tmux", "bats")) | HTTP_AMBIGUOUS

# ZAP image names that run `zap.sh` when the container command names no tool.
ZAP_IMAGE_ALIASES: Dict[str, str] = {name: "zap.sh" for name in ("zaproxy", "zap-stable", "zap-weekly", "zap-bare")}

SHELLS: FrozenSet[str] = frozenset(("bash", "sh", "zsh", "dash", "ksh", "csh", "fish", "pwsh", "powershell", "cmd",
                                    "mksh", "tcsh", "ash", "yash", "rbash"))

_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_PYTHON_RE = re.compile(r"(python[0-9.]*|pypy[0-9.]*|pythonw|py)")
_VERSION_SPLIT_RE = re.compile(r"[=<>!~\[;@ ].*", re.DOTALL)
_MAX_UNWRAP = 32
_UNREADABLE = "sh"     # reported when the real command is hidden in a string we cannot read

# wrapper -> (options that take a value, number of positional words to skip before the command)
_WRAPPERS = {
    "env": (frozenset(("-u", "--unset", "-C", "--chdir")), 0),
    "sudo": (frozenset(("-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-T", "-D", "-R", "--user", "--group",
                        "--close-from", "--host", "--prompt", "--other-user", "--role", "--type",
                        "--command-timeout", "--chdir", "--chroot")), 0),
    "doas": (frozenset(("-u", "-C")), 0),
    "nice": (frozenset(("-n", "--adjustment")), 0),
    "nohup": (frozenset(), 0),
    "timeout": (frozenset(("-k", "--kill-after", "-s", "--signal")), 1),
    "time": (frozenset(("-f", "--format", "-o", "--output")), 0),
    "stdbuf": (frozenset(("-i", "-o", "-e", "--input", "--output", "--error")), 0),
    "ionice": (frozenset(("-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid")), 0),
    "exec": (frozenset(("-a",)), 0),
    "command": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "xargs": (frozenset(("-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args", "-P",
                         "--max-procs", "-s", "--max-chars", "--process-slot-var")), 0),
    "flock": (frozenset(("-w", "--timeout", "--wait", "-E", "--conflict-exit-code")), 1),
    "watch": (frozenset(("-n", "--interval")), 0),
    "busybox": (frozenset(), 0),
    "strace": (frozenset(("-o", "-e", "-p", "-s", "-u", "-E", "-a", "-b", "-I", "-O", "-P", "-S", "-X")), 0),
    "chroot": (frozenset(("--userspec", "--groups")), 1),
    # launchers (security review H1): each runs the command that follows its own options and positional words
    "taskset": (frozenset(), 1),
    "chrt": (frozenset(("-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline")), 1),
    "numactl": (frozenset(("-C", "--physcpubind", "-N", "--cpunodebind", "-m", "--membind", "-i", "--interleave",
                           "-p", "--preferred", "-w", "--weighted-interleave", "-S", "--shm", "-s", "--shmmap")), 0),
    "unbuffer": (frozenset(), 0),
    "setpriv": (frozenset(("--reuid", "--regid", "--ruid", "--rgid", "--euid", "--egid", "--groups", "--inh-caps",
                           "--ambient-caps", "--bounding-set", "--securebits", "--pdeathsig", "--selinux-label",
                           "--apparmor-profile", "--landlock-access", "--seccomp-filter", "--reset-env-var")), 0),
    "cpulimit": (frozenset(("-l", "--limit", "-p", "--pid", "-e", "--exe", "-P", "--path")), 0),
    "nsenter": (frozenset(("-t", "--target", "-S", "--setuid", "-G", "--setgid")), 0),
    "unshare": (frozenset(("--propagation", "-S", "--setuid", "-G", "--setgid", "--map-user", "--map-group",
                           "--map-users", "--map-groups", "--monotonic", "--boottime", "-R", "--root", "-w", "--wd")), 0),
    # more launchers (final fix wave A4, security review M1): each runs the command that follows its own options and positional words
    "proxychains": (frozenset(("-f",)), 0),
    "proxychains4": (frozenset(("-f",)), 0),
    "torsocks": (frozenset(("-a", "--address", "-P", "--port", "-u", "--user", "-p", "--pass")), 0),
    "parallel": (frozenset(("-j", "--jobs", "-n", "--max-args", "-N", "-a", "--arg-file", "--arg-file-sep", "-S", "--sshlogin", "--sshloginfile",
                            "--slf", "-d", "--delimiter", "-E", "--eof", "-I", "-L", "-l", "--max-lines", "--timeout", "--retries", "--results",
                            "--joblog", "--tmpdir", "--colsep", "-C", "--load", "--memfree", "--delay", "--halt", "--sqlmaster", "--wd",
                            "--workdir", "--env")), 0),
    "systemd-run": (frozenset(("--unit", "-u", "-p", "--property", "--description", "--slice", "--uid", "--gid", "-E", "--setenv", "--working-directory",
                               "--nice", "--service-type", "-M", "--machine", "-H", "--host", "--on-active", "--on-boot", "--on-startup",
                               "--on-unit-active", "--on-unit-inactive", "--on-calendar", "--timer-property", "--root-directory")), 0),
    "builtin": (frozenset(), 0),
    "runuser": (frozenset(("-u", "--user", "-g", "--group", "-G", "--supp-group", "-s", "--shell")), 0),
    "gdb": (frozenset(("-ex", "--eval-command", "-x", "--command", "-d", "--directory", "-cd", "--cd", "-s", "--symbols", "-e", "--exec", "-c", "--core",
                       "-p", "--pid", "-iex", "-ix", "--init-eval-command", "--init-command", "-D", "--data-directory", "-l", "-b")), 0),
    "valgrind": (frozenset(), 0),
    "ltrace": (frozenset(("-o", "--output", "-e", "-p", "-u", "-s", "-n", "-a", "-l", "-A", "-F", "-w")), 0),
    "perf": (frozenset(("-o", "--output", "-e", "--event", "-F", "--freq", "-p", "--pid", "-t", "--tid", "-C", "--cpu", "-G", "--cgroup", "-r", "--repeat",
                        "-D", "--delay", "-j", "--field-separator")), 1),
    "sshpass": (frozenset(("-p", "-f", "-d", "-P")), 0),
    "fakeroot": (frozenset(("-l", "--lib", "-f", "--faked", "-i", "-s")), 0),
    "eatmydata": (frozenset(), 0),
    "catchsegv": (frozenset(), 0),
    "faketime": (frozenset(("-f",)), 1),
    "cgexec": (frozenset(("-g",)), 0),
    "screen": (frozenset(("-S", "-t", "-c", "-p", "-e", "-s", "-T", "-h")), 0),
    "firejail": (frozenset(), 0),
    "xvfb-run": (frozenset(("-n", "--server-num", "-s", "--server-args", "-f", "--auth-file", "-e", "--error-file")), 0),
    "trickle": (frozenset(("-d", "-u", "-w", "-t", "-l", "-n", "-L")), 0),
    "dumb-init": (frozenset(("-r", "--rewrite")), 0),
    "tini": (frozenset(("-e", "-p")), 0),
    "toybox": (frozenset(), 0),
    "chronic": (frozenset(), 0),
    "ssh-agent": (frozenset(("-a", "-E", "-P", "-t")), 0),
    "dbus-launch": (frozenset(), 0),
    # launchers the plan 3 reviews found unread (plan 4, task 2, carry-over C1); their options are from their manual pages (`ctr` from its own `--help`, 2.2.5), not from a binary: an
    # option that is in no table is read as a flag, and a launcher that is not listed stays outside the hook (README). An option with an optional argument
    # (`systemd-nspawn --private-users[=...]`, `--volatile[=...]`) is no value option: its argument is given with `=`, so the next word is not its value
    "pkexec": (frozenset(("-u", "--user")), 0),
    "coproc": (frozenset(), 0),
    "lxc-attach": (frozenset(("-n", "--name", "-P", "--lxcpath", "-f", "--rcfile", "-s", "--namespaces", "-u", "--uid", "-g", "--gid", "-a", "--arch",
                              "-v", "--set-var", "--keep-var", "-o", "--logfile", "-l", "--logpriority", "-L", "--pty-log")), 0),
    "systemd-nspawn": (frozenset(("-D", "--directory", "--template", "-i", "--image", "--oci-bundle", "--root-hash", "--root-hash-sig", "--verity-data",
                                  "--pivot-root", "--chdir", "-u", "--user", "-M", "--machine", "--hostname", "--uuid", "--slice", "--property",
                                  "--personality", "--private-users-ownership", "--kill-signal", "--settings", "--network-interface",
                                  "--network-macvlan", "--network-ipvlan", "--network-veth-extra", "--network-bridge", "--network-zone", "-p", "--port",
                                  "--capability", "--drop-capability", "--system-call-filter", "--rlimit", "--oom-score-adjust", "--cpu-affinity",
                                  "--resolv-conf", "--timezone", "--link-journal", "--bind", "--bind-ro", "--tmpfs", "--overlay", "--overlay-ro", "-E",
                                  "--setenv", "--set-credential", "--load-credential", "--console", "--bind-user", "--ambient-capability", "-Z", "--selinux-context", "-L",
                                  "--selinux-apifs-context")), 0),
    # subcommand launchers: the command stands after the subcommand (`_LAUNCH_SUBCOMMANDS`) and its positional words (the count includes the subcommand),
    # with their own options between them
    "ctr": (frozenset(("-a", "--address", "-n", "--namespace", "--timeout", "--connect-timeout", "--log-uri", "--fifo-dir", "--cgroup", "--platform",
                       "--uidmap", "--gidmap", "--cpus", "--cpu-shares", "--cpuset-cpus", "--cpuset-mems", "--runtime", "--runtime-config-path",
                       "--runc-binary", "--runc-root", "--snapshotter", "--snapshotter-label", "--config", "-c", "--cwd", "--env", "--env-file",
                       "--label", "--annotation", "--mount", "--sandbox", "--with-ns", "--pid-file", "--gpus", "--memory-limit", "--cap-add",
                       "--cap-drop", "--seccomp-profile", "--apparmor-default-profile", "--apparmor-profile", "--blockio-config-file",
                       "--blockio-class", "--rdt-class", "--hostname", "--user", "-u", "--cpu-quota", "--cpu-period", "--rootfs-propagation",
                       "--device")), 3),
    "crictl": (frozenset(("-c", "--config", "-r", "--runtime-endpoint", "--image-endpoint", "--timeout")), 2),
    "lxc": (frozenset(("--project", "--env", "--user", "--group", "--cwd", "--mode")), 2),
    "incus": (frozenset(("--project", "--env", "--user", "--group", "--cwd", "--mode")), 2),
    "machinectl": (frozenset(("-H", "--host", "-M", "--machine", "-p", "--property", "-E", "--setenv", "--uid", "--working-directory", "-s", "--signal",
                              "-o", "--output", "-n", "--lines")), 2),
}
# subcommand launchers of `_WRAPPERS`: the words that start a command (the first positional word); any other subcommand (`lxc list`, `ctr images ls`) runs none
_LAUNCH_SUBCOMMANDS: Dict[str, FrozenSet[str]] = {
    "ctr": frozenset(("run",)), "crictl": frozenset(("exec",)), "lxc": frozenset(("exec",)), "incus": frozenset(("exec",)), "machinectl": frozenset(("shell",)),
}

# package runners -> options that take a value
_NPX_VALUE = frozenset(("-p", "--package"))
_NPX_CALL = _NPX_VALUE | frozenset(("-c", "--call"))      # `-c STRING` runs STRING in a shell
# plan 6, task 1: the package runners that read like `npx` (`npm exec`, `npm x`, `bun x`), `deno run npm:PACKAGE`, and a bare bin after `pnpm` or `yarn`; the same tables as the hook's
# (`tests/test_hook_guard.py` compares them). The options that take a value stand before the subcommand (`npm --prefix app exec nuclei`, `pnpm --filter web nuclei`).
_NPM_VALUE = frozenset(("--prefix", "-C", "-w", "--workspace", "--userconfig", "--globalconfig", "--registry", "--cache", "--loglevel", "--otp", "--tag", "--before",
                       "--script-shell", "--scope", "--location"))
_BUN_VALUE = frozenset(("--cwd", "--config", "-c", "--env-file", "--tsconfig-override", "--define", "-d", "--loader", "-l", "--preload", "-r", "--port", "--filter", "-F"))
_DENO_VALUE = frozenset(("-c", "--config", "--import-map", "--lock", "--cert", "--location", "--seed", "--v8-flags", "-L", "--log-level", "--preload", "--require", "--ext"))
_PM_VALUE = frozenset(("-C", "--dir", "-F", "--filter", "--filter-prod", "--reporter", "--workspace-concurrency", "--loglevel", "--registry", "--prefix", "--store-dir",
                       "--virtual-store-dir", "--network-concurrency", "--cwd", "--modules-folder", "--cache-folder", "--global-folder", "--link-folder", "--mutex",
                       "--network-timeout", "--proxy", "--https-proxy"))
# the subcommands of pnpm and yarn (v1 and Berry): any other word right after the options is the name of a bin the package manager runs
_PNPM_COMMANDS = frozenset((
    "add", "approve-builds", "audit", "bin", "bugs", "cache", "cat-file", "cat-index", "completion", "config", "c", "create", "dedupe", "deploy", "deprecate", "dist-tag",
    "dlx", "docs", "doctor", "env", "exec", "fetch", "find-hash", "get", "help", "i", "ignored-builds", "import", "info", "init", "install", "install-test", "it", "licenses",
    "link", "ln", "list", "ls", "ll", "la", "login", "logout", "m", "multi", "outdated", "owner", "pack", "patch", "patch-commit", "patch-remove", "peers", "ping", "prune",
    "publish", "query", "rb", "rebuild", "recursive", "remove", "restart", "rm", "root", "run", "run-script", "sbom", "search", "self-update", "server", "set", "setup", "show",
    "star", "stars", "start", "stop", "store", "t", "team", "test", "token", "tst", "un", "undeprecate", "uninstall", "unlink", "unpublish", "unset", "up", "update", "upgrade",
    "v", "view", "whoami", "why", "with", "dislink"))
_YARN_COMMANDS = frozenset((
    "access", "add", "audit", "autoclean", "bin", "cache", "check", "config", "constraints", "create", "dedupe", "dlx", "exec", "explain", "generate-lock-entry", "global", "help",
    "import", "info", "init", "install", "licenses", "link", "list", "login", "logout", "node", "npm", "outdated", "owner", "pack", "patch", "patch-commit", "plugin", "policies",
    "prune", "publish", "rebuild", "remove", "run", "search", "set", "stage", "start", "tag", "team", "test", "unlink", "unplug", "up", "upgrade", "upgrade-interactive", "version",
    "versions", "why", "workspace", "workspaces"))
_BIN_WORD_RE = re.compile(r"[\w.@+:/-]+")
_BUN_COMMANDS = frozenset((
    "x", "run", "install", "i", "add", "a", "remove", "rm", "update", "upgrade", "link", "unlink", "pm", "build", "test", "init", "create", "c", "repl", "outdated", "audit", "why",
    "patch", "publish", "info", "exec", "dev", "start", "pack", "completions", "feedback", "help", "ci"))
_YARN_FOREACH_VALUE = frozenset(("--from", "--include", "--exclude", "-j", "--jobs"))
_SOURCE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".py", ".sh")
# `env -S` and every abbreviation GNU env accepts of `--split-string` (`--s` is the shortest: no other long option of env starts with an `s`), spaced or with `=`
_ENV_SPLIT = frozenset(("-S",) + tuple("--split-string"[:n] for n in range(3, len("--split-string") + 1)))
_COMMAND_VALUE = frozenset(("-c", "--command"))           # `su`, `script` and `flock` run STRING in a shell
_EXEC_FLAGS = frozenset(("-exec", "-execdir", "-ok", "-okdir"))      # `find` runs the command that follows
_PIPX_VALUE = frozenset(("--spec", "--python", "--pip-args", "--index-url"))
_UVX_VALUE = frozenset(("--from", "--with", "-p", "--python", "--index", "--default-index", "--index-url",
                        "--extra-index-url", "--with-requirements", "--env-file", "--directory", "--project"))
_UV_RUN_VALUE = frozenset((
    "--with", "--with-editable", "--with-requirements", "--extra", "--group", "--no-group", "--only-group",
    "-p", "--python", "--project", "--directory", "--env-file", "--package", "--index", "--default-index",
    "--index-url", "--extra-index-url", "-f", "--find-links", "--config-file", "--from", "--cache-dir"))
_POETRY_VALUE = frozenset(("-C", "--directory", "-P", "--project"))
_PYTHON_VALUE = frozenset(("-W", "-X", "--check-hash-based-pycs"))

_DOCKER_VALUE = frozenset((
    "-e", "-v", "-p", "-w", "-u", "--name", "--network", "--entrypoint", "--env-file", "--mount", "--platform",
    "--workdir", "--user", "--volume", "--publish",
    "--add-host", "--cap-add", "--cap-drop", "--cpus", "-m", "--memory", "--memory-swap", "--hostname", "-h", "--label", "-l",
    "--pull", "--restart", "--security-opt", "--tmpfs", "--ulimit", "--device", "--dns", "--group-add",
    "--cidfile", "--log-driver", "--pid", "--ipc", "--shm-size", "--gpus", "--pids-limit",
    # the rest of `docker run --help` (engine 29.8.2), `docker create`, their hidden aliases, and the value options of podman and nerdctl
    "--annotation", "-a", "--attach", "--blkio-weight", "--blkio-weight-device", "--cgroup-parent", "--cgroupns", "--cpu-period", "--cpu-quota",
    "--cpu-rt-period", "--cpu-rt-runtime", "-c", "--cpu-shares", "--cpuset-cpus", "--cpuset-mems", "--detach-keys", "--device-cgroup-rule",
    "--device-read-bps", "--device-read-iops", "--device-write-bps", "--device-write-iops", "--dns-option", "--dns-search", "--domainname",
    "--env", "--expose", "--health-cmd", "--health-interval", "--health-retries", "--health-start-interval", "--health-start-period",
    "--health-timeout", "--ip", "--ip6", "--isolation", "--label-file", "--link", "--link-local-ip", "--log-opt", "--mac-address",
    "--memory-reservation", "--memory-swappiness", "--net", "--network-alias", "--net-alias", "--oom-score-adj", "--runtime", "--stop-signal",
    "--stop-timeout", "--storage-opt", "--sysctl", "--umask", "--userns", "--uts", "--volume-driver", "--volumes-from", "--kernel-memory",
    "--secret", "--pod", "--cgroup-conf", "--hooks-dir", "--image-volume", "--passwd-entry", "--seccomp-policy", "--subuidname",
    "--subgidname", "--timeout", "--tz", "--unsetenv", "--chrootdirs", "--gidmap", "--uidmap", "--sdnotify", "--systemd", "--personality",
    "--requires", "--retry", "--retry-delay", "--authfile", "--cert-dir", "--creds", "--arch", "--os", "--variant", "--pidfile",
    "--conmon-pidfile", "--init-path", "--env-merge", "--decryption-key", "--cgroup-manager", "--ipfs-address"))
_DOCKER_GLOBAL_VALUE = frozenset((
    "-H", "--host", "--context", "-c", "--config", "-l", "--log-level", "--tlscacert", "--tlscert", "--tlskey",
    # podman and nerdctl
    "--root", "--runroot", "--storage-driver", "--storage-opt", "--url", "--connection", "--identity", "--cgroup-manager", "--conmon",
    "--events-backend", "--hooks-dir", "--namespace", "-n", "--address", "--snapshotter", "--data-root", "--cni-path", "--cni-netconfpath",
    "--imagestore", "--tmpdir", "--runtime", "--network-cmd-path", "--network-config-dir", "--module", "--ssh"))


def _base(word: str) -> str:
    """Lower-case basename of a program word, without a `.exe` suffix."""
    if "\\" in word:
        word = word.replace("\\", "/")
    if "/" in word:
        word = word.rsplit("/", 1)[-1]
    name = word.lower()
    return name[:-4] if name.endswith(".exe") else name


def _scan_options(words: List[str], i: int, value_opts: FrozenSet[str]) -> Tuple[int, List[Tuple[str, Optional[str], int, int]]]:
    """Walk the leading options of `words[i:]`; return the index after them and every option met.

    A long option (`--user qa`, `--user=qa`) takes the next word when it is listed in `value_opts` and
    has no `=`. A short-option cluster (`-nu qa`, `-uqa`, `-yc`) takes the next word when its last letter
    takes a value, and nothing more when a value-taking letter is followed by the value itself. Each
    option comes back as `(name, value, first word index, index after its words)`; `value` is None when
    the command line ends before it. Linear in the number of words and letters.
    """
    found: List[Tuple[str, Optional[str], int, int]] = []
    while i < len(words):
        word = words[i]
        if word == "--":
            return i + 1, found
        if not word.startswith("-") or word == "-":
            return i, found
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if eq:
                found.append((name, value, i, i + 1))
                i += 1
            elif name in value_opts:
                found.append((name, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            else:
                found.append((name, None, i, i + 1))
                i += 1
            continue
        if word in value_opts:                            # a single-dash long option (`-ex`, `-cd`): the whole word is the option
            found.append((word, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
            i += 2
            continue
        for k in range(1, len(word)):
            letter = "-" + word[k]
            if letter not in value_opts:
                continue
            if k + 1 < len(word):                         # `-uqa`: the value is attached
                found.append((letter, word[k + 1:], i, i + 1))
                i += 1
            else:                                         # `-nu qa`: the value is the next word
                found.append((letter, words[i + 1] if i + 1 < len(words) else None, i, i + 2))
                i += 2
            break
        else:
            i += 1
    return i, found


def _skip_options(words: List[str], i: int, value_opts: FrozenSet[str]) -> int:
    """Index after the leading options of `words[i:]`; see `_scan_options`."""
    return _scan_options(words, i, value_opts)[0]


# The launchers read since plan 4 and `perf` state a grammar of their own (kind B): their options may follow the subcommand and the positional words
# (`perf record -o FILE COMMAND`, `lxc exec c1 --env A=1 -- COMMAND`). Every other launcher with positional words is kind A (`timeout 5 COMMAND`,
# `taskset 1 COMMAND`, `chrt 1 COMMAND`, `flock FILE COMMAND`, `faketime WHEN COMMAND`, `chroot DIR COMMAND`): its options stand before them, and the first
# word after them is the program whatever it starts with (GNU `timeout 5 -x/sh` runs `-x/sh`), a bare `--` right after them ending the options.
_KIND_B: FrozenSet[str] = frozenset(("perf", "pkexec", "lxc-attach", "systemd-nspawn", "ctr", "crictl", "lxc", "incus", "machinectl"))
_WRAPPERS_AT_B6FD: FrozenSet[str] = frozenset(("perf",))                 # the kind B launchers b6fd46c8 already read: their previous reading is kept
_INTERPRETERS: FrozenSet[str] = frozenset(("node", "nodejs", "ruby", "perl", "php", "bun", "deno", "tsx", "ts-node", "lua", "awk", "gawk", "tclsh"))
_COPROC_PROGRAMS: FrozenSet[str] = frozenset(("find", "ssh", "su", "script", "sg", "npx", "bunx", "npm", "bun", "deno", "pnpm", "yarn", "pipx", "uv", "uvx", "poetry", "kubectl", "oc",
                                              "docker-compose", "podman-compose", "docker", "podman", "nerdctl"))
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _program_name(name: str) -> bool:
    """Whether a basename is one the reader looks through, or reads as a scanner (a scanner, a launcher, a shell, an interpreter, a container engine)."""
    return (name in TOOL_MIN_CLASS or name in ZAP_IMAGE_ALIASES or name in _WRAPPERS or name in SHELLS or name in _INTERPRETERS or name in _COPROC_PROGRAMS
            or _PYTHON_RE.fullmatch(name) is not None)


def _coproc_name(word: str) -> bool:
    """Whether the word after `coproc`, which has another word after it, is the coprocess's NAME (`coproc NAME { COMMAND; }`, and `coproc NAME COMMAND`):
    a shell identifier that is no program the reader knows (the same rule as the hook's)."""
    return _IDENTIFIER_RE.fullmatch(word) is not None and not _program_name(_base(word))


def _dash_program(word: str, value_opts: FrozenSet[str]) -> bool:
    """Whether a word that stands where a kind B launcher expects an option is more likely a program path: it starts with `-` and either its basename is a
    name the reader looks through or reads as a scanner, or it holds a `/` and is no known option with its value attached (`--cwd=/r`, `-o/tmp/f`)."""
    if len(word) < 2 or word[0] != "-" or word == "--":
        return False
    if _program_name(_base(word)):
        return True
    if "/" not in word:
        return False
    head = word.split("=", 1)[0] if word.startswith("--") else word[:2]
    return head not in value_opts


def _scan_options_b(words: List[str], i: int, value_opts: FrozenSet[str]) -> Tuple[int, int]:
    """`_scan_options` for a kind B launcher: the index after the options, and the index of the first word among them that `_dash_program` reads as a program
    (-1 when none). Linear."""
    end = min(_scan_options(words, i, value_opts)[0], len(words))
    for k in range(i, end):
        if _dash_program(words[k], value_opts):
            return end, k
    return end, -1


_WORD_SPECIAL_RE = re.compile(r"[\s'\"\\]")
_DQUOTE_SPECIAL_RE = re.compile(r"[\"\\]")


def _split_words(text: str) -> List[str]:
    """Split `text` into words the way a POSIX shell does (quotes and backslashes, no operators).

    Raises ValueError for an unclosed quote or a trailing backslash. Unlike `shlex.split`, which
    appends to one string character by character and so takes quadratic time on a long word, this
    jumps from one special character to the next and is linear.
    """
    words: List[str] = []
    parts: List[str] = []
    started = False
    i, n = 0, len(text)
    while i < n:
        match = _WORD_SPECIAL_RE.search(text, i)
        if match is None:
            parts.append(text[i:])
            started = True
            break
        k = match.start()
        if k > i:
            parts.append(text[i:k])
            started = True
        char = text[k]
        if char == "'":
            end = text.find("'", k + 1)
            if end < 0:
                raise ValueError("no closing quotation")
            parts.append(text[k + 1:end])
            started = True
            i = end + 1
        elif char == '"':
            i = k + 1
            while True:
                special = _DQUOTE_SPECIAL_RE.search(text, i)
                if special is None:
                    raise ValueError("no closing quotation")
                parts.append(text[i:special.start()])
                started = True
                if text[special.start()] == '"':
                    i = special.end()
                    break
                if special.end() >= n:
                    raise ValueError("no escaped character")
                escaped = text[special.end()]
                parts.append(escaped if escaped in '"\\$`' else "\\" + escaped)
                i = special.end() + 1
        elif char == "\\":
            if k + 1 >= n:
                raise ValueError("no escaped character")
            parts.append(text[k + 1])
            started = True
            i = k + 2
        else:                                           # white space ends a word
            if started:
                words.append("".join(parts))
                parts, started = [], False
            i = k + 1
    if started:
        words.append("".join(parts))
    return words


def _package_tool(spec: str) -> str:
    """The program a package spec runs: `@scope/name@1.2` and `name==1.2` both give `name`."""
    if spec.startswith("@") and "/" in spec:
        spec = spec.split("/", 1)[1]
    return _base(_VERSION_SPLIT_RE.sub("", spec))


def _reread_program(tool: str) -> bool:
    """Whether the program a package runner starts is read again as if it were typed (a shell with its `-c` string, an interpreter with its module, a launcher, a container engine):
    every program the reader looks through, but a scanner, which is already named."""
    return _program_name(tool) and tool not in TOOL_MIN_CLASS and tool not in ZAP_IMAGE_ALIASES


def _runner_options(words: List[str], i: int, name: str) -> Optional[Tuple[int, FrozenSet[str]]]:
    """For a package runner that reads like `npx` (`npx`, `bunx`, `npm exec`, `npm x`, `bun x`): the index of the first word after the runner's own words, and the options that
    take a value there; None when `words[i]` is no such runner (`npm install`, `bun run`, a bare `npm`)."""
    if name in ("npx", "bunx"):
        return i + 1, _NPX_CALL
    if name == "npm":
        j = _skip_options(words, i + 1, _NPM_VALUE)
        if j < len(words) and words[j] in ("exec", "x"):
            return j + 1, _NPX_CALL | _NPM_VALUE
    elif name == "bun":
        j = _skip_options(words, i + 1, _BUN_VALUE)
        if j < len(words) and words[j] == "x":
            return j + 1, _NPX_CALL
    return None


def _deno_specifier(words: List[str], i: int) -> Optional[int]:
    """The index of the word that `deno [options] run [options] npm:PACKAGE` (or `jsr:PACKAGE`) and `deno [options] x [options] PACKAGE` run, or None."""
    j = _skip_options(words, i + 1, _DENO_VALUE)
    if j >= len(words) or words[j] not in ("run", "x"):
        return None
    k = _skip_options(words, j + 1, _DENO_VALUE)
    if k >= len(words):
        return None
    if words[k][:4].lower() in ("npm:", "jsr:"):
        return k if words[k][4:].lstrip("/") else None
    return k if words[j] == "x" else None


def _deno_package(word: str) -> str:
    """The program a `deno run` or `deno x` word starts: `npm:@scope/name@1` gives `name`; with a subpath (`npm:name/bin`, `jsr:@std/x/tool.ts`) the package, unless the package is no
    tool and a segment of the subpath is one (the bin the subpath names)."""
    if word[:4].lower() not in ("npm:", "jsr:"):
        return _package_tool(word)
    parts = word[4:].lstrip("/").split("/")
    cut = 2 if parts[0].startswith("@") else 1
    package = _package_tool("/".join(parts[:cut]))
    if package in TOOL_MIN_CLASS:
        return package
    for segment in parts[cut:]:
        name = _base(segment)
        for suffix in _SOURCE_SUFFIXES:
            if name.endswith(suffix):
                name = name[:-len(suffix)]
        if name in TOOL_MIN_CLASS:
            return name
    return package


def _bun_bin(words: List[str], i: int) -> Optional[int]:
    """The index of the word `bun [options] run [options] BIN` or `bun [options] BIN` starts (a script, a file or a bin of `node_modules/.bin`), or None: `x` and the subcommands are no bin."""
    j = _skip_options(words, i + 1, _BUN_VALUE)
    if j < len(words) and words[j] == "run":
        j = _skip_options(words, j + 1, _BUN_VALUE)
    elif j < len(words) and words[j] in _BUN_COMMANDS:
        return None
    return j if j < len(words) and _BIN_WORD_RE.fullmatch(words[j]) else None


def _yarn_command(words: List[str], k: int) -> Optional[int]:
    """The bin of a yarn command that stands at `words[k]` inside a workspace form: `run BIN`, `exec BIN`, or a bare bin that is no subcommand."""
    if k >= len(words):
        return None
    if words[k] in ("run", "exec"):
        j = _skip_options(words, k + 1, _PM_VALUE)
        return j if j < len(words) else None
    return k if _BIN_WORD_RE.fullmatch(words[k]) and words[k] not in _YARN_COMMANDS else None


def _pm_bin(words: List[str], i: int, name: str) -> Optional[Tuple[int, bool]]:
    """The index of the bin that `pnpm` or `yarn` runs: after `dlx` or `exec`, after `yarn run`, in the Berry forms (`yarn workspace W [run|exec] BIN`,
    `yarn workspaces foreach [options] [run|exec] BIN`), or the first word after the options when it is no subcommand of the package manager. The flag says that the word is
    a package spec (after `dlx` and `exec`: `@scope/name@1`), not the path or the name of a bin."""
    sub = _skip_options(words, i + 1, _PM_VALUE)
    if sub >= len(words):
        return None
    word = words[sub]
    if word in ("dlx", "exec"):
        j = _skip_options(words, sub + 1, _NPX_VALUE)
        return (j, True) if j < len(words) else None
    if name == "yarn":
        if word == "run":
            j = _skip_options(words, sub + 1, _PM_VALUE)
            return (j, False) if j < len(words) else None
        if word == "workspace":
            k = _yarn_command(words, sub + 2)
            return (k, False) if k is not None else None
        if word == "workspaces" and sub + 1 < len(words) and words[sub + 1] == "foreach":
            k = _yarn_command(words, _skip_options(words, sub + 2, _PM_VALUE | _YARN_FOREACH_VALUE))
            return (k, False) if k is not None else None
    if _BIN_WORD_RE.fullmatch(word) and word not in (_PNPM_COMMANDS if name == "pnpm" else _YARN_COMMANDS):
        return sub, False
    return None


def _remote_exec_start(args: Sequence[str]) -> Optional[int]:
    """For the words after `remote.py` (`[--root DIR] exec --lease ID [--timeout SECONDS] [--with-secrets] [--] COMMAND...`): the index of the first word of COMMAND, or None when the subcommand is not `exec` or
    no command follows. The word after `--lease` is its value, and so is the word after `--timeout` when it is a number (what is not a number is no value: the script refuses it, and the reader keeps reading from it as before), `--lease=ID`, `--timeout=N` and `--with-secrets` are options, and `--` ends them; without `--` the first word that is no option starts COMMAND, as
    `argparse` takes it for `remote.py`. Any other word that starts with `-` is no option of the script (it refuses it), and is skipped so that what follows is still read. Mirrors
    `hooks/guard.py::_remote_exec_start`, which a test holds equal."""
    k = 0
    while k < len(args) and (args[k] == "--root" or args[k].startswith("--root=")):
        k += 2 if args[k] == "--root" else 1
    if k >= len(args) or args[k] != "exec":
        return None
    k += 1
    while k < len(args):
        word = args[k]
        if word == "--":
            return k + 1 if k + 1 < len(args) else None
        if word == "--lease" or (word == "--timeout" and k + 1 < len(args) and args[k + 1].isascii() and args[k + 1].isdigit()):
            k += 2
        elif word.startswith("-") and len(word) > 1:
            k += 1
        else:
            return k
    return None


def _exec_program_start(words: Sequence[str], k: int) -> Optional[int]:
    """The index of the program in `words[k:]`, the command of `remote.py exec`, past a leading run of the options of bash's `exec` (`--`, `-c`, `-l`, `-cl`, `-lc`, `-a NAME`, `-aNAME`): a remote
    shell that was given `exec -c nuclei` runs `nuclei`, so a reader that took `-c` for the program would let a scanner through. None when only options follow. A word after the run that still
    starts with `-` is no option that is known: it is the program for the reader (the hook denies it, fail closed). Mirrors `hooks/guard.py::_exec_program_start`, which a test holds equal."""
    while k < len(words):
        word = words[k]
        if word == "--" or (len(word) > 1 and word[0] == "-" and set(word[1:]) <= set("cl")):
            k += 1
        elif re.fullmatch(r"-[cl]*a", word):
            k += 2
        elif re.fullmatch(r"-[cl]*a.+", word):
            k += 1
        else:
            return k
    return None


def _python_walk(words: List[str], i: int) -> Tuple[str, Optional[int], Optional[str], Optional[int]]:
    """What `python ...` at `words[i]` runs (its basename), the index of the script word when it runs a script (None for a module, `-c` code, standard input and the interpreter itself),
    the module's full dotted name (None for anything else), and the index of the first word after the script or the module (None when there is none).

    A short flag may be grouped (`-Im`, `-uBm`, `-OOm`, `-Wignore`): the letters are read left to right, `m` starts a module (its name is the rest of the word or the next word), `c` starts
    code, and `W` and `X` take the rest of the word or the next word as a value. The same walk as `hooks/guard.py::_python`, which a test holds equal."""
    name = _base(words[i])
    j = i + 1
    while j < len(words):
        word = words[j]
        if word == "--":
            return (_base(words[j + 1]), j + 1, None, j + 2) if j + 1 < len(words) else (name, None, None, None)
        if word == "-":
            return name, None, None, None    # the script comes from standard input
        if not word.startswith("-"):
            return _base(word), j, None, j + 1            # a script: `python3 ./bin/zap-baseline.py`
        if word.startswith("--"):
            j += 2 if word in _PYTHON_VALUE else 1
            continue
        for k in range(1, len(word)):
            letter = word[k]
            if letter == "m":
                if k + 1 < len(word):
                    return _base(word[k + 1:].split(".", 1)[0]), None, word[k + 1:], j + 1
                if j + 1 < len(words):
                    return _base(words[j + 1].split(".", 1)[0]), None, words[j + 1], j + 2
                return name, None, None, None
            if letter == "c":
                return name, None, None, None
            if letter in "WX":                           # a value: the rest of the word, or the next word
                j += 1 if k + 1 < len(word) else 2
                break
        else:
            j += 1
    return name, None, None, None


def _python_at(words: List[str], i: int) -> Tuple[str, Optional[int]]:
    """What `python ...` at `words[i]` runs (its basename), and the index of the script word when it runs a script (None for a module,
    `-c` code, standard input and the interpreter itself)."""
    return _python_walk(words, i)[:2]


def _python(words: List[str], i: int) -> str:
    return _python_at(words, i)[0]


def _docker(words: List[str], i: int) -> str:
    name = _base(words[i])
    j = _skip_options(words, i + 1, _DOCKER_GLOBAL_VALUE)
    if j < len(words) and words[j] == "container":
        j += 1
    if j >= len(words) or words[j] not in ("run", "create"):
        return name
    j += 1
    entrypoint = None
    j, options = _scan_options(words, j, _DOCKER_VALUE)
    for option, value, _first, _after in options:
        if option == "--entrypoint" and value:
            entrypoint = value
    if j >= len(words):
        return name
    image = words[j]
    command = words[j + 1:]
    candidates = []
    if entrypoint:
        candidates.append(tool_of([entrypoint]))
    if command:
        candidates.append(_base(command[0]))
        candidates.append(tool_of(command))
    last = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0].lower()
    for candidate in candidates:
        # a developer tool the container's command names, inside an image that is a shell, keeps the reading it had before the tool was in the table: the image
        # (`docker run bash adb ...` is a shell wrapper, as it was), so that adding a table name never takes a refusal away
        if candidate in TOOL_MIN_CLASS and not ((candidate in DEV_TOOLS or candidate in HTTP_CLIENTS) and last in SHELLS):
            return candidate  # type: ignore[return-value]
    for candidate in candidates:
        if candidate in SHELLS:               # the container runs a command string we cannot read
            return candidate  # type: ignore[return-value]
    return ZAP_IMAGE_ALIASES.get(last, last)


def _command_option(word: str) -> Optional[str]:
    """None when `word` is not the command option of `su`, `script` or `flock`; else the value attached to it.

    `-c`, `--command`, `--command=STRING` and a cluster of letters that holds a `c` (`-qc`, `-cSTRING`) are
    that option. The value is "" when the next word is the value.
    """
    if word == "--command":
        return ""
    if word.startswith("--command="):
        return word[len("--command="):]
    if len(word) > 1 and word[0] == "-" and word[1:].isalpha() and "c" in word:
        return word[word.index("c") + 1:]
    return None


def _has_command_option(words: List[str], start: int, stop: int) -> bool:
    return any(_command_option(word) is not None for word in words[start:stop])


def _first_exec(words: List[str], start: int) -> int:
    """Index of the first `-exec`-like word of `words[start:]`, or -1."""
    for k in range(start, len(words)):
        if words[k] in _EXEC_FLAGS:
            return k
    return -1


def tool_of(argv: Sequence[str]) -> Optional[str]:
    """Lower-case basename of the program that `argv` really runs.

    None only when `argv` has no command word (empty, or nothing but `NAME=value` words). A command
    string that cannot be read gives a shell name (see the module docstring), never None.
    """
    return _resolve([str(w) for w in argv])[0]


def _resolve(words: List[str]) -> Tuple[Optional[str], Optional[int], bool]:
    """`(tool_of(words), the index in words of the word that names the program, whether words were rewritten on the way)`.

    The index is that of the program word itself (a script word for `python SCRIPT`, the word after `uv run`'s options, ...), found with the
    option arities of the wrappers and the interpreter, never by looking for a word of the same name; None when the program is not a word
    of `words` (a module, `-c` code, a package, a container command, an unreadable string). `env -S STRING` rewrites the words: the index
    then belongs to a list the caller does not have, and the flag says so."""
    words = list(words)
    rewritten = False
    i = 0
    for _ in range(_MAX_UNWRAP):
        while i < len(words) and _ENV_ASSIGN_RE.fullmatch(words[i]):
            i += 1
        if i >= len(words):
            return None, None, rewritten
        name = _base(words[i])
        if name in _WRAPPERS:
            value_opts, positional = _WRAPPERS[name]
            stopped = False                                # a kind B launcher met a word it reads as the program (`_dash_program`)
            if name == "env":
                j, options = _scan_options(words, i + 1, value_opts | _ENV_SPLIT)
                split = [o for o in options if o[0] in _ENV_SPLIT and o[1] is not None]
                if split:                      # `env -S STRING`, `-SSTRING`, `--split-string=STRING`, `-iS STRING`
                    _name, string, first, after = split[0]
                    try:
                        words = words[:first] + _split_words(string) + words[after:]
                    except ValueError:
                        return _UNREADABLE, None, rewritten
                    rewritten = True
                    continue
            elif name == "flock":                 # `flock FILE -c STRING` and `flock -c STRING FILE` run a string
                j, options = _scan_options(words, i + 1, value_opts | _COMMAND_VALUE)
                if any(o[0] in _COMMAND_VALUE for o in options) or (
                        j + 1 < len(words) and _command_option(words[j + 1]) is not None):
                    return _UNREADABLE, None, rewritten
            else:
                if name in _KIND_B:
                    j, flag = _scan_options_b(words, i + 1, value_opts)
                    if flag >= 0 and name not in _WRAPPERS_AT_B6FD:
                        j, stopped = flag, True            # a launcher read since plan 4: the word is the program
                else:
                    j = _skip_options(words, i + 1, value_opts)
            if name == "command" and any(w in ("-v", "-V") for w in words[i + 1:j]):
                return name, i, rewritten
            if name == "coproc" and j + 1 < len(words) and _coproc_name(words[j]):
                j += 1                                     # `coproc NAME COMMAND`, `coproc NAME { COMMAND; }`
            if name in _LAUNCH_SUBCOMMANDS and not (j < len(words) and words[j] in _LAUNCH_SUBCOMMANDS[name]):
                return name, i, rewritten                  # `lxc list`, `ctr images ls`: no command follows
            if name in _KIND_B:
                if not stopped:
                    for _ in range(positional):
                        if j >= len(words):
                            break
                        end, flag = _scan_options_b(words, j + 1, value_opts)
                        if flag >= 0 and (name not in _WRAPPERS_AT_B6FD or flag == j + 1):
                            j = flag                       # the program (for `perf`: the word the previous reading took for it)
                            break
                        j = end
            else:
                j += positional
                if positional and j < len(words) and words[j] == "--":
                    j += 1                                 # the end of the options right after the positional words
            if j >= len(words):
                return name, i, rewritten
            i = j
            continue
        if name == "find":                       # `find ... -exec CMD`: CMD is what runs
            k = _first_exec(words, i + 1)
            if k < 0 or k + 1 >= len(words):
                return name, i, rewritten
            i = k + 1
            continue
        if name in ("su", "script") and _has_command_option(words, i + 1, len(words)):
            return _UNREADABLE, None, rewritten
        runner = _runner_options(words, i, name) if name in ("npx", "bunx", "npm", "bun") else None
        if runner is not None:
            j, options = _scan_options(words, runner[0], runner[1])
            if any(o[0] in ("-c", "--call") for o in options):    # options of npx itself, not of the tool it runs
                return _UNREADABLE, None, rewritten
            if j < len(words) and _reread_program(_package_tool(words[j])):
                words[j] = _package_tool(words[j])                # the program a runner starts is read as if it were typed
                i = j
                continue
            return (_package_tool(words[j]) if j < len(words) else name), None, rewritten
        target: Optional[int] = None
        tool: Optional[str] = None
        if name == "deno" and _deno_specifier(words, i) is not None:       # `deno run npm:PACKAGE`, `deno run jsr:PACKAGE`, `deno x PACKAGE`
            target = _deno_specifier(words, i)
            tool = _deno_package(words[target])                            # type: ignore[index]
        elif name == "bun" and _bun_bin(words, i) is not None:             # `bun run BIN`, `bun BIN`: read when the bin is a program the reader knows
            target = _bun_bin(words, i)
            tool = _package_tool(words[target])                            # type: ignore[index]
            if not _program_name(tool):
                target = tool = None
        elif name in ("pnpm", "yarn"):
            found_bin = _pm_bin(words, i, name)                            # `pnpm BIN`, `yarn BIN`, `pnpm dlx BIN`, `yarn run BIN`, `yarn workspace W BIN`, ...
            target = found_bin[0] if found_bin is not None else None
            tool = (_package_tool(words[target]) if found_bin[1] else _base(words[target])) if found_bin is not None else None   # type: ignore[index]
        if tool is not None and target is not None:
            if _reread_program(tool):
                words[target] = tool
                i = target
                continue
            return tool, None, rewritten
        if name in ("pnpm", "yarn"):
            return name, i, rewritten
        if name == "pipx" and i + 1 < len(words) and words[i + 1] == "run":
            j = _skip_options(words, i + 2, _PIPX_VALUE)
            if j < len(words) and _reread_program(_package_tool(words[j])):
                words[j] = _package_tool(words[j])
                i = j
                continue
            return (_package_tool(words[j]) if j < len(words) else name), None, rewritten
        if name == "uv" and i + 1 < len(words):                  # `uv run [options] COMMAND ...` runs COMMAND
            j = _skip_options(words, i + 1, _UV_RUN_VALUE)
            if j < len(words) and words[j] == "run":
                k = _skip_options(words, j + 1, _UV_RUN_VALUE)
                if k >= len(words):
                    return name, i, rewritten
                i = k
                continue
        if name == "poetry" and i + 1 < len(words):             # `poetry run COMMAND ...`
            j = _skip_options(words, i + 1, _POETRY_VALUE)
            if j + 1 < len(words) and words[j] == "run":
                i = j + 1
                continue
        if name == "uvx" or (name == "uv" and words[i + 1:i + 3] == ["tool", "run"]):
            j = _skip_options(words, i + (1 if name == "uvx" else 3), _UVX_VALUE)
            if j < len(words) and _reread_program(_package_tool(words[j])):
                words[j] = _package_tool(words[j])
                i = j
                continue
            return (_package_tool(words[j]) if j < len(words) else name), None, rewritten
        if name == "remote.py":                                  # `remote.py exec --lease ID -- COMMAND` runs COMMAND on a leased machine (plan 6): read as if it were typed here
            start = _remote_exec_start(words[i + 1:])
            start = None if start is None else _exec_program_start(words[i + 1:], start)
            if start is not None:
                i += 1 + start
                continue
        if _PYTHON_RE.fullmatch(name):
            program, script, module, rest = _python_walk(words, i)
            if rest is not None and ((script is not None and program == "remote.py") or (module is not None and module.rsplit(".", 1)[-1].lower() == "remote")):
                start = _remote_exec_start(words[rest:])
                start = None if start is None else _exec_program_start(words[rest:], start)
                if start is not None:
                    i = rest + start
                    continue
            return program, script, rewritten
        if name in ("docker", "podman"):
            return _docker(words, i), None, rewritten
        return name, i, rewritten
    return _UNREADABLE, None, rewritten      # a wrapper chain longer than the cap


# The plugin's own scripts that read result files and send nothing. Their arguments name tools (`--tool nuclei`, `--dir .../nuclei`) as
# labels and folders, never as programs to run. Every name here must stay a script that opens no socket and starts no process.
# Plan 5 (PF-2) lists every importer of the plan at once: `mobile_results` (plan 4) and the four that Tasks 7, 8, 11 and 17 write (`mcp_results`, `mcp_lint`, `cli_results`, `tg_results`).
# A path whose file does not exist yet is inert (`_is_plugin_script` needs the file), so listing it early relaxes nothing; the task that writes the script adds a test that it is listed.
# Plan 6 adds `pilot` (Task 10: `audit`, `calibrate` and `compare` read a run and the owner's notes and start no process; `pilot_env.py` writes a file and is not an importer).
# `mcp_baseline.py` (accepts a rug-pull baseline) and the wrappers are not importers: they write, or start processes.
READ_ONLY_SCRIPTS: FrozenSet[str] = frozenset(
    name + suffix for name in ("dast_import", "static_import", "api_results", "pw_results", "heal_check",
                               "mobile_results", "mcp_results", "mcp_lint", "cli_results", "tg_results", "pilot") for suffix in (".py", ""))
_CONTAINER_PATH_OPTIONS = frozenset(("-v", "--volume", "--mount", "-w", "--workdir", "--tmpfs", "--env-file", "--device", "--cidfile"))
_URL_PREFIX_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_MIXED = "mixed"          # a load tool next to a scan tool: no declared class covers it
_DIGEST = "@sha256:"


_UNSET: Any = object()          # "not given": the caller has not looked at the word yet (`None` is a value of `_plan5_word`)


def _named_class(word: str, at_command: bool = False, base: Optional[str] = None, plan5: Any = _UNSET) -> Optional[str]:
    """The class of the scanner a word names (by basename), or None; a URL names no scanner.

    A name in `AMBIGUOUS_NAMES` counts only when `at_command` says the word stands where a command starts.
    An image reference gives its tool: the `@sha256:` digest and then the `:tag` are cut off.
    `base` and `plan5` are what `_base(word)` and `_plan5_word(word)` return, when the caller has them already (`_Index`).
    """
    if _URL_PREFIX_RE.match(word):
        return None
    name = word_base = _base(word) if base is None else base
    if _DIGEST in name:
        name = name.split(_DIGEST, 1)[0]                 # `schemathesis@sha256:...`
    key = name
    if key not in TOOL_MIN_CLASS and ":" in key:
        key = key.split(":", 1)[0]                       # an image tag: `zaproxy/zap-stable:2.15`
    if key not in TOOL_MIN_CLASS:
        key = ZAP_IMAGE_ALIASES.get(key, "") or ("emulator" if is_emulator_program(key) else "") or ((_plan5_word(word, word_base) if plan5 is _UNSET else plan5) or "")
    if key not in TOOL_MIN_CLASS or (key in AMBIGUOUS_NAMES and not at_command):
        return None
    return TOOL_MIN_CLASS[key]


_PLUGIN_ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, os.pardir))
# The importers by their exact path under the plugin root: a file of the same name anywhere else under `skills/` is just a script.
IMPORTER_PATHS: FrozenSet[str] = frozenset((
    "skills/security-qa/scripts/dast_import.py", "skills/security-qa/scripts/static_import.py", "skills/api-qa/scripts/api_results.py",
    "skills/web-qa/scripts/pw_results.py", "skills/web-qa/scripts/heal_check.py",
    "skills/mobile-qa/scripts/mobile_results.py", "skills/mcp-qa/scripts/mcp_results.py", "skills/mcp-qa/scripts/mcp_lint.py",
    "skills/cli-qa/scripts/cli_results.py", "skills/telegram-qa/scripts/tg_results.py", "skills/deep-qa/scripts/pilot.py"))
_MAX_PATH_WORD = 4096          # `realpath` takes quadratic time on a long word: a longer one is never looked at


def _is_plugin_script(word: str) -> bool:
    """Whether `word` names one of this plugin's eleven read-only importers: a file whose real path (links followed, a relative name read from the
    folder the command runs in) is one of `IMPORTER_PATHS` under the plugin root. A word longer than `_MAX_PATH_WORD` characters is no importer."""
    if len(word) > _MAX_PATH_WORD:
        return False
    try:
        real = os.path.realpath(word)
    except (OSError, ValueError):
        return False
    root = _PLUGIN_ROOT + os.sep
    return real.startswith(root) and real[len(root):].replace(os.sep, "/") in IMPORTER_PATHS and os.path.isfile(real)


# The closed model of the importer relaxation: an importer is data-only when the command is, word for word, `[python|python3|python3.N]
# [flags made only of the letters below] <the importer's exact path> ARGS...` or the importer run directly. No wrapper, no `NAME=value` prefix, no
# flag that takes a value (`-W`, `-X`, `-c`, `-m`, alone or at the end of a cluster), no `--option`: each of those lets another file run while this
# model reads the importer as the program.
_PYTHON_PROGRAM_RE = re.compile(r"python(?:3(?:\.[0-9]+)?)?")        # `python`, `python3`, `python3.N`: not `python2`, not `pythonw`, not `py`
_PYTHON_PLAIN_FLAGS = frozenset("BbdEIiOPqRsSuvx")


def _plugin_interpreters() -> FrozenSet[str]:
    """The real paths of the interpreters the plugin itself would run: the one this process runs on, and what `python`, `python3` and `python3.N`
    (this process's minor version) resolve to on `PATH`."""
    names = ["python", "python3", "python3.%d" % sys.version_info[1]]
    found = set()
    for candidate in [sys.executable] + [shutil.which(name) or "" for name in names]:
        if candidate:
            try:
                found.add(os.path.realpath(candidate))
            except (OSError, ValueError):
                continue
    return frozenset(found)


def is_plugin_python(word: str) -> bool:
    """Whether `word`, the first word of a command, names the Python interpreter the importer relaxation may trust: a bare `python`, `python3` or
    `python3.N` (looked up on `PATH`, as the plugin's own scripts are started), or an absolute path whose last component is one of those and whose
    real path is the interpreter the plugin itself would run (`_plugin_interpreters`). `python2`, a relative path (`./python3`, `../python3`) and
    any other absolute path (`/tmp/evil/python3`) are not: an agent-written file of that name would otherwise run in place of Python and read the
    importer's name as data. A word over `_MAX_PATH_WORD` characters is none (no path call runs on it)."""
    if not isinstance(word, str) or not word or len(word) > _MAX_PATH_WORD:
        return False
    if "/" not in word and "\\" not in word:
        return _PYTHON_PROGRAM_RE.fullmatch(word) is not None
    if not word.startswith("/") or _PYTHON_PROGRAM_RE.fullmatch(word.rsplit("/", 1)[-1]) is None:
        return False
    try:
        return os.path.realpath(word) in _plugin_interpreters()
    except (OSError, ValueError):
        return False


def _importer_at(words: List[str]) -> Optional[int]:
    """The index of the importer word when `words` is exactly an importer call of the closed model (see above), else None."""
    if not words:
        return None
    at = 0
    if is_plugin_python(words[0]):
        at = 1
        while at < len(words):
            word = words[at]
            if len(word) > 1 and word[0] == "-" and word[1] != "-" and all(letter in _PYTHON_PLAIN_FLAGS for letter in word[1:]):
                at += 1
                continue
            break
    if at >= len(words) or _base(words[at]) not in READ_ONLY_SCRIPTS or not _is_plugin_script(words[at]):
        return None
    return at


def _data_words(words: List[str], bases: Optional[Sequence[str]] = None) -> FrozenSet[int]:
    """The indexes of the words of `words` that are data and name no tool (see the module docstring).

    The arguments of a read-only importer, when the command is an importer call of the closed model (`_importer_at`) and has no `find`. The
    values of a container's path options after `docker|podman [container] run|create`, and nothing else: `-v` and `-w` mean other things for
    other programs. `bases` are the basenames of `words`, when the caller has them."""
    data = set()
    if bases is None:
        bases = [_base(word) for word in words]
    at = _importer_at(words)
    if at is not None and "find" not in bases:
        data.update(range(at + 1, len(words)))
    for index, base in enumerate(bases):
        if base in ("docker", "podman"):
            j = _skip_options(words, index + 1, _DOCKER_GLOBAL_VALUE)
            if j < len(words) and words[j] == "container":
                j += 1
            if j < len(words) and words[j] in ("run", "create"):
                for name, _value, first, after in _scan_options(words, j + 1, _DOCKER_VALUE)[1]:
                    if name in _CONTAINER_PATH_OPTIONS:
                        data.update(range(first, after))
            break
    return frozenset(data)


def command_names(argv: Sequence[str], bases: Optional[Sequence[str]] = None, script: Any = _UNSET, tool: Any = _UNSET) -> List[str]:
    """The basenames at command positions of `argv`, without repeats.

    The tool `tool_of` finds (which already looks through wrappers, `xargs` options and a container command
    after `docker|podman run ... IMAGE`) and the command after every `-exec`, `-execdir`, `-ok` and `-okdir`
    of a `find` (up to the unwrap cap). Empty when `argv` has no command word. `bases` are the basenames of `argv`, `script` is `_script_tool(argv)` and `tool` is `tool_of(argv)`, when the caller has them.
    """
    words = [str(w) for w in argv]
    names: List[str] = []
    if tool is _UNSET:
        tool = tool_of(words)
    if tool is not None:
        names.append(tool)
    if script is _UNSET:
        script = _script_tool(words, bases)           # `node .../node_modules/.bin/inspector ...`, also as the command of a container: the script is the tool
    if script is not None and script[0] not in names:
        names.append(script[0])
    if "find" in (bases if bases is not None else (_base(word) for word in words)):
        k = _first_exec(words, 0)
        seen = 0
        while 0 <= k < len(words) - 1 and seen < _MAX_UNWRAP:
            inner = tool_of(words[k + 1:])
            if inner is not None and inner not in names:
                names.append(inner)
            seen += 1
            k = _first_exec(words, k + 1)
    return names


# `adb` global options. A value option consumes the word after it (or the rest of the word, glued: `-HHOST`), whatever that word is called. The first five are rows of the class
# reader; `-p`, `--one-device` and `--reply-fd` consume their value too, but the class reader has no row for them (such a command is `mutate`).
_ADB_VALUE = frozenset(("-s", "-t", "-H", "-P", "-L"))
_ADB_VALUE_OTHER = frozenset(("-p", "--one-device", "--reply-fd"))
_ADB_FLAGS = frozenset(("-a", "-d", "-e", "--exit-on-write-error"))
_ADB_OBSERVE = frozenset(("devices", "get-state", "get-serialno", "version", "pull"))       # `logcat` has a list of its own (`_logcat_class`)
_ADB_SHELL_OBSERVE = frozenset(("getprop", "screencap", "ps", "id"))       # the first word of a `shell` string that only reads (`dumpsys` has a list of its own)
_ADB_SHELL_SUBS = {"pm": ("list", "path", "dump"), "settings": ("get",), "uiautomator": ("dump",)}
_ADB_SHELL_NOARG = {"wm": ("size", "density")}                    # `wm size` shows; `wm size 800x600` and `wm size reset` change
_ADB_SHELL_META = re.compile(r"[;|&<>$`()\n\r\\'\"]")                  # a second command, a substitution, a redirect, a quote: the string is not one plain command
_ADB_META_CHARS = frozenset(";|&<>$`()\\\n")
_ADB_QUOTES = re.compile(r"[\\'\"]")
_ADB_WORDS = re.compile(r"[\s;|&<>$`()\\'\"]+")
# `logcat`: the flags that only read. Every other flag (`-c`, `-G`, `-f`, `-r`, `-n`, `-P`, `-p`, `--clear`, `--buffer-size`, `--file`, `--rotate-kbytes`, `--rotate-count`,
# `--prune`, and any flag nobody listed) clears, resizes or writes, or is unknown: `mutate`.
_LOGCAT_FLAGS = frozenset(("-d", "-D", "-g", "-L", "-S", "-B", "-w", "-C", "-s", "--dividers", "--statistics", "--last", "--binary", "--color", "--no-color", "--dump"))
_LOGCAT_VALUE = frozenset(("-v", "-b", "-t", "-T", "-m", "-e"))
_LOGCAT_LONG_VALUE = frozenset(("--format", "--buffer", "--pid", "--uid", "--tail", "--max-count", "--regex"))
# `dumpsys`: observe is a closed list. Alone, with `-l`, with one of these services, with one of the services that name a package and then one package name, or with
# one of the listed read-only words. Anything else (`dumpsys SurfaceFlinger --latency-clear`, `dumpsys netstats poll`, `dumpsys battery set level 5`) is `mutate`.
_DUMPSYS_SERVICES = frozenset((
    "package", "activity", "window", "meminfo", "battery", "display", "input_method", "connectivity", "wifi", "telephony.registry", "notification", "power",
    "usagestats", "netstats", "procstats", "gfxinfo", "cpuinfo", "diskstats", "alarm", "location", "account", "appops", "user", "batterystats", "SurfaceFlinger"))
_DUMPSYS_PACKAGE_SERVICES = frozenset(("package", "meminfo", "gfxinfo", "appops"))
_DUMPSYS_WORDS = frozenset((("activity", "activities"), ("activity", "top"), ("activity", "processes"), ("window", "displays"), ("window", "windows"),
                            ("package", "packages"), ("battery", "--checkin")))
_PACKAGE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")
# `emulator`: observe only for the options that print and exit; starting a virtual device, wiping it or changing its image is `mutate`.
_EMULATOR_READ = frozenset(("-list-avds", "-version", "-accel-check", "-help"))
# a string argument is read in pieces: words, and the shell metacharacters between them as pieces of their own
_PIECES_RE = re.compile(r"[^\s;|&<>$`()\\]+|[;|&<>$`()\\\n]")
_STRING_QUOTES = re.compile(r"['\"]")
_COMMAND_BOUNDARY = frozenset(";|&$`()\n")                  # what ends one command of a string and starts the next


def _pieces(text: str) -> List[str]:
    """The words of a string argument and each shell metacharacter (`; | & < > $` backtick `( ) \\` and the line break) as a piece of its own, so that
    `true;adb shell pm clear x` names `adb` and a `;` stays visible to `adb_class`. Quote marks are dropped first: `true;'adb' shell` reads as `true;adb shell`. Linear."""
    return _PIECES_RE.findall(_STRING_QUOTES.sub("", text))


def string_commands(word: str) -> List[List[str]]:
    """The commands of a string argument: its quote marks dropped, the text cut into pieces (`_pieces`), and the pieces cut again at every `_COMMAND_BOUNDARY` piece.
    Each command is the list of its words, wrappers and all. Linear."""
    commands: List[List[str]] = []
    segment: List[str] = []
    for piece in _pieces(word) + [";"]:
        if piece not in _COMMAND_BOUNDARY:
            segment.append(piece)
            continue
        if segment:
            commands.append(segment)
        segment = []
    return commands


def _command_ranges(pieces: Sequence[str]) -> List[Tuple[int, int]]:
    """`(start, stop)` of every command of a list of pieces: the runs of pieces between two `_COMMAND_BOUNDARY` pieces (`string_commands` cuts the same way, and keeps the pieces). Linear."""
    ranges: List[Tuple[int, int]] = []
    start = -1
    for index, piece in enumerate(pieces):
        if piece in _COMMAND_BOUNDARY:
            if start >= 0:
                ranges.append((start, index))
                start = -1
        elif start < 0:
            start = index
    if start >= 0:
        ranges.append((start, len(pieces)))
    return ranges


def _command_reads(pieces: Sequence[str], index: _Index) -> List[Tuple[int, int, List[str], Optional[Tuple[str, int]]]]:
    """`(start, stop, names, script)` for every command of `pieces` (`_command_ranges`): `command_names` and `_script_tool` of the command, with the words resolved once. A command
    that stands twice is read once (the same words give the same names). Linear."""
    reads = []
    seen: Dict[Tuple[str, ...], Tuple[List[str], Optional[Tuple[str, int]]]] = {}
    for start, stop in _command_ranges(pieces):
        key = tuple(pieces[start:stop])
        got = seen.get(key)
        if got is None:
            segment = list(key)
            bases = index.bases[start:stop]
            resolved = _resolve(segment)
            script = _script_tool(segment, bases, resolved)
            got = seen[key] = (command_names(segment, bases, script, resolved[0]), script)
        reads.append((start, stop, got[0], got[1]))
    return reads


def _string_classes(word: str, remote: bool = False, context: Optional[MitmContext] = None, base: Optional[str] = None, plan5: Any = _UNSET) -> set:
    """The classes of the tools a string argument names: a distinctive name anywhere, `adb` by its subcommand, and every command of the string (`string_commands`, wrappers
    looked through) that is a table tool, an ambiguous name and `emulator` included. Linear: each piece is read in one segment. `base` and `plan5` are what `_base(word)` and
    `_plan5_word(word)` return, when the caller has them: the one piece of a string that is no more than one word is the word."""
    found: set = set()
    pieces = _pieces(word)
    if len(pieces) < 2 and word == (pieces[0] if pieces else ""):
        for piece in pieces:
            cls = _named_class(piece, False, base, plan5)
            if cls is not None:
                found.add(cls)
        return found
    index = _Index(pieces)                              # the basename and the plan 5 name of every piece, found once for all the readers below
    plan5s = index.plan5()
    named: Dict[str, Optional[str]] = {}                # a piece that stands twice is read once
    for at, piece in enumerate(pieces):
        cls = named.get(piece, _UNSET)
        if cls is _UNSET:
            cls = named[piece] = _named_class(piece, False, index.bases[at], plan5s[at])
        if cls is not None:
            found.add(cls)
    found.update(_tool_classes(pieces, "adb", adb_class, index=index))
    found.update(_tool_classes(pieces, "xcrun", xcrun_class, index=index))
    found.update(_tool_classes(pieces, "mcp-inspector", inspector_class, index=index))             # the distinctive names count anywhere, like `adb`
    found.update(_tool_classes(pieces, "tui-test", tui_test_class, index=index))
    found.update(_entrypoint_classes(pieces, index))                                                 # the same, inside a string argument
    found.update(_tg_http_classes(pieces, index))                                                    # `bash -c "python3 tg_http.py exec ..."`, `bash -c "python3 -mtg_http exec"`
    reads = _command_reads(pieces, index)
    found.update(_plan5_command_classes(pieces, index, reads))
    found.update(_client_string_classes(pieces, index))                                              # `ssh host "curl -X PUT u"`: the method and the body of a client at a command start
    found.update(_mitm_string_classes(word, remote, context))
    by_names: Dict[int, Tuple[set, bool, List[str]]] = {}               # what the names of a command say, found once per list of names (a command that stands twice has one)
    for start, stop, names, _script in reads:
        got = by_names.get(id(names))
        if got is None:
            classes: set = set()
            emulator = False
            name_bases = [_base(name) for name in names]
            for name, name_base in zip(names, name_bases):        # an ambiguous name inside a string is prose (`echo cats and dogs`), except `emulator`, whose flags decide the class, and the plan 5 names at a command start
                is_emulator = is_emulator_program(name_base)
                cls = _named_class(name, is_emulator or name_base in _PLAN5_AMBIGUOUS or name_base in HTTP_AMBIGUOUS)
                if cls is not None:
                    classes.add(cls)
                emulator = emulator or is_emulator
            got = by_names[id(names)] = (classes, emulator, [program for program in PAID_CLIS if program in name_bases])       # `nsc` and `scw` are ordinary words too: they count where a command of the string starts
        found.update(got[0])
        if got[1]:
            found.update(_tool_classes(pieces[start:stop], "emulator", emulator_class, index=index.slice(start, stop)))
        for program in got[2]:
            found.update(cls for cls in _tool_classes(pieces[start:stop], program, paid_cli_class, index=index.slice(start, stop)) if cls is not None)
    return found


def _plan5_command_classes(pieces: Sequence[str], index: Optional[_Index] = None, reads: Optional[list] = None) -> List[str]:
    """The classes of the commands of a string that start with `inspector` or `tmux` (the ordinary words among the plan 5 names: they count at a command start only, as `echo the inspector said` is
    prose). Each command is read with the piece that ends it, so that a second command after a metacharacter (`inspector ... --method tools/list && id`) is never read lower than `mutate`,
    as `adb_class` reads a string cut at one. Linear: every piece is read in one segment."""
    found: List[str] = []
    if index is None:
        index = _Index(pieces)
    for start, stop, names, script in (_command_reads(pieces, index) if reads is None else reads):
        for name, reader in (("inspector", inspector_class), ("mcp-inspector", inspector_class), ("tmux", tmux_class)):
            if name in names or (script is not None and script[0] == name):
                extra = frozenset((script[1],)) if script is not None and script[0] == name else frozenset()
                part = index.slice(start, min(stop + 1, len(pieces)))          # the command and the piece that ends it
                found.extend(_tool_classes(part.items, name, reader, extra=extra, index=part))
    return found


def _adb_monkey(text: str) -> bool:
    """Whether a word of a `shell` string is `monkey` (by basename), also when quotes or backslashes are spread inside it (`m'o'nkey`)."""
    for view in (text, _ADB_QUOTES.sub("", text)):
        if any(word.rsplit("/", 1)[-1] == "monkey" for word in _ADB_WORDS.split(view) if word):
            return True
    return False


def _logcat_class(args: Sequence[str]) -> str:
    """`observe` when every argument of `logcat` only reads (`_LOGCAT_FLAGS`, a value option with its value, a filter spec such as `*:S`), else `mutate`."""
    i = 0
    while i < len(args):
        word = args[i]
        if _ADB_SHELL_META.search(word):
            return "mutate"                       # `adb logcat` passes its arguments to a shell on the device
        if word in _LOGCAT_VALUE:
            if i + 1 >= len(args) or _ADB_SHELL_META.search(args[i + 1]):
                return "mutate"
            i += 2
            continue
        if word in _LOGCAT_FLAGS:
            i += 1
            continue
        if word.startswith("--") and "=" in word and word.split("=", 1)[0] in _LOGCAT_LONG_VALUE:
            i += 1
            continue
        if word.startswith("-"):
            return "mutate"
        i += 1
    return "observe"


def _dumpsys_class(args: Sequence[str]) -> str:
    """`observe` for `dumpsys` alone, `dumpsys -l`, a service of `_DUMPSYS_SERVICES`, a service of `_DUMPSYS_PACKAGE_SERVICES` and one package name, or one of the
    `_DUMPSYS_WORDS`; everything else is `mutate`. A closed list: no argument is judged by what it looks like."""
    args = list(args)
    if not args or args == ["-l"]:
        return "observe"
    if args[0] not in _DUMPSYS_SERVICES:
        return "mutate"
    if len(args) == 1 or (len(args) == 2 and (args[0], args[1]) in _DUMPSYS_WORDS):
        return "observe"
    if len(args) == 2 and args[0] in _DUMPSYS_PACKAGE_SERVICES and _PACKAGE_NAME_RE.fullmatch(args[1]) is not None:
        return "observe"
    return "mutate"


_ADB_SERVER_WORDS = frozenset(("server", "nodaemon", "persist", "fork-server"))       # `adb server nodaemon`, `adb fork-server server`: words of the server, never a command
ADB_DEVICE_SIDE = frozenset(("shell", "exec-out", "exec-in", "emu", "logcat"))   # what follows these goes to the device: the scan for hosts ends at the first of them
ADB_NETWORK_COMMANDS = ("connect", "disconnect", "pair")                       # the word after these is a host
# adb reads its global options with `getopt_long`: short options are clusters (`-dH HOST`, `-daHHOST`), the flag letters are `d a e` and the value letters `s t H P L p`; a value letter
# takes the rest of its word, or the next word. Long options take `--name=value` or the next word, and any unambiguous abbreviation of a name is the name.
_ADB_LONG = (("reply-fd", True), ("one-device", True), ("exit-on-write-error", False))       # name, takes a value
_ADB_SHORT_FLAGS = "dae"
_ADB_SHORT_VALUES = "stHPLp"


def _adb_parse_option(word: str) -> Tuple[List[Tuple[str, str]], Optional[str], bool]:
    """How `getopt_long` reads one word that starts with `-`: `(values, pending, unknown)`. `values` are the `(option, value)` pairs that the word holds itself, `pending` the option that
    takes the next word as its value, `unknown` whether the word holds a letter or a name that adb has no row for (a letter nobody listed does not hide the letters after it). Linear."""
    values: List[Tuple[str, str]] = []
    pending: Optional[str] = None
    if word.startswith("--"):
        name, equals, value = word[2:].partition("=")
        keys = [key for key, _takes in _ADB_LONG if key == name] or [key for key, _takes in _ADB_LONG if name and key.startswith(name)]
        if len(keys) != 1:
            return values, None, True
        if dict(_ADB_LONG)[keys[0]]:
            if equals:
                values.append(("--" + keys[0], value))
            else:
                pending = "--" + keys[0]
        elif equals:
            return values, None, True
        return values, pending, False
    unknown = False
    for at in range(1, len(word)):
        letter = word[at]
        if letter in _ADB_SHORT_FLAGS:
            continue
        if letter in _ADB_SHORT_VALUES:
            rest = word[at + 1:]
            if rest:
                values.append(("-" + letter, rest))
            else:
                pending = "-" + letter
            break
        unknown = True
    return values, pending, unknown


class AdbRegion(NamedTuple):
    """What `adb_region` reads from the words after `adb`."""
    options: List[Tuple[int, str, str]]    # (index of the word that holds the value, option, value) of every value option, separate or glued, long options by their full name
    network: List[int]                     # the index of the word after every `connect`, `disconnect` and `pair`: a host, whatever it is called or starts with
    command: Optional[int]                 # the first word that is no option: the command adb would run
    device: Optional[int]                  # the first device-side word (`ADB_DEVICE_SIDE`) that does not directly follow an option word nobody listed
    clean: bool                            # False when anything before the command has no row in the class reader: a cluster, an abbreviation, unknown option, glued option, option without value, server word


def adb_region(words: Sequence[str]) -> AdbRegion:
    """Reads the words after `adb` up to the first device-side word, by a few simple rules that refuse when in doubt.

    Words that start with `-` are read as `getopt_long` reads them (`_adb_parse_option`). A value option consumes the word after it, whatever that word is called (`--one-device
    devices`, `-p shell`; a word that starts with `-` is recorded as its value and read again as an option, `--reply-fd -H HOST`). A word that holds a letter or a name nobody listed
    may take the next word as its value, so a device-side word right after it ends nothing. `connect`, `disconnect` and `pair` take the next word as a host, whatever it starts with
    (the word is read again as a word and as an option), also when the word stands as the value of an option. The scan ends at `shell`, `exec-out`, `exec-in`, `emu` or `logcat`
    (what follows is for the device); every other word, `wait-for-*` and any unknown one included, is just a word. Before the command, anything the class reader has no row for makes
    `clean` False. Linear: each word is read once."""
    options: List[Tuple[int, str, str]] = []
    network: List[int] = []
    command: Optional[int] = None
    device: Optional[int] = None
    clean = True
    count = len(words)
    i = 0
    doubt = False                                         # the word before held something nobody listed: this one may be its value
    while i < count:
        word = words[i]
        after_unknown, doubt = doubt, False
        if word.startswith("-"):
            values, pending, unknown = _adb_parse_option(word) if len(word) > 1 else ([], None, True)
            if command is None and (unknown or word in _ADB_VALUE_OTHER or not (word in _ADB_VALUE or word in _ADB_FLAGS)):
                clean = False                               # no row of the class reader: a cluster, an abbreviation, `-p`, a glued value, an unlisted letter or name
            options.extend((i, option, value) for option, value in values)
            doubt = unknown or not (word in _ADB_VALUE or word in _ADB_VALUE_OTHER or word in _ADB_FLAGS or (len(word) > 2 and word[:2] in _ADB_VALUE and word[2] != "-"))
            i += 1                                          # `doubt`: a cluster, an abbreviation or a `--name=value` word is read by getopt, but a device-side word right after it still ends nothing
            if pending is not None:
                if i < count:
                    options.append((i, pending, words[i]))
                if i >= count or words[i].startswith("-"):
                    clean = clean and command is not None   # no value, or a word that looks like an option: it is read again as one (`--reply-fd -H HOST`)
                else:
                    if words[i] in ADB_NETWORK_COMMANDS and i + 1 < count:
                        network.append(i + 1)               # `connect` as a value still has a host after it, when in doubt: the word is a host, and is read again as a word
                    doubt = False                           # the word after is no value: the next word was
                    i += 1
        elif word in _ADB_SERVER_WORDS:
            clean = clean and command is not None          # a server is being started: the class is never `observe`
            i += 1
        elif word in ADB_DEVICE_SIDE and not after_unknown:
            if command is None:
                command = i
            device = i
            break
        elif word in ADB_NETWORK_COMMANDS:
            if command is None:
                command = i
            if i + 1 < count:
                network.append(i + 1)                       # the host word is read again as a word: it may be a network word or a device-side word itself
            i += 1
        else:
            if command is None:
                command = i
            i += 1
    return AdbRegion(options, network, command, device, clean)


def adb_class(words: Sequence[str]) -> str:
    """The least class of an `adb` command, from the words after `adb`.

    `monkey` (by basename, quote marks dropped) as a word anywhere is `active-scan`. The words before the command (`adb_region`: `-s -t -H -P -L` with a value, `-a -d -e`) are skipped;
    `-p`, `--one-device`, `--reply-fd`, a cluster, an abbreviation, a glued value, an option without its value, an option nobody listed and the server words (`server`, `nodaemon`,
    `persist`, `fork-server`) are `mutate`, as is a device-side word (`shell`, `exec-out`, `exec-in`, `emu`, `logcat`) that is not the command itself (`adb devices shell id`), and a
    host named by `connect`, `disconnect` or `pair` wherever it stands. `observe` is an allow-list of read-only forms: `devices`, `get-state`, `get-serialno`,
    `version`, `pull`, `logcat` with read flags only (`_logcat_class`), no word at all (the usage text), and a `shell` or `exec-out` string that is one plain command
    out of `getprop`, `dumpsys` (alone, `-l`, or a read-only service and no writing word: `_dumpsys_class`), `pm list|path|dump`, `settings get`, `wm size|density` (no
    value), `uiautomator dump`, `screencap`, `ps`, `id`. `mutate`: everything else, an unknown
    subcommand, an option that is not listed, and a string that holds a semicolon, a pipe, an ampersand, a redirection, a dollar sign, a backtick, a parenthesis, a quote,
    a backslash or a line break. Linear."""
    args = [str(word) for word in words]
    if not args:
        return "observe"                                         # nothing at all: the usage text
    if _adb_monkey(" ".join(args)):
        return "active-scan"                                     # whatever stands before it or around it: the class is never lower than what a reader of the words sees
    region = adb_region(args)
    at = region.command
    if at is None or not region.clean or region.network:
        return "mutate"                                          # no command, or an option the reader has no row for, or a host named somewhere: what adb would do is unknown
    if region.device is not None and region.device != at:
        return "mutate"                                          # a device-side word after another command: never read lower than the scan reads it
    sub, rest = args[at], args[at + 1:]
    if sub == "logcat":
        if any(word in ADB_DEVICE_SIDE or word in ADB_NETWORK_COMMANDS for word in rest):
            return "mutate"                                      # `logcat` ends the scan for hosts, but a device-side or network word after it is never read lower than the scan would
        return _logcat_class(rest)
    if sub not in ("shell", "exec-out"):
        if any(len(word) == 1 and word in _ADB_META_CHARS for word in rest):
            return "mutate"                           # a string cut at a metacharacter (`adb devices;x`): something else follows the subcommand
        return "observe" if sub in _ADB_OBSERVE else "mutate"
    text = " ".join(rest)
    if _adb_monkey(text):
        return "active-scan"
    if not text.strip() or _ADB_SHELL_META.search(text):
        return "mutate"
    parts = text.split()
    head = parts[0]
    if head == "dumpsys":
        return _dumpsys_class(parts[1:])
    if head in _ADB_SHELL_OBSERVE:
        return "observe"
    if head in _ADB_SHELL_SUBS:
        return "observe" if len(parts) > 1 and parts[1] in _ADB_SHELL_SUBS[head] else "mutate"
    if head in _ADB_SHELL_NOARG:
        return "observe" if len(parts) == 2 and parts[1] in _ADB_SHELL_NOARG[head] else "mutate"
    return "mutate"



# --- plan 5: the Inspector, tmux and tui-test --------------------------------------------------------------------------------------------------------------
# Three readers in the manner of `adb_class`: the table row is the floor, the words after the program decide, and anything a reader has no row for is `mutate`.
#
# `inspector_class` reads the words after `inspector` (or `mcp-inspector`, the same launcher). The launcher reads its mode flag (`--web`, `--cli`, `--tui`) from a contiguous prefix of its arguments only, and
# the default mode is the web interface (a local server and a browser): `parse-launcher-argv.js` of `@modelcontextprotocol/inspector@2.19.0`, read as text, never run. So a command is read as the
# CLI only when `--cli` is the FIRST word after the program; every other form (`--method tools/list node server.js`, `node server.js --cli --method tools/list`, `--list-stored-auth`, no word at all) starts the
# web interface and is `mutate`. The CLI itself (`clients/cli`, commander with `allowUnknownOption`, a variadic `[target...]`) then reads its flags: the ones the plugin's builder sets (`--transport`, `--server-url`,
# `--protocol-era`, `--format`, `--connect-timeout`, `--header`) and the documented value flags of the methods (`--method`, `--tool-name`, `--prompt-name`, `--tool-args-json`, `--uri`, `--cursor`, `--event-name`,
# `--log-level`, and the variadic pair flags `--tool-arg`, `--prompt-args`, `--event-arg`, `--metadata`, `--tool-metadata`, `--header`) are known (PF-23). A variadic flag takes every following word up to the
# next dash word, so a stdio target's command words right after one would be eaten as its values: a run that is not made of `key=value` pairs (`Name: value` for `--header`) is ambiguous and reads `mutate`.
# Everything else is read as the Inspector would run it: an unknown flag is forwarded to a stdio server (`mutate`), and so is a flag that writes (`--output`, `--catalog`, `--relogin`) or prints a token (`--print-handoff`).
_INSPECTOR_VALUE = frozenset((
    "--transport", "--server-url", "--protocol-era", "--format", "--connect-timeout",
    "--method", "--tool-name", "--prompt-name", "--tool-args-json", "--uri", "--cursor", "--event-name", "--log-level"))
_INSPECTOR_VARIADIC = {"--tool-arg": "=", "--prompt-args": "=", "--event-arg": "=", "--metadata": "=", "--tool-metadata": "=", "--header": ":"}
_INSPECTOR_FLAGS = frozenset(("--strict", "--stored-auth-only", "--list-stored-auth", "--quiet", "-q"))
_INSPECTOR_PRINT = frozenset(("--help", "-h", "--version", "-V"))
_INSPECTOR_READ_METHODS = frozenset((
    "initialize", "tools/list", "resources/list", "resources/templates/list", "prompts/list", "resources/read", "prompts/get"))
_PLAN5_META = re.compile(r"[;|&<>$`()\n\r]")          # a second command, a substitution, a redirect, a line break: the string is not one plain command


def inspector_class(words: Sequence[str]) -> str:
    """The least class of an Inspector command, from the words after the program.

    `mutate` unless `--cli` is the first word (the launcher's default is the web interface). With it: `observe` when every `--method` is one of `initialize`, `tools/list`, `resources/list`,
    `resources/templates/list`, `prompts/list`, `resources/read`, `prompts/get`, or the command is `--list-stored-auth`, `--help`, `-h`, `--version` or `-V` and nothing else that acts; `active-scan` when any
    `--load*` word appears; `mutate` for `tools/call`, every other method, no method, any flag that is not listed, a value flag with no value, a variadic flag whose run is not made of pairs, and any word with
    `; | & < > $` a backtick, a parenthesis or a line break. A stdio target's command words are positional and are not judged here. Linear."""
    args = [str(word) for word in words]
    if any(word.startswith("--load") for word in args):
        return "active-scan"
    if not args or args[0] != "--cli" or any(_PLAN5_META.search(word) for word in args):
        return "mutate"
    methods: List[str] = []
    reads = False                                      # `--list-stored-auth`, or a print flag: a command with no method that still only reads
    i = 1
    while i < len(args):
        word = args[i]
        i += 1
        if word == "--" or not word.startswith("-") or word == "-":
            continue                                   # the end of the Inspector's options, or a positional word (a URL, a stdio target's command)
        name, equals, value = word.partition("=")
        if word.startswith("--") and name in _INSPECTOR_VARIADIC:
            marker = _INSPECTOR_VARIADIC[name]
            run = [value] if equals else []
            while i < len(args) and not args[i].startswith("-"):
                run.append(args[i])
                i += 1
            if not run or any(marker not in item[1:] if marker == "=" else marker not in item for item in run):
                return "mutate"                        # no value, or a word that is no pair: the run may have eaten a target's command
            continue
        if word.startswith("--") and name in _INSPECTOR_VALUE:
            if not equals:
                if i >= len(args):
                    return "mutate"
                value = args[i]
                i += 1
            if name == "--method":
                methods.append(value)
            continue
        if word in _INSPECTOR_PRINT:
            reads = True
            continue
        if word in _INSPECTOR_FLAGS or (word.startswith("--") and not equals and name in _INSPECTOR_FLAGS):
            reads = reads or name == "--list-stored-auth"
            continue
        if word == "--cli":
            continue
        return "mutate"                                # a flag nobody listed
    if methods:
        return "observe" if all(method in _INSPECTOR_READ_METHODS for method in methods) else "mutate"
    return "observe" if reads else "mutate"


def inspector_data_indexes(argv: Sequence[str]) -> FrozenSet[int]:
    """The indexes of the words of `argv` that are the data of an MCP Inspector call: the value of `--tool-args-json` (spaced or glued with `=`) and the `key=value` words of `--tool-arg` (the run up to the next
    dash word, or the glued `--tool-arg=key=value`), when the Inspector is the PROGRAM of the command and has `--cli` as its first word. The program is what `tool_of` finds behind the wrappers (`env`, `sudo`,
    `timeout`, `xargs`, a package launcher such as `npx` or `pnpm dlx`, a container's image command) or the script that `node` runs (`node .../.bin/inspector`, also as the command of a container), unless the container run carries an `--entrypoint` that is not the Inspector
    (`docker run --entrypoint chromium IMG inspector --cli ...` runs chromium); a word `inspector`
    that stands after another program (`chromium inspector --cli ...`) is an argument of that program and exempts nothing. The Inspector sends such a word to the server under test as an argument of the tool;
    it names no file for the Inspector itself (the plugin's MCP path-traversal probe sends a `file://` canary this way). `qa_guard` does not refuse a `file:` URL there and refuses it everywhere else. A word after a
    pair that is no pair (a stdio target's command) is not data. Linear."""
    words = [str(word) for word in argv]
    resolved = _resolve(words)
    if resolved[2]:
        return frozenset()                             # `env -S` rewrote the words: the indexes belong to a list nobody has
    for index, word in enumerate(words):               # a container's `--entrypoint` is the program, whatever the image command says: only the Inspector itself keeps the exemption
        if word == "--entrypoint" or word.startswith("--entrypoint="):
            entry = word.partition("=")[2] if "=" in word else (words[index + 1] if index + 1 < len(words) else "")
            if _plan5_word(entry) not in ("inspector", "mcp-inspector"):
                return frozenset()
    script = _script_tool(words, None, resolved)
    names = ("inspector", "mcp-inspector")
    if script is not None and script[0] in names:
        at: Optional[int] = script[1]
    elif resolved[0] in names:
        at = resolved[1]
        if at is None:                                 # a package launcher or a container's image command: no word of its own, the first word that names the Inspector
            at = next((index for index, word in enumerate(words) if _plan5_word(word) in names), None)
    else:
        return frozenset()
    count = len(words)
    found: set = set()
    if at is None or at + 1 >= count or words[at + 1] != "--cli":
        return frozenset()
    i = at + 2
    while i < count:
        name, equals, _value = words[i].partition("=")
        i += 1
        if name == "--tool-args-json":
            if equals:
                found.add(i - 1)
            elif i < count:
                found.add(i)
                i += 1
        elif name == "--tool-arg":
            if equals:
                found.add(i - 1)
            while i < count and not words[i].startswith("-") and "=" in words[i][1:]:
                found.add(i)
                i += 1
    return frozenset(found)


# `tmux`: observe only for the commands that print. Global options: `-L NAME` and `-S PATH` (the socket) and the flags `-2` and `-u` are skipped; `-f` (a configuration file, which runs
# commands), `-c` (a shell command), `-C` (control mode), `-v` (a log file in the working folder), a glued value and every flag nobody listed are `mutate`.
_TMUX_OBSERVE = frozenset(("capture-pane", "list-sessions", "list-windows", "list-panes", "display-message", "has-session", "show-options",
                           "capturep", "ls", "lsw", "lsp", "display", "has", "show"))                    # and the aliases tmux itself documents for them
_TMUX_VALUE = frozenset(("-L", "-S"))
_TMUX_FLAGS = frozenset(("-2", "-u"))


def tmux_class(words: Sequence[str]) -> str:
    """The least class of a `tmux` command, from the words after `tmux`: `observe` for `capture-pane`, `list-sessions`, `list-windows`, `list-panes`, `display-message`, `has-session`,
    `show-options`, their documented aliases (`capturep`, `ls`, `lsw`, `lsp`, `display`, `has`, `show`) and `-V`; `mutate` for everything else (`send-keys`, `new-session`, `pipe-pane`, `source-file`, a command nobody listed, no command at all, which starts a session), and
    for a word with a shell metacharacter or a bare `;` (tmux joins commands with it). Linear."""
    args = [str(word) for word in words]
    if any(_PLAN5_META.search(word) for word in args) or any(word.endswith(";") for word in args):
        return "mutate"
    i = 0
    version = False
    while i < len(args):
        word = args[i]
        if word in _TMUX_VALUE:
            if i + 1 >= len(args):
                return "mutate"
            i += 2
        elif word in _TMUX_FLAGS:
            i += 1
        elif word == "-V":
            version = True
            i += 1
        else:
            break
    if i >= len(args):
        return "observe" if version else "mutate"
    return "observe" if args[i] in _TMUX_OBSERVE and not version else "mutate"


# `tui-test` (the release archive's command; the npm package has no `bin`): observe for `--version`, `-V`, `agent-context` and `get ...`; `tape` runs shell commands that are not
# sandboxed, so it reads `exploit` and no wrapper ever uses it; everything else (`run`, `type`, `press`, `click`, `expect`, `wait`, `close`, `screenshot`, ...) is `mutate`.
_TUI_VALUE = frozenset(("--session", "--timeout"))
_TUI_FLAGS = frozenset(("--json",))


def tui_test_class(words: Sequence[str]) -> str:
    """The least class of a `tui-test` command, from the words after the program. `exploit` for the `tape` command (and for the word `tape` anywhere when a flag nobody listed stands
    before the command, so the command cannot be found); `observe` for `--version`, `-V`, `agent-context` and `get ...`; `mutate` otherwise, and for any word with a shell metacharacter. Linear."""
    args = [str(word) for word in words]
    i = 0
    unknown = False
    version = False
    while i < len(args):
        word = args[i]
        if word in _TUI_VALUE:
            i += 2
        elif word in _TUI_FLAGS:
            i += 1
        elif word in ("--version", "-V"):
            version = True
            i += 1
        elif word.startswith("-") and word != "-" and word != "--":
            unknown = True
            i += 1
        else:
            break
    command = args[i] if i < len(args) else None
    if command == "tape" or (unknown and "tape" in args):
        return "exploit"
    if any(_PLAN5_META.search(word) for word in args) or unknown:
        return "mutate"
    if command is None:
        return "observe" if version else "mutate"
    return "observe" if command in ("agent-context", "get") else "mutate"


# `_script_tool`: the program is often run as a script. `node tools/node_modules/.bin/inspector ...`, `node .../node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js`
# and `node mcp-proxy.mjs` name a table tool by the script, not by the program, so a reader that looks at the program word alone calls them `node` and reads nothing. A `node` or `nodejs`
# program whose first non-option word is a script whose basename (without `.js`, `.mjs`, `.cjs`) is a table name, or that lies inside the package of one (`node_modules/<name>/`,
# `node_modules/@scope/<name>/`), is that tool. `npx PACKAGE` and `python3 -m MODULE` are read by `tool_of` already (`_package_tool`, `_python_at`).
PLAN5_NAMES: FrozenSet[str] = frozenset(("inspector", "mcp-inspector", "mcpdo", "conformance", "mcp-proxy", "tui-test", "tmux", "bats"))
_PLAN5_AMBIGUOUS: FrozenSet[str] = frozenset(("inspector", "conformance", "tmux", "bats"))      # the ordinary words among them: a string names one only at the start of a command
_NODE_VALUE = frozenset(("-r", "--require", "--import", "--loader", "--experimental-loader", "--input-type", "-C", "--conditions", "--env-file", "--title"))
_NODE_EVAL = frozenset(("-e", "--eval", "-p", "--print", "-c", "--check"))
_SCRIPT_SUFFIX_RE = re.compile(r"\.(?:m|c)?js$", re.IGNORECASE)
_NODE_MODULES_RE = re.compile(r"(?:^|/)node_modules/(?:@[^/]+/)?([^/]+)/")


def _script_name(word: str) -> Optional[str]:
    """The table name a script word of `node` stands for (see `_script_tool`), or None."""
    if len(word) > _MAX_PATH_WORD:
        return None
    name = _SCRIPT_SUFFIX_RE.sub("", _base(word))
    if name in PLAN5_NAMES:
        return name
    if "node_modules" not in word:
        return None
    packages = _NODE_MODULES_RE.findall(word.replace("\\", "/"))
    if packages and packages[-1].lower() in PLAN5_NAMES:
        return packages[-1].lower()
    return None


_ENGINES = frozenset(("docker", "podman", "nerdctl", "docker-compose", "podman-compose"))


def _script_tool(words: Sequence[str], bases: Optional[Sequence[str]] = None, resolved: Any = _UNSET) -> Optional[Tuple[str, int]]:
    """`(table name, index of the script word)` when `words` runs `node` or `nodejs` on a script that is a tool of the plan 5 rows (see above), else None. Two places: the program itself
    (`node SCRIPT`, behind wrappers), and the command of a container (`docker|podman|nerdctl run|exec|create ... IMAGE node SCRIPT`, `compose run`, `--entrypoint node IMAGE SCRIPT`), where `tool_of` reports the
    image: the first `node` word after the engine whose next non-option word is such a script. `bases` are the basenames of `words` and `resolved` is `_resolve(words)`, when the caller has them (`_Index`). Linear."""
    items = [str(word) for word in words]
    if bases is None:
        bases = [_base(word) for word in items]
    program, at, rewritten = _resolve(items) if resolved is _UNSET else resolved
    if rewritten:
        return None
    candidates: List[int] = []
    if program in ("node", "nodejs") and at is not None:
        candidates.append(at)
    else:
        engine = next((index for index, base in enumerate(bases) if base in _ENGINES), None)
        if engine is not None:
            candidates.extend(index for index in range(engine + 1, len(items)) if bases[index] in ("node", "nodejs"))
    for at in candidates[:8]:                          # a few `node` words at most: each is read once
        j, options = _scan_options(items, at + 1, _NODE_VALUE | _NODE_EVAL)           # `-e CODE`, `-p CODE`, `-c FILE` take the next word: it is no script
        if any(o[0] in _NODE_EVAL for o in options) or j >= len(items):
            continue
        name = _script_name(items[j])
        if name is not None:
            return name, j
    entry = next((index for index, word in enumerate(items) if word.startswith("--entrypoint") and _base(
        word.partition("=")[2] if word.startswith("--entrypoint=") else (items[index + 1] if word == "--entrypoint" and index + 1 < len(items) else "")) in ("node", "nodejs")), None)
    if entry is not None and program not in ("node", "nodejs"):           # `--entrypoint node IMAGE SCRIPT`, `--entrypoint=node IMAGE SCRIPT`: the script is the first word after the image
        for index in range(entry + 1, len(items)):
            name = _script_name(items[index]) if not items[index].startswith("-") else None
            if name is not None:
                return name, index
    return None


# `tg_http.py` (plan 5, task 15): the plugin's own script that sends initData and webhook probes. Its `run` and `judge` start the guard themselves (`run`) or read files (`judge`) and read as no class; its
# `exec` is what the guard starts, and it sends active traffic, so a hand start of it, as a program, as `bash -c "..."` or as `python -m tg_http`, reads `active-scan`: the real gate then refuses it at a lower
# class, and the hook (`hooks/guard.py`, `_scan_script_exec`) denies it as it denies a scanner. The word `exec` anywhere after the script counts (a project path named `exec` raises the class, never lowers it).
TG_HTTP_NAMES: Tuple[str, ...] = ("tg_http.py", "tg_http")        # the script, and the module of `python -m tg_http`
# `tg_user.py` (plan 5, task 17) is the same shape: its `op` starts the guard itself and reads as no class; its `exec` is what the guard starts, and it SENDS a message as the test user (Telethon, in a container),
# so a hand start of it reads `mutate` (the class of every Telegram send) and the hook denies it. One table holds both scripts and the class of each: the readers below are keyed by it, so the four places
# (the gate's reader, the hook, the name tables and the tests' cases) stay equal.
TG_USER_NAMES: Tuple[str, ...] = ("tg_user.py", "tg_user")
TG_EXEC_CLASS: Dict[str, str] = {**{name: "active-scan" for name in TG_HTTP_NAMES}, **{name: "mutate" for name in TG_USER_NAMES}}
TG_EXEC_NAMES: Tuple[str, ...] = tuple(TG_EXEC_CLASS)


def _tg_http_modules(items: Sequence[str]) -> List[int]:
    """The indexes of the words that stand where `tg_http.py` stands when it is run as a module, as the hook reads `python -m` (`_python` of `hooks/guard.py`): the module of `-m MODULE`, of a glued
    `-mMODULE`, of a short-flag cluster (`-Im MODULE`, `-uBmMODULE`: the letters are read left to right, `m` takes the rest of the word or the next word, `c`, `W` and `X` end the reading) and of
    `--module MODULE` or `--module=MODULE` (`uv run`), whose LAST dotted segment is `tg_http` (`python3 -m scripts.tg_http`, `-m skills.telegram-qa.scripts.tg_http`). The index is the word that holds the
    module: the word itself when it is glued, the next word otherwise. Any program is read this way: a word that is not a Python flag only raises a class when it ends in `tg_http`. Linear."""
    found: List[int] = []
    for at, word in enumerate(items):
        if len(word) < 2 or word[0] != "-":
            continue
        module: Optional[str] = None
        where = at
        if word.startswith("--"):
            if word == "--module" and at + 1 < len(items):
                module, where = items[at + 1], at + 1
            elif word.startswith("--module="):
                module = word[len("--module="):]
        else:
            for k in range(1, len(word)):
                letter = word[k]
                if letter == "m":
                    if k + 1 < len(word):
                        module = word[k + 1:]
                    elif at + 1 < len(items):
                        module, where = items[at + 1], at + 1
                    break
                if letter in "cWX":
                    break
        if module is not None and module.rsplit(".", 1)[-1].lower() in TG_EXEC_CLASS:      # Python and the hook's peel read a module name in lower case
            found.append(where)
    return found


def _env_split_words(items: Sequence[str], bases: Sequence[str]) -> Optional[List[str]]:
    """`items` with every `env -S STRING` (`-S STRING`, `-SSTRING`, a short-option cluster that holds `S` (`-iS STRING`, `-vS STRING`, `-iSSTRING`), `--split-string STRING`, `--split-string=STRING` and every
    abbreviation of it that env accepts (`--split STRING`, `--s=STRING`), after an `env` word) replaced by the words of its STRING (`_pieces`), as `env` itself splits it: `env -S 'python3 -m tg_http' exec`
    is the command `python3 -m tg_http exec`, and the words of the string and the ones after it are one command. A cluster is read as the hook's `_scan_options` reads it: left to right, `u` and `C` take
    the rest of the word (or the next word) for themselves, `S` takes it for the string. None when there is no such option (the common case: nothing is copied). One pass over the words and each string
    once: linear."""
    out: Optional[List[str]] = None
    seen_env = False
    skip = False
    for at, word in enumerate(items):
        if skip:
            skip = False
            continue
        if not seen_env:
            seen_env = bases[at] == "env"
            if out is not None:
                out.append(word)
            continue
        text: Optional[str] = None
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if name in _ENV_SPLIT:
                if eq:
                    text = value
                elif at + 1 < len(items):
                    text, skip = items[at + 1], True
        elif len(word) > 1 and word[0] == "-":
            for k in range(1, len(word)):
                letter = word[k]
                if letter == "S":
                    if k + 1 < len(word):
                        text = word[k + 1:]
                    elif at + 1 < len(items):
                        text, skip = items[at + 1], True
                    break
                if letter in "uC":
                    break
        if text is None:
            if out is not None:
                out.append(word)
            continue
        if out is None:
            out = list(items[:at])
        out.extend(_pieces(text))
    return out


def _module_name(word: str) -> str:
    """The name of the module that the word of a `_tg_http_modules` place holds: its last dotted segment in lower case. The word is the module itself (`scripts.tg_user`, `--module=scripts.tg_user` after its
    prefix) or a glued flag (`-mtg_user`, `-Imtg_user`, `-uBmtg_user`: the module follows the first `m` of the cluster). It calls nothing per word, so an argv of many such places stays linear."""
    if word.startswith("--module="):
        word = word[len("--module="):]
    elif word[:1] == "-" and word[1:2] != "-" and "m" in word:
        word = word[word.find("m") + 1:]
    return word.rsplit(".", 1)[-1].lower()


def _tg_http_classes(items: Sequence[str], index: _Index, skip: FrozenSet[int] = frozenset()) -> List[str]:
    """The classes `tg_exec_class` gives for every place `tg_http.py` or `tg_user.py` stands among `items`: the script by its basename (the table the shared index holds), the module by `_tg_http_modules`.
    The places of ONE script family (`TG_HTTP_NAMES`, `TG_USER_NAMES`) are read as `_tool_classes` reads them: the first place reads to the end, each later one up to the next place of the SAME family. A place of
    the other family never cuts a window, so a `tg_user.py` word between a `tg_http.py` and its `exec` cannot steal the `exec` and lower the class (`tg_http.py --root tg_user.py exec` is `active-scan`).
    The words are read twice at most per family. Linear."""
    table = index.by_base()
    named: Dict[int, str] = {}
    for name in TG_EXEC_NAMES:
        for i in table.get(name, ()):
            named[i] = name
    for i in _tg_http_modules(items):
        named.setdefault(i, _module_name(items[i]))
    found: List[str] = []
    for family in (TG_HTTP_NAMES, TG_USER_NAMES):
        at = sorted(i for i, name in named.items() if name in family and i not in skip)
        for n, i in enumerate(at):
            cls = tg_exec_class(named[i], items[i + 1:(len(items) if n == 0 or n + 1 >= len(at) else at[n + 1])])
            if cls is not None:
                found.append(cls)
    return found


def tg_exec_class(name: str, words: Sequence[str]) -> Optional[str]:
    """The class of the script `name` (a `TG_EXEC_CLASS` key) when the word `exec` stands among the words after it (`active-scan` for `tg_http.py`, `mutate` for `tg_user.py`); None for `run`, `judge`, `op`,
    `--help` and no word at all. Linear."""
    return TG_EXEC_CLASS.get(name) if any(word == "exec" for word in words) else None


def tg_http_class(words: Sequence[str]) -> Optional[str]:
    """`active-scan` when the word `exec` stands among the words after `tg_http.py`; None for `run`, `judge`, `--help` and no word at all. Linear."""
    return tg_exec_class("tg_http.py", words)


def _plan5_word(word: str, base: Optional[str] = None) -> Optional[str]:
    """The table name of a plan 5 tool that one word names: its basename (`inspector`, `./.bin/mcp-proxy`), a package spec (`@modelcontextprotocol/inspector@2.19.0`, `mcp-proxy@6.11.8`), or a
    file inside the package of one (`.../node_modules/@modelcontextprotocol/conformance/dist/index.js`). A script that only has the name of a tool (`src/inspector.js`) is the project's own file."""
    if len(word) > _MAX_PATH_WORD:
        return None
    name = _base(word) if base is None else base
    at = name.find("@", 1)
    if at > 0:
        name = name[:at]
    if name in PLAN5_NAMES:
        return None if _URL_PREFIX_RE.match(word) else name
    if "node_modules" not in word or _URL_PREFIX_RE.match(word):       # `_NODE_MODULES_RE` needs the folder's name spelled out: the common word has none; a URL names no tool
        return None
    packages = _NODE_MODULES_RE.findall(word.replace("\\", "/"))
    if packages and packages[-1].lower() in PLAN5_NAMES:
        return packages[-1].lower()
    return None


class _Index:
    """What the readers of one word list ask of every word, found once: the basename (`bases`), the table name of a plan 5 tool the word names (`plan5()`), and for each name the indexes
    of the words that have it (`by_base()`, `by_plan5()`). `required_class` reads the same words with a dozen readers; each used to scan them all. `bases` and `plan5` may be given when
    the list is a slice of one that has them. Building each is one pass; a lookup is a dictionary access."""
    __slots__ = ("items", "bases", "_plan5", "_by_base", "_by_plan5", "_client_keys", "_by_client")

    def __init__(self, items: Sequence[str], bases: Optional[List[str]] = None, plan5: Optional[List[Optional[str]]] = None):
        self.items = items
        self.bases: List[str] = [_base(word) for word in items] if bases is None else bases
        self._plan5 = plan5
        self._by_base: Optional[Dict[str, List[int]]] = None
        self._by_plan5: Optional[Dict[str, List[int]]] = None
        self._client_keys: Optional[List[Optional[str]]] = None
        self._by_client: Optional[Dict[str, List[int]]] = None

    def client_keys(self) -> List[Optional[str]]:
        """The HTTP client (`HTTP_CLIENTS`) that each word names by basename, image tag and digest included (`curl:8.5.0`), or None."""
        if self._client_keys is None:
            self._client_keys = [_client_key(base) for base in self.bases]
        return self._client_keys

    def by_client(self) -> Dict[str, List[int]]:
        if self._by_client is None:
            table: Dict[str, List[int]] = {}
            for index, key in enumerate(self.client_keys()):
                if key is not None:
                    table.setdefault(key, []).append(index)
            self._by_client = table
        return self._by_client

    def plan5(self) -> List[Optional[str]]:
        if self._plan5 is None:
            self._plan5 = [_plan5_word(word, base) for word, base in zip(self.items, self.bases)]
        return self._plan5

    def by_base(self) -> Dict[str, List[int]]:
        if self._by_base is None:
            table: Dict[str, List[int]] = {}
            for index, base in enumerate(self.bases):
                if base in table:
                    table[base].append(index)
                else:
                    table[base] = [index]
            self._by_base = table
        return self._by_base

    def by_plan5(self) -> Dict[str, List[int]]:
        if self._by_plan5 is None:
            table: Dict[str, List[int]] = {}
            for index, name in enumerate(self.plan5()):
                if name is not None:
                    table.setdefault(name, []).append(index)
            self._by_plan5 = table
        return self._by_plan5

    def slice(self, start: int, stop: int) -> "_Index":
        """The index of `items[start:stop]`, from what this one has already."""
        part = _Index(self.items[start:stop], self.bases[start:stop], None if self._plan5 is None else self._plan5[start:stop])
        return part


_EMULATOR_PROGRAM_RE = re.compile(r"emulator(?:64)?(?:-[A-Za-z][A-Za-z0-9_.-]*)?|qemu-system-[A-Za-z0-9_.-]+")


def is_emulator_program(name: str) -> bool:
    """Whether the basename of a program is the Android emulator: `emulator`, a binary named `emulator`, `emulator64` or with a dash and a name after
    it (`emulator-headless`, `emulator64-arm`), or one that starts with `qemu-system-` (the virtual machine the emulator runs). `emulator-5554`, the serial of a running device,
    and `emulators.txt` are not."""
    return name.startswith(("emulator", "qemu-system-")) and _EMULATOR_PROGRAM_RE.fullmatch(name) is not None


def emulator_class(words: Sequence[str]) -> str:
    """`observe` when `emulator` has no argument (it prints its usage) or only options that print and exit (`-list-avds`, `-version`, `-accel-check`, `-help` and `-help-...`);
    anything else, starting an AVD included, is `mutate`."""
    return "observe" if all(word in _EMULATOR_READ or word.startswith("-help-") for word in words) else "mutate"


# The mitmproxy family. The plugin's own capture is one closed form of `mitmdump`: it listens on loopback only, loads only the plugin's own `allowlist.py` as an addon, and sets
# only the keys below. That form is `observe`. Replay (`-C`, `-S`, `--client-replay`, `--server-replay`, `--replay-*`), any other addon, `--mode`, a listen host that is not
# loopback, every unlisted option and word, `mitmweb` and `mitmproxy` (their user interface replays and edits flows) are `mutate`. Only the options that print and exit
# (`--version`, `--help`) are `observe` for the other two programs.
#
# Two places are pinned, because an addon is Python that mitmdump runs and a folder named by an option is a place it reads from and writes to (plan 5 task 1, N1):
#   - the addon is a file whose real path is `skills/mobile-qa/assets/mitm/allowlist.py` under this plugin's root, found by `_PLUGIN_ROOT` as `_is_plugin_script` finds an importer
#     (an absolute word only: a relative name has no folder to be read from here); a file of the same name anywhere else is another addon;
#   - `confdir`, `allowlist_file` and `hardump` name `conf`, `allow.json` and `raw.har` of one session folder of the run, `<root>/.deep-qa/runs/<run id>/mobile/traffic/session-<12 hex>/`
#     (what `traffic_cmd.py` makes), all in the same folder, and the form is read only when the caller says which project and which run it judges (`MitmContext`: the gate of
#     `qa_guard.py run` has both; the hook has no run and reads the form as `mutate`). A shape of text is not enough, because an agent can make such a folder anywhere: the folder's real
#     path must be exactly that of the context, it must be a real folder and not a link, `conf` must hold only mitmproxy's own CA files (a `config.yaml` there could name an addon of its own),
#     `allow.json` must be a document of the builder's shape that lists nothing but origins of the scope, and `raw.har` must not exist yet. `confdir` is required: without it mitmproxy reads
#     the user's own configuration folder.
# The one form that differs is the capture on a host, which `traffic_cmd.py` starts with one `ssh` call: there the addon and the three files sit in the same folder of the host's
# home, `$HOME/.cache/deep-qa/traffic-<12 hex>/{allowlist.py,conf,allow.json,raw.har}`, and the `$HOME` form is read only in a command of `ssh` (`remote`): a path of the host says
# nothing about this machine's files, and on this machine `$` is a substitution. Words of an argv that nothing splits again (the guard's `run -- COMMAND`) may hold any character
# but a control character: a project folder called `My App` or `it's` is a path like another. Words cut out of a string (the hook's text, an `ssh` script) keep the strict reading.
MITM_PROGRAMS = ("mitmproxy", "mitmdump", "mitmweb")
MITM_LOOPBACK = "127.0.0.1"
MITM_ADDON = "allowlist.py"
MITM_ADDON_PATH = os.path.join("skills", "mobile-qa", "assets", "mitm", MITM_ADDON)
_MITM_PRINT = frozenset(("--version", "--help", "-h"))
_MITM_PORT_RE = re.compile(r"[0-9]{1,5}")
_MITM_PLAIN_KEYS: Dict[str, "re.Pattern[str]"] = {
    "stream_large_bodies": re.compile(r"[0-9]{1,6}[kmKM]?"),
    "flow_detail": re.compile(r"[0-3]"),
}
_MITM_FILE_KEYS = {"confdir": "conf", "allowlist_file": "allow.json", "hardump": "raw.har"}       # the keys that name a file of the session folder, and the file's name
_MITM_RUN_ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", re.ASCII)                          # `paths.RUN_ID_RE`
_MITM_SESSION_RE = re.compile(r"session-[0-9a-f]{12}", re.ASCII)
_MITM_REMOTE_RE = re.compile(r"HOME/\.cache/deep-qa/traffic-([0-9a-f]{12})/(allowlist\.py|conf|allow\.json|raw\.har)", re.ASCII)
_MITM_META = re.compile(r"[;|&<>$`()\n\r\\'\"]")
_MITM_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MITM_CA_FILES = frozenset(("mitmproxy-ca.pem", "mitmproxy-ca-cert.pem", "mitmproxy-ca-cert.cer", "mitmproxy-ca-cert.p12", "mitmproxy-dhparam.pem"))     # what mitmproxy keeps in its configuration folder
_MITM_SESSION_ENTRIES = frozenset(("conf", "allow.json", "proxy.log"))              # what `traffic_cmd.Site` makes in a session folder on this machine, before the proxy starts
_MITM_ALLOW_SCHEMA = "deep-qa/proxy-allowlist@1"
_MITM_ALLOW_MAX_BYTES = 256 * 1024
_MITM_ALLOW_MAX_ENTRIES = 1000


class MitmContext(NamedTuple):
    """Which project and which run a command is judged for: the root of the project, the run id, and the origins `(host, port)` that the scope lists (`allowed`; None: not checked)."""
    root: str
    run_id: str
    allowed: Optional[FrozenSet[Tuple[str, int]]] = None


_MITM_MODULES = {"mitmproxy.tools.dump": "mitmdump", "mitmproxy.tools.web": "mitmweb", "mitmproxy.tools.console": "mitmproxy", "mitmproxy.tools.main": "mitmproxy", "mitmproxy.tools": "mitmproxy"}


def mitm_program(base: str) -> Optional[str]:
    """The program of the mitmproxy family that a word (a basename) runs: the three names, and the modules that `python -m` runs for them (`mitmproxy.tools.web` is `mitmweb`; a module nobody
    listed that starts with `mitmproxy.tools.`, and `python -m mitmproxy`, read as `mitmproxy`, the strictest). None for any other word."""
    if base in MITM_PROGRAMS:
        return base
    if base in _MITM_MODULES:
        return _MITM_MODULES[base]
    return "mitmproxy" if base.startswith("mitmproxy.tools.") else None


_MITM_PIECES_RE = re.compile(r"[^\s;|&<>`()\\]+|[;|&<>`()\\\n]")      # as `_PIECES_RE`, but a `$` stays in its word: the remote form is `confdir="$HOME"/...`
_MITM_HOME_RE = re.compile(r"\$(?:HOME\b|\{HOME\})")                   # the one expansion the plugin's own remote capture holds; any other `$` is a substitution


def _mitm_string_classes(word: str, remote: bool = False, context: Optional["MitmContext"] = None) -> set:
    """The classes of the mitmproxy-family commands inside a string argument (`ssh host "export X=1; exec timeout 9 mitmdump ..."`): the string with its quote marks dropped is cut into pieces,
    and each program of the family (`mitm_program`) is read from the words after it up to the next `;`, `|`, `&` or line break. A command that has an `ssh` word before the program (or
    `remote`, when the string is an argument of an `ssh` command) is a command of a host. Linear."""
    found: set = set()
    text = _STRING_QUOTES.sub("", word)                          # `m'itmdump` is `mitmdump`
    if "mitm" not in text.lower():                               # every name of the family has it, in any case: no program is named, and `ssh` only matters before one
        return found
    tokens = _MITM_PIECES_RE.findall(text)
    ssh = False                                                  # whether an `ssh` word stands before this point of the command that the token belongs to
    for index, token in enumerate(tokens):
        if token in (";", "|", "&", "\n"):
            ssh = False
            continue
        base = _base(token)
        program = mitm_program(base)
        if program is None:
            ssh = ssh or base == "ssh"
            continue
        rest: List[str] = []
        for later in tokens[index + 1:]:
            if later in (";", "|", "&", "\n"):
                break
            rest.append(later)
        found.add(mitm_class(program, rest, remote or ssh, context, split=True))
    return found


def _mitm_session_file(value: str, name: str, split: bool) -> Optional[str]:
    """The session folder (the path without its last component) when `value` is `<anything>/.deep-qa/runs/<run id>/mobile/traffic/session-<12 hex>/<name>`: absolute, no empty, `.` or `..`
    component and no control character (and, for a word cut out of a string, `split`, no white space or `=`); None otherwise. The shape only: `_mitm_session_ok` says whether the folder is the
    run's own."""
    if not value.startswith("/") or len(value) > _MAX_PATH_WORD or _MITM_CONTROL_RE.search(value) is not None:
        return None
    if split and (re.search(r"\s", value) is not None or "=" in value):
        return None
    parts = value.split("/")[1:]
    if len(parts) < 7 or any(part in ("", ".", "..") for part in parts):
        return None
    state, runs, run, mobile, traffic, session, last = parts[-7:]
    if (state, runs, mobile, traffic, last) != (".deep-qa", "runs", "mobile", "traffic", name) or _MITM_RUN_ID_RE.fullmatch(run) is None or _MITM_SESSION_RE.fullmatch(session) is None:
        return None
    return value[:-len(name) - 1]


def _mitm_regular(path: str) -> Optional[int]:
    """The size of `path` when it is a regular file and no link, else None."""
    info = os.lstat(path)
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def _mitm_allow_ok(path: str, allowed: Optional[FrozenSet[Tuple[str, int]]]) -> bool:
    """Whether `allow.json` is a document of the builder's shape (`traffic_cmd`: the schema and a list of `[host, port]` pairs, at most 1000) and, when the scope's origins are known, lists
    nothing else than those: a file an agent wrote lists what the agent wants."""
    size = _mitm_regular(path)
    if size is None or size > _MITM_ALLOW_MAX_BYTES:
        return False
    with open(path, "rb") as handle:
        try:
            document = json.loads(handle.read(_MITM_ALLOW_MAX_BYTES + 1).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
    if not isinstance(document, dict) or set(document) != {"schema", "allow"} or document["schema"] != _MITM_ALLOW_SCHEMA:
        return False
    pairs = document["allow"]
    if not isinstance(pairs, list) or len(pairs) > _MITM_ALLOW_MAX_ENTRIES:
        return False
    for entry in pairs:
        if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str) and isinstance(entry[1], int) and not isinstance(entry[1], bool)):
            return False
        if allowed is not None and (entry[0].strip().lower().strip("[]").rstrip("."), entry[1]) not in allowed:
            return False
    return True


def _mitm_session_ok(folder: str, context: Optional[MitmContext]) -> bool:
    """Whether `folder` is the session folder of this project and this run: its real path is `<root>/.deep-qa/runs/<run id>/mobile/traffic/session-<12 hex>` (so no link anywhere in it),
    and, once it exists (a dry run shows the path before the folder is made), it is a real folder that holds only `conf`, `allow.json` and `proxy.log`; `conf` holds only mitmproxy's
    own CA files, `allow.json` is the builder's document (`_mitm_allow_ok`), and there is no `raw.har` yet. False without a context."""
    if context is None or _MITM_RUN_ID_RE.fullmatch(context.run_id) is None:
        return False
    name = os.path.basename(folder)
    if _MITM_SESSION_RE.fullmatch(name) is None:
        return False
    try:
        expected = os.path.join(os.path.realpath(context.root), ".deep-qa", "runs", context.run_id, "mobile", "traffic", name)
        if os.path.realpath(folder) != expected:
            return False
        try:
            info = os.lstat(folder)
        except FileNotFoundError:
            return True
        if not stat.S_ISDIR(info.st_mode):
            return False
        names = sorted(os.listdir(folder))[:_MITM_ALLOW_MAX_ENTRIES + 1]
        if not set(names) <= _MITM_SESSION_ENTRIES:
            return False
        if "conf" in names:
            conf = os.path.join(folder, "conf")
            if not stat.S_ISDIR(os.lstat(conf).st_mode):
                return False
            inside = os.listdir(conf)
            if len(inside) > 32 or not set(inside) <= _MITM_CA_FILES or any(_mitm_regular(os.path.join(conf, entry)) is None for entry in inside):
                return False
        if "proxy.log" in names and _mitm_regular(os.path.join(folder, "proxy.log")) is None:
            return False
        return "allow.json" not in names or _mitm_allow_ok(os.path.join(folder, "allow.json"), context.allowed)
    except OSError:
        return False


@functools.lru_cache(maxsize=256)
def _mitm_own_addon(value: str) -> bool:
    """Whether `value` is the plugin's own `allowlist.py` by its real path (links followed): an absolute word, at most `_MAX_PATH_WORD` characters (`realpath` takes quadratic time on
    a long one). The answer is kept per word, so that a command which repeats one word asks the file system once."""
    if not value.startswith("/") or len(value) > _MAX_PATH_WORD:
        return False
    try:
        return os.path.realpath(value) == os.path.realpath(os.path.join(_PLUGIN_ROOT, MITM_ADDON_PATH))
    except (OSError, ValueError):
        return False


def _mitm_host_file(value: str, name: str) -> Optional[str]:
    """The folder of the host (`HOME/.cache/deep-qa/traffic-<12 hex>`) when `value` (its `$HOME` already read as `HOME`) is `<that folder>/<name>`, else None."""
    found = _MITM_REMOTE_RE.fullmatch(value)
    if found is None or found.group(2) != name:
        return None
    return value[:-len(name) - 1]


def mitm_class(name: str, words: Sequence[str], remote: bool = False, context: Optional[MitmContext] = None, split: bool = False) -> str:
    """The least class of a `mitmproxy`, `mitmdump` or `mitmweb` command (`name`), from the words after it: `observe` for the options that print and exit alone, and for the one
    capture form of the plugin (`mitmdump` only): `--listen-host 127.0.0.1` (also `=`), `--listen-port N`, `--set confdir=` (required), `allowlist_file=` and `hardump=` naming `conf`,
    `allow.json` and `raw.har` of the run's own session folder (`_mitm_session_ok`: needs `context`), `--set` of `stream_large_bodies` and `flow_detail` with a value that fits, and
    `-s`/`--scripts` (once) naming the plugin's own `allowlist.py` by its real path (`_mitm_own_addon`), with the host and the addon both present. With `remote` (the command is run by
    `ssh`) the paths are the host's: the files of one `$HOME/.cache/deep-qa/traffic-<12 hex>` folder, and no path of this machine reads. `split` says that the words were cut out of a
    string and may have been split again by a shell (the strict reading of characters); an argv word is read as it is. Every other word is `mutate`: a replay flag, another addon,
    `--mode`, another listen host, an unlisted option, a filter or any other word, and any use of `mitmweb` or `mitmproxy` besides the printing options. Linear."""
    args = [str(word) for word in words]
    if args and all(word in _MITM_PRINT for word in args):
        return "observe"
    if name != "mitmdump" or not args:
        return "mutate"                                          # no argument starts a proxy on every interface; the interfaces of the other two edit and replay flows
    split = split or remote
    host = addon = have_conf = False
    folders: set = set()                                         # the folder of every file that a path option or the host's addon names: one folder, or none
    i = 0
    while i < len(args):
        word = args[i]
        if remote:
            word = _MITM_HOME_RE.sub("HOME", word)
        if split and _MITM_META.search(word):
            return "mutate"
        option, equals, glued = word.partition("=") if word.startswith("--") else (word, "", "")
        value: Optional[str] = glued if equals else (args[i + 1] if i + 1 < len(args) else None)
        if value is not None and remote:
            value = _MITM_HOME_RE.sub("HOME", value)
        if value is not None and split and _MITM_META.search(value):
            return "mutate"
        step = 1 if equals else 2
        if option == "--listen-host":
            if value != MITM_LOOPBACK:
                return "mutate"
            host = True
        elif option == "--listen-port":
            if value is None or _MITM_PORT_RE.fullmatch(value) is None:
                return "mutate"
        elif option == "--set":
            if value is None:
                return "mutate"
            key, setting_equals, setting = value.partition("=")
            if not setting_equals:
                return "mutate"
            if key in _MITM_FILE_KEYS:
                folder = _mitm_host_file(setting, _MITM_FILE_KEYS[key]) if remote else _mitm_session_file(setting, _MITM_FILE_KEYS[key], split)
                if folder is None:
                    return "mutate"
                folders.add(folder)
                have_conf = have_conf or key == "confdir"
            else:
                pattern = _MITM_PLAIN_KEYS.get(key)
                if pattern is None or pattern.fullmatch(setting) is None:
                    return "mutate"
        elif option in ("-s", "--scripts"):
            if value is None or addon:
                return "mutate"
            if remote:
                folder = _mitm_host_file(value, MITM_ADDON)
                if folder is None:
                    return "mutate"
                folders.add(folder)
            elif not _mitm_own_addon(value):
                return "mutate"
            addon = True
        else:
            return "mutate"
        i += step
    if not (host and addon and have_conf and len(folders) <= 1):
        return "mutate"
    if not remote and not all(_mitm_session_ok(folder, context) for folder in folders):
        return "mutate"
    return "observe"


# The CLIs that rent a paid machine. Only `lease.py` creates one; `nsc create`, `nsc run`, `nsc cluster create` and `scw ... server create` (a `create` or `run` word anywhere after the program, which
# only reads higher) are at least `mutate` wherever they run, and every other form of the two CLIs names no class. They are not in `TOOL_MIN_CLASS`: the hook's name sets equal that table.
PAID_CLIS = ("nsc", "scw")
_PAID_VERBS = frozenset(("create", "run"))


def paid_cli_class(words: Sequence[str]) -> Optional[str]:
    """`mutate` when a `create` or `run` word stands after `nsc` or `scw`, else None."""
    return "mutate" if any(str(word) in _PAID_VERBS for word in words) else None


# `xcrun simctl` (the iOS simulator's command line, on a Mac): a closed list of read-only forms, everything else is `mutate`. A simulator is named by its UDID only: `booted` and `all` are other
# simulators' names and are never a read.
_UDID_RE = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_SIMCTL_LIST_WORDS = frozenset(("devices", "runtimes", "devicetypes", "pairs", "available", "booted", "shutdown", "-j", "--json", "-v", "--verbose", "-e", "--equal"))
_SIMCTL_SCREENSHOT_OPTION = re.compile(r"--(?:type|display|mask)=[A-Za-z0-9._-]{1,20}")
_XCRUN_META = frozenset(";|&<>$`()\\\n")


def _simctl_class(args: Sequence[str]) -> str:
    """The class of the words after `simctl`. `observe`: `list` with only the words of `_SIMCTL_LIST_WORDS` and UDIDs, `bootstatus UDID` (without `-b`, which boots the device), and
    `io UDID screenshot [--type=T] FILE`. `mutate`: every other subcommand (`install`, `launch`, `openurl`, `terminate`, `uninstall`, `keychain`, `boot`, `shutdown`, `erase`, `delete`, `create`,
    `spawn`, `privacy`, `push`, `addmedia`, a subcommand nobody listed), a simulator named by anything but its UDID, and any word cut at a shell metacharacter."""
    args = [str(word) for word in args]
    if not args:
        return "observe"                                         # the usage text
    sub, rest = args[0], args[1:]
    if sub == "list":
        return "observe" if all(word in _SIMCTL_LIST_WORDS or _UDID_RE.fullmatch(word) for word in rest) else "mutate"
    if sub == "bootstatus":
        named = bool(rest) and _UDID_RE.fullmatch(rest[0]) is not None
        return "observe" if named and (len(rest) == 1 or (len(rest) == 2 and rest[1] == "-d")) else "mutate"
    if sub == "io":
        if len(rest) >= 3 and _UDID_RE.fullmatch(rest[0]) and rest[1] == "screenshot" and rest[-1][:1] != "-" and all(_SIMCTL_SCREENSHOT_OPTION.fullmatch(w) for w in rest[2:-1]):
            return "observe"
        return "mutate"
    return "mutate"


def xcrun_class(words: Sequence[str]) -> str:
    """The least class of an `xcrun` command, from the words after `xcrun`: `observe` for no word at all (the usage text) and for the read-only forms of `simctl` (`_simctl_class`); every other
    program or option (`xcrun xcodebuild`, `xcrun --sdk ...`, `xcrun swift`) is `mutate`, as is any word that is a shell metacharacter on its own (a string cut at one: `xcrun simctl list;x`). Linear."""
    args = [str(word) for word in words]
    if not args:
        return "observe"
    if any(len(word) == 1 and word in _XCRUN_META for word in args):
        return "mutate"
    if args[0] != "simctl":
        return "mutate"
    return _simctl_class(args[1:])


def _tool_classes(items: Sequence[str], name: str, read, skip: FrozenSet[int] = frozenset(), extra: FrozenSet[int] = frozenset(), index: Optional[_Index] = None) -> List[str]:
    """The class `read` gives for every occurrence of `name` among `items` (a whole word, by basename; for `emulator` any program `is_emulator_program` knows; for a tool of the plan 5
    rows also a package spec such as `@scope/inspector@2.19.0`, and the indexes in `extra`, the script words `_script_tool` found), from the words after it. The first one reads to the
    end, so that a word anywhere after it counts; each later one reads up to the next occurrence, so that the words are read twice at most. `index` is the `_Index` of `items`, when
    the caller reads them with several readers: the occurrences are then looked up, not searched for. Linear."""
    if index is None:
        index = _Index(items)
    if name in PLAN5_NAMES:
        found_at = index.by_plan5().get(name, ())
        if extra:
            found_at = sorted(set(found_at).union(i for i in extra if 0 <= i < len(items)))
    elif name == "emulator" or name in MITM_PROGRAMS:
        table = index.by_base()                                                 # `python -m mitmproxy.tools.web` is `mitmweb`; `emulator-headless` is the emulator
        match = is_emulator_program if name == "emulator" else (lambda base: mitm_program(base) == name)        # noqa: E731
        found_at = sorted(i for base in table if match(base) for i in table[base])
    else:
        found_at = index.by_base().get(name, ())
    at = [i for i in found_at if i not in skip] if skip else list(found_at)
    return [read(items[i + 1:(len(items) if n == 0 or n + 1 >= len(at) else at[n + 1])]) for n, i in enumerate(at)]


# --- plan 6, task 11 A3 T1 (gap 34): the HTTP clients ---------------------------------------------------------------------------------------------------------
# `curl`, `wget` and the httpie family (`http`, `https`, `xh`, `httpie`) are table tools with the floor `observe`. `http_client_class` reads the words after one: a write method, a body, a configuration
# file (its text cannot be read) or any word it cannot read makes the class `mutate`; a read stays `observe`. The four httpie names are ordinary words (`AMBIGUOUS_NAMES`): they are read where a command starts.
# A client is not in `DEV_TOOLS`: that set is the hook's, and the hook asks about a developer tool in a project under test, which it must not do for a plain `curl`.
_CLIENT_META = frozenset(";|&<>$`()\\\n")                  # a lone piece of a string that ends or reshapes a command: the words around it cannot be read as one plain command
_CLIENT_SUBSTITUTION = frozenset("$`(")                  # a piece that ends a command where its arguments go on in an expansion: `curl -X $(...)`, `curl -X $METHOD`, a backtick pair (`)` closes a command: it is read)
_HTTP_READ_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))
_WGET_READ_METHODS = frozenset(("GET", "HEAD"))

# curl: the short options that take a value (`curl --help all`), and the long ones the reader must skip the value of, so that a value is never read as an option (`-A -X`, `-H 'X: -d'`).
_CURL_VALUE_SHORT = frozenset("AbcCdDeEFHKmoPQrtTuUwxXyYz")
_CURL_LONG_VALUE = frozenset((
    "user-agent", "cookie", "cookie-jar", "continue-at", "dump-header", "referer", "cert", "header", "max-time", "connect-timeout", "output", "ftp-port", "range", "telnet-option", "user", "proxy-user",
    "write-out", "proxy", "speed-time", "speed-limit", "time-cond", "url", "resolve", "connect-to", "cacert", "capath", "key", "pass", "retry", "retry-delay", "retry-max-time", "limit-rate",
    "max-redirs", "interface", "local-port", "dns-servers", "trace", "trace-ascii", "stderr", "netrc-file", "oauth2-bearer", "aws-sigv4", "url-query", "variable", "unix-socket",
    "abstract-unix-socket", "proxy-header", "cert-type", "key-type", "ciphers", "curves", "doh-url", "hsts", "alt-svc", "etag-save", "etag-compare", "parallel-max", "rate", "proto",
    "proto-redir", "proto-default", "request-target", "preproxy", "noproxy", "user-agent", "keepalive-time", "happy-eyeballs-timeout-ms", "max-filesize", "output-dir", "libcurl", "write-out",
    "json-header", "form-escape", "tls-max", "tlsv1", "ssl-reqd", "krb", "login-options", "proxy-cert", "proxy-key", "proxy-pass", "proxy-ciphers", "proxy-cacert", "proxy-capath"))
# The long options that change what a request does: (name, what it is). A user may abbreviate a long option to a prefix that holds one name only; every prefix of two letters or more of a name below is read as the name
# (an ambiguous prefix makes curl refuse the line, so the stricter reading costs nothing), except `get`, which only lowers a class and so is read when it is spelt out.
_CURL_EFFECTS = (("request", "method"), ("data", "data"), ("data-ascii", "data"), ("data-binary", "data"), ("data-raw", "data"), ("data-urlencode", "data"), ("json", "data"),
                 ("form", "other"), ("form-string", "other"), ("upload-file", "other"), ("quote", "write"), ("mail-from", "write"), ("mail-rcpt", "write"), ("mail-auth", "write"),
                 ("config", "config"))
_CURL_EFFECT_VALUE = frozenset(("method", "data", "other", "write", "config"))
_CURL_SHORT_EFFECTS = {"X": "method", "d": "data", "F": "other", "T": "other", "Q": "write", "K": "config"}


def _curl_effect(name: str) -> Optional[str]:
    """What the long option `--NAME` (also a prefix of it) does to a request: `method`, `data`, `other` (a form or an upload), `write` (FTP and mail commands), `config`, `get`, `next`; None for any other option."""
    if name.startswith("expand-"):
        name = name[7:]                                  # `--expand-data`, `--expand-json`: the same options, their value expanded
    if name == "get":
        return "get"
    if name == "next" or (len(name) >= 3 and "next".startswith(name)):
        return "next"
    for effect, kind in _CURL_EFFECTS:
        if name == effect or (len(name) >= 2 and effect.startswith(name)):
            return kind
    return None


def _curl_class(args: Sequence[str]) -> str:
    """The class of the words after `curl`. Each request (`--next` ends one) is read alone; the class is the strictest of them. A request is `mutate` when `-X`/`--request` names a method other than GET, HEAD or OPTIONS, when it
    has a body flag (`-d`, `--data*`, `--json`, `-F`, `--form*`, `-T`, `--upload-file`) unless `-G`/`--get` turns a data flag into a query string (a form and an upload are never turned), when it has `-K`/`--config` (the file
    cannot be read), `-Q`/`--quote` or a mail option, and when an option has no value or a word is a shell metacharacter of its own (the line cannot be read). Linear."""
    state = {"bad": False, "data": False, "other": False, "get": False}

    def mutates() -> bool:
        return bool(state["bad"] or state["other"] or (state["data"] and not state["get"]))

    def apply(kind: Optional[str], value: str) -> bool:
        """Records one option; True when the request that it ends is already `mutate`."""
        if kind == "method":
            if value.upper() not in _HTTP_READ_METHODS:
                state["bad"] = True
        elif kind in ("write", "config"):
            state["bad"] = True
        elif kind == "data":
            state["data"] = True
        elif kind == "other":
            state["other"] = True
        elif kind == "get":
            state["get"] = True
        elif kind == "next":
            if mutates():
                return True
            state.update(bad=False, data=False, other=False, get=False)
        return False

    count = len(args)
    i = 0
    while i < count:
        word = args[i]
        i += 1
        if len(word) == 1 and word in _CLIENT_META:
            return "mutate"
        if len(word) < 2 or word[0] != "-" or word == "--":
            continue
        if word[1] == "-":
            name, equals, value = word[2:].lower().partition("=")
            kind = _curl_effect(name)
            takes = kind in _CURL_EFFECT_VALUE or name in _CURL_LONG_VALUE
            if takes and not equals:
                if i >= count:
                    return "mutate"
                value = args[i]
                i += 1
            if apply(kind, value if takes else ""):
                return "mutate"
            continue
        for k in range(1, len(word)):
            letter = word[k]
            if letter in _CURL_VALUE_SHORT:
                value = word[k + 1:]
                if not value:
                    if i >= count:
                        return "mutate"
                    value = args[i]
                    i += 1
                if apply(_CURL_SHORT_EFFECTS.get(letter), value):
                    return "mutate"
                break
            if letter == "G":
                state["get"] = True
            elif letter == ":" and apply("next", ""):
                return "mutate"
    return "mutate" if mutates() else "observe"


_WGET_EFFECTS = ("method", "post-data", "post-file", "body-data", "body-file", "config", "execute")
_WGET_VALUE_SHORT = frozenset("oaOiBtTwQPlARDIXUe")
_WGET_COMMANDS = ("postdata", "postfile", "method", "bodydata", "bodyfile", "config")


def _wget_class(args: Sequence[str]) -> str:
    """The class of the words after `wget`: `mutate` for `--method` other than GET and HEAD, `--post-data`, `--post-file`, `--body-data`, `--body-file`, `--config` (a file that cannot be read), an `-e`/`--execute` command that sets
    one of those (`-e post_data=x`), an option with no value and a lone shell metacharacter; `observe` otherwise. Every prefix of two letters or more of a name is read as the name (the stricter reading). Linear."""
    count = len(args)
    i = 0
    while i < count:
        word = args[i]
        i += 1
        if len(word) == 1 and word in _CLIENT_META:
            return "mutate"
        if len(word) < 2 or word[0] != "-" or word == "--":
            continue
        if word[1] == "-":
            name, equals, value = word[2:].lower().partition("=")
            effect = next((e for e in _WGET_EFFECTS if name == e or (len(name) >= 2 and e.startswith(name))), None)
            if effect is None:
                continue
            if effect in ("post-data", "post-file", "body-data", "body-file", "config"):
                return "mutate"
            if not equals:
                if i >= count:
                    return "mutate"
                value = args[i]
                i += 1
            if effect == "method":
                if value.upper() not in _WGET_READ_METHODS:
                    return "mutate"
            elif _wget_command_writes(value):
                return "mutate"
            continue
        for k in range(1, len(word)):
            letter = word[k]
            if letter in _WGET_VALUE_SHORT:
                value = word[k + 1:]
                if not value:
                    if i >= count:
                        return "mutate" if letter == "e" else "observe"
                    value = args[i]
                    i += 1
                if letter == "e" and _wget_command_writes(value):
                    return "mutate"
                break
    return "observe"


def _wget_command_writes(command: str) -> bool:
    """Whether a `-e` command of wget (a `.wgetrc` line) sets a method, a body or a configuration file."""
    return command.replace("-", "").replace("_", "").lower().startswith(_WGET_COMMANDS)


# httpie and xh: `http [options] [METHOD] URL [ITEM ...]`. The options below are the ones the reader knows (the value options take the next word); an option nobody listed may take a value, so the line cannot be read: `mutate`.
_HTTPIE_FLAGS = frozenset((
    "json", "form", "multipart", "ignore-stdin", "verbose", "headers", "body", "meta", "quiet", "download", "continue", "stream", "follow", "check-status", "ignore-netrc", "offline", "debug", "traceback",
    "unsorted", "sorted", "compress", "path-as-is", "all", "chunked", "help", "version", "curl", "curl-long", "https", "no-check-status", "no-stream", "no-verbose", "no-follow", "no-compress", "native-auth",
    "ssl-sni", "no-session", "no-offline", "no-ignore-netrc", "no-debug", "no-traceback", "no-quiet", "no-download", "no-all", "no-chunked", "no-continue", "no-form", "no-json", "no-multipart", "no-headers", "no-body", "no-meta"))
_HTTPIE_VALUE = frozenset((
    "auth", "auth-type", "output", "style", "print", "history-print", "proxy", "verify", "cert", "cert-key", "cert-key-pass", "ssl", "timeout", "max-redirects", "max-headers", "pretty", "format-options",
    "response-charset", "response-mime", "session", "session-read-only", "default-scheme", "boundary", "ciphers", "unix-socket", "bearer", "max-redirs", "http-version", "resolve", "interface", "local-address",
    "pretty-print", "http-method", "port", "xheaders"))
_HTTPIE_SHORT_FLAGS = frozenset("jfIvhbmqdcSFxV46")
_HTTPIE_SHORT_VALUE = frozenset("aAospP")
_HTTPIE_RAW = frozenset(("raw",))                    # a body: `mutate`
_METHOD_WORD_RE = re.compile(r"[A-Za-z]+")
_ITEM_SEPARATORS = ((":=@", "data"), ("==@", "query"), (":=", "data"), ("==", "query"), ("=@", "data"), (":@", "header"), ("=", "data"), ("@", "data"), (":", "header"), (";", "header"))


def _httpie_item(item: str) -> str:
    """`data`, `query` or `header` for a request item (`name=value`, `name:=json`, `name=@file`, `name@file`, `name==value`, `Header:value`), as httpie finds the first separator: left to right, a backslash escapes the next
    character, and of the separators that start at one place the longest wins. An item with no separator is `data` (httpie refuses it, and the guard reads what it cannot read as the stricter class). Linear."""
    i = 0
    size = len(item)
    while i < size:
        char = item[i]
        if char == "\\":
            i += 2
            continue
        if char in "=:@;":
            for separator, kind in _ITEM_SEPARATORS:
                if item.startswith(separator, i):
                    return kind
        i += 1
    return "data"


def _httpie_class(args: Sequence[str]) -> str:
    """The class of the words after `http`, `https`, `xh` or `httpie`: `mutate` for a first word that is a method other than GET, HEAD and OPTIONS (upper case, or letters only with a URL after it), for a data item (`a=b`, `a:=1`,
    `a=@file`, `a@file`, `@file`), for `--raw`, for an option nobody listed and for a lone shell metacharacter; `observe` for the rest (`a==b`, `Header:value`). Linear."""
    positional: List[str] = []
    count = len(args)
    i = 0
    ended = False
    ignored = False                                   # `--ignore-stdin`, `-I` or `--offline`: no body is read from standard input, or no request is sent
    while i < count:
        word = args[i]
        i += 1
        if len(word) == 1 and word in _CLIENT_META:
            return "mutate"
        if ended or len(word) < 2 or word[0] != "-":
            positional.append(word)
            continue
        if word == "--":
            ended = True
            continue
        if word[1] == "-":
            name, equals, _value = word[2:].partition("=")
            if name in ("ignore-stdin", "offline"):
                ignored = True
            if name in _HTTPIE_RAW:
                return "mutate"
            if name in _HTTPIE_VALUE:
                if not equals:
                    i += 1
                continue
            if name in _HTTPIE_FLAGS:
                continue
            return "mutate"
        for k in range(1, len(word)):
            letter = word[k]
            if letter in _HTTPIE_SHORT_VALUE:
                if k + 1 >= len(word):
                    i += 1
                break
            if letter not in _HTTPIE_SHORT_FLAGS:
                return "mutate"
            if letter == "I":
                ignored = True
    if not positional:
        return "observe"
    first = positional[0]
    items = positional[1:]
    explicit = False
    if _METHOD_WORD_RE.fullmatch(first) is not None and (first.isupper() or len(positional) > 1):
        if first.upper() not in _HTTP_READ_METHODS:
            return "mutate"
        items = positional[2:]                       # the method, then the URL
        explicit = True
    if any(_httpie_item(item) == "data" for item in items):
        return "mutate"
    # No method word: the client picks POST when it finds a body, and it finds one on standard input whenever that is not a terminal, which a pipe, a file and `/dev/null` are (httpie 3 `--offline`: `http URL`
    # < /dev/null is `POST` with `Content-Length: 0`). `--ignore-stdin` (`-I`) is the only way to keep it a GET; a method that reads (GET, HEAD, OPTIONS) stays one whatever stdin holds.
    return "observe" if explicit or ignored else "mutate"


_WEB_SCHEMES = frozenset(("http", "https", "ftp", "ftps", "ws", "wss"))
_PROXY_SCHEMES = frozenset(("socks4", "socks4a", "socks5", "socks5h"))        # the schemes of a proxy address (`-x socks5://host`): curl cannot fetch them as a URL, so they carry no command
_SCHEME_IN_WORD_RE = re.compile(r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]*)://")
_SCHEME_AT_START_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")
_FILE_SCHEME_RE = re.compile(r"(?:^|=)file:", re.IGNORECASE)          # curl reads `file:/path` and `file:///path`; the word starts with it, or follows `--url=`


def _carries_command_scheme(args: Sequence[str], program: str = "curl") -> bool:
    """Whether a word of the words after `curl` or `wget` is a URL of a scheme that is not http, https, ftp, ftps, ws or wss (`gopher://`, `dict://`, `smtp://`, `imap://`, `telnet://`, `tftp://`,
    `ldap://`, `smb://`, `sftp://`, `file:`): the URL itself carries the payload (`gopher://host:6379/_FLUSHALL` sends the bytes after `_`, `dict://host/flushall` a command), whatever the flags say.
    Every word is read, the value of an option too (`-H -x gopher://...` has no proxy: `-x` is the header and the URL is fetched), and no word is skipped for what the word before it is: the schemes of a proxy
    address (`socks4`, `socks4a`, `socks5`, `socks5h`) are the only ones that are let through besides the web ones, since curl cannot fetch them. A scheme is read anywhere in a word (`--url=gopher://...`),
    in any case, and at the start of the value that a short option has glued to it (`-xgopher://...`: for `curl` the text after the first option letter that takes a value, as `_curl_class` reads it; for
    `wget` after any letter). Linear."""
    for word in args:
        if _FILE_SCHEME_RE.search(word):
            return True
        for found in _SCHEME_IN_WORD_RE.finditer(word):
            scheme = found.group(1).lower()
            if scheme not in _WEB_SCHEMES and scheme not in _PROXY_SCHEMES:
                return True
        if len(word) > 3 and word[0] == "-" and word[1] != "-" and "://" in word:
            if program == "curl":
                value = next((word[k + 1:] for k in range(1, len(word)) if word[k] in _CURL_VALUE_SHORT), "")
                values = [value]
            else:
                values = [word[k:] for k in range(2, len(word))]
            for value in values:
                glued = _SCHEME_AT_START_RE.match(value)
                if glued is not None and glued.group(1).lower() not in _WEB_SCHEMES and glued.group(1).lower() not in _PROXY_SCHEMES:
                    return True
    return False


def http_client_class(words: Sequence[str], program: str = "curl") -> str:
    """The least class of an HTTP client command, from the words after the program (`program` is `curl`, `wget`, `http`, `https`, `xh` or `httpie`, as `_base` names it): `observe` for a read, `mutate` for a write method, a body,
    a configuration file and anything the reader cannot read (an option with no value, a lone shell metacharacter, an option of the httpie family nobody listed). The readers are `_curl_class`, `_wget_class` and `_httpie_class`. Linear."""
    args = [str(word) for word in words]
    if program in ("curl", "wget") and _carries_command_scheme(args, program):
        return "mutate"
    if program == "curl":
        return _curl_class(args)
    if program == "wget":
        return _wget_class(args)
    if program in HTTP_CLIENTS:
        return _httpie_class(args)
    return "mutate"


def _client_key(base: str) -> Optional[str]:
    """The client a basename names (`curl`, `curl:8.5.0` as an image reference, `curl@sha256:...`), else None."""
    name = base
    at = name.find("@", 1)
    if at > 0:
        name = name[:at]
    colon = name.find(":")
    if colon > 0:
        name = name[:colon]
    return name if name in HTTP_CLIENTS else None


_CLIENT_DEPTH = 6


def _client_starts(words: Sequence[str], table: "_Index", resolved: Tuple[Optional[str], Optional[int], bool], anywhere: bool,
                   data: FrozenSet[int] = frozenset()) -> Dict[str, List[int]]:
    """For each client a command line names, the indexes of the words that its reader reads from (the word after the client). The program at a command position counts for every client: the word
    `_resolve` found behind the wrappers, a container's image or its command word (no index of its own: the first word that names the client), and the command after every later `-exec` of a `find`. With
    `anywhere` (an argv: a launcher this module does not know hides the command, as for `adb`) every word that names `curl` or `wget` counts too, not an ordinary word such as `http`. Linear."""
    found: Dict[str, set] = {}
    keys = table.client_keys()
    tool, at, rewritten = resolved
    if tool in HTTP_CLIENTS and not rewritten:
        if at is not None:
            if at < len(keys) and keys[at] == tool:
                found.setdefault(tool, set()).add(at + 1)
        else:
            first = next((i for i in table.by_client().get(tool, ()) if i not in data), None)
            if first is not None:
                found.setdefault(tool, set()).add(first + 1)
    if "find" in table.by_base():
        every = list(words)
        k = _first_exec(every, 0)
        seen = 0
        while 0 <= k < len(every) - 1 and seen < _MAX_UNWRAP:
            inner, inner_at, inner_rewritten = _resolve(every[k + 1:])
            if inner in HTTP_CLIENTS and not inner_rewritten and inner_at is not None and keys[k + 1 + inner_at] == inner:
                found.setdefault(inner, set()).add(k + 2 + inner_at)
            seen += 1
            k = _first_exec(every, k + 1)
    if anywhere:
        for key in ("curl", "wget"):
            found.setdefault(key, set()).update(i + 1 for i in table.by_client().get(key, ()) if i not in data)
    return {key: sorted(places) for key, places in found.items() if places}


def _client_reads(words: Sequence[str], places: Dict[str, List[int]]) -> List[str]:
    """The class `http_client_class` gives for every place of every client: the first place reads to the end of `words`, so that a word anywhere after it counts, each later one up to the next place of the
    same client (the words are read twice at most)."""
    out: List[str] = []
    for key, starts in places.items():
        for n, start in enumerate(starts):
            stop = len(words) if n == 0 or n + 1 >= len(starts) else max(start, starts[n + 1] - 1)
            out.append(http_client_class(words[start:stop], key))
    return out


def _client_classes(words: Sequence[str], table: "_Index", resolved: Tuple[Optional[str], Optional[int], bool], data: FrozenSet[int] = frozenset(), depth: int = 0) -> List[str]:
    """The classes the HTTP clients of an argv read as (`_client_starts`, `_client_reads`). A command that `env -S STRING` rewrote is read again as its rewritten words; a chain deeper than
    `_CLIENT_DEPTH` that still names a client is `mutate`."""
    found = _client_reads(words, _client_starts(words, table, resolved, True, data))
    if resolved[2]:
        split = _env_split_words(words, table.bases)
        if split is not None:
            if depth >= _CLIENT_DEPTH:
                if any(_client_key(_base(w)) for w in split):
                    found.append("mutate")
            else:
                inner = _Index(split)
                found.extend(_client_classes(split, inner, _resolve(split), frozenset(), depth + 1))
    return found


def _client_string_classes(pieces: Sequence[str], index: "_Index") -> List[str]:
    """The classes of the HTTP clients that start a command of a string (`_command_ranges`): `echo curl -X PUT` is prose, `true; curl -X PUT u` and `env A=1 curl -X PUT u` are not. A command that ends at a
    substitution, a backtick or an opening parenthesis (`curl -X $(...)`, `curl -X $METHOD`) cannot be read to its end and is `mutate`; a command that ends at `;`, `|`, `&`, `)` or a line break is read to that
    piece. Linear."""
    found: List[str] = []
    seen = set()
    for start, stop in _command_ranges(pieces):
        key = tuple(pieces[start:stop])
        if key in seen:
            continue
        seen.add(key)
        segment = list(key)
        table = index.slice(start, stop)
        if not any(table.client_keys()) and "find" not in table.bases:
            continue                                                       # no word of the command names a client
        places = _client_starts(segment, table, _resolve(segment), False)
        if not places:
            continue
        ending = pieces[stop] if stop < len(pieces) else None
        if ending is not None and ending in _CLIENT_SUBSTITUTION:
            found.append("mutate")
        found.extend(_client_reads(segment, places))
    return found


_ENTRYPOINT_READERS = {"inspector": inspector_class, "mcp-inspector": inspector_class, "tmux": tmux_class, "tui-test": tui_test_class}
_COMPOSE_GLOBAL_VALUE = frozenset((
    "-f", "--file", "-p", "--project-name", "--profile", "--project-directory", "--env-file", "--ansi", "--progress", "--parallel", "-H", "--host", "--context", "--log-level", "--config"))
# The value options of `compose run`, and, so that the options of `docker run` that compose does not have (`--network none`, `--tmpfs /tmp`: compose refuses them, but a reader that is wrong about where the
# options end would read the value as the service) cannot hide the entrypoint, every value option of `docker run` too.
_COMPOSE_RUN_VALUE = _DOCKER_VALUE | frozenset((
    "--entrypoint", "-e", "--env", "-v", "--volume", "-u", "--user", "-w", "--workdir", "--name", "-p", "--publish", "-l", "--label", "--cap-add", "--cap-drop", "--pull", "--env-from-file"))
_ENTRYPOINT_ENGINES = ("docker", "podman", "nerdctl", "docker-compose", "podman-compose")
_ENTRYPOINT_WORK = 8                  # exact reads together cost at most this many lengths of the word list (plus a constant): a longer chain of commands is read by `_entrypoint_floor`


def _container_command(words: Sequence[str], at: int, engine: str) -> Tuple[int, Optional[Tuple[int, int, str]]]:
    """`(stop, found)` for the engine word `words[at]`. `stop` is the index of the first word that this command did not consume (its global options, the verb, its options and their values): the caller
    goes on from there, so every word is walked by one command at most. `found` is `(index of the verb, index of the image or service, the program of its last --entrypoint)` when the command is a
    container command that runs a program of the plan 5 readers: `docker|podman|nerdctl [container] run|create ... --entrypoint=PROGRAM IMAGE ARGS`, the spaced `--entrypoint PROGRAM`, and
    `docker|podman|nerdctl compose [options] run [options] --entrypoint=PROGRAM SERVICE ARGS` or `docker-compose|podman-compose ... run`; None for any other command. `engine` is the basename of `words[at]`."""
    j = at + 1
    if engine in ("docker-compose", "podman-compose"):
        j = _skip_options(words, j, _COMPOSE_GLOBAL_VALUE)                          # type: ignore[arg-type]
        run_value = _COMPOSE_RUN_VALUE
        verbs = ("run",)
    else:
        j = _skip_options(words, j, _DOCKER_GLOBAL_VALUE)                           # type: ignore[arg-type]
        if j < len(words) and words[j] == "container":
            j += 1
        if j < len(words) and words[j] == "compose":
            j = _skip_options(words, j + 1, _COMPOSE_GLOBAL_VALUE)                  # type: ignore[arg-type]
            run_value = _COMPOSE_RUN_VALUE
            verbs = ("run",)
        else:
            run_value = _DOCKER_VALUE
            verbs = ("run", "create")
    j = min(j, len(words))
    if j >= len(words) or words[j] not in verbs:
        return max(j, at + 1), None
    after, options = _scan_options(words, j + 1, run_value)                         # type: ignore[arg-type]
    after = min(after, len(words))
    program = None
    for option, value, _first, _stop in options:
        if option == "--entrypoint" and value:
            program = value                                                         # the last one wins, as the engine takes it
    if program is None or after >= len(words):
        return max(after, at + 1), None
    return after, (j, after, program)


def _entrypoint_classes(words: Sequence[str], index: _Index) -> List[str]:
    """The classes of the plan 5 programs that a container is started with as its entrypoint (`_container_command`). The words after the image are the program's arguments, so they are read with the
    program's own reader (`tmux_class`, `tui_test_class`, `inspector_class`): a bare `;`, `run-shell`, `send-keys` or `new-session` behind `--entrypoint=tmux` is `mutate`, `--load*` behind
    `--entrypoint=inspector` is `active-scan`, and `tape` behind `--entrypoint=.../tui-test` is `exploit`. The spaced form is also read as an occurrence of the program by `_tool_classes` (its words
    after it, the image included), so this reading never makes it weaker.

    Every engine word is looked at, however many commands come before it. Linear: ONE left-to-right pass. A command that was looked at (read, or found to be no container command) moves the pass to
    the first word it did not consume, so a word that is an option or an option's value (`docker -H docker -H docker ...`) is never walked again; and the exact reads of the arguments (each to the end of
    the list) share a budget of `_ENTRYPOINT_WORK` lengths of the list. A command past the budget is read by `_entrypoint_floor`, which is never lower than the exact read."""
    found: List[str] = []
    table = index.by_base()
    engines = sorted(at for name in _ENTRYPOINT_ENGINES for at in table.get(name, ()))
    budget = _ENTRYPOINT_WORK * (len(words) + 64)
    covered = 0
    marks: Optional[Dict[str, int]] = None
    for at in engines:
        if at < covered:
            continue                                                                # an option or a value of a command that was looked at: not a command of its own
        stop, got = _container_command(words, at, index.bases[at])
        covered = stop
        if got is None:
            continue
        _verb, after, program = got
        name = _plan5_word(program) or _client_key(_base(program)) or ""
        reader = _ENTRYPOINT_READERS.get(name)
        if reader is None and name in HTTP_CLIENTS:
            reader = lambda rest, key=name: http_client_class(rest, key)        # noqa: E731  `--entrypoint=curl IMAGE -X PUT URL`
        if reader is None:
            continue
        cost = len(words) - after
        if cost <= budget:
            budget -= cost
            found.append(reader(words[after + 1:]))
        else:
            if marks is None:
                marks = _entrypoint_marks(words, table)
            found.append(_entrypoint_floor(name, marks, after))
    return found


def _entrypoint_marks(words: Sequence[str], table: Dict[str, List[int]]) -> Dict[str, int]:
    """The index of the last word that raises the class of a plan 5 program above `mutate`, found in one pass: `tape` (tui-test: `exploit`) and a word that starts with `--load` (the Inspector's
    load options: `active-scan`). -1 when there is none."""
    last_load = -1
    for i, word in enumerate(words):
        if word.startswith("--load"):
            last_load = i
    return {"tape": max(table.get("tape", (-1,))), "load": last_load}


def _entrypoint_floor(name: str, marks: Dict[str, int], after: int) -> str:
    """The class of a container command whose arguments are not read word by word (the budget of `_entrypoint_classes` is spent), never lower than the exact read: every class above `mutate` that a
    reader can give has its mark. `exploit` for tui-test when `tape` stands anywhere after the image (the reader gives it for the command `tape`, and for the word anywhere behind a flag nobody listed);
    `active-scan` for the Inspector when a `--load*` word stands anywhere after it; otherwise `mutate`. A plain read-only call is the one thing that reads `observe` exactly and `mutate` here."""
    if name == "tui-test" and marks["tape"] > after:
        return "exploit"
    if name in ("inspector", "mcp-inspector") and marks["load"] > after:
        return "active-scan"
    return "mutate"


def names_httpie_client(argv: Sequence[str]) -> bool:
    """Whether `argv` runs a client of the httpie family (`HTTPIE_FAMILY`: `http`, `https`, `xh`, `xhs`, `httpie`) at a command position: the program behind the wrappers, a container's image or command, an
    `-exec`, a command of a string argument. A lone `http` that is the value of another tool's option (`--transport http`) is not one. `qa_guard.py run` starts such a command with no standard input,
    since the client sends what it finds there as the body of the request. Linear."""
    words = [str(word) for word in argv]
    if any(name in HTTPIE_FAMILY for name in command_names(words)):
        return True
    for word in words:
        if not word.isalnum() and any(tool_of(command) in HTTPIE_FAMILY for command in string_commands(word)):
            return True
    return False


def required_class(argv: Sequence[str], context: Optional[MitmContext] = None) -> Optional[str]:
    """The least action class that `argv` needs, or None when no known scanner is named on it.

    The strictest class over the names at command position (`command_names`) and every other word, or
    piece of a string argument (cut at white space and at `; | & < > $` backtick `( ) \\`), that names a scanner. An ordinary word such as `cats` or
    `st` (`AMBIGUOUS_NAMES`) counts at a command position and as a whole argv word, not as one piece of a longer
    string; a distinctive name counts anywhere, so a scanner behind a wrapper this module does not know still
    sets the class. A load tool together with a scan
    tool gives "mixed", which no declared class covers. Linear.
    """
    words = [str(w) for w in argv]
    table = _Index(words)                          # the basename and the plan 5 name of every word, found once for all the readers below
    resolved = _resolve(words)
    script = _script_tool(words, table.bases, resolved)      # `node .../node_modules/.bin/inspector ...`, also as the command of a container: the script is the tool
    names = command_names(words, table.bases, script, resolved[0])
    found = {cls for cls in (_named_class(name, True) for name in names) if cls is not None}
    data = _data_words(words, table.bases)
    found.update(_tool_classes(words, "adb", adb_class, data, index=table))                # `adb` is read by its subcommand, whatever stands before it; the strictest class still wins
    found.update(_tool_classes(words, "xcrun", xcrun_class, data, index=table))            # `xcrun simctl install` changes the simulator; `xcrun simctl list` reads
    found.update(_tool_classes(words, "emulator", emulator_class, data, index=table))      # `emulator -wipe-data` changes the device
    for name, reader in (("inspector", inspector_class), ("mcp-inspector", inspector_class), ("tmux", tmux_class), ("tui-test", tui_test_class)):
        extra = frozenset((script[1],)) if script is not None and script[0] == name else frozenset()      # plan 5: the Inspector, tmux and tui-test are read by their words
        found.update(_tool_classes(words, name, reader, data, extra, table))
    found.update(_entrypoint_classes(words, table))                            # `docker run --entrypoint=tmux IMAGE run-shell ...`: the words after the image are the program's arguments
    found.update(_tg_http_classes(words, table, data))                          # the plugin's own `tg_http.py exec` (or `-m tg_http`, `-m scripts.tg_http`): active traffic, whoever started it
    split = _env_split_words(words, table.bases)                                # `env -S 'python3 -m tg_http' exec`: the string and the words after it are one command
    if split is not None:
        found.update(_tg_http_classes(split, _Index(split)))
    found.update(_client_classes(words, table, resolved, data))               # `curl -X PUT`, `wget --post-data`, `http POST`: the method and the body of an HTTP client
    for program in PAID_CLIS:                                                  # only `lease.py` rents a machine: `nsc create`, `nsc run`, `scw ... server create` are `mutate` at least
        found.update(cls for cls in _tool_classes(words, program, paid_cli_class, data, index=table) if cls is not None)
    ssh = "ssh" in names                                                        # the capture on a host is one `ssh` command: only there are the host's paths (`$HOME/...`) read
    for program in MITM_PROGRAMS:                                              # replay, another addon, `--mode` and the interfaces are `mutate`; only the plugin's own capture reads
        found.update(_tool_classes(words, program, lambda rest, program=program: mitm_class(program, rest, ssh, context), data, index=table))
    bases, plan5 = table.bases, table.plan5()
    for index, word in enumerate(words):
        if index in data:
            continue
        cls = None if bases[index] in HTTP_AMBIGUOUS else _named_class(word, True, bases[index], plan5[index])             # a whole argv word counts by any name: no launcher list is complete (`http` is prose)
        if cls is not None:
            found.add(cls)
        if word.isalnum():
            cls = _named_class(word, False, bases[index], plan5[index])
            if cls is not None:
                found.add(cls)
        else:
            found.update(_string_classes(word, ssh, context, bases[index], plan5[index]))        # `true;'adb' shell pm clear x`, `ssh host "emulator -wipe-data"`: the tools a string names
    if not found:
        return None
    if "load" in found and len(found) > 1:
        return _MIXED
    return max(found, key=lambda c: CLASS_RANK.get(c, -1))


_DRIVER_PROGRAM = "playwright-cli"
_DRIVER_PACKAGE_RE = re.compile(r"@playwright/cli(@[^/]*)?", re.IGNORECASE)
_DRIVER_FILE_RE = re.compile(r"playwright-cli\.[cm]?[jt]s", re.IGNORECASE)   # the package's entry file: `node .../playwright-cli.js`


def _is_driver_word(word: str) -> bool:
    name = _base(word)
    return name == _DRIVER_PROGRAM or _DRIVER_FILE_RE.fullmatch(name) is not None or _DRIVER_PACKAGE_RE.fullmatch(word) is not None


def driver_code_word(argv: Sequence[str]) -> Optional[str]:
    """`run-code` or a `--filename` option (`--filename`, `--filename=FILE`) given to `playwright-cli`, else None.

    Those run a function or a script file in the driver's Node process, where `fetch` and `require` exist, so the browser's route
    list, WebSocket handler and resolver rule do not govern what they send. The driver is any word whose basename is
    `playwright-cli`, the package's entry file (`playwright-cli.js`, `.mjs`, `.cjs`, so `node .../playwright-cli.js
    run-code` too) or the package `@playwright/cli`; the words after it are looked at. Linear.
    """
    words = [str(w) for w in argv]
    for index, word in enumerate(words):
        if _is_driver_word(word):
            for later in words[index + 1:]:
                if later == "run-code" or later == "--filename" or later.startswith("--filename="):
                    return later
    return None


def class_covers(declared: str, required: str) -> bool:
    """Whether a declared class permits an action of class `required`; `load` stands alone."""
    if declared == "load" or required == "load":
        return declared == required
    if declared not in CLASS_RANK or required not in CLASS_RANK:
        return False
    return CLASS_RANK[declared] >= CLASS_RANK[required]
