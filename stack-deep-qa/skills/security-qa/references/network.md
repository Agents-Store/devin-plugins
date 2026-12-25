# Where a dynamic scanner's traffic goes

A dynamic scanner sends hostile input to a running target, and the guard reads command lines, not what a tool builds inside
its own plan or input file. So the network is the control and the guard is the door: the guard allows or refuses an origin before
anything starts, and the scanner's container has exactly one route, which leads to the origins the guard allowed and nowhere else.
This page says what that route is, what holds it, and what neither the guard nor the network can see.

## The two routes

A scanner container never gets `bridge`. `provision.docker_argv` accepts one of these networks for a tool and refuses every
other (`BRIDGE_OK`, the two database downloads of Trivy and OSV-Scanner, is the only tool list that may use `bridge`; the dynamic
scanners are in `SCAN_NET_TOOLS`).

| Target | Network of the container | The tool's proxy setting | Reached by |
|---|---|---|---|
| a port the run's sandbox publishes on the loopback address (`sandbox.py ports`) | `container:qa-<run>-fwd`, the forwarder's own network namespace | none | the same URL the host browser uses |
| any other host: a staging host, a production host the human approved | `qa-<run>_egress_in`, an internal network | the tool's own option, pointing at `http://qa-<run>-egress:3128` | the run's egress proxy |

A loopback address that is not one of the sandbox's ports is refused (exit 4), and so is any IP literal: a staging target is a
DNS name. One scan names one origin, so a second origin is a second run: the wrappers pass each origin to `qa_guard.py run
--target` (one guarded run per origin) and build a ZAP plan or a Nuclei input only from what the guard allowed. Nothing a tool prints
is read as a new target.

| Tool | How it is pointed at the proxy |
|---|---|
| ZAP | `env.proxy` in the plan |
| Nuclei | `-proxy`, with `-pt http` (the other protocols do not use an HTTP proxy) and `-ni` (no interactsh callback server leaves Docker) |
| dalfox | `--proxy`: dalfox ignores `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` for scan traffic, so the flag is mandatory on this route |
| Schemathesis, Hurl | `--proxy` |
| CATS | `--proxyHost` and `--proxyPort` |

A tool must fail, not route around: the container's network has no other route, so a tool that ignores its proxy setting gets no
connection at all. A tool with no proxy option is refused for a staging host before anything starts (exit 4).

## The egress proxy

The proxy is Squid from the pinned image, started per run by `egress.py` and removed with its networks when the scan ends,
whatever its result.

- It sits on two networks, both carrying the run label: `qa-<run>_egress_in`, internal, which the scanner joins, and
  `qa-<run>_egress_out`, an ordinary network with a route out, which only the proxy `qa-<run>-egress` joins. It listens on port 3128 and
  publishes no port on the host.
- It allows exactly the `host:port` pairs the guard allowed for that action (`egress.allowed_for`): no other host, no other port
  on an allowed host, no IP-literal destination (Squid would fall back to a reverse lookup for those), CONNECT and plain HTTP only
  to a listed pair. A refusal shows in its log as `TCP_DENIED/403`.
- A redirect from an allowed host to another host, or to an IP literal, finds the same refusal: the proxy does not follow the
  scanner's idea of where it should go. A tool that follows redirects by itself is held by this and by nothing else.
- A second start in the same run replaces the first: `egress.start` removes the proxy the run already has and starts one with
  exactly the pairs it is given, never a union. The wrappers therefore never start a second one: `scanrun.session` holds an exclusive lock on `runs/<run>/egress.lock` for the whole staging session, and a second session of the run (another tool, another process) exits 4 with a message that names the holder ("another tool (zap, process N) is using this run's proxy; run them one at a time"). The kernel drops the lock with the process, so a killed wrapper leaves nothing to clean. The one caller of `egress.start` is `scanrun.session`, which `api_cmd.py`, `zap_cmd.py`,
  `nuclei_cmd.py` and `dast_cmd.py` use (and the role matrix through `api_cmd.py`'s Hurl run), so everything that goes through the run's egress proxy (`api_cmd.py`, `zap_cmd.py`, `nuclei_cmd.py`, `dast_cmd.py`, and the role matrix, which sends its cells through `api_cmd.py`'s Hurl run) runs one at a time per run; the web surface never starts it. The `security` explorer is dispatched after the web and api explorers have finished, because a full scan changes what web flows reset.
- **One heavy scanner per run, on every route.** The proxy lock above holds only for staging. ZAP, Nuclei, Schemathesis, CATS and dalfox (a `dast_cmd.py replay` that starts one too) also take `runs/<run>/scanner.lock`, an exclusive `flock` that `scanrun.session` holds for the whole run, sandbox included; it is taken before the proxy, so a second scanner of the run exits 4 with `another scanner (zap, started 17:05) holds this run; wait or stop it` and touches no container or network. The lock is per run, not per machine, and the kernel drops it with the process. Hurl, the role matrix and `curl` take neither the scanner lock nor the proxy lock. A heavy scanner and a role run on one key share that key's rate limit.
- The configuration is written to `runs/<run>/egress/squid.conf` (folder mode 0700) and mounted read-only; Squid starts from its
  own binary as the image's unprivileged user and logs to the container's output, so the root file system stays read-only.

## Gateway isolation

Every network a scanner joins is created `internal` with the bridge driver's gateway modes set to `isolated` (IPv4 and IPv6):
nothing on it reaches the outside, and the host holds no address on its bridge, so a container on it cannot reach the host's own
ports either. The sandbox's `qa_scan` network and the proxy's `qa-<run>_egress_in` are built this way. An engine that keeps the
option name but drops the effect would hide a hole, so `sandbox.py up` and the doctor's `gateway_isolation` row create a labelled
probe network, read its driver options back and its address configuration, and refuse (exit 4, a row that is not `ok`) unless the
options are kept and no address configuration carries a gateway. The doctor reports the dynamic capability as `unavailable`
without it. A probe network that a killed process left behind is listed by `sandbox.py status` and removed by `sandbox.py down`.

Every container and network of the run carries the label `deep-qa.run=<run>`, and a timed-out scan removes its own container by
that label and the tool's label before the proxy goes. `sandbox.py status` lists what is left; `sandbox.py down` removes it, and nothing
that does not carry the label.

## What the guard cannot see

The guard reads the URLs and IP literals on a wrapped command line. It does not read:

- the requests inside a ZAP plan, a Nuclei list or a spec, which the wrapper builds only from allowed origins but a tool may
  extend (a spider follows a link to another host, a spec names another server, a template redirects);
- a host name that stands alone, a network range or a target list inside a file an argument names;
- a response: a redirect from an allowed host to an IP literal is invisible to it.

Those are what the network holds, and it holds them by having no route, not by reading anything. What stays outside both:

- **Requests to an allowed origin.** The proxy allows a pair, not a path or a method: a scanner may send any request to a host the
  guard allowed, and the scope's class and rate are the only limit on what it does there. The class is the one the agent declares,
  checked only for the tools in the guard's table.
- **Scanner pace.** The guard counts one action per wrapped run, not one per request. ZAP, Nuclei and dalfox take the scope's rate
  as their own pace flags; see each tool's reference for how it was measured and what it cannot hold.
- **The target itself.** A scan changes what the target stores (a form posted by ZAP's active scan, a payload that a replay sends
  again). Scan a sandbox or a staging copy; the class `active-scan` is what says that is allowed.
- **A container started outside the guard.** The hook asks before a scanner named in a command line, and the guard's class rule
  counts only the tools of its table; an agent without the hook can still run `docker run` by hand. The network limits above hold for
  the plugin's own containers, not for one the agent starts itself.

## Verified on a live run (plan 3, task 16)

Run with the pinned images, on fake hosts that exist only inside Docker:

- The listed staging host answers through the proxy; an unlisted host, an IP literal, another port of the listed host, and a redirect from
  a listed host to an unlisted host or to an IP literal are each `TCP_DENIED/403` in the proxy's log. The proxy also answers Squid's own
  cache-management method `PURGE` with a 403 whatever it lists, so CATS' unusual methods lose that one request.
- Hurl with its proxy switched off (`--noproxy`) has no connection at all: the scanner network has no default route.
- A connection from a scanner network to this host's address, to the default bridge's address or to the first address of the scanner
  network's own subnet never reaches a listener of the test: the first two fail at once with "Network is unreachable". The first address
  of the subnet is held by the first container on the network (Docker keeps no gateway address back), not by the host.
- Schemathesis, Hurl and CATS, ZAP, Nuclei and dalfox each scan the fake staging host through the proxy, one at a time.
