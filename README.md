# hermes-channel-controls

Standalone Hermes Agent plugin for live per-channel and per-thread Slack & Discord interaction controls and loud approval notifications — zero core patches required.

## Commands

Use **`!`** in Slack channels/threads and **`/`** in Discord:

- **`reply channel|thread|off|on|reset|status`**
  - `channel` — reply directly in the channel (flat, no threads)
  - `thread` — reply in threads
  - `off` — ignore the current thread or channel completely (in Slack, `@bot !reply on` or `reset` unmutes; in Discord, `/reply on` unmutes)
  - `on` / `reset` — clear override and return to defaults
  - *(no args)* — show current `reply` + `mention` state
- **`mention [channel|thread] on|off|reset|status`**
  - `on` — require `@`-mention (stops auto-replies in a thread until `@`-tagged)
  - `off` — respond freely without `@`-mention
  - `reset` — revert to default

## Defaults

- **Slack Code Channels** (`platforms.slack.extra.code_channels`, `SLACK_CODE_CHANNELS`, or `~/.hermes/slack-code-channels/<ID>`): `reply channel`, `mention off`
- **Normal channels:** `reply thread`, `mention on`
- **Threads Hermes is already in:** `mention off`

## Loud Approvals & MCP Clarify Notifications

- **Slack (`platforms.slack.extra`):** `approval_mention_users` (`SLACK_APPROVAL_MENTION_USERS`) prepends `<@UID>` on channel approval/clarify cards; `approval_dm_user` (`SLACK_APPROVAL_DM_USER`) sends a DM with the permalink.
- **Discord (`platforms.discord.extra`):** `approval_mentions: true` prepends allowlist `<@UID>` on clarify/elicitation prompts too; `approval_dm_user` (`DISCORD_APPROVAL_DM_USER`) sends a DM with the jump link.

## Install

```sh
hermes plugins install adstastic/hermes-channel-controls --enable
hermes gateway restart
```
