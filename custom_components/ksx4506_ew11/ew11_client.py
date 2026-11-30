from __future__ import annotations

import asyncio  # noqa: ANYIO_OK
from contextlib import suppress
from dataclasses import dataclass
import logging
import time
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from typing import Any, Final

from .ew11_connection_stats import Ew11ConnectionStats
from .retry_feedback import RetryFeedback, current_feedback
from .protocol import Ksx4506Codec, KsFrame

_LOGGER = logging.getLogger(__name__)
DEFAULT_RX_STALE_AFTER: Final = 20.0
DEFAULT_RX_RECONNECT_AFTER: Final = 120.0
MAX_RECONNECT_BACKOFF: Final = 60.0
MAX_COMMAND_QUEUE_SIZE: Final = 64


@dataclass(slots=True)
class _QueuedCommand:
    payload: bytes
    future: asyncio.Future[bool]
    deadline: float
    max_attempts: int | None = None
    feedback: RetryFeedback | None = None


class Ew11Client:
    @property
    def feedback_epoch(self) -> float | None:
        return self._connected_monotonic

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float,
        retry: int,
        codec: Ksx4506Codec,
        on_frame: Callable[[KsFrame], Coroutine[None, None, None]],
        rx_stale_after: float = DEFAULT_RX_STALE_AFTER,
    ) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout
        self._retry = retry
        self._codec = codec
        self._on_frame = on_frame
        self.observe_water_input: Callable[[bytes], None] | None = None
        self._rx_stale_after = max(float(rx_stale_after), timeout)
        self._rx_reconnect_after = max(
            float(DEFAULT_RX_RECONNECT_AFTER),
            self._rx_stale_after,
            timeout,
        )

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._connected_event = asyncio.Event()
        self._running = False
        self._lifecycle_lock = asyncio.Lock()
        self._stop_generation = 0
        self._reconnect_delay = 0.0
        self._connection_failures = 0
        self._unvalidated_rx = False
        self._assembly_expired = False
        self._response_failures = 0
        self._transport_failures_since_rx = 0
        self._transport_fault_since: float | None = None
        self._transport_fault_at: datetime | None = None
        self._transport_fault_attempts = 0
        self._connected = False
        self._connected_at: datetime | None = None
        self._connected_monotonic: float | None = None
        self._last_rx_at: datetime | None = None
        self._last_rx_monotonic: float | None = None
        # Last valid receive across TCP sessions; wall timestamps are display only.
        self._last_valid_rx_monotonic: float | None = None
        self._connection_stats = Ew11ConnectionStats()
        self._last_error: str | None = None
        self._last_tx_at: datetime | None = None
        self._last_tx_status: str | None = None
        self._last_tx_attempts = 0
        self._last_tx_error: str | None = None
        self._tx_write_attempts = 0
        self._health_listener: Callable[[], None] | None = None
        self._last_health_signature: (
            tuple[
                str,
                bool,
                bool,
                str | None,
                tuple[int, int, int],
                tuple[str | None, int, str | None],
            ]
            | None
        ) = None

        self._cmd_queue: asyncio.Queue[_QueuedCommand] = asyncio.Queue(
            maxsize=MAX_COMMAND_QUEUE_SIZE
        )
        self._active_command: _QueuedCommand | None = None

    def set_health_listener(self, listener: Callable[[], None] | None) -> None:
        self._health_listener = listener

    async def start(self) -> None:
        generation = self._stop_generation
        async with self._lifecycle_lock:
            if generation == self._stop_generation:
                self._start_locked()

    def _start_locked(self) -> None:
        if self._running:
            return
        self._running = True
        self._publish_health_change()
        self._task = asyncio.create_task(self._run_loop())
        self._worker_task = asyncio.create_task(self._command_worker())

    async def stop(self) -> None:
        self._stop_generation += 1
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._running = False
        self._reconnect_delay = 0.0

        tasks = [task for task in (self._task, self._worker_task) if task is not None]

        active = self._active_command
        if active is not None and not active.future.done():
            active.future.set_result(False)

        # Unblock any pending send_with_retry waiters.
        while not self._cmd_queue.empty():
            command = self._cmd_queue.get_nowait()
            if not command.future.done():
                command.future.set_result(False)
            self._cmd_queue.task_done()

        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

        self._task = None
        self._worker_task = None
        self._active_command = None

        await self._close()

    def health_report(self) -> dict[str, Any]:
        rx_silence = self._rx_silence_seconds()
        seconds_since_last_rx = self._seconds_since_last_rx()
        stale = rx_silence is not None and rx_silence >= self._rx_stale_after
        state = self._health_state(stale)
        report = {
            "state": state,
            "connected": self._connected,
            "running": self._running,
            "host": self._host,
            "port": self._port,
            "timeout": self._timeout,
            "retry": self._retry,
            "rx_stale_after": self._rx_stale_after,
            "rx_reconnect_after": self._rx_reconnect_after,
            "reconnect_delay_seconds": self._reconnect_delay,
            "consecutive_connection_failures": self._connection_failures,
            "response_failures_since_rx": self._response_failures,
            "transport_failures_since_rx": self._transport_failures_since_rx,
            "transport_fault_started_at": _isoformat_or_none(self._transport_fault_at),
            "seconds_since_transport_fault": (
                round(time.monotonic() - self._transport_fault_since, 1)
                if self._transport_fault_since is not None else None
            ),
            "connect_attempts_since_transport_fault": (
                self._connection_stats.signature()[0] - self._transport_fault_attempts
                if self._transport_fault_since is not None else 0
            ),
            "rx_fault_evidence": (
                "assembly_timeout" if self._assembly_expired
                else "unvalidated_bytes" if self._unvalidated_rx
                else "response_timeouts" if self._response_failures >= 3
                else "none"
            ),
            "last_connect_at": _isoformat_or_none(self._connected_at),
            "last_rx_at": _isoformat_or_none(self._last_rx_at),
            "seconds_since_last_rx": seconds_since_last_rx,
            "seconds_since_valid_rx": (
                round(time.monotonic() - self._last_valid_rx_monotonic, 1)
                if self._last_valid_rx_monotonic is not None else None
            ),
            "seconds_without_rx": rx_silence,
            "last_error": self._last_error,
            "last_tx_at": _isoformat_or_none(self._last_tx_at),
            "last_tx_status": self._last_tx_status,
            "last_tx_attempts": self._last_tx_attempts,
            "last_tx_error": self._last_tx_error,
            'tx_write_attempts': self._tx_write_attempts,
        }
        report.update(
            self._connection_stats.report(
                self._connected,
                self._connected_monotonic,
            )
        )
        report['connection_epoch'] = report['connect_successes']
        report['link_summary'] = (
            'TCP 연결 끊김' if not self._connected else
            'TCP 연결 · 최근 유효 프레임 수신 (주소별 상태는 별도 확인)' if state == 'receiving'
            else 'TCP 연결 · 유효 수신 없음 또는 오래됨 (조용함만으로 고장 확정 불가)'
        )
        return report

    async def send_with_retry(self, payload: bytes, *, max_attempts: int | None = None,
                              deadline: float | None = None) -> bool:
        if not self._running:
            self._record_tx_result(
                status="not_running",
                attempts=0,
                error="EW11 client is not running",
            )
            _LOGGER.warning("TX rejected because EW11 client is not running len=%d", len(payload))
            return False

        _LOGGER.debug("queue TX len=%d", len(payload))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        feedback = current_feedback.get()
        command = _QueuedCommand(
            payload=payload,
            future=fut,
            feedback=feedback if feedback is not None and feedback.wire==payload else None,
            deadline=min(loop.time() + self._command_timeout(), deadline)
            if deadline is not None else loop.time() + self._command_timeout(),
            max_attempts=max(1, min(self._retry + 1, max_attempts)) if max_attempts is not None else None,
        )
        try:
            self._cmd_queue.put_nowait(command)
        except asyncio.QueueFull:
            self._record_tx_result(
                status="queue_full",
                attempts=0,
                error="EW11 command queue is full",
            )
            _LOGGER.warning("TX queue is full; rejecting command len=%d", len(payload))
            return False

        try:
            async with asyncio.timeout_at(command.deadline):
                return await asyncio.shield(fut)
        except TimeoutError:
            if not fut.done():
                fut.cancel()
            self._record_tx_result(
                status="queue_timeout",
                attempts=0,
                error="EW11 command queue timed out",
            )
            _LOGGER.warning("TX queue timed out len=%d", len(payload))
            return False
        except asyncio.CancelledError:
            if not fut.done():
                fut.cancel()
            raise

    async def _run_loop(self) -> None:
        backoff = 1
        while self._running:
            rx_recovery = False
            try:
                _LOGGER.info("Connecting EW11 %s:%s", self._host, self._port)
                self._connection_stats.record_attempt()
                self._publish_health_change()
                try:
                    self._reader, self._writer = await asyncio.wait_for(
                        asyncio.open_connection(self._host, self._port),
                        timeout=self._timeout,
                    )
                except (asyncio.TimeoutError, TimeoutError) as exc:
                    raise TimeoutError(
                        f"EW11 connect timed out after {self._timeout:.1f}s"
                    ) from exc
                self._codec.reset_stream()
                self._mark_connected()
                _LOGGER.info("EW11 connected")

                reader = self._reader
                while self._running and reader is not None:
                    try:
                        data = await asyncio.wait_for(
                            reader.read(1024), timeout=self._timeout
                        )
                    except (asyncio.TimeoutError, TimeoutError):
                        self._expire_partial_frame()
                        self._publish_health_change()
                        if self._should_reconnect_for_rx_silence():
                            silence = self._rx_silence_seconds()
                            rx_recovery = True
                            raise ConnectionError(f"EW11 RX stale for {silence:.1f}s")
                        continue

                    if not data:
                        raise ConnectionError("EW11 connection closed")

                    _LOGGER.debug("EW11 RX chunk len=%d", len(data))
                    self._expire_partial_frame()
                    if self.observe_water_input:
                        self.observe_water_input(data)
                    frames = self._codec.feed(data)
                    if not frames and not self._codec.has_pending_frame:
                        self._unvalidated_rx = True
                    await self._dispatch_frames(frames)
                    self._publish_health_change()
                    if self._should_reconnect_for_rx_silence():
                        rx_recovery = True
                        raise ConnectionError("EW11 received no valid frames before RX deadline")

            except Exception as exc:  # noqa: BROAD_EXCEPT_OK
                # A query timeout or malformed input is not a failed TCP connection.
                if not rx_recovery and isinstance(exc, (OSError, TimeoutError)):
                    self._record_transport_failure()
                if (
                    self._connected_monotonic is not None
                    and self._last_rx_monotonic is not None
                    and time.monotonic() - self._connected_monotonic
                    >= DEFAULT_RX_RECONNECT_AFTER
                ):
                    backoff = 1
                    self._connection_failures = 0
                reason = repr(exc)
                self._last_error = reason
                self._connection_failures += 1
                self._reconnect_delay = float(backoff)
                _LOGGER.warning("EW11 loop error (%s:%s): %r", self._host, self._port, exc)
                await self._close(reason=reason, count_disconnect=True)
                await asyncio.sleep(backoff)
                self._reconnect_delay = 0.0
                backoff = min(backoff * 2, MAX_RECONNECT_BACKOFF)

    async def _dispatch_frames(self, frames: list[KsFrame]) -> None:
        if frames:
            self._mark_rx()
        for frame in frames:
            await self._on_frame(frame)

    def _expire_partial_frame(self) -> None:
        if self._codec.expire_partial_frame():
            self._unvalidated_rx = True
            self._assembly_expired = True

    async def async_reconnect(self) -> None:
        """Discard old queued writes and parser fragments before a new connection."""
        generation = self._stop_generation
        async with self._lifecycle_lock:
            if not self._running or generation != self._stop_generation:
                return
            await self._stop_locked()
            self._codec.reset_stream()
            if generation == self._stop_generation:
                self._start_locked()

    def record_response_timeout(self) -> None:
        """Record an exhausted response request, never a one-way command."""
        self._response_failures += 1

    def _record_transport_failure(self) -> None:
        if self._transport_fault_since is None:
            self._transport_fault_since = time.monotonic()
            self._transport_fault_at = datetime.now(timezone.utc)
            self._transport_fault_attempts = self._connection_stats.signature()[0]
        self._transport_failures_since_rx += 1

    async def _close(
        self,
        reason: str | None = None,
        count_disconnect: bool = False,
    ) -> None:
        was_connected = self._connected
        connected_monotonic = self._connected_monotonic
        self._connected = False
        self._connected_monotonic = None
        self._connected_event.clear()
        if was_connected and count_disconnect:
            self._connection_stats.record_disconnect(reason, connected_monotonic)
        self._publish_health_change()
        writer = self._writer
        self._reader, self._writer = None, None
        if writer:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=self._timeout)
            except (OSError, TimeoutError) as exc:
                _LOGGER.debug("EW11 writer close wait failed: %r", exc)

    async def _command_worker(self) -> None:
        while True:
            command = await self._cmd_queue.get()
            self._active_command = command
            try:
                ok = await self._send_queued_command(command)
                if not command.future.done():
                    command.future.set_result(ok)
            finally:
                self._active_command = None
                self._cmd_queue.task_done()

    async def _send_queued_command(self, command: _QueuedCommand) -> bool:
        loop = asyncio.get_running_loop()
        attempts = command.max_attempts or (self._retry + 1)
        attempt = 0
        while attempt < attempts:
            if (
                not self._running
                or command.future.done()
                or loop.time() >= command.deadline
            ):
                return False

            writer = self._writer
            if writer is None or (
                callable(is_closing := getattr(writer, "is_closing", None))
                and is_closing()
            ):
                remaining = command.deadline - loop.time()
                if remaining <= 0:
                    self._record_tx_result(
                        status="connection_unavailable",
                        attempts=attempt,
                        error="EW11 connection was unavailable before the command deadline",
                    )
                    return False
                try:
                    await asyncio.wait_for(
                        self._connected_event.wait(),
                        timeout=min(0.2, remaining),
                    )
                except TimeoutError:
                    pass
                continue

            attempt += 1
            try:
                if command.feedback is not None and not command.feedback.may_write():
                    return False
                self._tx_write_attempts += 1
                writer.write(command.payload)
                if command.feedback is not None:
                    command.feedback.written(self._connected_monotonic)
                remaining = command.deadline - loop.time()
                if remaining <= 0:
                    self._abort_writer(writer)
                    self._record_tx_result(
                        status="write_timeout",
                        attempts=attempt,
                        error="EW11 write deadline expired",
                    )
                    return False
                await asyncio.wait_for(
                    writer.drain(),
                    timeout=min(self._timeout, remaining),
                )
                _LOGGER.debug(
                    "TX sent (attempt=%d/%d) len=%d",
                    attempt,
                    attempts,
                    len(command.payload),
                )
                self._record_tx_result(
                    status="sent",
                    attempts=attempt,
                    error=None,
                )
                return True
            except (OSError, TimeoutError) as exc:
                self._record_tx_result(
                    status="write_failed",
                    attempts=attempt,
                    error=repr(exc),
                )
                _LOGGER.debug(
                    "TX failed (attempt=%d/%d): %r",
                    attempt,
                    attempts,
                    exc,
                )
                self._abort_writer(writer)
                await self._close(reason=repr(exc), count_disconnect=True)
                if attempt < attempts:
                    await asyncio.sleep(
                        min(0.2, max(command.deadline - loop.time(), 0))
                    )

        _LOGGER.warning(
            "TX failed after %d attempts len=%d",
            attempts,
            len(command.payload),
        )
        return False

    def _record_tx_result(
        self,
        *,
        status: str,
        attempts: int,
        error: str | None,
    ) -> None:
        self._last_tx_at = datetime.now(timezone.utc)
        self._last_tx_status = status
        self._last_tx_attempts = attempts
        self._last_tx_error = error
        self._publish_health_change()

    def _command_timeout(self) -> float:
        return max((self._retry + 1) * (self._timeout + 0.2) + 1.0, 1.0)

    @staticmethod
    def _abort_writer(writer: asyncio.StreamWriter) -> None:
        transport = getattr(writer, "transport", None)
        abort = getattr(transport, "abort", None)
        if callable(abort):
            abort()
            return
        writer.close()

    def _mark_connected(self) -> None:
        self._connected = True
        self._connected_event.set()
        self._connection_stats.record_connected()
        self._connected_at = datetime.now(timezone.utc)
        self._connected_monotonic = time.monotonic()
        self._last_rx_monotonic = None
        self._unvalidated_rx = False
        self._assembly_expired = False
        self._response_failures = 0
        self._last_error = None
        self._publish_health_change()

    def _mark_rx(self) -> None:
        self._last_rx_at = datetime.now(timezone.utc)
        self._last_rx_monotonic = time.monotonic()
        self._last_valid_rx_monotonic = self._last_rx_monotonic
        self._unvalidated_rx = False
        self._assembly_expired = False
        self._response_failures = 0
        self._transport_failures_since_rx = 0
        self._transport_fault_since = None
        self._transport_fault_at = None
        self._transport_fault_attempts = 0
        self._publish_health_change()

    def _is_rx_stale(self) -> bool:
        silence = self._rx_silence_seconds()
        return silence is not None and silence >= self._rx_stale_after

    def _should_reconnect_for_rx_silence(self) -> bool:
        silence = self._rx_silence_seconds()
        return (
            silence is not None
            and silence >= self._rx_reconnect_after
            and (self._unvalidated_rx or self._response_failures >= 3)
            and (not self._codec.has_pending_frame or self._assembly_expired)
        )

    def _rx_silence_seconds(self) -> float | None:
        if self._last_rx_monotonic is not None:
            return round(time.monotonic() - self._last_rx_monotonic, 1)
        if self._connected_monotonic is not None:
            return round(time.monotonic() - self._connected_monotonic, 1)
        return None

    def _seconds_since_last_rx(self) -> float | None:
        if self._last_rx_at is None:
            return None
        return round((datetime.now(timezone.utc) - self._last_rx_at).total_seconds(), 1)

    def _health_state(self, stale: bool) -> str:
        if not self._connected:
            return "disconnected"
        if stale:
            return "stale"
        if self._last_rx_monotonic is None:
            return "connected_no_rx"
        return "receiving"

    def _health_signature(
        self,
    ) -> tuple[
        str,
        bool,
        bool,
        str | None,
        tuple[int, int, int],
        tuple[str | None, int, str | None],
    ]:
        return (
            self._health_state(self._is_rx_stale()),
            self._connected,
            self._running,
            self._last_error,
            self._connection_stats.signature(),
            (
                self._last_tx_status,
                self._last_tx_attempts,
                self._last_tx_error,
            ),
        )

    def _publish_health_change(self) -> None:
        signature = self._health_signature()
        if signature == self._last_health_signature:
            return
        self._last_health_signature = signature
        if self._health_listener is not None:
            self._health_listener()


def _isoformat_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()
