# Remaining work

- Native scenes: creation, editing, removal, recovery and optional MQTT discovery
  are implemented, with set aside and forget for operations that cannot finish.
  Continue power-cycle/restart and larger-scene qualification, confirm on hardware
  how lights answer after losing power, add a way to release reserved scene slots,
  and investigate the remaining pause from Off. A simulated 32-light scene
  uses one broadcast. Test **Scene via bridge** on wired and battery keypads,
  then capture a native button assignment, its readback and removal in HALO Home.
  A recall alone does not establish how the keypad stores a scene.
  See the [scene guide](SCENES.md).

- Confirm the shorter battery keypad setup on hardware, including interruption
  recovery and a changed slot immediately before programming.
- Verify HA automations and long sleep/wake behavior for the battery keypad.
- Complete Anyplace slider, native control, sleep/wake and restart acceptance.
- Test existing-controller group changes and HA/native mode switches on more units.
- Compare direct and bridge group commands in Diagnostics. Match the group,
  membership and requested level. Confirm visible switching separately because
  reports can reach the bridge later than the lights change.
- Broaden physical removal, HA cleanup and re-pair checks across lights and
  controller models. Removal is available in the development build; enabling it
  does not qualify every model.
- Check Bluetooth and MQTT outages on hardware, including relay loss during a
  command and power interruptions on a test bridge. Simulations cover a virtual
  week of disconnects and process exits during pairing and scene programming.
- Physically verify experimental pairing and basic controls on models 90, 94,
  97 and 167 before broadening support.
- Accept the dev44 ESP-style account import on a second Pi: clean GitHub/Compose
  install, location preview, original key/inventory, local group control and restart.
  Subsequent sync must stay on the imported mesh. Synthetic coverage is complete;
  the real-account Pi path still needs acceptance.
- Keep passive scene research separate from cloud import, which enables active
  local control. Broader scene-model and capacity qualification remains open.
- Complete physical acceptance of dev69 full-backup restore: replacement Pi without
  re-pairing, existing Home Assistant entity identity, native group control,
  controller events, scene readback and restart. The encrypted UI backup,
  reviewed replacement/current-Pi restore and failure guards are offline-tested.
  See [Backup & restore](BACKUP.md).
- Test scheduled copies with an actual mounted share, including disconnects
  and rotation. The offline restore rehearsal starts with an encrypted scheduled
  backup. A final-transfer migration action remains open. Older backups cannot
  establish what radio traffic took place after they were saved.
- Continue physical iPhone Safari checks, including OS pickers and the keyboard.

The source contains additional capability-gated work. Capability flags describe
available code, not hardware qualification. Keep incomplete operation recovery
visible and never use a reset or automatic setter retry as an error-clearing step.
