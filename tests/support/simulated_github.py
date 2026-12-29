"""GitHub's repository API over a bare repository, as strict as GitHub's documentation says.

The Git Data API keeps file modes, takes any parents and signs only what an App makes without
naming an author; ``createCommitOnBranch`` signs for anyone, moves its branch, and knows neither
modes nor merges.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import subprocess
import tempfile
from collections.abc import Callable
from typing import Any

import httpx

APP = ("widgets-app[bot]", "1+widgets-app[bot]@users.noreply.github.com")
APP_TOKEN = "ghs_app_installation"


class _Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.response = httpx.Response(status, json={"message": message})


class SimulatedGitHub:
    """``root`` holds ``<owner>/<name>.git``; ``handler`` answers for ``https://api.github.com``."""

    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self.requests: list[httpx.Request] = []
        self.signed: set[str] = set()
        self.pulls: list[dict[str, Any]] = []
        # Answers a request in GitHub's place, to simulate a failure.
        self.intercept: Callable[[httpx.Request], httpx.Response | None] = lambda request: None

    @property
    def tokens(self) -> set[str]:
        return {request.headers["authorization"] for request in self.requests}

    def git(self, repository: str, *args: str, stdin: bytes | None = None, **env: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.root / f"{repository}.git"), *args],
            input=stdin,
            capture_output=True,
            env={**os.environ, **env},
        )
        if done.returncode != 0:
            raise _Refused(422, done.stderr.decode())
        return done.stdout.decode().strip()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if (answer := self.intercept(request)) is not None:
            return answer
        try:
            body = json.loads(request.content) if request.content else {}
            if request.url.path == "/graphql":
                return self._create_commit_on_branch(body["variables"]["input"])
            _, _, owner, name, *rest = request.url.path.split("/", 4)
            repository = f"{owner}/{name}"
            if not (self.root / f"{repository}.git").is_dir():
                raise _Refused(404, "Not Found")
            return self._route(request, repository, rest[0] if rest else "", body)
        except _Refused as refusal:
            return refusal.response

    def _route(
        self, request: httpx.Request, repository: str, path: str, body: dict[str, Any]
    ) -> httpx.Response:
        method = request.method
        if method == "GET" and not path:
            head = self.git(repository, "symbolic-ref", "--short", "HEAD")
            return httpx.Response(200, json={"full_name": repository, "default_branch": head})
        if method == "GET" and path.startswith("git/commits/"):
            self._object(repository, path.rsplit("/", 1)[1], "commit", status=404)
            return httpx.Response(200, json={"sha": path.rsplit("/", 1)[1]})
        if method == "GET" and path.startswith("git/ref/heads/"):
            sha = self._head(repository, path.removeprefix("git/ref/heads/"))
            if not sha:
                raise _Refused(404, "Not Found")
            return httpx.Response(200, json={"object": {"sha": sha}})
        if path == "git/blobs":
            data = base64.b64decode(body["content"], validate=True)
            return self._made(self.git(repository, "hash-object", "-w", "--stdin", stdin=data))
        if path == "git/trees":
            return self._made(self._tree(repository, body))
        if path == "git/commits":
            return self._commit(request, repository, body)
        if path.startswith("git/refs"):
            return self._ref(method, repository, path.removeprefix("git/refs").strip("/"), body)
        if path == "pulls":
            return self._pulls(request, repository, body)
        raise AssertionError(f"unexpected {method} {request.url}")

    @staticmethod
    def _made(sha: str, **more: Any) -> httpx.Response:
        return httpx.Response(201, json={"sha": sha, **more})

    def _object(self, repository: str, sha: str, kind: str, status: int = 422) -> None:
        try:
            found = self.git(repository, "cat-file", "-t", sha)
        except _Refused:
            found = ""
        if found != kind:
            raise _Refused(status, f"{sha} is not a {kind} here")

    def _head(self, repository: str, branch: str) -> str:
        return self.git(
            repository, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}"
        )

    def _tree(self, repository: str, body: dict[str, Any]) -> str:
        with tempfile.TemporaryDirectory() as scratch:
            index = {"GIT_INDEX_FILE": f"{scratch}/index"}
            if base := body.get("base_tree"):
                self._object(repository, base, "tree")
                self.git(repository, "read-tree", base, **index)
            held = self.git(repository, "ls-files", "-z", **index).split("\0")
            for entry in body["tree"]:
                path, mode = entry["path"], entry["mode"]
                if ("sha" in entry) == ("content" in entry):
                    raise _Refused(422, "Must supply either tree.sha or tree.content")
                if "content" in entry:
                    data = entry["content"].encode()
                    sha = self.git(repository, "hash-object", "-w", "--stdin", stdin=data)
                elif entry["sha"] is None:
                    if path not in held:
                        raise _Refused(422, "GitRPC::BadObjectState")
                    gone = f"0 {'0' * 40}\t{path}\0".encode()
                    self.git(repository, "update-index", "-z", "--index-info", stdin=gone, **index)
                    continue
                else:
                    sha = entry["sha"]
                    if mode != "160000":
                        self._object(repository, sha, "blob")
                self.git(
                    repository,
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"{mode},{sha},{path}",
                    **index,
                )
            return self.git(repository, "write-tree", **index)

    def _commit(
        self, request: httpx.Request, repository: str, body: dict[str, Any]
    ) -> httpx.Response:
        by_app = request.headers["authorization"] == f"Bearer {APP_TOKEN}"
        self._object(repository, body["tree"], "tree")
        for parent in body["parents"]:
            self._object(repository, parent, "commit")
        sha = self._write_commit(repository, body["tree"], body["parents"], body["message"], by_app)
        # Naming an author gives up GitHub's signature.
        verified = by_app and not {"author", "committer", "signature"} & set(body)
        if verified:
            self.signed.add(sha)
        return self._made(sha, verification={"verified": verified})

    def _write_commit(
        self, repository: str, tree: str, parents: list[str], message: str, by_app: bool
    ) -> str:
        name, email = APP if by_app else ("Octo Cat", "octo@example.com")
        return self.git(
            repository,
            "commit-tree",
            tree,
            *(argument for parent in parents for argument in ("-p", parent)),
            stdin=message.encode(),
            GIT_AUTHOR_NAME=name,
            GIT_AUTHOR_EMAIL=email,
            GIT_COMMITTER_NAME="GitHub",
            GIT_COMMITTER_EMAIL="noreply@github.com",
        )

    def _ref(self, method: str, repository: str, ref: str, body: dict[str, Any]) -> httpx.Response:
        branch = (ref or body["ref"].removeprefix("refs/")).removeprefix("heads/")
        current = self._head(repository, branch)
        if method == "DELETE":
            self.git(repository, "update-ref", "-d", f"refs/heads/{branch}")
            return httpx.Response(204)
        self._object(repository, body["sha"], "commit")
        if method == "POST" and current:
            raise _Refused(422, "Reference already exists")
        if method == "PATCH" and not body.get("force"):
            merged = self.git(repository, "merge-base", current, body["sha"])
            if merged != current:
                raise _Refused(422, "Update is not a fast forward")
        self.git(repository, "update-ref", f"refs/heads/{branch}", body["sha"])
        return httpx.Response(201 if method == "POST" else 200, json={"object": body})

    def _create_commit_on_branch(self, data: dict[str, Any]) -> httpx.Response:
        repository = data["branch"]["repositoryNameWithOwner"]
        branch = data["branch"]["branchName"]
        head = self._head(repository, branch)
        if head != data["expectedHeadOid"]:
            errors = [{"message": "Expected branch to point to the head"}]
            return httpx.Response(200, json={"errors": errors})
        # The API takes no mode: whatever it writes is an ordinary file.
        entries = [
            {"path": a["path"], "mode": "100644", "sha": self._blob(repository, a["contents"])}
            for a in data["fileChanges"]["additions"]
        ] + [
            {"path": d["path"], "mode": "100644", "sha": None}
            for d in data["fileChanges"]["deletions"]
        ]
        base = self.git(repository, "rev-parse", f"{head}^{{tree}}")
        tree = self._tree(repository, {"base_tree": base, "tree": entries})
        message = "\n\n".join(filter(None, (data["message"]["headline"], data["message"]["body"])))
        sha = self._write_commit(repository, tree, [head], message, by_app=False)
        self.git(repository, "update-ref", f"refs/heads/{branch}", sha)
        self.signed.add(sha)
        return httpx.Response(
            200, json={"data": {"createCommitOnBranch": {"commit": {"oid": sha}}}}
        )

    def _blob(self, repository: str, content: str) -> str:
        data = base64.b64decode(content)
        return self.git(repository, "hash-object", "-w", "--stdin", stdin=data)

    def _pulls(
        self, request: httpx.Request, repository: str, body: dict[str, Any]
    ) -> httpx.Response:
        own = [p for p in self.pulls if p["repository"] == repository]
        if request.method == "GET":
            wanted = dict(request.url.params)
            found = [p for p in own if (p["head"], p["base"]) == (wanted["head"], wanted["base"])]
            return httpx.Response(200, json=found)
        head = body["head"] if ":" in body["head"] else f"{repository.split('/')[0]}:{body['head']}"
        source = f"{head.split(':')[0]}/{body.get('head_repo') or repository.split('/')[1]}"
        if not self._head(source, head.split(":", 1)[1]) or not self._head(
            repository, body["base"]
        ):
            raise _Refused(422, "Validation Failed: head or base is invalid")
        if any((p["head"], p["base"]) == (head, body["base"]) for p in own):
            raise _Refused(422, f"A pull request already exists for {head}.")
        number = len(self.pulls) + 1
        self.pulls.append(
            {
                "repository": repository,
                "number": number,
                "head": head,
                "base": body["base"],
                "title": body["title"],
                "html_url": f"https://github.com/{repository}/pull/{number}",
            }
        )
        return httpx.Response(201, json=self.pulls[-1])
