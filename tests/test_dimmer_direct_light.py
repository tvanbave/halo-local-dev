"""Synthetic direct single-light dimmer destinations and deleted-group recovery (dev101).

An Accessory dimmer's setter takes any 16-bit destination and a light answers its own
address, so one light can be a destination without a group. No live radio is used.
"""
import asyncio
import copy
import json
import unittest

from avionmesh_pi.controller_workflow import accessory_native_status, controller_workflow
from avionmesh_pi.dimmer_control import (dimmer_control_status, is_light_destination,
                                         light_destination)
from avionmesh_pi.protocol import Packet, decode_controller, decrypt_mcp, encrypt_mcp
# Module imports, not class imports, so the borrowed suites are not collected twice here.
import test_accessory_native
import test_dimmer_control
from test_service import KEY


def setter_destination(frame):
    return int.from_bytes(decrypt_mcp(frame, KEY).payload[5:7], 'big')


def setter_flag_byte(frame):
    return decrypt_mcp(frame, KEY).payload[7]


def like_hardware(transport):
    """Make a synthetic dimmer answer a single-light setting as the real one did.

    Seen on hardware (2026-12-09): with setter flag 0 the dimmer sends the documented
    direct form, the light in the MCP destination and 0 in the group field.
    """
    original = transport.emit
    def emit(payload, **options):
        light = int.from_bytes(payload[2:4], 'big') if payload[:2] == b'\0\x0a' else 0
        if light < 32896:
            return original(payload, **options)
        level = payload[6] if payload[4:6] == b'\x01\0' else payload[5]
        frame = encrypt_mcp(light.to_bytes(2, 'little') + b'\x73\0\x0a\0\0\0' + bytes([level]) + bytes(4),
                            KEY, transport.sequence, options.get('source', 40001))
        transport.runtime.observe(frame, transport.runtime.clock())
        transport.sequence += 1
    transport.emit = emit


class DeviceAddressedCommandTests(unittest.TestCase):
    """dev102: ways a dimmer set with flag 0 might address one light."""
    def event(self, payload, destination=0x8000, product=91):
        return decode_controller(Packet(5, 40001, destination, 0x73, bytes.fromhex(payload)), product)

    def test_device_in_destination_with_empty_payload_target(self):
        for payload in ('000a00000100ff000000', '000a000000ff00000000'):
            event = self.event(payload, destination=40002)
            self.assertEqual((event['target'], event['brightness']), (40002, 255), payload)
        self.assertEqual(self.event('000a0000010000000000', destination=40002)['brightness'], 0)
        self.assertEqual(self.event('000a00000100ff000000', destination=40002, product=81)['target'], 0)
        self.assertEqual(self.event('000a00000100ff000000', destination=0x8000)['target'], 0)

    def test_group_layouts_unchanged(self):
        event = self.event('000a01040100ff000000', destination=0)
        self.assertEqual((event['target'], event['brightness']), (260, 255))
        self.assertEqual(self.event('000a010400ff00000000', destination=0)['brightness'], 255)


class LightDestinationTests(unittest.TestCase):
    class Device:
        def __init__(self, product_id):
            self.product_id = product_id

    devices = [{'device_id': 40001, 'product_id': 91}, {'device_id': 40002, 'product_id': 93},
               {'device_id': 40004, 'product_id': 134}]
    core = {40001: Device(91), 40002: Device(93), 40004: Device(134)}

    def test_only_known_unretired_lights_qualify(self):
        self.assertEqual(light_destination(40002, self.devices, self.core),
                         {'group_id': 40002, 'kind': 'light', 'members': [40002], 'protected': False})
        for address, retired in ((40001, ()), (40099, ()), (40004, (40004,)), (260, ()), (24576, ())):
            with self.subTest(address=address), self.assertRaises(ValueError):
                light_destination(address, self.devices, self.core, retired)
        mismatched = {**self.core, 40002: self.Device(134)}
        with self.assertRaises(ValueError):
            light_destination(40002, self.devices, mismatched)

    def test_marker_is_exact(self):
        light = light_destination(40002, self.devices, self.core)
        self.assertTrue(is_light_destination(light))
        for changed in ({**light, 'members': []}, {**light, 'protected': True}, {**light, 'group_id': 260},
                        {**light, 'name': 'x'}, {'group_id': 260, 'members': [40002], 'protected': False}, None):
            with self.subTest(changed=changed):
                self.assertFalse(is_light_destination(changed))

    def test_controller_view_accepts_a_light_target_only_for_accessory_dimmers(self):
        event = {'target': 40002, 'brightness': 255, 'sequence': 5, 'target_generation': 0}
        common = dict(capabilities={'dimmer_editor': True, 'inventory_complete': True}, mesh_ready=True,
                      native_observation=(event, 10), now=20)
        view = controller_workflow({'device_id': 40001, 'product_id': 91}, lights={40002}, **common)
        self.assertEqual(view['observed_target']['target'], 40002)
        self.assertIsNone(controller_workflow({'device_id': 40001, 'product_id': 91}, **common)['observed_target'])
        anyplace = controller_workflow({'device_id': 40001, 'product_id': 81}, lights={40002}, **common)
        self.assertIsNone(anyplace['observed_target'])


class DirectLightSetupTests(unittest.IsolatedAsyncioTestCase):
    """A fresh Accessory set up straight to one light; nothing about the light changes."""
    async def asyncSetUp(self):
        await test_accessory_native.NativeAccessoryTests.asyncSetUp(self)
        like_hardware(self.transport)
    asyncTearDown = test_accessory_native.NativeAccessoryTests.asyncTearDown
    setters = test_accessory_native.NativeAccessoryTests.setters

    async def test_setup_writes_the_light_address_once_and_creates_no_group(self):
        inventory = copy.deepcopy(self.store.inventory())
        result = await self.setup.setup_native(40001, 40002)
        self.assertEqual(result['group'], 40002)
        self.assertTrue(result['native_behavior_observed'])
        self.assertEqual(self.store.inventory(), inventory, 'no group is created or changed')
        self.assertEqual(len(self.setters()), 1)
        self.assertEqual(self.setters()[0].payload[5:7], (40002).to_bytes(2, 'big'))
        self.assertEqual(self.setters()[0].payload[7], 0, 'a single light uses setter flag 0')
        receipt = self.store.journals()[-1]
        self.assertEqual(receipt['status'], 'verified')
        self.assertEqual(receipt['detail']['reservation'],
                         {'group_id': 40002, 'kind': 'light', 'members': [40002], 'protected': False})
        journals, groups = self.store.journals(), self.store.inventory()['groups']
        status = accessory_native_status(40001, journals, groups, [], None, lights={40002})
        self.assertEqual((status['state'], status['target'], status.get('direct_light')), ('configured', 40002, True))
        self.assertEqual(accessory_native_status(40001, journals, groups, [], None)['state'], 'needs_review',
                         'a light that is gone is never presented as configured')
        control = dimmer_control_status(40001, 91, journals, groups, lights={40002})
        self.assertEqual((control['state'], control['group'], control.get('direct_light')), ('configured', 40002, True))
        removed = dimmer_control_status(40001, 91, journals, groups, lights=set())
        self.assertEqual((removed['state'], removed['reason'], removed['group']), ('needs_review', 'destination_removed', 40002))

    async def test_original_direct_setup_can_be_confirmed_by_a_later_wall_press(self):
        await self.setup.setup_native(40001, 40002)
        old = omit_old_destination(self.store)
        self.runtime.session()
        self.transport.frames.clear()
        self.transport.emit(bytes.fromhex('000a9c420100ff000000'))
        journals = self.store.journals()
        self.assertEqual(journals[-1]['detail']['previous_observation'], old['detail']['observed'])
        status = accessory_native_status(40001, journals, self.store.inventory()['groups'], [], None,
                                         lights={40002})
        self.assertEqual((status['state'], status['target']), ('configured',40002))
        self.assertEqual(self.transport.frames, [])

    async def test_setup_rejects_legacy_group_form_and_recovers_only_with_direct_tap(self):
        # Restore the unadapted synthetic transport. It puts the light in the group field.
        del self.transport.emit
        with self.assertRaisesRegex(RuntimeError, 'Conflicting native'):
            await self.setup.setup_native(40001, 40002, timeout=0.2)
        receipt = self.store.journals()[-1]
        self.assertEqual(receipt['status'], 'uncertain')
        self.transport.ready = self.runtime.mesh_ready = True
        self.runtime.session()
        like_hardware(self.transport)
        recovery = asyncio.create_task(self.setup.reconcile(receipt['id'], timeout=1))
        await asyncio.sleep(0)
        self.transport.emit(bytes.fromhex('000a9c420100ff000000'))
        self.assertTrue((await recovery)['ready'])
        self.assertEqual(len(self.setters()), 1)

    async def test_stored_light_must_match_the_observed_packet_destination(self):
        await self.setup.setup_native(40001, 40002)
        journals, groups = self.store.journals(), self.store.inventory()['groups']
        for destination in (40003, 0x8000, None):
            with self.subTest(destination=destination):
                journals[-1]['detail']['observed']['destination'] = destination
                self.assertEqual(accessory_native_status(40001, journals, groups, [], None,
                                 lights={40002})['state'], 'needs_review')
                self.assertEqual(dimmer_control_status(40001, 91, journals, groups,
                                 lights={40002})['state'], 'needs_review')

    async def test_invalid_light_destinations_send_nothing(self):
        self.store.set('retired_addresses', [40002])
        for address in (40002, 40001, 40099, 30000, 65535):
            with self.subTest(address=address), self.assertRaises(ValueError):
                await self.setup.setup_native(40001, address)
        self.assertEqual(self.transport.frames, [])


class DirectLightChangeTests(unittest.IsolatedAsyncioTestCase):
    """Managed changes to, from and around a single light, and after a group was deleted."""
    async def asyncSetUp(self):
        await test_dimmer_control.DimmerControlTests.asyncSetUp(self)
        like_hardware(self.transport)
    asyncTearDown = test_dimmer_control.DimmerControlTests.asyncTearDown
    anyplace = test_dimmer_control.DimmerControlTests.anyplace
    options = test_dimmer_control.DimmerControlTests.options
    submit = test_dimmer_control.DimmerControlTests.submit
    transition = test_dimmer_control.DimmerControlTests.transition

    def status(self, lights=(40002, 40003)):
        return dimmer_control_status(40001, self.runtime.core.devices[40001].product_id, self.store.journals(),
                                     self.store.inventory()['groups'], lights=set(lights), **self.options())

    def drop_group(self, group_id):
        inventory = self.store.inventory()
        inventory['groups'] = [g for g in inventory['groups'] if g['group_id'] != group_id]
        self.store.set('inventory', inventory)

    async def test_group_to_light_to_group(self):
        groups = copy.deepcopy(self.store.inventory()['groups'])
        preview = self.editor.preview_configuration(40001, 'native', 40003)
        self.assertTrue(preview['direct_light'])
        self.assertEqual(preview['group'], 40003)
        await self.transition('native', 40003, accept=False)
        self.assertEqual(setter_destination(self.transport.frames[-1]), 40003)
        self.assertEqual(setter_flag_byte(self.transport.frames[-1]), 0)
        self.assertEqual(self.store.journals()[-1]['detail']['setter_flag'], 0)
        self.assertEqual(self.store.inventory()['groups'], groups, 'groups are untouched')
        status = self.status()
        self.assertEqual((status['state'], status['mode'], status['group'], status.get('direct_light')),
                         ('configured', 'native', 40003, True))
        self.assertEqual(self.status(lights=(40002,))['reason'], 'destination_removed')
        # The dimmer now commands the light itself; that is a valid source for the next change.
        self.transport.command(40003)
        preview = self.editor.preview_configuration(40001, 'native', 261)
        self.assertFalse(preview['direct_light'])
        self.assertEqual(preview['source_group'], 40003)
        await self.transition('native', 261, accept=False)
        self.assertEqual(setter_destination(self.transport.frames[-1]), 261)
        self.assertEqual(setter_flag_byte(self.transport.frames[-1]), 1, 'groups keep the captured flag')
        self.assertNotIn('setter_flag', self.store.journals()[-1]['detail'])
        self.assertEqual((self.status()['group'], self.status().get('direct_light')), (261, None))
        self.assertEqual(len(self.transport.frames), 2)

    async def test_change_and_recovery_reject_light_address_used_as_a_group(self):
        del self.transport.emit
        with self.assertRaisesRegex(RuntimeError, 'Conflicting native'):
            await self.transition('native', 40003, accept=False)
        receipt = self.store.journals()[-1]
        self.assertEqual(receipt['status'], 'uncertain')
        self.transport.ready = self.runtime.mesh_ready = True
        self.runtime.session()
        for valid in (False, True):
            if valid:
                like_hardware(self.transport)
            recovery = asyncio.create_task(self.editor.reconcile(receipt['id'], timeout=1))
            await asyncio.sleep(0)
            self.transport.command(40003)
            if valid:
                self.assertTrue((await recovery)['desired_behavior_observed'])
                self.assertEqual(self.status()['state'], 'configured')
            else:
                with self.assertRaisesRegex(RuntimeError, 'Conflicting native'):
                    await recovery
                self.assertEqual(self.store.journals()[-1]['status'], 'uncertain')
        self.assertEqual(len(self.transport.frames), 1, 'recovery never repeats the setter')

    async def test_light_address_in_the_group_field_is_not_configured(self):
        await self.transition('native', 40003, accept=False)
        self.assertEqual(self.status()['state'], 'configured')
        receipt = self.store.journals()[-1]
        self.assertEqual(receipt['detail']['observed']['destination'], 40003)
        self.assertEqual(bytes.fromhex(receipt['detail']['observed']['payload'])[2:4], b'\0\0')
        # dev101's form: the light's address in the group field, which the light ignores.
        receipt['detail']['observed']['payload'] = '000a9c4300ff00000000'
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?', (json.dumps(receipt['detail']), receipt['id']))
        self.assertEqual(self.status()['state'], 'needs_review')

    async def test_refused_light_choices_send_nothing(self):
        self.store.set('retired_addresses', [40002])
        for address in (40002, 40001, 40099, 30000):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.editor.preview_configuration(40001, 'native', address)
        self.store.set('retired_addresses', [])
        self.anyplace()
        with self.assertRaisesRegex(ValueError, 'only available for Accessory dimmers'):
            self.editor.preview_configuration(40001, 'native', 40003)
        self.assertEqual(self.transport.frames, [])

    async def test_deleted_group_is_reported_and_the_dimmer_can_be_reassigned(self):
        await self.transition('native', 261, accept=False)
        self.drop_group(261)
        status = self.status()
        self.assertEqual((status['state'], status['reason'], status['group']), ('needs_review', 'destination_removed', 261))
        self.assertFalse(status['configured'])
        # Taps still go to the deleted group's number; review and change it without a group.
        self.transport.command(261)
        preview = self.editor.preview_configuration(40001, 'native', 40002)
        self.assertEqual(preview['source_group'], 261)
        await self.transition('native', 40002, accept=False)
        self.assertEqual(setter_destination(self.transport.frames[-1]), 40002)
        self.assertEqual(self.status()['state'], 'configured')

    async def test_missing_private_target_still_refuses_review(self):
        first = await self.transition('ha', accept=False)
        self.drop_group(first['group'])
        self.transport.command(first['group'])
        with self.assertRaisesRegex(ValueError, 'supported native target'):
            self.editor.preview_configuration(40001, 'native', 260)

    async def test_pending_change_reports_pending(self):
        preview = self.editor.preview_configuration(40001, 'native', 40003)
        self.transport.native = False
        task = asyncio.create_task(self.submit(preview, timeout=0.05))
        with self.assertRaises(BaseException):
            await task
        status = self.status()
        self.assertEqual((status['state'], status['reason']), ('needs_review', 'pending'))


def omit_old_destination(store):
    receipt = store.journals()[-1]
    del receipt['detail']['observed']['destination']
    store.db.execute('UPDATE journals SET detail=? WHERE id=?',
                     (json.dumps(receipt['detail']), receipt['id']))
    return receipt


class LegacyDirectTapTests(unittest.IsolatedAsyncioTestCase):
    """The running bridge hears the wall control. No programming action is started."""
    asyncTearDown = test_dimmer_control.DimmerControlTests.asyncTearDown
    submit = test_dimmer_control.DimmerControlTests.submit
    transition = test_dimmer_control.DimmerControlTests.transition
    options = test_dimmer_control.DimmerControlTests.options
    status = DirectLightChangeTests.status

    async def asyncSetUp(self):
        await test_dimmer_control.DimmerControlTests.asyncSetUp(self)
        like_hardware(self.transport)
        await self.transition('native', 40003)
        self.old = omit_old_destination(self.store)
        self.runtime.session()
        self.transport.frames.clear()

    def tap(self, dest=40003, level=255, source=40001, group=0, age=0, sequence=None):
        payload = b'\0\x0a' + group.to_bytes(2, 'big') + b'\0' + bytes([level]) + bytes(4)
        frame = encrypt_mcp(dest.to_bytes(2, 'little') + b'\x73' + payload, KEY,
                            sequence if sequence is not None else self.transport.sequence, source)
        self.runtime.observe(frame, self.runtime.clock()-age)
        self.transport.sequence += 1

    async def test_matching_press_records_real_destination_once_and_survives_reopen(self):
        self.assertEqual(self.status()['reason'], 'missing_direct_address')
        self.assertFalse(self.status()['configured'])
        self.runtime.mqtt_ready = False
        sequence = self.store.get('sequence')
        self.tap(level=0)
        record = self.store.journals()[-1]
        self.assertEqual(record['id'], self.old['id'])
        self.assertEqual(record['detail']['previous_observation'], self.old['detail']['observed'])
        self.assertEqual(record['detail']['observed']['destination'], 40003)
        self.assertEqual(record['detail']['observed']['payload'], '000a0000000000000000')
        self.tap()
        self.assertEqual(self.store.journals()[-1], record)
        self.assertEqual(self.transport.frames, [])
        self.assertEqual(self.store.get('sequence'), sequence)
        self.store.close()
        self.store = test_dimmer_control.Store(self.temp.name, KEY)
        status = self.status()
        self.assertEqual((status['state'], status['group'], status['direct_light']), ('configured',40003,True))
        self.assertFalse(status['assignment_read_back'])

    async def test_mismatched_stale_and_duplicate_taps_never_confirm(self):
        self.tap(age=1001)
        self.tap(sequence=self.old['detail']['observed']['sequence'])
        self.tap(dest=40002)
        self.tap(source=40002)
        self.tap(group=40003)
        self.tap(dest=0, group=40003)
        self.tap(sequence=self.transport.sequence-1)
        self.assertEqual(self.store.journals()[-1], self.old)
        self.assertFalse(self.status()['configured'])
        self.tap()
        self.assertTrue(self.status()['configured'])
        self.assertEqual(self.transport.frames, [])

    async def test_no_upgrade_of_conflicts_changed_identity_or_attempts(self):
        for patch in ({'observed': dict(self.old['detail']['observed'], destination=40002)},
                      {'observed': dict(self.old['detail']['observed'], destination=None)},
                      {'observed': dict(self.old['detail']['observed'], payload='000a9c4300ff00000000')},
                      {'claim':'wrong'}, {'assignment_attempted':False}, {'setter_flag':1},
                      {'destination_members':[{'device_id':40003, 'product_id':134}]}):
            with self.subTest(patch=patch):
                detail = self.old['detail'] | patch
                self.store.db.execute('UPDATE journals SET detail=? WHERE id=?',
                                      (json.dumps(detail), self.old['id']))
                self.tap()
                self.assertEqual(self.store.journals()[-1]['detail'], detail)
        self.store.db.execute("UPDATE journals SET detail=?,status='uncertain' WHERE id=?",
                              (json.dumps(self.old['detail']), self.old['id']))
        self.tap()
        self.assertEqual(self.store.journals()[-1], self.old | {'status':'uncertain'})
        self.assertEqual(self.transport.frames, [])

    async def test_maintenance_pending_retired_and_superseded_are_untouched(self):
        self.runtime.maintenance = True
        self.tap()
        self.runtime.maintenance = False
        self.store.set('retired_addresses', [40003])
        self.tap()
        self.store.set('retired_addresses', [])
        async with self.runtime.operation:
            self.tap()
        identifier = self.store.begin('dimmer_edit', 40001, {})
        self.tap()
        self.store.transition(identifier,'prepared','attempted')
        self.store.transition(identifier,'attempted','verified')
        self.tap()
        self.assertEqual(self.store.journals()[-2], self.old)
        self.assertEqual(self.transport.frames, [])


if __name__ == '__main__':
    unittest.main()
