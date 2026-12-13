import pytest

from tests.test_admin_daily_accessibility_browser import _page
from tests.test_natal_web_report import _run_browser_regression


@pytest.mark.browser
@pytest.mark.asyncio
async def test_switching_calendar_day_protects_2048_draft_and_keeps_copy_for_comparison():
    _run_browser_regression(
        await _page("/admin_daily"),
        r"""
    page.setDefaultTimeout(2500);
    const puzzles = ['2032-03-13','2032-03-14'].map(date => ({date, status:'ready', revision:1, seed:date}));
    await page.route('**/api/**', route => route.fulfill({json:{puzzles}}));
    await page.goto('http://natal.test/admin_daily#2048');
    const seed = page.locator('#s2048-edit-seed');
    await page.waitForFunction(() => document.getElementById('s2048-edit-seed').value === '2032-03-13');
    await seed.fill('local-seed');
    const nextDay = page.locator('#s2048-puzzles [data-index]').last();
    await nextDay.click();
    await page.getByRole('dialog').waitFor();
    await page.keyboard.press('Escape');
    assert.equal(await seed.inputValue(), 'local-seed');
    await nextDay.click();
    await page.locator('#modal-confirm').click();
    assert.equal(await seed.inputValue(), '2032-03-14');
    await page.locator('#s2048-retained summary').click();
    assert.match(await page.locator('#s2048-retained-draft').innerText(), /local-seed/);
""",
    )


@pytest.mark.browser
@pytest.mark.asyncio
async def test_jump_to_journal_and_filter_croc_calendar_keep_drafts_through_sidebar_navigation():
    _run_browser_regression(
        await _page("/admin_daily"),
        r"""
    page.setDefaultTimeout(2500);
    const puzzles = ['2032-03-13','2032-03-14'].map(date =>
      ({date, difficulty:'easy', content_revision:1, target_word:'кот', image_prompt:'cat',
        word_ready:true,hints_ready:false,prompt_ready:true,image_ready:false}));
    await page.route('**/api/**', route => route.fulfill({json:{puzzles, channels:[], rows:[]}}));
    await page.goto('http://natal.test/admin_daily#broadcast');
    const jump = page.getByRole('combobox', {name:'Перейти к разделу'});
    await jump.selectOption({label:'Журнал попыток доставки'});
    const journal = page.getByRole('heading', {name:'Журнал попыток доставки'});
    assert.ok(await journal.evaluate(node => {
      const y = node.getBoundingClientRect().top;
      return y >= document.querySelector('.tab-nav').getBoundingClientRect().bottom && y < innerHeight;
    }));
    await page.getByRole('tab', {name:'Крокодил'}).click();
    await page.locator('#croc-day-check').click();
    await page.locator('#croc-day-status').filter({hasText:/слово — есть .*подсказки — нет .*промпт — есть .*картинка — нет/}).waitFor();
    const day = page.getByRole('combobox', {name:'Показать пазлы за дату'});
    await day.selectOption('2032-03-13');
    await page.getByRole('button', {name:'Изменить',exact:true}).click();
    const prompt = page.getByRole('textbox', {name:/Промпт изображения 2032-03-13/});
    await prompt.fill('черновик');
    await day.selectOption('2032-03-14');
    assert.equal(await prompt.isVisible(),false);
    await day.selectOption('2032-03-13');
    assert.equal(await prompt.inputValue(),'черновик');
    await page.locator('#console-open').click();
    await page.locator('#console-menu a[href="/admin_daily#broadcast"]').click();
    await page.getByRole('dialog',{name:'Несохранённые изменения'}).waitFor();
    await page.keyboard.press('Escape');
    assert.equal(await prompt.inputValue(),'черновик');
    assert.equal(new URL(page.url()).hash,'#croc');
""",
    )
