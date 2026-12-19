const S = {players:[], dual:false, curDid:null, cur:null, metaBase:'',
         lastLibCount:null, playlistCounts:{}};
const DID_KEY = 'mibox.did';   // 记住上次选的输出设备（本机播放存成 'local'）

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

    // 首次打开两栏时直接加载音乐库，后续仅在扫描改变曲目数时刷新。
    if(st.library_count !== S.lastLibCount){
      loadLibrary().catch(e=>toast('音乐库读取失败 · '+e.message,true));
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
  renderVolume(p);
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
    ? p.current.name : (done ? '播放已停止' : '还没有播放歌曲');
  const src = S.dual && p.current?.rel ? '本机 + '+p.name : p.is_local ? '本机浏览器'
    : (p.status_source === 'home_assistant'
        ? `HA ${(p.ha_entity||'').replace('media_player.','')}`
        : '小米 API');
  const stateLabel = {idle:'已停止', loading:'加载中', playing:'播放中', paused:'已暂停'};
  S.metaBase = p.current
    ? `${stateLabel[p.state] || p.state} · ${p.index+1}/${p.total} · ${src}`
    : (done ? '可从队列选择歌曲继续播放' : '从音乐库选择一首歌开始播放');
  document.getElementById('nowMeta').textContent = S.metaBase;
  document.getElementById('localNote').textContent = p.is_local
    ? '本机音量请用系统音量键调节。'
    : S.dual ? (p.current && !p.current.rel
      ? '双端播放仅适用于音乐库曲目，当前投放只在音箱播放。'
      : '每首歌开始时自动对齐一次。本机音量请用系统音量键调节。') : '';
  document.getElementById('selMode').value = p.mode;
  document.getElementById('queueCount').textContent = p.total ? p.total+' 首' : '';
  const q = document.getElementById('queue');
  const signature = JSON.stringify(p.queue);
  if(signature!==q.dataset.signature){
    q.dataset.signature = signature;
    q.innerHTML = p.queue.length
    ? '<table>' + p.queue.map((s,i)=>
        `<tr class="clickable" onclick="jump(${i})"><td>${i+1}</td><td>${esc(s.name)}</td><td>${fmt(s.duration)}</td></tr>`
      ).join('') + '</table>'
    : '暂无歌曲';
  }
  for(const row of q.querySelectorAll('tr')){
    row.classList.toggle('current', !!p.current && row.rowIndex===p.index);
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
  const interrupted = (a==='pause' || a==='stop') && !localAudio.paused;
  const active = track;
  if(interrupted) localAudio.pause();
  try{ await post(`/api/player/${S.curDid}/control`,{action:a}); }
  catch(e){
    if(interrupted && track===active) alignAudio();
    toast(e.message, true);
  }
  await refresh();
}
// 音量属于音箱，拖动时只预览数值，松手后向选中的音箱发送一次。
const volumeSlider = document.getElementById('vol');
const volumeLabel = document.getElementById('volVal');
let editingVolume = null;
function renderVolume(p){
  const enabled = !!p && !p.is_local;
  document.getElementById('speakerVolume').hidden = !enabled;
  volumeSlider.disabled = !enabled;
  if(editingVolume?.did!==p?.did) editingVolume = null;
  if(enabled && !editingVolume){
    volumeSlider.value = p.volume;
    volumeLabel.textContent = p.volume;
  }
}
volumeSlider.oninput = ()=>{
  if(!S.cur || S.cur.is_local) return;
  editingVolume = {did:S.curDid};
  volumeLabel.textContent = volumeSlider.value;
};
volumeSlider.onchange = async ()=>{
  if(!S.cur || S.cur.is_local) return;
  const change = editingVolume = {did:S.curDid};
  try{
    await post(`/api/player/${change.did}/volume`,{volume:volumeSlider.valueAsNumber});
  }catch(e){ toast('音箱音量设置失败',true); }
  finally{
    if(editingVolume===change){
      editingVolume = null;
      await refresh();
    }
  }
};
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
