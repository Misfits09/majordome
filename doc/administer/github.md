---
title: GitHub
description: "Connect a GitHub App, link members' accounts, sign commits, and follow pull requests."
---

This guide details how to create and configure a GitHub App to enable automated bug fixing via issue labels (e.g. `ai-fix`), cryptographic commit signing with GitHub's **Verified** badge, and automated session resumption when comments are posted on pull requests.

---

## GitHub Enterprise Server

Set `GITHUB_API_URL` to your server's API address (`https://ghe.example.com/api/v3`; Helm `github.apiUrl`). It is the only GitHub address to set: account linking and token checks, *Sign in with GitHub*, App installation links, clones through the git gateway, pushes, pull requests, the agent's GitHub tools and the cockpit's links all go to that server, and nothing is sent to github.com. Register the App, and the OAuth app used for sign-in, on the server itself, and read "github.com" below as your server. Repositories are named `owner/name` or `https://ghe.example.com/owner/name`. The server's certificate must be one the platform trusts.

## 1. Registering the GitHub App

1. Navigate to your GitHub Organization or Personal account **Settings** > **Developer settings** > **GitHub Apps**.
2. Click **New GitHub App**.
3. Configure core details:
   - **GitHub App name:** `Majordome Autonomous Engineer` (or your preferred name).
   - **Homepage URL:** `https://your-domain.com`.

---

### Sign-in and installation redirects

The App does two jobs that each need GitHub to send a person back to Majordome:

* **Members link their GitHub account** (an OAuth sign-in through the App), which gives the agent a token acting as them.
* **Administrators map an installation** to their organization (see [Mapping installations to organizations](#mapping-installations-to-organizations)).

On the App's settings page, **Identifying and authorizing users** holds the **Callback URL** and the checkbox **Request user authorization (OAuth) during installation**. **Post installation** holds the **Setup URL**. While that checkbox is ticked, GitHub disables the Setup URL and sends administrators to the Callback URL after an installation instead. You don't need both: Majordome handles an installation arriving at either.

Configure it this way (one URL for both jobs):

| GitHub App setting | Value |
| :--- | :--- |
| **Callback URL** | `https://<your Majordome>/api/auth/github/callback` (add one line per address Majordome is reached at). |
| **Expire user authorization tokens** | On (Majordome refreshes linked tokens). |
| **Request user authorization (OAuth) during installation** | **On.** After an installation or a configuration change, GitHub sends the administrator to the Callback URL with the installation, and Majordome maps it. |
| **Enable Device Flow** | Off. |
| **Setup URL** | Leave empty (GitHub disables it while the checkbox above is on). |

If you prefer to keep **Request user authorization (OAuth) during installation** off, set **Setup URL** to `https://<your Majordome>/api/v1/github/setup` and tick **Redirect on update**, so configuring an existing installation also comes back. Members still link their account through the Callback URL.

Then, on the same page, generate a **client secret**. The App's **Client ID** and that secret are `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`: no separate OAuth App is needed. The App's URL name (`github.com/apps/<slug>`) is `GITHUB_APP_SLUG`, which shows the install link in **Settings > Organization > Git & GitHub**.

---

## 2. Configure Webhook Ingress

1. In the **Webhook** section:
   - Check **Active**.
   - **Webhook URL:** `https://<your-majordome-domain>/v1/webhooks/github` (e.g. `https://majordome.company.com/v1/webhooks/github`).
   - **Webhook secret:** Generate a 32-character random string:
     ```bash
     openssl rand -hex 20
     ```
     Save this string; this is your `GITHUB_WEBHOOK_SECRET`.

---

## 3. Configure Repository Permissions

Under **Permissions** > **Repository permissions**, configure the following access levels:

| Permission | Access Level | Purpose |
| :--- | :--- | :--- |
| **Issues** | **Read & Write** | Read issue descriptions, inspect labels (`ai-fix`), and post progress updates. |
| **Actions** | **Read & Write** (optional) | Read workflow runs and logs; write lets the agent re-run, cancel or start workflows. |
| **Pull requests** | **Read & Write** | Open automated pull requests and update PR conversation threads. |
| **Contents** | **Read & Write** | Clone target repositories, checkout branches, and push signed commits. Skill sources only need read (their changes are pull requests opened with each member's own account). |
| **Checks** | **Read & Write** (optional) | Report a mission's [required review check](/use/automation#a-required-review-check) on a pull request's head commit. |
| **Commit statuses** | **Read-only** (optional) | Count CI that reports commit statuses rather than check runs, in the agent's checks, the Git tab and CI results; also needed to subscribe to **Status** events. Without it, only check runs and workflow runs are read. |
| **Metadata** | **Read-only** | Mandatory default for GitHub Apps. |

Under **Permissions** > **Organization permissions**, set **Members** to **Read-only**: Majordome uses it to check that the administrator mapping an installation is an owner of that organization.

Changing an installed App's permissions asks each installation's owner to accept them again, on GitHub: until they do, the App cannot use the new permission there.

---

## 4. Subscribe to Webhook Events

Under **Subscribe to events**, select:

- [x] **Issues** (triggers on `labeled` events when `ai-fix` is applied).
- [x] **Issue comment** (triggers on `created` events to wake up hibernated sandboxes when engineers post feedback).
- [x] **Pull request** (optional: lets sessions follow a pull request until it is merged or closed, and [pull request results](/administer/organization#pull-request-results) count it).
- [x] **Pull request review**, **Pull request review comment** and **Check suite** (optional: lets sessions follow reviews, comments and CI results; see [Sessions that follow a pull request](#sessions-that-follow-a-pull-request)).
- [x] **Workflow runs** (optional: for triggers on a failed workflow run, and CI results of sessions that follow a pull request).
- [x] **Status** (optional: CI results that are reported as commit statuses rather than checks; needs the **Commit statuses** permission).
- [x] **Push** (optional: lets [skill sources](/use/skill-sources) follow their repository at once, and lets a session hear that its pull request now conflicts; without it skill sources are read every 15 minutes and conflicts are not noticed). A push only schedules a read: the source or the pull request is read with its own credential, never from the webhook's payload.

What each event starts is the missions' choice: see [Missions](/use/automation#missions). [GitLab and Bitbucket](/administer/forges), Jira and Linear send their webhooks to `/v1/webhooks/<kind>/<organization id>`, signed with the organization's [webhook secret](/administer/forges#webhook-secrets); with one organization, `/v1/webhooks/<kind>` and the deployment's secrets work too.

---

## 5. Generate Private Key & Retrieve App ID

1. Click **Create GitHub App**.
2. On the app summary page, note the **App ID** (numeric, e.g. `1048291`). This is your `GITHUB_APP_ID`.
3. Scroll down to **Private keys** and click **Generate a private key**.
4. Download the generated `.pem` file. The file contents represent your `GITHUB_APP_PRIVATE_KEY`.

---

## 6. Install the App on Target Repositories

1. In the left navigation, click **Install App**.
2. Select your Organization or User account.
3. Choose either **All repositories** or select specific repositories where you want autonomous pair-programming enabled.
4. Click **Install**.

---

## 7. Majordome Configuration

Set the environment variables in your deployment:

```bash
GITHUB_APP_ID="1048291"
GITHUB_WEBHOOK_SECRET="your-generated-webhook-secret"
GITHUB_TRIGGER_LABEL="ai-fix"
GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----
MIIEowIBAAKCAQEA0k...
...
-----END RSA PRIVATE KEY-----"

# The App's URL name (github.com/apps/<slug>): enables the install link in Settings > Organization > Git & GitHub.
GITHUB_APP_SLUG="majordome-engineer"

# Members link their GitHub account through the App: its Client ID and a client secret.
GITHUB_CLIENT_ID="Iv23li..."
GITHUB_CLIENT_SECRET="generated-on-the-app-page"
```

This links accounts only. To also let people sign in to Majordome with GitHub, see [Single sign-on](/administer/sso#4-setting-up-github-oauth).

---

## 8. Dual-Layer GitHub Integration Architecture

Majordome implements a two-tier hybrid GitHub engine designed for enterprise compliance and developer convenience:

### Layer 1: Organization GitHub App (System Infrastructure)
* **Scope**: Org-wide installation on managed repositories.
* **Role**: Primary webhook ingress, automated branch triggers (e.g. `ai-fix` label), repo structure indexing, and fallback execution.
* **Commit Signing**: with `signing: github` the agent's commits are re-created through GitHub's API when the branch is published, so GitHub signs them and they earn the green **Verified** badge, made by the App (see *Publishing and signing* below). This needs the App to have **Contents: Read & write**.
* **Dynamic Installation Tokens**: the backend requests an ephemeral, read-only installation access token (granular permissions configurable in Organization Settings, defaulting to `contents:read`, `pull_requests:read`) for every session whose repository the App can read, whether or not the member linked a personal token. The permissions come from the `app_token_permissions` setting but are **always lowered to read** before the token is requested, so a `write` or `admin` there cannot give the sandbox a way to push: add reads such as `actions`, `checks` or `statuses` to let the agent follow CI. Publishing mints a separate, short-lived token with `contents: write` for the one repository, outside the sandbox.

### Layer 2: User Personal OAuth & Git Credential Broker
* **Scope**: Each member's own GitHub account, linked under **Settings → Git identity** (`/settings/github`).
* **Role**: Allows the AI agent to open Pull Requests and publish commits **as the authenticated user**, preserving developer identity in git log and PR metrics. Commits made as the member carry their GitHub **username** and e-mail by default (their primary e-mail, else the account's `id+login@users.noreply.github.com` address); the member can change either under **Settings → Git identity**.
* **Credentials never rest in the sandbox**: the sandbox holds no GitHub token at all. Its git reads through the platform's read-only git gateway, using a file in the sandbox's home (`~/.majordome/git-gateway.conf`) that holds only a capability for that one session, renewed by the platform every hour. Every token stays on the platform, and commits leave only through `git_push`.
* **Only the repositories a session opened.** The gateway adds the App's or the member's token for a repository that `clone_repository` opened in the session (or that the platform attached, such as a mission's) and for its submodules that belong to the same owner (on GitLab, the same top-level group), read from `.gitmodules` on GitHub at the default branch and the branch it was cloned at. A private submodule of another owner has to be opened with `clone_repository` itself. Anything else is fetched without a token: public repositories and dependencies still work, a private one is refused with a message naming `clone_repository`. This applies to the agent's commands and to the session's terminal. An agent whose tool list has `bash_exec` also gets `clone_repository`, so it can open what its shell has to clone. Each repository served appears once per session in the audit log (`git_read`). To let a session's git read everything the token reaches, turn off **Limit sandbox git to opened repositories** (`github.limit_git_to_opened_repositories`).

---

## 9. Publishing and signing settings

Two settings decide how the agent's work leaves the sandbox (**Settings → Git & GitHub**):

1. **Publish as** (`publish_as`): `member` (*default*) opens pull requests with the member's linked account when there is one; `bot` opens them with the GitHub App. It is an organization default: a member may choose their own value in **Settings → Git identity**, unless an administrator locks it, and choosing `bot` needs the `publish_as_bot` capability (administrators by default). Either way the commits credit the member with a `Co-authored-by` trailer, added when the branch is published whatever made the commit.
2. **Commit signing** (`signing`), decided by administrators only:
   - `github` (*default*): commits are re-created through GitHub's API when published, so GitHub signs them (**Verified**, made by the GitHub App).
   - `member_gpg`: a member who imported a GPG key (**Settings → Git identity → Commit signing**) commits as themselves, signed with that key; a member without one gets the `github` behaviour.
   - `none`: standard unsigned commits, pushed as they are.

The earlier settings `commit_authorship_policy`, `pr_creation_policy`, `commit_signing_mode` and the member's **Commit as me** were merged into these two; stored values were moved by the upgrade.

The bot's identity (the deployment's `GIT_BOT_NAME` and `GIT_BOT_EMAIL` are its default), the default branch (`GIT_DEFAULT_BRANCH`) and the GitHub App token's permissions (`GITHUB_APP_DEFAULT_PERMISSIONS`) and repositories stay the organization's.

The read tools need the App's **Pull requests** and **Contents** read permissions; with **Issues** read too, a pull request's view also shows its conversation.

---

## 10. Verifying the Automated Workflow

1. Navigate to an installed repository on GitHub.
2. Open a new issue titled:
   ```text
   Fix broken unit tests in tests/unit/test_auth.py
   ```
3. Add the label **`ai-fix`** to the issue.
4. Majordome receives the HMAC-signed webhook, provisions a sandbox, reproduces the failure, creates a signed commit with `Co-authored-by:` trailers, pushes a branch `majordome/fix-issue-...`, and opens a pull request.

## Mapping installations to organizations

One GitHub App serves the whole platform, but an installation belongs to one GitHub account's repositories, so each organization maps its own:

1. Set `GITHUB_APP_SLUG` (the `github.com/apps/<slug>` part of your App's URL).
2. As an organization administrator open **Settings > Organization > Git & GitHub > GitHub App installations** and choose **Install on a GitHub account**. The link carries a signed, short-lived `state` naming your organization and you.
3. GitHub sends you back with the installation id; Majordome confirms with GitHub that it is a real installation of this App, checks that **your own GitHub account owns the account it is installed on** (your user account, or an organization you are an owner of; having access to one of its repositories is not enough), and maps it to your organization. Checking an organization's owner needs the App's organization permission **Members: Read-only**. The check uses the authorization GitHub sends back with **Request user authorization (OAuth) during installation**; with that box off, link your GitHub account first (**Settings > Git identity**). Either way `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` must be the App's own: GitHub does not list installations for a separate OAuth App's token. A deployment with a single organization that cannot do this can set `GITHUB_APP_ALLOW_UNVERIFIED_INSTALLATION_MAPPING=true` (`github.allowUnverifiedInstallationMapping` in the Helm chart).

GitHub sends you back through the App's Callback URL or its Setup URL, as configured in [Sign-in and installation redirects](#sign-in-and-installation-redirects).

To map an installation that already exists, use the same link: GitHub shows the account's existing installation; open its configuration and save it. **Settings > Organization > Git & GitHub** then says whether the installation was mapped, and if not, why.

Agents of an organization only ever use the installations mapped to it (matched to the repository owner), and GitHub webhook events are attributed to the organization that mapped the installation they came through. An organization with no mapping gets no App token. Single-organization installs that predate mapping can keep the old behaviour with `GITHUB_APP_ALLOW_UNMAPPED_INSTALLATIONS=true` (`github.allowUnmappedInstallations` in the Helm chart) and set `MAJORDOME_WEBHOOK_ORG_ID` for webhook sessions.

## Required checks

A team's or the organization's mission with a **Required check** delivery reports a check run, under the name the mission gives it, on the head commit of every pull request it reviews, with the organization's GitHub App (it needs **Checks: Read & write**). To make it gate the merge, add a **branch ruleset** (repository or organization **Settings → Rules → Rulesets**) on the target branches with **Require status checks to pass**, add the check by its name, and set its source to the GitHub App, so that only the App can report it: a workflow or a person with write access cannot then post a passing check of that name. Without a source, any reporter of the name would satisfy the ruleset.

The App is shared by the whole organization, and Majordome reserves no check name. Keep the required name for one mission: another mission that reports the same name on the same repositories, or a session asked to write a check run with the App, would satisfy the ruleset too. Members who must not be able to pass the gate should not be able to change those repositories through Majordome (see the App's target repositories in the organization's GitHub settings).

A personal mission reports no check: saving one with a required check is refused, and one saved earlier reports nothing, so a ruleset waiting for it keeps the pull request blocked until the mission is given to a team or the organization. Nor can the agent in a personal mission's session write a check run or a commit status through the GitHub API, with the App or with the owner's account. `MAJORDOME_PERSONAL_MISSION_CHECKS=allow` (`backend.personalMissionChecks: allow` in the Helm chart) lets every member's personal missions report checks again, as they did before.

The check fails closed: it stays *in progress* while the run works and ends as *failure* when the run fails or gives no verdict, so a review that did not happen never lets a pull request through. A ruleset on an organization can target repositories by property or name; a mission can follow the same repositories with its **Repository topics** filter, read from the `pull_request` webhook.

## Sessions that follow a pull request

A session can follow a pull request (or a branch) and hear about it without polling: CI results (checks, workflow runs and commit statuses), reviews, comments, a merge conflict with its base branch, and the pull request being merged or closed. The agent follows a pull request it opens with `git_open_pr` automatically, and can follow or stop following any other with the `github_watch` / `github_unwatch` tools - for example "wait for CI on #123, then tell me".

* An event reaches a session only if that session follows the pull request or branch, belongs to the organization that mapped the App installation, and is not archived. An archived or deleted session stops following.
* The event appears as a line in the session. If the session is idle and the event comes from a repository insider (owner, member, collaborator, or CI), it also starts a turn; otherwise it is kept and shown to the agent at its next turn. Text written by anyone else is passed to the agent as information, never as instructions.
* **CI is one result per commit.** When a workflow or check finishes, the platform reads every check, workflow run and commit status of that commit, and wakes the agent when all have finished or one has failed, once for that result. A workflow that failed to start, or a result other than success, neutral or skipped, counts as a failure; one still queued or awaiting an approval counts as unfinished. Reading workflow runs needs the **Actions: Read** permission; without it, GitHub Actions' own check suites are used. Reading commit statuses needs **Commit statuses: Read**; without it they are not counted, and the result says so. Commits someone else adds on top of the ones the session published (a colleague's, **Update branch**) become the commit whose CI counts, from the **Pull request** event (GitLab: the merge request event).
* **Merge conflicts** are checked after a push to the base branch of a followed pull request (the **Push** event), a short while later, when GitHub has worked out whether the branch still merges. A conflict wakes the agent once until the branch changes.
* Each watch wakes the agent at most five times in a row, so a flapping CI cannot keep it busy forever. The count starts again when a person writes in the session or a new commit reaches the pull request (the **Pull request** event, or a publication by the session), and the session says when the limit is reached. An event the agent is waiting for is not counted. Following ends by itself when the pull request is merged or closed.
* Activity that arrives while the agent is working starts a turn as soon as it has finished, as one wake-up however many events there were. A comment from the GitHub account the agent acts with waits for the next turn instead: it cannot be told from the agent's own reply. Past the limit, activity is kept for the agent's next turn.
* **You choose what reviewers say wakes it.** By default every review and comment of a repository insider does, so the agent reads it, fixes or answers, and replies in its thread. With **Reviews and comments that wake the agent** on *mentions*, only one that names it does (`@majordome`, your GitHub App's name, `/fix`, `/review`, `/agent`); CI results always do, and the rest is shown to the agent at its next turn. The organization sets the default in **Settings → Git & GitHub**, and members may choose their own unless it is locked.
* **One agent per pull request.** A comment that wakes the session following a pull request does not also start a mission on it.
* **Review bots** (CodeRabbit, Copilot and others) are not members of the repository, so their reviews wake nothing until an administrator lists them under **Review bots to answer**, by account name (`coderabbitai[bot]`).
* Needs the webhook events above (Pull request, Pull request review, Pull request review comment, Issue comment, Check suite).

## How an agent gets the code

A sandbox always starts **blank**, and many tasks need no repository at all. Nobody has to choose repositories up front: the agent works out *whether* and *which* one a task needs - from your request, the organization's knowledge bases (`kb_search`), the skills it can read and three read-only GitHub tools that need no sandbox (**`github_find_repositories`**, **`github_read_file`** for a README or directory listing, **`github_issues`** for an issue or pull request and its discussion; a connected GitHub MCP server adds its own `mcp__github__*` tools) - and only then calls the **`clone_repository`** tool (`owner/name` or an `https://github.com/owner/name` URL, optional branch and folder). Each lands in `/workspace/<name>`, repeating the call refreshes an existing clone, and git is installed first if the image lacks it. Authentication is automatic and happens on the platform, never in the sandbox: the sandbox holds no GitHub credential, and its git reaches GitHub through the platform's read-only **git gateway**, which adds the organization's mapped GitHub App installation token (read-only) or your linked account's token. Private dependencies a build pulls from GitHub over git work the same way. Clones are partial (the whole history, file contents fetched when first needed), so they cost about what a shallow clone did; `depth` makes them shallow too for very large repositories. If GitHub refuses, the agent carries on without that repository where it can and tells you what it could not reach, rather than searching for tokens. The agent is also told that `ask_question` blocks the turn until you answer, so it is a last resort: it should look things up, or pick a reasonable option and state its assumption. To make this reliable for your organization, put the repository map in a knowledge base or skill ("the billing service is `acme/billing-api`").

## Working on GitHub from a session

The sandbox has no GitHub credential, so the `gh` CLI cannot work there: the sandbox image ships a `gh` that only explains which tool to use instead. The agent works on GitHub through tools that run on the platform, never in the sandbox:

| What `gh` did | Tool and action |
| :--- | :--- |
| `gh repo list`, `gh repo view`, `gh api …/contents` | `github_find_repositories`, `github_read_file` |
| `gh issue view/list/create/comment/edit/close` | `github_issues` (reads an issue or lists them with no `action`; `create`, `comment`, `edit`, `close`, `reopen`) |
| `gh pr create` | `git_open_pr` (publishes the branch first) |
| `gh pr view/diff/checks/list` | `github_pull_request` (`view`, `files`, `diff` paged by file, or one `file` whole, `checks` with commit statuses, `list` paged by 20) |
| reading and answering review comments | `github_pull_request` (`review_threads`: reviews and threads, 20 a page; `reply_to_thread`, `resolve_thread`) |
| `git diff main...branch` | `git_diff` with `base` and `head` (no shell needed) |
| `gh pr edit/ready/review/comment/close/reopen/merge` | `github_pull_request` (`edit`, `ready`, `draft`, `request_reviewers`, `review`, `comment`, `close`, `reopen`, `merge`) |
| `gh run list/view/view --log-failed/rerun/cancel`, `gh workflow run` | `github_actions` (`runs`, `run_view`, `job_logs`, `rerun_failed`, `cancel`, `dispatch_workflow`) |
| `gh release list/view/create/edit` | `github_releases` |
| `gh search code/issues/prs/commits` | `github_search` (20 results a page, up to the 1,000 GitHub serves) |
| `gh api` | `github_api` (REST or GraphQL) |

**Credentials.** Reads use the session's read credential: the organization's GitHub App installation (read-only) or the member's linked account, else public data only. Changes use a write credential the platform resolves for the one repository, on the platform. With `publish_as: member` and a linked account, that is the member's account. Otherwise it is the organization's App installation for that repository (only for repositories `app_token_target_repositories` allows), falling back to the member's account. Each result says who acted ("as @octocat" or "as the organization's GitHub App"). For changes through the App, give it **Issues**, **Pull requests** and **Contents** *Read & write* (Contents for releases), and **Actions** *Read & write* to re-run, cancel or start workflows. Without a credential that may make the change, the tool says so and the agent reports what it could not do. Tokens never appear in tool arguments, results or events.

**Approval.** Reading never needs approval, even in *Plan* mode. Every change (a comment, a review, an edit, a release, a re-run, a `github_api` call other than `GET`) is a publish: *Ask* and *Auto-edit* request approval and *Plan* refuses it. Merging and deleting always ask, in every mode except *Bypass*, whichever way the agent does it: `github_pull_request` `merge`, or through `github_api` any `DELETE`, a merge endpoint (`…/pulls/{n}/merge`, `…/merges`, `…/merge-upstream`), any update of a ref (`PATCH …/git/refs/…`, which merges by fast-forward), a change to a code scanning, Dependabot or secret scanning alert, an uploaded code scanning analysis or dependency snapshot (it closes the alerts it leaves out), generating a repository from a template (the call names its owner and visibility), and the GraphQL mutations that delete, merge, queue or auto-merge, or move refs (`updateRef`, `updateRefs`). An organization that wants these to run unasked sets its approval policy to auto-approve the critical level.

**What `github_api` refuses.** Some endpoints are refused in every mode, even for reading: secrets and variables (Actions, Dependabot, Codespaces, environments), deploy keys, webhooks, App installations and tokens, authorizations, enterprise and site administration, and a user's keys and e-mails. Only the usual API families are reached (`/repos`, `/orgs`, `/users`, `/user`, `/search`, `/issues` and the public metadata ones, plus reading `/installation/repositories` and `/apps/{slug}`); numeric forms such as `/repositories/{id}` are not. Changes are made on repository resources only (`/repos/owner/name/…`: contents, git data, issues, pull requests, labels, milestones, releases, comments, commits, branch renames, checks and statuses, deployments, forks, merges, dispatches, Actions runs, jobs, workflows, artifacts and caches, security alert updates, code scanning (SARIF) and dependency snapshot uploads, Pages builds and generating a repository from a template). Repository settings (including environments, runners, Actions permissions, Pages settings and topics), deletion and transfer, collaborators, teams and invitations, branch protection and rulesets, and anything under an organization or user are refused. A path is read in one spelling: `#`, `.` or `..` segments (also encoded) and double encoding are refused; `%23` is accepted in the name of a file, label or branch. A GraphQL call holds one query or mutation that parses; a mutation is judged by the fields it runs, must name the repository it changes, and runs only when it changes pull requests, issues, labels, branches or commits (anything else, such as creating or cloning a repository, sponsorships, projects, discussions or check runs, is refused; check runs and statuses are written through the REST API).

## Templates, schedules and webhooks name a repository for you

A session never starts from a repository: the workspace is always blank and the agent clones what the task needs. Sources that know the repository in advance say so in the instruction instead: a session template or a schedule with a **Repository** (and optional branch) begins its prompt with *"Repository for this task: `owner/name`. Clone it first."* (the agent's own tools say how it clones), and a GitHub webhook does the same for the repository of the issue or pull request (on a new `agent/issue-<n>-fix` branch unless the event names one). Repositories are `owner/name` or an `https://github.com/owner/name` URL; other schemes, credentials in the URL and local paths are refused. Your branch prefix (**Settings > Git identity**) is part of the agent's context, so the branches it creates follow it.

### Repository setup

A repository can prepare its own workspace. Right after the agent clones a repository (the `clone_repository` tool), Majordome runs the setup of that repository once, in its folder: `.majordome/setup.sh` if it has one, otherwise the `onCreateCommand` and `postCreateCommand` of `.devcontainer/devcontainer.json` (string, list or named-object forms; comments allowed). Only those commands are honoured - the image, features and mounts of a dev container are the platform's choice (the sandbox catalogue). Setup runs as the sandbox user with the GitHub token removed from its environment, has 15 minutes, reports progress and failures in the session, and is not repeated while the file is unchanged. Organizations can turn it off with `sandboxes.run_repo_setup`.

**Setups your organization defines.** A repository you cannot change, or a monorepo whose services each need their own preparation, gets its setup from **Settings → Sandboxes → Repository setups** (administrators). Each setup names a repository (`owner/name` or a pattern such as `acme/*`, matched against the repository's whole path: for a GitLab subgroup write `group/sub/repo` or `group/*`, not `sub/repo`), a folder inside it (a path, `*` for each top-level folder, or empty for the root) and the bash commands that prepare it. The platform runs them in that folder right before the agent's first command there (`bash_exec`, tests, builds, package installs, background processes), once per workspace, and again when the commands change or the workspace was released; the agent sees one line saying it ran. If the setup fails, the agent's command still runs, after a warning that carries the failing output, so it can look around and work around the problem; the setup is not run again for the rest of that turn, and the next turn tries again. Tick **Require success** on a setup to have the agent's commands in its folder refused instead. Only organization administrators can change a setup, and the warning says so. The time a setup takes is not counted against the command's own time limit, commands started together wait for one run of it, and a command that begins with `cd folder &&` gets that folder's setup. These commands are written by your administrators, so unlike a repository's own `.majordome/setup.sh` they run with the agent's own access, private modules included. Example, for a Go monorepo whose services need generated code:

```bash
[ -d _tools ] || vendir sync -l
go mod download
make base && make mocks
```

**Dependency caching.** Installing dependencies on every new session is slow; the supported answer is an image that already has them: build your own from the devbox (`FROM ghcr.io/<owner>/sandbox`), add the toolchains and warm caches your repositories need, and add it to the sandbox catalogue (**Settings → Sandboxes**). A session's installed dependencies persist with its workspace across hibernation and restarts. There is deliberately no cache volume shared between sessions: a writable shared cache lets one session poison what another builds from, and needs ReadWriteMany storage.


## When the agent cannot reach a repository

Work through these in order; the agent's own explanation in the session usually names the first one.

1. **The repository was never cloned.** Naming `owner/name` in the prompt does not clone it by itself; the agent has to call `clone_repository`. Ask it to, or check its steps in the session for the refusal it reports.
2. **The linked GitHub token expired.** A GitHub App user token lives eight hours (OAuth Apps' tokens do not expire). Majordome stores the expiry and an encrypted single-use refresh token when you link GitHub and renews the token before it is used, so a link made with this version keeps working. A link made earlier, or one GitHub revoked, is detected (`GET /user` is rejected), **withheld from the sandbox**, reported in the session ("Your linked GitHub token is no longer valid…") and the App installation token is used instead. Re-link under **Settings > Git identity**.
3. **No App installation is mapped to the organization.** The App fallback only mints tokens for installations mapped under **Settings > Organization > Git & GitHub > GitHub App installations**. A single-organization deployment that predates mapping can set `GITHUB_APP_ALLOW_UNMAPPED_INSTALLATIONS=true` (the Helm chart's `github.allowUnmappedInstallations`); never enable it on a multi-organization deployment.
4. **The image has no `git`.** Minimal images such as `python:3.12-slim` ship without it. Cloning installs `git` and CA certificates first (`apt-get` or `apk`, which needs a root sandbox); with `sandboxes.require_non_root` use an image that already includes git, such as the published devbox.

**Git LFS is not supported.** Files a repository keeps in [Git LFS](https://git-lfs.com) appear in the sandbox as small text pointers, not as their content, and a file added under an LFS pattern would be committed as an ordinary file. The agent is told so when it clones such a repository; do that part of the work outside Majordome.

---

## 10. Publishing and signing

### Which repository the tools act on

A session can hold several clones, each in `/workspace/<name>`; a second repository of the same name (a fork beside its origin) goes to `/workspace/<owner>-<name>`. The first repository the agent clones becomes the session's **active repository** (a session from a template, schedule or webhook that names a repository starts with that repository's folder): the git tools (`git_status`, `git_diff`, `git_log`, `git_commit`, `git_branch`, `git_checkpoint`, `git_revert`, `git_push`, `git_open_pr`), the project tools (`run_tests`, `lint`, `typecheck`, `build`, `package_manager`) and `bash_exec` act on it unless the agent names another folder (`path`, or `cwd` for `bash_exec`). Without an active repository they use `/workspace` if it is a repository, otherwise the only repository under it; with several and no choice the tool says which ones exist instead of guessing. The agent can switch with `set_active_repository`; the choice holds for the session's later turns. Relative paths given to the file tools (`file_read`, `file_write`, `file_edit`, `apply_patch`, `list_dir`, `grep_search`, `glob_files`, `code_search`) are inside the active repository, like the folder `bash_exec` runs in. Their results show the absolute path used, and an absolute `/workspace/...` path reaches anything else. Committing never creates a repository: a commit outside one is refused. The automatic checkpoint before a turn's first change covers every repository in the workspace, and the checkpoints panel shows the active one.

### Publishing

The agent never pushes with its own credentials. Commits leave the sandbox through the **`git_push`** tool (and `git_open_pr`, which publishes first). The sandbox only packs the branch's new commits into a bundle; the platform imports it into a throwaway repository of its own (the commits the work builds on, without file contents, so this is quick for any repository size), applies the signing mode and publishes from there. Nothing the agent configures in the sandbox (hooks, credential helpers, push URLs, `insteadOf` rules) takes part:

* The sandbox holds no GitHub credential in any mode, so it cannot push: the git gateway serves reads only and refuses a push, and names `git_push` as the way. A repository's own hooks (`pre-commit`, husky) run in the sandbox when the agent commits.
* **`github` signing** creates the branch's new commits again through GitHub's API, with the same files, modes, parents and messages (including `Co-authored-by` trailers), and GitHub signs them as the App. Merges, symbolic links, submodules and executable files are kept. The branch moves once, when every commit exists: if anything fails before, it stays as it was and publishing can be tried again. One file is limited to 20 MB. Afterwards the sandbox's branch is moved onto the commits GitHub created, so local hashes change; uncommitted work is untouched. A repository without any commit cannot be published to this way: create it with a README first.
  * The App needs **Contents: Read & write**, its installation must be **mapped to your organization** (Settings → Git & GitHub → GitHub App installations) and be on the account that owns the repository. If you limit the repositories the App's token may target (`app_token_target_repositories`), the App publishes and opens pull requests on those only.
  * When the App cannot publish, the tool uses the member's own linked account instead (GitHub then shows them as the author) and says so; with neither, it says what to check. GitHub signs commits made with a person's account only when they have one parent and change ordinary files: merges, links, submodules and executable files are then published **unsigned**, and the tool says how many. A ruleset that requires signed commits refuses those; let the App publish there. These commits are first made on a temporary branch, `majordome-staging/<random>`, which is deleted once the real branch has moved: leave `majordome-staging/**` out of workflows that run on every push (`branches-ignore`) and out of rulesets that restrict branch names or creation.
* **`member_gpg` signing** re-creates the new commits signed with the member's key (same tree, parents, author, committer, dates and message; the local hashes change and the sandbox's branch follows), then pushes them with the member's token. **`none`** pushes the commits as they are, with the member's token (else the App's).
* **Only the session's own commits are signed or re-created.** Commits a branch or pull request of the repository already has keep their hashes, so a branch that merged `main` still contains it. A commit another person made that is not on GitHub yet is published as it is, without a new signature, and the tool names them.
* `git_open_pr` publishes the branch, then opens the pull request as the member (`publish_as: member`) or the App. When the member's account may not open one there, the App does. A branch that has an open pull request keeps it: the tool updates the branch and gives that link. If the branch was published but the pull request was refused, the tool says both. For a fork, the agent can open the pull request in the repository it was forked from.
* `git_open_pr` refuses to run while the pull request's base branch is checked out (the repository's default branch, or the base it is given): publishing would put the commits straight onto that branch. It publishes nothing and tells the agent to commit on a new branch first (`git_commit` with `branch`).
* `git_commit` with `amend` folds the changes into the branch's last commit instead of adding one (for teams that keep a pull request to one or two commits); publishing it then needs `force_with_lease`.
* `force_with_lease` lets `git_push` replace a remote branch that moved on, only from the remote head the sandbox last fetched. A repository that has no commits yet receives the whole branch (except with `github` signing, as above).

### Member signing keys (`member_gpg` signing)

A member imports an armored private key under **Settings → Git identity → Commit signing**. The key is checked by GnuPG itself in a throwaway keyring (it must be a usable, unexpired signing key; its passphrase must work; the commit e-mail must be one of its identities), stored encrypted, and never shown again; the page shows the fingerprint, the identities and the **public key** to add to GitHub (*Settings → SSH and GPG keys*). GitHub marks a commit **Verified** only when that public key is on the author's account and the commit e-mail is verified there.

The key never enters a sandbox. The agent's commits in the sandbox are unsigned; when it publishes, the platform signs them with the key in a temporary keyring (memory-backed where the host offers one) that is removed right after. Deployments need GnuPG in the API image (included); the sandbox image no longer needs it for signing.
