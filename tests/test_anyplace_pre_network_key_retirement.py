"""Anyplace (81) stopped after the address but before the network key; synthetic peer only.

Shaped after the owner's 2026-11-30 receipt (#32933, relay Living Room Lamp): every
public-key chunk, the confirmation and the random value were answered, then the DeviceID
(address) submission got no reply. Ten submissions, all accepted; the network key was
never sent. This follows an earlier stopped pairing of the same dimmer that was retired
with the public-key profile.
"""
import asyncio
import copy
import unittest
from unittest.mock import patch

import test_anyplace_public_key_retirement as dev90
from test_anyplace_public_key_retirement import ANYPLACE, A19, FINGERPRINT, KEYPAD_126, receipt
from test_association import Peer
from avionmesh_pi.association import open_envelope, uuid_hash
from avionmesh_pi.identity import (anyplace_pre_network_key_claim_profile, anyplace_public_key_claim_profile,
                                   rl4_pre_network_key_claim_profile)
from avionmesh_pi.management import recovery_advice

# Association frame states in the synthetic peer: 4 public key, 6 confirm, 8 random, 10 DeviceID, 12 network key.
STOPS = {6: ('confirm', 8), 8: ('random', 9), 10: ('device_id', 10)}


def stopped(phase='device_id', count=10):
    item = receipt()
    item['detail'].update(association_phase=phase, submissions_attempted=count, submissions_accepted=count)
    return item


class AnyplacePreNetworkKeyProfileTests(unittest.TestCase):
    def test_confirm_random_and_address_stops_qualify(self):
        for phase, count in STOPS.values():
            self.assertTrue(anyplace_pre_network_key_claim_profile(stopped(phase, count)))
            self.assertEqual(recovery_advice(stopped(phase, count))['actions'], ['retire_pre_network_key_claim'])

    def test_network_key_mismatched_counts_and_other_devices_never_qualify(self):
        for phase, count in (('network_key', 11), ('network_key', 12), ('device_id', 9), ('device_id', 11),
                             ('random', 10), ('confirm', 9), ('public_key', 4), ('association', 1)):
            self.assertFalse(anyplace_pre_network_key_claim_profile(stopped(phase, count)), (phase, count))
        for key, value in (('submissions_accepted', 9), ('association_complete', True), ('setup_requested', True),
                           ('product_id', 126), ('uuid', KEYPAD_126), ('uuid_hash', FINGERPRINT + 1)):
            item = stopped(); item['detail'][key] = value
            self.assertFalse(anyplace_pre_network_key_claim_profile(item), key)
        self.assertFalse(anyplace_public_key_claim_profile(stopped()))
        self.assertFalse(rl4_pre_network_key_claim_profile(stopped()), 'the RL4 profile stays RL4-only')
        light = stopped(); light['detail'].update(uuid=A19, uuid_hash=uuid_hash(bytes.fromhex(A19)), product_id=81)
        self.assertFalse(anyplace_pre_network_key_claim_profile(light))


class AnyplacePreNetworkKeyRetirementTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = dev90.AnyplaceRetirementTests.asyncSetUp
    asyncTearDown = dev90.AnyplaceRetirementTests.asyncTearDown
    paired = dev90.AnyplaceRetirementTests.paired
    old_completed_and_removed = dev90.AnyplaceRetirementTests.old_completed_and_removed
    public_key_failure = dev90.AnyplaceRetirementTests.failed
    replace = dev90.AnyplaceRetirementTests.replace
    assert_blocked = dev90.AnyplaceRetirementTests.assert_blocked

    async def failed_at(self, state=10):
        """The dimmer takes the submission at `state` but its reply never arrives."""
        self.transport.peers[FINGERPRINT] = Peer()
        await self.claims.discover()
        send = self.transport.send; wait_for = asyncio.wait_for
        async def lose_reply(frame):
            p = open_envelope(frame)
            if p[0] == state:
                self.transport.frames.append(frame)
                self.transport.peers[FINGERPRINT].respond(frame)
                return
            await send(frame)
        async def bounded(awaitable, timeout):
            return await wait_for(awaitable, min(timeout, .02 if timeout >= 5 else 1))
        with patch.object(self.transport, 'send', side_effect=lose_reply), \
                patch('avionmesh_pi.commissioning.asyncio.wait_for', side_effect=bounded):
            with self.assertRaises(asyncio.TimeoutError):
                await self.claims.claim(ANYPLACE, 'Retry Anyplace', 81, inventory_complete=True)
        item, = self.store.journals(pending=True)
        phase, count = STOPS[state]
        self.assertEqual((item['detail']['association_phase'], item['detail']['submissions_attempted'],
                          item['detail']['submissions_accepted']), (phase, count, count))
        self.assertFalse(self.transport.peers[FINGERPRINT].netkey, 'the network key is never sent')
        self.assertTrue(anyplace_pre_network_key_claim_profile(item))
        self.assertIn(item['id'], self.runtime.claim_isolated)
        self.runtime.mesh_ready = self.transport.ready = True
        self.scans.clear()
        return item

    async def test_owner_sequence_removal_two_stops_and_pairing_again(self):
        old, proof = await self.old_completed_and_removed()
        first = await self.public_key_failure()
        self.assertTrue((await self.claims.reconcile_pre_key(first['id']))['retired'])
        item = await self.failed_at(10)
        self.assertEqual(self.transport.peers[FINGERPRINT].target, item['target'], 'the dimmer may hold the address')
        self.assertEqual(recovery_advice(item)['actions'], ['retire_pre_network_key_claim'])
        before, starts, inventory = len(self.transport.frames), list(self.transport.starts), self.store.inventory()
        result = await self.claims.reconcile_pre_key(item['id'])
        self.assertEqual((result['retired'], result['pre_key_retired'], result['address_retired']), (True, True, True))
        self.assertEqual((result['reset_verified'], result['association_retried'], result['automatic_reclaim']),
                         (False, False, False))
        self.assertEqual(self.scans, [15], 'a sleeping Anyplace gets a longer wake window')
        self.assertEqual([open_envelope(f)[0] for f in self.transport.frames[before:]], [0], 'only the scan is sent')
        self.assertEqual((self.transport.starts, self.store.inventory()), (starts, inventory))
        record = next(j for j in self.store.journals() if j['kind'] == 'claim_pre_key' and j['target'] == item['target'])
        self.assertEqual(record['detail']['dispatch_profile'], 'anyplace-pre-network-key-8-through-10')
        self.assertEqual(record['detail']['recovery_schema'], 'claim-pre-network-key-retirement-v1')
        self.assertIs(record['detail']['device_id_dispatched'], True)
        self.assertIs(record['detail']['network_key_dispatched'], False)
        self.assertTrue({first['target'], item['target']} <= set(self.store.get('retired_addresses')))
        self.assertEqual(self.store.journals(pending=True), [])
        for kept in (old, proof):
            self.assertEqual(next(j for j in self.store.journals() if j['id'] == kept['id']), kept)
        self.transport.peers[FINGERPRINT] = Peer()
        await self.claims.discover()
        again = await self.paired('Anyplace again')
        self.assertNotIn(again['device_id'], (old['target'], first['target'], item['target']))

    async def test_confirm_and_random_stops_retire_the_same_way(self):
        await self.old_completed_and_removed()
        for state in (6, 8):
            with self.subTest(state=state):
                item = await self.failed_at(state)
                result = await self.claims.reconcile_pre_key(item['id'])
                self.assertTrue(result['retired'])
                record = next(j for j in self.store.journals() if j['kind'] == 'claim_pre_key' and j['target'] == item['target'])
                self.assertIs(record['detail']['device_id_dispatched'], False)

    async def test_not_seen_awake_changes_nothing_and_can_be_tried_again(self):
        await self.old_completed_and_removed(); item = await self.failed_at(10)
        self.transport.ads = []
        result = await self.claims.reconcile_pre_key(item['id'])
        self.assertEqual((result['retired'], result['requires_review']), (False, True))
        self.assertEqual(self.store.journals(pending=True)[0]['id'], item['id'])
        self.assertNotIn(item['target'], self.store.get('retired_addresses'))
        self.transport.ads = [ANYPLACE]
        self.assertTrue((await self.claims.reconcile_pre_key(item['id']))['retired'])

    async def test_network_key_lost_isolation_or_missing_removal_never_retires(self):
        old, proof = await self.old_completed_and_removed(); item = await self.failed_at(10)
        keyed = copy.deepcopy(item)
        keyed['detail'].update(association_phase='network_key', submissions_attempted=11, submissions_accepted=11)
        self.replace(keyed); await self.assert_blocked(item); self.replace(item)
        self.runtime.claim_isolated.discard(item['id'])
        await self.assert_blocked(item)
        self.runtime.claim_isolated.add(item['id'])
        self.store.db.execute('DELETE FROM journals WHERE id=?', (proof['id'],))
        await self.assert_blocked(item)


if __name__ == '__main__':
    unittest.main()
