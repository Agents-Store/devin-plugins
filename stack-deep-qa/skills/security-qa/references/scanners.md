# Scanners

Seven static tools, all read-only over the project, none with a network, then the dynamic scanners of
[Dynamic scanners](#dynamic-scanners) at the end. Versions come only from `tools.lock.json`; nothing is
installed or downloaded without the human's yes. Every flag below was read in the source or the documentation of the
pinned tag (a shallow clone of the tag). The first live run of every static tool was task 3 of plan 3; what it confirmed and what
it changed is listed at the end of the static part.

Every container gets `HOME=/tmp` (the root is read-only and a user without a passwd entry has `/` as its home) and
`DO_NOT_TRACK=1`, except a tool whose lock entry has a `home`: that memory folder (owned by the container user, never executable) is its `HOME` and
`/tmp` is not set on top of it. `scanner_argv` builds each command; `static_scan.py plan` and `run` use it. An eighth tool, mobsfscan, runs only for a
project with an Android or iOS surface; it is in [Mobile](#mobile) below.

## Commands and where each flag was checked

| Tool (pin, licence) | Command after the image's entrypoint | Source at the tag |
|---|---|---|
| Opengrep 2.1.0, LGPL-2.1, release binary in `debian-slim` | `/tools/opengrep/opengrep scan --config /rules/<id>.json ... --sarif -o /out/opengrep.sarif /src` | `src/osemgrep/cli_scan/Scan_CLI.ml` (`--sarif`, `-o`/`--output`, `-c`/`--config`) |
| OSV-Scanner 2.7.1, Apache-2.0 | `scan source -r --offline --format sarif --output-file /out/osv.sarif /src` | `cmd/osv-scanner/internal/helper/flags.go` (`--offline` sets `offline-vulnerabilities` and `no-resolve`; `--format`; `--output-file`; the cache folder is `--local-db-path` or `OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY`), `internal/reporter/format.go` (`sarif`) |
| Syft 1.57.2, Apache-2.0 | `scan dir:/src -o cyclonedx-json=/out/sbom.cdx.json` | `cmd/syft/internal/options/output.go` (`-o <format>=<file>`), `options/update_check.go` and `test/cli/utils_test.go` (`SYFT_CHECK_FOR_APP_UPDATE=false`) |
| Trivy 0.69.3, Apache-2.0 | `fs --scanners vuln,misconfig --format sarif -o /out/trivy.sarif --cache-dir /cache --skip-db-update --skip-java-db-update --skip-check-update --offline-scan --disable-telemetry --skip-version-check /src` | `pkg/flag/db_flags.go`, `rego_flags.go`, `scan_flags.go`, `global_flags.go`, `report_flags.go`; `pkg/commands/app.go` (`fs` uses the memory cache) |
| zizmor 1.33.1, MIT | `--offline --format sarif /src` (the report is on standard output; zizmor finds `.github/workflows` itself and writes each path relative to its input) | `crates/zizmor/src/cli.rs` (`--offline`, `--format`), `main.rs` (SARIF exits 0), `output/sarif.rs` |
| Betterleaks 1.10.1, MIT | `dir /src --report-format sarif --report-path /out/betterleaks.sarif --no-banner --redact=100` | `cmd/root.go` (persistent flags; `--redact` has a bare default of 100), `report/sarif.go` |
| TruffleHog 3.100.1, AGPL-3.0 | `filesystem /src --json --no-verification --no-update` with `--entrypoint trufflehog` (the report is on standard output) | `main.go` (`--json`, `--no-verification`, `--no-update`), `pkg/output/json.go`, `entrypoint.sh` |

AGPL, GPL and LGPL tools (TruffleHog, Opengrep) run only as a downloaded image or binary; nothing of theirs is
committed to the plugin.

## Rulings

- **Opengrep takes each rule file by name.** `--config <folder>` loads `.yaml` and `.yml` files only
  (`Rule_file.is_valid_rule_filename`), so a folder of `.json` rules would load nothing. `scanner_argv` passes one
  `--config /rules/<id>.json` per rule. A file named on the command line is parsed whatever its extension
  (`Rule_fetching.load_rules_from_file`).
- **No `--metrics=off` for Opengrep.** 2.1.0 has no such flag; it never contacts a server (`Scan_CLI.ml`: the version
  check flags are inert, there is no metrics option). `DO_NOT_TRACK=1` is still set.
- **Syft's update check** is off through `SYFT_CHECK_FOR_APP_UPDATE=false`: the application's config key
  `check-for-app-update` with the `SYFT_` prefix, as Syft's own CLI tests set it.
- **Betterleaks `--redact`** exists at 1.10.1. It rewrites the secret in every finding before the report is written
  (`detect.RedactFindings`), so the SARIF holds `REDACTED`. It is a second line: the scrub does not rely on it. Betterleaks
  does not load a config from the scanned folder unless `--unsafe-auto-load-config` is passed, and the plugin never
  passes it; `--validation` (calls to live APIs) is off by default and never passed.
- **TruffleHog's image entrypoint** is `entrypoint.sh`, which feeds its last argument through `bash -c`. The scan
  bypasses it with `--entrypoint trufflehog`, so no argument is interpreted by a shell.
- **OSV-Scanner's database download** is `scan source --offline-vulnerabilities --download-offline-databases -r /src`
  with `OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY=/db` (the usage example in `cmd/osv-scanner/internal/cmd/helpers.go`). The
  databases are fetched per ecosystem the project uses, so the project needs a lockfile. The tool exits 1 when it found
  a vulnerability; `update-db` treats that as success.
- **Trivy's database download** is `image --download-db-only` and `image --download-java-db-only` into the cache
  folder (`DownloadDBOnlyFlag`, `DownloadJavaDBOnlyFlag`; `validateArgs` lets both run without an image name). Secrets
  are left to the two secret scanners (`--scanners` has no `secret`). `update-db` is the one run with `--network bridge`,
  allowed for `trivy` and `osv-scanner` only (`provision.BRIDGE_OK`).
- **zizmor needs a home.** Its default cache folder is computed when the arguments are parsed, and the computation
  panics without one; `HOME=/tmp` covers it. `--offline` also drops every audit that needs the GitHub API.
- **Run only the files that exist.** OSV-Scanner, Syft and Trivy run when the project has a lockfile (at most six
  folders deep, never inside `node_modules`, `.git`, `.deep-qa` and similar); zizmor when a `.github/workflows` folder
  with a `.yml` or `.yaml` file exists anywhere in the project (the same walk, so a project of several packages is found;
  the plan names the folder). mobsfscan also asks the run's plan: a plan with tasks and none on `android` or `ios` has taken the
  mobile surfaces out, so it does not apply.
- **Trivy does not scan licences.** `--scanners` is `vuln,misconfig`: a licence is no security finding, and the importer cannot tell
  a licence row from an advisory (a long list was mostly licences). Check licences with another tool.
- **A clean result says how wide it was.** The scan record keeps `files_in_scope`, Opengrep's `rules` and `files_scanned` and TruffleHog's
  `chunks_scanned` and `bytes_scanned`; the Opengrep and TruffleHog summary lines are parsed tolerantly and are a live check at release.
- **`update-db` downloads.** The plan flags it (`download_needs_yes`) and the skip hint names it: ask the human, then pass `--yes`.

## What is kept

Each scanner writes into a private folder (mode 0700, outside the project, removed when the scan ends). `scrub_secrets`
copies from it to `evidence/security/<tool>/`:

- every SARIF file loses `snippet`, `contextRegion`, `fixes`, `insertedContent`, `logicalLocations` and `contents` at
  any depth, and its `message`, `shortDescription`, `fullDescription` and `help` texts are masked;
- TruffleHog rows are rebuilt from an allowlist (the detector, the decoder, `Verified` and the file and line), so
  `Raw`, `RawV2`, `Redacted`, `ExtraData`, `StructuredData`, `SecretParts` and `VerificationError` cannot come
  through;
- the SBOM is copied as it is (it holds package names, not file contents).

Checked at the pins: Betterleaks puts the secret in `region.snippet` and the match context in `contextRegion` and in
nothing else (its result properties are the rule's tags); TruffleHog puts it in `Raw`, `RawV2`, `Redacted`, `ExtraData`,
`StructuredData` and `SecretParts`; zizmor's `snippet` is the YAML text of the flagged key, which can hold a hard-coded
password; Opengrep's `snippet`, `codeFlows` and `fixes` quote the matched code. All of them are dropped.

## Confirmed by the live run (plan 3, task 3)

- The project's own `.deep-qa/` folder is hidden from every scanner by an empty memory folder (`--tmpfs /src/.deep-qa`), when the
  project has one: it holds the run's raw tool output and evidence, and scanning it gave 35 Betterleaks results against 3 in a clean
  copy. The engine cannot create the mount point in a read-only mount, so a project without the folder gets no mask.
- Opengrep's release binary runs inside `debian-slim` with a read-only root, and loads all twelve rule files.
- Trivy and OSV-Scanner read their databases from a read-only mount with no network; `--skip-check-update` uses the embedded
  checks. The databases are about 3.4 GB (Trivy, with the Java database) and 250 MB (OSV-Scanner).
- Every flag of the table above is accepted at its pin, with `HOME=/tmp` and a read-only root. What the run changed:
  zizmor reads `/src`, not `/src/.github/workflows`, because it writes each path relative to its input; Trivy's `update-db`
  unpacks into a `tmp` folder of the cache mount (`TMPDIR=/cache/tmp`), because the Java database does not fit the 512 MB `/tmp`;
  the importer strips the `rules.` prefix of an Opengrep rule id and reads Trivy's `DS-0002` as `iac`.
- The SARIF and NDJSON of the real tools are recorded as fixtures under `tests/fixtures/*/live/`.

## Still open

- A killed scan leaves its container running until `--rm` fires: the runner kills the `docker` client on a timeout.

## Mobile

mobsfscan 1.2.0 (LGPL-3.0) is a hash-pinned virtual environment, never committed, that runs in the `python-slim` image: `python3 -B -m mobsfscan --sarif -o
/out/mobsfscan.sarif --no-fail /src`, `--network none`, the environment at `/venv` read-only with `/venv/bin` first on `PATH` (it finds Semgrep by name) and its
`site-packages` on `PYTHONPATH`, the lock's `home` as `HOME`, Semgrep's metrics and version check off. `static_scan.applies` runs it when the project's surfaces
(`detect.py`) include `android` or `ios`; `mobsec_cmd.py mobsfscan --run R --src DIR` runs it on a folder of the project or of this run's jadx output. Its SARIF is
scrubbed like the others (no snippet, masked messages); a rule's MASTG test id, when its tags name one, ends the signature of the candidate. MobSF and jadx are not
static scanners of the project: they read an APK or an IPA. Both are in [mobile-security](../../mobile-qa/references/mobile-security.md), which also lists what
what the live Android run of 2026-12-12 settled (Semgrep's native binary in `python-slim` works as written, among them).

## Dynamic scanners

They send traffic to a running target, so each one is class `active-scan` or higher for the guard, runs in a container whose only
network is the run's forwarder or its internal egress network ([network](network.md)), and leaves `DAST-` candidates
(`dast_import.py`) that a replay must reproduce twice before they are findings. Each has its own reference with the flags, the
facts checked at the pin and what the live runs showed; none of them is a static scanner, and none is installed without the human's yes.

| Tool (pin, licence) | Lock entry | Guard class | What it does | Reference |
|---|---|---|---|---|
| ZAP 2.17.1, Apache-2.0, image by digest | `zap` | `active-scan`, always | Automation Framework plan: OpenAPI and GraphQL imports, spider, passive scan, active scan; two reports | [zap](zap.md) |
| Nuclei 3.11.1, MIT, image by digest, with nuclei-templates 10.5.4, MIT | `nuclei`, `nuclei-templates` | `active-scan` | `-dast` templates on a spec's or a list's requests, offline, no callback server | [nuclei](nuclei.md) |
| dalfox 3.3.0, MIT, image by digest | `dalfox` | `exploit`, with `capability_level: L2` | confirms a reflected-XSS candidate on its one URL and parameter; no remote payloads, no blind callbacks | [confirmation](confirmation.md) |
| Squid 7.2 (image tag; the binary reports 7.7), GPL-2.0-or-later, image by digest | `squid` | none: it is not a scanner | the per-run egress allow-list proxy of a target outside the sandbox | [network](network.md) |

Squid is GPL software that runs only as a downloaded image; nothing of it is committed. No sqlmap and no Strix: a SQL injection is
confirmed by re-running the scanner that found it, on the single URL with the single rule. Telemetry and update checks are off for
every one of them (`-silent -notel` for ZAP, `-duc` for Nuclei; dalfox contacts only the target).
