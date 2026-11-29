"""Per-command observations. Only explicitly opted-in light ONs change scheduling."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
import time

from .protocol_types import KsFrame
from .response_validation import valid_response_payload

type Matcher = Callable[[KsFrame], bool]
type Operation = Callable[[], Awaitable[KsFrame | None]]


@dataclass
class RetryFeedback:
    request: tuple[int, int, int, bytes]
    status_sub: int
    status_cmd: int
    bundle: int
    matcher: Matcher
    ack: Matcher
    opposite: Matcher | None = None
    start: float = field(default_factory=time.monotonic)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    wire: bytes | None = None
    epoch: float | None = None
    ambiguous: bool = False
    closed: bool = False
    round: int = 0
    limit: int = 0
    writes: int = 0
    post_target: int = 0
    advanced: bool = False
    target: KsFrame | None = None
    times: dict[str, int] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.opposite is not None

    def mark(self, name: str) -> None:
        self.times.setdefault(name, round((time.monotonic()-self.start)*1000))

    def may_write(self) -> bool:
        return not self.active or (not self.closed and self.target is None and self.writes < self.limit)

    def written(self, epoch: float | None) -> None:
        if self.writes and self.epoch != epoch:
            self.ambiguous = True
        self.epoch = epoch
        self.writes += 1
        self.post_target += int(self.target is not None)
        self.mark("first_write")
        if self.writes == self.bundle:
            self.mark("bundle_end")
        if self.writes == self.bundle+1:
            self.mark("next_write")

    def observe(self, f: KsFrame, epoch: float | None) -> None:
        if (not self.writes or epoch is None or self.epoch != epoch or self.ambiguous
                or self.closed or f.addr != self.request[0]
                or not valid_response_payload(f.addr,f.cmd,f.payload) or f.payload[0] != 0):
            return
        if self.ack(f):
            self.mark("ack")
        elif (f.sub_id,f.cmd)==(self.status_sub,self.status_cmd):
            if self.matcher(f):
                self.mark("target")
                self.target=f
                self.wake.set()
            elif (self.target is None and self.round==1 and self.writes==self.bundle
                  and "ack" not in self.times and (self.opposite is None or self.opposite(f))):
                self.mark("candidate")
                self.wake.set()

    async def step(self, operation: Operation, *, allow_early: bool) -> KsFrame | None:
        if not self.active:
            return await operation()
        task = asyncio.ensure_future(operation())
        try:
            while True:
                if self.target is not None:
                    return self.target
                if (allow_early and not self.ambiguous and "candidate" in self.times
                        and "ack" not in self.times and not self.advanced):
                    self.advanced = True
                    self.mark("early_retry")
                    return None
                if task.done():
                    return task.result()
                self.wake.clear()
                wake = asyncio.create_task(self.wake.wait())
                try:
                    await asyncio.wait((task,wake),return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()
                    await asyncio.gather(wake,return_exceptions=True)
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)


current_feedback: ContextVar[RetryFeedback | None] = ContextVar("ksx_retry_feedback", default=None)
