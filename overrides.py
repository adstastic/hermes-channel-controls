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

CONTROL_COMMANDS: frozenset[str] = frozenset(
    {"mention", "reply", "flat", "thread", "quiet", "shush", "codechannel"}
)
SLACK_CHANNEL_RE = re.compile(r"^[CG][A-Z0-9]{4,32}$")
SLACK_USER_RE = re.compile(r"^[UW][A-Z0-9]{4,32}$")
_MENTION_PREFIX_RE = re.compile(r"^(?:\s*<@[^>\s]+(?:\|[^>]*)?>\s*)+")
_MENTION_MODES = frozenset({"free", "mention"})
_REPLY_MODES = frozenset({"flat", "thread"})
_THREAD_MODES = frozenset({"mention", "free", "mute"})
_REAL_THREADS_MAX = 4096

_LOCK = threading.Lock()
_CACHED_KEY: Optional[tuple[str, int, int]] = None
_CACHED_DATA: Optional[dict[str, Any]] = None
_REAL_THREADS: dict[tuple[str, str], None] = {}


def overrides_path() -> Path:
    return get_hermes_home() / "channel_overrides.json"


def _legacy_path() -> Path:
    return get_hermes_home() / "slack_channel_overrides.json"


def _empty() -> dict[str, Any]:
    return {"slack": {"channels": {}, "threads": {}, "code_channels": []}, "discord": {"channels": {}, "threads": {}}}


def _clean_map(raw: Any, fields: tuple[tuple[str, frozenset[str]], ...]) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for k, entry in raw.items():
        if isinstance(k, str) and k and isinstance(entry, dict):
            item = {f: entry[f] for f, valid in fields if isinstance(entry.get(f), str) and entry[f] in valid}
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
    ch_fields = (("mention", _MENTION_MODES), ("reply_mode", _REPLY_MODES))
    th_fields = (("mention", _THREAD_MODES),)
    out["slack"]["channels"] = _clean_map(s_raw.get("channels"), ch_fields)
    out["slack"]["threads"] = _clean_map(s_raw.get("threads"), th_fields)
    out["discord"]["channels"] = _clean_map(d_raw.get("channels"), ch_fields)
    out["discord"]["threads"] = _clean_map(d_raw.get("threads"), th_fields)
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


def get_channel(platform: str, channel_id: str) -> dict[str, str]:
    if not channel_id or platform not in ("slack", "discord"):
        return {}
    return dict(_load_cached()[platform]["channels"].get(str(channel_id), {}))


def set_channel(platform: str, channel_id: str, *, mention: Any = ..., reply_mode: Any = ...) -> dict[str, Any]:
    cid = str(channel_id)
    def _apply(d: dict[str, Any]) -> None:
        entry = dict(d[platform]["channels"].get(cid, {}))
        for k, val, valid in (("mention", mention, _MENTION_MODES), ("reply_mode", reply_mode, _REPLY_MODES)):
            if val is None:
                entry.pop(k, None)
            elif val is not ... and val in valid:
                entry[k] = val
        if entry:
            d[platform]["channels"][cid] = entry
        else:
            d[platform]["channels"].pop(cid, None)
    return _mutate(_apply)


def get_thread(platform: str, key: Optional[str]) -> Optional[str]:
    if not key or platform not in ("slack", "discord"):
        return None
    entry = _load_cached()[platform]["threads"].get(str(key))
    return entry.get("mention") if isinstance(entry, dict) else None


def set_thread(platform: str, key: str, mode: Optional[str]) -> dict[str, Any]:
    tkey = str(key)
    def _apply(d: dict[str, Any]) -> None:
        if mode is None:
            d[platform]["threads"].pop(tkey, None)
        elif mode in _THREAD_MODES:
            d[platform]["threads"][tkey] = {"mention": mode}
    return _mutate(_apply)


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
