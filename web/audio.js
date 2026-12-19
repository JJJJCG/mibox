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
  alignAudio();
}
offsetSlider.oninput = ()=>setOffset(Number(offsetSlider.value));
document.getElementById('advance').onclick = ()=>setOffset(offsetSeconds+offsetStep);
document.getElementById('delay').onclick = ()=>setOffset(offsetSeconds-offsetStep);
document.getElementById('offsetReset').onclick = ()=>setOffset(0);

function clearAudio(){
  track?.requests.abort();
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
    // 状态刷新只负责切歌和暂停/继续，同一首播放中不检查或纠正时间差。
    if(track.state===p.state) return;
    track.waitingForStart = false;
    track.state = p.state;
    track.position = p.position;
    track.sampledAt = sampledAt;
    alignAudio();
    return;
  }

  clearAudio();
  const next = track = {
    id, dual:S.dual, state:p.state, position:p.position, sampledAt,
    flac:/\.flac$/i.test(p.current.rel),
    base:`/api/player/${p.did}`, playId:p.play_id, requests:new AbortController(),
    waitingForStart:S.dual && p.state==='playing', triedMp3:false,
    pending:S.dual ? 0 : offsetSeconds, ready:false, blocked:false, finished:false
  };
  if(next.waitingForStart) waitForSpeaker(next);
  try{
    const src = next.dual
      ? (await api(`${next.base}/mirror?play_id=${next.playId}`,
          {cache:'no-store',signal:next.requests.signal})).url
      : p.current.url;
    if(track!==next) return;
    loadSource(next,src);
  }catch(e){
    if(track===next){
      next.finished = true;
      toast('本机无法取得音频地址，请重新点播',true);
    }
  }
}

async function waitForSpeaker(t){
  const sent = performance.now();
  const controller = new AbortController();
  t.requests.signal.addEventListener('abort',()=>controller.abort(),{once:true});
  const timer = setTimeout(()=>controller.abort(),4500);
  try{
    const start = await api(`${t.base}/start?play_id=${t.playId}`,
      {cache:'no-store',signal:controller.signal});
    if(track!==t || !t.waitingForStart) return;
    const received = performance.now();
    const rtt = Math.max(0,received-sent-start.waited*1000);
    t.position = start.position;
    t.sampledAt = received-rtt/2;
  }catch(e){
    // 网络超时保留第一次状态快照，不再反复请求或挪动播放进度。
    if(track===t && t.waitingForStart) console.warn('起播时间获取失败，沿用播放器时间',e);
  }finally{
    clearTimeout(timer);
    if(track===t && t.waitingForStart){
      t.waitingForStart = false;
      alignAudio();
    }
  }
}

function loadSource(t,src){
  t.ready = false;
  t.direct = src.startsWith('/browser/music/');
  localAudio.src = src;
  localAudio.load();
}

async function useMp3(t){
  t.triedMp3 = true;
  clearTimeout(delayTimer);
  if(!t.dual && t.ready) t.pending += localAudio.currentTime;
  t.ready = false;
  gate.style.display = 'none';
  toast('本机正在准备 MP3 兼容音频…');
  try{
    const result = await api(`${t.base}/browser-mp3?play_id=${t.playId}`,
      {method:'POST',signal:t.requests.signal});
    if(track===t) loadSource(t,result.url);
  }catch(e){
    if(track!==t) return;
    t.finished = true;
    toast('本机转码失败，请检查音频文件和 FFmpeg'+(t.dual?'，音箱继续播放':''),true);
  }
}

function alignAudio(){
  const a = localAudio, t = track;
  if(!t?.ready || t.finished || t.waitingForStart) return;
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
  // 预加载、解码或转码耗时计入起播位置。独播只应用一次增量。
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
    if(playing && !t.blocked) delayTimer = setTimeout(alignAudio, -target*1000+1);
    return;
  }
  if(t.dual || t.pending){
    if(Number.isFinite(a.duration)) a.currentTime = Math.min(a.duration, target);
    t.pending = 0;
  }
  if(playing && !t.blocked && a.paused && !a.ended){
    a.play().catch(e=>{
      if(track!==t || e.name!=='NotAllowedError' || !t.ready || t.finished) return;
      t.blocked = true;
      gate.style.display = 'block';
    });
  }
}

function unlockAudio(){
  if(!track) return;
  track.blocked = false;
  gate.style.display = 'none';
  alignAudio();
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
  if(!track || !localAudio.hasAttribute('src') || !localAudio.readyState || track.ready) return;
  track.ready = true;
  alignAudio();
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
localAudio.addEventListener('error', async ()=>{
  const t = track, code = localAudio.error?.code;
  if(!t || t.finished || !localAudio.hasAttribute('src') || !code || code===1) return;
  if(!t.flac && t.direct && !t.triedMp3 && (code===3 || code===4)) return useMp3(t);
  t.finished = true;
  t.ready = false;
  clearTimeout(delayTimer);
  gate.style.display = 'none';
  const reason = code===2 ? '本机音频加载失败，请检查网络'
    : t.flac ? '本机无法解码此 FLAC，已停止本机播放' : '本机无法解码此音频，请检查文件';
  toast(reason+(t.dual?'，音箱播放不受影响':''),true);
  if(t.dual) return;
  try{
    await post(`${t.base}/sync`,{event:'error',play_id:t.playId});
    if(track===t) await refresh();
  }catch(e){ console.warn('本机播放失败状态上报失败',e); }
});
