"""Execute the actual admin JavaScript with a minimal DOM boundary double."""

import shutil
import subprocess

import pytest

from tests.admin_daily_sources import read_admin_daily_sources


def test_quota_control_loads_saves_and_reports_rejected_values():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for admin JavaScript tests")
    template = read_admin_daily_sources()
    source = template[
        template.index("  async function loadImageQuota()") : template.index("  function renderDayStatus(data)")
    ]
    script = (
        """
const assert = require('node:assert/strict');
const input = {value:'', disabled:true};
const button = {disabled:true};
const status = {textContent:''};
const document = {getElementById(id) {
  return id === 'croc-image-quota' ? input : id === 'croc-image-quota-save' ? button : status;
}};
const apiHeaders = {}, getHeaders = {};
let stored = 6, writes = 0, fail = false;
const fetch = async (url, options) => {
  assert.equal(url, '/api/admin/dailycroc/image-quota');
  if (options.method === 'POST') {
    writes++;
    if (fail) return {ok:false, json:async()=>({error:'unavailable'})};
    stored = JSON.parse(options.body).limit;
  }
  return {ok:true, json:async()=>({limit:stored})};
};
"""
        + source
        + """
(async () => {
  await loadImageQuota();
  assert.equal(Number(input.value), 6);
  assert.equal(input.disabled, false);
  input.value = '0';
  await saveImageQuota();
  assert.equal(stored, 0);
  assert.match(status.textContent, /сохран/);
  for (const invalid of ['', '-1', '2.5', '1001']) {
    input.value = invalid;
    await saveImageQuota();
  }
  assert.equal(writes, 1);
  fail = true; input.value = '12';
  await saveImageQuota();
  assert.equal(stored, 0);
  assert.match(status.textContent, /unavailable/);
  assert.equal(button.disabled, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True)
    assert result.returncode == 0, result.stderr


def test_regenerate_only_overrides_the_saved_card_model_when_it_changes():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for admin JavaScript tests")
    template = read_admin_daily_sources()
    source = template[
        template.index("  async function regenerate(date, diff)") : template.index(
            "  async function savePrompt(date, diff)"
        )
    ]
    script = (
        """
const assert = require('node:assert/strict');
const card = {value:'qwen/qwen-image-3'};
const currentPuzzles = [{date:'2026-09-08', difficulty:'easy', image_model:'qwen-image'}];
const imageModels = [{id:'qwen/qwen-image-3', aliases:['qwen-image']}, {id:'flux'}];
const document = {getElementById(id) {
  if (id === 'croc-model-2026-09-08-easy') return card;
  if (id === 'global-regen-model') return {value:'gemini-unrelated'};
  return {};
}};
const showConfirm = async () => true;
const apiHeaders = {};
const revisionFor = () => 4;
let payload;
const runCrocJob = async command => {payload = command;};
const showToast = () => {};
const loadPuzzles = async () => {};
"""
        + source
        + """
(async () => {
  await regenerate('2026-09-08','easy');
  assert.equal(Object.hasOwn(payload, 'model'), false);
  assert.equal(payload.expected_revision, 4);
  card.value = 'flux';
  await regenerate('2026-09-08','easy');
  assert.equal(payload.model, 'flux');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True)
    assert result.returncode == 0, result.stderr
