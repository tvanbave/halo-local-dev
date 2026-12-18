// dev101: an Accessory dimmer can control one light directly, by the light's own address.
// No group is created. Synthetic state, HTTP and DOM; no bridge is contacted.
const assert = require('assert'), fs = require('fs'), path = require('path'), vm = require('vm');
const source = fs.readFileSync(path.join(__dirname, '../avionmesh_pi/web/ui.js'), 'utf8');
const editor = source.slice(source.indexOf('/* ---------- keypad button editor'), source.indexOf('/* ---------- controller details'));
const revision = 'a'.repeat(64);
function fixture({model=91, fresh=false, current=null, reply=null}={}) {
  const devices = [{avion_id:40001,product_type:model,name:'Closet dimmer',kind:'controller'},
    {avion_id:40002,product_type:134,name:'Hall light'},{avion_id:40004,product_type:134,name:'Closet light'},
    {avion_id:40005,product_type:93,name:'Downlight'}];
  const groups = [{group_id:300,name:'Hall',members:[40002],protected:false},
    {group_id:301,name:'Study',members:[40002,40004],protected:false},
    {group_id:24575,name:'Private HA target',members:[],protected:true}];
  current = current || (fresh ? {state:'not_configured',configured:false,mode:null,group:null,transaction:null}
    : {state:'configured',configured:true,mode:'native',group:301,transaction:'previous'});
  const baseline = {target:301,observed_ms:200,target_generation:1};
  const view = {device_id:40001,product_id:model,control_configuration:current,
    actions:{configure_control:{enabled:true},setup_ha:{enabled:true},setup_native:{enabled:true}},
    observed_target:fresh ? null : {target:301,baseline,valid_for_ms:15000}, slots:[]};
  const S = {devices,groups,controllerViews:[view],radio:{label:null,queue:[]},revision:'r1',
    groupWorkflow:{programming_enabled:true,lights:[]},
    status:{instance:'one',mesh_ready:true,mqtt_enabled:true,mqtt_ready:true,pending_transactions:0,jobs:{}},caps:{features:{keypad_edit:true,group_metadata:true}}};
  let html='';
  const elements = {'#modalRoot':{innerHTML:''}}, calls=[], toasts=[];
  const field = () => ({value:'',textContent:'',disabled:false,hidden:false});
  const context=vm.createContext({S,Map,Set,Number,JSON,Math,Array,Object,RegExp,Date:{now:()=>1000},snapshotAt:1000,
    dev:id=>devices.find(d=>d.avion_id===id),feat:k=>S.caps.features[k],gName:id=>groups.find(g=>g.group_id===id)?.name||'Group '+id,
    byName:(a,b)=>a.name.localeCompare(b.name),esc:String,managementFresh:()=>true,groupBusy:false,
    lightingGroups:()=>groups.filter(g=>!g.protected),opsReviewButton:()=>'<button>Review Operations</button>',
    opsFinishButton:t=>`<button data-finish="${t}">Finish</button>`,
    $:key=>elements[key]||null,renderSoon:()=>{},refreshSnapshot:async()=>{},toast:m=>toasts.push(m),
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
      if(url==='/api/dimmer/preview')return reply || {target:body.target,mode:body.mode,group:body.group,direct_light:body.group>=32896,
        revision,baseline,valid_for_ms:15000,source_group:301};
      if(url==='/api/controller/setup-native')return {accepted:true,job_id:'job-one'};
      throw Error('Unexpected request '+url);
    },operationNotStarted:detail=>detail?.operation_started===false});
  vm.runInContext(editor,context);
  return {S,view,calls,elements,toasts,run:code=>vm.runInContext(code,context),html:()=>html};
}
const settle = () => new Promise(setImmediate);
(async()=>{
  let checks=0;const ok=title=>{checks++;console.log('PASS '+title);};

  {
    const f=fixture();f.run('openDimmerControl(40001)');
    const html=f.html();
    assert(html.includes('<optgroup label="Single light (experimental)">'));
    for (const [id,name] of [[40002,'Hall light'],[40004,'Closet light'],[40005,'Downlight']])
      assert(html.includes(`<option value="${id}" >${name}</option>`),name+' is offered by its own address');
    assert(!html.includes('light:'),'no group-creation choice remains');
    assert(!html.includes('Closet dimmer</option>'),'controllers are never offered');
    assert(!html.includes('Private HA target'));
    assert(html.includes('<option value="301" selected>Study</option>'),'the current group stays selected');
  }
  ok('Accessory dimmers are offered groups and every light by its own address');

  {
    const f=fixture();f.run('openDimmerControl(40001)');
    f.elements['#dimmerControlGroup'].value='40004';f.run('changeDimmerControlChoice()');
    const note=f.elements['#dimmerControlStatus'].textContent;
    assert(note.includes('Experimental') && note.includes('only Closet light') && note.includes('No group is created'),note);
    assert.equal(f.elements['#dimmerControlPreview'].disabled,false);
    await f.run('previewDimmerControl()');await settle();
    assert.deepEqual(f.calls,[{url:'/api/dimmer/preview',body:{target:40001,mode:'native',group:40004,wait_ms:20000}}]);
    assert(f.elements['#dimmerControlStatus'].textContent.includes('direct control of Closet light (single light, experimental)'),
      f.elements['#dimmerControlStatus'].textContent);
    assert.equal(f.elements['#dimmerControlApply'].disabled,false,'a reviewed light can be confirmed');
  }
  ok('Choosing a light reviews the light itself; nothing is created first');

  {
    const reply={target:40001,mode:'native',group:40004,revision,baseline:{target:301,observed_ms:200,target_generation:1},valid_for_ms:15000};
    const f=fixture({reply});f.run('openDimmerControl(40001)');
    f.elements['#dimmerControlGroup'].value='40004';
    await f.run('previewDimmerControl()');await settle();
    assert(f.elements['#dimmerControlStatus'].textContent.includes('did not return a valid control review'));
    assert.equal(f.elements['#dimmerControlApply'].disabled,true);
  }
  ok('A light review is refused unless the bridge confirms it is a single light');

  {
    const f=fixture({fresh:true});f.run('openAccessoryNativeSetup(40001)');
    assert(f.html().includes('<option value="40004" >Closet light</option>'));
    f.elements['#accessoryGroup'].value='40004';f.run("updateSingleLightNote('accessoryGroup','accessoryGroupStatus')");
    assert(f.elements['#accessoryGroupStatus'].textContent.includes('No group is created'));
    f.run('confirmAccessoryNativeSetup()');await settle();
    assert.deepEqual(f.calls,[{url:'/api/controller/setup-native',body:{target:40001,group:40004}}]);
  }
  ok('A newly paired Accessory dimmer is set up straight to one light');

  {
    const f=fixture({model:81});f.run('openDimmerControl(40001)');
    assert(!f.html().includes('Single light'),'Anyplace dimmers are offered groups only');
    f.elements['#dimmerControlGroup'].value='40004';f.run('changeDimmerControlChoice()');
    assert.equal(f.elements['#dimmerControlPreview'].disabled,true);
    await f.run('previewDimmerControl()');
    assert.equal(f.calls.length,0);
  }
  ok('Anyplace dimmers cannot choose a single light');

  {
    const removed=fixture({current:{state:'needs_review',configured:false,mode:'native',group:262,reason:'destination_removed',transaction:null}});
    const html=removed.run('dimmerControlDetails(dev(40001), keypadView(40001))');
    assert(html.includes('The group this dimmer controlled was removed'),html);
    assert(html.includes('tapping it now does nothing'));
    assert(html.includes('Choose what it controls'));
    assert(!html.includes('waiting for a test tap'),'a deleted group is not a pending change');
    const light=fixture({current:{state:'needs_review',configured:false,mode:'native',group:40009,direct_light:true,reason:'destination_removed',transaction:null}});
    assert(light.run('dimmerControlDetails(dev(40001), keypadView(40001))').includes('The light this dimmer controlled was removed'));
    const legacy=fixture({current:{state:'needs_review',configured:false,mode:'native',group:40004,direct_light:true,reason:'missing_direct_address',transaction:null}});
    const status=()=>legacy.run('dimmerControlDetails(dev(40001), keypadView(40001))');
    assert(status().includes('Verify direct control of Closet light'));
    assert(status().includes('different target'));
    legacy.view.observed_target=null;
    assert(status().includes('Tap On or Off once on the wall dimmer'));
    assert(!status().includes('different target') && !status().includes('After a change'));
    legacy.S.status.mesh_ready=false;
    assert(status().includes('Wait for Bluetooth') && !status().includes('Tap On'));
    legacy.S.status.mesh_ready=true;
    legacy.S.status.pending_transactions=1;
    assert(status().includes('Finish the pending operation first'));
    legacy.S.status.pending_transactions=0;
    legacy.view.control_configuration={state:'configured',configured:true,mode:'native',group:40004,direct_light:true};
    assert(status().includes('Direct light control: Closet light') && !status().includes('Verify direct'));
    assert.equal(legacy.calls.length,0);
    const pending=fixture({current:{state:'needs_review',configured:false,mode:null,group:null,reason:'pending',transaction:'t1'}});
    assert(pending.run('dimmerControlDetails(dev(40001), keypadView(40001))').includes('A control change is waiting for a test tap.'));
    const direct=fixture({current:{state:'configured',configured:true,mode:'native',group:40004,direct_light:true,transaction:'t2'}});
    assert(direct.run('dimmerControlDetails(dev(40001), keypadView(40001))').includes('Direct light control: Closet light'));
  }
  ok('Dimmer status says when its group or light was removed, and names a direct light');

  console.log(`${checks} dimmer single-light checks passed`);
})().catch(e=>{console.error(e);process.exit(1);});
