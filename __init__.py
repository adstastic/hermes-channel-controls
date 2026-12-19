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
        cfg = {}
    p_cfg = (cfg.get("platforms") or {}).get(platform) or {}
    if not p_cfg and get_hermes_home() != ov.shared_home():
        try:
            import yaml
            root_cfg = yaml.safe_load((ov.shared_home() / "config.yaml").read_text(encoding="utf-8")) or {}
            p_cfg = (root_cfg.get("platforms") or {}).get(platform) or {}
            if not cfg.get("discord") and platform == "discord":
                cfg = root_cfg
        except Exception:
            pass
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
        or (ov.shared_home() / "slack-code-channels" / chat_id).is_file()
    )


def _with_ctx(source: Any, dm_msg: str, fn) -> str:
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
    return dm_msg if ctx.is_dm else fn(ctx)


def _thread_key(ctx: _Context) -> str:
    return f"{ctx.channel_id}:{ctx.thread_id}" if ctx.platform == "slack" else (ctx.thread_id or "")


def _status_text(ctx: _Context) -> str:
    ch = ov.get_channel(ctx.platform, ctx.channel_id)
    pfx = "!" if ctx.platform == "slack" else "/"
    if ctx.platform == "slack":
        extra, _ = _plat_cfg("slack")
        is_cc = _is_code_channel(ctx.channel_id, extra)
        free_def = is_cc or ctx.channel_id in _str_set(extra.get("free_response_channels"))
        m = ch.get("mention") or ("off" if free_def else "on")
        r = ch.get("reply_mode") or ("channel" if (is_cc or extra.get("reply_in_thread", True) is False) else "thread")
        cc_tag = ", code_channel=`yes`" if is_cc else ""
        lines = [f"*Channel `{ctx.channel_id}`:* reply=`{r}`, mention=`{m}`{cc_tag}"]
    else:
        _, merged = _plat_cfg("discord")
        free_chs = _str_set(merged.get("free_response_channels"))
        ch_free = "*" in free_chs or ctx.channel_id in free_chs
        m = ch.get("mention") or ("off" if ch_free else "on")
        flat_def = ctx.channel_id in _str_set(merged.get("no_thread_channels")) or (ch_free and not bool(merged.get("free_response_auto_thread", False))) or not bool(merged.get("auto_thread", True))
        r = ch.get("reply_mode") or ("channel" if flat_def else "thread")
        lines = [f"**Channel <#{ctx.channel_id}> (`{ctx.channel_id}`):** reply=`{r}`, mention=`{m}`"]
    if ctx.is_thread and ctx.thread_id:
        th = ov.get_thread(ctx.platform, _thread_key(ctx))
        t_r = th.get("reply_mode") or "default"
        t_m = th.get("mention") or "default"
        lines.append(f"Thread `{ctx.thread_id}`: reply=`{t_r}`, mention=`{t_m}`")
    lines.append(f"Commands: `{pfx}reply channel|thread|off|reset`, `{pfx}mention [channel|thread] on|off|reset`.")
    return "\n".join(lines)


def _handle_reply(raw_args: str, source=None, **_kw) -> str:
    def _run(ctx: _Context) -> str:
        tokens = [t.strip().lower() for t in (raw_args or "").split() if t.strip()]
        if not tokens or tokens[0] in ("status", "show"):
            return _status_text(ctx)
        if len(tokens) >= 2 and tokens[0] in ("channel", "ch", "thread", "th") and tokens[1] in ("off", "on", "reset", "default", "clear"):
            scope = "thread" if tokens[0] in ("thread", "th") else "channel"
            rm = "off" if tokens[1] == "off" else None
            if scope == "thread":
                if not ctx.thread_id:
                    return "Not inside a thread."
                ov.set_thread(ctx.platform, _thread_key(ctx), reply_mode=rm)
                return "Replies turned off in this thread (re-enable with `reply on` or `reply reset`)." if rm == "off" else "Cleared reply override for this thread."
            ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=rm)
            return f"Replies turned off in <#{ctx.channel_id}> (re-enable with `reply on` or `reply reset`)." if rm == "off" else f"Cleared reply override for <#{ctx.channel_id}>."

        tok = tokens[0]
        if tok in ("channel", "flat"):
            ov.set_channel(ctx.platform, ctx.channel_id, reply_mode="channel")
            return f"<#{ctx.channel_id}> replies set to `channel` (flat)."
        if tok in ("thread", "threads"):
            ov.set_channel(ctx.platform, ctx.channel_id, reply_mode="thread")
            return f"<#{ctx.channel_id}> replies set to `thread`."
        if tok == "off":
            if ctx.is_thread and ctx.thread_id:
                ov.set_thread(ctx.platform, _thread_key(ctx), reply_mode="off")
                return "Replies turned off in this thread (re-enable with `reply on` or `reply reset`)."
            ov.set_channel(ctx.platform, ctx.channel_id, reply_mode="off")
            return f"Replies turned off in <#{ctx.channel_id}> (re-enable with `reply on` or `reply reset`)."
        if tok in ("on", "reset", "default", "clear"):
            if ctx.is_thread and ctx.thread_id:
                ov.set_thread(ctx.platform, _thread_key(ctx), reply_mode=None)
                return "Cleared reply override for this thread."
            ov.set_channel(ctx.platform, ctx.channel_id, reply_mode=None)
            return f"Cleared reply override for <#{ctx.channel_id}>."
        return "Usage: `reply channel|thread|off|on|reset|status`."

    return _with_ctx(source, "DMs do not use channel reply settings.", _run)


def _handle_mention(raw_args: str, source=None, **_kw) -> str:
    def _run(ctx: _Context) -> str:
        tokens = [t.strip().lower() for t in (raw_args or "").split() if t.strip()]
        scope = "thread" if ctx.is_thread else "channel"
        if tokens and tokens[0] in ("channel", "ch", "thread", "th"):
            scope, tokens = ("thread" if tokens[0] in ("thread", "th") else "channel"), tokens[1:]
        action = tokens[0] if tokens else "status"
        if action in ("status", "show"):
            return _status_text(ctx)
        modes: dict[str, Optional[str]] = {
            "on": "on", "require": "on", "true": "on",
            "off": "off", "free": "off", "false": "off",
            "reset": None, "default": None, "clear": None,
        }
        if action not in modes:
            return "Usage: `mention [channel|thread] on|off|reset|status`."
        mode = modes[action]
        if scope == "thread":
            if not ctx.thread_id:
                return "Not inside a thread; pass `mention channel on|off|reset` or run inside a thread."
            ov.set_thread(ctx.platform, _thread_key(ctx), mention=mode)
            return {"on": "Thread now requires `@`-mention.", "off": "Thread is now free-response (no `@` needed)."}.get(mode or "", "Thread mention override cleared.")
        ov.set_channel(ctx.platform, ctx.channel_id, mention=mode)
        return {"on": f"<#{ctx.channel_id}> now requires `@`-mention.", "off": f"<#{ctx.channel_id}> is now free-response (no `@` needed)."}.get(mode or "", f"Cleared mention override for <#{ctx.channel_id}>.")

    return _with_ctx(source, "DMs never require @-mentions.", _run)


def register(ctx) -> None:
    ctx.register_command(
        "reply", _handle_reply,
        description="Set reply mode: channel, thread, off (ignore), or reset.",
        args_hint="[channel|thread|off|on|reset|status]", argument_mode="text", busy_policy="dispatch",
    )
    ctx.register_command(
        "mention", _handle_mention,
        description="Set @-mention requirement (on/off/reset) for this channel or thread.",
        args_hint="[channel|thread] [on|off|reset|status]", argument_mode="text", busy_policy="dispatch",
    )
    install_platform_adapters(ctx)
