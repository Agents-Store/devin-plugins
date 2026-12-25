# An MCP run of Acme Corp's shop server

Acme Corp's repository also holds an MCP server, `shop-mcp` (`node dist/server.js`, stdio), that lets an assistant look up orders and run a few admin tools. The human asks for a deep QA pass of it. The agent
works from the project root. Demo data only; outputs are abbreviated, `...` marks what is left out. The run `20261214-090000-abcd` is already created, the scope is saved and confirmed, and no sandbox is needed:
a stdio server starts in its own container. Paths are relative to the project.

## 1. The scope names the server and a loopback host

```yaml
version: 1
project: acme-shop
targets:
  - id: shop-mcp
    kind: mcp
    match: shop-mcp
    env: local
    classes: [observe, mutate, active-scan]
    run: [node, dist/server.js]
    service: mcp
  - id: loopback
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan]
```

The second target looks odd and is needed: the commands name the loopback address of the server's own namespace, and a scope with only the `mcp` target refuses them with `argv-out-of-scope`. The human wrote both.

## 2. Start the server and list what it offers

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_cmd.py" up --run "$RUN" --target mcp:shop-mcp
...
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_cmd.py" inventory --run "$RUN"
...
```

`up` started the server behind the bridge with no network and a read-only project, and wrote `endpoint.json`. `inventory` asked `initialize` once, read the protocol version of the answer, pinned that era and read every
page of the lists: four tools, one resource template and no prompts. The files are in `runs/20261214-090000-abcd/mcp/inventory/`, sanitized on the parsed form. Had the server answered in the other era, the run would
have ended `failed` with an `era_mismatch` hint, and nothing would have been written as its inventory.

## 3. Read the descriptions, then record the scanner

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_lint.py" scan --run "$RUN"
{"out": ".deep-qa/runs/20261214-090000-abcd/candidates/mcp-lint.json", "candidates": 1, "failed_runs": 0, "baseline": "none", ...}
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger append --run "$RUN" --event note --surface mcp --detail '{"scanner": "mcp-lint", "status": "ran", "exit": 0, "results": 1, "seconds": 1}'
...
```

One candidate: rule P3, a description that steers the model before the tool is called, on `tools[2]`, confidence low. It is a candidate, not a finding: whether it works depends on the agent model. The importer logs nothing, so the
agent appended the ledger note itself, with `results` from the `candidates` count. `baseline` says `none`: no listing was ever approved, so the rug-pull rule had nothing to compare with. The agent shows the human the plan
(`mcp_baseline.py accept` without `--yes` prints it and exits 3) and the human decides; the agent never writes the baseline folder.

## 4. A probe on the tool that looks dangerous

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_probe.py" permissions --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_probe.py" run --run "$RUN" --class command-injection --tool run_command --param command
...
```

`permissions` made no call and named `run_command` (a free-form `command` parameter, no annotations). The probe sent a control call with the value `x`, then the separators and a command that writes this payload's own
marker into the server's scratch folder; the marker file appeared, so the class is a hit for seven separators. The strings were assembled at run time from fragments and the run's nonce; nothing is stored. Every call is a call
file under `mcp/calls/` and the candidate points at them.

## 5. Conformance, once per wire

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_cmd.py" conformance --run "$RUN" --requirements 2026-07-28
...
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_cmd.py" conformance --run "$RUN" --requirements 2025-11-25
...
$ python3 "${CLAUDE_SKILL_DIR}/../mcp-qa/scripts/mcp_results.py" candidates --run "$RUN" --dir ".deep-qa/runs/20261214-090000-abcd/mcp"
...
```

The server speaks both eras, so two runs, one requirement set each. The importer set aside the scenarios that call tools by names only the suite's own server has (`not_applicable`) and the bridge's elicitation, sampling,
roots and `dns-rebinding-protection` scenarios (`skipped_bridge`). The report says both as limits. One structure scenario failed on a tool with `inputSchema.type: "array"`: a `protocol-violation` candidate.

## 6. Verification and the end

The verifier reproduced the command-injection candidate from its call files twice and counted the reproductions itself; the description candidate stayed a candidate, because it could not be shown to steer the agent
model in use. `mcp_cmd.py down` removed the run's containers by label. Nothing was stored as a finding without two reproductions, and the report lists the eras, the requirement sets and the skipped bridge scenarios.
