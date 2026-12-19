// 在 Actions 已安装的 Chrome 中访问同一份 amd64 镜像。
const assert = require('node:assert/strict');
const {chromium} = require('playwright-core');

(async()=>{
  const browser = await chromium.launch({channel:'chrome', args:['--autoplay-policy=no-user-gesture-required']});
  try {
    const page = await browser.newPage({viewport:{width:390,height:844}});
    page.setDefaultTimeout(8000);
    const errors = [], playRequests = [], syncRequests = [];
    page.on('pageerror', e=>{ errors.push(e.message); console.error(e); });
    page.on('request', r=>{
      if(r.url().endsWith('/play')) playRequests.push(r.url());
      if(r.url().endsWith('/sync')) syncRequests.push(r.url());
    });
    await page.goto('http://127.0.0.1:18080/');
    await page.waitForFunction(()=>document.querySelector('#selDevice').options.length===3 &&
      document.querySelector('#badgeLib').textContent==='音乐 2');
    await page.click('[data-tab="library"]');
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
    await page.click('#songList button:first-child');
    await page.waitForFunction(()=>document.querySelector('audio').currentTime>0.1);
    assert.match(playRequests[0],/local:.*\/play$/);
    await page.click('#clearSearch');
    await page.waitForFunction(()=>document.querySelectorAll('#songList tr').length===2);
    await page.click('[data-tab="play"]');
    await page.evaluate(()=>localStorage.setItem('mibox.offset.test','-0.25'));
    await page.selectOption('#selDevice','dual:test');
    assert.equal(await page.textContent('#offsetValue'),'-0.3 秒');
    assert.equal(await page.evaluate(()=>localStorage.getItem('mibox.offset.test')),'-0.3');
    await page.click('#offsetReset');
    await page.press('#offset','ArrowRight');
    assert.equal(await page.textContent('#offsetValue'),'+0.1 秒');
    await page.press('#offset','ArrowLeft');
    assert.equal(await page.textContent('#offsetValue'),'0.0 秒');
    await page.click('#delay');
    assert.equal(await page.textContent('#offsetValue'),'-0.1 秒');
    await page.click('[data-tab="library"]');
    await page.click('[data-lib="artists"]');
    await page.click('#artistList button:first-child');
    await page.waitForFunction(()=>document.querySelector('audio').currentTime>0.5 &&
      document.querySelector('#nowMeta').textContent.includes('1/2'));
    assert.equal(playRequests.length,2);
    assert.match(playRequests[1],/\/test\/play$/);
    await page.click('[data-tab="play"]');
    await page.getByRole('button',{name:'暂停',exact:true}).click();
    await page.waitForFunction(()=>document.querySelector('#nowMeta').textContent.includes('paused'));
    const pos = await page.evaluate(()=>document.querySelector('audio').currentTime);
    await page.click('#advance');
    assert.equal(await page.textContent('#offsetValue'),'0.0 秒');
    assert(Math.abs((await page.evaluate(()=>document.querySelector('audio').currentTime))-pos-0.1)<0.02);
    await page.getByRole('button',{name:'继续',exact:true}).click();
    await page.waitForFunction(()=>!document.querySelector('audio').paused);
    await page.evaluate(()=>{ document.querySelector('audio').currentTime=29.99; });
    await page.waitForFunction(()=>document.querySelector('audio').ended);
    assert.equal(syncRequests.length,0);
    await page.getByRole('button',{name:'下一首',exact:true}).first().click();
    await page.waitForFunction(()=>document.querySelector('#nowMeta').textContent.includes('2/2'));
    await page.click('#delay');
    await page.reload();
    await page.waitForFunction(()=>document.querySelector('#offsetValue').textContent==='-0.1 秒');
    await page.click('#offsetReset');
    await page.getByRole('button',{name:'停止',exact:true}).click();
    await page.waitForFunction(()=>!document.querySelector('audio').hasAttribute('src'));
    await page.goto('http://127.0.0.1:18080/admin');
    await page.fill('#pw','123456');
    await page.press('#pw','Enter');
    await page.waitForFunction(()=>document.getElementById('airDid').options.length===2);
    assert.deepEqual(errors,[]);
    console.log('Search, collapse, manual selection, dual playback, offsets, admin passed');
  } finally { await browser.close(); }
})().catch(e=>{ console.error(e); process.exitCode=1; });
