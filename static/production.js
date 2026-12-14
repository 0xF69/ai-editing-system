// Production batches and their exported cuts use a separate ledger from internal samples.
let productionBatches = [], productionStage = 0, productionRequest = 0;
const stageNames = {1:'首批', 2:'第二批'};
const cutStates = {awaiting_review:'已导出，待审片', waiting:'待制作', rework:'待返工', hold:'待处理', passed:'已通过'};
const decisions = {pass:'通过', rework:'退回重剪', hold:'待处理'};
const reviewChecks = {product:'跨镜头外观与款号一致', claims:'文案有画面依据', opening:'开头清楚', pacing:'动作连续，无变形或无意义重复',
  subtitles:'字幕正常', audio:'配音与音乐正常', distinct:'与同批成片有实质差异', rights:'用料和发布授权已核对'};
const mediaLink = (item,render) => '/media/production/'+Number(item.id)+'?render_id='+Number(render.id);

function showProductionError(error) {
  const msg='无法读取制作记录。'+error.message;
  $('flowQueue').textContent=msg;
  $('dayDeliveries').textContent='';
  $('productionBatches').textContent=msg;
  $('productionLibrary').textContent=msg;
  $('newProduction').classList.add('hidden');
}
function sourceOptions(selected) {
  return '<option value="">待补素材</option>'+(state.batches||[]).map(b=>
    `<option value="${Number(b.id)}" ${Number(selected)===b.id?'selected':''}>#${Number(b.id)} · ${esc(b.name)}</option>`).join('');
}
const runLabels={running:'后台制作中',waiting:'等待补充',complete:'已完成'};
const runActive=b=>b.run?.state==='running';
const acceptedCount=b=>b.passed+(b.internal_passed||0);
const countLabel=b=>b.scope==='internal'?'内部合格 '+Number(b.internal_passed)+' / '+Number(b.target)+' · 正式入库 0':'正式通过 '+Number(b.passed)+' / '+Number(b.target)+' · 可交付 '+Number(b.deliverable);
function runStatus(b){
  if(!b.run)return '本批尚未启动自动制作。';
  const item=b.items.find(i=>i.id===b.run.item_id);
  return [runLabels[b.run.state]||b.run.state,item?'第 '+item.number+' 条':'',b.run.message].filter(Boolean).join(' · ');
}
async function loadProduction(progressOnly=false) {
  const req=++productionRequest;
  const result=await api('/api/production');
  if(req!==productionRequest)return;
  productionBatches=result.batches;
  const day=result.last_24_hours;
  $('dayDeliveries').textContent=day ? `近24小时 · 导出 ${day.registered_exports} 条 · 内部合格 ${day.internal_qualified} 条 · 正式入库 ${day.formal_qualified} 条` : '';
  $('queueCount').textContent=productionBatches.length;
  $('flowQueue').innerHTML=productionBatches.map(b=>`<div class="queue-line"><strong>${esc(stageNames[b.stage]||'常规批次')} · ${esc(b.product)}</strong><span>${countLabel(b)}</span><span class="muted">${!b.sku||!b.batch_id?'待补款号或素材':b.deliverable<b.passed?'有交付异常':acceptedCount(b)===b.target?'已完成':b.run?.state==='waiting'?'查看待处理原因':'制作与审片中'}</span></div>`).join('')||'<div class="queue-empty">尚未创建正式制作批次。</div>';
  const first=productionBatches.find(b=>b.stage===1);
  const pilot=!first?1:first.passed===first.target && !productionBatches.some(b=>b.stage===2)?2:0;
  const mode=$('productionMode');
  const form=$('productionForm');
  $('newProduction').classList.remove('hidden');
  if(mode.dataset.pilot!==String(pilot)){
    const previous=mode.value;
    mode.innerHTML=(pilot?'<option value="'+pilot+'">'+stageNames[pilot]+'专项试点</option>':'')+
      '<option value="regular">常规商品</option>';
    if(previous==='regular' && productionStage)mode.value='regular';
    mode.dataset.pilot=String(pilot);
  }
  const stage=mode.value==='regular'?'regular':Number(mode.value);
  if(productionStage!==stage){
    productionStage=stage;
    form.reset();mode.value=String(stage);
    const general=stage==='regular';
    form.elements.target.value=general?1:stage===1?10:4;
    form.elements.target.readOnly=!general;
    form.elements.min_seconds.value=general?180:115;
    form.elements.max_seconds.value=general?240:125;
    $('stageTwoContext').classList.toggle('hidden',stage===1);
    await loadKnowledge();
    $('productionStyle').innerHTML='<option value="">选择知识库中的风格模板</option>'+kb.notes.filter(n=>n.group==='制作模板').map(n=>`<option value="${esc(n.id)}">${esc(n.title)}</option>`).join('');
    $('productionStyle').value='制作模板/视频号商场大促风｜跨商品通用';
    if(stage!==1){
      $('pilotRefs').innerHTML=kb.references.map(r=>`<option value="${esc(r.sha)}">${esc(r.path.split('/').pop())}</option>`).join('');
      $('pilotTemplates').innerHTML=kb.notes.filter(n=>n.group==='制作模板').map(n=>`<option value="${esc(n.id)}">${esc(n.title)}</option>`).join('');
    }
    form.elements.candidate_id.required=stage===2;
    form.elements.product.value=stage===1?'月亮椅':'';
    form.elements.basis.value=stage===1?'公司剪辑师制作的多条月亮椅视频表现好，订单和成交额未知。':'';
    form.elements.source.value=stage===1?'团队提供的四条微信视频号参考片及选品说明':'';
    if(stage===1)form.elements.observed_at.value='2026-11-13';
    $('productionHeading').textContent='建立制作批次';
    $('createProduction').textContent='创建制作任务';
  }
  if(progressOnly){
    for(const b of productionBatches){
      const card=$('pilotBatch'+b.id);
      if(!card)continue;
      card.querySelector('[data-run-status]').textContent=runStatus(b);
      card.querySelector('[data-batch-pass]').textContent=countLabel(b);
      card.querySelector('[data-batch-time]').innerHTML=batchTime(b);
      card.querySelector('tbody').innerHTML=batchRows(b);
      card.querySelector('[data-batch-run] button').disabled=!b.sku||!b.batch_id||acceptedCount(b)===b.target||runActive(b);
    }
  }else{
    $('productionSources').innerHTML=sourceOptions($('productionSources').value);
    $('productionBatches').innerHTML=productionBatches.map(batchCard).join('');
  }
  const accepted=[],internal=[],unavailable=[];
  for(const b of productionBatches)for(const item of b.items)if(item.status==='passed') {
    const r=item.reviews.findLast(v=>v.decision==='pass');
    const out=item.renders.find(v=>v.id===r?.render_id);
    if(item.delivery_issue){
      unavailable.push(`<p>${esc(b.product)} · 第 ${Number(item.number)} 条 · ${esc(item.delivery_issue)} <button data-cut="${item.id}">审计记录</button></p>`);
      continue;
    }
    if(out)(b.scope==='internal'?internal:accepted).push(`<tr><td>${esc(b.product)} · 第 ${Number(item.number)} 条</td><td>${esc(r.score)} 分 · ${esc(item.duration_class)}</td>
      <td><button data-cut="${item.id}">播放</button> · <a href="${mediaLink(item,out)}" download>下载</a> · <button data-cut="${item.id}">审计记录</button></td></tr>`);
  }
  $('productionLibrary').innerHTML=accepted.length?
    '<div class="card scroll"><h2>可发布成片 · '+accepted.length+' 条</h2><table><thead><tr><th>成片</th><th>评分</th><th>交付</th></tr></thead><tbody>'+accepted.join('')+'</tbody></table></div>':
    '<div class="card empty"><h2>暂无通过验收的正式成片</h2><p>完成逐片审片并核实发布权限后，可在这里播放和下载。</p><button onclick="tab(\'production\')">查看制作与审片</button></div>';
  if(unavailable.length)$('productionLibrary').insertAdjacentHTML('beforeend','<div class="card"><h2>交付异常 · '+unavailable.length+' 条</h2>'+unavailable.join('')+'</div>');
  if(internal.length)$('productionLibrary').insertAdjacentHTML('beforeend','<div class="card scroll"><h2>内部验收 · '+internal.length+' 条</h2><p>仅内部画面和音轨技术检查。带声听审、素材授权及发布前提另核，正式入库不计这些成片。</p><table><tbody>'+internal.join('')+'</tbody></table></div>');
}
function batchRows(b) {
  return b.items.map(i=>{
    const r=i.reviews.at(-1);
    return `<tr><td>第 ${Number(i.number)} 条</td><td>${esc(i.status==='passed'&&b.scope==='internal'?'内部合格':cutStates[i.status]||i.status)}${i.reason?' · '+esc(i.reason):''}${i.delivery_issue?' · '+esc(i.delivery_issue):''}</td>
      <td>${i.renders.length} 版</td><td>${r?esc(r.score)+' 分 · '+esc(decisions[r.decision]):'待审'}</td>
      <td><button data-cut="${i.id}">制作与记录</button> ${b.stage===1 && i.number===1 && b.has_internal_pilot?'<button data-internal-pilot>看历史实拍试验</button>':''}</td></tr>`;
  }).join('');
}
function batchTime(b){
  return `<span>已登记人工 <b>${esc(b.human_minutes??'未知')}</b> 分钟</span>
    <span>每条合格片人工 <b>${esc(b.minutes_per_pass==null?'待统计':Number(b.minutes_per_pass).toFixed(1)+' 分钟')}</b></span>`;
}
function batchCard(b) {
  return `<div class="card" id="pilotBatch${b.id}"><div class="row"><h2>${esc(stageNames[b.stage]||'常规批次')} · ${esc(b.product)}</h2><span class="tag" data-batch-pass>${countLabel(b)}</span></div>
    <p>${esc(b.basis)}<br><span class="muted">${esc(b.source)} · ${esc(b.observed_at)}</span></p>
    ${!b.batch_id||!b.sku?`<p class="prod-error">开剪前待补　${[!b.sku?'具体商品款号':'',!b.batch_id?'已索引的同款素材、来源及混剪授权':''].filter(Boolean).join('、')}</p>`:''}
    ${b.context?.style?`<p>成片风格 · ${esc(b.context.style.note)}<br><small>知识库版本 ${esc(b.context.style.sha)}</small></p>`:''}
    ${b.stage===1?'<p><a href="/production/chair-ai-sources" target="_blank">查看已核对的 AI 画面、原作者和镜头时间码</a></p>':''}
    <div class="prod-info" data-batch-time>${batchTime(b)}</div>
    <details class="kbbox"><summary>本批已冻结 ${(b.context?.references||[]).length} 条参考片、${(b.context?.templates||[]).length} 份模板</summary>
    ${(b.context?.references||[]).map(r=>`<p><button data-shots="${esc(r.sha)}">${esc(r.path.split('/').pop())} · ${Number(r.shots)} 镜</button><br><small>报告指纹 ${esc(r.report_sha256)}</small></p>`).join('')||'<p>尚无参考片快照</p>'}
    ${(b.context?.templates||[]).map(n=>`<p>${esc(n.note)}<br><small>模板版本 ${esc(n.sha)}</small></p>`).join('')}</details>
    <details class="kbbox"><summary>商品款号与实际素材 · ${esc(b.sku||'待补款号')} / ${b.batch_id?'批次 #'+Number(b.batch_id):'待补批次'}</summary>
    <form data-inputs="${b.id}"><label>同款商品 SKU<input name="sku" value="${esc(b.sku)}"></label><label>${b.scope==='internal'?'内部素材批次':'制作素材批次'}<select name="batch_id">${sourceOptions(b.batch_id)}</select></label><label>批次共用人工分钟（未知留空）<input type="number" min="0" step="any" name="setup_minutes" value="${esc(b.setup_minutes)}"></label><button>保存制作输入</button></form></details>
    <form class="kbbox" data-batch-run="${b.id}"><label>全批共用的本地素材与授权清单<input name="manifest_path" placeholder="/Volumes/素材盘/该款素材清单.json" required></label>
    <button class="primary" ${!b.sku||!b.batch_id||acceptedCount(b)===b.target||runActive(b)?'disabled':''}>自动完成本批</button>
    <p role="status" data-run-status>${esc(runStatus(b))}</p><small>按片写稿、剪辑、送审和返工。单条缺项移入待处理，其余条目继续。共享模型服务异常时暂停本批。再次启动会重试尚未用尽四版的待处理条目。${b.scope==='internal'?'内部复审用导出画面的抽帧检查镜头和字幕。配置 DeepSeek 看画面时，抽帧会发给该接口。音轨由本机检测，带声听审和发布授权另核。':'使用 assets 清单时，会将入选素材发给素材理解端点。审片副本和用料授权记录会发给独立复审端点。'}</small></form>
    <div class="scroll"><table class="prod-items"><thead><tr><th>片号</th><th>状态</th><th>已导出</th><th>最近复审</th><th></th></tr></thead><tbody>${batchRows(b)}</tbody></table></div></div>`;
}
async function openInternalPilot(){
  const audit=await api('/api/chair-pilot/01');
  const versions=audit.versions;
  showDialog('月亮椅 · 历史实拍试验',`<div class="prod-review">
    <p>本版使用旧试验的实拍画面，仅供内部看片。视频号电商发布权待确认。</p>
    <label>选择导出版本<select id="pilotVersion">${versions.map((v,i)=>`<option value="${i+1}" ${i===versions.length-1?'selected':''}>${esc(v.label||v.filename)}</option>`).join('')}</select></label>
    <video id="pilotVideo" controls preload="metadata" src="/media/chair-pilot/01/${versions.length}"></video>
    <div id="pilotReview"></div></div>`);
  function showVersion(version) {
    const record=versions[version-1].audit||audit;
    $('pilotVideo').src='/media/chair-pilot/01/'+version;
    $('pilotReview').innerHTML=`<h3>本版候审记录</h3><p>${esc(record.score??'待评分')} 分 · ${esc(record.decision||'待审')} · ${esc(record.duration)} 秒</p>
    <p>${esc(audit.scope)}</p><p>${esc(record.notes)}</p>
    ${(record.issues||[]).map(i=>`<p><button data-pilot-seek="${Number(i.start)}">${esc(i.start)}–${esc(i.end)} 秒</button>　${esc(i.problem)}</p>`).join('')}
    <details><summary>实际用料（${(record.materials||[]).length} 段）</summary>${(record.materials||[]).map(m=>`<p>${esc(m.source)} · ${esc(m.start)}–${esc(m.end)} 秒<br>${esc(m.visual)}</p>`).join('')}</details>`;
  document.querySelectorAll('[data-pilot-seek]').forEach(btn=>btn.onclick=()=>{
    const sec=Number(btn.dataset.pilotSeek);
    if(Number.isFinite(sec) && sec>=0)$('pilotVideo').currentTime=sec;
  });
  }
  $('pilotVersion').onchange=e=>showVersion(Number(e.target.value));
  showVersion(versions.length);
}
function cutById(id) {
  for(const b of productionBatches){const item=b.items.find(i=>i.id===Number(id));if(item)return {b,item}}
}
function reviewNotes(text){
  const at=text.lastIndexOf('\n{"observations":');
  if(at<0)return '<p>'+esc(text)+'</p>';
  let evidence,extra;
  try { const lines=text.slice(at+1).split('\n'); evidence=JSON.parse(lines[0]); if(lines[1])extra=JSON.parse(lines.slice(1).join('\n')) } catch { return '<p>'+esc(text)+'</p>' }
  if(!Array.isArray(evidence.observations)||!Array.isArray(evidence.comparisons)||(evidence.shot_checks!=null&&!Array.isArray(evidence.shot_checks)))return '<p>'+esc(text)+'</p>';
  const labels={unique:'首次出现',adds_detail:'重复动作有新细节',repeat:'重复且无新信息',unknown:'看不清',coherent:'连贯',defect:'动作异常',match:'辨款一致',mismatch:'疑似混款',scene:'环境镜'};
  return `<p>${esc(text.slice(0,at))}</p>${extra?.audio_technical?`<p>音轨技术：${esc(extra.audio_technical.integrated_lufs)} LUFS · 真峰值 ${esc(extra.audio_technical.true_peak_dbtp)} dBTP · 带声听审 ${extra.independent_av_review==null?'未完成':'见记录'} · 发布授权 ${extra.publication_rights==null?'UNKNOWN':'见记录'}</p>`:''}${(evidence.observations||[]).map(o=>`<p>${esc(o.at)} 秒 · ${esc(o.visual)}<br>${esc(o.audio)}</p>`).join('')}
    ${(evidence.comparisons||[]).map(c=>`<p>对照前作 #${esc(c.render_id)}　${esc(c.finding)}</p>`).join('')}
    ${evidence.shot_checks?`<details><summary>逐镜复审 · ${evidence.shot_checks.length} 镜</summary>${evidence.shot_checks.map(s=>`<p><strong>第 ${esc(s.shot)} 镜 · ${esc(s.at)}–${esc(s.until)} 秒</strong>　${[s.repeat,s.continuity,s.product].map(k=>esc(labels[k]||k)).join(' · ')}<br>${esc(s.before)} → ${esc(s.after)}<br>${esc(s.motion_evidence)}<br>${esc(s.identity_evidence)}${s.previous_at==null?'':`<br>此前动作：${esc(s.previous_at)} 秒　${esc(s.new_detail)}`}</p>`).join('')}</details>`:''}`;
}
function reviewHistory(item, checksForItem=reviewChecks) {
  return item.reviews.map(r=>`<div class="kbbox" data-audit-review="${Number(r.id)}"><strong>${esc(decisions[r.decision])} · ${esc(r.score)} 分 · 导出 #${Number(r.render_id)}</strong>
    ${reviewNotes(r.notes)}${(r.issues||[]).map(i=>`<p>${esc(i.start)}–${esc(i.end)} 秒 · ${esc(i.problem)}</p>`).join('')}
    <p>${Object.entries(checksForItem).map(([k,label])=>label+' '+(r.checks?.[k]?'✓':'×')).join('　')}</p>
    <small>${esc(r.reviewer)} · ${esc(r.created)} · 本次人工 ${esc(r.human_minutes??'未知')} 分钟</small>
    ${r.time_source?`<p class="muted">工时补记依据　${esc(r.time_source)} · ${esc(r.time_recorded_at)}</p>`:''}
    ${r.human_minutes==null?`<details><summary>补记该版人工分钟</summary>
    <form data-review-time="${Number(r.id)}"><label>本版新增人工分钟<input name="human_minutes" type="number" min="0" step="any" required></label>
    <label>计时依据<input name="source" required placeholder="例如，本版的计时记录或操作日志"></label><button>保存工时</button><span role="status"></span></form></details>`:''}</div>`).join('');
}
function audioTimeline(tracks) {
  if(!tracks?.voice_timeline && !tracks?.bgm)return '';
  const rows=(tracks.voice_timeline||[]).map(v=>['独白',v]);
  if(tracks.bgm)rows.push(['全片配乐',tracks.bgm]);
  return '<h3>连续音轨</h3>'+rows.map(([label,v])=>`<p>${label} · 成片 ${esc(v.final_start??0)} 秒起 · 原声 ${esc(v.start)}–${esc(v.end)} 秒<br>${esc(v.transcript||v.description)}<br>来源　${esc(v.source)} · 授权　${esc(v.rights_evidence)}<br>音量 ×${esc(v.volume??1)} · 淡入 ${esc(v.fade_in??0)} 秒 / 淡出 ${esc(v.fade_out??0)} 秒</p>`).join('');
}
function openCut(id) {
  const rec=cutById(id); if(!rec)return;
  const {b,item}=rec, renders=item.renders||[];
  const checksForItem={...reviewChecks,...(b.scope==='internal'?{audio:'音轨技术检查（带声听审另核）',rights:'发布授权已核对（内部验收可未知）'}:{}),...(b.context?.style?{style:'符合本批知识库风格'}:{})};
  const latest=renders.at(-1);
  const editions=renders.map(r=>`<details class="prod-entry"><summary>导出 #${Number(r.id)} · ${esc(r.duration)} 秒 · 实际用料</summary><a href="${mediaLink(item,r)}" target="_blank">播放本版 ↗</a>
    <div class="path">${esc(r.output_path)}<br>SHA-256 ${esc(r.sha256)}</div>${audioTimeline(r.tracks)}${(r.materials||[]).map(m=>`<p><a href="/media/asset/${Number(m.asset_id)}#t=${Number(m.start)},${Number(m.end)}" target="_blank">素材 #${Number(m.asset_id)} · ${esc(m.start)}–${esc(m.end)} 秒</a>
    · ${esc(m.sku||'环境镜头')}<br>画面　${esc(m.visual||'未登记')}${[['copy_intent','这句回答什么'],['visual_support','画面依据'],['transition','如何衔接']].filter(([k])=>m[k]).map(([k,label])=>`<br>${label}　${esc(m[k])}`).join('')}${(m.sentence_comparisons||[]).map(c=>`<br>逐句对照　${esc(c.line)} · ${c.reference?`参考 ${esc(c.reference_sha.slice(0,8))} · ${esc(c.reference.start)} 秒「${esc(c.reference.text)}」${c.reference.visual?' · 参考画面 '+esc(c.reference.visual):''}`:'无直接对应'} · ${esc(c.reason)}`).join('')}<br>来源　${esc(m.source)}<br>授权　${esc(m.rights_evidence??'UNKNOWN')}${m.ai_evidence?`<br>AI 生成依据　${esc(m.ai_evidence)}`:''}${m.copy?`<br>文案　${esc(m.copy)}`:''}${(m.cues||[]).map(c=>`<br>字幕 ${Number(c.start).toFixed(2)}–${Number(c.end).toFixed(2)} 秒：${esc(c.text)}`).join('')}${m.copy_source?`<br>文案来源　${esc(m.copy_source.source)} · 授权 ${esc(m.copy_source.rights_evidence)}`:''}
    ${['narration','music'].filter(k=>m[k]).map(k=>`<br>${k==='narration'?'独白':'音乐'}　${esc(m[k].source)} · ${esc(m[k].start)}–${esc(m[k].end)} 秒<br><small>${esc(m[k].path)} · SHA-256 ${esc(m[k].sha256)} · 授权 ${esc(m[k].rights_evidence)}</small>`).join('')}</p>`).join('')}</details>`).join('');
  const make=['waiting','hold','rework'].includes(item.status) && item.renders.length<4?`<form class="kbbox" id="runCut"><h3>${latest?'返工导出':'自动制作'}</h3><label>本地镜头与授权清单<input required name="manifest_path" placeholder="/Volumes/素材盘/该款素材清单.json"></label>
  <details><summary>查看素材清单格式</summary><h3>用素材编号自动拆镜头</h3><p>从已绑定批次选择同款实拍、AI 或混合视频。填写素材编号、真实原始来源和电商混剪授权。实拍可填 live_action=true、ai_generated=false；AI 画面另填 ai_evidence。横屏可登记 framing 裁剪框，按实际成片验收。开始制作后，工作台仅将清单中入选的视频发给「素材理解」配置的 Gemini 兼容视频端点，由模型看片、识别可见动作并标出原片起止时间。款号、制作方式和使用权需按原始记录填写。</p>
    <pre>${esc(JSON.stringify({sku:b.sku||"商品款号",assets:[{asset_id:1,sku:b.sku||"商品款号",source:"原作品或拍摄交付记录",rights_evidence:"可核对的电商混剪发布授权记录",native_vertical:false,live_action:true,ai_generated:false}]},null,2))}</pre>
    <h3>使用已标注的镜头</h3><p>已有动作和时码记录时可使用 shots，逐段填原片秒数和制作方式；AI 镜头须有对应生成依据，实拍不要求 AI 证明。</p><pre>${esc(JSON.stringify({sku:b.sku||"商品款号",shots:[{asset_id:1,sku:b.sku||"商品款号",start:0,end:8,sha256:"原文件 SHA-256",source:"原作品或交付文件记录",rights_evidence:"微信视频号电商使用授权记录",ai_generated:false,live_action:true,native_vertical:false,visual:"镜头内可见动作"}]},null,2))}</pre><p>独白和音乐可选自不同的作品。在镜头上分别填写 narration、music，两个字段各有自己的 path、sha256、source、rights_evidence、start、end。起止秒数按各自的音源计算。外来独白的 copy 填与声音一致的台词。跨镜独白可在根层填 voice_timeline 列表，用 final_start 标成片入点，按原声 start、end 取用。全片配乐可在根层填 bgm 对象，从成片第 0 秒起覆盖全片。两类音轨均可填线性音量 volume、淡入 fade_in 和淡出 fade_out（秒）。独白分句 cues 的时间相对本段原声起点；间隙保留，不补机器配音。</p><h3>给脚本模型提供可选来源</h3><p>在清单根层填写下列可选字段，供模型按内容选用。声音区间按各自音源计秒，文案可来自多份已授权原稿。字幕位置可逐镜选择 top、middle 或 bottom。</p><pre>${esc(JSON.stringify({copy_sources:[{text:"授权原稿片段",source:"原稿及作者记录",rights_evidence:"文字商用许可"}],narration_sources:[{path:"/素材盘/独白.wav",sha256:"独白原文件指纹",source:"独白作品及录音来源",rights_evidence:"录音混剪授权",start:2,end:6,transcript:"该音源区间的逐字台词"}],music_sources:[{path:"/素材盘/配乐.wav",sha256:"配乐原文件指纹",source:"曲名及录音来源",rights_evidence:"配乐商用许可",start:12,end:18,description:"轻快的器乐段落"}]},null,2))}</pre></details>
  <p class="muted">使用 assets 清单时会将入选素材发给已配置的素材理解端点。写稿时会将镜头描述发给脚本模型。若已配置独立复审模型，系统还会把本片、全批已通过版本的文案和镜头记录、至多两条相近前作的带声审片副本和用料授权记录发给该端点，逐版复审。</p>
  <button class="primary">${latest?'重新剪辑并导出':'用入选素材剪辑并导出'}</button></form>`:'';
  const review=latest && ['awaiting_review','hold'].includes(item.status)?`<form class="kbbox" id="judgeCut"><h3>复审导出 #${Number(latest.id)}</h3>
    <p><button type="button" id="aiCutReview">AI 复审本版</button></p>
    <div class="prod-checks">${Object.entries(checksForItem).map(([key,label])=>`<label><input type="checkbox" name="${key}">${label}</label>`).join('')}</div>
    <div class="kbcols"><label>评分 / 100<input name="score" type="number" min="0" max="100" required></label><label>审片人<input name="reviewer" required></label>
    <label>本版新增人工分钟（含剪辑、返工、看片，未知留空）<input name="human_minutes" type="number" min="0" step="any"></label></div>
    <label>看片记录<textarea name="notes" required></textarea></label><div id="cutIssues"></div><button type="button" id="addCutIssue">添加问题时间段</button>
    <label>审片结论<select name="decision" required><option value="">请选择</option><option value="rework">退回重剪</option><option value="hold">待处理</option><option value="pass">${b.scope==='internal'?'内部合格':'通过并交付'}</option></select></label>
    <button class="primary">保存本版复审</button></form>`:'';
  showDialog(b.product+' · 第 '+item.number+' 条',`<div class="prod-review"><p>${esc(item.status==='passed'&&b.scope==='internal'?'内部合格（带声听审与授权待核）':cutStates[item.status])} · ${b.batch_id?'素材批次 #'+Number(b.batch_id):'待补素材批次'} · ${esc(b.sku||'待补款号')}</p>
    <p>${esc(item.reason||'')} · 标准片 ${item.duration_rule.min_seconds}–${item.duration_rule.max_seconds} 秒 · ${item.duration_rule.short_min==null?'未开放短版':'短版下限 '+item.duration_rule.short_min+' 秒'}</p>
    ${!latest?`<details><summary>调整本条时长标准</summary><form id="cutDuration"><label>标准最短秒数<input name="min_seconds" type="number" required min="1" value="${item.duration_rule.min_seconds}"></label><label>标准最长秒数<input name="max_seconds" type="number" required min="1" value="${item.duration_rule.max_seconds}"></label><label>短版最短秒数（留空关闭）<input name="short_min" type="number" min="1" value="${item.duration_rule.short_min??''}"></label><button>保存本条标准</button></form></details>`:''}
    ${latest?`<video controls preload="metadata" src="${mediaLink(item,latest)}"></video>`:''}${make}${editions}${review}${reviewHistory(item,checksForItem)}<p id="cutStatus" role="status"></p></div>`);
  if($('cutDuration'))$('cutDuration').onsubmit=e=>{
    const f=e.target.elements;
    return submitCut(e,'duration',{item_id:item.id,min_seconds:Number(f.min_seconds.value),max_seconds:Number(f.max_seconds.value),short_min:f.short_min.value===''?null:Number(f.short_min.value)},id);
  };
  if($('runCut'))$('runCut').onsubmit=e=>submitCut(e,'render',{item_id:item.id,manifest_path:e.target.elements.manifest_path.value},id);
  if($('judgeCut')){
    $('aiCutReview').onclick=async e=>{const btn=e.currentTarget;btn.disabled=true;const status=$('cutStatus');status.textContent='正在送审当前导出…';try{await api('/api/production/auto-review',{item_id:item.id,render_id:latest.id});await loadProduction();if(status.isConnected && $('knowledgeDialog').open)openCut(id)}catch(err){status.textContent=err.message}finally{btn.disabled=false}};
    $('addCutIssue').onclick=()=>$('cutIssues').insertAdjacentHTML('beforeend','<div class="prod-entry"><div class="kbcols"><label>起点（秒）<input name="start" type="number" min="0" step="any" required></label><label>终点（秒）<input name="end" type="number" min="0" step="any" required></label></div><label>问题和修改位置<input name="problem" required></label><button type="button" onclick="this.parentElement.remove()">移除</button></div>');
    $('judgeCut').onsubmit=e=>{
      const f=e.target.elements,v=name=>f[name].value;
      const issues=[...$('cutIssues').children].map(el=>({start:Number(el.querySelector('[name=start]').value),end:Number(el.querySelector('[name=end]').value),problem:el.querySelector('[name=problem]').value}));
      submitCut(e,'review',{item_id:item.id,render_id:latest.id,score:Number(v('score')),decision:v('decision'),reviewer:v('reviewer'),
        human_minutes:v('human_minutes')===''?null:Number(v('human_minutes')),notes:v('notes'),issues,
        checks:Object.fromEntries(Object.keys(reviewChecks).map(k=>[k,f[k].checked]))},id);
    };
  }
}
async function submitCut(e,route,data,id) {
  e.preventDefault(); const btn=e.submitter; btn.disabled=true;
  const status=$('cutStatus');
  status.textContent=route==='render'?'正在读取镜头清单并制作…':'正在保存审片记录…';
  try{
    const result=await api('/api/production/'+route,data); await loadProduction();
    const error=result.review_error?'本版已导出，自动复审未完成。'+result.review_error:result.repair_error?'复审已退回，自动返工未完成。'+result.repair_error:'';
    if(status.isConnected && $('knowledgeDialog').open){openCut(id);if(error){$('cutStatus').textContent=error;$('cutStatus').className='prod-error'}}
    if(error)message(error);
  }catch(err){status.textContent=err.message;status.className='prod-error'}finally{btn.disabled=false}
}
document.addEventListener('DOMContentLoaded',()=>{
  loadProduction().catch(showProductionError);
  let polling=false;
  setInterval(async ()=>{
    if(document.hidden||polling||!productionBatches.some(runActive))return;
    polling=true;
    try{await loadProduction(true)}catch(err){message(err.message)}finally{polling=false}
  },4000);
  $('reloadProduction').onclick=()=>loadProduction().catch(showProductionError);
  $('productionMode').onchange=()=>loadProduction().catch(showProductionError);
  $('productionForm').onsubmit=async e=>{
    e.preventDefault();const btn=e.submitter;btn.disabled=true;
    try{
      const d=Object.fromEntries(new FormData(e.target));d.stage=productionStage;if(productionStage!==1){d.reference_hashes=[...$('pilotRefs').selectedOptions].map(o=>o.value);d.template_ids=[...$('pilotTemplates').selectedOptions].map(o=>o.value)}d.setup_minutes=d.setup_minutes===''?null:Number(d.setup_minutes);
      for(const key of ['min_seconds','max_seconds','target'])d[key]=Number(d[key]);
      d.short_min=d.short_min===''?null:Number(d.short_min);
      for(const key of ['batch_id','candidate_id'])if(d[key])d[key]=Number(d[key]);else delete d[key];
      await api('/api/production/create',d);await loadProduction();message('制作批次已建立');
    }catch(err){message(err.message)}finally{btn.disabled=false}
  };
  $('productionBatches').onsubmit=async e=>{
    if(e.target.matches('[data-batch-run]')){
      e.preventDefault();
      const form=e.target,btn=e.submitter,output=form.querySelector('[data-run-status]');
      btn.disabled=true;output.textContent='正在提交批次任务…';
      try{
        await api('/api/production/run',{id:Number(form.dataset.batchRun),manifest_path:form.elements.manifest_path.value.trim()});
        await loadProduction(true);
      }catch(err){output.textContent=err.message;btn.disabled=false}
      return;
    }
    if(!e.target.matches('[data-inputs]'))return;
    e.preventDefault();const btn=e.submitter;btn.disabled=true;
    try{await api('/api/production/inputs',{id:Number(e.target.dataset.inputs),sku:e.target.elements.sku.value,batch_id:Number(e.target.elements.batch_id.value)||null,setup_minutes:e.target.elements.setup_minutes.value===''?null:Number(e.target.elements.setup_minutes.value)});await loadProduction();message('制作输入已保存')}
    catch(err){message(err.message)}finally{btn.disabled=false}
  };
  $('knowledgeDialogBody').addEventListener('submit',async e=>{
    const form=e.target;if(!form.matches('[data-review-time]'))return;
    e.preventDefault();const btn=e.submitter;btn.disabled=true;
    const id=Number(form.dataset.reviewTime);
    const data={review_id:id,human_minutes:Number(form.elements.human_minutes.value),source:form.elements.source.value.trim()};
    try{
      await api('/api/production/time',data);
      await loadProduction(true);
      const item=productionBatches.flatMap(b=>b.items).find(i=>i.reviews.some(r=>r.id===id));
      if(item && form.isConnected && $('knowledgeDialog').open){
        const recorded=item.reviews.find(r=>r.id===id);
        form.closest('[data-audit-review]').outerHTML=reviewHistory({reviews:[recorded]});
      }
    }catch(err){form.querySelector('[role=status]').textContent=err.message}finally{btn.disabled=false}
  });
  document.addEventListener('click',e=>{
    const btn=e.target.closest('[data-cut]');if(btn)openCut(btn.dataset.cut);
    if(e.target.closest('[data-internal-pilot]'))openInternalPilot().catch(err=>message(err.message));
  });
  $('knowledgeDialog').addEventListener('close',()=>{const player=$('knowledgeDialogBody').querySelector('video');if(player){player.pause();player.removeAttribute('src');player.load()}});
});
