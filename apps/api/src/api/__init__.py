"""FastAPI Control Plane and Application Host."""

# Loaded first: it says which model table LiteLLM reads, before anything imports LiteLLM.
import llm_gateway  # noqa: F401
