// The shipped UI functions with synthetic fetch/DOM. No bridge is contacted.
const assert = require('assert'), fs = require('fs'), path = require('path'), vm = require('vm');
const source = fs.readFileSync(path.join(__dirname, '../avionmesh_pi/web/ui.js'), 'utf8');
const api = source.slice(source.indexOf('const ERRORS ='), source.indexOf('const getJson ='));
const groups = source.slice(source.indexOf('/* ---------- reviewed group management'), source.indexOf('/* ---------- modals'));

function fixture(result, status = 409, {views = [], refresh = null} = {}) {
  const calls = [], notices = [], modals = [], drawers = [], button = {disabled:false}, group = {group_id:300,name:'Theatre',members:[],protected:false};
  const state = {synced:true, revision:'reviewed', radio:{label:null,queue:[]},
    status:{mesh_ready:true,pending_transactions:0,jobs:{},instance:'one'},
    groupWorkflow:{programming_enabled:true,lights:[{target:40002,eligible:true},{target:40003,eligible:true},{target:40009,eligible:false}]},
    devices:[{avion_id:40010,name:'Hall dimmer',kind:'controller'},{avion_id:40011,name:'Den keypad',kind:'controller'}],
    controllerViews:views};
  const context = vm.createContext({S:state, Map, Set, JSON, Date:{now:()=>1000},
    grp:()=>group, feat:()=>true, modal:html=>modals.push(html), closeDrawer:()=>notices.push('drawer closed'),
    dev:id=>({name:'Synthetic light '+id}), gName:()=> 'Theatre', $:()=>button,
    controllers:()=>state.devices.filter(d=>d.kind==='controller'), keypadView:id=>state.controllerViews.find(v=>v.device_id===id),
    byName:(a,b)=>a.name.localeCompare(b.name), operationNotStarted:d=>d?.operation_started===false,
    confirm:()=>true, opsReviewButton:(label='Review Operations')=>`<button class="btn" onclick="go('operations')">${label}</button>`, toast:m=>notices.push(m), esc:String,
    refreshSnapshot:async()=>{ if (refresh) refresh(group, state); }, closeModal:()=>{}, openDrawer:(kind,id)=>drawers.push(id), renderSoon:()=>{},
    fetch:async(url, options)=>{
      calls.push({url,options});
      const answer = typeof result === 'function' ? result(url, JSON.parse(options.body)) : result instanceof Error ? result : [status, result];
      if (answer instanceof Error) throw answer;
      return {ok:answer[0]<400,status:answer[0],json:async()=>answer[1]};
    }});
  vm.runInContext(api + groups, context);
  vm.runInContext("snapshotAt=1000;groupDraft={id:300,member:true,revision:'reviewed',instance:'one',selected:new Set([40002]),allowed:[40002]}", context);
  return {calls, context, group, notices, modals, drawers, state, run:code=>vm.runInContext(code,context)};
}

(async()=>{
  let passed = 0;
  for (const error of ['background_read_busy','mesh_busy','mesh_offline','session_changed','inventory_changed']) {
    const f = fixture({error,message:'Request was not started.',operation_started:false,requires_review:false,retry_allowed:false});
    await f.run('applyGroupMembers()');
    assert.equal(f.calls.length,1,error+' must not trigger HTTP retry');
    assert.equal(f.run('groupOutcomes.get(300).blocked'),false);
    assert.equal(f.run('groupWritable(300)'),true);
    assert(f.run('groupOutcomes.get(300).message').includes('Group change not started'));
    assert(!f.run('groupResultHtml(300)').includes('Review Operations'));
    passed++;
  }
  for (const result of [
    {error:'pending_operation',message:'An unfinished operation needs review.',operation_started:false,requires_review:true},
    {error:'operation_unavailable_or_uncertain'},
    {error:'mesh_busy'}, // A code alone is not proof that nothing was sent.
    {error:'unexpected_error',operation_started:false,requires_review:false},
    new Error('Lost HTTP response')]) {
    const f = fixture(result);
    await f.run('applyGroupMembers()');
    assert.equal(f.calls.length,1);
    assert.equal(f.run('groupOutcomes.get(300).blocked'),true);
    assert.equal(f.run('groupWritable(300)'),false);
    assert(f.run('groupResultHtml(300)').includes('Review Operations'));
    passed++;
  }
  const partial = fixture({physical_memberships_verified:false,message:'Stopped.',
    rows:[{target:40002,status:'needs_readback',transaction:'synthetic-receipt'}]},200);
  await partial.run('applyGroupMembers()');
  assert.equal(partial.calls.length,1);
  assert.equal(partial.run('groupOutcomes.get(300).blocked'),true);
  assert(partial.run('groupResultHtml(300)').includes('synthetic-receipt'));
  passed++;
  const removed = fixture({saved:true,revision:'updated'},200);
  removed.run('confirmRemoveGroup(300)');
  assert.equal(removed.calls.length,0,'confirmation must not send');
  assert.match(removed.modals[0],/No lights or controllers are reset/);
  assert.match(removed.modals[0],/group number is kept reserved/);
  await removed.run('removeGroup()');await removed.run('removeGroup()');
  assert.equal(removed.calls.length,1,'one removal submission');
  assert.deepStrictEqual(JSON.parse(removed.calls[0].options.body),{operation:'forget_empty_group',revision:'reviewed',target:300});
  assert(removed.notices.includes('drawer closed'));passed++;
  for (const scenario of ['nonempty','protected','all','stale','pending','disabled']) {
    const f=fixture({saved:true},200);
    if(scenario==='nonempty')f.group.members=[40002,40009];
    if(scenario==='protected')f.group.protected=true;
    if(scenario==='all')f.group.group_id=24566;
    if(scenario==='stale')f.run('snapshotAt=-20000');
    if(scenario==='pending')f.state.status.pending_transactions=1;
    if(scenario==='disabled')f.run('feat=()=>false');
    f.run(`confirmRemoveGroup(${f.group.group_id})`);await f.run('removeGroup()');
    assert.equal(f.calls.length,0,scenario);assert.equal(f.modals.length,0,scenario);passed++;
  }
  const changed=fixture({saved:true},200);changed.run('confirmRemoveGroup(300)');changed.state.revision='different';
  await changed.run('removeGroup()');assert.equal(changed.calls.length,0);passed++;
  const uncertain=fixture(new Error('Lost response'));uncertain.run('confirmRemoveGroup(300)');
  await uncertain.run('removeGroup()');uncertain.run('confirmRemoveGroup(300)');await uncertain.run('removeGroup()');
  assert.equal(uncertain.calls.length,1);assert.equal(uncertain.run('groupRemovable(300)'),false);passed++;
  const refreshFailed=fixture({saved:true,revision:'updated'},200);refreshFailed.run("refreshSnapshot=async()=>{throw Error('Refresh lost')};confirmRemoveGroup(300)");
  await refreshFailed.run('removeGroup()');await refreshFailed.run('removeGroup()');
  assert.equal(refreshFailed.calls.length,1);assert.match(refreshFailed.run('groupOutcomes.get(300).message'),/Group removed, but the view could not refresh/);passed++;
  assert(source.includes('onclick=\"confirmRemoveGroup(${g.group_id})\"'),'group drawer exposes the reviewed action');

  // dev101: a group with lights is removed in one step: verified light removal, then the empty group.
  const body = call => JSON.parse(call.options.body);
  const membershipOk = (url, request) => url === '/api/rooms/membership'
    ? [200, {physical_memberships_verified:true, message:'Membership verified', rows:request.targets.map(target=>({target,status:'verified'}))}]
    : [200, {saved:true, revision:'after-forget'}];
  const emptied = (group, state) => { group.members = []; state.revision = 'after-membership'; };
  const whole=fixture(membershipOk, 200, {refresh:emptied,
    views:[{device_id:40010,control_configuration:{group:300},slots:[]},{device_id:40011,slots:[{target:300},{target:301}]}]});
  whole.group.members=[40002,40003];
  assert.equal(whole.run('groupRemovable(300)'),true);
  whole.run('confirmRemoveGroup(300)');
  assert.equal(whole.calls.length,0,'confirmation must not send');
  assert.match(whole.modals[0],/removes its 2 lights from the group and checks each one: Synthetic light 40002, Synthetic light 40003/);
  assert.match(whole.modals[0],/Still pointed at this group:<\/strong> Den keypad, Hall dimmer/);
  assert.match(whole.modals[0],/Remove lights and group/);
  await whole.run('removeGroup()');await whole.run('removeGroup()');
  assert.deepStrictEqual(whole.calls.map(c=>c.url),['/api/rooms/membership','/api/metadata']);
  assert.deepStrictEqual(body(whole.calls[0]),{targets:[40002,40003],group:300,member:false});
  assert.deepStrictEqual(body(whole.calls[1]),{operation:'forget_empty_group',revision:'after-membership',target:300});
  assert(whole.notices.includes('Lights removed and group deleted. Lights and controllers stay paired.'));
  assert.equal(whole.run('groupOutcomes.has(300)'),false);passed++;

  const unverified=fixture((url)=>[200,{physical_memberships_verified:false,message:'Stopped.',rows:[{target:40002,status:'needs_readback',transaction:'r1'}]}],200,{refresh:emptied});
  unverified.group.members=[40002];unverified.run('confirmRemoveGroup(300)');
  await unverified.run('removeGroup()');unverified.run('confirmRemoveGroup(300)');await unverified.run('removeGroup()');
  assert.equal(unverified.calls.length,1,'stops after an unconfirmed light and never retries');
  assert.equal(unverified.run('groupOutcomes.get(300).blocked'),true);
  assert.match(unverified.run('groupOutcomes.get(300).message'),/group was kept/);
  assert.deepStrictEqual(unverified.drawers,[300],'the group stays open for review');passed++;

  const lost=fixture(()=>new Error('Lost response'),200,{refresh:emptied});
  lost.group.members=[40002];lost.run('confirmRemoveGroup(300)');await lost.run('removeGroup()');
  assert.equal(lost.calls.length,1);assert.equal(lost.run('groupRemovable(300)'),false);
  assert.match(lost.run('groupOutcomes.get(300).message'),/Removing the lights was not confirmed/);passed++;

  const stillListed=fixture(membershipOk,200,{refresh:(group,state)=>{state.revision='after-membership';}});
  stillListed.group.members=[40002];stillListed.run('confirmRemoveGroup(300)');await stillListed.run('removeGroup()');
  assert.deepStrictEqual(stillListed.calls.map(c=>c.url),['/api/rooms/membership'],'never forgets a group that still lists lights');
  assert.match(stillListed.run('groupOutcomes.get(300).message'),/still lists lights/);passed++;

  for (const scenario of ['programming-off','too-many']) {
    const f=fixture(membershipOk,200);
    f.group.members=[40002];
    if(scenario==='programming-off')f.state.groupWorkflow.programming_enabled=false;
    if(scenario==='too-many'){f.group.members=Array.from({length:33},(_,i)=>40100+i);f.state.groupWorkflow.lights=f.group.members.map(target=>({target,eligible:true}));}
    f.run('confirmRemoveGroup(300)');await f.run('removeGroup()');
    assert.equal(f.calls.length,0,scenario);assert.equal(f.modals.length,0,scenario);
  }
  passed++;
  console.log(`${passed} group admission and removal UI checks passed`);
})().catch(error=>{console.error(error);process.exitCode=1;});
