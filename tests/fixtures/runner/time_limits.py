"""Run by ``test_runner_python_310`` under Python 3.10, the oldest the runner supports: every
time limit of the runner and its supervisor must be noticed there too."""

import asyncio
import sys
import types

# The runner's one dependency is not needed to stop a process.
sys.modules["websockets"] = types.ModuleType("websockets")

from majordome_runner import agent, hosts, supervisor  # noqa: E402

_STUBBORN = [
    sys.executable,
    "-c",
    "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('up', flush=True)\ntime.sleep(60)",
]


async def _stubborn() -> asyncio.subprocess.Process:
    process = await asyncio.create_subprocess_exec(
        *_STUBBORN,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    await process.stdout.readline()
    return process


async def main() -> None:
    result = await hosts._collect(await _stubborn(), 1)
    assert result["exit_code"] == 124, result

    agent.STOP_SECONDS = 0.2
    job = agent.Job(await _stubborn(), "s1", hosts.NativeHost(None))
    await job.stop()
    assert await asyncio.wait_for(job.process.wait(), 5) == -9

    supervisor.STOP_GRACE_SECONDS = 0.2
    running = supervisor.Supervisor(supervisor.FrameWriter(sys.stdout))
    running.cli = await _stubborn()
    await running.stop()
    assert running.cli.returncode == -9
    print("noticed")


asyncio.run(main())
