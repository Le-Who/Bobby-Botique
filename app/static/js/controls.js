(function () {
  "use strict";

  function createDraftManager() {
    let snapshot = null;
    const drafts = new Map();
    const key = (section, id) => `${section}\u0000${id}`;
    return {
      setSnapshot(value) { snapshot = value; },
      getSnapshot() { return snapshot; },
      setDraft(section, id, value) {
        const name = key(section, id);
        const previous = drafts.get(name);
        drafts.set(name, { value, expected_revision: previous ? previous.expected_revision : snapshot.revision });
      },
      getDraft(section, id) { return drafts.get(key(section, id)); },
      clearDraft(section, id) { drafts.delete(key(section, id)); },
      acceptSavedDraft(section, id, submitted, baseRevision, savedRevision) {
        const name = key(section, id);
        const current = drafts.get(name);
        if (current === submitted) drafts.delete(name);
        else if (current && current.expected_revision === baseRevision) {
          current.expected_revision = savedRevision;
        }
      },
      rebaseDraft(section, id) {
        const draft = drafts.get(key(section, id));
        if (draft) draft.expected_revision = snapshot.revision;
      },
      entries(section) {
        return [...drafts.entries()]
          .filter(([name]) => name.startsWith(`${section}\u0000`))
          .map(([name, draft]) => [name.split("\u0000")[1], draft]);
      },
      count() { return drafts.size; },
    };
  }

  function matchesSubmittedSection(snapshot, payload) {
    if (snapshot.degraded || !Number.isSafeInteger(snapshot.revision) || snapshot.revision <= payload.expected_revision || payload.reset) return false;
    const lists = {prompt:"prompts",process:"processes",catalog:"catalogs",limit:"limits",rpm:"limits",audio:"audio"};
    const items = payload.section === "command" ? snapshot.commands?.commands : snapshot[lists[payload.section]];
    const item = payload.section === "budget" ? snapshot.budgets?.[payload.id]
      : payload.section === "provider" && payload.id === "base" ? snapshot.base_provider
      : payload.section === "image" && payload.id === "pollinations" ? snapshot.pollinations_images
      : items?.find(item => String(item.id ?? item.provider ?? item.model) === payload.id);
    if (!item) return false;
    const value = payload.section === "prompt" ? item.text : payload.section === "catalog" ? item.models
      : payload.section === "rpm" ? item.rpm_limit : payload.section === "limit" ? item.limit : payload.section === "command" ? item.aliases
      : payload.section === "process" ? {models:item.models,strategy:item.strategy,inherit_user_model:item.inherit_user_model}
      : ["image", "budget"].includes(payload.section) ? item.overrides
      : payload.section === "provider" ? item.provider : item.value;
    if (payload.section === "process") {
      value.service_tier = item.service_tier || "default";
      value.reasoning_effort = item.reasoning_effort ?? null;
    }
    const submitted = payload.section === "process" ? {...payload.value, service_tier:payload.value.service_tier || "default", reasoning_effort:payload.value.reasoning_effort ?? null} : payload.value;
    const canonical = value => Array.isArray(value) ? value.map(canonical)
      : value && typeof value === "object" ? Object.fromEntries(Object.keys(value).sort().map(key => [key,canonical(value[key])])) : value;
    return JSON.stringify(canonical(value)) === JSON.stringify(canonical(submitted));
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { createDraftManager, matchesSubmittedSection };
  }
  if (typeof document === "undefined") return;

  const drafts = createDraftManager();
  const byId = (id) => document.getElementById(id);
  let csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const endpoint = "/api/admin/controls";
  let busy = false;
  let needsRefresh = false;
  let loadSequence = 0;
  let minimumRevision = 0;
  const pendingSaves = [];
  const pollinationsModels = [];
  let pollinationsCatalogLoaded = false;
  let commandsSnapshot = { available: false, commands: [], note: "Получаем зарегистрированные команды…" };
  const reasoningLabels = {none:"None — без рассуждений", low:"Low", medium:"Medium", high:"High"};

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined && value !== null) node.textContent = String(value);
    return node;
  }

  function action(label, className, handler) {
    const node = element("button", `button ${className || ""}`, label);
    node.type = "button";
    node.addEventListener("click", handler);
    return node;
  }

  function message(node, value, error) {
    node.textContent = value;
    node.classList.toggle("error", !!error);
  }

  function notice(value, error, routine = false) {
    const node = byId("notice");
    node.classList.toggle("routine", routine);
    message(node, value, error);
  }

  async function api(path, body) {
    return window.AdminApi.adminRequest(path, {
      method: body === undefined ? "GET" : "POST", body, headers:{"X-CSRF-Token":csrf}
    });
  }

  function errorText(error) {
    if (error.outcomeUnknown) return "Результат пока неизвестен. Черновик сохранён. Проверяем текущую ревизию перед повтором.";
    if (error.status === 409) return "Конфигурация изменилась после начала редактирования. Ваш текст сохранён на странице. Обновите данные и перенесите правку в новую ревизию.";
    if (error.status === 401) return "Сессия истекла. Войдите снова перед сохранением.";
    if (error.status === 403) return "Доступ запрещён. Обновите страницу перед сохранением.";
    if ((error.status === 400 || error.data?.admission?.state === "rejected") &&
        typeof error.data?.error === "string" && error.data.error.trim()) return error.data.error;
    return `${error.message || "Запрос не выполнен."}${error.retryAfter ? ` Повторите через ${error.retryAfter} с.` : ""}`;
  }

  function reasoningEffortsFor(models, catalog, efforts = Object.keys(reasoningLabels)) {
    if (!models.length) return [];
    return efforts.filter(effort => models.every(model => {
      if (catalog?.reasoning_efforts_by_model) {
        const modelEfforts = catalog.reasoning_efforts_by_model[model];
        return Array.isArray(modelEfforts) && modelEfforts.includes(effort);
      }
      return model.startsWith("openai-direct/gpt-6") && catalog?.supported_models?.includes(model) &&
        !(effort === "none" && model === "openai-direct/gpt-6.1-sol");
    }));
  }

  function setBusy(value) {
    if (value && !busy) loadSequence += 1;
    busy = value;
    ["process-list","prompt-list","catalog-list","audio-list","limit-list","command-list","image-list"].forEach(id => byId(id)?.setAttribute("aria-busy", String(value)));
    byId("refresh").disabled = value;
    document.querySelectorAll("button[data-mutation], button[data-draft-action]").forEach((button) => { button.disabled = value || needsRefresh; });
  }

  async function load({snapshot, initial = false} = {}) {
    const sequence = ++loadSequence;
    try {
      const data = snapshot || await api(endpoint);
      const commands = data.commands || await api(`${endpoint}/commands`).catch(() =>
        ({ available: false, commands: [], note: "Каталог команд недоступен. Повторите обновление." }));
      if (sequence !== loadSequence) return { ok: false, superseded: true };
      if (!Number.isSafeInteger(data.revision) || data.revision < minimumRevision ||
          ![data.processes, data.prompts, data.catalogs, data.limits, data.history].every(Array.isArray)) {
        throw new Error("Не получена актуальная конфигурация. Обновите данные ещё раз.");
      }
      if (data.degraded && needsRefresh) {
        throw new Error("Источник настроек недоступен. Подтвердите сохранённую ревизию повторным обновлением.");
      }
      if (commands.revision !== undefined && commands.revision !== data.revision) {
        throw new Error("Каталог алиасов относится к другой ревизии. Обновите данные ещё раз.");
      }
      if (data.csrf_token) csrf = data.csrf_token;
      commandsSnapshot = commands;
      drafts.setSnapshot(data);
      minimumRevision = Math.max(minimumRevision, data.revision);
      pendingSaves.splice(0).forEach(saved => drafts.acceptSavedDraft(
        saved.section, saved.id, saved.draft, saved.baseRevision, saved.revision));
      needsRefresh = false;
      render();
      setBusy(busy);
      notice(data.degraded
        ? "Часть данных недоступна. Проверьте источник и повторите загрузку перед сохранением."
        : `Данные обновлены · ревизия ${data.revision}${drafts.count() ? ` · черновиков: ${drafts.count()}` : ""}`,
      !!data.degraded, initial && !data.degraded);
      return { ok: true, data };
    } catch (error) {
      if (sequence !== loadSequence) return { ok: false, superseded: true };
      if (error.code === "aborted") return {ok:false,superseded:true};
      notice(`Не удалось загрузить настройки. ${errorText(error)}`, true);
      return { ok: false, error };
    }
  }

  function header(item, id) {
    const heading = element("div", "card-heading");
    const names = element("div");
    names.append(element("h3", "", item.title || id));
    if (item.title && item.title !== id) names.append(element("div", "technical muted", id));
    const badges = element("div", "badges");
    const sources = {default:"По умолчанию", baseline:"Базовая настройка", admin:"Назначено вручную", override:"Назначено вручную"};
    const strategies = {legacy:"Исходный порядок", sequential:"Последовательно", hedged:"Параллельный резерв"};
    if (item.source) badges.append(element("span", "badge", sources[item.source] || `Источник: ${item.source}`));
    if (item.execution) badges.append(element("span", "badge", strategies[item.execution] || item.execution));
    heading.append(names, badges);
    return heading;
  }

  function meta(item) {
    const row = element("div", "metadata");
    if (item.group) row.append(element("span", "", `Группа: ${item.group}`));
    if (item.apply) {
      const timing = item.apply === "new_session" ? "в новой сессии"
        : item.apply === "new_role" ? "при новом выборе роли"
        : item.apply === "next_request" ? "со следующего запроса"
        : item.apply === "inactive" ? "не используется"
        : item.apply === "manual_migration" ? "отдельная миграция" : item.apply;
      row.append(element("span", "", `Применение: ${timing}`));
    }
    if (Array.isArray(item.capabilities) && item.capabilities.length) {
      const labels = { text: "текст", image: "анализ изображений", json: "структурированный ответ", tools: "инструменты", embedding: "поиск по памяти", audio_output: "синтез речи", audio_input: "распознавание речи", image_output: "генерация изображений", music: "музыка", live: "голосовой сеанс", provider_order: "порядок провайдеров" };
      row.append(element("span", "", `Назначение: ${item.capabilities.map(value => labels[value] || value).join(", ")}`));
    }
    return row;
  }

  function card(section, id) {
    const node = element("article", "control-card");
    node.dataset.section = section;
    node.dataset.id = id;
    if (drafts.getDraft(section, id)) node.classList.add("dirty");
    return node;
  }

  function feedback(node) {
    const text = element("p", "feedback");
    text.setAttribute("role", "status");
    text.setAttribute("aria-live", "polite");
    node.append(text);
    return text;
  }

  function markDraft(section, id, value, node, status) {
    drafts.setDraft(section, id, value);
    node.classList.add("dirty");
    if (section === "command") {
      node.dataset.search = [node.dataset.searchIdentity, ...value].join(" ").toLocaleLowerCase("ru");
    } else if (section === "process" || section === "prompt") {
      const button = [...byId(section + "-index").children].find(entry => entry.dataset.id === id);
      button?.classList.add("dirty");
    }
    message(status, `Черновик · исходная ревизия ${drafts.getDraft(section, id).expected_revision}`);
    discardDraftControl(node, section, id);
  }

  function discardDraftControl(node, section, id) {
    const actions = node.querySelector(":scope > .actions");
    if (!actions || !drafts.getDraft(section, id) || actions.querySelector("[data-draft-action]")) return;
    const button = action("Отменить черновик", "quiet", () => {
      if (busy || needsRefresh) return;
      drafts.clearDraft(section, id);
      render();
      const replacement = [...document.querySelectorAll("article[data-id]")].find(card =>
        card.dataset.section === section && card.dataset.id === id);
      replacement?.querySelector("input, textarea, select")?.focus({ preventScroll: true });
      notice(`Черновик отменён. Показано последнее загруженное значение${drafts.count() ? ` · других черновиков: ${drafts.count()}` : ""}.`);
    });
    button.dataset.draftAction = "true";
    button.disabled = busy || needsRefresh;
    actions.append(button);
  }

  function actionRow(node) {
    const row = element("div", "actions");
    node.append(row);
    return row;
  }

  function staleDraftControl(node, section, id, currentValue, status) {
    discardDraftControl(node, section, id);
    const draft = drafts.getDraft(section, id);
    const revision = drafts.getSnapshot().revision;
    if (!draft || draft.expected_revision === revision) return;
    const panel = element("div", "stale-draft");
    panel.append(element("strong", "", `Черновик от ревизии ${draft.expected_revision}; сейчас ревизия ${revision}.`));
    const details = element("details", "baseline");
    details.append(element("summary", "", "Посмотреть текущее значение перед переносом"));
    details.append(element("pre", "", typeof currentValue === "string" ? currentValue : JSON.stringify(currentValue, null, 2)));
    panel.append(details);
    panel.append(action("Перенести черновик на текущую ревизию", "secondary", () => {
      drafts.rebaseDraft(section, id);
      panel.remove();
      message(status, `Черновик перенесён на ревизию ${revision}. Проверьте значения и сохраните.`);
    }));
    node.append(panel);
  }

  function mutationButton(label, className, handler) {
    const button = action(label, className, handler);
    button.dataset.mutation = "true";
    button.disabled = busy || needsRefresh;
    return button;
  }

  async function save(section, id, status, reset) {
    if (busy || needsRefresh) return;
    const draft = drafts.getDraft(section, id);
    if (!draft && !reset) { message(status, "Изменений для сохранения нет."); return; }
    const payload = { section, id, expected_revision: draft ? draft.expected_revision : drafts.getSnapshot().revision };
    if (reset) payload.reset = true;
    else payload.value = draft.value;
    if (!reset && (section === "process" || section === "catalog")) {
      const models = section === "process" ? payload.value.models : payload.value;
      if (!Array.isArray(models) || (section === "process" && models.length === 0) || models.some((model) => !model)) {
        message(status, section === "process" ? "Укажите хотя бы один непустой ID модели." : "Уберите пустые строки модели перед сохранением.", true);
        return;
      }
      if (section === "process" && payload.value.service_tier === "flex") {
        const supported = drafts.getSnapshot().catalogs.find(item => item.provider === "openai")?.flex_models || [];
        if (!supported.length || !models.every(model => supported.includes(model)) || payload.value.inherit_user_model) {
          message(status, "Flex требует поддерживаемые модели OpenAI в каждой строке и отключённое наследование. Выберите Standard или совместимую модель; тариф не изменён автоматически.", true);
          return;
        }
      }
      if (section === "process" && payload.value.reasoning_effort != null) {
        if (payload.value.reasoning_effort === "none" && models.includes("openai-direct/gpt-6.1-sol")) {
          message(status, "GPT-6.1 Sol поддерживает уровни Low, Medium и High. Для этой модели выберите уровень рассуждений или настройку по умолчанию.", true);
          return;
        }
        const {processes, catalogs} = drafts.getSnapshot();
        const process = processes.find(item => item.id === id);
        const catalog = catalogs.find(item => item.provider === "openai");
        if (!reasoningEffortsFor(models, catalog, process?.reasoning_efforts).includes(payload.value.reasoning_effort)) {
          message(status, "Reasoning override требует поддержки выбранного уровня каждой моделью маршрута. Уберите переопределение или выберите совместимые модели.", true);
          return;
        }
      }
    }
    if (!reset && (section === "limit" || section === "rpm") && payload.value !== null &&
      (!Number.isSafeInteger(payload.value) || payload.value <= 0)) {
      message(status, "Введите целое число больше нуля или оставьте поле пустым.", true);
      return;
    }
    setBusy(true);
    message(status, reset ? "Восстанавливаем базовое значение…" : "Сохраняем…");
    try {
      const result = await api(endpoint, payload);
      minimumRevision = Math.max(minimumRevision, result.revision);
      needsRefresh = true;
      pendingSaves.push({ section, id, draft, baseRevision: payload.expected_revision, revision: result.revision });
      const refreshed = await load();
      if (refreshed.ok) {
        notice(`Сохранено · ревизия ${result.revision}.${drafts.count() ? ` На странице осталось черновиков: ${drafts.count()}.` : ""}`);
      } else if (!refreshed.superseded) {
        notice(`Изменения сохранены на сервере · ревизия ${result.revision}, но обновить данные не удалось. Текст оставлен на странице. Нажмите «Обновить данные» перед следующими изменениями.`, true);
      }
    } catch (error) {
      if (error.status === 409 || error.status === 401 || error.status === 403 || error.outcomeUnknown) needsRefresh = true;
      if (status.isConnected && !status.closest("[hidden]")) message(status, errorText(error), true);
      else notice(errorText(error), true);
      if (error.outcomeUnknown) {
        notice(errorText(error), true);
        try {
          const snapshot = await api(endpoint);
          if (matchesSubmittedSection(snapshot, payload)) {
            minimumRevision = Math.max(minimumRevision, snapshot.revision);
            pendingSaves.push({section,id,draft,baseRevision:payload.expected_revision,revision:snapshot.revision});
            const refreshed = await load({snapshot});
            if (refreshed.ok) notice(`Сохранение подтверждено чтением секции · ревизия ${snapshot.revision}.`);
          } else notice("Результат пока неизвестен: серверная секция отличается или ревизия не подтверждена. Черновик сохранён. Обновите данные и сравните версии перед повтором.", true);
        } catch (_) { notice("Результат пока неизвестен. Проверить серверную ревизию не удалось. Черновик сохранён; обновите данные перед повтором.", true); }
      }
    } finally { setBusy(false); }
  }

  function modelRows(holder, models, changed, availableModels = [], pickerLabel = "OpenAI") {
    holder.replaceChildren();
    models.forEach((name, index) => {
      const row = element("div", "model-row");
      row.append(element("span", "model-number", String(index + 1).padStart(2, "0")));
      const input = element("input", "model-input");
      input.type = "text";
      input.value = name;
      input.setAttribute("aria-label", `Модель ${index + 1}`);
      input.placeholder = "ID модели";
      input.addEventListener("input", changed);
      row.append(input);
      if (availableModels.length) {
        const picker = element("select", "model-picker");
        picker.setAttribute("aria-label", `Выбрать модель ${pickerLabel} ${index + 1}`);
        picker.append(element("option", "", pickerLabel.startsWith("Pollinations") ? "Из каталога…" : `Выбрать ${pickerLabel}…`));
        picker.firstElementChild.value = "";
        availableModels.forEach(model => {
          const option = element("option", "", model);
          option.value = model;
          picker.append(option);
        });
        picker.addEventListener("change", () => {
          if (!picker.value) return;
          input.value = picker.value;
          picker.value = "";
          changed();
        });
        row.append(picker);
      }
      const commands = [
        ["↑", "Выше", index > 0, -1],
        ["↓", "Ниже", index < models.length - 1, 1],
        ["×", "Удалить модель", true, 0],
      ];
      commands.forEach(([glyph, label, enabled, delta]) => {
        const button = action(glyph, "icon", () => {
          const next = [...holder.querySelectorAll(".model-input")].map((field) => field.value);
          if (delta === 0) next.splice(index, 1);
          else [next[index], next[index + delta]] = [next[index + delta], next[index]];
          modelRows(holder, next, changed, availableModels, pickerLabel);
          changed();
          const nextIndex = delta === 0 ? Math.min(index, next.length - 1) : index + delta;
          const target = holder.children[nextIndex]?.querySelector("input") ||
            holder.nextElementSibling?.querySelector("button") ||
            holder.closest("article")?.querySelector(".actions button");
          target?.focus({ preventScroll: true });
        });
        button.setAttribute("aria-label", `${label}: ${name || `строка ${index + 1}`}`);
        button.disabled = !enabled;
        row.append(button);
      });
      holder.append(row);
    });
  }

  function readingStats(id) {
    const stats = element("details", "process-info");
    stats.append(element("summary", "", "Качество разборов и расход редактора"));
    const rows = (drafts.getSnapshot().reading_statistics || []).filter(row => row.process === id);
    stats.append(element("p","muted","Последние 500 разборов карты и матрицы в этом процессе с момента запуска. Обновляются кнопкой «Обновить данные»."));
    if (!rows.length) stats.append(element("p", "muted", "Пока нет разборов."));
    const names = {missing:"нет главы", unsafe:"небезопасный фрагмент", contradiction:"расхождение с расчётом",
      aspect_invalid:"отклонена связь", loop:"зацикливание", short:"обрыв", abstract:"абстракция", repetition:"повтор", questions:"много вопросов",
      format:"нет заголовков", empty:"пустой ответ", timeout:"истекло время", unavailable:"сбой запроса",
      network:"сетевая ошибка", no_keys:"нет доступных ключей", invalid_key:"недействительный ключ",
      keys_exhausted:"ключи недоступны", quota_exceeded:"квота исчерпана", rate_limit:"лимит запросов",
      overloaded:"перегрузка", invalid_request:"неверный запрос", invalid_response:"неверный ответ"};
    const share = (n,total) => total ? n + " из " + total + " (" + Math.round(n*100/total) + "%)" : "—";
    for (const r of rows) {
      const label = (model,tier) => model + " · " + (tier === "default" ? "Standard" : tier);
      const total = r.original+r.repaired+r.local;
      const heading = r.model === "local" ? "Локальный разбор" : label(r.model,r.tier);
      stats.append(element("strong","",heading));
      stats.append(element("p","muted",r.count+" разборов · в среднем "+(r.average_ms/1000).toFixed(1)+" с"));
      if (r.model !== "local") stats.append(element("p","","С первой попытки — "+share(r.first_pass,r.count)+" · с редактурой — "+share(r.repairs,r.count)));
      if (id === "natal.matrix") stats.append(element("p","","С портретом — "+share(r.original+r.repaired,r.count)+" · только локальный разбор — "+share(r.local,r.count)));
      else stats.append(element("p","","Исходные главы — "+share(r.original,total)+" · локальные — "+share(r.local,total)));
      if (r.aspect_original || r.aspect_local) stats.append(element("p","","Связи планет · от модели — "+r.aspect_original+" · локальные — "+r.aspect_local));
      if (r.repairs) {
        stats.append(element("p","","Редактор "+label(r.editor,r.editor_tier)+" · исправлено глав — "+share(r.repaired,r.requested)));
        stats.append(element("p","muted","Дополнительно "+r.repair_tokens+" токенов по "+share(r.measured,r.repairs)+" запросам. Остальной расход неизвестен."));
        if (r.measured) {
          const field=element("label","field","Средняя цена миллиона токенов для оценки расходов");
          const rate=element("input","");rate.type="number";rate.step="any";rate.min="0";rate.placeholder="В валюте вашего тарифа";
          const cost=element("span","muted");
          rate.addEventListener("input",()=>{cost.textContent=rate.value && rate.validity.valid ? "Оценка за учтённые токены ≈ "+(rate.valueAsNumber*r.repair_tokens/1000000).toLocaleString("ru",{maximumFractionDigits:6}) : "";});
          field.append(rate,cost);stats.append(field);
        }
      }
      const reasons = Object.entries(r.reasons).map(([key,count]) => (key.startsWith("repair_") ? "редактор · " : "")+
        (names[key.replace(/^repair_/,"")] || key)+" × "+count);
      if (reasons.length) stats.append(element("p","muted",reasons.join(", ")));
    }
    return stats;
  }

  function renderProcess(item) {
    const id = String(item.id);
    const pollinations = id === "image.pollinations";
    const node = card("process", id);
    const draft = drafts.getDraft("process", id);
    node.append(header(item, id), meta(item));
    const description = element("details", "process-info");
    description.append(element("summary", "", "Правила применения"));
    if (item.note) description.append(element("p", item.editable ? "muted" : "readonly", item.note));
    if (item.baseline_source) description.append(element("p", "muted", `Источник базовой модели: ${item.baseline_source}.`));
    if (item.scope) description.append(element("p", "control-note", item.scope));
    if (item.cache_note) description.append(element("p", "muted", item.cache_note));
    if (Array.isArray(item.evidence) && item.evidence.length) {
      const evidence = element("details", "technical muted");
      evidence.append(element("summary", "", `Исполнитель: ${item.executor_family || "код приложения"}`));
      item.evidence.forEach(location => evidence.append(element("p", "", `${location.file}${location.line ? `:${location.line}` : ""} · ${location.function}`)));
      description.append(evidence);
    }
    if (description.childElementCount > 1) node.append(description);
    if (!item.editable) {
      node.append(element("p", "readonly", item.apply === "manual_migration"
        ? "Смена модели выполняется отдельной миграцией с переиндексацией."
        : "Этот процесс пока не подключён к управлению. Настройка здесь недоступна."));
      return node;
    }
    const matrix = id === "natal.matrix";
    if (matrix || id === "natal") node.append(readingStats(id));
    if (matrix) node.append(element("p","control-note", item.source === "admin" ? "Модель назначена. Сброс вернёт локальный разбор." : "Сейчас работает локально. Для новых разборов выберите модель и сохраните маршрут."));
    if (item.single_model) return renderLiveModel(node, item, draft);
    const legacyOpenAIRoute = ["chat", "chat.complex", "search"].includes(id);
    const standardRecovery = item.flex_standard_recovery ?? legacyOpenAIRoute;
    const supportsFlex = item.service_tiers?.includes("flex") ?? legacyOpenAIRoute;
    const current = {
      models: item.models || [], strategy: item.strategy || "sequential",
      inherit_user_model: !!item.inherit_user_model,
      ...(item.service_tier_explicit || supportsFlex ? {service_tier:item.service_tier || "default"} : {}),
      ...(item.reasoning_effort_explicit || item.reasoning_effort != null ? {reasoning_effort:item.reasoning_effort ?? null} : {}),
      ...draft?.value,
    };
    if (draft && supportsFlex && !Object.hasOwn(draft.value, "service_tier")) current.service_tier = "default";
    if (draft && !Object.hasOwn(draft.value, "reasoning_effort")) current.reasoning_effort = null;
    const chain = element("div", "model-chain");
    const strategyField = element("label", "field", "Порядок выполнения");
    const strategy = element("select");
    [["sequential", "Последовательно"], ["hedged", "Параллельный резерв"]].filter(([value]) => (item.strategies || ["sequential"]).includes(value)).forEach(([value, label]) => {
      const option = element("option", "", label);
      option.value = value;
      strategy.append(option);
    });
    strategy.value = current.strategy === "hedged" ? "hedged" : "sequential";
    strategyField.append(strategy);
    const inherit = element("label", "check");
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.checked = !!current.inherit_user_model;
    checkbox.disabled = item.user_model_allowed === false;
    if (checkbox.disabled) checkbox.title = "Модель ответа задаёт активный профиль администратора.";
    if (matrix || (item.capabilities || []).includes("provider_order")) inherit.hidden = true;
    const inheritLabel = id === "natal" ? "Сначала пробовать базовую модель Gemini" : "Учитывать модель пользователя";
    inherit.append(checkbox, element("span", "", pollinations ? "Пробовать базовую модель режима первой" : inheritLabel));
    if (checkbox.disabled) inherit.append(element("span", "muted", "Активный профиль задаёт модель ответа; выбор пользователя не применяется."));
    const options = element("div", "options");
    if (!pollinations) options.append(strategyField);
    options.append(inherit);
    const catalog = drafts.getSnapshot().catalogs.find(item => item.provider === "openai");
    const tier = element("select", "service-tier");
    tier.setAttribute("aria-label", "Тариф обработки");
    [["default", "Standard"], ["flex", "Flex"]].forEach(([value, label]) => {
      const option = element("option", "", label);
      option.value = value;
      tier.append(option);
    });
    tier.value = current.service_tier || "default";
    const flexOption = tier.options[1];
    const tierField = element("label", "field", "Тариф обработки OpenAI");
    tierField.append(tier);
    const tierNote = element("p", "muted", standardRecovery
      ? "Flex использует первую модель цепочки и ждёт первый текст до 15 секунд. При перегрузке, таймауте или сетевой ошибке до первого текста возможна одна попытка на той же модели по тарифу Standard с отдельным сроком ожидания до 20 секунд."
      : "Flex применяется к поддерживаемым моделям цепочки в пределах времени этого процесса. Для интерактивных запросов ожидание первого текста ограничено 15 секундами. Маршрут сохраняет выбранный тариф при переходе к резерву.");
    if (id === "search") tierNote.textContent += " Встроенный веб-поиск OpenAI входит в эти 15 секунд.";
    const updateTierControl = models => {
      const flexModels = catalog?.flex_models || [];
      flexOption.disabled = !supportsFlex || checkbox.checked || !models.length || !models.every(model => flexModels.includes(model));
      tierField.hidden = tier.value !== "flex" && !(supportsFlex && models.some(model => model.startsWith("openai-direct/")));
      tierNote.hidden = tier.value !== "flex";
    };
    updateTierControl(current.models);
    if (supportsFlex || current.service_tier === "flex") options.append(tierField, tierNote);
    const configuredModels = catalog?.models || [];
    const eligibleModels = item.openai_model_choices ?? (legacyOpenAIRoute ? [...configuredModels, ...(catalog?.supported_models || [])] : []);
    const choices = pollinations ? pollinationsModels.map(model => model.id)
      : [...new Set([...configuredModels.filter(model => eligibleModels.includes(model)), ...eligibleModels])];
    const pickerLabel = pollinations ? "Pollinations" : "OpenAI";
    const reasoning = element("select", "reasoning-effort");
    reasoning.setAttribute("aria-label", "Reasoning effort");
    const reasoningEfforts = item.reasoning_efforts ?? Object.keys(reasoningLabels);
    const storedEffort = current.reasoning_effort ?? "";
    [...new Set(["", ...reasoningEfforts, storedEffort])].forEach(value => {
      const option = element("option", "", value ? reasoningLabels[value] || value : "По умолчанию модели");
      option.value = value;
      reasoning.append(option);
    });
    reasoning.value = storedEffort;
    const reasoningField = element("label", "field", "Рассуждения OpenAI");
    const reasoningNote = element("span", "muted", "Уровень рассуждений задаёт администратор. По умолчанию модели используется базовый режим выбранной модели. Более высокий уровень может увеличить задержку и расход токенов.");
    if (id === "natal") reasoningNote.textContent += " Если задать уровень вручную, базовая модель Gemini пропускается.";
    else if (!checkbox.disabled && !inherit.hidden) reasoningNote.textContent += " При наследовании учитывается только модель пользователя, которая поддерживает заданный уровень.";
    reasoningField.append(reasoning);
    options.append(reasoningNote);
    options.append(reasoningField);
    const updateReasoningControl = models => {
      const allowedEfforts = reasoningEffortsFor(models, catalog, reasoningEfforts);
      for (const option of reasoning.options) option.disabled = option.value !== "" && !allowedEfforts.includes(option.value);
      reasoningNote.hidden = reasoningField.hidden = !allowedEfforts.length && !reasoning.value;
    };
    updateReasoningControl(current.models);
    const status = feedback(node);
    const readValue = () => ({
      models: [...chain.querySelectorAll(".model-input")].map((input) => input.value.trim()),
      strategy: strategy.value, inherit_user_model: checkbox.checked,
      ...(Object.hasOwn(current, "service_tier") ? {service_tier:tier.value} : {}),
      ...(!reasoningField.hidden || Object.hasOwn(current, "reasoning_effort") ? {reasoning_effort:reasoning.value || null} : {}),
    });
    const changed = () => {
      const value = readValue();
      updateTierControl(value.models);
      updateReasoningControl(value.models);
      markDraft("process", id, value, node, status);
      if (value.service_tier === "flex" && flexOption.disabled) {
        message(status, "Несовместимая комбинация Flex и модели. Тариф сохранён в черновике; выберите Standard или совместимую модель OpenAI.", true);
      }
      if (value.reasoning_effort != null && reasoning.selectedOptions[0]?.disabled) message(status, "Reasoning override несовместим с маршрутом. Значение осталось в черновике. Уберите переопределение или выберите совместимые модели.", true);
      if (value.reasoning_effort === "none" && value.models.includes("openai-direct/gpt-6.1-sol")) message(status, "Для GPT-6.1 Sol выберите Low, Medium, High или настройку по умолчанию.", true);
    };
    modelRows(chain, matrix && !current.models.length ? [""] : current.models, changed, choices, pickerLabel);
    strategy.addEventListener("change", changed);
    checkbox.addEventListener("change", changed);
    tier.addEventListener("change", changed);
    reasoning.addEventListener("change", changed);
    node.insertBefore(element("h4", "route-title", "Порядок моделей"), status);
    node.insertBefore(chain, status);
    node.insertBefore(options, status);
    const actions = actionRow(node);
    actions.append(action("Добавить модель", "secondary", () => {
      const next = [...chain.querySelectorAll(".model-input")].map((field) => field.value);
      next.push("");
      modelRows(chain, next, changed, choices, pickerLabel);
      changed();
      chain.lastElementChild?.querySelector("input")?.focus();
    }));
    actions.append(action(pollinations ? "Проверить цепочку для базового /draw" : "Проверить маршрут", "secondary", async () => {
      if (busy) return;
      message(status, "Проверяем маршрут…");
      try {
        const result = await api(`${endpoint}/preview`, {
          section: "process", id, value: readValue(),
          expected_revision: drafts.getDraft("process", id)?.expected_revision ?? drafts.getSnapshot().revision,
        });
        const models = Array.isArray(result.models) ? result.models.join(" → ") : "—";
        const notes = Array.isArray(result.notes) ? result.notes.join(" · ") : "";
        const reasoningNote = Array.isArray(result.models) && result.models.length && result.models.every(model => model.startsWith("openai-direct/"))
          ? ` · reasoning ${result.reasoning_effort ?? "по умолчанию модели"}` : "";
        const tierSummary = pollinations ? "" : ` · тариф ${result.service_tier === "flex" ? "Flex" : "Standard"}${reasoningNote}`;
        message(status, `Маршрут: ${models}${tierSummary}${notes ? ` · ${notes}` : ""}`, !result.valid);
      } catch (error) { message(status, errorText(error), true); }
    }));
    if (!pollinations || item.source === "admin") {
      actions.append(mutationButton(pollinations ? "Сбросить общую цепочку" : matrix ? "Вернуть локальный разбор" : "Сбросить", "quiet", () => save("process", id, status, true)));
    }
    actions.append(mutationButton(pollinations ? "Сохранить общую цепочку" : "Сохранить маршрут", "save", () => save("process", id, status, false)));
    staleDraftControl(node, "process", id, {
      models: item.models || [], strategy: item.strategy || "sequential",
      inherit_user_model: !!item.inherit_user_model,
      ...(Object.hasOwn(current, "service_tier") ? {service_tier:item.service_tier || "default"} : {}),
      ...(!reasoningField.hidden || Object.hasOwn(current, "reasoning_effort") ? {reasoning_effort:item.reasoning_effort ?? null} : {}),
    }, status);
    if (drafts.getDraft("process", id)) message(status, `Черновик · исходная ревизия ${drafts.getDraft("process", id).expected_revision}`);
    return node;
  }

  function diffPreview(container, before, after) {
    container.replaceChildren();
    const left = String(before || "").split("\n");
    const right = String(after || "").split("\n");
    let start = 0, end = 0;
    const common = Math.min(left.length, right.length);
    while (start < common && left[start] === right[start]) start++;
    while (start + end < common && left.at(-1 - end) === right.at(-1 - end)) end++;
    const removed = left.slice(start, left.length - end);
    const added = right.slice(start, right.length - end);
    if (!removed.length && !added.length) container.append(element("div", "muted", "Отличий от базового шаблона нет."));
    if (removed.length) container.append(element("div", "diff-removed", removed.map(line => "− " + line).join("\n")));
    if (added.length) container.append(element("div", "diff-added", added.map(line => "+ " + line).join("\n")));
  }

  function renderPrompt(item) {
    const id = String(item.id);
    const node = card("prompt", id);
    node.append(header(item, id), meta(item));
    const sources = [...(item.evidence || []).map(location => ({ ...location, kind: "Чтение" })),
      ...(item.definitions || []).map(location => ({ ...location, kind: "Определение" }))];
    if (sources.length) {
      const evidence = element("details", "technical muted");
      evidence.append(element("summary", "", "Определение и обращения в коде"));
      sources.forEach(location => evidence.append(element("p", "", `${location.kind}: ${location.file}:${location.line} · ${location.function}`)));
      node.append(evidence);
    }
    if (Array.isArray(item.variables) && item.variables.length) {
      node.append(element("p", "muted technical", `Переменные: ${item.variables.join(", ")}`));
    }
    if (item.editable !== false && item.note) node.append(element("p", "muted", item.note));
    const input = element("textarea");
    input.value = drafts.getDraft("prompt", id)?.value ?? item.text ?? "";
    input.readOnly = item.editable === false;
    input.setAttribute("aria-label", `Текст промпта: ${item.title || id}`);
    input.spellcheck = false;
    const stats = element("small", "muted");
    const updateStats = () => { stats.textContent = `${input.value.length.toLocaleString("ru")} симв.`; };
    updateStats();
    const label = element("div", "prompt-label");
    label.append(element("strong", "", input.readOnly ? "Только чтение" : "Текст инструкции"), stats);
    node.append(label, input);
    const comparison = element("details", "baseline");
    comparison.append(element("summary", "", "Сравнить с базовым шаблоном"));
    const diff = element("div", "diff technical");
    comparison.append(diff);
    comparison.addEventListener("toggle", () => { if (comparison.open) diffPreview(diff, item.baseline, input.value); });
    node.append(comparison);
    if (item.editable === false) {
      node.append(element("p", "readonly", item.note || "Этот шаблон не используется текущими обработчиками."));
      if (item.current_prompt) {
        const link = element("a", "current-prompt-link", "Открыть действующую инструкцию");
        const url = new URL(location.href);
        url.searchParams.delete("prompt_kind");
        url.searchParams.set("prompt", item.current_prompt);
        url.hash = "prompts";
        link.href = url.href;
        link.addEventListener("click", event => {
          if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          const search = byId("prompt-search");
          byId("prompt-kind").value = "";
          byId("prompt-kind").dispatchEvent(new Event("change"));
          search.value = item.current_prompt;
          search.dispatchEvent(new Event("input", { bubbles: true }));
          const current = [...byId("prompt-list").children].find(card => card.dataset.id === item.current_prompt);
          current?.querySelector("textarea")?.focus({ preventScroll: true });
          current?.scrollIntoView({ block: "start" });
        });
        node.append(link);
      }
      return node;
    }
    const status = feedback(node);
    input.addEventListener("input", () => {
      updateStats();
      markDraft("prompt", id, input.value, node, status);
      if (comparison.open) diffPreview(diff, item.baseline, input.value);
    });
    const actions = actionRow(node);
    actions.append(mutationButton("Сбросить к базовому", "quiet", () => save("prompt", id, status, true)));
    actions.append(mutationButton("Сохранить промпт", "save", () => save("prompt", id, status, false)));
    staleDraftControl(node, "prompt", id, item.text || "", status);
    if (drafts.getDraft("prompt", id)) message(status, `Черновик · исходная ревизия ${drafts.getDraft("prompt", id).expected_revision}`);
    return node;
  }

  function renderCommands() {
    const items = Array.isArray(commandsSnapshot.commands) ? commandsSnapshot.commands : [];
    byId("command-note").textContent = commandsSnapshot.note || "Каталог зарегистрированных команд.";
    byId("command-count").textContent = commandsSnapshot.available ? items.length : "—";
    byId("command-list").replaceChildren(...items.map(item => {
      const node = card("command", String(item.id));
      node.dataset.kind = item.public ? "public" : "service";
      node.dataset.searchIdentity = [item.command, item.title,
        ...(item.text_patterns || []).map(rule => rule.pattern), ...(item.bindings || []).map(binding => binding.handler)]
        .join(" ");
      const current = drafts.getDraft("command", item.id)?.value ?? item.aliases ?? [];
      node.dataset.search = [node.dataset.searchIdentity, ...current].join(" ").toLocaleLowerCase("ru");
      node.append(header({ title: item.command || "Текстовый вход", source: item.public ? "Публичное меню" : "Вне меню" }, item.id));
      node.append(element("p", "", item.title));
      if (item.editable) {
        const field = element("label", "field", "Алиасы — по одному на строке");
        const input = element("textarea", "alias-editor");
        input.value = current.join("\n");
        input.rows = Math.max(3, Math.min(8, current.length));
        input.spellcheck = false;
        input.setAttribute("aria-label", `Алиасы команды ${item.command}`);
        input.placeholder = "/paint\n/рисуй\nнарисуй";
        field.append(input);
        node.append(field, element("p", "muted", "Slash-алиасы принимают аргументы; текстовые — целую фразу без учёта регистра. Новые текстовые входы без исходного текстового правила работают в личном чате. Пустой список отключает алиасы."));
        node.append(element("p", "muted", item.alias_note));
        const defaults = element("details", "baseline");
        defaults.append(element("summary", "", item.source === "override" ? "Настроено вручную · исходные алиасы" : "Исходные алиасы"));
        defaults.append(element("pre", "", (item.default_aliases || []).join("\n") || "Исходных алиасов нет."));
        node.append(defaults);
        const status = feedback(node);
        input.addEventListener("input", () => {
          const aliases = input.value.split(/\r?\n/).map(value => value.trim()).filter(Boolean);
          markDraft("command", item.id, aliases, node, status);
        });
        const actions = actionRow(node);
        actions.append(mutationButton("Проверить алиасы", "secondary", async () => {
          if (busy || needsRefresh) return;
          const draft = drafts.getDraft("command", item.id);
          message(status, "Проверяем алиасы…");
          try {
            const result = await api(`${endpoint}/preview`, {
              section: "command", id: item.id, value: draft?.value ?? item.aliases ?? [],
              expected_revision: draft?.expected_revision ?? drafts.getSnapshot().revision,
            });
            message(status, (result.notes || ["Алиасы проверены."]).join("\n"));
          } catch (error) { message(status, errorText(error), true); }
        }));
        actions.append(mutationButton("Вернуть исходные алиасы", "quiet", () => save("command", item.id, status, true)));
        actions.append(mutationButton("Сохранить алиасы", "save", () => save("command", item.id, status, false)));
        staleDraftControl(node, "command", item.id, item.aliases || [], status);
      } else {
        if (item.aliases?.length) node.append(element("p", "control-note", `Алиасы и примеры ввода: ${item.aliases.join(" · ")}`));
        if (item.alias_note) node.append(element("p", "readonly", item.alias_note));
      }
      if (item.availability === "private_chat") node.append(element("p", "muted", "Команда публичного меню предназначена для личного чата."));
      if (item.availability === "when_configured") node.append(element("p", "muted", "Для работы требуется настройка соответствующей функции."));
      if (item.text_patterns?.length) {
        const rules = element("details", "technical muted");
        rules.append(element("summary", "", `Исходные текстовые правила: ${item.text_patterns.length}`));
        item.text_patterns.forEach(rule => {
          rules.append(element("p", "", rule.pattern));
          if (rule.flags & 2) rules.append(element("p", "muted", "Без учёта регистра"));
        });
        node.append(rules);
      }
      const bindings = element("details", "technical muted");
      bindings.append(element("summary", "", "Обработчики и условия"));
      (item.bindings || []).forEach(binding => {
        bindings.append(element("p", "", `${binding.file}${binding.line ? `:${binding.line}` : ""} · ${binding.handler}`));
        bindings.append(element("p", "", binding.context));
        if (binding.filters) bindings.append(element("p", "", binding.filters));
      });
      node.append(bindings);
      return node;
    }));
    filterCommands();
  }

  function renderCatalog(item) {
    const id = String(item.provider);
    const node = card("catalog", id);
    node.append(header({ title: id, source: item.source }, id));
    if (id === "openai") {
      const supported = element("details", "baseline");
      supported.append(element("summary", "", "Поддерживаемые OpenAI model ID"));
      (item.supported_models || []).forEach(model => supported.append(element("p", "technical", model)));
      supported.append(element("p", "muted", "Добавьте нужный ID кнопкой ниже. Назначение модели: «Маршруты моделей» → «Диалог» или «Ответ с поиском». Каталог не меняет назначенные маршруты; новые неподдерживаемые API ID требуют обновления интеграции."));
      node.append(supported);
    }
    const status = feedback(node);
    const chain = element("div", "model-chain");
    const current = drafts.getDraft("catalog", id)?.value ?? item.models ?? [];
    const changed = () => markDraft("catalog", id,
      [...chain.querySelectorAll(".model-input")].map((input) => input.value.trim()), node, status);
    modelRows(chain, Array.isArray(current) ? current : [], changed);
    node.insertBefore(chain, status);
    const actions = actionRow(node);
    actions.append(action("Добавить ID модели", "secondary", () => {
      const next = [...chain.querySelectorAll(".model-input")].map((input) => input.value);
      next.push("");
      modelRows(chain, next, changed);
      changed();
      chain.lastElementChild?.querySelector("input")?.focus();
    }));
    actions.append(mutationButton("Сбросить", "quiet", () => save("catalog", id, status, true)));
    actions.append(mutationButton("Сохранить каталог", "save", () => save("catalog", id, status, false)));
    staleDraftControl(node, "catalog", id, item.models || [], status);
    if (drafts.getDraft("catalog", id)) message(status, `Черновик · исходная ревизия ${drafts.getDraft("catalog", id).expected_revision}`);
    return node;
  }

  function renderAudio(item) {
    const id = String(item.id);
    const node = card("audio", id);
    node.append(header(item, id), meta(item));
    if (item.note) node.append(element("p", "control-note", item.note));
    const current = drafts.getDraft("audio", id)?.value ?? item.value;
    const parameters = element("div", "audio-parameters");
    const fields = {};
    function field(label, name, type, value, attributes = {}) {
      const wrapper = element("label", type === "checkbox" ? "check" : "field", label);
      const input = element("input");
      input.type = type;
      if (type === "checkbox") input.checked = !!value;
      else input.value = value;
      Object.assign(input, attributes);
      wrapper.append(input);
      parameters.append(wrapper);
      fields[name] = input;
      return input;
    }
    if (id === "gemini") {
      field("Температура", "temperature", "number", current.temperature, { min: "0", max: "2", step: "0.05", required: true });
      field("Максимум выходных токенов", "max_output_tokens", "number", current.max_output_tokens,
        { min: "1024", max: "16384", step: "1", required: true });
      node.append(element("p", "muted", "Приоритет стиля: личная настройка пользователя, настройка голоса, общая температура. Gemini 3.8 использует уровень для инструкции о манере речи; temperature в API не передаётся. Для старых моделей температура API не ниже 0.5. Промпт голоса дополняет общие инструкции синтеза."));
    } else {
      const settings = current.voice_settings;
      field("Стабильность", "stability", "number", settings.stability, { min: "0", max: "1", step: "0.01", required: true });
      field("Сходство с голосом", "similarity_boost", "number", settings.similarity_boost, { min: "0", max: "1", step: "0.01", required: true });
      field("Выразительность", "style", "number", settings.style, { min: "0", max: "1", step: "0.01", required: true });
      field("Усиление сходства с диктором", "use_speaker_boost", "checkbox", settings.use_speaker_boost);
      const label = element("label", "field", "Нормализация текста");
      const select = element("select");
      select.setAttribute("aria-label", "Нормализация текста");
      [["auto", "Автоматически"], ["on", "Включена"], ["off", "Выключена"]].forEach(([value, text]) => {
        const option = element("option", "", text);
        option.value = value;
        select.append(option);
      });
      select.value = current.apply_text_normalization;
      label.append(select);
      parameters.append(label);
      fields.apply_text_normalization = select;
      node.append(element("p", "muted", "Eleven v4 использует стабильность и сходство с голосом. Для v3 выбирается ближайший из трёх уровней стабильности. Выразительность и усиление сходства доступны для Multilingual v2."));
    }
    node.append(parameters, element("h4", "voice-heading", "Каталог голосов — порядок выбора сверху вниз"));
    const voices = element("div", "voice-catalog");
    node.append(voices);
    const status = feedback(node);
    const readValue = () => {
      let defaultVoice = "";
      const catalog = [...voices.children].map(row => {
        const voice = {
          id: row.querySelector(".voice-id").value.trim(),
          name: row.querySelector(".voice-name").value.trim(),
        };
        if (id === "gemini") {
          voice.prompt = row.querySelector(".voice-prompt").value;
          const temperature = row.querySelector(".voice-temperature");
          if (temperature.value !== "") voice.temperature = temperature.valueAsNumber;
        }
        if (row.querySelector(".voice-default").checked) defaultVoice = voice.id;
        return voice;
      });
      const value = { default_voice: defaultVoice, voices: catalog };
      if (id === "gemini") {
        value.temperature = fields.temperature.valueAsNumber;
        value.max_output_tokens = fields.max_output_tokens.valueAsNumber;
      } else {
        value.voice_settings = {
          stability: fields.stability.valueAsNumber, similarity_boost: fields.similarity_boost.valueAsNumber,
          style: fields.style.valueAsNumber, use_speaker_boost: fields.use_speaker_boost.checked,
        };
        value.apply_text_normalization = fields.apply_text_normalization.value;
      }
      return value;
    };
    const changed = () => markDraft("audio", id, readValue(), node, status);
    function renderVoices(config) {
      voices.replaceChildren();
      config.voices.forEach((voice, index) => {
        const row = element("fieldset", "voice-row");
        row.append(element("legend", "", `Голос ${index + 1}`));
        const textFields = element("div", "voice-fields");
        [["ID голоса", "id"], ["Название голоса", "name"],
          ...(id === "gemini" ? [["Промпт голоса", "prompt"]] : [])].forEach(([label, name]) => {
          const wrapper = element("label", "field", label);
          const input = element(name === "prompt" ? "textarea" : "input", `voice-${name}`);
          if (name !== "prompt") { input.type = "text"; input.required = true; }
          input.value = voice[name] || "";
          input.addEventListener("input", changed);
          wrapper.append(input);
          textFields.append(wrapper);
        });
        if (id === "gemini") {
          const wrapper = element("label", "field", "Стиль / legacy temperature");
          const input = element("input", "voice-temperature");
          Object.assign(input, { type: "number", min: "0", max: "2", step: "0.05",
            placeholder: "Общая настройка TTS", value: voice.temperature ?? "" });
          input.addEventListener("input", changed);
          wrapper.append(input);
          textFields.append(wrapper);
        }
        row.append(textFields);
        const defaultLabel = element("label", "check");
        const defaultInput = element("input", "voice-default");
        defaultInput.type = "radio";
        defaultInput.name = `tts-default-${id}`;
        defaultInput.checked = voice.id === config.default_voice;
        defaultInput.addEventListener("change", changed);
        defaultLabel.append(defaultInput, element("span", "", "Голос по умолчанию"));
        const commands = element("div", "voice-actions");
        commands.append(defaultLabel);
        [["↑", "Выше", -1], ["↓", "Ниже", 1], ["×", "Удалить голос", 0]].forEach(([glyph, label, delta]) => {
          const button = action(glyph, "icon", () => {
            const next = readValue();
            if (delta === 0) {
              const removed = next.voices.splice(index, 1)[0];
              if (removed.id === next.default_voice) next.default_voice = next.voices[0]?.id || "";
            } else [next.voices[index], next.voices[index + delta]] = [next.voices[index + delta], next.voices[index]];
            renderVoices(next);
            changed();
            const nextIndex = delta === 0 ? Math.min(index, next.voices.length - 1) : index + delta;
            voices.children[nextIndex]?.querySelector("input")?.focus({ preventScroll: true });
          });
          button.setAttribute("aria-label", `${label}: ${voice.name || `голос ${index + 1}`}`);
          button.disabled = delta === -1 ? index === 0 : delta === 1 ? index === config.voices.length - 1 : config.voices.length === 1;
          commands.append(button);
        });
        row.append(commands);
        voices.append(row);
      });
    }
    renderVoices(current);
    Object.values(fields).forEach(input => input.addEventListener(input.type === "number" ? "input" : "change", changed));
    const baseline = element("details", "baseline");
    baseline.append(element("summary", "", "Посмотреть базовые голоса и параметры"),
      element("pre", "", JSON.stringify(item.baseline, null, 2)));
    node.append(baseline);
    const actions = actionRow(node);
    actions.append(action("Добавить голос", "secondary", () => {
      const next = readValue();
      if (next.voices.length >= 100) { message(status, "В каталоге допускается не более 100 голосов.", true); return; }
      next.voices.push(id === "gemini" ? { id: "", name: "", prompt: "" } : { id: "", name: "" });
      renderVoices(next);
      changed();
      voices.lastElementChild?.querySelector("input")?.focus({ preventScroll: true });
    }));
    actions.append(mutationButton("Сбросить к базовому", "quiet", () => save("audio", id, status, true)));
    actions.append(mutationButton("Сохранить голоса и TTS", "save", () => {
      if ([...node.querySelectorAll("input, select, textarea")].every(input => input.reportValidity())) {
        return save("audio", id, status, false);
      }
    }));
    staleDraftControl(node, "audio", id, item.value, status);
    if (drafts.getDraft("audio", id)) message(status, `Черновик · исходная ревизия ${drafts.getDraft("audio", id).expected_revision}`);
    return node;
  }

  function renderLimit(item) {
    const id = String(item.model);
    const node = card("limit", id);
    node.append(header({ title: id, source: item.source }, id));
    if (item.note) node.append(element("p", "control-note", item.note));
    for (const [section, label, value, source] of [
      ["limit", "RPD · запросов на ключ в сутки", item.limit, item.source],
      ["rpm", "RPM · запросов на ключ за 60 секунд", item.rpm_limit, item.rpm_source],
    ]) {
      if (section === "limit" && item.rpd_supported === false) continue;
      const group = element("div", "limit-setting");
      const field = element("label", "field", label);
      const input = element("input");
      input.type = "number";
      input.min = "1";
      input.max = "1000000";
      input.step = "1";
      input.placeholder = "Без локального предела";
      const draft = drafts.getDraft(section, id);
      input.value = draft ? (draft.value ?? "") : (value ?? "");
      field.append(input);
      group.append(field, element("p", "control-note", `Источник: ${source || "default"}`));
      const status = feedback(group);
      input.addEventListener("input", () => {
        markDraft(section, id, input.value === "" ? null : Number(input.value), group, status);
      });
      const actions = actionRow(group);
      const unit = section === "rpm" ? "RPM" : "RPD";
      actions.append(mutationButton(`Сбросить ${unit}`, "quiet", () => save(section, id, status, true)));
      actions.append(mutationButton(`Сохранить ${unit}`, "save", () => save(section, id, status, false)));
      staleDraftControl(group, section, id, value ?? null, status);
      if (draft) message(status, `Черновик · исходная ревизия ${draft.expected_revision}`);
      node.append(group);
    }
    return node;
  }

  async function loadPollinationsCatalog() {
    const button = byId("pollinations-catalog-refresh");
    if (button.disabled) return;
    const status = byId("pollinations-catalog-status");
    button.disabled = true;
    message(status, "Загружаем каталог Pollinations…");
    try {
      const data = await api(`${endpoint}/pollinations-image-models`);
      if (!Array.isArray(data.models) || !data.models.length) throw new Error("Пустой каталог");
      pollinationsModels.splice(0, pollinationsModels.length, ...data.models);
      pollinationsCatalogLoaded = true;
      message(status, "Каталог загружен. Доступ к моделям зависит от ключа и бюджета Pollen.");
    } catch (_) {
      pollinationsModels.length = 0;
      message(status, "Каталог Pollinations недоступен. Сохранённые ID показаны в форме, лимит и тайм-аут можно изменить.", true);
    } finally {
      button.disabled = false;
      if (drafts.getSnapshot()?.pollinations_images) {
        if (active === "images") render();
        else rendered.delete("images");
      }
    }
  }

  function imageModelDisclosure(label, context, panel) {
    const button = action(label, "quiet image-model-disclosure", () => applyExpanded(panel.hidden));
    const applyExpanded = expanded => {
      panel.hidden = !expanded;
      button.setAttribute("aria-expanded", String(expanded));
    };
    button.id = `${panel.id}-toggle`;
    button.setAttribute("aria-controls", panel.id);
    button.setAttribute("aria-label", `${label} · ${context}`);
    applyExpanded(byId(panel.id)?.hidden === false);
    return button;
  }

  function renderPollinationsImages(settings, route) {
    const holder = byId("image-list");
    if (!settings) {
      holder.replaceChildren(element("p", "readonly", "Настройки Pollinations недоступны в полученной конфигурации."));
      return;
    }
    const section = "image", id = "pollinations";
    const {baseline, effective, overrides, draw_model_plan: drawPlan, inline_model_plans: effectivePlans,
      legacy_models: legacyModels, legacy_inherit_user_model: usePresetFirst, quota_scope: quotaScope} = settings;
    const draft = drafts.getDraft(section, id);
    let value = draft?.value ?? overrides;
    const node = card(section, id);
    const draw = element("section", "image-form-section");
    const inline = element("section", "image-form-section");
    const limits = element("section", "image-form-section");
    draw.dataset.imageGroup = "/draw";
    inline.dataset.imageGroup = "Telegram inline";
    limits.dataset.imageGroup = "Лимиты Pollinations";
    const menu = element("div", "image-model-details");
    menu.id = "pollinations-draw-menu";
    const inlineHeading = element("div", "image-inline-heading");
    const limitFields = element("div", "image-limit-fields");
    draw.append(element("h4", "image-form-title image-draw-title", "Команда /draw"));
    inlineHeading.append(element("h4", "image-form-title image-inline-title", "Режимы Telegram inline"));
    inline.append(inlineHeading);
    limits.append(element("h4", "image-form-title", "Тайм-аут и лимит Pollinations"), limitFields);
    const numericFields = [];
    node.append(draw, inline, limits);
    const status = feedback(node);
    const change = (key, next) => {
      value = {...value};
      if (next === undefined) delete value[key];
      else value[key] = next;
      markDraft(section, id, value, node, status);
    };
    const manualSelection = element("input");
    manualSelection.type = "checkbox";
    manualSelection.checked = value.inline_manual_selection ?? baseline.inline_manual_selection ?? true;
    const manualField = element("label", "check");
    manualField.append(manualSelection, element("span", "", "Показывать ручные режимы в Telegram inline"));
    const manualHelp = element("p", "control-note", (effective.inline_manual_selection ?? true)
      ? "Сейчас после автовыбора показываются пять ручных режимов."
      : "Сейчас в выдаче остаётся только автовыбор.");
    manualHelp.id = "pollinations-inline-manual-current";
    manualSelection.setAttribute("aria-describedby", manualHelp.id);
    manualSelection.addEventListener("change", () => change("inline_manual_selection", manualSelection.checked));
    const manual = element("div", "image-inline-manual");
    manual.append(manualField, manualHelp);
    inlineHeading.append(manual);
    const choices = new Map(pollinationsModels.map(model => [String(model.id), model]));
    const labels = {
      draw_default:"Модель /draw по умолчанию", img_turbo:"Быстрый эскиз", img_smart:"Детальная сцена",
      img_art:"Иллюстрация", img_meme:"Мем с текстом", img_edit:"Правка словами",
    };
    for (const [key, label] of Object.entries(labels)) {
      const isDraw = key === "draw_default";
      const accessibleLabel = isDraw ? label : `Inline · ${label}`;
      const field = element("label", "image-model-label", isDraw ? "По умолчанию" : label);
      const select = element("select", "image-model-field");
      select.id = `pollinations-${key}-model`;
      field.htmlFor = select.id;
      select.setAttribute("aria-label", accessibleLabel);
      const usesChain = legacyModels.length > 0;
      const inheritedModel = usesChain && !usePresetFirst ? legacyModels[0] : baseline[key];
      const inherited = element("option", "", `Наследовать · ${inheritedModel}`);
      inherited.value = "";
      select.append(inherited);
      const plan = Array.isArray(value[key]) ? value[key] : value[key] ? [value[key]] : [];
      const selected = plan[0];
      const addSavedOption = model => {
        if (!model || [...select.options].some(option => option.value === model)) return;
        const saved = element("option", "", `${model} · сохранённый ID`);
        saved.value = model;
        select.append(saved);
      };
      for (const [modelId, model] of choices) {
        const title = model.title && model.title !== modelId ? `${model.title} · ` : "";
        const option = element("option", "", `${title}${modelId}${model.paid_only ? " · платная" : ""}`);
        option.value = modelId;
        select.append(option);
      }
      addSavedOption(selected);
      select.value = selected ?? "";
      const source = Object.hasOwn(overrides, key) ? "отдельное назначение"
        : usesChain ? (usePresetFirst ? "базовая модель с общей резервной цепочкой" : "общая цепочка") : "базовая модель";
      const liveReserves = (isDraw ? drawPlan : effectivePlans?.[key])?.slice(1) ?? [];
      const note = element("p", "muted image-current-model");
      note.append("Действует ", element("code", "", effective[key]), ` · ${source}.`);
      note.id = `pollinations-${key}-current`;
      select.setAttribute("aria-describedby", note.id);
      const group = element("div", "image-model-row");
      const details = isDraw ? menu : element("div", "image-model-details");
      if (!isDraw) details.id = `pollinations-${key}-editor`;
      details.append(note);
      if (liveReserves.length) {
        const reserves = element("p", "muted image-live-reserves", `Резервы: ${liveReserves.join(" → ")}.`);
        details.append(reserves);
      }
      const pendingModel = element("p", "muted image-model-pending");
      pendingModel.id = `pollinations-${key}-pending`;
      const pending = element("small", "image-draft-mark", "Черновик");
      field.append(pending);
      details.append(pendingModel);
      const showPending = () => {
        pending.hidden = JSON.stringify(value[key]) === JSON.stringify(overrides[key]);
        pendingModel.hidden = pending.hidden;
        select.setAttribute("aria-describedby", pending.hidden ? note.id : `${note.id} ${pendingModel.id}`);
        const model = select.value || inheritedModel;
        select.title = model;
        pendingModel.replaceChildren("Модель в черновике ", element("code", "", model));
      };
      const setModel = next => {
        change(key, next);
        showPending();
      };
      showPending();
      const detailsLabel = isDraw ? `Маршрут и меню · ${effective.draw_models.length}` : `Резервы · ${liveReserves.length}`;
      group.append(field, select, imageModelDisclosure(detailsLabel, accessibleLabel, details), details);
      if (isDraw) {
        select.addEventListener("change", () => setModel(select.value || undefined));
        draw.append(group);
      } else {
        details.append(element("p", "muted image-chain-help", "Повтор ID создаёт ещё одну попытку. «Наследовать» сбрасывает цепочку этого режима."));
        const reserveRows = element("div", "model-chain");
        const readReserves = () => [...reserveRows.querySelectorAll(".model-input")].map(input => input.value.trim());
        const savePlan = () => {
          const reserves = readReserves();
          const primary = select.value || inheritedModel;
          addSavedOption(primary);
          select.value = primary;
          setModel(reserves.length ? [primary, ...reserves] : primary);
        };
        const showReserves = models => modelRows(reserveRows, models, savePlan, [...choices.keys()], `Pollinations ${accessibleLabel}`);
        showReserves(plan.slice(1));
        details.append(reserveRows);
        actionRow(details).append(action("Добавить резерв", "secondary", () => {
          const reserves = readReserves();
          if (reserves.length >= 11) { message(status, "В цепочке помещается до 12 попыток вместе с первой.", true); return; }
          showReserves([...reserves, select.value || inheritedModel]);
          savePlan();
          reserveRows.lastElementChild?.querySelector("input")?.focus();
        }));
        select.addEventListener("change", () => {
          if (select.value) savePlan();
          else {
            showReserves([]);
            setModel(undefined);
          }
        });
        inline.append(group);
      }
    }
    for (const [key, label, min, max, explanation] of [
      ["timeout_seconds", "Общий тайм-аут генерации, с", 1, 300, `На всю цепочку. Пустое поле использует базовый тайм-аут ${baseline.timeout_seconds} с.`],
      ["requests_per_hour", "Попыток за календарный час UTC", 0, 10000, "Пустое поле снимает локальный предел. 0 приостанавливает запросы изображений Pollinations."],
    ]) {
      const field = element("label", "field", label);
      const input = element("input");
      input.type = "number";
      input.min = String(min);
      input.max = String(max);
      input.step = "1";
      input.value = Number.isNaN(value[key]) ? "" : (value[key] ?? "");
      input.placeholder = key === "timeout_seconds" ? String(baseline[key]) : "Без локального предела";
      const actual = key === "timeout_seconds" ? `Действует ${effective[key]} с.`
        : effective[key] == null ? "Локальный предел не задан." : `Действует предел ${effective[key]} попыток.`;
      const note = element("p", "muted", `${actual} ${explanation}`);
      note.id = `pollinations-${key}-help`;
      input.setAttribute("aria-describedby", note.id);
      input.addEventListener("input", () => change(key, input.validity.badInput ? NaN :
        input.value === "" ? (key === "timeout_seconds" ? undefined : null) : input.valueAsNumber));
      numericFields.push(input);
      field.append(input);
      const group = element("div");
      group.append(field, note);
      limitFields.append(group);
    }
    const quotaScopeText = quotaScope === "process" ? "Счётчик ведётся отдельно на каждом экземпляре."
      : "Redis делит счётчик между экземплярами.";
    const quotaNote = element("p", "control-note", `Лимит учитывает и неудачные отправки Pollinations из /draw, inline и Daily Croc, включая ручные. ${quotaScopeText} Бюджет Pollen действует отдельно.`);
    menu.append(element("p", "muted image-chain-help", "Порядок строк задаёт порядок моделей в меню /draw. Для модели по умолчанию есть отдельная кнопка."));
    const knownIds = new Set(pollinationsModels.flatMap(model => [model.id, ...(model.aliases || [])]));
    const unavailable = choices.size ? effective.draw_models.filter(model => !knownIds.has(model)) : [];
    if (unavailable.length) {
      draw.append(element("p", "image-catalog-warning", `Моделей вне каталога · ${unavailable.length}`));
      menu.append(element("p", "image-catalog-warning", `В каталоге отсутствуют ID: ${unavailable.join(", ")}. Их можно оставить в списке при изменении настроек.`));
    }
    const chain = element("div", "model-chain");
    const readRows = () => [...chain.querySelectorAll(".model-input")].map(input => input.value.trim());
    const markRows = () => change("draw_models", readRows());
    const showRows = models => modelRows(chain, models, markRows, [...choices.keys()], "Pollinations");
    showRows(value.draw_models ?? baseline.draw_models);
    menu.append(chain);
    const menuActions = actionRow(menu);
    menuActions.append(action("Добавить модель в /draw", "secondary", () => {
      const models = readRows();
      if (models.length >= 12) { message(status, "В меню /draw помещается до 12 моделей Pollinations.", true); return; }
      showRows([...models, ""]);
      markRows();
      chain.lastElementChild?.querySelector("input")?.focus();
    }));
    menuActions.append(action("Вернуть базовый список /draw", "quiet", () => {
      showRows(baseline.draw_models);
      change("draw_models", undefined);
    }));
    limits.append(quotaNote);
    node.insertBefore(element("p", "image-apply-note muted", "Настройки действуют для новых операций. Другие экземпляры получают их в течение 5 секунд."), status);
    const actions = actionRow(node);
    actions.append(mutationButton("Сбросить настройки Pollinations", "quiet", () => save(section, id, status, true)));
    actions.append(mutationButton("Сохранить настройки Pollinations", "save", () => {
      if (!numericFields.every(input => input.reportValidity())) return;
      if (Object.values(value).some(Number.isNaN)) {
        message(status, "Введите целые числа для тайм-аута и лимита.", true);
        return;
      }
      const models = value.draw_models;
      if (models && (!models.length || models.some(model => !model) || new Set(models).size !== models.length)) {
        if (menu.hidden) byId(`${menu.id}-toggle`).click();
        message(status, "Добавьте от 1 до 12 разных ID моделей в меню /draw.", true);
        return;
      }
      for (const [key, label] of Object.entries(labels)) {
        const plan = value[key];
        if (key !== "draw_default" && Array.isArray(plan) && (!plan.length || plan.length > 12 || plan.some(model => !model))) {
          message(status, `${label}: укажите от 1 до 12 непустых ID.`, true);
          return;
        }
      }
      return save(section, id, status, false);
    }));
    staleDraftControl(node, section, id, overrides, status);
    if (draft) message(status, `Черновик · исходная ревизия ${draft.expected_revision}`);
    holder.replaceChildren(node);
    if (route) {
      const chainEditor = renderProcess({...route, title:"Общая цепочка Pollinations"});
      chainEditor.dataset.imageGroup = "Общая цепочка";
      holder.append(chainEditor);
    }
  }

  function addCustom(section, holder, snapshotItems, idField, renderItem) {
    const form = element("div", "add-custom");
    const input = element("input");
    input.type = "text";
    input.placeholder = "gemini-…";
    input.setAttribute("aria-label", input.placeholder);
    const status = element("span", "feedback");
    const add = () => {
      const id = input.value.trim();
      if (!id) { message(status, "Введите ID.", true); return; }
      if (!id.startsWith("gemini-") || /\s/.test(id)) {
        message(status, "Лимит поддерживает только Gemini model ID без пробелов.", true); return;
      }
      if (snapshotItems.some((item) => String(item[idField]) === id) || drafts.getDraft(section, id)) {
        message(status, "Такой ID уже показан ниже.", true); return;
      }
      drafts.setDraft(section, id, null);
      holder.append(renderItem({ model: id, limit: null, source: "Новый" }));
      input.value = "";
      message(status, "Новая карточка добавлена. Укажите значение и сохраните.");
    };
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); add(); } });
    form.append(input, action("Добавить", "secondary", add), status);
    return form;
  }

  function renderHistory(items) {
    const holder = byId("history-list");
    holder.replaceChildren();
    if (!items.length) { holder.append(element("p", "muted", "История пока пуста.")); return; }
    items.forEach((entry) => {
      const row = element("div", "history-row");
      const details = element("div");
      details.append(element("strong", "technical", `Ревизия ${entry.revision}`));
      const date = new Date(entry.created_at);
      details.append(element("p", "", `${entry.changed_key || "Изменение"} · ${entry.actor || "Администратор"} · ${Number.isNaN(date.getTime()) ? entry.created_at : date.toLocaleString("ru-RU")}`));
      const status = element("span", "feedback");
      row.append(details, status);
      if (entry.revision !== drafts.getSnapshot().revision) {
        row.append(mutationButton("Восстановить", "secondary", async () => {
          if (busy || needsRefresh) return;
          const data = drafts.getSnapshot();
          const scope = `маршруты моделей (${data.processes.length}), промпты (${data.prompts.length}), голоса и TTS, алиасы команд, каталоги, лимиты и настройки Pollinations`;
          if (!window.confirm(`Восстановить ревизию ${entry.revision} всей конфигурации?\nБудут заменены ${scope}. Это создаст новую ревизию и повлияет на новые запросы. Черновики останутся на странице для сравнения.`)) return;
          setBusy(true);
          message(status, "Восстанавливаем…");
          try {
            const result = await api(`${endpoint}/restore`, {
              revision: entry.revision, expected_revision: drafts.getSnapshot().revision,
            });
            minimumRevision = Math.max(minimumRevision, result.revision);
            needsRefresh = true;
            const refreshed = await load();
            if (refreshed.ok) {
              notice(`Восстановлена ревизия ${entry.revision} · новая ревизия ${result.revision}. Черновики остались на странице.`);
            } else if (!refreshed.superseded) {
              notice(`Ревизия ${entry.revision} восстановлена на сервере · новая ревизия ${result.revision}, но обновить данные не удалось. Нажмите «Обновить данные» перед следующими изменениями. Черновики остались на странице.`, true);
            }
          } catch (error) {
            if(error.status===409 || error.status===401 || error.status===403 || error.outcomeUnknown) needsRefresh=true;
            message(status,errorText(error),true);
            if(error.outcomeUnknown) {
              notice('Результат восстановления пока неизвестен. Читаем текущую ревизию перед повтором.',true);
              try {
                const observed=await api(endpoint);
                notice(`Результат восстановления пока неизвестен. Сейчас на сервере ревизия ${observed.revision}; она не доказывает применение выбранной исторической версии. Обновите данные и сравните конфигурацию перед новой записью.`,true);
              } catch(_) {notice('Результат восстановления пока неизвестен. Прочитать серверную ревизию не удалось; обновите данные перед новой записью.',true);}
            }
          }
          finally { setBusy(false); }
        }));
      }
      holder.append(row);
    });
  }

  function renderLiveRoutes(data, processes) {
    const holder = byId("live-route-profile");
    if (!holder) return;
    holder.replaceChildren();
    const profile = data.live_routes;
    if (!profile) { holder.hidden = true; return; }
    holder.hidden = false;
    const labels = {baseline:"Исходные маршруты",gemini:"Gemini",openai:"OpenAI напрямую"};
    holder.append(element("h3", "", "Провайдер быстрых ответов"),
      element("p", "", `Выбранный профиль: ${labels[profile.provider] || profile.provider}. Отдельные маршруты можно изменить ниже.`),
      element("p", "muted", "Диалог, inline, поиск, документы, изображения, роли, игры и синхронная подготовка ответа переключаются вместе. Ежедневная подготовка, исследование, фоновая память, генерация медиа, распознавание и озвучивание сохраняют свои маршруты."));
    const readiness = element("p", "muted");
    readiness.textContent = ["openai", "gemini"].map(provider => `${labels[provider]}: ${profile.readiness?.[provider]?.configured ? "ключи настроены" : "ключи не настроены"}`).join(" · ");
    holder.append(readiness, element("p", "muted", profile.note));
    const details = element("details", "baseline");
    details.append(element("summary", "", `Текущие модели · ${profile.process_ids.length} процессов`));
    for (const item of processes.filter(item => profile.process_ids.includes(item.id))) {
      details.append(element("p", "technical", `${item.title || item.id}: ${(item.models || []).join(" → ") || "—"} · ${item.service_tier === "flex" ? "Flex" : "Standard"}`));
    }
    holder.append(details);
    const defaults = element("details", "baseline");
    defaults.append(element("summary", "", "Модели нового профиля OpenAI"));
    for (const model of [...new Set(Object.values(profile.openai_defaults || {}))]) defaults.append(element("p", "technical", model));
    defaults.append(element("p", "muted", "Повторное включение восстанавливает сохранённые правки этого профиля. Переключение создаёт одну общую ревизию; исходные маршруты сохраняются для возврата."));
    defaults.append(element("p", "muted", "Новый профиль: Диалог и Ответ с поиском — Luna / Flex; остальные процессы OpenAI — Standard. Действующий сохранённый профиль не перезаписывается новыми значениями автоматически."));
    holder.append(defaults);
    const actions = element("div", "actions");
    for (const provider of ["openai", "gemini", "baseline"]) {
      if (provider === "baseline" && !profile.can_restore_baseline) continue;
      const button = mutationButton(provider === "baseline" ? "Вернуть исходные маршруты" : `Включить ${labels[provider]}`, "secondary", async () => {
        if (busy || needsRefresh) return;
        if (!window.confirm(`Включить профиль «${labels[provider]}» для ${profile.process_ids.length} процессов со следующего запроса?\nТекущие маршруты сохранятся для возврата. ${drafts.count() ? "Несохранённые черновики останутся на странице и потребуют сравнения." : ""}`)) return;
        setBusy(true);
        try {
          const result = await api(`${endpoint}/live-provider`, {provider, expected_revision:data.revision});
          minimumRevision = Math.max(minimumRevision, result.revision);
          needsRefresh = true;
          const refreshed = await load();
          notice(refreshed.ok ? `Профиль «${labels[provider]}» сохранён · ревизия ${result.revision}.` : `Профиль сохранён · ревизия ${result.revision}. Обновите данные для просмотра маршрутов.`, !refreshed.ok);
        } catch (error) {
          needsRefresh = true;
          if (error.outcomeUnknown) await load();
          notice(error.outcomeUnknown ? "Результат переключения пока неизвестен. Сравните выбранный профиль и маршруты после обновления; автоматического повтора нет." : errorText(error), true);
        } finally { setBusy(false); }
      });
      if (provider === profile.provider) { button.disabled = true; button.removeAttribute("data-mutation"); }
      actions.append(button);
    }
    holder.append(actions);
  }

  function renderLiveModel(node, item, draft) {
    const readiness = drafts.getSnapshot().base_provider?.live_audio;
    const vertex = item.id === "live.vertex";
    const states = {
      disabled:"Подключение Vertex выключено.", configuration_missing:"Параметры подключения не настроены.",
      configured:"Параметры подключения заданы.", client_ready:"Клиент Vertex создан.",
      client_unavailable:"Клиент Vertex не удалось создать.",
    };
    if (readiness) {
      const state = readiness.enabled ? states[vertex ? readiness.vertex : readiness.standard] : "Голосовые сеансы отключены.";
      node.append(element("p", "control-note", state));
    }
    if (item.legacy_inherit_ignored) node.append(element("p", "muted", "Действует сохранённая модель. При следующем сохранении прежний флаг наследования будет снят."));
    const value = draft?.value?.models?.[0] ?? item.models?.[0] ?? "";
    const field = element("label", "field", "Модель аудиосеанса");
    const input = element("input", "model-input");
    input.value = value;
    input.maxLength = 200;
    const options = element("datalist");
    options.id = `model-options-${item.id}`;
    input.setAttribute("list", options.id);
    for (const model of new Set([...(item.model_options || []), value].filter(Boolean))) {
      const option = element("option");
      option.value = model;
      options.append(option);
    }
    field.append(input);
    node.append(field, options);
    const status = feedback(node);
    input.addEventListener("input", () => markDraft("process", item.id, {
      models:[input.value.trim()], strategy:"sequential", inherit_user_model:false,
    }, node, status));
    actionRow(node).append(
      mutationButton("Сбросить", "quiet", () => save("process", item.id, status, true)),
      mutationButton("Сохранить модель аудиосеанса", "save", () => save("process", item.id, status, false)),
    );
    staleDraftControl(node, "process", item.id, {models:item.models}, status);
    if (draft) message(status, `Черновик · исходная ревизия ${draft.expected_revision}`);
    return node;
  }

  function renderBaseProvider(item) {
    const holder = byId("base-provider");
    if (!item) { holder.replaceChildren(); return; }
    const id = "base", section = "provider";
    const labels = {gemini:"Gemini", opencode:"Opencode Go", openrouter:"OpenRouter", freetheai:"FreeTheAI",
      openai:"OpenAI напрямую", elevenlabs:"ElevenLabs", pollinations:"Pollinations", jina:"Jina",
      weather:"WeatherAPI", exchange:"ExchangeRate-API"};
    const sources = {admin:"управление ботом", legacy:"прежняя настройка /set_provider", env:"окружение",
      db:"хранилище ключей", missing:"ключ отсутствует"};
    const node = card(section, id);
    node.append(element("h3", "", "Базовый провайдер"));
    node.append(element("p", "control-note", `Выбран ${labels[item.provider]} · источник: ${sources[item.source]}.`));
    node.append(element("p", "muted", "Базовый провайдер задаёт модель диалога с исходной моделью Gemini и быстрый поиск, когда процесс наследует базовый маршрут. Профили OpenAI и Gemini применяют свои маршруты."));
    const chat = item.active_for_chat ? item.effective_chat : "действует назначение процесса";
    const search = item.active_for_search ? item.providers[item.provider].search.join(" → ") : "действует назначение процесса";
    node.append(element("p", "technical", `Диалог · ${chat}`), element("p", "technical", `Быстрый поиск · ${search}`));
    const draft = drafts.getDraft(section, id);
    const field = element("label", "field", "Провайдер базового маршрута");
    const select = element("select");
    for (const provider of Object.keys(item.providers)) {
      const option = element("option", "", labels[provider]);
      option.value = provider;
      select.append(option);
    }
    select.value = draft?.value ?? item.provider;
    field.append(select);
    node.append(field);
    const details = element("details", "baseline");
    details.append(element("summary", "", "Ключи и источники подключения"));
    for (const [provider, state] of Object.entries(item.readiness || {})) {
      details.append(element("p", "muted", `${labels[provider]} · ${sources[state.source]} · ${state.configured ? "конфигурация ключей есть" : "ключи недоступны локально"}`));
    }
    details.append(element("p", "muted", "Доступ к моделям и остаток квоты провайдеров проверяются при вызове."));
    node.append(details);
    const status = feedback(node);
    select.addEventListener("change", () => markDraft(section, id, select.value, node, status));
    actionRow(node).append(
      mutationButton(`Вернуть значение из окружения (${labels[item.env_provider]})`, "quiet", () => save(section, id, status, true)),
      mutationButton("Сохранить базового провайдера", "save", () => save(section, id, status, false)),
    );
    staleDraftControl(node, section, id, item.provider, status);
    if (draft) message(status, `Черновик · исходная ревизия ${draft.expected_revision}`);
    holder.replaceChildren(node);
  }

  function renderBudget(id, item, title, note) {
    const holder = byId(`budget-${id}`);
    if (!item) { holder.replaceChildren(); return; }
    const draft = drafts.getDraft("budget", id);
    const value = {...(draft?.value ?? item.overrides)};
    const node = card("budget", id);
    const fields = element("div", "audio-parameters");
    node.append(element("h3", "", title), element("p", "control-note", note), fields);
    const status = feedback(node);
    for (const [key, spec] of Object.entries(item.fields)) {
      const field = element("label", "field", spec.label);
      const input = element("input");
      input.type = "number";
      input.min = String(spec.minimum);
      input.max = String(spec.maximum);
      input.step = "1";
      input.placeholder = String(item.baseline[key]);
      input.value = Number.isFinite(value[key]) ? value[key] : "";
      input.addEventListener("input", () => {
        if (input.validity.badInput) value[key] = NaN;
        else if (input.value === "") delete value[key];
        else value[key] = input.valueAsNumber;
        markDraft("budget", id, {...value}, node, status);
      });
      const source = Object.hasOwn(item.overrides, key) ? "панель" : spec.env;
      const help = element("small", "muted", `Действует ${item.effective[key]} · ${source}. Пустое поле использует ${spec.env}.`);
      help.id = `budget-${id}-${key}-help`;
      input.setAttribute("aria-describedby", help.id);
      field.append(input);
      const group = element("div");
      group.append(field, help);
      fields.append(group);
    }
    actionRow(node).append(
      mutationButton("Вернуть значения из окружения", "quiet", () => save("budget", id, status, true)),
      mutationButton("Сохранить ограничения", "save", () => {
        if (![...fields.querySelectorAll("input")].every(input => input.reportValidity())) return;
        if (Object.values(value).some(Number.isNaN)) {
          message(status, "Введите целые числа или оставьте поля пустыми.", true);
          return;
        }
        return save("budget", id, status, false);
      }),
    );
    staleDraftControl(node, "budget", id, item.effective, status);
    if (draft) message(status, `Черновик · исходная ревизия ${draft.expected_revision}`);
    holder.replaceChildren(node);
  }

  const collator = new Intl.Collator("ru", { numeric: true });
  const byTitle = (a, b) => collator.compare(a.title || a.id, b.title || b.id);
  const selected = { process: "", prompt: "" };
  const routesPerPage = 6;
  const rendered = new Set();
  let active = "processes";

  function openEditor(target) {
    target.tabIndex = -1;
    target.focus({preventScroll:true});
    target.scrollIntoView({block:"start"});
  }

  function renderProcesses(data, processes) {
    renderBaseProvider(data.base_provider);
    renderBudget("research", data.budgets?.research, "Бюджет агентного исследования",
      "Время, токены, страницы и итерации делят все резервные модели. Настройки применяются к следующему исследованию. 0 страниц запрещает чтение страниц.");
    renderLiveRoutes(data, processes);
    const shortcuts = byId("route-shortcuts");
    shortcuts.replaceChildren();
    for (const [target, label, value] of [
      ["base-provider", "Базовый провайдер", data.base_provider?.provider],
      ["live-route-profile", "Быстрые ответы", data.live_routes?.provider],
      ["budget-research", "Бюджет исследования", data.budgets?.research && "Лимиты"],
    ]) {
      if (!value) continue;
      const button = action(label, "route-jump", () => openEditor(byId(target)));
      button.append(element("strong", "", {gemini:"Gemini", openai:"OpenAI", baseline:"Исходные маршруты", openrouter:"OpenRouter", opencode:"Opencode Go", freetheai:"FreeTheAI"}[value] || value));
      shortcuts.append(button);
    }
    const group = byId("process-group");
    const previous = group.value;
    const names = [...new Set(processes.map(item => item.group).filter(Boolean))].sort();
    group.replaceChildren(new Option("Все группы", ""), new Option("Черновики", "draft"), ...names.map(name => new Option(name, name)));
    group.value = previous;
    const groups = ["Общение", "Поиск", "Изображения", "Аудио", "Документы", "Игры", "Астрология", "Память"];
    const priority = id => id === "chat" ? 0 : id === "inline" ? 1 : 2;
    const groupOrder = item => groups.includes(item.group) ? groups.indexOf(item.group) : groups.length;
    processes.sort((a, b) => groupOrder(a) - groupOrder(b) || priority(a.id) - priority(b.id) || byTitle(a, b));
    buildIndex("process", processes);
  }

  function buildIndex(section, items) {
    const isPrompt = section === "prompt";
    const index = byId(section + "-index");
    const picker = byId(section + "-picker");
    const list = byId(section + "-list");
    const search = byId(section + "-search");
    const filter = byId(isPrompt ? "prompt-kind" : "process-group");
    const rows = items.map(item => {
      const button = action("", "index-entry", () => choose(item.id, true));
      const title = item.title || item.id;
      button.dataset.id = item.id;
      button.append(element("strong", "", title), element("span", "", isPrompt ? item.id : item.models?.[0] || item.id));
      button.classList.toggle("dirty", !!drafts.getDraft(section, item.id));
      return {item, button, option:new Option(title, item.id),
        identity:[item.id, item.title, ...(item.models || [])].join(" ").toLocaleLowerCase("ru")};
    });
    index.replaceChildren(...rows.map(row => row.button));
    let matches = [];
    const choose = (id, focus) => {
      const current = matches.find(row => row.item.id === id) || matches[0];
      index.querySelector("[aria-current]")?.removeAttribute("aria-current");
      selected[section] = current?.item.id || "";
      picker.value = selected[section];
      picker.disabled = !current;
      if (!current) {
        list.replaceChildren(element("p", "notice", "Ничего не найдено. Измените запрос или фильтр."));
        return;
      }
      current.button.setAttribute("aria-current", "true");
      const existing = focus && [...list.children].find(card => card.dataset.id === id);
      if (!existing && isPrompt) {
        list.replaceChildren(renderPrompt(current.item));
      } else if (!existing) {
        const offset = Math.floor(matches.indexOf(current) / routesPerPage) * routesPerPage;
        const page = matches.slice(offset, offset + routesPerPage);
        list.replaceChildren(...page.map(row => renderProcess(row.item)));
        if (matches.length > page.length) {
          const nav = element("div", "page-actions");
          const previous = action("Назад", "secondary", () => choose(matches[offset - routesPerPage].item.id, true));
          const next = action("Далее", "secondary", () => choose(matches[offset + routesPerPage].item.id, true));
          previous.disabled = offset === 0;
          next.disabled = offset + routesPerPage >= matches.length;
          nav.append(previous, element("span", "muted", `${offset + 1}–${offset + page.length} из ${matches.length}`), next);
          list.append(nav);
        }
      }
      if (focus) {
        const target = existing || [...list.children].find(card => card.dataset.id === id);
        if (target) openEditor(target);
      }
      if (current.button.offsetTop < index.scrollTop || current.button.offsetTop + current.button.offsetHeight > index.scrollTop + index.clientHeight) {
        index.scrollTop = current.button.offsetTop;
      }
    };
    const update = event => {
      const query = search.value.trim().toLocaleLowerCase("ru");
      const mode = filter.value;
      matches = rows.filter(({item, button, identity}) => {
        const draft = drafts.getDraft(section, item.id);
        const value = isPrompt ? draft?.value ?? item.text : draft?.value.models.join(" ");
        let fits = !mode || item.group === mode;
        if (mode === "draft") fits = !!draft;
        if (mode === "changed") fits = item.text !== item.baseline;
        if (mode === "readonly") fits = item.editable === false;
        button.hidden = !fits || !(identity.includes(query) || value?.toLocaleLowerCase("ru").includes(query));
        return !button.hidden;
      });
      byId(section + "-visible").textContent = `${matches.length} из ${rows.length}`;
      picker.replaceChildren(...matches.map(row => row.option));
      choose(matches.find(row => row.item.id === query)?.item.id || selected[section]);
      if (event?.isTrusted && list.getBoundingClientRect().top < byId("page-title").getBoundingClientRect().bottom) {
        list.scrollIntoView({block:"start"});
      }
    };
    picker.onchange = () => choose(picker.value, true);
    search.oninput = update;
    filter.onchange = update;
    update();
  }

  function renderSection(section) {
    const data = drafts.getSnapshot();
    if (!data || rendered.has(section)) return;
    if (section === "processes") {
      renderProcesses(data, data.processes.filter(item => !data.pollinations_images || item.id !== "image.pollinations"));
    } else if (section === "prompts") {
      buildIndex("prompt", [...data.prompts].sort((a, b) => Number(a.editable === false) - Number(b.editable === false) || byTitle(a, b)));
    } else if (section === "audio") {
      byId("audio-list").replaceChildren(...(data.audio || []).map(renderAudio));
    } else if (section === "images") {
      renderBudget("gemini-image", data.budgets?.["gemini-image"], "Лимиты Gemini Images",
        "0 запросов на ключ или отправок на модель приостанавливает генерацию. 0 операций на пользователя снимает пользовательский лимит. Квоты действуют со следующего запроса.");
      renderPollinationsImages(data.pollinations_images, data.processes.find(item => item.id === "image.pollinations"));
    } else if (section === "queues") {
      renderBudget("heavy-callbacks", data.budgets?.["heavy-callbacks"], "Тяжёлые callback",
        "Предел действует на экземпляр при следующем допуске. Уже начатые callback продолжают работу.");
    } else if (section === "catalogs") {
      byId("catalog-list").replaceChildren(...data.catalogs.map(renderCatalog));
    } else if (section === "limits") {
      const holder = byId("limit-list");
      const limits = data.limits;
      holder.replaceChildren(addCustom("limit", holder, limits, "model", renderLimit), ...limits.map(renderLimit));
      for (const id of new Set([...drafts.entries("limit"), ...drafts.entries("rpm")].map(([id]) => id))) {
        if (!limits.some(item => String(item.model) === id)) holder.append(renderLimit({model:id, limit:null, source:"Новый"}));
      }
    } else if (section === "history") renderHistory(data.history);
    else if (section === "commands") renderCommands();
    rendered.add(section);
  }

  function render() {
    const focused = document.activeElement;
    const focusedCard = focused?.closest("article[data-id]");
    const focusable = "input, textarea, select, button, summary";
    const focusIndex = focusedCard ? [...focusedCard.querySelectorAll(focusable)].indexOf(focused) : -1;
    const selection = focused && typeof focused.selectionStart === "number" ? [focused.selectionStart, focused.selectionEnd] : null;
    const data = drafts.getSnapshot();
    byId("revision").textContent = `Ревизия ${data.revision}`;
    byId("process-count").textContent = data.processes.filter(item => !data.pollinations_images || item.id !== "image.pollinations").length;
    byId("prompt-count").textContent = data.prompts.length;
    byId("audio-count").textContent = data.audio?.length || 0;
    byId("command-count").textContent = commandsSnapshot.available ? commandsSnapshot.commands.length : "—";
    rendered.clear();
    renderSection(active);
    document.dispatchEvent(new CustomEvent("controls:snapshot", { detail: data }));
    if (focusedCard && focusIndex >= 0) {
      const replacement = [...document.querySelectorAll("article[data-id]")].find(node =>
        node.dataset.id === focusedCard.dataset.id && node.dataset.section === focusedCard.dataset.section);
      const sameField = focused.id && byId(focused.id);
      const field = sameField && replacement?.contains(sameField) ? sameField : replacement?.querySelectorAll(focusable)[focusIndex];
      if (field && !field.disabled && !field.closest("[hidden]")) {
        field.focus({ preventScroll: true });
        if (selection && typeof field.setSelectionRange === "function" && field.type !== "number") field.setSelectionRange(...selection);
      }
    }
  }

  function filterCommands() {
    const query = byId("command-search").value.trim().toLocaleLowerCase("ru");
    const kind = byId("command-kind").value;
    const cards = [...byId("command-list").children];
    let visible = 0;
    for (const node of cards) {
      node.hidden = (kind && node.dataset.kind !== kind) || !node.dataset.search.includes(query);
      if (!node.hidden) visible++;
    }
    byId("command-visible").textContent = `Показано ${visible} из ${cards.length}`;
  }

  byId("command-search").addEventListener("input", filterCommands);
  byId("command-kind").addEventListener("change", filterCommands);

  byId("refresh").addEventListener("click", load);
  byId("pollinations-catalog-refresh").addEventListener("click", loadPollinationsCatalog);
  document.addEventListener("controls:sectionchange", event => {
    active = event.detail;
    renderSection(active);
    if (active === "images" && !pollinationsCatalogLoaded) loadPollinationsCatalog();
  });
  document.addEventListener("controls:request-snapshot", () => {
    const data = drafts.getSnapshot();
    if (data) document.dispatchEvent(new CustomEvent("controls:snapshot", { detail: data }));
  });
  window.addEventListener("beforeunload", event => {
    if (!drafts.count()) return;
    event.preventDefault();
    event.returnValue = "";
  });
  load({initial:true});
})();
