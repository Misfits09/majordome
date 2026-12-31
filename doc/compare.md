---
title: How it compares
description: Majordome next to other open-source agent platforms (OpenHands, Open-Inspect, Robin, Centaur, Cyrus, Coder) and to Claude Code, Codex, Grok Build, Copilot and Devin.
---

There are many coding agents, and several are very good. This page is here to help you choose, so it says where each one is the better pick, Majordome included.

> **Read this first.** These products change monthly. Every other product was checked against its own maker's pages in **December 2026** (the last column of the main tables), and the pages are listed under [Sources](#sources). *Not stated* means we did not find it on those pages, not that it does not exist. [Tell us](https://github.com/Misfits09/majordome/issues) what is wrong or out of date.

## Choose by what matters most

| If you mostly want... | Look first at |
| :--- | :--- |
| An agent **in your editor or terminal**, for yourself | Claude Code, Codex, OpenCode, Grok Build, GitHub Copilot |
| A **managed** agent, with nothing to operate | Devin, Claude Code on the web, Codex cloud, GitHub Copilot's cloud agent |
| Background agents on **Cloudflare and a hosted sandbox provider**, with no cluster to run | Open-Inspect |
| An agent built on **LangChain's stack**, to fork and make your own | Robin (formerly Open SWE) |
| A **Slack-first** agent on Kubernetes, with any command-line harness | Centaur |
| An agent you **assign Linear issues to** | Cyrus |
| **Development environments for people** as well as agents, with a vendor behind them | Coder |
| One self-hosted platform **for many teams, or several organizations**, where sign-in, teams, roles, spend limits, audit, Slack, missions and Claude Code or Codex all come in **one open-source edition**, on Docker or your own Kubernetes | **Majordome** |

## Open-source platforms you can host

These are the closest to Majordome.

| | License, and what is paid | Where agents run | What can run a turn | Team administration | Checked |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Majordome** | GPL-3.0. Nothing is paid | A container per conversation on your Docker host, or a pod on your Kubernetes cluster | Its own loop, Claude Code, Codex | SSO, roles, teams, spend limits, audit log ([tenancy](#one-installation-many-teams)) | This version |
| **OpenHands** | Open-source local and VM editions; Cloud and Enterprise are commercial | Your machine, a container or a VM, shared by conversations by default; optionally a Docker container for each. A sandbox for each in Cloud and Enterprise | Its own agent, Claude Code, Codex, Gemini CLI, Pi, OpenCode, or any ACP agent | Roles and multi-user organizations in Cloud and Enterprise; SAML, budgets and central audit logs in Enterprise | December 2026 |
| **Open-Inspect** | MIT. No paid tier stated | Control plane on Cloudflare; sandboxes on Modal, Daytona, E2B and others | OpenCode, Claude Agent SDK | Workspace roles. Designed for a single tenant | December 2026 |
| **Robin** (formerly Open SWE) | MIT for its own code. As it is, it needs LangChain's Managed Deep Agents | LangSmith sandboxes by default; other providers can be configured | Its own agent, on Deep Agents | Not stated | December 2026 |
| **Centaur** | Apache-2.0 or MIT, as you choose. No paid tier stated | A Kubernetes sandbox per conversation | Amp, Codex, Claude Code, or your own command-line harness | Not stated | December 2026 |
| **Cyrus** | Apache-2.0, self-hosted for free; Pro and Team plans | A Git worktree per issue, on the machine you deploy it to | Claude Code, Codex, Cursor, Gemini, OpenCode | Not stated | December 2026 |
| **Coder Agents** | AGPL-3.0 core; Premium and AI Premium plans. Up to 5 active agents without AI Premium | Coder workspaces on your infrastructure | Its own agent; Claude Code or Codex for part of a task, as an experiment. [Agent Relay](https://coder.com/docs/agent-relay) (Premium) runs the tools of Claude Code's and Grok Build's cloud sessions in your workspaces | SSO and basic roles are free; audit log, groups and custom roles are Premium | December 2026 |

| | Chat | Code hosting | Starts on its own |
| :--- | :--- | :--- | :--- |
| **Majordome** | Slack; Microsoft Teams, Mattermost, Discord | GitHub; GitLab, including your own; Bitbucket Cloud | Schedules, GitHub, GitLab, Bitbucket, Jira and Linear events, signed webhooks |
| **OpenHands** | Slack | GitHub, GitLab; Bitbucket in Cloud; Bitbucket Data Center and Azure DevOps in Enterprise | Schedules and polling; events except in the local edition |
| **Open-Inspect** | Slack, Linear | GitHub, GitLab | Schedules, Sentry alerts, GitHub workflow runs, webhooks |
| **Robin** | Slack, Linear | GitHub | Schedules; opted-in pull requests |
| **Centaur** | Slack; optional Microsoft Teams | Not stated | Schedules and durable workflows |
| **Cyrus** | Linear, Slack, Zulip | GitHub, GitLab | Issues assigned to it |
| **Coder Agents** | Not stated | GitHub; others not stated | Through its API |

### One installation, many teams

This is where the open-source platforms differ most, and where Majordome puts the most work.

| | Several organizations, isolated, in one installation | Teams with things of their own |
| :--- | :--- | :--- |
| **Majordome** | Yes: separate members, keys, models, sandboxes, policies and audit log, kept apart by PostgreSQL row-level security | Yes: agents, skills, MCP servers, knowledge bases, provider keys, sandbox types and spend limits, run by the team's own administrators |
| **OpenHands** | Multi-user organizations in Cloud and Enterprise | Not stated |
| **Open-Inspect** | No: "designed for single-tenant deployment only" | Teams add access controls inside that tenant |
| **Coder** | Multi-organization access control is Premium | Groups are Premium |
| **Robin, Centaur, Cyrus** | Not stated | Not stated |

If one small team shares everything, you will not need this. It matters when a platform group runs agents for a whole company or for several clients, and does not want one installation each. Two limits: [Teams, Mattermost and Discord](/use/teams-and-mattermost) serve one organization per installation, and organizations share the cluster their sandboxes run on, so give tenants who do not trust each other a [stronger sandbox boundary](/administer/sandboxes#runtime-of-a-sandbox-type).

### One by one

**OpenHands.** An established project, with a hosted edition and commercial support next to the open-source one. Its open-source edition runs the widest choice of agents on this page, and suits one person or a group sharing one server. Choose it for that, or if you want a vendor you can call, SAML, Bitbucket Data Center or Azure DevOps. Majordome differs by including multi-user organizations, roles, budgets, an audit log and a sandbox for every conversation (an option there) in its only edition.

**Open-Inspect.** Widely used, with a web client, automations and a choice of sandbox providers. Choose it if you are happy on Cloudflare and would rather not run a cluster. Majordome differs by depending on no cloud service (it needs PostgreSQL and a container host) and by isolating several organizations in one installation.

**Robin.** LangChain's agent, called Open SWE until recently: it reviews pull requests, watches their CI and answers feedback. Choose it if you already use LangSmith, or want a codebase to fork. Its README warns of breaking changes and says outside contributions are not accepted for now.

**Centaur.** The closest in shape: conversations in Slack, sandboxes on Kubernetes, and the harness of your choice. Choose it if Slack is the only interface you need, or if you use Amp. Majordome differs by adding a web cockpit, Docker as a lighter way to run, and team administration.

**Cyrus.** Takes an issue assigned to it in Linear and works through it with the harness you prefer. Choose it if Linear is where your work lives. Majordome differs by giving each conversation an isolated sandbox instead of a worktree.

**Coder.** Self-hosted development environments, with agents added to them. Choose it if people need those environments too, and you want a company behind it.

## Vendors' agents

| | Where your code runs | License | Slack | Models | Team administration | Checked |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Majordome** | Your Docker host or Kubernetes cluster | GPL-3.0 | Yes | Any provider with your keys, or self-hosted | Included | This version |
| **Claude Code** | Your machine; Anthropic's cloud; or your own runners (public beta, Team and Enterprise plans) | Proprietary | Yes, as Claude Tag, on Team and Enterprise plans | Claude | Paid team plans | December 2026 |
| **Codex** | Your machine; cloud tasks on OpenAI | Open-source CLI (Apache-2.0); proprietary cloud | Yes, and Microsoft Teams, once an administrator sets up cloud delegation and shares an environment | OpenAI | Workspace administrators decide who may use it | December 2026 |
| **OpenCode** | Your machine, or a server that clients connect to | MIT | Not stated | Many providers, and your own endpoints | Not stated | December 2026 |
| **Grok Build** (formerly Cursor) | Your machine; cloud agents, which can use machines in your network | Proprietary | Yes | Several vendors | Team plans | December 2026 |
| **GitHub Copilot cloud agent** | GitHub's cloud sandbox; GitHub Actions, including your own runners; or an environment you connect | Proprietary | Yes; also Teams, Linear, Jira and Azure Boards | Copilot's models | Through your GitHub organization | December 2026 |
| **Devin** | Cognition's cloud, or one it hosts for you alone; your own machines with Outposts | Proprietary | Yes | Managed by Cognition | Organizations, custom roles, SSO and SCIM on Enterprise | December 2026 |

**Claude Code, Codex and OpenCode.** The best choice for one person working close to their code. You do not have to pick between Claude Code or Codex and Majordome: an agent here can [run on either](/use/external-harnesses), and Claude Code or any MCP client can [borrow its sandboxes](/use/sandbox-mcp).

**Self-hosted execution.** Claude Code, Grok Build and Devin (with Outposts) can run tools and keep checkouts on your machines, and Copilot can on your own GitHub Actions runners. The rest stays with the vendor: for Claude Code, Anthropic runs the orchestration and stores the transcript; for Grok Build and Devin, inference and planning happen in their cloud. If keeping code on your network is enough, that is far less to operate than Majordome. If the conversations, the orchestration and the choice of model must be yours too, it is not enough.

**GitHub Copilot's cloud agent.** Nothing to install if all your work is on GitHub: assign it an issue, and comment on its pull request to have it continue.

**Devin.** A managed product with a support contract, for teams that want to operate nothing.

## Where Majordome is behind

* **It is young.** It is at 0.x, with a smaller community than most projects on this page.
* **You operate it.** There is no hosted edition and no support contract.
* **GitLab and Bitbucket are younger than GitHub.** They cover pull requests, reviews, CI and missions, but commits are not signed by the forge, and code search, releases and skill sources are GitHub only ([what works where](/administer/forges#what-works-where)). Each was tried against the real service, and simulated ones guard them on every change, but few teams use them yet.
* **Azure DevOps, Bitbucket Data Center, Gitea and Forgejo are not supported.**
* **Microsoft Teams, Mattermost and Discord are simpler than Slack.** Approvals are typed, files are not read, and they serve one organization per installation. Google Chat is not supported.
* **Single sign-on is OpenID Connect.** SAML is not supported: put an identity provider that speaks both in between.
* **You are told only where you are.** An approval or a question reaches you on an open page or in Slack. There is no phone application and no push notification to a closed browser.
* **No editor plugin and no code completion.** Majordome is not trying to be either. Many teams will use a personal agent for flow and Majordome for the work they hand over.

## Sources

Read in December 2026:

* OpenHands: [Enterprise vs open source](https://docs.openhands.dev/enterprise/enterprise-vs-oss), [Enterprise](https://docs.openhands.dev/enterprise), [agents it can run](https://docs.openhands.dev/openhands/usage/agent-canvas/acp-agents), [a container for each conversation](https://docs.openhands.dev/openhands/usage/agent-canvas/backend-setup/docker-execution.md), [index of its documentation](https://docs.openhands.dev/llms.txt)
* Open-Inspect: [repository](https://github.com/ColeMurray/background-agents)
* Robin: [repository](https://github.com/langchain-ai/open-swe)
* Centaur: [repository](https://github.com/paradigmxyz/centaur), [license](https://github.com/paradigmxyz/centaur/blob/main/LICENSE), [site](https://centaur.run/)
* Cyrus: [repository](https://github.com/cyrusagents/cyrus)
* Coder: [repository](https://github.com/coder/coder), [Coder Agents](https://coder.com/docs/ai-coder/agents), [ACP subagents](https://coder.com/docs/coder-agents/acp-subagents), [Agent Relay](https://coder.com/docs/agent-relay), [pricing](https://coder.com/pricing)
* Claude Code: [on the web](https://code.claude.com/docs/en/claude-code-on-the-web), [self-hosted environments](https://code.claude.com/docs/en/self-hosted-environments), [Claude Tag](https://claude.com/docs/claude-tag/overview), [license](https://github.com/anthropics/claude-code/blob/main/LICENSE.md)
* Grok Build: [Cursor is now Grok Build](https://grok.com/news/cursor-is-now-grok-build), [self-hosted cloud agents](https://cursor.com/blog/self-hosted-cloud-agents), [self-hosted machines](https://cursor.com/blog/self-hosted-machines)
* Codex: [repository and license](https://github.com/openai/codex), [ChatGPT in Slack and Microsoft Teams](https://learn.chatgpt.com/docs/enterprise/chatgpt-slack-and-teams)
* OpenCode: [repository and license](https://github.com/anomalyco/opencode), [providers](https://opencode.ai/docs/providers/), [server](https://opencode.ai/docs/server/)
* GitHub Copilot: [cloud agent](https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent), [integrations](https://docs.github.com/en/copilot/concepts/tools/about-copilot-integrations)
* Devin: [Outposts](https://docs.devin.ai/cloud/outposts/overview.md), [enterprise deployment](https://docs.devin.ai/enterprise/deployment/overview.md), [Slack](https://docs.devin.ai/integrations/slack), [index of its documentation](https://docs.devin.ai/llms.txt)
