(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  if (!byId('operations-stages')) return;
  const node = (tag, text, className = '') => {
    const item = document.createElement(tag); item.textContent = String(text);
    if (className) item.className = className;
    return item;
  };
  const number = value => Number.isFinite(value) ? String(value) : '—';
  const seconds = value => Number.isFinite(value) ? value.toFixed(3) : '—';
  function render(data) {
    const body = byId('operations-stages'); body.replaceChildren();
    if (!data || !Array.isArray(data.stages)) {
      const row = node('tr', ''), cell = node('td', 'Нет данных об этапах запроса'); cell.colSpan = 7; row.append(cell); body.append(row);
    } else {
      for (const stage of data.stages) {
        const row = node('tr', ''), available = stage.available === true;
        row.append(node('td', `${stage.stage} / ${stage.workload}`));
        for (const name of ['p50_seconds', 'p95_seconds', 'p99_seconds']) row.append(node('td', available ? seconds(stage[name]) : 'Нет данных'));
        row.append(node('td', available ? `${number(stage.count)}${stage.low_sample ? ' · мало замеров' : ''}${stage.overflow_count > 0 ? ` · свыше 900 с — ${number(stage.overflow_count)}` : ''}` : 'Нет данных', stage.low_sample ? 'low-sample' : ''),
          node('td', `${number(stage.window_seconds)} с`), node('td', stage.scope || 'unknown'));
        body.append(row);
      }
      if (!data.stages.length) { const row = node('tr', ''), cell = node('td', 'В этом процессе за период нет замеров'); cell.colSpan = 7; row.append(cell); body.append(row); }
    }
    const amplification = data?.amplification;
    const coverage = amplification?.coverage === 'owned_routed_and_direct_generation_scopes'
      ? 'Прямые запросы и вызовы через маршрутизатор без фоновых заданий' : 'Границы учёта неизвестны';
    byId('operations-amplification').textContent = amplification?.available === true
      ? `${seconds(amplification.ratio).replace(/0$/, '')} вызова API на принятую генерацию · ${number(amplification.api_attempts)} вызовов / ${number(amplification.accepted_generation_requests)} генераций · ${number(amplification.window_seconds)} с · ${amplification.scope} · ${coverage}`
      : 'Нет данных о числе вызовов на генерацию';
    const completed = data?.completed_generation_wait_seconds_per_window_second;
    byId('operations-generation-wait').textContent = completed
      ? `Ожидание генерации за время наблюдения ${seconds(completed.value)} с/с · ${number(completed.window_seconds)} с · ${completed.scope}. Учтены только завершённые ожидания генерации без времени доставки.`
      : 'Нет данных о длительности ожидания генерации';
    byId('operations-races').textContent = (data?.races || []).map(row => `${row.model} / ${row.workload}: ${row.outcome} ${number(row.count)} (${row.kind}, ${row.scope}, ${number(row.window_seconds)} с)`).join('; ') || 'За период нет результатов параллельных попыток.';
    const load = byId('operations-load'); load.replaceChildren();
    const sections = { ingress: 'Входящие', task_manager: 'Задачи', heavy: 'Heavy', ultra: 'Ultra', tts: 'Озвучка' };
    const labels = {
      buffered: 'В буфере', outstanding: 'Не завершено', capacity: 'Вместимость',
      running: 'В работе', accepted_total: 'Принято', rejected_total: 'Отклонено',
      waiters: 'Ожидают', active: 'Активно', jobs: 'Заданий', bytes: 'Байт', queued: 'В очереди'
    };
    const names = { ingress: ['buffered', 'outstanding', 'capacity'], task_manager: ['outstanding', 'running', 'accepted_total', 'rejected_total', 'capacity'],
      heavy: ['waiters', 'active', 'capacity'], ultra: ['waiters', 'active', 'capacity'], tts: ['jobs', 'bytes', 'running', 'queued'] };
    for (const [name, fields] of Object.entries(names)) {
      const source = data?.load?.[name], item = node('article', ''); item.dataset.source = name;
      item.append(node('h3', sections[name]));
      const age = Number.isFinite(source?.observed_at) ? `${Math.max(0, Math.round(Date.now() / 1000 - source.observed_at))} с назад` : 'время замера неизвестно';
      item.append(node('p', `${source?.scope || 'область неизвестна'} · ${age}`));
      if (source?.available !== true) item.append(node('p', 'Нет данных', 'unavailable'));
      else {
        const stats = document.createElement('dl');
        for (const field of fields) {
          const line = document.createElement('div');
          line.append(node('dt', labels[field]), node('dd', number(source[field])));
          stats.append(line);
        }
        item.append(stats);
        if (source.modes) item.append(node('p', `Распределённо ${number(source.modes.distributed)} · Локально ${number(source.modes.local_fallback)}${source.degraded ? ' · есть ограничения' : ''}`));
      }
      load.append(item);
    }
  }
  globalThis.GemAIOperations = { render };
  if (globalThis.GemAIOperationsData) render(globalThis.GemAIOperationsData);
})();
