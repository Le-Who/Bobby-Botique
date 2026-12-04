(() => {
  "use strict";

  const section = document.getElementById("images");
  const endpoint = "/api/admin/controls/inline-covers/";
  const formats = new Set(["image/jpeg", "image/png", "image/webp"]);
  const cards = Array.from(document.querySelectorAll("[data-cover-preset]"), node => {
    const find = name => node.querySelector(`[data-cover-${name}]`);
    return {
      preset: node.dataset.coverPreset,
      source: find("source"), current: find("current"), unavailable: find("unavailable"),
      file: find("file"), draft: find("draft"), save: find("save"), reset: find("reset"),
      rebase: find("rebase"), feedback: find("feedback"),
      activeStamp: undefined, draftRevision: null, localUrl: null, previewSequence: 0,
    };
  });
  let revision = null;
  let covers = {};
  let busy = false;

  function discardFile(card) {
    if (card.localUrl) URL.revokeObjectURL(card.localUrl);
    card.localUrl = null;
    card.draftRevision = null;
    card.file.value = "";
    card.draft.hidden = true;
    card.draft.querySelector("img").removeAttribute("src");
  }

  function render() {
    for (const card of cards) {
      const ready = revision !== null;
      const stamp = covers[card.preset] ?? null;
      const stale = card.draftRevision !== null && card.draftRevision !== revision;
      card.file.disabled = !ready || busy;
      card.save.disabled = !ready || busy || !card.file.files.length || stale;
      card.reset.disabled = !ready || busy || !stamp;
      card.rebase.hidden = !stale;
      card.rebase.disabled = busy;
      if (ready) card.source.textContent = stamp ? "Пользовательская обложка" : "Стандартная обложка";
      if (ready && !section.hidden && (stamp !== card.activeStamp || !card.unavailable.hidden)) {
        card.activeStamp = stamp;
        card.unavailable.hidden = true;
        card.current.hidden = false;
        card.current.src = `${endpoint}${card.preset}?r=${revision}&preview=${++card.previewSequence}`;
      }
    }
  }

  function receiveSnapshot(data) {
    if (!data?.inline_covers || !Number.isSafeInteger(data.revision) || (revision !== null && data.revision < revision)) return;
    revision = data.revision;
    covers = data.inline_covers;
    render();
  }

  async function mutate(card, reset) {
    if (busy || revision === null || (!reset && card.save.disabled)) return;
    const oldRevision = reset ? revision : card.draftRevision;
    busy = true;
    render();
    card.feedback.textContent = reset ? "Восстанавливаем стандартную обложку…" : "Сохраняем обложку…";
    try {
      const response = await window.AdminApi.adminFetch(`${endpoint}${card.preset}`, {
        method: reset ? "DELETE" : "PUT",
        headers: { "X-Controls-Revision": String(oldRevision), Accept: "application/json" },
        body: reset ? undefined : card.file.files[0],
        timeoutMs: 35000,
      });
      const data = await response.json().catch(() => null);
      if (response.status === 409) {
        card.feedback.textContent = "Настройки изменились. После обновления сравните текущую обложку с выбранным файлом.";
        document.getElementById("refresh").click();
      } else if (response.ok && data?.inline_covers && Number.isSafeInteger(data.revision)) {
        discardFile(card);
        receiveSnapshot(data);
        card.feedback.textContent = reset ? "Стандартная обложка восстановлена." : "Обложка сохранена.";
        document.getElementById("refresh").click();
      } else if (response.status === 413) {
        card.feedback.textContent = "Файл превышает 5 МБ.";
      } else {
        card.feedback.textContent = data?.error || "Состояние не подтверждено. Обновите данные перед повтором.";
      }
    } catch (error) {
      card.feedback.textContent = error.message || "Состояние не подтверждено. Обновите данные перед повтором.";
    } finally {
      busy = false;
      render();
    }
  }

  for (const card of cards) {
    card.current.addEventListener("error", () => {
      card.current.hidden = true;
      card.unavailable.hidden = false;
    });
    card.file.addEventListener("change", () => {
      const file = card.file.files[0];
      if (!file || !file.size || file.size > 5 * 1024 * 1024 || (file.type && !formats.has(file.type))) {
        discardFile(card);
        card.feedback.textContent = file ? "Выберите JPEG, PNG или WebP размером до 5 МБ." : "";
      } else {
        if (card.localUrl) URL.revokeObjectURL(card.localUrl);
        card.localUrl = URL.createObjectURL(file);
        card.draftRevision = revision;
        card.draft.querySelector("img").src = card.localUrl;
        card.draft.hidden = false;
        card.feedback.textContent = "";
      }
      render();
    });
    card.rebase.addEventListener("click", () => {
      card.draftRevision = revision;
      card.feedback.textContent = "Используется текущая ревизия. Проверьте обложку и сохраните файл.";
      render();
    });
    card.save.addEventListener("click", () => mutate(card, false));
    card.reset.addEventListener("click", () => mutate(card, true));
  }

  document.addEventListener("controls:snapshot", event => receiveSnapshot(event.detail));
  document.addEventListener("controls:sectionchange", render);
  document.dispatchEvent(new CustomEvent("controls:request-snapshot"));
})();
