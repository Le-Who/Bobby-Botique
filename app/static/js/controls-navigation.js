(() => {
  'use strict';

  const sections = [...document.querySelectorAll('.control-section')];
  const links = [...document.querySelectorAll('.sidebar nav a')];
  const imageLinks = [...document.querySelectorAll('.image-nav a')];
  const picker = document.getElementById('section-select');
  const revision = document.getElementById('revision');
  const visibleRevision = document.getElementById('view-revision');
  const context = document.getElementById('view-context');
  const toolbar = context.closest('.view-toolbar');
  const images = document.getElementById('images');
  let contextFrame = 0;
  let tabKey = false;
  let tabField = null;
  let documentScrolling = false;
  const filters = [
    ['process-search', 'process'],
    ['process-group', 'group'],
    ['prompt-search', 'prompt'],
    ['command-search', 'command'],
    ['command-kind', 'command_kind'],
    ['diagnostics-search', 'model'],
    ['diagnostics-filter', 'model_status'],
  ];

  function updateImageContext() {
    contextFrame = 0;
    if (images.hidden) return;
    const toolbarBottom = toolbar.getBoundingClientRect().bottom;
    const groups = [...images.querySelectorAll('[data-image-group]')].filter(group => group.children.length);
    const current = groups.findLast(group => group.getBoundingClientRect().top <= toolbarBottom + 24) || groups[0];
    const label = current?.dataset.imageGroup || '';
    if (context.textContent !== label) context.textContent = label;
  }

  function queueImageContext() {
    if (!images.hidden && !contextFrame) contextFrame = requestAnimationFrame(updateImageContext);
  }

  function syncStickyOffset() {
    const toolbarTop = parseFloat(getComputedStyle(toolbar).top) || 0;
    const rootPadding = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
    const edge = toolbarTop + toolbar.offsetHeight;
    images.style.setProperty('--image-focus-margin', `${Math.max(0, edge - rootPadding + 8)}px`);
    queueImageContext();
  }

  function cancelTabFocus() {
    tabKey = false;
    tabField = null;
  }

  function settleTabFocus() {
    const field = tabField;
    if (!field || field !== document.activeElement) return;
    const rect = field.getBoundingClientRect();
    if (rect.top < toolbar.getBoundingClientRect().bottom || rect.bottom > innerHeight) {
      field.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (tabField === field && !documentScrolling) tabField = null;
    }));
  }

  function showSection({ focus = false, alignImageTarget = false } = {}) {
    cancelTabFocus();
    const selected = location.hash.slice(1);
    const imageTarget = imageLinks.some(link => link.hash === `#${selected}`) ? document.getElementById(selected) : null;
    const id = imageTarget ? 'images' : sections.some(section => section.id === selected) ? selected : 'processes';
    for (const section of sections) section.hidden = section.id !== id;
    for (const link of links) {
      if (link.hash === `#${id}`) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
    for (const link of imageLinks) {
      if (link.hash === location.hash) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
    picker.value = id;
    context.toggleAttribute('data-image-context', id === 'images');
    context.hidden = false;
    if (id === 'images') updateImageContext();
    else context.textContent = document.getElementById(id).querySelector('h2')?.textContent || '';
    document.dispatchEvent(new CustomEvent('controls:sectionchange', { detail: id }));
    if (!focus && !alignImageTarget) return;
    const target = imageTarget || (focus ? document.getElementById(id).querySelector('h2') : null);
    if (!target) return;
    if (focus) {
      target.tabIndex = -1;
      target.focus({ preventScroll: true });
    }
    target.scrollIntoView({ block: 'start' });
  }

  function navigate(id) {
    if (location.hash !== `#${id}`) history.pushState(null, '', `#${id}`);
    showSection({ focus: true });
  }

  for (const link of links) {
    link.addEventListener('click', event => {
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      navigate(link.hash.slice(1));
    });
  }
  picker.addEventListener('change', () => navigate(picker.value));

  function restoreFilters() {
    const parameters = new URLSearchParams(location.search);
    for (const [id, key] of filters) {
      const input = document.getElementById(id);
      const value = parameters.get(key) || '';
      if (input.tagName === 'SELECT' && ![...input.options].some(option => option.value === value)) continue;
      if (input.value !== value) {
        input.value = value;
        input.dispatchEvent(new Event(input.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }));
      }
    }
  }

  for (const [id, key] of filters) {
    const input = document.getElementById(id);
    input.addEventListener(input.tagName === 'SELECT' ? 'change' : 'input', () => {
      const url = new URL(location.href);
      if (input.value) url.searchParams.set(key, input.value);
      else url.searchParams.delete(key);
      history.replaceState(null, '', url);
    });
  }

  new MutationObserver(restoreFilters).observe(document.getElementById('process-group'), { childList: true });
  new MutationObserver(() => { visibleRevision.textContent = revision.textContent; }).observe(revision, { childList: true, characterData: true, subtree: true });
  new ResizeObserver(queueImageContext).observe(images);
  new ResizeObserver(syncStickyOffset).observe(toolbar);
  document.addEventListener('keydown', event => {
    cancelTabFocus();
    tabKey = event.key === 'Tab' && !event.defaultPrevented && !images.hidden;
  });
  document.addEventListener('keyup', event => {
    if (event.key === 'Tab') tabKey = false;
  });
  document.addEventListener('focusin', event => {
    tabField = tabKey && images.contains(event.target) ? event.target : null;
    tabKey = false;
    settleTabFocus();
  });
  window.addEventListener('scroll', () => {
    documentScrolling = true;
    queueImageContext();
  }, { passive: true });
  document.addEventListener('scrollend', () => {
    documentScrolling = false;
    settleTabFocus();
  });
  for (const type of ['wheel', 'pointerdown', 'resize']) {
    window.addEventListener(type, cancelTabFocus, { capture: true, passive: true });
  }
  window.addEventListener('resize', syncStickyOffset);
  document.addEventListener('controls:snapshot', () => {
    if (imageLinks.some(link => link.hash === location.hash)) showSection({ alignImageTarget: true });
  }, { once: true });
  window.addEventListener('hashchange', () => showSection());
  window.addEventListener('popstate', () => { showSection(); restoreFilters(); });
  visibleRevision.textContent = revision.textContent;
  restoreFilters();
  showSection({ alignImageTarget: true });
})();
