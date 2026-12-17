"""Hermes Channel Controls — per-channel/per-thread Slack & Discord commands + adapter wrappers."""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

from hermes_cli.config import load_config
from hermes_constants import get_hermes_home

from . import overrides as ov
from .adapters import install_platform_adapters


class _Context(NamedTuple):
    platform: str
    channel_id: str
    thread_id: Optional[str]
    is_dm: bool
    is_thread: bool


def _plat_cfg(platform: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        cfg = load_config() or {}
    except Exception:
        return {}, {}
    p_cfg = (cfg.get("platforms") or {}).get(platform) or {}
    extra = p_cfg.get("extra") or {}
    return extra, {**((cfg.get("discord") or {}) if platform == "discord" else {}), **p_cfg, **extra}


def _str_set(raw: Any) -> set[str]:
    if isinstance(raw, list):
        return {str(x).strip() for x in raw if str(x).strip()}
    return {x.strip() for x in str(raw or "").split(",") if x.strip()}


def _is_code_channel(chat_id: str, extra: Optional[dict[str, Any]] = None) -> bool:
    if not ov.SLACK_CHANNEL_RE.fullmatch(chat_id or ""):
        return False
    cfg_ccs = _str_set((extra if extra is not None else _plat_cfg("slack")[0]).get("code_channels"))
    return (
        chat_id in cfg_ccs
        or ov.is_code_channel_override(chat_id)
        or (get_hermes_home() / "slack-code-channels" / chat_id).is_file()
    )


def _with_ctx(source: Any, dm_msg: Optional[str], fn) -> str:
    if source is None:
        return "No conversation source available."
    plat = str(getattr(getattr(source, "platform", None), "value", getattr(source, "platform", ""))).lower()
    chat_id = str(getattr(source, "chat_id", "") or "")
    thread_id = str(getattr(source, "thread_id", "") or "") or None
    if not chat_id:
        return "Could not determine channel ID."
    if plat == "slack":
        real_th = bool(thread_id and ov.is_real_thread(chat_id, thread_id))
        ctx = _Context("slack", chat_id, thread_id if real_th else None, chat_id.startswith(("D", "U", "W")), real_th)
    elif plat == "discord":
        ct = str(getattr(source, "chat_type", "") or "").lower()
        pid = str(getattr(source, "parent_chat_id", None) or "") or None
        is_th = ct == "thread" or bool(thread_id)
        ctx = _Context("discord", (pid or chat_id) if is_th else chat_id, (thread_id or chat_id) if is_th else None, ct == "dm", is_th)
    else:
        return "Only supported in Slack or Discord channels and threads."
    return dm_msg if (ctx.is_dm and dm_msg) else fn(ctx)


def _thread_key(ctx: _Context) -> str:
    return f"{ctx.channel_id}:{ctx.thread_id}" if ctx.platform == "slack" else (ctx.thread_id or "")


def _status_text(ctx: _Context) -> str:
    ch = ov.get_channel(ctx.platform, ctx.channel_id)
    if ctx.platform == "slack":
        extra, _ = _plat_cfg("slack")
        is_cc = _is_code_channel(ctx.channel_id, extra)
        free_def = is_cc or ctx.channel_id in _str_set(extra.get("free_response_channels"))
        m = ch.get("mention") or ("free (no-@)" if free_def else "mention (@ required)")
        r = ch.get("reply_mode") or ("flat" if (is_cc or extra.get("reply_in_thread", True) is False) else "thread")
        lines = [f"*Channel `{ctx.channel_id}`:* mention=`{m}`, reply=`{r}`, code_channel=`{'yes' if is_cc else 'no'}`"]
        if ctx.is_thread and ctx.thread_id:
            lines.append(f"*Thread `{ctx.thread_id}`:* mention=`{ov.get_thread('slack', _thread_key(ctx)) or 'default'}`")
        return "\n".join(lines + ["Commands: `!mention [channel|thread] on|off|reset`, `!flat`, `!thread`, `!reply [flat|thread|reset]`, `!quiet [mute|off]`, `!codechannel [on|off|list]`."])

    _, merged = _plat_cfg("discord")
    free_chs = _str_set(merged.get("free_response_channels"))
    ch_free = "*" in free_chs or ctx.channel_id in free_chs
    m = ch.get("mention") or ("free (no-@)" if ch_free else "mention (@ required)")
    flat_def = ctx.channel_id in _str_set(merged.get("no_thread_channels")) or (ch_free and not bool(merged.get("free_response_auto_thread", False))) or not bool(merged.get("auto_thread", True))
    r = ch.get("reply_mode") or ("flat" if flat_def else "thread")
    lines = [f"**Channel <#{ctx.channel_id}> (`{ctx.channel_id}`):** mention=`{m}`, reply=`{r}`"]
    if ctx.is_thread and ctx.thread_id:
        lines.append(f"**Thread (`{ctx.thread_id}`):** mention=`{ov.get_thread('discord', ctx.thread_id) or 'default'}`")
    return "\n".join(lines + ["Commands: `/mention [channel|thread] on|off|reset`, `/flat`, `/thread`, `/reply flat|thread|reset`, `/quiet [mute|off]`."])


def _handle_mention(raw_args: str, source=None, **_kw) -> str:
    def _run(ctx: _Context) -> str:
        tokens = [t.strip().lower() for t in (raw_args or "").split() if t.strip()]
        scope = "thread" if ctx.is_thread else "channel"
        if tokens and tokens[0] in ("channel", "ch", "thread", "th"):
            scope, tokens = ("thread" if tokens[0] in ("thread", "th") else "channel"), tokens[1:]
        action = tokens[0] if tokens else "status"
        if action in ("status", "show"):
            return _status_text(ctx)
        modes: dict[str, Optional[str]] = {"on": "mention", "require": "mention", "true": "mention", "off": "free", "free": "free", "false": "free", "reset": None, "default": None, "clear": None}
        if scope == "thread" and action == "mute":
            mode: Optional[str] = "mute"
        elif action in modes:
            mode = modes[action]
        else:
            return "Usage: `mention [channel|thread] on|off|reset|status` (or `mute` in a thread)."
        if scope == "thread":
            if not ctx.thread_id:
                return "Not inside a thread; pass `mention channel on|off|reset` or run inside a thread."
            ov.set_thread(ctx.platform, _thread_key(ctx), mode)
            return {"mute": "Thread muted until unmuted with a control command.", "mention": "Thread now requires `@`-mention.", "free": "Thread is now free-response."}.get(mode or "", "Thread mention override cleared.")
        ov.set_channel(ctx.platform, ctx.channel_id, mention=mode)
        return {"mention": f"<#{ctx.channel_id}> now requires `@`-mention.", "free": f"<#{ctx.channel_id}> is now free-response (no `@` needed)."}.get(mode or "", f"Cleared mention override for <#{ctx.channel_id}>.")
    return _with_ctx(source, "DMs never require @-mentions.", _run)


def _set_reply(raw_args: str, source, default_action: str) -> str:
    def _run(ctx: _Context) -> str:
        tok = ((raw_args or "").split() or [default_action])[0].lower()
        if tok in ("status", "show"):
            return _status_text(ctx)
        if default_action in ("flat", "thread") and tok in ("off", "on"):
            tok = "reset" if tok == "off" else default_action
        if tok in ("reset", "default", "clear"):
            ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=None)
            return f"Cleared reply-mode override for <#{ctx.channel_id}>."
        mode = "flat" if tok in ("flat", "channel", "no-thread", "off") else ("thread" if tok in ("thread", "threads", "on") else None)
        if not mode:
            return "Usage: `reply flat|thread|reset|status` (shortcuts: `flat`, `thread`)."
        ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=mode)
        return f"<#{ctx.channel_id}> set to {'flat channel replies' if mode == 'flat' else 'threaded replies'}."
    return _with_ctx(source, "DMs do not use channel reply threading.", _run)


def _handle_quiet(raw_args: str, source=None, **_kw) -> str:
    def _run(ctx: _Context) -> str:
        arg = ((raw_args or "").split() or ["on"])[0].lower()
        clear = arg in ("off", "reset", "unmute", "clear")
        if ctx.is_thread and ctx.thread_id:
            mode = None if clear else ("mute" if arg in ("mute", "all", "hard") else "mention")
            ov.set_thread(ctx.platform, _thread_key(ctx), mode)
            if mode is None:
                return "Cleared thread quiet mode."
            return "Muted thread (ignoring even `@`-mentions until unmuted)." if mode == "mute" else "Thread quiet — `@`-mention required (`quiet mute` ignores `@` too; `quiet off` resets)."
        ov.set_channel(ctx.platform, ctx.channel_id, mention=None if clear else "mention")
        return f"Cleared mention override for <#{ctx.channel_id}>." if clear else f"<#{ctx.channel_id}> set to `@`-mention only."
    return _with_ctx(source, "Quiet mode applies to channels and threads, not DMs.", _run)


def _handle_codechannel(raw_args: str, source=None, **_kw) -> str:
    def _run(ctx: _Context) -> str:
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
            if ov.SLACK_CHANNEL_RE.fullmatch(ctx.channel_id):
                (marker_dir / ctx.channel_id).unlink(missing_ok=True)
            return f"Removed <#{ctx.channel_id}> from Code Channels."
        extra, _ = _plat_cfg("slack")
        disk_ccs = {p.name for p in marker_dir.iterdir() if p.is_file() and ov.SLACK_CHANNEL_RE.fullmatch(p.name)} if marker_dir.is_dir() else set()
        all_ccs = sorted(_str_set(extra.get("code_channels")) | set(ov.list_code_channels()) | disk_ccs)
        return f"Channel `{ctx.channel_id}` code_channel=`{'yes' if _is_code_channel(ctx.channel_id, extra) else 'no'}`. Registered: {', '.join(f'`{c}`' for c in all_ccs) or '(none)'}"
    return _with_ctx(source, None, _run)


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
