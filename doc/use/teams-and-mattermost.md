---
title: Microsoft Teams, Mattermost and Discord
description: Work with the agent from a Teams, Mattermost or Discord thread, as yourself once your account is linked.
---

When your operator has connected one of them, you can ask the agent from it. Each thread is a [session](/use/sessions) in the web app, so you can follow and continue the work there.

## Asking

| Platform | You do |
| :--- | :--- |
| Teams | Mention the bot in a channel, or chat with it one to one. |
| Mattermost | Mention the bot (`@<bot>`), message it directly, or reply in a thread where it already works. |
| Discord | Mention the bot in a channel: it opens a thread on your message. In the thread, mention it again or use *Reply* on one of its messages. Or message it directly. |

**Who can open the session.** Every member of your organization can read the session of a thread in a public channel from its link: a Mattermost public channel, or a Discord channel everyone may view. Anywhere else (a private channel, a group message, a private thread, any Teams conversation), only the linked members who wrote in the thread can open it, and whoever they share it with. A direct message is yours alone.

The bot posts **Working on it…** and updates that message with the step it is on, then replaces it with the answer and a link to the session. A message sent while it works is taken into account at its next step, unless the work is someone else's that you may not steer: the bot then says so and your message gets a turn of its own.

**Questions and approvals.** When the agent asks a question, it lists the options: reply with the number of your choice, or with your own answer. The result is then posted below your reply. When something needs your approval, reply **approve** (or **yes**) or **reject** (or **no**), as the whole message: a question or a sentence that merely starts with one of these words decides nothing. A call too long for the message is shown cut, with a link to read it all. Only the person who asked can answer (when they asked in the web app and have no linked account here, the thread shows a link instead), and the answer still counts if the server restarted in between.

**Work that continues later.** When the agent pauses for CI, a review or a timer, its message says so, and what it does next is posted in the same thread. So is anything else that moves the work on, such as a reviewer's comment on its pull request.

**Stop.** Send `stop` in the thread to stop what you have running there. While the agent is paused, it cancels the wait.

**One-to-one chats on Teams and Discord** have no threads, so your messages continue one session until the chat has been quiet for an hour. Start a message with `new` to begin another: `new look at the flaky test`.

## Link your account

Until you link it, you are a guest: the agent answers you, but it has none of your access, cannot push, open pull requests or change anything on GitHub, GitLab or Bitbucket. On Discord, guests are refused unless your operator listed your server.

1. In the web app, open **Settings → Chat accounts** and choose **Make a link code**.
2. Send what it shows, `connect` and the code, to the bot in a **direct message**.

The code works once, for ten minutes. Whoever sends it is linked to you, so do not share it: one posted in a channel is cancelled. Send `disconnect`, or use **Unlink** on the same page, to undo it. The conversations you had before linking stay the guest's.

Once linked:

* **In a one-to-one chat** the agent works as your account: your agents, your keys, your spend limits, your Git identity. The session is yours alone.
* **In a channel** it can publish for you, under your Git identity, and asks for your approval each time, since others read the thread. Someone whose role only reads (a *viewer*) publishes nothing.

## Limits

* Each person may start a few requests a minute.
* A failed turn says it failed without showing the raw error; the session in the web app has the details.
* Work that goes on by itself after the answer (a pull request the session follows) is shown in the session, not in the chat. In a thread a guest started, it keeps the guest's limits.
* Approvals are typed, and files are not read or attached. [Slack](/use/slack) has buttons, files, several bots and a private mode.

## For operators

**After an upgrade from 0.18 or earlier**, a thread of a private channel is open only to those who took part. Members who had asked something in it while linked keep it; someone whose account is no longer linked, or who only read it, opens it again by writing in the thread, or when its session is shared with them.

Each platform works for one organization of the deployment (`CHAT_BRIDGE_ORG_ID`); Slack has bots per organization. See the [configuration reference](/install/configuration#microsoft-teams-mattermost-and-discord).

* **Teams:** create a single-tenant Azure Bot, give the platform its app ID, client secret and tenant ID (`TEAMS_TENANT_ID`), set its messaging endpoint to `https://<your address>/v1/chat/teams/messages` and add it to a Teams app.
* **Mattermost:** create a bot account and give its token to the platform.
* **Discord:** create an application with a bot at [discord.com/developers](https://discord.com/developers/applications), and invite it with the `bot` scope and the permissions *View Channels*, *Send Messages*, *Create Public Threads* and *Send Messages in Threads*. Leave the privileged intents off.

The platform keeps one connection to Mattermost and one to Discord, on one replica at a time.
