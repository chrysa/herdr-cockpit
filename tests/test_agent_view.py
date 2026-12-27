import os
import socket
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "cockpit"))

import agent_view  # noqa: E402


def test_no_filter_when_nothing_selected():
    assert agent_view.build_filter(dict(agent_view.NONE)) is None


def test_default_shows_only_the_selected_space(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_view, "STATE", str(tmp_path / "missing.json"))
    assert agent_view.build_filter(agent_view.load()) == {
        "op": "eq", "field": "workspace_id", "value": {"context": "current_workspace_id"}}


def test_reset_shows_every_agent(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(agent_view, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(agent_view, "STATE", str(tmp_path / "agent-view.json"))
    monkeypatch.setattr(agent_view, "call", lambda method, params: calls.append((method, params)) or {})
    monkeypatch.setattr(sys, "argv", ["agent_view.py", "reset"])
    agent_view.main()
    assert calls[0][0] == "agent.view.clear"
    assert agent_view.load() == agent_view.NONE


def test_single_filter_is_not_wrapped():
    assert agent_view.build_filter({"profile": "pro", "active": False, "space": False}) == {
        "op": "eq", "field": {"token": "account"}, "value": "pro"}


def test_filters_combine_with_all():
    query = agent_view.build_filter({"profile": "", "active": True, "space": True})
    assert query["op"] == "all"
    assert [f["field"] for f in query["filters"]] == ["status", "workspace_id"]


def test_label():
    assert agent_view.label({"profile": "perso", "active": True, "space": False}) == "perso · actifs"
    assert agent_view.label(dict(agent_view.NONE)) == "tous"
    assert agent_view.label(dict(agent_view.DEFAULT)) == "ce space · priorité"


def test_default_keeps_the_native_priority_order(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(agent_view, "STATE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(agent_view, "call", lambda method, params: calls.append((method, params)) or {})
    agent_view.apply(agent_view.load())
    assert calls[-1][1]["sort"] == agent_view.SORT_ATTENTION


def test_space_order_is_explicit_when_filtered(monkeypatch):
    calls = []
    monkeypatch.setattr(agent_view, "call", lambda method, params: calls.append((method, params)) or {})
    agent_view.apply({"profile": "", "active": False, "space": True, "attention": False})
    assert calls[-1][1]["sort"] == agent_view.SORT_SPACES


def test_sort_only_view_keeps_every_agent(monkeypatch):
    calls = []
    monkeypatch.setattr(agent_view, "call", lambda method, params: calls.append((method, params)) or {})
    agent_view.apply({"profile": "", "active": False, "space": False, "attention": True})
    method, params = calls[-1]
    assert method == "agent.view.set"
    assert params["filter"] == {"op": "exists", "field": "pane_id"}
    assert params["sort"][0] == {"field": "attention", "order": "desc"}


def test_apply_waits_for_the_socket_at_startup(monkeypatch):
    attempts = []

    def flaky(state):
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionRefusedError("server starting")
        return {"result": {"active": True}}

    monkeypatch.setattr(agent_view, "apply", flaky)
    assert agent_view.apply_when_ready(dict(agent_view.DEFAULT), sleep=lambda s: None) == {"result": {"active": True}}
    assert len(attempts) == 3


def test_apply_gives_up_after_the_wait(monkeypatch):
    monkeypatch.setattr(agent_view, "apply", lambda state: (_ for _ in ()).throw(FileNotFoundError("no socket")))
    try:
        agent_view.apply_when_ready(dict(agent_view.DEFAULT), wait_s=0, sleep=lambda s: None)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("expected the socket error")


def test_refresh_reapplies_only_after_a_server_restart(monkeypatch, tmp_path):
    sock = tmp_path / "herdr.sock"
    sock.write_text("")
    calls = []
    server = {"id": "pid:100:5000"}
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock))
    monkeypatch.setattr(agent_view, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(agent_view, "STATE", str(tmp_path / "agent-view.json"))
    monkeypatch.setattr(agent_view, "SERVER_MARK", str(tmp_path / "applied-server"))
    monkeypatch.setattr(agent_view, "server_id", lambda: server["id"])
    monkeypatch.setattr(agent_view, "call", lambda method, params: calls.append(method) or {})
    monkeypatch.setattr(sys, "argv", ["agent_view.py", "refresh"])
    agent_view.main()  # never applied: apply
    agent_view.main()  # same server: nothing, the column keeps its selection
    assert calls == ["agent.view.set"]
    server["id"] = "pid:101:5100"  # new server process
    agent_view.main()
    assert calls == ["agent.view.set", "agent.view.set"]


def test_server_id_uses_listening_process_not_socket_file(monkeypatch, tmp_path):
    """Regression: a recreated socket may keep inode and mtime; the PID+start time must not."""
    sock_path = tmp_path / "herdr.sock"
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock_path))
    ids = []
    for _ in range(2):
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(sock_path))
        srv.listen(1)
        ids.append(agent_view.server_id())
        srv.close()
        sock_path.unlink()
    me = f"pid:{os.getpid()}:{agent_view.process_start(os.getpid())}"
    if hasattr(socket, "SO_PEERCRED") and os.path.exists("/proc/self/stat"):
        assert ids == [me, me]  # same listening process: same identity
    monkeypatch.setattr(agent_view, "server_pid", lambda path: 4242)
    monkeypatch.setattr(agent_view, "process_start", lambda pid: "777")
    assert agent_view.server_id() == "pid:4242:777"


def test_server_id_falls_back_to_socket_file(monkeypatch, tmp_path):
    sock = tmp_path / "herdr.sock"
    sock.write_text("")
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock))
    monkeypatch.setattr(agent_view, "server_pid", lambda path: 0)
    st = os.stat(sock)
    assert agent_view.server_id() == f"{st.st_ino}:{st.st_mtime_ns}"
    sock.unlink()
    assert agent_view.server_id() == ""


def test_process_start_unknown_pid_is_empty():
    assert agent_view.process_start(2**22 + 12345) == ""
