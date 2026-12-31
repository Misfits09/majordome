---
title: External harnesses
description: Let agents run through the official Claude Code or Codex program, choose where they run and who may pay, and what the platform enforces.
---

An agent can run its turns through the official **Claude Code** or **Codex** program instead of Majordome's own loop (see [Claude Code and Codex agents](/use/external-harnesses)). Both harnesses are available unless you block them; members' subscriptions are off until you allow them.

## Settings

**Settings → Models & keys → External harnesses** (`harness.*`, see the [settings reference](/administer/settings-reference)):

| Setting | Effect |
| --- | --- |
| **Blocked harnesses** (`blocked_kinds`) | `claude_code`, `codex`. Agents on a blocked harness are refused, and the agent editor greys it out. Empty by default: both are available. |
| **Allowed hosts** (`hosts`) | `sandbox` (the session's sandbox) and `runner` (a member's own machine). |
| **Allow members' subscriptions** (`allow_subscriptions`) | Members may connect their own Claude subscription and use it for their own requests. |
| **Organization keys pay for harness turns** (`org_keys`) | The organization's and teams' provider keys may pay for API-key agents. Otherwise only members' own keys do. |
| `max_concurrent_turns_per_member` | Harness turns one member runs at once (default 2). |
| **Allow runners without a container** (`runner_native_allowed`) | Runners may run jobs directly on the member's machine. |

The operator decides two things in the deployment's environment ([configuration](/install/configuration)):

* `MAJORDOME_HARNESS_SUBSCRIPTIONS_IN_SANDBOXES`: whether subscriptions may run in this deployment's sandboxes at all (off by default: then only on members' runners).
* `MAJORDOME_HARNESS_DISABLED_KINDS`: a kill switch per harness, whatever organizations chose.

## Subscriptions and the vendors' terms

Anthropic's terms let a person run the official Claude Code with their own subscription; they do not let a product offer Claude.ai sign-in to its users or route other people's requests through one person's plan. Majordome therefore:

* never offers a Claude or ChatGPT sign-in itself: a member pastes the token from `claude setup-token`, or uses their own login on a runner;
* uses a subscription only for its owner's own requests, never for another member, a service member (a mission of the organization) or a shared session;
* never puts anything between the program and the vendor: the program calls Anthropic or OpenAI directly;
* runs only the official, unmodified programs, at versions pinned with each release;
* records every harness turn in the audit log (`harness.turn`: who asked, which harness, where, paid how).

Each member accepts a notice that the use of their plan (personal or work) is their responsibility. OpenAI's documentation states that its app-server authentication is not permitted for hosted services, so a Codex subscription runs only on a member's runner; in sandboxes Codex uses API keys. Whether a deployment's use of consumer plans fits the vendors' terms is the operator's and the members' call.

## Credentials stay out of the agent's reach

A credential reaches the program on a file descriptor (Claude Code) or over its own standard input (Codex), never in an environment variable, an argument or a file. The commands the agent runs get environments scrubbed of credentials, and token shapes are redacted from every output. Claude Code's own scrub needs bubblewrap on Linux, which most container runtimes do not let a sandbox run (no user namespaces); where it cannot run, the supervisor turns that one layer off, and the credential still never enters an environment the commands inherit. On a runner, the member's token never reaches the platform.

## Models

Harness models obey the organization's **Model policy** (`models.allowed_models` and `forbidden_models`, under `anthropic/…` and `openai/…`) and its data rules: the program talks to its vendor itself, so a turn starts only when `provider_allowlist` admits that vendor and neither `zero_retention` nor `region` is required. A turn pins its alias to a model id, tells the program which models it may use, and checks the model the program reports on every step: one the organization does not allow stops the turn.

## Hooks and approvals

The organization's **hooks** and always-gated tools apply to the program's own tools too. When there are any, Claude Code is told to ask before every command, edit, read and search, in every permission mode; Codex asks before everything but its own read-only commands, and runs those, its web searches and every command in Plan mode (inside a read-only sandbox) without asking.

## Sandboxes and network

The programs come from one **harness tools image**, mounted read-only into the sandboxes of harness agents only; sandbox images, custom ones included, are unchanged. With an egress allowlist, a harness sandbox may also reach its vendor (`api.anthropic.com`, `claude.ai`, `statsig.anthropic.com` for Claude Code; `api.openai.com`, `chatgpt.com`, `auth.openai.com` for Codex).

A harness sandbox starts before the turn's first answer. The program then stays running between turns (`MAJORDOME_HARNESS_IDLE_SECONDS`), which keeps follow-ups quick. On Kubernetes, `K8S_WARMED_POOL_SIZE` keeps the sandbox image on some nodes, so a first start there does not wait for its download.

## Usage

Harness calls appear in the usage pages under their model, with the call role `harness`. Calls paid by a subscription cost nothing and count against no spend limit; their value at API prices is kept on each turn's trace.

API-key calls count against [spend limits](/administer/organization#spend) like any other model call: a turn is refused when a blocking limit has no room for its first step, and stopped at the step that reaches one. The program calls the provider itself, so the platform reserves each next step from the cost of the last one: a limit can be passed by about one step.
