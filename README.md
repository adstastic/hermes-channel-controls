# hermes-channel-controls

Standalone Hermes Agent plugin for live per-channel and per-thread Slack & Discord interaction controls and loud approval notifications — zero core patches required.

## Features

- **Slack & Discord live commands** (`!` in Slack channels/threads, `/` in Discord):
  - `mention [channel|thread] on|off|reset|status` (`mute` in threads) — toggle `@`-mention requirement per channel or thread
  - `reply flat|thread|reset|status` (`flat` / `thread` shortcuts) — toggle flat-in-channel vs threaded replies per channel
  - `quiet [mute|off]` (`shush` alias) — stop auto-replying in an active thread unless `@`-mentioned (`mute` ignores `@` too until a control command unmutes it)
  - `codechannel [on|off|list]` — mark a Slack channel as a Code Channel (defaults to flat + no-`@`)
- **Code Channels default to flat + no-`@`** (reads `platforms.slack.extra.code_channels`, `SLACK_CODE_CHANNELS`, `~/.hermes/slack-code-channels/<ID>`, and `codechannel on`).
- **Loud approval & MCP clarify/elicitation notifications:**
  - Slack (`platforms.slack.extra`): `approval_mention_users` (`SLACK_APPROVAL_MENTION_USERS`) prepends `<@UID>` on channel approval/clarify cards; `approval_dm_user` (`SLACK_APPROVAL_DM_USER`) sends a DM with the permalink.
  - Discord (`platforms.discord.extra`): `approval_mentions: true` prepends allowlist `<@UID>` on clarify/elicitation prompts too; `approval_dm_user` (`DISCORD_APPROVAL_DM_USER`) sends a DM with the jump link.

## Install

```sh
hermes plugins install adstastic/hermes-channel-controls --enable
hermes gateway restart
```
