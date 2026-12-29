# Git Engine (`packages/git-engine`)

The **Git Engine** governs all repository interactions, branch management, commit attribution, cryptographic commit signing, and automated GitHub event ingestion (webhooks).

---

## 1. Features
* **Co-Author Attribution:** Automatically appends standard Git trailers (`Co-authored-by: Name <email>`) honoring human engineers and the Majordome Bot.
* **Cryptographic Commit Signing:**
  * **GitHub App API Mode:** creates the branch's new commits again through GitHub's Git Data API, which signs them as the App, whatever they hold (merges, modes, links, submodules); the branch moves once, at the end.
  * **GPG Key Mode:** re-creates the session's own commits signed with the member's key, on the platform; the key never enters a sandbox.
* **GitHub Webhook Ingestion:**
  * Validates HMAC SHA-256 signatures with constant-time equality check.
  * Listens to `issues.labeled` (`ai-fix`) and `issue_comment.created` (`@Majordome`).
  * Automated Session Resume: Wakes hibernated sandbox containers, mounts persistent volumes, and triggers agent turns without duplicating resources.
* **Push events:** `GitEngine.parse_push_event` reports the branch a signed `push` webhook moved (tags and deleted branches are ignored), for the external sources that follow it.
* **Repository sources:** `source_reader.GitHubSourceReader` lists a commit's tree and reads blobs over the REST API with a token the caller resolved (no clone, no sandbox); `GitHubSourceWriter` proposes a change to one file as a member: a branch, a commit and a pull request, refused when the file changed since it was read.
* **GitLab and Bitbucket Cloud:** each a `ForgeApiProtocol` (merge and pull requests, discussions, reviews, CI logs, issues, webhooks), pushed to with the turn's own credential.
* **100% Optional Integration:** The platform operates seamlessly with local repositories and scratchpads when GitHub credentials are not present.

---

## 2. Installation & Verification

Installed via the workspace root:
```bash
uv sync
```

Running unit and integration tests:
```bash
uv run pytest tests/unit/test_git_engine.py tests/unit/test_source_reader.py -v
uv run pytest tests/integration/test_git_and_webhook_interoperability.py -v
```

---

## 3. Environment Variables
* `GITHUB_APP_ID`: (Optional) GitHub App ID.
* `GITHUB_APP_PRIVATE_KEY`: (Optional) PEM private key string or path.
* `GITHUB_WEBHOOK_SECRET`: (Optional) HMAC secret for webhook signature verification.
* `GITHUB_TRIGGER_LABEL`: (Optional) Label triggering automated issue fix (defaults to `ai-fix`).
* `GIT_BOT_NAME`: (Optional) Bot committer name (defaults to `Majordome Bot`).
* `GIT_BOT_EMAIL`: (Optional) Bot committer email (defaults to `bot@majordome.internal`).
