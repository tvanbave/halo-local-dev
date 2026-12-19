"""A dimmer the bridge paired from factory state has no destination and sends nothing when tapped.

Owner report 2026-11-30: freshly paired Anyplace #32934 could not be assigned to Upstairs hall
because review waited for a tap that never came. Synthetic transport only.
"""
import asyncio
import json
import unittest

import test_dimmer_control as base
from test_dimmer_acknowledgement import acknowledging
from avionmesh_pi.dimmer_control import FRESH_OBSERVATION_REQUIRED, UNASSIGNED_REVIEW_MS
from avionmesh_pi.errors import OperationNotStarted
from avionmesh_pi.lifecycle import reload_inventory


class UnassignedDimmerReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # The shared setup taps the dimmer once (a known destination); start from a fresh store instead.
        await base.DimmerControlTests.asyncSetUp(self)
        self.store.close(); self.temp.cleanup()
        self.temp = base.tempfile.TemporaryDirectory()
        self.store = base.Store(self.temp.name, base.KEY)
        self.store.import_inventory({'devices': [
            {'device_id': 40001, 'product_id': 81, 'name': 'New Anyplace', 'exposed': False},
            {'device_id': 40003, 'product_id': 93, 'name': 'Hall light', 'exposed': False}],
            'groups': [{'group_id': 261, 'name': 'Upstairs hall', 'members': [40003], 'protected': False, 'exposed': False}]})
        self.claim = self.store.begin('claim', 40001, {'uuid': '01'*16, 'product_id': 81,
            'association_complete': True, 'uuid_hash': base.uuid_hash(bytes.fromhex('01'*16))})
        self.store.transition(self.claim, 'prepared', 'attempted')
        self.store.transition(self.claim, 'attempted', 'verified')
        self.transport = base.Transport()
        self.runtime = base.Runtime(self.store, base.KEY, self.transport, clock=lambda: self.now)
        self.transport.runtime = self.runtime
        self.runtime.mesh_ready = self.runtime.mqtt_ready = True
        self.runtime.capabilities = {'dimmer_editor': True, 'anyplace_editor': True, 'inventory_complete': True}
        self.runtime.session()
        self.editor = base.DimmerEditor(self.runtime)
    asyncTearDown = base.DimmerControlTests.asyncTearDown
    submit = base.DimmerControlTests.submit
    options = base.DimmerControlTests.options
    status = base.DimmerControlTests.status

    def as_model(self, product):
        inventory = self.store.inventory(); inventory['devices'][0]['product_id'] = product
        self.store.set('inventory', inventory)
        claim = self.store.journals()[0]; claim['detail']['product_id'] = product
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?', (json.dumps(claim['detail']), self.claim))
        reload_inventory(self.runtime)

    async def configure(self, preview, *, wake=True):
        task = asyncio.create_task(self.submit(preview))
        await asyncio.sleep(0)
        if wake and self.runtime.core.devices[40001].product_id == 81:
            self.transport.wake()
        return await task

    async def test_new_dimmer_reviews_without_a_tap_and_joins_the_group(self):
        for product in (81, 91):
            with self.subTest(product=product):
                if product == 91:
                    await self.asyncTearDown(); await self.asyncSetUp(); self.as_model(91)
                state = (self.store.inventory(), self.store.journals())
                preview = self.editor.preview_configuration(40001, 'native', 261)
                self.assertEqual(preview['baseline'], {'target': 0, 'observed_ms': self.now, 'target_generation': 0})
                self.assertTrue(preview['unassigned'])
                self.assertIsNone(preview['source_group'] if preview['source_group'] else None)
                self.assertEqual(preview['valid_for_ms'], UNASSIGNED_REVIEW_MS)
                self.assertEqual((self.store.inventory(), self.store.journals()), state, 'a review changes nothing')
                self.assertEqual(self.transport.frames, [])
                self.now += 20000  # the owner takes a moment to confirm and wake the dimmer
                again = self.editor.preview_configuration(40001, 'native', 261)
                self.assertEqual((again['baseline'], again['revision']), (preview['baseline'], preview['revision']))
                result = await self.configure(preview)
                self.assertEqual(len(self.transport.frames), 1)
                self.assertEqual(self.transport.group, 261)
                self.assertFalse(result['acceptance_required'])
                self.assertTrue(result['accepted_observed_behavior'])
                self.assertEqual(self.store.journals()[-1]['status'], 'verified')
                self.assertEqual(self.store.journals()[-1]['detail']['baseline']['target'], 0)
                self.assertIsNone(self.store.journals()[-1]['detail']['source_group'])
                self.assertEqual((self.status()['state'], self.status()['group']), ('configured', 261))
                # A generic claim is insufficient for tap-free review of an Anyplace.
                self.runtime.native_observations.clear(); self.runtime.native_sequences.clear()
                if product == 91:
                    self.assertTrue(self.editor.preview_configuration(40001, 'ha')['recorded'])
                else:
                    with self.assertRaisesRegex(ValueError, FRESH_OBSERVATION_REQUIRED):
                        self.editor.preview_configuration(40001, 'ha')

    async def test_exact_anyplace_after_restart_still_needs_wake_and_test_tap(self):
        detail = self.store.journals()[0]['detail']
        identity = '0011223344551a000002000000000003'
        detail.update(uuid=identity, uuid_hash=base.uuid_hash(bytes.fromhex(identity)))
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?', (json.dumps(detail), self.claim))
        await self.configure(self.editor.preview_configuration(40001, 'native', 261))
        self.store.close()
        self.store = base.Store(self.temp.name, base.KEY)
        self.runtime = base.Runtime(self.store, base.KEY, self.transport, clock=lambda: self.now)
        self.transport.runtime = self.runtime
        self.runtime.mesh_ready = self.runtime.mqtt_ready = True
        self.runtime.capabilities = {'anyplace_editor': True, 'inventory_complete': True}
        self.runtime.session()
        self.editor = base.DimmerEditor(self.runtime)
        self.assertTrue(self.status()['review_from_record'])
        preview = self.editor.preview_configuration(40001, 'ha')
        self.assertTrue(preview['recorded'])
        self.assertEqual(preview['baseline']['target'], 261)
        before = len(self.transport.frames)
        job = asyncio.create_task(self.submit(preview))
        await asyncio.sleep(0)
        self.assertEqual(self.editor.configuration.progress[40001], 'waiting_for_wake')
        self.assertEqual(len(self.transport.frames), before)
        self.transport.wake()
        result = await job
        self.assertEqual(len(self.transport.frames), before + 1)
        self.assertTrue(result['accepted_observed_behavior'])
        self.assertEqual(self.status()['mode'], 'ha')
        self.transport.command(261)
        self.now += 20000
        with self.assertRaisesRegex(ValueError, FRESH_OBSERVATION_REQUIRED):
            self.editor.preview_configuration(40001, 'native', 261)

    async def test_new_accessory_owns_first_ha_target_and_can_switch_back(self):
        self.as_model(91)
        self.transport.native = False
        acknowledging(self.transport)
        first = await self.configure(self.editor.preview_configuration(40001, 'ha'))
        self.assertTrue(first['acknowledged'])
        self.runtime.session()
        self.assertEqual((self.status()['state'], self.status()['mode'], self.status()['group']),
                         ('configured', 'ha', first['group']))
        review = self.editor.preview_configuration(40001, 'native', 261)
        self.assertTrue(review['recorded'])
        self.assertEqual(review['source_mode'], 'ha')
        await self.configure(review)
        again = self.editor.preview_configuration(40001, 'ha')
        self.assertTrue(again['reuses_ha_target'])
        self.assertEqual(again['group'], first['group'])
        self.assertEqual(len(self.transport.frames), 2)
        self.store.set('target_sources', {str(first['group']): [40099]})
        self.assertFalse(self.editor.preview_configuration(40001, 'ha')['reuses_ha_target'])

    async def test_missing_sequence_on_existing_accessory_is_not_first_setup(self):
        self.as_model(91)
        self.transport.command(261)
        await self.configure(self.editor.preview_configuration(40001, 'ha'))
        receipt = self.store.journals()[-1]
        receipt['detail']['before']['sequence'] = None
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?',
                              (json.dumps(receipt['detail']), receipt['id']))
        self.assertEqual(self.status()['state'], 'needs_review')
        self.transport.command(receipt['detail']['reservation']['group_id'])
        with self.assertRaisesRegex(ValueError, 'Protected source'):
            self.editor.preview_configuration(40001, 'native', 261)

    async def test_review_window_expires_and_a_new_review_is_needed(self):
        preview = self.editor.preview_configuration(40001, 'native', 261)
        self.now += UNASSIGNED_REVIEW_MS + 1
        with self.assertRaises(OperationNotStarted):
            await self.configure(preview)
        self.assertEqual(self.transport.frames, [])
        fresh = self.editor.preview_configuration(40001, 'native', 261)
        self.assertNotEqual(fresh['baseline']['observed_ms'], preview['baseline']['observed_ms'])

    async def test_a_tap_with_a_destination_ends_the_no_destination_review(self):
        preview = self.editor.preview_configuration(40001, 'native', 261)
        self.transport.command(300)  # it does send somewhere after all
        with self.assertRaises(OperationNotStarted):
            await self.configure(preview)
        self.assertEqual(self.transport.frames, [])
        # From now on it is reviewed like any dimmer with a destination (here an unknown group is refused).
        with self.assertRaisesRegex(ValueError, 'supported native target'):
            self.editor.preview_configuration(40001, 'native', 261)

    async def test_history_or_known_targets_mean_it_is_not_new(self):
        self.store.observe_target(300, 40001)
        with self.assertRaisesRegex(ValueError, FRESH_OBSERVATION_REQUIRED):
            self.editor.preview_configuration(40001, 'native', 261)
        self.store.set('target_sources', {})
        self.store.db.execute('INSERT INTO journals VALUES (?,?,?,?,?)',
                              ('setup', 'anyplace_setup', 40001, 'verified', json.dumps({'product_id': 81})))
        with self.assertRaisesRegex(ValueError, FRESH_OBSERVATION_REQUIRED):
            self.editor.preview_configuration(40001, 'native', 261)

    async def test_an_attempt_closed_before_sending_keeps_it_new(self):
        preview = self.editor.preview_configuration(40001, 'native', 261)
        with self.assertRaises(OperationNotStarted):
            await self.configure(preview, wake=False)  # no wake: nothing is sent
        closed = self.store.journals()[-1]
        self.assertEqual((closed['kind'], closed['status'], closed['detail'].get('dispatch_not_started')),
                         ('dimmer_edit', 'cancelled', True))
        self.assertEqual(self.transport.frames, [])
        self.assertTrue(self.editor.preview_configuration(40001, 'native', 261)['unassigned'])


if __name__ == '__main__':
    unittest.main()
