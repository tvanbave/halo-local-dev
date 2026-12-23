"""Synthetic request accounting, expiry and fallback. No radio connections."""
import asyncio
import unittest
from unittest.mock import patch

from avionmesh_pi.lifecycle import reload_inventory
from avionmesh_pi.migration import MAX_SEQUENCE
from avionmesh_pi.radio_usage import RadioUsage
import test_observation_refresh as observation


class UsageTests(unittest.TestCase):
    def test_estimate_uses_only_closed_minutes_and_expires_idle_buckets(self):
        usage = RadioUsage(57)
        usage.record(57, 'startup')
        usage.record(60_000, 'feedback')
        self.assertIsNone(usage.status(57 + 59 * 60_000, 12_000_000)['per_day'])
        hour = 57 + 60 * 60_000
        usage.record(hour, 'routine')
        status = usage.status(hour, 12_000_000)
        self.assertEqual(status['since_start'], {'startup': 1, 'feedback': 1, 'routine': 1})
        self.assertEqual((status['per_day'], status['days_remaining']), (48, 250_000))
        day = 57 + 1440 * 60_000
        self.assertEqual(usage.status(day, MAX_SEQUENCE)['per_day'], 3)
        self.assertEqual(usage.status(day + 60_000, MAX_SEQUENCE)['per_day'], 1)
        silent = usage.status(day * 10, MAX_SEQUENCE)
        self.assertEqual((silent['sample_minutes'], silent['per_day']), (1440, 0))
        self.assertIsNone(silent['days_remaining'])
        self.assertEqual(silent['since_start'], status['since_start'])

    def test_window_size_is_bounded_and_totals_survive_eviction(self):
        usage = RadioUsage(0)
        for minute in range(5000):
            usage.record(minute * 60_000, 'routine')
        status = usage.status(5000 * 60_000, MAX_SEQUENCE)
        self.assertLessEqual(len(usage._buckets), 1440)
        self.assertEqual(status['per_day'], 1440)
        self.assertEqual(status['since_start'], {'routine': 5000})

    def test_warnings_work_before_estimate_and_at_high_use(self):
        usage = RadioUsage(0)
        for remaining, warning in ((MAX_SEQUENCE, None), (MAX_SEQUENCE // 10, 'low'),
                                   (MAX_SEQUENCE // 100, 'critical'), (0, 'exhausted')):
            self.assertEqual(usage.status(0, remaining)['warning'], warning)
        for _ in range(2000):
            usage.record(10, 'routine')
        self.assertEqual(usage.status(3_600_000, MAX_SEQUENCE)['warning'], 'low')
        self.assertEqual(usage.status(3_600_000, 4_000_000)['warning'], 'critical')


class RadioSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        t = self.fixture = observation.ObservationRefreshTests()
        await t.asyncSetUp()
        self.addAsyncCleanup(t.asyncTearDown)
        self.runtime = t.runtime
        self.mesh = t.mesh
        self.mesh.silent.add(0)
        self.ids = list(range(40001, 40011))
        self.omit = set()
        self.mesh.on_send = self.answer

    def answer(self, packet):
        if packet.mcp_address:
            return
        noun = packet.payload[1]
        for lamp in self.ids:
            if (lamp, noun) not in self.omit:
                self.mesh.reply(lamp, bytes((1, noun, packet.payload[4])) +
                                (b'\x80' if noun == 10 else b'\x01\x0b\xb8'))

    def inventory(self, size):
        self.ids = list(range(40001, 40001 + size))
        self.fixture.store.import_inventory({'devices': [
            dict(device_id=i, product_id=134 if i % 4 == 0 else 93, name=f'Lamp {i}', exposed=False)
            for i in self.ids], 'groups': []})
        reload_inventory(self.runtime)

    def reads(self):
        return [(p.mcp_address, p.payload[1]) for _, p in self.mesh.frames]

    async def passes(self, count, *, tick=None, **options):
        def checkpoint(_):
            completed = self.runtime.observation_refresh_progress['passes']
            if tick:
                tick(completed)
            return completed >= count
        await self.fixture.run_worker(checkpoint, broadcast_startup=True, shared_reads=True, **options)

    async def test_default_uses_startup_only_and_renews_only_due_fields(self):
        updated = False
        def tick(_):
            nonlocal updated
            p = self.runtime.observation_refresh_progress['passes']
            if p == 2 and not updated:
                self.mesh.reply(self.ids[0], bytes([1, 10, 0, 128]))
                updated = True
            return p == 3
        await self.fixture.run_worker(tick, broadcast_startup=True)
        self.assertTrue(updated)
        self.assertFalse(self.runtime.status()['radio_usage']['shared_enabled'])
        self.assertEqual(self.reads(), [(0, 10), (0, 29)] + [(self.ids[0], 29)] +
                         [(i, n) for i in self.ids[1:] for n in (10, 29)])

    async def test_startup_opt_out_also_disables_routine_broadcasts(self):
        await self.fixture.run_worker(lambda _: self.runtime.observation_refresh_progress['passes'] == 3,
                                      broadcast_startup=False, shared_reads=True)
        self.assertFalse(self.runtime.status()['radio_usage']['shared_enabled'])
        self.assertEqual(self.reads(), [(i, n) for i in self.ids for n in (10, 29)] * 2)

    async def test_normal_sweep_reuses_only_well_answered_fields(self):
        self.inventory(16)
        self.omit = {(self.ids[-1], 10), (self.ids[-1], 29)}
        self.runtime.mqtt_connection(True)
        start = self.runtime.status()['radio_usage']['remaining']
        await self.passes(5)
        cycle = [(0, 10), (0, 29), (self.ids[-1], 10), (self.ids[-1], 29)]
        self.assertEqual(self.reads(), cycle * 3)
        status = self.runtime.status()
        self.assertEqual(status['radio_usage']['since_start'], {'startup': 4, 'routine': 8})
        self.assertEqual(status['radio_usage']['remaining'], start - 12)
        self.assertEqual(status['radio_usage']['remaining'], status['sequence_history']['remaining'])
        self.assertEqual(status['radio_usage']['shared_fields'], ['brightness', 'color_temp'])
        self.assertEqual(status['startup_broadcast']['power_known'], 15)
        for state in self.runtime.device_states().values():
            self.assertTrue(state['brightness']['fresh'] and state['color_temp']['fresh'])
        self.assertEqual(len(self.runtime.device_states()), 16)
        for noun in (10, 29):
            times = [when for when, p in self.mesh.frames if not p.mcp_address and p.payload[1] == noun]
            for a, b in zip(times, times[1:]):
                self.assertGreaterEqual(b - a, 60_000)
                self.assertLess(b - a, 120_000)

    async def test_large_answering_mesh_does_not_fall_back_early(self):
        self.inventory(128)
        await self.passes(3)
        self.assertEqual(self.reads(), [(0, 10), (0, 29)] * 2)
        self.assertEqual(len(self.runtime.device_states()), 128)

    async def test_mid_size_individual_sweeps_renew_before_expiry(self):
        # The first sweep hears 47 lights. Over the next eight sweeps
        # unicast timing must not let later lights age out of availability.
        self.inventory(48)
        self.omit = {(self.ids[-1], noun) for noun in (10, 29)}
        latest = {}
        send = self.mesh.send
        async def deliver(frame):
            self.fixture.now += 180
            await send(frame)
            now, packet = self.mesh.frames[-1]
            targets = [packet.mcp_address] if packet.mcp_address else self.ids[:-1]
            for target in targets:
                key = target, packet.payload[1]
                if key in latest:
                    self.assertLess(now - latest[key], 120_000, key)
                latest[key] = now
        self.mesh.send = deliver
        await self.fixture.run_worker(lambda _: self.runtime.observation_refresh_progress['passes'] >= 9,
                                      broadcast_startup=True, tick=2)
        self.assertEqual(len(latest), 96)
        self.assertTrue(all(self.fixture.now - when < 120_000 for when in latest.values()))

    async def test_power_and_colour_have_independent_coverage_and_controller_tag_is_silent(self):
        self.omit = {(i, 29) for i in self.ids[:3]}
        self.runtime.mqtt_connection(True)
        self.runtime.core.controllers.local_modes = {40100}
        def with_controller(p):
            self.answer(p)
            if p.mcp_address == 0 and p.payload[1] == 10:
                self.assertEqual(p.payload[4], 0xd0)
                self.mesh.reply(40100, bytes([1, 10, 0xd0, 255]))
        self.mesh.on_send = with_controller
        with patch.object(self.runtime, '_probe_local_controllers'):
            await self.passes(3)
        self.assertEqual(self.runtime.status()['radio_usage']['shared_fields'], ['brightness'])
        self.assertEqual(self.reads(), [(0, 10), (0, 29)] + [(i, 29) for i in self.ids[:3]] +
                         [(0, 10)] + [(i, 29) for i in self.ids])
        self.assertFalse(self.runtime.controller_events)
        self.assertFalse(any('/event' in m['topic'] for m in self.fixture.messages))

    async def test_unanswered_routine_retires_shared_reads_and_checks_individually(self):
        def silent_after_startup(completed):
            if completed:
                self.omit = {(i, n) for i in self.ids for n in (10, 29)}
        await self.passes(5, tick=silent_after_startup)
        self.assertEqual(self.reads(), [(0, 10), (0, 29)] * 2 +
                         [(i, n) for i in self.ids for n in (10, 29)] * 2)
        self.assertFalse(self.runtime.status()['radio_usage']['shared_fields'])
        self.assertEqual(self.runtime._unanswered_power_reads, {})

    async def test_delayed_replies_only_suppress_fields_that_actually_arrived(self):
        self.omit = {(self.ids[0], n) for n in (10, 29)}
        answered = False
        def delayed(completed):
            nonlocal answered
            if completed == 2 and not answered and self.reads()[-1] == (0, 29):
                self.mesh.reply(self.ids[0], bytes([1, 10, 0xd0, 128]))
                answered = True
        await self.passes(3, tick=delayed)
        self.assertTrue(answered)
        self.assertEqual(self.reads()[-3:], [(0, 10), (0, 29), (self.ids[0], 29)])

    async def test_no_shared_reads_during_pending_operation_or_capture(self):
        await self.passes(1)
        self.fixture.now += 70_000
        self.runtime.diagnostics.start(self.ids[0], 30)
        self.assertFalse(await self.runtime._broadcast_readings(self.runtime.generation))
        self.fixture.now += 40_000
        self.fixture.store.begin('group_membership', self.ids[0], {'group': 300})
        self.assertFalse(await self.runtime._broadcast_readings(self.runtime.generation))
        self.assertEqual(self.reads(), [(0, 10), (0, 29)])

    async def test_dropped_packets_disable_further_broadcasts(self):
        await self.passes(1)
        self.fixture.now += 70_000
        def dropped(p):
            self.answer(p)
            self.mesh.dropped += 1
        self.mesh.on_send = dropped
        self.assertTrue(await self.runtime._broadcast_readings(self.runtime.generation))
        self.assertEqual(self.reads(), [(0, 10), (0, 29), (0, 10)])
        self.assertFalse(self.runtime.status()['radio_usage']['shared_fields'])

    async def test_reconnect_between_sweeps_forgets_the_old_relays_coverage(self):
        await self.passes(1)
        self.assertEqual(self.runtime.status()['radio_usage']['shared_fields'], ['brightness', 'color_temp'])
        self.runtime.session()
        self.fixture.now += 70_000
        self.assertFalse(self.runtime.status()['radio_usage']['shared_fields'])
        self.assertFalse(await self.runtime._broadcast_readings(self.runtime.generation))
        self.assertEqual(self.reads(), [(0, 10), (0, 29)])
        self.assertEqual(self.runtime.status()['radio_usage']['since_start'], {'startup': 2})

    async def test_reconnect_invalidates_an_unfinished_collection(self):
        await self.passes(1)
        self.fixture.now += 70_000
        self.mesh.on_send = lambda packet: self.runtime.session()
        self.assertFalse(await self.runtime._broadcast_readings(self.runtime.generation))
        self.assertEqual(self.reads(), [(0, 10), (0, 29), (0, 10)])
        self.assertFalse(self.runtime.status()['radio_usage']['shared_fields'])
        self.assertEqual(self.runtime.device_states(), {})

    async def test_send_error_disables_shared_reads_without_charging_a_second_attempt(self):
        await self.passes(1)
        self.fixture.now += 70_000
        with patch.object(self.mesh, 'send', side_effect=OSError) as send:
            self.assertFalse(await self.runtime._broadcast_readings(self.runtime.generation))
            self.fixture.now += 70_000
            self.assertFalse(await self.runtime._broadcast_readings(self.runtime.generation))
            self.assertEqual(send.await_count, 1)
        usage = self.runtime.status()['radio_usage']
        self.assertFalse(usage['shared_fields'])
        self.assertEqual(usage['since_start'], {'startup': 2, 'routine': 1})

    async def test_foreground_request_can_interrupt_routine_collection(self):
        await self.passes(1)
        self.fixture.now += 70_000
        async def interrupt(delay):
            self.assertFalse(self.runtime.operation.locked())
            self.assertIsNone(self.runtime._background_read_task)
            async with self.runtime.foreground_request():
                await self.runtime.control(self.ids[0], {'state': 'OFF'}, local=True, confirm=False)
            self.fixture.now += int(delay * 1000)
        self.mesh.on_send = None
        self.mesh.silent.add(self.ids[0])
        # As in the service, the active observation worker owns feedback.
        with patch.object(self.runtime, '_observation_task', asyncio.current_task()), \
                patch.object(self.runtime, '_wait_observation_refresh', side_effect=interrupt):
            self.assertTrue(await self.runtime._broadcast_readings(self.runtime.generation))
        self.assertEqual([(p.mcp_address, p.payload[0], p.payload[1]) for _, p in self.mesh.frames[2:]],
                         [(0, 1, 10), (self.ids[0], 0, 10)])
        self.assertTrue(self.runtime._group_refresh)
        self.assertEqual(self.runtime.status()['radio_usage']['since_start'], {'startup': 2, 'routine': 1, 'other': 1})

    async def test_failed_send_is_charged_once_and_offline_refusal_never_charged(self):
        start = self.runtime.status()['radio_usage']['remaining']
        with patch.object(self.mesh, 'send', side_effect=asyncio.TimeoutError):
            async with self.runtime._background_read('checks'):
                await self.runtime.read_light(self.ids[0], brightness_only=True)
        self.mesh.ready = False
        with self.assertRaises(RuntimeError):
            await self.runtime.read_light(self.ids[0], brightness_only=True)
        status = self.runtime.status()['radio_usage']
        self.assertEqual(status['since_start'], {'checks': 1})
        self.assertEqual(status['remaining'], start - 1)
