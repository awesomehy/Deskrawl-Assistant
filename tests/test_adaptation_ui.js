'use strict';
const fs=require('node:fs'),vm=require('node:vm'),{test}=require('node:test'),assert=require('node:assert/strict');
const source=fs.readFileSync('deskrawl_assistant/web/game-adaptation.js','utf8');
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const initial=()=>({phase:'idle',error:'',message:'下载只留内存',active:{id:null,game_version:'1.1.11a'},previous:null,
  items:[{id:'wrong',game_version:'1.2.3',game_build:'2',compatible:false,reason:'指纹不匹配'},
         {id:'right',game_version:'1.1.11a',game_build:'1',compatible:true,recommended:true}]});
function page(options={}){
  const nodes={},calls=[],timers=[];let observer,reloads=0,value=initial();
  const node=()=>({value:'',textContent:'',disabled:false,open:false,hidden:false,dataset:{},attributes:{},handlers:{},addEventListener(name,fn){this.handlers[name]=fn;},
    setAttribute(name,value){this.attributes[name]=value;},showModal(){this.open=true;observer();},close(){this.open=false;observer();this.handlers.close?.();},
    replaceChildren(...children){this.children=children;this.value=children[0]?.value||'';}});
  for(const id of ['game-adaptation','adaptation-dialog','adaptation-open','adaptation-close','adaptation-status','adaptation-notice','adaptation-notice-message','adaptation-notice-open','adaptation-current','adaptation-select','adaptation-check','adaptation-switch','adaptation-previous','adaptation-builtin','adaptation-note'])nodes[id]=node();
  const context={document:{getElementById:id=>nodes[id],createElement:node},window:{AssistantSettingsUI:{isDirty:()=>!!options.settingsDirty}},
    hasPendingDrafts:()=>!!options.dirty,confirmAction:async()=>options.confirm!==false,
    MutationObserver:class{constructor(fn){observer=fn;}observe(){}},location:{reload(){reloads++;}},
    setTimeout(fn,delay){fn.delay=delay;timers.push(fn);return timers.length;},clearTimeout(){},
    async api(path,data){calls.push({path,data});if(options.read)return options.read(path,data);return structuredClone(data?{...value,phase:'switching'}:value);}};
  vm.runInNewContext(source,context);
  return {nodes,calls,timers,render:context.window.GameAdaptationUI.render,get reloads(){return reloads;},set value(v){value=v;},async open(){nodes['adaptation-open'].handlers.click();await flush();},
    async click(name){await nodes['adaptation-'+name].handlers.click();await flush();},close(){nodes['adaptation-dialog'].close();}};
}
test('top entry opens independent dialog and disables unsupported packages',async()=>{
  const p=page();await p.open();assert.equal(p.calls[0].path,'adaptations');
  assert.equal(p.nodes['adaptation-dialog'].open,true);assert.equal(p.nodes['adaptation-open'].attributes['aria-expanded'],'true');
  assert.equal(p.nodes['adaptation-select'].value,'right');assert.equal(p.nodes['adaptation-select'].children[0].disabled,true);
  assert.equal(p.nodes['adaptation-previous'].disabled,true);assert.equal(p.nodes['adaptation-builtin'].disabled,true);
});
test('unsaved drafts or cancelled confirmation do not switch or reload',async()=>{
  for(const options of [{dirty:true},{settingsDirty:true},{confirm:false}]){
    const p=page(options);await p.open();await p.click('switch');assert.equal(p.calls.length,1);assert.equal(p.reloads,0);
  }
});
test('confirmed switch submits only ID and reloads once after verified completion',async()=>{
  const p=page();await p.open();await p.click('switch');
  assert.deepEqual(JSON.parse(JSON.stringify(p.calls[1].data)),{action:'switch',id:'right'});
  p.value={...initial(),active:{id:'right',game_version:'1.1.11a'}};await p.timers.pop()();await flush();
  assert.equal(p.reloads,1);assert.equal(p.calls.filter(c=>c.data).length,1);
});
test('closing adaptation dialog ignores late responses and stops polling',async()=>{
  let resolve;const p=page({read:()=>new Promise(r=>{resolve=r;})});await p.open();p.close();resolve(initial());await flush();
  assert.equal(p.nodes['adaptation-current'].textContent,'');assert.equal(p.timers.length,0);
});

test('header reminders render without opening a dialog or fetching again',()=>{
  const p=page();
  for(const status of ['ready','update','warning','unavailable','loading']){
    p.render({status,label:status,message:'<img src=x onerror=alert(1)>'});
    assert.equal(p.nodes['adaptation-open'].dataset.status,status);
    assert.equal(p.nodes['adaptation-notice'].hidden,!['update','warning','unavailable'].includes(status));
    assert.equal(p.nodes['adaptation-notice-message'].textContent,'<img src=x onerror=alert(1)>');
  }
  assert.equal(p.calls.length,0);assert.equal(p.nodes['adaptation-dialog'].open,false);
});

test('new package is selected and reminder entry uses the same dialog',async()=>{
  const p=page();p.value={...initial(),update:{id:'new'},items:[...initial().items,{id:'new',compatible:true,game_version:'1.2.0',game_build:'3'}]};
  await p.click('notice-open');assert.equal(p.nodes['adaptation-dialog'].open,true);
  assert.equal(p.nodes['adaptation-select'].value,'new');
  p.close();assert.equal(p.nodes['adaptation-open'].attributes['aria-expanded'],'false');
});

test('dialog status polling is local and never requests checks or switches automatically',async()=>{
  const p=page();await p.open();assert.equal(p.timers[0].delay,5000);
  await p.timers[0]();await flush();
  assert.equal(p.calls.length,2);assert.ok(p.calls.every(c=>!c.data));
});

test('independent entry and dialog are outside assistant settings',()=>{
  const html=fs.readFileSync('deskrawl_assistant/web/index.html','utf8');
  assert.match(html.slice(0,html.indexOf('</header>')),/id="adaptation-open"/);
  assert.match(html,/id="adaptation-dialog"/);
  assert.doesNotMatch(html.slice(html.indexOf('<dialog id="settings-dialog"'),html.indexOf('</dialog>',html.indexOf('<dialog id="settings-dialog"'))),/id="game-adaptation"/);
});

test('server-only client shows missing adapter without offering nonexistent builtin',async()=>{
  const p=page();p.value={...initial(),active:{id:null,game_version:null},builtin_available:false};
  await p.open();assert.equal(p.nodes['adaptation-current'].textContent,'尚未获取游戏适配');
  p.value={...initial(),active:{id:'right',game_version:'1.2.3',revision:1},builtin_available:false};
  await p.open();assert.equal(p.nodes['adaptation-builtin'].disabled,true);
});

test('minor file changes remain selectable and explain interface verification',async()=>{
  const p=page();p.value={...initial(),items:[{id:'minor',game_version:'1.2.3',game_build:'2',
    compatible:true,requires_verification:true,reason:'文件有变化，切换时核验接口'}]};
  await p.open();assert.equal(p.nodes['adaptation-select'].value,'minor');
  assert.equal(p.nodes['adaptation-select'].children[0].disabled,false);
  assert.match(p.nodes['adaptation-select'].children[0].textContent,/切换时核验接口/);
});
