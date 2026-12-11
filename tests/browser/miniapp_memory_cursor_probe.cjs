const {chromium}=require('playwright'), assert=require('node:assert/strict');
module.exports=async function verifyCursor({html,scenario}){
  const browser=await chromium.launch();let page;
  try{
    page=await browser.newPage();page.setDefaultTimeout(3500);
    const calls=[],writes=[],errors=[], data=Array.from({length:77},(_,i)=>({id:i+1,content:'memo '+(i+1),created_at:'2026-10-10T12:00:00Z'}));
    const listed=Array.from({length:6},()=>Promise.withResolvers()), removed=new Map([5,9].map(id=>[id,Promise.withResolvers()]));
    await page.addInitScript(()=>{const f=()=>{};window.Telegram={WebApp:{initData:'fixture',ready:f,expand:f,onEvent:f,setHeaderColor:f,setBackgroundColor:f,BackButton:{onClick:f,show:f,hide:f},MainButton:{onClick:f,setText:f,show:f,hide:f},HapticFeedback:{selectionChanged:f,impactOccurred:f,notificationOccurred:f}}};});
    page.on('pageerror',e=>errors.push(e.message));await page.clock.install();
    await page.route('**/*',r=>{
      const req=r.request(),u=new URL(req.url());
      if(u.pathname==='/app')return r.fulfill({body:html,contentType:'text/html'});
      if(u.pathname.endsWith('/stats'))return r.fulfill({json:{total_memories:data.length,limit:500}});
      if(u.pathname.endsWith('/memories')){
        assert.equal(req.headers().authorization,'tma fixture');
        const offset=Number(u.searchParams.get('offset'));calls.push(offset);
        listed[calls.length-1].resolve({route:r,offset});return;
      }
      if(req.method()==='DELETE'){
        assert.equal(req.headers().authorization,'tma fixture');
        const id=Number(u.pathname.split('/').at(-1));writes.push(id);removed.get(id).resolve(r);return;
      }
      if(u.pathname.endsWith('/settings'))return r.fulfill({json:{settings:{model:'model',temperature:null,tts_temperature:null},available_models:[]}});
      if(u.pathname.endsWith('/roles')||u.pathname.endsWith('/voices'))return r.fulfill({json:{}});
      return r.fulfill({body:'',contentType:'application/javascript'});
    });
    const answer=async(i,expected)=>{const {route,offset}=await listed[i].promise;assert.equal(offset,expected);await route.fulfill({json:{memories:data.slice(offset,offset+50)}});};
    const erase=async(id)=>{await page.locator('#mem-'+id).hover();await page.locator('#mem-'+id+' button').click();await page.clock.runFor(210);};
    const finish=async(id,ok)=>{const r=await removed.get(id).promise;if(ok)data.splice(data.findIndex(m=>m.id===id),1);await r.fulfill({status:ok?200:503,json:{ok}});};
    const waitList=()=>page.waitForFunction(()=>!isFetching);
    await page.goto('http://ui.test/app?tab=memories');await answer(0,0);await waitList();
    const input=page.locator('#search-input'),more=page.locator('#memory-more');
    await input.fill('memo');await erase(5);
    if(scenario==='delete_cursor_sequential'){
      await page.clock.runFor(5100);await finish(5,true);
      await page.locator('#mem-5').waitFor({state:'detached'});
      await more.click();await answer(1,49);
    }else{
      await erase(9);
      await more.focus(); await more.press('Enter');const stale=await listed[1].promise;assert.equal(stale.offset,50);
      await page.clock.runFor(5100);
      await Promise.all([removed.get(5).promise,removed.get(9).promise]);
      const departed=scenario==='delete_cursor_navigation';
      if(departed)await page.locator('#tab-settings').click();
      await finish(5,true);await page.locator('#mem-5').waitFor({state:'detached'});
      await stale.route.fulfill({json:{memories:[{id:999,content:'obsolete',created_at:'2026-10-10T12:00:00Z'}]}}).catch(()=>{});
      await page.clock.runFor(250);assert.deepEqual(calls,[0,50]);
      const both=scenario==='delete_cursor_parallel';
      await finish(9,both);
      if(!both)await page.waitForFunction(()=>!pendingDeletions[9]);
      if(departed){
        await page.clock.runFor(600);assert.deepEqual(calls,[0,50]);
        await page.locator('#tab-memories').click();await more.click();
      }
      await answer(2,both?48:49);
      assert.deepEqual(writes,[5,9]);
    }
    await waitList();await page.locator('#mem-77').waitFor();
    assert.deepEqual(await page.locator('.memory-card').evaluateAll(es=>es.map(e=>+e.dataset.id)),data.map(m=>m.id));
    assert.equal(await page.locator('#mem-999').count(),0);
    assert.equal(await more.isVisible(),false);assert.deepEqual(errors,[]);
  }finally{await browser.close();}
};
