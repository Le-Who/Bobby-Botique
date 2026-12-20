(() => {
  'use strict';

  const navigation = document.querySelector('.report-nav');
  const navigationLinks = Array.from(navigation?.querySelectorAll('a[href^="#"]') || []);

  function updateNavigation() {
    const scrollPadding = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
    const threshold = Math.max(scrollPadding, (navigation?.getBoundingClientRect().bottom || 0) + 30) + 2;
    let current = '#overview';
    navigationLinks.forEach((link) => {
      const section = document.getElementById(link.getAttribute('href').slice(1));
      if (section && section.getBoundingClientRect().top <= threshold) current = link.getAttribute('href');
    });
    if (document.getElementById('positions')?.open && window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) {
      current = '#positions';
    }
    navigationLinks.forEach((link) => {
      if (link.getAttribute('href') === current) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
  }

  let scrollFramePending = false;
  window.addEventListener('scroll', () => {
    if (scrollFramePending) return;
    scrollFramePending = true;
    window.requestAnimationFrame(() => {
      scrollFramePending = false;
      updateNavigation();
    });
  }, { passive: true });
  window.addEventListener('resize', updateNavigation);

  const diagramSwitch = document.querySelector('.diagram-switch');
  const stages = Array.from(document.querySelectorAll('.diagram-stage'));

  function showStage(chosen) {
    stages.forEach(stage => { stage.hidden = stage !== chosen; });
    diagramSwitch?.querySelectorAll('button').forEach(button => {
      button.setAttribute('aria-pressed', String(button.getAttribute('aria-controls') === chosen.id));
    });
    updateNavigation();
  }

  if (diagramSwitch) {
    diagramSwitch.hidden = false;
    diagramSwitch.addEventListener('click', event => {
      const button = event.target.closest('button');
      if (button) showStage(document.getElementById(button.getAttribute('aria-controls')));
    });
    showStage(stages[0]);
  }

  function splitQuestion(text) {
    const question = text.match(/(?:^|[.!?]\s+)([А-ЯЁA-Z][^.!?]{20,210}\?)$/)?.[1] || '';
    return [question ? text.slice(0, -question.length).trim() : text, question];
  }

  function setupReader(stage) {
    const diagram = stage.querySelector('.visual-scroll');
    if (!diagram) return;
    const isMatrix = stage.id === 'matrix-stage';
    const prefix = isMatrix ? 'matrix-' : 'planet-';
    const reader = stage.querySelector('.point-reader');
    const picker = reader.querySelector('.point-picker');
    const content = reader.querySelector('.point-content');
    const link = reader.querySelector('.point-link');
    const previous = reader.querySelector('.point-prev');
    const next = reader.querySelector('.point-next');
    const hint = stage.querySelector('.diagram-hint');
    const nodes = new Map();
    diagram.querySelectorAll('svg a').forEach(node => {
      const key = isMatrix ? node.dataset.position : node.dataset.planet || node.getAttribute('href')?.match(/^#section-([a-z]+)$/)?.[1];
      if (key) nodes.set(key, node);
    });

    const points = new Map();
    document.querySelectorAll('#positions .position-card[id]').forEach(card => {
      if (!card.id.startsWith(prefix)) return;
      const key = card.id.slice(prefix.length);
      const node = nodes.get(key);
      if (!node) return;
      points.set(card.id, { card, keys: [key] });
      node.addEventListener('click', event => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        selectPoint(card.id);
      });
    });
    if (!points.size) return;

    const pairs = new Map();
    const links = Array.from(diagram.querySelectorAll('[data-aspect][data-points]'));
    if (!isMatrix) {
      document.querySelectorAll('#positions-aspects [data-pair]').forEach(card => {
        const keys = card.dataset.pair.split(' ');
        const line = links.find(el => el.dataset.points === card.dataset.pair && el.dataset.aspect === card.dataset.kind);
        if (line && keys.every(key => points.has(prefix + key))) pairs.set(card.id, { card, keys, line });
      });
    }
    const matrixLines = isMatrix ? setupMatrixLines(diagram, reader, points, selectPoint) : [];
    const modes = stage.querySelector('.chart-modes');
    const tools = stage.querySelector('.aspect-tools');
    const showAll = tools?.querySelector('.all-aspects');
    const legend = stage.querySelector('.aspect-key');
    const related = reader.querySelector('.related-aspects');
    const markers = diagram.querySelectorAll('[data-marker]');
    const caption = markers.length ? makeCaption(diagram.querySelector('svg')) : null;
    const primaryPair = choices => choices.find(item => item.card.dataset.kind !== 'conjunction') || choices[0];
    const neighbours = key => Array.from(pairs.values()).filter(item => item.keys.includes(key));
    let options;
    let current;
    let lastAspect;
    let lastPlanet;
    reader.hidden = false;
    stage.querySelector('.diagram-label').hidden = true;
    hint.hidden = pairs.size > 0;
    if (pairs.size && modes) {
      modes.hidden = false;
      connectAspectLinks(pairs, id => {
        stage.querySelector('.visual-zoom-toggle[aria-pressed="true"]')?.click();
        setAllLines(false);
        selectPoint(id, false);
      });
      modes.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button || button.getAttribute('aria-pressed') === 'true') return;
        if (button.dataset.chartMode === 'planet') {
          const key = current.keys.includes(lastPlanet) ? lastPlanet : current.keys[0];
          selectPoint(prefix + key, false);
        } else {
          const choices = neighbours(current.keys[0]);
          const pair = choices.find(item => item === lastAspect) || primaryPair(choices) || lastAspect;
          selectPoint(pair.card.id, false);
        }
      });
      showAll.addEventListener('click', () => {
        const all = showAll.getAttribute('aria-pressed') !== 'true';
        setAllLines(all);
      });
      links.forEach(line => line.addEventListener('click', () => {
        if (!diagram.classList.contains('all-lines')) return;
        const entry = Array.from(pairs.values()).find(item => item.line === line);
        if (entry) selectPoint(entry.card.id);
      }));
    }

    function setAllLines(all) {
      diagram.classList.toggle('all-lines', all);
      showAll?.setAttribute('aria-pressed', String(all));
      if (legend) legend.hidden = !all;
      if (caption) caption.classList.toggle('is-hidden', all);
    }

    function setOptions(isPair) {
      const choices = isPair ? pairs : points;
      if (options === choices) return;
      options = choices;
      picker.replaceChildren();
      choices.forEach(({card}) => picker.add(new Option(card.querySelector('strong').textContent, card.id)));
      picker.setAttribute('aria-label', isPair ? 'Выберите связь планет' : hint.textContent);
      previous.setAttribute('aria-label', isPair ? 'Предыдущая связь' : 'Предыдущая точка');
      next.setAttribute('aria-label', isPair ? 'Следующая связь' : 'Следующая точка');
      previous.disabled = next.disabled = choices.size < 2;
      if (pairs.size) {
        modes.querySelectorAll('button').forEach(button => {
          button.setAttribute('aria-pressed', String(button.dataset.chartMode === (isPair ? 'aspect' : 'planet')));
        });
        tools.hidden = !isPair;
        setAllLines(false);
      }
    }

    function showRelated(key) {
      related.replaceChildren();
      const connected = neighbours(key);
      related.hidden = !connected.length;
      if (!connected.length) return;
      const heading = document.createElement('span');
      heading.textContent = 'Связи с другими планетами';
      related.append(heading);
      connected.forEach(({card, keys}) => {
        const other = keys.find(value => value !== key);
        const label = points.get(prefix + other)?.card.querySelector('strong')?.textContent;
        if (!label) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = label + ' · ' + card.querySelector('p').textContent.toLowerCase();
        button.addEventListener('click', () => {
          selectPoint(card.id, false);
          picker.focus({ preventScroll: true });
          revealDiagram();
        });
        related.append(button);
      });
    }

    function revealDiagram() {
      const top = diagram.getBoundingClientRect().top;
      const bottom = reader.querySelector('.point-value').getBoundingClientRect().bottom;
      const inset = (navigation?.offsetHeight || 0) + 10;
      if (top < inset && bottom - top + inset <= window.innerHeight) {
        diagram.scrollIntoView({ block: 'start' });
      } else if (bottom > window.innerHeight) {
        reader.querySelector('.point-value').scrollIntoView({ block: 'nearest' });
      }
    }

    function selectPoint(id, reveal = true) {
      const isPair = pairs.has(id);
      current = (isPair ? pairs : points).get(id);
      if (!current) return;
      const {card, keys, line} = current;
      setOptions(isPair);
      picker.value = id;
      if (isPair) {
        lastAspect = current;
        tools.querySelector('.aspect-count').textContent = 'Связь ' + (picker.selectedIndex + 1) + ' из ' + pairs.size;
      } else if (!isMatrix) {
        lastPlanet = keys[0];
      }
      content.classList.toggle('is-line', !!line && isMatrix);
      nodes.forEach((node, key) => {
        if (keys.includes(key)) node.setAttribute('aria-current', 'true');
        else node.removeAttribute('aria-current');
      });
      matrixLines.forEach(item => {
        item.line.classList.toggle('is-active', line === item.line);
        item.line.classList.toggle('is-muted', !!line && line !== item.line);
        item.button.setAttribute('aria-pressed', String(line === item.line));
      });
      if (pairs.size || markers.length) {
        diagram.classList.toggle('single-view', !links.length || !!pairs.size);
        links.forEach(item => item.classList.toggle('is-active', item === line));
        markers.forEach(marker => marker.classList.toggle('is-active', keys.includes(marker.dataset.marker)));
        if (caption) updateCaption(caption, keys, nodes, line);
        showRelated(isPair ? null : keys[0]);
      }
      const headline = card.dataset.headline;
      const detail = card.querySelector('p').textContent;
      const topic = card.querySelector('span')?.textContent || '';
      const [reading, question] = splitQuestion(card.querySelector('small')?.textContent || '');
      const note = card.querySelector('.point-formula')?.textContent || '';
      content.classList.toggle('is-aspect', isPair);
      reader.querySelector('.point-value').textContent = headline || detail;
      reader.querySelector('.point-topic').textContent = isPair ? '' : topic;
      reader.querySelector('.point-reading').textContent = reading;
      reader.querySelector('.point-question').textContent = question;
      const calculation = reader.querySelector('.point-math');
      const formula = reader.querySelector('.point-calculation');
      calculation.querySelector('summary').textContent = isMatrix && line ? 'Какие числа связаны' : 'Детали расчёта';
      formula.textContent = isPair ? detail + ' · ' + topic.toLowerCase() + '. ' + note :
        (headline && detail !== headline ? detail : note);
      formula.classList.toggle('point-connection', isPair);
      calculation.open = false;
      calculation.hidden = !formula.textContent;
      const target = current.story || card.getAttribute('href');
      link.hidden = !target;
      link.textContent = isPair ? 'Об этой паре в разборе' : 'Читать разбор';
      if (target) link.setAttribute('href', target);
      else link.removeAttribute('href');
      if (reveal) revealDiagram();
    }

    picker.addEventListener('change', () => selectPoint(picker.value));
    function step(offset) {
      const index = (picker.selectedIndex + picker.length + offset) % picker.length;
      selectPoint(picker.options[index].value);
    }
    previous.addEventListener('click', () => step(-1));
    next.addEventListener('click', () => step(1));
    selectPoint(primaryPair(Array.from(pairs.values()))?.card.id || points.keys().next().value, false);
  }

  function pairStory(card, title) {
    const story = document.createElement('details');
    story.className = 'pair-story';
    const summary = document.createElement('summary');
    const label = document.createElement('span');
    label.textContent = title;
    const takeaway = document.createElement('strong');
    takeaway.textContent = card.dataset.headline;
    summary.append(label, takeaway);
    const [reading, question] = splitQuestion(card.querySelector('small').textContent);
    const body = document.createElement('p');
    const meaning = card.querySelector('span')?.textContent;
    body.textContent = meaning ? meaning + '. ' + reading : reading;
    story.append(summary, body);
    if (question) {
      const prompt = document.createElement('p');
      prompt.className = 'reflection';
      prompt.textContent = question;
      story.append(prompt);
    }
    return story;
  }

  function wrapPair(heading) {
    const group = document.createElement('div');
    group.className = 'pair-feature';
    const paragraph = heading.parentElement;
    paragraph.before(group);
    group.append(paragraph);
    while (group.nextElementSibling?.matches('p') && !group.nextElementSibling.querySelector(':scope > b:first-child')) {
      group.append(group.nextElementSibling);
    }
    return group;
  }

  function connectAspectLinks(pairs, select) {
    const chapter = document.querySelector('#section-aspects .reading-body');
    const headings = Array.from(chapter?.querySelectorAll('p > b:first-child') || []);
    const otherPairs = document.createDocumentFragment();
    pairs.forEach((entry, id) => {
      const { card } = entry;
      const title = card.querySelector('strong').textContent;
      const kind = card.querySelector('p').textContent.toLowerCase();
      const addLink = element => {
        const anchor = document.createElement('a');
        anchor.className = 'show-on-chart';
        anchor.href = '#chart-stage';
        anchor.textContent = 'Показать на карте';
        anchor.setAttribute('aria-label', 'Показать на карте · ' + title);
        anchor.addEventListener('click', event => {
          if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) select(id);
        });
        element.append(anchor);
      };
      if (!card.matches('a')) addLink(card);
      if (!chapter) return;
      const heading = headings.find(el => el.textContent.startsWith(title) && el.textContent.toLowerCase().includes(kind));
      if (!heading && (!card.dataset.headline || !card.querySelector('small'))) return;
      const story = heading ? wrapPair(heading) : pairStory(card, title);
      story.id = 'story-' + id;
      entry.story = '#' + story.id;
      addLink(story);
      if (!heading) otherPairs.append(story);
    });
    if (otherPairs.childElementCount) {
      const label = document.createElement('h4');
      label.textContent = 'Другие связи';
      chapter.append(label, otherPairs);
    }
  }

  function setupMatrixLines(diagram, reader, points, select) {
    const group = document.createElement('div');
    group.className = 'matrix-lines';
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', 'Линии матрицы');
    const lines = [];
    diagram.querySelectorAll('[data-line]').forEach(line => {
      const key = line.dataset.line;
      const card = document.getElementById('line-' + key);
      if (!card?.matches('#positions .position-card')) return;
      points.set(card.id, { card, keys: (line.dataset.linePoints || '').split(' '), line });
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.matrixLine = key;
      button.textContent = card.querySelector('strong').textContent;
      button.addEventListener('click', () => select(card.id));
      group.append(button);
      lines.push({button, line});
    });
    if (lines.length) reader.after(group);
    return lines;
  }

  function makeCaption(svg) {
    const group = document.createElementNS(svg.namespaceURI, 'g');
    group.setAttribute('class', 'chart-caption');
    group.setAttribute('aria-hidden', 'true');
    svg.append(group);
    return group;
  }

  function updateCaption(group, keys, nodes, line) {
    group.replaceChildren();
    const box = group.ownerSVGElement.viewBox.baseVal;
    const cx = box.x + box.width / 2;
    const cy = box.y + box.height / 2;
    const dx = line ? (+line.getAttribute('x1') + +line.getAttribute('x2')) / 2 - cx : 0;
    const dy = line ? (+line.getAttribute('y1') + +line.getAttribute('y2')) / 2 - cy : 0;
    const radius = Math.hypot(dx, dy);
    const shift = radius > 1 ? Math.max(0, 104 - radius) / radius : 0;
    const ux = line ? +line.getAttribute('x2') - +line.getAttribute('x1') : 0;
    const uy = line ? +line.getAttribute('y2') - +line.getAttribute('y1') : 0;
    const length = Math.hypot(ux, uy);
    const opposite = line?.dataset.aspect === 'opposition' && length > 0;
    if (line?.dataset.aspect === 'conjunction') {
      const ring = document.createElementNS(group.namespaceURI, 'circle');
      ring.setAttribute('class', 'joined-position');
      ring.setAttribute('cx', cx + dx);
      ring.setAttribute('cy', cy + dy);
      ring.setAttribute('r', '17');
      group.append(ring);
    }
    keys.forEach((key, index) => {
      const node = nodes.get(key);
      const title = document.getElementById('planet-' + key).querySelector('strong').textContent;
      const side = index === 0 ? 1 : -1;
      const x = opposite ? cx - side * (uy * 76 + ux * 14) / length : cx - dx * shift;
      const y = opposite ? cy + side * (ux * 76 - uy * 14) / length :
        cy - dy * shift + (index - (keys.length - 1) / 2) * (uy < 0 ? -49 : 49);
      const label = document.createElementNS(group.namespaceURI, 'text');
      label.setAttribute('x', x);
      label.setAttribute('y', y);
      label.setAttribute('text-anchor', 'middle');
      label.setAttribute('dominant-baseline', 'central');
      const symbol = document.createElementNS(group.namespaceURI, 'tspan');
      symbol.setAttribute('class', 'caption-icon');
      symbol.textContent = node.querySelector('text')?.textContent || '';
      const name = document.createElementNS(group.namespaceURI, 'tspan');
      name.setAttribute('class', 'caption-name');
      if (opposite) {
        label.setAttribute('class', 'opposite-caption');
        symbol.setAttribute('x', x);
        symbol.setAttribute('y', y - 14);
        name.setAttribute('x', x);
        name.setAttribute('y', y + 13);
      } else {
        name.setAttribute('dx', '9');
      }
      name.textContent = title;
      label.append(symbol, name);
      group.append(label);
    });
  }

  stages.forEach(setupReader);

  function revealSection(hash) {
    if (!hash || hash === '#') return false;
    let id;
    try {
      id = decodeURIComponent(hash.slice(1));
    } catch {
      return false;
    }
    let target = document.getElementById(id);
    if (!target) return false;
    if (target.dataset.sectionTarget) {
      target = document.getElementById(target.dataset.sectionTarget);
      if (!target) return false;
    }

    const stage = target.closest('.diagram-stage');
    if (stage?.hidden) showStage(stage);
    let disclosure = target.closest('details');
    while (disclosure) {
      disclosure.open = true;
      disclosure = disclosure.parentElement?.closest('details');
    }
    const focusTarget = target.matches('details') ? target.querySelector('summary') : target;
    if (focusTarget) {
      if (!focusTarget.matches('summary, a, button, input, select, textarea, [tabindex]')) {
        focusTarget.setAttribute('tabindex', '-1');
      }
      focusTarget.focus({ preventScroll: true });
      focusTarget.scrollIntoView({ block: 'start' });
    }
    updateNavigation();
    return true;
  }

  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const link = event.target.closest('a[href]');
    const hash = link?.getAttribute('href');
    if (!hash?.startsWith('#') || !revealSection(hash)) return;
    event.preventDefault();
    if (window.location.hash !== hash) window.history.pushState(null, '', hash);
  });
  window.addEventListener('hashchange', () => revealSection(window.location.hash));
  revealSection(window.location.hash);
  window.addEventListener('load', () => revealSection(window.location.hash), { once: true });
  updateNavigation();

  document.querySelectorAll('.visual-zoom-toggle').forEach((button) => {
    const diagram = document.getElementById(button.getAttribute('aria-controls'));
    if (!diagram) return;
    button.hidden = false;
    button.addEventListener('click', () => {
      const zoomed = diagram.classList.toggle('is-zoomed');
      button.setAttribute('aria-pressed', String(zoomed));
      button.textContent = zoomed ? 'Уменьшить' : 'Увеличить';
      if (zoomed) {
        diagram.scrollLeft = (diagram.scrollWidth - diagram.clientWidth) / 2;
        diagram.scrollTop = (diagram.scrollHeight - diagram.clientHeight) / 2;
        diagram.focus({ preventScroll: true });
      }
    });
  });
})();
