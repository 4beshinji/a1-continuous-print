// Run the actual inline UI handlers against a small DOM and an offline API stub.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../a1print/data/gui.html', import.meta.url), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

class Element {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase(); this.children = []; this.attributes = {};
    this.value = ''; this.checked = false; this.disabled = false; this.style = {};
    this.classList = {add() {}, remove() {}};
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return (this.text || '') + this.children.map(c => c.textContent).join(''); }
  setAttribute(key, value) { this.attributes[key] = value; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.text = ''; this.children = children; }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(selector === 'input:checked' && child.tagName === 'INPUT' && child.checked ? [child] : []),
      ...child.querySelectorAll(selector),
    ]);
  }
}

function descendants(element) {
  return element.children.flatMap(child => [child, ...descendants(child)]);
}

async function page(overrides = {}) {
  const elements = new Map([...html.matchAll(/<([a-z]+)[^>]*\bid="([^"]+)"/g)]
    .map(([, tag, id]) => [id, new Element(tag)]));
  const state = {
    phase: 'ready', message: '準備完了', diagnostic: null, run_id: 'test',
    entries: [{id: 'first', name: 'part.3mf', copies: 1, filament: null, speed_percent: null, plates: null}],
    jobs: [{index: 1, name: 'part.3mf', plate: 'Metadata/plate_1.gcode', state: 'waiting', use_ams: false,
            ams_mapping: [], filament_usage: [1230], estimated_seconds: 3600, speed_percent: 50, thumbnail: null}],
    swap: {state: 'ready', name: 'Swap'}, printer_status: {},
    filament_settings: {use_ams: false, mapping: []}, profiles: false,
    slicer_profiles: {selected: null, items: []}, profile_override: false,
    recovery: null, between_seconds: 5, ...overrides,
  };
  const calls = [];
  const context = vm.createContext({
    document: {getElementById: id => {assert.ok(elements.has(id), `Unknown element ${id}`); return elements.get(id);},
               createElement: tag => new Element(tag)},
    window: {confirm: () => true}, setTimeout() {}, console,
    fetch: async (path, request) => {
      const body = request.body ? JSON.parse(request.body) : undefined;
      calls.push({path, body});
      if (path === '/api/entries') {
        state.entries = body.entries.map(entry => ({...state.entries.find(e => e.id === entry.id), ...entry}));
        state.phase = 'draft'; state.jobs = [];
      }
      return {ok: true, json: async () => JSON.parse(JSON.stringify(state))};
    },
  });
  vm.runInContext(script, context);
  await new Promise(resolve => setImmediate(resolve));
  return {get: id => elements.get(id), calls, context, state,
          refresh: () => context.render(), settle: () => new Promise(resolve => setImmediate(resolve))};
}

test('boot renders per-plate material and speed-adjusted forecast without printer requests', async () => {
  const p = await page();
  assert.match(p.get('forecast').textContent, /2時間/);
  assert.match(p.get('jobs').textContent, /1.23 m/);
  assert.deepEqual(p.calls.map(c => c.path), ['/api/state']);
  p.get('swaplast').checked = true;
  p.get('swaplast').onchange();
  assert.match(p.get('forecast').textContent, /交換 1回/);
  assert.match(p.get('forecast').textContent, /Swap所要時間/);
  p.get('handoff').checked = true;
  p.get('currentSwap').value = 'embedded';
  p.get('handoff').onchange();
  assert.match(p.get('forecast').textContent, /交換 2回/);
  assert.doesNotMatch(p.get('forecast').textContent, /今開始した場合/);
});

test('changing a reservation speed preserves its AMS override and copy count', async () => {
  const p = await page({entries: [{id: 'first', name: 'part.3mf', copies: 3,
                                  filament: {use_ams: true, mapping: [-1, 2]}, speed_percent: 50, plates: null}]});
  const speed = descendants(p.get('entries')).find(e => e.tagName === 'SELECT' && e.attributes['aria-label'].endsWith('の速度'));
  speed.value = '166'; speed.onchange(); await p.settle();
  const request = p.calls.find(c => c.path === '/api/entries').body.entries[0];
  assert.equal(request.speed_percent, 166); assert.equal(request.copies, 3);
  assert.deepEqual(request.filament, {use_ams: true, mapping: [-1, 2]});
});

test('requeue submits only deliberately selected unknown outcomes', async () => {
  const p = await page({phase: 'error', recovery: {phase: 'error', requeued: false, swaps: [], jobs: [
    {index: 1, name: 'a.3mf', plate: 'plate_1', state: 'finished'},
    {index: 2, name: 'a.3mf', plate: 'plate_2', state: 'unknown'},
    {index: 3, name: 'a.3mf', plate: 'plate_3', state: 'waiting'},
  ]}});
  const inputs = descendants(p.get('recoveryJobs')).filter(e => e.tagName === 'INPUT');
  assert.equal(inputs.length, 1); assert.equal(inputs[0].checked, false);
  inputs[0].checked = true;
  p.get('requeue').onclick(); await p.settle();
  assert.deepEqual(p.calls.find(c => c.path === '/api/requeue').body, {unknown_indices: [2]});
  assert.equal(p.calls.some(c => c.path === '/api/start'), false);
});

test('profile form saves literal local paths through the profile API', async () => {
  const p = await page();
  const profile = {Name: 'PLA 標準', Executable: '/opt/Studio AppImage', Machine: '/tmp/machine.json',
                   Process: '/tmp/process.json', Filament: '/tmp/filament.json'};
  for (const [key, value] of Object.entries(profile)) p.get('profile' + key).value = value;
  p.get('profileSave').onclick(); await p.settle();
  assert.deepEqual(p.calls.find(c => c.path === '/api/profile').body.profile,
                   Object.fromEntries(Object.entries(profile).map(([k,v]) => [k.toLowerCase(),v])));
});

test('diagnostic action remains visible and unknown duration is not shown as zero', async () => {
  const p = await page({diagnostic: {code: 'job_changed', message: 'ジョブ変更', action: '本体を確認してください。'},
                        jobs: [{index: 1, name: 'part.3mf', plate: 'plate_1', state: 'waiting',
                                use_ams: false, filament_usage: [20], estimated_seconds: null}]});
  assert.equal(p.get('diagnostic').hidden, false);
  assert.match(p.get('diagnostic').textContent, /本体を確認/);
  assert.match(p.get('forecast').textContent, /不明/);
  assert.doesNotMatch(p.get('forecast').textContent, /今開始した場合/);
});

test('folder watch shows physical-unit completion and allows fresh request copy counts', async () => {
  const p=await page({folder_watch:{folders:['/tmp/queue_folder'],error:null,data:[
    {id:'watch-id',origin:'/tmp/queue_folder/weather.3mf',state:'available',archived:null,error:null,
     plates:[{plate:'Metadata/plate_1.gcode'},{plate:'Metadata/plate_2.gcode'},{plate:'Metadata/plate_3.gcode'}],
     requests:[{id:'order',copies:1,selection:['plate_1','plate_2','plate_3'],state:'blocked',units:[
       {plate:'plate_1',copy_index:1,state:'finished'},{plate:'plate_2',copy_index:1,state:'unknown'},
       {plate:'plate_3',copy_index:1,state:'waiting'}]}]}]},
    entries:[{id:'first',name:'weather.3mf',copies:1,data_id:'watch-id',copy_editable:true,filament:null,speed_percent:null,plates:['plate_2','plate_3']}]});
  assert.equal(p.get('watchCard').hidden,false);
  assert.match(p.get('watchData').textContent,/1\/3完了/);
  assert.match(p.get('watchData').textContent,/結果不明/);
  const count=descendants(p.get('entries')).find(e=>e.tagName==='INPUT'&&e.type==='number');
  assert.equal(count.disabled,false);
  assert.deepEqual(p.calls.map(c=>c.path),['/api/state']);
});

test('reprint form creates a new request with copies and chosen plates without starting', async () => {
  const p=await page({folder_watch:{folders:[],error:null,data:[
    {id:'data-id',origin:'/tmp/queue_folder/weather.3mf',state:'printed',archived:'/tmp/printed/weather.3mf',error:null,
     plates:[{plate:'Metadata/plate_1.gcode'},{plate:'Metadata/plate_2.gcode'}],requests:[]}]}});
  const controls=descendants(p.get('watchData'));
  const copies=controls.find(e=>e.tagName==='INPUT'&&e.type==='number');
  const boxes=controls.filter(e=>e.tagName==='INPUT'&&e.type==='checkbox');
  const submit=controls.find(e=>e.tagName==='BUTTON');
  copies.value='3';boxes[0].checked=false;boxes[0].onchange();submit.onclick();await p.settle();
  assert.deepEqual(p.calls.find(c=>c.path==='/api/watch/reprint').body,
                   {id:'data-id',copies:3,plates:['Metadata/plate_2.gcode']});
  assert.equal(p.calls.some(c=>c.path==='/api/start'||c.path==='/api/prepare'),false);
  p.state.phase='printing';await p.context.poll();
  assert.equal(descendants(p.get('watchData')).find(e=>e.tagName==='BUTTON').disabled,true);
});

test('recovery selections keep count readonly and jobs show their copy number', async () => {
  const p=await page({entries:[{id:'first',name:'part.3mf',copies:1,unit_ids:['remaining-unit'],filament:null,speed_percent:null}],
    jobs:[{index:1,name:'part.3mf',plate:'Metadata/plate_1.gcode',copy_index:3,state:'waiting',use_ams:false,
           filament_usage:[20],estimated_seconds:20,thumbnail:null}]});
  assert.equal(descendants(p.get('entries')).find(e=>e.tagName==='INPUT'&&e.type==='number').disabled,true);
  assert.match(p.get('jobs').textContent,/3回目/);
});

test('start explains every unmet precondition and enables only after physical confirmation', async () => {
  const p = await page({phase: 'draft', jobs: [], swap: {state: 'missing', name: ''}});
  const reasons = () => p.get('startBlockers').textContent;
  assert.match(reasons(), /準備・検証/); assert.match(reasons(), /実機の確認/);
  assert.equal(p.get('start').disabled, true);
  p.state.phase = 'ready'; p.state.swap = {state: 'ready', name: 'Swap'};
  p.state.jobs = [{index: 1, name: 'a.3mf', plate: 'plate_1', state: 'waiting', use_ams: false,
                   ams_mapping: [], filament_usage: [10], estimated_seconds: 60}];
  await p.context.poll();
  p.get('handoff').checked = true; p.get('handoff').onchange();
  assert.equal(p.get('currentSwapField').hidden, false);
  assert.match(reasons(), /Swapが含まれるか/);
  p.get('currentSwap').value = 'embedded'; p.get('confirmed').checked = true; p.get('confirmed').onchange();
  assert.equal(reasons(), ''); assert.equal(p.get('start').disabled, false);
  assert.equal(p.calls.some(c => c.path === '/api/start'), false);
});

test('manual Swap uses its own confirmation and never borrows the queue checkbox', async () => {
  const p = await page();
  p.get('confirmed').checked = true; p.get('confirmed').onchange();
  assert.equal(p.get('swapnow').disabled, true);
  p.get('swapConfirmed').checked = true; p.get('swapConfirmed').onchange();
  assert.equal(p.get('swapnow').disabled, false);
  p.get('swaplater').onclick(); await p.settle();
  assert.deepEqual(p.calls.find(c => c.path === '/api/swap').body,
                   {confirmed: true, wait_current: true, current_swap: 'none'});
});

test('running queue shows remaining time, tab progress and one opt-in completion notification', async () => {
  const jobs = [
    {index: 1, name: 'a.3mf', plate: 'plate_1', state: 'finished', use_ams: false, ams_mapping: [], filament_usage: [10], estimated_seconds: 3600},
    {index: 2, name: 'a.3mf', plate: 'plate_2', state: 'printing', use_ams: false, ams_mapping: [], filament_usage: [10], estimated_seconds: 3600},
    {index: 3, name: 'a.3mf', plate: 'plate_3', state: 'waiting', use_ams: false, ams_mapping: [], filament_usage: [10], estimated_seconds: 7200, speed_percent: 50},
  ];
  const p = await page({phase: 'printing', jobs, status_updated_at: new Date().toISOString(),
                        printer_status: {gcode_state: 'RUNNING', mc_percent: 50, mc_remaining_time: 30}});
  // 30 reported minutes for the active plate plus 4 h for the half-speed waiting plate.
  assert.match(p.get('forecast').textContent, /あと 4時間 30分/);
  assert.equal(p.context.document.title, '▶ 1/3枚 · 50% — A1 連続印刷');
  const shown = [];
  p.context.Notification = class { constructor(title, options) { shown.push({title, ...options}); }
    static permission = 'granted'; static requestPermission = async () => 'granted'; };
  p.get('notify').checked = true; await p.get('notify').onchange();
  p.state.phase = 'error'; p.state.message = '開始未確認'; await p.context.poll(); await p.context.poll();
  assert.equal(shown.length, 1); assert.match(shown[0].title, /確認が必要/); assert.equal(shown[0].body, '開始未確認');
  assert.match(p.context.document.title, /^⚠ 要確認/);
  assert.doesNotMatch(p.get('forecast').textContent, /残りの目安/);
  assert.equal(p.calls.every(c => c.path === '/api/state'), true);
});

test('notifications stay off without permission and files dropped outside the zone are uploaded', async () => {
  const p = await page({phase: 'draft', jobs: []});
  p.get('notify').checked = true; await p.get('notify').onchange();
  assert.equal(p.get('notify').checked, false);
  assert.match(p.get('error').textContent, /通知/);
  let prevented = false;
  // The API stub parses request bodies as JSON, so the fake file stringifies to an object.
  const file = Object.assign(new String('{}'), {name: 'part.gcode.3mf'});
  p.context.window.ondrop({dataTransfer: {types: ['Files'], files: [file]}, preventDefault() { prevented = true; }});
  await p.settle();
  assert.equal(prevented, true);
  assert.equal(p.calls.some(c => c.path.startsWith('/api/upload?name=part.gcode.3mf')), true);
});

const slicedEntry = extra => ({id: 'first', name: 'part.gcode.3mf', copies: 1, filament: null, speed_percent: null,
                               plates: null, sliced: true, filaments: [{id: 1, type: 'PLA', color: 'FFFFFF'}],
                               suggestion: null, unassigned: [], filament_warnings: [], ...extra});

test('sliced reservations are verified automatically once edits settle, and never started', async () => {
  const p = await page({phase: 'draft', jobs: [], entries: [slicedEntry()]});
  assert.deepEqual(p.calls.map(c => c.path), ['/api/state']);
  await p.context.poll(); await p.settle();
  assert.equal(p.calls.filter(c => c.path === '/api/prepare').length, 1);
  await p.context.poll(); await p.context.poll(); await p.settle();
  assert.equal(p.calls.filter(c => c.path === '/api/prepare').length, 1);
  assert.equal(p.calls.some(c => c.path === '/api/start' || c.path === '/api/status'), false);
});

test('automatic verification waits for STL inputs, unassigned filaments and the opt-out', async () => {
  for (const entries of [[slicedEntry({sliced: false, filaments: null})], [slicedEntry({unassigned: [1]})]]) {
    const p = await page({phase: 'draft', jobs: [], entries});
    await p.context.poll(); await p.context.poll(); await p.settle();
    assert.equal(p.calls.some(c => c.path === '/api/prepare'), false);
    assert.notEqual(p.get('verifyhint').textContent, '');
  }
  const p = await page({phase: 'draft', jobs: [], entries: [slicedEntry()]});
  p.get('autoverify').checked = false; p.get('autoverify').onchange();
  await p.context.poll(); await p.context.poll(); await p.settle();
  assert.equal(p.calls.some(c => c.path === '/api/prepare'), false);
});

test('an AMS candidate is shown with its basis and applied only when the button is pressed', async () => {
  const suggestion = {mapping: [-1, -1, 2], items: [{id: 3, slot: 2, basis: 'exact'}]};
  const entry = slicedEntry({filaments: [{id: 3, type: 'PLA', color: 'FFFFFF'}], suggestion, unassigned: [3]});
  const p = await page({phase: 'draft', jobs: [], entries: [entry], filament_settings: {use_ams: true, mapping: [1]},
                        printer_status: {ams_slots: [{slot: 2, present: true, material: 'PLA', color: 'FFFFFFFF'}]}});
  // The common mapping grows to the highest filament number in use.
  assert.equal(descendants(p.get('amsMappings')).filter(e => e.tagName === 'SELECT').length, 3);
  assert.match(p.get('entries').textContent, /F3 → スロット 3（種類・色が一致）/);
  assert.equal(p.calls.some(c => c.path === '/api/filament'), false);
  descendants(p.get('entries')).find(e => e.tagName === 'BUTTON' && e.textContent === '共通設定に適用').onclick();
  await p.settle();
  assert.deepEqual(p.calls.find(c => c.path === '/api/filament').body, {use_ams: true, mapping: [1, -1, 2]});
});

test('a candidate stays inside the reservation when the common setting is an external spool', async () => {
  const suggestion = {mapping: [-1, 0], items: [{id: 1, slot: null, basis: 'choose'}, {id: 2, slot: 0, basis: 'material'}]};
  const entry = slicedEntry({filaments: [{id: 1, type: 'PETG', color: null}, {id: 2, type: 'PLA', color: '000000'}],
                             suggestion, unassigned: [1, 2]});
  const p = await page({phase: 'draft', jobs: [], entries: [entry], printer_status: {ams_slots: []}});
  assert.match(p.get('entries').textContent, /候補なし: F1（同じ種類のスロットが複数）/);
  descendants(p.get('entries')).find(e => e.tagName === 'BUTTON' && e.textContent === 'この予約だけに適用').onclick();
  await p.settle();
  assert.deepEqual(p.calls.find(c => c.path === '/api/entries').body.entries[0].filament, {use_ams: true, mapping: [-1, 0]});
  assert.equal(p.calls.some(c => c.path === '/api/filament'), false);
});

test('a reported material conflict is explained on the reservation', async () => {
  const p = await page({entries: [slicedEntry({filament_warnings: [{id: 1, slot: 0, problem: 'material', expected: 'PLA', loaded: 'PETG'}]})]});
  assert.match(p.get('entries').textContent, /F1 は PLA でスライスされていますが、スロット 1 は PETG/);
});
