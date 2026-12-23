# Raspberry Pi setup

For a step-by-step first installation, start with [Install on a fresh Raspberry Pi](INSTALL.md).
This page is the reference for Bluetooth options, storage, settings and updates.

**Use wired Ethernet with the Pi's Wi-Fi disabled for the recommended setup.**
Operation over Wi-Fi has not been tested. Confirm Ethernet access before disabling
Wi-Fi, and leave Bluetooth enabled for communication with the lights.

## Choose how Bluetooth runs

Use 64-bit Raspberry Pi OS or another Linux host with a working Bluetooth adapter
and Docker Engine with Compose **v2.17 or newer**. If needed, follow the
[official Docker Engine instructions](https://docs.docker.com/engine/install/).
Python and all application dependencies are included in the image.

| Installation | Command | Bluetooth provider |
| --- | --- | --- |
| Dedicated Pi, bundled Bluetooth | `docker compose -f compose.bluetooth.yaml up -d --build` | BlueZ and private D-Bus in a companion container |
| Host Bluetooth already configured or shared | `docker compose up -d --build` | Host BlueZ over the host D-Bus socket |

These are **alternative standalone files**, not overlays. Use one consistently.
Both use the same `halo-local` project and `halo-local-data` volume. The existing
`compose.yaml` keeps host Bluetooth so an upgrade cannot silently take over it.
Docker Desktop and rootless Docker are not supported for live Bluetooth; Docker
Desktop remains suitable for offline tests.

## Option A: bundled Bluetooth on a dedicated Pi

The image installs BlueZ and D-Bus automatically. You do **not** need to install
BlueZ on the host. The host still provides Linux Bluetooth drivers, adapter firmware
and its normal system D-Bus service at `/run/dbus`. A private bus inside the stack
carries bridge traffic; the host bus is checked only for a competing BlueZ owner.
If the host bus is unavailable or access is denied, startup refuses to proceed.

The bundled daemon reserves this host's Bluetooth adapters for HALO Local. Use
Option B if Home Assistant, desktop peripherals, audio or another application
needs host Bluetooth. A second adapter does not make two independent daemons on
the same host a supported configuration.

On a fresh **dedicated** Pi whose host Bluetooth service exists, stop and mask it
once, preventing D-Bus from starting it again:

```sh
sudo systemctl mask --now bluetooth.service
```

If that service is absent because BlueZ was never installed, skip that command.
Do not disable D-Bus or Pi services that initialize Bluetooth hardware/UART/firmware.
Also stop any manually launched `bluetoothd` or other Bluetooth container. The
ownership guard detects BlueZ on the host bus and duplicate instances using this
stack's socket volume; it cannot discover unrelated daemons using private buses.

From the repository, start the whole stack:

```sh
docker compose -f compose.bluetooth.yaml up -d --build
docker compose -f compose.bluetooth.yaml logs bridge
```

The companion starts private D-Bus and BlueZ, enables `HALO_ADAPTER` (default
`hci0`), and checks that it is powered before the bridge starts. It never scans,
pairs devices, resets hardware or changes host services during this startup step.
The bridge's normal device workflows perform radio operations after setup.

You can avoid repeating `-f compose.bluetooth.yaml` by adding this to a local
`.env` file (excluded from Git):

```dotenv
COMPOSE_FILE=compose.bluetooth.yaml
```

Then `docker compose up -d --build`, `docker compose logs bridge` and the other
commands below select the bundled stack. Do not set `COMPOSE_FILE` for Option B.

**Validation status:** container builds, private-bus access and supervisor behavior
are tested offline. Real Pi adapter startup, daemon restart and lighting control
with bundled BlueZ still require physical acceptance. Existing bridge hardware
results in README used host BlueZ and do not qualify this new mode.

## Option B: keep host BlueZ

Raspberry Pi OS commonly includes BlueZ. On Debian/Raspberry Pi OS it can be
installed and enabled with:

```sh
sudo apt-get update
sudo apt-get install -y bluez rfkill
sudo systemctl enable --now bluetooth
sudo rfkill unblock bluetooth
sudo bluetoothctl power on
```

Then, from the repository, with no `COMPOSE_FILE` override:

```sh
docker compose up -d --build
docker compose logs bridge
```

The bridge reads the host adapter inventory before serving. It does not change
host adapter power or run a Bluetooth daemon in this mode. The host D-Bus policy
must permit the bridge UID **65532** to use BlueZ, and that UID must exist on the
host: the host bus disconnects a user ID it cannot look up. Create it once with
the two commands in [Install, step 5](INSTALL.md#5-create-the-bridges-user).
Bundled mode does not need this; its private bus has the user built in.

## Finish first-run setup

The first build downloads runtime dependencies. Later starts use the cached build.
Open the LAN URL printed in the bridge logs (port **18089** by default). New
installations open directly without a username or password. Setup still requires
an explicit choice to create a new mesh or import an existing HALO Home setup.

### Optional browser login

Browser login is **off by default for new installations**. Anyone who can reach
the bridge on your LAN can manage it and control its devices. Keep it on a trusted
network and do not forward the HTTP port to the internet. Host and browser-origin
checks remain enabled, including during initial setup. Fresh dev78 installations also allow full backup downloads and restores with optional file encryption. Upgrades preserve the previous backup access policy. See [Trusted-LAN backups](BACKUP.md#trusted-lan-backups) to change it.

To require a login, add this to the repository's local `.env` file, preserving
any other settings:

```dotenv
HALO_BROWSER_LOGIN=true
```

Run `docker compose up -d --build` using the same Compose file as before. Sign in
as **halo**. A first-run login-enabled install prints its generated password once;
to retrieve the saved password later, run:

```sh
docker compose exec bridge python -m avionmesh_pi login-info
```

For bundled Bluetooth, include `-f compose.bluetooth.yaml` unless using the `.env`
shortcut. To turn an existing installation's login off, set
`HALO_BROWSER_LOGIN=false` and recreate the bridge with the same command. An empty
or unset value preserves the saved access mode on upgrades. Switching either way
preserves the saved password, mesh key, devices, settings and transmit history.
MQTT works in either mode; its broker credentials are separate.

When enabled, the password protects setup, UI, assets, event stream and API.
HTTP does not encrypt credentials; use a secure network path for remote access.

### Use an existing HALO Home / Avi-on setup

1. Choose **Import existing lights** and sign in with the account used in
   the app. Your account password is not saved. The short-lived login and preview
   expire after ten minutes or when cancelled.
2. Select the correct account location and choose **Preview this location**.
   Review its device names and group memberships.
3. Stop the old ESP bridge for this network. Confirm the selected setup and choose
   **Import and enable local control**. The original mesh key and addressed devices
   are imported into this new Pi installation; devices are not reset or re-paired.
4. The bridge selects a nearby CSRMesh Bluetooth relay and starts local control.
   Cloud login is no longer needed for ordinary operation. Connect MQTT and share
   selected devices/groups with Home Assistant when ready.

The imported mesh key is kept only in the private persistent data volume. Account
passwords and login tokens are not written there or returned in the preview.
Interrupted imports preserve their partial installation for review rather than
replacing keys or silently repeating the import.

Later, **Settings → Import from Avi-on / HALO Home** previews compatible metadata
updates for the same mesh. Existing local names, sharing choices and memberships
are preserved. Neither import nor sync reprograms membership, imports scenes or
schedules, or changes keypad assignments. Cloud records can differ from the lights'
physical tables; imported memberships are not claimed to be fresh radio readback.

This ports the ESP account-import behavior, with explicit location choice and
review. It records an ESP-compatible import origin, not a fictional fresh mesh or
complete historical counter audit. Durable Pi sequence allocation and restart
history remain enabled. See [transmit-history policy](SEQUENCE-HANDOFF.md).
The Pi account-import path is tested with synthetic services; first use on a real
account and a Pi test installation remains a hardware acceptance step.

### Create a new local network

Choose **Start a new network**, then confirm **Create a new mesh** to generate a new key and initial transmit-history
record together. Until an explicit create/import action no operational database
is created. Use **Add devices** to commission lights and controllers. Follow battery
wake prompts and review uncertain operations rather than repeatedly pairing.

The new-mesh and cloud-import options apply only to an empty installation.
If the old bridge is available, [pause it for transfer](BACKUP.md#transfer-to-a-replacement-pi)
before moving the network. On the replacement, choose **Restore a backup** on the
first-run page instead. Upload a full `.halobackup`, review its contents, and
confirm the old bridge is stopped and will stay off. Paired-device and Home
Assistant identities are retained; no re-pairing is performed. The replacement
keeps its own network, adapter and browser-login settings. See [Backup & restore](BACKUP.md)
for the limits of older backups and the checks to perform after restore.
Replacement-Pi recovery still needs a physical test.

### Experimental lights

On a mesh that already has a light, **Add devices** can offer a matching HALO
lamp dimmer (90), light adapter (94), smart dimmer (97) or smart switch (167).
Select it individually and check the physical label before pairing. These
models support power and, except for the switch, brightness. The smart dimmer
controls an attached load. The Accessory Dimmer (91) is a separate controller.
Group programming, white temperature and native scene membership are unavailable
for these four experimental models. Pairing and control need a physical test.

## Home Assistant

In **Settings → Home Assistant over MQTT**, enter your existing broker, test the
connection and save. No broker is required to start or use native lighting control.
Compose does not create another MQTT broker. Share selected devices and groups
using **Add to Home Assistant** in their options. Controller HA mode publishes
events; room actions belong in HA automations.

Standard setup enables the available light/group and controller editors. New
installations using development build 0.5.0.dev59 or later also enable device and
controller removal. The hardware table in README describes remaining acceptance
tests. Claim-reset recovery remains disabled by default. Cloud sync is enabled for
an imported setup; it runs only when requested, not periodically in the background.

### Switch an imported Accessory Dimmer to Home Assistant only

With MQTT connected, open **Controllers**, choose the imported **Accessory Dimmer**, and select **Switch to Home Assistant only**. Tap and release **On** on that dimmer, then choose **Review change**. This first press can still operate its current lights. Check the displayed target and choose **Confirm change**. Tap and release **On** once more when prompted, then accept the observed target in **Settings → Operations**.

The bridge keeps the dimmer paired and directs its commands to a dedicated empty target. Create a Home Assistant automation for its On, Off and brightness events. To check the change, leave that automation disabled, switch the lights off and press On. The lights should stay off while Home Assistant receives the event. Then enable the automation and test again.

If an older import lacks a per-device import record, review and apply the matching inventory in **Settings → Import from Avi-on / HALO Home** first. This workflow is for the wired Accessory Dimmer (model 91).

## Rooms and lighting groups

Rooms organise the bridge page. Assigning a light or controller to a room does
not create a lighting group, add it to a group, or change its wall controls.

For the best response when controlling several lights together, create a group
in **Groups** and add those lights to it. Groups appear first on **Home**.
Room controls use a group only when it contains exactly that room's lights;
otherwise they send commands to each light separately. Each room card shows
which method it uses when it contains more than one light.

To reuse a room's lights, choose **Create group from room** on its Home card.
The group name is prefilled. Choose **Create group and review lights**, then
**Add selected** to save and verify the preselected lights. Controllers are
excluded; unsupported lights are listed before creation. An exact existing
group opens directly, and a same-named empty group is reused after cancellation.
RL4 lights and A19 bulbs support this verified membership workflow, including
mixed groups. A change is saved only after matching complete table readbacks;
uncertain writes are retained for read-only recovery and are not retried.

## Controller setup and recovery

Open **Controllers** and select a wall control. Direct control works offline.
To recall an existing scene with a wired or battery keypad, read the buttons,
choose **Scene via bridge** and select a fully checked scene. Save and follow
the prompts. The Pi must be running and connected to the mesh. See the
[scene guide](SCENES.md) for limitations.

Home Assistant control needs MQTT, sharing and an automation. Check for an
existing automation before switching to direct control to avoid duplicate actions.

After a reconnect, the bridge checks the assignments of wired scene keypads
when idle. If a read fails, the bridge waits at least 30 seconds, then 2, 10
and 30 minutes between attempts. Further reads are at least an hour apart.
A returning keypad can recover during the same connection. For a quicker
check, open the keypad and choose **Read button assignments**. Two matching
reads confirm the mapping. These checks leave assignments unchanged and never
wake battery keypads.

For an **Anyplace dimmer**, review the group or Home Assistant assignment.
Follow the live prompt to press the bottom Wake-Up button, then tap On once
when asked. A matching command confirms the observed target. After a restart
the bridge can use a verified local assignment for review. If a change was
interrupted, open Operations before programming it again. For HA slider
automations, use the absolute brightness event. Inferred direction events
also carry the previous brightness and signed change.

For a newly paired Accessory Dimmer choose **Choose what it controls**. For
an existing assignment use **Change control mode or group**. Confirm the
reviewed destination. The dimmer can acknowledge the change immediately.
If the bridge asks for a test tap, press On once and release it. Test On,
Off and held dimming at the lights. Acknowledgement alone cannot show which
lights responded. An imported dimmer still needs a fresh tap during review.

For **Set up unused buttons for HA**, close HALO Home and wait for each
battery keypad wake prompt. Press and release Power/Off once per prompt.
Allow two wakes to read the table, then three per unused button. With four
empty buttons this normally takes 14 wakes, with about 20 seconds between
them. Missed replies can add more. Each button gets a fresh check and
two full verification reads. The bridge preserves assigned buttons.

If a change is uncertain, open **Settings → Operations** and review the
saved operation for that controller. Follow the prompts there before starting
another change. A recovery read checks the assignment without repeating a write.

## Diagnostics

Start with **Settings → Bridge health**. Check uptime, the current Bluetooth
relay and connection duration, relay errors and switches since startup, MQTT
connectivity, fresh readings and unfinished operations. If the page is
reconnecting, it shows the last readings it received.

**Checks and reminders** appears when a backup needs attention, a wired
keypad read needs another attempt, or saved scenes need verification.
Use **Review scenes** to follow automatic checks. If stored settings differ,
review the scene and check that all its lights have power.

Open **Settings → Open diagnostics**. The bridge keeps the last 12 completed
Bluetooth connections in memory, including their duration and how they ended.
A restart clears this history. The current relay can stop advertising while
connected. Its last signal reading may be older than its latest mesh traffic.
Response times begin at the bridge. An MQTT publish time measures the local
publish call. Home Assistant may display the change later.

The bridge processes MQTT commands in arrival order. Adjacent adjustments
to one light or group can combine. An intervening light, group or scene
keeps the changes separate. During a short Bluetooth outage, only unsent
light and group commands can wait for reconnection, for up to 30 seconds
from receipt. Scene recalls never wait across a disconnect. If a queue
already holds 128 pending commands, a new command needing a separate slot
is refused. Check **MQTT queue full** and **Expired MQTT commands** when
diagnosing a busy automation.

For a scene, compare dispatch time with the first matching report and the gap
until all members report the requested brightness and white temperature. To
compare a group with its direct wall control, send the same brightness to the
same group from each and let the lights report between commands. Diagnostics
compares complete sets of readings for the same membership within one connection.
Radio reports cannot tell you exactly when each lamp visibly changed.

### Radio sends

**Settings → Bridge health** shows how many radio sends remain. The bridge
uses one number each time it prepares a mesh message, including a read request
or a send that fails. At zero, it stops sending. Neither restarting the Pi nor
restoring a backup replenishes this counter.

After an hour the bridge estimates daily use and time remaining from up to
24 hours of activity. A restart clears the usage sample. **Open diagnostics →
Radio sends** breaks down startup reads, routine reads, command feedback,
background checks and other traffic. Activity can vary substantially from day
to day. Home warns at 10% remaining or an estimated year left, and again at
1% or about 90 days. If warned, check for frequent automations and unnecessary
manual reads. Keep a current off-Pi backup and plan a supported migration
before reaching the limit. There is no automatic rollover.

Routine checks skip recent readings and check missing fields individually.
Commands still get a separate, prompt status check. A reading expires after
two minutes even if the next check gets no reply.

For an **experimental** shared status check on a test installation, set
`HALO_SHARED_STATUS_READS=true` in `.env` and recreate the bridge container.
This option defaults to off in both Compose setups. It requires startup
and periodic checks to be enabled. A field qualifies when at least four
lights need it and at least 75% answer the startup request. The bridge can
then ask once for that field across the mesh, at most once a minute, and
follow up with each light that missed it. Poor coverage, dropped packets or
a send failure turn off shared checks for the affected readings. A mesh
reconnect or inventory change clears the qualification until the next startup.
Diagnostics shows which fields qualify. Check performance with your controllers before
using this routinely. To return to individual polling, remove the option and
recreate the bridge container.

## Removing lights, controllers, groups and scenes

- **Lights and controllers:** open the item and choose **Advanced tools → Remove
  from mesh…**. Review the listed dependencies before confirming. Keep it powered
  and follow any controller wake instructions. The bridge sends one removal
  request, then checks automatically that the device is unpaired. It stays listed
  until removal is verified. If verification cannot finish, use **Settings →
  Operations**; the removal request is not repeated automatically.
- To remove a **group**, open it and choose **Remove group…**. Review the
  lights and affected wall controls. For up to 32 eligible members, **Remove
  lights and group** verifies each membership change before deleting the empty
  group. For larger groups remove some lights first. If verification stops,
  the group remains and earlier verified changes still apply. Review Operations
  before continuing. Lights stay paired and the group number remains reserved.
  Reassign affected wall controls under **Controllers**. Protected targets stay
  hidden. If removing an individual light would leave a controller without its
  target, reassign the controller or add another group member first.
- **Scenes:** open **Scenes → Edit / details → Remove scene…**. This clears the
  stored preset from its lights and verifies removal; the lights stay paired.
  **Forget scene…** only removes the bridge record and Home Assistant entry,
  leaves the preset in the lights, and reserves its slot. See the
  [scene guide](SCENES.md).

Removing an item from Home Assistant is separate: **Remove from Home Assistant**
only stops sharing it and does not unpair a device or erase its native settings.
Review your Home Assistant automations separately before removing their targets.

### Cloud-imported lights

Cloud import retains the mesh address and model, but older imports do not include
an original pairing UUID. For these lights, removal checks that the selected
address responds, records currently unpaired devices, then sends the unpair
command once. It looks for a newly unpaired light of the expected model.

The light remains listed until you confirm its physical reset in **Settings →
Operations**. The page offers confirmation only when one new matching candidate
is found, and checks it again before completing removal. If several candidates
are present, switch off unrelated unpaired lights and choose **Check what
happened** again. Keep the selected light powered on. This records your physical
confirmation plus observed unpaired status; it does not claim that the bridge
knew the bulb's UUID before removal. A reconnect or page refresh never repeats
the unpair command. This development workflow is ready for physical testing.

### Enable removal on an existing Compose installation

Updating keeps the saved removal setting. For installations created by earlier
builds, add this to the repository's local `.env` file, preserving any existing
settings:

```dotenv
HALO_REMOVAL=true
```

Then run `docker compose up -d --build` to recreate the bridge with the setting.
Use the same Compose file as before (include `-f compose.bluetooth.yaml` if that
is how you run bundled Bluetooth). This enables the reviewed removal controls;
it does not remove anything. `HALO_REMOVAL=false` disables device/controller
removal. Neither value changes group or scene removal, and neither bypasses
unfinished operations, dependency checks or verification.

## Containers and persistent storage

The bridge runs as UID/GID **65532**, with all Linux capabilities dropped, a read-only
root filesystem and host networking for its private LAN address. Neither stack
uses privileged mode, host PID access or the Docker socket.

The optional companion runs as root with only **NET_ADMIN** and **NET_RAW** added
back. BlueZ needs kernel Bluetooth access; host networking makes those permissions
significant even though no host filesystem is writable. It has its own private
D-Bus policy, no TCP bus listener or service activation, and allows only root and
the bridge UID to connect. A read-only host bus mount enables ownership checks;
read-only mounting a socket does not by itself restrict D-Bus methods.

| Volume | Contents | Preserve |
| --- | --- | --- |
| `halo-local-data` | Mesh identity, sequence history, journals, inventory, login and MQTT settings | Always; this is the operational installation |
| `halo-local-bluetooth-state` | BlueZ adapter cache/state (bundled mode) | Include in a stopped backup |
| `halo-local-bluetooth-bus` | Private socket, service lock and D-Bus machine ID | Managed by the companion; no mesh key or database |

BlueZ state is separate from HALO mesh pairing and transmit history. Copying or
removing BlueZ state cannot restore or migrate a mesh.

## Optional settings

Most installs need no settings beyond selecting the Compose file. If needed, add
the following to `.env`:

```dotenv
HALO_HOST=192.168.50.20
HALO_PORT=18089
HALO_ADAPTER=hci0
```

Use the Pi's actual private LAN IPv4 address. Automatic selection picks a private
address on a default-route interface, skipping common Docker/VPN interfaces. A
DHCP change is picked up on restart without changing mesh identity/history. Reserve
the Pi's DHCP address for predictable access. Both bundled services use the same
`HALO_ADAPTER`; only that adapter receives the supervisor's power-on request.

## Pairing capacity

**Add devices** shows the remaining pairing attempts before you start. The bridge retains up to 128 ordinary pairing attempts over the lifetime of a mesh, including retired attempts. Each retained attempt reserves its address and records what happened during programming. Removing a light preserves that history. If capacity is exhausted, keep the installation and its latest full backup for review.

## Stop, update and preserve state

For updates from the browser, enable the Pi updater once and open **Settings → Bridge updates**. See [Update from Settings](INSTALL.md#update-from-settings).

Follow the [update and rollback procedure](INSTALL.md#update) using the Compose selection you installed. The running bridge stays available while the replacement images build.

Before an update, download a full `.halobackup` from **Settings → Backup & restore**
and keep it off the Pi with its password stored separately. You can also
[schedule full backups](BACKUP.md#scheduled-backups) with optional encrypted
copies to storage mounted on the Pi. Check **Settings → Open diagnostics**
after restoring and review the schedule on the destination Pi.

Named volumes are retained. Never use `docker compose down -v` or delete volumes
to fix startup. Missing state or interrupted initialization is preserved and
startup refuses to generate a replacement. If preserving raw volumes for diagnosis,
stop both services first; a raw-volume archive is not a UI restore file.

To restore, use the reviewed **Backup & restore** workflow rather than copying an
older database over the active one. Current-Pi restore preserves the latest counter
and address history and refuses conflicting newer physical changes. Replacement
restore requires the old bridge and all copied instances to stay off, and explicitly
acknowledges that an older backup cannot establish later radio history. See the
[full backup guide](BACKUP.md) for recovery steps, retained pre-restore copies and
post-restore scene/controller reads.

### Switching between these two Compose options

This applies only to an installation already using the new setup's complete
`halo-local-data` volume. Stop the current stack **before** changing providers;
never run both bridges or daemons concurrently. Do not change the data volume name,
create a new mesh, re-pair lights or copy only part of the database.

Host to bundled (remove any conflicting `COMPOSE_FILE` entry first):

```sh
docker compose -f compose.yaml down
sudo systemctl mask --now bluetooth.service
docker compose -f compose.bluetooth.yaml up -d --build
```

Bundled to host, with BlueZ installed on the host:

```sh
docker compose -f compose.bluetooth.yaml down
sudo systemctl unmask bluetooth.service
sudo systemctl enable --now bluetooth
sudo bluetoothctl power on
docker compose -f compose.yaml up -d --build
```

Do not add `-v`. Align `.env` with the chosen file afterward. Host and bundled BlueZ
keep separate caches. After a provider change, verify adapter health, bridge
reconnection, MQTT and a light/group command. Keep the previous image for rollback.

An older installation using `serve CONFIG --allow-live` must retain its exact
configuration, state mounts and user permissions. These quick-start commands do
not migrate that deployment; upgrade through its existing deployment procedure.
`compose.live.yaml` remains an advanced manual example, not a quick-start overlay.

## Troubleshooting bundled Bluetooth

```sh
docker compose -f compose.bluetooth.yaml ps
docker compose -f compose.bluetooth.yaml logs --tail=100 bluetooth bridge
```

- **Host BlueZ is running:** stop/mask the host service on a dedicated Pi or use
  host mode. The companion never stops it for you. It checks again while running
  and shuts both child daemons down if a host owner appears or checks fail.
- **Cannot check host ownership:** confirm the host D-Bus service and `/run/dbus`
  exist. Do not remove the guard or substitute a permissive host policy.
- **Adapter not found:** check `HALO_ADAPTER`, host kernel drivers/firmware and
  Bluetooth initialization services. The container cannot supply kernel drivers.
- **Could not enable Bluetooth:** inspect host `rfkill list`. If soft-blocked,
  install the host `rfkill` utility if needed and run `sudo rfkill unblock bluetooth`.
  Hardware blocks or missing firmware require a host fix. The stack does not
  mount `/dev/rfkill` or load kernel modules.
- **A Bluetooth service exited:** the companion stops both of its services and
  exits so Docker can restart it. Before 0.5.0.dev57 it could instead stay running
  without Bluetooth on a Pi; update if you see that.
- **Unhealthy after a daemon restart:** after fixing the cause, use
  `docker compose -f compose.bluetooth.yaml restart bluetooth bridge`. Initial
  startup waits for health, but Compose does not automatically restart a dependent
  container for every runtime health change. A companion crash is restarted by
  Docker; recovery of an existing BLE connection still requires live acceptance.
- **Private bus permission denied:** the bundled policy allows bridge UID 65532.
  Do not override the bridge user or reuse a legacy user-1000 deployment here.

## Offline replay

```sh
docker compose -f compose.replay.yaml run --rm --build replay
```

This has no network, Bluetooth or home-service mounts. A plain image build/run
still defaults to offline replay. CI builds the optional Bluetooth target and tests
real private D-Bus with a fake adapter service inside a network-isolated container;
it never starts the live stack or connects to host Bluetooth.

Implementation references: [BlueZ daemon capabilities](https://github.com/bluez/bluez/blob/master/src/bluetooth.service.in),
[D-Bus custom buses and policies](https://dbus.freedesktop.org/doc/dbus-daemon.1.html),
and [Compose startup ordering](https://docs.docker.com/compose/how-tos/startup-order/).
