# chat-bridges

Microsoft Teams, Mattermost and Discord for Majordome, through one bridge (`ChatBridge`): a message
addressed to the bot becomes a turn of its thread's session, run by the platform's shared turn
pipeline, and the turn is rendered back into the thread (progress, questions, approvals, the
answer). Slack has its own integration (`slack-assistant`).

* `bridge.py`: the platform-neutral bridge. It never imports the API; the API passes
  `BridgeCallbacks` (`apps/api/src/api/bootstrap/chat.py`).
* `mattermost.py`: a bot account's WebSocket events in, REST replies out.
* `teams.py`: Bot Framework activities in (JWT checked against the Bot Framework's keys),
  Bot Connector replies out, only to Bot Framework hosts and for the tenants the bot works for.
* `retry.py`: posts survive a rate limit or a brief failure (bounded, `Retry-After` respected).
* `discord.py`: a bot's gateway events in (resumed after a drop, no privileged intent), REST replies
  out, in a thread opened on the message.

People link their own account with a code made in the cockpit (`connect <code>`); until then they
are guests who cannot publish. The organization's `chat` settings choose the agent that answers, the
channels the bot answers in and whether guests may ask.

## Install

Part of the uv workspace: `uv sync --dev` at the repository root.

## Environment

| Variable | Meaning |
| :--- | :--- |
| `MATTERMOST_URL`, `MATTERMOST_BOT_TOKEN` | The Mattermost server and a bot account's access token. |
| `TEAMS_APP_ID`, `TEAMS_APP_PASSWORD` | The Azure Bot's app id and client secret. |
| `TEAMS_TENANT_ID`, `TEAMS_ALLOWED_TENANT_IDS` | The bot's own tenant, and the tenants whose people may write to it (`*`: any). |
| `DISCORD_BOT_TOKEN`, `DISCORD_GUILD_IDS` | A Discord bot's token, and the servers whose people may ask without linking. |
| `CHAT_BRIDGE_ORG_ID` | The organization the chat platforms work for. |

## Tests

`uv run pytest tests/unit/test_chat_bridges.py tests/integration/test_teams_end_to_end.py
tests/integration/test_mattermost_listen.py tests/integration/test_chat_settings.py`; in the cockpit,
`e2e/chat_platforms.spec.ts`.
