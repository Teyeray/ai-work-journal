"""Dida365 (滴答清单) tasks, read through the Dida365 MCP server.

Two callers:
- the dashboard shows one day's task schedule (app/api.py, /api/v1/dida/agenda);
- the chat agent reaches the whole MCP tool set through four bridge tools
  (dida_day / dida_tools / dida_tool_details / dida_call). The MCP schemas are
  large, so the agent reads them only when it needs to write.

The server speaks JSON-RPC over HTTP and answers with JSON or an SSE stream.
"""
import datetime as dt
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

from . import config
from .timeutil import tz

# read-only MCP tools; anything else changes the user's data
READ_PREFIXES = ("list_", "get_", "search", "fetch", "filter_", "query_")

_CACHE: dict = {}
_LOCK = threading.Lock()


class DidaError(Exception):
    """The MCP server answered with an error, or could not be reached."""


def available() -> bool:
    return bool(config.DIDA.get("enabled") and config.DIDA_TOKEN)


def is_write(name: str) -> bool:
    return not str(name or "").startswith(READ_PREFIXES)


# ---------------------------------------------------------------- transport

def _rpc(method: str, params: dict, timeout: float = None) -> dict:
    cfg = config.DIDA
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(cfg["url"], body, {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {config.DIDA_TOKEN}",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout or cfg["timeout"]) as r:
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise DidaError(f"HTTP {e.code} from {urllib.parse.urlsplit(cfg['url']).netloc}") from None
    except (urllib.error.URLError, OSError) as e:
        raise DidaError(f"cannot reach Dida365: {getattr(e, 'reason', e)}") from None
    msg = _decode(text)
    if "error" in msg:
        err = msg["error"]
        raise DidaError(str(err.get("message") if isinstance(err, dict) else err)[:300])
    return msg.get("result") or {}


def _decode(text: str) -> dict:
    text = text.strip()
    if text.startswith("{"):
        return json.loads(text)
    for line in reversed(text.splitlines()):      # SSE stream: the last data frame is the answer
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise DidaError("empty response from Dida365")


def _payload(result: dict):
    """MCP results carry both text blocks and structuredContent; prefer the latter."""
    if result.get("isError"):
        raise DidaError(_text_blocks(result)[0][:300])
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    return _text_blocks(result)


def _text_blocks(result: dict):
    out = []
    for c in result.get("content") or []:
        t = c.get("text") if isinstance(c, dict) else None
        if not t:
            continue
        try:
            out.append(json.loads(t))
        except ValueError:
            out.append(t)
    return out


def _cached(key, ttl: float, build):
    now = dt.datetime.now().timestamp()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = build()
    with _LOCK:
        _CACHE[key] = (now, val)
    return val


def _clear_cache():
    with _LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------- MCP tools

def tools() -> list:
    """[{name, description}] of every tool the MCP server offers."""
    def build():
        defs = (_rpc("tools/list", {}) or {}).get("tools") or []
        return [{"name": t["name"], "description": (t.get("description") or "").strip()} for t in defs]
    return _cached("tools", 3600, build)


def tool_details(name: str) -> dict:
    """Full description and input schema of one MCP tool."""
    res = _payload(_rpc("tools/call", {"name": "get_tool_details", "arguments": {"tool_name": name}}))
    return res.get("tool", res) if isinstance(res, dict) else {"tool": res}


def call(name: str, args: dict = None):
    """Run one MCP tool; returns its payload (parsed JSON when the tool prints JSON)."""
    if not available():
        raise DidaError("Dida365 is not configured")
    res = _rpc("tools/call", {"name": name, "arguments": args or {}})
    if is_write(name):
        _clear_cache()                  # the day's schedule may have changed
    data = _payload(res)
    items = data.get("result") if isinstance(data, dict) and set(data) == {"result"} else data
    return items if items is not None else data


def _items(name: str, args: dict) -> list:
    data = call(name, args)
    return data if isinstance(data, list) else []


# ---------------------------------------------------------------- day schedule

def projects() -> dict:
    """project id → display name (the inbox included)."""
    def build():
        rows = _items("list_projects", {})
        return {p.get("id"): p.get("name") or "" for p in rows if isinstance(p, dict) and p.get("id")}
    return _cached("projects", 600, build)


def _ts(s):
    """Dida365 prints +0800; give the UI the same ISO shape as the rest of the app."""
    if not s:
        return None
    if isinstance(s, dt.datetime):
        d = s
    else:
        txt = s.strip()
        if txt[-5:].startswith(("+", "-")) and ":" not in txt[-5:]:
            txt = txt[:-2] + ":" + txt[-2:]
        try:
            d = dt.datetime.fromisoformat(txt.replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=tz())
    return d.astimezone(tz()).isoformat(timespec="seconds")


def _task(t: dict, names: dict) -> dict:
    start, due = _ts(t.get("startDate")), _ts(t.get("dueDate"))
    return {
        "id": t.get("id"),
        "title": t.get("title") or "",
        "start": start,
        "due": due,
        "at": start or due,
        "all_day": bool(t.get("isAllDay")),
        "priority": int(t.get("priority") or 0),
        "done": t.get("status") == 2 or bool(t.get("completedTime")),
        "done_at": _ts(t.get("completedTime")),
        "project": names.get(t.get("projectId")) or ("Inbox" if t.get("projectId") == "inbox" else ""),
        "column": t.get("columnName") or "",
        "tags": t.get("tags") or [],
    }


def _day_range(day: str):
    d = dt.date.fromisoformat(day)
    start = dt.datetime(d.year, d.month, d.day, tzinfo=tz())
    end = start + dt.timedelta(days=1) - dt.timedelta(seconds=1)
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


def agenda(day: str = None) -> dict:
    """One day's tasks, done and undone, sorted by time. Cached briefly: the
    dashboard polls it and the chat catalog reads today's plan on every turn."""
    day = day or dt.datetime.now(tz()).strftime("%Y-%m-%d")
    dt.date.fromisoformat(day)                       # ValueError for a bad day_key
    return _cached(("agenda", day), float(config.DIDA.get("cache_sec", 60)), lambda: _agenda(day))


def _on_day(t: dict, day: str) -> bool:
    """The server filters by range, but a multi-day or overdue task can leak in."""
    if not t["at"]:
        return True                         # undated rows came from the day's own query
    return t["at"][:10] == day or (t["done_at"] or "")[:10] == day


def _agenda(day: str) -> dict:
    error = None
    tasks, names = [], {}
    if available():
        start, end = _day_range(day)
        search = {"startDate": start, "endDate": end}
        for name in ("list_undone_tasks_by_date", "list_completed_tasks_by_date"):
            try:
                tasks += _items(name, {"search": search, "client_timezone": config.TIMEZONE or str(tz())})
            except DidaError as e:
                error = str(e)
        try:
            names = projects()
        except DidaError as e:
            error = error or str(e)
    rows = [_task(t, names) for t in tasks if isinstance(t, dict)]
    rows = [r for r in rows if _on_day(r, day)]
    rows.sort(key=lambda r: (not r["all_day"], r["at"] or "9999", r["title"]))
    done = sum(1 for r in rows if r["done"])
    return {"ok": available() and error is None, "day": day, "tasks": rows,
            "n_tasks": len(rows), "n_done": done, "error": error,
            "fetched_at": dt.datetime.now(tz()).isoformat(timespec="seconds")}


def day_brief(day: str = None) -> str:
    """Compact text form of agenda() for the chat agent."""
    a = agenda(day)
    head = f"{a['day']}:{a['n_tasks']} 项,完成 {a['n_done']} 项"
    if not a["ok"]:
        return head + f";读取失败:{a['error'] or '滴答清单未配置'}"
    lines = [head]
    for t in a["tasks"]:
        when = "全天" if t["all_day"] else (t["at"] or "")[11:16]
        span = "" if t["all_day"] or not (t["start"] and t["due"]) else f"–{t['due'][11:16]}"
        meta = "/".join(x for x in (t["project"], t["column"]) if x)
        marks = ("✓ " if t["done"] else "") + ("!" * min(t["priority"], 3))
        lines.append(f"- {when}{span} {marks}{t['title']}" + (f" [{meta}]" if meta else ""))
    return "\n".join(lines)