"""LLM agents herdr runs: how to read each one's account, model and plan windows.

Each provider is configured in llms.toml (the shipped default, or the file named by
AGENT_INFO_LLMS / ~/.config/chrysa.agent-info/llms.toml). The file is re-read when it
changes, so a new LLM or a changed account label needs no daemon restart.

    [llm.<herdr agent name>]
    kind = "claude" | "codex" | "opencode" | "jsonl"

kind "jsonl" reads any agent that writes one JSON-lines transcript per session:
    root    directory holding the transcripts (default ~/.<name>)
    glob    pattern under root, "{session}" is the session id
    model   regex, group 1 = the last model name in the file
    account fixed account label (default: the agent name)
"""

import glob
import json
import os
import re
import sys
import tomllib

HOME = os.path.expanduser("~")
DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llms.toml")
HOURS_PER_DAY = 24
MINUTES_PER_HOUR = 60
SECONDS_PER_MINUTE = 60
USER_CONFIG = os.environ.get("AGENT_INFO_LLMS") or os.path.expanduser("~/.config/chrysa.agent-info/llms.toml")

TAIL_BYTES = 256 * 1024

TRANSCRIPTS = {}  # session id -> transcript path: the daemon ticks often, globbing is not free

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

def claude_dirs():
    """Distinct Claude config dirs (~/.claude is often a symlink to one of them)."""
    return sorted({os.path.realpath(d) for d in glob.glob(f"{HOME}/.claude*") if os.path.isdir(d)})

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

def reset_label(seconds):
    """Time to a window's reset: "45m", "3h05", "4j14h"."""
    minutes = max(0, int(seconds // SECONDS_PER_MINUTE))
    if minutes < MINUTES_PER_HOUR:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, MINUTES_PER_HOUR)
    return f"{hours}h{minutes:02d}" if hours < HOURS_PER_DAY else f"{hours // HOURS_PER_DAY}j{hours % HOURS_PER_DAY:02d}h"

def window_label(label, used, reset, now):
    """"hebdo 72% (reset 4j14h)", None once the window has reset."""
    if reset and reset <= now:
        return None
    return f"{label} {round(used)}%" + (f" (reset {reset_label(reset - now)})" if reset else "")

CODEX_ROLLOUTS = {}  # session id -> rollout file: located once per session, the daemon ticks often

CODEX_TAIL = 512 * 1024  # the latest rate limits sit at the end of the rollout

CODEX_WINDOWS = ((300, "5h"), (10080, "hebdo"))  # window_minutes -> label, in tab bar order

def codex_rollout(session_id):
    """The newest rollout file of a Codex session, None when there is none."""
    known = CODEX_ROLLOUTS.get(session_id)
    if known:
        return known
    files = glob.glob(f"{HOME}/.codex/sessions/**/*{session_id}*.jsonl", recursive=True)
    if not files:
        return None
    CODEX_ROLLOUTS[session_id] = max(files, key=os.path.getmtime)
    return CODEX_ROLLOUTS[session_id]

def codex_limits(path):
    """{label: (% used, resets_at)}: the latest reading of each rate-limit window in a rollout."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - CODEX_TAIL))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    labels = dict(CODEX_WINDOWS)
    readings = {}
    for line in lines:
        if '"rate_limits"' not in line:
            continue
        try:
            data = json.loads(line)
        except ValueError:  # the first line of the tail is usually cut
            continue
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else data
        limits = payload.get("rate_limits") if isinstance(payload, dict) else None
        for slot in ("primary", "secondary"):
            window = limits.get(slot) if isinstance(limits, dict) else None
            label = labels.get(window.get("window_minutes")) if isinstance(window, dict) else None
            if label and window.get("used_percent") is not None:
                readings[label] = (window["used_percent"], window.get("resets_at"))
    return readings


def codex_info(session_id):
    path = codex_rollout(session_id) if session_id else None
    if not path:
        return None, None
    model = last_match(path, r'"model":\s*"([^"]+)"')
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


def agent_quotas(agent, now):
    """Plan windows of the agent's session, from its provider: [] when it has none."""
    return REGISTRY.quotas(agent, now)


def codex_quotas(session, now):
    """["5h 86% (reset 2h00)", "hebdo 14% (reset 2j00h)"] for a Codex session;
    windows already reset are left out. [] without a rollout."""
    path = codex_rollout(session) if session else None
    if not path:
        return []
    readings = codex_limits(path)
    parts = []
    for _, label in CODEX_WINDOWS:
        if label in readings:
            part = window_label(label, *readings[label], now)
            parts += [part] if part else []
    return parts


def expand_home(path):
    """A path under ~ resolved against HOME (read at call time, so tests can move it)."""
    return os.path.join(HOME, path.removeprefix("~/")) if path.startswith("~/") else path


class Llm:
    """One configured agent kind. Subclasses read their own session files."""

    def __init__(self, name, **options):
        self.name = name
        self.options = options

    def info(self, session, cwd):
        """(model, account) of the session; (None, None) when unknown."""
        return None, None

    def quotas(self, session, now):
        return []


class ClaudeLlm(Llm):
    def info(self, session, cwd):
        return claude_info(session) if session else (None, None)


class CodexLlm(Llm):
    def info(self, session, cwd):
        return codex_info(session) if session else (None, None)

    def quotas(self, session, now):
        return codex_quotas(session, now)


class OpencodeLlm(Llm):
    def info(self, session, cwd):
        return opencode_info(cwd)


class JsonlLlm(Llm):
    """Any agent with one JSON-lines transcript per session, described in llms.toml."""

    def info(self, session, cwd):
        if not session:
            return None, None
        root = expand_home(self.options.get("root") or f"~/.{self.name}")
        pattern = self.options.get("glob", "**/*{session}*.jsonl").replace("{session}", session)
        files = glob.glob(os.path.join(root, pattern), recursive=True)
        if not files:
            return None, None
        model = last_match(max(files, key=os.path.getmtime), self.options.get("model", r'"model":\s*"([^"]+)"'))
        return (short_model(model) if model else None), self.options.get("account", self.name)


KINDS = {"claude": ClaudeLlm, "codex": CodexLlm, "opencode": OpencodeLlm, "jsonl": JsonlLlm}


class Registry:
    """The configured agents by herdr agent name, reloaded when their config file changes."""

    def __init__(self):
        self.path = None
        self.stamp = None
        self.llms = {}
        self.error = None

    def reload_if_changed(self):
        path = USER_CONFIG if os.path.isfile(USER_CONFIG) else DEFAULT_CONFIG
        try:
            stamp = (path, os.path.getmtime(path))
        except OSError:
            return
        if stamp == self.stamp:
            return
        try:
            self.llms = self.parse(path)
            self.error = None
        except (OSError, ValueError, KeyError) as exc:  # keep the last good config, say why
            self.error = f"{path}: {exc}"
            print(f"agent-info: llms config not loaded, {self.error}", file=sys.stderr)
        self.stamp = stamp

    @staticmethod
    def parse(path):
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        llms = {}
        for name, spec in (data.get("llm") or {}).items():
            kind = spec.get("kind", name)
            if kind not in KINDS:
                raise ValueError(f"[llm.{name}] unknown kind {kind!r}")
            llms[name] = KINDS[kind](name, **{k: v for k, v in spec.items() if k != "kind"})
        return llms

    def get(self, agent):
        return self.llms.get((agent or {}).get("agent", ""))

    def info(self, agent):
        """(model, account) for an agent; (None, None) when its kind is not configured."""
        llm = self.get(agent)
        if llm is None:
            return None, None
        session = (agent.get("agent_session") or {}).get("value")
        return llm.info(session, agent.get("cwd"))

    def quotas(self, agent, now):
        llm = self.get(agent)
        session = (agent.get("agent_session") or {}).get("value")
        return llm.quotas(session, now) if llm and session else []


REGISTRY = Registry()
