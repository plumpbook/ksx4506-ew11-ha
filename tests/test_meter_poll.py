import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.ksx4506_ew11 import meter_poll as mp


def test_first_reply_retry_and_uncertain_send():
    async def run(answer_on, transport=True, busy=False):
        co = SimpleNamespace(_transaction_lock=asyncio.Lock(),
            _client=SimpleNamespace(health_report=lambda: {'connected': True, 'connection_epoch': 1}),
            state_check=SimpleNamespace(report=lambda: {'active': busy}))
        poll = mp.MeterPoll(co)
        calls = []
        async def send(addr, sub, cmd, payload, **kwargs):
            calls.append((addr, sub, cmd, payload, kwargs['single_send']))
            assert calls[-1] == (48, 1, 1, b'', True)
            if len(calls) == answer_on:
                poll.observe(SimpleNamespace(addr=48, sub_id=sub, cmd=129, payload=bytes(8)))
            else:
                poll.observe(SimpleNamespace(addr=48, sub_id=2, cmd=129, payload=bytes(8)))
                poll.observe(SimpleNamespace(addr=48, sub_id=sub, cmd=129, payload=b'\xff'*8))
            return transport
        co._async_send_f7_command_unlocked = send
        row = {'sends': 0}
        with patch.object(mp, 'eligible_targets', return_value={(48, 1)}), patch.object(mp, 'REPLY_WAIT', .001):
            await poll.poll(1, row)
        return len(calls), row['result']
    assert asyncio.run(run(1)) == (1, 'response')
    assert asyncio.run(run(2)) == (2, 'response')
    assert asyncio.run(run(None)) == (2, 'no_response')
    assert asyncio.run(run(None, False)) == (1, 'not_sent')
    assert asyncio.run(run(None, busy=True)) == (0, 'busy')
