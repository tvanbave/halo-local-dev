// dev100: a dimmer can be set to one light. Synthetic state, HTTP and DOM; no bridge is contacted.
const assert = require('assert'), fs = require('fs'), path = require('path'), vm = require('vm');
const source = fs.readFileSync(path.join(__dirname, '../avionmesh_pi/web/ui.js'), 'utf8');
const editor = source.slice(source.indexOf('/* ---------- keypad button editor'), source.indexOf('/* ---------- controller details'));
const revision = 'a'.repeat(64);
function fixture({model=91, fresh=false, ready=true, verified=true, confirmAnswer=true, extraGroup=null}={}) {
  const devices = [{avion_id:40001,product_type:model,name:'Closet dimmer'},
    {avion_id:40002,product_type:134,name:'Hall light'},{avion_id:40004,product_type:134,name:'Closet light'},
    {avion_id:40005,product_type:93,name:'Unqualified light'}];
  const groups = [{group_id:300,name:'Hall',members:[40002],protected:false},
    {group_id:301,name:'Study',members:[40002,40004],protected:false},
    {group_id:24575,name:'Private HA target',members:[],protected:true}];
  if (extraGroup) groups.push(extraGroup);
  const current = fresh ? {state:'not_configured',configured:false,mode:null,group:null,transaction:null}
    : {state:'configured',configured:true,mode:'native',group:301,transaction:'previous'};
  const view = {device_id:40001,product_id:model,control_configuration:current,
    actions:{configure_control:{enabled:true},setup_ha:{enabled:true},setup_native:{enabled:true}},
    observed_target:fresh ? null : {baseline:{target:301,observed_ms:200,target_generation:1},valid_for_ms:15000}, slots:[]};
  const S = {devices,groups,controllerViews:[view],radio:{label:null,queue:[]},revision:'r1',
    groupWorkflow:{programming_enabled:true,lights:[{target:40002,eligible:true},{target:40004,eligible:true},{target:40005,eligible:false}]},
    status:{instance:'one',mesh_ready:true,mqtt_enabled:true,mqtt_ready:true,pending_transactions:0,jobs:{}},caps:{features:{keypad_edit:true,group_metadata:true}}};
  let html='', confirms=[], toasts=[];
  const elements = {'#modalRoot':{innerHTML:''}}, calls=[], groupOutcomes=new Map();
  const field = () => ({value:'',textContent:'',disabled:false,hidden:false});
  const context=vm.createContext({S,Map,Set,Number,JSON,Math,Array,Object,RegExp,Date:{now:()=>1000},snapshotAt:1000,
    dev:id=>devices.find(d=>d.avion_id===id),feat:k=>S.caps.features[k],gName:id=>groups.find(g=>g.group_id===id)?.name||'Unknown',
    esc:String,managementFresh:()=>true,groupBusy:false,groupOutcomes,groupProgrammingReady:()=>ready,groupBlocked:id=>!!groupOutcomes.get(id)?.blocked,
    lightingGroups:()=>groups.filter(g=>!g.protected),opsReviewButton:()=>'<button>Review Operations</button>',
    $:key=>elements[key]||null,renderSoon:()=>{},refreshSnapshot:async()=>{},toast:m=>toasts.push(m),
    confirm:m=>{confirms.push(m);return confirmAnswer;},
    closeModal:()=>{elements['#modalRoot'].innerHTML='';},
    modal:value=>{
      html=value; elements['#modalRoot'].innerHTML=value;
      for(const id of ['dimmerControlMode','dimmerControlGroup','dimmerControlGroupRow','dimmerControlStatus','dimmerControlPreview','dimmerControlApply','accessoryGroup','accessoryGroupStatus','accessoryNativeStart'])elements['#'+id]=field();
      elements['#dimmerControlMode'].value='native';
      const chosen=/<option value="([^"]+)" selected>/.exec(value);
      elements['#dimmerControlGroup'].value=elements['#accessoryGroup'].value=chosen?chosen[1]:'';
    },
    api:async(url,body)=>{
      calls.push({url,body:JSON.parse(JSON.stringify(body))});
      if(url==='/api/metadata'){groups.push({group_id:302,name:body.name,members:[],protected:false});return {group_id:302,revision:'r2'};}
      if(url==='/api/rooms/membership'){
        if(verified)groups.find(g=>g.group_id===302).members.push(...body.targets);
        return {physical_memberships_verified:verified,message:verified?'Membership verified':'Not verified',rows:[]};
      }
      if(url==='/api/controller/setup-native')return {accepted:true,job_id:'job-one'};
      throw Error('Unexpected request '+url);
    },operationNotStarted:detail=>detail?.operation_started===false});
  vm.runInContext(editor,context);
  return {S,view,groups,calls,elements,groupOutcomes,confirms,toasts,run:code=>vm.runInContext(code,context),html:()=>html};
}
const settle = () => new Promise(setImmediate);
(async()=>{
  let checks=0;const ok=title=>{checks++;console.log('PASS '+title);};

  {
    const f=fixture();f.run('openDimmerControl(40001)');
    const html=f.html();
    assert(html.includes('<optgroup label="Single light">'));
    assert(html.includes('<option value="light:40004">Closet light</option>'),'a light with no group of its own needs one');
    assert(html.includes('<option value="300">Hall light</option>'),'a light already alone in a group reuses it');
    assert(!html.includes('Unqualified light'),'lights without verified membership programming are not offered');
    assert(!html.includes('Private HA target'));
    assert(html.includes('<option value="301" selected>Study</option>'),'the current group stays selected');
  }
  ok('The dimmer list offers groups and single lights, reusing a one-light group');

  {
    const f=fixture();f.run('openDimmerControl(40001)');
    f.elements['#dimmerControlGroup'].value='light:40004';f.run('changeDimmerControlChoice()');
    assert(f.elements['#dimmerControlStatus'].textContent.includes('create the group “Closet light”'));
    assert.equal(f.elements['#dimmerControlPreview'].textContent,'Create its group');
    assert.equal(f.elements['#dimmerControlPreview'].disabled,false);
    assert.equal(f.elements['#dimmerControlApply'].disabled,true,'a light choice can never be confirmed directly');
    await f.run('previewDimmerControl()');await settle();
    assert.deepEqual(f.calls.map(c=>c.url),['/api/metadata','/api/rooms/membership']);
    assert.deepEqual(f.calls[0].body,{operation:'create_group',revision:'r1',name:'Closet light'});
    assert.deepEqual(f.calls[1].body,{targets:[40004],group:302,member:true});
    assert.equal(f.S.revision,'r2');
    assert(f.html().includes('<option value="302" selected>Closet light</option>'),'the review reopens on the new group');
    assert(!f.calls.some(c=>c.url.startsWith('/api/dimmer/')),'nothing is sent to the dimmer');
    assert.equal(f.groupOutcomes.get(302).blocked,false);
  }
  ok('Choosing a light creates its group, verifies membership, then reopens the review on it');

  {
    const f=fixture({fresh:true});f.run('openAccessoryNativeSetup(40001)');
    assert(f.html().includes('<option value="light:40004">Closet light</option>'));
    f.elements['#accessoryGroup'].value='light:40004';f.run("updateSingleLightNote('accessoryGroup','accessoryGroupStatus','accessoryNativeStart')");
    assert(f.elements['#accessoryGroupStatus'].textContent.includes('not in a group of its own yet'));
    assert.equal(f.elements['#accessoryNativeStart'].textContent,'Create its group');
    await f.run('confirmAccessoryNativeSetup()');await settle();
    assert.deepEqual(f.calls.map(c=>c.url),['/api/metadata','/api/rooms/membership']);
    assert(f.html().includes('<option value="302" selected>Closet light</option>'));
    f.run('confirmAccessoryNativeSetup()');await settle();
    assert.equal(f.calls[2].url,'/api/controller/setup-native');
    assert.deepEqual(f.calls[2].body,{target:40001,group:302});
  }
  ok('A newly paired Accessory dimmer can be set up on one light');

  {
    const f=fixture({verified:false});f.run('openDimmerControl(40001)');
    f.elements['#dimmerControlGroup'].value='light:40004';
    await f.run('previewDimmerControl()');await settle();
    assert.equal(f.calls.length,2);
    assert(f.elements['#dimmerControlStatus'].textContent.includes('was not confirmed'));
    assert(!f.html().includes('value="302" selected'),'no reopened review after an unconfirmed membership');
    assert.equal(f.groupOutcomes.get(302).blocked,true,'the group stays blocked until reviewed');
    assert.equal(f.elements['#dimmerControlPreview'].disabled,true);
    await f.run('previewDimmerControl()');
    f.run('openAccessoryNativeSetup(40001)');f.elements['#accessoryGroup'].value='light:40004';
    await f.run('confirmAccessoryNativeSetup()');
    assert.equal(f.calls.length,2,'never retried');
  }
  ok('An unconfirmed membership stops, blocks the group and is never retried');

  for (const [title, options] of [['not ready',{ready:false}],['cancelled',{confirmAnswer:false}]]) {
    const f=fixture(options);f.run('openDimmerControl(40001)');
    f.elements['#dimmerControlGroup'].value='light:40004';f.run('changeDimmerControlChoice()');
    await f.run('previewDimmerControl()');await settle();
    assert.equal(f.calls.length,0,title);
  }
  ok('Nothing is sent when group programming is busy or the owner cancels');

  {
    const f=fixture({extraGroup:{group_id:303,name:'closet light',members:[40002,40004],protected:false}});
    f.run('openDimmerControl(40001)');f.elements['#dimmerControlGroup'].value='light:40004';
    await f.run('previewDimmerControl()');await settle();
    assert.equal(f.calls[0].body.name,'Closet light (light)','an existing group name is not reused');
  }
  ok('A new one-light group never takes an existing group name');

  console.log(`${checks} dimmer single-light checks passed`);
})().catch(e=>{console.error(e);process.exit(1);});
