const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require('playwright');
const {html} = JSON.parse(fs.readFileSync(0,'utf8'));
(async() => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({viewport:{width:450,height:760}});
    page.setDefaultTimeout(4000);
    const errors=[], reads=[], deleted=[], gate=Promise.withResolvers(), requested=Promise.withResolvers();
    page.on('pageerror',error=>errors.push(error.message));
    await page.addInitScript(() => {
      const noop = () => {};
      window.Telegram={WebApp:{initData:'local-window-test',ready:noop,expand:noop,onEvent:noop,
        setHeaderColor:noop,setBackgroundColor:noop,BackButton:{onClick:noop,show:noop,hide:noop},
        MainButton:{onClick:noop,show:noop,hide:noop,setText:noop},HapticFeedback:{impactOccurred:noop,selectionChanged:noop}}};
    });
    const rows=Array.from({length:500},(_,i)=>({id:i+1,content:'memo '+(i+1)+' — '+('разная длина '.repeat(i%8)),
      created_at:new Date(1796600000000-i*3600000).toISOString(),source_type:'manual'}));
    await page.route('**/*',async route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.pathname==='/app')return route.fulfill({body:html,contentType:'text/html'});
      if(url.pathname.endsWith('/stats'))return route.fulfill({json:{total_memories:rows.length,limit:500}});
      if(url.pathname.endsWith('/memories')){
        assert.equal(req.headers().authorization,'tma local-window-test');
        const offset=Number(url.searchParams.get('offset'));reads.push(offset);
        if(offset===100){requested.resolve();await gate.promise;}
        return route.fulfill({json:{memories:rows.slice(offset,offset+50)}});
      }
      if(req.method()==='DELETE'){
        const id=Number(url.pathname.split('/').at(-1));deleted.push(id);
        if(id===6)return route.fulfill({status:503,json:{error:'temporary'}});
        rows.splice(rows.findIndex(r=>r.id===id),1);return route.fulfill({json:{ok:true}});
      }
      return route.fulfill({body:'',contentType:'application/javascript'});
    });
    await page.goto('http://ui.test/app?tab=memories');
    const input=page.locator('#search-input'), more=page.getByRole('button',{name:'Искать дальше'});
    const prior=page.locator('#memory-window-prev'), next=page.locator('#memory-window-next');
    const ids=()=>page.locator('.memory-card').evaluateAll(es=>es.map(e=>+e.dataset.id));
    await page.locator('#mem-1').waitFor();
    await input.fill('memo');
    for(let i=2;i<=10;i++){
      await more.click();
      if(i===3){
        await requested.promise;
        const key=page.locator('#mem-29 button');await key.focus();
        await key.evaluate(el=>window.focusedMemoryButton=el);
        gate.resolve();
        await next.waitFor();
        assert.equal(await key.evaluate(el=>el===document.activeElement&&el===window.focusedMemoryButton),true);
        await next.click();
      }
      await page.locator('#mem-'+(50*i)).waitFor();
    }
    await more.click();await more.waitFor({state:'hidden'});
    const calls=[...reads];assert.deepEqual(calls,[0,50,100,150,200,250,300,350,400,450,500]);
    await input.fill('mem');
    assert.deepEqual(await ids(),Array.from({length:100},(_,i)=>i+1),'new query must start at the first matching row');
    const created=await input.evaluate(el=>{
      const list=document.getElementById('memory-list'), card=document.getElementById('mem-1');
      const monitor=new MutationObserver(()=>{});monitor.observe(list,{childList:true});
      el.value='memo';el.dispatchEvent(new Event('input',{bubbles:true}));
      const changes=monitor.takeRecords().reduce((n,r)=>n+r.addedNodes.length+r.removedNodes.length,0);monitor.disconnect();
      return {changes,sameRow:card===document.getElementById('mem-1'),focus:document.activeElement===el};
    });
    assert.deepEqual(created,{changes:0,sameRow:true,focus:true});
    const seen=new Set(await ids());
    while(await next.isVisible()){
      await next.click();const rows=await ids();
      assert.equal(rows.length,100);assert.equal(new Set(rows).size,100);
      rows.forEach(id=>seen.add(id));
    }
    assert.equal(seen.size,500);assert.equal((await ids()).at(-1),500);
    while(await prior.isVisible())await prior.click();
    assert.equal((await ids())[0],1);assert.deepEqual(reads,calls);
    await input.fill('memo 1');assert.equal((await ids())[0],1);
    await next.click();assert.ok((await ids()).includes(199));
    await prior.click();
    await input.fill('memo');
    const scroll=await page.evaluate(()=>{
      const pane=document.getElementById('page-memories'), row=document.getElementById('mem-79');
      row.scrollIntoView({block:'center'});const before=row.getBoundingClientRect().top;
      document.getElementById('memory-window-next').click();
      return {before,after:row.getBoundingClientRect().top,same:row===document.getElementById('mem-79'),scrolled:pane.scrollTop>0};
    });
    assert.ok(scroll.same&&scroll.scrolled&&Math.abs(scroll.before-scroll.after)<=3,JSON.stringify(scroll));
    await prior.click();
    await input.fill('memo 6');await page.locator('#mem-6').hover();await page.locator('#mem-6 button').click();
    const clicked = await page.locator('#mem-6').elementHandle();
    await input.fill('memo 2'); await input.fill('memo 6');
    await page.locator('.toast-undo').waitFor();
    assert.equal(await clicked.evaluate(el=>el===document.getElementById('mem-6')),true,'the in-flight removal must keep its source row across filters');
    await input.fill('memo 2');assert.equal(await page.locator('#mem-6').count(),0);
    await input.fill('memo 6');
    assert.equal(await page.locator('#mem-6').evaluate(el=>el.style.height),'0px');
    await page.locator('.toast-undo').click();
    assert.equal(await page.locator('#mem-6').evaluate(el=>el.style.height),'');
    assert.deepEqual(deleted,[]);
    for(const id of [6,7]){
      await input.fill('memo '+id);await page.locator('#mem-'+id).hover();await page.locator('#mem-'+id+' button').click();
      await page.locator('.toast-undo:not([disabled])').waitFor();
      await input.fill('not a match');
      await page.evaluate(()=>flushPendingDeletions());
      await input.fill('memo '+id);
      if(id===6)assert.equal(await page.locator('#mem-6').evaluate(el=>el.style.height),'');
      else assert.equal(await page.locator('#mem-7').count(),0);
    }
    assert.deepEqual(deleted,[6,7]);assert.deepEqual(reads,calls);assert.deepEqual(errors,[]);
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
