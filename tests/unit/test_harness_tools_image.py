"""The harness tools image unpacks only the Codex archive it was told to expect."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "Dockerfile.harness-tools"
_PROGRAM = "codex-x86_64-unknown-linux-musl"


def _codex_step() -> str:
    """The ``RUN`` instruction that installs Codex, as the shell receives it."""
    text = DOCKERFILE.read_text()
    steps = re.findall(r"^RUN ((?:.*\\\n)*.*)$", text, re.MULTILINE)
    (step,) = [s for s in steps if "openai/codex" in s]
    return step.replace("\\\n", "")


@pytest.mark.skipif(not shutil.which("sha256sum"), reason="needs sha256sum")
def test_a_codex_archive_with_another_checksum_is_not_unpacked(tmp_path: Path) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        member = tarfile.TarInfo(_PROGRAM)
        member.size = 2
        tar.addfile(member, io.BytesIO(b"ok"))
    (tmp_path / "release.tar.gz").write_bytes(archive.getvalue())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # The download hands over the release above; ``install`` only notes that it was reached.
    (bin_dir / "curl").write_text(
        f'#!/bin/sh\nwhile [ "$1" != "-o" ]; do shift; done\ncp "{tmp_path}/release.tar.gz" "$2"\n'
    )
    (bin_dir / "install").write_text(f'#!/bin/sh\ntouch "{tmp_path}/installed"\n')
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    script = _codex_step().replace("/tmp", str(tmp_path))

    def build(checksum: str) -> int:
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CODEX_VERSION": "1.0.0",
            "CODEX_SHA256_AMD64": checksum,
            "TARGETARCH": "amd64",
        }
        return subprocess.run(["sh", "-c", script], env=env, capture_output=True).returncode

    assert build("0" * 64) != 0
    assert not (tmp_path / _PROGRAM).exists() and not (tmp_path / "installed").exists()
    assert build(hashlib.sha256(archive.getvalue()).hexdigest()) == 0
    assert (tmp_path / "installed").exists()
