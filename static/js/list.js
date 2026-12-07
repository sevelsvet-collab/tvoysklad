// Списки: переход в карточку по клику на строку, чекбоксы и счётчик отмеченных,
// раскрытие панели фильтров и быстрые периоды «вч · сег · нед · мес».
(function () {
  // ---------- Клик по строке — карточка ----------
  document.addEventListener('click', (e) => {
    const row = e.target.closest('tr[data-url]');
    if (!row) return;
    if (e.target.closest('a, button, input, label, select, textarea, .list-check-col')) return;
    if (String(window.getSelection ? window.getSelection() : '')) return;  // выделяли текст
    window.location = row.dataset.url;
  });

  // ---------- Отмеченные строки ----------
  function refreshSelection() {
    const checks = document.querySelectorAll('.list-check');
    const n = document.querySelectorAll('.list-check:checked').length;
    document.querySelectorAll('.list-bulk-count').forEach((el) => {
      el.textContent = n;
      el.classList.toggle('active', n > 0);
    });
    document.querySelectorAll('.list-bulk-menu').forEach((el) => { el.disabled = n === 0; });
    // действия с одной строкой (например, «Копировать»)
    document.querySelectorAll('.list-bulk-single').forEach((el) => {
      el.disabled = n !== 1;
      el.title = n === 1 ? '' : 'Отметьте одну строку';
    });
    const all = document.querySelector('[data-list-select-all]');
    if (all) {
      all.checked = n > 0 && n === checks.length;
      all.indeterminate = n > 0 && n < checks.length;
    }
  }

  document.addEventListener('change', (e) => {
    if (e.target.matches('[data-list-select-all]')) {
      document.querySelectorAll('.list-check').forEach((c) => { c.checked = e.target.checked; });
      refreshSelection();
    } else if (e.target.matches('.list-check')) {
      refreshSelection();
    }
  });

  // ---------- Панель фильтров ----------
  function pad(n) { return String(n).padStart(2, '0'); }
  function iso(d) { return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }

  function periodRange(kind) {
    const today = new Date();
    const start = new Date(today);
    const end = new Date(today);
    if (kind === 'yesterday') { start.setDate(today.getDate() - 1); end.setDate(today.getDate() - 1); }
    if (kind === 'week') { start.setDate(today.getDate() - ((today.getDay() + 6) % 7)); }  // с понедельника
    if (kind === 'month') { start.setDate(1); }
    return [iso(start), iso(end)];
  }

  document.addEventListener('click', (e) => {
    const toggle = e.target.closest('[data-filter-toggle]');
    if (toggle) {
      const panel = document.getElementById('filter-panel');
      if (!panel) return;
      panel.classList.toggle('d-none');
      const open = !panel.classList.contains('d-none');
      toggle.setAttribute('aria-expanded', String(open));
      if (open) { const first = panel.querySelector('input, select'); if (first) first.focus(); }
      return;
    }
    const link = e.target.closest('[data-period]');
    if (link) {
      e.preventDefault();
      const form = link.closest('form');
      const name = link.dataset.periodFor;
      const [from, to] = periodRange(link.dataset.period);
      form.querySelector('[name="' + name + '_from"]').value = from;
      form.querySelector('[name="' + name + '_to"]').value = to;
    }
  });

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', refreshSelection);
  else refreshSelection();
  // Возврат на страницу: браузер восстанавливает отметки, а submit-once.js включает кнопки
  window.addEventListener('pageshow', refreshSelection);
})();

// Запоминаемые списки (apps/core/listing.py, таблица с data-list-key): возврат из карточки
// по «Закрыть» (адрес списка с #row-<id>) или кнопкой «Назад» браузера — та же прокрутка
// и подсвеченная строка, из которой открывали карточку.
//   • Фильтры, сортировку, страницу и размер страницы хранит адрес списка; здесь — только
//     прокрутка и id строки (sessionStorage): у каждой вкладки свои, ключ — пользователь и
//     полное состояние списка. Содержимое документов и отметки строк не сохраняются.
//   • Хранилище недоступно или с ошибкой — навигация работает: строка из #row-<id>
//     прокручивается к середине экрана, прокрутку после «Назад» восстанавливает браузер.
//   • Строки больше нет (документ удалён, не подходит под фильтр) — прежняя прокрутка.
//   • Список не берётся из кэша: страница, восстановленная из кэша браузера (bfcache),
//     перезагружается, чтобы показать текущие данные. Отметки строк, которые браузер
//     восстанавливает по порядку полей, снимаются: строки могли смениться, и отметка
//     попала бы на другой документ.
(function () {
  const table = document.querySelector('table[data-list-key]');
  if (!table) return;
  const key = 'sklad:list:' + (table.dataset.listUser || '') + ':' + location.pathname + '?' + table.dataset.listKey;
  const store = (function () {
    try {
      const s = window.sessionStorage;
      s.setItem('sklad:probe', '1');
      s.removeItem('sklad:probe');
      return s;
    } catch (e) { return null; }
  })();
  let lastRow = null;
  // «Назад», «Вперёд» или обновление: браузер восстанавливает прокрутку и отметки строк
  const nav = performance.getEntriesByType ? performance.getEntriesByType('navigation')[0] : null;
  const again = !!nav && (nav.type === 'back_forward' || nav.type === 'reload');

  function read() {
    if (!store) return null;
    try {
      const saved = JSON.parse(store.getItem(key) || 'null');
      return saved && typeof saved.y === 'number' ? saved : null;
    } catch (e) { return null; }
  }
  function save() {
    if (!store) return;
    try { store.setItem(key, JSON.stringify({ y: Math.round(window.scrollY), row: lastRow })); } catch (e) { /* нет места */ }
  }
  function findRow(id) {
    return id && /^[0-9]+$/.test(String(id)) ? table.querySelector('tr[data-row-id="' + id + '"]') : null;
  }
  function visible(row) {
    const r = row.getBoundingClientRect();
    return r.top >= 0 && r.bottom <= window.innerHeight;
  }

  // строка, из которой уходим в карточку (клик по строке или по ссылке в ней)
  document.addEventListener('click', (e) => {
    const row = e.target.closest('tr[data-row-id]');
    if (row && table.contains(row)) { lastRow = row.dataset.rowId; save(); }
  }, true);
  window.addEventListener('pagehide', save);

  if (store && 'scrollRestoration' in history) history.scrollRestoration = 'manual';

  function clearChecks() {
    const all = document.querySelector('[data-list-select-all]');
    if (!all || !document.querySelector('.list-check:checked, [data-list-select-all]:checked')) return;
    all.checked = false;
    all.dispatchEvent(new Event('change', { bubbles: true }));      // снимет все и обновит счётчик
  }
  window.addEventListener('pageshow', (e) => {
    if (e.persisted) location.reload();         // копия из кэша браузера — загрузить текущие данные
    else if (again) clearChecks();
  });

  function restore() {
    if (again) clearChecks();
    const saved = read();
    const hash = /^#row-([0-9]+)$/.exec(location.hash);
    if (!hash && !again) return;
    // «Назад» и обновление — строка, из которой ушли последней (адрес мог остаться от
    // прошлого «Закрыть»); переход по «Закрыть» — строка из адреса
    const row = again ? findRow(saved && saved.row) || findRow(hash && hash[1]) : findRow(hash[1]);
    // сразу, без плавной прокрутки (Bootstrap включает её для всей страницы) — как браузер
    if (saved) window.scrollTo({ top: saved.y, left: 0, behavior: 'instant' });
    if (row) {
      lastRow = row.dataset.rowId;
      row.classList.add('list-row-return');
      if (!visible(row)) row.scrollIntoView({ block: 'center', behavior: 'instant' });
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', restore);
  else restore();
})();
