"""dev99: faster recovery from a quiet relay light, and no lost Home Assistant commands meanwhile.

On 2026-12-01 the relay light went quiet. The bridge needed minutes to notice, because only
unanswered writes counted and an idle mesh sends none. Home Assistant then marked the lamp
unavailable during each reconnect, so a light group left it out of an "off" command.
Synthetic only; no radio, broker or Home Assistant.
"""
import asyncio
import tempfile
import unittest
from unittest.mock import patch

from avionmesh_pi import runtime as runtime_module
from avionmesh_pi.mqtt import COMMAND_LIFETIME_MS, HELD_COMMAND_MS, MqttService, merge_light_values
from avionmesh_pi.protocol import decrypt_mcp
from avionmesh_pi.relay_health import (PROBE_MISSES, PROBE_QUIET_MS, PROBE_RETRY_MS, RelayHealth,
                                       SKIP_FIRST_SECONDS)
from avionmesh_pi.runtime import AVAILABILITY_HOLD_MS, Runtime
from support import synthetic_store
from test_relay_health import LIVING, TALL, Clock, LoopTransport, StoreCase
from test_service import INVENTORY, KEY, FakeTransport

LAMP = 40002  # an exposed A19 in the synthetic inventory


class ProbeHealthTests(StoreCase):
    def test_probe_waits_for_quiet_then_retries_sooner_after_a_miss(self):
        h = self.health
        h.start(TALL)
        self.assertFalse(h.probe_due())
        self.clock.advance(PROBE_QUIET_MS - 1)
        self.assertFalse(h.probe_due())
        self.clock.advance(1)
        self.assertTrue(h.probe_due())
        h.probe_started()
        self.assertFalse(h.probe_due(), 'one probe at a time')
        h.sent()
        h.probe_finished()
        self.assertEqual(h.probe_misses, 1)
        self.assertFalse(h.silent())
        self.clock.advance(PROBE_RETRY_MS - 1)
        self.assertFalse(h.probe_due())
        self.clock.advance(1)
        self.assertTrue(h.probe_due())
        h.probe_started(); h.sent(); h.probe_finished()
        self.assertEqual(h.probe_misses, PROBE_MISSES)
        self.assertTrue(h.silent())

    def test_any_frame_clears_misses_and_restarts_the_quiet_wait(self):
        h = self.health
        h.start(TALL)
        self.clock.advance(PROBE_QUIET_MS)
        h.probe_started(); h.sent(); h.probe_finished()
        h.heard()
        self.assertEqual(h.probe_misses, 0)
        self.assertFalse(h.probe_due())
        self.clock.advance(PROBE_RETRY_MS)
        self.assertFalse(h.probe_due(), 'after a reply the full quiet wait applies again')
        self.clock.advance(PROBE_QUIET_MS)
        self.assertTrue(h.probe_due())

    def test_answered_or_unsent_probe_is_not_a_miss(self):
        h = self.health
        h.start(TALL)
        self.clock.advance(PROBE_QUIET_MS)
        h.probe_started()
        h.probe_finished()  # refused before anything was sent
        self.assertEqual(h.probe_misses, 0)
        self.clock.advance(PROBE_QUIET_MS)
        h.probe_started(); h.sent(); self.clock.advance(100); h.heard(); h.probe_finished()
        self.assertEqual(h.probe_misses, 0)

    def test_probe_state_is_per_connection(self):
        h = self.health
        h.start(TALL)
        self.clock.advance(PROBE_QUIET_MS)
        h.probe_started(); h.sent(); h.probe_finished()
        h.start(LIVING)
        self.assertEqual((h.probe_misses, h.probes), (0, 0))
        h.stop()
        self.assertFalse(h.probe_due())
        self.assertFalse(h.silent())

    def test_first_skip_is_five_minutes(self):
        self.assertEqual(SKIP_FIRST_SECONDS, 300)
        h = self.health
        h.start(TALL)
        self.clock.advance(PROBE_QUIET_MS)
        for _ in range(PROBE_MISSES):
            h.probe_started(); h.sent(); h.probe_finished()
        switch = h.mark_silent()
        self.assertEqual(switch['skipped_until'] - switch['at'], 300)
        self.assertEqual(switch['probe_misses'], PROBE_MISSES)


class AnsweringTransport(LoopTransport):
    """A healthy relay: every write gets some frame back."""
    def __init__(self, addresses):
        super().__init__(addresses)
        self.sent = 0

    async def send(self, frame):
        self.sent += 1
        self.queue.put_nowait((b'\x00' * 14, 0))


class CountingTransport(LoopTransport):
    def __init__(self, addresses):
        super().__init__(addresses)
        self.sent = 0

    async def send(self, frame):
        self.sent += 1


class ProbeLoopTests(unittest.IsolatedAsyncioTestCase):
    transport_class = CountingTransport

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = synthetic_store(self.temp.name, KEY)
        self.store.import_inventory(INVENTORY)
        self.clock = Clock()
        self.transport = self.transport_class([TALL, LIVING])
        self.runtime = Runtime(self.store, KEY, self.transport, clock=self.clock)
        self.runtime.relay_health.wall = lambda: self.clock.wall
        exchange = self.runtime.exchange
        self.runtime.exchange = lambda *a, **k: exchange(*a, **dict(k, timeout=0.05))
        self.real_sleep = asyncio.sleep
        async def skip_backoff(delay):
            await self.real_sleep(0)
        self.patch = patch('avionmesh_pi.runtime.asyncio.sleep', side_effect=skip_backoff)
        self.patch.start()
        self.task = asyncio.create_task(self.runtime.bluetooth_loop())
        self.assertEqual(await asyncio.wait_for(self.transport.connects.get(), 2), TALL)
        self.heard_lamp()

    async def asyncTearDown(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        probe = self.runtime._relay_probe_task
        if probe is not None:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    def heard_lamp(self):
        self.runtime.local_light_states[LAMP] = {'brightness': (128, self.clock())}

    async def until(self, condition, seconds=3):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while not condition():
            if loop.time() > deadline:
                self.fail('condition not reached')
            await self.real_sleep(0.02)


class QuietRelayTests(ProbeLoopTests):
    async def test_two_missed_probes_replace_a_quiet_relay_in_about_thirty_seconds(self):
        health = self.runtime.relay_health
        self.clock.advance(PROBE_QUIET_MS)
        await self.until(lambda: health.probe_misses == 1)
        self.assertEqual(self.transport.sent, 1, 'one read-only probe, no setter')
        self.assertEqual(self.transport.disconnects, 0)
        self.clock.advance(PROBE_RETRY_MS)
        self.assertEqual(await asyncio.wait_for(self.transport.connects.get(), 3), LIVING)
        self.assertEqual(self.transport.sent, 2)
        switch = self.runtime.status()['relay_health']['last_switch']
        self.assertEqual((switch['from'], switch['probe_misses']), (TALL, 2))
        self.assertEqual(switch['skipped_until'] - switch['at'], SKIP_FIRST_SECONDS)
        self.assertEqual(self.runtime.core.counts['relay_silent_switches'], 1)

    async def test_no_probe_while_the_radio_is_busy(self):
        self.clock.advance(PROBE_QUIET_MS)
        async with self.runtime.operation:
            await self.real_sleep(0.7)
            self.assertEqual(self.transport.sent, 0)
        self.runtime._foreground_requests += 1
        try:
            await self.real_sleep(0.7)
            self.assertEqual(self.transport.sent, 0)
        finally:
            self.runtime._foreground_requests -= 1
        await self.until(lambda: self.transport.sent == 1)

    async def test_nothing_to_probe_without_a_recent_light(self):
        self.runtime.local_light_states.clear()
        self.clock.advance(PROBE_QUIET_MS * 3)
        await self.real_sleep(0.7)
        self.assertEqual(self.transport.sent, 0)
        self.assertEqual(self.transport.disconnects, 0)


class FixedRelayTests(ProbeLoopTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        del self.transport.relay_skipped

    async def test_a_fixed_relay_is_never_probed(self):
        self.clock.advance(PROBE_QUIET_MS * 3)
        await self.real_sleep(0.7)
        self.assertEqual((self.transport.sent, self.transport.disconnects), (0, 0))


class HealthyRelayTests(ProbeLoopTests):
    transport_class = AnsweringTransport

    async def test_an_answering_relay_is_kept(self):
        health = self.runtime.relay_health
        for _ in range(3):
            self.clock.advance(PROBE_QUIET_MS)
            sent = self.transport.sent
            await self.until(lambda: self.transport.sent == sent + 1)
            await self.until(lambda: self.runtime._relay_probe_task.done())
        self.assertEqual(health.probe_misses, 0)
        self.assertEqual(self.transport.disconnects, 0)
        self.assertEqual(self.runtime.status()['relay_health']['probes'], 3)


class ProbeTargetTests(StoreCase):
    def setUp(self):
        super().setUp()
        inventory = {'devices': INVENTORY['devices'] + [
            {'device_id': 40003, 'product_id': 134, 'name': 'Other', 'exposed': False}], 'groups': []}
        self.store.import_inventory(inventory)
        self.runtime = Runtime(self.store, KEY, FakeTransport(), clock=self.clock)

    def test_relay_itself_then_newest_light(self):
        r = self.runtime
        self.assertIsNone(r._probe_target())
        r.local_light_states[LAMP] = {'brightness': (1, 5)}
        r.local_light_states[40003] = {'brightness': (1, 9)}
        self.assertEqual(r._probe_target(), 40003)
        r.relay_identity.recorded = LAMP
        self.assertEqual(r._probe_target(), LAMP)
        r.relay_identity.recorded = 40001  # a keypad cannot answer a light read
        self.assertEqual(r._probe_target(), 40003)

    def test_quarantined_light_is_never_probed(self):
        r = self.runtime
        r.local_light_states[40003] = {'brightness': (1, 9)}
        r.relay_identity.recorded = 40003
        self.store.begin('remove', 40003, {})
        self.assertIsNone(r._probe_target())


class HoldCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = synthetic_store(self.temp.name, KEY)
        self.store.import_inventory(INVENTORY)
        self.clock = Clock()
        self.transport = FakeTransport()
        self.runtime = Runtime(self.store, KEY, self.transport, clock=self.clock)
        self.runtime.mesh_ready = self.runtime.mqtt_ready = True
        self.runtime.session()
        self.runtime.core.states[LAMP] = {'brightness': (128, self.clock())}
        self.output = []
        self.runtime.sink = self.output.append
        p = self.runtime.core.prefix
        self.topics = {'bridge': p + '/availability', 'mesh': p + '/mesh/availability',
                       'lamp': f'{p}/light/{LAMP}/availability'}

    async def asyncTearDown(self):
        self.store.close()
        self.temp.cleanup()

    def published(self, name):
        return [m['payload'] for m in self.output if m['topic'] == self.topics[name]]

    def drop_link(self):
        self.transport.ready = False
        self.runtime.mesh_ready = False
        self.runtime.session()

    def restore_link(self):
        self.transport.ready = True
        self.runtime.mesh_ready = True
        self.runtime.session()


class AvailabilityHoldTests(HoldCase):
    async def test_short_reconnect_never_marks_lights_unavailable(self):
        self.drop_link()
        self.assertTrue(self.runtime.availability_hold_active())
        for name in self.topics:
            self.assertNotIn('offline', self.published(name), name)
        self.clock.advance(20_000)
        self.runtime.emit(self.runtime._light_publications(include_state=False))  # the 30 s poll
        self.assertNotIn('offline', self.published('lamp'))
        self.restore_link()
        self.assertEqual(self.published('bridge'), ['online'])
        self.assertEqual(self.published('mesh'), ['online'])
        self.assertNotIn('offline', self.published('lamp'), 'not re-read yet, still held')
        # The fresh read in the new session publishes normally and ends the hold.
        self.runtime.core.states[LAMP] = {'brightness': (0, self.clock())}
        self.runtime.emit(self.runtime._light_publications(include_state=False))
        self.assertEqual(self.published('lamp'), ['online'])
        self.assertFalse(self.runtime.availability_hold_active())
        self.assertEqual(self.runtime.core.counts['availability_holds'], 1)

    async def test_long_outage_shows_the_truth_when_the_hold_ends(self):
        self.drop_link()
        self.clock.advance(AVAILABILITY_HOLD_MS - 1)
        self.runtime.session()  # a failed reconnect attempt does not extend the hold
        self.assertNotIn('offline', self.published('mesh'))
        self.clock.advance(1)
        self.runtime.emit([])
        for name in self.topics:
            self.assertEqual(self.published(name), ['offline'], name)
        self.assertFalse(self.runtime.availability_hold_active())

    async def test_light_not_reread_after_reconnect_goes_offline_when_the_hold_ends(self):
        self.drop_link()
        self.restore_link()
        self.clock.advance(AVAILABILITY_HOLD_MS)
        self.runtime.emit(self.runtime._light_publications(include_state=False))
        self.assertEqual(set(self.published('lamp')), {'offline'})
        self.assertNotIn('offline', self.published('mesh'))

    async def test_hold_ends_on_its_own_timer(self):
        with patch.object(runtime_module, 'AVAILABILITY_HOLD_MS', 20):
            self.drop_link()
        await asyncio.sleep(0.1)
        self.assertEqual(self.published('mesh'), ['offline'])
        self.assertIsNone(self.runtime.availability_hold_until)

    async def test_no_hold_without_home_assistant_or_before_first_connection(self):
        self.runtime.mqtt_connection(False)
        self.output.clear()
        self.runtime.mqtt_ready = True  # broker back but bridge never went online again
        self.runtime.core.ready_since = None
        self.drop_link()
        self.assertFalse(self.runtime.availability_hold_active())
        self.assertIn('offline', self.published('mesh'))

    async def test_broker_loss_ends_the_hold(self):
        self.drop_link()
        self.runtime.mqtt_connection(False)
        self.assertIsNone(self.runtime.availability_hold_until)
        self.assertIn('offline', self.published('mesh'))

    async def test_inventory_reload_on_a_healthy_link_is_not_a_hold(self):
        self.runtime.session(preserve_lights=(LAMP,))
        self.assertIsNone(self.runtime.availability_hold_until)


class HeldCommandTests(HoldCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mqtt = MqttService(self.runtime, {'host': 'unused.invalid'})
        self.mqtt.outbox.connection(True)
        self.runtime.sink = lambda m: (self.output.append(m), self.mqtt.outbox.put(m))
        self.prefix = self.runtime.core.prefix

    def send(self, target, payload):
        self.mqtt.ingest(f'{self.prefix}/light/{target}/set', payload, False)

    async def run_commands(self):
        task = asyncio.create_task(self.mqtt.command_loop())
        try:
            await asyncio.sleep(0.05)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_group_off_during_reconnect_reaches_the_lamp_once(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"OFF","transition":0}')
        self.assertEqual(self.mqtt.counts['held_command'], 1)
        self.assertEqual(self.transport.frames, [])
        self.clock.advance(8_000)
        self.restore_link()
        intent = self.mqtt.commands[0]
        self.assertEqual((intent.received, intent.generation), (self.clock(), self.runtime.generation))
        self.assertEqual(intent.values, {'state': 'OFF'})
        await self.run_commands()
        self.assertEqual(self.mqtt.counts['commands_sent'], 1)
        setters = [p for p in map(lambda f: decrypt_mcp(f, KEY), self.transport.frames) if p.payload[0] == 0]
        self.assertEqual(len(setters), 1, 'one setter; any other frame is a read-back')
        self.assertEqual((setters[0].payload[1], setters[0].payload[5]), (10, 0))  # brightness 0 = off
        self.assertFalse(self.mqtt.held)

    async def test_newest_command_wins_while_held(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON","brightness":200}')
        self.send(LAMP, b'{"color_temp":3000}')
        self.send(LAMP, b'{"brightness":90}')
        self.assertEqual(self.mqtt.held[0].values, {'color_temp': 3000, 'brightness': 90})
        self.send(LAMP, b'{"state":"OFF"}')
        self.assertEqual(self.mqtt.held[0].values, {'state': 'OFF'})
        self.assertEqual(self.mqtt.held[0].field_times, {'state': self.clock()})

    async def test_fresh_colour_cannot_revive_expired_on_or_level(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON","brightness":200}')
        self.clock.advance(35_000)
        self.send(LAMP, b'{"color_temp":3000}')
        self.clock.advance(1_000)
        self.restore_link()
        self.assertEqual(self.mqtt.commands[0].values, {'color_temp': 3000})
        self.assertEqual(self.mqtt.counts['held_fields_expired'], 2)
        self.assertEqual(self.mqtt.counts['held_command_expired'], 0)
        await self.run_commands()
        packets = [decrypt_mcp(frame, KEY) for frame in self.transport.frames]
        self.assertEqual([p.payload[1] for p in packets if p.payload[0] == 0], [29])

    async def test_queued_adjustments_keep_separate_ages_when_link_drops(self):
        self.send(LAMP, b'{"color_temp":3000}')
        self.clock.advance(2_000)
        self.send(LAMP, b'{"brightness":90}')
        self.drop_link()
        self.clock.advance(HELD_COMMAND_MS - 1_000)
        self.restore_link()
        self.assertEqual(self.mqtt.commands[0].values, {'brightness': 90})
        self.assertEqual(self.mqtt.counts['held_fields_expired'], 1)

    async def test_expired_live_queue_cannot_enter_a_hold(self):
        self.send(LAMP, b'{"state":"ON"}')
        self.clock.advance(COMMAND_LIFETIME_MS + 1)
        self.drop_link()
        self.assertFalse(self.mqtt.held)
        self.assertEqual(self.mqtt.counts['expired_command'], 1)

    async def test_second_disconnect_preserves_the_first_receipt_time(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON"}')
        self.clock.advance(20_000)
        self.restore_link()
        self.send(LAMP, b'{"color_temp":4000}')
        self.drop_link()
        self.clock.advance(11_000)
        self.restore_link()
        self.assertEqual(self.mqtt.commands[0].values, {'color_temp': 4000})

    async def test_held_expiry_checked_again_before_first_setter(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON"}')
        self.clock.advance(HELD_COMMAND_MS - 1)
        self.send(LAMP, b'{"color_temp":3000}')
        self.restore_link()
        self.assertEqual(self.mqtt.commands[0].values, {'state': 'ON', 'color_temp': 3000})
        self.clock.advance(2)
        await self.run_commands()
        packets = [decrypt_mcp(frame, KEY) for frame in self.transport.frames]
        self.assertEqual([p.payload[1] for p in packets if p.payload[0] == 0], [29])

    async def test_held_targets_keep_arrival_order_and_expire_individually(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON","brightness":100,"color_temp":3000}')
        self.send(291, b'{"state":"ON"}')
        self.clock.advance(2_000)
        self.send(LAMP, b'{"state":"OFF"}')
        self.assertEqual([c.target for c in self.mqtt.held], [LAMP, 291, LAMP])
        self.clock.advance(HELD_COMMAND_MS - 1_000)
        self.restore_link()
        self.assertEqual([c.target for c in self.mqtt.commands], [LAMP])
        self.assertEqual(self.mqtt.counts['held_command_expired'], 2)
        self.assertEqual(self.mqtt.commands[0].values, {'state': 'OFF'})

    async def test_old_held_commands_are_not_sent(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON"}')
        self.clock.advance(HELD_COMMAND_MS + 1)
        self.restore_link()
        self.assertFalse(self.mqtt.commands)
        self.assertEqual(self.mqtt.counts['held_command_expired'], 1)
        await self.run_commands()
        self.assertEqual(self.transport.frames, [])

    async def test_scenes_invalid_commands_and_ended_holds_are_not_held(self):
        self.drop_link()
        self.mqtt.ingest(f'{self.prefix}/scene/{"0" * 32}/set', b'ON', False)
        self.send(LAMP, b'{"state":"ON","flash":"short"}')
        self.assertEqual((self.mqtt.counts['offline_command'], self.mqtt.counts['invalid_command']), (1, 1))
        self.runtime._end_availability_hold()
        self.send(LAMP, b'{"state":"ON"}')
        self.assertEqual(self.mqtt.counts['offline_command'], 2)
        self.assertFalse(self.mqtt.held)

    async def test_broker_loss_drops_held_commands(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON"}')
        self.mqtt._connection(False)
        self.assertFalse(self.mqtt.held)
        self.assertEqual(self.mqtt.counts['broker_commands_dropped'], 1)

    async def test_metrics_show_held_commands(self):
        self.drop_link()
        self.send(LAMP, b'{"state":"ON"}')
        self.assertEqual(self.runtime.mqtt_metrics()['held_commands'], 1)

    async def test_broker_uptime_survives_radio_reconnect_only(self):
        self.mqtt._connection(True)
        self.assertEqual(self.runtime.mqtt_metrics()['connected_ms'], 0)
        self.clock.advance(5_000)
        self.drop_link()
        self.clock.advance(750)
        self.restore_link()
        self.assertEqual(self.runtime.mqtt_metrics()['connected_ms'], 5_750)
        self.mqtt._connection(False)
        self.assertIsNone(self.runtime.mqtt_metrics()['connected_ms'])
        self.clock.advance(10_000)
        self.mqtt._connection(True)
        self.assertEqual(self.runtime.mqtt_metrics()['connected_ms'], 0)


class MergeTests(unittest.TestCase):
    def test_merge(self):
        self.assertEqual(merge_light_values(None, {'state': 'ON'}), {'state': 'ON'})
        self.assertEqual(merge_light_values({'state': 'ON', 'color_temp': 3000}, {'brightness': 9}),
                         {'color_temp': 3000, 'brightness': 9})
        self.assertEqual(merge_light_values({'brightness': 9, 'color_temp': 3000}, {'brightness': 0}),
                         {'brightness': 0})
        self.assertEqual(merge_light_values({'state': 'OFF'}, {'color_temp': 4000}),
                         {'state': 'OFF', 'color_temp': 4000})


if __name__ == '__main__':
    unittest.main()
