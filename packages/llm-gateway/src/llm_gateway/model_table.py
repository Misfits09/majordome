"""Which copy of LiteLLM's model table this process reads.

LiteLLM otherwise downloads the table at every start, so what a release accepts and how it
counts spend would depend on a public file at that moment, and differ when the download fails.
The copy shipped with the pinned LiteLLM is the reviewed one (``tests/unit/test_model_table.py``
runs against it); ``LITELLM_LOCAL_MODEL_COST_MAP=False`` downloads it again.

Imported before ``litellm``, which reads the variable when it is imported.
"""

from __future__ import annotations

import os
from importlib.metadata import version

SHIPPED_TABLE_ENV = "LITELLM_LOCAL_MODEL_COST_MAP"


def use_shipped_table() -> None:
    os.environ.setdefault(SHIPPED_TABLE_ENV, "True")


def uses_shipped_table() -> bool:
    return os.getenv(SHIPPED_TABLE_ENV, "").lower() == "true"


def table_version() -> str:
    """The LiteLLM release whose table is shipped."""
    return version("litellm")
