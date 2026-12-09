"""Anyplace (81) public-key-only recovery; synthetic ECDH peer, no radio or live identifiers.

Shaped after the owner's 2026-11-29 receipt: a verified Anyplace pairing was removed with an
exact-UUID proof, and the next pairing of the same dimmer stopped after two of its public-key
chunks were answered (four submissions, phase public_key, no reply to the third chunk).
"""
import asyncio
import copy
import json
import unittest
from unittest.mock import patch

import test_claim_development as base
from test_association import Peer
from avionmesh_pi.association import open_envelope, uuid_hash
from avionmesh_pi.commissioning import Commissioning
from avionmesh_pi.identity import (ANYPLACE_ADVERTISED, a19_pre_address_claim_profile, advertised_identity,
                                   anyplace_public_key_claim_profile, rl4_public_key_claim_profile)
from avionmesh_pi.lifecycle import Lifecycle
from avionmesh_pi.management import recovery_advice
from avionmesh_pi.runtime import Runtime
from support import synthetic_store as Store

# Synthetic UUIDs: byte 6 is the vendor and bytes 8-9 the product.
ANYPLACE = '0011223344551a000002000000000003'
KEYPAD_126 = '0011223344551a000003000000000004'
A19 = '0011223344561400000a000000000001'
FINGERPRINT = uuid_hash(bytes.fromhex(ANYPLACE))


def receipt():
    return {'id': 'synthetic-anyplace', 'kind': 'claim', 'status': 'uncertain', 'target': 40003,
            'detail': {'uuid': ANYPLACE, 'uuid_hash': FINGERPRINT, 'product_id': 81, 'name': 'New Anyplace dimmer',
                       'inventory_complete': True, 'association_complete': False, 'setup_requested': False,
                       'association_phase': 'public_key', 'submissions_attempted': 4, 'submissions_accepted': 4}}


class AnyplaceProfileTests(unittest.TestCase):
    def test_anyplace_uuid_has_no_catalog_model_so_the_exact_pair_is_required(self):
        identity = advertised_identity(ANYPLACE)
        self.assertIsNone(identity['candidate_model'])
        self.assertEqual((identity['vendor'], identity['product']), ANYPLACE_ADVERTISED)

    def test_only_consistent_public_key_counts_2_through_7(self):
        for count in range(2, 8):
            item = receipt(); item['detail'].update(submissions_attempted=count, submissions_accepted=count)
            self.assertTrue(anyplace_public_key_claim_profile(item))
        for count in (0, 1, 8, 9, 10, 11, 12, True, 4.0, '4', None):
            item = receipt(); item['detail'].update(submissions_attempted=count, submissions_accepted=count)
            self.assertFalse(anyplace_public_key_claim_profile(item))

    def test_other_models_identities_or_later_phases_are_rejected(self):
        defects = {'association_phase': ['association', 'confirm', 'random', 'device_id', 'network_key', None],
                   'association_complete': [True, 0, None], 'setup_requested': [True, 0, None],
                   'inventory_complete': [False, 1, None], 'submissions_accepted': [3, 5, True, None],
                   'uuid_hash': [FINGERPRINT + 1, True, None], 'uuid': [KEYPAD_126, A19, '00' * 16, None],
                   'product_id': [126, 91, 134, 81.0, True, None]}
        for key, values in defects.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    item = receipt(); item['detail'][key] = value
                    self.assertFalse(anyplace_public_key_claim_profile(item))
        for field, value in (('status', 'attempted'), ('kind', 'claim_pre_key'), ('target', 32898)):
            item = receipt(); item[field] = value
            self.assertFalse(anyplace_public_key_claim_profile(item))

    def test_light_profiles_still_reject_anyplace_and_anyplace_rejects_lights(self):
        self.assertFalse(rl4_public_key_claim_profile(receipt()))
        self.assertFalse(a19_pre_address_claim_profile(receipt()))
        light = receipt(); light['detail'].update(uuid=A19, uuid_hash=uuid_hash(bytes.fromhex(A19)), product_id=134)
        self.assertFalse(anyplace_public_key_claim_profile(light))

    def test_recovery_advice_offers_only_the_read_only_retirement(self):
        advice = recovery_advice(receipt())
        self.assertEqual(advice['actions'], ['retire_pre_key_claim'])
        self.assertFalse(advice['retry_allowed']); self.assertFalse(advice['physical_reset_verified'])
        later = receipt(); later['detail'].update(association_phase='device_id', submissions_attempted=10,
                                                  submissions_accepted=10)
        self.assertEqual(recovery_advice(later)['actions'], ['retire_pre_network_key_claim'])
        keyed = receipt(); keyed['detail'].update(association_phase='network_key', submissions_attempted=11,
                                                  submissions_accepted=11)
        self.assertEqual(recovery_advice(keyed)['actions'], ['verify_claim_owner_reset'])


class AnyplaceRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await base.ClaimDevelopmentTests.asyncSetUp(self)
        self.runtime.capabilities.update(ordinary_claim=True, removal=True)
        self.transport.ads = [ANYPLACE]
        self.transport.peers = {FINGERPRINT: Peer()}
        self.scans = []
        original = self.claims.discover
        async def recorded(seconds=5):
            self.scans.append(seconds)
            return await original(seconds=0)
        self.claims.discover = recorded
    asyncTearDown = base.ClaimDevelopmentTests.asyncTearDown

    async def paired(self, name):
        # A synthetic peer cannot press Wake-Up; the wake proof itself is tested elsewhere.
        async def awake(*_args):
            return None
        with patch.object(Commissioning, '_prove_anyplace', side_effect=awake), \
                patch.object(Commissioning, '_sleeping_claim_admission', return_value=None):
            return await asyncio.wait_for(self.claims.claim(ANYPLACE, name, 81, inventory_complete=True), 10)

    async def old_completed_and_removed(self):
        await self.claims.discover()
        accepted = await self.paired('Previously paired Anyplace')
        target = accepted['device_id']
        old = next(j for j in self.store.journals() if j['kind'] == 'claim')
        result = await asyncio.wait_for(Lifecycle(self.runtime, self.claims).remove_and_verify(target), 30)
        self.assertTrue(result['removed'])
        proof = next(j for j in self.store.journals() if j['kind'] == 'remove')
        self.assertEqual((old['status'], old['detail']['submissions_attempted']), ('verified', 12))
        self.assertNotIn(target, self.runtime.core.devices)
        return old, proof

    async def failed(self):
        """The third public-key chunk (submission 4) is never answered, as on 2026-11-29."""
        self.transport.peers[FINGERPRINT] = Peer()
        await self.claims.discover()
        send = self.transport.send; wait_for = asyncio.wait_for
        async def lose_chunk(frame):
            p = open_envelope(frame)
            if p[0] == 4 and p[5] == 2:
                self.transport.frames.append(frame)
                self.transport.peers[FINGERPRINT].respond(frame)
                return
            await send(frame)
        async def bounded(awaitable, timeout):
            return await wait_for(awaitable, min(timeout, .02 if timeout == 5 else 1))
        with patch.object(self.transport, 'send', side_effect=lose_chunk), \
                patch('avionmesh_pi.commissioning.asyncio.wait_for', side_effect=bounded):
            with self.assertRaises(asyncio.TimeoutError):
                await self.claims.claim(ANYPLACE, 'Retry Anyplace', 81, inventory_complete=True)
        item, = self.store.journals(pending=True)
        self.assertEqual((item['detail']['association_phase'], item['detail']['submissions_attempted'],
                          item['detail']['submissions_accepted']), ('public_key', 4, 4))
        self.assertIsNone(self.transport.peers[FINGERPRINT].target)
        self.assertFalse(self.transport.peers[FINGERPRINT].netkey)
        self.assertTrue(anyplace_public_key_claim_profile(item))
        self.runtime.mesh_ready = self.transport.ready = True
        self.scans.clear()
        return item

    def replace(self, item):
        self.store.db.execute('UPDATE journals SET kind=?,target=?,status=?,detail=? WHERE id=?',
                              (item['kind'], item['target'], item['status'], json.dumps(item['detail']), item['id']))

    async def assert_blocked(self, item):
        before = len(self.transport.frames)
        with self.assertRaises((ValueError, RuntimeError)):
            await self.claims.reconcile_pre_key(item['id'])
        self.assertEqual(len(self.transport.frames), before)
        self.assertEqual(next(j for j in self.store.journals() if j['id'] == item['id'])['status'], 'uncertain')

    async def test_verified_removal_then_stopped_pairing_retires_with_one_long_scan(self):
        old, proof = await self.old_completed_and_removed(); item = await self.failed()
        self.assertEqual(recovery_advice(item)['actions'], ['retire_pre_key_claim'])
        before, starts, inventory = len(self.transport.frames), list(self.transport.starts), self.store.inventory()
        result = await self.claims.reconcile_pre_key(item['id'])
        self.assertTrue(result['retired']); self.assertTrue(result['pre_key_retired'])
        self.assertFalse(result['reset_verified']); self.assertFalse(result['association_retried'])
        self.assertFalse(result['automatic_reclaim'])
        self.assertEqual(self.scans, [15], 'a sleeping Anyplace gets a longer wake window')
        self.assertEqual([open_envelope(f)[0] for f in self.transport.frames[before:]], [0], 'only the scan is sent')
        self.assertEqual(self.transport.starts, starts)
        self.assertEqual(self.store.inventory(), inventory)
        record = next(j for j in self.store.journals() if j['kind'] == 'claim_pre_key')['detail']
        self.assertEqual(record['dispatch_profile'], 'anyplace-public-key-2-through-7')
        self.assertEqual(record['recovery_schema'], 'claim-public-key-retirement-v1')
        self.assertFalse(record['network_key_dispatched']); self.assertFalse(record['device_id_dispatched'])
        self.assertIn(item['target'], self.store.get('retired_addresses'))
        self.assertIn(item['id'], self.store.get('retired_claims'))
        self.assertEqual(next(j for j in self.store.journals() if j['id'] == old['id']), old)
        self.assertEqual(next(j for j in self.store.journals() if j['id'] == proof['id']), proof)
        self.assertEqual(self.store.journals(pending=True), [])
        # The same dimmer can now be paired again, at a new address.
        self.transport.peers[FINGERPRINT] = Peer()
        await self.claims.discover()
        again = await self.paired('Anyplace again')
        self.assertNotIn(again['device_id'], (old['target'], item['target']))

    async def test_not_seen_awake_changes_nothing_and_can_be_tried_again(self):
        await self.old_completed_and_removed(); item = await self.failed()
        self.transport.ads = []
        result = await self.claims.reconcile_pre_key(item['id'])
        self.assertEqual((result['retired'], result['reset_verified'], result['requires_review']), (False, False, True))
        self.assertEqual(self.store.journals(pending=True)[0]['id'], item['id'])
        self.assertNotIn(item['target'], self.store.get('retired_addresses'))
        self.transport.ads = [ANYPLACE]
        self.assertTrue((await self.claims.reconcile_pre_key(item['id']))['retired'])

    async def test_prior_pairing_without_an_exact_removal_never_retires(self):
        old, proof = await self.old_completed_and_removed(); item = await self.failed()
        for field, value in (('claim', 'wrong'), ('uuid', KEYPAD_126), ('uuid_hash', FINGERPRINT + 1),
                             ('product_id', 134), ('identity_source', 'cloud_import'),
                             ('verification_proof', {'kind': 'owner_confirmed_observed_unpaired'}),
                             ('backup', {}), ('backup', {'devices': []})):
            with self.subTest(field=field):
                modified = copy.deepcopy(proof); modified['detail'][field] = value; self.replace(modified)
                await self.assert_blocked(item); self.replace(proof)
        for field, value in (('association_complete', False), ('submissions_attempted', 11),
                             ('association_phase', 'device_id'), ('product_id', 134)):
            with self.subTest(old=field):
                modified = copy.deepcopy(old); modified['detail'][field] = value; self.replace(modified)
                await self.assert_blocked(item); self.replace(old)
        self.store.db.execute('DELETE FROM journals WHERE id=?', (proof['id'],))
        await self.assert_blocked(item)

    async def test_later_phase_lost_isolation_or_hash_collision_never_retires(self):
        await self.old_completed_and_removed(); item = await self.failed()
        # Confirm, random and DeviceID stops have their own profile (test_anyplace_pre_network_key_retirement).
        for phase, count in (('association', 1), ('network_key', 11), ('network_key', 12)):
            modified = copy.deepcopy(item)
            modified['detail'].update(association_phase=phase, submissions_attempted=count, submissions_accepted=count)
            self.replace(modified); await self.assert_blocked(item); self.replace(item)
        self.runtime.claim_isolated.discard(item['id'])
        await self.assert_blocked(item)
        self.runtime.claim_isolated.add(item['id'])
        self.store.set('unpaired_hash_conflicts', [FINGERPRINT])
        self.assertFalse((await self.claims.reconcile_pre_key(item['id']))['retired'])

    async def test_restart_keeps_the_receipt_isolated_and_retirement_available(self):
        await self.old_completed_and_removed(); item = await self.failed()
        self.store.close(); self.store = Store(self.temp.name, base.KEY)
        self.transport.ready = False
        self.runtime = Runtime(self.store, base.KEY, self.transport, clock=lambda: 10)
        self.transport.runtime = self.runtime
        self.runtime.capabilities['ordinary_claim'] = True
        self.runtime.mesh_ready = self.transport.ready = True
        self.claims = Commissioning(self.runtime)
        original = self.claims.discover
        async def fast(seconds=5):
            return await original(seconds=0)
        self.claims.discover = fast
        self.assertIn(item['id'], self.runtime.claim_isolated)
        self.assertTrue((await self.claims.reconcile_pre_key(item['id']))['retired'])


if __name__ == '__main__':
    unittest.main()
