'use strict';

// Pure recap calculations. Project names stay in the player. Public media never shows them.
const RecapData = (()=>{
function random(seed){
 return () => ((seed = Math.imul(seed,1664525)+1013904223 >>> 0) / 4294967296);
}
// Fictional repositories for the public demo, in the order sampleData numbers them.
const sampleProjects=['atlas-gateway','beacon-console','cinder-ops','delta-api','ember-notes',
 'fjord-index','granite-cli','harbor-web','iris-studio'];
function sampleData(){
 const r=random(4089), replay=[];
 for(let i=0;i<352;i++){
   const date=new Date(Date.UTC(2026,0,i+1)).toISOString().slice(0,10);
   if(r()<.24 && (i<160 || i>181)) continue;

   for(const [key,chance] of [['codex',.35+i/800],['claude',.78-i/650],['opencode',.27],['gemini',.17]]){
     if(r()>chance) continue;
     const n=Math.floor(10000+r()**2*1700000*(date.startsWith('2026-09')?2:1));
     const hour=Math.floor(r()<.45?18+r()*5:7+r()*16);
     const model={codex:i<200?'GPT-5.3 Codex':'GPT-5.5',claude:i<160?'Opus 4.6':'Opus 4.7',gemini:'Gemini 3',opencode:'Kimi K2'}[key];
     const prompt=Math.floor(n*.85);
     replay.push([date,hour,key,model,n,n*(i<185?.000003:.000004),Math.floor(prompt*(.45+i/1000)),prompt,1]);
   }
 }
 const total=replay.reduce((n,row)=>n+row[4],0);
 // Exercise the same project mapping and attribution gaps as live data.
 let day=-1;
 replay.forEach((row,i)=>{
   const first=row[0]!==replay[i-1]?.[0];
   if(first)day++;
   const season=[2,2,3,4,4,5,5,6,6,7,8,9][+row[0].slice(5,7)-1];
   const project=first&&(day%2===0||day===1)?1:i%7?season:0;
   row.push(i.toString(16).padStart(32,'0'),project);
 });
 const replay_projects=Object.fromEntries(sampleProjects.map((name,i)=>[i+1,name]));
 const result=combine([{replay,replay_projects,fixture:true}]);
 result.previous=Math.round(total*.62);
 return result;
}
const rank = map => [...map].sort(([a,x],[b,y])=>y-x || a.localeCompare(b));
const add = (map,k,n) => map.set(k,(map.get(k)||0)+n);
// Project numbers are local to one snapshot. Link two numbers when the snapshots
// share an entry or give the project the same name, as the dashboard tables do.
// Also resolve missing mappings on copies.
function projectLinks(payloads){
 const parent=new Map(), links=new Map(), named=new Map(), names=new Map();
 function root(id){
   while(parent.has(id)){
     const next=parent.get(id);
     if(parent.has(next))parent.set(id,parent.get(next));
     id=next;
   }
   return id;
 }
 function join(map,key,ref){
   const id=root(ref), other=root(map.get(key));
   if(other && other!==id)parent.set(other,id);
   map.set(key,id);
 }
 payloads.forEach((p,machine)=>{
   for(const row of p.replay)if(row[10])join(links,row[9],machine+'-'+row[10]);
   for(const [ref,name] of Object.entries(p.replay_projects||{}))join(named,name,machine+'-'+ref);
 });
 // The first machine names a project that machines call differently.
 for(const [name,ref] of named)if(!names.has(root(ref)))names.set(root(ref),name);
 return {resolve:key=>root(links.get(key)),names};
}
// Servers before the replay_groups facet send one row per entry. Fold those rows the
// way the server does, including the digest, so both kinds match across machines.
function groupEntries(rows){
 const groups=new Map(), digests=new Map();
 for(const row of rows){
   const key=JSON.stringify([...row.slice(0,4),row[10]]);
   const group=groups.get(key);
   if(group)for(let i=4;i<9;i++)group[i]+=row[i];
   else groups.set(key,[...row]);
   digests.set(key,(digests.get(key)||0n)+BigInt('0x'+row[9]));
 }
 for(const [key,row] of groups)row[9]=BigInt.asUintN(128,digests.get(key)).toString(16).padStart(32,'0');
 return [...groups.values()];
}
// Legacy snapshots can match only whole hourly groups.
// Keep multiplicity inside a machine and ignore pricing differences between copies.
function combine(payloads){
 const sources=new Set(payloads.filter(p=>p.replay.length).map(p=>!!p.fixture));
 if(sources.size>1)throw Error('Cannot combine sample and personal histories');
 const widths=new Set(payloads.map(p=>p.replay[0]?.length).filter(Boolean));
 if(widths.size>1)throw Error('Incompatible snapshot formats');
 const {resolve,names}=projectLinks(payloads), projects=new Map();
 const seen=new Map(), byDate=new Map(), models=new Map();
 const buckets=Array.from({length:24},(_,hour)=>({hour,tokens:0}));
 const history=Array.from({length:12},()=>new Map()), costs=Array(12).fill(0);
 let cache=0,prompt=0,duplicates=0,weekend=0;
 for(const p of payloads){
   const local=new Map();
   for(const row of p.replay){
     const [date,hour,tool,model,n,cost,read,input,entries]=row;
     const key=row[9]||JSON.stringify([date,hour,tool,model,n,read,input,entries]);
     add(local,key,1);
     if(local.get(key)<=(seen.get(key)||0)){duplicates++;continue}
     if(!byDate.has(date))byDate.set(date,new Map());
     add(byDate.get(date),tool,n);
     const month=Number(date.slice(5,7))-1;
     const ref=resolve(row[9]);
     if(ref){
       if(!projects.has(ref))projects.set(ref,{name:names.get(ref)||'',tokens:0,days:new Set(),monthly:Array(12).fill(0)});
       const project=projects.get(ref);
       project.tokens+=n;
       project.days.add(date);
       project.monthly[month]+=n;
     }
     add(history[month],model,n);
     add(models,model,n);
     buckets[hour].tokens+=n;
     costs[month]+=cost;
     cache+=read;prompt+=input;
     if([0,6].includes(new Date(date).getUTCDay()))weekend+=n;
   }
   for(const [key,n] of local)seen.set(key,Math.max(n,seen.get(key)||0));
 }
 const tool_days=[...byDate.keys()].sort().map(date=>({date,tokens_by_tool:Object.fromEntries(byDate.get(date))}));
 return {tool_days,hourly:{buckets},models:{ranked:rank(models).map(([model,tokens])=>({model,tokens}))},
   projects:widths.has(11)?{projects:[...projects.values()].map(p=>({...p,days:[...p.days].sort(),active_days:p.days.size}))}:payloads.length===1?payloads[0].projects:null,history,costs,weekend,duplicates,
   cacheShare:prompt?cache/prompt:null,machines:payloads.length,fixture:sources.has(true)};
}

function summarize(payload){
 const totals=new Map(), pairs=new Map(), calendar=new Map();
 const monthly=Array.from({length:12},()=>new Map()), daily=[];
 let streak=0, run=0, last=-2, overlap=0, total=0;
 for(const {date,tokens_by_tool} of payload.tool_days){
   const tools=Object.keys(tokens_by_tool).filter(k=>tokens_by_tool[k]>0).sort();
   if(!tools.length) continue;
   const day=(Date.parse(date)-Date.UTC(2026,0,1))/86400000;
   calendar.set(day,tools.length);
   daily.push({day,tokens:tools.reduce((n,key)=>n+tokens_by_tool[key],0)});
   run=last+1===day?run+1:1;
   last=day;
   streak=Math.max(streak,run);
   if(tools.length>1) overlap++;
   tools.forEach((key,i)=>{
     const n=tokens_by_tool[key];
     total+=n;
     add(totals,key,n);
     add(monthly[Number(date.slice(5,7))-1],key,n);
     for(const second of tools.slice(i+1)) add(pairs,JSON.stringify([key,second]),1);
   });
 }
 if(!total) return null;
 const tools=rank(totals), topPair=rank(pairs)[0];
 const groups=tools.slice(0,5).map(([key])=>[key]);
 if(tools.length>5) groups.push(tools.slice(5).map(([k])=>k));
 const volumes=monthly.map(m=>[...m.values()].reduce((s,n)=>s+n,0));
 const peak=volumes.indexOf(Math.max(...volumes));
 const hours=payload.hourly.buckets.map(h=>h.tokens);
 const leads=monthlyLeads(monthly);
 const models=(payload.history||[]).map(m=>rank(m)[0]?.[0]||null);
 const dedication=Math.max(0,...(payload.projects?.projects||[]).map(p=>p.active_days||0));
 const trends={models,dedication,costs:payload.costs,cacheShare:payload.cacheShare,
   previous:payload.previous,machines:payload.machines||1,duplicates:payload.duplicates||0,
   fixture:!!payload.fixture,weekend:payload.weekend/total};
 const projects=(payload.projects?.projects||[]).map(p=>p.tokens).filter(n=>n>0).sort((a,b)=>b-a);
 const journey=(payload.projects?.projects||[]).filter(p=>p.days?.length).sort((a,b)=>b.tokens-a.tokens);
 const d={...trends,journey,total,groups,totals,tools,monthly,volumes,peak,hours,calendar,daily,streak,overlap,
   leads, projects, records:records(daily,total),
   profile:profile(calendar.size,overlap,tools[0][1]/total,hours,leads.changes,streak),
   pair:topPair && JSON.parse(topPair[0]),pairDays:topPair?.[1],
   model:payload.models.ranked[0]?.model, first:calendar.keys().next().value,last};
 return {...d,...personalize(d,payload.tool_days)};
}

function personalize(d,days){
 const recent=new Map(), counts={startBadge:1,trio:0,polyglot:0,steady:d.streak,century:d.daily.length,anchor:d.dedication};
 for(const {date,tokens_by_tool} of days){
   const day=Date.parse(date)/86400000;
   for(const [key,last] of recent)if(day-last>=7)recent.delete(key);
   const active=Object.keys(tokens_by_tool).filter(k=>tokens_by_tool[k]>0);
   active.forEach(k=>recent.set(k,day));
   counts.trio=Math.max(counts.trio,active.length);
   counts.polyglot=Math.max(counts.polyglot,recent.size);
 }
 const targets={startBadge:1,trio:3,polyglot:7,steady:14,century:100,anchor:30};
 const awards=Object.entries(targets).map(([key,target])=>({key,target,value:counts[key],earned:counts[key]>=target}));
 const discoveries=[];
 function offer(chapter,key,strength){
   if(strength>0)discoveries.push({chapter,key,strength});
 }
 const {peak,median}=d.records;
 if(d.daily.length>=3&&peak.tokens>=2*median)offer('Records','surge',Math.log2(peak.tokens/median));
 if(d.leads.changes)offer('Seasons','switches',Math.sqrt(d.leads.changes)*1.6);
 if(d.pairDays)offer('Overlap','tandem',4*d.pairDays/d.daily.length);
 if(d.streak>=3)offer('Rhythm','run',Math.log2(d.streak)/1.4);
 if(d.dedication>=7)offer('Projects','dedication',Math.log2(d.dedication)/2);
 if(d.daily.length>=7&&d.tools[0][1]/d.total>=.8)offer('Lineup','focus',3*d.tools[0][1]/d.total);
 if(!discoveries.length)offer('Records','firstDay',1);
 const monthlyProjects=Array.from({length:12},(_,i)=>{
   const ranked=d.journey.map((p,id)=>[id,p.monthly[i]]).sort((a,b)=>b[1]-a[1]);
   return ranked[0]?.[1] && ranked[0][1]!==ranked[1]?.[1]?ranked[0][0]:null;
 });
 return {awards,monthlyProjects,discoveries:discoveries.sort((a,b)=>b.strength-a.strength)};
}


function monthlyLeads(monthly){
 const leaders=[], changesByMonth=[];
 let run=0, longest=0, end=-1;
 for(const [i,map] of monthly.entries()){
   const [first,second]=rank(map);
   // An unobserved month or a tie breaks a run. Neither proves a switch.
   const key=first && first[1]!==second?.[1]?first[0]:null;
   const previous=leaders.at(-1);
   if(previous && key && previous!==key) changesByMonth.push(i);
   run=key?(key===previous?run+1:1):0;
   if(run>longest){longest=run;end=i}
   leaders.push(key);
 }
 return {leaders,changes:changesByMonth.length,changesByMonth,longest,end};
}

function records(days,total){
 const sorted=days.map(d=>d.tokens).sort((a,b)=>a-b);
 const mid=Math.floor(days.length/2);
 const median=days.length%2?sorted[mid]:(sorted[mid-1]+sorted[mid])/2;
 const peak=days.reduce((a,b)=>b.tokens>a.tokens?b:a);
 const target=10**Math.floor(Math.log10(total));
 let sum=0;
 const crossing=days.find(d=>(sum+=d.tokens)>=target);
 return {peak,median,target,crossing:crossing.day};
}

function profile(days,overlap,share,hours,changes,streak){
 // Give each observation a plain-language explanation in the player.
 if(days<7) return 'First light';
 if(overlap/days>=.5) return 'The Conductor';
 if(changes>=3) return 'The Explorer';
 const total=hours.reduce((a,b)=>a+b,0);
 const night=hours[22]+hours[23]+hours[0]+hours[1];
 if(total && night/total>=.35) return 'The Night Owl';
 if(share>=.8) return 'The Specialist';
 if(streak>=14) return 'The Regular';
 return 'The All-rounder';
}

return {random,sampleData,rank,summarize,combine,groupEntries};
})();
