"""``majordome-runner``: connect this machine to a Majordome deployment as a harness runner.

majordome-runner login claude          # stores the token from `claude setup-token`, locally
majordome-runner connect --url https://majordome.example.com --token rcrun_...
majordome-runner connect ... --native  # run jobs on this machine instead of a container
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys

from majordome_runner import __version__
from majordome_runner.agent import Runner
from majordome_runner.credentials import save, token_for
from majordome_runner.hosts import (
    DEFAULT_IMAGE,
    DEFAULT_TOOLS_IMAGE,
    ContainerHost,
    NativeHost,
    container_engine,
    native_tools_dir,
)


def _login(kind: str) -> int:
    if kind != "claude":
        print("Codex uses your own `codex login` on this machine; nothing to store.")
        return 0
    print("Run `claude setup-token` in another terminal, then paste the token here.")
    token = getpass.getpass("Token: ").strip()
    if not token:
        print("No token given.", file=sys.stderr)
        return 1
    save("claude", token)
    print(
        "Saved on this machine only (~/.majordome-runner/credentials.json, readable by you alone)."
    )
    return 0


def _connect(args: argparse.Namespace) -> int:
    token = args.token or os.environ.get("MAJORDOME_RUNNER_TOKEN", "")
    if not token:
        print("Give the runner token (--token or MAJORDOME_RUNNER_TOKEN).", file=sys.stderr)
        return 1
    if args.native:
        print("Native mode: an agent's commands run on this machine with your permissions.")
        host: ContainerHost | NativeHost = NativeHost(native_tools_dir())
    else:
        engine = container_engine()
        if engine is None:
            print(
                "Docker or Podman is needed (or --native, if your organization allows it).",
                file=sys.stderr,
            )
            return 1
        host = ContainerHost(engine, args.image, args.tools_image)
    if token_for("claude") is None:
        print(
            "No Claude token stored: Claude Code agents paying with your subscription will fail. Run `majordome-runner login claude`."
        )
    return 0 if asyncio.run(Runner(args.url, token, host).run_forever()) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="majordome-runner",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="store a sign-in on this machine")
    login.add_argument("kind", choices=("claude", "codex"))
    connect = sub.add_parser("connect", help="run this member's harness jobs")
    connect.add_argument("--url", required=True, help="the deployment's address")
    connect.add_argument("--token", default="", help="the runner token (or MAJORDOME_RUNNER_TOKEN)")
    connect.add_argument(
        "--native", action="store_true", help="run jobs on this machine, not in a container"
    )
    connect.add_argument(
        "--image", default=DEFAULT_IMAGE, help="sandbox image when the platform names none"
    )
    connect.add_argument("--tools-image", default=DEFAULT_TOOLS_IMAGE)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s"
    )
    if args.command == "login":
        return _login(args.kind)
    return _connect(args)


if __name__ == "__main__":
    sys.exit(main())
