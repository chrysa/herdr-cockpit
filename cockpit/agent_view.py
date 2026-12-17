#!/usr/bin/env python3
"""Filters for herdr's native Agents column, through `agent.view.set`.

Three independent filters, combined with "all":
- profile: the Claude account an agent runs on (`$account` token from
  chrysa.agent-info), cycled through the accounts currently seen;
- active: only agents working or blocked;
- space: only agents of the space selected in herdr (on by default, so the
  column follows the selected space; `reset` shows every agent).
State lives in the plugin state dir and is re-applied at startup, since herdr
drops the view when the server exits.

Usage: agent_view.py profile | active | space | sort | reset | apply
"""
import json
import os
import socket
import struct
import sys
import time

SOURCE = "plugin:chrysa.cockpit"
STATE_DIR = os.environ.get("HERDR_PLUGIN_STATE_DIR") or os.path.expanduser("~/.local/state/chrysa.cockpit")
STATE = os.path.join(STATE_DIR, "agent-view.json")
NONE = {"profile": "", "active": False, "space": False, "attention": False}
# State before any key is pressed: the selected space, in herdr's "priority"
# order (an active view replaces herdr's own sort, so the view carries it).
DEFAULT = {**NONE, "space": True, "attention": True}


def socket_path():
    return os.environ.get("HERDR_SOCKET_PATH") or os.path.expanduser("~/.config/herdr/herdr.sock")


# herdr drops agent views when its server exits. The space-switch hook re-applies
# the view only when the server changed since the last apply: setting a view resets
# the Agents column, selection included, so it must not happen on every switch.
# The server is identified by the PID of the process listening on the socket
# (SO_PEERCRED) and its start time (/proc/<pid>/stat field 22): a restarted server
# gets a new pair, even when its new socket file reuses the old inode and mtime.
SERVER_MARK = os.path.join(STATE_DIR, "applied-server")
STAT_STARTTIME = 19  # field 22 of /proc/<pid>/stat, counted after the "(comm)" field


def server_pid(path):
    """PID of the process listening on the socket, or 0 when unknown (non-Linux, no server)."""
    peercred = getattr(socket, "SO_PEERCRED", None)
    if peercred is None:
        return 0
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(path)
            creds = sock.getsockopt(socket.SOL_SOCKET, peercred, struct.calcsize("3i"))
    except OSError:
        return 0
    return struct.unpack("3i", creds)[0]


def process_start(pid):
    """Start time of a process in clock ticks since boot, or "" when unreadable."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return ""
    return fields[STAT_STARTTIME] if len(fields) > STAT_STARTTIME else ""


def server_id():
    path = socket_path()
    pid = server_pid(path)
    start = process_start(pid) if pid else ""
    if start:
        return f"pid:{pid}:{start}"
    # Fallback (no peer credentials or no /proc): the socket file identity. It can
    # miss a restart that recreates the socket with the same inode and mtime.
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return f"{st.st_ino}:{st.st_mtime_ns}"


def remember_server():
    os.makedirs(os.path.dirname(SERVER_MARK), exist_ok=True)
    with open(SERVER_MARK, "w") as fh:
        fh.write(server_id())


def server_changed():
    try:
        with open(SERVER_MARK) as fh:
            return fh.read().strip() != server_id()
    except OSError:
        return True


def call(method, params):
    path = socket_path()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(path)
        sock.sendall((json.dumps({"id": "agent-view", "method": method, "params": params}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf or b"{}")


def load():
    try:
        with open(STATE) as fh:
            return {**DEFAULT, **json.load(fh)}
    except (OSError, ValueError):
        return dict(DEFAULT)


def save(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE, "w") as fh:
        json.dump(state, fh)


def build_filter(state):
    """The agent.view.set filter for a state, or None when nothing is filtered."""
    clauses = []
    if state["profile"]:
        clauses.append({"op": "eq", "field": {"token": "account"}, "value": state["profile"]})
    if state["active"]:
        clauses.append({"op": "in", "field": "status", "values": ["working", "blocked"]})
    if state["space"]:
        clauses.append({"op": "eq", "field": "workspace_id", "value": {"context": "current_workspace_id"}})
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else {"op": "all", "filters": clauses}


def label(state):
    """Short: herdr draws it over the Agents header and cuts the title when long."""
    parts = [state["profile"]] if state["profile"] else []
    parts += ["actifs"] if state["active"] else []
    parts += ["ce space"] if state["space"] else []
    parts += ["priorité"] if state.get("attention") else []
    return " · ".join(parts) or "tous"


def accounts():
    """Accounts currently reported on agents, sorted ("" first = every profile)."""
    agents = call("agent.list", {}).get("result", {}).get("agents", [])
    found = {(a.get("tokens") or {}).get("account") for a in agents}
    return [""] + sorted(a for a in found if a)


# herdr's two native orders ("priority" = attention queue, "spaces" = layout
# order), given explicitly because an active view drops herdr's own sort.
SORT_ATTENTION = [{"field": "attention", "order": "desc"}, {"field": "state_change_seq", "order": "desc"}]
SORT_SPACES = [{"field": "workspace_order"}, {"field": "tab_order"}, {"field": "pane_order"}]


def apply(state):
    query = build_filter(state)
    if query is None and not state.get("attention"):
        return call("agent.view.clear", {"source": SOURCE})
    params = {"source": SOURCE, "label": label(state),
              "filter": query or {"op": "exists", "field": "pane_id"},
              "sort": SORT_ATTENTION if state.get("attention") else SORT_SPACES}
    return call("agent.view.set", params)


def notify(state):
    call("notification.show", {"title": "Agents : " + label(state)})


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "apply"
    state = load()
    if command == "profile":
        order = accounts()
        state["profile"] = order[(order.index(state["profile"]) + 1) % len(order)] if state["profile"] in order else ""
    elif command == "sort":
        state["attention"] = not state.get("attention")
    elif command in ("active", "space"):
        state[command] = not state[command]
    elif command == "reset":
        state = dict(NONE)
    if command == "refresh":  # space switch: only after a server restart
        if not server_changed():
            return
        command = "apply"
    if command != "apply":
        save(state)
    apply_when_ready(state) if command == "apply" else apply(state)
    remember_server()
    if command != "apply":
        notify(state)


def apply_when_ready(state, wait_s=10.0, step_s=0.5, sleep=time.sleep):
    """apply(), retried while the herdr socket is not up yet (server just starting)."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return apply(state)
        except OSError:
            if time.monotonic() >= deadline:
                raise
            sleep(step_s)


if __name__ == "__main__":
    main()
