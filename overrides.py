"""Normalized, mtime-cached JSON store for Slack & Discord channel/thread overrides."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home

CONTROL_COMMANDS: frozenset[str] = frozenset({"reply", "mention"})
SLACK_CHANNEL_RE = re.compile(r"^[CG][A-Z0-9]{4,32}$")
SLACK_USER_RE = re.compile(r"^[UW][A-Z0-9]{4,32}$")
_MENTION_PREFIX_RE = re.compile(r"^(?:\s*<@[^>\s]+(?:\|[^>]*)?>\s*)+")
_MENTION_MAP = {"on": "on", "off": "off", "mention": "on", "free": "off"}
_CH_REPLY_MAP = {"channel": "channel", "thread": "thread", "off": "off", "flat": "channel"}
_TH_REPLY_MAP = {"off": "off"}
_REAL_THREADS_MAX = 4096

_LOCK = threading.Lock()
_CACHED_KEY: Optional[tuple[str, int, int]] = None
_CACHED_DATA: Optional[dict[str, Any]] = None
_REAL_THREADS: dict[tuple[str, str], None] = {}


def shared_home() -> Path:
    home = get_hermes_home()
    try:
        from hermes_constants import profile_layout_root
        return profile_layout_root(home)
    except Exception:
        return home.parent.parent if home.parent.name == "profiles" else home


def overrides_path() -> Path:
    return shared_home() / "channel_overrides.json"


def _legacy_path() -> Path:
    return shared_home() / "slack_channel_overrides.json"


def _empty() -> dict[str, Any]:
    return {"slack": {"channels": {}, "threads": {}, "code_channels": []}, "discord": {"channels": {}, "threads": {}}}


def _clean_entries(raw: Any, *, is_thread: bool) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        return {}
    rmap = _TH_REPLY_MAP if is_thread else _CH_REPLY_MAP
    out: dict[str, dict[str, str]] = {}
    for k, entry in raw.items():
        if not isinstance(k, str) or not k or not isinstance(entry, dict):
            continue
        item: dict[str, str] = {}
        m = entry.get("mention")
        if is_thread and m == "mute":
            item["reply_mode"] = "off"
        elif isinstance(m, str) and m in _MENTION_MAP:
            item["mention"] = _MENTION_MAP[m]
        if isinstance(rm := entry.get("reply_mode"), str) and rm in rmap:
            item["reply_mode"] = rmap[rm]
        if item:
            out[k] = item
    return out


def _normalize(raw: Any) -> dict[str, Any]:
    out = _empty()
    if not isinstance(raw, dict):
        return out
    s_raw = raw.get("slack") if isinstance(raw.get("slack"), dict) else raw
    d_raw = raw.get("discord") if isinstance(raw.get("discord"), dict) else {
        "channels": raw.get("discord_channels"), "threads": raw.get("discord_threads"),
    }
    out["slack"]["channels"] = _clean_entries(s_raw.get("channels"), is_thread=False)
    out["slack"]["threads"] = _clean_entries(s_raw.get("threads"), is_thread=True)
    out["discord"]["channels"] = _clean_entries(d_raw.get("channels"), is_thread=False)
    out["discord"]["threads"] = _clean_entries(d_raw.get("threads"), is_thread=True)
    if isinstance(ccs := s_raw.get("code_channels"), list):
        out["slack"]["code_channels"] = sorted({
            c.strip() for c in ccs if isinstance(c, str) and SLACK_CHANNEL_RE.fullmatch(c.strip())
        })
    return out


def _read_path_stat() -> tuple[Path, Optional[tuple[str, int, int]]]:
    for path in (overrides_path(), _legacy_path()):
        try:
            st = path.stat()
            return path, (str(path), st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return overrides_path(), None


def _load_cached() -> dict[str, Any]:
    global _CACHED_KEY, _CACHED_DATA
    path, key = _read_path_stat()
    if key is None:
        with _LOCK:
            _CACHED_KEY = _CACHED_DATA = None
        return _empty()
    with _LOCK:
        if _CACHED_KEY == key and _CACHED_DATA is not None:
            return _CACHED_DATA
    try:
        normalized = _normalize(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return _empty()
    with _LOCK:
        _CACHED_KEY, _CACHED_DATA = key, normalized
        return normalized


def load_overrides() -> dict[str, Any]:
    return _normalize(_load_cached())


def _mutate(fn) -> dict[str, Any]:
    global _CACHED_KEY, _CACHED_DATA
    with _LOCK:
        path, _ = _read_path_stat()
        try:
            data = _normalize(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            data = _empty()
        fn(data)
        normalized = _normalize(data)
        dest = overrides_path()
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ch_ov_", suffix=".tmp", dir=str(dest.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(normalized, indent=2, sort_keys=True) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        try:
            st = dest.stat()
            _CACHED_KEY = (str(dest), st.st_mtime_ns, st.st_size)
        except OSError:
            _CACHED_KEY = None
        _CACHED_DATA = normalized
        return _normalize(normalized)


def _set_entry(platform: str, section: str, key: str, *, mention: Any = ..., reply_mode: Any = ...) -> dict[str, Any]:
    skey = str(key)
    rmap = _TH_REPLY_MAP if section == "threads" else _CH_REPLY_MAP

    def _apply(d: dict[str, Any]) -> None:
        entry = dict(d[platform][section].get(skey, {}))
        for fname, val, vmap in (("mention", mention, _MENTION_MAP), ("reply_mode", reply_mode, rmap)):
            if val is None:
                entry.pop(fname, None)
            elif val is not ... and str(val) in vmap:
                entry[fname] = vmap[str(val)]
        if entry:
            d[platform][section][skey] = entry
        else:
            d[platform][section].pop(skey, None)

    return _mutate(_apply)


def get_channel(platform: str, channel_id: str) -> dict[str, str]:
    if not channel_id or platform not in ("slack", "discord"):
        return {}
    return dict(_load_cached()[platform]["channels"].get(str(channel_id), {}))


def set_channel(platform: str, channel_id: str, *, mention: Any = ..., reply_mode: Any = ...) -> dict[str, Any]:
    return _set_entry(platform, "channels", channel_id, mention=mention, reply_mode=reply_mode)


def get_thread(platform: str, key: Optional[str]) -> dict[str, str]:
    if not key or platform not in ("slack", "discord"):
        return {}
    return dict(_load_cached()[platform]["threads"].get(str(key), {}))


def set_thread(platform: str, key: str, *, mention: Any = ..., reply_mode: Any = ...) -> dict[str, Any]:
    return _set_entry(platform, "threads", key, mention=mention, reply_mode=reply_mode)


def set_code_channel(channel_id: str, enabled: bool) -> dict[str, Any]:
    cid = channel_id.strip()
    if not SLACK_CHANNEL_RE.fullmatch(cid):
        raise ValueError(f"Invalid Slack channel ID: {channel_id!r}")

    def _apply(d: dict[str, Any]) -> None:
        items = [c for c in d["slack"]["code_channels"] if c != cid]
        if enabled:
            items.append(cid)
        d["slack"]["code_channels"] = items

    return _mutate(_apply)


def is_code_channel_override(channel_id: str) -> bool:
    return bool(channel_id) and channel_id in _load_cached()["slack"]["code_channels"]


def list_code_channels() -> list[str]:
    return list(_load_cached()["slack"]["code_channels"])


def record_real_thread(channel_id: str, thread_ts: Optional[str]) -> None:
    if not channel_id or not thread_ts:
        return
    with _LOCK:
        _REAL_THREADS[(str(channel_id), str(thread_ts))] = None
        while len(_REAL_THREADS) > _REAL_THREADS_MAX:
            _REAL_THREADS.pop(next(iter(_REAL_THREADS)))


def is_real_thread(channel_id: Optional[str], thread_ts: Optional[str]) -> bool:
    if not channel_id or not thread_ts:
        return False
    with _LOCK:
        return (str(channel_id), str(thread_ts)) in _REAL_THREADS


def is_control_command(text: str) -> Optional[str]:
    if not text:
        return None
    s = _MENTION_PREFIX_RE.sub("", text).lstrip()
    if not s or s[0] not in ("!", "/"):
        return None
    cmd = s[1:].split(maxsplit=1)[0].split("@", 1)[0].lower()
    return cmd if cmd in CONTROL_COMMANDS else None
