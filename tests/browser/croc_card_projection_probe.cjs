module.exports = async function checkCardProjection({page, payload, assert}) {
    const day = (i) => '2026-11-0'+(i+1), card = (i) => page.locator('#croc-card-'+day(i)+'-easy');
    const rows = [0,1,2,3].map(i => ({date:day(i),difficulty:'easy',target_word:'fixture '+i,image_prompt:'initial '+i,
      image_file_id:'img'+i,image_model:'fixture',content_revision:1}));
    const pictures=[], writes=[], held=Promise.withResolvers(), saved=Promise.withResolvers();
    const image = (route,color='red') => route.fulfill({body:Buffer.from(payload.pictures[color],'base64'),contentType:'image/jpeg',headers:{'cache-control':'private, no-store'}});
    let lists=0;
    await page.route('**/api/**', route => {
      const req=route.request(), url=new URL(req.url());
      if(url.pathname==='/api/admin/dailycroc/image'){
        const id=url.searchParams.get('file_id');pictures.push(id);
        if(id==='img0' && pictures.filter(x=>x===id).length===1){
          if(payload.case==='pending'||payload.case==='replaced'){held.resolve(route);return;}
          if(payload.case==='retry')return route.fulfill({status:503,json:{error:'busy'}});
        }
        return image(route,id==='replacement'?'blue':'red');
      }
      if(url.pathname==='/api/admin/dailycroc/prompt'){writes.push(req.postDataJSON());saved.resolve(route);return;}
      const data=url.pathname==='/api/admin/dailycroc'?{puzzles:++lists===1?rows:[...rows].reverse()}:
        url.pathname==='/api/admin/dailycroc/models'?{settings_revision:1,text_models:[],text_processes:[],image_models:[],default_image_model:'fixture'}:{};
      return route.fulfill({json:data});
    });
    await page.goto('http://natal.test/admin_daily#croc');
    await page.waitForFunction(()=>[...document.querySelectorAll('.puzzle-card')].filter(c=>c.id.startsWith('croc-card-')).length===4);
    const ready=async i=>{const img=card(i).locator('.image-preview');await img.evaluate(el=>el.decode());return img.evaluate(el=>{
      const canvas=document.createElement('canvas');canvas.width=1;canvas.height=1;const c=canvas.getContext('2d');
      c.drawImage(el,0,0,1,1);return {width:el.naturalWidth,pixel:Array.from(c.getImageData(0,0,1,1).data)};
    });};
    await page.waitForFunction(()=>['02','03','04'].every(d=>document.getElementById('croc-card-2026-11-'+d+'-easy')?.querySelector('img')?.naturalWidth===16));
    if(payload.case==='preserve'){await page.waitForFunction(()=>document.getElementById('croc-card-2026-11-01-easy')?.querySelector('img')?.naturalWidth===16);await ready(0);}
    else if(payload.case==='retry')await card(0).getByText('Ошибка загрузки').waitFor();
    else await held.promise;
    await page.evaluate(()=>{window.beforeCroc=[...document.querySelectorAll('#croc-puzzle-container .image-preview')];});
    const edit=card(0).locator('[data-croc-action=editPrompt]');
    await edit.click();await card(0).locator('textarea').fill('changed one');await card(0).locator('[data-croc-action=savePrompt]').click();
    const receipt=await saved.promise;
    const other=card(1).locator('[data-croc-action=editPrompt]');
    if(payload.case==='preserve'){
      await other.click();const input=card(1).locator('textarea');await input.fill('unsaved neighbour');
      await card(1).getByText('Есть несохранённый промпт.').waitFor();
      await input.focus();await input.press('End');await input.press('Shift+ArrowLeft');await input.press('Shift+ArrowLeft');
    }else await other.focus();
    await page.evaluate(()=>{window.focusBeforeCroc=document.activeElement;});
    rows[0]={...rows[0],content_revision:2,image_prompt:'changed one',image_file_id:payload.case==='replaced'?'replacement':'img0'};
    await receipt.fulfill({json:{puzzle:rows[0]}});
    await card(0).getByText(/Сохранение подтверждено/).waitFor();
    if(payload.case==='pending'||payload.case==='replaced')await image(await held.promise);
    await page.waitForFunction(()=>[...document.querySelectorAll('#croc-puzzle-container .image-preview')].every(im=>im.naturalWidth===16));
    const pixel=await ready(0);assert.equal(pixel.width,16);
    assert.equal(pixel.pixel[0]>pixel.pixel[2],payload.case!=='replaced');
    assert.equal(writes.length,1);assert.equal(writes[0].expected_revision,1);
    const before=await page.evaluate(()=>({same:document.activeElement===window.focusBeforeCroc,focus:document.activeElement.tagName,
      direction:document.activeElement.selectionDirection, text:document.activeElement.value,
      retained:[...document.querySelectorAll('#croc-puzzle-container .image-preview')].map((im,i)=>im===window.beforeCroc[i])}));
    assert.ok(before.same);assert.equal(before.focus,payload.case==='preserve'?'TEXTAREA':'BUTTON');
    if(payload.case==='preserve'){assert.equal(before.direction,'backward');assert.equal(before.text,'unsaved neighbour');}
    assert.deepEqual(before.retained,[payload.case==='preserve'||payload.case==='pending',true,true,true]);
    assert.deepEqual(pictures.slice(4),payload.case==='replaced'?['replacement']:payload.case==='retry'?['img0']:[]);
    if(payload.case==='retry'){
      const nf=pictures.length;await page.locator('[data-croc-action=loadPuzzles]').click();
      await page.waitForFunction(()=>document.getElementById('croc-puzzle-container').firstElementChild.id==='croc-card-2026-11-04-easy'&&
        [...document.querySelectorAll('#croc-puzzle-container .image-preview')].every(im=>im.naturalWidth===16));
      assert.equal(lists,2);assert.deepEqual(pictures.slice(nf).sort(),['img0','img1','img2','img3']);
      assert.equal((await ready(0)).width,16);
    }
};
