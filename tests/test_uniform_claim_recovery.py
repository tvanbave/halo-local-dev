"""Every pairable model recovers from a stopped pairing the same way. Synthetic peers only.

The only difference between models is the wake: battery devices (81, 126) get a 15-second
scan so the owner can wake them. No stop point leaves a pairing with no action.
"""
import asyncio
import copy
import unittest
from unittest.mock import patch

import test_anyplace_public_key_retirement as dev90
from test_association import Peer
from avionmesh_pi.association import open_envelope, uuid_hash
from avionmesh_pi.commissioning import Commissioning
from avionmesh_pi.identity import (BATTERY_MODELS, PAIRABLE_MODELS, claim_identity_consistent, no_key_claim_profile,
                                   owner_reset_claim_profile)
from avionmesh_pi.lifecycle import Lifecycle
from avionmesh_pi.management import recovery_advice

# Synthetic UUIDs: byte 6 is the advertised vendor and bytes 8-9 the product.
UUIDS = {93: '55443322110014000004000000000001', 134: '5544332211001400000a000000000002',
         127: '5544332211001a000004000000000003', 91: '55443322110014000007000000000004',
         81: '5544332211001a000002000000000005', 126: '5544332211001a000003000000000006'}
# Association frame state in the synthetic peer -> (phase, submissions).
STOPS = {4: ('public_key', 4), 6: ('confirm', 8), 8: ('random', 9), 10: ('device_id', 10)}


def receipt(product, phase, count, accepted=None, complete=False):
    identity = UUIDS[product]
    return {'id': 'synthetic-%d' % product, 'kind': 'claim', 'status': 'uncertain', 'target': 40010,
            'detail': {'uuid': identity, 'uuid_hash': uuid_hash(bytes.fromhex(identity)), 'product_id': product,
                       'name': 'Synthetic', 'inventory_complete': True, 'association_complete': complete,
                       'setup_requested': False, 'association_phase': phase, 'submissions_attempted': count,
                       'submissions_accepted': count if accepted is None else accepted}}


def first_request_timeout(product):
    item = receipt(product, 'association', 1)
    item['detail'].update(failure_code='association_response_timeout',
        association_timing={'elapsed_ms': 5000, 'steps': [{'state': 'association', 'chunk': 0, 'started_ms': 1,
                                                            'write_started_ms': 2, 'write_finished_ms': 3}]},
        failure_observation={'state': 'association', 'expected_chunk': 0, 'same_session': True,
                             'transport_ready': True, 'queue_overflow': False})
    return item


class EveryModelAdviceTests(unittest.TestCase):
    def test_identities_are_consistent_only_for_their_own_model(self):
        for product, identity in UUIDS.items():
            for other in PAIRABLE_MODELS:
                self.assertEqual(claim_identity_consistent(identity, other), other == product, (product, other))

    def test_no_key_stops_offer_cleanup_without_a_reset(self):
        for product in PAIRABLE_MODELS:
            with self.subTest(product=product):
                self.assertEqual(recovery_advice(first_request_timeout(product))['actions'], ['retire_pre_key_claim'])
                for count in range(2, 8):
                    self.assertEqual(recovery_advice(receipt(product, 'public_key', count))['actions'],
                                     ['retire_pre_key_claim'])
                for phase, count in (('confirm', 8), ('random', 9), ('device_id', 10)):
                    self.assertEqual(recovery_advice(receipt(product, phase, count))['actions'],
                                     ['retire_pre_network_key_claim'])

    def test_possible_key_or_unclear_receipt_offers_reset_and_verify(self):
        for product in PAIRABLE_MODELS:
            with self.subTest(product=product):
                for item in (receipt(product, 'network_key', 11), receipt(product, 'network_key', 12),
                             receipt(product, 'public_key', 4, accepted=3), receipt(product, 'association', 1)):
                    self.assertFalse(no_key_claim_profile(item))
                    self.assertEqual(recovery_advice(item)['actions'], ['verify_claim_owner_reset'])
                done = receipt(product, 'network_key', 12, complete=True)
                self.assertEqual(recovery_advice(done)['actions'][-1], 'verify_claim_owner_reset')
                self.assertIn('reconcile_claim', recovery_advice(done)['actions'])

    def test_no_pairable_claim_is_left_without_an_action(self):
        phases = [('association', 1), *(('public_key', n) for n in range(2, 8)), ('confirm', 8), ('random', 9),
                  ('device_id', 10), ('network_key', 11), ('network_key', 12)]
        for product in PAIRABLE_MODELS:
            for phase, count in phases:
                for accepted in (count, count - 1):
                    for complete in (False, True):
                        item = receipt(product, phase, count, accepted, complete)
                        self.assertTrue(recovery_advice(item)['actions'], (product, phase, count, accepted, complete))

    def test_incoherent_receipts_are_not_offered_a_reset(self):
        for change in ({'uuid_hash': 1}, {'product_id': 999}, {'inventory_complete': False}, {'uuid': '00' * 16}):
            item = receipt(93, 'network_key', 11); item['detail'].update(change)
            self.assertFalse(owner_reset_claim_profile(item), change)
        wrong = receipt(93, 'public_key', 4); wrong['detail']['uuid'] = UUIDS[134]
        wrong['detail']['uuid_hash'] = uuid_hash(bytes.fromhex(UUIDS[134]))
        self.assertFalse(no_key_claim_profile(wrong)); self.assertFalse(owner_reset_claim_profile(wrong))


class EveryModelRetirementTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = dev90.AnyplaceRetirementTests.asyncSetUp
    asyncTearDown = dev90.AnyplaceRetirementTests.asyncTearDown

    def use(self, product):
        identity = UUIDS[product]
        self.identity, self.fingerprint = identity, uuid_hash(bytes.fromhex(identity))
        self.transport.ads = [identity]
        self.transport.peers = {self.fingerprint: Peer()}

    async def stop_at(self, product, state):
        self.use(product)
        await self.claims.discover()
        send = self.transport.send; wait_for = asyncio.wait_for
        async def lose_reply(frame):
            p = open_envelope(frame)
            if p[0] == state and (state != 4 or p[5] == 2):
                self.transport.frames.append(frame)
                self.transport.peers[self.fingerprint].respond(frame)
                return
            await send(frame)
        async def bounded(awaitable, timeout):
            return await wait_for(awaitable, min(timeout, .02 if timeout >= 5 else 1))
        with patch.object(self.transport, 'send', side_effect=lose_reply), \
                patch('avionmesh_pi.commissioning.asyncio.wait_for', side_effect=bounded):
            with self.assertRaises(asyncio.TimeoutError):
                await self.claims.claim(self.identity, 'Stopped', product, inventory_complete=True)
        item, = self.store.journals(pending=True)
        self.assertEqual((item['detail']['association_phase'], item['detail']['submissions_attempted']), STOPS[state])
        self.assertFalse(self.transport.peers[self.fingerprint].netkey)
        self.runtime.mesh_ready = self.transport.ready = True
        self.scans.clear()
        return item

    async def test_every_model_clears_a_no_key_stop_the_same_way(self):
        for product in PAIRABLE_MODELS:
            for state in (4, 10):
                with self.subTest(product=product, state=state):
                    item = await self.stop_at(product, state)
                    before = len(self.transport.frames)
                    result = await self.claims.reconcile_pre_key(item['id'])
                    self.assertEqual((result['retired'], result['pre_key_retired'], result['association_retried']),
                                     (True, True, False))
                    self.assertEqual(self.scans, [15 if product in BATTERY_MODELS else 5])
                    self.assertEqual([open_envelope(f)[0] for f in self.transport.frames[before:]], [0])
                    proof = next(j for j in self.store.journals()
                                 if j['kind'] == 'claim_pre_key' and j['target'] == item['target'])['detail']
                    self.assertIs(proof['network_key_dispatched'], False)
                    self.assertIs(proof['device_id_dispatched'], state == 10)
                    self.assertIn(item['target'], self.store.get('retired_addresses'))
                    self.assertEqual(self.store.journals(pending=True), [])

    async def test_rl4_stopped_re_pair_after_verified_removal_can_be_cleared(self):
        self.use(93)
        await self.claims.discover()
        first = await self.claims.claim(self.identity, 'Lamp', 93, inventory_complete=True)
        removed = await asyncio.wait_for(Lifecycle(self.runtime, self.claims).remove_and_verify(first['device_id']), 30)
        self.assertTrue(removed['removed'])
        self.transport.peers[self.fingerprint] = Peer()
        item = await self.stop_at(93, 4)
        self.assertEqual(recovery_advice(item)['actions'], ['retire_pre_key_claim'])
        self.assertTrue((await self.claims.reconcile_pre_key(item['id']))['retired'])
        self.transport.peers[self.fingerprint] = Peer()
        await self.claims.discover()
        again = await self.claims.claim(self.identity, 'Lamp again', 93, inventory_complete=True)
        self.assertNotIn(again['device_id'], (first['device_id'], item['target']))

    async def test_rl4_still_paired_is_never_paired_again(self):
        # Without the removal, a second pairing of the same device is refused before anything is sent.
        self.use(93)
        await self.claims.discover()
        await self.claims.claim(self.identity, 'Still paired', 93, inventory_complete=True)
        starts = list(self.transport.starts)
        await self.claims.discover()
        with self.assertRaises(ValueError):
            await self.claims.claim(self.identity, 'Again', 93, inventory_complete=True)
        self.assertEqual(self.transport.starts, starts)
        self.assertEqual(self.store.journals(pending=True), [])

    async def test_battery_reset_and_verify_uses_the_wake_window(self):
        for product in BATTERY_MODELS:
            with self.subTest(product=product):
                item = await self.stop_at(product, 10)
                keyed = copy.deepcopy(item)
                keyed['detail'].update(association_phase='network_key', submissions_attempted=11, submissions_accepted=11)
                dev90.AnyplaceRetirementTests.replace(self, keyed)
                self.assertEqual(recovery_advice(keyed)['actions'], ['verify_claim_owner_reset'])
                with self.assertRaises(ValueError):
                    await self.claims.reconcile_pre_key(item['id'])
                result = await self.claims.reconcile_owner_reset(item['id'], True)
                self.assertEqual((result['retired'], result['reset_verified'], result['association_retried']),
                                 (True, True, False))
                self.assertEqual(self.scans, [15])
                self.scans.clear()


if __name__ == '__main__':
    unittest.main()
