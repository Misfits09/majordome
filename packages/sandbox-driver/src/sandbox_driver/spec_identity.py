"""What a sandbox is made with, and keeps until it is made again.

A running sandbox cannot be given another image, other limits, another user or the harness tools:
each driver records this identity on the sandbox it creates and replaces one made otherwise (the
workspace stays). Network rules have their own identity (:mod:`sandbox_driver.network_rules`).
"""

from __future__ import annotations

import hashlib
import json

from specifications.interfaces.sandbox import WorkspaceSpec


def specification_identity(spec: WorkspaceSpec) -> str:
    kept = [
        spec.container_image,
        spec.resources.cpu_cores,
        spec.resources.memory_limit,
        spec.require_non_root,
        spec.profile,
        spec.harness_tools,
    ]
    return hashlib.sha256(json.dumps(kept).encode()).hexdigest()[:16]
