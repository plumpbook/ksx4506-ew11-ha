"""Native HA service/registry/diagnostic flow against a local fake bus only."""
import asyncio
from pathlib import Path
import socket
import tempfile
from types import MappingProxyType
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, service
from homeassistant import loader

from custom_components.ksx4506_ew11.const import DOMAIN
from custom_components.ksx4506_ew11.coordinator import Ksx4506Coordinator
from custom_components.ksx4506_ew11.diagnostic_sensors import KsxDeviceVitalitySensor
from custom_components.ksx4506_ew11.discovery import DeviceState
from custom_components.ksx4506_ew11.discovery_setup import async_prepare_discovery, async_stop_discovery
from custom_components.ksx4506_ew11.registry_bootstrap import async_restore_registry_devices_from_ha
from custom_components.ksx4506_ew11.protocol import Ksx4506Codec
from custom_components.ksx4506_ew11.guarded_registry import GuardedRegistry


async def main():
    mode = ['ack']
    packets = []
    async def bridge(reader, writer):
        codec = Ksx4506Codec()
        try:
            while data := await reader.read(1024):
                for frame in codec.feed(data):
                    packets.append((frame.addr, frame.sub_id, frame.cmd, frame.payload))
                    assert frame.cmd == 0x01 and frame.payload == b''
                    if mode[0] == 'water':
                        packet = codec.build_f7(48, 1, 129, bytes(8))
                        writer.write(packet[:3])
                        await writer.drain()
                        await asyncio.sleep(.01)
                        writer.write(packet[3:])
                        await writer.drain()
                    elif mode[0] == 'sequence':
                        if frame.sub_id == 4:
                            writer.write(codec.build_f7(0x30, 4, 0x81, bytes.fromhex('00 001234 123456')))
                            await writer.drain()
                    elif mode[0] == 'meter':
                        writer.write(codec.build_f7(0x30, 0x03, 0x81, b'\0' * 8))
                        writer.write(codec.build_f7(0x30, 0x0F, 0x81, bytes.fromhex('00 001234 123456')))
                        await writer.drain()
                    elif mode[0] != 'silent':
                        cmd = 0xC1 if mode[0] == 'ack' else 0x81
                        writer.write(codec.build_f7(14, 17, cmd, b'\0\1\0\1'))
                        await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(bridge, 'localhost', 0, family=socket.AF_INET)
    host, port = server.sockets[0].getsockname()[:2]
    with tempfile.TemporaryDirectory(prefix='ew11-state-check-') as directory:
        custom = Path(directory) / 'custom_components'
        custom.mkdir()
        (custom / DOMAIN).symlink_to(Path(__file__).resolve().parents[1] / 'custom_components' / DOMAIN)
        hass = HomeAssistant(directory)
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        entry = ConfigEntry(domain=DOMAIN, title='Synthetic bridge', data={'host': host}, options={},
            source='user', version=1, minor_version=1, unique_id='state-check-runtime',
            discovery_keys=MappingProxyType({}), subentries_data=None)
        hass.config_entries._entries[entry.entry_id] = entry
        await dr.async_load(hass)
        await er.async_load(hass)
        devices, entities = dr.async_get(hass), er.async_get(hass)
        members = []
        for channel in (1, 2, 3):
            key = f'0E11_light_{channel}'
            device = devices.async_get_or_create(config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, key)}, name=f'Synthetic channel {channel}')
            entity = entities.async_get_or_create('light', DOMAIN, f'ksx4506_{key}',
                config_entry=entry, device_id=device.id)
            members.append(entity.entity_id)
        co = Ksx4506Coordinator(hass, {'host': host, 'port': port, 'timeout': 0.1,
                                     'retry': 2, 'max_attempts': 10}, entry=entry)
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = co
        await async_prepare_discovery(hass, entry, co)
        await async_restore_registry_devices_from_ha(hass, entry, co.registry)
        clock = [1000.0]
        co.state_check._clock = lambda: clock[0]
        co.state_check.resume()
        sensor = KsxDeviceVitalitySensor(co, entry)
        initial_registry = set(entities.entities), set(devices.devices)
        try:
            # The native HA action form consumes these exact service descriptors.
            descriptions = await service.async_get_all_descriptions(hass)
            action = descriptions[DOMAIN]['check_state']
            assert action['name'] == '상태 다시 확인'
            assert action['fields']['entry_id']['selector']['config_entry']['integration'] == DOMAIN
            assert '채널 번호가 아닙니다' in action['fields']['endpoint']['description']
            assert hass.services.has_service(DOMAIN, 'review_discovery')
            await co._client.start()
            await asyncio.wait_for(co._client._connected_event.wait(), 2)
            async def call(endpoint='0E/11', entry_id=None):
                return await hass.services.async_call(DOMAIN, 'check_state',
                    {'entry_id': entry_id or entry.entry_id, 'endpoint': endpoint},
                    blocking=True, return_response=True)
            for _ in range(3):
                try:
                    await call()
                    raise AssertionError('ACK must not confirm a status query')
                except ServiceValidationError:
                    pass
                clock[0] += 30
            report = co.device_vitality_report()['devices'][0]
            assert report.get('state_response_count') == 0 and report.get('command_ack_count') == 3
            assert report['status'] == 'unknown'
            assert len(packets) == 3
            mode[0] = 'state'
            response = await call('0x0E/0x11')
            assert response is not None
            assert response['result'] == 'confirmed' and response['transmission_attempts'] == 1
            assert len(packets) == 4
            assert sensor.extra_state_attributes['state_check']['result'] == 'confirmed'
            assert sensor.extra_state_attributes['endpoint_summary'][0]['last_state_response_at']
            try:
                await call()
                raise AssertionError('Cooldown must reject the second tap')
            except ServiceValidationError:
                pass
            assert len(packets) == 4
            clock[0] += 30
            for target in ('0E/12', '11-3'):
                try:
                    await call(target)
                    raise AssertionError('Unregistered or invalid target must be blocked')
                except ServiceValidationError:
                    pass
            for entity_id in members:
                entities.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
            try:
                await call()
                raise AssertionError('Disabled endpoint must be blocked')
            except ServiceValidationError:
                pass
            assert len(packets) == 4
            for entity_id in members:
                entities.async_update_entity(entity_id, disabled_by=None)
            # A registered meter is visible, but this polling route is unsupported.
            meter = devices.async_get_or_create(config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, '3001_sensor')}, name='Synthetic passive meter')
            entities.async_get_or_create('sensor', DOMAIN, 'ksx4506_3001_sensor',
                config_entry=entry, device_id=meter.id)
            co.registry.devices['3001_sensor'] = DeviceState(
                key='3001_sensor', addr=0x30, sub_id=1, kind='sensor', state={})
            try:
                await call('30/01')
                raise AssertionError('Unsupported status query must be blocked')
            except ServiceValidationError:
                pass
            assert len(packets) == 4
            assert initial_registry[0] <= set(entities.entities)
            assert initial_registry[1] <= set(devices.devices)
            assert isinstance(co.registry, GuardedRegistry)
            assert not co.registry.guard.pending
            assert not any(event.action.startswith('admitted') for event in co.registry.guard.evidence.events)
            mode[0] = 'meter'
            response = await call('30/0F')
            assert response is not None
            assert response['result'] == 'confirmed' and response['transmission_attempts'] == 1
            assert response['decoded_meter_ids'] == ['01']
            assert packets[4:] == [(0x30, 0x0F, 0x01, b'')]
            assert co.registry.devices['3001_sensor'].state['total'] == 12345.6
            assert '300F_sensor' not in co.registry.devices
            clock[0] += 30
            mode[0] = 'sequence'
            async def replay():
                return await hass.services.async_call(DOMAIN, 'check_meter_sequence',
                    {'entry_id': entry.entry_id}, blocking=True, return_response=True)
            replay_result = await replay()
            assert replay_result is not None and replay_result['result'] == 'completed'
            tx, rx = replay_result['tx'], replay_result['rx']
            assert isinstance(tx, list) and isinstance(rx, list)
            assert all(isinstance(row, dict) and row['sent'] for row in tx)
            assert packets[5:] == [(0x30, sub, 1, b'') for sub in (15, 1, 2, 3, 4, 5)]
            assert [(row['sub'], row['cmd']) for row in rx if isinstance(row, dict)] == [('04', '81')]
            assert await replay() == {'result': 'not_started'}
            assert len(packets) == 11 and co.state_check.observe_meter is None
            clock[0] += 30
            async def cadence(report_only=False):
                return await hass.services.async_call(DOMAIN, 'measure_meter_cadence',
                    {'entry_id': entry.entry_id, 'report_only': report_only},
                    blocking=True, return_response=True)
            assert await cadence(True) == {'result': 'idle'}
            assert await cadence() == {'result': 'unregistered'}
            for sub in (2, 4):
                key = f'30{sub:02X}_sensor'
                dev = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, key)})
                entities.async_get_or_create('sensor', DOMAIN, f'ksx4506_{key}',
                    config_entry=entry, device_id=dev.id)
                co.registry.devices[key] = DeviceState(key=key, addr=48, sub_id=sub, kind='sensor', state={})
            mod = 'custom_components.ksx4506_ew11.state_check'
            with patch(f'{mod}.CADENCE_PERIOD', 0.6), patch(f'{mod}.CADENCE_ROUNDS', 2):
                measure = await cadence()
            assert measure is not None and measure['result'] == 'completed'
            assert packets[11:] == [(48, sub, 1, b'') for sub in (1, 2, 4, 1, 2, 4)]
            reads = measure['rx']
            assert isinstance(reads, list) and len(reads) == 2
            assert all(isinstance(r, dict) and r['sub'] == '04' and r['total'] == 12345.6 for r in reads)
            assert await cadence(True) == measure and await cadence() == measure
            assert len(packets) == 17 and co.state_check.observe_meter is None
            mode[0] = 'water'
            with patch('custom_components.ksx4506_ew11.water_timing.ARMS', (-1, 0)):
                timing = await co.state_check.water_timing(False)
            assert timing['result'] == 'completed' and timing['wire'][0]['valid']
            assert len(timing['parsed']) == 1 and timing['tx'][1]['skip'] == 'no_reference'
            assert await co.state_check.water_timing(False) == timing
            assert packets[17:] == [(48, 1, 1, b'')]
            from custom_components.ksx4506_ew11.meter_poll import MeterPoll
            co.meter_poll = MeterPoll(co)
            with patch('custom_components.ksx4506_ew11.meter_poll.SLOT', .65), patch(
                    'custom_components.ksx4506_ew11.meter_poll.REPLY_WAIT', .16):
                co.meter_poll.start()
                async with asyncio.timeout(8):
                    while len(co.meter_poll.records) < 3:
                        await asyncio.sleep(.01)
                await co.meter_poll.stop()
            assert packets[18:] == [(48, sub, 1, b'') for sub in (1, 2, 2, 4, 4)]
            assert [r['result'] for r in co.meter_poll.records] == ['response', 'no_response', 'no_response']
            clock[0] += 30
            # Cancellation while waiting must remove waiters and stop all owned work.
            mode[0] = 'silent'
            task = asyncio.create_task(call())
            while len(packets) < 24:
                await asyncio.sleep(0)
            await co.async_stop()
            try:
                await task
                raise AssertionError('Unloading must cancel the check')
            except asyncio.CancelledError:
                pass
            assert co.state_check.report()['result'] == 'stopped'
            assert not co._frame_waiters and co._client._cmd_queue.empty()
            assert co._client._worker_task is None and not co._transaction_lock.locked()
            print('native HA state-check flow: action descriptors, ACK/status distinction, one transmission, '
                  'cooldown, invalid/unregistered/disabled/unsupported guards, approval preservation, '
                  'cancel/unload cleanup, zero output commands: passed')
        finally:
            await co.async_stop()
            await async_stop_discovery(hass, entry)
            await hass.async_stop()
    server.close()
    await server.wait_closed()


if __name__ == '__main__':
    asyncio.run(main())
