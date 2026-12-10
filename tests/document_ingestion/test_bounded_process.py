"""Bounded extraction with real child processes and pipes."""

import asyncio
import sys

import pytest

from basic_memory.document_ingestion.bounded_process import (
    BoundedProcessOutputLimitError,
    run_bounded_process,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_name", ["stdout", "stderr"])
async def test_reaps_a_worker_with_a_full_pipe(stream_name: str) -> None:
    code = f"import sys; sys.{stream_name}.buffer.write(b'x' * 1048576)"
    async with asyncio.timeout(10):
        with pytest.raises(BoundedProcessOutputLimitError, match=stream_name):
            await run_bounded_process(
                [sys.executable, "-c", code], b"", timeout_seconds=5, max_output_bytes=1024
            )


@pytest.mark.asyncio
async def test_cancelling_on_a_loop_without_subprocess_support_reaps_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = asyncio.get_running_loop()
    started: asyncio.Future[asyncio.subprocess.Process] = caller.create_future()
    spawn = asyncio.create_subprocess_exec

    async def spawn_on_worker(
        *argv: str, stdin: int, stdout: int, stderr: int
    ) -> asyncio.subprocess.Process:
        if asyncio.get_running_loop() is caller:
            raise NotImplementedError
        process = await spawn(*argv, stdin=stdin, stdout=stdout, stderr=stderr)
        caller.call_soon_threadsafe(started.set_result, process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_on_worker)
    if sys.platform != "win32":
        # Exercise the same handoff on Unix, whose default loop supports subprocesses.
        monkeypatch.setattr(asyncio, "ProactorEventLoop", asyncio.new_event_loop, raising=False)

    task = asyncio.create_task(
        run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            b"",
            timeout_seconds=15,
            max_output_bytes=1024,
        )
    )
    try:
        process = await asyncio.wait_for(started, timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert process.returncode is not None and process.returncode != 0
