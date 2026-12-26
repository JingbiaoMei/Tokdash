'use strict';
// A separate palette and silhouette for each style. The player and every export
// draw the same vector artwork, including the reduced-motion still.
const styles={
 'First light':['#ffe289','#ff895f','seed'],
 'The Conductor':['#79ffe0','#9281ff','music'],
 'The Explorer':['#ffbc74','#ff7369','compass'],
 'The Night Owl':['#cfb0ff','#746dff','owl'],
 'The Specialist':['#87ddff','#467fff','lens'],
 'The Regular':['#ff989d','#ec528c','runner'],
 'The All-rounder':['#bef989','#2edbbc','planet']
};
function portrait(c,name,x,y,size,time=0){
 const [a,b,kind]=styles[name],ink='#081633',white='#fffae7',gold='#ffd276';
 c.save();c.translate(x,y);c.scale(size/400,size/400);
 c.lineJoin='round';c.lineCap='round';
 function path(fill,stroke,width=4){
   if(fill){c.fillStyle=fill;c.fill()}
   if(stroke){c.lineWidth=width;c.strokeStyle=stroke;c.stroke()}
 }
 function oval(x,y,r,h,fill,stroke,width,angle=0){
   c.beginPath();c.ellipse(x,y,r,h,angle,0,Math.PI*2);path(fill,stroke,width);
 }
 function draw(d,fill,stroke,w){c.beginPath();const p=new Path2D(d);
   if(fill){c.fillStyle=fill;c.fill(p)}
   if(stroke){c.lineWidth=w;c.strokeStyle=stroke;c.stroke(p)}
 }
 function shine(x,y,r,col){
   c.save();c.translate(x,y);c.scale(r,r);
   draw('M0 -1Q.1 -.1 .78 0Q.1 .1 0 1Q-.1 .1 -.78 0Q-.1 -.1 0 -1',col);
   c.restore();
 }
 const metal=c.createLinearGradient(90,110,282,296);
 metal.addColorStop(0,white);metal.addColorStop(.46,a);metal.addColorStop(1,b);
 const halo=c.createRadialGradient(204,188,30,200,200,195);
 halo.addColorStop(0,b+'ac');halo.addColorStop(1,b+'00');
 oval(200,200,195,195,halo);
 oval(200,200,160,160,ink+'a0',a+'88',1.8);
 c.save();c.translate(200,200);c.rotate(time*.12);
 for(let i=0;i<60;i++){
   c.rotate(Math.PI/30);
   draw(i%5?'M0 166v3':'M0 164v10',null,i%5?a+'80':white,i%5?1.6:3);
 }
 c.restore();
 oval(200,205,195,79,null,a,2,-.37);
 for(let i=0;i<9;i++){
   const k=i*2.4+time*.05;
   shine(200+Math.cos(k)*(i%2?184:140),200+Math.sin(k)*(i%2?184:140),6+i%4*3,i%2?white:gold);
 }
 c.translate(0,Math.sin(time*2)*4);
 if(kind==='runner'||kind==='compass')draw('M166 283Q71 220 9 271L57 279 39 320Q80 286 160 326',b,ink,6);
 draw('M104 320Q116 259 200 258T296 320Q198 398 104 320Z',metal,ink,7);
 draw('M142 297L162 346Q200 361 238 346L258 297',ink);
 draw('M181 320l-9 7 9 6m38-13 9 7-9 6m-15-16-9 19',null,a,4);
 draw('M116 255Q200 279 284 255L279 292Q206 323 121 292Z',b,ink,6);
 if(kind==='seed'){
   draw('M199 132Q139 122 139 61Q200 60 199 112Q207 40 270 44Q271 112 199 115Z',a,ink,6);
 }else if(kind==='owl'){
   draw('M91 180L73 68 180 121H221L327 68 309 182Z',metal,ink,6);
 }else if(kind==='runner'){
   draw('M154 128L127 39 188 85 194 43 244 117Z',gold,ink,6);
 }else{
   draw('M200 119L216 66',null,a,7);
   oval(216,66,14,14,gold,ink,5);oval(212,62,4,4,white);
 }
 if(kind==='music')draw('M71 202C70 32 327 32 329 202',null,b,19);
 oval(200,193,118,101,metal,ink,7);
 for(const side of [-1,1]){
   oval(200+side*115,209,22,kind==='music'?48:32,b,ink,6);
   oval(200+side*120,205,8,21,a);
   if(kind==='runner')draw(side<0?'M95 211L37 148 87 164 59 121 107 151Z':'M305 211L363 148 313 164 341 121 293 151Z',a,ink,5);
 }
 draw('M113 159Q128 134 194 141Q272 130 289 162C329 255 256 271 200 271C108 271 80 220 113 159Z',ink,white,4);
 draw('M122 180Q144 138 219 153Q162 158 122 202Z','#ffffff24');
 if(kind==='owl')draw('M97 142L197 184 303 142 267 182 199 205 122 179Z',metal);
 const blink=time%4.5>4.32;
 for(const x of [156,244]){
   if(kind==='owl')oval(x,209,37,37,ink,gold,5);
   oval(x,207,12,blink?2:22,a);
   if(!blink)oval(x-3,197,5,6,white);
   oval(x+(x<200?-17:17),234,10,4,'#ffa5ac');
 }
 draw(kind==='owl'?'M190 224L200 241 210 224Z':'M188 231Q200 244 212 231',kind==='owl'?gold:null,gold,4);
 if(kind==='lens'){
   oval(244,207,47,47,'#278ffb44',a,7);
   draw('M244 152v18m0 74v18m-55-55h18m74 0h18',null,white,4);
   shine(268,182,17,white);
 }
 if(kind==='music'){
   c.save();c.translate(302,298);c.rotate(.35+.16*Math.sin(time*3));
   draw('M0 21V-133',null,white,5);shine(0,-133,19,gold);c.restore();
   draw('M47 148V99L91 87V133',null,gold,7);
   oval(37,148,14,10,gold);oval(81,133,14,10,gold);
 }
 if(kind==='compass'){
   oval(298,285,49,49,ink,gold,6);
   c.save();c.translate(298,285);c.rotate(.55+.35*Math.sin(time));
   draw('M-14 0L0 -43 14 0Z',white);draw('M-14 0L0 43 14 0Z',b);c.restore();
   oval(298,285,6,6,gold);
 }
 if(kind==='planet'){
   oval(297,287,39,39,metal,ink,5);
   oval(297,287,63,14,null,gold,6,-.38+Math.sin(time)*.15);
   oval(68,115,15,15,gold);
 }
 shine(94,276,24,a);shine(286,107,19,white);
 c.restore();
}
function drawPlayerPortrait(time=0){
 const canvas=$('portrait');
 if(!canvas)return;
 const c=canvas.getContext('2d');
 c.clearRect(0,0,800,800);
 portrait(c,data.profile,0,0,800,time);
}

function highlight(d,key){
 switch(key){
 case 'surge':return dayName(d.records.peak.day)+' · '+t('median',(d.records.peak.tokens/d.records.median).toLocaleString(lang,{maximumFractionDigits:1}));
 case 'tandem':return t('pair',...d.pair.map(rawName),d.pairDays);
 case 'dedication':return t(key,d.dedication);
 case 'focus':return t(key,pct(d.tools[0][1]/d.total));
 case 'run':return t(key,d.streak);
 case 'switches':return t(key,d.leads.changes);
 default:return t('first')+' · '+dayName(d.first);
 }
}
const badgeMarks=['✦','△','✳','ϟ','✷','⚓'];
function badgeGrid(d){
 return '<div class="badges">'+d.awards.map(({key,earned,value,target},i)=>
   '<div class="badge '+(earned?'earned':'')+'" style="--metal:'+palette[i]+'">'+
   '<span aria-hidden="true">'+badgeMarks[i]+'</span><b>'+t(key)+'</b><small>'+t(key+'Rule')+'</small>'+
   '<strong>'+(earned?'✓ ':'')+value+' / '+target+'</strong></div>').join('')+'</div>';
}
const aliases=new Map();
// Files saved before names were included have none.
const recordedName=i=>data.journey[i].name||t('project')+' '+(i+1);
// Long names wrap at a separator before they break inside a word.
const projectName=i=>escapeText(aliases.get(i)||recordedName(i)).replace(/[_.\/]/g,'$&<wbr>');
const projectDay=date=>(Date.parse(date)-Date.UTC(2026,0,1))/86400000;
function projectPanel(d){
 const list=d.journey;
 const span=p=>projectDay(p.days.at(-1))-projectDay(p.days[0]);
 const rows=[['firstProject',p=>-projectDay(p.days[0])],['longProject',p=>p.active_days],['longSpan',span]];
 const events=rows.map(([key,score])=>{
   const best=list.reduce((a,b)=>score(b)>score(a)?b:a);
   const from=dayName(projectDay(best.days[0])),to=dayName(projectDay(best.days.at(-1)));
   const detail=key==='firstProject'?from:key==='longProject'?best.active_days:from+' – '+to;
   return '<div class="row"><span>'+t(key)+'</span><b>'+projectName(list.indexOf(best))+' · '+detail+'</b></div>';
 });
 return '<div class="journey">'+events.join('')+'</div><h3>'+t('obsessions')+'</h3><div class="months">'+
  d.monthlyProjects.map((id,i)=>'<div><b>'+month(i)+'</b>'+(id===null?'—':projectName(id))+'</div>').join('')+'</div>';
}
function editAliases(){
 cancelLoad();
 pause();
 const fields=$('aliasFields');
 fields.replaceChildren();
 data.journey.forEach((p,i)=>{
   const label=document.createElement('label'),input=document.createElement('input');
   label.textContent=recordedName(i)+' · '+compact(p.tokens);
   input.type='text';input.maxLength=24;input.autocomplete='off';input.spellcheck=false;input.value=aliases.get(i)||'';
   input.oninput=()=>{aliases.set(i,input.value.trim());render()};
   label.append(input);fields.append(label);
 });
 $('namesDialog').showModal();
}
function resetPersonal(){
 aliases.clear();
 $('aliasFields').replaceChildren();
 $('letterText').textContent=$('promptText').textContent=$('aiText').textContent='';
}
function openLetter(){
 cancelLoad();
 pause();
 const d=data;
 const intro=d.fixture?'['+t('sample')+']\n\n':'';
 const highlights=d.discoveries.filter(x=>x.key!=='firstDay').slice(0,2).map(x=>highlight(d,x.key));
 $('letterText').textContent=intro+[t('dear'),t('opening',dayName(d.first),dayName(d.last),d.daily.length),
   highlights.join(' '),t('closing',dayName(d.records.peak.day)),'— Tokdash · 2026'].filter(Boolean).join('\n\n');
 // Fixed vocabulary and counts only. No strings from an imported snapshot.
 const language={en:'English',zh:'Simplified Chinese',ja:'Japanese',ko:'Korean',es:'Spanish',pt:'Portuguese'}[lang];
 const context={
   'First light':'I have just started tracking my coding habits.',
   'The Conductor':'I often use different coding tools on the same day.',
   'The Explorer':'My most-used coding tool changed several times over the year.',
   'The Night Owl':'A large share of my coding activity happened late at night.',
   'The Specialist':'Most of my coding activity was in a single tool.',
   'The Regular':'I had a sustained run of consecutive coding days.',
   'The All-rounder':'I divided my coding activity among different tools.'
 }[d.profile];
 $('systemText').textContent='You are a thoughtful writing partner. Be concise and curious. Respond in two or three sentences. Avoid lists, advice, greetings, and signatures.';
 $('promptText').textContent=context+' Write the body of a personal year-end note to me. Reflect on this coding habit, then ask a specific question about it. Respond in '+language+'.';
 $('aiText').textContent=$('aiStatus').textContent='';
 $('aiPanel').open=false;
 $('letter').showModal();
}
function setupLetter(){
 let pending;
 $('letter').onclose=()=>pending?.abort();
 $('saveLetter').onclick=()=>{
   const letter=$('aiText').textContent||$('letterText').textContent;
   download(new Blob([letter],{type:'text/plain;charset=utf-8'}),filename()+'-letter.txt');
 };
 $('generate').onclick=async()=>{
   const model=$('modelName').value.trim();
   if(!model || /cloud/i.test(model)){$('aiStatus').textContent=t('noModel');return}
   const request=pending=new AbortController();
   const timer=setTimeout(()=>request.abort(),90000);
   $('generate').disabled=true;
   $('aiStatus').textContent=t('localAI')+' …';
   $('aiText').textContent='';
   try{
     const response=await fetch('http://127.0.0.1:11434/v1/chat/completions',{
       method:'POST',credentials:'omit',referrerPolicy:'no-referrer',redirect:'error',
       headers:{'Content-Type':'application/json'},signal:request.signal,
       body:JSON.stringify({model,stream:false,temperature:0.25,max_tokens:300,messages:[{role:'system',content:$('systemText').textContent},{role:'user',content:$('promptText').textContent}]})
     });
     if(!response.ok)throw Error();
     const choice=(await response.json()).choices[0];
     const result=choice.message.content.trim();
     if(request.signal.aborted||choice.finish_reason==='length'||!result||/\[.+?\]/.test(result)||
       /[0-9]/.test(result))throw Error();
     $('aiStatus').textContent=t('localAI');
     $('aiText').textContent=(data.fixture?'['+t('sample')+']\n\n':'')+[t('dear'),t('opening',dayName(data.first),dayName(data.last),data.daily.length),
       data.discoveries.filter(x=>x.key!=='firstDay').slice(0,2).map(x=>highlight(data,x.key)).join(' '),result].filter(Boolean).join('\n\n')+'\n\n— Tokdash · 2026';
   }catch{
     $('aiStatus').textContent=t('noModel');
   }finally{
     clearTimeout(timer);
     $('generate').disabled=false;
   }
 };
}
