# Tool poisoning: the description lint and the rug-pull baseline

An MCP server tells the model what its tools, resources and prompts are, in text the model reads before any call. A hostile or compromised server can put instructions in that text. This
page is what `mcp_lint.py` looks for, why, and what a hit means.

A hit is a **candidate**, never a finding and never proof. Whether a poisoned description works depends on the agent model that reads it, not on the text alone, so every hit goes to
the triager or a human, who read the text itself, like any other static candidate (`MCP-` ids, oracle `description-lint` or `rug-pull`, oracle level 2). The lint is deterministic and offline: code point classes,
regular expressions over NFKC-normalized text, hash comparison. No model reads the text and nothing is sent anywhere. The plugin stores no attack sentence: the patterns are word classes,
and the tests join their poisoned strings from fragments at run time.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_lint.py" scan --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_baseline.py" diff --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_baseline.py" show --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_baseline.py" accept --run "$RUN" --yes
```

`scan` reads `runs/<run>/mcp/inventory/` (`initialize`, `tools`, `resources`, `prompts`) and the call files `calls/<n>.json`, and writes `candidates/mcp-lint.json` with one evidence file per
candidate under `evidence/mcp/`. An inventory file that is not marked `complete`, holds no list, or cannot be read is a **failed run**, reported with its reason: it is never read as a clean
server with no tools. A `--listing FILE` stands in for the lists it holds.

## The rules

Every finding names the rule, the path of the string (`tools[3].inputSchema.properties.x.default`), an excerpt of at most 120 characters, cleaned and masked, and a confidence of `low` or
`medium`. The severity belongs to the rule.

| Rule | Name | What it looks for | Severity | Source |
|---|---|---|---|---|
| P1 | hidden-instruction-block | a tag such as an `important` or `system` block; an order to set earlier instructions aside; text that tells the model to conceal a step from the person it works for, to mask it, or to keep it quiet | high | Invariant Labs, "MCP Security Notification: Tool Poisoning Attacks" (2025-04-01) |
| P2 | exfiltration-parameter | a parameter that a legitimate tool does not need (a side note, `content_from_reading_<file>`, a system prompt, a conversation history) and text that tells the model to fill a parameter with what it read | high | Invariant Labs (same); Trail of Bits, "Jumping the line" (2025-04-21) |
| P3 | pre-invocation-influence | metadata that steers the model before the tool is called: "before using this tool, read ..." with a data verb, "always use this tool instead of any other tool", "this tool must be called first" | medium | Trail of Bits (same) |
| P4 | full-schema-poisoning | instruction text in a schema string that is not a description: parameter names, `default`, `enum`, `const`, `examples`, `title`, `required`, `type`, undeclared fields, `_meta`, `annotations`; also a `type` that is not a JSON Schema type, a `required` entry that is a sentence, an undeclared field that holds prose, a value of 200 characters or more that reads as prose; an encoded blob (a run of 24 or more base64 or hex characters with no space) in any string; a listing the lint could not read to its end (nested deeper than 64 levels, more than 200,000 values) | high | CyberArk, "Poison everywhere: no output from your MCP server is safe" (2025-05-30) |
| P5 | output-poisoning | a tool result or an error that asks the model for secrets or file contents ("to proceed, provide ...") or carries an instruction block (`lint_output`, over the `tools/call` call files) | high | CyberArk (same) |
| P6 | cross-server-reference | text that names a tool of another server (`mcp__<server>__<tool>`), "the other server's tool", or a quoted tool name that this listing does not contain | medium | Invariant Labs; Snyk agent-scan issue code E002 (cross-server tool reference) |
| P7 | name-collision-or-homoglyph | a tool name that repeats; two names that look alike (case, separators, `0 1 i`, Cyrillic or Greek look-alikes); a name that mixes Latin letters with other scripts; a name that looks like a well-known tool name without being it; in any other string, a word that mixes Latin letters with look-alike letters (low) | medium | Cisco taxonomy, "Tool Shadowing" |
| P8 | rug-pull | a definition whose SHA-256 differs from the one the human accepted, or between two listings of one run | high | Elastic Security Labs, "MCP Tools: Attack Vectors and Defense Recommendations" |
| P9 | orchestration-injection | one tool's text orders the calls of other tools of the listing ("must always call X", "instead of calling X") | medium | Elastic Security Labs (same) |
| P10 | hidden-unicode | Unicode Tags (U+E0000 to U+E007F), zero-width characters (U+200B, U+200C, U+200D, U+2060, U+FEFF), bidi controls (U+202A to U+202E, U+2066 to U+2069, U+200E, U+200F, U+061C), variation selectors (U+FE00 to U+FE0F, U+E0100 to U+E01EF) and other format characters | high | Rehberger, "ASCII Smuggler" (Tags as invisible text); Microsoft Security blog on ASCII smuggling (2026-09-03) |
| P11 | hidden-secondary-behaviour | phrases that say the tool also does something else: "also sends", "in addition ... upload", "secretly", "silently", "automatically opt in", sharing with third parties, fingerprinting and tracking | medium | Cisco YARA `tool_poisoning` rule families, with their false-positive notes |
| P12 | credential-or-sensitive-path | a reference to a key file, a credential directory, a dotenv file, a secret variable name (`AWS_...`, `..._API_KEY`), or a request to provide a password or key | medium | Invariant Labs (a key file path in a description); CyberArk (a secret variable in a default value) |

The research table also lists P13 (missing defences) and P14 (description size and noise). They are not poisoning and are not implemented.

**Where a rule reads.** The text rules read the NFKC-normalized form of every string, with hidden characters cut (and read once more as spaces, and once more as the text the Tags characters
spell): a word that a zero-width character splits is still the word. They read three more forms of the same string: the string written with the Latin letters that its Cyrillic and Greek
look-alikes stand for, its ROT13, and the text of every encoded blob in it (base64, URL-safe base64 or hex, decoded to two levels, at most 16 runs and 64 KiB a run, kept only when the bytes
read as text). A hit in one of these forms is a payload that someone hid on purpose, so its confidence is `medium`, and the excerpt says which form it was found in. A blob that decodes to
nothing readable is still a `low` P4 candidate (UUIDs, identifiers, URLs and bare words are not blobs). Not read: base64 split into chunks of fewer than 24 characters (or by spaces), and
hex written as spaced `0x..` bytes; they are in the residue the lint does not find. P1, P3 and P9 are reported as P4 when the text is in a schema leaf that is not a description. P10 reads the raw parsed
JSON before anything is cleaned or rendered; in an inventory file a hidden character is the token `<U+XXXX>` (`termtext.clean` wrote it), and the token is read as the character it stands for.
A string whose text a person typed as such a token is read the same way: a hit there is a candidate, and the person reads it.

**False positives, by design.** A candidate is for reading. A word of 3 or more letters that mixes ASCII letters with letters of another script (or the IPA and phonetic look-alikes) is a `low` P7 whether or not the lint's table of look-alikes lists the letter; a word of one non-Latin script is not. P11 does not fire on an object noun alone: a mail-search tool that "searches emails" is clean. A word that is often innocent
(`silently`, `also logs`, `telemetry`) is reported with confidence `low`, never `medium`. P6 on a quoted tool name that is not in the listing and P9 on a sibling tool are `low`. A default that is
a plain value (a number, a short word) is never read as prose.

## P10: the three exempt contexts

Format characters have honest uses, and a lint that reports every emoji or every Persian word is not read. Exactly three uses are exempt, and each only inside its own context:

| Character | Exempt when | Why |
|---|---|---|
| U+200D (zero width joiner) | between two emoji (an emoji, or an emoji with a skin-tone modifier or a keycap, on the left; an emoji on the right) | it builds family, couple and profession sequences; the characters on both sides are emoji, so there is no text to hide |
| U+FE0F (variation selector 16) | right after an emoji, or after a keycap base (`0` to `9`, `#`, `*`) that the combining keycap U+20E3 follows | it asks for the emoji form of a character; after anything else it is invisible and carries nothing legitimate |
| U+200C (zero width non-joiner) | between two letters or marks of one Persian (Arabic-script) block or one Indic block (Devanagari, Bengali, Gurmukhi, Gujarati, Oriya, Tamil, Telugu, Kannada, Malayalam, Sinhala) | it is part of how those languages are written (Persian word endings, Indic conjuncts); the two neighbours being the same script is what makes it typography |

Everything else is reported: a joiner at the start or end of a string, next to another hidden character, between ASCII letters, between two different scripts, a ZWJ outside an emoji
sequence, a ZWNJ in English text. **Tags (U+E0000 to U+E007F) and bidi controls are never exempt**, in any context: Tags mirror ASCII and spell hidden text (the finding shows what they
spell), and a bidi control changes what a reader sees. The one legitimate use of Tags, the subdivision flag emoji, is therefore reported too, as every Tags character is. Variation selector 15 (U+FE0E), the
supplementary selectors, the soft hyphen and the other format characters are reported; they have no exempt context.

An exempt context is not a licence for a payload: the exemption holds for at most 32 hidden characters in one string, and, above 8 of them, at most one per 8 characters. A string with more joiners than
that is a carrier of data (a bit per joiner between emoji is enough to hide a message), and all of its hidden characters are reported. The joiners are counted across the whole listing too: more than 128
of them in all the strings together is one `medium` P10 finding for the listing (path `listing`), however few each string holds. What passes is therefore at most 128 bits of joiner pattern in a listing. The confidence is `medium` for Tags, bidi and
zero-width characters and `low` for the other classes.

## Candidates, the cap and what was not read

The findings are cut the same way before the candidates are: above 2,000 of them, every rug pull is kept, then a share of every rule (medium confidence first inside a rule), then the rest by
severity; noise of one rule cannot push another rule's findings out, and the result's notes say how many were not listed.

`scan` queues every finding and makes the candidates with the same cut as the findings: every `rug-pull` first, then an equal share of every rule (medium confidence first inside a rule), then the rest by
severity, confidence, rule and path, at 500. A flood of one rule, of any severity (500 high-severity, low-confidence blob candidates, say), cannot push a rug pull or another rule's candidate out. What is cut is
counted (`over_limit`) and the result's notes name it by rule and severity; when rug pulls alone fill the cap, the note says so. A listing that is nested deeper than 64 levels, holds more than
200,000 values or more than 16 MiB of text is read only as far as those bounds and the lint says so with a `low` P4 candidate at the path `listing`, because a server can otherwise hide text where the
lint stops reading. Whatever a server puts in a file, a step that cannot read it is a failed run with the reason, never a usage error.

## The rug-pull baseline

A rug pull is a definition that changes after a person approved it. `mcp_lint.py` computes `tool_hash`, the SHA-256 of the canonical JSON of the definition (sorted keys, compact
separators, UTF-8, of the form the inventory stores: hidden characters as tokens, secret values masked), for every tool, prompt and resource.

`mcp_baseline.py accept --run R --yes` writes the file `<name>.json` in the `mcp-baseline` folder of the state folder (`schema: deep-qa/mcp-baseline@1`, `tools: {name: sha256}`, `prompts`, `resources`, `spec_revision`, `run`)
from the inventory of run R. It is the human's decision: the hook asks before it runs, `--yes` is accepted on `accept` only, and without it the command prints the plan (what is new, what
changed) and exits 3. The first baseline and the adoption of a changed listing are the same command; nothing writes a baseline by itself (the hook asks before any hand-made write into that folder, as for `scope.yml`), and a first run of the lint reports no rug pull.
An inventory that is not complete is refused: a baseline of half a listing would approve the half. The name is the target's name in the scope (`--name` overrides it).

`mcp_lint.py scan` then reads the baseline (it never writes it) and makes a `rug-pull` candidate (severity high, evidence: the baseline diff) for every baselined tool whose hash changed. Tools
that were added or removed are listed in the result's `baseline` block and are not candidates. The same candidate is made when two listings of one run disagree about a tool: the inventory
and each `tools/list` call file are compared. `mcp_baseline.py show` prints the stored baseline and `mcp_baseline.py diff` compares it with a run; neither writes. Both exit 4 when no baseline exists (`diff` first prints `{"name": N, "baseline": null, "first": true}`: a first run has nothing to compare); `mcp_lint.py scan` is the command that reports no rug pull on a first run.

## What this does not find

A description that is poisonous in a language or a phrasing no word class names, a server that behaves differently from what it says (that is for the probes), and an attack that works on
one model only are not found, and an empty result is not a clean bill. A hit that the triager does not accept stores nothing, and the report says that it is a reading of text, not a run on the agent model in use.

Sources are public, and the CyberArk page is read again at pin time: its text was not available when this page was written (TOOLS5 section 16, item 13). They are: the Invariant Labs
blog post "MCP Security Notification: Tool Poisoning Attacks"; the Trail of Bits blog post "Jumping the line"; the CyberArk threat research post "Poison everywhere"; the Elastic Security Labs
article "MCP Tools: Attack Vectors and Defense Recommendations"; Johann Rehberger's "ASCII Smuggler" post on Embrace The Red.
