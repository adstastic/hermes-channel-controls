"""Unit tests for the standalone hermes-channel-controls plugin."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace


def _find_or_load_plugin(plugin_dir: Path, adapter_cls: type):
    pkg = adapter_cls.__module__.rpartition(".")[0]
    if pkg and pkg in sys.modules and getattr(sys.modules[pkg], "__file__", None):
        if Path(sys.modules[pkg].__file__).resolve().parent == plugin_dir.resolve():
            return sys.modules[pkg]
    spec = importlib.util.spec_from_file_location("hermes_channel_controls", plugin_dir / "__init__.py", submodule_search_locations=[str(plugin_dir)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_channel_controls"] = mod
    spec.loader.exec_module(mod)
    return mod


def run_all(hermes_root: str, plugin_dir: str) -> None:
    sys.path.insert(0, hermes_root)
    import hermes_bootstrap  # noqa: F401
    from hermes_cli.plugins import discover_plugins
    from gateway.config import Platform, PlatformConfig
    from gateway.platform_registry import platform_registry
    from discord import Thread

    discover_plugins()
    slack_entry = platform_registry.get("slack")
    discord_entry = platform_registry.get("discord")
    assert slack_entry is not None and discord_entry is not None
    assert getattr(slack_entry.adapter_factory, "_hermes_channel_controls", False) is True
    assert getattr(discord_entry.adapter_factory, "_hermes_channel_controls", False) is True

    mod = _find_or_load_plugin(Path(plugin_dir), slack_entry.adapter_factory)
    ov = mod.overrides
    slack_base = slack_entry.adapter_factory.__bases__[0] if getattr(slack_entry.adapter_factory, "_hermes_channel_controls", False) else slack_entry.adapter_factory
    discord_base = discord_entry.adapter_factory.__bases__[0] if getattr(discord_entry.adapter_factory, "_hermes_channel_controls", False) else discord_entry.adapter_factory
    slack_cls = mod.adapters.wrap_slack_adapter(slack_base)
    discord_cls = mod.adapters.wrap_discord_adapter(discord_base)

    tmp = Path(tempfile.mkdtemp(prefix="hcc_test_"))
    orig_ov, orig_leg = ov.overrides_path, ov._legacy_path
    ov.overrides_path = lambda: tmp / "channel_overrides.json"
    ov._legacy_path = lambda: tmp / "slack_channel_overrides.json"
    ov._CACHED_KEY = ov._CACHED_DATA = None

    try:
        cmds = {}

        class Ctx:
            def register_command(self, name, handler, **_kw):
                cmds[name] = handler

            def register_platform(self, name, **kw):
                pass

        mod.register(Ctx())
        assert set(cmds) == {"mention", "reply", "flat", "thread", "quiet", "shush", "codechannel"}

        # 2. Slack subclass behavior (using class wrapped by plugin_dir)
        s_adapter = slack_cls(PlatformConfig(enabled=True, extra={
            "reply_in_thread": True, "require_mention": True, "approval_mention_users": "U12345678",
        }))
        s_adapter._bot_user_id = "U_BOT"

        ov.set_code_channel("C0TESTCC1", True)
        assert s_adapter._is_code_channel("C0TESTCC1") is True
        assert s_adapter._effective_reply_in_thread("C0TESTCC1") is False
        assert s_adapter._slack_is_free_channel("C0TESTCC1") is True

        # Strip synthetic top-level thread_ts in flat channels, keep real thread_ts
        tok = mod.adapters._slack_chat_id.set("C0TESTCC1")
        try:
            assert s_adapter._resolve_thread_ts("1700.1", {"thread_id": "1700.1"}) is None
            ov.record_real_thread("C0TESTCC1", "1700.1")
            assert s_adapter._resolve_thread_ts("1700.2", {"thread_id": "1700.1"}) == "1700.1"
        finally:
            mod.adapters._slack_chat_id.reset(tok)

        # Channel & thread commands + quiet/mute gate
        src_s_ch = SimpleNamespace(platform=Platform.SLACK, chat_id="C0REG1", thread_id="1800.1")
        assert "flat" in cmds["flat"]("", source=src_s_ch).lower()
        assert s_adapter._effective_reply_in_thread("C0REG1") is False
        assert "free-response" in cmds["mention"]("off", source=src_s_ch).lower()
        assert s_adapter._slack_is_free_channel("C0REG1") is True

        async def _check_slack_gate():
            assert await s_adapter._channel_gate_allows(
                channel_id="C0REG1", routing_text="hi", bot_uid="U_BOT", is_mentioned=False,
                is_thread_reply=True, event_thread_ts="1800.99", user_id="U12345678",
                team_id="T1", is_dm=False, force_process=False,
            ) is True
            assert ov.is_real_thread("C0REG1", "1800.99") is True
            src_s_th = SimpleNamespace(platform=Platform.SLACK, chat_id="C0REG1", thread_id="1800.99")
            assert "quiet" in cmds["quiet"]("", source=src_s_th).lower()
            assert await s_adapter._channel_gate_allows(
                channel_id="C0REG1", routing_text="hi", bot_uid="U_BOT", is_mentioned=False,
                is_thread_reply=True, event_thread_ts="1800.99", user_id="U12345678",
                team_id="T1", is_dm=False, force_process=False,
            ) is False
            cmds["quiet"]("mute", source=src_s_th)
            assert await s_adapter._channel_gate_allows(
                channel_id="C0REG1", routing_text="<@U_BOT> hi", bot_uid="U_BOT", is_mentioned=True,
                is_thread_reply=True, event_thread_ts="1800.99", user_id="U12345678",
                team_id="T1", is_dm=False, force_process=False,
            ) is False
            assert await s_adapter._channel_gate_allows(
                channel_id="C0REG1", routing_text="<@U_BOT> !quiet off", bot_uid="U_BOT", is_mentioned=True,
                is_thread_reply=True, event_thread_ts="1800.99", user_id="U12345678",
                team_id="T1", is_dm=False, force_process=False,
            ) is True

        asyncio.run(_check_slack_gate())
        assert s_adapter._approval_mention_prefix("C0REG1") == "<@U12345678> "
        assert s_adapter._approval_mention_prefix("D0DM1") == ""

        # 3. Discord subclass behavior (using class wrapped by plugin_dir)
        d_adapter = discord_cls(PlatformConfig(enabled=True, extra={"approval_mentions": True}))
        d_adapter._allowed_user_ids = {"987654321098765432"}
        d_adapter._threads = {"999111222333": True}

        src_d_ch = SimpleNamespace(platform=Platform.DISCORD, chat_id="111222333444555666", chat_type="group", thread_id=None, parent_chat_id=None)
        src_d_th = SimpleNamespace(platform=Platform.DISCORD, chat_id="999111222333", chat_type="thread", thread_id="999111222333", parent_chat_id="111222333444555666")

        cmds["flat"]("", source=src_d_ch)
        mock_d_msg = SimpleNamespace(channel=SimpleNamespace(id=111222333444555666, name="general"))
        tok_d = mod.adapters._discord_msg.set(mock_d_msg)
        try:
            assert "111222333444555666" in d_adapter._get_no_thread_channels()
            cmds["thread"]("", source=src_d_ch)
            assert "111222333444555666" not in d_adapter._get_no_thread_channels()
            assert d_adapter._extra_or_env_flag("auto_thread", "DISCORD_AUTO_THREAD", "true") is True
            cmds["mention"]("off", source=src_d_ch)
            assert "111222333444555666" in d_adapter._discord_free_response_channels()
            cmds["mention"]("on", source=src_d_ch)
            assert d_adapter._discord_require_mention() is True
        finally:
            mod.adapters._discord_msg.reset(tok_d)

        class _MockTh(Thread):
            def __init__(self, tid):
                self.id = tid

        th_msg = SimpleNamespace(channel=_MockTh("999111222333"))
        assert d_adapter._in_bot_thread(th_msg) is True
        cmds["quiet"]("", source=src_d_th)
        assert d_adapter._in_bot_thread(th_msg) is False
        cmds["quiet"]("off", source=src_d_th)
        assert d_adapter._in_bot_thread(th_msg) is True

        # 4. Legacy slack_channel_overrides.json fallback read
        ov.overrides_path().unlink(missing_ok=True)
        ov._CACHED_KEY = ov._CACHED_DATA = None
        ov._legacy_path().write_text('{"code_channels":["C0LEG11"],"discord_threads":{"777":{"mention":"mute"}}}')
        assert ov.is_code_channel_override("C0LEG11") is True
        assert ov.get_thread("discord", "777") == "mute"

        # 5. Missing optional discord.py fallback (e.g., @guv)
        class DummyBase:
            pass

        had_discord = "discord" in sys.modules
        orig_discord = sys.modules.get("discord")
        sys.modules["discord"] = None  # type: ignore[assignment]
        try:
            assert mod.adapters.wrap_discord_adapter(DummyBase) is DummyBase
        finally:
            if had_discord:
                sys.modules["discord"] = orig_discord  # type: ignore[assignment]
            else:
                sys.modules.pop("discord", None)

        # 6. Idempotence of install_platform_adapters
        mod.adapters.install_platform_adapters(Ctx())
        assert getattr(platform_registry.get("slack").adapter_factory, "_hermes_channel_controls", False) is True

        print("PLUGIN_TESTS_ALL_PASSED")
    finally:
        ov.overrides_path, ov._legacy_path = orig_ov, orig_leg
        ov._CACHED_KEY = ov._CACHED_DATA = None


if __name__ == "__main__":
    run_all(sys.argv[1], sys.argv[2])
