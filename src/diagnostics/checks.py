import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

CheckStatus = Literal["ok", "fail"]

DEFAULT_CHECK_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Check:
    name: str
    status: CheckStatus
    detail: str | None
    latency_ms: int | None
    hint: str | None = None


async def run_check(
    name: str,
    func: Callable[[], Awaitable[str | None]],
    *,
    hint: str | None = None,
    timeout: float = DEFAULT_CHECK_TIMEOUT_SECONDS,
) -> Check:
    """Time-box an async probe: an exception or a timeout becomes a failed Check with ``hint``."""
    start = time.monotonic()
    status: CheckStatus = "fail"
    try:
        detail = await asyncio.wait_for(func(), timeout=timeout)
        status, hint = "ok", None
    except TimeoutError:
        # asyncio.wait_for's TimeoutError stringifies to "", which would surface
        # as a failed check with an empty detail. Name the timeout instead.
        detail = f"timed out after {timeout:g}s"
    except Exception as exc:
        # Broad catch on purpose: this probe is one of many running in parallel;
        # an unhandled error here must not bring peer checks down.
        detail = str(exc)
    latency_ms = int((time.monotonic() - start) * 1000)
    return Check(name=name, status=status, detail=detail, latency_ms=latency_ms, hint=hint)
