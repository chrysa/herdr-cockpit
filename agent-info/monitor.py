#!/usr/bin/env python3
"""Publish `$account` and `$model` on every agent row of herdr's sidebar.

Nothing in herdr or the plugin marketplace reports which Claude account (config
dir) and which model a pane runs, reliably for every session; everything else
this plugin used to do is now native or covered by a plugin.

Claude Code: the pane's agent session id locates the transcript under
<config_dir>/projects/*/<id>.jsonl; the config dir names the account
(~/.claude-perso -> "perso") and the last assistant entry carries the model.
Codex: the newest rollout file matching the session. opencode: the configured
"provider/model" (provider plays the account role).

Also publishes the conversation title under a per-account token (so the sidebar
colors it by account), and per space a subject and its name (busy/idle x
ecosystem). Tab names are herdr.auto-title's; this only puts "‼" in front of
the ones whose agent waits on you.

Commands: ensure (start in the background if needed), daemon, stop,
tabs (one pass of the "‼" mark on tabs waiting on you).
"""

import fcntl
import glob
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
import traceback
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import events
import services
import subagents
import tidy
import worktrees

PLUGIN_ID = "chrysa.agent-info"
SOURCE = f"plugin:{PLUGIN_ID}"
POLL_S = 8
TABBAR_S = 1  # tab bar KPIs (plan windows, context): refreshed this often between ticks
TTL_MS = POLL_S * 20 * 1000
REFRESH_S = TTL_MS / 1000 / 3  # republish unchanged tokens before herdr expires them
TAIL_BYTES = 256 * 1024
SUB_ROWS = 13  # herdr's 16 rows per agent: its line, its last tool call, 13 subtasks, "+N"
SUB_TOKENS = (*(f"sub{i}" for i in range(1, SUB_ROWS + 1)), "sub_more")
TOKENS = ("account", "model", "agent_icon", "topic_perso", "topic_pro", "topic_codex", "topic_other", "topic_idle",
          "age", "doing", *SUB_TOKENS)
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
HOME = os.path.expanduser("~")
STATE_DIR = os.path.expanduser(f"~/.local/state/{PLUGIN_ID}")
LOCK = os.path.join(STATE_DIR, "daemon.lock")
PID = os.path.join(STATE_DIR, "daemon.pid")


def herdr_bin():
    """Absolute herdr path; plugin commands do not inherit the login PATH."""
    explicit = os.environ.get("HERDR_BIN_PATH", "")
    if explicit and os.path.isfile(explicit):
        return explicit
    for candidate in ("~/.local/bin/herdr", "/usr/local/bin/herdr", "/usr/bin/herdr"):
        path = os.path.expanduser(candidate)
        if os.path.isfile(path):
            return path
    return "herdr"


HERDR = herdr_bin()


def herdr_text(*args):
    proc = subprocess.run([HERDR, *args], capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"herdr {' '.join(args)} failed")
    return proc.stdout


def herdr(*args):
    out = herdr_text(*args)
    return json.loads(out) if out.strip() else {}


def claude_dirs():
    """Distinct Claude config dirs (~/.claude is often a symlink to one of them)."""
    return sorted({os.path.realpath(d) for d in glob.glob(f"{HOME}/.claude*") if os.path.isdir(d)})


def short_model(model):
    """claude-opus-5-5 -> opus-5.5; other names unchanged (date suffix dropped)."""
    model = re.sub(r"-\d{8}$", "", model)
    m = re.match(r"claude-([a-z]+)-(\d+)-(\d+)", model)
    return f"{m.group(1)}-{m.group(2)}.{m.group(3)}" if m else model.removeprefix("claude-")


def last_match(path, pattern):
    """Last regex group 1 in the tail of a (possibly huge) jsonl file."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - TAIL_BYTES))
            hits = re.findall(pattern, fh.read().decode("utf-8", "replace"))
    except OSError:
        return None
    return hits[-1] if hits else None


TRANSCRIPTS = {}  # session id -> transcript path: the daemon ticks often, globbing is not free


def claude_transcript(session_id):
    known = TRANSCRIPTS.get(session_id)
    if known and os.path.exists(known):
        return known
    paths = [p for d in claude_dirs() for p in glob.glob(f"{d}/projects/*/{session_id}.jsonl")]
    if paths:
        TRANSCRIPTS[session_id] = paths[0]
    return paths[0] if paths else None


def claude_info(session_id):
    path = claude_transcript(session_id)
    if not path:
        return None, None
    config_dir = os.path.realpath(path).split("/projects/")[0]
    account = os.path.basename(config_dir).removeprefix(".claude").lstrip("-.") or "default"
    model = last_match(path, r'"model":\s*"(claude-[^"]+|[a-z][^"]*)"')
    return (short_model(model) if model and model != "<synthetic>" else None), account


# Agents column, line 2 (working Claude agents only): the session's last tool call,
# from the transcript tail ("Edit monitor.py", "Bash Run the tests").
DOING_MAX = 38
FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"}


def describe_tool(name, args):
    if name in FILE_TOOLS:
        detail = os.path.basename(str(args.get("file_path") or args.get("notebook_path") or ""))
    elif name == "Bash":
        detail = args.get("description") or args.get("command") or ""
    elif name in ("Grep", "Glob"):
        detail = args.get("pattern") or ""
    elif name in ("Agent", "Task"):
        detail = args.get("description") or ""
    elif name == "WebSearch":
        detail = args.get("query") or ""
    elif name == "WebFetch":
        detail = urllib.parse.urlsplit(str(args.get("url") or "")).netloc
    else:
        detail = ""
    if name.startswith("mcp__"):
        name = name.split("__")[-1]
    text = " ".join(CONTROL.sub(" ", f"{name} {detail}").split())
    return text if len(text) <= DOING_MAX else text[: DOING_MAX - 1] + "…"


def last_tool(path):
    """The last main-thread tool call in a Claude transcript tail, described, or None."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"tool_use"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # the tail's first line is usually cut
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") != "assistant" or entry.get("isSidechain") or not isinstance(content, list):
            continue
        calls = [c for c in content if isinstance(c, dict) and c.get("type") == "tool_use"]
        if calls:
            return describe_tool(str(calls[-1].get("name") or ""), calls[-1].get("input") or {})
    return None


def agent_doing(agent):
    session = (agent.get("agent_session") or {}).get("value")
    if agent.get("agent_status") != "working" or agent.get("agent") != "claude" or not session:
        return None
    path = claude_transcript(session)
    return last_tool(path) if path else None


# Agents column, lines 3+: the Claude agent's subagents, /subtask forks, workflow
# agents and background tasks ("⑂ ● description": ● running, ◌ stalled, ✗ failed,
# ⊘ killed, ✓ done), what needs a look first, at most SUB_ROWS then "⑂ +N".
# Finished ones stay 30 min, unfinished ones up to 6 h (subagents.LONG_S). Main
# transcripts are read incrementally (state["logs"]), never whole.
def agent_subagents(agent, logs, now):
    """[{id, status, description, last}] for a Claude agent, [] for any other."""
    session = (agent.get("agent_session") or {}).get("value")
    path = claude_transcript(session) if agent.get("agent") == "claude" and session else None
    if not path:
        return []
    log = logs.setdefault(path, subagents.MainLog(path))
    log.refresh(now)
    return subagents.listing(path, log, now)


def sub_tokens(subs, full=True):
    """full (the focused agent): one line per subtask; else one summary line ("⑂ ●2 ✓3")."""
    if not full and len(subs) > 1:
        statuses = [s["status"] for s in subs]
        return {**dict.fromkeys(SUB_TOKENS), "sub1": "⑂ " + " ".join(
            f"{glyph}{statuses.count(state)}" for state, glyph in subagents.GLYPHS.items() if state in statuses)}
    lines = [f"⑂ {subagents.GLYPHS.get(s['status'], '•')} {s['description']}" for s in subs]
    extra = len(lines) - SUB_ROWS
    return {**{f"sub{i}": lines[i - 1] if i <= len(lines) else None for i in range(1, SUB_ROWS + 1)},
            "sub_more": f"⑂ +{extra}" if extra > 0 else None}


# Agents column: how long the agent has been in its state ("12m", "3h05", "2j").
# herdr reports no timestamps, so the daemon notes when each (status,
# state_change_seq) was first seen and keeps it in SINCE across restarts.
SINCE = os.path.join(STATE_DIR, "since.json")
# Right of the tab bar (cockpit's herdr-tabbar prints this file): account, model and
# usagebar's context of the focused agent. Written here, on events, so the tab bar
# command only reads a file; querying herdr from it timed out under load.
TABBAR = os.path.join(STATE_DIR, "tabbar")
CLOSED = os.path.join(STATE_DIR, "closed.jsonl")  # idle agents tidy.py quit: pane, space, session id


QUOTA_WINDOWS = (("5h", "limit_5h"), ("hebdo", "limit_7d"))  # usagebar: "<% left> <reset in>" per band


def quota_parts(tokens):
    """["5h 88% (reset 2h)", "hebdo 48% (reset 5j)"] from usagebar's per-window tokens."""
    parts = []
    for label, prefix in QUOTA_WINDOWS:
        value = next((tokens[f"{prefix}_{band}"] for band in ("low", "mid", "high") if tokens.get(f"{prefix}_{band}")), "")
        left, _, reset = str(value).partition(" ")
        if left:
            parts.append(f"{label} {left}" + (f" (reset {reset.replace('d', 'j')})" if reset else ""))
    return parts


LIMITS_CACHE = os.path.join("herdr-usagebar", "claude-limits-latest.json")  # in each Claude config dir


def reset_label(seconds):
    """Time to a window's reset: "45m", "3h05", "4j14h"."""
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}" if hours < 24 else f"{hours // 24}j{hours % 24:02d}h"


STATUSLINE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or f"{HOME}/.local/state", "chrysa.cockpit", "statusline")
SNAPSHOT_FRESH_S = 30 * 60  # older: the pane's Claude is gone or stuck; fall back to usagebar


def snapshot_path(pane_id, folder=None):
    """The cockpit status line's copy of its latest input for this pane."""
    return os.path.join(folder or STATUSLINE_DIR, re.sub(r"[^A-Za-z0-9_-]", "_", pane_id) + ".json")


def statusline_snapshot(pane_id, now, folder=None):
    """The latest Claude Code status line input of the pane (rate_limits, context_window),
    refreshed on each message and every refreshInterval; None when absent or stale."""
    path = snapshot_path(pane_id, folder)
    try:
        if now - os.path.getmtime(path) > SNAPSHOT_FRESH_S:
            return None
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def window_label(label, used, reset, now):
    """"hebdo 72% (reset 4j14h)", None once the window has reset."""
    if reset and reset <= now:
        return None
    return f"{label} {round(used)}%" + (f" (reset {reset_label(reset - now)})" if reset else "")


def snapshot_quotas(snapshot, now):
    """["5h 12% (reset 3h05)", "hebdo 72% (reset 4j14h)"] from the status line input."""
    limits = snapshot.get("rate_limits") if isinstance(snapshot.get("rate_limits"), dict) else {}
    parts = []
    for label, key in (("5h", "five_hour"), ("hebdo", "seven_day")):
        window = limits.get(key)
        if isinstance(window, dict) and window.get("used_percentage") is not None:
            part = window_label(label, window["used_percentage"], window.get("resets_at"), now)
            parts += [part] if part else []
    return parts


def snapshot_context(snapshot):
    """"⛁ 18% (175k)": the share of the context window in use, from the status line input."""
    window = snapshot.get("context_window") if isinstance(snapshot.get("context_window"), dict) else {}
    used, tokens = window.get("used_percentage"), window.get("total_input_tokens")
    if used is None:
        return None
    return f"⛁ {round(used)}%" + (f" ({round(tokens / 1000)}k)" if tokens else "")


def prune_snapshots(live_panes, folder=None):
    """Drop the status line copies of panes that no longer exist."""
    folder = folder or STATUSLINE_DIR
    keep = {os.path.basename(snapshot_path(pane, folder)) for pane in live_panes}
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name.endswith(".json") and name not in keep:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass


def cached_quotas(account, now, home=HOME):
    """["5h 12% (reset 3h05)", "hebdo 72% (reset 4j14h)"]: % used and time to reset of the account's plan
    windows, from usagebar's cache (cockpit's status line hands it Claude Code's
    rate_limits). Windows already reset are left out; [] without a cache."""
    folder = f".claude-{account}" if account and account != "default" else ".claude"
    try:
        with open(os.path.join(home, folder, LIMITS_CACHE)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    parts = []
    for label, key in (("5h", "fiveHour"), ("hebdo", "sevenDay")):
        window = data.get(key) if isinstance(data, dict) else None
        if not isinstance(window, dict) or window.get("usedPercentage") is None:
            continue
        part = window_label(label, window["usedPercentage"], window.get("resetsAt"), now)
        parts += [part] if part else []
    return parts


def kpi_groups(agent, accounts, now=None):
    """[(kind, [texts])] for the focused agent: account, model, quota, context. Kinds
    let the panel colour them (header.py); the tab bar prints them plain. From the
    pane's status line input (fresh on every message), else usagebar's cache, else
    its tokens."""
    now = time.time() if now is None else now
    account, model = accounts.get(agent["pane_id"], (None, None))
    tokens = agent.get("tokens") or {}
    snapshot = statusline_snapshot(agent["pane_id"], now) or {}
    quotas = (
        snapshot_quotas(snapshot, now)
        or cached_quotas(account, now)
        or quota_parts(tokens)
    )
    # Claude Code omits the 5h window while it is unused: show it at 0 % next to the week.
    if quotas and not any(q.startswith("5h ") for q in quotas):
        quotas = ["5h 0%", *quotas]
    meter = tokens.get("context_meter") if quotas else tokens.get("context")
    context = snapshot_context(snapshot) or meter
    return [
        ("account", [account]),
        ("model", [model]),
        ("quota", quotas),
        ("context", [context]),
    ]


def kpi_line(groups):
    """The tab bar text: groups separated by two spaces, quota parts by " · "."""
    texts = [" · ".join(str(t) for t in texts if t) for _, texts in groups]
    return "  ".join(CONTROL.sub("", t) for t in texts if t)


def tabbar_line(agents, accounts, now=None):
    """account  model  plan windows (% used, time to reset)  context, for the focused
    agent; "" when none is focused."""
    agent = next((a for a in agents if a.get("focused")), None)
    if not agent:
        return ""
    return kpi_line(kpi_groups(agent, accounts, now))


def refresh_tabbar(state):
    """Tab bar KPIs from the last tick's agents: file reads only, no herdr calls."""
    line = tabbar_line(state.get("agents", []), state["accounts"])
    if line != state.get("tabbar"):
        write_tabbar(line)
        state["tabbar"] = line




def write_tabbar(line, path=None):
    path = path or TABBAR
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(line + "\n" if line else "")
    os.replace(tmp, path)


def age_label(seconds):
    minutes = int(seconds // 60)
    if minutes < 1:
        return None
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h{minutes % 60:02d}" if hours < 24 else f"{hours // 24}j"


def track_since(since, agents, now):
    """since[pane] = [status, state_change_seq, first seen], reset when either changes."""
    for agent in agents:
        key = [agent.get("agent_status"), agent.get("state_change_seq")]
        entry = since.get(agent["pane_id"])
        if not entry or entry[:2] != key:
            since[agent["pane_id"]] = [*key, now]
    for gone in set(since) - {a["pane_id"] for a in agents}:
        del since[gone]


def load_since():
    try:
        with open(SINCE) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_since(since):
    tmp = SINCE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(since, fh)
    os.replace(tmp, SINCE)


# Desktop notification when an agent starts waiting on you: herdr's own toasts stay
# inside herdr. Once per blocked state, never for the focused pane nor for agents
# already blocked when the daemon starts. AGENT_INFO_NOTIFY=0 turns it off.
NOTIFY = os.environ.get("AGENT_INFO_NOTIFY", "1") != "0"


def desktop_notify(title, body):
    def clean(text):  # notify-send bodies take markup: agent text must not
        return CONTROL.sub("", text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if shutil.which("notify-send"):
        # "--": a terminal title starting with "-" must not be read as an option
        cmd = ["notify-send", "--app-name=herdr", "--", clean(title), clean(body)]
    elif shutil.which("osascript"):
        cmd = ["osascript", "-e", "on run argv", "-e",
               "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
               CONTROL.sub("", title), CONTROL.sub("", body)]
    else:
        return
    subprocess.run(cmd, capture_output=True, timeout=5, check=False)


def notify_blocked(agents, state, labels_by_ws, names=None):
    names = names or {}
    blocked = {f"{a['pane_id']}:{a.get('state_change_seq')}": a for a in agents if a.get("agent_status") == "blocked"}
    for key, agent in blocked.items():
        if key in state["notified"]:
            continue
        state["notified"].add(key)
        if NOTIFY and not state["first"] and not agent.get("focused"):
            space = labels_by_ws.get(agent.get("workspace_id")) or "herdr"
            desktop_notify(f"Agent en attente · {space}", names.get(agent["pane_id"]) or topic_title(agent))
    state["notified"].intersection_update(blocked)


def codex_info(session_id):
    files = glob.glob(f"{HOME}/.codex/sessions/**/*{session_id}*.jsonl", recursive=True)
    if not files:
        return None, None
    model = last_match(max(files, key=os.path.getmtime), r'"model":\s*"([^"]+)"')
    return (short_model(model) if model else None), "codex"


def opencode_info(cwd):
    candidates = [
        os.path.join(cwd or "", "opencode.json"),
        os.path.join(os.environ.get("XDG_CONFIG_HOME", f"{HOME}/.config"), "opencode", "opencode.json"),
    ]
    for path in candidates:
        try:
            with open(path) as fh:
                model = json.load(fh).get("model")
        except (OSError, ValueError):
            continue
        if model:
            provider, _, name = model.partition("/")
            return (name or provider), (provider if name else "opencode")
    return None, "opencode"


def agent_info(agent):
    """(model, account) for any supported agent."""
    kind = agent.get("agent", "")
    session = (agent.get("agent_session") or {}).get("value")
    if kind == "claude" and session:
        return claude_info(session)
    if kind == "codex" and session:
        return codex_info(session)
    if kind in ("opencode", "open_code"):
        return opencode_info(agent.get("cwd"))
    return None, None


def publish(pane_id, tokens):
    """One report per REPORT_MAX tokens; herdr leaves the tokens a report does not name."""
    for start in range(0, len(TOKENS), REPORT_MAX):
        args = ["pane", "report-metadata", pane_id, "--source", SOURCE, "--ttl-ms", str(TTL_MS)]
        for name in TOKENS[start:start + REPORT_MAX]:
            value = CONTROL.sub("", tokens.get(name) or "")
            args += ["--token", f"{name}={value}"] if value else ["--clear-token", name]
        herdr(*args)


# A tab whose agent waits on you (herdr's tab agent_status "blocked") carries
# TAB_MARK in front of its name, and only that one. Tab names are otherwise
# herdr.auto-title's, which leaves a tab renamed by anyone else alone and names it
# again once its name is cleared (both documented). So the mark comes off a tab
# auto-title named by clearing the name (auto-title names it afresh), and off a tab
# the user named by putting the name back without it (it stays theirs). Which kind
# a tab is comes from auto-title's lock file, read when the mark goes on, and is
# kept in MARKED so a daemon restart takes the mark off the right way.
TAB_MARK = "‼ "
MARKED = os.path.join(STATE_DIR, "marked-tabs.json")  # tab_id -> "hand" | "auto"
AUTO_TITLE_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", f"{HOME}/.config"), "herdr-auto-title")


def manual_file():
    """auto-title's lock file: HERDR_AUTO_TITLE_MANUAL_FILE in its config.env, else the default."""
    try:
        with open(os.path.join(AUTO_TITLE_DIR, "config.env")) as fh:
            for line in fh:
                key, _, value = line.strip().partition("=")
                if key == "HERDR_AUTO_TITLE_MANUAL_FILE" and value:
                    return value
    except OSError:
        pass
    return os.path.join(AUTO_TITLE_DIR, "manual-names.json")


def hand_named():
    """Tab ids auto-title leaves alone because someone renamed them."""
    try:
        with open(manual_file()) as fh:
            locked = json.load(fh).get("locked_tabs") or {}
        return set(locked) if isinstance(locked, dict) else set()
    except (OSError, ValueError, AttributeError):
        return set()


def load_marked():
    try:
        with open(MARKED) as fh:
            data = json.load(fh)
        return {k: v for k, v in data.items() if v in ("hand", "auto")} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_marked(marked):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = MARKED + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(marked, fh)
    os.replace(tmp, MARKED)


def mark_tabs(tabs, marked, hand=None):
    """Rename tabs so that exactly the blocked ones carry TAB_MARK; True if marked changed."""
    before = dict(marked)
    live = set()
    for tab in tabs:
        tab_id, label = tab.get("tab_id"), tab.get("label") or ""
        if not tab_id:
            continue
        live.add(tab_id)
        blocked = tab.get("agent_status") == "blocked"
        if blocked and label and not label.startswith(TAB_MARK):
            hand = hand_named() if hand is None else hand
            try:
                herdr("tab", "rename", tab_id, TAB_MARK + label)
                marked[tab_id] = "hand" if tab_id in hand else "auto"
            except RuntimeError:
                pass  # closed meanwhile
        elif not blocked and label.startswith(TAB_MARK):
            kind = marked.get(tab_id, "hand")  # unknown: keep the name rather than lose it
            try:
                herdr("tab", "rename", tab_id, label[len(TAB_MARK):] if kind == "hand" else "")
                marked.pop(tab_id, None)
            except RuntimeError:
                pass
    for gone in set(marked) - live:
        del marked[gone]
    return marked != before


# Agents column: the agent's name (agent_name), published under the token of its
# account (one is set, the others cleared) so the sidebar colors it by account with
# fixed per-token colors; herdr rules can only match a token's own value.
NAMED_ACCOUNTS = ("perso", "pro", "codex")
TOPIC_TOKENS = tuple(f"topic_{name}" for name in (*NAMED_ACCOUNTS, "other"))
GENERIC_TITLES = {"", "claude", "codex", "opencode"}
# herdr.auto-title names a tab "<context> › <activity>" from the conversation and
# cuts it to its max length; a name at least this long that starts the
# conversation title is taken as derived from it, not chosen by hand.
DERIVED_MIN = 12
# auto-title's context may hold the branch ("repo › main › activity"); a default
# branch says nothing and pushes the activity past the sidebar's edge.
DEFAULT_BRANCHES = {"main", "master", "develop"}


def drop_default_branch(label):
    """"repo › main › activity" -> "repo › activity"; first and last segments stay."""
    parts = label.split(" › ")
    return " › ".join(p for i, p in enumerate(parts)
                      if i in (0, len(parts) - 1) or p.strip() not in DEFAULT_BRANCHES)


def topic_title(agent):
    """The agent's subject: live terminal title, else the reported session title."""
    live = CONTROL.sub("", agent.get("terminal_title_stripped") or "").strip()
    reported = CONTROL.sub("", agent.get("title") or "").strip()
    return live if live.lower() not in GENERIC_TITLES else reported or live or agent.get("agent") or ""


def agent_name(agent, tab_label, shared=False):
    """The agent's name in the sidebar: its tab's name, as in the tab bar.

    The conversation title instead when the tab is unnamed or generic, or when its
    name was derived from that title (auto-title cuts it; the title is complete).
    A tab holding several agents adds each one's title so their rows differ.
    """
    title = topic_title(agent)
    label = drop_default_branch(CONTROL.sub("", tab_label or "").removeprefix(TAB_MARK).strip())
    activity = label.rsplit(" › ", 1)[-1].strip()
    derived = activity == title or (len(activity) >= DERIVED_MIN and title.startswith(activity))
    if label.lower() in GENERIC_TITLES or label in DEFAULT_BRANCHES or label.isdigit() or derived:
        return title
    return f"{label} · {title}" if shared and title and title != label else label


def agent_names(agents, tabs):
    """pane_id -> sidebar name, from `herdr tab list` tabs."""
    labels = {t.get("tab_id"): t.get("label") or "" for t in tabs}
    per_tab = {}
    for agent in agents:
        per_tab[agent.get("tab_id")] = per_tab.get(agent.get("tab_id"), 0) + 1
    return {a["pane_id"]: agent_name(a, labels.get(a.get("tab_id"), ""), per_tab[a.get("tab_id")] > 1)
            for a in agents}


IDLE_TOPIC = "topic_idle"  # an idle agent's name, dim grey whatever its account


def topic_tokens(agent, account, name=None, idle=False):
    """{topic_<account> (topic_idle when idle): name, the other topic tokens: None}."""
    title = name or topic_title(agent)
    key = IDLE_TOPIC if idle else f"topic_{account}" if account in NAMED_ACCOUNTS else "topic_other"
    return {token: (title or None) if token == key else None for token in (*TOPIC_TOKENS, IDLE_TOPIC)}


def agent_icon(agent, sub_statuses):
    """The agent row's icon, as for spaces: ‼ waits on you, ◐ works, ⑂ only its
    subtasks run, ✓ finished; none when idle (herdr's state_icon also marks idle)."""
    status = agent.get("agent_status")
    if status in ("blocked", "working"):
        return AGENT_GLYPHS[status]
    if "running" in sub_statuses:
        return BACKGROUND_GLYPH
    return AGENT_GLYPHS["done"] if status == "done" else None


# Spaces column, lines 2+: only the agents waiting on you (blocked), longest wait
# first, one line each ("‼ subject"), at most WAIT_ROWS, then "+N en attente".
# Every other agent is in the Agents column, so no space line reads like an agent.
# Line 1: the space name under one of six tokens, busy (holds agents, bold) or idle
# (dim) x ecosystem color, one set and the others cleared: herdr row styles are
# static and rules only match a token's own value, so the state and the ecosystem
# must be in the token name. The ecosystem is the account most of the space's
# agents run under (pro or perso, any other grey); a space without agents keeps
# the last one seen there, else takes its nearest parent's. A space is the child
# of the space whose folder holds its own (platform_core in
# workspace/), else of the space whose name plus "-" starts its own
# (app-ci next to app): it shows its name without the parent's
# prefix behind a tree prefix ("├ GHA", "└ simul"). Spaces are kept in
# alphabetical order at every level, each child right after its parent; the
# daemon moves them. Nothing is listed by hand: folders come from the panes'
# cwd, colors from the agents' accounts.
ECOSYSTEM_ACCOUNTS = ("pro", "perso")  # accounts with a space color of their own
NAME_STATES = ("blocked", "working", "done", "idle")  # the space's worst state: its name's colour
NAME_TOKENS = tuple(f"space_{state}" for state in NAME_STATES)
WAIT_ROWS = 3
WAIT_TOKENS = (*(f"wait{i}" for i in range(1, WAIT_ROWS + 1)), "wait_more")
# Same line: agents and subagents counted per state, one group per account in its
# color ("‼1 ◐2 ○1 ⑂●2✓1"): count_<perso|pro|codex|other>, idle agents (○) included,
# also in a space where every agent sits idle.
COUNT_TOKENS = tuple(f"count_{name}" for name in (*NAMED_ACCOUNTS, "other"))
AGENT_GLYPHS = {"blocked": "‼", "working": "◐", "done": "✓", "idle": "○"}
# Line 1 starts with space_icon, the most urgent state among the space's agents, only
# when one works, waits on you or has finished, or when only its subagents, workflow
# agents or background tasks work ("⑂", main agent idle or done). herdr's own
# state_icon also draws idle and unknown spaces and takes fixed styles only, so it
# is not used here.
BACKGROUND_GLYPH = "⑂"
ICON_ORDER = ("blocked", "working", "background", "done")
AGENT_TOKENS = ("space_icon", *WAIT_TOKENS, *COUNT_TOKENS)
# A child's icon comes after its name instead ("│ ├ GHA · ◐"): herdr puts " · "
# after every custom token, so an icon in front would push the tree glyphs right.
CHILD_ICON = "child_icon"
# Above line 1, on the first space of a sibling group only: the group's header
# ("└ platform" over "├ charts", "├ service_catalog", "└ socle"), one token per
# ecosystem color like the names.
GROUP_TOKENS = tuple(f"group_{eco}" for eco in ("pro", "perso", "other"))
SPACE_TOKENS = (*AGENT_TOKENS, CHILD_ICON, *NAME_TOKENS, *GROUP_TOKENS)


def icon_tokens(icon, child):
    """{space_icon: icon} for a root space, {child_icon: icon} for a child (CHILD_ICON)."""
    return {"space_icon": None if child else icon, CHILD_ICON: icon if child else None}


def counts_label(statuses, sub_statuses):
    """"‼1 ◐2 ⑂●2✓1": agents then subagents per state, zeros left out; None if empty."""
    parts = [f"{glyph}{statuses.count(state)}" for state, glyph in AGENT_GLYPHS.items() if state in statuses]
    subs = "".join(f"{glyph}{sub_statuses.count(state)}" for state, glyph in subagents.GLYPHS.items()
                   if state in sub_statuses)
    return " ".join(parts + ([f"⑂{subs}"] if subs else [])) or None


def space_ecosystems(ids, parents, accounts, memory):
    """workspace_id -> "pro" | "perso" | "other".

    accounts: workspace_id -> the account of each of its agents (None: unknown).
    memory: workspace_id -> last ecosystem seen from agents; updated, closed spaces dropped.
    """
    for ws in set(memory) - set(ids):
        del memory[ws]
    for ws in ids:
        known = [account for account in accounts.get(ws, []) if account]
        if known:
            top = max(known, key=lambda a: (known.count(a), -known.index(a)))
            memory[ws] = top if top in ECOSYSTEM_ACCOUNTS else "other"

    def eco(ws):
        seen = set()
        while ws is not None and ws not in seen:
            if ws in memory:
                return memory[ws]
            seen.add(ws)
            ws = parents.get(ws)
        return "other"

    return {ws: eco(ws) for ws in ids}


def space_folders(workspaces, panes):
    """workspace_id -> its folder: a pane's cwd named like the space, else the most common one."""
    cwds = {}
    for pane in panes:
        if pane.get("cwd") and not tidy.plugin_pane(pane):  # agent-panel's cwd is its checkout
            cwds.setdefault(pane.get("workspace_id"), []).append(os.path.normpath(pane["cwd"]))
    folders = {}
    for workspace in workspaces:
        paths = cwds.get(workspace.get("workspace_id"), [])
        label = CONTROL.sub("", workspace.get("label") or "")
        pool = [path for path in paths if os.path.basename(path) == label] or paths
        folders[workspace.get("workspace_id")] = max(pool, key=lambda p: (pool.count(p), -len(p))) if pool else None
    return folders


def inside(folder, parent):
    return bool(folder and parent) and folder != parent and folder.startswith(parent.rstrip("/") + "/")


CONFIG = os.environ.get("AGENT_INFO_CONFIG") or os.path.join(HOME, ".config", "chrysa.cockpit", "agent-info.toml")
# Folders that hold other spaces' folders: `containers = [...]` in CONFIG (read at every tick),
# plus AGENT_INFO_CONTAINERS (paths joined by os.pathsep). A space's folder under a container's
# folder => child of that space. Any other folder never makes a parent.


def load_containers():
    """Container folders, normalised: from CONFIG and AGENT_INFO_CONTAINERS."""
    found = {os.path.normpath(os.path.expanduser(p)) for p in os.environ.get("AGENT_INFO_CONTAINERS", "").split(os.pathsep) if p}
    try:
        with open(CONFIG, "rb") as fh:
            listed = tomllib.load(fh).get("containers", [])
    except (OSError, ValueError):
        listed = []
    found |= {os.path.normpath(os.path.expanduser(str(p))) for p in listed if p}
    return found


def space_parents(spaces, containers=None):
    """[(workspace_id, label, folder)] -> {workspace_id: parent workspace_id}.

    The closest space whose folder is a container and holds this one's folder, else the
    longest label that plus "-" starts this one's; the name wins when it is the more
    specific of the two (app-ci in a container's folder goes under app, itself in that
    container, not under the container's own space). A name link that would close a loop
    is skipped.
    """
    containers = load_containers() if containers is None else containers
    parents = {}
    for ws, _, folder in spaces:
        holders = [(len(other_folder), other) for other, _, other_folder in spaces
                   if other != ws and other_folder in containers and inside(folder, other_folder)]
        if holders:
            parents[ws] = max(holders)[1]

    def above(ws, target):  # is target ws or one of its parents?
        seen = set()
        while ws is not None and ws not in seen:
            if ws == target:
                return True
            seen.add(ws)
            ws = parents.get(ws)
        return False

    by_folder = dict(parents)
    for ws, label, _ in spaces:
        if not label:
            continue
        prefixes = sorted((-len(other_label), position, other) for position, (other, other_label, _) in enumerate(spaces)
                          if other != ws and other_label and label.startswith(other_label + "-"))
        prefixes = [(None, other) for _, _, other in prefixes]  # longest label first, then the first listed
        held = by_folder.get(ws)
        parent = next((other for _, other in prefixes if not above(other, ws)
                       and (held is None or (other != held and above(other, held)))), None)
        if parent is not None:
            parents[ws] = parent
    return parents


def moves_to(current, wanted):
    """(workspace_id, insert_index) moves turning current into wanted (index = final place)."""
    order, moves = list(current), []
    for index, ws in enumerate(wanted):
        if order[index] != ws:
            order.remove(ws)
            order.insert(index, ws)
            moves.append((ws, index))
    return moves


def worktree_spaces(listed):
    """Worktree spaces: named by their branch behind worktrees.WORKTREE_MARK, under the space
    of their main checkout (never by name or folder). Returns (listed, parents)."""
    by_folder = {os.path.realpath(folder): ws for ws, _, folder in listed if folder}
    renamed, forced = [], {}
    for ws, label, folder in listed:
        info = worktrees.worktree_of(folder) if folder and os.path.isdir(folder) else None
        main = by_folder.get(os.path.realpath(info[0])) if info else None
        if main and main != ws:
            forced[ws] = main
            label = f"{worktrees.WORKTREE_MARK} {info[1]}"
        renamed.append((ws, label, folder))
    parents = space_parents(renamed)
    parents.update(forced)
    return renamed, parents


def short_name(label, parent_label):
    """label without the leading words it shares with its parent's label (case
    ignored), at least its last word kept: app-ci under app -> ci,
    app-k8s under app-and-more -> k8s, a label with no shared word unchanged."""
    if parent_label is None:
        return label
    words, parent_words = WORDS.findall(label), WORDS.findall(parent_label)
    shared = 0
    while (shared < min(len(words) - 1, len(parent_words))
           and word_key(words[shared]) == word_key(parent_words[shared])):
        shared += 1
    return "".join(words[shared:])


WORDS = re.compile(r"[^-_. ]+[-_. ]*")  # "platform_core" -> "platform_", "core"
INDENT = "\u2800\u2800"  # a blank tree unit; herdr trims spaces around a token, not this blank


def word_key(word):
    return word.rstrip("-_. ").lower()


def near(a, b):
    """Same word, or (5+ letters) one letter added, dropped or changed: colour ~ color."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] or a[i + 1:] == b[i:] or a[i:] == b[i + 1:]


def sibling_groups(spaces, parents):
    """Children of one parent whose names start with the same word (one letter of
    difference allowed) -> {workspace_id: (header, rest)}: header is the shared start
    in its most common spelling ("colour"), rest what each one keeps ("dark")."""
    label_of = {ws: label for ws, label, _ in spaces}
    rests = {ws: short_name(label, label_of.get(parents.get(ws))) for ws, label, _ in spaces if ws in parents}
    clusters = {}
    for ws, rest in rests.items():
        words = WORDS.findall(rest)
        if len(words) < 2:
            continue
        family = clusters.setdefault(parents[ws], [])
        cluster = next((c for c in family if near(word_key(c[0][1][0]), word_key(words[0]))), None)
        if cluster is None:
            family.append([(ws, words)])
        else:
            cluster.append((ws, words))
    groups = {}
    for family in clusters.values():
        for members in family:
            if len(members) < 2:
                continue
            shared = 1
            while (all(len(words) > shared + 1 for _, words in members)
                   and len({words[shared] for _, words in members}) == 1):
                shared += 1
            spellings = [words[0].rstrip("-_. ") for _, words in members]
            first = max(spellings, key=lambda s: (spellings.count(s), -spellings.index(s)))
            lead = members[0][1]
            header = (first + lead[0][len(spellings[0]):] + "".join(lead[1:shared])).rstrip("-_. ")
            for ws, words in members:
                groups[ws] = (header, "".join(words[shared:]))
    return groups


BRANCH, LAST, PIPE = "├ ", "└ ", "│ "  # tree glyphs, one 2-column unit per level


def space_tree(spaces, parents, groups):
    """(order, names, headers) for the sidebar.

    order: spaces sorted alphabetically (case-insensitive) at every level, each child
    right after its parent; a sibling group (sibling_groups) sorts by its header and
    keeps its members together, alphabetically too.
    names: a root keeps its label; a child shows a tree prefix and its short name
    ("├ GHA", "└ supervision-interface", "⠀⠀├ socle").
    headers: on a group's first member only, the group's own tree line ("└ platform").
    That member's name is then its space's second row, which herdr indents by 2
    columns: its prefix drops its first unit.
    """
    label = {ws: text for ws, text, _ in spaces}
    key = str.casefold

    def rest(ws):
        return groups[ws][1] if ws in groups else short_name(label[ws], label.get(parents[ws]))

    kids = {}
    for ws, _, _ in spaces:
        if ws in parents:
            kids.setdefault(parents[ws], []).append(ws)
    order, names, headers = [], {}, {}

    def walk(parent, lead):
        grouped, items = {}, []
        for ws in kids.get(parent, []):
            if ws in groups:
                grouped.setdefault(groups[ws][0], []).append(ws)
            else:
                items.append((rest(ws), [ws], False))
        items += [(header, sorted(members, key=lambda m: key(rest(m))), True) for header, members in grouped.items()]
        items.sort(key=lambda item: key(item[0]))
        for i, (text, members, is_group) in enumerate(items):
            last = i == len(items) - 1
            branch, cont = (LAST, INDENT) if last else (BRANCH, PIPE)
            if not is_group:
                order.append(members[0])
                names[members[0]] = f"{lead}{branch}{text}"
                walk(members[0], lead + cont)
                continue
            for j, member in enumerate(members):
                member_last = j == len(members) - 1
                prefix = lead + cont + (LAST if member_last else BRANCH)
                if j == 0:
                    headers[member] = f"{lead}{branch}{text}"
                    prefix = prefix[2:]
                order.append(member)
                names[member] = f"{prefix}{rest(member)}"
                walk(member, lead + cont + (INDENT if member_last else PIPE))

    for root in sorted((ws for ws, _, _ in spaces if ws not in parents), key=lambda ws: key(label[ws])):
        order.append(root)
        names[root] = label[root]
        walk(root, "")
    return order, names, headers


def group_tokens(header, eco):
    """{group_<eco>: header row text, the other group tokens: None}."""
    return {name: header if name == f"group_{eco}" else None for name in GROUP_TOKENS}


def name_tokens(shown, state):
    """{space_<state>: shown name, the other name tokens: None}."""
    key = f"space_{state}"
    return {name: (shown or None) if name == key else None for name in NAME_TOKENS}


def space_states(agents, details):
    """workspace_id -> worst state of its agents: blocked > working (background tasks
    count) > done > idle. A space without agents is idle."""
    rank = {state: i for i, state in enumerate(NAME_STATES)}
    worst = {}
    for agent in agents:
        ws = agent.get("workspace_id")
        state = agent.get("agent_status")
        if state not in rank or state == "idle":
            state = "working" if background_only(agent, details) else "idle"
        if rank[state] < rank.get(worst.get(ws), len(rank)):
            worst[ws] = state
    return worst


def request(method, params):
    """One socket request; herdr's CLI has no command for some methods (workspace.move)."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(events.socket_path())
        sock.sendall((json.dumps({"id": PLUGIN_ID, "method": method, "params": params}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    reply = json.loads(buf or b"{}")
    if "error" in reply:
        raise RuntimeError(f"{method}: {reply['error']}")
    return reply


def group_spaces(ids, wanted, state):
    """Move spaces into the wanted order. A move that fails is logged and the order is retried
    on the next tick (tried_order is set only when every move went through)."""
    if wanted == ids:
        state["tried_order"] = None
        return
    if state.get("tried_order") == wanted:
        return
    failed = 0
    for ws, index in moves_to(ids, wanted):
        try:
            request("workspace.move", {"workspace_id": ws, "insert_index": index})
        except (OSError, RuntimeError) as error:
            failed += 1
            print(f"workspace.move {ws} -> {index} failed: {error}", file=sys.stderr)
    state["tried_order"] = None if failed else wanted


def background_only(agent, details):
    """True when the agent itself neither works nor waits but a subagent, workflow
    agent or background task of its session runs."""
    subs = details.get(agent.get("pane_id"), {}).get("subs", [])
    return agent.get("agent_status") not in ("working", "blocked") and "running" in subs


def space_tokens(agents, details=None):
    """workspace_id -> count and waiting-agent tokens, for every space that holds agents.

    details: pane_id -> {"account": ..., "subs": [subagent statuses], "name": sidebar name}
    (missing: other account, no subagents, conversation title).
    """
    details = details or {}
    by_space = {}
    for agent in agents:
        by_space.setdefault(agent.get("workspace_id"), []).append(agent)
    tokens = {}
    for ws, members in by_space.items():
        waiting = sorted((a for a in members if a.get("agent_status") == "blocked"),
                         key=lambda a: a.get("state_change_seq") or 0)
        lines = [f"‼ {details.get(a.get('pane_id'), {}).get('name') or topic_title(a) or 'agent'}" for a in waiting]
        extra = len(lines) - WAIT_ROWS
        groups = {}
        for agent in members:
            info = details.get(agent.get("pane_id"), {})
            account = info.get("account") if info.get("account") in NAMED_ACCOUNTS else "other"
            statuses, subs = groups.setdefault(account, ([], []))
            statuses.append(agent.get("agent_status"))
            subs.extend(info.get("subs", []))
        states = {a.get("agent_status") for a in members}
        if any(background_only(a, details) for a in members):
            states.add("background")
        glyphs = {**AGENT_GLYPHS, "background": BACKGROUND_GLYPH}
        icon = next((glyphs[state] for state in ICON_ORDER if state in states), None)
        tokens[ws] = {"space_icon": icon,
                      **{f"wait{i}": lines[i - 1] if i <= len(lines) else None for i in range(1, WAIT_ROWS + 1)},
                      "wait_more": f"+{extra} en attente" if extra > 0 else None,
                      **{f"count_{name}": counts_label(*groups[name]) if name in groups else None
                         for name in (*NAMED_ACCOUNTS, "other")}}
    return tokens


REPORT_MAX = 16  # herdr: "a metadata report may update at most 16 tokens"


def publish_space(workspace_id, tokens):
    """One report per REPORT_MAX tokens; herdr leaves the tokens a report does not name."""
    for start in range(0, len(SPACE_TOKENS), REPORT_MAX):
        args = ["workspace", "report-metadata", workspace_id, "--source", SOURCE, "--ttl-ms", str(TTL_MS)]
        for name in SPACE_TOKENS[start:start + REPORT_MAX]:
            value = CONTROL.sub("", tokens.get(name) or "")
            args += ["--token", f"{name}={value}"] if value else ["--clear-token", name]
        herdr(*args)


def new_state():
    """Daemon memory across ticks: state ages and the blocked states already notified."""
    return {"since": {}, "notified": set(), "first": True, "logs": {}, "watch": [], "panes": [], "marked": {},
            "accounts": {}, "ecosystems": {}}


def tick(shown, state=None, now=None):
    state = new_state() if state is None else state
    now = time.time() if now is None else now
    if time.monotonic() - shown.get("_refreshed", 0) > REFRESH_S:
        shown.clear()
        shown["_refreshed"] = time.monotonic()
    agents = herdr("agent", "list").get("result", {}).get("agents", [])
    track_since(state["since"], agents, now)
    tabs = herdr("tab", "list").get("result", {}).get("tabs", [])
    if mark_tabs(tabs, state["marked"]):
        save_marked(state["marked"])
    names = agent_names(agents, tabs)
    details = {}
    for agent in agents:
        model, account = agent_info(agent)
        state["accounts"][agent["pane_id"]] = (account, model)
        subs = agent_subagents(agent, state["logs"], now)
        name = names[agent["pane_id"]]
        statuses = [s["status"] for s in subs]
        details[agent["pane_id"]] = {"account": account, "subs": statuses, "name": name}
        icon = agent_icon(agent, statuses)
        tokens = {"account": account, "model": model, "agent_icon": icon,
                  **topic_tokens(agent, account, name, idle=icon is None),
                  "age": age_label(now - state["since"][agent["pane_id"]][2]), "doing": agent_doing(agent),
                  **sub_tokens(subs, full=bool(agent.get("focused")))}
        if shown.get(agent["pane_id"]) != tokens:
            publish(agent["pane_id"], tokens)
            shown[agent["pane_id"]] = tokens
    state["logs"] = {path: log for path, log in state["logs"].items() if os.path.exists(path)}
    # What wakes the daemon besides herdr events: each Claude transcript and its
    # subagents folder (a new subagent adds a file there).
    state["watch"] = [p for path in state["logs"] for p in (path, os.path.join(path.removesuffix(".jsonl"), "subagents"))]
    # The focused pane's status line copy: its plan windows and context reach the tab bar at once.
    state["watch"] += [snapshot_path(a["pane_id"]) for a in agents if a.get("focused")]
    prune_snapshots(a["pane_id"] for a in agents)
    state["panes"] = [a["pane_id"] for a in agents]
    state["agents"] = agents
    refresh_tabbar(state)
    subjects = space_tokens(agents, details)
    # Bold space name: an agent there works, waits on you or has finished. A space
    # whose agents all sit idle (herdr relaunches one in each space on restore) dims.
    states = space_states(agents, details)
    workspaces = herdr("workspace", "list").get("result", {}).get("workspaces", [])
    labels = [CONTROL.sub("", w.get("label") or "") for w in workspaces]
    notify_blocked(agents, state, {w.get("workspace_id"): label for w, label in zip(workspaces, labels)}, names)
    state["first"] = False
    panes = herdr("pane", "list").get("result", {}).get("panes", [])
    folders = space_folders(workspaces, panes)
    listed = [(w["workspace_id"], label, folders.get(w["workspace_id"]))
              for w, label in zip(workspaces, labels) if w.get("workspace_id")]
    listed, parents = worktree_spaces(listed)
    groups = sibling_groups(listed, parents)
    order, display, headers = space_tree(listed, parents, groups)
    accounts = {}
    for agent in agents:
        accounts.setdefault(agent.get("workspace_id"), []).append(details[agent["pane_id"]]["account"])
    ecos = space_ecosystems([ws for ws, _, _ in listed], parents, accounts, state.setdefault("ecosystems", {}))
    spaces = {
        f"ws:{ws}": {**dict.fromkeys(AGENT_TOKENS), **subjects.get(ws, {}),
                     **icon_tokens(subjects.get(ws, {}).get("space_icon"), ws in parents),
                     **name_tokens(display[ws], states.get(ws, "idle")),
                     # the header belongs to the parent's row of children: the parent's color
                     **group_tokens(headers.get(ws), ecos.get(parents.get(ws), ecos[ws]))}
        for ws, _, _ in listed
    }
    for key, tokens in spaces.items():
        if shown.get(key) != tokens:
            publish_space(key[3:], tokens)
            shown[key] = tokens
    live = {a["pane_id"] for a in agents} | set(spaces)
    for gone in set(shown) - live - {"_refreshed"}:
        shown.pop(gone, None)
        if gone.startswith("ws:"):
            try:
                publish_space(gone[3:], {})  # space no longer listed: clear its tokens
            except RuntimeError:
                pass  # space closed meanwhile
    group_spaces([ws for ws, _, _ in listed], order, state)
    worktrees.open_linked(panes, herdr, state)
    tidy.run(agents, panes, workspaces, folders, state["since"],
             {pane: info["subs"] for pane, info in details.items()}, names, state, now, herdr, herdr_text,
             lambda title, body: desktop_notify(title, body) if NOTIFY else None, CLOSED)


def daemon():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    with open(PID, "w") as fh:
        fh.write(str(os.getpid()))
    shown, failures = {}, 0
    state = {**new_state(), "since": load_since(), "marked": load_marked()}
    saved = json.dumps(state["since"])
    stream, snapshots_at = events.EventStream(), 0.0
    # Never give up: a vanished pane or a herdr restart must not kill the monitor.
    # Errors go to daemon.log; repeated failures back off instead of exiting.
    while True:
        try:
            if (
                time.monotonic() - snapshots_at >= POLL_S
            ):  # docker ps / ss: slow, not urgent
                services.save_snapshots()
                snapshots_at = time.monotonic()
            tick(shown, state)
            if json.dumps(state["since"]) != saved:
                save_since(state["since"])
                saved = json.dumps(state["since"])
            stream.follow(state["panes"])
            failures = 0
        except Exception:
            failures += 1
            traceback.print_exc()
            sys.stderr.flush()
            time.sleep(min(60.0, 2.0 ** min(failures, 6)))
            continue
        wait_for_change(stream, state["watch"], POLL_S, on_step=lambda: refresh_tabbar(state))


def wait_for_change(stream, watch, longest, on_step=None):
    """Until a herdr event, a watched file changes, or longest seconds (ages, stalls).
    on_step runs every TABBAR_S while waiting, so the tab bar KPIs stay fresh."""
    deadline = time.monotonic() + longest
    before = events.file_signature(watch)
    next_step = time.monotonic() + TABBAR_S
    while time.monotonic() < deadline:
        if stream.wait(min(events.FILE_CHECK_S, max(0.0, deadline - time.monotonic()))):
            return
        if events.file_signature(watch) != before:
            return
        if on_step and time.monotonic() >= next_step:
            on_step()
            next_step = time.monotonic() + TABBAR_S


def mark_tabs_once():
    """One mark pass outside the daemon (`monitor.py tabs`)."""
    marked = load_marked()
    if mark_tabs(herdr("tab", "list").get("result", {}).get("tabs", []), marked):
        save_marked(marked)


def running_pid():
    try:
        pid = int(open(PID).read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def ensure():
    if running_pid():
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "daemon.log"), "ab") as log:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "daemon"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


def stop():
    pid = running_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)


def write_containers(folders):
    """Rewrite CONFIG with the given container folders (atomic replace)."""
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    body = "".join(f'  "{p}",\n' for p in sorted(folders))
    text = ("# Folders that hold other projects: a space whose folder sits under one of them nests under its space.\n"
            "# Managed by `monitor.py containers add|remove`; read at every tick, no restart needed.\n"
            f"containers = [\n{body}]\n")
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, CONFIG)


def containers_command(args):
    """containers list | add <folder> | remove <folder>: edits CONFIG; the daemon reads it next tick."""
    action = args[0] if args else "list"
    if action == "list":
        print("\n".join(sorted(load_containers())))
        return
    if action not in ("add", "remove") or len(args) != 2:
        sys.exit("usage: monitor.py containers list | add <folder> | remove <folder>")
    folder = os.path.normpath(os.path.expanduser(args[1]))
    if not os.path.isdir(folder):
        sys.exit(f"not a directory: {folder}")
    current = load_containers()
    current.add(folder) if action == "add" else current.discard(folder)
    write_containers(current)
    print(f"{action} {folder}: {len(current)} container(s)")


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "ensure"
    if command == "containers":
        return containers_command(sys.argv[2:])
    {"ensure": ensure, "daemon": daemon, "stop": stop, "tabs": mark_tabs_once}.get(command, ensure)()


if __name__ == "__main__":
    main()
