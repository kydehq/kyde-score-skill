#!/usr/bin/env python3
"""Kyde hook for Claude Cowork (plugin kyde-score).

Cowork tasks run in Anthropic's cloud (Linux) and export no telemetry a
user can point at Kyde, so this hook reports the calls itself — the way
Claude Code's own OTel exporter does — and then runs the unchanged
Claude Code warn-hook (hook.py, shipped next to this file) so the agent
gets the same one-line warning when its score deviates.

One file, every event, told apart by hook_event_name on stdin:

- SessionStart: flush leftovers, tell Claude (context) and the human
  (status line) whether Kyde is watching, under which agent name, and
  where a key would go. The skill reads that line.
- UserPromptSubmit: a new task id (prompt.id) — Kyde counts one run per
  user prompt, like Claude Code (KYDE-418). The prompt itself is never
  read or sent (Joerg rule 16, 13.12.).
- PreToolUse: remember when the call started (for duration_ms).
- PostToolUse / PostToolUseFailure: one tool_result record, buffered;
  then hook.py's warning, if any.
- Stop / SessionEnd: flush the buffer.

Claude Code with its own telemetry to Kyde (settings.json from `npx
@kyde/score init` or llms.txt): Claude Code also loads this plugin when
it comes from the claude.ai account, even if settings.json disables it.
Then the hook stays quiet (one Kyde voice, spec §1.5.6), because the
telemetry already reports every call and the warn-hook from init already
warns. Otherwise one session became two agents (KYDE-538).

What leaves the machine: tool name, success, duration, session id, task
id, sequence number, time. Never inputs, outputs, prompts or paths.

Key, never in the plugin: the plugin's sensitive user setting
(CLAUDE_PLUGIN_OPTION_KYDE_KEY), else KYDE_KEY / the OTel header in the
environment, else the key file the kyde-score skill writes into the
plugin's data directory. No key: the hook stays silent apart from the
SessionStart status line.

Rules (as hook.py): never break or slow the agent — 3 s network
timeout, at most one ingest request per FLUSH_S (the first record of a
session goes out at once, so setup can confirm the first run), any
failure exits 0. Records that could not be sent stay buffered and go
with the next flush (capped at MAX_BUFFER).

Test seams: KYDE_COWORK_SEND_FILE appends each payload to a file
instead of the network; KYDE_HOOK_SCORES_FILE (hook.py) reads scores
from a file.
"""

import contextlib
import glob
import io
import json
import os
import platform
import sys
import time
import urllib.request
import uuid

FLUSH_S = 5.0
MAX_BATCH = 20
MAX_BUFFER = 500
KEEP_S = 7 * 86400
DEFAULT_AGENT = "cowork"
KEY_FILE = "kyde.json"

HERE = os.path.dirname(os.path.abspath(__file__))


def _option(name):
    for var in (f"CLAUDE_PLUGIN_OPTION_{name.upper()}",
                f"CLAUDE_PLUGIN_OPTION_{name}"):
        val = (os.environ.get(var) or "").strip()
        if val and not val.startswith("${"):
            return val
    return None


def data_dir():
    return (os.environ.get("CLAUDE_PLUGIN_DATA")
            or os.path.join(os.environ.get("XDG_CONFIG_HOME")
                            or os.path.expanduser("~/.config"), "kyde"))


def key_file():
    return os.path.join(data_dir(), KEY_FILE)


def _saved():
    try:
        with open(key_file()) as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def _from_headers(headers):
    for part in (headers or "").split(","):
        part = part.strip()
        if part.startswith("x-kyde-key="):
            return part[len("x-kyde-key="):]
    return None


def resolve_key():
    """(key, where it came from) — never the key itself in any output."""
    if _option("kyde_key"):
        return _option("kyde_key"), "plugin setting"
    env = (_from_headers(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"))
           or (os.environ.get("KYDE_KEY") or "").strip())
    if env:
        return env, "environment"
    saved = str(_saved().get("key") or "").strip()
    if saved:
        return saved, "key file"
    return None, None


def _settings_env():
    """The env block of Claude Code's settings file. Claude Code applies
    it to its own telemetry, but a plugin hook may not see it in its
    environment (framework test 14.12.2026: the plugin said "no key"
    while `init` had set the key there, so two Kyde hooks ran)."""
    base = (os.environ.get("CLAUDE_CONFIG_DIR")
            or os.path.expanduser("~/.claude"))
    try:
        with open(os.path.join(base, "settings.json")) as fh:
            env = json.load(fh).get("env") or {}
        return {k: str(v) for k, v in env.items()}
    except Exception:
        return {}


def telemetry_to_kyde():
    """The service name Claude Code's own OTel export reports this session
    under, when that export is on and goes to Kyde; else None. The
    process environment wins over the settings file."""
    env = {**_settings_env(), **os.environ}
    on = (env.get("CLAUDE_CODE_ENABLE_TELEMETRY") or "").strip().lower()
    if on in ("", "0", "false", "no"):
        return None
    if "otlp" not in (env.get("OTEL_LOGS_EXPORTER") or "").lower():
        return None
    if not _from_headers(env.get("OTEL_EXPORTER_OTLP_HEADERS")):
        return None
    return (env.get("OTEL_SERVICE_NAME") or "").strip() or "claude-code"


def _named():
    """The name the person gave this agent on purpose, if any: the
    plugin option, KYDE_AGENT (as in the Claude Code hook), or
    KYDE_AGENT_NAME. Such an agent is never split by project folder."""
    return (_option("agent_name") or os.environ.get("KYDE_AGENT")
            or os.environ.get("KYDE_AGENT_NAME") or "").strip()


def agent_name():
    """Gemini H4 (15.12.): plugin option, KYDE_AGENT, KYDE_AGENT_NAME,
    then a shell-wide OTEL_SERVICE_NAME (Joerg's ~/.zshenv), the saved
    name, else 'cowork'."""
    res = ""
    for part in (os.environ.get("OTEL_RESOURCE_ATTRIBUTES") or "").split(","):
        k, _, v = part.partition("=")
        if k.strip() == "service.name":
            res = v.strip()
    name = (_named() or os.environ.get("OTEL_SERVICE_NAME") or res
            or str(_saved().get("agent_name") or "") or DEFAULT_AGENT)
    name = "".join(c for c in name.strip() if c.isalnum() or c in "-_.")
    return name[:80] or DEFAULT_AGENT


def send_project(key, sid, tool, cwd):
    """One agent per project folder, as with the Claude Code hook (t4r's
    journey 15.12.: every Cowork session was one agent 'cowork'). Only
    the folder's name leaves the machine, once per session; nothing when
    the agent has a name of its own, or in a container or temp folder."""
    if _named():
        return None
    sys.path.insert(0, HERE)
    import hook  # noqa: E402  (shipped next to this file)
    project = hook.project_name(cwd)
    if not project:
        return None
    body = json.dumps({"session_id": sid, "tool_name": tool or "unknown",
                       "entities": {}, "project": project}).encode()
    out = os.environ.get("KYDE_HOOK_ENTITIES_FILE")  # test seam
    if out:
        with open(out, "w") as fh:
            fh.write(body.decode())
        return project
    # one sender for both hooks: no fork on macOS (t39 17.12.)
    hook._send_detached(endpoint() + "/score/v0/entities", key, body)
    return project


def endpoint():
    return (os.environ.get("KYDE_ENDPOINT") or "https://score.kyde.com").rstrip("/")


def _safe(session_id):
    return "".join(c for c in str(session_id or "")
                   if c.isalnum() or c in "-_")[:80]


def _state_path(sid):
    cache = os.path.join(os.environ.get("XDG_CACHE_HOME")
                         or os.path.expanduser("~/.cache"), "kyde")
    os.makedirs(cache, exist_ok=True)
    return os.path.join(cache, f"cowork-{sid or 'nosession'}.json")


def _load(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def _prune(now):
    cache = os.path.dirname(_state_path(""))
    for path in (glob.glob(os.path.join(cache, "cowork-*.json"))
                 + glob.glob(os.path.join(cache, "cowork-*.json.lock"))):
        try:
            if now - os.path.getmtime(path) > KEEP_S:
                os.remove(path)
        except OSError:
            pass


def _attr(k, v):
    return {"key": k, "value": {"stringValue": str(v)}}


def failed(event, data):
    if event == "PostToolUseFailure":
        return True
    resp = data.get("tool_response")
    return isinstance(resp, dict) and bool(resp.get("is_error") or resp.get("error"))


def make_record(state, data, event, now):
    state["seq"] = int(state.get("seq", 0)) + 1
    attrs = [
        _attr("event.name", "tool_result"),
        _attr("event.timestamp", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))),
        _attr("event.sequence", state["seq"]),
        _attr("session.id", data.get("session_id") or "unknown"),
        _attr("tool_name", data.get("tool_name") or "unknown"),
        _attr("success", "false" if failed(event, data) else "true"),
    ]
    if state.get("prompt_id"):
        attrs.append(_attr("prompt.id", state["prompt_id"]))
    tuid = str(data.get("tool_use_id") or "")
    if tuid:
        attrs.append(_attr("tool_use_id", tuid))
        start = (state.get("starts") or {}).pop(tuid, None)
        if start is not None:
            attrs.append(_attr("duration_ms", max(0, int((now - start) * 1000))))
    return {"attributes": attrs}


def payload(name, records):
    # kyde.source: the server keeps one agent per session and lets
    # Claude Code's own telemetry win over this hook (KYDE-538)
    return {"resourceLogs": [{
        "resource": {"attributes": [_attr("service.name", name),
                                    _attr("kyde.source", "hook")]},
        "scopeLogs": [{"logRecords": records}]}]}


def send(key, body):
    """POST one OTLP/JSON batch; True when the service took it."""
    path = os.environ.get("KYDE_COWORK_SEND_FILE")
    if path:
        with open(path, "a") as fh:
            fh.write(json.dumps({"key": key, "body": body}) + "\n")
        return True
    req = urllib.request.Request(
        endpoint() + "/v1/logs", json.dumps(body).encode(),
        {"content-type": "application/json", "x-kyde-key": key})
    with urllib.request.urlopen(req, timeout=3) as resp:
        resp.read()
    return True


def flush(state, key, name, now, force=False):
    buf = state.get("buffer") or []
    if not buf:
        return
    if not force and len(buf) < MAX_BATCH and now - state.get("flushed", 0) < FLUSH_S:
        return
    state["flushed"] = now
    try:
        while buf:
            send(key, payload(name, buf[:MAX_BATCH]))
            buf = buf[MAX_BATCH:]
            state["sent"] = int(state.get("sent", 0)) + 1
    except Exception:
        pass  # keep what is left for the next flush
    state["buffer"] = buf[-MAX_BUFFER:]


def warn(key, name, event, sid):
    """Run the Claude Code warn-hook (hook.py, unchanged) for this agent."""
    os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = f"x-kyde-key={key}"
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = endpoint()
    os.environ["OTEL_SERVICE_NAME"] = name
    sys.path.insert(0, HERE)
    import hook  # noqa: E402  (shipped next to this file)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            hook.main(event, sid)
        except Exception:
            pass
    text = out.getvalue().strip()
    return json.loads(text) if text else None


def check(key, name, data, sid):
    """PreToolUse (t39 15.12., D-078): the same local check as the Claude
    Code hook (hook.py, unchanged): it sends the call's recipient hashes
    and, when the amount is over the charter or contract limit, only
    which limit (never the amount, D-064). Kyde alerts. Cowork never
    pauses (claim 30): KYDE_HOLD is off here and the hook's answer is
    dropped, so nothing reaches Cowork."""
    os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = f"x-kyde-key={key}"
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = endpoint()
    os.environ["OTEL_SERVICE_NAME"] = name
    sys.path.insert(0, HERE)
    import hook  # noqa: E402  (shipped next to this file)
    before = os.environ.get("KYDE_HOLD")
    before_agent = os.environ.get("KYDE_AGENT")
    named = _named()
    os.environ["KYDE_HOLD"] = "off"
    if named:
        os.environ["KYDE_AGENT"] = named
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            hook.main("PreToolUse", str(data.get("session_id") or sid),
                      str(data.get("tool_name") or ""),
                      data.get("tool_input") if isinstance(
                          data.get("tool_input"), dict) else None,
                      "" if named else str(data.get("cwd") or ""),
                      call_id=data.get("tool_use_id"))
    except Exception:
        pass
    finally:
        if before is None:
            os.environ.pop("KYDE_HOLD", None)
        else:
            os.environ["KYDE_HOLD"] = before
        if before_agent is None:
            os.environ.pop("KYDE_AGENT", None)
        else:
            os.environ["KYDE_AGENT"] = before_agent
    text = out.getvalue().strip()
    if text:
        try:
            parsed = json.loads(text)
            msg = parsed.get("systemMessage") if isinstance(parsed, dict) else ""
            # Only surface one-shot key/quota failure notices (401/403/429);
            # PreToolUse stays quiet on normal alerts (claim 30, PostToolUse warns).
            if isinstance(msg, str) and msg.startswith("Kyde can't send data for "):
                return {"systemMessage": msg}
        except Exception:
            pass
    return None


def other_key():
    """True when Claude Code's settings carry a Kyde key (the installer
    writes it there), so another Kyde path watches this machine."""
    env = _settings_env()
    return bool(_from_headers(env.get("OTEL_EXPORTER_OTLP_HEADERS"))
                or str(env.get("KYDE_KEY") or "").strip())


def session_status(key, where, name, sid):
    env = "cloud" if not os.path.exists("/Applications") else "local"
    if key:
        human = (f"Kyde: watching this task as agent '{name}' "
                 "(tool names, timing, command kind, folder name and "
                 "hashed targets; never content).")
        ctx = (f"Kyde plugin: active. session_id={sid}, agent={name}, "
               f"key from {where}, env={env}/{platform.system()}. "
               "Tool calls in this task are reported to Kyde as "
               "metadata only. Normal chat without tool calls is not seen.")
    else:
        human = "Kyde: not watching yet, no key. Ask Claude to 'set up Kyde'."
        ctx = (f"Kyde plugin: installed but no key, nothing is reported. "
               f"session_id={sid}, agent={name}, env={env}/{platform.system()}, "
               f"key_file={key_file()}. Only if the user asks to set up Kyde, "
               "follow the kyde-score skill.")
    return {"systemMessage": human,
            "hookSpecificOutput": {"hookEventName": "SessionStart",
                                   "additionalContext": ctx}}


def quiet_status(otel_name, sid, clash=False):
    ctx = (f"Kyde plugin: quiet. session_id={sid}. Claude Code's own "
           f"OpenTelemetry export reports this session to Kyde as "
           f"agent '{otel_name}', so the plugin does not report it a "
           "second time.")
    out = {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                  "additionalContext": ctx}}
    # spec §1.5.6: one Kyde voice; while Kyde watches normally the start
    # says nothing to the person (t39 16.12.). A line only when two
    # installations get in each other's way: the plugin holds a key of
    # its own that is not the one reporting.
    if clash:
        out["systemMessage"] = (
            "Kyde: the Kyde installer's setup in Claude Code reports this "
            "session; the Kyde plugin's own key is not used here.")
    return out


def export_off_status(sid):
    """A Kyde key in Claude Code's settings, but its export is off:
    nothing of this session reaches Kyde (t39 16.12.)."""
    return {"systemMessage": ("Kyde: not watching this session. Claude "
                              "Code's settings hold a Kyde key, but the "
                              "export to Kyde is off; run the Kyde "
                              "installer again to turn it on."),
            "hookSpecificOutput": {"hookEventName": "SessionStart",
                                   "additionalContext": (
                f"Kyde plugin: quiet, no key of its own. session_id={sid}. "
                "Claude Code's settings carry a Kyde key, but "
                "CLAUDE_CODE_ENABLE_TELEMETRY or OTEL_LOGS_EXPORTER=otlp "
                "is off, so nothing of this session is reported.")}}


@contextlib.contextmanager
def _locked(path):
    """One hook process at a time per session. Claude Code runs the hooks
    of parallel tool calls at once; without the lock two processes read
    the same buffer, both send it, and seq numbers repeat (KYDE-538)."""
    try:
        import fcntl
    except ImportError:  # Windows: no lock, as before
        yield
        return
    with open(path + ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def main(data):
    event = data.get("hook_event_name") or "PostToolUse"
    sid = _safe(data.get("session_id"))
    otel = telemetry_to_kyde()
    if otel:
        if event != "SessionStart":
            return None
        key, where = resolve_key()
        mine = _from_headers({**_settings_env(), **os.environ}.get(
            "OTEL_EXPORTER_OTLP_HEADERS"))
        return quiet_status(otel, sid, clash=bool(
            key and where in ("plugin setting", "key file") and key != mine))
    now = time.time()  # before the lock: waiting is not the tool's time
    path = _state_path(sid)
    with _locked(path):
        out = _main(data, event, sid, path, now)
    if event == "PreToolUse":
        # outside the lock: the check may wait on the network
        key, _ = resolve_key()
        return check(key, agent_name(), data, sid) if key else None
    if event in ("PostToolUse", "PostToolUseFailure") and out == "warn":
        # outside the lock: the warn-hook may wait on the network
        key, _ = resolve_key()
        out = warn(key, agent_name(), "PostToolUse", sid)
        if out and "hookSpecificOutput" in out:
            out["hookSpecificOutput"]["hookEventName"] = event
    elif event in ("Stop", "UserPromptSubmit"):
        # spec §1.5.1 (16.12.): the batch went out above (Stop flushes);
        # the hook says its alarm at the end of the same task, or what
        # that end missed at the next prompt, with its time. Never blocks.
        key, _ = resolve_key()
        out = warn(key, agent_name(), event, sid) if key else None
        if out and event == "Stop":
            out.pop("hookSpecificOutput", None)
    return out


def _main(data, event, sid, path, now):
    key, where = resolve_key()
    name = agent_name()
    state = _load(path)
    if not state:
        _prune(now)
    out = None

    if event == "SessionStart":
        # spec §1.5.6 (t4r 16.12.): one Kyde voice. Without a key of its
        # own the plugin sends nothing; when another Kyde path on this
        # machine has a key (the installer's hook), only that one speaks
        out = (export_off_status(sid) if not key and other_key() else
               session_status(key, where, name, sid))
        if key:
            flush(state, key, name, now, force=True)
    elif not key:
        return None
    elif event == "UserPromptSubmit":
        state["prompt_id"] = uuid.uuid4().hex
    elif event == "PreToolUse":
        if not state.get("project_sent"):
            state["project_sent"] = 1
            try:
                send_project(key, sid, data.get("tool_name"),
                             data.get("cwd") or "")
            except Exception:
                pass
        tuid = str(data.get("tool_use_id") or "")
        if tuid:
            starts = state.setdefault("starts", {})
            starts[tuid] = now
            if len(starts) > 200:  # calls that never finished
                for old in sorted(starts, key=starts.get)[:-200]:
                    starts.pop(old)
    elif event in ("PostToolUse", "PostToolUseFailure"):
        state.setdefault("buffer", []).append(make_record(state, data, event, now))
        flush(state, key, name, now)
        out = "warn"
    elif event in ("Stop", "SessionEnd"):
        flush(state, key, name, now, force=True)

    _save(path, state)
    return out


def status(words):
    """The /kyde command in the plugin: the same text as in Claude Code,
    with the plugin's key and agent name."""
    key, _where = resolve_key()
    if not key:
        key = _from_headers(_settings_env().get("OTEL_EXPORTER_OTLP_HEADERS"))
    sys.path.insert(0, HERE)
    import hook  # noqa: E402  (shipped next to this file)
    if not key:
        return ("Kyde: no key yet, so Kyde sees nothing. Ask Claude to "
                "'set up Kyde'.")
    return hook.status_text(words, key=key, endpoint=endpoint(),
                            me=telemetry_to_kyde() or agent_name())


if __name__ == "__main__":
    if sys.argv[1:2] == ["status"]:
        try:
            words = (sys.stdin.read() if sys.argv[2:3] == ["--stdin"]
                     else " ".join(sys.argv[2:]))
            print(status(words))
        except Exception:
            print("Kyde did not answer. Open the dashboard: "
                  "https://score.kyde.com/dashboard")
        sys.exit(0)
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    try:
        result = main(data if isinstance(data, dict) else {})
        if result:
            print(json.dumps(result))
    except Exception:
        pass  # a broken hook must never break the agent
