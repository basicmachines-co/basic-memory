"""Bounded extraction with real child processes and pipes."""

import asyncio
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from threading import Event

import pytest
from anyio import CancelScope

from basic_memory.document_ingestion import bounded_process

from basic_memory.document_ingestion.bounded_process import (
    BoundedProcessOutputLimitError,
    run_bounded_process,
)


@pytest.mark.parametrize("fd", [1, 2], ids=["stdout", "stderr"])
def test_cleanup_closes_an_open_output_pipe_after_the_worker_exits(fd: int) -> None:
    async def check_cleanup() -> None:
        process, transport = await bounded_process._spawn_worker(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
        )
        try:
            # Keep EOF pending, as when another process still holds the write end.
            output = transport.get_pipe_transport(fd)
            assert isinstance(output, asyncio.ReadTransport)
            output.pause_reading()
            assert process.stdin is not None
            process.stdin.close()
            async with asyncio.timeout(5):
                while process.returncode is None:
                    await asyncio.sleep(0.01)
            assert process.returncode == 0
            assert not output.is_closing()

            async with asyncio.timeout(2):
                await bounded_process.kill_and_wait(process, transport)
            assert output.is_closing()
        finally:
            transport.close()
            await process.wait()

    factory = getattr(asyncio, "ProactorEventLoop", asyncio.SelectorEventLoop)
    asyncio.run(check_cleanup(), loop_factory=factory)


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
async def test_cancelling_on_a_loop_without_subprocess_support_keeps_the_caller_responsive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = asyncio.get_running_loop()
    started: asyncio.Future[asyncio.subprocess.Process] = caller.create_future()
    spawn = bounded_process._spawn_worker
    reap = bounded_process.kill_and_wait
    caller_responded = Event()
    responsive_during_cleanup = False

    async def slow_cleanup(
        process: asyncio.subprocess.Process, transport: asyncio.SubprocessTransport
    ) -> None:
        nonlocal responsive_during_cleanup
        with CancelScope(shield=True):
            caller.call_soon_threadsafe(caller_responded.set)
            responsive_during_cleanup = await asyncio.to_thread(caller_responded.wait, 1)
            await reap(process, transport)

    async def spawn_on_worker(
        argv: Sequence[str],
        env_defaults: Mapping[str, str] | None = None,
    ) -> tuple[asyncio.subprocess.Process, asyncio.SubprocessTransport]:
        if asyncio.get_running_loop() is caller:
            raise NotImplementedError
        process, transport = await spawn(argv, env_defaults)
        caller.call_soon_threadsafe(started.set_result, process)
        return process, transport

    monkeypatch.setattr(bounded_process, "_spawn_worker", spawn_on_worker)
    monkeypatch.setattr(bounded_process, "kill_and_wait", slow_cleanup)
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
    assert responsive_during_cleanup, "the caller stalled while the worker was being reaped"


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_portal_startup_and_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    entering = asyncio.Event()
    release = Event()
    closed = Event()

    async def unsupported_loop(*args: object) -> bytes:
        raise bounded_process.BoundedProcessSpawnError("no subprocess transport")

    @contextmanager
    def slow_portal(**options: object) -> Iterator[None]:
        loop.call_soon_threadsafe(entering.set)
        assert release.wait(5)
        try:
            yield
        finally:
            closed.set()

    monkeypatch.setattr(bounded_process, "_run_on_current_loop", unsupported_loop)
    monkeypatch.setattr(bounded_process, "start_blocking_portal", slow_portal)
    monkeypatch.setattr(asyncio, "ProactorEventLoop", asyncio.new_event_loop, raising=False)
    task = asyncio.create_task(run_bounded_process([], b"", timeout_seconds=1, max_output_bytes=1))
    try:
        await asyncio.wait_for(entering.wait(), timeout=5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert closed.is_set()


# A child reports back one knob so the test can see exactly what its environment
# holds once the process launches.
_READ_WORKER_KNOB = (
    "import os, sys; sys.stdin.buffer.read(); "
    "sys.stdout.write(os.environ.get('BM_TEST_WORKER_KNOB', ''))"
)


@pytest.mark.asyncio
async def test_child_env_defaults_fill_a_variable_the_parent_leaves_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BM_TEST_WORKER_KNOB", raising=False)

    stdout = await run_bounded_process(
        [sys.executable, "-c", _READ_WORKER_KNOB],
        b"",
        timeout_seconds=20,
        max_output_bytes=1024,
        env_defaults={"BM_TEST_WORKER_KNOB": "default"},
    )

    assert stdout == b"default"


@pytest.mark.asyncio
async def test_child_env_defaults_keep_an_operator_set_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BM_TEST_WORKER_KNOB", "operator")

    stdout = await run_bounded_process(
        [sys.executable, "-c", _READ_WORKER_KNOB],
        b"",
        timeout_seconds=20,
        max_output_bytes=1024,
        env_defaults={"BM_TEST_WORKER_KNOB": "default"},
    )

    assert stdout == b"operator"


@pytest.mark.asyncio
async def test_a_child_without_env_defaults_inherits_the_parent_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BM_TEST_WORKER_KNOB", "inherited")

    stdout = await run_bounded_process(
        [sys.executable, "-c", _READ_WORKER_KNOB],
        b"",
        timeout_seconds=20,
        max_output_bytes=1024,
    )

    assert stdout == b"inherited"
