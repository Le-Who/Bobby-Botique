(() => {
  'use strict';

  const byId = id => document.getElementById(id);
  const telegram = window.Telegram?.WebApp;
  const form = byId('natal-form');
  const next = byId('next-button');
  const back = byId('back-button');
  const submit = byId('submit-button');
  const error = byId('error-box');
  const rail = byId('step-rail');
  const steps = Array.from(document.querySelectorAll('.form-slide'));
  const shortcuts = JSON.parse(byId('city-options').textContent);
  const birthDay = byId('birth-day');
  const birthMonth = byId('birth-month');
  const birthYear = byId('birth-year');
  const birthDateParts = [birthDay, birthMonth, birthYear];
  const singleTime = byId('birth-time');
  const startTime = byId('birth-time-start');
  const endTime = byId('birth-time-end');
  const precision = document.querySelector('[data-group="time_precision"]');
  const formats = byId('report-type-chips');
  const topics = byId('focus-chips');
  const countries = byId('country-chips');
  const cities = byId('city-chips');
  const selected = group => group.querySelector('[aria-pressed="true"]');
  const value = group => selected(group)?.dataset.value || '';
  const isMatrix = () => value(formats) === 'destiny_matrix';
  let step = 'report';
  let editing = false;
  let pending = false;
  let accepted = false;
  let invalidDay = false;

  function select(group, button) {
    group.querySelectorAll('button').forEach(item => item.setAttribute('aria-pressed', item === button));
  }

  function onChoice(group, handler) {
    group.addEventListener('click', event => {
      const button = event.target.closest('button');
      if (!button || pending) return;
      select(group, button);
      handler(button);
      updateControls();
    });
  }

  function activeSteps() {
    return steps.map(section => section.dataset.slide)
      .filter(name => !isMatrix() || !['time', 'place'].includes(name));
  }

  function complete(name) {
    switch (name) {
      case 'report': return Boolean(value(formats));
      case 'date': return Boolean(buildBirthDate()) && !birthDateError();
      case 'time':
        if (value(precision) === 'unknown') return true;
        if (value(precision) === 'range') return Boolean(startTime.value && endTime.value && !birthTimeError());
        return Boolean(value(precision) && singleTime.value);
      case 'place': return Boolean(placeId(countries) && placeId(cities));
      default: return true;
    }
  }

  function updateControls() {
    const path = activeSteps();
    const index = path.indexOf(step);
    const review = step === 'review';
    byId('progress-text').textContent = `Шаг ${index + 1} из ${path.length}`;
    for (const item of rail.children) {
      const position = path.indexOf(item.dataset.railStep);
      item.hidden = position < 0;
      item.classList.toggle('complete', position < index);
      if (position === index) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    }
    steps.forEach(section => { section.hidden = !path.includes(section.dataset.slide); });
    back.hidden = accepted || (index === 0 && !editing);
    back.disabled = pending;
    next.hidden = review;
    next.disabled = !complete(step);
    next.textContent = editing && path.every(complete) ? 'К проверке' : 'Далее';
    submit.hidden = !review;
    submit.disabled = pending || !path.every(complete);
  }

  function goTo(name, edit = false) {
    if (pending || accepted) return;
    if (step === 'place') cancelLookup();
    step = name;
    editing = edit;
    error.hidden = true;
    for (const section of steps) {
      const inactive = section.dataset.slide !== name;
      section.inert = inactive;
      section.setAttribute('aria-hidden', inactive);
    }
    updateControls();
    if (step === 'review') showSummary();
    if (step === 'place') {
      for (const kind of ['country', 'city']) {
        if (byId(`manual-${kind}`).value) findPlaces(kind);
      }
    }
    window.scrollTo(0, 0);
    byId(`${name}-slide`).querySelector('h2').focus({preventScroll: true});
  }

  function advance() {
    const path = activeSteps();
    if (!complete(step) || step === 'review') return;
    const target = editing ? path.find(name => !complete(name)) || 'review' : path[path.indexOf(step) + 1];
    goTo(target, editing && target !== 'review');
  }

  next.addEventListener('click', advance);
  back.addEventListener('click', () => {
    const path = activeSteps();
    if (editing && path.every(complete)) goTo('review');
    else goTo(path[Math.max(0, path.indexOf(step) - 1)]);
  });

  onChoice(formats, () => {
    byId('birth-date-hint').textContent = isMatrix()
      ? 'Для матрицы этого достаточно. Дальше останется проверить дату и выбрать тему.'
      : 'Выберите день, месяц и год рождения. Время и город укажете дальше.';
  });
  onChoice(topics, () => {});
  onChoice(precision, () => {
    const mode = value(precision);
    const single = ['exact', 'approximate'].includes(mode);
    byId('single-time-block').hidden = !single;
    byId('range-time-block').hidden = mode !== 'range';
    byId('unknown-time-hint').hidden = mode !== 'unknown';
    byId('birth-time-hint').textContent = mode === 'approximate'
      ? 'Укажите наиболее вероятное время. Дома и Асцендент будут приблизительными.'
      : 'Укажите время по местным часам.';
    renderFieldErrors();
    if (single) singleTime.focus();
    if (mode === 'range') startTime.focus();
  });

  const MONTHS = [
    ['01', 'Январь', 'января'],
    ['02', 'Февраль', 'февраля'],
    ['03', 'Март', 'марта'],
    ['04', 'Апрель', 'апреля'],
    ['05', 'Май', 'мая'],
    ['06', 'Июнь', 'июня'],
    ['07', 'Июль', 'июля'],
    ['08', 'Август', 'августа'],
    ['09', 'Сентябрь', 'сентября'],
    ['10', 'Октябрь', 'октября'],
    ['11', 'Ноябрь', 'ноября'],
    ['12', 'Декабрь', 'декабря'],
  ];
  function selectOption(value, label) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = label;
    return option;
  }

  function renderBirthDateSelectors() {
    birthMonth.textContent = '';
    birthMonth.appendChild(selectOption('', 'Месяц'));
    MONTHS.forEach(([value, label]) => birthMonth.appendChild(selectOption(value, label)));

    birthYear.textContent = '';
    birthYear.appendChild(selectOption('', 'Год'));
    const currentYear = new Date().getFullYear();
    for (let year = currentYear; year >= 1900; year -= 1) {
      birthYear.appendChild(selectOption(String(year), String(year)));
    }

    renderBirthDayOptions();
  }

  function daysInBirthMonth() {
    const month = Number(birthMonth.value || 1);
    const year = Number(birthYear.value || 2000);
    return new Date(Date.UTC(year, month, 0)).getUTCDate();
  }

  function renderBirthDayOptions() {
    const selectedDay = birthDay.value;
    const maxDay = daysInBirthMonth();
    birthDay.textContent = '';
    birthDay.appendChild(selectOption('', 'День'));
    for (let day = 1; day <= maxDay; day += 1) {
      const value = String(day).padStart(2, '0');
      birthDay.appendChild(selectOption(value, String(day)));
    }
    invalidDay = Number(selectedDay) > maxDay;
    if (selectedDay && !invalidDay) {
      birthDay.value = selectedDay;
    }
  }

  function buildBirthDate() {
    if (!birthDay.value || !birthMonth.value || !birthYear.value) return '';
    return `${birthYear.value}-${birthMonth.value}-${birthDay.value}`;
  }

  function birthDateError() {
    const birthDate = buildBirthDate();
    if (invalidDay) return 'В этом месяце такого числа нет. Выберите день ещё раз.';
    if (!birthDate) return '';
    if (birthDate < '1900-01-01') return 'Укажите дату рождения не раньше 1900 года.';
    const now = new Date();
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
    return birthDate > today ? 'Дата рождения не может быть в будущем.' : '';
  }

  function birthTimeError() {
    if (value(precision) !== 'range') return '';
    return startTime.value && endTime.value && endTime.value <= startTime.value ? 'Диапазон времени должен заканчиваться позже начала.' : '';
  }

  function renderFieldErrors() {
    const errors = [
      { id: 'birth-date-error', message: birthDateError(), fields: birthDateParts },
      { id: 'birth-time-error', message: birthTimeError(), fields: [startTime, endTime] },
    ];
    errors.forEach(({ id, message, fields }) => {
      const hint = document.getElementById(id);
      hint.textContent = message;
      hint.hidden = !message;
      fields.forEach((field) => field.setAttribute('aria-invalid', String(Boolean(message))));
    });
  }
  birthDateParts.forEach(input => input.addEventListener('change', () => {
    if (input === birthDay) invalidDay = false;
    else renderBirthDayOptions();
    renderFieldErrors();
    updateControls();
  }));
  [singleTime, startTime, endTime].forEach(input => input.addEventListener('input', () => {
    renderFieldErrors();
    updateControls();
  }));

  function placeId(group) {
    return value(group) === 'manual' ? '' : value(group);
  }

  function placeButton(item) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'chip';
    button.dataset.value = item.id;
    button.dataset.display = item.display || item.label;
    button.textContent = item.label;
    button.setAttribute('aria-pressed', 'false');
    return button;
  }

  function resetSearch(kind, open) {
    const input = byId(`manual-${kind}`);
    input.value = '';
    byId(`manual-${kind}-block`).hidden = !open;
    byId(`${kind}-status`).textContent = 'Введите хотя бы две буквы и выберите вариант из списка.';
    byId(`${kind}-results`).replaceChildren();
    if (open) input.focus();
  }

  function showCities() {
    const country = placeId(countries);
    const manual = cities.querySelector('[data-value="manual"]');
    const choices = shortcuts[country] || [];
    const search = Boolean(country && !choices.length);
    byId('city-field').hidden = !country;
    cities.replaceChildren(...choices.map(placeButton), manual);
    select(cities, search ? manual : null);
    cities.hidden = search;
    resetSearch('city', search);
  }

  function selectPlace(kind, button) {
    cancelLookup();
    const manual = button.dataset.value === 'manual';
    resetSearch(kind, manual);
    if (kind === 'country') showCities();
    updateControls();
    if (kind === 'city' && !manual) next.focus();
  }

  onChoice(countries, button => selectPlace('country', button));
  onChoice(cities, button => selectPlace('city', button));

  function confirmPlace(kind, item) {
    const group = kind === 'country' ? countries : cities;
    group.querySelector('[data-custom]')?.remove();
    let button = Array.from(group.children).find(option => option.dataset.value === String(item.id));
    if (!button) {
      button = placeButton(item);
      button.dataset.custom = '';
      group.insertBefore(button, group.lastElementChild);
    }
    group.hidden = false;
    button.click();
    if (kind === 'country' && byId('manual-city-block').hidden) cities.firstElementChild.focus();
  }

  async function post(url, payload, signal) {
    const response = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `tma ${telegram?.initData || ''}`,
      },
      body: JSON.stringify(payload),
      signal,
    });
    const result = await response.json().catch(() => ({}));
    if (response.status === 401 || response.status === 403) {
      throw new Error('Откройте анкету заново из чата с ботом.');
    }
    if (response.status === 409 && result.error === 'account_unavailable') {
      throw new Error('Анкета не отправлена. Проверьте аккаунт и нажмите «Создать разбор» ещё раз.');
    }
    if (!response.ok) {
      throw new Error(result.detail || 'Сервис временно недоступен. Попробуйте ещё раз.');
    }
    return result;
  }

  let searchTimer;
  let lookup;
  function cancelLookup() {
    clearTimeout(searchTimer);
    lookup?.abort();
  }

  function findPlaces(kind) {
    cancelLookup();
    const query = byId(`manual-${kind}`).value.trim();
    const results = byId(`${kind}-results`);
    const status = byId(`${kind}-status`);
    results.replaceChildren();
    if (query.length < 2) {
      status.textContent = 'Введите хотя бы две буквы.';
      return;
    }
    const payload = {query};
    if (kind === 'city') payload.country_code = placeId(countries);
    status.textContent = 'Ищем в справочнике…';
    lookup = new AbortController();
    const {signal} = lookup;
    searchTimer = setTimeout(async () => {
      try {
        const {items} = await post(form.dataset.places, payload, signal);
        if (signal.aborted) return;
        status.textContent = items.length ? 'Выберите вариант из списка.' : 'Совпадений нет. Попробуйте другое написание.';
        for (const item of items) {
          const button = document.createElement('button');
          button.type = 'button';
          button.textContent = item.label;
          button.addEventListener('click', () => confirmPlace(kind, item));
          results.append(button);
        }
      } catch (err) {
        if (signal.aborted) return;
        status.textContent = err instanceof TypeError ? 'Проверьте соединение.' : err.message;
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.textContent = 'Повторить поиск';
        retry.addEventListener('click', () => findPlaces(kind));
        results.append(retry);
      }
    }, 230);
  }

  for (const kind of ['country', 'city']) {
    const input = byId(`manual-${kind}`);
    input.addEventListener('input', () => findPlaces(kind));
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === 'ArrowDown') {
        event.preventDefault();
        byId(`${kind}-results`).firstElementChild?.focus();
      }
    });
  }

  function timeLabel() {
    const mode = value(precision);
    if (mode === 'unknown') return 'Время неизвестно';
    if (mode === 'range') return `${startTime.value}–${endTime.value}`;
    return mode === 'approximate' ? `Около ${singleTime.value}` : singleTime.value;
  }

  function showSummary() {
    const month = MONTHS.find(([id]) => id === birthMonth.value)[2];
    const rows = [
      ['report', 'Формат', selected(formats).querySelector('.option-title').textContent],
      ['date', 'Дата рождения', `${Number(birthDay.value)} ${month} ${birthYear.value}`],
    ];
    if (!isMatrix()) {
      rows.push(['time', 'Время', timeLabel()], ['place', 'Место рождения', selected(cities).dataset.display]);
    }
    const summary = byId('summary');
    summary.replaceChildren();
    for (const [key, label, description] of rows) {
      const row = document.createElement('button');
      row.type = 'button';
      row.dataset.editStep = key;
      const title = document.createElement('span');
      title.textContent = label;
      const detail = document.createElement('strong');
      detail.textContent = description;
      row.append(title, detail);
      row.addEventListener('click', () => goTo(key, true));
      summary.append(row);
    }
  }

  function buildPayload() {
    const payload = {birth_date: buildBirthDate(), report_type: value(formats), focus: value(topics)};
    if (isMatrix()) return payload;
    payload.time_precision = value(precision);
    payload.country_code = placeId(countries);
    payload.city_geoname_id = placeId(cities);
    if (payload.time_precision === 'range') {
      payload.birth_time_range_start = startTime.value;
      payload.birth_time_range_end = endTime.value;
    } else if (payload.time_precision !== 'unknown') {
      payload.birth_time = singleTime.value;
    }
    return payload;
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (pending || step !== 'review') return;
    if (accepted) {
      telegram?.close();
      return;
    }
    if (!activeSteps().every(complete)) return;
    pending = true;
    error.hidden = true;
    byId('form-layout').inert = true;
    submit.textContent = 'Отправляю...';
    updateControls();
    try {
      const result = await post(form.dataset.api, buildPayload());
      if (!result.ok) throw new Error(result.detail || 'Не удалось отправить анкету. Попробуйте ещё раз.');
      accepted = true;
      rail.hidden = true;
      byId('progress-text').hidden = true;
      byId('form-layout').hidden = true;
      byId('done-box').hidden = false;
      byId('done-box').focus();
      submit.textContent = 'Закрыть';
    } catch (err) {
      error.textContent = err instanceof TypeError ? 'Проверьте соединение и повторите отправку.' : err.message;
      error.hidden = false;
      error.focus();
      submit.textContent = 'Создать разбор';
      byId('form-layout').inert = false;
    } finally {
      pending = false;
      updateControls();
    }
  });

  byId('cancel-button').addEventListener('click', () => telegram?.close());
  renderBirthDateSelectors();
  showCities();
  updateControls();
  telegram?.ready();
  telegram?.expand();
})();
