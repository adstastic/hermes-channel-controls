"""Platform adapter subclasses registered cleanly via ctx.register_platform."""

from __future__ import annotations

import dataclasses
import functools
import logging
import os
import re
from contextvars import ContextVar
from typing import Any, Optional

from hermes_constants import get_hermes_home

from . import overrides as ov

logger = logging.getLogger("hermes_channel_controls")

_slack_chat_id: ContextVar[str] = ContextVar("hcc_slack_chat_id", default="")
_slack_approval_prefix: ContextVar[str] = ContextVar("hcc_slack_approval_prefix", default="")
_discord_msg: ContextVar[Any] = ContextVar("hcc_discord_msg", default=None)
_discord_clarify_mention: ContextVar[bool] = ContextVar("hcc_discord_clarify_mention", default=False)


def wrap_slack_adapter(base_cls: type) -> type:
    """Return a SlackAdapter subclass enforcing overrides and loud approval notifications."""
    if getattr(base_cls, "_hermes_channel_controls", False):
        return base_cls

    class ControlledSlackAdapter(base_cls):
        _hermes_channel_controls = True

        def _is_code_channel(self, chat_id: str) -> bool:
            if not chat_id or not ov.SLACK_CHANNEL_RE.fullmatch(chat_id):
                return False
            if chat_id in self._extra_or_env_channel_set("code_channels", "SLACK_CODE_CHANNELS"):
                return True
            if ov.is_code_channel_override(chat_id):
                return True
            return (get_hermes_home() / "slack-code-channels" / chat_id).is_file()

        def _effective_reply_in_thread(self, chat_id: str = "") -> bool:
            cid = chat_id or _slack_chat_id.get() or ""
            if cid:
                mode = ov.get_channel("slack", cid).get("reply_mode")
                if mode == "flat":
                    return False
                if mode == "thread":
                    return True
            return not self._is_code_channel(cid) and bool(self.config.extra.get("reply_in_thread", True))

        def _resolve_thread_ts(self, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None) -> Optional[str]:
            md = metadata or {}
            cid = _slack_chat_id.get() or str(md.get("chat_id") or "")
            if not self._effective_reply_in_thread(cid):
                existing = md.get("thread_id") or md.get("thread_ts")
                if not existing or (reply_to and existing == reply_to):
                    return None
                return existing if ov.is_real_thread(cid, str(existing)) else None
            return super()._resolve_thread_ts(reply_to, metadata)

        def _session_thread_ts(self, event: dict, ts: str, is_dm: bool, assistant_meta: dict[str, str]) -> Optional[str]:
            if is_dm or event.get("_hermes_no_thread_response"):
                return super()._session_thread_ts(event, ts, is_dm, assistant_meta)
            ev_ts = event.get("thread_ts")
            if ev_ts and ev_ts != ts:
                return ev_ts
            return ts if self._effective_reply_in_thread(event.get("channel", "")) else None

        def _slack_is_free_channel(self, channel_id: str) -> bool:
            mode = ov.get_channel("slack", channel_id).get("mention")
            if mode == "free":
                return True
            if mode == "mention":
                return False
            if channel_id in self._slack_require_mention_channels():
                return False
            if self._is_code_channel(channel_id):
                return True
            return super()._slack_is_free_channel(channel_id)

        async def _channel_gate_allows(
            self, *, channel_id: str, routing_text: str, bot_uid: str, is_mentioned: bool,
            is_thread_reply: bool, event_thread_ts, user_id: str, team_id: str, is_dm: bool, force_process: bool,
        ) -> bool:
            if is_thread_reply and event_thread_ts:
                ov.record_real_thread(channel_id, str(event_thread_ts))
                if not force_process:
                    t_mode = ov.get_thread("slack", f"{channel_id}:{event_thread_ts}")
                    allowed = self._slack_allowed_channels()
                    if allowed and channel_id not in allowed:
                        return False
                    self_uids = {u for u in (bot_uid, self._bot_user_id) if u}
                    mentioned = bool(is_mentioned or self._slack_message_mentions_self(routing_text, self_uids))
                    if t_mode == "mute":
                        return mentioned and ov.is_control_command(routing_text) is not None
                    if t_mode == "mention":
                        return mentioned
                    if t_mode == "free":
                        if (
                            self._slack_ignore_other_user_mentions() and not mentioned
                            and self._slack_message_addressed_to_other_user(routing_text, self_uids)
                        ):
                            return False
                        return True
            return await super()._channel_gate_allows(
                channel_id=channel_id, routing_text=routing_text, bot_uid=bot_uid, is_mentioned=is_mentioned,
                is_thread_reply=is_thread_reply, event_thread_ts=event_thread_ts, user_id=user_id,
                team_id=team_id, is_dm=is_dm, force_process=force_process,
            )

        def _approval_mention_prefix(self, chat_id: str) -> str:
            if not chat_id or chat_id.startswith(("D", "U", "W")):
                return ""
            raw = self.config.extra.get("approval_mention_users") or os.getenv("SLACK_APPROVAL_MENTION_USERS", "")
            users = [u.strip() for u in re.split(r"[\s,]+", str(raw)) if ov.SLACK_USER_RE.fullmatch(u.strip())]
            return (" ".join(f"<@{u}>" for u in users) + " ") if users else ""

        async def _maybe_send_approval_dm_nudge(self, *, chat_id: str, msg_ts: str, team_id: str, summary: str) -> None:
            if not chat_id or chat_id.startswith(("D", "U", "W")) or not msg_ts:
                return
            dm_user = str(self.config.extra.get("approval_dm_user") or os.getenv("SLACK_APPROVAL_DM_USER", "")).split(",")[0].strip()
            if not ov.SLACK_USER_RE.fullmatch(dm_user) or self._outbound_blocked(dm_user, "approval DM nudge"):
                return
            try:
                client = self._get_client(chat_id, team_id=team_id or None)
                permalink = ""
                try:
                    permalink = str((await client.chat_getPermalink(channel=chat_id, message_ts=msg_ts) or {}).get("permalink") or "")
                except Exception:
                    pass
                if not permalink:
                    permalink = f"https://slack.com/archives/{chat_id}/p{str(msg_ts).replace('.', '')}"
                dm_ch = await self._ensure_dm_conversation(dm_user, team_id=team_id or None)
                snippet = " ".join(str(summary or "Approval needed").split())[:180]
                await self._get_client(dm_ch, team_id=team_id or None).chat_postMessage(
                    channel=dm_ch, text=f":bell: Approval needed in <#{chat_id}>: `{snippet}`\n{permalink}",
                    unfurl_links=False, unfurl_media=False,
                )
            except Exception as exc:
                logger.debug("Slack approval DM nudge failed: %s", exc)

        async def _post_interactive_blocks(self, chat_id: str, text: str, blocks: list, metadata: Optional[dict[str, Any]], **kw):
            tok_c = _slack_chat_id.set(str(chat_id or ""))
            try:
                if prefix := _slack_approval_prefix.get():
                    text = prefix + text
                    if blocks and isinstance(blocks[0], dict) and isinstance(blocks[0].get("text"), dict):
                        btxt = str(blocks[0]["text"].get("text") or "")
                        cap = 3000 - len(prefix)
                        blocks = [dict(blocks[0], text={**blocks[0]["text"], "text": prefix + (btxt if len(btxt) <= cap else btxt[: max(0, cap - 3)] + "...")}), *blocks[1:]]
                return await super()._post_interactive_blocks(chat_id, text, blocks, metadata, **kw)
            finally:
                _slack_chat_id.reset(tok_c)

        async def _send_exec_approval_prompt(self, prompt):
            tok = _slack_approval_prefix.set(self._approval_mention_prefix(prompt.chat_id))
            try:
                res = await super()._send_exec_approval_prompt(prompt)
            finally:
                _slack_approval_prefix.reset(tok)
            if res.success and res.message_id:
                resp_ch = str((res.raw_response or {}).get("channel") or prompt.chat_id)
                await self._maybe_send_approval_dm_nudge(
                    chat_id=resp_ch, msg_ts=res.message_id, team_id=self._metadata_team_id(prompt.metadata),
                    summary=str(prompt.command or prompt.text or "Approval needed"),
                )
            return res

        async def send_clarify(self, chat_id: str, question: str, choices: Optional[list], clarify_id: str, session_key: str, metadata: Optional[dict[str, Any]] = None):
            tok = _slack_approval_prefix.set(self._approval_mention_prefix(chat_id) if choices else "")
            try:
                res = await super().send_clarify(chat_id, question, choices, clarify_id, session_key, metadata)
            finally:
                _slack_approval_prefix.reset(tok)
            if res.success and res.message_id:
                resp_ch = str((res.raw_response or {}).get("channel") or chat_id)
                await self._maybe_send_approval_dm_nudge(
                    chat_id=resp_ch, msg_ts=res.message_id, team_id=self._metadata_team_id(metadata),
                    summary=str(question or "Input / approval needed"),
                )
            return res

    # Bind chat_id ContextVar on every outbound Slack method so _resolve_thread_ts always sees chat_id.
    for _mname in (
        "send", "send_ephemeral", "send_or_update_status", "_native_stream_key",
        "_native_task_card_key", "send_typing", "send_image_file", "send_document",
        "send_multiple_images", "send_image", "send_model_picker",
    ):
        orig = getattr(base_cls, _mname, None)
        if not callable(orig):
            continue
        if asyncio_is := hasattr(orig, "__code__") and (orig.__code__.co_flags & 0x80):
            @functools.wraps(orig)
            async def _awrap(self, chat_id: str, *a, __orig=orig, **kw):
                tok = _slack_chat_id.set(str(chat_id or ""))
                try:
                    return await __orig(self, chat_id, *a, **kw)
                finally:
                    _slack_chat_id.reset(tok)
            setattr(ControlledSlackAdapter, _mname, _awrap)
        else:
            @functools.wraps(orig)
            def _swrap(self, chat_id: str, *a, __orig=orig, **kw):
                tok = _slack_chat_id.set(str(chat_id or ""))
                try:
                    return __orig(self, chat_id, *a, **kw)
                finally:
                    _slack_chat_id.reset(tok)
            setattr(ControlledSlackAdapter, _mname, _swrap)

    ControlledSlackAdapter.__name__ = base_cls.__name__
    ControlledSlackAdapter.__qualname__ = base_cls.__qualname__
    return ControlledSlackAdapter


def wrap_discord_adapter(base_cls: type) -> type:
    """Return a DiscordAdapter subclass enforcing overrides and loud approval notifications."""
    if getattr(base_cls, "_hermes_channel_controls", False):
        return base_cls

    import discord as discord_lib

    def _msg_ov_state(adapter, message) -> tuple[str, dict[str, str], Optional[str], Optional[str], set[str]]:
        if message is None or isinstance(message.channel, discord_lib.DMChannel):
            return "", {}, None, None, set()
        ch_id = str(getattr(message.channel, "id", "") or "")
        is_thread = isinstance(message.channel, discord_lib.Thread)
        parent_id = adapter._get_parent_channel_id(message.channel) if is_thread else None
        ov_cid = str(parent_id or ch_id)
        t_mode = ov.get_thread("discord", ch_id) if is_thread else None
        keys = adapter._discord_channel_keys(message, parent_id)
        return ov_cid, ov.get_channel("discord", ov_cid), (ch_id if is_thread else None), t_mode, keys

    class ControlledDiscordAdapter(base_cls):
        _hermes_channel_controls = True

        def _in_bot_thread(self, message: Any) -> bool:
            if not isinstance(message.channel, discord_lib.Thread):
                return False
            t_mode = ov.get_thread("discord", str(message.channel.id))
            if t_mode in ("mention", "mute"):
                return False
            if t_mode == "free":
                return True
            return super()._in_bot_thread(message)

        def _discord_require_mention(self) -> bool:
            _, ch_ov, _, t_mode, _ = _msg_ov_state(self, _discord_msg.get())
            if ch_ov.get("mention") == "mention" or t_mode == "mention":
                return True
            return super()._discord_require_mention()

        def _discord_free_response_channels(self) -> set:
            base = set(super()._discord_free_response_channels())
            ov_cid, ch_ov, th_id, t_mode, keys = _msg_ov_state(self, _discord_msg.get())
            if not ov_cid:
                return base
            if t_mode == "free" and th_id:
                return base | {th_id}
            if t_mode in ("mention", "mute"):
                return base - keys - ({"*"} if t_mode == "mute" else {"*"})
            if ch_ov.get("mention") == "free":
                return base | {ov_cid}
            if ch_ov.get("mention") == "mention":
                return base - keys - {"*"}
            return base

        def _get_no_thread_channels(self) -> set:
            base = set(super()._get_no_thread_channels())
            ov_cid, ch_ov, th_id, _, keys = _msg_ov_state(self, _discord_msg.get())
            if ov_cid and not th_id:
                if ch_ov.get("reply_mode") == "flat":
                    return base | {ov_cid}
                if ch_ov.get("reply_mode") == "thread":
                    return base - keys
            return base

        def _discord_free_response_auto_thread(self) -> bool:
            ov_cid, ch_ov, th_id, _, _ = _msg_ov_state(self, _discord_msg.get())
            if ov_cid and not th_id and ch_ov.get("reply_mode") == "thread":
                return True
            return super()._discord_free_response_auto_thread()

        def _extra_or_env_flag(self, key: str, env_var: str, default: str = "false", *, truthy: bool = True) -> bool:
            if key == "auto_thread":
                ov_cid, ch_ov, th_id, _, _ = _msg_ov_state(self, _discord_msg.get())
                if ov_cid and not th_id and ch_ov.get("reply_mode") == "thread":
                    return True
            return super()._extra_or_env_flag(key, env_var, default, truthy=truthy)

        def _discord_message_admission(self, message: Any, *, claim: bool = True):
            tok = _discord_msg.set(message)
            try:
                if isinstance(message.channel, discord_lib.Thread) and ov.get_thread("discord", str(message.channel.id)) == "mute":
                    return False, False
                return super()._discord_message_admission(message, claim=claim)
            finally:
                _discord_msg.reset(tok)

        async def _dispatch_recovered_message(self, message: Any) -> bool:
            tok = _discord_msg.set(message)
            try:
                if isinstance(message.channel, discord_lib.Thread) and ov.get_thread("discord", str(message.channel.id)) == "mute":
                    return False
                return await super()._dispatch_recovered_message(message)
            finally:
                _discord_msg.reset(tok)

        async def _handle_message(self, message, role_authorized: bool = False, *, recovered: bool = False) -> bool:
            tok = _discord_msg.set(message)
            try:
                if isinstance(message.channel, discord_lib.Thread):
                    t_mode = ov.get_thread("discord", str(message.channel.id))
                    if t_mode == "mute":
                        return False
                    if t_mode == "mention" and not self._self_is_explicitly_mentioned(message):
                        return False
                return await super()._handle_message(message, role_authorized=role_authorized, recovered=recovered)
            finally:
                _discord_msg.reset(tok)

        async def _send_prompt(self, chat_id: str, metadata: Optional[dict], build, *, fail_log: Optional[str] = None):
            captured: dict[str, Any] = {}
            add_mention = _discord_clarify_mention.get()

            def _wrapped_build(channel):
                send_kwargs, view = build(channel)
                captured["channel"] = channel
                if add_mention and not isinstance(channel, discord_lib.DMChannel):
                    if mention := self._approval_mention_content():
                        prefix = f"{mention}\n"
                        content = str(send_kwargs.get("content") or "")
                        if len(prefix) + len(content) > self.MAX_MESSAGE_LENGTH:
                            content = content[: max(0, self.MAX_MESSAGE_LENGTH - len(prefix) - 3)] + "..."
                        send_kwargs["content"] = f"{prefix}{content}"
                        if (am := getattr(discord_lib, "AllowedMentions", None)) is not None:
                            send_kwargs["allowed_mentions"] = am(users=True, roles=False, everyone=False, replied_user=False)
                return send_kwargs, view

            res = await super()._send_prompt(chat_id, metadata, _wrapped_build, fail_log=fail_log)
            if res.success and res.raw_response is None and (ch := captured.get("channel")) is not None:
                res.raw_response = {"channel": ch}
            return res

        async def _maybe_send_discord_dm_nudge(self, *, chat_id: str, result, summary: str) -> None:
            if not self._client or not getattr(result, "success", False):
                return
            ch = result.raw_response.get("channel") if isinstance(result.raw_response, dict) else None
            if ch is not None and isinstance(ch, discord_lib.DMChannel):
                return
            dm_uid_str = str(self._gate_raw("approval_dm_user", "DISCORD_APPROVAL_DM_USER") or "").split(",")[0].strip()
            if not dm_uid_str.isdigit():
                return
            try:
                dm_uid = int(dm_uid_str)
                user = self._client.get_user(dm_uid) or await self._client.fetch_user(dm_uid)
                loc = str(getattr(ch, "id", "") or chat_id)
                gid = getattr(getattr(ch, "guild", None), "id", None)
                jump = f"\nhttps://discord.com/channels/{gid}/{loc}/{result.message_id}" if gid and result.message_id else ""
                snippet = " ".join(str(summary or "Approval needed").split())[:180]
                await user.send(f"🔔 Approval needed in <#{loc}>: `{snippet}`{jump}")
            except Exception as exc:
                logger.debug("Discord approval DM nudge failed: %s", exc)

        async def _send_exec_approval_prompt(self, prompt):
            res = await super()._send_exec_approval_prompt(prompt)
            if res.success:
                await self._maybe_send_discord_dm_nudge(
                    chat_id=prompt.chat_id, result=res, summary=str(prompt.command or prompt.text or "Approval needed"),
                )
            return res

        async def send_clarify(self, chat_id: str, question: str, choices: Optional[list], clarify_id: str, session_key: str, metadata: Optional[dict[str, Any]] = None):
            tok = _discord_clarify_mention.set(True)
            try:
                res = await super().send_clarify(chat_id, question, choices, clarify_id, session_key, metadata)
            finally:
                _discord_clarify_mention.reset(tok)
            if res.success:
                await self._maybe_send_discord_dm_nudge(
                    chat_id=chat_id, result=res, summary=str(question or "Input / approval needed"),
                )
            return res

    ControlledDiscordAdapter.__name__ = base_cls.__name__
    ControlledDiscordAdapter.__qualname__ = base_cls.__qualname__
    return ControlledDiscordAdapter


def install_platform_adapters(ctx: Any) -> None:
    """Wrap Slack and Discord adapters (concrete or deferred) via ctx.register_platform."""
    if type(ctx).__name__ == "RecordingContext":
        return
    try:
        from gateway.platform_registry import platform_registry
    except Exception:
        return

    skip_fields = {"name", "label", "adapter_factory", "check_fn", "source", "plugin_name", "trusted_inbound"}
    scope = platform_registry.current_scope_key()

    def _register_wrapped(entry: Any, wrapper: Any) -> None:
        if entry is None or getattr(entry.adapter_factory, "_hermes_channel_controls", False):
            return
        extra_kwargs = {
            f.name: getattr(entry, f.name)
            for f in dataclasses.fields(entry)
            if f.name not in skip_fields
        }
        ctx.register_platform(
            name=entry.name,
            label=entry.label,
            adapter_factory=wrapper(entry.adapter_factory),
            check_fn=entry.check_fn,
            **extra_kwargs,
        )

    for name, wrapper in (("slack", wrap_slack_adapter), ("discord", wrap_discord_adapter)):
        entry, prev_loader = platform_registry.snapshot_registration(name, scope=scope)
        target_scope = scope
        if entry is None and prev_loader is None:
            entry, prev_loader = platform_registry.snapshot_registration(name, scope=None)
            target_scope = None
        if entry is not None:
            _register_wrapped(entry, wrapper)
        elif prev_loader is not None and not getattr(prev_loader, "_hermes_channel_controls", False):
            def _wrapped_loader(plat_name=name, orig_loader=prev_loader, wrap_fn=wrapper):
                orig_loader()
                _register_wrapped(platform_registry.loaded_entry_any_scope(plat_name), wrap_fn)

            _wrapped_loader._hermes_channel_controls = True  # type: ignore[attr-defined]
            platform_registry.register_deferred(name, _wrapped_loader, scope=target_scope)
