from sandbox_driver.session_env import DEFAULT_SANDBOX_CACHE_ENV, SessionEnvMixin


class DummyDriver(SessionEnvMixin):
    pass


def test_language_caches_on_workspace_volume() -> None:
    driver = DummyDriver()
    env = driver.merged_env("sess_1", None)

    assert env["GOMODCACHE"] == "/workspace/.majordome/cache/go/pkg/mod"
    assert env["GOCACHE"] == "/workspace/.majordome/cache/go/build"
    assert env["UV_CACHE_DIR"] == "/workspace/.majordome/cache/uv"
    assert env["PIP_CACHE_DIR"] == "/workspace/.majordome/cache/pip"
    assert env["PNPM_HOME"] == "/workspace/.majordome/cache/pnpm"
    assert env["CARGO_HOME"] == "/workspace/.majordome/cache/cargo"


def test_language_caches_override_per_call() -> None:
    driver = DummyDriver()
    env = driver.merged_env("sess_1", {"GOCACHE": "/tmp/custom_cache"})

    assert env["GOCACHE"] == "/tmp/custom_cache"
    assert env["GOMODCACHE"] == DEFAULT_SANDBOX_CACHE_ENV["GOMODCACHE"]
