import asyncio
from types import SimpleNamespace

from ._integration_loader import load_integration_module


def test_actual_round_is_advanced_once_and_observed_on_stops_the_worker():
    mod = load_integration_module("retry_feedback")
    recovery = load_integration_module("recovery")

    async def exercise():
        rec = recovery.CommandRecovery(lambda: None, delays=(10, 10))
        match = lambda f: f.cmd == 0x81 and f.payload[2] == 1
        ack = lambda f: f.cmd == 0xc1 and f.sub_id == 0x22
        fb = mod.RetryFeedback((14, 0x22, 0x41, b"\x01"), 0x2f, 0x81, 3,
                               match, ack, lambda f: f.payload[2] == 0)

        def observe(ch2, *, epoch=1, sub=0x2f):
            rec.observe_feedback(SimpleNamespace(addr=14, sub_id=sub, cmd=0x81,
                                                payload=bytes([0, 1, ch2])), epoch)

        async def send():
            assert mod.current_feedback.get() is fb
            if fb.round == 1:
                observe(1)  # Not a confirmation before the first write.
                fb.written(1); fb.written(1)
                observe(0)
                fb.written(1)
                observe(0, epoch=2); observe(0, sub=0x3f)
                assert fb.times.keys() == {"first_write", "bundle_end"}
                observe(0)
                observe(0)
            else:
                assert fb.round == 2 and fb.advanced and fb.may_write()
                fb.written(1)
                observe(1)
                assert not fb.may_write()
            await asyncio.Event().wait()

        result = await asyncio.wait_for(rec.execute("test", (14, 0x2f), match, send,
                                                   feedback=fb), 1)
        assert result and match(result)
        assert fb.writes == 4 and fb.limit == 9 and fb.closed and not fb.may_write()
        assert rec.samples[-1]["policy"] == "light_on"
        assert fb.times.keys() >= {"early_retry", "target", "next_write"}
    asyncio.run(exercise())


def test_shadow_does_not_wake_backoff_or_suppress_writes():
    mod = load_integration_module("retry_feedback")
    async def exercise():
        ack = lambda f: f.cmd == 0xc1
        match = lambda f: f.payload[1] == 1
        fb = mod.RetryFeedback((14, 1, 0x41, b""), 1, 0x81, 1, match, ack)
        fb.round = 1
        fb.written(1)
        for value in (0, 1):
            fb.observe(SimpleNamespace(addr=14, sub_id=1, cmd=0x81, payload=bytes([0, value])), 1)
        async def untouched():
            return "original"
        assert await fb.step(untouched, allow_early=True) == "original"
        assert fb.may_write() and not fb.advanced
        fb.written(1)
        assert fb.post_target == 1 and fb.times.keys() >= {"candidate", "target", "next_write"}
    asyncio.run(exercise())


def test_ack_in_same_receive_batch_vetoes_early_retry():
    mod = load_integration_module("retry_feedback")
    async def exercise():
        fb = mod.RetryFeedback((14, 1, 0x41, b""), 1, 0x81, 1, lambda f: False,
                               lambda f: f.cmd==0xc1, lambda f: True)
        fb.round=1
        fb.written(1)
        for cmd in (0x81, 0xc1):
            fb.observe(SimpleNamespace(addr=14, sub_id=1, cmd=cmd, payload=b"\x00\x01"), 1)
        await fb.step(lambda: asyncio.sleep(0), allow_early=True)
        assert "candidate" in fb.times and not fb.advanced
    asyncio.run(exercise())
