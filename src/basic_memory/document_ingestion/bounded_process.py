"""Run one extractor over untrusted bytes in a killable, byte-capped child process.

Every native or third-party document parser Basic Memory runs is synchronous and
parses attacker-controlled input. The parent therefore never calls a parser
in-process: it feeds the bytes to ``python -m <worker>`` on stdin, drains both
pipes with a hard ceiling, and kills the child at the deadline. The worker
applies POSIX rlimits to itself before reading any input.

This module owns only the process mechanics. Each extractor owns its argv,
its output contract, and the error types its callers see.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from functools import partial

from anyio import CancelScope
from anyio.from_thread import start_blocking_portal


class BoundedProcessError(RuntimeError):
    """Base failure for one bounded child process run."""


class BoundedProcessSpawnError(BoundedProcessError):
    """The running event loop cannot spawn subprocesses."""


class BoundedProcessTimeoutError(BoundedProcessError):
    """The child was killed after exceeding its wall-clock deadline."""


class BoundedProcessOutputLimitError(BoundedProcessError):
    """A child pipe crossed the output byte ceiling while streaming."""

    def __init__(self, stream_name: str) -> None:
        super().__init__(f"child process exceeded the output byte limit on {stream_name}")
        self.stream_name = stream_name


class BoundedProcessExitError(BoundedProcessError):
    """The child exited with a non-zero status."""

    def __init__(self, returncode: int, detail: str) -> None:
        super().__init__(f"child process failed with exit code {returncode}: {detail}")
        self.returncode = returncode
        self.detail = detail


async def run_bounded_process(
    argv: Sequence[str],
    stdin_bytes: bytes,
    *,
    timeout_seconds: float,
    max_output_bytes: int,
    env_defaults: Mapping[str, str] | None = None,
) -> bytes:
    """Run ``argv`` with ``stdin_bytes`` on stdin and return its capped stdout.

    ``env_defaults`` supplies child environment values a parser needs to stay
    inside its own rlimits. A variable the parent already sets wins, so an
    operator's explicit tuning is never silently replaced.

    The caller bounds concurrency; this function bounds one run. It raises a
    :class:`BoundedProcessError` subclass for every failure mode so the caller
    can name the failure in its own domain terms.
    """
    run = partial(
        _run_on_current_loop,
        argv,
        stdin_bytes,
        timeout_seconds,
        max_output_bytes,
        env_defaults,
    )
    try:
        return await run()
    except BoundedProcessSpawnError:
        # Windows uses a selector loop for SQLite. Only the extractor and its
        # pipes need a proactor loop, which the portal owns until the child exits.
        proactor = getattr(asyncio, "ProactorEventLoop", None)
        if proactor is None:
            raise

    portal_manager = start_blocking_portal(backend_options={"loop_factory": proactor})
    opening = asyncio.create_task(asyncio.to_thread(portal_manager.__enter__))
    try:
        portal = await asyncio.shield(opening)
        return await asyncio.wrap_future(portal.start_task_soon(run))
    finally:
        exc_type, exc, traceback = sys.exc_info()

        async def close_portal() -> None:
            # Startup may still be in flight. Pair every successful enter with
            # an exit, and join the portal thread off the caller's event loop.
            await opening
            await asyncio.to_thread(portal_manager.__exit__, exc_type, exc, traceback)

        # AnyIO shields its own scopes, but an asyncio caller may cancel us
        # again during cleanup. Keep ownership until the worker slot is free.
        with CancelScope(shield=True):
            closing = asyncio.create_task(close_portal())
            interrupted = None
            while not closing.done():
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError as cancellation:
                    interrupted = cancellation
            closing.result()
            if interrupted is not None:
                raise interrupted


async def _spawn_worker(
    argv: Sequence[str],
    env_defaults: Mapping[str, str] | None = None,
) -> tuple[asyncio.subprocess.Process, asyncio.SubprocessTransport]:
    # Keep the transport so cancellation can close our pipes independently of
    # any writers that inherited the child's handles.
    loop = asyncio.get_running_loop()
    # Trigger: the caller supplies environment defaults.
    # Why: an inherited parent value is an operator's explicit choice for this
    # host, so it outranks a default meant only to fill a gap.
    # Outcome: the child sees the union, or inherits the parent env unchanged.
    env = {**env_defaults, **os.environ} if env_defaults else None
    transport, protocol = await loop.subprocess_exec(
        partial(asyncio.subprocess.SubprocessStreamProtocol, limit=_PIPE_CHUNK_BYTES, loop=loop),
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    return asyncio.subprocess.Process(transport, protocol, loop), transport


async def _run_on_current_loop(
    argv: Sequence[str],
    stdin_bytes: bytes,
    timeout_seconds: float,
    max_output_bytes: int,
    env_defaults: Mapping[str, str] | None = None,
) -> bytes:
    try:
        process, transport = await _spawn_worker(argv, env_defaults)
    except NotImplementedError as error:
        raise BoundedProcessSpawnError(
            "child process needs an event loop with subprocess support"
        ) from error
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout, stderr = await _communicate_capped(process, stdin_bytes, cap=max_output_bytes)
    except asyncio.CancelledError:
        await kill_and_wait(process, transport)
        raise
    except TimeoutError as error:
        await kill_and_wait(process, transport)
        raise BoundedProcessTimeoutError(
            "child process exceeded the configured deadline"
        ) from error
    except BoundedProcessOutputLimitError:
        # A pipe crossed its ceiling while the child may still be writing.
        await kill_and_wait(process, transport)
        raise

    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace")[-2000:].strip()
        raise BoundedProcessExitError(
            process.returncode if process.returncode is not None else -1,
            detail or "no error detail",
        )
    return stdout


async def kill_and_wait(
    process: asyncio.subprocess.Process, transport: asyncio.SubprocessTransport
) -> None:
    """Close the parent's pipes and reap the direct child before releasing its slot."""
    with CancelScope(shield=True):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                # The child exited between the returncode check and the signal.
                pass
        # Cleanup discards output. Close our endpoints even if another process
        # holds a writer, so wait() can finish as soon as the direct child exits.
        for fd in (0, 1, 2):
            if (pipe := transport.get_pipe_transport(fd)) is not None:
                pipe.close()
        await process.wait()


# Read pipes in modest chunks so the ceiling applies as bytes arrive rather than
# after an entire stream has already been buffered.
_PIPE_CHUNK_BYTES = 64 * 1024


async def _communicate_capped(
    process: asyncio.subprocess.Process,
    stdin_bytes: bytes,
    *,
    cap: int,
) -> tuple[bytes, bytes]:
    """Feed stdin and drain both pipes with a hard byte ceiling on each.

    ``Process.communicate()`` buffers stdout and stderr without limit before the
    caller can look at their size, so a hostile document that makes the worker
    emit a huge field, or a runaway error stream, would land in parent memory.
    This variant raises as soon as either pipe crosses ``cap``; the caller kills
    the child.
    """
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    if stdin is None or stdout is None or stderr is None:  # pragma: no cover - PIPE at spawn
        raise RuntimeError("child process was started without pipes")
    try:
        async with asyncio.TaskGroup() as group:
            stdout_task = group.create_task(_read_capped(stdout, cap=cap, stream_name="stdout"))
            stderr_task = group.create_task(_read_capped(stderr, cap=cap, stream_name="stderr"))
            group.create_task(_feed_stdin(stdin, stdin_bytes))
    except* BoundedProcessOutputLimitError as overflow:
        raise overflow.exceptions[0] from None
    await process.wait()
    return stdout_task.result(), stderr_task.result()


async def _read_capped(stream: asyncio.StreamReader, *, cap: int, stream_name: str) -> bytes:
    buffer = bytearray()
    while chunk := await stream.read(_PIPE_CHUNK_BYTES):
        buffer.extend(chunk)
        if len(buffer) > cap:
            raise BoundedProcessOutputLimitError(stream_name)
    return bytes(buffer)


async def _feed_stdin(stdin: asyncio.StreamWriter, stdin_bytes: bytes) -> None:
    try:
        stdin.write(stdin_bytes)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The child exited before consuming its input. Its exit status and
        # stderr carry the failure; ``Process.communicate()`` ignores the same
        # pair for the same reason.
        pass
    finally:
        stdin.close()
