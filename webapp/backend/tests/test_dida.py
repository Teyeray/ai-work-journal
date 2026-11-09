"""滴答清单: the MCP client over JSON/SSE, the day card, and the chat bridge.

No network: every test replaces the transport with a fake that mimics the
TickTick MCP server, which wraps list results as structuredContent {"result": [...]}.
"""
import json

import pytest

from app import chat, config, dida

DAY = "2026-11-09"

PROJECTS = {"result": [{"id": "p1", "name": "🧠工作"}, {"id": "inbox", "name": "Inbox"}]}
TASKS = {"result": [
    {"id": "t3", "title": "框架架构设计", "projectId": "p1", "columnName": "InoLab",
     "startDate": "2026-11-09T10:00:00+0800", "dueDate": "2026-11-09T11:30:00+0800",
     "priority": 3, "status": 2, "completedTime": "2026-11-09T11:16:25+0800"},
    {"id": "t1", "title": "hanresslens paper", "projectId": "p1", "columnName": "RSI",
     "startDate": "2026-11-09T00:00:00+0800", "dueDate": "2026-11-09T00:00:00+0800",
     "isAllDay": True, "priority": 3, "status": 0},
    {"id": "t2", "title": "人力填报", "projectId": "inbox",
     "startDate": "2026-11-09T09:00:00+0800", "dueDate": "2026-11-09T10:00:00+0800",
     "priority": 0, "status": 0},
    {"id": "t4", "title": "昨天的任务", "startDate": "2026-11-08T09:00:00+0800", "status": 0},
    {"id": "t5", "title": "昨晚收尾", "startDate": "2026-11-08T22:00:00+0800",
     "status": 2, "completedTime": "2026-11-09T00:10:00+0800"},
]}


@pytest.fixture()
def mcp(monkeypatch):
    """A configured client talking to a fake server; returns the recorded calls."""
    calls = []

    def rpc(method, params, timeout=None):
        calls.append((method, dict(params)))
        if method == "tools/list":
            return {"tools": [{"name": "list_projects", "description": "List projects."},
                              {"name": "create_task", "description": "Create a task."}]}
        name = params.get("name")
        if name == "get_tool_details":
            return {"structuredContent": {"tool": {"name": params["arguments"]["tool_name"]}}}
        if name == "list_projects":
            return {"structuredContent": PROJECTS}
        if name == "list_undone_tasks_by_date":
            undone = [t for t in TASKS["result"] if t.get("status") != 2]
            return {"structuredContent": {"result": undone}}
        if name == "list_completed_tasks_by_date":
            done = [t for t in TASKS["result"] if t.get("status") == 2]
            return {"structuredContent": {"result": done}, "content": [{"type": "text", "text": "[]"}]}
        if name == "create_task":
            return {"structuredContent": {"id": "new", "title": params["arguments"]["title"]}}
        return {"isError": True, "content": [{"type": "text", "text": "Unknown tool: " + str(name)}]}

    monkeypatch.setattr(config, "DIDA_TOKEN", "dp_test")
    monkeypatch.setattr(config, "DIDA", {**config.DIDA, "enabled": True})
    monkeypatch.setattr(config, "CHAT", {**config.CHAT, "dida": True})
    monkeypatch.setattr(dida, "_rpc", rpc)
    monkeypatch.setattr(dida, "available", lambda: True)
    dida._clear_cache()
    yield calls
    dida._clear_cache()


def test_agenda_normalises_tasks_and_sorts_them(mcp):
    a = dida.agenda(DAY)
    assert a["ok"] is True and a["day"] == DAY
    assert [t["title"] for t in a["tasks"]] == ["hanresslens paper", "昨晚收尾", "人力填报", "框架架构设计"]
    all_day, nine, arch = a["tasks"][0], a["tasks"][2], a["tasks"][3]
    assert all_day["all_day"] is True and all_day["at"] == "2026-11-09T00:00:00+08:00"
    assert nine["project"] == "Inbox" and nine["at"] == "2026-11-09T09:00:00+08:00"
    assert arch["done"] is True and arch["done_at"] == "2026-11-09T11:16:25+08:00"
    assert arch["project"] == "🧠工作" and arch["column"] == "InoLab"
    assert (a["n_tasks"], a["n_done"]) == (4, 2)


def test_a_task_from_another_day_is_dropped(mcp):
    assert "昨天的任务" not in [t["title"] for t in dida.agenda(DAY)["tasks"]]


def test_agenda_asks_the_server_for_the_local_day(mcp):
    dida.agenda(DAY)
    search = [p for m, p in mcp if m == "tools/call" and p["name"] == "list_undone_tasks_by_date"][0]
    assert search["arguments"]["search"] == {"startDate": "2026-11-09T00:00:00+08:00",
                                             "endDate": "2026-11-09T23:59:59+08:00"}


def test_agenda_is_cached_until_something_is_written(mcp):
    dida.agenda(DAY)
    n = len(mcp)
    dida.agenda(DAY)
    assert len(mcp) == n
    dida.call("create_task", {"title": "新任务"})
    dida.agenda(DAY)
    assert len(mcp) > n + 1


def test_bad_day_is_a_value_error_not_a_server_call(mcp):
    with pytest.raises(ValueError):
        dida.agenda("11月9号")
    assert mcp == []


def test_server_errors_are_reported_per_source(mcp, monkeypatch):
    def boom(method, params, timeout=None):
        raise dida.DidaError("HTTP 401 from mcp.dida365.com")
    monkeypatch.setattr(dida, "_rpc", boom)
    dida._clear_cache()
    a = dida.agenda(DAY)
    assert a["ok"] is False and "401" in a["error"] and a["tasks"] == []


def test_writes_are_classified(mcp):
    assert dida.is_write("create_task") and dida.is_write("complete_task")
    assert not dida.is_write("list_projects") and not dida.is_write("search_task")


def test_text_blocks_are_parsed_when_there_is_no_structured_content(mcp, monkeypatch):
    monkeypatch.setattr(dida, "_rpc", lambda m, p, timeout=None: {"content": [
        {"type": "text", "text": json.dumps({"k": 1})}]})
    assert dida.call("get_user_preference") == [{"k": 1}]


def test_error_results_become_dida_errors():
    with pytest.raises(dida.DidaError):
        dida._payload({"isError": True, "content": [{"type": "text", "text": "bad arg"}]})


def test_sse_frames_are_decoded():
    assert dida._decode('event: message\ndata: {"result": {"ok": 1}}\n\n') == {"result": {"ok": 1}}
    assert dida._decode('{"result": 2}') == {"result": 2}
    with pytest.raises(dida.DidaError):
        dida._decode("")
    with pytest.raises(dida.DidaError):
        dida._decode("garbage")


def test_chat_bridge_reports_tools_and_calls(mcp):
    assert "dida_day" in {s["function"]["name"] for s in chat.tool_schemas()}
    day = chat.call_tool("dida_day", {"day": DAY})
    assert day["n_tasks"] == 4 and day["tasks"][0]["title"] == "hanresslens paper"
    names = chat.call_tool("dida_tools", {})
    assert "list_projects" in names["tools"][0]
    assert chat.call_tool("dida_tool_details", {"name": "create_task"})["tool"] == {"name": "create_task"}
    created = chat.call_tool("dida_call", {"name": "create_task", "args": '{"title": "新任务"}'})
    assert created["summary"] == "create_task 完成" and created["result"]["id"] == "new"
    assert "error" in chat.call_tool("dida_call", {"name": "no_such_tool"})
    assert "error" in chat.call_tool("dida_call", {})


def test_chat_tools_are_off_without_a_token(mcp, monkeypatch):
    monkeypatch.setattr(dida, "available", lambda: False)
    monkeypatch.setattr(config, "CHAT", {**config.CHAT, "dida": True})
    assert "dida_day" not in {s["function"]["name"] for s in chat.tool_schemas()}
    assert "error" in chat.call_tool("dida_day", {})