const S = {players:[], dual:false, curDid:null, cur:null, metaBase:'',
         lastLibCount:null, playlistCounts:{}};
const DID_KEY = 'mibox.did';   // 记住上次选的输出设备（本机播放存成 'local'）



document.querySelectorAll('#mainTabs button').forEach(b=>{
  b.onclick = () => {
    document.querySelectorAll('#mainTabs button').forEach(x=>x.classList.remove('active'));
    document.querySelectorAll('.panel').forEach(x=>x.classList.remove('active'));
    b.classList.add('active');
    document.getElementById('tab-'+b.dataset.tab).classList.add('active');
    const t = b.dataset.tab;
    if(t === 'library') loadLibrary().catch(e=>toast(e.message,true));
  };
});

async function refresh(){
  const id = ++refreshId;
  const sent = performance.now();
  try{
    const st = await api('/api/status');
    if(id < lastApplied) return;
    lastApplied = id;
    const sampledAt = (sent + performance.now()) / 2;
    S.players = st.players || [];
    setBadge('badgeReady',
      st.booting ? '初始化中…'
        : (st.xiaomi_ready ? '就绪' : (st.ready ? '本机播放可用' : '未就绪')),
      st.booting ? 'warn' : (st.xiaomi_ready ? 'ok' : (st.ready ? 'warn' : 'err')));
    setBadge('badgeLogin', st.logged_in?'已登录':'未登录', st.logged_in?'ok':'err');
    setBadge('badgeLib', '音乐 '+st.library_count);
    document.getElementById('badgeHost').textContent = st.hostname+':'+st.web_port;
    if(st.error){ setBadge('badgeReady', st.error.slice(0,30), 'warn'); }

    // 服务端曲库数量变化（扫描完成/重新初始化）时，自动刷新音乐库列表
    if(S.lastLibCount !== null && st.library_count !== S.lastLibCount){
      loadLibrary().catch(()=>{});
    }
    S.lastLibCount = st.library_count;


    const sel = document.getElementById('selDevice');
    const sig = JSON.stringify(S.players.map(p=>[p.did,p.name]));
    if(sel.dataset.sig !== sig){
      const saved = localStorage.getItem(DID_KEY);
      sel.dataset.sig = sig;
      sel.replaceChildren();
      for(const p of S.players){
        const name = p.name || p.did;
        if(p.is_local) sel.add(new Option(name, 'local'));
        else {
          sel.add(new Option(name+' · 音箱', p.did));
          sel.add(new Option('本机 + '+name, 'dual:'+p.did));
        }
      }
      if(saved && Array.from(sel.options).some(o=>o.value===saved)) sel.value = saved;
    }
    selectOutput(sel.value, sampledAt);
  }catch(e){ console.warn(e); }
}

function selectOutput(value, sampledAt){
  S.dual = value.startsWith('dual:');
  const did = S.dual ? value.slice(5) : value;
  S.cur = S.players.find(p=>did==='local' ? p.is_local : p.did===did) || null;
  S.curDid = S.cur?.did;
  renderPlayer(S.cur, sampledAt);
}

function setBadge(id, text, cls){
  const el = document.getElementById(id);
  el.textContent = text; el.className = 'badge'+(cls?' '+cls:'');
}

function renderPlayer(p, sampledAt){
  if(!p){
    document.getElementById('nowTitle').textContent = '—';
    document.getElementById('nowMeta').textContent = '';
    syncLocalAudio(null);
    renderMini(null);
    return;
  }
  // 队列还在但已经没有在播的曲目 = 顺序/随机模式把列表放完了
  const done = !p.current && p.total > 0;
  document.getElementById('nowTitle').textContent = p.current
    ? p.current.name : (done ? '列表已播放完毕' : '—');
  const src = S.dual && p.current?.rel ? '本机 + '+p.name : p.is_local ? '本机浏览器'
    : (p.status_source === 'home_assistant'
        ? `HA ${(p.ha_entity||'').replace('media_player.','')}`
        : '小米 API');
  S.metaBase = done
    ? `共 ${p.total} 首，已放完 · 想一直放就把模式改成「全部循环」`
    : `状态 ${p.state} · ${p.index+1}/${p.total} · 出声：${src}`;
  document.getElementById('nowMeta').textContent = S.metaBase;
  document.getElementById('localNote').textContent = p.is_local
    ? '声音从当前浏览器播放，队列按标签页独立保存。'
    : S.dual ? (p.current && !p.current.rel
      ? '双端播放仅适用于音乐库曲目，当前投放只在音箱播放。'
      : '音箱管理播放队列，本机跟随同一首歌。可按听感微调本机时间。') : '';
  document.getElementById('vol').value = p.volume;
  document.getElementById('volVal').textContent = p.volume;
  document.getElementById('selMode').value = p.mode;
  const q = document.getElementById('queue');
  const signature = JSON.stringify(p.queue);
  if(signature!==q.dataset.signature){
    q.dataset.signature = signature;
    q.innerHTML = p.queue.length
    ? '<table>' + p.queue.map((s,i)=>
        `<tr class="clickable" onclick="jump(${i})"><td>${i+1}</td><td>${esc(s.name)}</td><td>${fmt(s.duration)}</td></tr>`
      ).join('') + '</table>'
    : '<div class="empty">暂无</div>';
  }
  syncLocalAudio(p, sampledAt);
  renderMini(p);
  updateLocalProgress();
}

function renderMini(p){
  document.getElementById('miniTitle').textContent =
    (p && p.current) ? p.current.name : '未在播放';
  document.getElementById('miniSub').textContent = (p && p.current)
    ? `${p.index+1}/${p.total} · ${p.is_local ? '本机播放' : (S.dual ? '本机 + ' : '')+(p.name||'音箱')}`
    : '';
  document.getElementById('miniPlay').textContent =
    (p && p.state === 'playing') ? '‖' : '▶';
}
async function miniToggle(){
  if(S.cur && S.cur.state === 'playing') await ctl('pause');
  else await ctl('resume');
}

async function ctl(a){
  if(!S.curDid) return;
  if(a==='pause' || a==='stop') localAudio.pause();
  try{ await post(`/api/player/${S.curDid}/control`,{action:a}); }
  catch(e){ toast(e.message, true); }
  await refresh();
}
async function setVol(v){
  document.getElementById('volVal').textContent = v;
  if(S.cur?.is_local || S.dual) localAudio.volume = Math.max(0, Math.min(1, v/100));
  await post(`/api/player/${S.curDid}/volume`,{volume:+v});
}
async function setMode(m){
  // 切到随机后端会立即打乱队列，刷新一下让重排后的顺序即时可见
  await post(`/api/player/${S.curDid}/mode`,{mode:m});
  refresh();
}
async function jump(i){
  if(S.cur?.queue[i]?.source==='airplay') return;
  try{
    await post(`/api/player/${S.curDid}/play`,{index:i});
    await refresh();
  }catch(e){ toast(e.message,true); }
}


let refreshId = 0, lastApplied = 0;
document.getElementById('selDevice').onchange = e=>{
  localStorage.setItem(DID_KEY, e.target.value);
  selectOutput(e.target.value, performance.now());
  refresh();
};
document.addEventListener('visibilitychange', ()=>{ if(!document.hidden) refresh(); });
async function poll(){
  if(!document.hidden || S.dual) await refresh();
  setTimeout(poll, S.dual ? 800 : 5000);
}
poll();
