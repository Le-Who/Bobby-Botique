const BroadcastModule = (() => {
  const fetch = (...args) => (window.AdminApi?.adminFetch || window.fetch)(...args);
  let initialized = false;
  let subOffset = 0;
  let offerOffset = 0;
  const SUB_LIMIT = 50;
  const OFFER_LIMIT = 50;

  const names = {crocodile:'Крокодил',2048:'2048',trivia:'Trivia',daily_challenge:'Игра дня',horoscope:'Гороскоп',tarot:'Таро'};

  function updateDailyDriverUI(mode) {
    const label = document.getElementById('daily-driver-label');
    if (label) {
      label.textContent = names[mode] || mode;
    }
    document.querySelectorAll('#daily-mode-buttons button').forEach(btn => {
      const btnMode = btn.getAttribute('data-daily-mode');
      btn.setAttribute('aria-pressed',String(btnMode===mode));
      if (btnMode === mode) {
        btn.classList.add('btn-primary');
        btn.classList.remove('btn-refresh');
      } else {
        btn.classList.remove('btn-primary');
        btn.classList.add('btn-refresh');
      }
    });
  }

  async function setDailyMode(mode) {
    const buttons = document.querySelectorAll('#daily-mode-buttons button');
    buttons.forEach(btn => {btn.disabled = true;});
    try {
      const res = await fetch('/api/admin/daily-mode', {
        method: 'POST',
        headers: apiHeaders,
        body: JSON.stringify({ mode })
      });
      const data = await res.json();
      if (!res.ok || data.error) {
        showToast(data.error || `HTTP ${res.status}`, 'error');
        return;
      }
      updateDailyDriverUI(mode);
      await loadOverview();
      showToast(`Игра по умолчанию: ${names[mode]}`, 'success');
    } catch (err) {
      showToast(err.message, 'error');
    } finally {
      buttons.forEach(btn => {btn.disabled = false;});
    }
  }

  let currentOverviewRead;
  async function loadOverview() {
    const read = Symbol();
    currentOverviewRead = read;
    const container = document.getElementById('channel-cards');
    try {
      const res = await fetch('/api/admin/broadcast/overview', { headers: getHeaders });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (read !== currentOverviewRead) return;
      if (data.error) throw new Error(data.error);
      const channels = data.channels || [];
      renderChannelCards(channels);
      const challengeCh = channels.find(c => c.id === 'daily_challenge');
      if (challengeCh && challengeCh.active_game) {
        updateDailyDriverUI(challengeCh.active_game);
      }
    } catch (e) {
      if (read !== currentOverviewRead) return;
      container.innerHTML = `<div class="empty-state error-text">Ошибка загрузки: ${escapeHtml(e.message)}</div>`;
    }
  }

  function tarotDeliveryStats(journal) {
    if (!journal || journal.available !== true || journal.mode !== 'delivery') {
      return '<div class="channel-stat-line"><span>Доставка раскладов</span><span>нет наблюдаемых данных</span></div>';
    }
    const observed = value => Number.isSafeInteger(value) && value >= 0 ? value : '—';
    return `<div class="channel-stat-line"><span>Раскладов доставлено</span><span>${observed(journal.sent)}</span></div>
      <div class="channel-stat-line"><span>Исход неизвестен</span><span>${observed(journal.unknown_delivery)}</span></div>
      <div class="channel-stat-line"><span>Покрытие журнала (30 дней)</span><span>${escapeHtml(journal.coverage_started_at || 'ещё не наблюдалось')}</span></div>
      <div class="channel-stat-line"><span>Офферы не входят в число раскладов</span></div>`;
  }

  function renderChannelCards(channels) {
    const container = document.getElementById('channel-cards');
    if (!channels.length) {
      container.innerHTML = '<div class="empty-state">Нет данных по каналам</div>';
      return;
    }
    container.innerHTML = channels.map(ch => {
      const isEnabled = ch.delivery_enabled;
      const dotCls = isEnabled ? 'dot-on' : 'dot-off';
      const cardCls = isEnabled ? 'enabled' : 'disabled';
      const name = escapeHtml(ch.name || names[ch.id] || ch.id);
      const toggleHtml = ch.id !== 'tarot' || ch.subscribers > 0
        ? `<div class="channel-toggle">
            <span>${isEnabled ? 'Рассылка включена' : 'Рассылка отключена'}</span>
            <label class="switch">
              <input type="checkbox" ${isEnabled ? 'checked' : ''} aria-label="Рассылка ${name}" data-channel="${escapeHtml(ch.id)}" class="channel-toggle-chk">
            </label>
           </div>` : '';
      return `
        <div class="channel-card ${cardCls}">
          <div class="channel-card-header">
            <div class="channel-name">
              <span class="channel-status-dot ${dotCls}"></span>${name}
            </div>
            ${ch.active_game ? `<span class="channel-mode-badge">${escapeHtml(names[ch.active_game] || ch.active_game)}</span>` : ''}
          </div>
          <div class="channel-stats">
            <div class="channel-stat-line">
              <span>Подписчики</span>
              <span>${escapeHtml(ch.subscribers ?? '—')}</span>
            </div>
            ${ch.pending_today != null ? `<div class="channel-stat-line"><span>Ожидает</span><span>${escapeHtml(ch.pending_today)}</span></div>` : ''}
            ${ch.id === 'tarot' ? tarotDeliveryStats(ch.delivery_journal) : ch.sent_today != null ? `<div class="channel-stat-line"><span>Отправлено</span><span>${escapeHtml(ch.sent_today)}</span></div>` : ''}
            ${ch.last_sent_at ? `<div class="channel-stat-line"><span>Последняя</span><span>${new Date(ch.last_sent_at).toLocaleTimeString('ru-RU')}</span></div>` : ''}
          </div>
          ${toggleHtml}
        </div>`;
    }).join('');

    container.querySelectorAll('.channel-toggle-chk').forEach(chk => {
      chk.addEventListener('change', async () => {
        const channel = chk.dataset.channel;
        const enabled = chk.checked;
        const label = enabled ? 'включить' : 'отключить';
        const confirmed = await showConfirm('Изменение рассылки', `${label} рассылку "${channel}"?`);
        if (!confirmed) { chk.checked = !enabled; return; }
        chk.disabled = true;
        try {
          const res = await fetch('/api/admin/broadcast/toggle', {
            method: 'POST', headers: apiHeaders,
            body: JSON.stringify({ channel, enabled })
          });
          const d = await res.json();
          if (!res.ok || d.error) throw new Error(d.error || `HTTP ${res.status}`);
          showToast(`Рассылка ${channel}: ${enabled ? 'включена' : 'отключена'}`, 'success');
          await loadOverview();
        } catch (e) {
          showToast(`Ошибка: ${e.message}`, 'error');
          chk.checked = !enabled;
        } finally {
          chk.disabled = false;
        }
      });
    });
  }

  let currentSubscriberRead;
  async function loadSubscribers(offset = 0) {
    const read = Symbol();
    currentSubscriberRead = read;
    subOffset = offset;
    const channel = document.getElementById('sub-filter-channel').value;
    const status = document.getElementById('sub-filter-status').value;
    const uid = document.getElementById('sub-filter-uid').value.trim();
    const params = new URLSearchParams({ limit: SUB_LIMIT, offset });
    if (channel) params.set('channel', channel);
    if (status) params.set('status', status);
    if (uid) params.set('user_id', uid);

    const tbody = document.getElementById('sub-tbody');
    tbody.innerHTML = '<tr><td colspan="5" class="empty-state"><div class="image-spinner"></div>Загрузка...</td></tr>';
    try {
      const res = await fetch('/api/admin/broadcast/subscribers?' + params, { headers: getHeaders });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (read !== currentSubscriberRead) return;
      if (data.error) throw new Error(data.error);
      const rows = data.rows || [];
      document.getElementById('sub-count-label').textContent = `Всего: ${data.total ?? rows.length}`;
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="empty-state">Подписчиков не найдено</td></tr>';
      } else {
        tbody.innerHTML = rows.map(r => {
          const isActive = r.status === 'active';
          const isSnoozed = r.status === 'snoozed';
          const rowCls = isActive ? '' : 'row-inactive';
          let statusBadge;
          if (isActive) statusBadge = '<span class="badge-status badge-status-active">Активен</span>';
          else if (isSnoozed) statusBadge = '<span class="badge-status badge-status-snoozed">На паузе</span>';
          else statusBadge = '<span class="badge-status badge-status-inactive">Неактивен</span>';
          const channels = (r.channels || []).map(c => `<span class="badge-channel">${escapeHtml(names[c] || c)}</span>`).join('');
          const lastSent = r.last_sent
            ? new Date(r.last_sent).toLocaleString('ru-RU', {day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'})
            : null;
          const nameStr = escapeHtml(r.display_name || '');
          const hourStr = r.preferred_hour != null ? String(r.preferred_hour).padStart(2,'0') + ':00' : '—';
          const tzStr = r.timezone || '—';
          return `<tr class="${rowCls}">
            <td>
              <div class="cell-user">
                <span class="cell-user-name">${nameStr || 'Без имени'}</span>
                <span class="cell-user-id">${escapeHtml(r.user_id)}</span>
              </div>
            </td>
            <td>${channels || '<span class="cell-date-never">нет</span>'}</td>
            <td class="td-r">
              <div class="cell-time">
                <span class="cell-time-hour">${escapeHtml(hourStr)}</span>
                <span class="cell-time-tz">${escapeHtml(tzStr)}</span>
              </div>
            </td>
            <td class="td-r">${lastSent
              ? `<span class="cell-date-val">${lastSent}</span>`
              : '<span class="cell-date-never">никогда</span>'}</td>
            <td>${statusBadge}</td>
          </tr>`;
        }).join('');
      }
      document.getElementById('sub-prev').disabled = offset <= 0;
      document.getElementById('sub-next').disabled = rows.length < SUB_LIMIT;
    } catch (e) {
      if (read !== currentSubscriberRead) return;
      tbody.innerHTML = `<tr><td colspan="5" class="error-state"><div class="error-state-msg">${escapeHtml(e.message)}</div></td></tr>`;
    }
  }

  let _selectedUids = new Set();

  function _updateBatchBar() {
    const bar = document.getElementById('offer-batch-bar');
    const countEl = document.getElementById('offer-batch-count');
    const n = _selectedUids.size;
    bar.hidden = n === 0;
    countEl.textContent = `${n} выбрано`;
  }

  let currentOfferRead;

  async function loadOfferHistory(offset = 0) {
    const read = Symbol();
    currentOfferRead = read;
    offerOffset = offset;
    const channel = document.getElementById('offer-filter-channel').value;
    const status  = document.getElementById('offer-filter-status').value;
    const never   = document.getElementById('offer-filter-never').checked;
    const uid     = document.getElementById('offer-filter-uid').value.trim();
    const params  = new URLSearchParams({ limit: OFFER_LIMIT, offset });
    if (channel && channel !== 'all') params.set('channel', channel);
    if (status) params.set('status', status);
    if (never) params.set('never_sent', '1');
    if (uid) params.set('user_id', uid);

    const tbody = document.getElementById('offer-tbody');
    tbody.innerHTML = '<tr><td colspan="7" class="empty-state"><div class="image-spinner"></div>Загрузка...</td></tr>';
    _selectedUids.clear();
    _updateBatchBar();
    document.getElementById('offer-select-all').checked = false;

    try {
      const res = await fetch('/api/admin/broadcast/offer-history?' + params, { headers: getHeaders });
      if (res.status === 400 && (await res.json().catch(() => null))?.error === 'invalid_user_id') {
        throw new Error('Введите числовой ID пользователя.');
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (read !== currentOfferRead) return;
      if (data.error) throw new Error(data.error);
      const rows = data.rows || [];
      document.getElementById('offer-count-label').textContent = `Всего: ${data.total ?? rows.length}`;

      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="empty-state">Нет данных по выбранным фильтрам</td></tr>';
      } else {
        tbody.innerHTML = rows.map((r) => {
          const offerAt = r.offer_sent_at
            ? new Date(r.offer_sent_at).toLocaleString('ru-RU', {day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'})
            : null;
          const snoozedUntil = r.snoozed_until
            ? new Date(r.snoozed_until).toLocaleString('ru-RU', {day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'})
            : null;
          const subBadge = r.is_subscribed
            ? '<span class="badge-status badge-status-yes">Подписан</span>'
            : '<span class="badge-status badge-status-no">Нет</span>';
          const nameStr = escapeHtml(r.display_name || '');
          const rowCls = r.is_subscribed ? '' : 'row-inactive';
          return `<tr class="${rowCls}" data-uid="${escapeHtml(r.user_id)}" data-channel="${escapeHtml(r.channel)}">
            <td><input type="checkbox" class="offer-row-chk" aria-label="Выбрать ${escapeHtml(r.user_id)}" value="${escapeHtml(r.user_id)}"></td>
            <td>
              <div class="cell-user">
                <span class="cell-user-name">${nameStr || 'Без имени'}</span>
                <span class="cell-user-id">${escapeHtml(r.user_id)}</span>
              </div>
            </td>
            <td><span class="badge-channel">${escapeHtml(names[r.channel] || r.channel)}</span></td>
            <td class="td-r">${offerAt
              ? `<span class="cell-date-val">${offerAt}</span>`
              : '<span class="cell-date-never">никогда</span>'}</td>
            <td class="td-r">${snoozedUntil
              ? `<span class="badge-status badge-status-snoozed">${snoozedUntil}</span>`
              : '<span class="cell-date-never">—</span>'}</td>
            <td>${subBadge}</td>
            <td>
              <button class="btn btn-sm offer-send-btn"
                data-uid="${escapeHtml(r.user_id)}"
                data-channel="${escapeHtml(r.channel)}"
                data-subscribed="${r.is_subscribed === true}"
                title="Отправить приглашение">Отправить</button>
            </td>
          </tr>`;
        }).join('');

        tbody.querySelectorAll('.offer-row-chk').forEach(chk => {
          chk.addEventListener('change', () => {
            const uid = parseInt(chk.value);
            chk.checked ? _selectedUids.add(uid) : _selectedUids.delete(uid);
            _updateBatchBar();
          });
        });

        tbody.querySelectorAll('.offer-send-btn').forEach(btn => {
          btn.addEventListener('click', () => _sendOfferConfirm(
            parseInt(btn.dataset.uid),
            btn.dataset.channel,
            btn.dataset.subscribed === 'true',
            btn
          ));
        });
      }
      document.getElementById('offer-prev').disabled = offset <= 0;
      document.getElementById('offer-next').disabled = rows.length < OFFER_LIMIT;
    } catch (e) {
      if (read !== currentOfferRead) return;
      tbody.innerHTML = `<tr><td colspan="7" class="error-state"><div class="error-state-msg">${escapeHtml(e.message)}</div></td></tr>`;
    }
  }

  async function _sendOfferConfirm(uid, channel, isSubscribed, btnEl) {
    if (btnEl?.disabled) return;
    if (btnEl) btnEl.disabled = true;
    try {
      await window.BroadcastJobs.start({ channel, userIds: [uid], force: isSubscribed }, { single: true });
    } finally { if (btnEl) btnEl.disabled = false; }
  }

  async function _sendBatch() {
    const btn = document.getElementById('btn-offer-batch-send');
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      await window.BroadcastJobs.start({
        channel: document.getElementById('offer-batch-channel').value,
        userIds: [..._selectedUids],
        force: document.getElementById('offer-batch-force').checked
      });
    } finally { btn.disabled = false; }
  }

  async function _quickSend() {
    const btn = document.getElementById('btn-offer-quick-send');
    if (btn.disabled) return;
    const raw = document.getElementById('offer-quick-uid').value.trim();
    const uid = /^\d+$/.test(raw) ? Number(raw) : NaN;
    if (!Number.isSafeInteger(uid) || uid <= 0) { showToast('Введите корректный User ID', 'error'); return; }
    btn.disabled = true;
    try {
      await window.BroadcastJobs.start({
        channel: document.getElementById('offer-quick-channel').value,
        userIds: [uid],
        force: document.getElementById('offer-quick-force').checked
      }, { single: true });
    } finally { btn.disabled = false; }
  }

  function init() {
    if (initialized) return;
    initialized = true;
    window.BroadcastJobs.init();
    loadOverview();
    window.addEventListener('broadcast-batch-finished', () => { loadOverview(); loadOfferHistory(offerOffset); });

    document.getElementById('btn-refresh-broadcast').addEventListener('click', () => {
      loadOverview();
      loadSubscribers(subOffset);
      loadOfferHistory(offerOffset);
    });
    for (const prefix of ['sub','offer']) {
      document.getElementById(prefix+'-filter-uid').addEventListener('keydown',event => {
        if (event.key === 'Enter') document.getElementById('btn-load-'+prefix+'s').click();
      });
    }
    document.getElementById('btn-load-subs').addEventListener('click', () => loadSubscribers(0));
    document.getElementById('sub-prev').addEventListener('click', () => loadSubscribers(Math.max(0, subOffset - SUB_LIMIT)));
    document.getElementById('sub-next').addEventListener('click', () => loadSubscribers(subOffset + SUB_LIMIT));

    document.getElementById('btn-load-offers').addEventListener('click', () => loadOfferHistory(0));
    document.getElementById('offer-prev').addEventListener('click', () => loadOfferHistory(Math.max(0, offerOffset - OFFER_LIMIT)));
    document.getElementById('offer-next').addEventListener('click', () => loadOfferHistory(offerOffset + OFFER_LIMIT));

    document.getElementById('offer-select-all').addEventListener('change', e => {
      document.querySelectorAll('.offer-row-chk').forEach(chk => {
        chk.checked = e.target.checked;
        const uid = parseInt(chk.value);
        e.target.checked ? _selectedUids.add(uid) : _selectedUids.delete(uid);
      });
      _updateBatchBar();
    });

    document.getElementById('btn-offer-batch-send').addEventListener('click', _sendBatch);
    document.getElementById('btn-offer-batch-clear').addEventListener('click', () => {
      _selectedUids.clear();
      _updateBatchBar();
      document.getElementById('offer-select-all').checked = false;
      document.querySelectorAll('.offer-row-chk').forEach(c => { c.checked = false; });
    });

    document.getElementById('btn-offer-quick-send').addEventListener('click', _quickSend);

    document.querySelectorAll('#daily-mode-buttons button').forEach(btn => {
      btn.addEventListener('click', () => {
        const mode = btn.getAttribute('data-daily-mode');
        if (mode) setDailyMode(mode);
      });
    });
  }

  return { init };
})();
window.BroadcastModule = BroadcastModule;
