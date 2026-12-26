"""The Docker file tools under ``SANDBOX_FILE_TOOLS_AS_ROOT``: the daemon's archive API.

It is what the file tools did before they ran as the sandbox's user. The daemon reads and
writes whatever the permissions say, also in a sandbox whose root has no capability left, and
a new file gets the owner of its folder. Everything here blocks: call it on the Docker pool.
"""

from __future__ import annotations

import contextlib
import io
import posixpath
import tarfile
import time
from collections.abc import Iterator
from typing import Any

import docker.errors
from docker.utils import decode_json_header

from sandbox_driver.exceptions import SandboxFilesystemError
from sandbox_driver.file_io import MAX_FILE_BYTES, READ_CHUNK_BYTES, BlobTooLargeError

_CHUNK_BYTES = 2 * 1024 * 1024


def _output(container: Any, *argv: str) -> str:
    """What a command of the sandbox's user printed, or ``""`` when it failed."""
    code, output = container.exec_run(list(argv))
    return output.decode(errors="surrogateescape") if code == 0 else ""


def _resolved(container: Any, path: str) -> str:
    """``path`` with its symbolic links followed, as far as the sandbox's user can tell."""
    return _output(container, "readlink", "-f", "--", path).removesuffix("\n") or path


def _stat(container: Any, path: str) -> tuple[int, int, int, str] | None:
    """(uid, gid, mode, kind) of ``path``, or None when missing or out of the user's sight."""
    fields = _output(container, "stat", "-c", "%u %g %a %F", "--", path).split(maxsplit=3)
    if len(fields) != 4:
        return None
    return int(fields[0]), int(fields[1]), int(fields[2], 8), fields[3].strip()


@contextlib.contextmanager
def _archive_of(container: Any, path: str) -> Iterator[tuple[Iterator[bytes], int]]:
    """The daemon's archive of ``path`` and the size of the file. An archive left unread keeps
    the container locked in the daemon until its connection closes, and ``get_archive`` hides
    that connection: the request is made here."""
    api = container.client.api
    url = api._url("/containers/{0}/archive", container.id)
    response = api._get(url, params={"path": _resolved(container, path)}, stream=True)
    with contextlib.closing(response):
        try:
            api._raise_for_status(response)
        except docker.errors.NotFound as err:
            raise FileNotFoundError(f"File not found in sandbox: {path}") from err
        about = decode_json_header(response.headers["x-docker-container-path-stat"])
        yield response.iter_content(_CHUNK_BYTES), about["size"]


def read_bytes(container: Any, path: str, *, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    with _archive_of(container, path) as (stream, size):
        if size > max_bytes:
            raise BlobTooLargeError(f"{path} is {size} bytes; the limit is {max_bytes}")
        content = b"".join(stream)
    with tarfile.open(fileobj=io.BytesIO(content)) as archive:
        member = archive.next()
        file = archive.extractfile(member) if member is not None and member.isfile() else None
        if file is None:
            raise FileNotFoundError(f"{path} is not a regular file.")
        return file.read()


class _Chunks(io.RawIOBase):
    """The daemon's stream of chunks as a file, so that an archive is never held whole."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self._rest = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while not self._rest:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._rest = chunk
        count = min(len(buffer), len(self._rest))
        buffer[:count], self._rest = self._rest[:count], self._rest[count:]
        return count


def read_lines(
    container: Any,
    path: str,
    start_line: int | None,
    end_line: int | None,
    *,
    max_bytes: int = MAX_FILE_BYTES,
) -> bytes:
    """``file_io.read_lines`` through the daemon."""
    pieces: list[bytes] = []
    size, line = 0, 1
    with (
        _archive_of(container, path) as (stream, _),
        tarfile.open(fileobj=io.BufferedReader(_Chunks(stream)), mode="r|") as archive,
    ):
        member = archive.next()
        content = archive.extractfile(member) if member is not None else None
        while content is not None and (end_line is None or line <= end_line):
            # A line without an end comes in pieces, never whole in memory.
            piece = content.readline(READ_CHUNK_BYTES)
            if not piece:
                break
            if line >= (start_line or 1):
                size += len(piece)
                if size > max_bytes:
                    raise BlobTooLargeError(f"these lines of {path} are over {max_bytes} bytes")
                pieces.append(piece)
            line += piece.endswith(b"\n")
    return b"".join(pieces)


def write_bytes(container: Any, path: str, data: bytes, *, overwrite: bool = True) -> None:
    if len(data) > MAX_FILE_BYTES:
        raise BlobTooLargeError(f"{path} would be {len(data)} bytes; the limit is {MAX_FILE_BYTES}")
    target = _resolved(container, path)
    existing = _stat(container, target)
    if existing is not None and not overwrite:
        raise FileExistsError(f"Path already exists and overwrite=False: {path}")
    # The archive API would replace a folder, and everything in it, with the file.
    if existing is not None and existing[3] == "directory":
        raise SandboxFilesystemError(f"Cannot write {path}: it is a folder, not a file")
    folder, name = posixpath.split(target)
    if existing is None:
        container.exec_run(["mkdir", "-p", "--", folder])
        uid, gid = (_stat(container, folder) or (0, 0, 0, ""))[:2]
        mode = 0o644
    else:
        uid, gid, mode, _ = existing  # an edit keeps the file's owner and its +x bit
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        entry = tarfile.TarInfo(name)
        entry.size, entry.mode, entry.uid, entry.gid = len(data), mode, uid, gid
        entry.mtime = int(time.time())
        archive.addfile(entry, io.BytesIO(data))
    try:
        container.put_archive(folder, stream.getvalue())
    except docker.errors.APIError as err:
        raise SandboxFilesystemError(f"Cannot write {path}: {err.explanation or err}") from err
