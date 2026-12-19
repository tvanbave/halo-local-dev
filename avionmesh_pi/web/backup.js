"use strict";
/* The same reviewed restore flow serves Settings and an empty replacement Pi.
   Passwords and uploaded bytes are never kept in storage or a retained draft. */
window.BridgeBackup = (() => {
  const MAX_UPLOAD_BYTES = 8 * 1024 * 1024 + 128 * 1024 + 128;
  const MAX_REQUEST_BYTES = Math.ceil(MAX_UPLOAD_BYTES / 3) * 4 + 16384;
  let panel = null, options = {}, status = null, loading = false, busy = false, attempted = false;
  let preview = null, expires = 0, expiryTimer = null, loadAttempted = false, finished = false;
  let selectedPlainFile = null, inspectingFile = false;
  const field = id => panel?.querySelector('#' + id);
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const message = text => { if (field('backupResult')) field('backupResult').textContent = text; };
  const clearArchiveInputs = () => { selectedPlainFile = null; inspectingFile = false; for (const id of ['backupPassword','backupPasswordConfirm','restorePassword','restoreFile']) if (field(id)) field(id).value = ''; };
  function clearOwner() { if (field('backupOwnerPassword')) field('backupOwnerPassword').value = ''; }
  function clearSchedulePassword() {
    if (!field('schedulePassword')) return;
    field('schedulePassword').value = field('scheduleConfirm').value = '';
    field('scheduleConfirm').setCustomValidity('');
  }
  function clearSecrets() {
    clearArchiveInputs(); clearSchedulePassword(); clearOwner();
    if (field('transferConsent')) {
      field('transferConsent').checked = false;
      field('transferStart').disabled = true;
    }
  }
  function ownerReady() {
    return !status?.owner_password_required || field('backupOwnerPassword').reportValidity();
  }
  const summaryRows = value => {
    const s = value || {}, count = key => Number.isInteger(s[key]) && s[key] >= 0 ? s[key] : '—';
    const date = typeof s.created_at === 'string' && Number.isFinite(Date.parse(s.created_at)) ? new Date(s.created_at).toLocaleString() : 'Not supplied';
    return `<dl class="backup-summary"><dt>Bridge</dt><dd>${escape(s.name || s.node || 'HALO Local')}</dd><dt>Created</dt><dd>${escape(date)}</dd><dt>Version</dt><dd>${escape(s.version || 'Unknown')}</dd><dt>Devices</dt><dd>${count('devices')}${Number.isInteger(s.controllers) ? ` (${s.controllers} controller${s.controllers === 1 ? '' : 's'})` : ''}</dd><dt>Groups</dt><dd>${count('groups')}</dd><dt>Scenes</dt><dd>${count('scenes')}</dd>${Number.isInteger(s.rooms) ? `<dt>Rooms</dt><dd>${count('rooms')}</dd>` : ''}${Number.isInteger(s.pending_operations) ? `<dt>Operations needing review</dt><dd>${count('pending_operations')}</dd>` : ''}</dl>`;
  };
  async function request(path, data) {
    const init = data === undefined ? {cache:'no-store'} : {method:'POST',cache:'no-store',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)};
    if (data !== undefined && status?.owner_password_required) {
      const bytes = new TextEncoder().encode('halo:' + field('backupOwnerPassword').value);
      init.headers.Authorization = 'Basic ' + btoa(String.fromCharCode(...bytes));
    }
    const response = await fetch(path, init);
    const result = await response.json().catch(() => ({}));
    if (!response.ok) { const error = new Error(result.message || 'The bridge could not confirm this request.'); error.status = response.status; error.code = result.error; throw error; }
    return result;
  }
  const knownFailures = new Set('invalid_backup invalid_backup_database invalid_backup_password invalid_backup_settings invalid_password_or_backup unsupported_backup_format different_installation different_mesh different_bridge invalid_admission invalid_backup_identity invalid_backup_time invalid_database invalid_inventory invalid_reservations invalid_restore_history invalid_rooms invalid_scenes invalid_state operation_history_changed physical_inventory_changed retired_device_in_inventory retired_transmitter sequence_exhausted superseded_installation unsupported_admission invalid_installation preview_expired confirmation_required setup_incomplete_preserved'.split(' '));
  function failure(error, fallback) {
    if (error?.code === 'backup_owner_required') return 'The bridge owner password was not accepted. Use the password for this Pi.';
    if (error?.status === 401 || error?.status === 403) return 'Access was refused. Open the bridge at its usual address and reload.';
    if ((/^(backup_|restore_|installation_backup_)/.test(error?.code || '') || knownFailures.has(error?.code)) && typeof error.message === 'string') return error.message;
    if (error?.status === 413) return 'That backup is too large for this bridge. Nothing was restored.';
    if (error?.status === 409) return 'The bridge or backup review changed. Reload and review the backup again before restoring.';
    if (error?.status === 400) return 'The backup or password was not accepted. Check both and try the preview again. Nothing was restored.';
    return fallback;
  }
  function build() {
    const element = document.createElement('section'); element.className = 'card backup-panel'; element.setAttribute('aria-label', options.setup ? 'Restore a backup' : 'Backup and restore');
    element.innerHTML = `${options.setup ? '<h2>Restore a HALO Local backup</h2>' : ''}
      <p>Keep your paired lights, names, rooms, groups, scenes, controller records and Home Assistant sharing. A full backup also includes your mesh and MQTT credentials, which are needed to control your lights and connect to your broker.</p>
      <p class="hint">Home Assistant automations need a separate Home Assistant backup. Changes made after this backup are not included.</p>
      <p id="backupAvailability" role="status">Checking backup support…</p>
      <p id="backupReminder" role="status" hidden></p>
      <p class="hint" id="trustedBackupNotice" hidden>Trusted-LAN backups are enabled on this Pi. Anyone with bridge access can download and restore full backups.</p>
      <div class="field" id="backupOwnerField" hidden>
        <label for="backupOwnerPassword">This Pi’s bridge owner password</label>
        <input class="inp" id="backupOwnerPassword" type="password" maxlength="4096" autocomplete="off" aria-describedby="backupOwnerHelp">
        <p class="hint" id="backupOwnerHelp">From the HALO Local installation directory on this Pi, run <code>docker compose exec bridge python -m avionmesh_pi login-info</code> for the owner password. Custom installations use the configured API credential.</p>
      </div>
      ${!options.setup ? `<form id="backupCreateForm" autocomplete="off"><fieldset id="backupCreateFields" disabled>
        <h4>Download a full backup</h4><p class="hint">Save the file somewhere other than this Pi.</p>
        <p id="updateBackupError" role="alert" hidden></p>
        <div class="field" id="updateBackupSource" hidden>
          <label for="backupSource">What to download</label>
          <select class="inp" id="backupSource"></select>
          <p class="hint">Settings keeps the last three pre-update backups on this Pi. Choose a saved version to download it with the protection selected below. Older files exclude later changes.</p>
        </div>
        <label id="backupProtectChoice" hidden><input type="checkbox" id="backupProtect"> Protect with a password</label>
        <p class="hint" id="plainBackupHint" hidden>Anyone with this file can read your lighting and MQTT credentials. Store it somewhere private.</p>
        <div class="field"><label for="backupPassword">New backup password</label><input class="inp" id="backupPassword" type="password" required minlength="12" maxlength="256" autocomplete="new-password" aria-describedby="backupPasswordHint"></div>
        <div class="field"><label for="backupPasswordConfirm">Confirm backup password</label><input class="inp" id="backupPasswordConfirm" type="password" required minlength="12" maxlength="256" autocomplete="new-password"></div>
        <p class="hint" id="backupPasswordHint">Use at least 12 characters. The file includes credentials needed to control your lights.</p>
        <button class="btn primary" id="backupCreate" type="submit">Download backup</button>
      </fieldset></form>` : ''}
      ${!options.setup ? `<form id="scheduleForm" autocomplete="off" hidden><fieldset id="scheduleFields" disabled>
        <h4>Scheduled backups</h4>
        <p id="scheduleSummary" class="hint"></p>
        <p id="scheduleError" role="alert" hidden></p>
        <details id="scheduleEditor"><summary>Edit schedule</summary>
          <label class="backup-check"><input type="checkbox" id="scheduleEnabled"><span>Make automatic full backups</span></label>
          <div id="scheduleOptions">
            <div class="field"><label for="scheduleDay">Frequency</label>
              <select id="scheduleDay" class="inp"><option value="-1">Every day</option>
                ${['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'].map((name, i) => `<option value="${i}">Every ${name}</option>`).join('')}</select></div>
            <div class="field"><label for="scheduleTime">Backup time (UTC)</label><input type="time" id="scheduleTime" class="inp" required>
              <p class="hint" id="scheduleLocalTime"></p></div>
            <div class="field"><label for="scheduleKeep">Copies to keep on each destination (1–30)</label>
              <input type="number" id="scheduleKeep" class="inp" min="1" max="30" step="1" inputmode="numeric" required></div>
            <p class="hint">Older scheduled copies rotate after a successful save. Downloaded files stay untouched. Copies on this Pi alone cannot protect against a failed SD card.</p>
            <label class="backup-check"><input type="checkbox" id="scheduleMirror"><span>Also save an encrypted copy to a mounted folder</span></label>
            <p id="scheduleNetworkHelp" class="hint">Set up the share on your Pi first using the backup guide. The bridge needs HALO_BACKUP_MOUNT and a marked folder. A missing share leaves a local backup and a warning.</p>
            <label class="backup-check" id="scheduleProtectChoice"><input type="checkbox" id="scheduleProtect"><span>Encrypt scheduled backups</span></label>
            <p class="hint" id="schedulePlain">Anyone with this file can read your lighting and MQTT credentials.</p>
            <div id="scheduleSecrets">
              <p class="hint">Use 12–256 characters. This Pi stores the password privately to run unattended. Keep your own separate copy for recovery.</p>
              <p class="hint" id="scheduleReuse">Leave both fields empty to keep the saved password. A change applies to future copies only.</p>
              <div class="field"><label for="schedulePassword">Schedule password</label><input type="password" class="inp" id="schedulePassword" minlength="12" maxlength="256" autocomplete="new-password"></div>
              <div class="field"><label for="scheduleConfirm">Confirm schedule password</label><input type="password" class="inp" id="scheduleConfirm" minlength="12" maxlength="256" autocomplete="new-password"></div>
            </div>
          </div>
          <p id="scheduleStop" class="hint">Disabling the schedule removes its saved password and leaves existing files in place.</p>
          <button type="submit" class="btn primary">Save schedule</button>
        </details>
        <button type="button" class="btn" id="scheduleRun">Back up now using saved schedule</button>
        <div id="scheduleFiles" class="field">
          <label for="scheduleFile">Copies on this Pi</label><select id="scheduleFile" class="inp"></select>
          <button type="button" class="btn" id="scheduleDownload">Download selected copy</button>
          <p class="hint">To restore, download a copy and choose it below.</p>
        </div>
        <p id="scheduleResult" role="status"></p>
      </fieldset></form>` : ''}
      <form id="backupRestoreForm" autocomplete="off"><fieldset id="backupRestoreFields" disabled>
        ${!options.setup ? '<h4>Restore a backup</h4>' : ''}
        <p>Choose a full HALO Local backup to review before restoring. A device-list export is not a full backup.</p>
        <div class="field"><label for="restoreFile">Backup file</label><input class="inp" id="restoreFile" type="file" accept=".halobackup,.avionbackup,application/octet-stream" required aria-describedby="backupFileHint"></div>
        <p class="hint" id="backupFileHint">Choose the full backup file downloaded from Backup & restore.</p>
        <div class="field"><label for="restorePassword">Backup password</label><input class="inp" id="restorePassword" type="password" required minlength="12" maxlength="256" autocomplete="off"></div>
        <button class="btn" id="backupPreview" type="submit">Review backup</button>
      </fieldset></form>
      <div id="backupReview"></div><p id="backupResult" role="status" aria-live="polite"></p>
      <button class="btn sm" id="backupRefresh" type="button">Refresh backup status</button>
      <button class="btn" id="backupReload" type="button" hidden>Reload bridge</button>
      ${!options.setup ? '<div id="transferPanel" hidden></div>' : ''}`;
    return element;
  }
  function controls() {
    if (!panel) return;
    const blocked = busy || loading || finished || !!options.isBlocked?.();
    const ownerRequired = status?.owner_password_required === true;
    field('backupOwnerField').hidden = !ownerRequired;
    field('backupOwnerPassword').required = ownerRequired;
    field('backupOwnerPassword').disabled = blocked || !ownerRequired;
    const trusted = status?.trusted_lan_backups === true;
    field('trustedBackupNotice').hidden = !trusted;
    if (field('backupProtectChoice')) {
      field('backupProtectChoice').hidden = !trusted;
      const protect = !trusted || field('backupProtect').checked;
      for (const id of ['backupPassword','backupPasswordConfirm']) {
        const input = field(id);
        input.disabled = !protect;
        input.parentElement.hidden = !protect;
      }
      field('backupPasswordHint').hidden = !protect;
      field('plainBackupHint').hidden = protect;
    }
    const file = field('restoreFile').files?.[0];
    const needsPassword = !!file && !inspectingFile && selectedPlainFile !== file;
    field('restorePassword').disabled = !needsPassword;
    field('restorePassword').parentElement.hidden = !needsPassword;
    field('backupPreview').disabled = inspectingFile;
    if (field('backupCreateFields')) field('backupCreateFields').disabled = blocked || status?.enabled === false || !status?.backup_supported;
    field('backupRestoreFields').disabled = blocked || status?.enabled === false || !status?.restore_supported || attempted;
    field('backupRefresh').disabled = busy || loading || finished;
    if (field('scheduleFields')) field('scheduleFields').disabled =
      blocked || !status?.schedule || status?.schedule?.unavailable || status?.schedule?.running || attempted;
    const apply = field('backupApply');
    if (apply) apply.disabled = blocked || attempted || !preview?.can_restore || Date.now() >= expires ||
      !field('backupConfirmReplace')?.checked || !field('backupConfirmHistory')?.checked ||
      preview.mode === 'replacement' && !field('backupConfirmStopped')?.checked;
    if (field('backupDismiss')) field('backupDismiss').disabled = busy || finished;
  }
  function setBusy(value) { busy = value; options.onBusy?.(value); controls(); }
  async function load() {
    if (loading || busy || finished) return;
    loading = true; controls();
    try {
      status = await request('/api/backup/status');
      field('backupReminder').hidden = !status.backup_reminder;
      field('backupReminder').textContent = status.backup_reminder || '';
      if (field('backupSource')) {
        const updates = status.schedule?.pre_update;
        field('updateBackupError').hidden = !updates?.error;
        field('updateBackupError').textContent = updates?.error || '';
        field('updateBackupSource').hidden = !updates?.files?.length;
        field('backupSource').replaceChildren(new Option('Current installation', ''),
          ...(updates?.files || []).map(row => new Option('Before ' + row.target + ' · ' +
            new Date(row.created_at).toLocaleString() + ' · ' + row.version, row.id)));
        if (field('transferPanel')) window.HaloTransfer?.mount(field('transferPanel'), request, status,
          {setBusy, clearOwner, ownerReady, download, failure, isBlocked:()=>busy || loading || finished || options.isBlocked?.()});
      }
      field('backupAvailability').textContent = status.enabled === false ? status.reason || 'Full backup and restore is unavailable on this installation.' :
        options.setup ? 'Restore here to use your existing paired lights on this Pi.' :
        status.last_backup?.created_at ? 'Last manual backup created ' + new Date(status.last_backup.created_at).toLocaleString() + '. Keep a copy off this Pi.' : 'No manual backup has been created yet.';
    } catch (error) { status = null; field('backupAvailability').textContent = failure(error,'Could not load backup support. Refresh backup status to try again.'); }
    finally { loading = false; drawSchedule(); controls(); }
  }
  function dropPreview() {
    clearTimeout(expiryTimer); expiryTimer = null; preview = null; expires = 0;
    if (field('backupReview')) field('backupReview').replaceChildren();
  }
  function discardPreview(explicit = false) {
    // Only discard this browser's own review. Another tab may have a newer one.
    const old = preview;
    const release = !options.setup && old?.can_restore && !attempted && Date.now() < expires;
    dropPreview();
    if (!release) return;
    const failed = () => {
      if (explicit && !preview && !busy) message('Review closed here. The bridge did not confirm dismissal. Reviews expire after 10 minutes.');
    };
    request('/api/backup/discard', {preview_id:old.preview_id,revision:old.revision})
      .then(result=>{ if (!result.discarded) failed(); }).catch(failed);
  }
  function review(value) {
    if (!value || !['replacement','same_bridge'].includes(value.mode) || typeof value.can_restore !== 'boolean' ||
        value.can_restore && (typeof value.preview_id !== 'string' || !value.preview_id || typeof value.revision !== 'string' || !Number.isFinite(value.expires_in) || value.expires_in <= 0)) throw new Error('Invalid backup review');
    preview = value; expires = Date.now() + Math.max(0,value.expires_in || 0) * 1000;
    const blockers = Array.isArray(value.blockers) ? value.blockers : [], warnings = Array.isArray(value.warnings) ? value.warnings : [];
    const label = item => typeof item === 'string' ? item : item?.message || item?.reason || 'Review required.';
    field('backupReview').innerHTML = `<div class="backup-review"><h4>Review this backup</h4>${summaryRows(value.summary)}
      <p>${value.mode === 'replacement' ? 'This Pi will take over the backed-up bridge. Your lights stay paired.' : 'This bridge will stop and restart with the reviewed backup. Your lights stay paired.'}</p>
      ${warnings.length ? `<ul class="backup-notices">${warnings.map(item=>`<li>${escape(label(item))}</li>`).join('')}</ul>` : ''}
      ${blockers.length ? `<p><strong>Restore is unavailable:</strong></p><ul class="backup-notices">${blockers.map(item=>`<li>${escape(label(item))}</li>`).join('')}</ul>` : ''}
      <p class="hint">Restoring does not reset lights or reprogram groups, scenes or buttons. Light readings refresh after restart. Some controller or scene records may need a new read. Unfinished operations remain available for review.</p>
      ${value.can_restore ? `${value.mode === 'replacement' ? '<label class="backup-check"><input id="backupConfirmStopped" type="checkbox"> <span>The old bridge is stopped and will stay off.</span></label>' : ''}
      <label class="backup-check"><input id="backupConfirmReplace" type="checkbox"> <span>${value.mode === 'replacement' ? 'Restore this backup onto this Pi and start the restored bridge.' : 'Replace this bridge’s saved setup with this reviewed backup and restart it.'}</span></label>
      <label class="backup-check"><input id="backupConfirmHistory" type="checkbox"> <span>Changes made after this backup are not included. Restoring an older backup cannot verify later radio history.</span></label>
      <p class="hint">Home Assistant identifiers are preserved. Home Assistant automations are not included in this file.</p>
      <button class="btn primary" id="backupApply" type="button" disabled>Restore reviewed backup</button>` : ''}
      <button class="btn" id="backupDismiss" type="button">Discard review</button></div>`;
    for (const id of ['backupConfirmStopped','backupConfirmReplace','backupConfirmHistory']) if (field(id)) field(id).onchange = controls;
    if (field('backupApply')) field('backupApply').onclick = apply;
    field('backupDismiss').onclick = () => { discardPreview(true); clearSecrets(); attempted = false; message('Backup review discarded. Nothing was restored.'); controls(); };
    if (value.can_restore) expiryTimer = setTimeout(() => { clearOwner(); message('This backup review expired. Choose the file and review it again. Nothing was restored.'); controls(); }, Math.min(2147483647,Math.max(0,expires-Date.now())+20));
    controls();
  }
  function fileBytes(file) {
    return new Promise((resolve,reject) => {
      const reader = new FileReader(); reader.onerror = () => reject(new Error('Could not read the selected file.'));
      reader.onload = () => resolve(String(reader.result).split(',')[1] || ''); reader.readAsDataURL(file);
    });
  }
  function download(result) {
    if (typeof result.archive !== 'string' || !result.archive || result.archive.length >= MAX_REQUEST_BYTES) throw new Error('Missing backup file');
    const decoded = atob(result.archive), chunks = [];
    for (let start=0;start<decoded.length;start+=65536) { const part=decoded.slice(start,start+65536), bytes=new Uint8Array(part.length);for(let i=0;i<part.length;i++)bytes[i]=part.charCodeAt(i);chunks.push(bytes); }
    const url = URL.createObjectURL(new Blob(chunks,{type:'application/octet-stream'})), link = document.createElement('a');
    const name = typeof result.filename === 'string' ? result.filename.split(/[\\/]/).pop().replace(/[\x00-\x1f\x7f]/g,'').slice(0,128) : '';
    link.href = url; link.download = name || 'halo-local-' + new Date().toISOString().slice(0,10) + '.halobackup'; document.body.append(link); link.click(); link.remove(); setTimeout(()=>URL.revokeObjectURL(url),60000);
  }
  function scheduleOptions() {
    const schedule = status?.schedule;
    if (!field('scheduleForm') || !schedule) return;
    const enabled = field('scheduleEnabled').checked;
    const mirror = field('scheduleMirror').checked;
    const required = !status.trusted_lan_backups || mirror;
    const encrypt = enabled && (required || field('scheduleProtect').checked);
    field('scheduleOptions').hidden = !enabled;
    field('scheduleStop').hidden = enabled || !schedule.enabled;
    field('scheduleProtectChoice').hidden = required;
    field('scheduleNetworkHelp').hidden = !mirror;
    field('scheduleSecrets').hidden = !encrypt;
    field('schedulePlain').hidden = encrypt;
    field('scheduleReuse').hidden = !schedule.encrypted;
    for (const id of ['scheduleTime','scheduleKeep']) field(id).disabled = !enabled;
    if (!encrypt) clearSchedulePassword();
    for (const id of ['schedulePassword','scheduleConfirm']) {
      field(id).required = encrypt && !schedule.encrypted;
      field(id).disabled = !encrypt;
    }
    const time = field('scheduleTime').value;
    const local = new Date();
    if (time) local.setUTCHours(...time.split(':').map(Number), 0, 0);
    field('scheduleLocalTime').textContent = time ? 'Today that is ' + local.toLocaleTimeString([], {hour:'numeric',minute:'2-digit',timeZoneName:'short'}) + ' here. UTC stays fixed through daylight saving changes.' : '';
  }
  function drawSchedule() {
    const form = field('scheduleForm');
    if (!form) return;
    const schedule = status?.schedule;
    form.hidden = !schedule;
    if (!schedule) return;
    const latest = schedule.files[0];
    field('scheduleSummary').textContent = [
      schedule.running ? 'Backup in progress. Refresh backup status to check again.' :
        schedule.enabled ? 'Next backup ' + new Date(schedule.next_run).toLocaleString() + '.' : 'Scheduled backups are off.',
      schedule.enabled ? (schedule.mirror ? 'Pi and mounted folder.' : 'On this Pi only.') : '',
      latest ? 'Last saved ' + new Date(latest.created_at).toLocaleString() + '.' : ''
    ].filter(Boolean).join(' ');
    field('scheduleError').hidden = !schedule.error;
    field('scheduleError').textContent = schedule.error || '';
    field('scheduleEnabled').checked = schedule.enabled;
    field('scheduleDay').value = String(schedule.day);
    field('scheduleTime').value = schedule.time;
    field('scheduleKeep').value = schedule.keep;
    field('scheduleMirror').checked = schedule.mirror;
    field('scheduleProtect').checked = schedule.encrypted;
    field('scheduleRun').hidden = !schedule.enabled;
    field('scheduleFile').replaceChildren(...schedule.files.map(row =>
      new Option([new Date(row.created_at).toLocaleString(), row.encrypted ? 'Encrypted' : 'No password', row.copied ? 'Copied' : ''].filter(Boolean).join(' · '), row.id)));
    field('scheduleFiles').hidden = !latest;
    field('scheduleResult').textContent = '';
    scheduleOptions();
  }
  async function scheduleAction(action) {
    const schedule = status?.schedule;
    if (!schedule || schedule.unavailable || busy || loading || finished || options.isBlocked?.() || !ownerReady()) return;
    const message = text => field('scheduleResult').textContent = text;
    let data = {revision:schedule.revision};
    if (action === 'schedule') {
      const password = field('schedulePassword'), confirm = field('scheduleConfirm');
      confirm.setCustomValidity(confirm.value === password.value ? '' : 'The two passwords must match.');
      if (!field('scheduleForm').reportValidity()) return;
      const enabled = field('scheduleEnabled').checked;
      Object.assign(data,{enabled, day:Number(field('scheduleDay').value), time:enabled ? field('scheduleTime').value : schedule.time,
        keep:enabled ? field('scheduleKeep').valueAsNumber : schedule.keep, mirror:enabled && field('scheduleMirror').checked,
        password:password.disabled ? null : password.value});
    } else if (action === 'download') data = {id:field('scheduleFile').value};
    clearSchedulePassword(); setBusy(true);
    message(action === 'run' ? 'Creating and checking your backup…' : action === 'schedule' ? 'Saving schedule…' : 'Checking saved copy…');
    try {
      const result = await request('/api/backup/' + action, data);
      if (action === 'download') {
        download(result); message('Download started. Keep this file somewhere private.');
      } else {
        if (result.files?.[0]?.id && result.files[0].id !== schedule.files?.[0]?.id) field('backupReminder').hidden = true;
        status.schedule = result;
        drawSchedule();
        field('scheduleEditor').open = false;
        message(action === 'schedule' ? 'Schedule saved.' : result.error ? 'Check the warning above.' : 'Backup saved and verified.');
      }
    } catch (error) {
      message(failure(error, 'Could not confirm the result. Refresh backup status before trying again.'));
    } finally { data.password = ''; clearOwner(); setBusy(false); }
  }
  async function create() {
    if (busy || loading || finished || status?.enabled === false || !status?.backup_supported || options.isBlocked?.()) return;
    const password = field('backupPassword'), confirm = field('backupPasswordConfirm');
    confirm.setCustomValidity(confirm.value === password.value ? '' : 'The two passwords must match.');
    if (!ownerReady() || !field('backupCreateForm').reportValidity()) return;
    const plain = status.trusted_lan_backups === true && !field('backupProtect').checked;
    const saved = field('backupSource').value;
    let data = plain ? {unencrypted:true} : {password:password.value};
    if (saved) data.update_id = saved;
    clearArchiveInputs(); setBusy(true); message(saved ? 'Checking the pre-update backup…' : 'Creating and checking your backup…');
    try {
      const result = await request(saved ? '/api/backup/download' : '/api/backup/create',data); data.password = '';
      download(result);
      if (!saved) {
        field('backupReminder').hidden = true;
        field('backupAvailability').textContent = 'Manual backup created. Keep a copy off this Pi.';
      } else {
        field('backupSource').value = '';
        message('Pre-update backup download started. Verify the date before restoring this older copy.');
        return;
      }
      message(plain ? 'Backup downloaded without a password. Keep the file private.' : 'Encrypted backup created. Keep the downloaded file and its password safe.');
    } catch (error) { message(failure(error,'The backup download was not confirmed. Check your downloads before creating another backup. Nothing is retried automatically.')); }
    finally { data.password = ''; data = null; clearSecrets(); setBusy(false); }
  }
  async function previewFile() {
    if (busy || loading || finished || attempted || status?.enabled === false || !status?.restore_supported || options.isBlocked?.()) return;
    if (!ownerReady() || !field('backupRestoreForm').reportValidity()) return;
    const file = field('restoreFile').files?.[0]; if (!file) return;
    if (!file.size || file.size > MAX_UPLOAD_BYTES) { message('That file is empty or too large for this bridge. Nothing was uploaded or restored.'); clearSecrets(); return; }
    if (inspectingFile) return;
    let data = selectedPlainFile === file ? {archive:''} : {archive:'',password:field('restorePassword').value}; setBusy(true); dropPreview(); message('Opening and checking the backup. Nothing is being restored yet…');
    try {
      data.archive = await fileBytes(file); clearArchiveInputs();
      if (JSON.stringify(data).length >= MAX_REQUEST_BYTES) throw new Error('Backup too large');
      const result = await request('/api/backup/preview',data); data.password = data.archive = '';
      review(result); message(result.can_restore ? 'Review the backup and confirmations below. Nothing has been restored.' : 'This backup cannot currently be restored. Nothing was changed.');
    } catch (error) { dropPreview(); message(failure(error,'The backup review could not be completed. Choose the file and password again. Nothing was restored.')); }
    finally { data.password = data.archive = ''; data = null; clearArchiveInputs(); if (!preview?.can_restore) clearOwner(); setBusy(false); }
  }
  async function apply() {
    controls(); if (busy || finished || attempted || !preview?.can_restore || field('backupApply')?.disabled || !ownerReady()) return;
    const data = {preview_id:preview.preview_id,revision:preview.revision,confirm_old_bridge_stopped:true,confirm_replace:true,confirm_backup_history:true};
    attempted = true; setBusy(true); message('Restoring the reviewed backup. Keep this page open; do not repeat this request.');
    try {
      const result = await request('/api/backup/restore',data);
      if (result.accepted !== true) throw new Error('Restore not confirmed');
      finished = true; options.onRestoreAttempt?.(); dropPreview(); clearSecrets(); field('backupReload').hidden = false;
      message(result.restart_required ? 'Restore accepted. The bridge is restarting with the saved setup. Wait a moment, then reload the bridge.' : 'Restore accepted. Reload the bridge to see its saved setup.');
    } catch (error) {
      if (error.code === 'backup_owner_required') {
        attempted = false; message(failure(error)); return;
      }
      options.onRestoreAttempt?.();
      dropPreview(); field('backupReload').hidden = false;
      message(failure(error,'The restore response was not confirmed. The bridge may be restarting. Reload and check its setup before taking another action. Nothing will be retried automatically.'));
    } finally { clearSecrets(); setBusy(false); }
  }
  function activate(next = {}) {
    options = next;
    const mount = next.mount;
    if (!mount || next.enabled === false) {
      if (!busy && preview && !options.setup) discardPreview();
      clearSecrets();
      return;
    }
    if (!panel) {
      panel = build();
      if (field('backupCreateForm')) field('backupCreateForm').onsubmit = event => { event.preventDefault(); create(); };
      if (field('backupPasswordConfirm')) field('backupPasswordConfirm').oninput = () => field('backupPasswordConfirm').setCustomValidity('');
      if (field('backupPassword')) field('backupPassword').oninput = () => field('backupPasswordConfirm').setCustomValidity('');
      if (field('backupProtect')) field('backupProtect').onchange = () => {
        field('backupPassword').value = field('backupPasswordConfirm').value = '';
        field('backupPasswordConfirm').setCustomValidity('');
        controls();
      };
      if (field('scheduleForm')) {
        field('scheduleForm').onsubmit = event => { event.preventDefault(); scheduleAction('schedule'); };
        field('scheduleRun').onclick = () => scheduleAction('run');
        field('scheduleDownload').onclick = () => scheduleAction('download');
        field('scheduleForm').oninput = () => {
          field('scheduleConfirm').setCustomValidity('');
          field('scheduleResult').textContent = '';
          scheduleOptions();
        };
        field('scheduleEditor').ontoggle = () => { if (!field('scheduleEditor').open) clearSchedulePassword(); };
      }
      field('restoreFile').onchange = async () => {
        const file = field('restoreFile').files?.[0];
        discardPreview();
        selectedPlainFile = null;
        field('restorePassword').value = '';
        inspectingFile = !!file;
        controls();
        if (!file) return;
        try {
          const magic = 'HALO-LOCAL-PLAIN\x00\x01';
          const header = await file.slice(0, magic.length).text();
          if (field('restoreFile').files?.[0] === file && header === magic) selectedPlainFile = file;
        } catch {
          if (field('restoreFile').files?.[0] === file) {
            field('restoreFile').value = '';
            inspectingFile = false;
            controls();
            message('Could not read the backup file. Select it again.');
          }
        } finally {
          if (field('restoreFile').files?.[0] === file) { inspectingFile = false; controls(); }
        }
      };
      field('backupRestoreForm').onsubmit = event => { event.preventDefault(); previewFile(); };
      field('backupRefresh').onclick = () => { clearSecrets(); load(); };
      field('backupReload').onclick = () => location.reload();
    }
    if (panel.parentNode !== mount) mount.append(panel);
    if (!loadAttempted) { loadAttempted = true; load(); }
    controls();
  }
  function discardDraft() {
    if (!busy) {
      discardPreview(); clearSecrets(); drawSchedule(); message(''); controls();
      if (field('backupSource')) field('backupSource').value = '';
    }
  }
  return {activate,clearSecrets,discardDraft,controls,isBusy:()=>busy};
})();

/* Switching to the transfer screen shuts down this page's live data stream. */
window.HaloTransfer = {
  mount(panel, request, status, controls) {
    panel.hidden = !status.transfer_supported;
    if (panel.hidden) return;
    panel.innerHTML = `<details class="backup-review"><summary>Transfer to a replacement Pi</summary>
      <p>Use this only when moving the bridge. For a routine backup use Download a full backup above.</p>
      <ol class="backup-notices"><li>Prepare a fresh installation on the replacement Pi. Leave it on the setup screen.</li>
      <li>Pause this bridge, then download the final backup from the transfer screen.</li>
      <li>Shut down this Pi before restoring the file on the replacement.</li></ol>
      <label class="backup-check"><input type="checkbox" id="transferConsent"><span>I understand this pauses Bluetooth, MQTT and automation through this Pi, even after a restart.</span></label>
      <button type="button" class="btn" id="transferStart" disabled>Pause bridge for transfer</button>
      <p class="hint" role="status"></p></details>`;
    const consent = panel.querySelector('#transferConsent'), start = panel.querySelector('#transferStart');
    const result = panel.querySelector('[role=status]');
    panel.querySelector('details').ontoggle = event => {
      if (!event.target.open) { consent.checked = false; start.disabled = true; }
    };
    consent.onchange = () => { start.disabled = !consent.checked; };
    start.onclick = async () => {
      if (controls.isBlocked()) { result.textContent = 'Finish the current operation first.'; return; }
      if (!consent.checked || !controls.ownerReady()) return;
      controls.setBusy(true);
      consent.disabled = start.disabled = true;
      result.textContent = 'Pausing the bridge. Keep this page open…';
      try {
        const accepted = await request('/api/backup/transfer', {revision:status.transfer_revision, confirm_pause:true});
        if (accepted.accepted !== true || !accepted.transfer_pending) throw new Error();
      } catch (error) {
        if (error.status && error.status < 500) {
          controls.setBusy(false);
          consent.checked = consent.disabled = false;
          result.textContent = controls.failure(error,'Transfer could not start. Check Operations and try again.');
          return;
        }
        result.textContent = 'Checking whether this bridge paused…';
      } finally { controls.clearOwner(); }
      for (let attempt=0; attempt<25; attempt++) {
        await new Promise(resolve => setTimeout(resolve,1000));
        try {
          if ((await request('/api/transfer/status')).paused) { location.replace('/'); return; }
        } catch { /* A clean shutdown briefly closes HTTP. No command is repeated. */ }
      }
      result.textContent = 'Reload this page to check whether the bridge paused. Keep the replacement on its setup screen.';
      const reload = document.createElement('button');
      reload.className='btn'; reload.textContent='Reload bridge';
      reload.onclick = () => location.replace('/');
      panel.querySelector('details').append(reload);
    };
  }
};
