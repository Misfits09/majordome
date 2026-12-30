"""Environment-driven choices made once at start-up: driver, gateway, model, cluster mode."""

import logging
import os

from agent_core.tools.safe_http import public_endpoint
from config_engine.environment import env_value
from config_engine.model_defaults import default_model_for, providers_from_environment
from llm_gateway.gateway import LiteLLMGateway
from llm_gateway.stub import DeterministicStubGateway, stub_enabled
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.fake_driver import FakeSandboxDriver
from sandbox_driver.k8s_driver import K8sSandboxDriver

from api.services.sandbox_failures import count_failures
from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)


def cluster_bus_enabled() -> bool:
    """Whether several API replicas may be serving at once (shared event bus configured)."""
    return os.getenv("MAJORDOME_EVENT_BUS", "memory").strip().lower() == "postgres"


def cluster_coordination_enabled() -> bool:
    """Whether turns are coordinated through PostgreSQL: a lock per session, a lease per turn and
    one leader for the singleton jobs. On whenever a database is configured (callers only ask
    then), since a rolling update runs two processes even with one replica.
    ``MAJORDOME_CLUSTER_COORDINATION=off`` restores the single-process behaviour; the shared
    event bus always needs it."""
    choice = os.getenv("MAJORDOME_CLUSTER_COORDINATION", "").strip().lower()
    return cluster_bus_enabled() or choice not in ("off", "false", "0", "no")


def build_sandbox_driver() -> SandboxDriverProtocol:
    """The sandbox driver named by ``DEFAULT_SANDBOX_DRIVER``."""
    driver_type = (env_value("DEFAULT_SANDBOX_DRIVER", "SANDBOX_DRIVER") or "docker").lower()
    if driver_type == "k8s":
        logger.info("Initializing Kubernetes Sandbox Driver (Production)...")
        return count_failures(K8sSandboxDriver())
    if driver_type == "fake":
        logger.info("Initializing in-memory Fake Sandbox Driver (tests/CI)...")
        return count_failures(FakeSandboxDriver())
    logger.info("Initializing Docker Sandbox Driver (Local)...")
    return count_failures(DockerSandboxDriver())


def build_llm_gateway() -> LiteLLMGateway | DeterministicStubGateway:
    """The real LiteLLM gateway, or the deterministic stub when tests/CI ask for it."""
    if stub_enabled():
        logger.info("Initializing Deterministic Stub LLM Gateway (tests/CI)...")
        return DeterministicStubGateway()
    return LiteLLMGateway(endpoint_guard=public_endpoint)


def default_model() -> str:
    """The operator's ``MAJORDOME_DEFAULT_MODEL``, else the default for the keys in the
    environment (Anthropic first; see ``config_engine.model_defaults``)."""
    model = env_value("MAJORDOME_DEFAULT_MODEL", "DEFAULT_MODEL") or default_model_for(
        providers_from_environment()
    )
    logger.debug("Configured default model: %s", model)
    return model
