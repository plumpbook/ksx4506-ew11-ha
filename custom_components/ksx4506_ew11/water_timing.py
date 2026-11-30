"""Bounded comparison of write timing, TCP input and parsed water replies."""
import asyncio  # noqa: ANYIO_OK - transport uses the HA event loop
from datetime import datetime, timezone

from .frame import Frame, FrameError
from .ew11_health import state_query_connection_changed

ARMS = (-1, 0, 60, 180, 180, 60, 0, -1) * 6
SLOT = 4.3


async def measure(check, report):
    co = check.coordinator
    loop = asyncio.get_running_loop()
    start = loop.time()
    ms = lambda: round((loop.time() - start) * 1000)
    pulse = asyncio.Event()
    tail = b''
    last_pulse = None
    before = co._client.health_report()
    tx, wire, parsed = [], [], []
    report.update(result='running', start=datetime.now(timezone.utc).isoformat(),
                  tx=tx, wire=wire, parsed=parsed)

    def read(chunk):
        nonlocal tail
        data = tail + chunk
        pos = 0
        while (idx := data.find(b'\xf7\x30\x01\x81', pos)) >= 0:
            if idx + 5 > len(data):
                break
            end = idx + 7 + data[idx+4]
            if end > len(data):
                break
            try:
                Frame.from_bytes(data[idx:end])
                valid = True
            except FrameError:
                valid = False
            if len(wire) < 512:
                wire.append({'ms': ms(), 'valid': valid})
            pos = idx + 1
        tail = data[idx:] if idx >= 0 else data[max(pos, len(data)-3):]

    def observe(f):
        nonlocal last_pulse
        if f.addr != 48 or f.cmd != 129:
            return
        if f.sub_id == 3:
            last_pulse = loop.time()
            pulse.set()
        elif f.sub_id == 1 and len(parsed) < 512:
            parsed.append(ms())

    check.observe_meter = observe
    co._client.observe_water_input = read
    try:
        for i, arm in enumerate(ARMS):
            due = start + i * SLOT
            await asyncio.sleep(max(0, due - loop.time()))
            row = {'arm': arm, 'sent': False}
            tx.append(row)
            if loop.time() - due > SLOT / 2:
                report['result'] = 'schedule_overrun'
                return report
            if arm >= 0:
                pulse.clear()
                try:
                    await asyncio.wait_for(pulse.wait(), 1.7)
                except TimeoutError:
                    row['skip'] = 'no_reference'
                    continue
                await asyncio.sleep(arm / 1000)
            health = co._client.health_report()
            if not health.get('connected') or state_query_connection_changed(before, health):
                report['result'] = 'connection_changed'
                return report
            if co._transaction_lock.locked():
                row['skip'] = 'busy'
                continue
            async with co._transaction_lock:
                row.update(ms=ms(), phase_ms=None if last_pulse is None else round((loop.time()-last_pulse)*1000))
                deadline = loop.time()+1
                async with asyncio.timeout_at(deadline):
                    row['sent'] = await co._async_send_f7_command_unlocked(
                        48, 1, 1, b'', single_send=True, deadline=deadline)
                if not row['sent']:
                    report['result'] = 'not_sent'
                    return report
        await asyncio.sleep(2)
        report['result'] = 'completed'
    finally:
        if report['result'] == 'running':
            report['result'] = 'interrupted'
        co._client.observe_water_input = None
        check.observe_meter = None
    return report
