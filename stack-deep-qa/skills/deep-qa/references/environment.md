# The sandbox: an ephemeral environment per run

`scripts/sandbox.py` brings the project's own Docker Compose app up for one run, keeps it reachable on loopback
only, and removes it afterwards. The app services have no route out: every network of the project is internal, and the
publishers (`qa-<run>-pub`, `qa-<run>-pub-<purpose>`) are the only containers the sandbox itself creates on a non-internal network (the egress proxy of a staging session sits on `egress_out`, see below). Web, API, static-security, `http` MCP and Telegram work that needs the app running uses it (the bot's relay joins its Compose project, see telegram-qa); nothing
here touches a live target. The Compose app and its images are the project's business: the sandbox runs them as
they are and changes only how they are named, published and networked.

## Commands

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" up --run "$RUN" --compose compose.yml
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" ports --run "$RUN" --json
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" seed --run "$RUN" --service web -- ./seed.sh --demo
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" seed --run "$RUN" --service web --file .deep-qa/env/seed.sh --verify 'test -f /ready'
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" reset --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" mail --run "$RUN" --to jane@example.test
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" logs --run "$RUN" --service web --tail 50
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" restart --run "$RUN" --service web
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" status --json
python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" down --run "$RUN"
```

- `up` without `--compose` uses the first of `compose.yaml`, `compose.yml`, `docker-compose.yaml`,
  `docker-compose.yml` in the project. A Compose file must lie inside the project.
- `up --env-file FILE` gives the app the values its Compose file reads (`${QA_ADMIN_PASSWORD}`, a `:?` required one): the file is a regular file of the current user, opened without following a link at its last component, with no group or other
  permission bit (mode 0600), at most 256 KiB and 500 names, in the `NAME=value` form `pilot_env.py` and `remote.py secrets` write (a plain value, or one pair of single quotes). The values go into the environment of every `docker compose`
  command of the run (`up`, `config`, `exec`, `down`, `ps`, `reset` and its seed replay) and nowhere else: not a command line, not a note of the ledger, not `env.json` (which keeps the file's absolute path only, and only when the option was used),
  and what the sandbox relays of Compose's output has them hidden by value (`secrets_scrub.hide`). A name that changes how a command runs (`PATH`, `LD_*`, `PYTHON*`, `GIT_*`, `DOCKER_*`, `SSH_*`, `DEEP_QA_*`, ...), one the Compose environment
  sets already (`HOME`, `LANG`, the proxy names, `XDG_*`) and one Compose itself reads (`COMPOSE_*`, `BUILDX_*`, `BUILDKIT_*`) is refused (the list is `envfile.refused`, shared with `pilot_env.py`, `remote.py secrets` and `exec --with-secrets`: it also holds every `*_PROXY` and `*_CA_BUNDLE`, `SSL_*`, `NPM_CONFIG_*`, `PIP_*`, `MALLOC_*`, `NODE_EXTRA_CA_CERTS`, `HOSTALIASES`, `LOCALDOMAIN`, `RES_OPTIONS`, `GCONV_PATH` and `NLSPATH`), so the file cannot name a Compose file the checks did not read. Every later command of the run (`seed`, `reset`, `mail`) reads the file again; a file that is
  gone or has become unsafe is exit 2 naming it, and `down` says so and removes the run without the values. A leased machine's `secrets.env` is such a file (`remote.py exec ... sandbox.py up --env-file {SECRETS}`, [remote](remote.md)).
- `up --pin SERVICE:TARGET=HOSTPORT` (repeatable, at most 8) publishes that service port on the loopback port `HOSTPORT` (1024 to 65535) instead of one Docker chooses, for an app whose origin must not change
  (a login callback, a CORS or cookie rule, a base URL baked into a build). The pin must name a TCP port the sandbox publishes (a `ports` target, or an `expose` entry, see below), a mapping and a host port each once, else exit 2 before anything
  starts. The publisher still binds `127.0.0.1` only (`-p 127.0.0.1:HOSTPORT:SLOT`); the port is checked after the publisher starts, and one that is already in use on this machine is exit 4 naming the port, with what `up` started taken down again. `env.json` records the
  pins (`pins`, only when used) and `ports --json` shows them; `reset` publishes the same ports again (a publisher it keeps holds them; one it has to replace is started with the pins).
- A start builds the services that have a `build:` section, through the layer cache: `up` and `reset` end the Compose `up` call with `--build`, so a changed Dockerfile, inline file or pushed source never runs from an old image, and an unchanged
  build is cheap. `up --no-build` keeps an existing image instead (`env.json` records `"no_build": true`, absent means false, and `reset` repeats the run's choice); `reset --no-build` skips the build for that reset only.
- When the Compose `up` fails (an unhealthy dependency, a failed one-shot step, a build error) the project is taken down as before, but first the sandbox reads, by project label, up to three services that exited non-zero, are unhealthy or keep restarting:
  the last 40 lines of their container log and the last health-check output. The text, with credentials hidden (values of `--env-file` by value, the usual shapes, a token of a live-credential shape), is saved in `runs/<run>/sandbox/failed-up.log` (mode 0600, replaced each time),
  and its last 20 lines are printed on stderr under `sandbox: failed services:`. A failed build also prints up to six of its error lines after the one-line message. A read that fails is ignored: the error and exit 4 are the same as without it.
- After a good `up`, a service that exited 0 and printed nothing is warned about on stderr, once per service (`service S exited 0 and printed nothing`): with no route out a migration or seed job can exit 0 having done nothing, and `up` would still report success with an empty database. Check what it should have made, with `seed --verify`.
- A run whose plan is bound to a leased Docker host (`remote.py push` binds it) is refused by `up`, `reset`, `down`, `seed`, `mail`, `logs` and `restart` with exit 2 naming the lease: this machine's engine holds none of its containers, so a `down` here would find nothing and
  report a clean state. Run the command on the machine, through `remote.py exec` (the run made there has its own id and no binding, so it passes). `ports` and `status` do not refuse.
- Exit codes are the plugin-wide ones: 2 usage, 4 refused or unavailable, 5 a bad state file or lock.
- The state is `.deep-qa/runs/<run>/env.json` (`deep-qa/env@1`): the project name, the Compose files, the published
  ports of every service, the forwarder, the seeds, and `started_at` / `stopped_at`.

## What `up` checks first

1. Docker Compose 2.24.4 or newer. The override below uses the `!override` and `!reset` tags, which older
   versions do not know.
2. A Docker engine on this machine. A `DOCKER_HOST` that is not `unix://`, or a current context whose endpoint is
   neither `unix://` nor `npipe://`, exits 4 with `remote Docker engine: run the work on a leased Docker host (remote.py)`. The sandbox
   never drives an engine on another host: the work of a remote session runs ON the leased machine, through `remote.py exec` (`sandbox.py up`, `down` and `reset` included), and this machine opens no port
   ([remote](remote.md)). A rented machine (`lease.py`, plan 4) is not a remote engine: it runs a device (an Android emulator or an iOS simulator) and its tools over ssh, and the
   sandbox stays on this machine unless the session is a remote one on a Docker host ([leases](leases.md)).
3. The pinned `python-slim` image, which runs the forwarder. When it is missing, `up` exits 4 and names
   `provision.py install --tool python-slim`; installing it needs the human's yes.
4. The project's merged configuration, read twice: `docker compose config --format json` and `docker compose config
   --no-interpolate --format json`. The first inlines every `env_file` into `environment` and every `label_file` into `labels`
   and drops those keys (recorded from Compose v5.2.0 in `tests/fixtures/compose/`), so the files a service reads are judged
   from the second, which keeps both with absolute paths. Every `docker compose` command runs with the allow-listed
   environment only (`provision._env`: `PATH`, `HOME`, locale, proxies, `DOCKER_*` and the like), so `${VAR}` in the Compose
   file is interpolated from the project's own `.env` and those names, never from the rest of the caller's environment: a
   project that needs a shell variable must set it in its `.env`. The output holds interpolated values, so it
   is parsed in memory and never printed, logged or saved. It must pass an allow-list, or `up` exits 4 naming the
   service and the reason, and nothing is started:
   - a bind source (long or short syntax) resolves, symlinks followed, to the project root or a path under it, and is
     never `docker.sock`;
   - no `cap_add`, `devices`, `device_cgroup_rules`, `userns_mode`, `uts`, no `cgroup` other than `private`, no
     `security_opt` other than `no-new-privileges` true (no `label=`, `seccomp=`, `apparmor=`, `systempaths=` entry), no
     `privileged: true`; the reason for `cap_add`, `devices` and `privileged` ends with what a user can do: give `--compose` a Compose file of one's own without it, in `.deep-qa/env/`, or test that service outside the sandbox;
   - `pid` and `ipc` are not `host` and do not start with `container:`;
   - `network_mode` is empty or `service:<a service of this project>`; `volumes_from` names only a service of this project;
   - a top-level network is not `external`, is not named or driven `host`, `bridge`, `none`, `macvlan` or `ipvlan`;
   - a top-level volume uses the `local` driver and carries `driver_opts` only for tmpfs (`type: tmpfs`, `device` absent or
     `tmpfs`, and no `bind` or `rbind` in `o`): a bind, nfs or device option reaches the host, and the engine resolves a relative `device` itself;
   - a secret or config `file` lies inside the project, and none is read from an environment variable of the host;
   - a service carries only keys of the fixed allow-list `SERVICE_KEYS` (taken from the service attributes of the Compose
     Specification, `05-services.md`): `image`, `command`, `entrypoint`, `environment`, `env_file` (inside the project), `ports`,
     `expose`, `depends_on`, `healthcheck`, `labels`, `restart`, `working_dir`, `user`, `tmpfs`, `read_only`, `init`,
     `stop_signal`, `stop_grace_period`, `ulimits`, `shm_size`, `extra_hosts`, `hostname`, `container_name`, `logging` (driver
     `json-file`, `local` or `none`), `deploy` (no reserved devices), the CPU and memory limits, `profiles`, `pull_policy`,
     `platform`, `networks`, `volumes`, `secrets`, `configs`, and the keys with a check above; `x-` extension fields are ignored.
     Every other key is refused by name: `use_api_socket` (it mounts the Docker API socket), `provider`, `links`,
     `external_links`, `gpus`, `runtime`, `group_add`, `cgroup_parent`, `sysctls`, `storage_opt`, `extends`, `develop`, `models`
     and the lifecycle hooks. A legitimate key that is missing joins the list by a change to `SERVICE_KEYS`;
   - every file Compose reads must be a regular file inside the project (a folder, for a project directory or a build context) after realpath, and no link among them may
     leave it: the Compose files, the project's `.env`, every `include` entry (`path`, `env_file` and `project_directory`),
     every `extends` file, `env_file` and `label_file`, secret and config files, build contexts and Dockerfiles. `compose
     config` merges `include` and `extends` away and reads `.env` without saying so, so the sandbox reads each Compose file
     itself, before it runs any `compose config`, through the pinned `yq` image (`compose_read.py`) with full YAML semantics:
     a container with no network, the file mounted read-only, anchors exploded to the YAML spec, `yq`'s file operators off,
     a size cap (1 MiB) checked before it starts, a 30 second limit, 512 MB of memory and one CPU, the run label. Whatever
     the spelling (block or flow style, JSON, quoted or `?` keys, anchors, aliases, tags) the rules apply to what the YAML
     means. A file that is not exactly one document (a second `---` document is refused: Compose reads one document per
     file), that `yq` cannot read (an alias bomb is killed at the memory cap) or that repeats a key is refused. The
     JSON `yq` prints is walked for every key that names a file: each `include` entry (`path`, `env_file`,
     `project_directory`), `extends` `file`, `env_file`, `label_file`, secret and config `file` and the build context and
     Dockerfile. A relative `include` or `extends` path is resolved from the folder of the file that names it and must land
     inside the project, both as Compose joins it and as links lead; a remote path (a URL, `oci://`, a git reference) and a
     variable in any of these paths are refused (`compose config` would read an `env_file` that a variable points outside the
     project before its output could be judged), and so is an included or extended file that does any of this;
   - the top-level keys of the configuration are `services`, `networks`, `volumes`, `secrets`, `configs`, `name` and `x-`
     fields, nothing else;
   - `build` has a `context`, `dockerfile` and `additional_contexts` inside the project (an additional context may also be
     `service:<a service of this project>`), no `network`, `ssh`, `privileged` or `entitlements`, no `cache_from`, `cache_to`,
     `provenance` or `sbom`, and `secrets` only from files inside the project; a remote (URL or git) context is refused.

### The guard's state is never the app's

The guard's state lives in the project (`.deep-qa`: the scope, the approvals, the hash-chained ledger, `leases.json`, the reports). The app under
test is the thing being attacked, so it must neither read nor change it:

- **Bind mounts that show the project.** A service whose bind mount covers the state folder (the source is the project root, or any folder above
  `.deep-qa` inside the project: `.:<target>`, a read-only bind too) gets an empty `tmpfs` folder (1 MiB) laid over the state folder's path inside that
  container: the mount's target plus the relative path, normalised (`<target>/.deep-qa`). If `.deep-qa` is a link, its real location is covered too. A
  service that takes volumes from such a service (`volumes_from`, directly or through another) gets the cover with them. Docker cannot give a tmpfs mount
  to a container that takes volumes from the service (it answers "no such volume"), so the cover of a service that others take volumes from is an empty
  named volume instead: one per service and path (`qa_cover_<hash>`), mounted without copying anything in (`nocopy`) and carrying the run label, which
  `compose down -v` removes and so does a clean-up by label (a project volume of that name is refused). Every service also drops the `SYS_ADMIN`
  capability (the override adds it to the project's own `cap_drop`), so nothing in a container can unmount, move or replace a cover. If the service already mounts something at that exact path (a volume, a `tmpfs`, one taken over
  with `volumes_from`), `up` exits 4 and says so: mount something else there, or bind a smaller folder. A bind of a sub-folder that does not hold the
  state folder needs no cover.
- **Refused, exit 4, naming the service:** a bind mount whose source is the state folder or something inside it (a link to it and a `..` path included);
  a `configs` or `secrets` `file`, an `env_file` or a `label_file` inside it; a build context, Dockerfile or additional context inside it. Before
  any `compose config`, the walk of the Compose files refuses the same for what Compose reads on its own: a project `.env` that resolves into the state
  folder (a link to a file there would put its values in the app's environment), an `include` path, `include` `env_file` or `project_directory`, and an
  `extends` file inside it (an `extends` file is looked for in the folder of the file that names it and in the `project_directory` of the include that brought that file in, as Compose does, and both are checked). Each message names the project path and what to do about it.
- **Build contexts, asked of BuildKit.** A service's build context, or one of its `additional_contexts`, that contains the state folder (lexically or by its
  real path) carries it into the image (`COPY . .`) unless the ignore file keeps it out. The ignore rules of the Docker engine are subtle (the verdict for a
  folder depends on the result for its parents, on `!` lines that come before the line that excludes it, on runs of stars and on escapes) and every
  hand-written reader of them was found wrong by a real build, so the sandbox does not read the file: it **runs a probe build** per context and per state
  path, before `compose up`. The probe is `FROM scratch` and one `COPY` of the state path with `--output type=cacheonly` (nothing is exported, so no copy
  of the state is ever written, not even when the probe is interrupted), on `--builder default` (a `BUILDX_BUILDER` that names a remote builder cannot
  receive the state) in the same allow-listed environment Compose gets, with no image, no cache (`--no-cache`) and the run label; nothing of the project
  runs, BuildKit only reads files. The probe Dockerfile and the copied ignore file live in a private (0700) temporary folder outside the project. It is placed so that BuildKit reads the same ignore file as the service's build: the probe Dockerfile gets the service Dockerfile's
  name, in the temporary folder, with the Dockerfile-specific ignore file (`<Dockerfile>.dockerignore`) copied beside it when one exists, else the
  context's own `.dockerignore` applies; an inline Dockerfile (`dockerfile_inline`) goes through stdin, which reads `<context>/.dockerignore` only; an
  additional context is named with `--build-context` beside an empty main context. A probe that fails with "not found" means the ignore file keeps the path
  out of the image (accepted); one that succeeds means a real build would copy it (refused, exit 4, with the line to add, `.deep-qa/`, and the ignore file
  that applies, or "create it" when there is none); **any other failure refuses** (no docker, no buildx, a timeout, a daemon error), so the check fails
  closed. The temporary folder is removed after the probe. Checked against real builds: `tests/live` builds about fifty ignore files with a full
  `COPY . /x` and with the probe and requires the same verdict for each, the bypasses of the earlier reader included (`*`, `!**/*.md`, `.deep-qa/`: the
  `!` line before the last one still brings the run's reports back; `***/.deep-qa`), and every kind of build through `docker compose build`. If the probe
  still finds the folder after you added `.deep-qa/`, a `!` line (`!**/*.md`) brings its files back: put `.deep-qa/**` after it, or narrow that line.

The sandbox refuses the escapes it knows; it is not a proof that a Compose file is safe. A repository you do not trust
belongs on a separate machine (plan 6), not on this one. A project whose `.env` is a link out of the project must replace it
with a regular file.

## The override

`up` writes `.deep-qa/runs/<run>/sandbox/compose.override.yml` and merges it over the project's files. For every
service it holds:

```text
services:
  web:
    container_name: !reset null
    labels:
      deep-qa.run: "<run>"
    ports: !override []
    networks:
      default: {}
      qa_scan: {}
networks:
  default:                  # every network a service joins or the project declares, the implicit default included
    internal: true
    labels:
      deep-qa.run: "<run>"    # on every network, so a cleanup by label covers an explicit `name:` too
    driver_opts:
      com.docker.network.bridge.gateway_mode_ipv4: isolated
      com.docker.network.bridge.gateway_mode_ipv6: isolated
  qa_scan:
    internal: true
    labels:
      deep-qa.run: "<run>"
    driver_opts:
      com.docker.network.bridge.gateway_mode_ipv4: isolated
      com.docker.network.bridge.gateway_mode_ipv6: isolated
```

- `container_name: !reset null` drops a fixed container name, so two runs (or the developer's own stack) never
  collide on a name. Compose names everything after the project, `qa-<run id>`.
- `ports: !override []` replaces the project's list instead of appending to it, so the original `0.0.0.0:8080` binding
  disappears and no service publishes anything itself: a container on an internal network gets no port mapping on this
  engine (Docker 29.8), so the run's publisher opens the ports instead (see "Ports, the publisher and the forwarder"). Every
  service whose configuration has a `ports` key gets this line. UDP and SCTP ports are not published at all. A service with
  no `ports` key gets none.
- `labels` marks the containers as this run's; `status` and `down` rely on it.
- Every network of the run is an `internal` network: nothing on it reaches the outside, so **the app services have no route
  out** and an SSRF payload that makes the app fetch from outside finds no route (a service that needs an outside host
  gets none: mock it). That holds for `qa_scan` and for every network the project declares or joins, the implicit
  `default` included. The gateway modes are `isolated` (a bridge-driver option that older engines lack), so the host holds no
  address on the bridge and a container on it cannot reach the host's own services either; before it starts anything, `up`
  creates and removes a labelled probe network with those options and exits 4 when the engine cannot ("this Docker
  engine cannot isolate the gateway of an internal network"). After `compose up` each network that a container of the project is on (read from `docker
  inspect` of the containers that carry the Compose label, so a network with an explicit `name:` is included) is inspected, and `up`
  exits 4 and tears down unless it is internal, has no gateway and is this run's (it carries this run's label, which the override puts on
  every network, or this run's Compose project label; a second run of a project with an explicit network `name:` meets the network the first run made: on Docker 29.8 Compose warns that it "was not created for project"
  and, because the run label in the override makes the two configurations differ, tries to recreate it, which the engine refuses while the first run is on it (`up`
  exits 4 with "has active endpoints"); a network adopted unchanged keeps the first run's labels and is refused by this rule), when a service has fewer containers than
  the configuration asks for (`scale` or `deploy.replicas`, one by default; a service with a disabled profile is not in the configuration), or when
  the containers or their networks cannot be read. `publish.start` repeats the label rule for every caller before it joins a network. A project network
  named `publish`, or ending in `_publish`, is refused next to the `qa_scan` reservation. Every service joins `qa_scan`
  next to the networks it already had (a service with `network_mode` cannot join networks and is skipped).

`up --wait` waits until every service is running or healthy. A one-shot service that exits (a migration or seed
job) is accepted only when another service depends on it with `condition: service_completed_successfully`;
otherwise Compose treats the exit as a failure, `up` fails and the sandbox tears everything down (exit 4). Give such
a job that dependency in the project's Compose file.

## Ports, the publisher and the forwarder

After `up --wait` the sandbox starts the publisher (`publish.py`): a container `qa-<run>-pub` of the pinned `python-slim`
image (hardened like every tool container) on the run's plain bridge `qa-<run>_publish`. A publisher (`qa-<run>-pub`, or `qa-<run>-pub-<purpose>` for another user) is one of the only containers
the sandbox itself creates on a non-internal network; the egress proxy of a staging session, on `qa-<run>_egress_out`, is the other kind of container of a run with a route out. It is started with one `-p 127.0.0.1::<slot>` per service port (`127.0.0.1:HOST:SLOT` for a port that `up --pin` pins to the loopback port `HOST`), so Docker
chooses each unpinned host port and publishes every one on loopback only, and runs `forwarder.py --listen 0.0.0.0` with one `--map` per
slot to `<service>:<target port>`. After it started, the publisher is joined to `qa_scan` and every internal network of
the project, so it finds each service by name (resolved when a connection comes, so a service that restarts is found
again). It relays the mapped ports and routes nothing, so an app service still has no way out. The sandbox reads the host
ports with `docker port`; an address that is not `127.0.0.1` stops the run. The result is
`services: {service: {target_port: host_port}}` in `env.json` (and `publisher` names the container); `ports` prints it.
Which ports it publishes: every TCP `ports` target of the merged configuration and every TCP `expose` entry (an integer, or `"N"`, `"N/tcp"`, `"N-M"`, `"N-M/tcp"`; a range is expanded, and the ranges of one service may add up to 16 ports at most, more is
refused by `up` with exit 4 and "refused:" before anything starts; `/udp` and `/sctp` entries are not published). An app whose Compose file only `expose`s its port is published like one that maps it. The image's own `EXPOSE` line is not read:
the merged configuration does not carry it, so a service that relies on it alone names the port in `expose`.
The same module serves any other container that needs a loopback port (MobSF, `qa-<run>-pub-mobsf`, started by `mobsec_cmd.py mobsf`): `publish.start`
checks, for every network it joins, that it is this run's, internal and gateway-isolated; `publish.stop`
removes one publisher alone, and only `sandbox.py down` removes the publish network.

A scanner container has its own loopback, so it cannot reach a port the host publishes. The forwarder fixes that.
It is the `python-slim` image running `forwarder.py` (mounted read-only, hardened like every tool container:
read-only root, no capabilities, no new privileges, no network but `qa-<run>_qa_scan`) and named
`qa-<run>-fwd`. For each published port it listens on `127.0.0.1:<host port>` and relays to `<service>:<target port>`
on `qa_scan`. A scanner started with `--network container:qa-<run>-fwd` shares the forwarder's network namespace and
uses the same URL as the host browser. The relay listens on loopback only (a publisher is the only kind of container that listens
on all interfaces, and only inside its own network namespace), takes at most 256 connections per listener and drops a
connection after 300 seconds without traffic. The forwarder is on `qa_scan` and on nothing else, so a scanner in its
namespace has no interface with a route out.

## Staging targets: the egress proxy

A target outside the sandbox (a staging host) is reached only through a per-run Squid proxy (`egress.py`, the pinned
`squid` image), never over `bridge`. The run gets two more networks, both labelled with the run: `qa-<run>_egress_in`,
`internal` with the same isolated gateway as `qa_scan`, which the scanner joins, and `qa-<run>_egress_out`, an ordinary
network with a route out, which only the proxy `qa-<run>-egress` joins. The proxy publishes no port. The scanner's own proxy
setting points at `http://qa-<run>-egress:3128`; a tool that ignores that setting has no route and fails.

The proxy allows exactly the `host:port` pairs the guard allowed for the action (`egress.allowed_for`): no other host, no
other port on an allowed host, no IP-literal destination, CONNECT and plain HTTP only to a listed pair. **A second start
in the same run replaces the first**: `egress.start` removes the proxy the run already has and starts one with exactly the
pairs it is given, never the union, so a scanner that needs a staging host runs alone in its run; `scanrun.session` enforces that with a lock on `runs/<run>/egress.lock` (a second wrapper exits 4). The configuration is
written to `runs/<run>/egress/squid.conf` (folder mode 0700) and mounted read-only; Squid starts from its own binary as the
image's unprivileged user, with its pid file in `/tmp` and its log on the container's output, so the root file system stays
read-only. The proxy's log shows each refusal as `TCP_DENIED/403`.

## Seeds and reset

`seed` runs a command inside a service (`docker compose exec -T`) and records `{service, argv}` in `env.json`. A
command line that carries a credential (`--password=...`) is refused with exit 2: give the service its credentials
through its own environment or a file in the project, never through the command.

`seed --file PATH` runs a script instead of a command: `docker compose exec -T SERVICE sh -s` with the file's bytes on standard input, so nothing of the script is on a command line. The file is a plain file that lies inside the
project (`.deep-qa/env/` included; a relative path is the project's; no link on the path or at the end), at most 1 MiB of UTF-8 text; `--file` and a command after `--` exclude each other. `env.json` records `{service, file, sha256}`
(the path relative to the project and the digest, never the content). `reset` reads each recorded file again before it takes anything down and replays what it read: a file that changed (or is gone) is exit 2, "the seed file ... changed
since it ran", and the fix is to run `seed` again after `down`. A script reaches the app's credentials through the service's own environment (`"$QA_ADMIN_PASSWORD"`, set by `up --env-file`), never as a literal in the file.

**A seed writes no file into the image.** The app's folder is often read-only for the image's user (the final stage of a multi-stage image). `seed --file` sends the script on standard input of `sh -s`; a program it needs reads its text from standard input too (`node - <<'EOF' ... EOF`, `python3 - <<'EOF' ... EOF`), and anything that must be a file is written under `/tmp` in the container.

**Content the image does not hold.** A project's ignore file can keep content the app needs (uploads, fixtures, generated data) out of the image, so the app starts empty. Give it to the seed instead: bind-mount that folder from the project read-only (`./fixtures:/seed-data:ro`; a bind of a sub-folder that does not hold `.deep-qa` needs no cover) and let the seed script copy it into the app's writable data folder.

**After the seed: look at what a user sees.** `up` and a health route show that containers run, not that the app is usable. Before the surfaces start, read with a guarded `curl -sS -o` or a Hurl file at `observe`: the sign-in route (a sign-in switched off or hidden in the sandbox is an environment fix in the Compose environment, or a note "sign-in is off in the sandbox", never a finding), and one page or list that the seed must have filled (a count above zero). Write what was read in the plan task's note; an empty list after a seed that reported success means the seed did not do its work.

`seed --verify CMD` is the proof that a seed had an effect. CMD (one string) runs after the seed as `docker compose exec -T SERVICE sh -c CMD` in the same service, and its exit 0 is the proof: a table count, a named row, a file the seed makes
(`--verify 'test "$(psql -tAc "select count(*) from users")" -gt 0'`). A command that holds a credential is refused (exit 2). A failing check is exit 4, `the seed ran but its --verify check failed (exit N): <last line>`, and the seed is not recorded. The check is recorded with the seed
(`"verify"`, absent in older records) and `reset` runs it after each replay. A seed should always verify what it made: a one-shot service can exit 0 doing nothing with the route cut, and an app with an empty database still answers its health route.

`seed` prints `seeded SERVICE` on success and nothing of the seed's own output. A failed seed (exit 4) prints, after its one-line message, `sandbox: seed output (last N lines):` and the last 15 lines of its output (stdout and stderr together) on stderr, each prefixed `  | `;
`seed --show [N]` (default 15, at most 100) prints that tail on stdout after `seeded SERVICE`. Every such line is masked: the values of `--env-file` by value, credential shapes, control characters escaped, a line cut at 300 characters.

`reset` prints one line per replayed seed on stdout (`replayed seed 1/2 in web (exit 0, 12 output lines, verified)`) and, when a replay exits 0 with no output and no `--verify`, warns on stderr that nothing shows it had an effect. A replay or check that fails is exit 4, with the same output tail.

`reset` returns the environment to its first state without changing a single URL:

1. remove the forwarder, take the publisher off the networks of the project (it keeps its container, so Docker keeps its
   host ports) and run `down -v`;
2. write the override again and bring the project up; the publisher is joined to the new networks again (a publisher whose
   mappings no longer match, because the Compose file changed, is replaced and gets other ports);
3. start the forwarder on the same ports and replay the seeds in order.

## Patterns for a project that does not fit one service

**A one-shot job carries its code inline.** A one-shot service (a schema, a seed) whose code sits in `.deep-qa/env/` cannot be built from there: a build context, a Dockerfile or an additional context that holds the state folder is refused. Put the script in the Compose file instead: an `image:` that has the tools, `entrypoint: ["sh", "-c"]` and the script in `command:` as a YAML block scalar, and `depends_on: {job: {condition: service_completed_successfully}}` on the services that need it. A build context cannot be `.deep-qa/env/` or hold it.

**One origin for two services.** The sandbox has no edge router: each service has its own loopback port, so links between a site at the root path and an app under a sub-path leave the page's origin. Add a small proxy service (an image pinned by digest) with the path rules in its configuration, given as a read-only bind mount of a project folder that does not hold `.deep-qa`, point the services' public-URL variables at the proxy's service name, and pin its port (`--pin router:8080=PORT`) as the scope's one origin.

Both patterns use documented features only; this plugin's tests do not run them end to end.

## Mail

`mail` needs a service whose image name contains `mailpit` and that publishes port 8025 (exit 4 otherwise). It
reads the newest message to the address through `qa_guard.py run --class observe`, so the read is checked, rate
limited and logged like any other action, and prints the subject, the links and the digit codes to stdout. Nothing
is stored. The links may carry one-time tokens: use them, do not copy them into a finding.

`mail --list` also prints `messages: N` (the search answer's total count: `total`, else `messages_count`, else the number returned) and one `message: <created> | <subject>` line per message, newest first, at most 20, after the usual output: it shows how many mails a flow sent (a flood of reset mails).

`mail --save-link PATH` hands a flow the run's own link: it writes the first link of the newest mail to a NEW file `PATH` (a relative path is the run folder's, `runs/<run>/`; a path outside the run folder, in a folder that does not exist, or naming an existing file is exit 2), mode 0600, one line holding the URL
and a newline. It does so only when the link's host is one the run's own sandbox owns: a service name of the run, or a loopback address (`127.0.0.1`, `localhost`) with a published port of the run (a `--pin` makes it stable); a link to any other host, or a mail without a link, is exit 4 and nothing is written. **A link that holds a shell metacharacter** (one of `;` `$` a backtick `{` `}` `|` `(` `)` `<` `>` `"` `'` `\` `!`) is exit 4 too, because the saved line may be read by a shell later; an ordinary query string (`?a=1&b=2`, `%40`, `~`) is fine. **The guarded child trusts nothing of its command line:** `mail` runs a hidden `_mail-fetch` child through the guard, and that child checks the `--save-link` path itself (a new file in a folder inside the run's own folder, the run named by `--run`) and works out the allowed hosts from the run's own `env.json`; a `--link-host` on its command line is ignored, so a direct call of the child cannot write a file outside the run folder or accept another host.
It prints `saved link: PATH` and the other lines as before, with the link's token hidden: the token is in the file only.

## Logs and restart

`logs --run R --service S [--tail N]` prints the last N lines (1 to 500, default 50) of a service's container log: `docker compose -p qa-<run> logs --no-color --no-log-prefix --tail N S`, which also works for an exited one-shot container (a migration, a seed job). Each line is masked
(values of `--env-file` by value, credential shapes, control characters escaped) and cut at 500 characters, and the whole output is at most 64 KiB (the end is what is kept). It needs the run's sandbox (exit 2 without `env.json`), changes nothing, and exits 4 when Compose fails.
Use it for a 500 on sign-in, a silent migration or a mail link an app writes to its own log, instead of raw container-log reads through `exec`.

`restart --run R --service S` restarts one service (`docker compose restart --timeout 30 S`) and exits 4, `service S is not running after the restart`, unless it runs again; it prints `restarted S`. It records nothing, replays no seed and keeps the published ports. Use it to clear an in-memory rate limiter or
lockout that scanners and role runs used up between sessions.

## Status and clean-up

`status` lists every Compose project whose name starts with `qa-`:

- `leftover`: the run's `plan.json` says it ended, but the project is still there;
- `dead`: its containers are not running, or its forwarder is gone;
- `running` otherwise.

It also lists, with `"kind": "tool"`, every container that carries the label `deep-qa.run=<run>` and is neither a Compose
service, nor the forwarder, nor a publisher (those show as `"kind": "publisher"`): the scanner and fuzzer containers that `api_cmd.py` and `static_scan.py` start (every one is
labelled with its run). They remove themselves when they end; one that is still listed outlived its command.

`status` also lists, with `"kind": "network"`, every network that carries the run label: `qa-<run>_egress_in`,
`qa-<run>_egress_out`, `qa-<run>_publish` and `qa-<run>_probe`, the probe network that a `sandbox up` killed half way may leave. The egress
proxy shows as a tool container.

`down` first removes the tool containers of the run (the label value is checked on every row, the id must be hex), then
removes the forwarder and every publisher (only after `docker inspect` shows the label `deep-qa.run=<run>`), then the egress proxy and its two
networks (each only after its label is checked), then runs
`docker compose -p qa-<run> down -v --remove-orphans`, then removes every network that still carries the run label (the
probe network among them), and sets `stopped_at`. It never prunes anything and never
names another project; a leftover of an ended run is removed with `down --run` of that run.

## Running a target: `target_run.py`

An MCP server or a CLI under test is the project's own code, so it runs only through `target_run.argv` (a library, no command line): a
`docker run` with `--rm --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 512`, at most 4 CPUs and 8 GB (default 2 and 4 GB),
the run's label (`deep-qa.run`, `deep-qa.tool=target`), a memory folder for `/tmp` and one owned by the user for `HOME`, `--network none` by default
(`container:qa-<run>-fwd` and `container:qa-<run>-mcp` of its own run are the only others), the project read-only at `/project` with an empty
folder over `.deep-qa` inside it, never uid or gid 0 (an explicit numeric `uid:gid`, else the caller's ids, else the fixed id 65534:65534; the `HOME` folder and a read-write `scratch` belong to that id, the scratch handed over only when the caller is root), `-i` only for a stdio session and `-t` only for a terminal. Nothing goes through a shell. The program is the image
of the Compose service that `sandbox.py up` started (`service_image` reads the id of its run-labelled container) or, for a `binary`, a file of the
project: it is copied (opened with `O_NOFOLLOW`, regular files only) into the run's own 0700 folder `runs/<run>/targets/<name>/` and that copy is mounted read-only at `/qa/bin/<name>` into the pinned `debian-slim`, so a swap of the project file after the check changes nothing (`launch_of` checks the file itself: a link on the way or a missing file
is refused at launch). `command` replaces `run`, `entrypoint` defaults to its first word, `scratch` (`runs/<run>/<surface>/...`) is the one
read-write folder, `env` holds non-secret fixed values and `env_names` the names of secrets. A `command` is held to the rule of `run`: no
command string handed to a shell or an interpreter.

`start` runs a target detached as `qa-<run>-mcp` (`name(run, role)` builds such names). It is the bridge: `node` and `mcp-proxy` mounted
read-only (`provision.node_mounts`; a tool mount is accepted only when its source, written as its real path, is exactly the provisioner's `<tools folder>/<name>/<pinned version>` of the tools folder the environment names, every part opened with `O_NOFOLLOW`, and its install marker, also read with `O_NOFOLLOW`, names that tool and version) wrap a stdio server, and the Node tools of `provision.node_argv` (Inspector, conformance, `mcp-proxy`; a
`debian-slim` container named `qa-<run>-node-<tool>`, with the pinned node and `/opt/<tool>/node_modules/...` mounted read-only; extra mounts are folders inside `runs/<run>/<surface>/`) join its namespace by name. No
other container may: the check keys on the name, because the CATS scanner runs in the same image. `down` removes target and Node tool containers
with the other tool containers, by label, one id at a time; `target_run.cleanup` does the same for those two kinds alone.

Two windows are closed and one is not. When the caller is root, a read-write `scratch` folder (and a writable extra mount of a Node tool) is handed to the container user with `fchown` on a descriptor opened part by part with `O_NOFOLLOW`, after its `st_dev` and `st_ino` are compared with the pair recorded when the folder was checked, so a child that the target swapped for a link or another folder while the command was being built is refused and nothing it points to is changed. A `binary` target is mounted from its run-owned copy, not from the project. **Not closed:** Docker mounts a checked tool folder by its path, so a swap between the check and `docker run` is not prevented by the check; the tools folder is the provisioner's own, under the user's cache, and writable only by that user.

## Credentials for a tool

A tool that cannot read a credential from its environment gets it through `secret_file.py`: a file of mode 0600 in
its own 0700 folder outside any `.deep-qa` folder, deleted when the tool ends, even on failure (`private_dir()` is
the same for a whole folder). `totp.py code --secret-env NAME` prints the current one-time code for a test account
whose secret lives in an environment variable; the secret itself is never printed.
