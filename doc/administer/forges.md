---
title: GitLab and Bitbucket
description: Connect GitLab (gitlab.com or your own) and Bitbucket Cloud, send their webhooks, and what differs from GitHub.
---

The agent clones, publishes, reviews and follows up on GitLab and Bitbucket Cloud as it does on GitHub. There is no App to install: it acts with each member's own token, or with one the deployment holds.

## What works where

| | GitHub | GitLab | Bitbucket Cloud |
| :--- | :--- | :--- | :--- |
| Clone, push, open a pull or merge request | Yes | Yes | Yes |
| Read diffs and discussions, reply, resolve, review with inline comments, edit, close, merge | Yes | Yes | Yes |
| Read CI results and a failed job's log | Yes | Yes | Yes, for Pipelines |
| Re-run a failed job | Yes | Yes | No: its API cannot |
| Issues: read, create, comment, close | Yes | Yes | No: use your tracker's [MCP server](/use/extend#mcp-servers) |
| Follow a pull request: CI, reviews, comments | Yes | Yes | Yes |
| Start [missions](/use/automation#missions), and post their review or comment | Yes | Yes | Yes |
| Commits signed by the forge | Yes | No: a member's own [GPG key](/administer/github#9-publishing-and-signing-settings) | No: a member's own GPG key |
| Search code and repositories, releases, [skill sources](/use/skill-sources) | Yes | No | No |

GitLab has no "request changes" verdict in its API, so such a review says it in its text. A comment on a line the change does not touch is moved into the review's text.

Bitbucket Data Center has a different API and is not supported, and neither is Azure DevOps.

## Tokens

**Each member** adds theirs under **Settings → Git identity**. It is checked with the forge, stored encrypted and never enters a sandbox.

* **GitLab:** a personal access token with `api`, `read_repository` and `write_repository`.
* **Bitbucket:** an [API token](https://support.atlassian.com/bitbucket-cloud/docs/api-tokens/) **with scopes**, for the app *Bitbucket*, and the e-mail of your Atlassian account. Writing does not include reading there, so select all seven: `read:user:bitbucket`, and both `read:` and `write:` of `repository:bitbucket`, `pullrequest:bitbucket` and `pipeline:bitbucket`.

**The deployment** may hold one for members without their own and for missions of a team or the organization (`GITLAB_TOKEN`, `BITBUCKET_TOKEN`). It reaches every repository it was given, whoever asks: when the deployment serves several organizations, set `FORGE_TOKENS_ORG_ID` to the one it belongs to. See the [configuration reference](/install/configuration).

## Webhooks

Webhooks let sessions follow a pull request and start missions. Add `?org=<organization id>` when the deployment serves several organizations.

* **GitLab:** `https://<your address>/v1/webhooks/gitlab`, with `GITLAB_WEBHOOK_SECRET` as the secret token. Select *Issues*, *Comments*, *Merge request* and *Pipeline* events.
* **Bitbucket:** `https://<your address>/v1/webhooks/bitbucket`, with `BITBUCKET_WEBHOOK_SECRET` as the secret. Select the pull request triggers *Created*, *Updated*, *Approved*, *Changes request created*, *Merged*, *Declined* and *Comment created*, and the repository triggers *Build status created* and *Build status updated*.

**Who can start work.** A pull or merge request from a fork never does. Bitbucket does not say what a comment's author may do, so its comments count only on a **private** repository, where everyone who can comment was given access.
