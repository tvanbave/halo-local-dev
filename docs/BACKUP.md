# Full bridge backup and restore

Use **Settings → Backup & restore** for regular backups and planned moves.
If the original Pi is available, start with [Transfer to a replacement Pi](#transfer-to-a-replacement-pi).
If it has failed, use your [newest saved backup](#restore-onto-a-replacement-pi).
Both paths have passed offline tests. A physical transfer still needs testing.

The intended result is the same paired lighting network on the restored bridge,
with its Home Assistant identifiers retained. Restore does not reset or re-pair
lights, and it does not send old group, scene or button programming requests.

## What a full backup contains

| Included | Kept elsewhere |
| --- | --- |
| Mesh credentials and paired-device identities | Raspberry Pi OS, installed packages and Docker images |
| Names, room labels, group memberships and scene records | The Pi's IP address, Ethernet/Wi-Fi settings and Bluetooth adapter selection |
| Controller assignment records and eligible saved HA event mappings | BlueZ adapter cache and operating-system Bluetooth state |
| MQTT settings and credentials, bridge identity, sharing choices and discovery identifiers | Home Assistant automations, dashboards and its own registry backup |
| Database records, radio counter, allocated/retired addresses and all operation receipts, including unfinished operations | Changes made after the backup was created |

The bridge checks each archive before download. If you select **Protect with a password**, save that password separately. You will need it to open the encrypted file. Backup and restore run locally.

The format supports a database up to **8 MiB** and portable settings up to
**128 KiB**. This limit keeps backup processing bounded on smaller Pis. Larger
installations are refused rather than exported incompletely.

## Trusted-LAN backups

On a fresh installation of dev78 or later, choose **Restore a backup** on the first screen. Select your file, review the inventory and confirm the restore. No `.env` change or bridge owner password is required. The page asks for a file password only when you select an encrypted backup.

In **Settings → Backup & restore**, **Download backup** saves a file that opens without a password. Select **Protect with a password** for an encrypted copy. Anyone who can reach a passwordless bridge on your LAN can download or restore a full backup. Anyone holding an unencrypted file can read its mesh and MQTT credentials.

Upgrades keep the installation’s previous access settings. To require owner authorization and encrypted downloads, set `HALO_TRUSTED_LAN_BACKUPS=false` in the installation’s `.env` and run `docker compose up -d` using your usual Compose file. To enable trusted-LAN backups on an older installation running dev77 or later, set it to `true` and recreate the container. A configured browser login still applies. The destination Pi controls access after a restore.

## Confirm backup access

If trusted-LAN backups are switched off and the bridge opens without a browser login, enter **this Pi’s bridge owner password** when the page asks. Get it in a terminal on that Pi, from the directory
where you start HALO Local:

```sh
docker compose exec bridge python -m avionmesh_pi login-info
```

Use the printed password in **This Pi’s bridge owner password**. With the
bundled Bluetooth stack, use your usual Compose file. If browser login is
enabled, signing in to the bridge already proves ownership. For a custom
token-authenticated service, use the destination service’s configured credential.

The separate **backup password** encrypts the file and is needed when you
restore it. Use a trusted connection when entering either password.

## Download a backup

1. Open **Settings → Backup & restore** on the running bridge.
2. Enter this Pi’s owner password if prompted. For the backup file, if password protection is selected or required, enter and confirm a separate password of **12–256 characters**.
3. Choose **Download backup**. Wait for the backup file to finish downloading.
4. Keep the `.halobackup` file on another computer or storage device, together with
   a separately stored record of its password.

Wait for active pairing or programming to finish. If the bridge reports that it
is busy, let that work complete before starting another download. Downloading a
backup does not change the lights or their native assignments.

A backup left only on the same SD card cannot help if that card fails. Download
a copy to another device or enable the encrypted second copy described below.

Starting with dev109, the bridge reopens each new full backup and rehearses
the replacement database rebuild on a temporary copy. This applies to manual,
scheduled, pre-update and transfer files, with or without a password where
allowed. The rebuilt database must also fit the 8 MiB limit. If the check
fails, the bridge keeps earlier copies, leaves the backup reminder unchanged
and stops any pending Settings update before restart. Review the reported
problem on the original Pi. Keep your last good file.

Existing files do not gain this check retroactively. Run a restore preview to
check an older file. The destination still checks its own installation before
applying a backup. A successful file check cannot establish that another Pi
has stopped transmitting or that lights respond.

## Before updating the bridge

Starting with dev108, **Settings → Bridge updates** automatically makes a
full backup once the new image is ready, immediately before restarting.
This works with scheduled backups off. The update stops if the bridge cannot
save and verify the copy. Check storage and permissions before trying again.
Finish any backup or restore review first. Manual updates from a terminal
or upgrades from earlier versions still require a manual backup.

The three most recent pre-update copies stay on this Pi. They rotate
independently of scheduled files. Each local file is encrypted. The Pi stores
the private passwords beside the archive folder, so protect the entire data
volume. The folder is `pre-update-backups` and its private catalogue is
`pre-update-backups.json`. Neither transfers to a replacement Pi.

To download a saved copy, open **Settings → Backup & restore** and choose
**What to download**. Select **Current installation** for a fresh backup
or select the date and version before a specific update. Follow the same
password and download steps as above. Use the downloaded file for a reviewed
restore. A pre-update copy cannot include later changes. A software rollback
does not automatically apply any backup.

Bridge health and backup settings show a reminder if the Pi has no record
of a manual or scheduled backup in the last 30 days. A pre-update copy alone
does not clear the reminder. The bridge cannot check whether a downloaded
file still exists. Keep a current copy somewhere off this Pi.

## Scheduled backups

Schedules start **off**. On the running bridge, open **Settings → Backup & restore
→ Scheduled backups → Edit schedule**.

1. Enable **Make automatic full backups** and choose every day or a weekday.
   The time stays fixed in UTC. The form shows today’s local equivalent and
   the saved schedule displays the next run in your browser’s time zone.
2. Choose 1–30 copies to keep. The default is seven on each destination.
   Choose encryption and supply a separate password of 12–256 characters.
   A local copy can be passwordless only where trusted-LAN backups are enabled.
3. Choose **Save schedule**. **Back up now using saved schedule** checks your
   setup immediately. Refresh backup status to see the latest result.
4. Select a file in **Copies on this Pi** and choose **Download selected copy**.
   Use that file with **Review backup** to check the contents before you need it.
   Reviewing alone does not restore anything.

The scheduler checks for due work every 30 seconds and waits for the bridge
to be idle. After downtime it makes one catch-up backup. It verifies each new
archive before rotating older scheduled files on that destination. Other files
and manual downloads are outside rotation. Storage errors appear in backup
status. Correct the problem and run the saved schedule again, or wait until
the next scheduled time.

The password for unattended encryption is stored in the Pi’s private
`backup-schedule.json` file in the original state directory. Protect the Pi and
its data volume. The web interface never returns this password. Leave both
password fields blank when editing an encrypted schedule to keep the existing
password. Disabling the schedule removes the saved password and keeps existing
files. Keep your own record of each password somewhere separate.

The schedule, its password and its catalogue stay on this Pi across restarts
and in-place restores. They are excluded from portable archives. Set up a new
schedule after restoring to a replacement Pi.

### Optional second copy on network storage

The bridge writes to a mounted directory on the Pi. Raspberry Pi OS handles
the share login. Keep the share credentials on the host. Off-Pi copies require
encryption.

1. Mount your share on the Pi and dedicate an existing writable directory to
   this bridge, for example `/mnt/halo-backups`. Verify the share is mounted
   before proceeding. The container writes as UID and GID 65532. Grant this
   identity permission to create, read, rename and remove its files.
2. Mark the directory once so the bridge can detect a missing mount. For a
   share mounted directly at this example path, run on the Pi as a user with
   write access.

   ```sh
   mountpoint -q /mnt/halo-backups &&
     printf '%s\n' 'HALO Local' > /mnt/halo-backups/.halo-local-backups
   ```

3. In the bridge installation’s `.env`, set `HALO_BACKUP_MOUNT=/mnt/halo-backups`.
   Recreate the bridge using `docker compose up -d --no-build --pull never bridge`
   or `docker compose -f compose.bluetooth.yaml up -d --no-build --pull never bridge`
   with the bundled Bluetooth stack. Use a current checkout and installed image.
4. Enable **Also save an encrypted copy to a mounted folder**. Set the backup
   password, save, then run once. Verify the new file on the share and review
   it from a second computer. Configure the host to mount the share before
   starting Docker.

The bridge saves a local archive first. If it cannot verify a network copy, it
keeps the local file and reports a warning. Check the mount and marker, recreate
the bridge after remounting if necessary, and run the schedule to produce a
new pair of copies. Previously missed files are not automatically copied.
A timed-out write might still reach the share. Files left outside the catalogue
by a power interruption or a timed-out copy are preserved for manual review.
Offline tests use a temporary folder to simulate the share. Test your own mount
before relying on it.

## Transfer to a replacement Pi

For a planned move, use a working source bridge running dev108 or later. Allow
for a break in bridge control, MQTT and automations that depend on this Pi.
Native wall controls programmed directly to lighting groups can still operate.

1. Prepare the replacement Pi with the same or a compatible newer build.
   Leave it on the first-run screen. Keep a separate full backup off the old Pi.
2. On the old Pi, finish active changes and review pending operations. Open
   **Settings → Backup & restore → Transfer to a replacement Pi**. Read the
   warning, tick the confirmation and choose **Pause bridge for transfer** once.
3. Wait for **Bridge paused for transfer**. Bluetooth and MQTT have stopped.
   If the page disconnects, reload the old Pi’s home page to check its status.
   The pause survives a reboot.
4. Choose **Download final backup** and check that the `.halobackup` file is
   saved on another device. Password protection is selected by default. Keep the
   password separately. Trusted-LAN installations can opt out of encryption.
   The bridge checks the file before sending it. If the download is lost, you
   can download another copy while paused.
5. Shut down the old Pi and leave it off. Follow the replacement restore steps
   below using the final file. After checking the replacement, set up any backup
   schedule and network folder again.

**Cancelling a move** is only safe if you have never restored the transfer on
another Pi and have discarded every transfer copy. On the paused page, open
**Cancel transfer and resume this Pi** and confirm both conditions. The old Pi
cannot see whether another Pi used a file. Once you restore the transfer, keep
the old installation stopped, even if the replacement needs troubleshooting.

## Restore onto a replacement Pi

1. Install HALO Local on the replacement using the [installation guide](INSTALL.md).
   Use the backup’s version or a compatible newer build. Leave first-run setup unconfigured.
   Do not create a new mesh or import a cloud network first.
2. Stop the original bridge and leave it off. Any other bridge using a copy of its
   saved installation must also remain off. Restore does not remotely stop them.
3. Open the replacement Pi’s page and choose **Restore a backup**. Enter this Pi’s
   owner password if asked, select the `.halobackup` file, enter the file’s
   password if prompted and choose **Review backup**.
4. Check the bridge identity, backup date/version, device, group and scene counts,
   and any warnings or operations needing review.
5. Confirm the old bridge is stopped, that this is the backup to restore, and that
   changes made after the backup are not included. Choose **Restore reviewed backup**
   once.
6. Wait for the bridge to start, then choose **Reload bridge**. If the response is
   lost, reload and inspect the setup; do not submit the restore again blindly.

The destination keeps its current IP/port, adapter and access mode. An explicit
`HALO_REMOVAL` setting applies to the running installation after restore and on
subsequent restarts.
Mesh identity, node identity and MQTT settings come from the backup. This preserves
Home Assistant discovery identifiers rather than intentionally creating a second
set of entities. The broker must still be reachable from the replacement Pi.

### What an older backup can establish

A backup records the installation at one moment. If the old Pi kept running,
the file cannot tell the replacement about later devices, programming operations
or radio transmissions. Devices added after the backup will not appear in it.
An old database counter alone does not prove what happened later.

Replacement restore records an explicitly confirmed **backup-compatible restore**.
It preserves the saved history and never labels the existing network as new, but
it does not claim to verify all later radio history or that every previous writer
is stopped. This limitation is shown before restore. Use the newest available
backup and keep the original bridge and all copied instances off.

A final transfer captures the old Pi after it has stopped sending commands.
Other copies still have to be kept offline. A regular backup taken while a Pi
is running may predate later commands.

## Restore on the current Pi

Use **Settings → Backup & restore → Review backup**. The page checks the backup
against the current installation before offering **Restore reviewed backup**.
The bridge stops its own workers and restarts through the restore workflow; there
is no need to reset the lights.

This path preserves the latest known radio counter, allocated and retired
addresses, and operational history. It can restore earlier names, room labels,
sharing choices and compatible settings, but it refuses a backup if known physical
device, group-membership, scene-preset or programming/recovery history has diverged.
Use a current backup if the review reports newer physical changes. An older file
must not erase knowledge of devices or uncertain operations.

Before switching installations, the bridge retains its private previous
installation and creates an encrypted **`before-restore.halobackup`** recovery copy
in its data volume. When restoring an encrypted backup, this file uses the same password. When restoring an unencrypted backup, the Pi generates a password for the recovery copy and saves it beside that copy in the private file `before-restore.password`. These
copies are preserved for recovery review; they are not automatically started or
used for rollback. Do not manually restart a retained installation alongside the
restored bridge.

## Checks after restore

- Wait for Bluetooth and MQTT, if configured, to reconnect. Light readings start
  afresh rather than displaying old observations as current.
- Check that the expected lights, rooms, groups, scenes and controllers are listed.
- Try one light and one group, then check the existing Home Assistant entities.
- Restore clears scene verification. Leave the lights powered and check
  **Settings → Bridge health** while the bridge [reads eligible scenes](SCENES.md#automatic-checks-of-saved-scenes).
  If a scene still needs review, open **Scenes → Edit / details** and choose
  **Verify saved settings** once all its lights are available.
- The bridge retries missing wired keypad assignments while idle. Battery
  controllers may need their wake prompts. Saved HA event mappings still
  have to pass the usual checks.
- Review retained unfinished operations in **Settings → Operations**. Restore
  never automatically repeats a possibly sent programming request.

If verification fails, preserve the original files and the restore report. Do
not delete the data volume, reset counters or clear operation records to force a
restart. A failed application update should normally roll back compatible software
while preserving current state, rather than replace the database with an older copy.

## Other exports are different

**Device list backup** in Settings exports names and inventory metadata without
mesh keys or credentials. It cannot replace a full `.halobackup` file or migrate
a working lighting network by itself.

The older `state-backup`, `state-inspect` and `state-recovery-plan` command-line
tools work with private database-only snapshots. Those files do not include the
separately stored installation credentials/settings and are not accepted as full
UI backups. Their conservative offline comparison behaviour is unchanged.

Raw Docker-volume archives remain useful for preserving files during an incident,
but they are not interchangeable with the reviewed UI restore format. Never start
two bridge instances from copied volumes.
