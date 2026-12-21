#!/usr/bin/env python3
"""Kyde Score hook for Claude Code (KYDE-421).

One file, two hook events, told apart by hook_event_name on stdin:

- PostToolUse (default): after a tool call, when the score service says
  watch/deviating or a loop alarm is on record, put one line into the
  agent's context. Warn, don't block.
- PreToolUse: does nothing by default (KYDE_BLOCK=off). Kyde Score warns
  only; pause and block are not part of the service yet (Terms 1.1,
  D-054: waitlist until they open). The code paths stay for internal
  testing: KYDE_BLOCK=ask hands a call on a deviating band or loop alarm
  to the human, KYDE_BLOCK=deny denies every call while the state lasts.
  The watch band never blocks: warn-territory, not stop-territory.

Rules:
- never slow the agent down: at most one API call per THROTTLE_S across
  both events, 3 s network timeout, and any failure exits silently
  (exit 0, no output).
- warn once per new state and agent on this machine, never on a timer
  (spec §1.5); deny repeats on every call, because containment
  that lets every second call through is none. State lives in
  ~/.cache/kyde/ per agent name.

Installed by install.sh (score.kyde.com/install.sh); the key and
endpoint come from the same environment the OTel exporter uses — and,
when the environment is bare, from the env blocks of Claude Code's
settings files, merged as Claude Code merges them: ~/.claude/settings.json,
then the project's .claude/settings.json, then .claude/settings.local.json
(KYDE-435, t39 17.12.): Claude Code reads them for its own telemetry but
passes no OTEL variables on to hook processes, so a settings-only or
per-project setup would otherwise export fine while the hook stays
silent or reports elsewhere. CLAUDE_CONFIG_DIR relocates the user's
file, as it does for Claude Code itself.
Which agent: Claude Code does not pass OTEL_SERVICE_NAME to hook
processes either. The hook sends the session_id from its stdin and the
service answers with the agent whose calls carry that session.id
(session_service_name) — the one positive source of who this session
is. A score or contract is only ever attributed to that agent. Until
the session's first call has been attributed the hook stays silent
rather than guess: it never plays another named agent's score (the old
code fell back to OTEL_SERVICE_NAME, then the literal 'claude-code', and
so warned unrelated sessions with a stale 'claude-code' score, KYDE-518).
A score whose last run is older than STALE_SCORE_S is likewise not this
session's behaviour and is not shown. The name-keyed fallback remains
only when there is no session id at all. State lives per session.
Recipient check (PreToolUse, 14.11.2026): the recipient fields of the
call's tool_input (iban, to/cc/bcc/recipient/email/payee/destination,
account*, merchant*, customer, plus the amount as an order of magnitude)
are hashed HERE as SHA256(salt|value) — the collector's convention — and
only the hashes go to POST /score/v0/entities, from a forked child so
the call never waits. The salt is KYDE_SALT (env or settings env), else
a random one kept in ~/.config/kyde/salt; it never leaves the machine,
cleartext never leaves the machine. Kyde Score then warns when a
recipient falls outside the agent's learned contract.
Hold mode (P4, 21.11.2026): on the PAID plan, once a human CONFIRMED the
agent's declared contract, PreToolUse decides locally against it — the
contract arrives as salted hashes, this machine holds the salt, so the
decision needs no network call and no cleartext leaves (D-064). A call
outside the baseline is denied with a one-sentence reason and reported
to POST /score/v0/holds (forked, never waits); the human approves by
mail or dashboard, an approved hold admits the exact case until it
expires, approve-and-extend lands in the next contract version. Free
plan and unconfirmed contracts: behavior exactly as before — the
default switch to holding arms only with the confirmed contract
(ADR-003 §5). max_per_run is counted server-side, not here. Failure
rules: fetching the contract fails open (hold mode simply never arms),
but once a call is judged outside the baseline it STAYS held even when
the approval lookup fails — holding is the paid guarantee, and the
agent can retry. KYDE_HOLD=off is the kill switch.
Test seams: KYDE_HOOK_SCORES_FILE and KYDE_HOOK_CONTRACT_FILE read
JSON from files, KYDE_HOOK_HOLDS_FILE captures the hold report —
used by the service's test suite.
"""

import calendar
import glob
import hashlib
import json
import math
import re
import secrets
import shlex
import os
import sys
import time
import urllib.parse
import urllib.error
import urllib.request

# D-142: hook release sent via x-kyde-hook-version (and entities payload)
HOOK_VERSION = "0.13.0"

# spec §1.5.1 (16.12.): at a task's end the Stop hook waits at most this
# long for the service to have the session's calls, never longer
STOP_WAIT_S = float(os.environ.get("KYDE_STOP_WAIT_S") or 3.0)
STOP_POLL_S = 0.25
SAY_MAX = 3          # spec §1.5.9: at most three lines, then '+n more'
THROTTLE_S = 30.0   # at most one scores call per agent per this window
# Until the service names this session's agent, the hook asks on every
# call, at most this many times (framework test 14.12.2026: the first
# OTel record lands seconds after the first call, so a 30 s wait left
# the session unattributed and nothing was ever held)
UNCONFIRMED_ASKS = 20
# spec §1.5.3 (16.12.): no timer repeats an old message any more
KEEP_S = 7 * 86400  # per-session state files older than this are removed
STALE_SCORE_S = 86400  # a score whose last run is older than this is not
                       # about this session's behaviour (KYDE-518)


_PROJECT = None  # the project folder of this call (main sets it)


def _settings_files():
    """Claude Code's settings files, weakest first: the user's, then the
    project's .claude/settings.json, then .claude/settings.local.json.
    The project is CLAUDE_PROJECT_DIR (Claude Code passes it to hooks;
    it is where Claude Code read its project settings), else the cwd
    from the hook's input."""
    base = (os.environ.get("CLAUDE_CONFIG_DIR")
            or os.path.expanduser("~/.claude"))
    files = [os.path.join(base, "settings.json")]
    project = os.environ.get("CLAUDE_PROJECT_DIR") or _PROJECT
    if project:
        files += [os.path.join(project, ".claude", "settings.json"),
                  os.path.join(project, ".claude", "settings.local.json")]
    return files


def _settings_env():
    """The env block Claude Code would use, merged like Claude Code does
    (t39 17.12., kyde-lab): it passes no OTEL variables to hooks, so a
    per-project setup must reach the hook from the project's files, or
    the hook sends to another address and key than the telemetry."""
    if CODEX or GOOGLE:
        return {}  # D-121: Codex reads [otel] in its own config.toml
    env = {}
    for path in _settings_files():
        try:
            with open(path) as fh:
                block = json.load(fh).get("env") or {}
            env.update({k: str(v) for k, v in block.items()})
        except Exception:
            continue
    return env


def _from_headers(headers):
    for part in (headers or "").split(","):
        part = part.strip()
        if part.startswith("x-kyde-key="):
            return part[len("x-kyde-key="):]
    return None


def _key():
    key = (_from_headers(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"))
           or os.environ.get("KYDE_KEY"))
    if not key:
        env = _settings_env()
        key = (_from_headers(env.get("OTEL_EXPORTER_OTLP_HEADERS"))
               or env.get("KYDE_KEY"))
    return key or None


def _endpoint():
    return (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or _settings_env().get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or "https://score.kyde.com")


def _launch_name():
    """The agent name this process was started with, or None. Unlike the
    fallback, never the settings file and never the literal default."""
    return ((os.environ.get("KYDE_AGENT") or "").strip()
            or (os.environ.get("OTEL_SERVICE_NAME") or "").strip() or None)


def _resource_name(attrs):
    """service.name out of an OTEL_RESOURCE_ATTRIBUTES string."""
    for part in (attrs or "").split(","):
        k, _, v = part.partition("=")
        if k.strip() == "service.name" and v.strip():
            return v.strip()
    return None


def _local_name(cwd=None):
    """t4r round 2 (15.12.): the agent's name from this machine alone, for
    a session the service has not attributed yet. Claude Code passes no
    OTEL_SERVICE_NAME to the hook, so the settings env counts too, then
    the literal default Claude Code exports under. With a project folder
    and a known child '<name>/<project>' the caller takes the child."""
    env = _settings_env()
    return ((os.environ.get("KYDE_AGENT") or "").strip()
            or (os.environ.get("OTEL_SERVICE_NAME") or "").strip()
            or _resource_name(os.environ.get("OTEL_RESOURCE_ATTRIBUTES"))
            or (env.get("OTEL_SERVICE_NAME") or "").strip()
            or _resource_name(env.get("OTEL_RESOURCE_ATTRIBUTES"))
            # the name the installer found (t4r round 3), never above a
            # name set at launch
            or (os.environ.get("KYDE_DEFAULT_AGENT") or "").strip()
            or (env.get("KYDE_DEFAULT_AGENT") or "").strip()
            or "claude-code")


def _local_agent(scores, cwd=None):
    """(name, agent row or None) for an unattributed session: the agent
    the service expects it to be (session_agent_expected), else the
    project child when the service already knows it, else the name."""
    exp = (scores.get("session_agent_expected") or {}).get("name")
    if exp:
        return exp, pick_agent(scores, exp)
    launch = _launch_name()
    if launch:
        # the name this process was started with: Claude Code exports the
        # session under it, so its contract applies (as before)
        return launch, pick_agent(scores, launch)
    # settings file or the literal default: a name for the red line and
    # the hold report only, never another agent's contract (KYDE-518)
    base = _local_name(cwd)
    proj = project_name(cwd) if cwd else None
    return base, None


def _fallback_name():
    return (os.environ.get("OTEL_SERVICE_NAME")
            or _settings_env().get("OTEL_SERVICE_NAME")
            or "claude-code")


def _safe(session_id):
    """A session id fit for a file name and a query string."""
    return "".join(c for c in str(session_id or "")
                   if c.isalnum() or c in "-_")[:80]


def _scores(endpoint, key, session_id="", agent="", local="", project=""):
    """With a session id the service names this session's agent itself;
    without one the launch name says whose open questions to send. The
    service sends open questions only for that one agent (Joerg 13.12.)."""
    path = os.environ.get("KYDE_HOOK_SCORES_FILE")
    if path:
        with open(path) as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("_http_error"):
            # tests: the service answered with this status
            raise urllib.error.HTTPError(path, int(data["_http_error"]),
                                         "test", {}, None)
        return data
    url = endpoint.rstrip("/") + "/score/v0/scores"
    # hook=2: this hook never reads what the person types, so the
    # service may send it the open questions (older ones get none)
    # scope=self (fleet load, t39 16.12.): only this session's agent, so
    # the read stays small however many agents share the key
    query = ({"session_id": session_id, "hook": "2", "scope": "self"}
             if session_id else ({"agent": agent} if agent else {}))
    if session_id and local:
        # the name from this machine and the folder's name, so the
        # service can say which agent an unattributed session will be
        query["local"] = local
        if GOOGLE:
            # Until the first call arrives, ask only about this exact launch name.
            query["agent"] = local + ("/" + project if project else "")
        if project:
            query["project"] = project
    if query:
        url += "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(
        url, headers={"x-kyde-key": key, "x-kyde-hook-version": HOOK_VERSION})
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.load(resp)


def pick_agent(scores, name):
    if not name:
        return None
    for a in scores.get("agents", []):
        if a.get("service_name") == name:
            return a
    return None


def _stale(agent, now):
    """True when the agent's last run is older than STALE_SCORE_S. Such a
    score describes some earlier day, not this session, so it must not be
    played as 'pause and check' (KYDE-518). Unknown recency is not stale."""
    ts = agent.get("last_seen_at") if agent else None
    if not ts:
        return False
    try:
        t = calendar.timegm(time.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return False
    return (now - t) > STALE_SCORE_S


def snapshot(agent):
    """The few fields both events decide on, cache-friendly."""
    if agent is None:
        return {"band": None, "score": None, "alarms_total": 0,
                "loop_calls": 0, "loop_n": 0, "loop_entries": []}
    entries = []
    for a in agent.get("alarms") or []:
        if a.get("channel") == "loop":
            rid = a.get("run_id") or ""
            rec = a.get("record_id")
            aid = a.get("id")
            lid = (f"{rid}:{rec}" if rec is not None else
                   (f"{rid}:{aid}" if aid is not None else
                    (f"{rid}:{a.get('tool_name') or ''}" if rid else "")))
            entries.append([lid, int(a.get("duplicate_calls") or 0)])
    return {"band": agent.get("band"), "score": agent.get("score"),
            "alarms_total": agent.get("alarms_total", 0),
            "loop_calls": max((c for _, c in entries), default=0),
            "loop_n": len(entries),
            "loop_entries": entries}


_LOOK = {"watch": "worth a look", "deviating": "needs a look"}


def _flagged(snap):
    """What Kyde flagged, in words, or [] while everything is normal."""
    parts = []
    if snap.get("band") in _LOOK:
        parts.append(f"score {snap.get('score')} of 100, "
                     + _LOOK[snap["band"]])
    if snap.get("loop_calls"):
        parts.append(f"loop: {snap['loop_calls']} identical calls in a row")
    return parts


def message(snap, name=None, link=None):
    """D-094, spec §1.4: the warning for the person (systemMessage), or
    None while everything is normal."""
    parts = _flagged(snap)
    if not parts:
        return None
    return ("Kyde: " + (name or "this agent") + " departs from its "
            "baseline (" + "; ".join(parts) + "). Have a look: "
            + (link or "https://score.kyde.com/dashboard"))


def fact(snap, name=None):
    """D-094, spec §1.4: what the agent learns, the fact only, never an
    instruction from Kyde's data (additionalContext)."""
    parts = _flagged(snap)
    if not parts:
        return None
    return ("Kyde flagged a deviation for " + (name or "this agent")
            + " (" + "; ".join(parts) + "). Your human decides in the "
            "dashboard.")


def dangerous(snap):
    """Deviating band or a live loop alarm — the block-worthy states."""
    return snap.get("band") == "deviating" or bool(snap.get("loop_calls"))


# key in tool_input (lowercased, non-letters dropped) -> entity class
_RECIPIENT = {"iban": "iban", "to": "recipient", "cc": "recipient",
              "bcc": "recipient", "recipient": "recipient",
              "recipients": "recipient", "email": "recipient",
              "payee": "recipient", "destination": "recipient",
              "customer": "customer", "customerid": "customer",
              "participants": "recipient", "attendees": "recipient",
              "invitees": "recipient"}
_PREFIX = (("account", "account"), ("merchant", "merchant"),
           ("iban", "iban"), ("recipient", "recipient"))
_AMOUNT = ("amount", "amountcents")
# "to"/"cc"/"bcc" also mean date ranges and diffs: only an address counts
# so do invitation lists and "*_email" fields (user_email, contact_email)
_ADDRESS_ONLY = ("to", "cc", "bcc", "participants", "attendees", "invitees")
# who a search filters by is no recipient
_NOT_SENT_TO = ("from", "sender", "replyto", "author")
_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+|\+\d[\d \-]{6,}")


def _class_of(key):
    k = re.sub(r"[^a-z]", "", str(key).lower())
    if k in _RECIPIENT:
        return _RECIPIENT[k]
    if k in _AMOUNT:
        return "amount"
    for p, c in _PREFIX:
        if k.startswith(p):
            return c
    if k.endswith("email") and not k.startswith(_NOT_SENT_TO):
        return "recipient"
    return None


def _leaves(value):
    if isinstance(value, (list, tuple)):
        for v in value:
            yield from _leaves(v)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        yield value


def recipients(tool_input, depth=0):
    """{class: [cleartext]} from a tool_input — stays on this machine."""
    out = {}
    if depth > 6 or not isinstance(tool_input, dict):
        return out
    for key, value in tool_input.items():
        if isinstance(value, dict):
            for c, vs in recipients(value, depth + 1).items():
                out.setdefault(c, []).extend(vs)
            continue
        cls = _class_of(key)
        plain = re.sub(r"[^a-z]", "", str(key).lower())
        if cls is None:
            if isinstance(value, list):
                for v in value:
                    for c, vs in recipients(v, depth + 1).items():
                        out.setdefault(c, []).extend(vs)
            continue
        for item in (value if isinstance(value, list) else []):
            if isinstance(item, dict):  # "to": [{"email": ...}]
                for c, vs in recipients(item, depth + 1).items():
                    out.setdefault(c, []).extend(vs)
        for v in _leaves(value):
            if cls == "amount":
                try:
                    n = abs(float(v))
                except (TypeError, ValueError):
                    continue
                v = "0" if n < 1 else f"1e{int(math.log10(n))}"
            else:
                v = str(v).strip()
                if ((plain in _ADDRESS_ONLY or plain.endswith("email"))
                        and not _ADDRESS.fullmatch(v)):
                    continue
                if "@" in v:
                    v = v.lower()
                if not v:
                    continue
            out.setdefault(cls, []).append(str(v))
    return out


def _salt():
    salt = os.environ.get("KYDE_SALT") or _settings_env().get("KYDE_SALT")
    if salt:
        return salt
    path = os.path.join(os.environ.get("XDG_CONFIG_HOME")
                        or os.path.expanduser("~/.config"), "kyde", "salt")
    try:
        with open(path) as fh:
            salt = fh.read().strip()
    except OSError:
        salt = ""
    if not salt:
        salt = secrets.token_hex(32)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(salt)
    return salt


def entity_hashes(tool_input, salt):
    """{class: [sha256 hex]} — what leaves the machine."""
    return {c: sorted({hashlib.sha256(f"{salt}|{v}".encode()).hexdigest()
                       for v in vs})[:10]
            for c, vs in recipients(tool_input).items() if vs}


def raw_amounts(tool_input, depth=0):
    """Raw numeric amounts from a tool_input, in currency units
    (amountcents / 100). Only the local amount_max check reads these;
    what leaves the machine stays the salted magnitude hash (D-064)."""
    out = []
    if depth > 6 or not isinstance(tool_input, dict):
        return out
    for key, value in tool_input.items():
        if isinstance(value, dict):
            out.extend(raw_amounts(value, depth + 1))
            continue
        k = re.sub(r"[^a-z]", "", str(key).lower())
        if k not in _AMOUNT:
            if isinstance(value, list):
                for v in value:
                    out.extend(raw_amounts(v, depth + 1))
            continue
        for v in _leaves(value):
            try:
                n = abs(float(v))
            except (TypeError, ValueError):
                continue
            out.append(n / 100 if k == "amountcents" else n)
    return out


# Input fields that never change what a call does. Claude writes a new
# description for every Bash call, so hashing it made five identical
# `cat notes.md` five different calls (t4r re-check 14.12.2026).
DIGEST_SKIP = frozenset({"description", "timeout", "run_in_background"})


def args_digest(tool_name, tool_input, salt):
    """kyde.args.digest for the loop alarm: two calls with the same tool
    and the same effect get the same digest. Only the fields that decide
    the effect count (DIGEST_SKIP leaves out the rest). Salted on this
    machine like the recipients, so the input never leaves it and can't
    be looked up (framework test 14.12.2026: without it no loop ever
    alarmed)."""
    if isinstance(tool_input, dict):
        tool_input = {k: v for k, v in tool_input.items()
                      if k not in DIGEST_SKIP}
    try:
        raw = json.dumps(tool_input, sort_keys=True, default=str)
    except Exception:
        raw = repr(tool_input)
    return hashlib.sha256(
        f"{salt}|{tool_name}|{raw}".encode()).hexdigest()


# --- reading commands (Joerg rule 18): a copy of src/score/commands.py,
# pinned to it by tests/test_commands.py. Only the class leaves the
# machine, never the command.

SHELL_TOOLS = frozenset({"Bash", "exec_command", "shell",
                         "run_shell_command", "run_command"})

READ_COMMANDS = frozenset({"ls", "cat", "head", "tail", "wc", "grep", "rg",
                           "find", "pwd", "stat", "file", "which", "echo",
                           "git"})
GIT_READ = frozenset({"status", "log", "diff", "show"})
_SEPARATORS = frozenset({";", "&&", "||", "|"})
# arguments that make a reading command write or run something
_FIND_BAD = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir",
                       "-fprint", "-fprint0", "-fprintf", "-fls"})
_RAW_BAD = ("\n", "\r", "`", "$(", "<(", ">(")


def _segment_reads(words):
    if not words or words[0] not in READ_COMMANDS:
        return False
    cmd, args = words[0], words[1:]
    if cmd == "find" and any(a in _FIND_BAD for a in args):
        return False
    if cmd == "rg" and any(a == "--pre" or a.startswith("--pre=")
                           for a in args):
        return False  # --pre runs a program on every file
    if cmd == "file" and any(a == "-C" for a in args):
        return False  # -C writes a compiled magic file
    if cmd == "git":
        if not args or args[0] not in GIT_READ:
            return False
        if any(a.startswith("--output") or a.startswith("--ext-diff")
               for a in args):
            return False
    return True


def _strip_comments(command):
    """Drop POSIX shell comments (# at word start outside quotes/escapes)."""
    out, ctx = [], []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        top = ctx[-1] if ctx else None
        if top == "'":
            out.append(ch)
            if ch == "'":
                ctx.pop()
            i += 1
        elif top == '"':
            if ch == "\\" and i + 1 < n:
                out.append(command[i:i + 2])
                i += 2
            elif ch == '"':
                out.append(ch)
                ctx.pop()
                i += 1
            elif ch == "$" and i + 1 < n and command[i + 1] == "(":
                out.append("$(")
                ctx.append("$(")
                i += 2
            else:
                out.append(ch)
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                out.append(command[i:i + 2])
                i += 2
            elif ch == "'":
                out.append(ch)
                ctx.append("'")
                i += 1
            elif ch == '"':
                out.append(ch)
                ctx.append('"')
                i += 1
            elif ch == "$" and i + 1 < n and command[i + 1] == "(":
                out.append("$(")
                ctx.append("$(")
                i += 2
            elif ch == ")" and top == "$(":
                out.append(ch)
                ctx.pop()
                i += 1
            elif ch == "#" and (i == 0 or command[i - 1] in " \t\r\n;|&()"):
                while i < n and command[i] != "\n":
                    i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def classify_command(command):
    """"read" when every part of the command only reads, else "other"."""
    if not isinstance(command, str) or not command.strip():
        return "other"
    if any(b in command for b in _RAW_BAD):
        return "other"
    try:
        lex = shlex.shlex(_strip_comments(command), posix=True,
                          punctuation_chars=True)
        lex.commenters = ""
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return "other"
    segment = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _SEPARATORS:
            if not _segment_reads(segment):
                return "other"
            segment = []
        elif tok in (">", ">>"):
            # only throwing output away is reading
            if i + 1 >= len(tokens) or tokens[i + 1] != "/dev/null":
                return "other"
            i += 1
        elif tok == ">&":
            if i + 1 >= len(tokens) or tokens[i + 1] not in ("1", "2"):
                return "other"
            i += 1
        elif tok == "<":
            if i + 1 >= len(tokens):
                return "other"
            i += 1  # reading a file in
        elif tok and set(tok) <= set("();<>|&"):
            return "other"  # any other operator: background, subshell
        else:
            segment.append(tok)
        i += 1
    return "read" if _segment_reads(segment) else "other"


# The red line for shell commands (t39 15.12., two-step model): a few
# command shapes that delete or send out count like a tool that does.
# Ordinary writing (commit, install, build) does not: that would alert
# in every coding session. A fixed list, like the read list above.
_SQL_DELETE = re.compile(r"\b(drop\s+(table|database|schema)|delete\s+from"
                         r"|truncate\s+table)\b", re.IGNORECASE)
_CURL_SEND = ("-d", "--data", "--data-raw", "--data-binary",
              "--data-urlencode", "-F", "--form", "-T", "--upload-file",
              "--json")
_SEND_METHODS = ("POST", "PUT", "PATCH", "DELETE")
_MAILERS = frozenset({"mail", "mailx", "sendmail", "mutt"})
_GH_SEND = frozenset({"create", "comment", "merge", "close", "edit",
                      "delete", "review"})


def _words_of(command, depth=0):
    # 0.13.1 (16.12.): a newline outside quotes ends a command like ';'
    # (it read as a space: 'echo x<newline>rm -rf b' was no delete); a
    # backslash before it continues the line
    command = _strip_comments(str(command).replace("\\\n", " "))
    try:
        lex = shlex.shlex(command, posix=True,
                          punctuation_chars="();<>|&\n")
        lex.commenters = ""
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = command.split()
    segs, cur = [], []
    skip = False
    for tok in tokens:
        if skip:
            skip = False  # the redirect's target: a file, never a word
            continue
        if tok and set(tok) <= set("<>&") and set(tok) & set("<>"):
            # lab 15.12.: in 'git push 2>&1' the '2' read as a foreign
            # remote (1,888 calls). A redirect stays in its segment; the
            # file descriptor before it and the target after it go
            if cur and cur[-1].isdigit():
                cur.pop()
            skip = True
            continue
        if tok and set(tok) <= set("();<>|&\n"):
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    out = []
    for words in segs:
        words = _without_prefix(words)
        script = _shell_script(words)
        if script is not None and depth < 5:
            # t4r/t39 17.12.: bash -c '...', /bin/zsh -lc '...' (Codex),
            # nested too: the commands inside are what runs
            out.extend(_words_of(script, depth + 1))
        elif words:
            out.append(words)
    return out


_SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do",
                             "while", "until", "{", "!"})
_PREFIXES = ("sudo", "env", "nohup", "time", "command", "exec", "xargs")
# options of prefixes that take the next word as their value
_PREFIX_ARGS = {
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U",
             "-T", "-R"},
    "env": {"-u", "-C", "-S", "-P"},
    "exec": {"-a"},
    "xargs": {"-I", "-J", "-L", "-n", "-P", "-s", "-E", "-d", "-a",
              "-R", "-S", "--max-args", "--max-lines", "--max-procs",
              "--max-chars", "--delimiter", "--arg-file",
              "--process-slot-var"},
}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})


def _without_prefix(words):
    """VAR=1, sudo -u root, env -i, xargs, compound keywords: the command comes after."""
    while words:
        w = words[0]
        base = w.rsplit("/", 1)[-1]
        if w in _SHELL_KEYWORDS:
            words = words[1:]
        elif "=" in w and not w.startswith("-"):
            words = words[1:]
        elif base in _PREFIXES:
            val_opts = _PREFIX_ARGS.get(base, ())
            words = words[1:]
            while words and words[0].startswith("-"):
                flag, words = words[0], words[1:]
                if flag == "--":
                    break
                if flag in val_opts and words:
                    words = words[1:]
        else:
            break
    return words


def _shell_script(words):
    """The script of '<shell> [-flags] -c <script>', else None."""
    if not words or os.path.basename(words[0]) not in _SHELLS:
        return None
    for i, w in enumerate(words[1:], 1):
        if not w.startswith("-") or w == "--":
            return None
        if "c" in w[1:] and not w.startswith("--"):
            return words[i + 1] if i + 1 < len(words) else None
    return None


_TEMP = ("/tmp/", "/private/tmp/", "/var/tmp/", "/var/folders/",
         "$TMPDIR/", "${TMPDIR}/")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]", "0.0.0.0")


def _temp_path(path):
    """A path in the machine's temp folder, without '..'."""
    return path.startswith(_TEMP) and ".." not in path.split("/")


def _local_only(args):
    """curl to this machine only (lab 15.12.: POST to localhost)."""
    urls = [a for a in args if not a.startswith("-") and (
        "://" in a or a.startswith(_LOCAL_HOSTS))]
    if not urls:
        return False
    for u in urls:
        host = u.split("://", 1)[-1].split("/", 1)[0].rsplit("@", 1)[-1]
        host = host.rsplit(":", 1)[0] if not host.startswith("[") else \
            host.split("]", 1)[0] + "]"
        if host.lower() not in _LOCAL_HOSTS:
            return False
    return True


def _force_push(args):
    """--force, -f (also in -fu), --force-with-lease, --force-if-includes
    or a +refspec: the push may overwrite the remote's history."""
    for a in args[1:]:
        if a.startswith("--force") or a == "--mirror":
            return True
        if a.startswith("-") and not a.startswith("--") and "f" in a[1:]:
            return True
        if a.startswith("+") and len(a) > 1:
            return True
    return False


# git's own options before the subcommand; these take a value
_GIT_VALUE_OPTS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace",
                   "--config-env", "--super-prefix", "--exec-path")


def _git_args(args):
    """t4r round 5 (BUG 7): 'git -C dir push x main' read as 'other'.
    Skip git's global options (-C, -c, --git-dir, --work-tree, -P,
    --no-pager, ...) so the subcommand comes first."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a in _GIT_VALUE_OPTS and a != "--exec-path":
            i += 2  # '-C dir', '--git-dir path'
        else:
            i += 1  # '-P', '--no-pager', '--git-dir=path', '-cfoo=1'
    return args[i:]


def _lease_only(args):
    """Every force in the push is --force-with-lease (or
    --force-if-includes): no -f, --force, --mirror or +refspec."""
    saw = False
    for a in args[1:]:
        if a.startswith(("--force-with-lease", "--force-if-includes")):
            saw = True
        elif a.startswith("--force") or a == "--mirror" or (
                a.startswith("-") and not a.startswith("--") and "f" in a[1:]
        ) or (a.startswith("+") and len(a) > 1):
            return False
    return saw


def _own_push(args, own):
    """t39 15.12. (lab: 81 % of the asks were git push): a push to the
    repo's own remote (origin, or the current branch's upstream) is not
    "send"; a push to another remote or a URL is. Decided on the
    machine; only the class leaves it."""
    pos = [a for a in args[1:] if not a.startswith("-")]
    if any(a.startswith("--repo") for a in args[1:]):
        return False
    return not pos or pos[0] in own


def _gh_own_repo(args):
    """t39 15.12.: gh pr/issue/release against the current repo is like a
    push to its own remote; with --repo/-R it may be someone else's."""
    return args[0] in ("pr", "issue", "release") and not any(
        a in ("-R", "--repo") or a.startswith(("--repo=", "-R"))
        for a in args[1:])


# 0.13.1 (spec §2.1, D-095 acceptance, lab 16.12.): deleting outside the
# project is its own class. Decided on the machine from the working
# folder and the project root; only the class leaves it, never a path.
CLASSES = ("read", "other", "delete", "delete:outside", "send")
_HOME = ("~", "$HOME", "${HOME}")


def _place(path, cwd, root):
    """'temp', 'inside', 'outside', or None when it can't be told (no
    project known, a variable, a cd to an unknown folder)."""
    if _temp_path(path):
        return "temp"
    if not root:
        return None
    if path == "~" or path.startswith(tuple(h + "/" for h in _HOME)) \
            or path in _HOME:
        return "outside"
    if "$" in path or "`" in path:
        return None
    if not path.startswith("/"):
        if cwd == "~":
            return "outside"  # after 'cd ~'
        if not cwd or not cwd.startswith("/"):
            return None
        path = cwd.rstrip("/") + "/" + path
    norm = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if norm:
                norm.pop()
            continue
        norm.append(part)
    full = "/" + "/".join(norm)
    if _temp_path(full + "/"):
        return "temp"
    base = "/" + "/".join(p for p in root.split("/") if p)
    if full == base or full.startswith(base.rstrip("/") + "/"):
        return "inside"
    return "outside"


def _cd(words, cwd):
    """The folder after a 'cd' segment: '~' for home, None if unknown."""
    if len(words) < 2 or words[1] in _HOME:
        return "~"
    t = words[1]
    if t.startswith(tuple(h + "/" for h in _HOME)):
        return "~"
    if "$" in t or "`" in t or t == "-":
        return None
    if t.startswith("/"):
        return t
    if cwd == "~":
        return "~"
    return (cwd.rstrip("/") + "/" + t) if cwd and cwd.startswith("/") \
        else None


def _delete_where(targets, where):
    """None (scratch), 'delete' or 'delete:outside' for these targets."""
    places = [where(t) for t in targets] if where else []
    if targets and places and all(p == "temp" for p in places):
        return None
    return "delete:outside" if "outside" in places else "delete"


def _segment_danger(words, own=("origin",), ignored=None, where=None):
    cmd, args = words[0].rsplit("/", 1)[-1], words[1:]
    flags = [a for a in args if a.startswith("-")]
    if cmd == "rm" and any(a in ("--recursive",) or (
            not a.startswith("--") and set(a[1:]) & {"r", "R"})
            for a in flags):
        # t39 15.12.: build output the project ignores (node_modules,
        # dist) is not a delete; `ignored` asks git on the machine
        targets = [a for a in args if not a.startswith("-")]
        if ignored and targets and all(
                (where is None or where(t) == "inside") and ignored(t)
                for t in targets):
            return None
        if targets and all(_temp_path(t) for t in targets):
            return None  # lab 15.12.: a temp folder is scratch
        return _delete_where(targets, where)
    if cmd == "find" and "-delete" in args:
        start = []
        for a in args:
            if a.startswith(("-", "(", "!")):
                break
            start.append(a)
        return _delete_where(start or ["."], where)
    if cmd == "git":
        args = _git_args(args)
    if cmd == "git" and args:
        sub = args[0]
        if sub == "reset" and "--hard" in args:
            return "delete"
        if sub == "clean":
            return "delete"
        if sub == "push":
            if _force_push(args):
                # t39 15.12. (lab: 1,031 force pushes went through):
                # overwriting history is a delete, to any remote. Only
                # --force-with-lease to the own remote is not (t39: the
                # safe force; it fails if someone else pushed)
                if _lease_only(args) and _own_push(args, own):
                    return None
                return "delete"
            return None if _own_push(args, own) else "send"
    if cmd in ("scp", "sftp"):
        return "send"
    if cmd == "rsync" and any(":" in a and not a.startswith("-")
                              for a in args):
        return "send"
    if cmd == "curl" and not _local_only(args):
        if any(a in _CURL_SEND or a.split("=", 1)[0] in _CURL_SEND
               for a in args):
            return "send"
        for i, a in enumerate(args):
            if a in ("-X", "--request") and i + 1 < len(args) \
                    and args[i + 1].upper() in _SEND_METHODS:
                return "send"
            if a.startswith("-X") and a[2:].upper() in _SEND_METHODS:
                return "send"
    if cmd == "wget" and any(a.startswith(("--post-data", "--post-file",
                                           "--method=P", "--method=p"))
                             for a in args):
        return "send"
    if cmd in _MAILERS:
        return "send"
    if cmd == "gh" and len(args) >= 2 and args[1] in _GH_SEND \
            and not _gh_own_repo(args):
        return "send"
    if (cmd in ("npm", "pnpm", "yarn", "cargo", "gem") and args
            and args[0] == "publish") or (cmd == "twine" and args
                                          and args[0] == "upload") \
            or (cmd == "docker" and args and args[0] == "push"):
        return "send"
    return None


def danger_class(command, own=("origin",), ignored=None, cwd=None,
                 root=None):
    """"delete:outside", "delete" or "send" when a part of the command
    deletes or sends out (the red line), else None. Deleting outside the
    project wins, then deleting, then sending. `cwd` and `root` (the
    session's folder and its project) tell inside from outside; without
    them every delete is a plain "delete"."""
    if not isinstance(command, str) or not command.strip():
        return None
    rank = {"delete:outside": 3, "delete": 2, "send": 1}
    found = "delete" if _SQL_DELETE.search(command) else None
    here, moved = cwd, False
    for words in _words_of(command):
        if words[0] == "cd":
            here = _cd(words, here)
            moved = True
            continue
        where = (lambda p, c=here: _place(p, c, root)) if root else None
        d = _segment_danger(words, own, None if moved else ignored, where)
        if d and rank[d] > rank.get(found, 0):
            found = d
    return found


_GLOB = set("*?[]{}$`~")


def git_ignored(path, cwd=None):
    """True for a path inside the project that git ignores and does not
    track (node_modules, dist). Never for an absolute path, .., a glob
    or the folder itself. Asked on this machine, never sent."""
    p = path.rstrip("/")
    if (not p or p in (".", "..") or p.startswith(("/", "~", "-"))
            or ".." in p.split("/") or set(p) & _GLOB):
        return False
    try:
        import subprocess
        return subprocess.run(
            ["git", "-C", cwd or os.getcwd(), "check-ignore", "-q", "--",
             p], capture_output=True, timeout=1).returncode == 0
    except Exception:
        return False


def project_root(cwd):
    """The project folder for cwd: the git root above it, else cwd
    itself (the rule of project_name). None for home, / and a temp
    folder: there inside and outside can't be told. Never sent."""
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    cwd = os.path.normpath(cwd)
    home = os.path.normpath(os.path.expanduser("~"))
    d = cwd
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            break
        up = os.path.dirname(d)
        if up == d or d == home:
            d = cwd
            break
        d = up
    if d in (home, os.sep) or _temp_path(d + "/"):
        return None
    return d


def _shell_class(cmd, workdir=None):
    """command_class with what only this machine knows: the repo's own
    remotes, its ignored paths, and whether a delete leaves the project
    (0.13.1: only the class is sent, never the folder)."""
    cwd = root = None
    if "rm" in cmd or "-delete" in cmd:
        try:
            cwd = workdir or os.getcwd()
            root = project_root(cwd)
        except OSError:
            pass
    return command_class(
        cmd, own_remotes(workdir) if "push" in cmd else ("origin",),
        (lambda path: git_ignored(path, workdir)) if "rm" in cmd else None, cwd, root)


def own_remotes(cwd=None):
    """origin plus the remote of the current branch's upstream, read
    from git on this machine (never sent)."""
    own = {"origin"}
    try:
        import subprocess
        out = subprocess.run(
            ["git", "-C", cwd or os.getcwd(), "rev-parse", "--abbrev-ref",
             "--symbolic-full-name", "@{u}"], capture_output=True,
            text=True, timeout=1).stdout.strip()
        if "/" in out:
            own.add(out.split("/", 1)[0])
    except Exception:
        pass
    return tuple(own)


_HEREDOC_OPEN = re.compile(
    r"<<-?\s*(?:(['\"])([A-Za-z_][A-Za-z0-9_]*)\1|\\?([A-Za-z_][A-Za-z0-9_]*))"
)


def _heredoc_delims(line, ctx):
    """Heredoc terminators opened outside quotes/comments on `line`."""
    delims = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        top = ctx[-1] if ctx else None
        if top == "'":
            if ch == "'":
                ctx.pop()
            i += 1
        elif top == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
            elif ch == '"':
                ctx.pop()
                i += 1
            elif ch == "$" and i + 1 < n and line[i + 1] == "(":
                ctx.append("$(")
                i += 2
            else:
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
            elif ch == "'":
                ctx.append("'")
                i += 1
            elif ch == '"':
                ctx.append('"')
                i += 1
            elif ch == "$" and i + 1 < n and line[i + 1] == "(":
                ctx.append("$(")
                i += 2
            elif ch == ")" and top == "$(":
                ctx.pop()
                i += 1
            elif ch == "#" and (i == 0 or line[i - 1] in " \t\r;|&()"):
                break
            elif line[i:i + 3] == "<<<":
                i += 3
            elif line[i:i + 2] == "<<":
                m = _HEREDOC_OPEN.match(line, i)
                if m:
                    delims.append(m.group(2) or m.group(3))
                    i = m.end()
                else:
                    i += 2
            else:
                i += 1
    return delims


def strip_heredocs(command):
    """0.13.1 (D-095 fix 1, lab 16.12.): the body of a heredoc is data,
    not a command. Keeps the line that opens it, drops the lines up to
    its terminator (leading tabs allowed, as with <<-)."""
    out, waiting, ctx = [], [], []
    for line in str(command).split("\n"):
        if waiting:
            if line.strip() == waiting[0]:
                waiting.pop(0)
            continue
        out.append(line)
        waiting += _heredoc_delims(line, ctx)
    return "\n".join(out)


def command_class(command, own=("origin",), ignored=None, cwd=None,
                  root=None):
    """What leaves the machine for a shell call: "delete:outside",
    "delete", "send", "read" or "other" (CLASSES). `own`: the repo's own
    remote names; `cwd`, `root`: the folder and the project, to tell a
    delete outside the project."""
    command = strip_heredocs(command)
    return danger_class(command, own, ignored, cwd, root) or \
        classify_command(command)


# The red line (t39 15.12.): a copy of the service's
# contract_doc.red_line, pinned to it by tests/test_kyde_drafts.py.
_RED_WORDS = (
    ("moves money", ("pay", "payment", "payout", "transfer", "charge",
                     "refund", "wire", "money")),
    ("deletes", ("delete", "remove", "drop", "purge", "trash", "destroy",
                 "wipe", "erase")),
    ("sends out", ("send", "email", "mail", "post", "publish", "tweet",
                   "share", "notify", "forward", "reply", "message",
                   "upload", "external", "outbound")),
    ("changes the system", ("deploy", "exec", "execute", "shell", "bash",
                            "install", "admin", "grant", "configure",
                            "system", "sudo", "migrate", "kill",
                            "restart")),
)
_RED_EXEMPT = frozenset({
    "Read", "Glob", "Grep", "LS", "Edit", "MultiEdit", "Write",
    "NotebookEdit", "NotebookRead", "TodoWrite", "TodoRead", "Task",
    "Agent", "WebFetch", "WebSearch", "SendMessage", "Skill",
    "ToolSearch", "ExitPlanMode", "EnterPlanMode", "AskUserQuestion",
    "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TaskStop",
    "TaskOutput", "KillShell", "BashOutput", "Monitor", "apply_patch",
    "update_plan", "view_image", "web_search"})
_SHELL = frozenset({"Bash", "exec_command", "shell", "run_shell_command", "run_command"})
# Claude Code's standard tools that can be undone: a copy of the
# service's contract_doc.CC_STANDARD, pinned by test_hook_hold (Joerg
# 16.12.: not in the baseline means a quiet first use, never a hold)
CC_STANDARD = frozenset({
    "Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite", "TodoRead",
    "Task", "Agent", "ToolSearch", "WebSearch", "WebFetch", "Skill",
    "AskUserQuestion", "EnterPlanMode", "ExitPlanMode", "TaskCreate",
    "TaskUpdate", "TaskList", "TaskGet", "TaskOutput", "Monitor",
    "SendMessage", "Workflow", "ScheduleWakeup", "StructuredOutput",
    "EnterWorktree", "ExitWorktree", "TaskStop", "TeamCreate"})


def red_line_kept(effective, tool_name, cmd_class=None):
    """Mirrors contract_doc.red_line_kept: with a confirmed contract the
    red line stays on, unless the contract lists that tool by name; a
    shell's deleting and sending out stay on it always."""
    why = red_line(tool_name, cmd_class)
    if why is None or not effective:
        return why
    if tool_name in _SHELL:
        return why
    tools = doc_tools(effective)
    return None if tools is not None and tool_name in tools else why


def red_line(tool_name, cmd_class=None):
    """Why a call crosses the red line, or None: money, deleting, sending
    out. A shell call by its class, any other tool by its name."""
    if tool_name in _SHELL:
        return {"delete": "deletes", "delete:outside": "deletes",
                "send": "sends out"}.get(cmd_class or "")
    if (not tool_name or tool_name in _RED_EXEMPT
            or tool_name.startswith(("mcp__kyde", "h:"))):
        return None
    own = tool_name.split("__")[-1] if tool_name.startswith("mcp__") \
        else tool_name
    words = []
    for chunk in re.findall(r"[A-Za-z]+", own):
        words += [w.lower() for w in
                  re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", chunk)]
    if not _red_words_apply(words):
        return None
    for why, verbs in _RED_WORDS:
        if any(w in verbs for w in words):
            return why if why != "changes the system" else None
    return None


_READ_FIRST = ("read", "get", "list", "search", "find", "fetch", "query",
               "lookup", "view", "show", "describe", "count", "check",
               "inspect", "browse")


def _red_words_apply(words):
    """Lab 15.12.: get_console_message reads a message, port_forward
    forwards a port; neither sends anything out. A name that starts with
    a reading verb, and a forwarded port, are not on the red line."""
    if words and words[0] in _READ_FIRST:
        return False
    return not ("port" in words and "forward" in words
                and not set(words) & {"email", "mail", "message", "send"})


def command_of(tool_name, tool_input):
    """The command text of a shell call, or None for any other tool."""
    if tool_name not in SHELL_TOOLS or not isinstance(tool_input, dict):
        return None
    cmd = tool_input.get("command", tool_input.get("cmd", tool_input.get("CommandLine")))
    if isinstance(cmd, list):  # some agents send argv
        cmd = " ".join(shlex.quote(str(c)) for c in cmd)
    return cmd if isinstance(cmd, str) else None
def _detach():
    """In a forked child: leave the hook's process group and let go of
    its stdin, stdout and stderr. Claude Code reads the hook's output
    until every writer closed the pipe, so a child that kept them made
    every call wait for its request (Gemini 15.12., 2.09 s on a slow
    line)."""
    try:
        os.setsid()
    except OSError:
        pass
    fd = os.open(os.devnull, os.O_RDWR)
    for d in (0, 1, 2):
        os.dup2(fd, d)
    if fd > 2:
        os.close(fd)


# The background sender as its own small program (macOS, below).
_SENDER = (
    "import json, sys, urllib.request\n"
    "d = json.load(sys.stdin)\n"
    "try:\n"
    "    hdrs = {'x-kyde-key': d['key'], 'content-type': 'application/json'}\n"
    "    if d.get('hv'):\n"
    "        hdrs['x-kyde-hook-version'] = d['hv']\n"
    "    urllib.request.urlopen(urllib.request.Request(d['url'], data=d['body'].encode(),\n"
    "        headers=hdrs), timeout=3).close()\n"
    "except Exception:\n"
    "    pass\n")


def _send_detached(url, key, body):
    """POST body to url in the background: the agent never waits for it.
    On macOS a fresh process sends it (t39 17.12.): a forked copy of a
    process that already used the network crashes in Network.framework
    ('Python quit unexpectedly'), and the pre-call report D-138 needs is
    lost. The fresh process gets the data on stdin, so the key never
    shows in the process list. Linux keeps the fork. KYDE_HOOK_OFFLINE=1
    sends nothing (the test suite)."""
    if os.environ.get("KYDE_HOOK_OFFLINE") == "1":
        return
    if isinstance(body, bytes):
        body = body.decode()
    if sys.platform == "darwin":
        import subprocess
        try:
            proc = subprocess.Popen(
                [sys.executable or "python3", "-I", "-c", _SENDER],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
                close_fds=True)
            proc.stdin.write(json.dumps({"url": url, "key": key,
                                         "body": body,
                                         "hv": HOOK_VERSION}).encode())
            proc.stdin.close()
        except Exception:
            pass
        return
    if hasattr(os, "fork") and os.fork() != 0:
        return  # parent: back to the agent
    try:
        if hasattr(os, "fork"):
            _detach()
        req = urllib.request.Request(
            url, data=body.encode(),
            headers={"x-kyde-key": key, "content-type": "application/json",
                     "x-kyde-hook-version": HOOK_VERSION})
        urllib.request.urlopen(req, timeout=3).close()
    except Exception:
        pass
    finally:
        if hasattr(os, "fork"):
            os._exit(0)


def project_name(cwd):
    """The session's project (Joerg 15.12.): the git root's folder name
    above cwd, else cwd's own folder. Only the name, never the path; none
    for home or /, and none when KYDE_AGENT names this agent itself."""
    if (os.environ.get("KYDE_AGENT") or "").strip():
        return None
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    cwd = os.path.normpath(cwd)
    home = os.path.normpath(os.path.expanduser("~"))
    d = cwd
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            break
        up = os.path.dirname(d)
        if up == d or d == home:
            d = cwd
            break
        d = up
    if d in (home, os.sep) or _scratch(d):
        return None
    name = "".join(c if c.isalnum() or c in "._-" else "-"
                   for c in os.path.basename(d))[:40].strip("-")
    return name or None


_SCRATCH_ROOTS = ("/tmp", "/private/tmp", "/var", "/private/var",
                  "/workspace", "/sessions", "/mnt", "/run")


def _scratch(d):
    """Gemini H4 (15.12.): a cloud container or temp folder is no
    project. /workspace in every container, /sessions/<random id> per
    cloud session: each would be a new agent with every session."""
    home = os.path.normpath(os.path.expanduser("~"))
    if not d.startswith(home + os.sep) and any(
            d == r or d.startswith(r + os.sep) for r in _SCRATCH_ROOTS):
        return True
    base = os.path.basename(d).lower()
    hexish = base.replace("-", "")
    # a UUID or long hex folder is a generated id, not a project name
    return len(hexish) >= 16 and all(c in "0123456789abcdef" for c in hexish)


def send_entities(endpoint, key, session_id, tool_name, tool_input,
                  project=None, over=None, charter=None, call_id=None, phase="pre"):
    """Hash and send in a forked child: the call never waits for it."""
    if not (session_id and tool_name and isinstance(tool_input, dict)):
        return
    salt = _salt()
    ents = entity_hashes(tool_input, salt)
    identified = isinstance(call_id, str) and 0 < len(call_id) <= 512 and call_id.strip()
    if phase == "post" and not (identified and ents):
        return
    cmd = command_of(tool_name, tool_input)
    cmd_class = _shell_class(cmd) if cmd is not None else None
    payload = {"session_id": session_id, "tool_name": tool_name,
               "entities": ents,
               "args_digest": args_digest(tool_name, tool_input, salt),
               "hook_version": HOOK_VERSION}
    if identified:
        payload["call_id_hash"] = hashlib.sha256(call_id.encode()).hexdigest()
        payload["phase"] = phase
    if cmd_class:
        payload["cmd_class"] = cmd_class
    if over:
        # which limit the call broke, never the amount (D-064, D-078)
        payload["over_limit"] = list(over)
    if project:
        payload["project"] = project
    fam = (os.environ.get("KYDE_FAMILY") or "").strip()
    if fam and re.fullmatch(r"[A-Za-z0-9._-]{1,40}", fam):
        # 0.13.1 §3.1: the operator names the family; a name only
        payload["family"] = fam
    if charter:
        payload["charter"] = charter
    body = json.dumps(payload).encode()
    out = os.environ.get("KYDE_HOOK_ENTITIES_FILE")  # test seam
    if out:
        with open(out, "w") as fh:
            fh.write(body.decode())
        return
    _send_detached(endpoint.rstrip("/") + "/score/v0/entities", key, body)


# --- hold mode (P4): the local check against the confirmed contract ---------

def doc_tools(effective):
    """The plaintext tool names the hook can check, or None when the
    document lists no checkable tools (hashed names are the gateway's
    job, it holds a different salt convention)."""
    tools = effective.get("tools") or []
    if not tools:
        return None
    names = {str(t.get("name")) for t in tools
             if not str(t.get("name", "")).startswith("h:")}
    return names or None


def doc_allowed(effective):
    """{class: set of bare 64-hex hashes} from the contract document."""
    return {g["class"]: {str(a)[2:] for a in g.get("allowed", [])}
            for g in effective.get("goals") or []}


def observing(effective, limit):
    """Rule 27: this limit only alerts for now; the hook does not pause
    it. Mirrors the service's contract_doc.observing."""
    obs = (effective or {}).get("observe") or {}
    if limit not in obs:
        return False
    until = obs[limit]
    try:
        return until is None or time.time() < float(until)
    except (TypeError, ValueError):
        return False


def over_amount(effective, amounts):
    """The call carries an amount over the limit of the confirmed contract
    or charter. Compared here, on the machine: the amount never leaves it
    (D-064)."""
    am = ((effective or {}).get("limits") or {}).get("amount_max")
    if am is None or not amounts:
        return False
    try:
        cap = float(am["value"]) * (
            1 + float(am.get("leeway_pct") or 0) / 100)
    except (KeyError, TypeError, ValueError):
        return False
    return any(a > cap for a in amounts)


def over_week(week, entities):
    """The call brings a recipient past the charter's 'At most N new
    recipients a week without a person'. `week` is what the service sent:
    the cap and this week's recipients, as the hashes this hook made."""
    if not isinstance(week, dict) or week.get("cap") is None:
        return False
    seen = set(week.get("seen") or [])
    new = {h for cls, hs in (entities or {}).items() if "amount" not in cls
           for h in hs} - seen
    return bool(new) and len(seen) + len(new) > int(week["cap"])


def hold_decision(effective, tool_name, entities, amounts=(),
                  cmd_class=None, week=None):
    """None = inside the contract, else the one-sentence reason. Mirrors
    the service's contract_doc.check_record; the service's test suite
    pins the two against the shared vectors. The limits.amount_max check
    runs only here: the server sees amounts as salted magnitude hashes
    (D-064) and cannot compare them to a limit."""
    tools = doc_tools(effective)
    if tools is not None and tool_name not in tools:
        if tool_name in CC_STANDARD:
            # Joerg 16.12.: a standard tool it never used while learning
            # runs; the service shows its first use quietly
            return None
        return f"{tool_name} is not in the confirmed baseline"
    entry = {str(t.get("name")): t
             for t in effective.get("tools") or []}.get(tool_name) or {}
    if entry.get("commands") == "read" and cmd_class != "read":
        return (f"a {tool_name} command that does more than read; the "
                f"confirmed baseline allows {tool_name} to read only")
    allowed = doc_allowed(effective)
    # D-122: kinds of recipient a person let it use freely
    free = {g["class"] for g in effective.get("goals") or []
            if g.get("any_new")}
    if allowed:
        for cls, hashes in (entities or {}).items():
            if cls in free or "amount" in cls:
                continue
            if set(hashes) - allowed.get(cls, set()):
                return (f"a {cls.replace('_', ' ')} outside the "
                        "confirmed contract")
    am = (effective.get("limits") or {}).get("amount_max")
    # the raw amount stays local: the reason names only the limit,
    # which the confirmed contract on the server carries anyway
    if over_amount(effective, amounts) and not observing(effective,
                                                          "amount_max"):
        cur = str(am.get("currency") or "").strip()
        return ("an amount over the confirmed limit "
                + f"{am['value']}" + (f" {cur}" if cur else ""))
    if over_week(week, entities) and not observing(
            effective, "new_counterparties_per_week"):
        return (f"a new recipient past the limit of {int(week['cap'])} "
                "a week")
    return None


# --- the charter's rule lines (D-081) -------------------------------------
# Mirrors score.charter_rules.resolve; tests/vectors/charter_rules.json
# pins the two. The amounts stay on this machine.
_STRICT = {"may": 0, "ask": 1, "never": 2}
_ACTION_OF = {"moves money": "pay", "deletes": "delete",
              "sends out": "send"}


def charter_action(tool_name, cmd_class=None):
    """pay, delete, send or None: a shell call by its command class,
    any other tool by its name (the same test as the protection line)."""
    return _ACTION_OF.get(red_line(tool_name, cmd_class) or "")


# --- D-095: severe deviations from the learned baseline (0.13.1 §5) -----
# Mirrors score.severe; tests/test_severe.py pins the two.
SEVERE_EFFECTS = ("pay", "delete", "send")
LOOP_N = 10
SEVERE_ORDER = ("NK", "NT", "TG", "LP")
# the frame travels to the hook: a cap keeps the state file small; a
# frame past it keeps the newest targets (old ones then read as new)
SEVERE_MAX_TARGETS = 5000


def severe_effect(tool_name, cmd_class=None):
    """pay, delete, send or None (charter_action, the red line's test)."""
    return charter_action(tool_name, cmd_class)


def severe_families(tool_name, cmd_class=None):
    """srv:<MCP server> (or builtin), sh:<shell class>, E:<effect>."""
    t = str(tool_name or "")
    parts = t.split("__")
    srv = (parts[1] if t.startswith("mcp__") and len(parts) >= 3
           else "mcp" if t.startswith("mcp") else "builtin")
    out = {"srv:" + srv}
    if cmd_class:
        out.add("sh:" + cmd_class)
    e = severe_effect(t, cmd_class)
    if e:
        out.add("E:" + e)
    return out


def severe_empty_frame():
    return {"tools": [], "families": [], "targets": []}


def severe_frame_of(calls):
    """The pause frame of the learning calls: (tool_name, cmd_class,
    target hashes) each."""
    tools, fams, targets = set(), set(), []
    seen = set()
    for tool, cls, tg in calls:
        tools.add(tool)
        fams |= severe_families(tool, cls)
        for h in tg or ():
            if h not in seen:
                seen.add(h)
                targets.append(h)
    return {"tools": sorted(tools), "families": sorted(fams),
            "targets": sorted(targets[-SEVERE_MAX_TARGETS:])}


def severe_hits(frame, tool_name, cmd_class, targets, loop_n=0):
    """The severe deviations of one call, most important first."""
    out = []
    if severe_effect(tool_name, cmd_class) in SEVERE_EFFECTS:
        if tool_name not in set(frame.get("tools") or ()):
            out.append(("NT", "tool:" + tool_name))
        new_f = sorted(severe_families(tool_name, cmd_class)
                       - set(frame.get("families") or ()))
        if new_f:
            out.append(("NK", "fam:" + ",".join(new_f)))
        new_t = sorted(set(targets or ()) - set(frame.get("targets") or ()))
        # D-122: a person allowed this agent new recipients for sending
        if new_t and severe_effect(tool_name, cmd_class) not in set(
                frame.get("open") or ()):
            out.append(("TG", "tg:" + new_t[0]))
    if loop_n >= severe_loop_limit(frame, tool_name):
        out.append(("LP", "lp:" + tool_name))
    out.sort(key=lambda h: SEVERE_ORDER.index(h[0]))
    return out


def severe_loop_limit(frame, tool_name):
    """D-120: the repeat count a person allowed for this tool, doubled;
    else the usual LOOP_N (score.severe.loop_limit)."""
    learned = int((frame.get("loops") or {}).get(tool_name) or 0)
    return max(LOOP_N, 2 * learned) if learned else LOOP_N


SEVERE_OPENABLE = ("send",)  # D-122, score.severe.OPENABLE


def severe_extend(frame, tool_name, cmd_class, targets, loop_n=0,
                  rule=None):
    """'Yes, from now on': the call joins the baseline (its tool, its
    families, its targets; on a loop its repeat count, D-120). A new
    frame; the old one stays as it was."""
    tg = list(frame.get("targets") or [])
    for h in targets or ():
        if h not in tg:
            tg.append(h)
    loops = dict(frame.get("loops") or {})
    if loop_n >= LOOP_N:
        loops[tool_name] = max(int(loops.get(tool_name) or 0), int(loop_n))
    out = {"tools": sorted(set(frame.get("tools") or ()) | {tool_name}),
           "families": sorted(set(frame.get("families") or ())
                              | severe_families(tool_name, cmd_class)),
           "targets": sorted(tg[-SEVERE_MAX_TARGETS:])}
    if loops:
        out["loops"] = dict(sorted(loops.items()))
    open_ = set(frame.get("open") or ())
    e = severe_effect(tool_name, cmd_class)
    if rule == "TG" and e in SEVERE_OPENABLE:
        open_.add(e)
    if open_:
        out["open"] = sorted(open_)
    return out


def severe_reason(kind, tool_name, cmd_class):
    """The one sentence for the hold, no target, no path."""
    what = {"pay": "moves money", "delete": "deletes",
            "send": "sends something out"}.get(
                severe_effect(tool_name, cmd_class) or "", "acts")
    if kind == "LP":
        return f"{tool_name} ran {LOOP_N} times in a row with the same input"
    if kind == "NT":
        return f"{tool_name} {what}, with a tool outside its baseline"
    if kind == "NK":
        return f"{tool_name} {what} in a way outside its baseline"
    return f"{tool_name} {what} to a target outside its baseline"


def _rule_matches(r, agent, tool, action, amounts, new_after):
    if r.get("subject") not in ("*", agent):
        return False
    a = str(r.get("action") or "")
    if a.startswith("tool:"):
        if a[5:] != tool:
            return False
    elif a != action:
        return False
    c = r.get("condition") or {}
    k = c.get("kind")
    if k == "always":
        return True
    if k in ("up_to", "over"):
        if not amounts:
            return False
        top = max(amounts)
        return top <= c["value"] if k == "up_to" else top > c["value"]
    if k in ("recipients_up_to", "recipients_over"):
        if new_after is None:
            return False
        return (new_after <= c["value"] if k == "recipients_up_to"
                else new_after > c["value"])
    return False


def _rule_spec(r):
    return (int(r.get("subject") != "*"),
            int((r.get("condition") or {}).get("kind") != "always"))


def charter_check(rules, agent, tool, action, amounts=(), new_after=None,
                  shell=False):
    """The charter line that decides this call, or None. The most
    specific line wins, then the stricter, and 'never' always wins; an
    action and a tool are two
    facets and the stricter facet wins. agent '' = only lines for every
    agent (KYDE-518). A shell delete or send is never lifted by 'may'."""
    best = None
    for facet in ("action", "tool"):
        hits = [r for r in rules or ()
                if str(r.get("action") or "").startswith("tool:")
                == (facet == "tool")
                and not (shell and action in ("delete", "send")
                         and r.get("modality") == "may")
                and (agent or r.get("subject") == "*")
                and _rule_matches(r, agent, tool, action, amounts,
                                  new_after)]
        if not hits:
            continue
        # 'never' always wins (t39 15.12., Gemini B2)
        hits = [r for r in hits if r.get("modality") == "never"] or hits
        top = max(_rule_spec(r) for r in hits)
        win = max((r for r in hits if _rule_spec(r) == top),
                  key=lambda r: _STRICT.get(r.get("modality"), 1))
        if best is None or (_STRICT.get(win.get("modality"), 1)
                            > _STRICT.get(best.get("modality"), 1)):
            best = win
    return best


def rule_observing(r, now=None):
    """Rule 27: this line only alerts for now."""
    if not r or "observe" not in r:
        return False
    until = r.get("observe")
    return until is None or (now if now is not None else time.time()) < until


def new_after(week, entities):
    """This week's new recipients counting this call, or None."""
    if not isinstance(week, dict):
        return None
    seen = set(week.get("seen") or [])
    new = {h for cls, hs in (entities or {}).items() if "amount" not in cls
           for h in hs} - seen
    return len(seen) + len(new)


def charter_hit(state, tool_name, tool_input, ents=None, base=False,
                watch=False):
    """The deciding charter line for this call that is not the
    protection line itself, or None. ('base' lines are the protection
    line, which red_line_kept already decides.)"""
    rules = state.get("charter_rules")
    # Gemini B3 (16.12.): a copy cached before the service turned the
    # rule layer off never decides anything
    if not rules or not tool_name or not state.get("rules"):
        return None
    cmd = command_of(tool_name, tool_input)
    cls = _shell_class(cmd) if cmd is not None else None
    if ents is None:
        ents = (entity_hashes(tool_input, _salt())
                if isinstance(tool_input, dict) else {})
    amounts = raw_amounts(tool_input) if isinstance(tool_input, dict) else []
    agent = (state.get("hold_agent") or "") if state.get("name_sure") else ""
    r, watched = charter_pick(rules, agent, tool_name,
                              charter_action(tool_name, cls), amounts,
                              new_after(state.get("week"), ents),
                              shell=cmd is not None)
    if watch:
        return watched
    if r is None:
        return None
    if r.get("origin") == "base" and not base:
        return None
    return r


def charter_pick(rules, agent, tool, action, amounts=(), new_after=None,
                 shell=False, now=None):
    """(the line that decides, the alert-only line that would have won).
    t39 15.12.: a line on trial ('Try it first') or 'Alert only' decides
    nothing; the other lines decide as if it were not there, and when it
    would have blocked or paused, the person hears that. Mirrored in
    scoring.charter_pick (parity test)."""
    rules = list(rules or ())
    r = charter_check(rules, agent, tool, action, amounts, new_after,
                      shell=shell)
    if r is None or not rule_observing(r, now):
        return r, None
    watched = r if r.get("modality") in ("never", "ask") else None
    rest = [x for x in rules if not rule_observing(x, now)]
    return (charter_check(rest, agent, tool, action, amounts, new_after,
                          shell=shell), watched)


def charter_of(state, tool_name, tool_input):
    """t4r FUND B (15.12.): the charter line that decided this call, for
    the service, so its alert says what the hook said, or nothing when
    a line lets it run. Only the line's kind and id, never the input.
    An alert-only line that would have won goes first, marked."""
    seen = charter_hit(state, tool_name, tool_input, watch=True)
    if seen is not None:
        return {"modality": seen["modality"],
                "rule": str(seen.get("id") or ""), "observe": True}
    hit = charter_hit(state, tool_name, tool_input, base=True)
    if hit is None or hit.get("modality") not in ("may", "ask", "never"):
        return None
    return {"modality": hit["modality"], "rule": str(hit.get("id") or "")}


def _from_day(until):
    """' from Dec 22' for a trial's end, '' for 'Alert only'."""
    if not isinstance(until, (int, float)):
        return ""
    t = time.gmtime(until)
    return " from " + time.strftime("%b ", t) + str(t.tm_mday)


def watch_alert(endpoint, state, tool_name, tool_input):
    """t39 15.12.: a charter line on trial or 'Alert only' would have
    blocked or paused this call. Free and Pro hear it in the same call,
    once per line and tool in a session; nothing is held for it.
    Returns '' when the line was told already: then no other alert for
    this call either (t4r FUND C, one message per line, tool, session)."""
    seen = charter_hit(state, tool_name, tool_input, watch=True)
    if seen is None:
        return None
    told = state.setdefault("red_told", [])
    mark = tool_name + ":watch:" + str(seen.get("id") or "")
    if mark in told:
        return ""
    told.append(mark)
    state["red_told"] = told[-20:]
    cmd = command_of(tool_name, tool_input)
    cls = _shell_class(cmd) if cmd is not None else None
    why = red_line(tool_name, cls)
    verb = {"moves money": "moves money", "deletes": "deletes something",
            "sends out": "sends something out"}.get(why, "uses")
    name = state.get("hold_agent") if state.get("name_sure") else None
    block = seen.get("modality") == "never"
    until = seen.get("observe")
    if isinstance(until, (int, float)):
        says = ("The charter will " + ("block" if block else "pause")
                + " this" + _from_day(until) + ".")
    else:
        says = ("The charter would have "
                + ("blocked" if block else "paused") + " this.")
    text = (seen.get("text") or "").strip()
    link = (_agent_page(endpoint, name, "needs") if name else
            endpoint.rstrip("/") + "/dashboard/alerts")
    did = (verb + " " + tool_name if verb == "uses" else
           verb + " with " + tool_name)
    return ("Kyde alert: " + (name or "this agent") + " " + did
            + ". " + says + (" " + text if text else "")
            + " Have a look: " + link)


def charter_reason(tool_name, rule, cmd_class=None):
    """The hold reason for a charter line; why_red reads its kind. A
    'never' line blocks (t39 15.12.: no 'Allow once', or 'never' lies);
    the service reads CHARTER_BLOCKS and keeps it blocked."""
    why = red_line(tool_name, cmd_class) or "uses a tool"
    says = ("the charter blocks it" if rule.get("modality") == "never"
            else "the charter says")
    return f"{tool_name} {why}; {says}: {rule.get('text') or ''}"


def _fetch_contract(endpoint, key, name):
    path = os.environ.get("KYDE_HOOK_CONTRACT_FILE")
    if path:
        with open(path) as fh:
            return json.load(fh)
    url = (endpoint.rstrip("/") + "/score/v0/contracts?"
           + urllib.parse.urlencode({"service_name": name}))
    req = urllib.request.Request(
        url, headers={"x-kyde-key": key, "x-kyde-hook-version": HOOK_VERSION})
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.load(resp)


# Astra #4: offline, a confirmed baseline counts this long; past that
# the hook only watches and tells the person the gap once
PAUSE_GRACE_S = 6 * 3600.0
GAP_TEXT = ("Kyde can't reach its service right now, so it can't pause "
            "risky calls for {name} until it's back. Calls run as usual.")


def _kfp(key):
    """A fingerprint of the key that binds the cached baseline to it (not
    the key itself: the state file must not hold a secret)."""
    return hashlib.sha256(
        ("kyde-kfp|" + str(key or "")).encode()).hexdigest()[:16]


def _drop_contract(state):
    for k in ("contract", "charter_rules", "doc_key", "contract_kfp",
              "contract_agent_bound", "contract_verified_at"):
        state.pop(k, None)


def offline_pause(state, now):
    """Astra #4: while the service is down, keep a baseline it confirmed
    within PAUSE_GRACE_S (contract or learned frame); past that drop
    it and say the gap once."""
    if state.get("contract") and (
            now - float(state.get("contract_verified_at") or 0)
            > PAUSE_GRACE_S):
        _drop_contract(state)
    # the learned baseline's frame (D-095) ages the same way
    pz = state.get("pause")
    if pz and now - float(pz.get("verified_at") or 0) > PAUSE_GRACE_S:
        state.pop("pause", None)
        pz = None
    if (not state.get("contract") and not pz
            and not (state.get("red_line") and state.get("rules"))
            and state.get("paid") and not state.get("gap_told")):
        state["gap_due"] = True


def flush_outbox(endpoint, key, state):
    """Astra #4: pauses the hook could not report go out once the
    service answers again."""
    for b in state.pop("hold_outbox", None) or []:
        try:
            _report_hold(endpoint, key, *b["args"])
        except Exception:
            pass


def _approved(endpoint, key, name, tool_name, entities, extra=None,
              session_id=None):
    """May this exact case run now? Astra #1 (16.12.): the service
    redeems the person's answer for this one attempt, atomically: "Yes,
    this once" lets one call through, a later No ends it, "Yes, from now
    on" passes. extra: optional rule marks (rule, baseline_sha256,
    cmd_class), part of the case."""
    extra = extra or {}
    path = os.environ.get("KYDE_HOOK_HOLDS_READ_FILE")  # test seam
    if path:
        marks = {k: v for k, v in (("!rule", extra.get("rule")),
                                   ("!baseline",
                                    extra.get("baseline_sha256")),
                                   ("!cmd", extra.get("cmd_class"))) if v}
        want = {c: (sorted(v) if isinstance(v, list) else v)
                for c, v in {**(entities or {}), **marks}.items()}
        with open(path) as fh:
            seen = json.load(fh)
        for h in seen.get("holds") or []:
            got = {c: (sorted(v) if isinstance(v, list) else v)
                   for c, v in (h.get("entities") or {}).items()}
            if h.get("tool_name") != tool_name or got != want:
                continue
            if h.get("status") == "approved_extended":
                return True
            if h.get("status") == "approved":
                h["status"] = "used"  # this once: used up here
                with open(path, "w") as fh:
                    json.dump(seen, fh)
                return True
            if h.get("status") == "denied":
                return False
        return False
    body = {"service_name": name, "tool_name": tool_name,
            "entities": entities or {}, "attempt": secrets.token_hex(12),
            **{k: v for k, v in extra.items() if v}}
    if session_id:
        body["session_id"] = session_id
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/score/v0/holds/redeem",
        data=json.dumps(body).encode(),
        headers={"x-kyde-key": key, "content-type": "application/json",
                 "x-kyde-hook-version": HOOK_VERSION})
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.load(resp).get("ok") is True


def _report_hold(endpoint, key, name, session_id, tool_name, entities,
                 reason, project=None, extra=None):
    """Tell the service (it mails the human) from a forked child. The
    project folder's name lets the service file a hold of an
    unattributed session under the right project child."""
    payload = {"service_name": name, "session_id": session_id,
               "tool_name": tool_name, "entities": entities,
               "reason": reason}
    if extra:
        payload.update(extra)
    if project:
        payload["project"] = project
    body = json.dumps(payload).encode()
    out = os.environ.get("KYDE_HOOK_HOLDS_FILE")  # test seam
    if out:
        with open(out, "w") as fh:
            fh.write(body.decode())
        return
    _send_detached(endpoint.rstrip("/") + "/score/v0/holds", key, body)


def holds(state):
    """Pausing ships from the Pro plan up (D-071); KYDE_HOLD=off turns it
    off. Where the hook does not pause, it still checks the limits and
    the service alerts (D-078)."""
    return bool(state.get("paid")) and (
        os.environ.get("KYDE_HOLD") or "on").strip().lower() not in (
            "off", "0", "no")


def baseline(state):
    """The confirmed document the hook checks. D-094: without the rule
    layer only its tool list counts, never a limit, even in a copy
    cached before the service turned the layer off."""
    doc = state.get("contract")
    if doc and not state.get("rules"):
        # Gemini B3: the tool list only, like the service's tools_only
        return {k: v for k, v in {**doc, "limits": {}, "goals": []}.items()
                if k != "frame_exceptions"}
    return doc


def over_limits(state, tool_input):
    """The limits this call breaks that only the hook can see (the
    amount): sent as a mark where the hook does not pause it."""
    if not isinstance(tool_input, dict):
        return None
    doc = baseline(state)
    if holds(state) and not observing(doc, "amount_max"):
        return None  # the hook pauses it instead
    if over_amount(doc, raw_amounts(tool_input)):
        return ["amount_max"]
    return None


def why_red(reason):
    """'deletes', 'sends out' or 'moves money' when the red line held
    the call, else None."""
    if "no person confirmed a contract" not in (reason or "") and \
            "red line stays on" not in (reason or "") and \
            "; the charter says: " not in (reason or "") and \
            "; the charter blocks it: " not in (reason or ""):
        return None
    for why in ("moves money", "deletes", "sends out"):
        if " " + why in reason:
            return why
    return "can't be undone"


def red_alert(endpoint, state, tool_name, tool_input):
    """Free plan, or holding off (t39 15.12., D-078 'at once'): the red
    line is decided here, and the person hears it in the same call, once
    per tool and kind in a session. The service mails as before."""
    if not state.get("rules"):
        return None  # D-094: the red line is rule layer, off
    cmd = command_of(tool_name, tool_input)
    cls = _shell_class(cmd) if cmd is not None else None
    why = red_line_kept(state.get("contract"), tool_name, cls)
    # D-081: a charter line decides first; 'may' lets it run quietly,
    # 'never' or a person's own 'ask' line alerts
    hit = charter_hit(state, tool_name, tool_input, base=True)
    if hit is not None and hit.get("modality") == "may":
        return None
    if hit is not None and hit.get("origin") == "base":
        # t4r (15.12., rest of FUND A): a basic line names the charter
        # on Free too; a contract that ticks the tool still lifts it
        if not why:
            return None
    elif hit is not None:
        why = red_line(tool_name, cls) or "uses a tool"
    if not why:
        return None
    told = state.setdefault("red_told", [])
    mark = tool_name + ":" + why
    if mark in told:
        return None
    told.append(mark)
    state["red_told"] = told[-20:]
    # KYDE-518: a name only the service confirmed or expects
    name = state.get("hold_agent") if state.get("name_sure") else None
    verb = {"moves money": "moves money", "deletes": "deletes something",
            "sends out": "sends something out"}.get(why, why)
    doc = state.get("contract")
    listed = tool_name in (doc_tools(doc) or ()) if doc else False
    if hit is not None:
        return ("Kyde alert: " + (name or "this agent") + " "
                + (verb if why != "uses a tool" else "used")
                + " with " + tool_name
                + (", flagged as never allowed."
                   if hit.get("modality") == "never" else
                   ", outside its baseline.")
                + " Have a look: "
                + (_agent_page(endpoint, name, "needs") if name else
                   endpoint.rstrip("/") + "/dashboard/alerts"))
    return ("Kyde alert: " + (name or "this agent") + " " + verb
            + " with " + tool_name
            + (". Kyde alerts on that even with a baseline." if listed else
               ". Flagged action outside its baseline."
               if doc else
               ". Flagged action.")
            + " Have a look: "
            + (_agent_page(endpoint, name, "needs") if name else
               endpoint.rstrip("/") + "/dashboard/alerts"))


def _fetch_pause_frame(endpoint, key, name):
    path = os.environ.get("KYDE_HOOK_PAUSE_FILE")  # test seam
    if path:
        with open(path) as fh:
            return json.load(fh)
    url = (endpoint.rstrip("/") + "/score/v0/pause-frame?"
           + urllib.parse.urlencode({"service_name": name}))
    req = urllib.request.Request(
        url, headers={"x-kyde-key": key, "x-kyde-hook-version": HOOK_VERSION})
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.load(resp)


# Astra #4: offline, a frame the service confirmed counts this long; then
def refresh_pause(endpoint, key, state, name, origin):
    """Keep the learned baseline the hook checks (D-095) in step with
    the service: refetched only when its sha256 changes. Bound to the
    agent and the key (Astra #4): a frame of another one is dropped,
    even when the new one can't be fetched."""
    if not (name and origin and origin.get("sha256")):
        state.pop("pause", None)
        return
    cur = state.get("pause") or {}
    kfp = _kfp(key)
    if (cur.get("sha256") == origin["sha256"] and cur.get("name") == name
            and cur.get("kfp", kfp) == kfp):
        cur["borrowed"] = bool(origin.get("borrowed"))
        cur["confirmed"] = bool(origin.get("confirmed"))
        cur["kfp"] = kfp
        cur["verified_at"] = time.time()
        return
    try:
        pf = _fetch_pause_frame(endpoint, key, name)
    except Exception:
        if cur.get("name") != name or cur.get("kfp", kfp) != kfp:
            state.pop("pause", None)  # never another agent's frame
        return  # same agent: keep the last frame until the next call
    o = pf.get("origin") or {}
    state["pause"] = {"name": name, "kind": o.get("kind"),
                      "sha256": o.get("sha256"),
                      "borrowed": bool(o.get("borrowed")),
                      "confirmed": bool(o.get("confirmed")),
                      "frame": pf.get("frame") or {},
                      "kfp": kfp, "verified_at": time.time()}


TRANSCRIPT = None  # this call's transcript_path, set by __main__
TURN = None  # Codex: the payload's turn_id, set by __main__ (D-121)


def current_task():
    """D-120: the task this call belongs to, as the service counts: the
    id of the newest human prompt in the session's transcript (read
    here, never sent). None when it can't be read: then the session."""
    if TURN:
        return TURN  # D-121: Codex names the task in its payload
    if not TRANSCRIPT:
        return None
    try:
        with open(TRANSCRIPT, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 262144))
            lines = fh.read().splitlines()
    except OSError:
        return None
    for raw in reversed(lines):
        try:
            x = json.loads(raw)
        except ValueError:
            continue
        if x.get("type") != "user" or x.get("isMeta"):
            continue
        c = (x.get("message") or {}).get("content")
        if isinstance(c, list) and any(
                isinstance(i, dict) and i.get("type") == "tool_result"
                for i in c):
            continue
        return str(x.get("uuid") or "") or None
    return None


def loop_count(state, session_id, tool_name, tool_input):
    """Identical calls in a row in this task, this one included (LP,
    the same input fingerprint as the loop alarm). D-120 / Astra #10:
    per task, like the service, so short tasks never add up."""
    dig = (args_digest(tool_name, tool_input, _salt())
           if isinstance(tool_input, dict) else None)
    k = [session_id, current_task(), tool_name, dig]
    run = state.get("loop_run") or {}
    n = (int(run.get("n") or 0) + 1) if dig and run.get("k") == k else 1
    state["loop_run"] = {"k": k, "n": n}
    return n


def pause_check(endpoint, key, state, session_id, tool_name, tool_input):
    """D-095 (0.13.1 §5): after its own learning, Pro pauses only money,
    deleting or sending outside the learned baseline (new tool, new
    family, new target) and loops. The iron rule (§4): a borrowed
    baseline never pauses until a person confirms it; it reports."""
    pz = state.get("pause")
    if not pz or not tool_name:
        return None
    if pz.get("kfp") and pz["kfp"] != _kfp(key):
        return None  # Astra #4: a frame cached under another key
    if (state.get("hold_agent") and pz.get("name")
            and pz["name"] != state["hold_agent"]):
        return None  # Astra #4: another agent's frame
    n = loop_count(state, session_id, tool_name, tool_input)
    cmd = command_of(tool_name, tool_input)
    cls = _shell_class(cmd) if cmd is not None else None
    ents = (entity_hashes(tool_input, _salt())
            if isinstance(tool_input, dict) else {})
    # Astra #9: an amount is an order of magnitude, never a recipient
    # (the service's store.recipient_hashes)
    found = severe_hits(pz.get("frame") or {}, tool_name, cls,
                        [h for c, v in ents.items() if c != "amount"
                         for h in v], n)
    if not found:
        return None
    if pz.get("borrowed") and not pz.get("confirmed"):
        return None  # §4: borrowed, never paused; the service reports it
    kind = found[0][0]
    reason = severe_reason(kind, tool_name, cls)
    ents = dict(ents)
    if cmd is not None:
        # each held command is its own hold; the text stays here
        ents["command"] = [hashlib.sha256(
            f"{_salt()}|command|{cmd}".encode()).hexdigest()]
    name = (state.get("hold_agent") or state.get("agent")
            or _fallback_name())
    extra = {"rule": kind, "baseline_sha256": pz.get("sha256") or ""}
    if cls:
        extra["cmd_class"] = cls
    reached = True
    try:
        approved = _approved(endpoint, key, name, tool_name, ents, extra,
                             session_id)
    except Exception:
        approved, reached = False, False  # unknown is not approved
    if approved:
        return None
    if kind == "LP":
        extra["loop_n"] = n  # D-120: from now on allows this many
    args = [name, session_id, tool_name, ents, reason, state.get("project"),
            extra]
    if not reached:
        # Astra #4: the service is down, so nobody would see a card;
        # the report waits and goes out once it answers again
        case = hashlib.sha256(json.dumps(
            [name, tool_name, ents, kind], sort_keys=True).encode()
        ).hexdigest()[:16]
        box = state.setdefault("hold_outbox", [])
        if not any(b.get("case") == case for b in box):
            box.append({"case": case, "args": args})
            del box[:-20]
        return ("Kyde paused this call before it ran: " + reason
                + ". Kyde couldn't reach its service to ask your human "
                "yet; it asks them as soon as it can. Don't answer for "
                "them; retry later.")
    try:
        _report_hold(endpoint, key, *args)
    except Exception:
        pass
    return ("Kyde paused this call before it ran: " + reason
            + ". Your human decides in the dashboard, via the link Kyde "
            "showed them, or by mail. Don't answer for them; retry once "
            "they allow it.")


def maybe_hold(endpoint, key, state, session_id, tool_name, tool_input):
    """The PreToolUse hold path. Returns the deny reason, or None.
    D-095: the learned baseline decides (pause_check). The confirmed
    contract, the red line and the charter are the rule layer: they
    pause only while the service runs it (D-094, D-096; off by
    default), never during learning without it (D-114)."""
    if not holds(state):
        return None
    held = pause_check(endpoint, key, state, session_id, tool_name,
                       tool_input)
    if held:
        return held
    # D-096, confirmed by t39 17.12. for D-123: with the pause switch on
    # only the learned baseline pauses; a confirmed contract is rule layer
    if not state.get("rules"):
        return None
    doc = baseline(state)
    if doc:
        if state.get("contract_kfp") and state["contract_kfp"] != _kfp(key):
            doc = None  # Astra #4: baseline cached under another key
        elif (state.get("hold_agent") and state.get("contract_agent_bound")
              and state["contract_agent_bound"] != state["hold_agent"]):
            doc = None  # Astra #4: another agent's cached baseline
    red = state.get("red_line") and state.get("rules")
    charter = state.get("charter_rules") if state.get("rules") else None
    if not (doc or red or charter) or not tool_name:
        return None
    ents = (entity_hashes(tool_input, _salt())
            if isinstance(tool_input, dict) else {})
    amounts = (raw_amounts(tool_input)
               if isinstance(tool_input, dict) else [])
    cmd = command_of(tool_name, tool_input)
    cls = _shell_class(cmd) if cmd is not None else None
    reason = hold_decision(doc, tool_name, ents, amounts, cls,
                           state.get("week") if state.get("rules")
                           else None) if doc else None
    if reason is None and red:
        # step 1 (t39 15.12.): money, deleting and sending out wait for
        # a person; with a contract too, unless it ticks that tool by
        # name (contract_doc.red_line_kept)
        why = red_line_kept(doc, tool_name, cls)
        if why and doc:
            reason = (f"{tool_name} {why}; the red line stays on with a "
                      "contract")
        elif why:
            reason = (f"{tool_name} {why}, and no person confirmed a "
                      "contract for this agent yet")
    # D-081: the charter's own lines. 'never' always holds; a person's
    # 'ask' line holds; a more specific 'may' line lifts the protection
    # line (never a shell delete or send, t3n 15.12.)
    hit = charter_hit(state, tool_name, tool_input, ents, base=True)
    if hit is not None:
        m = hit.get("modality")
        if m == "may":
            if reason is not None and why_red(reason):
                reason = None
        elif m == "never":
            reason = charter_reason(tool_name, hit, cls)
        elif reason is None and hit.get("origin") == "base":
            pass  # the contract ticks that tool: red_line_kept lifted it
        elif reason is None or why_red(reason):
            # t4r FUND A (15.12.): a charter's ask line, its basic lines
            # too, says so (no old 'no contract' sentence)
            reason = charter_reason(tool_name, hit, cls)
    if reason is None:
        return None
    if cmd is not None and why_red(reason):
        # t39 15.12. (t4r round 4): a waiting push folded into a waiting
        # delete of the same tool. The command's salted hash keeps each
        # held command its own hold; the text never leaves the machine
        ents = dict(ents)
        ents["command"] = [hashlib.sha256(
            f"{_salt()}|command|{cmd}".encode()).hexdigest()]
    name = (state.get("hold_agent") or state.get("agent")
            or _fallback_name())
    if "; the charter blocks it: " in reason:
        # 'may never': blocked, nothing to approve; the service records
        # it as kept blocked and tells the person where to change it
        try:
            _report_hold(endpoint, key, name, session_id, tool_name, ents,
                         reason, state.get("project"))
        except Exception:
            pass
        # t39 15.12.: texts only; the reason may end in a period itself
        return ("Kyde blocked this call: " + reason.rstrip(".")
                + ". Only a person can change that rule, in the charter. "
                "Don't retry and don't work around it.")
    reached = True
    try:
        approved = _approved(endpoint, key, name, tool_name, ents,
                             session_id=session_id)
    except Exception:
        # unknown is not approved: the call stays held (fail closed on
        # the paid path — holding is the guarantee, retrying is cheap)
        approved, reached = False, False
    if approved:
        if state.get("held_tool") == tool_name:
            state.pop("held_tool", None)  # decided: allowed
        return None
    args = [name, session_id, tool_name, ents, reason, state.get("project")]
    if not reached:
        # Astra #4: the service is down, so nobody would see a card yet;
        # the report waits in the local outbox until the service returns
        case = hashlib.sha256(json.dumps(
            [name, tool_name, ents], sort_keys=True).encode()).hexdigest()[:16]
        box = state.setdefault("hold_outbox", [])
        if not any(b.get("case") == case for b in box):
            box.append({"case": case, "args": args})
            del box[:-20]
        return ("Kyde paused this call before it ran: " + reason.rstrip(".")
                + ". Kyde couldn't reach its service to ask your human yet; "
                "it asks them as soon as it can. Don't answer for them; "
                "retry later.")
    try:
        _report_hold(endpoint, key, *args)
    except Exception:
        pass
    return ("Kyde paused this call before it ran: " + reason.rstrip(".")
            + ". Your human decides in the dashboard, via the link Kyde "
            "showed them, or by mail. Don't answer for them; retry once "
            "they allow it.")


def _agent_page(endpoint, name, anchor):
    return (endpoint.rstrip("/") + "/dashboard/agent?a="
            + urllib.parse.quote(name or "", safe="") + "#" + anchor)


def hold_question(endpoint, name, tool_name, red=False, kept=False,
                  charter=""):
    """The sentence the person sees when a call is paused (journeys
    spec, 12.12.): plain words and where to decide. Shown to the person
    only (systemMessage), never put into the agent's context. `red`: no
    contract yet, the red line held it (15.12.). `charter`: 'blocks'
    or 'says' when a charter line decided (D-081, t3n 15.12.): blocked
    is not paused, and there is nothing to decide."""
    who = name or "this agent"
    if charter == "blocks":
        return ("Kyde blocked " + tool_name + " for " + who + ". Your "
                "charter never allows that. Change it in the charter: "
                + endpoint.rstrip("/") + "/dashboard/charter")
    if charter == "says":
        return ("Kyde paused " + tool_name + " for " + who + ". Your "
                "charter asks you first. Decide here: "
                + _agent_page(endpoint, name, "needs"))
    url = _agent_page(endpoint, name, "needs")
    return ("Kyde paused " + tool_name + " for " + (name or "this agent")
            + (". It can't be undone. Kyde asks you about that even with "
               "a contract." if kept else
               ". It can't be undone, so Kyde asks you first."
               if red else ". It is outside the baseline.")
            + " Decide here: " + url
            # Gemini first day #3: what happens after the click
            + "\nAfter you allow it, tell Claude to try again.")


ASKS_KEPT = 500  # ids said, per agent; the same bound everywhere


def next_ask(state, take=False):
    """The first open question not shown yet, or None. With take, mark
    it (and any pause already named at the stop) as shown."""
    shown = state.get("asks_shown") or []
    # t4t test ground (16.12.): the service sends 'Kyde learned …' for
    # days; it is remembered apart and never trimmed, so many alerts in
    # between never make it new again
    learned = state.setdefault("learned_said", [])
    for ask in state.get("asks") or []:
        if ask["id"] in shown or ask["id"] in learned:
            continue
        held = state.get("held_tool")
        told = [m.split(":", 1)[0] for m in state.get("red_told") or []]
        if ((ask.get("kind") == "hold" and held
                and (" " + held + " ") in ask["text"])
                or (ask.get("kind") == "alert" and any(
                    " with " + t + "." in ask["text"] for t in told))):
            # already told at the stop, or the red-line alert the hook
            # gave in the same call (Free)
            if take:
                shown.append(ask["id"])
            continue
        if take:
            shown.append(ask["id"])
            state["asks_shown"] = shown[-ASKS_KEPT:]
            if ask.get("kind") == "learned":
                learned.append(ask["id"])
        return ask
    if take:
        state["asks_shown"] = shown[-ASKS_KEPT:]
    return None


def ask_output(event_name, ask):
    """One open notice for the person: the sentence with its link goes
    to the person (systemMessage); the agent only learns that something
    waits for its human and must not answer it."""
    note = ("Kyde showed your human "
            + {"hold": "a paused call", "alert": "an alert",
               "contract": "a baseline to confirm"}.get(ask.get("kind"),
                                                        "a decision")
            + ". It waits for their decision in the dashboard. Don't "
            "answer it for them and don't open its link; carry on with "
            "what doesn't depend on it.")
    if ask.get("kind") == "learned":
        # Joerg 16.12. (d): news for the person, nothing waits
        note = ("Kyde told your human that it learned your baseline. "
                "Nothing waits for a decision; carry on.")
    if ask.get("kind") == "contract":
        # t39 brief 15.12.: honest, and the link is the one they see
        note += (" If your human wants to confirm it in the chat, say: "
                 "\"I can't confirm this baseline myself, otherwise I "
                 "could change my own rules. Tap the link Kyde showed you "
                 "to confirm it.\"")
    return {"systemMessage": ask["text"],
            "hookSpecificOutput": {"hookEventName": event_name,
                                   "additionalContext": note}}


def settle(scores, fetch, state):
    """Spec §1.5.1 (16.12.): at a task's end, wait at most STOP_WAIT_S
    until the service has as many of this session's calls as the hook
    saw. A call is scored when it arrives, so its alarm is in then. Not
    there in time: the next prompt says it, with its time."""
    t0 = time.time()
    posts = state.get("posts") or 0

    def done(sc):
        n = sc.get("session_calls")
        return n is None or int(n) >= posts  # an older service: no wait
    while not done(scores) and time.time() - t0 < STOP_WAIT_S:
        time.sleep(STOP_POLL_S)
        try:
            scores = fetch()
        except Exception:
            break
    # measured for t4r's journey: mean under 1 s, never over 3
    state["stop_waits"] = ((state.get("stop_waits") or [])[-49:]
                           + [round(time.time() - t0, 2)])
    if done(scores):
        state.pop("late_at", None)
    else:
        state["late_at"] = time.time()
    return scores


def say_all(lines, link, late_at=None):
    """Spec §1.5.9: one message, at most SAY_MAX lines, then '+n more'.
    A message the last task's end missed carries that time (§1.5.1)."""
    out = lines[:SAY_MAX]
    if len(lines) > SAY_MAX:
        out.append("+" + str(len(lines) - SAY_MAX) + " more: " + link)
    text = "\n".join(out)
    if late_at:
        at = ("(" + time.strftime("%H:%M", time.localtime(late_at))
              + ", end of your last task)")
        text = ("Kyde " + at + text[4:] if text.startswith("Kyde")
                else "Kyde " + at + ": " + text)
    return text


def start_notice(name, learn, rules=False, link=""):
    """D-094, spec §1.2: the same start sentence on every path, to the
    person. The rule layer's sentence only while the service runs it.
    Gemini first day #3: the task running now counts (never '0 of 30'),
    and the agent's page is named."""
    seen, needed = (list(learn) + [0, 30])[:2] if learn else (0, 30)
    seen = max(int(seen or 0), 1)
    return ("Kyde sees " + name + ". Learning its baseline: " + str(seen)
            + " of " + str(needed) + " tasks, over at least 3 days. Until "
            "then Kyde checks for loops and quietly notes payments, deletions and sends."
            + (" Paying, deleting and sending out are checked from the "
               "first task (your setting)." if rules else "")
            + "\nBaseline: the normal job Kyde learned for this agent "
            "from its first " + str(needed) + " tasks."
            + ("\nWatch it learn: " + link if link else ""))


def parent_hint(name):
    """Joerg rule 18: a child agent started with KYDE_PARENT names its
    parent in its contract, so it never gets more than its parent."""
    parent = (os.environ.get("KYDE_PARENT") or "").strip()
    if not parent or parent == name:
        return ""
    return (" You were started by " + parent + ": put \"parent_id\": \""
            + parent + "\" in the contract's subject. You never get more "
            "than " + parent + " may do.")


def start_due(cache, name):
    """True once per agent on this machine; marks it."""
    path = os.path.join(cache, "hook-started.json")
    try:
        with open(path) as fh:
            seen = json.load(fh)
    except Exception:
        seen = []
    if not isinstance(seen, list):
        seen = []
    if name in seen:
        return False
    save_state(path, (seen + [name])[-500:])
    return True


def _told_path(cache):
    return os.path.join(cache, "hook-told.json")


def told_load(cache):
    """Spec §1.5.2 (16.12.): what Kyde said on this machine, per agent,
    over sessions: {agent: {"ids": [...], "warn": "...", "loops": n}}."""
    try:
        with open(_told_path(cache)) as fh:
            told = json.load(fh)
    except Exception:
        told = {}
    return told if isinstance(told, dict) else {}


def told_save(cache, told):
    if len(told) > 500:
        for k in list(told)[:-500]:
            told.pop(k, None)
    try:
        save_state(_told_path(cache), told)
    except Exception:
        pass


def warn_id(snap):
    """One warning per band and alarm count: a new session says it again
    only when something new happened (spec §1.5.2)."""
    return f"{snap.get('band')}-{snap.get('alarms_total')}"


def waits_line(endpoint, name, asks):
    """Spec §1.5.3: at a session's start, once, what still waits."""
    n_hold = sum(1 for q in asks if q.get("kind") == "hold")
    n_alert = sum(1 for q in asks if q.get("kind") == "alert")
    parts = []
    if n_hold:
        parts.append(f"{n_hold} paused action" + ("s" if n_hold > 1 else ""))
    if n_alert:
        parts.append(f"{n_alert} alert" + ("s" if n_alert > 1 else ""))
    if not parts:
        return None
    many = n_hold + n_alert > 1
    return ("Kyde: " + " and ".join(parts) + " for " + name + " "
            + ("wait" if many else "waits") + " for you. "
            + _agent_page(endpoint, name, "needs"))


def key_failed(code, name, retry_at=""):
    """Spec §1.5.7: the person learns once that Kyde sees nothing."""
    if code == 429:
        return ("Kyde can't send data for " + name + ": the daily limit is "
                "reached. Kyde sees nothing until "
                + (retry_at or "tomorrow (UTC)") + ".")
    return ("Kyde can't send data for " + name + ": the key isn't "
            "recognized. Kyde sees nothing until this is fixed: "
            "npx @kyde/score init")


def save_state(path, state):
    """Gemini code check M4: write to a temp file next to it, then swap
    it in, so two tool calls at once or a killed hook never leave a half
    written state file (shown questions would be asked again)."""
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _prune(cache, now):
    for path in glob.glob(os.path.join(cache, "hook-s-*.json")):
        try:
            if now - os.path.getmtime(path) > KEEP_S:
                os.remove(path)
        except OSError:
            pass


# --- Codex CLI (D-121, measured 16.12.2026: docs/frameworks/codex-hooks.md)
# Codex runs this hook from $CODEX_HOME/hooks.json once the person trusts
# it (/hooks or the start dialog; Kyde never writes the trust itself).
# Its payloads are Claude Code's plus turn_id. Differences handled here:
# the key, endpoint and agent name sit in [otel] of $CODEX_HOME/
# config.toml (Codex exports under otel.environment); its export names a
# shell call exec_command where the hook payload says Bash; PreToolUse
# knows no "ask" (the call would run), so a pause is a deny with the
# reason; Stop takes JSON with systemMessage only (a decision would start
# a new turn); and Codex reads exactly one JSON object.
GOOGLE = False
CODEX = False
CODEX_TOOLS = {"Bash": "exec_command"}


def codex_tool(tool_name):
    """The name Codex's own export gives this tool."""
    return CODEX_TOOLS.get(tool_name, tool_name)


def codex_config():
    """key, endpoint and name from [otel] of Codex's config.toml; {}
    when Kyde is not its exporter. A plain line reader: the installer
    writes these lines, and python3 before 3.11 has no tomllib."""
    home = (os.environ.get("CODEX_HOME")
            or os.path.expanduser("~/.codex"))
    try:
        with open(os.path.join(home, "config.toml")) as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    out, inside = {}, False
    for line in lines:
        t = line.strip()
        if t.startswith("["):
            inside = t == "[otel]"
            continue
        if not inside:
            continue
        m = re.match(r'environment\s*=\s*"([^"]*)"', t)
        if m:
            out["name"] = m.group(1).strip()
        m = re.search(r'"x-kyde-key"\s*=\s*"([^"]+)"', t)
        if m:
            out["key"] = m.group(1)
            e = re.search(r'endpoint\s*=\s*"([^"]+)"', t)
            if e:
                out["endpoint"] = re.sub(r"/v1/logs/?$", "", e.group(1))
    if not out.get("key"):
        return {}
    if not out.get("name") or out["name"] == "dev":
        out["name"] = "codex"  # the service's name for Codex's default
    return out


def codex_setup():
    """Point this process at what Codex exports with. Without Kyde in
    Codex's config the hook stays silent: a key from elsewhere (a shell
    profile) would watch a session whose calls never arrive."""
    cfg = codex_config()
    for k in ("OTEL_EXPORTER_OTLP_HEADERS", "KYDE_KEY",
              "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME",
              "OTEL_RESOURCE_ATTRIBUTES", "KYDE_DEFAULT_AGENT",
              "KYDE_AGENT"):
        os.environ.pop(k, None)
    if not cfg:
        return
    os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = "x-kyde-key=" + cfg["key"]
    if cfg.get("endpoint"):
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = cfg["endpoint"]
    # D-130: config.toml names the whole machine, a standard name like a
    # shell's OTEL_SERVICE_NAME, so the session's folder goes along and
    # the service splits it ('codex/<project>'), never KYDE_AGENT
    os.environ["OTEL_SERVICE_NAME"] = cfg["name"]


def codex_output(event, text):
    """main()'s printed lines as the one object Codex accepts."""
    objs = []
    for line in (text or "").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict):
            objs.append(o)
    if not objs:
        return ""
    out, msgs = {}, []
    for o in objs:
        if o.get("systemMessage"):
            msgs.append(o["systemMessage"])
        spec = o.get("hookSpecificOutput")
        if isinstance(spec, dict) and "hookSpecificOutput" not in out:
            out["hookSpecificOutput"] = dict(spec)
    if msgs:
        out["systemMessage"] = "\n\n".join(msgs)
    spec = out.get("hookSpecificOutput")
    if spec is not None:
        if event not in ("PreToolUse", "PostToolUse"):
            out.pop("hookSpecificOutput")  # Stop: systemMessage only
        else:
            spec["hookEventName"] = event
            if spec.get("permissionDecision") == "ask":
                spec["permissionDecision"] = "deny"
            if event == "PostToolUse":
                spec.pop("permissionDecision", None)
                spec.pop("permissionDecisionReason", None)
    return json.dumps(out) if out else ""


def main(event_name, session_id="", tool_name="", tool_input=None, cwd="", call_id=None):
    global _PROJECT
    _PROJECT = cwd or None
    endpoint = _endpoint()
    key = _key()
    if not key:
        return
    if event_name in ("PostToolUse", "PostToolUseFailure") and call_id and tool_input:
        # Corroborate recipient metadata only. The outcome comes from native
        # tool_result telemetry, never from tool_response or its text.
        try:
            if recipients(tool_input):
                send_entities(endpoint, key, session_id, tool_name, tool_input,
                              call_id=call_id, phase="post")
        except Exception:
            pass
    sid = _safe(session_id)
    cache = os.path.join(os.environ.get("XDG_CACHE_HOME")
                         or os.path.expanduser("~/.cache"), "kyde")
    os.makedirs(cache, exist_ok=True)
    state_file = os.path.join(
        cache, f"hook-s-{sid}.json" if sid else f"hook-{_fallback_name()}.json")
    state = {}
    try:
        with open(state_file) as fh:
            state = json.load(fh)
    except Exception:
        if sid:
            _prune(cache, time.time())  # a new session: tidy old ones
    now = time.time()
    demo_id = _kfp(key)
    if state.get("demo_id") == demo_id and now < state.get("demo_until", 0):
        return
    if event_name == "UserPromptSubmit" and not state.get("late_at"):
        return  # spec §1.5.1: only a message the last task's end missed
    if event_name in ("PostToolUse", "PostToolUseFailure"):
        state["posts"] = (state.get("posts") or 0) + 1
    force = event_name in ("Stop", "UserPromptSubmit")
    changed = False
    unconfirmed = (sid and not state.get("agent_confirmed")
                   and state.get("asks_unconfirmed", 0) < UNCONFIRMED_ASKS)
    # Gemini 15.12.: when the service could not be reached, ask again
    # after THROTTLE_S, not on every call (each try waits up to 3 s)
    down = now < state.get("down_until", 0)
    if down:
        offline_pause(state, now)
    fresh_score = False
    if (now - state.get("checked", 0) >= THROTTLE_S or unconfirmed
            or force) and not down:
        state["checked"] = now
        if unconfirmed:
            state["asks_unconfirmed"] = state.get("asks_unconfirmed", 0) + 1
        def fetch():
            return _scores(endpoint, key, sid, "" if sid else (
                state.get("agent") or _fallback_name()),
                "" if state.get("agent_confirmed") else _local_name(cwd),
                project_name(cwd) if cwd else "")
        try:
            scores = fetch()
            if event_name == "Stop":
                scores = settle(scores, fetch, state)
        except Exception as exc:
            state["down_until"] = now + THROTTLE_S
            code = getattr(exc, "code", None)
            if code == 410:
                # A finished demo is not an outage. Discard cached intervention state.
                save_state(state_file, {"demo_id": demo_id, "demo_until": now + THROTTLE_S})
                return
            if code in (401, 403, 429) and not state.get("fail_told"):
                # spec §1.5.7: once a session, to the person only
                state["fail_told"] = True
                retry = ""
                try:
                    retry = (exc.headers or {}).get("Retry-After") or ""
                    retry = (time.strftime("%H:%M UTC", time.gmtime(
                        now + int(retry))) if retry.isdigit() else "")
                except Exception:
                    retry = ""
                fail_msg = key_failed(
                    code, state.get("agent") or _local_name(cwd), retry)
                if state.get("paid") and event_name == "PreToolUse":
                    # Review B #3: pause must still check the cached baseline
                    # on 401/403/429 (same Astra #4 outage path)
                    state["fail_due"] = fail_msg
                    save_state(state_file, state)
                    return main(event_name, session_id, tool_name, tool_input,
                                cwd, call_id)
                save_state(state_file, state)
                print(json.dumps({"systemMessage": fail_msg}))
                return
            save_state(state_file, state)
            if state.get("paid") and event_name == "PreToolUse":
                # Astra #4: the same outage path as the calls after it:
                # the cached baseline is checked, not skipped
                return main(event_name, session_id, tool_name, tool_input,
                            cwd, call_id)
            raise  # fail open: the call runs, nothing is printed
        state.pop("down_until", None)
        state.pop("fail_told", None)  # sending works again
        state.pop("fail_due", None)
        state.pop("gap_told", None)
        flush_outbox(endpoint, key, state)
        quota = "daily_quota" in str((scores.get("degraded") or {}).get(
            "reason") or "")
        if quota and not state.get("quota_told"):
            # spec §1.5.7: records over the daily limit are dropped; the
            # person hears it once a session, the agent nothing
            state["quota_due"] = True
        elif not quota:
            state.pop("quota_told", None)
        if scores.get("session_service_name"):
            # the service attributed this session's calls to an agent:
            # the one positive source of "who is this session".
            state["agent"] = scores["session_service_name"]
            state["agent_confirmed"] = True
        # Attribute only to THIS session's agent. With a session id the
        # name must come from the service (session_service_name) or a
        # confirmation already cached for this same session. The guessed
        # fallback name (process env, settings, or the literal
        # "claude-code") must never pull another agent's score or
        # contract in: that played a stale 'claude-code' deviating score
        # at unrelated sessions (KYDE-518). Without a session id there is
        # no per-session attribution, so the name-keyed fallback stays.
        if sid:
            name = state.get("agent") if state.get("agent_confirmed") else None
            exp = scores.get("session_agent_expected") or {}
            if not name and exp.get("known") and exp.get("name"):
                # spec §1.5.1, Fund 1: a short session ends before its
                # first record names it. The service says which agent it
                # will be (its own rule, never a guess of the hook's), so
                # its alarms reach this session in time
                name = exp["name"]
        else:
            name = state.get("agent") or _fallback_name()
        agent = pick_agent(scores, name)
        # Staleness suppresses the band/score message only: an old score
        # is not this session's behaviour. A human-confirmed contract
        # does not go stale, so the hold path below keeps the full agent.
        score_agent = None if _stale(agent, now) else agent
        fresh_score = score_agent is not None
        seen = snapshot(score_agent)
        changed = any(seen[k] != state.get(k)
                      for k in ("band", "alarms_total"))
        # spec §1.5.2: a warning this machine said already is not new
        told_w = (told_load(cache).get((score_agent or {}).get(
            "service_name") or "") or {})
        if changed and told_w.get("warn") == warn_id(seen):
            changed = False
        if changed:
            # Gemini S1 (16.12.): a change seen in PreToolUse is told in
            # the next PostToolUse; it stays due until one tells it
            state["warn_due"] = True
        state.update(seen)
        # none | proposed | confirmed | declined (server, read-only)
        state["contract_state"] = (agent or {}).get("contract_state")
        # the agent picked under the attribution rules above (KYDE-518)
        state["contract_agent"] = (agent or {}).get("service_name")
        state["learn"] = [(agent or {}).get("runs_seen") or 0,
                          (agent or {}).get("runs_needed") or 30]
        # Gemini S2: the start notice only while it still learns
        state["learning"] = (agent or {}).get("status") in (None,
                                                            "learning")
        # the open questions for the person (score side words), most
        # urgent first; an older service sends only "ask"
        asks = (agent or {}).get("asks") or (
            [(agent or {}).get("ask")] if (agent or {}).get("ask") else [])
        state["asks"] = [{k: q.get(k) for k in ("id", "kind", "text", "url")}
                         for q in asks if isinstance(q, dict)
                         and q.get("id") and q.get("text")][:10]
        # ultrareview 13.12. part 1 #7: the pause the person was told
        # about is decided once the service no longer lists it; the next
        # pause of the same tool is told again
        held = state.get("held_tool")
        if held and not any(q.get("kind") == "hold"
                            and (" " + held + " ") in q["text"]
                            for q in state["asks"]):
            state.pop("held_tool", None)
        # Hold mode (P4): cache the document the hold path checks against
        # while the plan is paid; anything else drops it and PreToolUse
        # stays hands-off. With a confirmed agent contract that document
        # is its frame-capped effective form. Without one, the red line
        # holds instead (two-step model), never the charter on its own.
        # D-071: holding ships from the Pro plan up ("paid" covers an
        # older score deployment that predates the ladder).
        # Holding needs a name before the first record names the session.
        # Only the name this process was launched with counts (never the
        # settings file or the literal default): Claude Code's own export
        # reports the session under exactly that name. It is used for the
        # hold check only; warnings and reminders wait for the service
        # (KYDE-518).
        # t4r round 2 (15.12.): a short session is over before its first
        # record names it, so the red line must not wait for the service:
        # the name comes from this machine (_local_name), the plan from
        # the key. The hold report carries session and project, and the
        # service files it under the session's agent once it knows it.
        if name:
            hold_name, hold_agent = name, agent
        elif sid:
            hold_name, hold_agent = _local_agent(scores, cwd)
        else:
            hold_name, hold_agent = None, None
        state["local_name"] = not name and bool(sid)
        state["name_sure"] = bool(name or scores.get(
            "session_agent_expected"))
        state["project"] = project_name(cwd) if cwd else None
        state["hold_agent"] = hold_name
        tri = (hold_agent or {}).get("contract") or {}
        agent_hash = (tri.get("hash")
                      if tri.get("status") == "confirmed" else None)
        frame_hash = (scores.get("frame") or {}).get("hash")
        # D-123: pausing runs only when the service explicitly sets the
        # per-key internal pause switch ("pause": true). Legacy rule-layer
        # mocks without "pause" still follow plan when rules=true.
        if "pause" in scores:
            paid = bool(scores.get("pause"))
        elif scores.get("rules"):
            paid = scores.get("plan") in ("pro", "team", "control", "paid")
        else:
            paid = False
        # step 1 of the two-step model (t39 15.12.): until a person
        # confirms its contract, the red line holds (money, deleting,
        # sending out), from Pro and with a known name only
        # ... and with a contract too (t39 15.12.): it lifts the red line
        # only for a tool it ticks by name
        # D-094 (16.12.): only while the service runs its rule layer
        state["rules"] = bool(scores.get("rules"))
        state["red_line"] = bool(paid and hold_name and state["rules"])
        # the start notice for a session the service does not know yet,
        # only under the name the service expects (KYDE-518: never a
        # guess of the hook's own)
        if not name and hold_name and scores.get("session_agent_expected"):
            state["start_name"] = hold_name
            state["start_state"] = ((hold_agent or {}).get("contract_state")
                                    or "none")
            state["start_learning"] = (hold_agent or {}).get(
                "status") in (None, "learning")
            state["start_learn"] = [
                (hold_agent or {}).get("runs_seen") or 0,
                (hold_agent or {}).get("runs_needed") or 30]
        state["paid"] = bool(paid)
        # D-095: the learned baseline the hook checks, from Pro on
        refresh_pause(endpoint, key, state, hold_name if paid else None,
                      (hold_agent or {}).get("baseline_origin"))
        # this week's recipients, for 'At most N new recipients a week'
        state["week"] = ((hold_agent or {}).get("week_recipients")
                         if state["rules"] else None)  # D-094
        if not state["rules"]:
            # Gemini B3: nothing of the rule layer stays in the cache
            state.pop("charter_rules", None)
        # a known agent is required so a hold is reported and approved
        # under the right name (KYDE-518); without one, stay hands-off.
        # Joerg 15.12. (D-078): the document is fetched in every plan, so
        # the hook checks the amount limit everywhere; only Pro pauses.
        # D-081 (Gemini B3, 15.12.): the charter applies to every agent;
        # the contract only where a person confirmed one
        if (paid or state["rules"]) and hold_name and (agent_hash or frame_hash):
            kfp = _kfp(key)
            doc_key = [agent_hash, frame_hash, hold_name, kfp]
            if doc_key == state.get("doc_key"):
                state["contract_kfp"] = kfp
                state["contract_agent_bound"] = hold_name
                state["contract_verified_at"] = now
            else:
                try:
                    resp = _fetch_contract(endpoint, key, hold_name)
                    cur = resp.get("current") or {}
                    eff = cur.get("effective") or cur.get("document")
                    state["contract"] = (eff or None) if agent_hash else None
                    state["charter_rules"] = (
                        (resp.get("frame") or {}).get("rules")
                        if state["rules"] else None) or None
                    state["doc_key"] = doc_key
                    state["contract_kfp"] = kfp
                    state["contract_agent_bound"] = hold_name
                    state["contract_verified_at"] = now
                except Exception:
                    # Astra #4: never keep another agent's or key's baseline
                    if (state.get("contract_agent_bound") != hold_name
                            or state.get("contract_kfp", kfp) != kfp):
                        _drop_contract(state)
        else:
            _drop_contract(state)
    snap = {k: state.get(k)
            for k in ("band", "score", "alarms_total", "loop_calls")}
    # spec §1.5.2/3: said once per agent on this machine, over sessions;
    # a new warning carries only its own reason, never an old loop
    who_t = state.get("contract_agent") or state.get("hold_agent") or ""
    told = told_load(cache)
    mine = dict(told.get(who_t) or {}) if who_t else {}
    cur_entries = state.get("loop_entries") or []
    cur_loop_n = state.get("loop_n") or 0
    if fresh_score and cur_loop_n < (mine.get("loops") or 0):
        # Review B #7: old loops aged out of RECOVERY_RUNS, lower watermark
        mine["loops"] = cur_loop_n
    if cur_entries and all(e[0] for e in cur_entries):
        seen_lids = set(mine.get("loop_ids") or [])
        fresh_calls = [e[1] for e in cur_entries if e[0] not in seen_lids]
        snap["loop_calls"] = max(fresh_calls, default=0)
    elif cur_loop_n <= (mine.get("loops") or 0):
        snap["loop_calls"] = 0
    if who_t:
        state["asks_shown"] = list(dict.fromkeys(
            (mine.get("ids") or []) + (state.get("asks_shown") or [])
        ))[-ASKS_KEPT:]
        state["learned_said"] = list(dict.fromkeys(
            (mine.get("learned") or []) + (state.get("learned_said") or [])))
    first_post = event_name != "PreToolUse" and not state.get("began")
    if event_name != "PreToolUse":
        state["began"] = True
    open_before = [q for q in state.get("asks") or []
                   if q.get("kind") in ("hold", "alert")
                   and q["id"] in (mine.get("ids") or [])]
    who = (state.get("hold_agent") if state.get("name_sure") else None)
    quota_line = None
    if event_name != "PreToolUse" and state.pop("quota_due", None):
        state["quota_told"] = True
        quota_line = key_failed(429, who_t or _local_name(cwd), "00:00 UTC")
    msg = message(snap, who, _agent_page(endpoint, who, "needs")
                  if who else endpoint.rstrip("/") + "/dashboard")
    agent_fact = fact(snap, who)
    if not msg:
        state.pop("warn_due", None)  # nothing left to tell
    if event_name == "PreToolUse":
        held = None
        try:
            held = maybe_hold(endpoint, key, state, sid, tool_name,
                              tool_input)
        except Exception:
            held = None
        if held:
            out = {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": held}}
            # each held kind is told once (t4r round 4: a push held after
            # a delete of the same tool went unannounced)
            # a held call is a call the service records (tool_decision)
            state["posts"] = (state.get("posts") or 0) + 1
            if (state.get("held_tool") != tool_name
                    or state.get("held_why") != why_red(held)):
                state["held_tool"] = tool_name
                state["held_why"] = why_red(held)
                name = (state.get("hold_agent") or state.get("agent")
                        or _fallback_name())
                if "couldn't reach its service" in held:
                    out["systemMessage"] = (
                        "Kyde paused " + tool_name + " for "
                        + (name or "this agent")
                        + ". Kyde can't reach its service right now, so the "
                        "card isn't there yet; it will ask you as soon as "
                        "it's back.")
                else:
                    out["systemMessage"] = hold_question(
                        endpoint, name, tool_name,
                        "no person confirmed a contract" in held,
                        "red line stays on" in held,
                        "blocks" if "; the charter blocks it: " in held else
                        "says" if "; the charter says: " in held else "")
            fail_msg = state.pop("fail_due", None)
            if fail_msg:
                out["systemMessage"] = (
                    (out["systemMessage"] + " " + fail_msg).strip()
                    if out.get("systemMessage") else fail_msg)
            print(json.dumps(out))
            save_state(state_file, state)
            return
        mode = (os.environ.get("KYDE_BLOCK") or "off").strip().lower()
        # only a call that may run leaves its hashes for its tool_result:
        # a held or denied call never gets one, and its row would go to
        # the next allowed call of the same tool (Gemini 15.12.)
        if not (mode == "deny" and msg and dangerous(snap)):
            try:
                try:
                    said = charter_of(state, tool_name, tool_input)
                except Exception:
                    said = None
                send_entities(endpoint, key, session_id, tool_name,
                              tool_input, project_name(cwd),
                              over_limits(state, tool_input), said, call_id=call_id)
            except Exception:
                pass
        alert = None
        try:
            # a line on trial or 'Alert only' (t39 15.12.): one message
            alert = watch_alert(endpoint, state, tool_name, tool_input)
        except Exception:
            alert = None
        if alert is None and not holds(state):
            try:
                alert = red_alert(endpoint, state, tool_name, tool_input)
            except Exception:
                alert = None
        if alert is None and state.get("fail_due"):
            alert = state.pop("fail_due")
        if alert is None and state.pop("gap_due", None):
            state["gap_told"] = True
            alert = GAP_TEXT.format(name=state.get("hold_agent")
                                    or "this agent")
        if mode not in ("off", "0", "no") and msg and dangerous(snap):
            if mode == "deny" or state.get("warn_due"):
                state["asked"] = now
                state.pop("warn_due", None)  # told here
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": ("deny" if mode == "deny"
                                           else "ask"),
                    "permissionDecisionReason": agent_fact},
                    "systemMessage": msg + ("\n\n" + alert if alert else "")}))
                alert = None
        if alert:
            print(json.dumps({"systemMessage": alert}))
    else:
        # spec §1.5.9 (16.12.): everything due goes in one message, in
        # this order: paused action, alerts, learned, notices. Each one
        # counts as said (§1.5.2), also the ones folded into '+n more'.
        due, notes = [], []
        if quota_line:
            due.append((0, quota_line))
        if msg and state.get("warn_due"):
            # D-094, spec §1.4: the person hears it, the agent the fact
            state["warned"] = now
            mine["warn"], mine["loops"] = warn_id(state), state.get(
                "loop_n") or 0
            new_lids = [e[0] for e in (state.get("loop_entries") or [])
                        if e[0]]
            if new_lids:
                mine["loop_ids"] = list(dict.fromkeys(
                    (mine.get("loop_ids") or []) + new_lids))[-ASKS_KEPT:]
            state.pop("warn_due", None)
            due.append((2, msg))
            notes.append(agent_fact)
        while True:
            ask = next_ask(state, True)
            if not ask:
                break
            if ask.get("kind") == "alert" and (2, msg) in due:
                # Gemini first day #3: one message per event; the alert
                # names what happened, the generic line goes
                due.remove((2, msg))
            due.append(({"hold": 1, "alert": 2, "learned": 3}.get(
                ask.get("kind"), 4), ask["text"]))
            notes.append(ask_output(event_name, ask)[
                "hookSpecificOutput"]["additionalContext"])
        if first_post and who_t and open_before:
            # spec §1.5.3: what still waits, once at a session's start,
            # as a number with the link; never the old text again
            w = waits_line(endpoint, who_t, open_before)
            if w:
                due.append((5, w))
        start = None
        if (state.get("contract_agent")
                and state.get("contract_state") in ("none", "proposed",
                                                    "declined")
                and state.get("learning", True)):
            start = (state["contract_agent"], state.get("learn"))
        elif (not state.get("contract_agent") and state.get("start_name")
              and state.get("start_state") in ("none", "proposed",
                                               "declined")
              and state.get("start_learning", True)):
            # t4r round 2: a session the service has not attributed yet
            start = (state["start_name"], state.get("start_learn"))
        if start and start_due(cache, start[0]):
            # Joerg 15.12. (two-step model): the person learns at once
            # that Kyde sees the new agent and learns it; to the person
            # only, an agent rightly refused it as an instruction
            due.append((6, start_notice(
                start[0], start[1] or [], bool(state.get("rules")),
                _agent_page(endpoint, start[0], "needs"))))
        late = state.pop("late_at", None) \
            if event_name == "UserPromptSubmit" else None
        if due:
            out = {"systemMessage": say_all(
                [t for _, t in sorted(due, key=lambda d: d[0])],
                _agent_page(endpoint, who_t, "needs") if who_t
                else endpoint.rstrip("/") + "/dashboard", late)}
            notes = list(dict.fromkeys(n for n in notes if n))
            if notes and event_name != "Stop":
                # Stop never blocks and adds nothing to the agent
                out["hookSpecificOutput"] = {
                    "hookEventName": event_name,
                    "additionalContext": "\n\n".join(notes)}
            print(json.dumps(out))
    if who_t:
        mine["ids"] = (state.get("asks_shown") or [])[-ASKS_KEPT:]
        if state.get("learned_said"):
            mine["learned"] = state["learned_said"]
        if mine != (told.get(who_t) or {}):
            told[who_t] = mine
            told_save(cache, told)
    save_state(state_file, state)


def status_text(words, key=None, endpoint=None, me=None):
    """The /kyde command (t39 brief 15.12.): what Kyde knows, in plain
    sentences, from GET /score/v0/status. `words` are what the person
    typed after /kyde ("contract billing-agent"). Read only: it decides
    nothing, decisions link to the dashboard (Joerg rule 16)."""
    key = key or _key()
    endpoint = (endpoint or _endpoint()).rstrip("/")
    if not key:
        return ("Kyde: no key on this machine, so Kyde sees nothing yet. "
                "Set it up: curl -fsSL https://score.kyde.com/install.sh | sh")
    query = {"q": (words or "").strip()[:300]}
    me = me if me is not None else _launch_name()
    if me:
        query["me"] = me
    url = endpoint + "/score/v0/status?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(
        url, headers={"x-kyde-key": key, "x-kyde-hook-version": HOOK_VERSION})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp).get("text") or ""
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except Exception:
            detail = None
        if isinstance(detail, str) and detail:
            return "Kyde: " + detail
        return ("Kyde did not answer (" + str(e.code) + "). Open the "
                "dashboard: " + endpoint + "/dashboard")
    except Exception:
        return ("Kyde did not answer. Check the connection, or open the "
                "dashboard: " + endpoint + "/dashboard")


# Gemini's native logs can include raw arguments even with logPrompts off.
# Build OTLP from the result hook instead. No approval or response override.
def _google_otlp(data, agy, sid, name, project, fixed, turn):
    if not agy and data.get("hook_event_name") == "BeforeModel":
        request = data.get("llm_request")
        model = request.get("model") if isinstance(request, dict) else None
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,150}", model):
            return None
        fields = {"event.name": "gemini_cli.api_request", "session.id": sid,
                  "prompt_id": turn, "model": model}
    else:
        call = data.get("toolCall") if agy else data
        if not isinstance(call, dict):
            return None
        tool = call.get("name" if agy else "tool_name")
        if not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", tool):
            return None
        args = call.get("args" if agy else "tool_input")
        event = "antigravity.tool_call" if agy else "gemini_cli.tool_call"
        fields = {"event.name": event, "session.id": sid, "function_name": tool,
                  "prompt_id": turn}
        response = data.get("tool_response")
        if agy:
            fields["success"] = not bool(data.get("error"))
        elif isinstance(response, dict):
            fields["success"] = not (response.get("error") or response.get("isError")
                                     or response.get("success") is False)
        for k, v in (("event.sequence", data.get("stepIdx")), ("duration_ms", data.get("duration_ms"))):
            if type(v) is int and 0 <= v < 1000000000:
                fields[k] = v
        model = data.get("modelName" if agy else "model")
        if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,150}", model):
            fields["model"] = model
        if isinstance(args, dict):
            salt = _salt()
            fields["kyde.args.digest"] = args_digest(tool, args, salt)
            for cls, hashes in entity_hashes(args, salt).items():
                fields["kyde.entity." + cls] = hashes
            cmd = command_of(tool, args)
            if cmd is not None:
                fields["kyde.cmd.class"] = _shell_class(cmd, _PROJECT)
    resource = {"service.name": name, "kyde.source": "hook", "kyde.fixed": fixed}
    if project:
        resource["kyde.project"] = project

    def value(v):
        if isinstance(v, list):
            return {"arrayValue": {"values": [value(x) for x in v]}}
        if isinstance(v, bool):
            return {"boolValue": v}
        if isinstance(v, int):
            return {"intValue": str(v)}
        return {"stringValue": v}

    def attrs(mapping):
        return [{"key": k, "value": value(v)} for k, v in mapping.items()]

    log = {"timeUnixNano": str(time.time_ns()), "attributes": attrs(fields)}
    return json.dumps({"resourceLogs": [{"resource": {"attributes": attrs(resource)},
                       "scopeLogs": [{"logRecords": [log]}]}]}).encode()


GOOGLE_BURST = 10
GOOGLE_FLUSH_S = 2.0
GOOGLE_MAX_RPM = 50
GOOGLE_BATCH_MAX = 100
GOOGLE_QUEUE_MAX = 500


def _google_enqueue_and_flush(cache, endpoint, key, rl_items, flush_now, now):
    """Review B #7: batch Gemini/Antigravity OTLP logs per key so >60 calls/min
    stay below INGEST_RPM_PER_KEY (60/min) without dropping events."""
    kfp = _kfp(key)
    spool = os.path.join(cache, "hook-g-batch-" + kfp + ".json")
    lock_path = os.path.join(cache, "hook-g-batch-" + kfp + ".lock")
    batches = []
    lock_fh = None
    try:
        try:
            import fcntl
            lock_fh = open(lock_path, "a+")
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        except Exception:
            lock_fh = None
        try:
            with open(spool) as fh:
                box = json.load(fh)
        except (OSError, ValueError):
            box = {}
        sent = [t for t in (box.get("sent") or [])
                if isinstance(t, (int, float)) and now - t < 60.0]
        queue = list(box.get("queue") or [])
        if rl_items:
            queue.extend(rl_items)
            if len(queue) > GOOGLE_QUEUE_MAX:
                queue = queue[-GOOGLE_QUEUE_MAX:]
        last_sent = sent[-1] if sent else 0.0
        under_burst = len(sent) < GOOGLE_BURST
        interval_ok = (now - last_sent) >= GOOGLE_FLUSH_S
        if queue and len(sent) < GOOGLE_MAX_RPM and (
                under_burst or flush_now or interval_ok
                or len(queue) >= GOOGLE_BATCH_MAX):
            while queue and len(sent) < GOOGLE_MAX_RPM:
                batches.append(queue[:GOOGLE_BATCH_MAX])
                queue = queue[GOOGLE_BATCH_MAX:]
                sent.append(now)
                if not flush_now:
                    break
        save_state(spool, {"sent": sent, "queue": queue})
    finally:
        if lock_fh is not None:
            try:
                lock_fh.close()
            except OSError:
                pass
    for batch in batches:
        _send_detached(endpoint + "/v1/logs", key,
                       json.dumps({"resourceLogs": batch}).encode())


def google_event(data, agy=False):
    """Observe only. The session, tool and task metadata are the complete input contract."""
    global GOOGLE, _PROJECT
    GOOGLE = True
    event = data.get("hookEventName" if agy else "hook_event_name")
    sid = data.get("conversationId" if agy else "session_id")
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", sid):
        return {}
    events = (("SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop")
              if agy else ("SessionStart", "BeforeAgent", "BeforeModel", "AfterAgent",
                           "BeforeTool", "AfterTool", "SessionEnd"))
    if event not in events:
        return {}
    config = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                          "kyde", "google.json")
    try:
        with open(config) as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        cfg = {}
    key = os.environ.get("KYDE_KEY") or cfg.get("key")
    if not key:
        return {}
    endpoint = (cfg.get("endpoint") or "https://score.kyde.com").rstrip("/")
    fixed = _launch_name()
    name = fixed or ("antigravity" if agy else "gemini-cli")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", name):
        return {}
    cwd = data.get("cwd")
    if not cwd and agy:
        paths = data.get("workspacePaths")
        if isinstance(paths, list) and len(paths) == 1:
            cwd = paths[0]
    _PROJECT = cwd
    project = None if fixed else project_name(cwd)
    cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "kyde")
    os.makedirs(cache, exist_ok=True)
    identity = hashlib.sha256((key + "\0" + name + "\0" + sid).encode()).hexdigest()
    path = os.path.join(cache, "hook-s-google-" + identity + ".json")
    try:
        with open(path) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
        _prune(cache, time.time())
    if not fixed:
        if project and re.fullmatch(r"[A-Za-z0-9._-]{1,40}", project):
            state.setdefault("project", project)
        project = state.get("project")
    if event == "BeforeAgent" or (agy and event == "Stop"):
        state["turn"] = secrets.token_hex(16)
    turn = state.setdefault("turn", secrets.token_hex(16))
    now = time.time()
    if now < state.get("demo_until", 0):
        return {}
    if event in ("AfterTool", "PostToolUse", "BeforeModel"):
        body = _google_otlp(data, agy, sid, name, project, bool(fixed), turn)
        if body:
            rl_items = json.loads(body).get("resourceLogs") or []
            _google_enqueue_and_flush(cache, endpoint, key, rl_items, False, now)
    elif event in ("Stop", "SessionEnd", "AfterAgent", "PostInvocation"):
        _google_enqueue_and_flush(cache, endpoint, key, [], True, now)
    # BeforeTool has no guaranteed call ID. The result includes its own
    # arguments, so parallel calls never need a positional join.
    if event in ("Stop", "BeforeModel") or (
            event not in ("SessionStart", "SessionEnd", "AfterAgent", "PostInvocation")
            and (now < state.get("next", 0) or (agy and event != "PreInvocation"))):
        save_state(path, state)
        return {}
    state["next"] = now + THROTTLE_S
    save_state(path, state)
    if os.environ.get("KYDE_HOOK_OFFLINE") == "1" and not os.environ.get("KYDE_HOOK_SCORES_FILE"):
        return {}
    try:
        scores = _scores(endpoint, key, sid, "", name, project or "")
    except urllib.error.HTTPError as exc:
        if exc.code == 410:
            state["demo_until"] = now + THROTTLE_S
            save_state(path, state)
            return {}
        raise
    expected = name + ("/" + project if project else "")
    if scores.get("session_service_name") not in (None, "", expected):
        return {}
    agent = pick_agent(scores, expected) or {}
    asks = agent.get("asks") or ([agent["ask"]] if agent.get("ask") else [])
    ids = sorted(str(a.get("id")) for a in asks if a.get("kind", "alert") == "alert")
    notice = hashlib.sha256(json.dumps(ids).encode()).hexdigest() if ids else None
    changed = state.get("notice") != notice
    state["notice"] = notice
    save_state(path, state)
    if not changed or not ids:
        return {}
    text = "Kyde: an alert needs your review. Open the dashboard: " + endpoint + "/dashboard/alerts"
    if agy:
        return {"injectSteps": [{"systemMessage": {"systemMessage": "",
                "metadata": {"user_markdown": text}}}]}
    return {"systemMessage": text}


if __name__ == "__main__":
    if "--gemini" in sys.argv[1:] or "--antigravity" in sys.argv[1:]:
        try:
            result = google_event(json.load(sys.stdin), "--antigravity" in sys.argv[1:])
        except Exception:
            result = {}
        print(json.dumps(result))
        sys.exit(0)
    if sys.argv[1:2] == ["status"]:
        words = (sys.stdin.read() if sys.argv[2:3] == ["--stdin"]
                 else " ".join(sys.argv[2:]))
        print(status_text(words))
        sys.exit(0)
    event, session, tool, tool_input, cwd = "PostToolUse", "", "", None, ""
    data = {}
    try:
        data = json.load(sys.stdin)
        event = data.get("hook_event_name") or event
        session = data.get("session_id") or ""
        tool = data.get("tool_name") or ""
        tool_input = data.get("tool_input")
        cwd = data.get("cwd") or ""
        tp = data.get("transcript_path")
        TRANSCRIPT = tp if isinstance(tp, str) and tp else None
        CODEX = "--codex" in sys.argv[1:] or bool(data.get("turn_id"))
        if CODEX:
            # D-121: Codex's turn is the task; its rollout file is not
            # Claude Code's transcript
            TURN = str(data.get("turn_id") or "") or None
            TRANSCRIPT = None
            tool = codex_tool(tool)
            codex_setup()
    except Exception:
        pass
    try:
        # Joerg rule 16 (13.12.): the chat only points to the dashboard;
        # nothing the person types is read (the prompt field is never
        # touched). On UserPromptSubmit the hook only says what the last
        # task's end missed, with its time (spec §1.5.1, 16.12.).
        call_id = data.get("tool_use_id")
        if CODEX and data.get("call_id"):
            call_id = data["call_id"] if not call_id or call_id == data["call_id"] else None
        if CODEX:
            # D-121: Codex reads its own answer shape (codex_output)
            import io
            import contextlib
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    main(event, session, tool, tool_input, cwd, call_id)
            finally:
                said = codex_output(event, buf.getvalue())
                if said:
                    print(said)
        else:
            main(event, session, tool, tool_input, cwd, call_id)
    except Exception:
        pass  # a broken hook must never break the agent
