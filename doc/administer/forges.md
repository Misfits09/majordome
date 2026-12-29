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

**The deployment** may hold one for members without their own and for missions of a team or the organization (`GITLAB_TOKEN`, `BITBUCKET_TOKEN`; Compose: in `.env`; Helm: `integrations`). It reaches every repository it was given, whoever asks: when the deployment serves several organizations, set `FORGE_TOKENS_ORG_ID` to the one it belongs to. See the [configuration reference](/install/configuration).

## Webhooks

Webhooks let sessions follow a pull request and start missions.

* **GitLab:** `https://<your address>/v1/webhooks/gitlab/<organization id>`, with the organization's webhook secret as the secret token. Select *Issues*, *Comments*, *Merge request*, *Pipeline* and *Push* events (pushes let a session hear that its merge request now conflicts).
* **Bitbucket:** `https://<your address>/v1/webhooks/bitbucket/<organization id>`, with the organization's webhook secret as the secret. Select the pull request triggers *Created*, *Updated*, *Approved*, *Changes request created*, *Merged*, *Declined* and *Comment created*, and the repository triggers *Push* (merge conflicts), *Build status created* and *Build status updated*.

## Webhook secrets

Each organization has its own webhook secret. A delivery sent to `/v1/webhooks/<kind>/<organization id>` (`github`, `gitlab`, `bitbucket`, `jira` or `linear`) and signed with it acts in that organization and no other. An administrator makes it, or replaces it, with a call that returns it once:

```bash
curl -X POST https://<your address>/v1/admin/webhook-secret -H "Authorization: Bearer $MAJORDOME_TOKEN"
```

`GET` on the same address says whether one is set and lists the addresses; `DELETE` removes it. There is no screen for this in the cockpit.

**Making a secret moves every hook of that organization, even when it is the only one.** From then on the deployment's secrets no longer open it, so anything still signing with one is refused (`403`): repository or project webhooks of GitHub, GitLab and Bitbucket, Jira and Linear. Give each the new address and the new secret. Only a GitHub App whose installation is mapped to the organization keeps working as it is.

### The deployment's secrets

`GITHUB_WEBHOOK_SECRET`, `GITLAB_WEBHOOK_SECRET`, `BITBUCKET_WEBHOOK_SECRET`, `JIRA_WEBHOOK_SECRET` and `LINEAR_WEBHOOK_SECRET` sign deliveries to the addresses without an organization (`/v1/webhooks/<kind>`). A deployment with one organization needs nothing else. With several:

* they open the default organization (`MAJORDOME_WEBHOOK_ORG_ID`) only: `?org=` naming another one is refused;
* they never open an organization that has its own secret, except as follows;
* a delivery signed with `GITHUB_WEBHOOK_SECRET` that names a GitHub App installation acts in the organization that installation is mapped to, **even when that organization has its own secret**. Whoever holds this secret can write such a delivery themselves, so it is the operator's: never give it to an organization.

**Upgrading with several organizations:** for each one that used `?org=`, make its secret, then change the address and the secret in every project, workspace or tracker that posts for it. Until that is done, `MAJORDOME_WEBHOOK_SHARED_SECRET_ANY_ORG=true` (Compose: in `.env`; Helm: `backend.extraEnv`) accepts `?org=` again. It lets anyone who holds a deployment secret start work in any organization without a secret of its own, so remove it once you have moved.

Whoever was given a deployment secret to configure a project still holds it:

* **`GITHUB_WEBHOOK_SECRET` still opens every organization with a mapped GitHub App installation**, and the default one. Organizations' own secrets do not prevent it. If it was ever shared, replace it: set a new one in the GitHub App's settings, in the deployment and in any repository webhook that still uses it.
* The others still open the default organization. Give it its own secret too (and move its hooks), or change the deployment's secrets in every place the operator configures them.

**Who can start work.** A pull or merge request from a fork never does. On GitLab, a comment or an issue label starts or wakes something only when GitLab's API confirms that its author has at least the *Developer* role on the project. It is asked with the token the run would use (the mission owner's, or the session owner's for a followed merge request, else `GITLAB_TOKEN`); without a token that can list the project's members, or when GitLab does not answer, nothing starts. A mission of a team or the organization therefore needs `GITLAB_TOKEN`. An issue opened without a label starts nothing. Bitbucket does not say what a comment's author may do, so its comments count only on a **private** repository, where everyone who can comment was given access.
