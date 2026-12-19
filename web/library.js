let activeLib = 'songs';
let query = '', libraryRequest = 0;
const kw = document.getElementById('kw');
const clearSearch = document.getElementById('clearSearch');
const moreSongs = document.getElementById('moreSongs');

function searchSongs(){
  query = kw.value.trim();
  clearSearch.hidden = !query;
  document.querySelector('#libTabs [data-lib="songs"]').click();
}
document.getElementById('searchForm').onsubmit = e=>{
  e.preventDefault();
  searchSongs();
};
clearSearch.onclick = ()=>{ kw.value = ''; searchSongs(); kw.focus(); };

// 音乐库里的四个标签：所有歌曲 / 文件夹 / 歌手 / 歌单
document.querySelectorAll('#libTabs button').forEach(b=>{
  b.onclick = () => {
    document.querySelectorAll('#libTabs button').forEach(x=>x.classList.remove('active'));
    document.querySelectorAll('.libview').forEach(x=>x.classList.remove('active'));
    b.classList.add('active');
    activeLib = b.dataset.lib;
    document.getElementById('lib-'+activeLib).classList.add('active');
    loadLibrary().catch(e=>toast('读取失败: '+e.message, true));
  };
});

// 点空白处 / 按 Esc 收起「加入歌单」菜单
document.addEventListener('click', e=>{
  const m = document.getElementById('pickMenu');
  if(m.style.display === 'block' && !m.contains(e.target) && !e.target.closest('.addpick')){
    closePick();
  }
});
document.addEventListener('keydown', e=>{ if(e.key === 'Escape') closePick(); });

async function loadLibrary(){
  const id = ++libraryRequest;
  const counts = await api('/api/playlists');
  if(id!==libraryRequest) return;
  S.playlistCounts = counts;
  if(activeLib==='songs'){
    await loadSongs(id, 0);
  }else if(activeLib==='playlists'){
    renderPlaylists(counts);
  }else{
    const kind = activeLib==='folders' ? 'folder' : 'artist';
    const groups = await api('/api/'+activeLib);
    if(id===libraryRequest) renderGroups(kind, groups);
  }
}

async function loadSongs(id, offset){
  const list = document.getElementById('songList');
  moreSongs.hidden = true;
  if(!offset){
    document.getElementById('libTitle').textContent = query ? '搜索结果' : '所有歌曲';
    document.getElementById('libCount').textContent = '读取中…';
    list.replaceChildren();
  }
  const params = new URLSearchParams({q:query, offset, limit:200});
  const d = await api('/api/library?'+params);
  if(id!==libraryRequest) return;
  document.getElementById('libCount').textContent =
    (query ? `「${query}」 · ` : '') + `共 ${d.total} 首`;
  if(d.total){
    list.insertAdjacentHTML('beforeend', songRows(d.songs, null, offset));
  }else{
    list.innerHTML = '<tr><td class="empty">'+(query?'没有匹配的歌曲':'曲库为空，请先扫描音乐目录')+'</td></tr>';
  }
  moreSongs.hidden = list.rows.length >= d.total;
  moreSongs.onclick = ()=>loadSongs(id, list.rows.length).catch(e=>toast(e.message,true));
}

/* ---------- 通用行渲染 ---------- */
function songRows(songs, fromPlaylist, offset=0){
  if(!songs || !songs.length) return '<tr><td class="hint">没有曲目</td></tr>';
  return songs.map((s,i)=>`<tr>
    <td>${offset+i+1}</td>
    <td>${esc(s.name)}</td>
    <td>${esc(s.artist)}</td>
    <td class="hint">${esc(s.folder)}</td>
    <td class="mono">${s.duration?fmt(s.duration):'--:--'}</td>
    <td class="ops">
      <button class="ghost mini" onclick="playSong(this)" data-rel="${esc(s.rel)}">播放</button>
      ${fromPlaylist
        ? `<button class="ghost mini" onclick="removeFromPlaylist(this)" data-rel="${esc(s.rel)}" data-pl="${esc(fromPlaylist)}">移出</button>`
        : `<button class="ghost mini addpick" onclick="pickPlaylist(this)" data-rel="${esc(s.rel)}" data-name="${esc(s.name)}">加入歌单</button>`}
    </td></tr>`).join('');
}
function renderGroups(kind, map){
  collapse(document.getElementById(kind+"List"));
  const names = Object.keys(map||{});
  const label = kind === 'folder' ? '文件夹' : '歌手';
  const total = names.reduce((a,n)=>a+map[n], 0);
  document.getElementById(kind+'Count').textContent =
    names.length ? `${names.length} 个${label} · 共 ${total} 首` : '';
  document.getElementById(kind+'List').innerHTML = names.length
    ? names.map(n=>`<tr>
        <td class="gname">${esc(n)}</td>
        <td class="hint">${map[n]} 首</td>
        <td class="ops" style="width:190px">
          <button class="ghost mini" onclick="playGroup(this)" data-kind="${kind}" data-name="${esc(n)}">播放</button>
          <button class="ghost mini tgl" aria-expanded="false" onclick="toggleGroup(this)" data-kind="${kind}" data-name="${esc(n)}">展开</button>
        </td></tr>`).join('')
    : `<tr><td class="hint">曲库为空，先扫描音乐目录</td></tr>`;
}
function renderPlaylists(map){
  collapse(document.getElementById("playlistList"));
  const names = Object.keys(map||{});
  document.getElementById('plCount').textContent = names.length ? `共 ${names.length} 个` : '';
  document.getElementById('playlistList').innerHTML = names.length
    ? names.map(n=>`<tr data-name="${esc(n)}">
        <td class="gname">${esc(n)}</td>
        <td class="hint">${map[n]} 首</td>
        <td class="ops" style="width:250px">
          <button class="ghost mini" onclick="playPlaylist(this)" data-name="${esc(n)}">播放</button>
          <button class="ghost mini tgl" aria-expanded="false" onclick="toggleGroup(this)" data-kind="playlist" data-name="${esc(n)}">展开</button>
          <button class="ghost mini danger" onclick="deletePlaylist(this)" data-name="${esc(n)}">删除</button>
        </td></tr>`).join('')
    : `<tr><td class="hint">还没有歌单，上面新建一个</td></tr>`;
}

/* 把歌曲表插到某一行的正下方（而不是追加到表格末尾） */
function insertSongsUnder(row, html){
  const td = document.createElement('td');
  td.colSpan = Math.max(1, row.children.length);
  td.innerHTML = `<div class="sublist">${html}</div>`;
  const tr = document.createElement('tr');
  tr.className = 'expandrow';
  tr.appendChild(td);
  row.after(tr);
}

/* ---------- 播放 ---------- */
async function playSong(btn){
  try{
    await post(`/api/player/${S.curDid}/play`,{song: btn.dataset.rel});
    await refresh();
    toast('正在播放 · '+(S.cur?.current?.name || btn.dataset.rel));
  }catch(e){ toast(e.message, true); }
}
async function playGroup(btn){
  const key = btn.dataset.kind === 'folder' ? 'folder' : 'artist';
  try{
    await post(`/api/player/${S.curDid}/play`, {[key]: btn.dataset.name});
    toast(`开始播放「${btn.dataset.name}」`);
    refresh();
  }catch(e){ toast('播放失败: '+e.message, true); }
}
async function playPlaylist(btn){
  try{
    await post(`/api/player/${S.curDid}/play`, {playlist: btn.dataset.name});
    toast(`开始播放歌单「${btn.dataset.name}」`);
    refresh();
  }catch(e){ toast('播放失败: '+e.message, true); }
}
// 开关状态在发请求前更新。撤销或切换后，旧请求即使更晚完成也不能插回表格。
const expanded = new WeakMap();
function collapse(list){
  const active = expanded.get(list);
  if(!active) return;
  active.btn.setAttribute('aria-expanded','false');
  active.btn.textContent = '展开';
  list.querySelector('.expandrow')?.remove();
  expanded.delete(list);
}

async function toggleGroup(btn){
  const {kind, name} = btn.dataset;
  const row = btn.closest('tr'), list = row.parentElement;
  const wasOpen = expanded.get(list)?.btn === btn;
  collapse(list);
  if(wasOpen) return;
  const active = {btn};
  expanded.set(list,active);
  btn.setAttribute('aria-expanded','true');
  btn.textContent = '收起';
  insertSongsUnder(row, '<span class="hint">读取中…</span>');
  const isPlaylist = kind==='playlist';
  try{
    const params = new URLSearchParams({[kind]:name, limit:S.lastLibCount || 500});
    const d = await api(isPlaylist ? '/api/playlists/'+encodeURIComponent(name) : '/api/library?'+params);
    if(expanded.get(list)!==active || !row.isConnected) return;
    const body = d.total
      ? `<table class="songtable">${songRows(d.songs, isPlaylist ? name : null)}</table>`
      : '<div class="empty">没有曲目</div>';
    row.nextElementSibling.querySelector('.sublist').innerHTML =
      `<div class="hint">「${esc(name)}」· ${d.total} 首</div>${body}`;
  }catch(e){
    if(expanded.get(list)===active){ collapse(list); toast(e.message,true); }
  }
}

async function rescan(){
  toast('正在扫描音乐目录…');
  await post('/api/library/scan');
  await loadLibrary();
  refresh();
  toast('扫描完成');
}

/* ---------- 歌单 ---------- */
async function createPlaylist(){
  const el = document.getElementById('newPlName');
  const name = el.value.trim();
  if(!name){ toast('请先填歌单名', true); return; }
  try{
    await post('/api/playlists', {name});
    el.value = '';
    toast(`已新建歌单「${name}」`);
    await loadLibrary();
  }catch(e){ toast('新建失败: '+e.message, true); }
}
async function deletePlaylist(btn){
  const name = btn.dataset.name;
  if(!confirm(`删除歌单「${name}」？\n只删这个歌单，不会删任何音乐文件。`)) return;
  try{
    await api(`/api/playlists/${encodeURIComponent(name)}`, {method:'DELETE'});
    toast(`已删除歌单「${name}」`);
    await loadLibrary();
  }catch(e){ toast('删除失败: '+e.message, true); }
}
async function removeFromPlaylist(btn){
  try{
    await post(`/api/playlists/${encodeURIComponent(btn.dataset.pl)}/remove`, {song: btn.dataset.rel});
    toast('已移出歌单');
    await loadLibrary();
    const toggle = Array.from(document.querySelectorAll('#playlistList .tgl'))
      .find(b=>b.dataset.name===btn.dataset.pl);
    if(toggle) await toggleGroup(toggle);
  }catch(e){ toast('移出失败: '+e.message, true); }
}

/* ---------- 加入歌单的弹出菜单 ---------- */
let PICK_REL = '';
function pickPlaylist(btn){
  PICK_REL = btn.dataset.rel;
  const m = document.getElementById('pickMenu');
  const names = Object.keys(S.playlistCounts||{});
  m.innerHTML = (names.length
      ? names.map(n=>`<button onclick="pickChoose(this)" data-name="${esc(n)}">${esc(n)}
           <span class="hint">${S.playlistCounts[n]} 首</span></button>`).join('')
      : '<div class="hint" style="padding:6px 10px">还没有歌单，先新建一个</div>')
    + '<div class="sep"></div><button onclick="pickNew()">＋ 新建歌单…</button>';
  m.style.display = 'block';
  // 贴着按钮右下角展开，靠近视口边缘时向内收
  const r = btn.getBoundingClientRect(), w = m.offsetWidth, h = m.offsetHeight;
  let x = Math.min(r.left, window.innerWidth - w - 8);
  let y = r.bottom + 6;
  if(y + h > window.innerHeight - 8) y = Math.max(8, r.top - h - 6);
  m.style.left = Math.max(8, x) + 'px';
  m.style.top = y + 'px';
}
function closePick(){ document.getElementById('pickMenu').style.display = 'none'; }
async function pickChoose(btn){ await addToPlaylist(btn.dataset.name, PICK_REL); }
async function pickNew(){
  const n = prompt('新歌单名：');
  if(!n || !n.trim()) return;
  await addToPlaylist(n.trim(), PICK_REL);
}
async function addToPlaylist(name, rel){
  closePick();
  try{
    const r = await post(`/api/playlists/${encodeURIComponent(name)}/songs`, {song: rel});
    S.playlistCounts = r.playlists || S.playlistCounts;
    toast(r.added ? `已加入歌单「${r.name}」` : `「${r.name}」里已经有这首歌了`);
    if(activeLib === 'playlists') await loadLibrary();
  }catch(e){ toast('加入失败: '+e.message, true); }
}
