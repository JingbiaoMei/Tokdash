"""Run the same year recap calculations as the player without a browser."""
import re

from support.frontend import STATIC_DIR, needs_node, run_node


def test_recap_carries_every_dashboard_logo():
    dashboard = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    player = (STATIC_DIR / "recap.html").read_text(encoding="utf-8")
    marks = re.findall(r"(\w+): \{ icon: '/static/(icons/agents/[^']+)'", dashboard)
    assert marks
    for key, path in marks:
        assert (STATIC_DIR / path).is_file()
        assert re.search(rf"\['{key}',\['[^']+','{re.escape(path)}'\]\]", player), key


@needs_node
def test_recap_history_and_milestones(tmp_path):
    script = tmp_path / "year.cjs"
    script.write_text(
        (STATIC_DIR / "js/recap-data.js").read_text(encoding="utf-8")
        + """
const assert = require('node:assert/strict');
const {summarize, sampleData} = RecapData;

function recap(rows, hour=12) {
  return summarize({
    tool_days: rows.map(([date, tokens_by_tool])=>({date:'2026-'+date,tokens_by_tool})),
    hourly: {buckets:Array.from({length:24},(_,i)=>({tokens:i===hour?100:0}))},
    models: {ranked:[]},
    projects: {projects:[{project:'private',tokens:0},{project:'private',tokens:41}]}
  });
}
assert.equal(recap([]), null);
assert.equal(recap([['01-01',{a:0}]]), null);
const brief=recap([
  ['01-01',{a:2,b:5,c:3}], ['01-02',{b:10,a:10}],
  ['01-04',{c:30}], ['01-05',{c:40}]
]);
assert.equal(brief.total,100);
assert.deepEqual(brief.daily.map(d=>[d.day,d.tokens]),[[0,10],[1,20],[3,30],[4,40]]);
assert.equal(brief.streak,2);
assert.equal(brief.overlap,2);
assert.deepEqual(brief.pair,['a','b']);
assert.equal(brief.pairDays,2);
assert.deepEqual(brief.projects,[41]);
assert.deepEqual(brief.records,{median:25,peak:{day:4,tokens:40},target:100,crossing:4});
assert.equal(brief.profile,'First light');

const gaps=recap([
  ['01-01',{a:1}], ['03-01',{b:2}], ['04-01',{a:1,b:1}],
  ['05-01',{a:2}], ['06-01',{a:1}], ['07-01',{b:3}]
]);
assert.equal(gaps.leads.longest,2);
assert.equal(gaps.leads.end,5);
assert.deepEqual(gaps.leads.changesByMonth,[6]);
assert.equal(gaps.records.peak.day,181);

const dates=(n,fn)=>Array.from({length:n},(_,i)=>['01-'+String(i+1).padStart(2,'0'),fn(i)]);
const mixed=i=>i%2?{a:1}:{b:1};
assert.equal(recap(dates(8,i=>i<4?{a:1,b:1}:{a:1})).profile,'The Conductor');
assert.equal(recap(dates(7,mixed),23).profile,'The Night Owl');
assert.equal(recap(dates(7,()=>({a:1}))).profile,'The Specialist');
assert.equal(recap(dates(14,mixed)).profile,'The Regular');
assert.equal(recap(dates(7,mixed)).profile,'The All-rounder');
assert.equal(recap(dates(7,mixed).concat([
  ['02-01',{a:2}],['03-01',{b:2}],['04-01',{a:2}]
])).profile,'The Explorer');
const sample=summarize(sampleData());
assert.equal(sample.total,sample.hours.reduce((a,b)=>a+b));
assert.equal(sample.total,sample.volumes.reduce((a,b)=>a+b));
assert.equal(sample.total,sample.daily.reduce((sum,d)=>sum+d.tokens,0));
assert.equal(sample.records.peak.tokens,Math.max(...sample.daily.map(d=>d.tokens)));
const a=['2026-03-01',12,'a','first',100,1,25,50,2];
const b=['2026-04-04',18,'b','second',200,3,100,150,1];
const copy=[...a];
copy[5]=12;
const combined=summarize(RecapData.combine([{replay:[a,a]},{replay:[copy,b]}]));
assert.equal(combined.machines,2);
assert.equal(combined.duplicates,1);
assert.equal(combined.total,400);
assert.equal(combined.cacheShare,.6);
assert.equal(combined.costs[2],2);
assert.equal(combined.costs[3],3);
assert.deepEqual(combined.models.slice(2,4),['first','second']);
assert.equal(combined.weekend,1);
assert.equal(combined.projects.length,0);
assert.equal(sample.dedication,123);
assert.equal(sample.awards.filter(a=>a.earned).length,5);
assert.equal(sample.awards.find(a=>a.key==='polyglot').earned,false);
assert.equal(sample.journey.length,9);
assert.equal(sample.discoveries[0].chapter,'Projects');
assert.equal(brief.discoveries[0].chapter,'Overlap');
assert.equal(recap([['01-01',{a:1}]]).discoveries[0].key,'firstDay');
const polyglot=d=>recap([['01-01',{a:1,b:1,c:1}], [d,{d:1,e:1,f:1,g:1}]])
  .awards.find(a=>a.key==='polyglot');
assert.equal(polyglot('01-07').earned,true);
assert.equal(polyglot('01-08').earned,false);
const entry=(row,id,ref)=>[...row,id.toString(16).padStart(32,'0'),ref];
const partial=summarize(RecapData.combine([
  {replay:[entry(a,1,1),entry(a,2,1)]},
  {replay:[entry(copy,2,9),entry(a,3,9),entry(b,4,9),entry(b,5,1)]}
]));
assert.equal(partial.total,700);
assert.equal(partial.duplicates,1);
assert.equal(partial.costs[2],3);
assert.deepEqual(partial.projects,[500,200]);
assert.deepEqual(partial.journey[0].days,['2026-03-01','2026-04-04']);
assert.equal(partial.dedication,2);
assert.deepEqual(partial.monthlyProjects.slice(2,4),[0,null]);
assert.throws(()=>RecapData.combine([{replay:[a]},{replay:[entry(a,2,1)]}]));
assert.throws(()=>RecapData.combine([{replay:[a],fixture:true},{replay:[b]}]));
assert.equal(RecapData.combine([{replay:[],fixture:true},{replay:[a]}]).fixture,false);
const folded=RecapData.groupEntries([entry(a,1,1),entry(a,2,1),entry(b,3,2)]);
assert.equal(folded.length,2);
assert.deepEqual(folded[0].slice(4),[200,2,50,100,4,'3'.padStart(32,'0'),1]);
assert.equal(RecapData.groupEntries([entry(a,1,1),[...a,'f'.repeat(32),1]])[0][9],'0'.repeat(32));
const mirrored=summarize(RecapData.combine([{replay:folded},{replay:folded.slice(1)}]));
assert.equal(mirrored.total,400);
assert.equal(mirrored.duplicates,1);
const lateMap=summarize(RecapData.combine([
  {replay:[entry(a,1,0)]},{replay:[entry(a,1,3)]}
]));
assert.deepEqual(lateMap.projects,[100]);
assert.equal(new Set(sample.journey.map(p=>p.name)).size,9);
assert.ok(sample.journey.every(p=>/^[a-z]+-[a-z]+$/.test(p.name)));
// The same name joins projects without shared entries. Shared entries join different names.
const named=summarize(RecapData.combine([
  {replay:[entry(a,1,1),entry(a,2,2)],replay_projects:{1:'tokdash',2:'notes'}},
  {replay:[entry(b,3,1),entry(a,2,2),entry(a,4,2),entry(a,5,3)],replay_projects:{1:'tokdash',2:'Notes'}}
]));
assert.deepEqual(named.journey.map(p=>[p.name,p.tokens]),[['tokdash',300],['notes',200],['',100]]);
""",
        encoding="utf-8",
    )
    run_node(script)


@needs_node
def test_recap_discards_superseded_reads(tmp_path):
    player = (STATIC_DIR / "recap.html").read_text(encoding="utf-8")
    script = tmp_path / "recap-loading.cjs"
    script.write_text(
        "const assert=require('node:assert/strict');let pending,status,data={};const offline=false,render=()=>{};const loaded=[];"
        "const notice={}, $=()=>notice, t=k=>k, pause=()=>{}, loadFiles=f=>loaded.push(f);\n"
        + player[player.index("function cancelLoad()"):player.index("async function loadOwn(")]
        + """
(async()=>{
 let finish;
 const delayed=()=>new Promise(resolve=>{finish=resolve});
 const first=readRecap(delayed);
 const resolveFirst=finish;
 const second=readRecap(delayed);
 resolveFirst('superseded');
 await first;
 assert.ok(pending);
 cancelLoad();
 finish('cancelled before export');
 await second;
 assert.equal(notice.textContent,'');
 await readRecap(async()=>'selected');
 assert.deepEqual(loaded,['selected']);
 data=null;
 await readRecap(async()=>{throw Error()});
 assert.equal(status,'error');
})().catch(err=>{console.error(err);process.exitCode=1});
""",
        encoding="utf-8",
    )
    run_node(script)


@needs_node
def test_share_card_selection_and_export_cover(tmp_path):
    script = tmp_path / "share.cjs"
    script.write_text(
        (STATIC_DIR / "js/recap-share.js").read_text(encoding="utf-8")
        + """
const assert = require('node:assert/strict');
const data = {
  records:{peak:{tokens:30},median:10},calendar:new Map([[1,1]]),
  tools:[['codex',20],['other',10]],totals:new Map([['codex',20]]),total:30
};
const lang='en',t=k=>k,pct=n=>String(n);
class Option { constructor(label,value){ this.value=value; } }
const page={replaceChildren(...options){this.keys=options.map(o=>o.value)}};
const nodes={page,allowtools:{checked:false},format:{value:'red'}};
const $=id=>nodes[id]??={};
refresh=()=>{};
connectSharing();
updateCards();
assert.equal(page.value,'Style');
assert.deepEqual(page.keys,['Style','Overlap','Lineup','Card','Identity']);
nodes.allowtools.checked=true;
nodes.private.onchange();
assert.equal(page.keys[0],'surprise');
assert.equal(discovery(data)[2],'outside');
page.value='surprise';
page.onchange();
page.value='Identity';
page.onchange();
assert.equal(frames[0],'surprise');
assert.equal(frames.length,5);
nodes.allowtools.checked=false;
nodes.private.onchange();
assert.equal(page.value,'Identity');
assert.equal(frames[0],'Style');
assert(!page.keys.includes('surprise'));
data.calendar.set(2,1).set(3,1);
updateCards();
assert.equal(discovery(data)[2],'daily');
assert.equal(page.keys[0],'surprise');
page.value='surprise';
page.onchange();
data.calendar.clear();
updateCards();
assert.equal(page.value,'Style');
""",
        encoding="utf-8",
    )
    run_node(script)


@needs_node
def test_recap_locales_are_complete(tmp_path):
    script = tmp_path / "locales.cjs"
    script.write_text(
        "const location={search:'?lang=ja'},navigator={language:'en'};\n"
        + (STATIC_DIR / "js/recap-i18n.js").read_text(encoding="utf-8")
        + """
const assert = require('node:assert/strict');
assert.equal(lang,'ja');
for (const [key,translations] of Object.entries(messages)) {
  assert.equal(translations.length,6,key);
  for (const translation of translations) {
    assert.ok(translation.trim(),key);
    const args=s=>(s.match(/[{][0-9][}]/g)||[]).sort();
    assert.deepEqual(args(translation),args(translations[0]),key);
  }
}
""",
        encoding="utf-8",
    )
    run_node(script)


@needs_node
def test_recap_keeps_machines_that_answer(tmp_path):
    """An outdated machine falls back to entries; a dead one is named, not fatal."""
    player = (STATIC_DIR / "recap.html").read_text(encoding="utf-8")
    script = tmp_path / "machines.cjs"
    script.write_text(
        (STATIC_DIR / "js/recap-data.js").read_text(encoding="utf-8")
        + "\nconst assert=require('node:assert/strict');let sources;\n"
        + player[player.index("function projectNames("):player.index("function loadFiles(")]
        + player[player.index("async function readMachines("):player.index("$('backup').onclick=")]
        + """
const row=year=>[year+'-03-01',9,'codex','m',10,1,2,5,1,'a'.repeat(32),0];
const year=path=>path.includes('date_from=2026')?2026:2025;
const current={label:'new',read:async path=>{
  assert.ok(path.includes('replay_groups'));
  assert.ok(!path.includes('include_project_names'));
  return {timezone:'GMT',replay_groups:[row(year(path))]};
}};
const old={label:'old',read:async path=>{
  if(path.includes('replay_groups'))throw Object.assign(Error(),{status:400});
  return {timezone:'GMT',replay_entries:[row(year(path))]};
}};
const dead={label:'dead',read:async()=>{throw Error()}};
const truncated={label:'cut',read:async()=>null};
(async()=>{
 sources=[current,old,dead,truncated];
 const {files,missing}=await readMachines();
 assert.deepEqual(missing,['dead','cut']);
 assert.deepEqual(files.map(f=>f.current.grouped),[true,false]);
 assert.ok(files.every(f=>f.prior.replay.length===1));
 sources=[dead];
 await assert.rejects(readMachines());
})().catch(err=>{console.error(err);process.exitCode=1});
""",
        encoding="utf-8",
    )
    run_node(script)


@needs_node
def test_recap_shows_recorded_project_names(tmp_path):
    player = (STATIC_DIR / "recap.html").read_text(encoding="utf-8")
    personal = (STATIC_DIR / "js/recap-personal.js").read_text(encoding="utf-8")
    script = tmp_path / "names.cjs"
    script.write_text(
        "const assert=require('node:assert/strict');\n"
        + player[player.index("const escapeText"):].split("\n", 1)[0] + "\n"
        + player[player.index("function projectNames("):player.index("function loadFiles(")]
        + personal[personal.index("const aliases="):personal.index("const projectDay=")]
        + """
const row=(tokens,ref)=>['2026-03-01',9,'codex','m',tokens,1,2,5,1,'a'.repeat(32),ref];
const names=p=>validate({timezone:'GMT',replay_groups:[row(5,1),row(6,1),row(7,2),row(3,3),row(3,4),row(9,0)],...p},2026).replay_projects;
assert.deepEqual(names({replay_projects:{1:'tokdash',2:'',3:4}}),{1:'tokdash'});
// Servers without replay_projects: token totals find the name, and a tie stays unnamed.
const ranked=[['tokdash',11],['notes',7],['x',3],['y',3]].map(([project,tokens])=>({project,tokens}));
assert.deepEqual(names({projects:{projects:ranked}}),{1:'tokdash',2:'notes'});
assert.deepEqual(names({projects:{projects:[{tokens:11}]}}),{});
// A saved file keeps its names when it is opened again.
const saved=JSON.parse(JSON.stringify(validate({timezone:'GMT',replay_groups:[row(5,1)],replay_projects:{1:'tokdash'}},2026)));
assert.deepEqual(validate(saved,2026).replay_projects,{1:'tokdash'});

const t=key=>key, data={journey:[{name:'<b>tokdash'},{name:''}]};
assert.equal(projectName(0),'&lt;b&gt;tokdash');
assert.equal(projectName(1),'project 2');
data.journey[1].name='delta_api';
assert.equal(projectName(1),'delta_<wbr>api');
aliases.set(0,'nick');
assert.equal(projectName(0),'nick');
""",
        encoding="utf-8",
    )
    run_node(script)


def test_recap_offers_no_sample_outside_the_demo():
    player = (STATIC_DIR / "recap.html").read_text(encoding="utf-8")
    assert 'id="sample"' not in player
    assert player.count("sampleData()") == 1
    assert "const demo=publicDemo?summarize(sampleData()):null;" in player


def test_dashboard_banner_opens_the_recap():
    dashboard = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert dashboard.index('id="yearRecapBanner"') < dashboard.index("<!-- Top bar -->")
    assert "['bannerRecapLink', 'overviewRecapLink', 'yearRecapLink']" in dashboard
    for key in ("Title", "Text", "Open", "Dismiss"):
        assert dashboard.count(f"        yearRecapBanner{key}: '") == 6
