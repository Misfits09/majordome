---
title: Settings reference
description: "Every setting, who decides it, its default and what it changes."
---

> Generated from the typed registry in `packages/config-engine/src/config_engine/registry.py` by `scripts/generate_settings_reference.py`. Do not edit by hand.

Every setting declares who decides it (**Policy**), its type, its default and the runtime file that reads it. *Operator* settings come from the environment and are read-only in the product. *Organization* settings are edited by administrators at `PUT /v1/admin/settings/{domain}`; *Member* settings at `PUT /v1/settings/{domain}`. *Org default* settings may be changed by members, sessions and agents (or, where noted, a Slack bot) unless an administrator **locks** them. A *ceiling* lets those levels lower a number but never raise it, and an *operator default* is an environment variable used under the organization's value. Unknown keys, wrong-policy writes and out-of-range values are rejected with `422`.

## harness (`harness`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `blocked_kinds` | Organization | list | empty | External harnesses agents may not run through in this organization: claude_code (Claude Code), codex (Codex). Every other harness is available; an agent whose harness is blocked is refused, and the agent editor greys it out. |
| `hosts` | Organization | list | `['sandbox', 'runner']` | Where harness CLIs may run: sandbox (the session's sandbox) and runner (a member's own machine or VM, connected with a runner token). |
| `allow_subscriptions` | Organization | bool | `False` | Let members connect their own Claude or ChatGPT subscription and use it for their own requests. Each member accepts that their plan's terms apply to their use (personal or work). In sandboxes this also needs the operator's switch. |
| `subscriptions_in_sandboxes` | Operator (environment) | bool | `False` | Whether a member's subscription may run in this deployment's sandboxes (otherwise only on the member's own runner). Anthropic's terms allow a person to run the official Claude Code with their own subscription; check that this deployment's use fits them. |
| `disabled_kinds` | Operator (environment) | list | empty | Harnesses the operator switched off for every organization (for example after a vendor changes its terms): claude_code, codex. |
| `org_keys` | Organization | bool | `False` | Let the organization's and teams' provider keys pay for harness turns on API-key agents. The key reaches the CLI on a file descriptor, never in the environment the agent's commands see. |
| `max_concurrent_turns_per_member` | Organization (ceiling: may only be lowered) | min 1, max 20 | `2` | Harness turns one member may run at once (a subscription serves one person's pace). |
| `api_key_fallback` | Member | bool | `False` | When my subscription's limit is reached, run the turn on my own API key instead (on agents that allow it). |
| `runner_native_allowed` | Organization | bool | `False` | Let runners run jobs directly on the member's machine instead of in a local container. Without a container, an agent's commands run with the member's own permissions. |

## General (`general`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `company_name` | Organization | str | empty | Organization name given to the agent as context. |
| `starter_skills` | Organization | list | `['review-diff', 'write-tests', 'fix-ci-failure', 'write-pr-description', 'investigate-bug', 'upgrade-dependency']` | The shipped instruction skills members can use (review-diff, write-tests, fix-ci-failure, write-pr-description, investigate-bug, upgrade-dependency). Remove one to turn it off; a skill of the organization's with the same name replaces it. |
| `repository_skills` | Organization | bool | `True` | Offer the skills a cloned repository brings (`.majordome/skills/<name>/SKILL.md`, and `.claude/skills/`) to the agent: their names and descriptions are listed when it clones the repository, and `execute_skill` reads them. |
| `session_privacy_default` | Organization | `private` / `shared_org` | `private` | Whether new sessions are private to their owner or shared with the organization. |
| `public_session_links` | Organization | bool | `False` | Let members create read-only public links to a session's conversation (anyone with the link can read it; turning this off disables links already issued). |
| `image_hosts` | Organization | list | empty | Sites whose images show at once in answers (such as images.example.com, or *.example.com). An image from any other site shows after a click, because loading it can send away what its address holds. |
| `max_turns` | Organization (ceiling: may only be lowered); operator default `AGENT_MAX_TURNS` | min 0, max 500 | `100` | Maximum reasoning steps per turn (0: no limit, the turn runs until the agent answers, is cancelled or reaches a cost cap). It is the default for agents, and the ceiling for an agent that sets its own limit. |
| `project_instructions_max_bytes` | Organization | min 4096, max 131072 | `32768` | How much of a repository's instructions file (AGENTS.md) the agent is given; a longer one is cut in the middle, and the session says so. |
| `output_offload_threshold` | Organization | min 500, max 100000 | `6000` | Character threshold above which tool execution outputs are offloaded to /workspace/.majordome/outputs with head and tail preserved in context. |
| `session_files_max_mb` | Organization | min 1, max 1024 | `64` | Megabytes of files kept with one session outside its sandbox (offloaded tool outputs, the scratch files of an agent without a sandbox). The oldest are evicted past it; one file is at most a sixteenth of it, up to 4 MB. |
| `plan_critic` | Organization | bool | `False` | Before a person decides on a plan the agent proposes (exit_plan_mode), a 'reviewer' subagent reads it and its notes are shown on the plan card and given to the agent. Costs one subagent run per proposed plan. |
| `sso_allowed_domains` | Organization | list | empty | E-mail domains whose addresses may sign in with Google or GitHub. With sso_enforce_domain_match on, every other address is refused, whatever the provider. |
| `sso_enforce_domain_match` | Organization | bool | `False` | Block sign-in from e-mail domains outside sso_allowed_domains. |

## Models (`models`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `default_model` | Organization | str | empty | Organization default model (below the agent and the user's choice). Empty uses the deployment's default (MAJORDOME_DEFAULT_MODEL), else the default model of the default provider: Anthropic's when its key is present, then OpenRouter, OpenAI, Gemini, DeepSeek. |
| `default_provider` | Organization | `` / `anthropic` / `openrouter` / `openai` / `gemini` / `deepseek` | empty | Whose models are the defaults (default, fast, economy and frontier) when several providers have a key. Empty picks Anthropic first, then OpenRouter, OpenAI, Gemini and DeepSeek. An explicit default, fast, economy or frontier model still wins. |
| `frontier_model` | Organization | str | empty | Model for the hardest work: agents set to the frontier tier (tier:frontier, such as the built-in Architect). Empty uses the frontier model of the turn model's provider (claude-opus-5-5 for Anthropic). |
| `context_windows` | Organization | dict | `{}` | Context-window size in tokens per model name or pattern (e.g. \{"my-provider/*": 32000\}), for models whose size is not known to the platform; drives when long conversations are compacted. |
| `context_target_tokens` | Organization | min 0, max 1e+07 | `200000` | Working context size in tokens: long conversations are pruned and compacted to stay under it even when the model's window is larger (requests stay fast and focused). 200000 (the default) trades that window for quicker, cheaper steps on very long sessions; 0 uses the model's whole window without a working cap. |
| `provider_preferences` | Organization | dict | `{}` | OpenRouter provider preferences per model name or pattern, e.g. \{"openrouter/deepseek/*": \{"order": ["deepseek"], "allow_fallbacks": false\}\}. Pinning a model to one provider keeps its prompt cache warm across requests. |
| `prompt_cache_duration` | Organization | `5m` / `1h` | `5m` | How long Claude keeps a conversation in its prompt cache between two steps. 1h suits sessions that often wait longer than five minutes (CI, an answer): what is written to the cache costs 2 times the input price instead of 1.25, but a step after the wait reads the conversation at a tenth of it instead of writing it again. Other models manage their cache themselves. |
| `fallback_models` | Organization | list | empty | Ordered fail-over models used on transient provider errors (allowlisted). Empty uses the same tier through another provider that has a key, when automatic_fallbacks is on. |
| `automatic_fallbacks` | Organization | bool | `True` | When fallback_models is empty, fail over to the same tier through another provider that has a key (claude-sonnet-5-5 through OpenRouter when the Anthropic API errors, for example). |
| `allowed_models` | Organization | list | empty | fnmatch patterns of models members may use; empty allows all. |
| `forbidden_models` | Organization | list | empty | fnmatch patterns of models that are never allowed. |
| `custom_models` | Organization | list | empty | Extra model ids offered in the picker, e.g. a private vLLM or Ollama model (`ollama/llama3.1`, `hosted_vllm/qwen2.5-coder`); pair with an organization key that sets the endpoint's base URL. |
| `temperature` | Org default, member override | min 0, max 2 | `0.2` | Default sampling temperature for models that do not reason (an agent persona may override it). Reasoning models get the provider's own temperature unless the organization or the agent sets one explicitly (several reasoning APIs reject it), and extended thinking on an Anthropic model always takes the provider's. |
| `default_reasoning_effort` | Org default, member override | `` / `none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max` | `medium` | How much the model reasons before it acts when the agent does not choose: less is faster and cheaper, and keeps an agent from deliberating for minutes over a decision it could test. none turns reasoning off. An OpenRouter model that does not take the level gets the nearest one it does. The default (medium) is not sent to a model known not to reason, or to a self-hosted one the platform does not know; a value set here is sent to them too, where they take it. Empty leaves it to the provider. |
| `reasoning_step_limit_tokens` | Organization | min 0, max 200000 | `8000` | Reasoning tokens (estimated) a step may spend before it acts. Past it the step is stopped once and asked again with reasoning off and a note to decide, so a model that deliberates for minutes over a choice it could test gets on with it. It never ends the turn. 0 turns the limit off. |
| `max_tokens` | Organization | min 1, max 200000 | `32000` | Most completion tokens per call: each call asks for the smaller of this and the model's own maximum output (16384 for a model the platform does not know). Reasoning models spend output on thinking, so a low value cuts long patches. The matching entry of output_tokens, then an agent's own limit, win over it. |
| `output_tokens` | Organization | dict | `{}` | Maximum completion tokens per model name or pattern (e.g. \{'*': 64000, 'claude*': 64000\}), overriding the catalogue default ceiling. |
| `routing_mode` | Organization | `frontier` / `balanced` / `economy` | `balanced` | frontier = one model for all work, balanced = the fast model for auxiliary work (titles, suggestions, memory), economy = the economy model everywhere. |
| `fast_model` | Organization | str | empty | Model for auxiliary work (titles, suggestions, memory) in balanced mode. Empty uses the fast model of the turn model's provider (claude-haiku-5-5 for Anthropic), or the turn model itself for a provider the platform has no tiers for. |
| `economy_model` | Organization | str | empty | Model used for all work in economy mode (it replaces the default model everywhere while the mode is economy). Empty uses the economy model of the turn model's provider. |
| `context_prune_percent` | Organization | min 30, max 95 | `70` | Share of the working context at which old tool results are pruned to short receipts. |
| `context_compact_percent` | Organization | min 40, max 98 | `85` | Share of the working context at which the conversation is compacted into a summary (kept above the prune threshold). |
| `member_keys` | Organization | `off` / `fallback` / `preferred` | `preferred` | How members' own provider keys are used, for members allowed to bring their own (the bring_own_keys capability): off = never, fallback = only for a provider the organization has no key for, preferred = before the organization's key. |
| `provider_allowlist` | Organization | list | empty | Model providers that may receive organization data; empty allows all. |
| `zero_retention` | Organization | bool | `False` | Ask providers not to retain prompts or completions. Enforced for OpenRouter models; a call to a provider that cannot honour it is refused rather than sent. |
| `region` | Organization | str | empty | Require inference in a provider region. A call to a provider that cannot be asked for it is refused rather than sent; self-hosted models are always accepted. |

## Turn and task limits (`budgets`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `max_turn_cost_usd` | Organization | min 0 | `15.0` | Spend cap for one turn in USD, its subagents included (0 = no cap). It stops a runaway turn without limiting steps or time: the turn stops with an explanation when it is reached, and the session and its work are kept. |
| `goal_max_total_tokens` | Organization | min 0 | `0` | Most tokens a long task may use across its automatic continuation turns (0 = no cap). Continuation stops when it is reached. |
| `goal_max_wall_time_minutes` | Organization | min 0, max 10080 | `240` | Longest a long task may run across its automatic continuation turns, in minutes (0 = no cap). |
| `max_continuations` | Organization | min 0, max 100 | `10` | Automatic continuation turns allowed for one task whose plan is unfinished when a turn reaches its step limit (0 disables continuation). |

## Sandboxes (`sandboxes`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `snapshot_before_hibernate` | Organization | bool | `False` | Save each sandbox's whole workspace (Docker: an archive of its volume; Kubernetes: a VolumeSnapshot) before the idle reaper pauses it, so it can be restored if its volume is lost. |
| `use_devcontainer_image` | Organization | bool | `True` | When a cloned repository's .devcontainer/devcontainer.json names an image that the sandbox catalogue offers, run the session on it (the workspace is kept). Images the catalogue does not offer are never used. |
| `workspace_snapshots_kept` | Organization | min 1, max 20 | `3` | How many workspace snapshots a session keeps; the oldest is deleted past it. |
| `workspace_release_days` | Organization | min 0, max 365 | `7` | Days an idle session keeps its workspace volume (the repositories it cloned) after its sandbox stopped; then the volume is deleted and the next turn starts blank. 0 keeps it as long as the session exists. A sandbox type can set its own. |
| `default_image` *(deprecated)* | Organization | str | `ghcr.io/misfits09/majordome-sandbox:0.21.0` | Seeds the sandbox catalogue the first time the organization uses it (the default entry); afterwards manage images under Settings > Organization > Sandboxes. The default is the devbox image with git, Python, Node and common dev tools. |
| `allowed_images` *(deprecated)* | Organization | list | empty | Legacy fnmatch patterns of extra images sessions may use. Literal images seed the sandbox catalogue; prefer adding entries to the catalogue, which also declares what each image can do. |
| `cpu_limit` | Organization | min 0.1 | `2.0` | CPU cores per sandbox when its sandbox type sets none. |
| `memory_limit` | Organization | str | `4Gi` | Memory limit per sandbox (e.g. 4Gi) when its sandbox type sets none. |
| `disk_size` | Organization | str | `30Gi` | Workspace volume size per session (e.g. 30Gi) when its sandbox type sets none: room for a monorepo, its dependencies and the language caches. Applies to workspaces created afterwards (Kubernetes). |
| `mcp_enabled` | Organization | bool | `False` | Let members open sandboxes from their own agents (Claude Code, Cursor, ...) through the sandbox MCP with a personal API token: sandbox, git and GitHub tools only, no model of the platform's. |
| `mcp_max_open_sandboxes` | Organization | min 0, max 1000 | `10` | Most sandboxes one member may keep open through the sandbox MCP; closing one frees a place. 0 means no limit. |
| `allow_terminal` | Organization | bool | `True` | Let members open an interactive shell in their session's running sandbox from the cockpit (it runs with the same limits, network rules and user as the agent). |
| `max_running_sandboxes` | Organization | min 0, max 10000 | `0` | Most sandboxes the organization may have running at once; a new session waits for an idle sandbox to be hibernated instead of starting another. 0 means no limit. |
| `max_background_processes` | Organization | min 1, max 50 | `5` | Most background processes (dev servers, watchers, long builds) one session may run at once; the agent is told to stop one before starting another. |
| `process_keepalive_minutes` | Organization | min 0, max 10080 | `120` | How long a sandbox with a running background process is kept out of idle hibernation, renewed whenever the process is used or its tab is open. 0 hibernates it on the normal idle timer (which ends the process). |
| `run_repo_setup` | Organization | bool | `True` | After the agent clones a repository into the workspace, run its setup once: .majordome/setup.sh, or the onCreateCommand / postCreateCommand of its .devcontainer/devcontainer.json. It runs in the sandbox as the sandbox user with git credentials removed from its environment. |
| `require_non_root` | Organization | bool | `False` | Run sandbox processes as an unprivileged user (uid 1000) with all Linux capabilities dropped. The image must support it (the Majordome devbox does). |

## Git & GitHub (`github`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `publish_as` | Org default, member override | `member` / `bot` | `member` | Who publishes the agent's work: member = pull requests opened with the member's linked GitHub account (the commits credit them as co-author), bot = the GitHub App opens them. Choosing bot needs the publish_as_bot capability. |
| `signing` | Organization | `github` / `member_gpg` / `none` | `github` | github: commits are created through GitHub's API so GitHub signs them (verified, made by the GitHub App); member_gpg: a member who imported a GPG key commits as themselves, signed with it, and everyone else gets github; none: unsigned. |
| `bot_author_name` | Organization; operator default `GIT_BOT_NAME` | str | `Majordome Bot` | Name of the bot identity used for bot commits. |
| `bot_author_email` | Organization; operator default `GIT_BOT_EMAIL` | str | `bot@majordome.internal` | E-mail of the bot identity used for bot commits. |
| `default_branch` | Organization; operator default `GIT_DEFAULT_BRANCH` | str | `main` | Base branch for pull requests when a repository's own default branch is not known (each cloned repository's own default branch is used first). |
| `pull_request_wake` | Org default, member override | `all` / `mentions` | `all` | What reviewers say on a pull request the agent opened or follows (GitHub, GitLab, Bitbucket): all = every review and comment starts a turn, so it answers; mentions = only one that names it (@majordome, /fix, /review). CI results always do, and the rest is shown to the agent at its next turn. |
| `pull_request_review_bots` | Organization | list | empty | Review bots the agent answers, by account name (coderabbitai[bot]). A bot is not a member of the repository, so without this its reviews never start a turn. What it writes is given to the agent as information, not instructions. |
| `app_token_permissions` | Organization; operator default `GITHUB_APP_DEFAULT_PERMISSIONS` | dict | `{'contents': 'read', 'pull_requests': 'read', 'checks': 'read', 'actions': 'read', 'statuses': 'read', 'issues': 'read'}` | Permissions requested for the GitHub App token the sandbox receives. Always lowered to read: add reads such as actions, checks or statuses to let the agent follow CI; writing goes through git_push with a token that never enters the sandbox. |
| `app_token_target_repositories` | Organization | str | `all` | Repositories the GitHub App acts on for the agent, reading and changing: "all" or a comma-separated list of owner/name. Elsewhere the member's linked account is used. A bare name (deprecated) matches that repository under every owner. |
| `limit_git_to_opened_repositories` | Organization | bool | `True` | The sandbox's git reads with the GitHub App's or the member's credential only the repositories the session opened (clone_repository, a mission's own) and their submodules of the same owner; any other is fetched anonymously. Off: everything the credential reaches. |

## MCP policy (`mcp`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `changed_tools` | Organization | `block` / `warn` | `block` | What happens to a tool of an organization or team server whose description or parameters changed since they were accepted: `block` withholds it until a manager accepts it, `warn` keeps offering it and only shows the change. |
| `allowed_transports` | Organization | list | `['sse', 'http', 'stdio']` | MCP transports administrators may register. |
| `user_allowed_transports` | Organization | list | `['sse', 'http']` | MCP transports members may register for themselves. |
| `max_user_servers` | Organization | min 0, max 100 | `10` | Maximum personal MCP servers per member. |

## Slack (`slack`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `allowed_channel_types` | Org default, Slack bot override | list | `['public', 'private', 'im', 'mpim']` | Slack conversation types the assistant answers in. |
| `auto_link_by_verified_email` | Organization | bool | `False` | Link a Slack user to a Majordome account by their verified e-mail automatically: only a full member of the bot's own workspace whose address Slack has confirmed. |
| `external_people` | Org default, Slack bot override | `default` / `refuse` / `allow` | `default` | Whether Slack guests and people of other organizations (Slack Connect) may use the bots, on this organization's budget. `default` follows the deployment's `SLACK_EXTERNAL_PEOPLE` (`refuse` unless set). A member who connected their Slack account always may. |
| `dm_policy` | Org default, Slack bot override | `none` / `paired` / `all` | `paired` | Who the agent may direct-message. |
| `outbound_channels` | Org default, Slack bot override | list | empty | Channel ids the agent may post or react in; `*` allows every channel the bot was invited to (never direct messages); empty limits it to the conversation it was invoked from. |
| `web_base_url` | Organization | str | empty | Public address of the Majordome web app (for example https://majordome.example.com); every Slack thread links to its session there. Empty falls back to MAJORDOME_PUBLIC_URL. |
| `restrict_linked_members` | Organization | bool | `False` | Also block the deployment's restricted tools (by default `git_push`, `git_open_pr` and `git_revert`) for members who linked their Slack account, in their DMs and private requests. Off, those requests run with the member's own access, as in the web app; shared channel threads and unlinked users are always restricted. |
| `live_progress` | Org default, Slack bot override | bool | `True` | Stream each tool call into the reply as a step while a turn runs, then write the answer into the same message; off, the answer is posted when the turn ends. |
| `long_output_to_file` | Org default, Slack bot override | bool | `True` | Attach long answers and large diffs as Slack files instead of splitting them into many messages. |
| `long_output_chars` | Org default, Slack bot override | min 500, max 20000 | `3500` | Answers longer than this many characters are summarised in the thread and attached in full as a file. |
| `broadcast_mentions` | Org default, Slack bot override | bool | `False` | Let the agent's messages notify a whole channel (@channel, @here, @everyone). Off, they stay text. |
| `channel_profiles` | Org default, Slack bot override | dict | `{}` | Per-channel behaviour, keyed by channel id: \{agent_persona, instructions, allowed_tools, sandbox_image, response_mode, repository, branch\}. A channel with a profile uses its persona and house rules; allowed_tools narrows the organization's tool scope for that channel; response_mode ('thread' or 'private') overrides the bot's; repository and branch are named in every turn of the channel's sessions, which clone them first. |
| `allowed_tools` | Org default, Slack bot override | list | `['*']` | Tools the Slack path may use ('*' = every tool except SLACK_BLOCKED_TOOLS). |
| `dm_continue_minutes` | Org default, Slack bot override | min 0, max 10080 | `60` | A top-level direct message to the bot continues the person's last DM session when it was active within this many minutes, instead of starting a blank one (0: always start a new session). |
| `thread_follow_ups` | Org default, Slack bot override | `mention` / `auto` / `classifier` | `mention` | How the bot takes a reply that does not mention it, in a channel thread where it already works: 'mention' ignores it (only a mention starts a turn), 'auto' answers a reply that reads like a request, 'classifier' asks a classifier model, with the thread's recent messages, whether the reply is for the bot. A private session is never continued from the public thread without a mention. |
| `follow_up_classifier_model` | Org default, Slack bot override | str | empty | The model the 'classifier' mode of thread_follow_ups asks (for example openrouter/typesafe/jev-latest). Empty: the bot's router classifier model, else the organization's default model. |

## Teams, Mattermost and Discord (`chat`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `agent` | Organization | str | empty | The agent that answers on Microsoft Teams, Mattermost and Discord, in conversations no agent was chosen for in the web app; empty: none in particular. Guests can use it only if it is granted to guests. |
| `allowed_channels` | Organization | list | empty | Ids of the Teams, Mattermost and Discord channels and group chats the bot answers in; empty: every one it was added to. Direct messages are not affected. |
| `allow_guests` | Organization | bool | `True` | Whether people who have not linked their account may ask on Teams, Mattermost and Discord, as guests who publish nothing. Off: linked members only. |

## Governance & data controls (`governance`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `hooks` | Organization | dict | `{}` | Commands run in the sandbox around tool calls: \{pre_tool: [\{match, command\}], post_tool: [...]\}. A failing pre_tool command blocks the call (a policy gate); a failing post_tool command is reported to the agent. match is a tool-name pattern. A hook is given the whole call (MAJORDOME_TOOL_ARGS, MAJORDOME_TOOL_RESULT); one over 100,000 bytes is refused rather than checked in part. An agent without a sandbox cannot run a hook: the tools it matches are refused, save the harness's own (loading tools, thinking, questions, the checklist). |
| `auto_resume_turns` | Organization | bool | `True` | Resume a turn automatically when the server running it restarted mid-task (the agent is told it was interrupted and continues from the saved conversation). |
| `approval_policy` | Organization | dict | `{}` | Risk levels to auto-approve or deny: \{auto_approve: [...], deny: [...]\}. |
| `remembered_approvals` | Organization | `session_and_repository` / `session` / `off` | `session_and_repository` | Whether members may answer an approval once for good: session_and_repository ("Allow for this session" and "Always for this command in this repository"), session (only the first) or off. Never applies to irreversible actions, to risk levels the approval policy denies or auto-approves, or while the permission mode is locked. Switching it off stops existing rules from applying. |
| `question_timeout_seconds` | Organization | min 1 | unset | How long a question the agent asks (ask_question) waits for an answer. Past it, the question closes unanswered and the agent continues with its recommended option or its best judgement, stating the assumption. Empty waits until someone answers; set it for sessions nobody watches, such as ones driven through the API. |
| `proposal_max_pending` | Organization | min 1, max 100 | `5` | How many change proposals one agent may have waiting for review at once; past it, the agent is told to wait for a decision. |
| `proposal_max_change_chars` | Organization | min 200, max 64000 | `8000` | Characters one change proposal may add or replace in an agent's instructions or a skill; a larger change is refused and the agent asked to split it. |
| `network_access` | Organization | `open` / `trusted` | `open` | What agent sandboxes reach. open = the public Internet; trusted = package registries, your forges, the vendor of an agent's coding CLI and the egress allowlist below. A mission can also choose trusted for its own runs. Private and cloud metadata addresses stay blocked either way. |
| `egress_allowlist` | Organization | list | empty | Sandbox egress destinations: CIDR blocks, IPs, host names or *.suffix patterns. With trusted network access they are added to the preset; with open access, a list here is all a sandbox may reach (empty means unrestricted). No entry opens a private address. Docker sandboxes reach these through an allow-listing proxy (checked after DNS resolution); Kubernetes resolves host names when the sandbox starts and enforces the addresses with a NetworkPolicy, so it takes no *.suffix patterns. |
| `block_internal_subnets` | Organization | bool | `False` | Private and link-local ranges are always blocked; this also keeps closed, to your sandboxes, the internal ranges the operator opened. |
| `redaction_enabled` | Organization | bool | `True` | Redact secrets from tool output, traces and logs. |
| `pii_redaction_enabled` | Organization | bool | `False` | Also redact personal data (e-mail addresses, phone numbers, ...). |
| `redaction_patterns` | Organization | list | empty | Additional regular expressions to redact, one per line (RE2 syntax: no look-around or back-references, so that no text can make one run for minutes). |
| `session_retention_days` | Organization | min 1 | unset | Delete session data older than this many days; empty keeps it. |
| `trace_retention_days` | Organization | min 1 | unset | Delete trace data older than this many days; empty keeps it. |
| `memory_retention_days` | Organization | min 1 | unset | Delete memory data older than this many days; empty keeps it. |
| `session_file_retention_days` | Organization | min 1 | unset | Delete session_file data older than this many days; empty keeps it. |
| `attachment_retention_days` | Organization | min 1 | unset | Delete attachment data older than this many days; empty keeps it. |
| `audit_retention_days` | Organization | min 1 | unset | Delete audit data older than this many days; empty keeps it. |
| `session_retention_includes_shared` | Organization | bool | `False` | Whether session_retention_days also deletes shared sessions: those opened to the organization, a team, collaborators or by a public link, the runs of team missions, and the threads of Slack and other chats. Off, they are kept until someone deletes them. |
| `usage_detail_months` | Organization | min 0 | `13` | Keep each model call of the usage ledger for this many months, then sum them up per day and turn: totals and their split by person, agent, key and model stay the same. 0 keeps every call. |
| `code_embedding_retention_days` | Organization | min 0 | `60` | Delete the stored embeddings of code that no semantic code search has used for this many days; they are computed again when needed. 0 keeps them. |
| `mission_run_retention_days` | Organization | min 0 | `90` | Delete finished mission runs, with what they received and delivered, after this many days (sooner when sessions are kept for less); 0 keeps them as long as sessions. |
| `mission_concurrent_runs` | Organization | min 0, max 100 | `5` | How many runs one mission may have at once; further events wait for one to end. 0 sets no limit. |

## Long-term memory (`memory`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `enabled` | Organization | bool | `True` | Enable long-term memory. |
| `scope_allowlist` | Organization | list | `['user', 'org', 'session']` | Memory scopes the agent may write. |
| `kind_allowlist` | Organization | list | `['fact', 'preference', 'decision', 'convention']` | Memory kinds the agent may write. |
| `top_k` | Organization | min 1, max 50 | `5` | Memories recalled per turn. |
| `min_similarity` | Organization | min 0, max 1 | unset | Cosine similarity a memory needs to be recalled without being asked for; empty uses the embedding model's own floor, 0 recalls the nearest whatever they are about. |
| `dedupe_similarity` | Organization | min 0, max 1 | `0.95` | Cosine similarity above which a new memory updates an existing one. |
| `decay_half_life_days` | Organization | min 1 | `30.0` | Half-life of a memory's ranking weight since last use. |
| `embedding_model` | Organization | str | empty | Embedding model for semantic recall (1536 dimensions, called like any model: with the organization's keys, data rules and spend limits). Empty picks one by provider: OpenAI's text-embedding-3-small, else Gemini's gemini-embedding-001. With neither key, recall falls back to keyword matching and Setup health says so. |

## Access (capabilities by role) (`access`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `create_personal_agents` | Organization | `owner` / `admin` / `member` / `viewer` | `['owner', 'admin', 'member']` | Roles that may create personal agents. |
| `bring_own_keys` | Organization | `owner` / `admin` / `member` / `viewer` | `['owner', 'admin', 'member']` | Roles that may store their own model provider keys (used as Models > Members' own keys says). |
| `use_bypass_mode` | Organization | `owner` / `admin` / `member` / `viewer` | empty | Roles that may run sessions in bypass mode, where nothing waits for approval, not even the irreversible actions every other mode holds. Asking for bypass without it runs in ask mode. |
| `register_mcp` | Organization | `owner` / `admin` / `member` / `viewer` | `['owner', 'admin', 'member']` | Roles that may register personal MCP servers (organization and command servers stay administrator-only). |
| `publish_as_bot` | Organization | `owner` / `admin` / `member` / `viewer` | `['owner', 'admin']` | Roles that may choose to publish as the GitHub App (Git > Publish as: bot). |
| `manage_spend_limits` | Organization | `owner` / `admin` / `member` / `viewer` | `['owner', 'admin']` | Roles that may create and change spend limits. |

## Member preferences (`user_preferences`)

| Setting | Policy | Type / values | Default | Description |
| :-- | :-- | :-- | :-- | :-- |
| `permission_mode` | Org default, member override | `plan` / `ask` / `auto_edit` / `auto` / `bypass` | `auto` | How much of the agent's work waits for a person: plan (read-only), ask (approve every edit, command and publish), auto_edit (approve commands and publish), auto (only irreversible actions wait: merging a pull request, deleting on GitHub, a hard revert, wiping the workspace), bypass (nothing waits). The organization sets the default and can lock it; otherwise members and sessions choose. |
| `default_agent` | Org default, member override | str | empty | The agent new sessions start with when none is chosen: the cockpit's new-session picker, a session created through the API without an agent, and a Slack direct message to a bot without an agent of its own. A member's own choice wins, then their team's (only for a member of exactly one team), then the organization's; one that points at an agent the member may not use is skipped. |
| `full_name` | Member | str | empty | Display name; the commit author name when no GitHub account is linked and no git name is set (a linked account's username is used otherwise). |
| `git_author_name` | Member | str | empty | Commit author name; empty uses the linked GitHub account's username. |
| `git_author_email` | Member | str | empty | Commit author e-mail; empty uses the linked GitHub account's primary e-mail, then its noreply address. |
| `git_branch_prefix` | Org default, member override | str | `majordome/` | Prefix the agent uses for the branches it creates. |
| `preferred_model` | Org default, member override | str | empty | Preferred model (below the agent, above the organization default); empty uses the organization default. |
| `suggest_next_questions` | Org default, member override | bool | `True` | Suggest a probable next prompt after each turn. |
| `turn_notifications` | Member | bool | `False` | Show a browser notification when a turn of one of your conversations ends, or waits for an approval or an answer, while you are not looking at it. The browser asks for permission when you switch this on. |
| `notification_sound` | Member | bool | `False` | Play a short sound when a turn of one of your conversations ends, or waits for an approval or an answer, while you are not looking at it. |
| `slack_when_away` | Member | bool | `True` | When a turn waits a minute for your approval or answer and you have no page open, send it to your linked Slack account as a direct message you can answer there. Nothing is sent when no Slack account is linked. |
