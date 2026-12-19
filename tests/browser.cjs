// 在 Actions 已安装的 Chrome 中访问同一份 amd64 镜像。
const assert = require('node:assert/strict');
const {chromium} = require('playwright-core');

(async()=>{
  const browser = await chromium.launch({channel:'chrome', args:['--autoplay-policy=no-user-gesture-required']});
  try {
    const page = await browser.newPage({viewport:{width:1280,height:844}});
    page.setDefaultTimeout(8000);
    const errors = [], playRequests = [], syncRequests = [], volumeRequests = [];
    const startRequests = [], transcodes = [];
    page.on('pageerror', e=>{ errors.push(e.message); console.error(e); });
    page.on('request', r=>{
      if(r.url().endsWith('/play')) playRequests.push(r.url());
      if(r.url().endsWith('/sync')) syncRequests.push(r.postDataJSON().event);
      if(r.url().includes('/start?play_id=')) startRequests.push(r.url());
      if(r.url().includes('/browser-mp3?play_id=') || r.url().includes('/browser/cache/')) transcodes.push(r.url());
      if(r.url().endsWith('/volume')) volumeRequests.push([new URL(r.url()).pathname, r.postDataJSON().volume]);
    });
    await page.goto('http://127.0.0.1:18080/');
    await page.waitForFunction(()=>document.querySelector('#selDevice').options.length===3 &&
      document.querySelector('#badgeLib').textContent==='音乐 2');
    await page.waitForFunction(()=>document.querySelectorAll('#songList tr').length===2);
    for(const width of [1280,900,390]){
      await page.setViewportSize({width,height:844});
      const left = await page.locator('#tab-play').boundingBox();
      const right = await page.locator('#tab-library').boundingBox();
      assert(left && right);
      if(width>=900){
        assert(left.x+left.width<=right.x && Math.abs(left.y-right.y)<2);
      }else{
        assert(left.y+left.height<=right.y+1);
      }
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    }
    assert(await page.isHidden('#speakerVolume'));
    assert(await page.isDisabled('#vol'));
    // 模拟浏览器已有独立音量。点歌、设备切换、调节音箱和轮询均不能覆盖它。
    await page.evaluate(()=>{ document.querySelector('audio').volume=0.625; });
    for(const kind of ['folder','artist','playlist']){
      await page.click(`[data-lib="${kind}s"]`);
      const list = '#'+kind+'List';
      await page.click(list+' .tgl');
      await page.waitForSelector(list+' .expandrow .sublist > div');
      assert.equal(await page.textContent(list+' .tgl'), '收起');
      await page.click(list+' .tgl');
      assert.equal(await page.locator(list+' .expandrow').count(), 0);
    }
    await page.click('[data-lib="folders"]');
    await page.waitForSelector('#folderList .tgl');
    let release;
    const hold = new Promise(resolve=>{release = resolve;});
    await page.route('**/api/library?folder=*', async route=>{ await hold; await route.continue(); });
    const response = page.waitForResponse(r=>r.url().includes('library?folder='));
    await page.click('#folderList .tgl');
    await page.click('#folderList .tgl');
    release();
    await response;
    await page.fill('#kw','晴天');
    await page.press('#kw','Enter');
    await page.waitForSelector('#songList button');
    await page.waitForFunction(()=>document.querySelector('#libCount').textContent.includes('共 1 首'));
    assert.equal(await page.locator('#folderList .expandrow').count(),0);
    assert.equal(await page.locator('#songList tr').count(),1);
    assert.match(await page.textContent('#songList'),/晴天/);
    assert.equal(playRequests.length,0);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    // 浏览器拒绝 FLAC 时保留当前曲目，不能请求有损副本或上报 ended。
    const flacRoute = '**/browser/music/**/*.flac';
    const badFlac = route=>route.fulfill({status:200,contentType:'audio/flac',body:'invalid audio'});
    await page.route(flacRoute,badFlac);
    await page.click('#songList button:first-child');
    await page.waitForFunction(()=>S.cur?.state==='idle' && S.cur.current?.rel.endsWith('.flac'));
    assert.match(await page.textContent('#toast'),/无法解码此 FLAC/);
    assert.deepEqual(syncRequests,['error']);
    assert.deepEqual(transcodes,[]);
    await page.unroute(flacRoute);
    await page.getByRole('button',{name:'继续',exact:true}).click();
    await page.waitForFunction(()=>document.querySelector('audio').currentTime>0.1);
    assert.match(await page.locator('audio').getAttribute('src'),/^\/browser\/music\/.*\.flac$/);
    assert.equal(startRequests.length,0);
    assert.match(playRequests[0],/local:.*\/play$/);
    await page.click('#clearSearch');
    await page.waitForFunction(()=>document.querySelectorAll('#songList tr').length===2);
    assert.equal(await page.evaluate(()=>document.querySelector('audio').volume),0.625);
    await page.setViewportSize({width:1280,height:844});
    await page.selectOption('#selDevice','test');
    assert(await page.isVisible('#speakerVolume'));
    assert.equal(await page.inputValue('#vol'),'20');
    assert.equal(await page.textContent('#volVal'),'20');
    await page.evaluate(()=>localStorage.setItem('mibox.offset.test','-4.5'));
    await page.selectOption('#selDevice','dual:test');
    assert(await page.isVisible('#speakerVolume'));
    assert.equal(await page.inputValue('#vol'),'20');
    assert.equal(await page.textContent('#offsetValue'),'-2.00 秒');
    assert.equal(await page.evaluate(()=>localStorage.getItem('mibox.offset.test')),'-2');
    assert(await page.isDisabled('#delay'));
    await page.click('#advance');
    assert.equal(await page.textContent('#offsetValue'),'-1.95 秒');
    await page.press('#offset','End');
    assert.equal(await page.textContent('#offsetValue'),'+2.00 秒');
    assert(await page.isDisabled('#advance'));
    await page.click('#delay');
    assert.equal(await page.textContent('#offsetValue'),'+1.95 秒');
    await page.click('#offsetReset');
    await page.press('#offset','ArrowRight');
    assert.equal(await page.textContent('#offsetValue'),'+0.05 秒');
    await page.press('#offset','ArrowLeft');
    assert.equal(await page.textContent('#offsetValue'),'0.00 秒');
    await page.click('#delay');
    assert.equal(await page.textContent('#offsetValue'),'-0.05 秒');
    await page.click('[data-lib="artists"]');
    const started = page.waitForResponse(r=>r.url().includes('/test/start?play_id=1'));
    await page.click('#artistList button:first-child');
    const first = await (await started).json();
    assert.equal(first.source,'stream');
    assert(first.position<0.5);
    await page.waitForFunction(()=>document.querySelector('audio').currentTime>0.5 &&
      document.querySelector('#nowMeta').textContent.includes('1/2'));
    // 人为制造进度差，正常刷新不应反复拉回音频，也不应再次校时。
    await page.evaluate(async ()=>{
      document.querySelector('audio').currentTime=5;
      await refresh();
      await refresh();
    });
    assert(await page.evaluate(()=>document.querySelector('audio').currentTime>=4.9));
    assert.equal(startRequests.length,1);
    assert.equal(playRequests.length,2);
    assert.match(playRequests[1],/\/test\/play$/);
    const volumeSet = page.waitForResponse(r=>r.url().endsWith('/test/volume'));
    await page.press('#vol','ArrowRight');
    assert.equal((await volumeSet).status(),200);
    await page.waitForFunction(()=>S.cur.volume===21);
    assert.deepEqual(volumeRequests,[['/api/player/test/volume',21]]);
    assert.equal(await page.evaluate(()=>document.querySelector('audio').volume),0.625);
    await page.getByRole('button',{name:'暂停',exact:true}).click();
    await page.waitForFunction(()=>document.querySelector('#nowMeta').textContent.includes('已暂停'));
    const pos = await page.evaluate(()=>document.querySelector('audio').currentTime);
    await page.click('#advance');
    assert.equal(await page.textContent('#offsetValue'),'0.00 秒');
    assert(Math.abs((await page.evaluate(()=>document.querySelector('audio').currentTime))-pos-0.05)<0.01);
    await page.getByRole('button',{name:'继续',exact:true}).click();
    await page.waitForFunction(()=>!document.querySelector('audio').paused);
    await page.evaluate(()=>{ document.querySelector('audio').currentTime=29.99; });
    await page.waitForFunction(()=>document.querySelector('audio').ended);
    assert.deepEqual(syncRequests,['error']);
    const secondStart = page.waitForResponse(r=>r.url().includes('/test/start?play_id=2'));
    await page.getByRole('button',{name:'下一首',exact:true}).first().click();
    assert.equal((await (await secondStart).json()).source,'stream');
    await page.waitForFunction(()=>document.querySelector('#nowMeta').textContent.includes('2/2'));
    await page.waitForFunction(()=>document.querySelector('audio').currentTime>0.1 &&
      !document.querySelector('audio').paused);
    assert.equal(startRequests.length,2);
    assert.deepEqual(transcodes,[]);
    assert.equal(await page.inputValue('#vol'),'21');
    assert.equal(await page.evaluate(()=>document.querySelector('audio').volume),0.625);
    await page.click('#delay');
    await page.route(flacRoute,badFlac);
    await page.reload();
    await page.waitForFunction(()=>document.querySelector('#offsetValue').textContent==='-0.05 秒');
    await page.waitForFunction(()=>track?.finished && S.dual && S.cur.state==='playing' && S.cur.play_id===2);
    assert.deepEqual(transcodes,[]);
    assert.deepEqual(syncRequests,['error']);
    await page.click('#offsetReset');
    await page.getByRole('button',{name:'停止',exact:true}).click();
    await page.waitForFunction(()=>!document.querySelector('audio').hasAttribute('src'));
    await page.goto('http://127.0.0.1:18080/admin');
    await page.fill('#pw','123456');
    await page.press('#pw','Enter');
    await page.waitForFunction(()=>document.getElementById('airDid').options.length===2);
    assert.equal(await page.inputValue('#airFormat'),'auto');
    assert.equal(await page.isChecked('#airDirect'),false);
    assert.deepEqual(errors,[]);
    console.log('Layout, speaker-only volume, search, collapse, original FLAC only, dual start, no periodic seeks, offsets, admin passed');
  } finally { await browser.close(); }
})().catch(e=>{ console.error(e); process.exitCode=1; });
