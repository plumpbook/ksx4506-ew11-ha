"""Optional staggered, read-only metering with a single response-driven retry."""
import asyncio  # noqa: ANYIO_OK - coordinator owns and cancels the task
from collections import deque
from datetime import datetime, timezone
import logging
import time

from .state_check import eligible_targets

OPTION = 'poll_water_gas_hot_water'
SUBS = (1, 2, 4, 5)
SLOT = 10 / len(SUBS)
REPLY_WAIT = 1.35
# Shift only the hot-water slot; never add a request or move the cycle anchor.
HOT_WATER_OFFSETS = (0.0, 0.12, 0.24)
_LOGGER = logging.getLogger(__name__)


class MeterPoll:
    def __init__(self, coordinator):
        self.co = coordinator
        self.task = None
        self.events = {s: asyncio.Event() for s in SUBS}
        self.received = {}
        self.records = deque(maxlen=360)
        self.started = None

    def start(self):
        if self.task is None or self.task.done():
            self.started = time.time()
            self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def observe(self, f):
        if f.addr != 48 or f.sub_id not in SUBS or f.cmd != 129:
            return
        p = f.payload
        if len(p) not in (6, 7, 8) or (len(p) != 6 and p[0] != 0):
            return
        if any((b >> 4) > 9 or (b & 15) > 9 for b in p):
            return
        self.received[f.sub_id] = time.time()
        self.events[f.sub_id].set()

    def freshness(self, sub):
        last = self.received.get(sub)
        return {'last_meter_response': datetime.fromtimestamp(last, timezone.utc).isoformat() if last else None,
                'reading_status': '응답 대기' if not last else
                                  '갱신 지연' if time.time() - last > 120 else '정상'}

    def report(self):
        return {'started': self.started, 'running': bool(self.task and not self.task.done()),
                'records': list(self.records), 'last_received': dict(self.received)}

    async def run(self):
        loop = asyncio.get_running_loop()
        due, index = loop.time(), 0
        hot_phase = 0
        while True:
            sub = SUBS[index % len(SUBS)]
            offset = HOT_WATER_OFFSETS[hot_phase] if sub == 4 else 0.0
            await asyncio.sleep(max(0, due + offset - loop.time()))
            row = {'at': time.time(), 'sub': sub, 'sends': 0, 'result': 'pending'}
            if sub == 4:
                row['phase_ms'] = round(offset * 1000)
            try:
                await self.poll(sub, row)
            except (TimeoutError, OSError):
                row['result'] = 'transport_unconfirmed'
            except Exception:  # noqa: BROAD_EXCEPT_OK - keep the polling task alive
                row['result'] = 'error'
                _LOGGER.exception('Meter read failed for sub %02X', sub)
            if sub == 4 and row['result'] == 'no_response' and row['sends'] == 2:
                hot_phase = (hot_phase + 1) % len(HOT_WATER_OFFSETS)
            self.records.append(row)
            self.co._publish_registry_state({key for key, dev in self.co.registry.devices.items()
                                             if dev.addr == 48 and dev.sub_id == sub})
            index += 1
            due += SLOT
            # A second response wait may slightly overrun one slot. Keep the
            # cycle anchor unless an entire subsequent slot was missed.
            if due + SLOT < loop.time():
                due = loop.time() + SLOT

    async def poll(self, sub, row):
        co = self.co
        event = self.events[sub]
        event.clear()
        epoch = co._client.health_report().get('connection_epoch')
        for attempt in (1, 2):
            health = co._client.health_report()
            if not health.get('connected') or health.get('connection_epoch') != epoch:
                row['result'] = 'disconnected'
                return
            if event.is_set():
                break
            if (48, sub) not in eligible_targets(co):
                row['result'] = 'inactive'
                return
            if co._transaction_lock.locked() or co.state_check.report()['active']:
                row['result'] = 'busy'
                return
            async with co._transaction_lock:
                deadline = asyncio.get_running_loop().time() + 0.8
                async with asyncio.timeout_at(deadline):
                    sent = await co._async_send_f7_command_unlocked(
                        48, sub, 1, b'', single_send=True, deadline=deadline)
                if not sent:
                    row['result'] = 'not_sent'
                    return
                row['sends'] = attempt
            try:
                await asyncio.wait_for(event.wait(), REPLY_WAIT)
                break
            except TimeoutError:
                continue
        if event.is_set() and co._client.health_report().get('connection_epoch') == epoch:
            row.update(result='response', rx=self.received[sub])
        else:
            row['result'] = 'no_response'
