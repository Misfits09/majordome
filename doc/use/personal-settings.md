---
title: Your settings
description: Your identity, preferences, keys, agents, GitHub account and notifications.
---

Open **Settings** from the sidebar (or the **View** menu in a session). The list is grouped by topic: *Build* (agents, skills, MCP servers, knowledge bases), *Resources* (models and keys, sandboxes, Git, Slack), *Governance* (organization, members and teams, spend, automation, security, audit; mostly for administrators) and *You* (profile, preferences, Git identity, API tokens). If you belong to a team, or are an administrator, the **Showing** filter at the top narrows the list to one owner: *Everything*, *Me*, one of your teams, or *Organization*; **New** then creates for that owner. A page you need a capability for (*My keys*) shows when your role holds it. Each setting shows where its value comes from: **Default**, **From organization**, **Yours** (with a reset back to the organization's), **Locked by admin** (you cannot change it), or **Set by operator**. The organization menu at the top of the list (and of the sidebar) shows which organization you work in and switches to another one you belong to. The foot of the list shows the version of the running server (`v0.5.0`), a development build shows `dev` and, for a published dev image, the date and time (UTC) it was built, such as `dev-21102026-1036`.

**Saving.** A page never has a Save button per section. Edit as many fields as you like and a bar at the bottom shows how many changes are unsaved, with one **Save changes** and one **Discard**. Rarely changed settings are folded under **Advanced**, a number shows what it counts (minutes, USD, tokens), and **Back to default** puts a changed value back. Only what you change is saved: every other setting keeps following the platform's default (or your organization's), so it changes with it. Leaving a page, or closing an editor, with unsaved changes asks first. Signing out removes from the browser your conversation titles, unsent messages and last conversation; so does signing in as someone else or in another organization.

**Finding a setting.** Press **⌘K** (Ctrl+K) in Settings, or click **Search settings**, and type what you want to change ("branch prefix", "notifications"): the page opens scrolled to that setting.

![The settings console](../assets/screenshots/settings.png)

## Profile

* **Display name.** Shown on your messages in shared sessions, and the commit author name when you set no git name.
* **Password** (password accounts). Changing it ends your other sign-ins; this browser stays signed in.
* **Sign out everywhere** ends every sign-in of yours, on every device, this one included. Use it when you lost a device or left a browser open. API tokens and runners keep working: revoke those on their own pages.

## Organizations and invitations

You can belong to several organizations, with a role in each. The organization menu at the top of the sidebar (and of Settings) shows the one you work in; pick another to switch. Your sessions, agents, keys and settings belong to one organization and are not shown in the others.

An administrator invites you with a link for your e-mail address. Open it and, if you have no account and the installation has password accounts, choose your name and a password. Otherwise sign in with an account that has that address, and choose **Accept the invitation**: the organization is added to yours and **Open** switches to it. A link works once and expires; ask for a new one if it no longer works.

## Preferences

* **Default agent.** The agent your new sessions start with: the one preselected when you open a new session, the agent of a session created through the API without one, and the agent of your direct messages with a Slack bot that has no agent of its own. Until you pick one you follow your team's default (only when you belong to exactly one team), else the organization's; the field says which applies and where it comes from. A default naming an agent you can no longer use (deleted, disabled, moved, or no longer granted to you) is skipped and the page says so; it never stops a session from starting.
* **Preferred model.** The model your sessions use unless the agent or the organization decides otherwise.
* **Default permission mode.** How closely the agent is supervised when you do not pick a mode for a session (*Read-only*, *Ask first*, *Auto-edit*, *Auto*, *No approvals*). *No approvals* needs the `use_bypass_mode` capability. See [How sessions work](/use/sessions#supervision).
* **Suggest next prompts.** The ghost text in the composer that you accept with **Tab**; turn it off if it distracts you. It appears only when the answer leads to a clear next message (your answer to a question the agent asked, a step it said remains, a choice it offered), in the language you write in; otherwise there is none.
* **Branch prefix.** New branches the agent creates start with it (for example `alex/majordome-`).
* **Notifications.** A browser notification or a sound when a turn of one of your conversations ends or waits for you while you are not looking at it. When a turn waits for your approval or answer for a minute and you have no page of Majordome open, it is sent to your linked Slack account ([details](/use/slack#when-you-left-the-page)); **Slack message while away** switches that off.
* **Appearance.** Light, dark or the system's theme.

## Git identity

* **Linked GitHub account.** Link it through OAuth so the agent can clone your private repositories and push branches as you; re-link or unlink at any time. Without a link, the organization's GitHub App installation is used, with read access to what it was granted.
* **Personal access token.** An alternative to linking: paste a classic or fine-grained token; the page tests what it can do.
* **Committer identity.** The name and e-mail on commits the agent makes for you.
* **Publishing.** Who opens your pull requests: you (your linked account) or the GitHub App (needs the `publish_as_bot` capability). It follows your organization until you change it, unless an administrator locked it.
* **Commit signing.** When your organization signs with members' keys (`member_gpg`), import your GPG key here: your commits are then made as you and signed with it.

The page shows which credential the sandbox will actually use (yours, or the app's read-only token), so a failed push is never a mystery.

**GitLab and Bitbucket.** On the same page, add an access token for either: the agent clones, publishes and answers reviews there with it. [GitLab and Bitbucket](/administer/forges#tokens) lists the scopes.

## My keys

If your role holds `bring_own_keys` you can add **your own provider keys** (Anthropic, OpenRouter, OpenAI, Gemini, DeepSeek, Ollama), each with a label: they are stored encrypted, never shown again, and what they spend is yours (it counts against no spend limit of yours). Your organization decides when they are used (before its own key, only where it has none, or never). You can **share** a key with an organization agent, so an administrator can bind it to that agent; stop sharing it at any time, and the agent's next call on it fails as *credential withdrawn*. Calls an agent makes on a key you shared count against that agent's limits.

**Sign in with OpenRouter** adds an OpenRouter key without copying one: approve on OpenRouter, and the key it issues is stored like the others (marked *Signed in*). Administrators can do the same for an organization key. Consumer subscriptions such as Claude Pro or ChatGPT Plus cannot be used: their providers do not allow third-party applications to use them.

## Agents you own

**Settings → Agents** lists every agent you can use, grouped as *Yours*, each of your teams' and the organization's. If your role holds `create_personal_agents`, **New agent** with the owner *Me* creates one only you can use, in the same editor as the organization's agents (see [Organization settings](/administer/organization#agents)). A personal agent can be bound to your own keys only. If you administer a team, you can create agents for it, or move one of yours into it with the **Owner** field (see [Teams](/administer/organization#teams)).

## Usage

**Usage** shows what your sessions spent this month, in total and grouped by model, agent or credential, with what you spent on your own keys shown apart.

## API tokens

**Settings → API tokens** creates the tokens that let a script or another tool call the API as you, without signing in through the browser.

* **Create.** Give the token a name and a lifetime (30 days, 90 days or one year). The token is shown once, right after you create it: copy it then, because only a hash is stored. You can hold up to 20.
* **Use.** Send `Authorization: Bearer rcpat_…` with any REST request, or `?token=rcpat_…` when opening the WebSocket. A token acts as you with the role you hold when it is used, and cannot create another token. The [API reference](/api/rest) lists every endpoint.
* **Revoke.** The trash button stops a token at once. The table shows when each token was created, expires and was last used.
* **Guest tokens (administrators).** For a client that has no account here, such as a bot. Each guest token acts as its own guest member, which can hold conversations and nothing else. They are listed and revoked in the second section of the same page.

## Chat accounts

**Settings → Chat accounts** links who you are on Microsoft Teams, Mattermost or Discord, when your operator connected one, so the bot works for you there as your account. [Link your account](/use/teams-and-mattermost#link-your-account)

## Slack

* **Connect your Slack account** with **Connect Slack**: your direct messages with the bot run as you, and the sessions only you see read and search Slack as you. **Disconnect** revokes it (see [Slack](/use/slack#connect-your-account)).

## Your own tools

Personal [skills, connectors, knowledge bases and agents](/use/extend) have their own pages in the same list. Anything you create with the owner *Me* is private to you; a team administrator can give it to the team, and an organization administrator to the organization.
