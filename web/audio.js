/* 浏览器输出。独播由 ended 切歌，双端只跟随音箱的 play_id 和时间轴。 */
const localAudio = document.getElementById('localAudio');
const offsetSlider = document.getElementById('offset');
const offsetStep = Number(offsetSlider.step);
const offsetMin = Number(offsetSlider.min);
const offsetMax = Number(offsetSlider.max);
const ticksPerSecond = 1 / offsetStep;
const gate = document.getElementById('audioGate');
let track = null, offsetKey = '', offsetSeconds = 0, delayTimer = 0;

function normalizeOffset(value){
  // 旧刻度落在两个新刻度中间时，正负偏移按相同规则向远离零的方向取整。
  const ticks = Math.sign(value)*Math.round(Math.abs(value)*ticksPerSecond);
  return Math.max(offsetMin, Math.min(offsetMax, ticks/ticksPerSecond));
}

function showOffset(){
  offsetSlider.value = offsetSeconds;
  document.getElementById('offsetValue').textContent =
    (offsetSeconds>0?'+':'') + offsetSeconds.toFixed(2)+' 秒';
  document.getElementById('delay').disabled = offsetSeconds<=offsetMin;
  document.getElementById('advance').disabled = offsetSeconds>=offsetMax;
}

function setOffset(value){
  const before = offsetSeconds;
  offsetSeconds = normalizeOffset(value);
  localStorage.setItem(offsetKey, String(offsetSeconds));
  showOffset();
  if(!track) return;
  if(!track.dual){
    track.pending += offsetSeconds-before;
  }
  alignAudio(true);
}
offsetSlider.oninput = ()=>setOffset(Number(offsetSlider.value));
document.getElementById('advance').onclick = ()=>setOffset(offsetSeconds+offsetStep);
document.getElementById('delay').onclick = ()=>setOffset(offsetSeconds-offsetStep);
document.getElementById('offsetReset').onclick = ()=>setOffset(0);

function clearAudio(){
  track = null;
  clearTimeout(delayTimer);
  gate.style.display = 'none';
  localAudio.pause();
  localAudio.removeAttribute('src');
  localAudio.load();
}

async function syncLocalAudio(p, sampledAt){
  const enabled = !!(p && (p.is_local || S.dual));
  document.getElementById('syncPanel').hidden = !enabled;
  const key = 'mibox.offset.' + (S.dual ? p?.did : 'local');
  if(enabled && key!==offsetKey){
    offsetKey = key;
    const saved = Number(localStorage.getItem(key)) || 0;
    offsetSeconds = normalizeOffset(saved);
    if(offsetSeconds!==saved) localStorage.setItem(key, String(offsetSeconds));
    showOffset();
  }
  if(!enabled || !p.current?.rel || !['paused','playing'].includes(p.state)){
    if(track) clearAudio();
    return;
  }
  const id = JSON.stringify([p.did, p.play_id, p.current.rel]);
  if(track?.id===id){
    const changed = track.state!==p.state;
    track.state = p.state;
    track.position = p.position;
    track.sampledAt = sampledAt;
    alignAudio(changed);
    return;
  }

  clearAudio();
  const next = track = {
    id, dual:S.dual, state:p.state, position:p.position, sampledAt,
    pending:S.dual ? 0 : offsetSeconds, ready:false, blocked:false, finished:false
  };
  try{
    const src = next.dual
      ? (await api(`/api/player/${p.did}/mirror?play_id=${p.play_id}`)).url
      : p.current.url;
    if(track!==next) return;
    localAudio.src = src;
    localAudio.load();
  }catch(e){
    if(track===next){
      clearAudio();
      toast('无法同步本机音频，稍后重试',true);
    }
  }
}

function alignAudio(force=false){
  const a = localAudio, t = track;
  if(!t?.ready || t.finished) return;
  const playing = t.state==='playing';
  if(!playing || t.blocked){
    a.pause();
    if(!playing) gate.style.display = 'none';
    if(t.blocked && playing) gate.style.display = 'block';
  }
  clearTimeout(delayTimer);
  const now = performance.now();
  if(t.waitingSince){
    t.pending = Math.min(0, t.pending+(now-t.waitingSince)/1000);
    t.waitingSince = 0;
  }
  // 双端只使用音箱投递的时间基准，不累加轮询误差。独播只应用一次增量。
  const target = t.dual
    ? t.position + (playing ? (now-t.sampledAt)/1000 : 0) + offsetSeconds
    : a.currentTime + t.pending;
  if(target < 0){
    a.pause();
    if(a.currentTime>0) a.currentTime = 0;
    if(!t.dual){
      t.pending = target;
      t.waitingSince = playing && !t.blocked ? now : 0;
    }
    if(playing && !t.blocked) delayTimer = setTimeout(()=>alignAudio(true), -target*1000+1);
    return;
  }
  if(force || t.pending || (t.dual && Math.abs(a.currentTime-target)>0.4 && !a.seeking)){
    if(Number.isFinite(a.duration)) a.currentTime = Math.min(a.duration, target);
    t.pending = 0;
  }
  if(playing && !t.blocked && a.paused && !a.ended){
    a.play().catch(e=>{
      if(track!==t || e.name==='AbortError' || t.finished) return;
      t.blocked = true;
      gate.style.display = 'block';
    });
  }
}

function unlockAudio(){
  if(!track) return;
  track.blocked = false;
  gate.style.display = 'none';
  alignAudio(true);
}

function updateLocalProgress(){
  const a = localAudio;
  const live = !!(track?.ready && Number.isFinite(a.duration) && a.duration);
  for(const id of ['nowProg','miniProg']){
    const el = document.getElementById(id);
    el.style.display = live ? 'block' : 'none';
    el.firstElementChild.style.width = live ? Math.min(100,a.currentTime/a.duration*100)+'%' : '0';
  }
  if(live) document.getElementById('nowMeta').textContent =
    `${S.metaBase} · ${fmt(a.currentTime)} / ${fmt(a.duration)}`;
}

localAudio.addEventListener('loadedmetadata', ()=>{
  if(!track || !localAudio.hasAttribute('src')) return;
  track.ready = true;
  alignAudio(true);
});
localAudio.addEventListener('timeupdate', updateLocalProgress);
localAudio.addEventListener('ended', async ()=>{
  if(!track || track.finished || !localAudio.ended) return;
  track.finished = true;
  if(track.dual) return;
  try{
    await post(`/api/player/${S.curDid}/sync`,{event:'ended', play_id:S.cur.play_id});
    await refresh();
  }catch(e){ toast(e.message,true); }
});
localAudio.addEventListener('error', ()=>{
  if(!track || !localAudio.hasAttribute('src')) return;
  track.finished = true;
  toast(track.dual ? '本机解码失败，音箱继续播放' : '本机无法播放此文件，请检查格式或转码配置',true);
});
