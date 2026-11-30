"""Explicit, bounded status checks; no output commands or discovery admission."""
from __future__ import annotations

import asyncio  # noqa: ANYIO_OK - HA owns service and unload tasks
from collections.abc import Callable
from datetime import datetime, timezone
import re
import time
from typing import Any, TYPE_CHECKING

from .const import DOMAIN
from .devices.meter import METER_DEVICE_ID, METER_TYPES, METER_TYPE_SUB_IDS, iter_meter_states
from .ew11_health import state_query_connection_changed
from .protocol_types import KsFrame
from .response_validation import valid_response_payload

if TYPE_CHECKING:
    from .coordinator import Ksx4506Coordinator

CHECK_TIMEOUT = 2.0
ENDPOINT_COOLDOWN = 30.0
ENTRY_COOLDOWN = 5.0
WHOLE_METER = (METER_DEVICE_ID, METER_TYPE_SUB_IDS["all"])
METER_SEQUENCE = (0x0F, 1, 2, 3, 4, 5)
CADENCE_METERS = (1, 2, 4)
CADENCE_ROUNDS = 30
CADENCE_PERIOD = 10.0
_ENDPOINT = re.compile(r'^(?:0x)?([0-9a-f]{2})/(?:0x)?([0-9a-f]{2})$', re.IGNORECASE)
_SUMMARIES = {
    'idle': '등록된 주소를 선택해 상태를 다시 확인하세요',
    'checking': '해당 주소의 상태 응답 확인 중',
    'confirmed': '유효 상태 응답 확인 · 실제 출력 보증 아님',
    'no_response': '상태 요청 송신 후 유효 응답 미확인 · 고장 확정 아님',
    'unrecognized_response': '전체 계량 응답 수신 · 계량값 형식 또는 오류 바이트 확인 필요',
    'not_sent': '상태 요청을 송신하지 못함 · 장치 무응답 판정 아님',
    'transport_unconfirmed': '전송 완료를 확인하지 못함 · 장치 무응답 판정 아님',
    'busy': '제어 또는 다른 확인 처리 중 · 잠시 후 다시 확인하세요',
    'cooldown': '재조회 간격 제한 · 잠시 후 다시 확인하세요',
    'unregistered': '이 통합의 활성 등록 주소가 아닙니다',
    'unsupported': '이 주소의 상태 조회를 지원하지 않습니다',
    'stopped': '통합이 중지되어 상태를 확인하지 않았습니다',
    'disconnected': 'TCP 연결이 없어 상태 요청을 보내지 않았습니다',
    'cancelled': '상태 확인 취소 · 장치 무응답 판정 아님',
    'connection_changed': '확인 중 TCP 연결 종료 또는 변경 · 장치 무응답 판정 아님',
    'error': '상태 확인 처리 오류 · 장치 무응답 판정 아님',
}


def parse_endpoint(value: str) -> tuple[int, int]:
    match = _ENDPOINT.fullmatch(value)
    if match is None:
        raise ValueError('주소는 device ID/sub ID 형식입니다 (예: 0E/11). 채널 번호가 아닙니다.')
    return int(match[1], 16), int(match[2], 16)


def eligible_targets(coordinator: Ksx4506Coordinator) -> set[tuple[int, int]]:
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    entry = coordinator.config_entry
    if entry is None:
        return set()
    entities = er.async_entries_for_config_entry(er.async_get(coordinator.hass), entry.entry_id)
    devices = dr.async_get(coordinator.hass)
    active = [entity for entity in entities if entity.disabled_by is None
              and entity.device_id is not None
              and (device := devices.async_get(entity.device_id)) is not None
              and device.disabled_by is None]
    return {
        (device.addr, int(device.state.get('status_sub_id', device.sub_id)))
        for device in coordinator.registry.devices.values()
        if any(entity.unique_id == f'ksx4506_{device.key}'
               or entity.unique_id.startswith(f'ksx4506_{device.key}_') for entity in active)
    }


class StateCheck:
    def __init__(self, coordinator: Ksx4506Coordinator, *,
                 targets: Callable[[], set[tuple[int, int]]] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.coordinator = coordinator
        self._targets = targets or (lambda: eligible_targets(coordinator))
        self._clock = clock
        self._accepting = False
        self._meter_sequence_used = False
        self._water_report: dict[str, Any] = {'result': 'idle'}
        self._cadence_report: dict[str, Any] | None = None
        self.observe_meter: Callable[[KsFrame], None] | None = None
        self._task: asyncio.Task[dict[str, Any]] | None = None
        self._accepted_at: dict[tuple[int, int], float] = {}
        self._entry_accepted_at: float | None = None
        self._last: dict[str, Any] = {'result': 'idle', 'summary': _SUMMARIES['idle']}

    def resume(self) -> None:
        self._accepting = True
        if self._last.get('result') == 'stopped':
            self._last = {'result': 'idle', 'summary': _SUMMARIES['idle']}

    def report(self) -> dict[str, Any]:
        return {**self._last, 'active': self._task is not None, 'accepting': self._accepting,
                'timeout_seconds': CHECK_TIMEOUT, 'max_transmissions': 1,
                'endpoint_cooldown_seconds': ENDPOINT_COOLDOWN,
                'entry_cooldown_seconds': ENTRY_COOLDOWN}

    def _result(self, result: str, endpoint: tuple[int, int], **extra: Any) -> dict[str, Any]:
        return {'result': result, 'summary': _SUMMARIES[result],
                'endpoint': f'{endpoint[0]:02X}/{endpoint[1]:02X}',
                'updated_at': datetime.now(timezone.utc).isoformat(), **extra}

    def _publish(self, result: dict[str, Any]) -> dict[str, Any]:
        self._last = result
        self.coordinator._publish_registry_state()
        return result

    def _completed(self, endpoint: tuple[int, int], result: dict[str, Any]) -> dict[str, Any]:
        outcomes = getattr(self.coordinator, 'state_query_results', None)
        if outcomes is not None:
            outcomes[endpoint] = {**result, 'source': 'manual'}
        return self._publish(result)

    def _target_error(self, endpoint: tuple[int, int]) -> str | None:
        active = self._targets()
        if endpoint == WHOLE_METER:
            # The bus address is shared by the individual HA meters, not a device to register.
            return None if any((METER_DEVICE_ID, sub) in active for sub in METER_TYPES) else 'unregistered'
        if endpoint not in active:
            return 'unregistered'
        if endpoint not in self.coordinator._known_state_request_targets():
            return 'unsupported'
        return None

    async def check(self, endpoint: tuple[int, int]) -> dict[str, Any]:
        if not self._accepting:
            return self._publish(self._result('stopped', endpoint))
        if error := self._target_error(endpoint):
            return self._publish(self._result(error, endpoint))
        if self._task is not None:
            return self._result('busy', endpoint)
        if self.coordinator._transaction_lock.locked():
            return self._publish(self._result('busy', endpoint))
        health = self.coordinator._client.health_report()
        if not health.get('running'):
            return self._publish(self._result('stopped', endpoint))
        if not health.get('connected'):
            return self._publish(self._result('disconnected', endpoint))
        now = self._clock()
        remaining = max(
            ENDPOINT_COOLDOWN - (now - self._accepted_at.get(endpoint, float('-inf'))),
            ENTRY_COOLDOWN - (now - self._entry_accepted_at)
            if self._entry_accepted_at is not None else 0,
        )
        if remaining > 0:
            return self._publish(self._result('cooldown', endpoint,
                                             retry_after_seconds=round(remaining, 1)))
        self._accepted_at[endpoint] = self._entry_accepted_at = now
        deadline = asyncio.get_running_loop().time() + CHECK_TIMEOUT
        task = asyncio.create_task(self._run(endpoint, now, deadline))
        self._task = task
        self._publish(self._result('checking', endpoint))
        try:
            return await task
        finally:
            if self._task is task:
                self._task = None
                self.coordinator._publish_registry_state()

    async def _run(self, endpoint: tuple[int, int], started: float, deadline: float) -> dict[str, Any]:
        from .coordinator import _status_request_command, _status_response_command

        addr, sub_id = endpoint
        whole_meter = endpoint == WHOLE_METER
        receipt: dict[str, Any] = {}
        before = self.coordinator._client.health_report()
        try:
            async with asyncio.timeout_at(deadline):
                # Recheck after task scheduling; never wait behind user control.
                if not self._accepting:
                    return self._publish(self._result('stopped', endpoint))
                if self.coordinator._transaction_lock.locked():
                    return self._publish(self._result('busy', endpoint))
                if error := self._target_error(endpoint):
                    return self._publish(self._result(error, endpoint))
                if asyncio.get_running_loop().time() >= deadline:
                    return self._completed(endpoint, self._result('not_sent', endpoint,
                        transmission_attempts=0, reason='deadline_expired'))
                async with self.coordinator._transaction_lock:
                    matched = await self.coordinator._async_send_f7_command_until_unlocked(
                        addr, sub_id, _status_request_command(addr), b'',
                        lambda frame: frame.addr == addr and frame.sub_id == sub_id
                        and frame.cmd == _status_response_command(addr)
                        and (whole_meter or valid_response_payload(frame.addr, frame.cmd, frame.payload)),
                        max_attempts=1, interval=CHECK_TIMEOUT if whole_meter else 0.5,
                        single_send=True, deadline=deadline, query_receipt=receipt,
                    )
        except TimeoutError:
            matched = None
        except OSError:
            matched = None
        except asyncio.CancelledError:
            self._completed(endpoint, self._result('cancelled' if self._accepting else 'stopped', endpoint))
            raise
        except Exception as exc:  # noqa: BROAD_EXCEPT_OK - retain neutral operation outcome
            return self._completed(endpoint, self._result('error', endpoint, error_type=type(exc).__name__))
        after = self.coordinator._client.health_report()
        transmissions = max(0, int(after.get('tx_write_attempts', 0))
                            - int(before.get('tx_write_attempts', 0)))
        sent = (after.get('last_tx_at') != before.get('last_tx_at')
                and after.get('last_tx_status') == 'sent')
        if whole_meter:
            sent = bool(receipt.get('sent'))
            transmissions = receipt.get('transmission_attempts', transmissions)
        connection_changed = state_query_connection_changed(before, after)
        result = ('connection_changed' if connection_changed and (sent or matched is not None)
                  else 'confirmed' if matched is not None and (not whole_meter or sent)
                  else 'no_response' if sent else 'transport_unconfirmed' if transmissions else 'not_sent')
        extra = {}
        if whole_meter and matched is not None:
            data = matched.payload
            decoded = iter_meter_states(data, sub_id=sub_id, command_type=matched.cmd)
            extra = {'response_payload_length': len(data),
                     'decoded_meter_ids': [f'{sub:02X}' for sub, _ in decoded]}
            if not decoded and result == 'confirmed':
                result = 'unrecognized_response'
        if result in {'confirmed', 'no_response'} and not whole_meter:
            self.coordinator.device_vitality.record_probe(addr, sub_id, success=matched is not None)
        return self._completed(endpoint, self._result(result, endpoint,
            elapsed_seconds=round(self._clock() - started, 3),
            connection_epoch=after.get('connection_epoch', after.get('connect_successes')),
            connected=after.get('connected'),
            disconnect_count=after.get('disconnect_count'),
            transmission_attempts=transmissions,
            transport_status=after.get('last_tx_status') if sent or not matched else None, **extra))

    def cadence_report(self) -> dict[str, Any]:
        return self._cadence_report or {'result': 'idle'}

    async def water_timing(self, report_only: bool) -> dict[str, Any]:
        from .water_timing import measure
        if report_only or self._water_report['result'] != 'idle':
            return self._water_report
        if (not self._accepting or self._task or (48, 1) not in self._targets()
                or not self.coordinator._client.health_report().get('connected')):
            return {'result': 'not_started'}
        self._water_report['result'] = 'starting'
        self._task = asyncio.create_task(measure(self, self._water_report))
        try:
            return await self._task
        finally:
            self._task = None

    async def meter_sequence(self, *, cadence: bool = False) -> dict[str, Any]:
        co = self.coordinator
        if cadence and self._cadence_report is not None:
            return self.cadence_report()
        if (not self._accepting or (not cadence and self._meter_sequence_used) or self._task is not None
                or co._transaction_lock.locked() or self._target_error(WHOLE_METER)):
            return {'result': 'not_started'}
        if cadence and not {(METER_DEVICE_ID, sub) for sub in CADENCE_METERS} <= self._targets():
            return {'result': 'unregistered'}
        before = co._client.health_report()
        if not before.get('connected') or not before.get('running'):
            return {'result': 'disconnected'}
        now = self._clock()
        if self._entry_accepted_at is not None and now - self._entry_accepted_at < ENTRY_COOLDOWN:
            return {'result': 'cooldown'}
        self._entry_accepted_at = now
        if cadence:
            self._cadence_report = {'result': 'starting'}
        else:
            self._meter_sequence_used = True
        self._task = asyncio.create_task(self._run_meter_sequence(before, cadence=cadence))
        try:
            return await self._task
        finally:
            self._task = None

    async def _run_meter_sequence(self, before: dict[str, Any], *, cadence: bool) -> dict[str, Any]:
        co = self.coordinator
        loop = asyncio.get_running_loop()
        started = loop.time()
        tx: list[dict[str, Any]] = []
        rx: list[dict[str, Any]] = []
        dropped = 0
        def observe(frame: KsFrame) -> None:
            nonlocal dropped
            if frame.addr == METER_DEVICE_ID:
                if cadence and (frame.sub_id not in CADENCE_METERS or frame.cmd != 0x81):
                    return
                if len(rx) >= 512:
                    dropped += 1
                    return
                row: dict[str, Any] = {'ms': round(1000 * (loop.time() - started)),
                                       'sub': f'{frame.sub_id:02X}', 'cmd': f'{frame.cmd:02X}',
                                       'length': len(frame.payload)}
                if cadence:
                    payload = frame.payload
                    data = payload if len(payload) == 6 else payload[1:]
                    if (len(payload) in (6, 7, 8) and (len(payload) == 6 or payload[0] == 0)
                            and all(b >> 4 <= 9 and b & 15 <= 9 for b in data)):
                        values = iter_meter_states(payload, sub_id=frame.sub_id, command_type=frame.cmd)
                        if values:
                            row.update(instant=values[0][1]['instant'], total=values[0][1]['total'])
                rx.append(row)
        report: dict[str, Any] = {'started_at': datetime.now(timezone.utc).isoformat(), 'tx': tx, 'rx': rx}
        if cadence:
            self._cadence_report = report
            report['result'] = 'running'
        self.observe_meter = observe
        result = 'completed'
        try:
            targets = CADENCE_METERS * CADENCE_ROUNDS if cadence else METER_SEQUENCE
            for i, sub in enumerate(targets):
                if cadence:
                    due = started + i * CADENCE_PERIOD / len(CADENCE_METERS)
                    await asyncio.sleep(max(0.0, due - loop.time()))
                    if loop.time() - due >= CADENCE_PERIOD / len(CADENCE_METERS):
                        result = 'schedule_overrun'
                        break
                health = co._client.health_report()
                if not health.get('connected') or state_query_connection_changed(before, health):
                    result = 'connection_changed'
                    break
                if co._transaction_lock.locked():
                    if cadence:
                        tx.append({'sub': f'{sub:02X}', 'ms': round(1000 * (loop.time() - started)),
                                   'sent': False, 'skipped': 'busy'})
                        continue
                    result = 'busy'
                    break
                async with co._transaction_lock:
                    row = {'sub': f'{sub:02X}', 'ms': round(1000 * (loop.time() - started)),
                           'sent': False}
                    tx.append(row)
                    deadline = loop.time() + CHECK_TIMEOUT
                    async with asyncio.timeout_at(deadline):
                        row['sent'] = await co._async_send_f7_command_unlocked(
                            METER_DEVICE_ID, sub, 0x01, b'', single_send=True, deadline=deadline)
                    if not row['sent']:
                        result = 'send_not_confirmed'
                        break
                if not cadence and sub != METER_SEQUENCE[-1]:
                    await asyncio.sleep(0.2)
            if cadence and result == 'completed':
                await asyncio.sleep(max(0.0, started + CADENCE_ROUNDS * CADENCE_PERIOD - loop.time()))
            elif not cadence:
                await asyncio.sleep(5)
        except (TimeoutError, OSError):
            result = 'send_not_confirmed'
        finally:
            self.observe_meter = None
            if cadence:
                report['result'] = 'stopped'
        report.update(result=result, dropped=dropped, elapsed_s=round(loop.time() - started, 3),
                      connection_changed=state_query_connection_changed(before, co._client.health_report()))
        return report

    async def stop(self) -> None:
        self._accepting = False
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def register_state_check_service(hass) -> None:
    import voluptuous as vol
    from homeassistant.core import ServiceCall, SupportsResponse
    from homeassistant.exceptions import ServiceValidationError

    if hass.services.has_service(DOMAIN, 'check_state'):
        return

    async def check(call: ServiceCall) -> dict[str, Any]:
        coordinator = hass.data.get(DOMAIN, {}).get(call.data['entry_id'])
        if coordinator is None:
            raise ServiceValidationError('실행 중인 EW11 통합을 선택하세요.')
        try:
            endpoint = parse_endpoint(call.data['endpoint'])
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
        result = await coordinator.state_check.check(endpoint)
        if result['result'] != 'confirmed':
            detail = (f" · {result['retry_after_seconds']:.0f}초 후 다시 확인하세요"
                      if result['result'] == 'cooldown' else '')
            raise ServiceValidationError(result['summary'] + detail)
        return result

    hass.services.async_register(DOMAIN, 'check_state', check,
        schema=vol.Schema({vol.Required('entry_id'): str, vol.Required('endpoint'): str}),
        supports_response=SupportsResponse.OPTIONAL)

    async def meter_sequence(call: ServiceCall) -> dict[str, Any]:
        co = hass.data.get(DOMAIN, {}).get(call.data['entry_id'])
        if co is None:
            raise ServiceValidationError('실행 중인 EW11 통합을 선택하세요.')
        return await co.state_check.meter_sequence()

    hass.services.async_register(DOMAIN, 'check_meter_sequence', meter_sequence,
        schema=vol.Schema({vol.Required('entry_id'): str}), supports_response=SupportsResponse.ONLY)

    async def meter_cadence(call: ServiceCall) -> dict[str, Any]:
        co = hass.data.get(DOMAIN, {}).get(call.data['entry_id'])
        if co is None:
            raise ServiceValidationError('실행 중인 EW11 통합을 선택하세요.')
        if call.data.get('report_only'):
            return co.state_check.cadence_report()
        return await co.state_check.meter_sequence(cadence=True)

    hass.services.async_register(DOMAIN, 'measure_meter_cadence', meter_cadence,
        schema=vol.Schema({vol.Required('entry_id'): str, vol.Optional('report_only'): bool}),
        supports_response=SupportsResponse.ONLY)

    async def timing(call: ServiceCall) -> dict[str, Any]:
        co = hass.data.get(DOMAIN, {}).get(call.data['entry_id'])
        if co is None:
            raise ServiceValidationError('Select a running integration entry.')
        return await co.state_check.water_timing(call.data.get('report_only', False))

    hass.services.async_register(DOMAIN, 'measure_water_timing', timing,
        schema=vol.Schema({vol.Required('entry_id'): str, vol.Optional('report_only'): bool}),
        supports_response=SupportsResponse.ONLY)

    async def poll_report(call: ServiceCall) -> dict[str, Any]:
        co = hass.data.get(DOMAIN, {}).get(call.data['entry_id'])
        poll = getattr(co, 'meter_poll', None)
        return poll.report() if poll else {'running': False}

    hass.services.async_register(DOMAIN, 'meter_poll_report', poll_report,
        schema=vol.Schema({vol.Required('entry_id'): str}), supports_response=SupportsResponse.ONLY)
