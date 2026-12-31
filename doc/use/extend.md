---
title: Skills, tools, knowledge and agents
description: Teach the agent your conventions and connect it to your systems.
---

Everything here lives under **Settings → Build**. Each item has an **owner**: you (only you use it), one of your teams (its members use it; its administrators change it) or the organization (administrators change it). The **Owner** field of a form chooses it and moves an existing item; see [Teams](/administer/organization#teams).

## Skills

A skill is a named instruction you invoke with a slash: type `/review src/` and the composer offers your skills; the agent receives the skill's text with your arguments filled in (`$ARGUMENTS`). A skill can also be a short Python function the agent runs in its sandbox. You can upload a `SKILL.md`, or a skill's whole folder as a `.zip` or `.skill` archive (the format Claude and Codex share), or [connect a repository of skills](/use/skill-sources) and import from it: those skills then follow the repository, and a change to one becomes a pull request.

The agent sees the name and summary of every skill it may use and loads one with `execute_skill` when a task matches, so write a clear `description` that says when the skill applies (past the thirtieth, it finds them with `search_tools`). What the agent says the skill is for fills `$ARGUMENTS`, as after a slash. An instruction skill, once loaded, stays in effect for the whole session: its instructions arrive in the conversation at the moment the agent loads it, and stay there on every later turn. They are never trimmed when a long session prunes older tool results or saved to a file like a long tool output, and a compaction of the history carries them over whole, so they are not lost; loading the skill again does not repeat it. A skill gives the agent at most its first 20,000 characters: split a longer one into skills that each fit. Edit a skill and the next turn tells the agent it changed, so it loads the new text before relying on it. A code skill still returns its output as a result. A persona that lists skills only sees those.

**Two skills of one name.** An owner (you, a team, the organization) has one skill per name. Across owners, a name means **your own skill first, then your team's (the agent's team before your others), then the organization's**, among the skills the agent may use. The editor says when a skill hides another or is hidden. Starter skills come last. Saving a name you already use updates that skill; renaming onto it is refused. (Skills that shared a name before this rule were renamed with the end of their identifier; nothing was deleted.)


**Skills a repository brings.** When the agent clones a repository that has skills in `.majordome/skills/<name>/SKILL.md` (or `.claude/skills/<name>/SKILL.md`, the same format), it is told their names and one-line descriptions (the `description` of the file's front matter, else its first line; 20 skills at most) and reads one with `execute_skill` when its task comes up, from the repository as it is at that moment. Your organization can turn this off (`general.repository_skills`).

Six **starter skills** come with the platform (`/review-diff`, `/write-tests`, `/fix-ci-failure`, `/write-pr-description`, `/investigate-bug`, `/upgrade-dependency`) unless your organization turned them off; a skill of your own with the same name replaces one.

### Supporting files

**Settings → Skills** lists the skills you may use beside an editor: yours, each of your teams' and the organization's, grouped by owner, each with its description, its source and how many files it carries. **Search** matches names and descriptions; a switched-off skill sits at the end of its group, smaller. When the **Showing** filter narrows the list to one owner, a notice says how many skills it hides, and **Show everything** brings them back. The starter skills are folded away under *Starter skills shipped with the platform*. Agents, MCP servers and knowledge bases are listed the same way on their pages.

**New skill** opens the editor in *Write or upload*: write the instructions, or upload a `SKILL.md`, `.zip` or `.skill` and the form fills in for you to review; nothing is saved until you press **Save skill**. An archive holds one skill: the outermost `SKILL.md` and the files beside and below it (`scripts/`, `references/`, `assets/`). The editor lists what it left out and why: a file outside the skill's folder, one that is not UTF-8 text (an image, say), one over 1 MB; an archive with several skills at the same depth is refused, and so is one that expands past twice what a skill may hold.

A skill you write carries files next to its instructions: a script it runs, a reference it reads. **Add file** takes a path and its text; **Upload text files** reads files from your computer (each name becomes its path, and a file starting with `#!` is marked executable). Tick **executable** for a script the agent runs. One save writes the instructions and the files together; two people saving at once never mix their files.

When the agent loads the skill, the platform writes the files under `/workspace/.majordome/skills/<name>/` in the session's sandbox, keeps an executable file executable, and opens the instructions with a note naming that folder, so the note survives even when a long skill is cut at 20,000 characters: the paths the instructions give (`scripts/run.sh`) resolve there. The folder is the skill's name with anything but letters, digits, `-` and `_` replaced by `-`. Loading the skill again wipes that folder before writing, so the folder always matches the skill; keep nothing of your own in it. An agent without a sandbox gets the instructions and the note, without the files.

**Limits.** A file holds at most 1 MB of UTF-8 text, a skill at most 50 files and 5 MB in all. A path is relative to the skill's folder: it cannot start with `/`, leave the folder (`../`), or be `SKILL.md`, which holds the instructions. A change to any file marks the skill edited, as a change to its instructions does, so the agent loads it again. In a `SKILL.md`'s front matter, `name` and `description` are plain text, YAML anchors and aliases (`&x`, `*x`) are not accepted, and a description is cut at 4,000 characters.

**A skill from a repository** shows its files read-only: they come from the repository, and a change goes through a pull request. A binary file needs a repository too ([skill sources](/use/skill-sources)): the cockpit carries text only.

## MCP servers

Connect tools from other systems through the [Model Context Protocol](https://modelcontextprotocol.io): an issue tracker, a database, an internal API. Add a server in four steps (*Preset*, *Connection*, *Authentication*, *Tools*), remote over HTTP/SSE or a command run on the MCP runner,, give it credentials (stored encrypted, never shown again) and its tools join the agent's. An organization connector can require each member to authorize their own account. Descriptions you add under *guidance* tell the agent when to use a tool.

**Servers that sign you in (OAuth).** Paste the server's URL: when you leave the field, Majordome asks the server how it signs people in, switches the form to OAuth and tells you whether there is anything to set up (usually nothing). For an organization server, choose who signs in: *each member with their own account*, or *one shared account* that you sign in now. **Add & sign in** saves the server and opens the provider's login in a new tab; when you approve, the tab closes, Majordome lists the server's tools with your account and the settings page shows that you are signed in (or, if the server did not answer with its tools, that you are signed in and why they could not be listed: *Probe* tries again with your account). Behind it, Majordome reads the server's OAuth metadata, registers itself with the provider (or, where the provider supports it, identifies itself by the public URL of its client metadata), and requests a token for that server only. Only a provider that allows neither needs an OAuth app created by hand: the form says so and shows the callback URL to give it, under *Advanced*. A server's sign-in answers are limited to 256 KB and 20 seconds, its MCP messages to 8 MB, and it must not compress them.

**Staying signed in.** Tokens are refreshed before they expire, and once more if the server refuses one, including in the middle of a turn; an account is renewed by one request at a time, so turns running together do not disconnect it. A provider that gives no expiry is used until it refuses the token. When the account no longer works (revoked, expired without a refresh token) the card shows *sign-in required*, and the agent tells you which server needs signing in, with a link, instead of working without it. Signing in again replaces the account.

**Who answers a sign-in, and revocation.** A sign-in is refused when the authorization server names another issuer than the one the MCP server points to, or when its answer comes from another one; if that is expected, enter the client ID and endpoints by hand. When a server is removed, or its account replaced or disconnected, Majordome asks the provider to revoke the old tokens, if the provider publishes an address for it. This does not cover accounts set up before this version or with endpoints typed by hand, and a replaced Google account is not revoked (Google would revoke the new one with it): remove the access in the provider's own settings in those cases.

**Common servers.** In the registration dialog, *Start from a common server* fills in the name, address, authentication type and a link to the vendor's setup guide for about twenty popular servers (GitHub, Linear, Notion, Atlassian, Slack, Sentry, Stripe, Supabase, PostgreSQL, Brave Search and more). It only prefills the form: you register the server the usual way. For servers that use OAuth there is nothing to fill in: Majordome discovers the provider's endpoints and registers itself, then you sign in. Only if a provider does not allow that, create an OAuth app there (the dialog shows the callback URL under *Advanced*) and enter its client ID and secret.

**Editing a server.** Every server has a pencil on its card: administrators edit organization servers, and you edit your own. The form opens with what is stored; secrets (an API key, an OAuth client secret, a secret header) are never shown, so leave one alone to keep it or type to replace it. The transport cannot change; the owner can (a move). If you point a remote server at another address or another OAuth client, the connected account is disconnected (members must connect again) and its secrets must be typed again, so a credential is never sent to a host that did not receive it from you. *Test* uses the stored secrets too. Moving a server to more people (from yourself to a team or the organization, or to another team) disconnects the account it is signed in with, unless you tick **Keep the signed-in account**, after which everyone who can use the server acts as that account. Stored API keys and secret values move with the server. The move dialog says both.

**What reaches the agent.** Majordome reads every page of a server's tool list, up to 500 tools; descriptions are kept up to 4,000 characters and parameter schemas up to 16,000, and what is cut is said. Long tool names are shortened with a short hash, so they stay distinct. A server that offers resources or prompts also gives the agent tools to list and read them. Results keep their text, links, embedded resources and structured data; images are shown to models that read them, and other files are saved under `/workspace/.mcp-files/` (10 per result).

* A tool the server marks read-only may run in *Plan* mode and beside other calls. Approvals are the same as for any tool.
* A call that reports progress keeps running while it does; it is cut after 120 seconds of silence.
* A failed call is sent again only when it cannot have reached the server, or the server marks the tool read-only or idempotent. Otherwise the agent is told it may have acted, and checks first.
* A server may ask you a question while a call runs: it appears on the question card (up to 5 fields). Longer forms and requests to open a web page are declined. A server can never have Majordome call a model on its behalf.

**Tools that change.** What a server's tools say the first time they are listed is what is accepted. When a description, parameters or annotations later change, a tool of an organization or team server is withheld from the agent until someone who manages the server reads the new text on its card and chooses **Accept these tools**; new and removed tools are listed there too. An organization that prefers to be warned only sets **Changed MCP tools** to `warn` (**Settings → MCP servers**, *MCP policy*). A personal server's changes are shown but not withheld. A command server's changes are seen when it is probed.

**Guidance for the agent.** A server can come with usage guidance, written in markdown in the registration dialog (up to 8,000 characters; a *Write* and a *Preview* tab, and a template to start from). Its **first line says when to use the server**: it is always in the agent's instructions, next to the server's name, so the agent can tell whether the server is relevant without reading anything else. Everything after it says how to use the server and is given to the agent once, when it first loads one of the server's tools (or asks for it with `load_guidance`), and then stays in its instructions for the rest of the session. A tool of a guided server is refused until its guidance has been read, so the agent cannot skip it, and loading more tools of the same server never repeats it. Short guidance (up to 1,500 characters) applies as soon as a tool of the server is loaded; longer guidance is read on request, so a server that is not being used never fills the agent's context. A server without guidance costs nothing: no line, no check, no extra tool. **Starting from the server's own instructions.** An MCP server can describe how to use itself (the protocol's `instructions`). **Test & validate connection** fills the guidance with that text when the guidance is empty, says so, and you review and edit it before saving; it reaches the agent only once you save it, and text longer than 8,000 characters is cut to the limit. Each tool's own description and each parameter's description, as the server provides them, are always part of the tool the agent is given; there is nothing to write per tool.

Use guidance for how to use a server well; anything that must never happen belongs in permissions and approvals, which are enforced.

**Command servers.** A *Command* server is a program such as `npx -y @modelcontextprotocol/server-memory@2.2.4`, `uvx mcp-grafana@2.10.0` or a downloaded binary. It runs on the runner, not in the session, so it cannot read or change the files the agent works on. Only organization administrators add them, for the organization, for a team or for themselves (members see the option with a note to ask one); they run on the platform's dedicated **MCP runner**, never in an agent's sandbox and never next to the API, so a command server's credentials are not visible to the agent's code. A server starts when a turn first calls one of its tools and stops when that turn ends: three people using it at once means three short-lived processes, each with its own environment, and nothing keeps running while it is unused. Its tools are offered to the agent from the list *Test & validate connection* stored, without starting it, and an agent whose tool list names none of a server's tools never starts it. The runner runs a bounded number of servers per organization (`MCP_RUNNER_MAX_PROCESSES_PER_ORG`): when it is full, a call waits a few seconds for a free slot, then the agent is told the server could not start.

* **Name a version.** `npx -y name` and `uvx name` run whatever was published last, with the server's secrets in its environment. The suggested commands name a version; to upgrade, edit the command. The tools that changed are then shown to accept (see *Tools that change*).
* **Environment variables** are the server's configuration (a base URL, an API key). Names use letters, digits and underscores; a *Secret* value is stored encrypted and never shown again.
* **Members can set their own.** Tick it on a variable (an API key, say) and each member can run the server with their own value from the server's card (*Your own values*): your sessions use yours, everyone else's keep the organization's, and no one sees anyone's value. Leave the organization's value empty to require it: members who have not set theirs do not get the server at all, rather than borrowing someone else's credentials.
* **Provided by the caller.** Mark a variable (or a remote server's custom header) so, and no value is kept: whoever starts a [mission's run](/use/automation) supplies it, for that run only. The server is offered to such runs and to nothing else, and shows *Waits for its caller* when it answers nobody without credentials.
* **Install script** (optional) for a program that is not an `npx`/`uvx` package, for example `curl -fsSL https://github.com/acme/tool/releases/latest/download/tool_linux_amd64.tar.gz | tar xz`. It runs once on the runner (again only if you change it), without the server's variables, and the program is then on the command's `PATH`, wherever the archive put it: at the top, in `bin/`, or in the folder it unpacks to (`tool_linux_amd64/bin/`). Pick the build with `uname -m` if the runner may be amd64 or arm64.
* **Editing.** Administrators change a command server with the pencil on its card: the command, install script, variables, which variables members may override, and the agent guidance. A *Secret* is never shown, so its field says *Unchanged*: leave it alone to keep the stored value (including the default of a variable members may override), type to replace it, or press *Clear* to remove it. A variable you add needs a value (or *Members can set their own*). Members' own values are kept; a value for a variable that is no longer overridable is ignored.
* **Testing.** *Test & validate connection* starts the command on the runner and lists its tools, including any install script, and shows the program's own error when it fails.
* Packages are cached on the runner's volume, so they are not downloaded again after a restart. A server keeps what must last in the folder named by `MCP_DATA_DIR`, kept for that connector of that organization; the Memory server's notes go there.
* A runner serves one organization. With several, your operator gives each its own ([Security](/administer/security)).
* If the installation has no runner (or it is not answering), command servers are disabled in the form and flagged on existing servers; remote servers keep working. See [Kubernetes](/install/kubernetes) and [Docker Compose](/install/docker-compose) for enabling it.

The agent can look for a tool or a skill with `search_tools`, in its own words ("ci logs", "undo changes"), or list what it has. If it calls a name that does not exist, it is told which real tools are closest and to look the tool up, rather than retrying.

## Knowledge bases

Upload documents (architecture notes, runbooks, API docs) and the agent searches them when relevant. This is also the best place to say where things are: "the billing service is `acme/billing-api`" lets the agent pick the right repository without asking.

**Importing.** Besides pasting text, **Add** imports a web page (or a PDF link), a documentation site (the page and up to 25 pages under its address), a PDF file (its text; a scanned PDF needs OCR first), or the Markdown, reStructuredText and text files under a folder of a GitHub repository (200 at most, read with your organization's access). Documents are embedded with the organization's embedding model (`memory.embedding_model`), with the organization's keys, data rules and spend limits, and the calls count in usage; after changing that model, import the documents again. When the provider refuses or fails, the import fails and says why, and nothing of that document is indexed. Without any embedding key, or while the provider fails, searches and recall match words. A PDF may be up to 30 MB and is read up to 500 pages, a web page up to 2 MB; when something was left out, the page says so after the import. A PDF that takes over a minute to read is refused.

**Searching.** One search covers every collection you and the agent may read, and names them. A collection with hybrid search on (the default) is searched by meaning and by exact words, so an error code or a service name is found even when no passage reads like the question.

**Code search.** The agent's `code_search` answers "where is this defined" from the declarations of the whole repository, read as it is at that moment, at no model cost. Only a query with no definition also asks the semantic index, which embeds the source files with the same model (each chunk's embedding is kept by its content, so unchanged code is never embedded twice, in any session), says how many of the files it covers, and leaves out what is not close enough. Without an embedding model the search stays textual. It can also list every use of a name before a change: asked for `Class.method` in Python, it separates that class's uses from the same method name on other classes, and says which it cannot tell; other languages are matched by word.

## Agents (personas)

An agent is a system prompt, a model and an optional list of allowed tools, skills and knowledge bases, with the sandbox type its sessions start in and its own limits. One editor (**Settings → Agents** for the organization's, **Settings → Agents** for yours) has six sections: *Identity & prompt*, *Model & credentials*, *Tools & knowledge* (see [Choosing an agent's tools](#choosing-an-agents-tools)), *Sandbox*, *Access* (organization agents) and *Limits*; subagent roles are edited in the same place. **Export** and **Import** move an agent as a `.majordome/agents/<id>.md` file. The platform ships with five built-in agents:

* **Rocky (`persona-general`)**: the default agent, a versatile full-stack engineer with access to all runtime tools. Rocky is also the name of the robot in the logo.
* **Backend Developer (`persona-backend`)**: optimized for complex, long-running backend engineering tasks (APIs, microservices, databases, durable waits, and subagent worktrees), with `medium` reasoning effort and a 100-step turn budget.
* **Reviewer (`persona-reviewer`)**: reviews a change or a pull request and ranks its findings by severity.
* **Architect (`persona-architect`)**: runs on the organization's frontier model and starts in plan mode: it investigates, proposes a plan for approval, then carries it out.
* **Security Auditor (`persona-security`)**: a read-only auditor of entry points, untrusted input, secrets and access control.

The built-in **Reviewer** and **Security Auditor** change nothing: they clone the repository they are asked about, read it and its history, search knowledge bases and load skills.

Administrators can edit the built-in agents for the whole organization (prompt, model, tools, reasoning, temperature, step limit, sandbox type) and use **Reset to default** to restore the shipped version; members who want a variation save a copy. Define narrower ones for specific jobs (a reviewer limited to read-only tools, a database migration specialist). An agent does not set CPU or memory: it picks a sandbox type, which holds the image and the resources. Which agents you see depends on who your administrators gave them to.

### Reasoning and temperature

* **Reasoning** (one level per agent; for Claude the thinking budget follows from it): for reasoning models (Anthropic Claude 3.7 Sonnet with thinking, OpenAI o1/o3-mini, Gemini 2.5 Pro with thinking, DeepSeek through OpenRouter). Choose `none` to switch reasoning off, `low` for fast, cost-conscious responses, `medium` for balanced engineering, or `high` for deep architectural refactors and complex migrations; `minimal`, `xhigh` and `max` are there for models that offer them. An OpenRouter model takes only the levels it lists (DeepSeek V4 Pro takes `max`, `high`, `low` and `none`), so the platform uses the nearest one it takes, rounding down. The levels do not always differ in cost; `none` is the one that reliably spends no reasoning tokens.
* **Reasoning limit per step**: a step that reasons past the organization's limit (`models.reasoning_step_limit_tokens`, 8,000 tokens by default) without acting is stopped once and asked again with reasoning off and a note to decide. The turn is never ended or shortened by it. Set the limit to 0 to turn it off.
* **Sampling temperature** (under *Advanced*): overrides the organization's temperature (`0.0` is deterministic; `1.0+` is creative). Leave empty to inherit. Reasoning models typically ignore it.
* **Credentials**: an agent can be bound to its own provider keys (see [Organization settings](/administer/organization#agents)).

### Max steps per turn

Each agent can set **Max steps per turn**, from 1 up to the organization's ceiling (**Settings → Organization**, up to 500; the deployment's `AGENT_MAX_TURNS` is its default); leave it empty to use the organization's limit. For complex missions requiring hundreds of steps across multiple files and tests, Majordome automatically schedules **Goal Continuations** when a turn hits its step cap while the `.majordome/PLAN.md` checklist has pending items.

### Choosing an agent's tools

*Tools & knowledge* lists every tool in groups: one per kind of built-in tool (*Files*, *Git*, *GitHub*, *Commands*, *Web*, *Subagents* and so on) and one per MCP server, marked *MCP*. Groups start collapsed. Each header shows how many of its tools the agent may use (`3 / 12`) and has a checkbox that adds the whole group, or removes it once every tool is in; it works with the group closed, and shows a dash when only some are in. Open a group with its header (click, or `Enter`/`Space`) to pick tools one by one: each is one line with its name and the approval it needs (*Edit*, *Command* or *Publish*; the rest only read), and its description shows when you point at it or move to it with the keyboard.

**Add core tools** adds the core set described below in one click. To give an agent the core tools and everything one MCP server offers: untick **Every tool, including ones added later**, click **Add core tools**, then tick the server's group. **Filter tools** narrows the list by name or description and opens every group with a match; the total of selected tools stays above the groups.

### Which tools every step carries

Every step carries all of the platform's own tools the agent may use. They never change during a session, so the model provider reads them from its cache at a fraction of the price. They take about 13,000 tokens. For a model with a small context (under about 50,000 tokens, or an organization's working context size set that low) that would leave too little room for the work: it gets the *core* tools below, and loads the platform's other tools when it needs them, like MCP tools. A tool the agent may not use (unchecked in its tools) is not sent.

MCP servers can bring hundreds of tools, and a model chooses worse among many. So each MCP tool the agent may use is either:

* **deferred (loaded on demand)**, the default: its name is listed, grouped by server, and the agent loads its definition with `load_tools` when it needs it (calling it by name loads it too). It then stays loaded for the rest of the session. Loading one makes the provider read the conversation again once at full price;
* **active:** you keep it with every step, with the pin on the tool or a pattern under **Kept active** (`mcp__signoz*__*search*`). Worth it for the few MCP tools the agent uses on most tasks.

The agent's page shows how many tools every step carries and how many wait, with a *Core*, *Active* or *Deferred* badge on each allowed tool, and warns once more than 30 MCP tools are kept active. The same rule applies to agents in the cockpit, in Slack and in scheduled missions.

The **core** tools, which **Add core tools** selects, are the ones almost every task uses: `bash_exec`, `file_read`, `file_edit`, `file_write`, `apply_patch`, `grep_search`, `glob_files`, `update_task_checklist`, `web_fetch`, `web_search`, `execute_skill`, `ask_question`, `clone_repository`, `git_commit`, `git_push`, `git_open_pr`, `github_pull_request`, `github_actions` and `wait_for`.

### Repository instructions

The agent follows the `AGENTS.md` (or `CLAUDE.md`) of the repository it works in: the whole file up to 32 KB (*Settings → Organization*, `general.project_instructions_max_bytes`); a longer one is cut in the middle, the agent is told which lines to read, and the session shows a notice. A subfolder's own file (for example `services/payments/AGENTS.md`) is added the first time in a turn the agent reads or edits a file there, up to 8 KB a folder and 32 KB a turn. These instructions are sent with every step, so keep them to what the agent needs.

### Warnings about the prompt

While you edit an agent's prompt the page checks it, and warns (it never refuses a save) when the prompt is longer than 4,000 characters, names a tool the platform does not have, or shows a call with an argument the tool does not take (such as `wait_for(ci_status, pr=…)`, whose tool has no `pr`). The prompt is sent with every step; what the platform already says about the workspace, tools and git does not need repeating there.

An agent's prompt says who it is and how it should work. The platform adds the facts about where it works, whatever the prompt says: the sandbox starts blank and how to find and clone a repository; the workspace (the active repository, a fresh shell per command, clamped output); how to edit and verify; and the git and GitHub rules. Those rules cover no credentials in the sandbox, never committing to the default branch, publishing with `git_push` or `git_open_pr`, how the organization's signing mode applies, and the `github_*` tools. The platform also adds your organization's skills and the active repository's own `AGENTS.md` (or similar). After the agent clones a repository its `AGENTS.md` is in effect from the next step, kept for the rest of the session; a long one keeps its beginning (what it is for, how to build and test) and its end, says which lines were left out, and names the file so the agent can read the rest. Putting how to prepare and build the repository at the top of `AGENTS.md`, or in a `.majordome/setup.sh`, saves the agent the trouble of discovering it. The built-in agents use whatever model you or your organization choose, from any provider.

Each agent can set a **Sandbox**: the sandbox type its sessions start in when you pick none in the composer (a sandbox you pick still wins); empty uses the organization's default.

### Agent switches

The *Sandbox* section of an agent has three switches:

* **Run with a sandbox** (on by default). Off, the agent has no shell, git, repository checkout or other sandbox tool, and nothing starts a sandbox for it: an assistant that answers from MCP servers, knowledge bases, Slack and the GitHub read tools pays for no pod and carries fewer tool definitions on every step. `file_read`, `file_write`, `file_edit` and `list_dir` still work, on files kept with the session (notes, plans, caches); they last as long as the session, within the [session file limits](/administer/sandboxes#files-kept-with-a-session). A tool that needs a sandbox is refused with that reason.
* **Read its other sessions** (off by default). The agent gets `agent_sessions_list` and `agent_session_read`: it lists the sessions of your organization it answered in and reads a window of one, for instance the original request behind a review comment, or how it answered a similar question last week. Direct messages and private Slack threads are never listed or read, whoever asks. A read returns the person's and the agent's messages only, without tool calls or their results, each message cut at 2,000 characters and a window at 16,000 (it says where to read on). Every read is written to the audit log (`agent_session.read`).
* **Propose changes** (off by default). The agent gets `propose_change` and `list_my_proposals`, described below.

### Proposals: an agent improves its instructions and skills

When someone teaches an agent something lasting (a correction, a rule, a better method), an agent with **Propose changes** can stage the edit with `propose_change`: exact replacements of the current text of its own instructions, or of one of its skills, with a one-line summary and why. Nothing changes until a person approves it.

**Settings → Proposals** lists the proposals you may decide: those of the agents and skills you may edit (yours, your team's if you administer it, the organization's if you are an administrator). Open one to read why, the text as it is now, the proposed one and the differences between them; you may edit the proposed text before you **Approve**, or **Reject** it with a note. An edited text replaces the current one whole, so it is refused if the agent or skill changed after you opened the proposal: the page then shows the new text for you to reconcile. Of two people deciding at once, one decision takes effect. The agent reads decisions and notes with `list_my_proposals`, so it does not propose the same thing twice. The change is saved under your rights, like an edit you make yourself. If the agent or skill changed since the proposal, its edits are applied again to the current text; when they no longer apply, approving is refused and you edit the text or reject it.

Safeguards, before anything is stored:

* the agent must have the switch on, and may only change its own instructions and the skills it may use (not built-in skills, code skills, or the skills a repository brings, which change through a pull request); approving a proposal on a skill [synchronised with a source](/use/skill-sources) opens a pull request on its repository with the reviewer's linked GitHub account instead of saving it;
* each edit must match the current text exactly once;
* text that looks like a credential is refused;
* **`governance.proposal_max_pending`** (5 by default) bounds the proposals one agent may have waiting, and **`governance.proposal_max_change_chars`** (8,000 by default) bounds the size of one change.

Creating, approving and rejecting a proposal are audited (`proposal.created`, `proposal.approved`, `proposal.rejected`). The API is `GET /v1/proposals`, `GET /v1/proposals/{id}`, `POST /v1/proposals/{id}/approve` and `POST /v1/proposals/{id}/reject` ([REST reference](/api/rest)).

## Memory

The agent can remember durable facts about you and your projects ("we use pnpm", "tests run with `make check`") and recall them later. See and delete them in the **Memory inspector**; administrators can turn memory off or restrict what it may store. Secrets are never stored: a key, a token or a password with its value is refused, while a URL, a file path or a sentence such as "read the password from Vault" is kept.

* A memory is a sentence or two (2,000 characters at most); keep a document in a knowledge base or a session file.
* Only memories related to your message are added to a turn by themselves. Administrators tune how close that has to be with `memory.min_similarity` (`0` adds the closest ones whatever they are about).
* A `session` memory applies to the session it was written in.
* Say "forget that" or "we moved to pnpm": the agent deletes or replaces your own memory. Organization memories are removed in the inspector, by whoever wrote them or by an administrator, and the removal is recorded in the audit log.
* Your personal memories are used only while the turn is yours: in a session you shared, once somebody else sends a message of the turn (or writes into a running one), only organization memories are read or proposed. The same holds for your personal and team knowledge bases.
* When the embedding provider fails, a memory is kept and found by its words.

A memory **for the whole organization** reaches every member's agent, so what an agent writes there is only proposed: nobody recalls it, the writer included, until an administrator approves it in the Memory inspector, which shows the session it came from and the text it would replace. An administrator or the person whose agent proposed it can reject it. Approving keeps the replaced text with the new memory. To stop agents proposing any, remove `org` from the memory scope allowlist.

## Subagent roles in a repository

A repository can define subagent roles the agent may delegate to in that repository: one `.majordome/agents/<id>.md` file per role (at most 12), with front matter and the role's instructions:

```markdown
---
id: docs_writer
name: Docs writer
description: Writes and updates user documentation. Not for code changes.
tools: [file_read, grep_search, file_write, file_edit]
tier: fast
isolation: worktree
max_steps: 30
---

You write documentation for this project...
```

`tier` is `fast`, `default` or `frontier`; `isolation` is `none` or `worktree`. The roles are read when the repository is cloned (and at the start of later turns while the sandbox runs); an organization role with the same id wins, and a repository role never gets a sandbox of its own, a budget above the default or the right to ask you. The agent editor's **Export** writes a file in the same format.
