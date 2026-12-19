"use strict";
(() => {
  const el = id => document.getElementById(id);
  let state, busy = false;
  function block(disabled) {
    busy = disabled;
    for (const group of document.querySelectorAll('fieldset')) group.disabled = disabled;
    el('owner').disabled = disabled;
  }
  function protection() {
    const plain = !el('protect').checked;
    el('passwordFields').hidden = plain;
    el('plainWarning').hidden = !plain;
    for (const field of [el('password'),el('confirm')]) {
      field.disabled = plain;
      if (plain) field.value = '';
    }
    el('confirm').setCustomValidity('');
  }
  function clear() {
    for (const name of ['owner','password','confirm']) el(name).value = '';
    el('unused').checked = el('discarded').checked = false;
  }
  function save(result) {
    const bytes = Uint8Array.from(atob(result.archive), ch => ch.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], {type:'application/octet-stream'}));
    const link = document.createElement('a');
    link.href = url; link.download = result.filename;
    document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  async function send(event) {
    event.preventDefault();
    if (busy || !state || !el('owner').reportValidity()) return;
    const exporting = event.target.id === 'export';
    const out = el(exporting ? 'downloadResult' : 'resumeResult');
    const data = {revision:state.revision};
    if (exporting) {
      if (el('protect').checked) {
        if (el('password').value !== el('confirm').value) {
          el('confirm').setCustomValidity('Passwords must match.');
          el('confirm').reportValidity();
          return;
        }
        data.password = el('password').value;
      } else data.unencrypted = true;
    } else {
      data.confirm_unused = el('unused').checked;
      data.confirm_discarded = el('discarded').checked;
    }
    const headers = {'Content-Type':'application/json'};
    if (state.owner_password_required) {
      const encoded = new TextEncoder().encode('halo:' + el('owner').value);
      headers.Authorization = 'Basic ' + btoa(String.fromCharCode(...encoded));
    }
    block(true);
    clear();
    out.textContent = exporting ? 'Creating and checking the final backup…' : 'Resuming this Pi…';
    try {
      const response = await fetch('/api/transfer/' + event.target.id,
        {method:'POST',cache:'no-store',headers,body:JSON.stringify(data)});
      const result = await response.json();
      if (!response.ok) {
        out.textContent = result.message || 'Check the bridge password and reload this page to review transfer status.';
        if (response.status !== 409) block(false);
        return;
      }
      if (exporting) {
        state.revision = result.revision;
        save(result);
        out.textContent = 'Download requested. Check that ' + result.filename + ' is saved before shutting down this Pi.';
        block(false);
      } else if (result.accepted) {
        out.textContent = 'Transfer cancelled. Reloading the bridge…';
        setTimeout(() => location.replace('/'), 3000);
      } else throw new Error();
    } catch {
      out.textContent = 'Result unknown. Reload this page and check the bridge before continuing.';
    } finally { delete data.password; }
  }
  async function start() {
    try {
      const response = await fetch('/api/transfer/status',{cache:'no-store'});
      state = await response.json();
      if (!response.ok || !state.paused) throw new Error();
      el('status').textContent = 'Paused since ' + new Date(state.created_at).toLocaleString() + '.';
      el('ownerField').hidden = !state.owner_password_required;
      el('owner').required = state.owner_password_required;
      el('protectChoice').hidden = !state.trusted_lan_backups;
      el('protect').checked = true;
      protection();
      block(false);
    } catch {
      el('status').textContent = 'Reload the bridge to check its current status.';
    }
  }
  el('protect').onchange = protection;
  el('password').oninput = el('confirm').oninput = () => el('confirm').setCustomValidity('');
  el('export').onsubmit = el('resume').onsubmit = send;
  window.addEventListener('pagehide', clear);
  window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
  start();
})();
