"""Hermes Channel Controls — per-channel/per-thread Slack & Discord commands + adapter wrappers."""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

from hermes_constants import get_hermes_home
from hermes_cli.config import load_config

from . import overrides as ov
from .adapters import install_platform_adapters


class _Context(NamedTuple):
    platform: str
    channel_id: str
    thread_id: Optional[str]
    is_dm: bool
    is_thread: bool


def _cfg_set(platform: str, key: str) -> set[str]:
    try:
        cfg = load_config() or {}
        raw = ((cfg.get("platforms") or {}).get(platform) or {}).get("extra", {}).get(key)
        if raw is None and platform == "discord":
            raw = (cfg.get("discord") or {}).get(key, "")
    except Exception:
        raw = ""
    if isinstance(raw, list):
        return {str(x).strip() for x in raw if str(x).strip()}
    return {x.strip() for x in str(raw or "").split(",") if x.strip()}


def _discord_bool(key: str, default: bool) -> bool:
    try:
        cfg = load_config() or {}
        p_cfg = (cfg.get("platforms") or {}).get("discord") or {}
        for m in (p_cfg.get("extra") or {}, p_cfg, cfg.get("discord") or {}):
            if key in m and m[key] is not None:
                return bool(m[key])
    except Exception:
        pass
    return default


def _is_code_channel(chat_id: str) -> bool:
    if not ov.SLACK_CHANNEL_RE.fullmatch(chat_id or ""):
        return False
    return (
        chat_id in _cfg_set("slack", "code_channels")
        or ov.is_code_channel_override(chat_id)
        or (get_hermes_home() / "slack-code-channels" / chat_id).is_file()
    )


def _extract_context(source: Any) -> tuple[Optional[_Context], Optional[str]]:
    if source is None:
        return None, "No conversation source available."
    plat = str(getattr(getattr(source, "platform", None), "value", getattr(source, "platform", ""))).lower()
    chat_id = str(getattr(source, "chat_id", "") or "")
    thread_id = str(getattr(source, "thread_id", "") or "") or None
    if not chat_id:
        return None, "Could not determine channel ID."
    if plat == "slack":
        real_th = bool(thread_id and ov.is_real_thread(chat_id, thread_id))
        return _Context("slack", chat_id, thread_id if real_th else None, chat_id.startswith(("D", "U", "W")), real_th), None
    if plat == "discord":
        chat_type = str(getattr(source, "chat_type", "") or "").lower()
        parent_id = str(getattr(source, "parent_chat_id", None) or "") or None
        is_th = chat_type == "thread" or bool(thread_id)
        return _Context("discord", (parent_id or chat_id) if is_th else chat_id, (thread_id or chat_id) if is_th else None, chat_type == "dm", is_th), None
    return None, "Only supported in Slack or Discord channels and threads."


def _status_text(ctx: _Context) -> str:
    ch = ov.get_channel(ctx.platform, ctx.channel_id)
    if ctx.platform == "slack":
        is_cc = _is_code_channel(ctx.channel_id)
        m = ch.get("mention") or ("free (no-@)" if (is_cc or ctx.channel_id in _cfg_set("slack", "free_response_channels")) else "mention (@ required)")
        try:
            cfg = load_config() or {}
            s_rit = ((cfg.get("platforms") or {}).get("slack") or {}).get("extra", {}).get("reply_in_thread", True)
        except Exception:
            s_rit = True
        r = ch.get("reply_mode") or ("flat" if (is_cc or s_rit is False) else "thread")
        lines = [f"*Channel `{ctx.channel_id}`:* mention=`{m}`, reply=`{r}`, code_channel=`{'yes' if is_cc else 'no'}`"]
        if ctx.is_thread and ctx.thread_id:
            tm = ov.get_thread("slack", f"{ctx.channel_id}:{ctx.thread_id}") or "default"
            lines.append(f"*Thread `{ctx.thread_id}`:* mention=`{tm}`")
        lines.append("Commands: `!mention [channel|thread] on|off|reset`, `!flat`, `!thread`, `!reply [flat|thread|reset]`, `!quiet [mute|off]`, `!codechannel [on|off|list]`.")
        return "\n".join(lines)

    free_chs = _cfg_set("discord", "free_response_channels")
    ch_free = "*" in free_chs or ctx.channel_id in free_chs
    m = ch.get("mention") or ("free (no-@)" if ch_free else "mention (@ required)")
    flat_def = ctx.channel_id in _cfg_set("discord", "no_thread_channels") or (ch_free and not _discord_bool("free_response_auto_thread", False)) or not _discord_bool("auto_thread", True)
    r = ch.get("reply_mode") or ("flat" if flat_def else "thread")
    lines = [f"**Channel <#{ctx.channel_id}> (`{ctx.channel_id}`):** mention=`{m}`, reply=`{r}`"]
    if ctx.is_thread and ctx.thread_id:
        lines.append(f"**Thread (`{ctx.thread_id}`):** mention=`{ov.get_thread('discord', ctx.thread_id) or 'default'}`")
    lines.append("Commands: `/mention [channel|thread] on|off|reset`, `/flat`, `/thread`, `/reply flat|thread|reset`, `/quiet [mute|off]`.")
    return "\n".join(lines)


def _handle_mention(raw_args: str, source=None, **_kw) -> str:
    ctx, err = _extract_context(source)
    if err or ctx is None:
        return err or "Error"
    if ctx.is_dm:
        return "DMs never require @-mentions."
    tokens = [t.strip().lower() for t in (raw_args or "").split() if t.strip()]
    scope = "thread" if ctx.is_thread else "channel"
    if tokens and tokens[0] in ("channel", "ch", "thread", "th"):
        scope = "thread" if tokens[0] in ("thread", "th") else "channel"
        tokens = tokens[1:]
    action = tokens[0] if tokens else "status"
    if action in ("status", "show"):
        return _status_text(ctx)
    modes = {"on": "mention", "require": "mention", "true": "mention", "off": "free", "free": "free", "false": "free", "reset": None, "default": None, "clear": None}
    if scope == "thread" and action == "mute":
        mode: Optional[str] = "mute"
    elif action in modes:
        mode = modes[action]
    else:
        return "Usage: `mention [channel|thread] on|off|reset|status` (or `mute` in a thread)."

    if scope == "thread":
        if not ctx.thread_id:
            return "Not inside a thread; pass `mention channel on|off|reset` or run inside a thread."
        tkey = f"{ctx.channel_id}:{ctx.thread_id}" if ctx.platform == "slack" else ctx.thread_id
        ov.set_thread(ctx.platform, tkey, mode)
        return {"mute": "Thread muted until unmuted with a control command.", "mention": "Thread now requires `@`-mention.", "free": "Thread is now free-response."}.get(mode or "", "Thread mention override cleared.")

    ov.set_channel(ctx.platform, ctx.channel_id, mention=mode)
    return {"mention": f"<#{ctx.channel_id}> now requires `@`-mention.", "free": f"<#{ctx.channel_id}> is now free-response (no `@` needed)."}.get(mode or "", f"Cleared mention override for <#{ctx.channel_id}>.")


def _set_reply(raw_args: str, source, default_action: str) -> str:
    ctx, err = _extract_context(source)
    if err or ctx is None:
        return err or "Error"
    if ctx.is_dm:
        return "DMs do not use channel reply threading."
    tok = ((raw_args or "").split() or [default_action])[0].lower()
    if tok in ("status", "show"):
        return _status_text(ctx)
    if tok in ("reset", "default", "clear"):
        ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=None)
        return f"Cleared reply-mode override for <#{ctx.channel_id}>."
    if default_action in ("flat", "thread") and tok in ("off", "on"):
        tok = "reset" if tok == "off" else default_action
    if tok == "reset":
        ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=None)
        return f"Cleared reply-mode override for <#{ctx.channel_id}>."
    mode = "flat" if tok in ("flat", "channel", "no-thread", "off") else ("thread" if tok in ("thread", "threads", "on") else None)
    if not mode:
        return "Usage: `reply flat|thread|reset|status` (shortcuts: `flat`, `thread`)."
    ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=mode)
    return f"<#{ctx.channel_id}> set to {'flat channel replies' if mode == 'flat' else 'threaded replies'}."


def _handle_quiet(raw_args: str, source=None, **_kw) -> str:
    ctx, err = _extract_context(source)
    if err or ctx is None:
        return err or "Error"
    if ctx.is_dm:
        return "Quiet mode applies to channels and threads, not DMs."
    arg = ((raw_args or "").split() or ["on"])[0].lower()
    if ctx.is_thread and ctx.thread_id:
        tkey = f"{ctx.channel_id}:{ctx.thread_id}" if ctx.platform == "slack" else ctx.thread_id
        if arg in ("off", "reset", "unmute", "clear"):
            ov.set_thread(ctx.platform, tkey, None)
            return "Cleared thread quiet mode."
        mode = "mute" if arg in ("mute", "all", "hard") else "mention"
        ov.set_thread(ctx.platform, tkey, mode)
        return "Muted thread (ignoring even `@`-mentions until unmuted)." if mode == "mute" else "Thread quiet — `@`-mention required (`quiet mute` ignores `@` too; `quiet off` resets)."
    ov.set_channel(ctx.platform, ctx.channel_id, mention=None if arg in ("off", "reset", "clear") else "mention")
    return f"Cleared mention override for <#{ctx.channel_id}>." if arg in ("off", "reset", "clear") else f"<#{ctx.channel_id}> set to `@`-mention only."


def _handle_codechannel(raw_args: str, source=None, **_kw) -> str:
    ctx, err = _extract_context(source)
    if err or ctx is None:
        return err or "Error"
    if ctx.platform != "slack":
        return "Code Channels are a Slack feature — on Discord use `/flat` and `/mention off`."
    arg = ((raw_args or "").split() or ["status"])[0].lower()
    marker_dir = get_hermes_home() / "slack-code-channels"
    if arg in ("on", "add", "enable"):
        if ctx.is_dm or not ov.SLACK_CHANNEL_RE.fullmatch(ctx.channel_id):
            return "Only public/private Slack channels (`C...` / `G...`) can be Code Channels."
        ov.set_code_channel(ctx.channel_id, True)
        try:
            marker_dir.mkdir(mode=0o700, exist_ok=True)
            (marker_dir / ctx.channel_id).touch(mode=0o600, exist_ok=True)
        except OSError:
            pass
        return f"<#{ctx.channel_id}> registered as a Code Channel (flat + no `@`-mention)."
    if arg in ("off", "remove", "disable"):
        if ctx.is_dm:
            return "DMs are not Code Channels."
        ov.set_code_channel(ctx.channel_id, False)
        if ov.SLACK_CHANNEL_RE.fullmatch(ctx.channel_id) and (marker_dir / ctx.channel_id).is_file():
            (marker_dir / ctx.channel_id).unlink(missing_ok=True)
        return f"Removed <#{ctx.channel_id}> from Code Channels."
    all_ccs = sorted(
        _cfg_set("slack", "code_channels")
        | set(ov.list_code_channels())
        | ({p.name for p in marker_dir.iterdir() if p.is_file() and ov.SLACK_CHANNEL_RE.fullmatch(p.name)} if marker_dir.is_dir() else set())
    )
    return f"Channel `{ctx.channel_id}` code_channel=`{'yes' if _is_code_channel(ctx.channel_id) else 'no'}`. Registered: {', '.join(f'`{c}`' for c in all_ccs) or '(none)'}"


def register(ctx) -> None:
    cmds = (
        ("mention", _handle_mention, "Toggle or check @-mention requirement in this channel or thread.", "[channel|thread] on|off|reset|status"),
        ("reply", lambda args, source=None, **_kw: _set_reply(args, source, "status"), "Set flat vs threaded replies for this channel.", "flat|thread|reset|status"),
        ("flat", lambda args, source=None, **_kw: _set_reply(args, source, "flat"), "Shortcut for flat replies in this channel.", "[reset]"),
        ("thread", lambda args, source=None, **_kw: _set_reply(args, source, "thread"), "Shortcut for threaded replies in this channel.", "[reset]"),
        ("quiet", _handle_quiet, "Stop Hermes auto-replying in this thread (or channel) unless @-mentioned.", "[mute|off]"),
        ("shush", _handle_quiet, "Alias for quiet.", "[mute|off]"),
        ("codechannel", _handle_codechannel, "Register/unregister this Slack channel as a Code Channel.", "[on|off|list]"),
    )
    for name, fn, desc, hint in cmds:
        ctx.register_command(name, fn, description=desc, args_hint=hint, argument_mode="text", busy_policy="dispatch")
    install_platform_adapters(ctx)
