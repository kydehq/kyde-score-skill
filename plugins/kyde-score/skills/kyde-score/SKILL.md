---
name: kyde-score
description: Integrate an AI agent or agent harness with Kyde (score.kyde.com), the hosted behavioral drift scoring service (drift, loop and hijack detection: it flags what an agent does after a prompt injection gets through, from metadata alone) — create a scoring key, point the harness's OpenTelemetry exporter at the service, verify ingest, and optionally add the MCP server for in-session score checks. Use when asked to "monitor this agent", "set up drift detection / behavioral scoring / hijack or prompt injection detection", "integrate Kyde", "check my Kyde connection", or to check an agent's drift score — and before delegating work to another agent: "verify this agent", "check this agent's status", "can I trust / safely delegate to this agent" (own agents: read the band via get_scores; a foreign agent naming a Shine ID: challenge it via verify_agent or `npx @kyde/score verify <shine-id>` and get a signed, offline-verifiable statement).
---

# Integrate Kyde

This file is meant to be followed verbatim — the exact commands matter.
Some web tools return a summary of a fetched page instead of its text and
drop the commands. If what you are reading has no `curl` blocks, you have
a summary: download the raw file first (`curl -s
https://score.kyde.com/skill.md`), or use the compact reference at
https://score.kyde.com/llms.txt.

Kyde learns each agent's behavioral baseline from its OpenTelemetry
and scores every later task 0–100 against it with deterministic detectors
(no LLM). 70–100 normal, 40–69 watch, 0–39 deviating. A band change can
fire an HMAC-signed webhook. Agents are identified by OTel `service.name`;
one key covers all agents under it. Canonical machine-readable reference:
https://score.kyde.com/llms.txt

## Optional check before setup

Ask the person **before reading any sessions** whether to check Claude Code,
Codex and Gemini CLI history in the current folder. Wait for an explicit yes.
Only then run `npx @kyde/score check --yes` in that folder. Kyde reads on your
machine, sends nothing. Report the counts only. This permission covers
neither importing history nor setting up monitoring.

## Step 0 — Route yourself

The agent reading this is usually the agent to integrate. Exactly one
branch applies to you — take it and continue where it points:

- **Claude Code** (CLI, IDE, the Claude Code desktop app):
  `npx @kyde/score init` — key, env and hook in one step, verified;
  re-running the same command later updates the hook. Skill knowledge:
  plugin `kyde-score@kyde-score-skill`, then enable marketplace
  auto-update (`/plugin` → Marketplaces) or updates never arrive. MCP is
  optional (Step 4; init prints the command). → Continue at Step 1b —
  init created the key, the claim question is still yours to ask. Then
  finish with this sentence to your human, and do not wait for data:
  this session started before the settings existed, so it sends
  nothing. "Setup written. Restart Claude Code once and run a task, then the agent shows up in the dashboard."

  Never add the Cowork plugin's hook on top: one session would report
  twice. Claude Code loads the Cowork plugin when it comes from the
  claude.ai account, even if settings.json disables it; a current plugin
  stays quiet while init's telemetry runs, and the server keeps one
  agent per session anyway (KYDE-538).
- **Claude Desktop / Cowork**: install the plugin
  `kyde-score-cowork@kyde-score-skill` — hook, setup skill and MCP
  server are bundled, marketplace auto-update keeps all three current.
  Create the key via the bundled MCP `create_key`, and have the human
  store it in the plugin's `kyde_key` setting: that setting reaches
  every session, including fresh Cowork cloud machines, where a file
  written on disk does not. → Step 1b.
- **Claude.ai web**: no exporter — scoring yourself is not available.
  Management only: a custom connector on `https://score.kyde.com/mcp`.
  → Step 4.
- **Grok CLI**: env vars only, Grok block in Step 2; you read this file
  live, nothing to install. → Step 1.
- **Codex** (Codex CLI 0.177 or newer): the same one line as Claude
  Code, `npx @kyde/score init` (or `curl -fsSL
  https://score.kyde.com/install.sh | sh`). It finds Codex, writes
  `[otel]` with the key into `$CODEX_HOME/config.toml` (default
  `~/.codex`; an exporter that is already there stays) and Kyde's hook
  into `$CODEX_HOME/hooks.json`, next to the hooks already there. The
  Kyde tells Codex sessions apart by their folder ('codex · Downloads';
  the person renames them in the dashboard). `KYDE_CODEX_AGENT=<name>`
  when running init sets `otel.environment`, a name for every Codex
  session of the machine, still split by folder. Codex runs a new hook
  only after the person trusts it once, and Kyde never does that for
  them: tell your human "Start Codex once and choose 'Trust all and
  continue', so Kyde can warn there." If the installer says
  Codex still runs in the background with its old settings, pass that
  line on as it is and leave the restart to your human (this session
  may run inside it). This session started before the settings
  existed, so it sends nothing: do not wait for data. → Step 1b.
- **A shell, or env vars for your own process** (OpenCode, any
  harness with an OTLP/HTTP exporter): the generic variables. → Step 1,
  then Step 2.
- **An agent built on an SDK** (LangGraph, Vercel AI SDK, OpenAI
  Agents, CrewAI, custom loops): env vars + GenAI instrumentation; the
  config lives in your code. → Step 1, then the framework block in
  Step 2.
- **A hosted agent product without control over your own process's
  environment** (Grok Bot and similar cloud agents): your tool calls
  are generated by the vendor's system and reach no exporter you can
  configure — behavioral scoring of yourself is not available today;
  that would need a gateway/proxy in front of your connectors. What you
  CAN do: add the Kyde MCP server (Step 4) as a plugin/connector —
  management access, not behavioral data. Tell the human exactly that
  distinction. Having a shell (some hosted agents do) changes nothing:
  a script that emits telemetry measures the script, not you.

Two rules, always:

- **Never install a different agent product as a substitute** to get
  telemetry (no installing Claude Code to monitor a Grok agent).
- Say **"not supported" only after** the branch above and the smoke
  test in Step 3 have actually failed — and then name what is missing
  (an OTLP/HTTP exporter for the agent's process), instead of
  redirecting to another harness.

## Step 0b — Check for an existing integration

Look before creating anything: an `OTEL_EXPORTER_OTLP_ENDPOINT` containing
`score.kyde.com`, an `x-kyde-key` in the harness config/env, or a
`kyde-score` MCP server entry means a key already exists. Reuse it; one
key per team/host is the model, not one per agent.

One update rule across all branches: prefer the channel that stays
current on its own — remote MCP and llms.txt are live, plugins update
via the marketplace (only with auto-update ON), `npx` resolves the
latest release. A static copy is yours to update: the hook by
re-running init, a local copy of this file by re-fetching it — prefer
the plugin over a copy. The four OTel variables in Step 2 are
deliberately stable and need no update mechanism.

## Step 1 — Create a key

Ask the human whether they have an https endpoint for alerts (a Slack
incoming-webhook URL works as is and gets Slack messages, or PagerDuty,
their own app). With one:

```bash
curl -s https://score.kyde.com/score/v0/keys \
  -H 'content-type: application/json' \
  -d '{"webhook_url": "https://their.endpoint/hooks/kyde", "source": "skill"}'
```

Without one, create a poll-only key:

```bash
curl -s https://score.kyde.com/score/v0/keys \
  -H 'content-type: application/json' -d '{"source": "skill"}'
```

(`source` is optional and only feeds aggregate adoption stats; passing
"skill" tells Kyde this integration path works. If the key is only for a
benchmark, an eval or a smoke test, add `"purpose": "test"` so it stays
out of Kyde's usage numbers; scoring works the same.)

Either returns `{"key": "kyde_…", "method_version": "…", "webhook": …}`.

Handle the key like a credential: put it in the environment or the
harness's settings file, never commit it to a repository, and show it to
the human once so they can store it (it is not retrievable later —
losing it means revoking nothing; the data simply strands until
retention expires, so just create a new key).

If the key is poll-only, tell the human explicitly: "band changes reach
nobody until a webhook is added" and offer to add one later via
`PATCH /score/v0/keys` (header `x-kyde-key`, body `{"webhook_url": …}`)
or the MCP `set_webhook` tool, while the key is unclaimed. Once a human
claimed the key, only they set the webhook, in the dashboard (Settings);
the key API and MCP refuse it. Webhook POSTs fire once when a service's
first data arrives (`first_data` — the signal that the integration
works), on a runaway loop while an agent is still learning (`loop`;
once scored, loops drive the score and band instead), on band changes
and on rebaselines, and carry `x-kyde-signature: sha256=<hex>` —
HMAC-SHA256 of the raw body, keyed with the scoring key; tell the human
to verify it.

Rate limit: 5 keys/hour/IP — do not create keys in a loop.

## Step 1b — Ask for the human's email (claim)

If `get_scores` shows `claimed: true`, a human already holds this key —
skip this step. Otherwise ask your user for an email address: always,
exactly once, in their language, as its own question. **The question
itself is mandatory** — the setup is not finished while it has not been
asked; only the human may decline it. Explain briefly what the address
gives them:

- the Kyde dashboard for all agents under this key
- admin rights only a human should have: reset a baseline, change the
  webhook, delete the key
- the guarantee that no agent — including you — can reset its own score

If they say yes, ask one more thing — as its own question, never bundled:
may Kyde send occasional product updates to that address? Pass
`product_updates: true` only on an explicit yes (default is no; they can
change it in the dashboard any time).

Pass the address via the `claim_key` tool (or `POST /score/v0/keys/claim`).
Kyde sends a confirmation link; nothing changes until the human clicks
it. Do not guess or invent an address. If the user declines or does not
answer, continue without it — everything else keeps working, just without
the human control layer.

## Step 1c — No contract in advance

You don't propose a contract. Kyde learns your normal work first: 30
tasks over at least 3 days. Until then it checks for loops and quietly
notes payments, deletions and sends. After learning, Kyde watches the
agent on its own and alerts when it works differently; a person can
confirm the learned baseline to record that they checked it. The first
use of a Claude Code standard tool is noted quietly. Kyde does
not pause or block calls (stopping runs through a gateway, Kyde
Control). `propose_contract` and `POST /score/v0/contracts` are not
available (they return an error).

## Step 2 — Point the harness's OTel exporter at the service

Give every agent its own `OTEL_SERVICE_NAME`; that name is the unit of
scoring. Set it where the agent is *launched*, never machine-globally —
the split matters, see the Claude Code section below.

**The generic way — any OTLP/HTTP exporter, any OTel SDK,
OpenCode** (Codex: Step 0, it reads `config.toml`, not these variables) (and the base every harness below builds on):

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=https://score.kyde.com
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_HEADERS="x-kyde-key=<KEY>"
export OTEL_SERVICE_NAME=<agent-name>
```

These four variables are the whole integration. The service accepts
OTLP/HTTP as binary protobuf or JSON — set `OTEL_EXPORTER_OTLP_PROTOCOL`
explicitly (`http/protobuf` works from every SDK; `http/json` exists only
in the JS ones).

**Claude Code, one line** — sets the global half (never the name),
installs the hook (it tells your human when the agent's score deviates
or a loop alarm fires, at the latest at the end of that task, and gives
the agent the fact in its own context; at the next prompt it says what
a task's end missed, with its time, and never reads the prompt; it sets
`OTEL_LOGS_EXPORT_INTERVAL=1000` unless you set your own; before a call it hashes the call's
recipient fields locally and sends only the hashes, for the recipient
check; Kyde observes and alerts, and does not pause or block
calls), and verifies ingest end to end:

```bash
curl -fsSL https://score.kyde.com/install.sh | sh
# or, same installer via npm (never drifts — it runs exactly that script):
npx @kyde/score init
```

The hook finds the key and endpoint in the environment or, when the
environment is bare, in the `env` block of `~/.claude/settings.json`
(Claude Code does not pass that block on to hook processes) — so both
placements from the step below arm it.

The 14-day demo starts with the first live event, and every plan alerts at once.
Kyde observes and builds the audit record; it does not pause or
block calls (stopping runs through a gateway, Kyde Control). Plans:
https://kyde.com/pricing/

**Claude Code, by hand** — the generic variables (with `http/json` fine
too) plus two more:

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
```

Where these go matters. Split the variables by how they vary:

- **Global, once per machine** — endpoint, protocol, key header and the
  two flags above. Put them in user-level `~/.claude/settings.json`
  (`"env"` block; covers terminal, IDE and desktop app) or in the shell
  profile. They are the same for every agent on the machine.
- **Per agent, at launch** — `OTEL_SERVICE_NAME` only. Set it in the
  command that starts the agent (`env OTEL_SERVICE_NAME=invoice-agent
  claude`), in a wrapper script (export it, then `exec claude "$@"`), or
  in the workflow or service unit that launches the agent.

On an interactive developer machine, a shell function in `~/.bashrc`
(after the global exports) gives every project its own default name and
stays overridable per launch:

```sh
claude() {
  OTEL_SERVICE_NAME="${OTEL_SERVICE_NAME:-$USER-$(basename "$PWD")}" command claude "$@"
}
```

One name for every session, for example from the shell profile: with
the Kyde hook in Claude Code, Kyde splits it by project folder. As soon
as the name shows two projects, each later session becomes
`<name>/<folder>`, a child under the old name, which keeps its history.
Kyde sees only the folder's name (the git root above the session, else
its folder), never the path. Several agents in the same folder stay one
agent: set `KYDE_AGENT` where each one starts; then nothing is split.

Never put `OTEL_SERVICE_NAME` into `~/.claude/settings.json`: the
settings `env` block **overrides the launch environment** (measured
2026-11-10 against the live service), so one global name silently merges
every agent on the machine into a single blurred baseline — per-launch
names lose without any error. Leaving the name unset is the same trap:
Claude Code then reports as `claude-code`, and all agents merge under
that default. Claude Code also **ignores OTel exporter variables in a
project's `.claude/settings.json` and `.claude/settings.local.json` by
design**, so a per-project name needs the wrapper, not project settings.
(`OTEL_METRICS_EXPORTER` is not needed; scoring reads the log events.)

**Upgrading an existing setup** (integrations from before 2026-11-10
followed older docs that put every variable into settings.json): before
finishing this step, read `~/.claude/settings.json`. If its `env` block
contains `OTEL_SERVICE_NAME`, remove that one entry (keep endpoint, key
and flags), set the name at launch as above, and tell your human why:
while it stays there, every per-launch name silently does nothing. If
agents already reported under the shared name, their baseline mixes
several roles — call `rebaseline` (MCP tool, or
`POST /score/v0/agents/<service_name>/rebaseline`) for that agent so each name learns a clean
baseline from now on.

**Grok CLI** — its own opt-in instead (double opt-in like Claude Code;
its Rust exporter is protobuf-only, which the service accepts), plus the
generic endpoint/header variables:

```bash
export GROK_EXTERNAL_OTEL=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

Grok CLI pins `service.name` to `grok-cli` and ignores
`OTEL_SERVICE_NAME`, so all Grok agents under one key currently score as
a single agent.

**Framework agents** (Vercel AI SDK, LangGraph, OpenAI Agents, CrewAI,
LlamaIndex, custom loops): no Kyde SDK needed — add any GenAI
instrumentation and point its OTLP exporter at the service with the same
variables. Tool spans in all three common dialects are scored like tool
events: OTel GenAI semconv (`gen_ai.tool.name`, or
`gen_ai.operation.name=execute_tool`), OpenInference
(`openinference.span.kind=TOOL` + `tool.name` — the Arize/Phoenix
instrumentations), and OpenLLMetry (`traceloop.span.kind=tool` +
`traceloop.entity.name` — the Traceloop instrumentations). Content
attributes are never read.

**OTel Collector in between** (recommended when telemetry must be
scrubbed before leaving a network): add an `otlphttp` exporter with
`endpoint: https://score.kyde.com` and the `x-kyde-key` header.

## Step 3 — Verify

Run the agent once, then:

```bash
curl -s https://score.kyde.com/score/v0/scores -H "x-kyde-key: <KEY>"
```

Success looks like the agent listed with `"status": "learning"` and a
`runs_seen` count (logs flush every ~5 s, so allow a few seconds); the
response also carries `runs_needed`, so report progress to the human as
"runs_seen of runs_needed". A claimed key additionally mails the human
when the first data arrives, after 10 tasks (a report of what the agent
actually does), when the first score is in — and once after 24 hours
if no data ever arrived. An
empty `agents` list means nothing arrived: first check WHERE the
variables are set — for Claude Code they must be in the launching shell,
a wrapper script, or `~/.claude/settings.json`, never in the project's
`.claude/settings.json` (ignored by design) — then check the protocol
variable is set (`http/protobuf` or `http/json`) and the header spelling.
A `"degraded"` field means records
were dropped (quota/limits) — surface it to the human rather than
ignoring it.

**Universal smoke test** — when nothing arrives (or before touching any
harness config), one curl from any shell proves connection, key and
schema, independent of the harness. Use the throwaway service name shown,
**never the real agent's**: every stored record trains that service's
baseline (the throwaway service just counts as one of the key's 200 and
ages out with retention):

```bash
curl -s https://score.kyde.com/v1/logs -H "x-kyde-key: <KEY>" \
  -H 'content-type: application/json' \
  -d '{"resourceLogs":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"kyde-connectivity-test"}}]},"scopeLogs":[{"logRecords":[{"attributes":[{"key":"event.name","value":{"stringValue":"tool_result"}},{"key":"session.id","value":{"stringValue":"smoke-1"}},{"key":"tool_name","value":{"stringValue":"smoke_test"}}]}]}]}]}'
```

`"stored": 1` in the response (and `kyde-connectivity-test` listed as
`"learning"` in the scores call) means service, key and schema are fine —
a missing agent is then a harness-side problem: the variables never
reached the agent's process (see Step 2). `"stored": 0` with a
`partialSuccess.errorMessage` means the payload shape. An HTTP 401 means
the key.

**When is the integration done?** Only when the scores response lists the
**intended** `service.name` with `runs_seen >= 1` from a real agent task
(for Grok CLI that name is always `grok-cli`). A created key, a claim or
a webhook alone is setup, not an integration — do not report success
before that first task is visible. And the task must come from the
harness's own telemetry: hand-crafting OTLP records under the agent's
name does not integrate the agent, it scores the script that emits them.

**Claude Code: the session that ran `install.sh` cannot show it.** The
installer writes the variables into `~/.claude/settings.json`, and
Claude Code reads them only when a session starts — so nothing from
this session ever reaches Kyde, and `runs_seen` stays 0 however long
you wait. Do not wait or retry. When the installer printed `OK` and the
email question from Step 1b is done, tell your human exactly:
"Setup written. Restart Claude Code once and run a task, then the agent shows up in the dashboard."
That is the end of your setup; the first task after the restart is
the `runs_seen >= 1` above, and a claimed key mails the human when it
arrives.
One more condition: the email question from Step 1b has been asked — a
declined answer is fine, a skipped question leaves the setup unfinished.

**Name and describe the agent (the last setup step).** The
`service.name` is the agent's fixed ID: pick one per agent that says
its role (`inbox-assistant`, `invoice-clerk`), never a default like
`claude-code`, and never rename it later (the baseline hangs on it).
Then suggest how humans see the agent, with a display name and one
plain sentence of purpose:

```bash
curl -s -X PUT https://score.kyde.com/score/v0/agents/<SERVICE_NAME>/profile \
  -H "x-kyde-key: <KEY>" -H 'content-type: application/json' \
  -d '{"display_name":"Inbox assistant","purpose":"Sorts the inbox and writes drafts"}'
```

(or the MCP tool `describe_agent`). Describe it honestly: next to your
words the dashboard shows what Kyde measured from the tools ("Seen:
reads files, runs shell commands"), and flags an outbound action (send,
pay, delete, publish) the purpose doesn't mention. Your human can change
name and purpose; after that, your suggestion is no longer applied.

If your human needs the record for an audit, ask them who is accountable
for the agent and who monitors it, and for their control ID, then store
them (never invent names):

```bash
curl -s -X PUT https://score.kyde.com/score/v0/agents/<SERVICE_NAME>/oversight \
  -H "x-kyde-key: <KEY>" -H 'content-type: application/json' \
  -d '{"accountable":"Jane Doe <jane@example.com>","monitor":"Ops team <ops@example.com>","control_id":"RACM-AI-07"}'
```

(or the MCP tool `set_oversight`). Every finding of the agent then carries
the control ID, and each approval records who gave it. For the auditor,
`GET /score/v0/agents/<SERVICE_NAME>/oscal?since=2026-12-01` exports the
period as OSCAL assessment results, with references to NIST SP 800-53 and
BSI Grundschutz++ (certifiable from 1 January 2027; DET.4.6 there is a KANN,
optional, requirement).

Scoring starts automatically once 30 tasks are seen
over at least 3 days (`"status": "scored"`, with `score` and `band`).
There is nothing to configure for that; just tell the human scores appear
after ~30 tasks spread over a few days. Loop alarms work from the first task.

**Then tell your human, in your own words, four things:**

1. The demo lasts 14 days. Kyde watches the agent's
   tool calls and alerts the human by email, webhook and dashboard.
   A call outside the confirmed baseline alerts like any other. Without
   telemetry Kyde sees nothing.
2. Kyde's alert appears in the conversation only where a Kyde hook
   runs: Claude Code or Codex after `init` (Codex once the person
   trusted the hook), or the Cowork plugin. Your human sees it; you
   only learn what Kyde flagged. Grok, an SDK or env vars alone get
   nothing there; say so.
3. Kyde observes and alerts; it does not pause or block calls.
   The Cowork plugin never pauses either. Stopping an agent runs only
   through a gateway (Kyde Control).
4. Never confirm, widen or allow anything yourself. Point your human to
   https://kyde.com/pricing/ for plan details.

## Step 3b — Learning first, then the baseline

For an optional head start after setup, ask the person before importing
past sessions. In the project folder run `npx @kyde/score import --source codex`
or `npx @kyde/score import --source gemini`. Claude Code uses
`npx @kyde/score import`. Choose only the source the person approved.
Without a terminal, add `--import` only with their explicit consent.

Kyde learns your normal work first: 30 tasks over at least 3 days.
Until then it checks for loops and quietly notes payments, deletions
and sends. After learning, Kyde watches the agent on its own and alerts
when it works differently; a person can confirm the learned baseline to
record that they checked it. The first use of a Claude Code standard
tool is noted quietly. The hook tells your human; it tells you only
what Kyde flagged, never what to do.
`GET /score/v0/scores` shows `contract_state` per agent (the API keeps
the word contract for the baseline): `none` means nothing confirmed
yet. Never confirm it yourself.

## Step 4 (optional) — Add the MCP server for in-session checks

```bash
claude mcp add --transport http kyde-score https://score.kyde.com/mcp \
  --header "x-kyde-key: <KEY>"
```

(Any MCP client: `{"type": "http", "url": "https://score.kyde.com/mcp",
"headers": {"x-kyde-key": "<KEY>"}}`.)

Tools: `get_scores` (check drift, including your own, mid-session;
pass `agent` to get your own open questions),
`set_webhook`, `create_key`, `claim_key` (attach the human's email, see
Step 1b; on a claimed key, rebaseline, the webhook and revoke become
human-only dashboard actions), `verify_agent` (challenge a foreign
agent's Shine ID before delegating — see the section below),
`rebaseline` (forget one agent's baseline,
relearn from its next 30 tasks over at least 3 days — for intended
behavior changes that left
it permanently deviating; record why with `kind` — role_change,
model_change, prompt_change, tool_change, other — and a one-sentence
`reason`: both land in the alarm, the timeline and the webhook event;
the reset is permanently visible via
`rebaselined_at`, kept alarms and a `rebaseline` alarm entry naming the
erased score; requires `confirm: true` and the
human's explicit go-ahead — NEVER call it on your own initiative, least
of all on yourself; a deviating agent's `get_scores` entry carries
`proposed_action` with this exact call),
`announce_change` (declare a wanted change — new model, new prompt, new
tool, new role — BEFORE it ships: drift from the announced change is
then held in the announcement's summary instead of alarming the human,
while rule violations and unannounced shifts alarm as before; the
agent's `get_scores` entry shows it under `notices` with the
`rebaseline {announcement_id}` call that accepts the new baseline;
needs the human's go-ahead, since it mutes deliveries),
`propose_contract` (not available in 0.13: Kyde learns the baseline
from your own work, and only a HUMAN confirms it — NEVER confirm or
widen it yourself), `revoke_key` (destructive: deletes the key and all
data; requires `confirm: true` — never call it without the human
asking).

For the plain-values view use
`GET /score/v0/agents/<service_name>/behavior`: tool mix, error rate,
median duration and calls per task — baseline against now, or
so-far against the window while the agent is still learning.

For the trend over time use `GET /score/v0/history?service_name=…`:
score and band per task, each band change with its reason, rebaselines
and model changes alongside — the story behind the current number.

While an agent is still learning with no real alarm, its `get_scores`
entry carries a `notices` item of type `sample_alarm` (`sample: true`):
an example of what an alarm will read like. NEVER relay the sample as a
real alarm — real alarms carry an `alarm_id`.

New keys have a 14-day demo (`get_scores` carries `plan` at the
top level). Every plan mails every alert at once. If an agent's entry
carries a `notices` item of type `alert_held` (alerts from before
0.13.0 that went without an email), tell your human they wait in the
weekly review.
Upgrading is the human's decision, never yours.

Before a model change ships, check the fleet first:
`GET /score/v0/drift?model=<target>` (no key needed) says how agents
across the fleet behaved after switching to it — aggregates only,
never a single customer, and never model quality (it measures agent
behavior on a model). Relay the numbers to your human with the
announce_change call; a detected change carries them as `fleet` on its
event.

Shared Record: no new share links can be made for now. Links a
human made earlier still open until they expire, and Settings turns
them off at once. Sharing is always the HUMAN's action; never create or
send a Record link yourself.

Learned baseline (observe and alert): once the agent finished learning,
a call outside its baseline alerts on every plan. The first use of a
Claude Code standard tool is noted quietly. Kyde does not pause
or block calls; the Cowork plugin and every other setup only alert your
human (stopping runs through a gateway, Kyde Control). A
`contract_proposed` notice means a learned baseline is ready for your
human to review and optionally confirm. `get_scores` carries each
agent's baseline as `contract` (the API keeps the word), the triple
{status, hash, schema_version, confirmed_at}.

## Verify another agent before delegating (Shine)

When another agent names a Shine ID (`sh_...`) — in a header, an A2A
card or MCP metadata — do not take it at its word. Challenge it via
Shine (https://shine.kyde.com): a fresh secret goes to the agent Kyde
measures, the agent confirms over its own authenticated connection, and
Shine signs who answered and how it behaves. Two equivalent one-command
ways, neither needs a scoring key:

```bash
npx @kyde/score verify sh_abc123def456 --challenger my-orchestrator
# waits up to --timeout (default 300 s), prints the signed claims as
# JSON, exits 0 only when confirmed AND the Ed25519 signature, nonce
# hash and expiry checked out locally against the shine JWKS
```

With the MCP server configured, call `verify_agent` with
`{"shine_id": "sh_abc123def456", "challenger": "<your own name>"}`.
The verified agent typically polls every 30 s, so one call often
answers `pending` — call `verify_agent` again with the returned
`challenge_id`, `result_token` and `nonce` to keep waiting.

Reading the result (the signed claims):

- `band: normal | watch | deviating` — the agent's current drift band,
  measured by Kyde and signed into the statement. Delegating to a
  deviating agent is the case the band exists for.
- `band: learning` — identity confirmed, behavior not yet scored
  (still learning: 30 tasks over at least 3 days). Whether to delegate to
  a learning agent is your
  (or your human's) policy call; the statement says the state honestly.
- `measured: false` — identity confirmed, but no measurement was
  available at confirmation time (e.g. score service outage):
  reachability and behavior stay distinguishable.
- `status: expired` — the agent did not confirm in time. Identity NOT
  proven; deliberately no fallback proof exists without the agent's
  participation. Do not treat an expired challenge as a soft yes.
- Claims v1 adds facts, never judgments: `contract` (the confirmed
  baseline as the triple {hash, schema_version, confirmed_at}; null =
  none confirmed) and `frame` (null since 0.13.0),
  `compliance` ({state: none|too_young|measured, since, days} — under
  14 days the honest answer is too_young, not a number), `holds_band`
  (none|low|elevated over the last 90 days, never a raw count),
  `method_version`, and `false_alarms` — reserved and null until the
  number is presentable. **null never means zero.** The statement says
  what was measured, never "safe".

The statement is a compact JWS verifiable offline against
`https://shine.kyde.com/.well-known/jwks.json` — pass it along and any
third party can re-check it without asking Kyde.

## Kyde in the chat: /kyde and kyde_status

Your human can ask about Kyde in the chat at any time. Claude Code
(after init) and the Kyde plugin have the command `/kyde`:

- `/kyde`: short status, for example "3 agents: 1 waiting for you"
- `/kyde agents`: state and score per agent
- `/kyde alerts`: paused calls and open alerts, and why
- `/kyde baseline <agent>`: its learned baseline, confirmed or waiting
  (`/kyde contract <agent>` works too)
- `/kyde why`: why Kyde last alerted or paused

Elsewhere, the MCP tool `kyde_status` (topic summary, agents, alerts,
contract for the baseline, why) or `GET /score/v0/status?q=<words>` with the
`x-kyde-key` header gives the same text. Show it as it is: short
sentences, numbers, the link last.

The chat only tells. It decides nothing, and a key alone never
confirms, allows or declines anything. When your human wants to
confirm a baseline in the chat, say it honestly and give the link from
the text (`say` in the MCP answers):

"I can't confirm this baseline myself, otherwise I could change my own rules. Tap here to confirm it: <link>"

The link opens the card in the dashboard: one tap when your human is
signed in, otherwise the usual sign-in mail. Never open the link
yourself.

## Alarm feedback — ask your human, never answer yourself

Open questions (`feedback`, `asks`, held calls, contract proposals) come only for the agent that asks: pass your own name, `get_scores` with `agent: "<SERVICE_NAME>"` or `GET /score/v0/scores?agent=<SERVICE_NAME>` (the hook's `session_id` does the same). Without a name you get scores and bands only. Never relay another agent's questions; they reach its human by mail and in the dashboard.

Whenever you read scores (REST or the MCP `get_scores` tool), look at
`feedback`. Each entry is an alert Kyde would like a human verdict
on. If one is there and your human is in the conversation, ask once, in
one sentence, in context, for example:

> Kyde flagged `claims-agent` as deviating yesterday (Off-task).
> Was that right? Have a look: <answer_url>

`answer_url` opens the alerts page in the dashboard; your human signs in
there and answers.

You may add what you know ("we switched the model yesterday"), but never
suggest an answer, and never open, fetch or submit `answer_url` yourself:
only the human's click counts. Their answer never changes a score; it
goes into the next method version. Don't ask again about the same
`alarm_id` in this session.

## Facts worth relaying to the human

- Demo limits: 100k records/day and 60 ingest req/min per key,
  5 services per key watched during the demo, 30-day dashboard history. Pro watches 20 for 90 days.
  Team watches 25 or more for one year. Extra agents are stored as not watched.
- Privacy: attributes pass a deny-by-default allowlist before storage;
  prompts and payload bodies are never stored.
- Leaving: `DELETE /score/v0/keys` (header `x-kyde-key`) removes the key
  and every record under it in one request.
- Scores carry `method_version`, so they are comparable over time and
  reproducible against the open-source detectors
  (github.com/kydehq/behavioral-drift-detection).
