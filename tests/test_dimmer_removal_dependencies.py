"""Retained dimmer destinations protect removal even without live observations."""
import copy
import json
import unittest

from avionmesh_pi.association import uuid_hash
from avionmesh_pi.lifecycle import Lifecycle, reload_inventory
from test_service import FakeTransport
import test_dimmer_acknowledgement as ack_tests
import test_dimmer_control as dimmer_tests
import test_dimmer_direct_light as direct_tests
import test_lifecycle as lifecycle_tests


class DimmerRemovalDependencyTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = lifecycle_tests.LifecycleTests.asyncTearDown

    async def asyncSetUp(self):
        await lifecycle_tests.LifecycleTests.asyncSetUp(self)
        inventory = self.store.inventory()
        inventory['devices'][0]['product_id'] = 91
        self.store.set('inventory', inventory)
        reload_inventory(self.runtime)

    def receipt(self, identifier, group, *, owner=40001, status='verified', managed=True):
        detail = {'reservation': copy.deepcopy(group), 'product_id': 91,
                  'assignment_read_back': False}
        if managed:
            detail.update(control_schema='dimmer-control-v1',
                          mode='ha' if group['protected'] else 'native', assignment_attempted=True)
        self.store.db.execute('INSERT INTO journals VALUES (?,?,?,?,?)',
                             (identifier, 'dimmer_edit', owner, status, json.dumps(detail)))
        return detail

    async def test_verified_managed_and_legacy_receipts_protect_last_light_after_restart(self):
        for managed in (True, False):
            with self.subTest(managed=managed):
                self.receipt('edit', self.store.inventory()['groups'][0], managed=managed)
                self.runtime.session()
                self.assertEqual(self.runtime.native_observations, {})
                self.assertEqual(self.store.get('target_sources', {}), {})
                preview = self.lifecycle.preview_remove(40002)
                self.assertIn('native_controller_group_would_be_empty', preview['blockers'])
                self.assertEqual(preview['native_dependencies'],
                    [{'controller': 40001, 'destination': 291, 'direct': False}])
                with self.assertRaisesRegex(ValueError, 'dependency'):
                    await self.lifecycle.remove(40002)
                self.assertEqual(self.transport.frames, [])
                self.store.db.execute("DELETE FROM journals WHERE id='edit'")

    async def test_new_ha_receipt_does_not_erase_conservative_native_history(self):
        self.receipt('native', self.store.inventory()['groups'][0])
        self.receipt('ha', self.store.inventory()['groups'][1])
        preview = self.lifecycle.preview_remove(40002)
        self.assertIn('native_controller_group_would_be_empty', preview['blockers'])
        self.assertEqual(preview['native_dependencies'],
                         [{'controller': 40001, 'destination': 291, 'direct': False}])

    async def test_cancelled_receipt_or_removed_controller_does_not_create_dependency(self):
        group = self.store.inventory()['groups'][0]
        self.receipt('cancelled', group, status='cancelled')
        self.receipt('absent', group, owner=40099)
        self.assertEqual(self.lifecycle.preview_remove(40002)['native_dependencies'], [])

    async def test_confirmed_controller_removal_retires_edits_and_preserves_reservations(self):
        inventory = self.store.inventory()
        inventory['devices'][1]['product_id'] = 91
        self.store.set('inventory', inventory)
        reload_inventory(self.runtime)
        claim = self.store.journals()[0]['detail']
        claim['product_id'] = 91
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?', (json.dumps(claim), self.claim))
        detail = self.receipt('edit', inventory['groups'][1], owner=40002)
        self.store.reserve_targets([292, 24575])
        result = await self.lifecycle.remove(40002)
        self.assertEqual(next(j for j in self.store.journals() if j['id'] == 'edit')['status'], 'verified')
        identity = lifecycle_tests.UUID
        self.scan.results = [{'uuid': identity, 'uuid_hash': uuid_hash(bytes.fromhex(identity))}]
        self.assertTrue((await self.lifecycle.reconcile(result['transaction']))['removed'])
        receipt = next(j for j in self.store.journals() if j['id'] == 'edit')
        self.assertEqual(receipt['status'], 'retired')
        self.assertEqual(receipt['detail'], detail)
        self.assertIn(inventory['groups'][1], self.store.inventory()['groups'])
        self.assertTrue({292, 24575}.issubset(self.store.get('known_targets')))
        self.assertEqual(len(self.transport.frames), 1)


class ReassignedDimmerTests(unittest.IsolatedAsyncioTestCase):
    """Only a confirmed new destination can supersede a historical dependency."""

    async def asyncSetUp(self):
        await dimmer_tests.DimmerControlTests.asyncSetUp(self)
        direct_tests.like_hardware(self.transport)
        self.lifecycle = Lifecycle(self.runtime, None)
        self.runtime.capabilities['removal'] = True
        for light, identity in ((40002, '02'*16), (40003, '03'*16)):
            claim = self.store.begin('claim', light, {'uuid': identity,
                'uuid_hash': uuid_hash(bytes.fromhex(identity)), 'product_id': 93,
                'association_complete': True})
            self.store.transition(claim, 'prepared', 'attempted')
            self.store.transition(claim, 'attempted', 'verified')

    asyncTearDown = dimmer_tests.DimmerControlTests.asyncTearDown
    submit = dimmer_tests.DimmerControlTests.submit
    transition = dimmer_tests.DimmerControlTests.transition

    async def test_direct_light_released_after_verified_switch_to_other_group(self):
        await self.transition('native', 40003, accept=False)
        self.assertIn('native_controller_targets_device', self.lifecycle.preview_remove(40003)['blockers'])
        self.transport.command(40003)
        await self.transition('native', 260, accept=False)
        self.transport.command(260)
        self.assertEqual(self.lifecycle.preview_remove(40003)['native_dependencies'], [])
        self.assertIn('native_controller_group_would_be_empty', self.lifecycle.preview_remove(40002)['blockers'])
        self.runtime.session()
        review = self.lifecycle.preview_remove(40003)
        self.assertTrue(review['eligible'])
        self.runtime.transport = FakeTransport()
        await self.lifecycle.remove(40003, expected_revision=review['revision'])
        self.assertEqual(len(self.runtime.transport.frames), 1)

    async def test_ha_switch_releases_old_groups_without_forgetting_target_history(self):
        await self.transition('native', 261, accept=False)
        self.transport.command(261)
        await self.transition('ha', accept=False)
        self.runtime.session()
        history = self.store.get('target_sources')
        self.assertIn(40001, history['260'])
        self.assertIn(40001, history['261'])
        for light in (40002, 40003):
            self.assertTrue(self.lifecycle.preview_remove(light)['eligible'])
        self.assertEqual(self.store.get('target_sources'), history)

    async def test_new_observation_or_keypad_binding_still_protects_old_target(self):
        await self.transition('native', 40003, accept=False)
        self.transport.command(40003)
        await self.transition('ha', accept=False)
        self.assertTrue(self.lifecycle.preview_remove(40003)['eligible'])
        self.transport.command(40003)
        self.assertIn('native_controller_targets_device', self.lifecycle.preview_remove(40003)['blockers'])
        inventory = self.store.inventory()
        inventory['devices'].append({'device_id': 40004, 'product_id': 127, 'name': 'Keypad', 'exposed': False})
        self.store.set('inventory', inventory)
        self.store.save_binding(40004, {'slots': [{'slot': 1, 'target': 40003}]})
        reload_inventory(self.runtime)
        self.assertEqual(self.lifecycle.preview_remove(40003)['native_dependencies'],
                         [{'controller': 40004, 'destination': 40003, 'direct': True}])

    async def test_unconfirmed_switch_preserves_last_verified_group(self):
        await self.transition('native', 261, accept=False)
        self.transport.command(261)
        change = await self.transition('ha', accept=False)
        self.store.db.execute("UPDATE journals SET status='uncertain' WHERE id=?", (change['transaction'],))
        self.assertIn('native_controller_group_would_be_empty', self.lifecycle.preview_remove(40003)['blockers'])

    async def test_unrelated_history_is_not_overridden_by_an_edit(self):
        self.store.observe_target(261, 40001)
        await self.transition('ha', accept=False)
        self.assertTrue(self.lifecycle.preview_remove(40002)['eligible'])
        self.assertIn('native_controller_group_would_be_empty', self.lifecycle.preview_remove(40003)['blockers'])

    async def test_acknowledged_return_to_previous_group_preserves_current_target(self):
        self.transport.native = False
        ack_tests.acknowledging(self.transport)
        await self.transition('native', 261, accept=False)
        await self.transition('native', 260, accept=False)
        self.runtime.session()
        self.assertIn('native_controller_group_would_be_empty', self.lifecycle.preview_remove(40002)['blockers'])
        self.assertTrue(self.lifecycle.preview_remove(40003)['eligible'])

    async def test_anyplace_reassignment_keeps_other_controllers_on_the_old_group(self):
        dimmer_tests.DimmerControlTests.anyplace(self)
        await self.transition('native', 261, accept=False)
        self.assertTrue(self.lifecycle.preview_remove(40002)['eligible'])
        self.store.observe_target(260, 40004)
        inventory = self.store.inventory()
        inventory['devices'].append({'device_id': 40004, 'product_id': 91, 'name': 'Other dimmer', 'exposed': False})
        self.store.set('inventory', inventory)
        reload_inventory(self.runtime)
        self.assertEqual(self.lifecycle.preview_remove(40002)['native_dependencies'],
                         [{'controller': 40004, 'destination': 260, 'direct': False}])
