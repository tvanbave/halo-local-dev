"""Rapid multi-target commands spanning an outage; synthetic transport only."""
import unittest

import test_mqtt_reliability as mqtt_tests


class OutageBurstTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = mqtt_tests.MqttReliabilityTests.asyncSetUp
    asyncTearDown = mqtt_tests.MqttReliabilityTests.asyncTearDown
    task = mqtt_tests.MqttReliabilityTests.task
    until = mqtt_tests.MqttReliabilityTests.until
    enqueue = mqtt_tests.MqttReliabilityTests.enqueue
    setters = mqtt_tests.MqttReliabilityTests.setters

    async def burst_across(self, boundary):
        await self.runtime.operation.acquire()
        try:
            for level in range(1, 31):
                self.enqueue(level, 40001)
                self.enqueue(level + 30, 40003)
            self.task(self.mqtt.command_loop())
            await self.until(lambda: self.runtime._foreground_requests == 1)
            self.assertEqual(self.setters(), [])
            revoked = len(self.mqtt.commands)
            if boundary == 'broker':
                generation = self.runtime.generation
                self.mqtt._connection(False)
                self.mqtt._connection(True)
                self.assertEqual(self.runtime.generation, generation)
            else:
                self.runtime.session()
            self.assertFalse(self.mqtt.commands)
            # These are NEW user commands after recovery, not a replay of the
            # old queue. An old waiting worker must not discard these intents.
            expected = [(target, level + extra) for level in range(100, 112)
                        for target, extra in ((40001, 0), (40003, 100))]
            for target, level in expected:
                self.enqueue(level, target)
        finally:
            self.runtime.operation.release()
        await self.until(lambda: not self.mqtt.command_wake.is_set())
        self.assertEqual([(p.mcp_address, p.payload[5]) for p in self.setters()], expected)
        counter = 'broker_commands_dropped' if boundary == 'broker' else 'session_commands_dropped'
        self.assertEqual(self.mqtt.counts[counter], revoked)
        self.assertFalse(self.mqtt.commands)

    async def test_broker_recovery_preserves_new_multi_target_burst_without_old_replay(self):
        await self.burst_across('broker')

    async def test_ble_recovery_preserves_new_multi_target_burst_without_old_replay(self):
        await self.burst_across('ble')
