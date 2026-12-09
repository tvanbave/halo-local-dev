"""dev100: a late reply before the address or key is sent gets the same request again.

The synthetic device answers a repeated request with its earlier reply, as a device
behind a mesh that already delivers duplicates must tolerate them. Receipts keep
counting distinct requests, so the existing stopped-pairing profiles still apply.
"""
import asyncio
import unittest
from unittest.mock import patch

import test_claim_development as base
import test_public_key_retirement as pk
from avionmesh_pi import commissioning, identity
from avionmesh_pi.association import open_envelope

FINGERPRINT = pk.FINGERPRINT


class RepeatTolerantPeer(base.base.Peer):
    """Answers a repeated request with the same reply instead of advancing twice."""
    def __init__(self):
        super().__init__()
        self.replies = {}

    def respond(self, frame):
        p = open_envelope(frame)
        key = (p[0], p[5] if p[0] in (4, 12) else None)
        if key not in self.replies:
            self.replies[key] = super().respond(frame)
        return self.replies[key]


def step_key(frame):
    p = open_envelope(frame)
    return p[0], (p[5] if p[0] in (4, 12) else None)


class AssociationResendTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = pk.PublicKeyRetirementTests.asyncSetUp
    asyncTearDown = pk.PublicKeyRetirementTests.asyncTearDown

    async def claim(self, lose):
        """``lose`` maps a request (opcode, chunk) to how many of its replies are lost."""
        self.peer = self.transport.peers[FINGERPRINT] = RepeatTolerantPeer()
        await self.claims.discover()
        send, self.sent = self.transport.send, []
        lose = dict(lose)

        async def lossy(frame):
            try:
                key = step_key(frame)
            except ValueError:  # encrypted MCP (Ping)
                return await send(frame)
            self.sent.append(key)
            if lose.get(key, 0) > 0:
                lose[key] -= 1
                self.transport.frames.append(frame)
                self.peer.respond(frame)  # delivered, but the reply is lost
                return
            await send(frame)

        with patch.object(self.transport, 'send', side_effect=lossy), \
             patch.object(commissioning, 'REPLY_WAIT', 0.5), \
             patch.object(commissioning, 'RESEND_AFTER', 0.1), \
             patch.object(commissioning, 'SLOW_REPLY_WAIT', 0.5):
            return await self.claims.claim(pk.base.IDENTITY, 'Resent RL4', 93, inventory_complete=True)

    def receipt(self):
        return next(j for j in self.store.journals() if j['kind'] == 'claim' and j['detail']['name'] == 'Resent RL4')

    async def test_lost_public_key_reply_is_recovered_by_one_resend(self):
        result = await self.claim({(4, 1): 1})
        self.assertTrue(result['associated'])
        self.assertTrue(self.peer.netkey)
        self.assertEqual(self.sent.count((4, 1)), 2)
        detail = self.receipt()['detail']
        self.assertEqual((detail['submissions_attempted'], detail['submissions_accepted']), (12, 12))
        self.assertEqual((detail['resends_attempted'], detail['resends_accepted']), (1, 1))
        resent = [s for s in detail['association_timing']['steps'] if s.get('resends')]
        self.assertEqual([(s['state'], s['chunk'], s['resends']) for s in resent], [('public_key', 1, 1)])
        self.assertEqual(self.transport.starts.count(FINGERPRINT), 1)

    async def test_lost_first_request_reply_is_recovered(self):
        result = await self.claim({(2, None): 1})
        self.assertTrue(result['associated'])
        self.assertEqual(self.sent.count((2, None)), 2)
        self.assertEqual(self.receipt()['detail']['submissions_attempted'], 12)

    async def test_confirm_and_random_replies_are_recovered(self):
        result = await self.claim({(6, None): 1, (8, None): 2})
        self.assertTrue(result['associated'])
        self.assertEqual((self.sent.count((6, None)), self.sent.count((8, None))), (2, 3))
        self.assertEqual(self.receipt()['detail']['resends_attempted'], 3)

    async def test_no_reply_at_all_stops_after_two_resends_with_the_same_receipt(self):
        with self.assertRaises(asyncio.TimeoutError):
            await self.claim({(4, 1): 99})
        self.assertEqual(self.sent.count((4, 1)), 3)
        failed, = self.store.journals(pending=True)
        detail = failed['detail']
        self.assertEqual(detail['failure_code'], 'association_response_timeout')
        self.assertEqual((detail['association_phase'], detail['submissions_attempted'],
                          detail['submissions_accepted']), ('public_key', 3, 3))
        self.assertEqual((detail['resends_attempted'], detail['resends_accepted']), (2, 2))
        # The stopped pairing is still recognized for the usual no-key cleanup.
        self.assertTrue(identity.rl4_public_key_claim_profile(failed))
        self.assertFalse(any(key[0] in (10, 12) for key in self.sent), 'no address or key was sent')

    async def test_address_and_key_requests_are_never_repeated(self):
        for lost in ((10, None), (12, 0)):
            with self.subTest(lost=lost):
                await self.asyncTearDown(); await self.asyncSetUp()
                with self.assertRaises(asyncio.TimeoutError):
                    await self.claim({lost: 99})
                self.assertEqual(self.sent.count(lost), 1)
                self.assertNotIn('resends_attempted', self.store.journals(pending=True)[0]['detail'])

    async def test_no_resend_after_the_link_drops(self):
        self.peer = self.transport.peers[FINGERPRINT] = RepeatTolerantPeer()
        await self.claims.discover()
        send, sent = self.transport.send, []

        async def drop_link(frame):
            key = step_key(frame)
            sent.append(key)
            if key == (4, 1):
                self.transport.frames.append(frame)
                self.transport.ready = False  # the relay link went away; nothing more is sent
                return
            await send(frame)

        with patch.object(self.transport, 'send', side_effect=drop_link), \
             patch.object(commissioning, 'REPLY_WAIT', 0.5), patch.object(commissioning, 'RESEND_AFTER', 0.1):
            with self.assertRaises(RuntimeError):
                await self.claims.claim(pk.base.IDENTITY, 'Resent RL4', 93, inventory_complete=True)
        self.assertEqual(sent.count((4, 1)), 1)
        detail = self.store.journals(pending=True)[0]['detail']
        self.assertEqual(detail['failure_code'], 'association_transport_unavailable')
        self.assertNotIn('resends_attempted', detail)

    def test_resends_fit_inside_the_unchanged_step_wait(self):
        self.assertEqual((commissioning.REPLY_WAIT, commissioning.RESEND_AFTER, commissioning.MAX_STEP_RESENDS), (5, 1.5, 2))
        self.assertLess(commissioning.RESEND_AFTER * commissioning.MAX_STEP_RESENDS, commissioning.REPLY_WAIT)
        self.assertEqual(commissioning.RESEND_STATES, ('association', 'public_key', 'confirm', 'random'))


if __name__ == '__main__':
    unittest.main()
