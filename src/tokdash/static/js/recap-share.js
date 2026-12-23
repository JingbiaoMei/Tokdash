'use strict';
// Rendering and export stay in the browser. The four opt-ins only affect the public media.
function download(blob,name){
 const link=document.createElement('a');
 link.href=URL.createObjectURL(blob);link.download=name;link.click();
 setTimeout(()=>URL.revokeObjectURL(link.href),30000);
}
function filename(){return 'tokdash-2026'+(data.fixture?'-sample':'')+'-'+lang}
function enabled(key){return $('allow'+key).checked}
// Decode before opening the studio so the very first PNG and video frame
// include the same marks. Only explicit tool disclosure allows drawing them.
const posterLogos=new Map();
async function prepareLogos(){
 await Promise.all(data.tools.slice(0,5).map(async ([key])=>{
   const path=toolLogo(key);
   if(!path||posterLogos.has(path))return;
   const img=new Image();
   img.src=path;
   try{await img.decode();posterLogos.set(path,img)}catch{/* Keep the text label. */}
 }));
}
function details(){
 const values=[];
 if(enabled('tools'))values.push('#1 · '+rawName(data.tools[0][0]));
 if(enabled('Models')&&data.model&&data.model!=='unknown')values.push(data.model);
 if(enabled('Projects')&&data.projects.length)values.push(t('Projects')+' × '+data.projects.length);
 if(enabled('Cost')&&data.costs.some(Boolean))values.push('≈ '+usd(data.costs.reduce((a,b)=>a+b))+' USD');
 return values;
}
function discovery(d){
 const {peak,median}=d.records;
 const peakStory=d.calendar.size>=3&&peak.tokens/median>=1.1;
 if(enabled('tools')&&d.totals.has('codex')&&d.tools.length>1&&(!peakStory||$('format').value!=='red')){
   return [pct(1-d.totals.get('codex')/d.total),t('beyond'),'outside'];
 }
 if(peakStory){
   const ratio=(peak.tokens/median).toLocaleString(lang,{maximumFractionDigits:1});
   return [ratio+'×',t('peakLine'),'daily'];
 }
 return null;
}
function publicBadges(d){
 return d.awards.filter(a=>a.earned&&(a.key!=='anchor'||enabled('Projects'))).reverse().slice(0,3);
}
function backdrop(w,h){
 const canvas=document.createElement('canvas');canvas.width=w;canvas.height=h;
 const c=canvas.getContext('2d');
 const scenery=document.createElement('canvas');scenery.width=w;scenery.height=h;
 landscape(scenery.getContext('2d'),w,h);
 c.filter='hue-rotate('+({aurora:0,iris:58,ember:130}[$('skin').value])+'deg)';
 c.drawImage(scenery,0,0);
 const rays=document.createElement('canvas');rays.width=w;rays.height=h;
 aurora(rays.getContext('2d'),w,h,3.8);
 c.globalAlpha=.72;c.drawImage(rays,0,0);c.globalAlpha=1;c.filter='none';
 c.fillStyle=gradient(c,h,[[0,'#06102777'],[.53,'#030d25ad'],[.72,'#07182c22'],[.94,'#03091bdd']]);
 c.fillRect(0,0,w,h);
 return canvas;
}
// Design in logical pixels so type, guides and spacing stay consistent in every export.
function poster(canvas,back,page,phase=1){
 const c=canvas.getContext('2d'),d=data;
 const wide=canvas.width>canvas.height,tall=canvas.height/canvas.width>1.5;
 const W=wide?1600:1080,H=wide?900:tall?1480:W*canvas.height/canvas.width;
 const unit=canvas.width/W, pad=wide?74:62, inner=W-2*pad;
 const ink='#fffdf3',muted='#c9d7ea',gold='#ffd083',rule='#accde54d';
 const accent=page==='Identity'?styles[d.profile][0]:{aurora:'#89ffe1',ember:'#ffc38e',iris:'#e7baff'}[$('skin').value];
 const colors=[accent,'#beafff',gold,'#75caff','#ff9fbf'];
 const progress=Math.min(1,phase*1.7);
 const {peak,median}=d.records;
 const named=enabled('tools'),isCover=page===frames[0];
 const days=d.calendar.size;
 const hour=d.hours.indexOf(Math.max(...d.hours));
 const clock=String(hour).padStart(2,'0')+':00';
 const date=dayName(d.first)+' — '+dayName(d.last);
 const extra=details().join('   ·   ');
 const label=i=>named?rawName(d.tools[i][0]):'#0'+(i+1);
 const sans='system-ui, sans-serif';
 function write(value,x,y,size,color=ink,width=inner,weight=600,align='left',font=sans){
   c.fillStyle=color;c.textAlign=align;c.textBaseline='middle';
   c.font=weight+' '+size+'px '+font;
   c.fillText(String(value),x,y,width);
 }
 function box(x,y,w,h,r,fill,stroke){
   c.beginPath();c.roundRect(x,y,w,h,r);
   if(fill){c.fillStyle=fill;c.fill()}
   if(stroke){c.lineWidth=1.6;c.strokeStyle=stroke;c.stroke()}
 }
 function mark(index,x,y,size){
   const img=named&&posterLogos.get(toolLogo(d.tools[index][0]));
   if(!img)return 0;
   box(x,y-size/2,size,size,size*.24,'#ffffff');
   const scale=size*.77/Math.max(img.naturalWidth,img.naturalHeight);
   const w=img.naturalWidth*scale,h=img.naturalHeight*scale;
   c.drawImage(img,x+(size-w)/2,y-h/2,w,h);
   return size+10;
 }
 function line(x,y,x2,y2,tint=rule,thickness=1.6){
   c.strokeStyle=tint;c.lineWidth=thickness;
   c.beginPath();c.moveTo(x,y);c.lineTo(x2,y2);c.stroke();
 }
 function star(x,y,r){
   c.fillStyle=gold;
   c.beginPath();c.moveTo(x,y-r);
   for(let j=0;j<4;j++){
     const a=j*Math.PI/2;
     c.quadraticCurveTo(x,y,x+r*Math.cos(a),y+r*Math.sin(a));
   }
   c.fill();
 }
 function sign(x,y,w,h){
   const points=shapes[d.profile].map(([u,v])=>[x+u*w/100,y+v*h/100]);
   c.save();c.shadowBlur=14;c.shadowColor=accent;
   points.slice(0,Math.ceil(points.length*progress)).forEach(([u,v],i)=>{
     if(i)line(...points[i-1],u,v,accent,2.5);
     if(i%3===0)star(u,v,17);
     else box(u-5,v-5,10,10,5,ink);
   });
   c.restore();
 }
 function stats(rows,y){
   const cell=inner/rows.length;
   const size=wide?62:54;
   rows.forEach(([value,key],i)=>{
     const x=pad+cell*(i+.5);
     if(i)line(x-cell/2,y-46,x-cell/2,y+55,rule,2);
     write(value,x,y-14,size,i===0?accent:ink,cell-18,750,'center');
     write(t(key),x,y+42,wide?27:29,muted,cell-22,510,'center');
   });
 }
 function monthly(x,y,w,h,split){
   const col=w/12,max=d.volumes[d.peak];
   const floor=y+h-46;
   for(let i=0;i<4;i++)line(x,floor-i*(h-68)/3,x+w,floor-i*(h-68)/3,rule,1);
   d.monthly.forEach((m,i)=>{
     const width=col*.69,u=x+col*(i+.5),n=d.volumes[i];
     const height=(h-74)*(n/max)*Math.max(0,Math.min(1,progress*1.5-i*.045));
     if(height){
       c.save();
       c.beginPath();c.roundRect(u-width/2,floor-height,width,height,[7,7,0,0]);c.clip();
       if(split){
         let v=floor;
         d.groups.forEach((keys,j)=>{
           const portion=keys.reduce((sum,k)=>sum+(m.get(k)||0),0)/n*height;
           if(portion){c.fillStyle=colors[j]||muted;c.fillRect(u-width/2,v-portion,width,portion+1);v-=portion}
         });
       }else{
         const fade=c.createLinearGradient(0,floor-height,0,floor);
         fade.addColorStop(0,i===d.peak?gold:accent);
         fade.addColorStop(1,i===d.peak?'#ff8b67':'#4388cd');
         c.fillStyle=fade;c.fillRect(u-width/2,floor-height,width,height);
       }
       c.restore();
       if(i===d.peak)star(u,floor-height-16,14);
     }
     write(i+1,u,floor+26,26,i===d.peak?gold:muted,col-2,650,'center');
   });
 }
 function dailyChart(x,y,w,h){
   const floor=y+h-46;
   const height=h-70;
   for(let i=0;i<4;i++)line(x,floor-i*height/3,x+w,floor-i*height/3,rule,1);
   const fade=c.createLinearGradient(0,y,0,floor);
   fade.addColorStop(0,gold);fade.addColorStop(.4,accent);fade.addColorStop(1,'#618fe9');
   const step=w/365;
   for(const {day,tokens} of d.daily){
     if(day>365*progress)break;
     const u=x+day*step,v=height*tokens/peak.tokens;
     c.fillStyle=day===peak.day?gold:fade;
     c.fillRect(u,floor-v,day===peak.day?step*2:step*.91,v);
     if(day===peak.day)star(u+step,floor-v-6,16);
   }
   const medianY=floor-height*median/peak.tokens;
   c.setLineDash([6,5]);line(x,medianY,x+w,medianY,ink,2);c.setLineDash([]);
   const edge=peak.day>182?x:x+w-w*.47;
   const ly=Math.min(floor-29,Math.max(y+31,medianY-34));
   box(edge,ly-24,w*.47,48,11,'#08172cf5',rule);
   write(t('medianDaily')+' · '+compact(median),edge+14,ly,25,ink,w*.47-28);
   for(let i=0;i<12;i++){
     const u=x+(i+.5)*w/12;
     write(i+1,u,floor+26,26,muted,w/12-2,650,'center');
   }
 }
 function calendar(x,y,w,h){
   // Two half-year blocks keep individual days legible at phone width.
   const cell=w/27;
   const row=(h-60)/16;
   for(let half=0;half<2;half++){
     const top=y+half*(row*8+32),start=half?181:0,end=half?365:181;
     const offset=(start+3)%7;
     let prev=-1;
     for(let day=start;day<end;day++){
       const m=new Date(Date.UTC(2026,0,day+1)).getUTCMonth();
       const index=day-start+offset;
       const u=x+Math.floor(index/7)*cell,v=top+32+(index%7)*row;
       if(m!==prev){write(month(m),u,top+8,24,muted,cell*4,600);prev=m}
       const n=d.calendar.get(day);
       const color=n&&day<=365*progress?colors[Math.min(n,3)-1]:'#a2c6ec26';
       box(u,v,cell-5,row-4,4,color);
     }
   }
 }
 function lineup(x,y,w,h){
   const top=d.tools.slice(0,4),total=d.tools[0][1];
   const step=h/top.length;
   top.forEach(([k,n],i)=>{
     const v=y+step*i;
     const tracks=d.monthly.map(m=>m.get(k)||0);
     const mx=Math.max(...tracks);
     const offset=mark(i,x,v+step*.25,Math.min(39,step*.5));
     write(label(i),x+offset,v+step*.25,32,ink,w*.41-offset,650);
     write(compact(n),x+w*.78,v+step*.25,29,muted,w*.2,550,'right');
     write(pct(n/d.total),x+w,v+step*.25,33,colors[i],w*.2,750,'right');
     tracks.forEach((value,j)=>{
       const bh=step*.34*value/mx;
       box(x+w*(.425+j*.012),v+step*.41-bh,w*.009,bh,1.5,colors[i]);
     });
     box(x,v+step*.62,w,step*.17,6,'#a4bdd329');
     box(x,v+step*.62,w*n/total*progress,step*.17,6,colors[i]);
   });
 }
 function clockChart(x,y,w,h){
   const max=d.hours[hour],col=w/24;
   d.hours.forEach((n,i)=>{
     const value=(h-48)*n/max*progress;
     const u=x+col*(i+.5);
     box(u-col*.34,y+h-40-value,col*.68,value,5,i===hour?gold:accent);
     if(i%4===0)write(String(i).padStart(2,'0'),u+4,y+h-12,24,muted,55,550,'center');
   });
   line(x,y+h-40,x+w,y+h-40);
 }
 c.drawImage(back,0,0);
 c.save();
 c.translate(0,tall?(canvas.height-H*unit)*.38:0);
 c.scale(unit,unit);
 const header=wide?82:86;
 const bottom=H-62;
 box(pad,header-33,66,66,14,ink);
 c.drawImage($('logo'),pad+7,header-28,52,55);
 write('Tokdash',pad+84,header,43,ink,205,760);
 line(pad+300,header-19,pad+300,header+19);
 write('2026  /  '+t('Intro'),pad+329,header,32,accent,wide?480:315,680);
 if(d.fixture){
   box(W-pad-148,header-26,148,52,26,'#11273f',rule);
   write(t('sample'),W-pad-74,header,25,ink,124,600,'center');
 }
 const contentTop=wide?174:148, contentBottom=wide?595:H*.685;
 const heroH=wide?contentBottom-contentTop:H*.23;
 const leftWidth=wide?inner*.445:inner;
 const x=wide?pad+inner*.482:pad;
 const y=wide?contentTop:contentTop+heroH+12;
 const w=wide?inner*.518:inner, h=contentBottom-y;
 const share=pct(d.overlap/days);
 let heading,sub,kicker,title,detail,metrics,story;
 const dayStats=[days,'days'],totalStats=[compact(d.total),'tokens'],toolStats=[d.tools.length,'tools'];
 const streakStats=[d.streak,'streak'],mixStats=[d.overlap,'mix'];
 const peakStats=[month(d.peak),'peak'];
 if(isCover){
   [heading,sub,story]=page==='surprise'?discovery(d):
     [t(d.profile),t('myTotal',compact(d.total),days),'style'];
   if(story==='daily'){
     kicker=dayName(peak.day)+'   /   '+t('busiest');
     title=t('byDay');detail=compact(peak.tokens)+'  ↑';
   }else if(story==='outside'){
     kicker=t('hook');
     title=t('shareByTool');detail=compact(d.total)+' '+t('tokens');
   }else{
     kicker=t('Style');
     title=t('race');detail=month(d.peak)+'   ·   '+compact(d.volumes[d.peak]);
   }
   metrics=[totalStats,dayStats,toolStats,streakStats];
 }else if(page==='Overlap'){
   heading=share;sub=t('myMix',d.overlap,days);kicker=t('mix');
   title=t('Overlap');
   detail=days+' '+t('days');
   const counts=[0,0,0];
   for(const count of d.calendar.values())counts[Math.min(count,3)-1]++;
   metrics=counts.map((count,i)=>[count,['one','two','three'][i]]);
 }else if(page==='Lineup'){
   heading=String(d.tools.length);sub=t('tools');kicker=t('shareByTool');
   title=t('tokens');detail=compact(d.total);
   metrics=[dayStats,mixStats,peakStats,streakStats];
 }else{
   heading=compact(Math.round(d.total*progress));sub=t('tokens');kicker=t(d.profile);
   title=t('peakHour');detail=clock;
   metrics=[dayStats,toolStats,mixStats,streakStats];
 }
 const isName=story==='style';
 const heroWidth=leftWidth*(wide||isName?1:.70);
 const bigSize=wide?176:Math.min(186,heroH*.57);
 const start=contentTop+heroH*.094;
 const mid=contentTop+heroH*.488;
 const no=frames.indexOf(page)+1;
 const statsY=bottom-(wide?135:144);
 if(page==='Identity'){
   metrics=[totalStats,dayStats,toolStats,streakStats];
   const large=!wide&&H>1200;
   const size=wide?468:large?494:364;
   const area=inner-size+10;
   const offset=large?64:0;
   const proof={
     'The Conductor':t('overlap',share),'The Explorer':t('switches',d.leads.changes),
     'The Night Owl':t('late'),'The Specialist':t('focus',pct(d.tools[0][1]/d.total)),
     'The Regular':t('run',d.streak),'First light':t('sparse'),
     'The All-rounder':t('myMix',d.overlap,days)
   }[d.profile];
   portrait(c,d.profile,W-pad-size+12,wide?134:143+offset,size,phase===1?0:phase*3);
   write(t('Identity')+'   /   2026',pad,202+offset,31,accent,area,680);
   const name=t(d.profile);
   heading=name;sub=proof;kicker=t('Identity');title='';detail='';
   const words=large&&name.includes(' ')?[name.split(' ')[0],name.slice(name.indexOf(' ')+1)]:[name];
   words.forEach((v,i)=>write(v,pad-4,offset+(words.length>1?300+i*104:317),wide?126:113,ink,area,'italic','left','Georgia,serif'));
   const base=large?565:402;
   const proofWidth=area-4;
   c.font='540 30px '+sans;
   if(large&&c.measureText(proof).width>proofWidth){
     const n=Math.floor(proof.length/2),split=lang==='zh'?proof.indexOf('，')+1:proof.indexOf(' ',n);
     const half=split>0&&split<proof.length*.72?split:n;
     write(proof.slice(0,half),pad,base-22,30,ink,proofWidth,540);
     write(proof.slice(half).trim(),pad,base+14,30,ink,proofWidth,540);
   }else write(proof,pad,base,wide?35:30,ink,proofWidth,540);
   write(t('compare'),pad,base+58,wide?34:32,accent,area,690);
   const by=wide?522:large?742:514;
   const bw=wide?area:inner;
   const badges=publicBadges(d);
   const width=bw/badges.length;
   badges.forEach(({key},i)=>{
     const x=pad+width*i;
     box(x,by,width-12,80,40,'#06162ce8',accent+'aa');
     write(badgeMarks[d.awards.findIndex(a=>a.key===key)],x+43,by+40,39,gold,48,600,'center');
     write(t(key),x+79,by+41,wide?28:32,ink,width-110,670);
   });
   if(!wide){
     const y=by+(large?117:95);
     box(pad,y,inner,statsY-y-(large?100:83),30,'#06162ce8',rule);
     write(t('race'),pad+30,y+39,29,ink,inner*.57);
     write(month(d.peak)+' · '+compact(d.volumes[d.peak]),W-pad-30,y+39,29,gold,inner*.34,680,'right');
     monthly(pad+30,y+59,inner-60,statsY-y-(large?176:155),true);
   }
 }else{
 write(kicker,pad,start,wide?34:36,accent,leftWidth*.88,680);
 write(heading,pad-6,mid,isName?bigSize*.72:bigSize,ink,heroWidth,isName?'italic':'820','left',isName?'Georgia,serif':sans);
 if(!wide&&!isName)sign(pad+inner*.68,contentTop+heroH*.05,inner*.34,heroH*.68);
 if(wide&&page==='Lineup')sign(pad+leftWidth*.33,mid-115,leftWidth*.63,215);
 write(sub,pad,contentTop+heroH*.87,wide?36:39,ink,leftWidth,560);
 // Keep the landscape visible between the chart and the year totals.
 box(x,y,w,h,32,'#06162ce8','#b9efff55');
 const inset=wide?30:37;
 const chartX=x+inset,chartW=w-2*inset;
 const titleY=y+Math.min(58,h*.12);
 write(title,chartX,titleY,wide?29:34,ink,chartW*.58,660);
 write(detail,chartX+chartW,titleY,wide?29:34,gold,chartW*.40,720,'right');
 const startY=titleY+Math.min(50,h*.10),chartH=y+h-startY-22;
 if(isCover){
   if(story==='outside')lineup(chartX,startY,chartW,chartH);
   else if(story==='daily')dailyChart(chartX,startY,chartW,chartH);
   else monthly(chartX,startY,chartW,chartH,true);
 }else if(page==='Overlap'){
   calendar(chartX,startY,chartW,chartH);
 }else if(page==='Lineup'){
   if(d.tools.length<3){
     const rowsH=chartH*.5;
     lineup(chartX,startY,chartW,rowsH);
     monthly(chartX,startY+rowsH,chartW,chartH-rowsH,true);
   }else lineup(chartX,startY,chartW,chartH);
 }else{
   const count=4,col=chartW/count;
   const band=chartH*.22;
   for(let i=0;i<count;i++){
     const n=d.hours.slice(i*6,i*6+6).reduce((a,b)=>a+b,0);
     const u=chartX+col*(i+.5);
     write(pct(n/d.total),u,startY+band*.36,wide?32:38,ink,col-5,710,'center');
     write(['00–06','06–12','12–18','18–24'][i],u,startY+band*.36+37,23,muted,col-5,550,'center');
   }
   clockChart(chartX,startY+band+34,chartW,chartH-band-34);
 }
 }
 const fade=c.createLinearGradient(0,statsY-150,0,statsY+70);
 fade.addColorStop(0,'#030e2000');fade.addColorStop(.52,'#030e20d6');fade.addColorStop(1,'#030e20f5');
 c.fillStyle=fade;c.fillRect(0,statsY-150,W,H-statsY+400);
 stats(metrics,statsY);
 if(page==='Overlap'){
   for(let i=0;i<3;i++)box(pad+inner/3*(i+.5)-34,statsY-68,68,8,4,colors[i]);
 }
 line(pad,statsY+86,W-pad,statsY+86);
 const end=bottom+10;
 if(extra){
   const offset=mark(0,pad,end-22,30);
   write(extra,pad+offset,end-22,wide?24:25,accent,inner*.82-offset,550);
 }
 write(date,pad,extra?end+16:end,wide?25:26,muted,inner*.54,550);
 write(wide?'#Tokdash':'0'+no+'  /  0'+frames.length,W-pad,end,27,accent,inner*.20,650,'right');
 if(phase<1){
   const u=phase*W*1.4-W*.2,v=H*(.51-.37*phase);
   const trail=c.createLinearGradient(u-170,v+80,u,v);
   trail.addColorStop(0,'#ffffff00');trail.addColorStop(1,ink);
   polygon(c,trail,[[u-170,v+80],[u,v-2],[u,v+2]]);
   glow(c,u,v,13,'#fffada');
 }
 c.restore();
 if(canvas===$('preview')){
   const summary=[d.fixture?t('sample'):'',kicker,heading,sub,title,detail,extra];
   canvas.setAttribute('aria-label',summary.filter(Boolean).join(' · '));
 }
}
// The first frame remembers the chosen cover when previewing another card.
const frames=['surprise','Overlap','Lineup','Card','Identity'];
function updateCards(){
 const page=$('page'),current=page.value;
 if(!data)return;
 const covers=discovery(data)?['surprise','Style']:['Style'];
 if(!covers.includes(frames[0]))frames[0]='Style';
 const labels={Overlap:'Overlap',Lineup:'shareByTool',Card:'Rhythm',Identity:'Identity'};
 page.replaceChildren(
   ...covers.map(key=>new Option(t('hookChoice')+' · '+t(key),key)),
   ...frames.slice(1).map(key=>new Option(t(labels[key]),key))
 );
 page.value=frames.includes(current)?current:frames[0];
}
function refresh(){
 const canvas=$('preview'),format=$('format').value;
 const [w,h]={red:[1080,1440],X:[1600,900],square:[1200,1200],wide:[1920,1080]}[format];
 canvas.width=w;canvas.height=h;
 $('studio').style.setProperty('--aspect',w/h);
 poster(canvas,backdrop(w,h),$('page').value);
 $('studioStatus').textContent='';
}
async function openStudio(){
 if(!data)return;
 cancelLoad();
 pause();
 const snapshot=data;
 try{
   await Promise.all([$('logo').decode(),prepareLogos()]);
   if(data!==snapshot||pending||document.querySelector('dialog[open]'))return;
   updateCards();refresh();$('studio').showModal();
 }
 catch{$('notice').textContent=t('fail')}
}
function png(canvas){return new Promise((ok,fail)=>canvas.toBlob(blob=>blob?ok(blob):fail()))}
// PNGs are already compressed. Store them in one portable ZIP without a CDN.
function archive(files){
 const chunks=[],directory=[];
 let offset=0;
 function fields(...values){
   const buffer=new Uint8Array(values.reduce((n,[size])=>n+size,0)),view=new DataView(buffer.buffer);
   let pos=0;
   for(const [size,n] of values){view['setUint'+size*8](pos,n,true);pos+=size}
   return buffer;
 }
 for(const [name,bytes] of files){
   const key=new TextEncoder().encode(name);
   let crc=-1;
   for(const byte of bytes){
     crc^=byte;
     for(let i=0;i<8;i++)crc=(crc>>>1)^((crc&1)?0xedb88320:0);
   }
   const shared=[[2,20],[2,0],[2,0],[2,0],[2,33],[4,~crc],[4,bytes.length],[4,bytes.length],[2,key.length],[2,0]];
   const header=fields([4,0x04034b50],...shared);
   chunks.push(header,key,bytes);
   directory.push(fields([4,0x02014b50],[2,20],...shared,[2,0],[2,0],[2,0],[4,0],[4,offset]),key);
   offset+=header.length+key.length+bytes.length;
 }
 const end=fields([4,0x06054b50],[4,0],[2,files.length],[2,files.length],[4,directory.reduce((n,b)=>n+b.length,0)],[4,offset],[2,0]);
 return new Blob([...chunks,...directory,end],{type:'application/zip'});
}
async function pack(){
 const canvas=document.createElement('canvas');canvas.width=1080;canvas.height=1440;
 // Detached export canvases need the preview's language for CJK glyph selection.
 canvas.lang=lang;
 const back=backdrop(1080,1440),files=[];
 for(const page of frames){
   poster(canvas,back,page);
   files.push(['0'+(files.length+1)+'-'+page+'.png',new Uint8Array(await (await png(canvas)).arrayBuffer())]);
 }
 download(archive(files),filename()+'.zip');
}
async function movie(){
 const canvas=document.createElement('canvas');canvas.width=720;canvas.height=1280;
 canvas.lang=lang;
 const back=backdrop(720,1280);
 poster(canvas,back,frames[0],0);
 const stream=canvas.captureStream(25);
 const withAudio=audio&&audio.state==='running';
 const types=withAudio?['video/mp4;codecs=avc1.42001f,mp4a.40.2','video/webm;codecs=vp9,opus']:
   ['video/mp4;codecs=avc1.42001f','video/mp4','video/webm;codecs=vp9','video/webm'];
 const type=types.find(t=>MediaRecorder.isTypeSupported(t));
 const sound=withAudio?audio.createMediaStreamDestination():null;
 if(sound)stream.addTrack(sound.stream.getAudioTracks()[0]);
 const recorder=new MediaRecorder(stream,{mimeType:type,videoBitsPerSecond:4500000});
 const chunks=[];
 const done=new Promise((ok,fail)=>{
   recorder.ondataavailable=e=>{if(e.data.size)chunks.push(e.data)};
   recorder.onstop=ok;recorder.onerror=fail;
 });
 try{
   recorder.start();
   const start=performance.now();
   let last=-1;
   await new Promise((resolve,reject)=>{
     function draw(now){
       try{
       const step=Math.max(0,Math.min(frames.length-.001,(now-start)/3000));
       if(sound&&last!==Math.floor(step)){
         last=Math.floor(step);chime(last,sound);
       }
       poster(canvas,back,frames[Math.floor(step)],step%1);
       $('studioStatus').textContent=t('record')+' · '+Math.floor(step*100/frames.length)+'%';
       if(step>=frames.length-.001)resolve();else requestAnimationFrame(draw);
       }catch(e){reject(e)}
     }
     requestAnimationFrame(draw);
   });
   if(recorder.state==='recording')recorder.stop();
   await done;
   if(!chunks.length)throw Error();
   download(new Blob(chunks,{type:recorder.mimeType}),filename()+(type.includes('mp4')?'.mp4':'.webm'));
 }finally{stream.getTracks().forEach(track=>track.stop())}
}
function connectSharing(){
 $('share').onclick=openStudio;
 const studio=$('studio');
 $('skin').onchange=refresh;
 $('private').onchange=()=>{updateCards();refresh()};
 $('format').onchange=refresh;
 $('page').onchange=()=>{
   const page=$('page').value;
   if(page==='surprise'||page==='Style')frames[0]=page;
   refresh();
 };
 for(const [id,action] of Object.entries({movie,zip:pack,png:async()=>download(await png($('preview')),filename()+'-'+$('page').value+'.png')})){
   $(id).onclick=async()=>{
     const nodes=studio.querySelectorAll('button,input,select');
     nodes.forEach(el=>el.disabled=true);
     studio.oncancel=e=>e.preventDefault();
     try{await action();$('studioStatus').textContent='✓'}
     catch{$('studioStatus').textContent=t('fail')}
     finally{nodes.forEach(el=>el.disabled=false);studio.oncancel=null}
   };
 }
}
