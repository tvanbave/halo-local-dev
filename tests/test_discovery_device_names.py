"""dev96: Home Assistant sees each shared device under its own name and, when known, its room.

Before, the light/controller device carried no name, so Home Assistant named it after the MQTT
broker ("127.0.0.1") and the lamp appeared as "127.0.0.1 Living Room Lamp" with no area.
Synthetic only; no live broker, Home Assistant or radio access.
"""
import json
import tempfile
import unittest

from avionmesh_pi.bridge import Bridge, load_devices
from avionmesh_pi.runtime import Runtime
from support import synthetic_store
from test_service import KEY, FakeTransport

DEVICES = [
    {'device_id': 40134, 'product_id': 134, 'name': 'Living Room Lamp', 'exposed': True},
    {'device_id': 40167, 'product_id': 167, 'name': 'Porch switch', 'exposed': True},
    {'device_id': 40127, 'product_id': 127, 'name': 'Theatre keypad', 'exposed': True},
    {'device_id': 40093, 'product_id': 93, 'name': 'Hidden downlight', 'exposed': False},
]


def configs(messages):
    return {m['topic']: m['payload'] for m in messages if m['topic'].startswith('homeassistant/')}


class BridgeDiscoveryNames(unittest.TestCase):
    def setUp(self):
        self.bridge = Bridge(load_devices(DEVICES), KEY)

    def test_device_carries_the_owner_name_and_entity_is_its_main_entity(self):
        found = configs(self.bridge.discovery())
        lamp = found['homeassistant/light/pi_lab_40134/config']
        self.assertEqual(lamp['device']['name'], 'Living Room Lamp')
        self.assertIsNone(lamp['name'])
        self.assertIn('"name": null', json.dumps(lamp))  # sent as JSON null, not left out
        self.assertEqual(lamp['unique_id'], 'pi_lab_40134')  # unchanged: HA keeps the same entity
        keypad = found['homeassistant/event/pi_lab_40127/config']
        self.assertEqual(keypad['device']['name'], 'Theatre keypad')
        self.assertIsNone(keypad['name'])
        self.assertNotIn('homeassistant/light/pi_lab_40093/config', found)

    def test_room_is_suggested_only_when_known(self):
        rooms = {'40134': 'Living Room', '40167': '   ', '40093': 'Basement'}
        found = configs(self.bridge.discovery(rooms=rooms))
        self.assertEqual(found['homeassistant/light/pi_lab_40134/config']['device']['suggested_area'], 'Living Room')
        self.assertNotIn('suggested_area', found['homeassistant/light/pi_lab_40167/config']['device'])
        self.assertNotIn('suggested_area', found['homeassistant/event/pi_lab_40127/config']['device'])
        self.assertNotIn('homeassistant/light/pi_lab_40093/config', found)  # never published when hidden

    def test_bad_room_data_never_blocks_discovery(self):
        for rooms in (None, [], 'Living Room', {'40134': 7}):
            found = configs(self.bridge.discovery(rooms=rooms))
            self.assertNotIn('suggested_area', found['homeassistant/light/pi_lab_40134/config']['device'])

    def test_topics_are_unchanged(self):
        before = sorted(configs(self.bridge.discovery()))
        after = sorted(configs(self.bridge.discovery(rooms={'40134': 'Living Room'})))
        self.assertEqual(before, after)


class RuntimeDiscoveryRooms(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = synthetic_store(self.temp.name, KEY)
        self.addCleanup(self.store.close)
        self.store.import_inventory({'devices': DEVICES, 'groups': []})
        self.runtime = Runtime(self.store, KEY, FakeTransport(), clock=lambda: 10)

    def test_runtime_passes_the_saved_rooms(self):
        self.store.set('device_rooms', {'40134': 'Living Room'})
        lamp = configs(self.runtime.discovery())['homeassistant/light/pi_lab_40134/config']
        self.assertEqual(lamp['device'], {'identifiers': ['pi_lab_40134'], 'name': 'Living Room Lamp',
                                          'manufacturer': 'HALO / Avi-on', 'model': 'A19 Bulb',
                                          'suggested_area': 'Living Room'})

    def test_no_saved_rooms(self):
        lamp = configs(self.runtime.discovery())['homeassistant/light/pi_lab_40134/config']
        self.assertNotIn('suggested_area', lamp['device'])
        self.assertEqual(lamp['device']['name'], 'Living Room Lamp')


if __name__ == '__main__':
    unittest.main()
