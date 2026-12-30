"""The chart gives each process the database, the secrets and nothing in clear."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.chart import NEEDS_HELM, cluster, environment, named, pod, render, secret, template

pytestmark = NEEDS_HELM

PUBLIC_PASSWORD = "postgres_prod_password"
APP_URL = "postgresql+asyncpg://majordome_app:invented-app@pg.internal:5432/majordome"
OWNER_URL = "postgresql+asyncpg://owner:invented-owner@pg.internal:5432/majordome"

EXTERNAL = {
    "my-pg-secret": {"POSTGRES_PASSWORD": "invented/p@ss#word"},
    "my-db-credentials": {"DATABASE_URL": APP_URL, "ADMIN_DATABASE_URL": OWNER_URL},
    "my-integrations": {"GITLAB_TOKEN": "invented-gitlab-token"},
    "my-key": {"ENCRYPTION_MASTER_KEY": "invented-master-key-0123456789abcdef"},
    "my-auth": {"NEXTAUTH_SECRET": "invented-session-secret-0123456789abcdef"},
}

VARIANTS: dict[str, dict[str, Any]] = {
    "bundled": {},
    "bundled, password from a secret": {"postgresql": {"existingSecret": "my-pg-secret"}},
    "urls from a secret": {"backend": {"database": {"existingSecret": "my-db-credentials"}}},
    "own database": {
        "postgresql": {"enabled": False},
        "backend": {"database": {"url": APP_URL, "adminUrl": OWNER_URL}},
    },
    "integrations from a secret": {"integrations": {"existingSecret": "my-integrations"}},
    "key and session secret from secrets": {
        "backend": {"encryption": {"existingSecret": "my-key", "masterKey": ""}},
        "auth": {"existingSecret": "my-auth"},
    },
}


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_api_and_its_migrations_receive_what_they_need(tmp_path: Path, variant: str) -> None:
    documents = render(tmp_path, VARIANTS[variant])
    spec = pod(documents, "backend")
    api = environment(documents, spec["containers"][0], EXTERNAL)
    migrate = environment(documents, spec["initContainers"][0], EXTERNAL)

    for name in ("DATABASE_URL", "ADMIN_DATABASE_URL"):
        assert api[name].startswith("postgresql+asyncpg://"), name
        assert api[name] == migrate[name], name
        assert urlsplit(api[name]).password or api.get("PGPASSWORD"), name
    assert api["ENCRYPTION_MASTER_KEY"] and api["SESSION_SECRET"]
    if variant == "integrations from a secret":
        assert api["GITLAB_TOKEN"] == "invented-gitlab-token"


def _database(documents: list[Any]) -> tuple[dict[str, str], dict[str, str]]:
    """What the bundled database's container and the API are given."""
    postgres = named(documents, "StatefulSet", "t-majordome-postgres")
    server = environment(documents, postgres["spec"]["template"]["spec"]["containers"][0], EXTERNAL)
    api = environment(documents, pod(documents, "backend")["containers"][0], EXTERNAL)
    return server, api


def test_a_password_from_a_secret_is_the_one_the_database_and_the_api_use(tmp_path: Path) -> None:
    server, api = _database(render(tmp_path, {"postgresql": {"existingSecret": "my-pg-secret"}}))

    password = EXTERNAL["my-pg-secret"]["POSTGRES_PASSWORD"]
    assert server["POSTGRES_PASSWORD"] == server["MAJORDOME_APP_DB_PASSWORD"] == password
    assert api["PGPASSWORD"] == password
    assert urlsplit(api["DATABASE_URL"]).password is None


def test_without_a_password_none_is_published_and_each_role_has_its_own(tmp_path: Path) -> None:
    rendered = template(tmp_path)

    assert PUBLIC_PASSWORD not in rendered.stdout
    documents = render(tmp_path)
    server, api = _database(documents)
    admin, app = server["POSTGRES_PASSWORD"], server["MAJORDOME_APP_DB_PASSWORD"]
    assert len(admin) >= 32 and len(app) >= 32 and admin != app
    assert urlsplit(api["DATABASE_URL"]).password == app
    assert urlsplit(api["ADMIN_DATABASE_URL"]).password == admin
    # A renderer that cannot read the cluster (Argo CD) gives the same ones every time.
    assert _database(render(tmp_path))[0] == server


def test_a_given_password_is_used_for_both_roles_as_before(tmp_path: Path) -> None:
    server, api = _database(render(tmp_path, {"postgresql": {"password": "invented-given"}}))

    assert server["POSTGRES_PASSWORD"] == server["MAJORDOME_APP_DB_PASSWORD"] == "invented-given"
    assert urlsplit(api["DATABASE_URL"]).password == "invented-given"


KEY_IN_A_SECRET = {"encryption": {"existingSecret": "my-key", "masterKey": ""}}


@pytest.mark.parametrize(
    ("values", "public"),
    [
        ({"backend": KEY_IN_A_SECRET}, False),
        ({"backend": KEY_IN_A_SECRET, "auth": {"existingSecret": "my-auth"}}, True),
        ({"postgresql": {"syncPasswords": False}}, True),
    ],
    ids=["session secret in the values", "both in secrets", "the server keeps its passwords"],
)
def test_argo_cd_renders_the_same_passwords_every_time(
    tmp_path: Path, values: dict[str, Any], public: bool
) -> None:
    first, second = (render(tmp_path, values) for _ in range(2))

    server = _database(first)[0]
    assert server == _database(second)[0]
    # With nothing secret to derive them from, the one 0.20.0 gave the database that exists.
    assert (server["POSTGRES_PASSWORD"] == PUBLIC_PASSWORD) is public
    assert (server["MAJORDOME_APP_DB_PASSWORD"] == PUBLIC_PASSWORD) is public


def test_a_cluster_that_can_be_read_gets_random_passwords_and_keeps_them(tmp_path: Path) -> None:
    values = {"backend": KEY_IN_A_SECRET, "auth": {"existingSecret": "my-auth"}}
    with cluster(tmp_path) as reading:
        first, second = (_database(render(tmp_path, values, *reading))[0] for _ in range(2))
    held = secret(
        "t-majordome-postgres-passwords",
        POSTGRES_PASSWORD="invented-kept-owner",
        MAJORDOME_APP_DB_PASSWORD="invented-kept-app",
    )
    with cluster(tmp_path, held) as reading:
        kept = _database(render(tmp_path, values, *reading))[0]

    assert len(first["POSTGRES_PASSWORD"]) == 40
    assert first["POSTGRES_PASSWORD"] != second["POSTGRES_PASSWORD"]
    assert kept["POSTGRES_PASSWORD"] == "invented-kept-owner"
    assert kept["MAJORDOME_APP_DB_PASSWORD"] == "invented-kept-app"


@pytest.mark.parametrize(("held", "synced"), [("DATABASE_URL", False), ("SMTP_PASSWORD", True)])
def test_a_url_in_an_extra_secret_leaves_the_roles_as_they_are(
    tmp_path: Path, held: str, synced: bool
) -> None:
    values = {
        "postgresql": {"existingSecret": "my-pg-secret"},
        "backend": {"extraSecretRefs": ["my-extra"]},
    }
    with cluster(tmp_path, secret("my-extra", **{held: APP_URL})) as reading:
        documents = render(tmp_path, values, *reading)

    postgres = named(documents, "StatefulSet", "t-majordome-postgres")
    container = postgres["spec"]["template"]["spec"]["containers"][0]
    assert ("lifecycle" in container) is synced


def test_only_the_backend_may_reach_the_bundled_database(tmp_path: Path) -> None:
    documents = render(tmp_path)

    policy = named(documents, "NetworkPolicy", "t-majordome-postgres")["spec"]
    (rule,) = policy["ingress"]
    backend = named(documents, "Deployment", "t-majordome-backend")["spec"]["selector"]
    assert rule["from"] == [{"podSelector": backend}]
    assert [port["port"] for port in rule["ports"]] == [5432]
    off = render(tmp_path, {"postgresql": {"networkPolicy": {"enabled": False}}})
    assert not [
        d for d in off if d["metadata"]["name"] == "t-majordome-postgres" and "Net" in d["kind"]
    ]


def test_the_database_takes_the_configured_passwords_at_each_start(tmp_path: Path) -> None:
    def hook(values: dict[str, Any]) -> Any:
        postgres = named(render(tmp_path, values), "StatefulSet", "t-majordome-postgres")
        return postgres["spec"]["template"]["spec"]["containers"][0].get("lifecycle")

    assert "init-rls.sql" in str(hook({}))
    # An operator who holds the URLs holds the roles' passwords too.
    assert hook({"backend": {"database": {"existingSecret": "my-db-credentials"}}}) is None
    assert hook({"postgresql": {"syncPasswords": False}}) is None


OWN_DATABASE = {"postgresql": {"enabled": False}, "backend": {"database": {"url": APP_URL}}}


def test_an_own_database_needs_the_schema_owners_url(tmp_path: Path) -> None:
    with cluster(tmp_path) as reading:
        refused = template(tmp_path, OWN_DATABASE, *reading)

    assert refused.returncode != 0
    assert "backend.database.adminUrl is required" in refused.stderr


@pytest.mark.parametrize("reads", [True, False], ids=["helm upgrade", "argo cd"])
def test_a_release_that_runs_with_one_url_still_upgrades(tmp_path: Path, reads: bool) -> None:
    running = secret("t-majordome-secrets", DATABASE_URL=APP_URL, ADMIN_DATABASE_URL=APP_URL)
    with cluster(tmp_path, running) as reading:
        documents = render(tmp_path, OWN_DATABASE, *(reading if reads else ()))

    api = environment(documents, pod(documents, "backend")["containers"][0])
    assert api["DATABASE_URL"] == api["ADMIN_DATABASE_URL"] == APP_URL


@pytest.mark.parametrize("reads", [True, False], ids=["helm upgrade", "argo cd"])
@pytest.mark.parametrize("by", ["extraEnv", "extraSecretRefs"])
def test_an_own_database_url_given_by_hand_still_renders(
    tmp_path: Path, by: str, reads: bool
) -> None:
    """Two ways 0.20.0 installs gave it, without ``backend.database.url``."""
    given: dict[str, Any] = {
        "extraEnv": [{"name": "DATABASE_URL", "value": APP_URL}],
        "extraSecretRefs": ["my-db-credentials"],
    }
    values = {"postgresql": {"enabled": False}, "backend": {by: given[by]}}
    held = secret("my-db-credentials", **EXTERNAL["my-db-credentials"])
    with cluster(tmp_path, held) as reading:
        documents = render(tmp_path, values, *(reading if reads else ()))

    spec = pod(documents, "backend")
    for container in (spec["containers"][0], spec["initContainers"][-1]):
        assert environment(documents, container, EXTERNAL)["DATABASE_URL"] == APP_URL


@pytest.mark.parametrize(
    "database",
    [{}, {"url": APP_URL}],
    ids=["no url anywhere", "no owner url anywhere"],
)
def test_an_extra_secret_without_the_url_does_not_stand_for_it(
    tmp_path: Path, database: dict[str, str]
) -> None:
    values = {
        "postgresql": {"enabled": False},
        "backend": {"database": database, "extraSecretRefs": ["my-extra"]},
    }
    with cluster(tmp_path, secret("my-extra", SMTP_PASSWORD="invented")) as reading:
        refused = template(tmp_path, values, *reading)

    assert refused.returncode != 0
    assert "is required when postgresql.enabled is false" in refused.stderr


def test_a_proxy_password_is_not_written_in_the_configmap(tmp_path: Path) -> None:
    proxy = "http://bot:invented-proxy-password@proxy.internal:3128"
    documents = render(tmp_path, {"backend": {"env": {"HTTPS_PROXY": proxy}}})

    assert proxy not in str([d for d in documents if d["kind"] == "ConfigMap"])
    api = environment(documents, pod(documents, "backend")["containers"][0])
    assert api["HTTPS_PROXY"] == proxy


def test_no_secret_is_written_in_a_workload(tmp_path: Path) -> None:
    secrets = {
        "sessionSecret": "invented-session-0123456789abcdef0123456789",
        "nextauthSecret": "invented-nextauth-0123456789abcdef012345678",
        "oidc": "invented-oidc-client-secret",
        "github": "invented-github-client-secret",
        "google": "invented-google-client-secret",
        "database": "invented-database-password",
    }
    values = {
        "auth": {
            "enabled": True,
            "sessionSecret": secrets["sessionSecret"],
            "nextauthSecret": secrets["nextauthSecret"],
            "oidc": {"issuer": "https://login.example.com", "clientSecret": secrets["oidc"]},
            "github": {"clientId": "g", "clientSecret": secrets["github"]},
            "google": {"clientId": "g", "clientSecret": secrets["google"]},
        },
        "postgresql": {"password": secrets["database"]},
    }
    documents = render(tmp_path, values)

    workloads = [d for d in documents if d["kind"] not in ("Secret",)]
    for name, value in secrets.items():
        assert value not in str(workloads), name
    api = environment(documents, pod(documents, "backend")["containers"][0])
    for variable, name in (
        ("NEXTAUTH_SECRET", "nextauthSecret"),
        ("OIDC_CLIENT_SECRET", "oidc"),
        ("GITHUB_CLIENT_SECRET", "github"),
        ("GOOGLE_CLIENT_SECRET", "google"),
    ):
        assert api[variable] == secrets[name]


@pytest.mark.parametrize(
    ("auth", "issuer"),
    [
        ({"oidc": {"issuer": "https://login.example.com"}}, "https://login.example.com"),
        ({"enabled": False, "oidc": {"issuer": "https://login.example.com"}}, None),
    ],
)
def test_naming_a_provider_offers_it_unless_sign_in_is_switched_off(
    tmp_path: Path, auth: dict[str, Any], issuer: str | None
) -> None:
    documents = render(tmp_path, {"auth": auth})

    api = environment(documents, pod(documents, "backend")["containers"][0])
    assert api.get("OIDC_ISSUER") == issuer


@pytest.mark.parametrize("postgresql", [{}, {"existingSecret": "my-pg-secret"}])
def test_a_url_given_by_hand_reaches_the_migrations_too(
    tmp_path: Path, postgresql: dict[str, Any]
) -> None:
    """The way around the chart that production installs may already take."""
    by_hand = [{"name": "DATABASE_URL", "value": APP_URL}]
    documents = render(tmp_path, {"postgresql": postgresql, "backend": {"extraEnv": by_hand}})
    spec = pod(documents, "backend")

    for container in (spec["containers"][0], spec["initContainers"][-1]):
        assert environment(documents, container, EXTERNAL)["DATABASE_URL"] == APP_URL


def test_production_without_a_database_still_renders_when_asked_for(tmp_path: Path) -> None:
    documents = render(
        tmp_path,
        {
            "postgresql": {"enabled": False},
            "backend": {"env": {"MAJORDOME_ALLOW_IN_MEMORY_STORE": "true"}},
        },
    )
    spec = pod(documents, "backend")

    migrate = environment(documents, spec["initContainers"][-1])

    assert "DATABASE_URL" not in migrate
    assert migrate["MAJORDOME_ALLOW_IN_MEMORY_STORE"] == "true"
