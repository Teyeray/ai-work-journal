import datetime as dt
import hashlib
import json

from fastapi.testclient import TestClient

from app import analytics, api, config, db, sync_api, sync_client, timeline
from app.adapters import sessions as sessions_mod

DAY = "2026-10-07"
TZ8 = dt.timezone(dt.timedelta(hours=8))


def _iso(hour: int, minute: int = 0) -> str:
    return dt.datetime(2026, 10, 7, hour, minute, 0, tzinfo=TZ8).astimezone(dt.timezone.utc).isoformat()


def _insert_aw(event_key: str, event_type: str, start_iso: str, dur: float,
               data: dict, bucket: str, device_id: str = "local"):
    payload = json.dumps({"bucket": bucket, "data": data, "duration": dur}, ensure_ascii=False)
    db.ex(
        "INSERT INTO source_events(source_key,event_key,event_type,occurred_at,observed_at,day_key,payload,created_at,device_id) "
        "VALUES('activitywatch',?,?,?,?,?,?,?,?)",
        (event_key, event_type, start_iso, start_iso, DAY, payload, start_iso, device_id),
    )


def test_per_host_afk_does_not_clobber_other_device(env):
    # workstation 在 09:00-11:00 处于 AFK，同时 MacBook 在 09:00-11:00 正常活跃
    _insert_aw("aw-ws-win-1", "aw_window", _iso(9, 0), 7200,
               {"app": "code", "title": "main.py — ai-work-journal"},
               "aw-watcher-window_workstation", device_id="local")
    _insert_aw("aw-ws-afk-1", "aw_afk", _iso(9, 0), 7200,
               {"status": "afk"}, "aw-watcher-afk_workstation", device_id="local")
    _insert_aw("dev:macbook:aw-mb-win-1", "aw_window", _iso(9, 0), 7200,
               {"app": "Cursor", "title": "sync_api.py — ai-work-journal"},
               "aw-watcher-window_macbook", device_id="macbook")

    tl = timeline.day_timeline(DAY)
    m = tl["metrics"]
    assert m["human_active_sec"] == 7200
    assert m["afk_sec"] == 0
    assert m["unknown_sec"] == 0
    assert m["human_active_sec"] + m["afk_sec"] + m["unknown_sec"] == m["observed_span_sec"]


def test_overlapping_windows_across_hosts_no_truncation_no_double_count(env):
    # workstation 09:00-09:30（30分钟），MacBook 在 09:10-09:12（2分钟）短暂操作
    _insert_aw("aw-ws-1", "aw_window", _iso(9, 0), 1800,
               {"app": "code", "title": "a.py — projA"},
               "aw-watcher-window_workstation", device_id="local")
    _insert_aw("dev:macbook:aw-mb-1", "aw_window", _iso(9, 10), 120,
               {"app": "Cursor", "title": "b.py — projB"},
               "aw-watcher-window_macbook", device_id="macbook")

    tl = timeline.day_timeline(DAY)
    assert tl["metrics"]["human_active_sec"] == 1800
    st = analytics.day_stats(tl, dt.datetime(2026, 10, 7, 0, 0, tzinfo=TZ8))
    proj_sum = sum(st["allocation"].values())
    assert abs(proj_sum - tl["metrics"]["human_active_sec"]) < 1.0


def test_sync_outbox_triggers_capture_insert_update_delete_local_only(env):
    _insert_aw("aw-local-1", "aw_window", _iso(10, 0), 60,
               {"app": "Ghostty", "title": "shell"}, "aw-watcher-window_macbook", device_id="local")
    db.ex(
        "UPDATE source_events SET payload=? WHERE event_key='aw-local-1'",
        (json.dumps({"bucket": "aw-watcher-window_macbook", "data": {"app": "Ghostty", "title": "shell"}, "duration": 300}),),
    )
    db.ex("DELETE FROM source_events WHERE event_key='aw-local-1'")
    # 远端导入写入不应回流到 sync_outbox
    _insert_aw("dev:other:aw-1", "aw_window", _iso(10, 0), 60,
               {"app": "Ghostty", "title": "remote"}, "aw-watcher-window_other", device_id="other")

    rows = db.q(
        "SELECT op, entity, event_key FROM sync_outbox "
        "WHERE event_key IN ('aw-local-1', 'dev:other:aw-1') ORDER BY seq"
    )
    assert [(r["op"], r["entity"], r["event_key"]) for r in rows] == [
        ("upsert", "event", "aw-local-1"),
        ("upsert", "event", "aw-local-1"),
        ("delete", "event", "aw-local-1"),
    ]


def test_sync_push_auth_idempotency_sessions_cache_and_captures(env, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SYNC", {**config.SYNC, "devices": {"macbook": "secret-tok-123"}})
    monkeypatch.setattr(config, "CAPTURE_DIR", tmp_path / "captures")
    client = TestClient(api.app, base_url="http://127.0.0.1:8799")

    # 1. 无凭证或错误凭证在回环地址也必须拒绝
    r_unauth = client.post("/api/v1/sync/push", json={"schema_version": 1, "generation": "g1", "items": []})
    assert r_unauth.status_code == 401
    r_bad = client.post("/api/v1/sync/push", headers={"X-Sync-Token": "wrong"},
                        json={"schema_version": 1, "generation": "g1", "items": []})
    assert r_bad.status_code == 401

    # 2. 先上传截图 JPEG
    jpg = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
    sha = hashlib.sha256(jpg).hexdigest()
    r_img = client.post(
        "/api/v1/sync/capture-image",
        params={"capture_id": "cap001", "captured_at": _iso(11, 0)},
        headers={"X-Sync-Token": "secret-tok-123", "X-Content-SHA256": sha, "Content-Type": "image/jpeg"},
        content=jpg,
    )
    assert r_img.status_code == 200
    assert (config.CAPTURE_DIR / r_img.json()["image"]).read_bytes() == jpg

    # 3. 推送包含 AW、Claude 会话、Git commit 与截图 OCR 的批次
    batch = {
        "schema_version": 1,
        "generation": "gen-mac-1",
        "from_seq": 1,
        "to_seq": 5,
        "items": [
            {
                "seq": 1, "op": "upsert", "entity": "event",
                "data": {
                    "source_key": "activitywatch",
                    "event_key": "aw-mb-1",
                    "event_type": "aw_window",
                    "occurred_at": _iso(11, 0),
                    "payload": {"bucket": "aw-watcher-window_mb", "data": {"app": "Cursor", "title": "api.py"}, "duration": 120},
                },
            },
            {
                "seq": 2, "op": "upsert", "entity": "event",
                "data": {
                    "source_key": "sessions:claude",
                    "event_key": "cl-1",
                    "event_type": "session_meta",
                    "occurred_at": _iso(11, 1),
                    "payload": {"cwd": "/Users/yang/projects/ai-work-journal", "file": "/Users/yang/.claude/s1.jsonl"},
                },
            },
            {
                "seq": 3, "op": "upsert", "entity": "event",
                "data": {
                    "source_key": "sessions:claude",
                    "event_key": "cl-2",
                    "event_type": "msg_user",
                    "occurred_at": _iso(11, 1),
                    "payload": {"text": "帮我同步 MacBook 数据", "file": "/Users/yang/.claude/s1.jsonl"},
                },
            },
            {
                "seq": 4, "op": "upsert", "entity": "event",
                "data": {
                    "source_key": "git",
                    "event_key": "git-ai-work-journal-abcdef123456",
                    "event_type": "git_commit",
                    "occurred_at": _iso(11, 2),
                    "payload": {"repo": "ai-work-journal", "sha": "abcdef1234567890", "subject": "sync", "author": "yang"},
                },
            },
            {
                "seq": 5, "op": "upsert", "entity": "capture",
                "data": {
                    "capture_id": "cap001",
                    "captured_at": _iso(11, 0),
                    "monitor": 1,
                    "app": "Cursor",
                    "window": "api.py",
                    "text": "本地 Apple Vision OCR 中文文本",
                    "engine": "vision",
                    "ocr_ms": 140,
                },
            },
        ],
    }
    r1 = client.post("/api/v1/sync/push", headers={"X-Sync-Token": "secret-tok-123"}, json=batch)
    assert r1.status_code == 200, r1.text
    assert r1.json()["applied"] == 5
    assert r1.json()["acked_seq"] == 5

    # 缓存预热
    tl1 = api.cached_timeline(DAY)
    assert tl1["metrics"]["human_active_sec"] == 120
    st1 = api._day_stats(DAY)
    assert st1["human_sec"] == 120

    # 4. 重复重放同一批次：幂等返回 duplicate=True
    r_dup = client.post("/api/v1/sync/push", headers={"X-Sync-Token": "secret-tok-123"}, json=batch)
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True

    # 5. 原地延长 AW 事件 duration：缓存指纹与 _DAY_STATS 必须失效
    batch2 = {
        "schema_version": 1,
        "generation": "gen-mac-1",
        "from_seq": 6,
        "to_seq": 6,
        "items": [
            {
                "seq": 6, "op": "upsert", "entity": "event",
                "data": {
                    "source_key": "activitywatch",
                    "event_key": "aw-mb-1",
                    "event_type": "aw_window",
                    "occurred_at": _iso(11, 0),
                    "payload": {"bucket": "aw-watcher-window_mb", "data": {"app": "Cursor", "title": "api.py"}, "duration": 600},
                },
            }
        ],
    }
    r2 = client.post("/api/v1/sync/push", headers={"X-Sync-Token": "secret-tok-123"}, json=batch2)
    assert r2.status_code == 200
    assert api.cached_timeline(DAY)["metrics"]["human_active_sec"] == 600
    assert api._day_stats(DAY)["human_sec"] == 600

    # 6. 校验远端会话已重建，且本机 sessions.scan("claude") 不破坏远端会话
    sess = db.q1("SELECT * FROM agent_sessions WHERE device_id='macbook' AND source='claude'")
    assert sess is not None
    sessions_mod.scan("claude")
    sess_after = db.q1("SELECT * FROM agent_sessions WHERE device_id='macbook' AND source='claude'")
    assert sess_after is not None and sess_after["id"] == sess["id"]

    # 7. 校验截图行已去重并关联了上传的 JPEG
    cap = db.q1("SELECT * FROM screen_captures WHERE device_id='macbook' AND capture_id='cap001'")
    assert cap is not None and cap["image"] == r_img.json()["image"] and "Apple Vision" in cap["text"]

    # 8. 推送删除 tombstone 清理会话事件
    batch3 = {
        "schema_version": 1,
        "generation": "gen-mac-1",
        "from_seq": 7,
        "to_seq": 8,
        "items": [
            {"seq": 7, "op": "delete", "entity": "event", "data": {"source_key": "sessions:claude", "event_key": "cl-1"}},
            {"seq": 8, "op": "delete", "entity": "event", "data": {"source_key": "sessions:claude", "event_key": "cl-2"}},
        ],
    }
    r3 = client.post("/api/v1/sync/push", headers={"X-Sync-Token": "secret-tok-123"}, json=batch3)
    assert r3.status_code == 200 and r3.json()["deleted"] == 2
    assert db.q1("SELECT * FROM agent_sessions WHERE device_id='macbook' AND source='claude'") is None
