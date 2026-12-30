"""Governance lists are refused at the save when the platform could not do what they say."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from api.main import app
from api.services.settings import load_org_config, save_org_config
from fastapi.testclient import TestClient
from sandbox_driver.fake_driver import FakeSandboxDriver
from sandbox_driver.k8s_driver import K8sSandboxDriver


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as opened:
        yield opened


def _save(client: TestClient, org: str, config: dict[str, Any], role: str = "admin") -> Any:
    return client.put(
        "/v1/admin/settings/governance",
        json={"config": config, "locked_keys": []},
        headers={"X-Tenant-Org-Id": org, "X-Tenant-User-Id": "a", "X-User-Role": role},
    )


def _messages(response: Any) -> str:
    assert response.status_code == 422, response.text
    return " | ".join(f"{e['key']}: {e['message']}" for e in response.json()["detail"])


def test_a_pattern_the_cluster_cannot_enforce_is_refused_there_and_only_there(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = f"org_{uuid.uuid4().hex[:8]}"
    driver = FakeSandboxDriver()
    monkeypatch.setattr(app.state, "sandbox_driver", driver)
    listed = {"egress_allowlist": ["*.example.com", "pypi.org", "203.0.113.0/24"]}
    assert _save(client, org, listed).status_code == 200

    monkeypatch.setattr(driver, "supports_host_patterns", K8sSandboxDriver.supports_host_patterns)
    added = {"egress_allowlist": [*listed["egress_allowlist"], "*.example.org"]}
    refused = _messages(_save(client, org, added))
    assert "'*.example.org' cannot be enforced on Kubernetes" in refused
    assert "*.example.com" not in refused
    # What was stored before still lets the rest of the list be edited.
    kept = {"egress_allowlist": ["*.example.com", "files.example.org"]}
    assert _save(client, org, kept).status_code == 200


@pytest.mark.parametrize("entry", ["https://pypi.org", "pypi.org:443", "pypi.org/simple", "a b"])
def test_an_entry_that_would_allow_nothing_is_refused(client: TestClient, entry: str) -> None:
    org = f"org_{uuid.uuid4().hex[:8]}"
    assert "is not a host name" in _messages(_save(client, org, {"egress_allowlist": [entry]}))


def test_redaction_patterns_keep_their_commas_and_dangerous_ones_are_refused(
    client: TestClient,
) -> None:
    org = f"org_{uuid.uuid4().hex[:8]}"
    saved = _save(client, org, {"redaction_patterns": "EMP\\d{1,3}\nBUILD-\\d+"})
    assert saved.json()["config"]["redaction_patterns"] == [r"EMP\d{1,3}", r"BUILD-\d+"]
    for pattern, reason in (
        ("(", "not a valid regular expression"),
        (r"(?<=x)\d+", "look-around"),
        ("x*", "matches an empty text"),
    ):
        refused = _messages(_save(client, org, {"redaction_patterns": [pattern]}))
        assert refused.startswith("redaction_patterns:") and reason in refused
    # Two values once: taken as one, neither would be redacted any more.
    joined = _messages(_save(client, org, {"redaction_patterns": r"tok-\d+,key-\d+"}))
    assert joined.startswith("redaction_patterns:") and "send a list" in joined
    assert _save(client, org, {}, role="member").status_code == 403


def test_a_pattern_stored_by_an_earlier_version_does_not_block_other_edits(
    client: TestClient,
) -> None:
    org = f"org_{uuid.uuid4().hex[:8]}"
    db, old = app.state.db_manager, r"(?<=badge )\d+"
    assert client.portal is not None
    # The first request of an organization creates it.
    assert _save(client, org, {}).status_code == 200
    client.portal.call(save_org_config, db, org, "governance", {"redaction_patterns": [old]}, [])
    assert _save(client, org, {"redaction_patterns": [old, "NEW"]}).status_code == 200
    stored, _ = client.portal.call(load_org_config, db, org, "governance")
    assert stored["redaction_patterns"] == [old, "NEW"]
