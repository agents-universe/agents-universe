---
category: integrations
slug: integrations/channel-integrations
tags: [integration, channel, qq, wecom, group]
title: QQ / WeCom Group Channel Integrations
---

# QQ / WeCom Group Channel Integrations

How the framework bridges external chat groups (QQ 群 / 企业微信群) to project conversations so a **群内助手** agent can read group history and reply into the group.

## Trigger model

- **@我时触发** — the LLM turn runs only when the bot is @-mentioned in a bound group. All other inbound group messages are persisted to the conversation without spending tokens.
- **可查历史** — every group message (sender-prefixed as `[显示名] text`) lands in one conversation (`conversations.source='channel'`, visible in the sidebar). The agent preloads the last 200 messages and gets the `load_conversation_history` tool injected to page older rows.
- Replies are pushed back to the platform (QQ passive reply within the msg_id window / WeCom `appchat/send`) and the open UI refreshes via `conversation_updated`.

## Two tables (managed in Settings → 外部集成)

- **渠道应用 (`channel_apps`)** — one row per platform application: QQ 开放平台机器人 (AppID + App Secret + Token + callback Ed25519 public key) or 企业微信自建应用 (Corpid + AgentId + CorpSecret + 回调 Token + EncodingAESKey). Multi-field secrets are stored as one AES-256-GCM JSON blob (`encrypted_credentials`); APIs only ever return `key_hint`.
- **群绑定 (`channel_bindings`)** — maps an external group id (QQ `group_openid` / WeCom `chatid`) to a project. Flags: `inbound_enabled` (persist messages), `trigger_on_mention` (run the LLM), `enabled`. The conversation is auto-created on the first message and the id is written back (sticky).

Each channel app exposes a capability callback URL:

```
{APP_BASE_URL}/api/channels/hooks/qq/{path_secret}
{APP_BASE_URL}/api/channels/hooks/wecom/{path_secret}
```

Paste it into the platform console (QQ 回调地址 / 企业微信接收消息 URL). The endpoint is public but triple-gated: `CHANNELS_ENABLED` kill switch → unguessable `path_secret` → platform signature (QQ Ed25519 over timestamp+nonce+body; WeCom SHA1 + AES-256-CBC with receiveid check).

**Security rules:**
- Never write plaintext credentials here or in any knowledge/memory — secrets live only in `channel_apps.encrypted_credentials`.
- Never log or echo platform tokens / path secrets in errors; outbound clients scrub failures.
- Prompt content in group bindings is plain configuration — never put secrets into agent prompts destined for a group.

## Setup recipe

1. Register the platform app (q.qq.com bot / 企业微信自建应用) and note its credentials.
2. **Settings → 外部集成 → 群助手渠道 → 添加渠道应用**, fill the platform fields, 测试连接, copy the 回调 URL.
3. Configure the platform to POST callbacks to that URL.
4. **添加群绑定**: pick app + project + external group id (+ agent slug, e.g. `group-assistant`).
5. @the bot in the group — a conversation titled `QQ群 · <name>` / `企微群 · <name>` appears in the project sidebar.

Kill switch: `CHANNELS_ENABLED=false` makes every hook answer 403 while the settings CRUD keeps working.
