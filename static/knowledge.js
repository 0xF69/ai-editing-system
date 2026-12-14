// The catalog is read from the user's video vault when a task or reference desk is opened.
let kb={notes:[],references:[]},kbRequest=0;
function refill(id,rows,blank) {
 const el=$(id), saved=el.value, old=el.selectedOptions[0]?.textContent;
 if(saved&&old&&!rows.some(x=>x.id===saved))rows=[{id:saved,title:old},...rows];
 el.innerHTML='<option value="">'+blank+'</option>'+rows.map(n=>`<option value="${esc(n.id)}">${esc(n.title)}</option>`).join('');
 el.value=rows.some(x=>x.id===saved)?saved:'';
}
async function loadKnowledge(query=''){
 const seq=++kbRequest,data=await api('/api/knowledge?q='+encodeURIComponent(query));
 if(seq!==kbRequest)return;
 kb=data;
 $('vaultState').textContent=kb.available?'已连接视频号知识库':'知识库目录不可用';
 for(const [id,g] of [['kbProduct','商品'],['kbTemplate','制作模板'],['kbCase','案例']]){
  refill(id,kb.notes.filter(n=>n.group===g).map(n=>n.title.startsWith('逐镜 ')?{...n,title:'逐镜报告 · '+(kb.references.find(r=>r.note===n.id)?.path.split('/').pop()||n.title)}:n),'可选');
 }
 showNotes();showRefs();suggestNotes();
 $('recentNotes').innerHTML=(state.tasks||[]).flatMap(t=>(t.history||[]).filter(h=>h.synced).map(h=>`<p><a href="${esc(h.url)}">${esc(h.note)} ↗</a></p>`)).slice(0,12).join('')||'暂无记录';
}
function showNotes(){
 const rows=kb.notes.filter(n=>!n.title.startsWith('逐镜 '));
 $('noteRows').innerHTML=rows.map(n=>`<button type="button" data-read="${esc(n.id)}"><small>${esc(n.group)}</small> ${esc(n.title)}</button>`).join(' ')||'未找到对应笔记';
}
function showRefs(){
 $('refRows').innerHTML=kb.references.map(r=>`<div class="ref-row"><span><strong>${esc(r.path.split('/').pop())}</strong>　${r.duration.toFixed(1)} 秒 · 上游 ${r.shots} 镜</span><button data-shots="${esc(r.sha)}">看分镜</button></div>`).join('')||'<p>还没有已登记的逆向报告，可输入本地参考片路径。</p>';
}
function suggestNotes(){
 const selected=kb.notes.find(n=>n.id===$('kbProduct').value);
 const c=kb.notes.find(n=>n.id===$('kbCase').value);
 const relatives=new Set([...(selected?.links||[]),...(c?.links||[]),selected?.title,c?.title]);
 $('kbSuggestions').innerHTML=kb.notes.filter(n=>n.group==='制作模板'&&(relatives.has(n.title)||n.links.some(t=>t===selected?.title||t===c?.title))).map(n=>`<button type="button" data-template="${esc(n.id)}">${esc(n.title)}</button>`).join(' ');
 const current=kb.notes.find(n=>n.id===$('kbTemplate').value);
 $('templateHint').innerHTML=current?`准备引用这一版（${esc(current.hash.slice(0,12))}） <button type="button" data-read="${esc(current.id)}">读模板</button>`:'';
}
function showDialog(title,html){
 $('knowledgeDialogTitle').textContent=title;$('knowledgeDialogBody').innerHTML=html;
 if(!$('knowledgeDialog').open)$('knowledgeDialog').showModal();
}
async function inspectShots(id){
 const r=await api('/api/reference/'+id+'/shots'),base='/api/reference/'+id+'/';
 const speech=(r.speech_examples||[]).map(s=>`<tr><td><a href="${base}original#t=${Number(s.start)},${Number(s.end)}" target="_blank">${esc(s.start)}–${esc(s.end)} 秒 ↗</a></td><td>${esc(s.role)}</td><td>${esc(s.text)}</td></tr>`).join('');
 const speechBox=speech?`<details><summary>看带货话术：原句、时间和作用</summary><p>自动转写和关键词初筛。对照声音看它如何提出问题；商品事实与使用权另核。</p><table><thead><tr><th>原片位置</th><th>可能的作用</th><th>转写原句</th></tr></thead><tbody>${speech}</tbody></table></details>`:r.has_speech?'已有转写，未匹配到预设话术类型。':`<p><button data-transcribe="${esc(id)}">本机转写口播</button></p>`;
 showDialog(r.file+' · 逐镜拆解',`<p>全片 ${r.duration.toFixed(1)} 秒 · 上游 ${r.shots.length} 镜 · 工作台过滤后 ${r.selected??'未另行校验'}${r.selected==null?'':' 段'}。下表显示上游镜序，机位及制作方式是推测。</p>${speechBox}<p><a href="${base}report.md" target="_blank">读完整制作报告 ↗</a>　<a href="${base}review-questions.json" target="_blank">查看待复核项 ↗</a>　<a href="${base}storyboard.jpg" target="_blank">打开分镜大图 ↗</a></p><details><summary>分镜总览</summary><img loading="lazy" src="${base}storyboard.jpg" alt="参考片逐镜画面"></details><table><thead><tr><th>镜 / 时间（秒）</th><th>构图与机位</th><th>屏幕文字 / 音轨转写（自动）</th></tr></thead><tbody>${r.shots.map(s=>`<tr><td>${s.n} · ${s.start.toFixed(1)}–${s.end.toFixed(1)}</td><td>${esc(s.framing||'待核')}<br>${esc(s.camera||'待核')}<br><small>来源推测：${esc(s.guess)}</small></td><td>${esc(s.text|| (r.has_text?'未取到字':'未提供 OCR'))}<br><span class="muted">${esc(s.speech|| (r.has_speech?'该段无转写':'未提供转写'))}</span></td></tr>`).join('')}</tbody></table>`);
}
async function inspectContext(id){
 const c=await api('/api/context/'+id),t=c.task;
 const pinned=['product','case','template','recipe'].filter(k=>c[k]).map(k=>`<details><summary>${({product:'商品资料',case:'参考案例',template:'创作方法',recipe:'实际渲染模板'})[k]} · ${esc(c[k].title)} · ${esc(c[k].hash.slice(0,12))}</summary><pre>${esc(c[k].body)}</pre></details>`).join('');
 showDialog('任务 #'+id+' · 来源与版本',`<p><strong>${esc(t.title)}</strong> · ${esc(taskLabel(t.status))}<br>${esc(t.reason)}</p><p><a href="/?task=${id}">本任务固定入口</a>　${c.preview?`<a target="_blank" href="${esc(c.preview)}">播放样片 ↗</a>`:''}　${c.technical_review?`<a target="_blank" href="${esc(c.technical_review)}">读技术复审 ↗</a>`:''}</p><p>${esc(t.candidate_name||'未选候选商品')}　·　素材批次 #${t.batch_id}</p>${c.lead?`<p>待核搜索线索：${esc(c.lead.title)} · ${esc(c.lead.video_id)}</p>`:''}${c.reference?`<p>参考片：${esc(c.reference.path)}<br>SHA-256：${esc(c.reference.sha)}</p>`:''}<div>${(c.shots||[]).map(s=>`<p>实际用料：<a target="_blank" href="/media/asset/${Number(s.asset)}#t=${Number(s.in)},${Number(s.out)}">素材 #${esc(s.asset)} · ${Number(s.in).toFixed(2)}–${Number(s.out).toFixed(2)} 秒 ↗</a>　${esc(s.caption||s.role)}</p>`).join('')}</div>${pinned||'<p>未登记知识笔记快照。</p>'}<p>Obsidian 制作记录</p>${t.history.map(v=>v.synced?`<p><a href="${esc(v.url)}">${esc(v.note)} ↗</a></p>`:`<p>待写入：${esc(v.error||'排队中')} <button data-sync>重试</button></p>`).join('')}`);
}
document.addEventListener('DOMContentLoaded',()=>{
 $('handoffForm').onsubmit=e=>{e.preventDefault();inspectContext(Number($('handoffId').value)).catch(err=>message(err.message))};
 const tid=new URLSearchParams(location.search).get('task');
 const ref=new URLSearchParams(location.search).get('reference');
 if(ref&&/^[a-f0-9]{64}$/.test(ref)){tab('references');inspectShots(ref).catch(err=>message(err.message))}
 if(tid&&/^\d+$/.test(tid)){tab('tasks');inspectContext(Number(tid)).catch(err=>message(err.message))}
 $('knowledgeDialogClose').onclick=()=>$('knowledgeDialog').close();
 let timer;
 for(const id of ['noteQuery','taskNoteQuery'])$(id).oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>loadKnowledge($(id).value.trim()).catch(e=>message(e.message)),200)};

 for(const id of ['kbCase','kbProduct','kbTemplate'])$(id).onchange=suggestNotes;
 $('reverseForm').onsubmit=async e=>{
  e.preventDefault();const b=e.submitter;b.disabled=true;$('reverseState').textContent='正在本机逐镜分析；可以切换页面。';
  try{const r=await api('/api/references',{path:$('refPath').value});await loadKnowledge();$('reverseState').textContent='报告已存入知识库。';await inspectShots(r.sha)}
  catch(err){$('reverseState').textContent=err.message}finally{b.disabled=false}
 };
 document.addEventListener('click',async e=>{
  const b=e.target.closest('button');if(!b)return;
  try{
   if(b.hasAttribute('data-reindex')){b.disabled=true;try{const r=await api('/api/knowledge/reindex',{});await loadKnowledge();message(r.offline?'知识库不可用':'索引已更新，变化 '+r.changed+' 篇')}finally{b.disabled=false}}
   if(b.dataset.read){const n=await api('/api/note?id='+encodeURIComponent(b.dataset.read));showDialog(n.title,`<a href="${esc(n.url)}">在 Obsidian 打开 ↗</a><pre>${esc(n.body)}</pre>`)}
   if(b.dataset.transcribe){b.disabled=true;b.textContent='正在本机识别口播…';try{await api('/api/reference/transcribe',{sha:b.dataset.transcribe});await inspectShots(b.dataset.transcribe)}finally{b.disabled=false;b.textContent='本机转写口播'}}
   if(b.dataset.shots)await inspectShots(b.dataset.shots);
   if(b.dataset.context)await inspectContext(Number(b.dataset.context));
   if(b.dataset.template){$('kbTemplate').value=b.dataset.template;suggestNotes()}
   if(b.hasAttribute('data-sync')){const r=await api('/api/knowledge/retry',{});await refresh();message(r.pending?'仍有 '+r.pending+' 条待写入':'已写入 Obsidian');$('knowledgeDialog').close()}
  }catch(err){message(err.message)}
 });
});
