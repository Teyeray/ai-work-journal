import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
from pathlib import Path

from . import config, db
from .adapters import sessions as sessions_mod
from .timeutil import iso, local_day_key, now_iso, now_utc, parse_ts

_SAFE_ID = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
MAX_BATCH_ITEMS = 1000
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def _registered_devices() -> dict[str, str]:
    devices = dict(config.SYNC.get("devices") or {})
    raw_env = os.environ.get("JOURNAL_SYNC_DEVICES") or config._secrets.get("JOURNAL_SYNC_DEVICES", "")
    if raw_env:
        parsed = json.loads(raw_env)
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if isinstance(k, str) and isinstance(v, str) and v:
                    devices[k] = v
    return {k: str(v) for k, v in devices.items() if k and v and k != "local" and _SAFE_ID.match(k)}


def authenticate_device(token: str | None) -> str | None:
    if not token:
        return None
    for device_id, secret in _registered_devices().items():
        if hmac.compare_digest(token, secret):
            return device_id
    return None


def _all_days_in_span(ts: dt.datetime, dur_sec: float) -> set[str]:
    d0 = dt.date.fromisoformat(local_day_key(ts))
    end_ts = ts + dt.timedelta(seconds=max(0.0, dur_sec))
    d1 = dt.date.fromisoformat(local_day_key(end_ts))
    out = set()
    cur = d0
    while cur <= d1:
        out.add(cur.isoformat())
        cur += dt.timedelta(days=1)
    return out


def _remote_event_key(device_id: str, source_key: str, event_key: str) -> str:
    # git_commit 保留逻辑主键以跨机器去重，其余事件按 device_id 隔离命名空间
    if source_key == "git":
        return event_key
    prefix = f"dev:{device_id}:"
    return event_key if event_key.startswith(prefix) else prefix + event_key


def _remote_session_file(device_id: str, raw_file: str) -> str:
    prefix = f"dev:{device_id}:"
    return raw_file if raw_file.startswith(prefix) else prefix + raw_file


def _capture_rel_path(device_id: str, capture_id: str, captured_at: str) -> str:
    ts = parse_ts(captured_at)
    if ts is None:
        raise ValueError("invalid captured_at timestamp")
    return f"{device_id}/{ts:%Y-%m-%d}/{capture_id}.jpg"


def store_capture_image(device_id: str, capture_id: str, captured_at: str,
                        data: bytes, expected_sha256: str | None = None) -> str:
    if not _SAFE_ID.match(device_id) or not _SAFE_ID.match(capture_id):
        raise ValueError("invalid device_id or capture_id")
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image payload empty or exceeds limit")
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 and not hmac.compare_digest(digest, expected_sha256.lower().strip()):
        raise ValueError("image sha256 mismatch")
    rel = _capture_rel_path(device_id, capture_id, captured_at)
    base = config.CAPTURE_DIR.resolve()
    dest = (base / rel).resolve()
    if base not in dest.parents:
        raise ValueError("invalid capture path")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return rel


def _parse_payload(raw) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("event payload must be a JSON object")


def apply_batch(device_id: str, batch: dict) -> dict:
    if batch.get("schema_version", 1) != 1:
        raise ValueError("unsupported sync schema_version")
    generation = str(batch.get("generation") or "").strip()
    if not generation or len(generation) > 128:
        raise ValueError("missing or invalid generation")
    items = batch.get("items")
    if not isinstance(items, list) or len(items) > MAX_BATCH_ITEMS:
        raise ValueError("items must be a list within batch limit")
    to_seq = int(batch.get("to_seq") or 0)

    now = now_utc()
    now_str = iso(now)
    affected_days: set[str] = set()
    changed_sessions: dict[str, set[str]] = {}
    applied = 0
    deleted = 0

    with db.Tx():
        prev = db.q1("SELECT generation, last_seq FROM sync_receivers WHERE device_id=?", (device_id,))
        if prev and prev["generation"] == generation and to_seq > 0 and to_seq <= int(prev["last_seq"]):
            return {
                "ok": True,
                "device_id": device_id,
                "generation": generation,
                "acked_seq": int(prev["last_seq"]),
                "applied": 0,
                "deleted": 0,
                "duplicate": True,
                "affected_days": [],
            }

        for item in items:
            if not isinstance(item, dict):
                raise ValueError("each item must be an object")
            op = item.get("op")
            entity = item.get("entity")
            seq = int(item.get("seq") or 0)
            body = item.get("data")
            if not isinstance(body, dict):
                raise ValueError("item.data must be an object")

            if entity == "event":
                source_key = str(body.get("source_key") or "").strip()
                raw_key = str(body.get("event_key") or "").strip()
                if not source_key or not raw_key:
                    raise ValueError("event requires source_key and event_key")
                ek = _remote_event_key(device_id, source_key, raw_key)

                if op == "delete":
                    old = db.q1(
                        "SELECT id, day_key, payload FROM source_events "
                        "WHERE source_key=? AND event_key=? AND device_id=?",
                        (source_key, ek, device_id),
                    )
                    if old:
                        if old["day_key"]:
                            affected_days.add(old["day_key"])
                        old_p = json.loads(old["payload"]) if old["payload"] else {}
                        if source_key.startswith("sessions:") and old_p.get("file"):
                            src_name = source_key.split(":", 1)[1]
                            changed_sessions.setdefault(src_name, set()).add(old_p["file"])
                        db.ex("DELETE FROM session_event_links WHERE event_id=?", (old["id"],))
                        db.ex("DELETE FROM source_events WHERE id=?", (old["id"],))
                        deleted += 1
                    continue

                if op != "upsert":
                    raise ValueError(f"unknown op: {op}")

                event_type = str(body.get("event_type") or "").strip()
                ts = parse_ts(body.get("occurred_at"))
                if not event_type or ts is None:
                    raise ValueError("event requires valid event_type and occurred_at")
                payload = _parse_payload(body.get("payload"))

                if event_type in ("aw_window", "aw_afk"):
                    dur = float(payload.get("duration") or 0.0)
                    if not math.isfinite(dur) or dur < 0:
                        raise ValueError("AW duration must be a finite non-negative number")
                    bucket = str(payload.get("bucket") or f"{event_type}_{device_id}")
                    payload["bucket"] = bucket
                    payload["device_id"] = device_id
                    old = db.q1(
                        "SELECT occurred_at, payload, day_key FROM source_events "
                        "WHERE source_key=? AND event_key=? AND device_id=?",
                        (source_key, ek, device_id),
                    )
                    if old:
                        old_p = json.loads(old["payload"]) if old["payload"] else {}
                        o_ts = parse_ts(old["occurred_at"])
                        o_dur = float(old_p.get("duration") or 0.0)
                        if o_ts is not None:
                            affected_days.update(_all_days_in_span(o_ts, o_dur))
                            if old_p.get("bucket") == bucket:
                                end = max(ts + dt.timedelta(seconds=dur), o_ts + dt.timedelta(seconds=o_dur))
                                ts = min(ts, o_ts)
                                dur = (end - ts).total_seconds()
                                payload["duration"] = dur
                    affected_days.update(_all_days_in_span(ts, dur))
                else:
                    if source_key.startswith("sessions:") and payload.get("file"):
                        payload["file"] = _remote_session_file(device_id, str(payload["file"]))
                        src_name = source_key.split(":", 1)[1]
                        changed_sessions.setdefault(src_name, set()).add(payload["file"])
                    affected_days.add(local_day_key(ts))

                day_key = local_day_key(ts)
                payload_str = json.dumps(payload, ensure_ascii=False)
                if source_key == "git":
                    r = db.ex(
                        "INSERT INTO source_events(source_key,event_key,event_type,"
                        "occurred_at,observed_at,day_key,payload,created_at,device_id,origin_seq) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(source_key,event_key) DO NOTHING",
                        (source_key, ek, event_type, iso(ts), now_str, day_key,
                         payload_str, now_str, device_id, seq or None),
                    )
                else:
                    r = db.ex(
                        "INSERT INTO source_events(source_key,event_key,event_type,"
                        "occurred_at,observed_at,day_key,payload,created_at,device_id,origin_seq) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(source_key,event_key) DO UPDATE SET "
                        "event_type=excluded.event_type, occurred_at=excluded.occurred_at, "
                        "observed_at=excluded.observed_at, day_key=excluded.day_key, "
                        "payload=excluded.payload, origin_seq=COALESCE(excluded.origin_seq, source_events.origin_seq) "
                        "WHERE source_events.device_id = excluded.device_id",
                        (source_key, ek, event_type, iso(ts), now_str, day_key,
                         payload_str, now_str, device_id, seq or None),
                    )
                if r.rowcount:
                    applied += 1

            elif entity == "capture":
                if op != "upsert":
                    continue
                capture_id = str(body.get("capture_id") or "").strip()
                cap_ts = parse_ts(body.get("captured_at"))
                if not capture_id or not _SAFE_ID.match(capture_id) or cap_ts is None:
                    raise ValueError("capture requires valid capture_id and captured_at")
                monitor = int(body.get("monitor") or 1)
                cap_iso = iso(cap_ts)
                rel = _capture_rel_path(device_id, capture_id, cap_iso)
                img_path = rel if (config.CAPTURE_DIR / rel).is_file() else None
                db.ex(
                    "INSERT INTO screen_captures(captured_at,monitor,app,window,image,text,engine,ocr_ms,error,device_id,capture_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(device_id, capture_id) WHERE capture_id IS NOT NULL DO UPDATE SET "
                    "app=excluded.app, window=excluded.window, "
                    "image=COALESCE(excluded.image, screen_captures.image), "
                    "text=COALESCE(excluded.text, screen_captures.text), "
                    "engine=COALESCE(excluded.engine, screen_captures.engine), "
                    "ocr_ms=COALESCE(excluded.ocr_ms, screen_captures.ocr_ms), "
                    "error=excluded.error",
                    (cap_iso, monitor, body.get("app"), body.get("window"), img_path,
                     body.get("text"), body.get("engine"), body.get("ocr_ms"), body.get("error"),
                     device_id, capture_id),
                )
                affected_days.add(local_day_key(cap_ts))
                applied += 1
            else:
                raise ValueError(f"unknown entity: {entity}")

        for src_name, files in changed_sessions.items():
            sessions_mod._refresh_sessions(
                src_name,
                running_files=[],
                changed=files,
                device_id=device_id,
                last_seen_at=now_str,
            )

        if affected_days:
            db.bump_day_revisions(affected_days)
            for d in affected_days:
                db.ex("DELETE FROM daily_projections WHERE day_key=?", (d,))

        acked = max(to_seq, int(prev["last_seq"]) if (prev and prev["generation"] == generation) else 0)
        stats = json.dumps({"applied": applied, "deleted": deleted, "days": sorted(affected_days)}, ensure_ascii=False)
        db.ex(
            "INSERT INTO sync_receivers(device_id, generation, last_seq, last_push_at, stats_json) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "generation=excluded.generation, last_seq=excluded.last_seq, "
            "last_push_at=excluded.last_push_at, stats_json=excluded.stats_json",
            (device_id, generation, acked, now_str, stats),
        )
        db.log_sync(f"remote:{device_id}", applied, f"deleted={deleted} seq={acked}")

    return {
        "ok": True,
        "device_id": device_id,
        "generation": generation,
        "acked_seq": acked,
        "applied": applied,
        "deleted": deleted,
        "duplicate": False,
        "affected_days": sorted(affected_days),
    }


def list_devices() -> list[dict]:
    rows = db.q("SELECT device_id, generation, last_seq, last_push_at, stats_json FROM sync_receivers ORDER BY device_id")
    out = []
    for r in rows:
        out.append({
            "device_id": r["device_id"],
            "generation": r["generation"],
            "last_seq": r["last_seq"],
            "last_push_at": r["last_push_at"],
            "stats": json.loads(r["stats_json"]) if r["stats_json"] else {},
        })
    return out
