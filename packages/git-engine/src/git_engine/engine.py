"""Git Engine implementing GitEngineProtocol with Co-Authoring, Signing, and Webhooks."""

import copy
import fnmatch
import hashlib
import hmac
import json
import logging
import shlex
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from sandbox_driver.workspace import resolve_repository_dir, switch_branch_command

from git_engine.bitbucket import BitbucketHost
from git_engine.config import GitEngineSettings
from git_engine.github_triggers import parse_github_trigger, payload_installation
from git_engine.gitlab import GitLabHost
from git_engine.mentions import addresses_agent
from git_engine.publish import BranchPublisher, OtherForge, PublishError, installation_on
from git_engine.pull_requests import open_github_pull_request
from git_engine.trailers import format_commit_message
from specifications.interfaces.automation import TriggerEvent
from specifications.interfaces.git import (
    CommitSpec,
    GitEngineProtocol,
    NothingToCommitError,
    OpenedPullRequest,
    PublishResult,
    PublishSpec,
    PullRequestSpec,
    PushEvent,
    RepoEvent,
    WebhookTrigger,
)
from specifications.interfaces.git_host import FORGE_LABELS, ForgeApiProtocol
from specifications.interfaces.sandbox import ExecResult, SandboxDriverProtocol

logger = logging.getLogger(__name__)

COMMIT_TIMEOUT_SECONDS = 900
_NOTHING_TO_COMMIT = "majordome:nothing-to-commit"
# A merge that changes no file is still to be committed.
_NOTHING_STAGED = 'git diff --cached --quiet && [ ! -f "$(git rev-parse --git-path MERGE_HEAD)" ]'

# A person with access to more than a thousand installations of one App is not expected.
MAX_INSTALLATION_PAGES = 10

# GitHub `author_association` values that imply write access to the repository.
_TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def pick_installation(installations: Sequence[tuple[int, str]], repo: str | None) -> int | None:
    """The mapped installation to use for ``owner/name``: the one on that owner's account, else
    the only one there is; ``None`` when none is mapped or the choice would be a guess."""
    installation = installation_on(installations, repo or "")
    if installation is not None:
        return installation
    return installations[0][0] if len(installations) == 1 else None


async def _github_json(
    client: httpx.AsyncClient, url: str, params: dict[str, int] | None = None
) -> dict[str, Any] | None:
    res = await client.get(url, params=params)
    if res.status_code != 200:
        logger.warning("GitHub answered %s for %s: %s", res.status_code, url, res.text[:200])
        return None
    body = res.json()
    return body if isinstance(body, dict) else None


async def _listed_account(
    client: httpx.AsyncClient, api: str, installation_id: int
) -> dict[str, Any] | None:
    """The account of ``installation_id`` among those the client's user token reaches."""
    for page in range(1, MAX_INSTALLATION_PAGES + 1):
        body = await _github_json(
            client, f"{api}/user/installations", {"per_page": 100, "page": page}
        )
        listed = (body or {}).get("installations") or []
        for item in listed:
            if int(item.get("id") or 0) == installation_id:
                return item.get("account") or None
        if len(listed) < 100:
            break
    return None


class GitEngine(GitEngineProtocol):
    """Governs Git operations, commit signing, and GitHub event ingestion."""

    def __init__(
        self,
        driver: SandboxDriverProtocol | None = None,
        settings: GitEngineSettings | None = None,
    ) -> None:
        self.driver = driver
        self.settings = settings or GitEngineSettings.from_env()
        # The forges besides GitHub, by kind.
        self.forges: dict[str, ForgeApiProtocol] = {
            "gitlab": GitLabHost(),
            "bitbucket": BitbucketHost(),
        }

    def with_webhook_secret(self, secret: str) -> "GitEngine":
        """This engine, verifying GitHub webhooks with ``secret`` (an organization's own)."""
        engine = copy.copy(self)
        engine.settings = replace(
            self.settings, github_webhook_secret=secret, allow_unsigned_webhooks=False
        )
        return engine

    def forge_of(self, remote_url: str) -> ForgeApiProtocol | None:
        """The forge besides GitHub a repository's URL is on, if any."""
        return next((f for f in self.forges.values() if f.owns(remote_url)), None)

    async def create_commit(
        self,
        session_id: str,
        spec: CommitSpec,
    ) -> str:
        """
        Formats commit message with Co-authored-by trailers, executes signing,
        and creates commit in sandbox workspace. Returns commit SHA.
        """
        formatted_message = format_commit_message(spec.message, spec.co_authors)

        if not self.driver:
            # Fallback mock SHA if no driver attached
            sha = hashlib.sha1(formatted_message.encode("utf-8")).hexdigest()
            return sha

        # The repository is resolved, never created: committing in a folder that is not a
        # repository used to `git init` /workspace and swallow the real clone as a gitlink.
        repository = await resolve_repository_dir(self.driver, session_id, spec.path or None)

        async def run(command: str, timeout_seconds: int = 120) -> ExecResult:
            assert self.driver is not None
            return await self.driver.exec_command(
                session_id, command, workdir=repository, timeout_seconds=timeout_seconds
            )

        # The caller's (policy-resolved) identity, else this deployment's own bot.
        committer_name = spec.committer_name or self.settings.bot_author_name
        committer_email = spec.committer_email or self.settings.bot_author_email
        author_name = spec.author_name or committer_name
        author_email = spec.author_email or committer_email
        await run(
            f"git config user.name {shlex.quote(committer_name)} && "
            f"git config user.email {shlex.quote(committer_email)}"
        )
        if spec.branch:
            checkout = await run(switch_branch_command(spec.branch))
            if checkout.exit_code != 0:
                raise RuntimeError(
                    f"nothing was committed: could not switch to {spec.branch}: "
                    f"{checkout.stderr.strip()}"
                )
        staged = await run("git add -A")
        if staged.exit_code != 0:
            raise RuntimeError(f"git add failed: {staged.stderr.strip()}")

        # Never signed here: the sandbox holds no key. ``gpg_key`` commits are signed on the
        # platform when the branch is published (``host_repo.HostRepository.resign``).
        env_prefix = (
            f"GIT_AUTHOR_NAME={shlex.quote(author_name)} "
            f"GIT_AUTHOR_EMAIL={shlex.quote(author_email)} "
        )
        amend = " --amend" if spec.amend else ""
        commit = f"{env_prefix}git commit{amend} --no-gpg-sign -m {shlex.quote(formatted_message)}"
        if not spec.amend:
            commit = f"if {_NOTHING_STAGED}; then echo {_NOTHING_TO_COMMIT}; else {commit}; fi"
        # The repository's own hooks run here, and may lint or test the change.
        res = await run(commit, timeout_seconds=COMMIT_TIMEOUT_SECONDS)
        if res.exit_code != 0:
            said = "\n".join(part for part in (res.stdout.strip(), res.stderr.strip()) if part)
            raise RuntimeError(f"git commit failed (exit {res.exit_code}): {said}")
        head = (await run("git rev-parse HEAD")).stdout.strip()
        if res.stdout.strip() == _NOTHING_TO_COMMIT:
            raise NothingToCommitError(head)
        return head

    def generate_app_jwt(self) -> str:
        """Generates an RS256 JWT for GitHub App authentication valid for 10 minutes."""
        if not self.settings.github_app_id or not self.settings.github_app_private_key:
            raise ValueError("github_app_id and github_app_private_key must be configured")

        now = int(time.time())
        payload = {
            "iat": now - 60,  # 60s in the past to prevent clock drift issues
            "exp": now + (10 * 60),  # 10 minutes max expiration
            "iss": self.settings.github_app_id,
        }
        pem_key = self.settings.github_app_private_key
        # Handle cases where PEM was escaped with newlines in env vars
        if "\\n" in pem_key:
            pem_key = pem_key.replace("\\n", "\n")

        return jwt.encode(payload, pem_key, algorithm="RS256")

    async def get_github_access_token(
        self,
        repo: str | None = None,
        permissions: dict[str, str] | None = None,
        repositories: list[str] | None = None,
        installation_id: int | None = None,
        inherit_permissions: bool = False,
        repository_ids: list[int] | None = None,
    ) -> str | None:
        """A GitHub App installation token scoped to ``permissions``, or ``None``.

        ``inherit_permissions`` asks for whatever the installation was granted (asking for a
        permission it lacks makes GitHub refuse the token), still limited to ``repositories``.

        There is no deployment-wide token: work for an organization uses its mapped App
        installation or its member's own linked account, never a credential shared by tenants.
        """
        if not (self.settings.github_app_id and self.settings.github_app_private_key):
            return None

        try:
            app_jwt = self.generate_app_jwt()
            headers = {
                "Authorization": f"Bearer {app_jwt}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }

            async with httpx.AsyncClient(timeout=15.0) as client:
                if installation_id is None and not self.settings.allow_unmapped_installations:
                    # An installation belongs to whoever mapped it; guessing one from a
                    # repository name or taking the first would cross organizations.
                    logger.info("No GitHub App installation is mapped for this request")
                    return None
                # If specific repo provided, find installation for that repo
                if installation_id is None and repo and "/" in repo:
                    owner_repo = repo.strip()
                    res = await client.get(
                        f"{self.settings.github_api_url.rstrip('/')}/repos/{owner_repo}/installation",
                        headers=headers,
                    )
                    if res.status_code == 200:
                        installation_id = res.json().get("id")

                # If no specific repo or repo installation lookup failed, query all app installations
                if not installation_id:
                    res = await client.get(
                        f"{self.settings.github_api_url.rstrip('/')}/app/installations",
                        headers=headers,
                    )
                    if res.status_code == 200:
                        installations = res.json()
                        if installations and isinstance(installations, list):
                            if len(installations) == 1:
                                installation_id = installations[0].get("id")
                            elif len(installations) > 1:
                                logger.warning(
                                    "Multiple installations (%d) found for GitHub App %s; refusing ambiguous fallback",
                                    len(installations),
                                    self.settings.github_app_id,
                                )

                if not installation_id:
                    logger.warning(
                        "No installations found for GitHub App %s", self.settings.github_app_id
                    )
                    return None

                # Mint an installation access token with requested or default scopes
                token_perms = (
                    permissions
                    or self.settings.github_app_permissions
                    or {
                        "contents": "read",
                        "pull_requests": "read",
                    }
                )
                payload: dict[str, Any] = (
                    {} if inherit_permissions else {"permissions": token_perms}
                )
                # Least privilege: restrict the token to the named repositories, by name or by
                # the permanent id a renamed repository keeps.
                limits = (("repositories", repositories), ("repository_ids", repository_ids))
                payload |= {key: named for key, named in limits if named}

                token_res = await client.post(
                    f"{self.settings.github_api_url.rstrip('/')}/app/installations/{installation_id}/access_tokens",
                    headers=headers,
                    json=payload,
                )
                if token_res.status_code in (200, 201):
                    token_data = token_res.json()
                    token = str(token_data["token"]) if "token" in token_data else None
                    if token:
                        logger.info(
                            "Generated dynamic GitHub App token for installation %d with scopes: %s",
                            installation_id,
                            token_perms,
                        )
                    return token
                else:
                    logger.warning(
                        "Failed to create GitHub App installation token (%d): %s",
                        token_res.status_code,
                        token_res.text,
                    )
        except Exception as ex:
            logger.warning("Error generating dynamic GitHub App access token: %s", ex)

        return None

    async def get_installation_account(self, installation_id: int) -> str | None:
        """The account login an installation belongs to, or ``None`` if GitHub does not know it.

        Proves the installation id the browser brought back is a real installation of *this*
        App before it is mapped to an organization.
        """
        if not (self.settings.github_app_id and self.settings.github_app_private_key):
            return None
        headers = {
            "Authorization": f"Bearer {self.generate_app_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.get(
                f"{self.settings.github_api_url.rstrip('/')}/app/installations/{installation_id}",
                headers=headers,
            )
        if res.status_code != 200:
            # Kept in the logs: the caller only says the installation is unknown, and the reason
            # (not created yet, wrong App, bad credentials, rate limit) is GitHub's answer.
            logger.warning(
                "GitHub answered %s for installation %s: %s",
                res.status_code,
                installation_id,
                res.text[:200],
            )
            return None
        login = (res.json().get("account") or {}).get("login")
        return str(login) if login else None

    async def user_owns_installation(self, user_token: str, installation_id: int) -> bool:
        """Whether ``user_token``'s person owns the account ``installation_id`` is on: that user
        account, or an organization they are an owner of.

        ``GET /user/installations`` also lists an installation for anyone who can merely read one
        of its repositories, so being listed is only where the check starts.
        """
        headers = {
            "Authorization": f"Bearer {user_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        api = self.settings.github_api_url.rstrip("/")
        async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
            account = await _listed_account(client, api, installation_id)
            if account is None:
                return False
            if account.get("type") == "User":
                me = await _github_json(client, f"{api}/user")
                return me is not None and me.get("id") == account.get("id") is not None
            membership = await _github_json(
                client, f"{api}/user/memberships/orgs/{quote(str(account.get('login')), safe='')}"
            )
        return (
            membership is not None
            and membership.get("state") == "active"
            and membership.get("role") == "admin"
        )

    async def publish_branch(self, session_id: str, spec: PublishSpec) -> PublishResult:
        """Publish the working branch: a push, or GitHub-signed commits created through the API.
        A repository on another forge is pushed with the turn's credential for it."""
        if not self.driver:
            raise PublishError("There is no sandbox to publish from.")

        publisher = BranchPublisher(
            self.driver,
            self.settings.github_api_url,
            self._mint_write_token,
            git_base_url=self.settings.git_base_url or None,
            others=tuple(
                OtherForge(kind, forge.web_url, forge.git_login)
                for kind, forge in self.forges.items()
            ),
        )
        return await publisher.publish(session_id, spec)

    async def _mint_write_token(self, repository: str, installation_id: int | None) -> str | None:
        """An App token that can publish to ``repository``, and to no other."""
        return await self.get_github_access_token(
            repo=repository,
            permissions={"contents": "write", "pull_requests": "write"},
            repositories=[repository.rsplit("/", 1)[-1]],
            installation_id=installation_id,
        )

    async def open_pull_request(
        self, published: PublishResult, publish: PublishSpec, request: PullRequestSpec
    ) -> OpenedPullRequest:
        """Open a pull request for a published branch through the forge's API, or find the one it
        already has. A pull request URL is never invented: this raises instead."""
        if published.forge == "github":
            opened = await open_github_pull_request(
                self.settings.github_api_url, published, publish, request, self._mint_write_token
            )
            logger.info("Pull request %s: %s", "opened" if opened.created else "found", opened.url)
            return opened
        if request.repository and request.repository != published.repository:
            raise RuntimeError("Opening it in another repository is available on GitHub only")
        label = FORGE_LABELS[published.forge]
        token = publish.forge_tokens.get(published.forge)
        if not token:
            raise RuntimeError(f"No {label} credential is available: add a {label} token")
        change = await self.forges[published.forge].open_change_request(
            published.repository,
            head=published.branch,
            base=request.base or published.default_branch or publish.default_branch,
            title=request.title,
            body=request.body,
            token=token,
        )
        logger.info("Opened a change request on %s: %s", label, change.url)
        return OpenedPullRequest(change.url)

    async def handle_webhook(
        self,
        raw_body: bytes,
        headers: dict[str, Any],
    ) -> WebhookTrigger | None:
        """
        Verifies HMAC signature, extracts event, and returns trigger object
        if action should start or resume an agent session.
        """
        header_map = {k.lower(): v for k, v in headers.items()}
        self._verify_webhook_signature(raw_body, header_map.get("x-hub-signature-256"))

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as err:
            logger.warning("Failed to parse webhook JSON payload: %s", err)
            return None

        repo_name = str(payload.get("repository", {}).get("full_name", ""))
        if self.settings.allowed_repos and not any(
            fnmatch.fnmatchcase(repo_name, pattern) for pattern in self.settings.allowed_repos
        ):
            logger.info("Ignoring webhook for non-allowlisted repository %s", repo_name)
            return None

        event_name = header_map.get("x-github-event", "")
        if event_name == "issues":
            return self._issue_trigger(payload)
        if event_name == "issue_comment":
            return self._issue_comment_trigger(payload)
        if event_name == "pull_request":
            return _pull_request_trigger(payload)
        return None

    def trigger_event(self, raw_body: bytes, headers: dict[str, Any]) -> TriggerEvent | None:
        """The event a verified webhook offers the organization's triggers (None for an event
        no trigger takes, or a repository outside ``GITHUB_ALLOWED_REPOS``)."""
        header_map = {k.lower(): v for k, v in headers.items()}
        self._verify_webhook_signature(raw_body, header_map.get("x-hub-signature-256"))
        event = parse_github_trigger(raw_body, headers)
        if event is None or (
            self.settings.allowed_repos
            and not any(
                fnmatch.fnmatchcase(event.repository, pattern.lower())
                for pattern in self.settings.allowed_repos
            )
        ):
            return None
        return event

    def parse_repo_event(self, raw_body: bytes, headers: dict[str, Any]) -> RepoEvent | None:
        """What a verified webhook reports about a repository, whether or not it triggers a run."""
        header_map = {k.lower(): v for k, v in headers.items()}
        self._verify_webhook_signature(raw_body, header_map.get("x-hub-signature-256"))
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        repo_name = str(payload.get("repository", {}).get("full_name", ""))
        if self.settings.allowed_repos and not any(
            fnmatch.fnmatchcase(repo_name, pattern) for pattern in self.settings.allowed_repos
        ):
            return None
        parser = _EVENT_PARSERS.get(header_map.get("x-github-event", ""))
        return parser(payload) if parser else None

    def parse_push_event(self, raw_body: bytes, headers: dict[str, Any]) -> PushEvent | None:
        """The branch a verified ``push`` webhook moved (None for another event, a tag, a
        deleted branch or a repository outside ``GITHUB_ALLOWED_REPOS``)."""
        header_map = {k.lower(): v for k, v in headers.items()}
        self._verify_webhook_signature(raw_body, header_map.get("x-hub-signature-256"))
        if header_map.get("x-github-event") != "push":
            return None
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        return _push_event(payload, self.settings.allowed_repos)

    def _verify_webhook_signature(self, raw_body: bytes, signature: str | None) -> None:
        """Verify the HMAC SHA-256 signature.

        Without a configured secret every webhook is rejected (fail closed) unless unsigned
        webhooks are explicitly allowed.
        """
        secret = self.settings.github_webhook_secret
        if not secret and not self.settings.allow_unsigned_webhooks:
            raise ValueError("GITHUB_WEBHOOK_SECRET is not configured; unsigned webhooks rejected")
        if not secret:
            return
        if not signature:
            raise ValueError("Missing X-Hub-Signature-256 header")
        expected = (
            "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        )
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid webhook HMAC signature")

    def _issue_trigger(self, payload: dict[str, Any]) -> WebhookTrigger | None:
        """``issues.labeled`` with the trigger label (``ai-fix`` by default)."""
        if payload.get("action") != "labeled":
            return None
        if payload.get("label", {}).get("name", "") != self.settings.github_trigger_label:
            return None
        issue = payload.get("issue", {})
        issue_number = issue.get("number", 0)
        title = issue.get("title", "")
        body = issue.get("body") or ""
        return _github_trigger(
            payload,
            event_type="issues.labeled",
            number=issue_number,
            branch_name=f"agent/issue-{issue_number}-fix",
            prompt_text=f"Issue #{issue_number}: {title}\n\n{body}".strip(),
        )

    def _issue_comment_trigger(self, payload: dict[str, Any]) -> WebhookTrigger | None:
        """A comment that addresses the agent, or any comment on an issue carrying the label."""
        if payload.get("action") != "created":
            return None
        comment = payload.get("comment", {})
        # Only repository insiders may steer the agent: a stranger's comment on a public
        # repo is untrusted input that must not start or resume a run.
        if comment.get("author_association") not in _TRUSTED_ASSOCIATIONS:
            return None
        comment_body = comment.get("body", "")
        issue = payload.get("issue", {})
        issue_labels = [
            label.get("name", "") for label in issue.get("labels", []) if isinstance(label, dict)
        ]
        is_addressed = addresses_agent(comment_body)
        if not (is_addressed or self.settings.github_trigger_label in issue_labels):
            return None
        issue_number = issue.get("number", 0)
        return _github_trigger(
            payload,
            event_type="issue_comment.created",
            number=issue_number,
            branch_name=f"agent/issue-{issue_number}-fix",
            prompt_text=comment_body,
        )


def _github_trigger(
    payload: dict[str, Any], *, event_type: str, number: int, branch_name: str, prompt_text: str
) -> WebhookTrigger:
    return WebhookTrigger(
        provider="github",
        installation_id=payload_installation(payload),
        event_type=event_type,
        repo_full_name=payload.get("repository", {}).get("full_name", "unknown/repo"),
        issue_or_pr_number=number,
        sender_login=payload.get("sender", {}).get("login", "unknown"),
        branch_name=branch_name,
        prompt_text=prompt_text,
    )


def _pull_request_trigger(payload: dict[str, Any]) -> WebhookTrigger | None:
    if payload.get("action") not in ("opened", "synchronize", "labeled"):
        return None
    pr = payload.get("pull_request", {})
    if pr.get("author_association") not in _TRUSTED_ASSOCIATIONS:
        return None
    pr_number = pr.get("number", 0)
    title = pr.get("title", "")
    body = pr.get("body") or ""
    return _github_trigger(
        payload,
        event_type="pull_request",
        number=pr_number,
        branch_name=pr.get("head", {}).get("ref", f"pr-{pr_number}"),
        prompt_text=f"Pull Request #{pr_number}: {title}\n\n{body}".strip(),
    )


def _repo_event(payload: dict[str, Any], **fields: Any) -> RepoEvent:
    return RepoEvent(
        repo_full_name=str(payload.get("repository", {}).get("full_name", "")).lower(),
        actor=str(payload.get("sender", {}).get("login", "")),
        installation_id=payload_installation(payload),
        **fields,
    )


def _push_event(payload: dict[str, Any], allowed_repos: Sequence[str]) -> PushEvent | None:
    ref = str(payload.get("ref") or "")
    after = str(payload.get("after") or "")
    repository = str((payload.get("repository") or {}).get("full_name") or "")
    if not ref.startswith("refs/heads/") or not repository or payload.get("deleted") or not after:
        return None
    if allowed_repos and not any(fnmatch.fnmatchcase(repository, p) for p in allowed_repos):
        return None
    return PushEvent(
        repo_full_name=repository.lower(),
        branch=ref.removeprefix("refs/heads/"),
        head_sha=after,
        installation_id=payload_installation(payload),
    )


def _pull_request_event(payload: dict[str, Any]) -> RepoEvent | None:
    pr = payload.get("pull_request", {})
    if payload.get("action") == "synchronize":
        return _repo_event(
            payload,
            kind="pull_request.synchronized",
            summary=f"New commits on pull request #{pr.get('number')}.",
            pr_numbers=(int(pr.get("number", 0)),),
            branch=pr.get("head", {}).get("ref"),
            head_sha=str(pr.get("head", {}).get("sha") or ""),
            before_sha=str(payload.get("before") or ""),
            trusted=True,
        )
    if payload.get("action") == "reopened":
        return _repo_event(
            payload,
            kind="pull_request.reopened",
            summary=f"Pull request #{pr.get('number')} was opened again.",
            pr_numbers=(int(pr.get("number", 0)),),
            trusted=True,
        )
    if payload.get("action") != "closed":
        return None
    merged = bool(pr.get("merged"))
    return _repo_event(
        payload,
        kind="pull_request.closed",
        summary=f"Pull request #{pr.get('number')} was {'merged' if merged else 'closed without merging'}.",
        pr_numbers=(int(pr.get("number", 0)),),
        branch=pr.get("head", {}).get("ref"),
        url=pr.get("html_url", ""),
        outcome="merged" if merged else "closed",
        ends_watch=True,
        trusted=True,
    )


def _check_suite_event(payload: dict[str, Any]) -> RepoEvent | None:
    suite = payload.get("check_suite", {})
    if payload.get("action") != "completed" or not suite.get("conclusion"):
        return None
    conclusion = str(suite["conclusion"])
    app = suite.get("app", {}).get("name", "CI")
    return _repo_event(
        payload,
        kind="check_suite.completed",
        summary=f"{app} checks finished: {conclusion} (commit {str(suite.get('head_sha', ''))[:7]}).",
        pr_numbers=tuple(int(pr["number"]) for pr in suite.get("pull_requests", [])),
        branch=suite.get("head_branch"),
        outcome=conclusion,
        trusted=True,
        head_sha=str(suite.get("head_sha") or ""),
    )


def _status_event(payload: dict[str, Any]) -> RepoEvent | None:
    """A commit status, how CI that predates checks reports."""
    state = str(payload.get("state") or "")
    sha = str(payload.get("sha") or "")
    if state not in ("success", "failure", "error") or not sha:
        return None
    branches = payload.get("branches") or []
    heads = [b for b in branches if (b.get("commit") or {}).get("sha") == sha]
    context = str(payload.get("context") or "CI")[:200]
    return _repo_event(
        payload,
        kind="status.completed",
        summary=f"{context} status: {state} (commit {sha[:7]}).",
        branch=str(heads[0].get("name") or "") if heads else None,
        url=str(payload.get("target_url") or ""),
        outcome="success" if state == "success" else "failure",
        trusted=True,
        head_sha=sha,
    )


def _review_event(payload: dict[str, Any]) -> RepoEvent | None:
    if payload.get("action") != "submitted":
        return None
    review, pr = payload.get("review", {}), payload.get("pull_request", {})
    state = str(review.get("state", "")).lower()
    reviewer = review.get("user", {}).get("login", "someone")
    return _repo_event(
        payload,
        kind="review.submitted",
        summary=f"{reviewer} reviewed pull request #{pr.get('number')}: {state}.\n{review.get('body') or ''}".strip(),
        pr_numbers=(int(pr.get("number", 0)),),
        branch=pr.get("head", {}).get("ref"),
        url=review.get("html_url", ""),
        outcome=state,
        trusted=review.get("author_association") in _TRUSTED_ASSOCIATIONS,
        mentions_agent=addresses_agent(str(review.get("body") or "")),
        text=str(review.get("body") or ""),
    )


def _comment_event(payload: dict[str, Any]) -> RepoEvent | None:
    """A comment on a pull request (an issue comment on an issue that is a pull request)."""
    if payload.get("action") != "created":
        return None
    comment = payload.get("comment", {})
    issue = payload.get("issue") or payload.get("pull_request") or {}
    if "issue" in payload and "pull_request" not in issue:
        return None
    author = comment.get("user", {}).get("login", "someone")
    return _repo_event(
        payload,
        kind="comment.created",
        summary=f"{author} commented on pull request #{issue.get('number')}:\n{comment.get('body') or ''}".strip(),
        pr_numbers=(int(issue.get("number", 0)),),
        url=comment.get("html_url", ""),
        trusted=comment.get("author_association") in _TRUSTED_ASSOCIATIONS,
        mentions_agent=addresses_agent(str(comment.get("body") or "")),
        text=str(comment.get("body") or ""),
    )


def _workflow_run_event(payload: dict[str, Any]) -> RepoEvent | None:
    run = payload.get("workflow_run", {})
    if payload.get("action") != "completed" or not run.get("conclusion"):
        return None
    conclusion = str(run["conclusion"])
    name = run.get("name") or "Workflow"
    head_sha = str(run.get("head_sha") or "")
    pr_numbers = tuple(int(pr["number"]) for pr in run.get("pull_requests", []) if "number" in pr)
    return _repo_event(
        payload,
        kind="workflow_run.completed",
        summary=f"{name} workflow finished: {conclusion} (commit {head_sha[:7]}).",
        pr_numbers=pr_numbers,
        branch=run.get("head_branch"),
        url=run.get("html_url", ""),
        outcome=conclusion,
        trusted=True,
        head_sha=head_sha,
    )


def _check_run_event(payload: dict[str, Any]) -> RepoEvent | None:
    run = payload.get("check_run", {})
    if payload.get("action") != "completed" or not run.get("conclusion"):
        return None
    conclusion = str(run["conclusion"])
    name = run.get("name") or "Check"
    head_sha = str(run.get("head_sha") or "")
    prs = run.get("pull_requests") or (run.get("check_suite") or {}).get("pull_requests", [])
    pr_numbers = tuple(int(pr["number"]) for pr in prs if "number" in pr)
    branch = (run.get("check_suite") or {}).get("head_branch")
    return _repo_event(
        payload,
        kind="check_run.completed",
        summary=f"{name} check finished: {conclusion} (commit {head_sha[:7]}).",
        pr_numbers=pr_numbers,
        branch=branch,
        url=run.get("html_url", ""),
        outcome=conclusion,
        trusted=True,
        head_sha=head_sha,
    )


_EVENT_PARSERS = {
    "pull_request": _pull_request_event,
    "check_suite": _check_suite_event,
    "workflow_run": _workflow_run_event,
    "check_run": _check_run_event,
    "status": _status_event,
    "pull_request_review": _review_event,
    "issue_comment": _comment_event,
    "pull_request_review_comment": _comment_event,
}
