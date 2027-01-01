---
title: Organization settings
description: Members, roles and capabilities, model credentials, spend limits, agents and governance.
---

Organization pages live in **Settings** under *Resources* and *Governance*; they are shown to administrators only (*Members & teams* also to anyone in a team). The **Showing** filter at the top of the settings list narrows it to one owner: *Everything*, *Me*, a team, or *Organization* (see [Teams](#teams)). Each page shows a few main settings and folds the rest under *Advanced*; the complete list, with defaults and who decides each one, is the [settings reference](/administer/settings-reference).

## Who decides a setting

Every setting has a **policy**, and each field shows where its value comes from:

| Badge | Meaning |
| :--- | :--- |
| **Default** | The platform's default; nobody changed it. |
| **Set by operator** | An environment variable of the deployment sets it (for example `AGENT_MAX_TURNS`, `GIT_BOT_NAME`). It is read-only in the product, or the default under your own value when the setting says *operator default*. |
| **From organization** | Your organization's value. |
| **From team "X"** | The team's default, in the turns of its agents (see [Teams](#teams)). |
| **Yours** | A member's own value (with a reset button back to the organization's). |
| **Locked by admin** | An organization default an administrator locked: members, sessions and agents keep the organization's value. |
| **From agent "X"** / **From Slack bot "X"** | Chosen at session level, by the agent or the bot, within the organization's policy. |

Agents, Slack bots and channel profiles are *presets*: they offer values for a session, which apply only where the organization's policy allows (an agent cannot get around a locked permission mode). A **ceiling** (the steps per turn) lets an agent lower the organization's value, never raise it.

Saving a settings page stores only the settings you changed, and **Back to default** removes your organization's value: what it does not set follows the platform's default, also when a later release changes it. An upgrade removes stored values that were a copy of the default (locked ones, and the few settings for which setting the value means something, are kept).

## Setup health

The top of *General* lists what the organization is missing, each with where to fix it: a provider key behind the default model, a provider that offers embeddings (OpenAI or Gemini; without one, memory and knowledge recall match keywords only), a web search provider other than DuckDuckGo scraping (SearXNG, Brave or Tavily, set by the operator), where model prices and sizes come from (the table shipped with the release, unless the operator has it downloaded), whether anyone with a Google or GitHub account can become a member, the GitHub App, and whether the sandbox images are already on the host (Docker; Kubernetes pulls them on each node).

## General

The **Organization** card at the top renames the organization (administrators and owners; `PATCH /v1/organization`). The new name shows in the organization menu and to every member; the organization's id, and so every link, setting and integration, stays the same. Renaming is recorded in the audit log.

Organization name, how visible new sessions are by default (private to the creator, or shared with the organization), sign-in domains, steps per turn, and the defaults of members' personal settings (each one lockable).

## Members & teams

People can belong to several organizations and switch between them from the organization menu at the top of the sidebar. **Settings → Members & teams** has two tabs, *Members* and [*Teams*](#teams). In *Members*:

* **Roles**: `owner`, `admin`, `member` and `viewer`. A viewer can open what is shared with them but change nothing. Only an owner can add an owner, change an owner's role or reset an owner's password, and the last owner and the last administrator cannot be demoted. An organization without an owner, as a new installation is, lets any of its administrators name the first, themselves included: change your own role to `owner`. Do it soon after the installation, because from then on only owners decide who else is one; the audit log records who made whom an owner. A role change applies to the person's open sessions within 15 seconds. (`developer` and `readonly` from earlier versions are read as `member` and `viewer`.)
* **Invite people**: enter an e-mail address, a role (only an owner can invite an owner, once there is one) and a lifetime (7 days by default, 30 at most), then copy the link, which is shown once, and send it to the person: Majordome does not send e-mail. The link works once, only for that address. The person signs in with an account that has that address (with SSO, the first sign-in creates it), accepts, and the organization is added to theirs. Where [password accounts](/administer/sso#password-sign-in-no-identity-provider) are on, somebody without an account needs none: the link asks for their name and a password, and signs them in. Pending invitations are listed, and can be withdrawn, on the same page.
* **Capabilities**: what each role may do beyond its own work. Owners hold every capability.

| Capability | Default | What it allows |
| :--- | :--- | :--- |
| `create_personal_agents` | admin, member | Agents of their own (*Settings → Agents*, owner *Me*). |
| `bring_own_keys` | admin, member | Provider keys of their own (*Settings → My keys*). |
| `register_mcp` | admin, member | Personal remote MCP servers. |
| `publish_as_bot` | admin | Choosing to publish as the GitHub App. |
| `use_bypass_mode` | nobody | Sessions where nothing waits for approval. A request for bypass without it runs in *ask* mode. |
| `manage_spend_limits` | admin | Creating and changing spend limits. |

With SSO, members are created at first sign-in in the organization the sign-in maps to (see [SSO](/administer/sso)). Their role and teams can follow [the groups of your identity provider](/administer/groups-and-scim), which can also add and deactivate people itself; the list shows whom it manages. Someone who belongs to another organization joins this one too only when the provider or their mail domain names it; their role elsewhere never applies here.

### A forgotten password

With [password accounts](/administer/sso#password-sign-in-no-identity-provider), the key button on a member's row issues a temporary password, shown once, which they replace at their next sign-in.

### Removing a member

**Remove** on a member's row (administrators; for an owner, owners) ends their access at once:

* their sign-ins, on every device (within 15 seconds when Majordome runs on several servers), their API tokens and their [runners](/use/external-harnesses) stop working, and so do the guest API tokens they had made, which the result names, and their [provisioning tokens](/administer/groups-and-scim#provisioning-with-scim);
* their provider keys, connected GitHub and MCP accounts, chat accounts, team memberships and the agent access given to them by name are deleted, as are pending invitations to their address and the ones they made;
* their personal missions are paused, the turns and runs working for them stop, and their goals, waits and queued messages are cancelled. Nothing starts for them again.

Nobody removes themselves, and the last owner and the last administrator cannot be removed.

What they made is kept. **Former members**, below the list, shows it: administrators open their sessions, read their agents' instructions, and use **Transfer** to give all of it to a member. Transferred missions stay paused, with new webhook secrets, until the new owner switches them on, because they then run with that person's permissions. Keys and connected accounts are never transferred, and neither are their personal memories and the runs that used a caller's own credentials.

A removed person comes back only by an [invitation](#members-teams), with the role it gives. Signing in through the company's provider is not enough, and neither is another account with the same address: a new colleague who gets that address needs an invitation too. Someone [your identity provider deactivated](/administer/groups-and-scim) comes back when it activates them again. They still enter the other organizations they belong to. Remove them there too, revoke the public links they shared, and change what they may know of the organization's own secrets: shared webhook addresses, organization provider keys, the credentials of shared MCP servers. Majordome deletes its copy of their GitHub or provider tokens, but does not revoke them at the provider.

## Teams

A **team** is a group of the organization's members that owns things of its own: agents, skills, MCP servers and knowledge bases. Every such object has one **owner**, shown as a pill on its card:

| Owner | Who uses it | Who changes it |
| :--- | :--- | :--- |
| **You** (personal) | you | you (administrators may change or delete it, but never see it listed) |
| **A team** | the team's members | the team's administrators, and the organization's |
| **Organization** | every member (agents: per their *Access*) | organization administrators |

* **Creating teams.** Organization administrators create, rename and delete teams in **Settings → Members & teams → Teams**, and add the first members.
* **Running a team.** A team's **administrators** (team role *admin*) rename it, add members of the organization, make them administrators or members, remove them, and create and change everything the team owns, without being organization administrators. Anyone can leave a team. A *viewer* administers no team, whatever their team role.
* **Sessions.** On the sessions of the team's missions, its administrators have the rights an organization administrator has: they open them even when they are shared with nobody, write in them, share and delete them, and change their permission mode. A session that a person shared with the team stays that person's.
* **Moving.** The **Owner** field of an object's form moves it: from you to a team, from a team to the organization, and back. You need to manage the object where it is and where it goes (a team administrator moves their own agent into the team, an organization administrator moves a team's agent to the organization). The form says who will be able to use it after the move. Nobody but an administrator hands an object to another member.
* **Deleting a team** is refused while it still owns something: the message says what, so it can be moved or deleted first.
* **Agents.** A team's agent serves the team's members. Its *Access* section, managed by the team's administrators, can open it beyond the team: to every member, to named people, roles or teams, and to guests (a Slack bot's agent must allow guests). Whoever it serves, a team's agent brings the team's skills, MCP servers and knowledge bases with it: a guest in a public Slack thread or a member of another team gets them in that agent's turns, narrowed by the agent's own lists, and in no other agent's. An organization agent can also be granted to a team in its *Access* section. A team agent's credentials: the team's keys and members' keys shared with that agent, bound by the team's administrators; organization keys, bound by organization administrators only.
* **Keys.** With the **Showing** filter on a team, *Models & keys* holds the **team's provider keys** (its administrators add, rotate and remove them). In the turns of the team's agents, the team's key is used before the organization's (a member's own key still comes first when your organization prefers members' keys); everywhere else the team's keys are never used.
* **Defaults.** In **Members & teams → Teams**, a team's administrators set the team's own defaults for what members may choose themselves (permission mode, reasoning level, publishing identity, ...). They apply to the turns of the team's agents: a member's own choice still wins, and a setting the organization locked keeps the organization's value. Each value shows *From team X* when the team set it. The Slack policy is the organization's alone: it decides who reaches a bot before any agent, and so any team, is chosen. The exception is the **default agent**, the agent new sessions start with: a team's applies to its members who belong to no other team (a member of several teams follows the organization's), under their own choice.
* **Sandboxes.** With the **Showing** filter on a team, *Sandboxes* holds the team's own sandbox types (image, capabilities, variables and secrets, sizing). Only the team's members and agents can start one; a team's type is never the organization's default, takes no placement profile, and cannot ask for more CPU, memory or disk than the organization's sandbox settings.
* **Spend.** A turn of a team's agent counts against the **team's** limits as well as the organization's. Organization administrators set limits on a team (*Spend & usage*, subject *Team*); a team's administrators add limits of their own on the team or its agents, which can only tighten what the organization set, and see the organization's limits on their team without being able to change them.
* **In a session**, an agent sees the skills, MCP servers and knowledge bases of the organization, of the person's own teams, and their own. An organization administrator manages every team's objects but does not work with another team's in their own sessions.

Teams never span organizations: everything a team owns stays inside its organization. Team changes and moves are recorded in the [audit log](#audit).

## Models & credentials

**Organization credentials** are the provider keys the organization pays for, each with a label. An organization may hold several keys for one provider: one is the default, and a key marked **only for the agents I bind it to** is skipped for everything else, so an expensive key can back one task-specific agent. Keys are stored encrypted and shown only by a fingerprint; rotating a key keeps every agent bound to it. The deployment's own keys (`OPENROUTER_API_KEY` and the like) are listed as *Set by operator*; an organization key for the same provider replaces it for this organization.

Members with `bring_own_keys` add keys of their own. **Members' own keys** decides how they are used: `preferred` (theirs before the organization's), `fallback` (only for a provider the organization has no key for) or `off`. A member may share one of their keys with organization agents, so an administrator can bind it.

**Custom endpoints** (`api_base`). Only an organization administrator may point a key at an internal address (a private vLLM or Ollama). A member's or a team administrator's endpoint must be public: it is checked at every call, redirects are not followed, and its error messages are not shown (only the HTTP status, and whether the request was too large for the model). Changing or clearing an endpoint requires entering the key again (`api_key` in the same request). A team key saved before this rule with an internal address set by an organization administrator stops working until an administrator saves its `api_base` again (`PATCH /v1/teams/{team_id}/credentials/{id}`). Deployments that let members use internal addresses keep doing so with `MAJORDOME_WEB_FETCH_ALLOW_PRIVATE=true`.

**Model policy**: allowed and forbidden models (they apply to every choice, including fail-over and routing), the default model, fall-back models, *routing* (a fast model for titles, suggestions and memory; an economy mode; a compaction summary is always written by the session's model), and, under Advanced, provider preferences, how long Claude keeps a prompt cached (an hour suits sessions that often wait for CI or an answer), the working context size, and the data rules: which providers may receive your data, zero retention and region pinning. The data rules apply to every model call: subagents, titles, summaries, `/compact`, the Slack classifier, embeddings and external harness turns included (see [model data governance](/administer/security)). A fail-over model is called with its own provider's key and under the same rules; one that cannot satisfy them is skipped.

Spend is what the provider billed when it reports it (OpenRouter does, for every call), otherwise the model's published price; through OpenRouter the figures therefore match its activity page.

## Spend

**Spend limits** cap what is spent, by subject and period:

* subjects: the organization; a team (the turns of its agents); each member (or one member); an agent; an agent for each member (or for one); a Slack workspace;
* periods: per day, week or month (UTC), rolling 24 hours or 7 days, per session, per turn;
* modes: **block** refuses the next model call once the limit is reached, before anything is bought; **warn** tells the member in the session when the limit is nearly used (at its warning percentage).

A limit for one member replaces the *each member* limit; when that default is a **ceiling**, a limit for one member can only be lower. Calls on a member's own key count against no limit; calls on a key bound to an agent count against that agent's limits. A call is admitted while the limit is not reached, so a block limit can be passed by at most one call. Before each call the platform sets an estimate of its cost aside on every limit that applies (taken from the conversation's previous call, else the worst case) and corrects it when the call ends, so that parallel calls see each other and do not all pass at once. A limit you add, or whose period you change, starts from what was already spent in its current window.

When a limit stops a turn, the conversation shows which limit, how much was spent (and how much calls still running hold), when it resets, and that an administrator can raise it. The session header shows the tightest limit left ("$3.10 left today").

Below the limits, **this month's spend** groups the organization's spend by agent, credential, member or model (calls from before attribution existed are grouped as *unattributed*; the grouping by member and by credential is shown to owners and administrators only), and **turn and task limits** bound one turn's cost and automatic continuations.

### Pull request results

Under the spend, **Pull request results** says what the money produced: the pull requests the agent opened (in a conversation or a mission, or from the **Git** tab), how many were merged or closed without merging, the usual time to merge and the cost of a merged one, by mission, agent and team, over 30 days, 90 days or 12 months. **CSV** downloads one line for each pull request.

* **Where the ends come from.** Your forge's webhooks report them ([GitHub](/administer/github), [GitLab and Bitbucket](/administer/forges)). Without webhooks a pull request stays *still open* until someone looks at its branch in the **Git** tab.
* **What it costs.** The cost of a pull request is what its conversation cost, shared evenly when the conversation opened several. Conversations and mission runs that opened none are only in the spend above.
* **From when.** Pull requests are counted from the upgrade to the version that added this. What came before is unknown, and the page says since when it knows.
* **Whose.** Only organization administrators see it, and nobody is listed by name: members' own missions and agents are counted together, with the deleted ones.

## Agents

**Settings → Agents** lists every agent you can use, grouped by owner (yours, each team's, the organization's), and the organization's agents and the **subagent roles** they delegate to, in one editor: identity and prompt, model and credentials, tools and knowledge, sandbox type, access (organization agents) and limits. **Export** saves an agent as `.majordome/agents/<id>.md` (front matter and the prompt, never credentials); **Import** reads one back.

* **Model & credentials**: the model, one **Reasoning** level (the thinking budget follows from it), and the agent's own **credentials**: a call on a bound provider uses the bound key. With **strict**, a call on any other provider is refused instead of billed elsewhere. Administrators bind organization agents (organization keys, or members' keys their owners shared with that agent); a personal agent binds its owner's keys only. If a bound key is deleted or no longer shared, the agent's next call fails with "credential withdrawn". For an administrator, the agent's model list includes the models of keys restricted to agents. A binding applies to calls on its own provider: `openrouter/anthropic/…` is an OpenRouter call, so an Anthropic key bound to the agent stays unused (the editor says so) until the agent's model is an `anthropic/…` one.
* **Sandbox**: the sandbox type its sessions start in; the type holds the image, CPU and memory (see [Sandboxes](/administer/sandboxes)).
* **Access**: everyone (the default), or only some people and roles, and whether guests (Slack users who have not paired, guest API tokens) may use it. On a team's agent the default is the team's members; its administrators can add every member, named people, roles or teams, and guests. Administrators can always use every agent. Someone who loses access finishes the turn already running; their next one fails with a prompt to pick another agent, and their scheduled missions with that agent are paused. A Slack bot's agent must allow guests.
* **Default agent**: the agent new sessions start with when nobody picks one (the cockpit's new-session picker, a session created through the API without an agent, a Slack direct message to a bot without an agent of its own; a bot's or a channel's agent still wins). Organization administrators set the organization's in **Settings → Organization → Member defaults** (lock it to stop teams and members from changing it), a team's administrators set their team's in its defaults, and each member sets their own in *Preferences*. A member's own wins, then their team's when they belong to exactly one team, then the organization's. A personal agent cannot be an organization's or a team's default, and a default naming an agent a member can no longer use is skipped for them, never an error.
* **Limits**: steps per turn (at most the organization's), the default permission mode (shown *Locked by admin* when the organization locked it), and the agent's spend limits.

The built-in agents are **General**, **Backend**, **Reviewer** (read-only plus pull request tools, reviews a change), **Architect** (the frontier model, starts in plan mode) and **Security Auditor**. The built-in subagent roles are explorer, researcher, reviewer, qa_verifier, security_auditor and implementer.

A **subagent role** also sets: its **tier** when it names no model (*fast*: the organization's fast model; *default*: what routing gives subagents; *frontier*: the session's model), its **isolation** (the shared tree, a worktree of its own, or a sandbox of its own; roles that edit or run commands should not share the tree), a **spend cap** per run (3 USD by default; 0 for none) and an optional **time cap**, whether it **may ask the person** (otherwise its approvals and questions are refused and it reports instead), what it **starts with** (the repository's AGENTS.md, relevant memories, the agent's checklist, skills the agent names) and an optional **output schema** its report's data must follow. Its tool calls go through the session's approvals and limits, and its cost counts toward the turn's spend limit. When it reaches a limit it still reports what it found. A subagent can never delegate further. A repository may add its own roles in `.majordome/agents/<id>.md` (the same front matter as an export; never with a sandbox of its own or a right to ask); an organization role with the same id wins.

## Git & GitHub

The GitHub App installations, **Publish as** (`member`: pull requests opened with the member's linked account; `bot`: the GitHub App, which needs `publish_as_bot`; members may choose unless you lock it), **Commit signing** (`github`: GitHub signs commits made through its API; `member_gpg`: a member who imported a GPG key commits as themselves, signed with it, and everyone else gets `github`; `none`), the bot's name and e-mail (the deployment's `GIT_BOT_NAME` / `GIT_BOT_EMAIL` are their defaults), and the repositories the App acts on. See [GitHub](/administer/github).

## Security & data

* **Approval policy**: for each risk level, require a human, approve automatically, or deny. This sits on top of each session's permission mode.
* **Hooks**: commands run in the sandbox before or after a tool call (a failing pre-tool command blocks the call).
* **Data handling**: redact secrets from tool output and traces, and set retention windows for sessions, traces, memories, attachments, mission runs (90 days by default) and audit events. [What each one deletes](/administer/security).
* **Memory**: turn the agent's long-term memory on or off and limit what it may store.

## Sandboxes

See [Sandboxes](/administer/sandboxes).

## Audit

Approvals, tool calls, credential changes (model keys, forge tokens, API tokens, connected accounts), settings changes (each changed key with its old and new value), invitations, access changes and logins are recorded with the actor, the session and a short summary. So is every other change a person makes to what the organization holds: sessions deleted or shared, agents, roles, skills, knowledge bases, templates, repository setups, tool servers, missions and runs started or cancelled by hand, Slack bots and workspaces, teams, webhooks, sandbox types and spend limits. Such a record names who, what (its ids) and which fields were sent; it never holds a value, a token, a secret or a message. Read them in **Settings → Audit log**, or at `GET /v1/admin/audit`; retention is a governance setting.

The log can be narrowed by kind of event, by who did it, by session and by date, and each filter searches the whole log, not only the rows on screen (`event_type`, `actor`, `session_id`, `since` and `until` on the API). *Details* on a row shows the session and what the event is about. There is no export.

## Starter content

Every organization starts with six instruction skills members run with `/name` in the composer: `review-diff`, `write-tests`, `fix-ci-failure`, `write-pr-description`, `investigate-bug` and `upgrade-dependency`. Switch any off in *Skills* (or with `general.starter_skills`); a skill of your own with the same name replaces it. **New mission** offers [presets](/use/automation), such as a weekly dependency audit, that fill the form; no mission exists until someone saves one.

## Answer feedback

Members rate answers with a thumbs up or down and an optional comment, and see their ratings again when they reopen a conversation. **Export answer ratings** on the *Audit log* page (or `GET /v1/admin/feedback?since=<epoch>`) downloads the organization's ratings with the prompt and answer excerpts, newest first, to build evaluation sets.
