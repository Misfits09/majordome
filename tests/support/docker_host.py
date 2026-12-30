"""A Docker host in memory: the containers and volumes a driver makes, finds and removes."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import docker.errors
from sandbox_driver.docker_egress import INTERNAL_NETWORK
from sandbox_driver.network_gate import READY_LINE


class DockerThing:
    """A container or a volume of the host."""

    def __init__(self, shelf: dict[str, DockerThing], name: str, labels: dict[str, str]) -> None:
        self.name, self.labels, self._shelf = name, labels, shelf
        self.status, self.id = "running", name
        self.new_rules: dict[str, Any] = {}
        self.attrs: dict[str, Any] = {
            "Labels": labels,
            "Created": "2020-01-01T00:00:00.0Z",
            "State": {},
            "Config": {"Env": []},
            "HostConfig": {},
            "NetworkSettings": {"Networks": {INTERNAL_NETWORK: {"IPAddress": "172.30.0.9"}}},
        }
        shelf[name] = self

    def remove(self, **_: Any) -> None:
        self._shelf.pop(self.name, None)

    def update(self, restart_policy: dict[str, str]) -> None:
        self.attrs["HostConfig"]["RestartPolicy"] = restart_policy

    def exec_run(self, _: list[str], environment: dict[str, str], **__: Any) -> Any:
        """The one command run in a gate: other firewall rules than it was made with."""
        self.new_rules = json.loads(environment["GATE_CONFIG"])
        return MagicMock(exit_code=0)

    def logs(self, **_: Any) -> bytes:
        return f"{READY_LINE} egress proxy listening".encode()


class _Shelf:
    def __init__(self) -> None:
        self.things: dict[str, DockerThing] = {}

    def get(self, name: str) -> DockerThing:
        if name not in self.things:
            raise docker.errors.NotFound(name)
        return self.things[name]

    def list(self, filters: dict[str, Any], **_: Any) -> list[DockerThing]:
        asked = filters["label"] if isinstance(filters["label"], list) else [filters["label"]]
        wanted = [label.partition("=") for label in asked]
        return [
            thing
            for thing in list(self.things.values())
            if all(k in thing.labels and v in ("", thing.labels[k]) for k, _, v in wanted)
        ]

    def create(self, name: str, labels: dict[str, str]) -> DockerThing:
        return DockerThing(self.things, name, labels)

    def run(self, image: str = "", **kwargs: Any) -> Any:
        if "name" not in kwargs:
            return b""
        made = DockerThing(self.things, kwargs["name"], kwargs.get("labels", {}))
        environment = kwargs.get("environment") or {}
        made.attrs["Config"]["Env"] = [f"{key}={value}" for key, value in environment.items()]
        return made


class DockerHost:
    def __init__(self) -> None:
        self.api = MagicMock(api_version="1.44")
        self.api.get.return_value.json.return_value = {}
        self.containers, self.volumes = _Shelf(), _Shelf()
        network = type("Network", (), {"connect": lambda *_, **__: None})()
        self.networks = type("Networks", (), {"get": lambda *_: network})()
        self.images = type("Images", (), {"get": lambda *_: MagicMock(id="sha256:1")})()
