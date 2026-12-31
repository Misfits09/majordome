#!/bin/sh
# The Docker driver against a real daemon: what the in-memory fake cannot show (quoting, file
# modes, background processes, the git gateway, deadlines). Needs the devbox first:
#   docker build -f deploy/docker/Dockerfile.sandbox -t majordome-sandbox:dev .
# and, for one test, ripgrep on the host. A test that would skip fails instead.
set -eu
docker image inspect majordome-sandbox:dev >/dev/null
# The image the harness tools and one interoperability test run in without the devbox.
docker image inspect python:3.12-slim >/dev/null 2>&1 || docker pull -q python:3.12-slim
MAJORDOME_DOCKER_LIVE=1 exec uv run pytest -p tests.no_skips -rs -q \
    tests/integration/test_sandbox_live.py \
    tests/integration/test_docker_command_kill.py \
    tests/integration/test_docker_write_modes.py \
    tests/integration/test_docker_harness_tools.py \
    tests/integration/test_docker_runner_host.py \
    tests/integration/test_background_processes_live.py \
    tests/integration/test_clone_repository_live.py \
    tests/integration/test_git_gateway_docker.py \
    tests/integration/test_git_and_webhook_interoperability.py \
    tests/integration/test_skill_in_live_sandbox.py \
    tests/unit/test_bash_output.py \
    tests/unit/test_glob_files.py "$@"
