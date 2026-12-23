"""Arrival order across overlapping loads, scene recalls and radio interruptions."""
import unittest
from itertools import product

from avionmesh_pi.mqtt import COMMAND_LIFETIME_MS, HELD_COMMAND_MS, MAX_COMMANDS
import test_mqtt_reliability as reliability
import test_scene_mqtt as scenes


GROUP, OTHER = 300, 301
LAMP, SHARED, THIRD = 40001, 40003, 40005
MEMBERS = {GROUP: (LAMP, SHARED), OTHER: (SHARED, THIRD)}


def applied(changes):
    """Apply positive levels and colours independently, or binary levels alone."""
    result = {}
    for target, values in changes:
        for lamp in MEMBERS.get(target, (target,)):
            result.setdefault(lamp, {}).update(values)
    return result


class MqttOrderingTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = reliability.MqttReliabilityTests.asyncTearDown
    task = reliability.MqttReliabilityTests.task
    until = reliability.MqttReliabilityTests.until
    send = reliability.MqttReliabilityTests.send_values
    setters = reliability.MqttReliabilityTests.setters
    blocked_background = reliability.MqttReliabilityTests.blocked_background
    finish_background = reliability.MqttReliabilityTests.finish_background

    async def asyncSetUp(self):
        await reliability.MqttReliabilityTests.asyncSetUp(self)
        inventory = self.store.inventory()
        for group, members in MEMBERS.items():
            inventory['groups'].append(dict(group_id=group, name=f'Group {group}', members=list(members),
                                            protected=False, exposed=True))
        self.store.import_inventory(inventory)
        self.mesh.silent.add(0)  # A group broadcast cannot answer as a device.

    def link(self, ready):
        self.mesh.ready = self.runtime.mesh_ready = ready
        self.runtime.session()

    def enable_scene(self):
        self.runtime.scene_engine = scenes.Engine()
        self.runtime.scene_engine.scenes[0]['members'][0]['target'] = LAMP
        # This activation-only fixture has no use for light readback packets.
        self.runtime.scene_engine.observe = lambda packet, received_ms: None

    def recall(self):
        self.mqtt.ingest(f'{self.runtime.core.prefix}/scene/{scenes.ID}/set', b'ON', False)

    async def drained(self):
        def idle():
            for task in self.tasks:
                if task.done():
                    task.result()
            return not self.mqtt.command_wake.is_set() and not self.runtime._foreground_requests
        await self.until(idle)
        self.assertFalse(self.mqtt.commands)
        self.assertEqual(self.mqtt.counts['invalid_command'], 0)

    def sent(self):
        changes = []
        for packet in self.setters():
            p = packet.payload
            target = packet.mcp_address or int.from_bytes(p[2:4], 'big')
            self.assertIn(p[1], (10, 29))
            values = {'brightness': p[5]} if p[1] == 10 else {'color_temp': int.from_bytes(p[6:8], 'big')}
            changes.append((target, values))
        return changes

    async def test_final_fields_match_arrival_order_for_every_three_command_burst(self):
        for fields in (({'brightness': 0}, {'brightness': 255}),
                       ({'brightness': 96}, {'brightness': 255}, {'color_temp': 3000}, {'color_temp': 4000})):
            for changes in product(product((GROUP, LAMP, SHARED), fields), repeat=3):
                self.mqtt.commands.clear()
                for target, values in changes:
                    self.send(target, **values)
                queued = ((c.target, c.values) for c in self.mqtt.commands)
                self.assertEqual(applied(queued), applied(changes), changes)
        self.assertEqual(self.mqtt.counts['invalid_command'], 0)

    async def test_group_colour_does_not_carry_older_level_across_overlapping_group(self):
        await self.blocked_background()
        self.send(GROUP, brightness=96)
        self.task(self.mqtt.command_loop())
        await self.until(lambda: self.runtime._foreground_waiters == 1)
        self.send(OTHER, brightness=211)
        self.send(GROUP, color_temp=4000)
        self.finish_background()
        await self.drained()
        self.assertEqual(applied(self.sent()), {
            LAMP: {'brightness': 96, 'color_temp': 4000},
            SHARED: {'brightness': 211, 'color_temp': 4000},
            THIRD: {'brightness': 211},
        })

    async def test_adjacent_replacement_while_waiting_for_lock_stays_before_later_edits(self):
        async with self.runtime.operation:
            self.send(GROUP, brightness=18)
            self.task(self.mqtt.command_loop())
            await self.until(lambda: bool(self.runtime.operation._waiters))
            self.send(GROUP, brightness=96)
            self.send(LAMP, brightness=255)
            self.send(GROUP, color_temp=4000)
        await self.drained()
        self.assertEqual(self.sent(), [(GROUP, {'brightness': 96}), (LAMP, {'brightness': 255}),
                                       (GROUP, {'color_temp': 4000})])
        self.assertEqual(self.mqtt.counts['coalesced_command'], 1)

    async def test_recalls_are_distinct_boundaries_even_for_the_same_scene(self):
        self.enable_scene()
        before_recall = []
        self.runtime.scene_engine.before = lambda: before_recall.append(self.sent())
        self.send(GROUP, state='ON')
        self.recall()
        self.recall()
        self.send(GROUP, state='OFF')
        self.task(self.mqtt.command_loop())
        await self.drained()
        self.assertEqual(self.runtime.scene_engine.calls, [scenes.ID, scenes.ID])
        self.assertEqual(before_recall, [[(GROUP, {'brightness': 255})]] * 2)
        self.assertEqual(applied(self.sent())[LAMP]['brightness'], 0)

    async def test_reconnect_drops_scene_without_merging_its_neighbours(self):
        self.enable_scene()
        self.send(GROUP, color_temp=4200)
        self.recall()
        self.send(GROUP, state='OFF')
        self.link(False)
        self.link(True)
        self.task(self.mqtt.command_loop())
        await self.drained()
        self.assertFalse(self.runtime.scene_engine.calls)
        self.assertEqual(self.mqtt.counts['session_commands_dropped'], 1)
        self.assertEqual(self.sent(), [(GROUP, {'color_temp': 4200}), (GROUP, {'brightness': 0})])

    async def test_reconnect_before_during_or_after_burst_preserves_each_lamp_setting(self):
        self.task(self.mqtt.command_loop())
        for changes in (
                [(GROUP, {'brightness': 255}), (LAMP, {'brightness': 255}), (GROUP, {'brightness': 0})],
                [(GROUP, {'brightness': 96}), (LAMP, {'brightness': 255}), (GROUP, {'color_temp': 4000})]):
            for cut in range(len(changes) + 1):
                with self.subTest(changes=changes, cut=cut):
                    self.mesh.frames.clear()
                    for target, values in changes[:cut]:
                        self.send(target, **values)
                    self.link(False)
                    for target, values in changes[cut:]:
                        self.send(target, **values)
                    self.now += 2500
                    self.link(True)
                    await self.drained()
                    self.assertEqual(applied(self.sent()), applied(changes))

    async def test_expiring_one_field_keeps_the_remaining_field_at_the_head(self):
        self.send(GROUP, brightness=85)
        self.now += 2000
        self.send(GROUP, color_temp=3400)
        self.send(SHARED, color_temp=4200)
        self.send(GROUP, brightness=70)
        self.now += COMMAND_LIFETIME_MS - 1000
        self.task(self.mqtt.command_loop())
        await self.drained()
        self.assertEqual(self.sent(), [(GROUP, {'color_temp': 3400}), (SHARED, {'color_temp': 4200}),
                                       (GROUP, {'brightness': 70})])

    async def test_held_field_expires_while_waiting_without_overwriting_a_later_entry(self):
        self.link(False)
        self.send(GROUP, brightness=85)
        self.now += HELD_COMMAND_MS - 1
        self.send(GROUP, color_temp=3400)
        self.send(SHARED, color_temp=4200)
        self.send(GROUP, brightness=70)
        self.link(True)
        async with self.runtime.operation:
            self.task(self.mqtt.command_loop())
            await self.until(lambda: bool(self.runtime.operation._waiters))
            self.now += 2
        await self.drained()
        self.assertEqual(self.sent(), [(GROUP, {'color_temp': 3400}), (SHARED, {'color_temp': 4200}),
                                       (GROUP, {'brightness': 70})])

    async def test_link_loss_after_first_setter_never_replays_a_compound_request(self):
        def interrupt(packet):
            self.mesh.on_send = None
            self.link(False)
            self.link(True)
        self.mesh.on_send = interrupt
        self.send(GROUP, brightness=40, color_temp=3000)
        self.send(LAMP, brightness=150)
        self.send(GROUP, color_temp=3700)
        self.task(self.mqtt.command_loop())
        await self.drained()
        self.assertEqual(self.mqtt.counts['command_failed'], 1)
        self.assertEqual(self.sent(), [(GROUP, {'color_temp': 3000}), (LAMP, {'brightness': 150}),
                                       (GROUP, {'color_temp': 3700})])

    async def test_capacity_rejects_nonadjacent_edits_but_accepts_tail_updates(self):
        for index in range(MAX_COMMANDS):
            self.send((GROUP, LAMP)[index % 2], brightness=index + 1)
        self.send(GROUP, brightness=210)
        self.send(LAMP, brightness=215)
        self.assertEqual(self.mqtt.metrics()['queued_commands'], MAX_COMMANDS)
        self.assertEqual(self.mqtt.counts['command_overflow'], 1)
        self.link(False)
        self.send(GROUP, brightness=220)
        self.send(LAMP, color_temp=4300)
        self.assertEqual(self.mqtt.metrics()['held_commands'], MAX_COMMANDS)
        self.assertEqual(self.mqtt.counts['command_overflow'], 2)
        self.link(True)
        self.assertEqual(self.mqtt.metrics()['queued_commands'], MAX_COMMANDS)
        self.assertEqual(self.mqtt.commands[0].values, {'brightness': 1})
        self.assertEqual(self.mqtt.commands[-2].values, {'brightness': MAX_COMMANDS - 1})
        self.assertEqual(self.mqtt.commands[-1].values, {'brightness': 215, 'color_temp': 4300})

    async def test_full_queue_reclaims_expired_entries_behind_a_fresh_scene(self):
        self.enable_scene()
        self.recall()
        for index in range(MAX_COMMANDS - 1):
            self.send((GROUP, LAMP)[index % 2], brightness=50)
        self.now += COMMAND_LIFETIME_MS + 1
        self.send(LAMP, brightness=90)
        self.task(self.mqtt.command_loop())
        await self.drained()
        self.assertEqual(self.runtime.scene_engine.calls, [scenes.ID])
        self.assertEqual(self.sent(), [(LAMP, {'brightness': 90})])
        self.assertEqual(self.mqtt.counts['expired_command'], MAX_COMMANDS - 1)
        self.assertEqual(self.mqtt.counts['command_overflow'], 0)

    async def test_long_reconnect_can_accept_new_work_after_full_held_queue_expires(self):
        self.link(False)
        for index in range(MAX_COMMANDS):
            self.send((GROUP, LAMP)[index % 2], brightness=50)
        self.now += HELD_COMMAND_MS + 1
        self.send(GROUP, brightness=90)
        self.link(True)
        self.task(self.mqtt.command_loop())
        await self.drained()
        self.assertEqual(self.sent(), [(GROUP, {'brightness': 90})])
        self.assertEqual(self.mqtt.counts['held_command_expired'], MAX_COMMANDS)
        self.assertEqual(self.mqtt.counts['held_fields_expired'], MAX_COMMANDS)
        self.assertEqual(self.mqtt.counts['command_overflow'], 0)
