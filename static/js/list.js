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
// по «Закрыть» (адрес списка с #row-<id>) или кнопками «Назад» и «Вперёд» браузера — та же
// прокрутка и подсвеченная строка, из которой открывали карточку.
//   • Фильтры, сортировку, страницу и размер страницы хранит адрес списка; здесь — только
//     прокрутка и id строки (sessionStorage — у каждой вкладки своё). Содержимое документов
//     и отметки строк не сохраняются; у пользователей одного браузера записи разные.
//   • Запись — у каждого посещения списка. Посещение — запись истории вкладки: она получает
//     свой номер (history.state), «Назад», «Вперёд» и обновление его сохраняют. Поэтому
//     возврат к более раннему посещению получает его прокрутку, а не прокрутку более
//     позднего, даже если адрес списка у них одинаковый.
//   • «Закрыть» — новое посещение: прокрутка берётся у последнего посещения того же списка
//     в этой вкладке, из которого открывали строку #row-<id> (нет такого — у последнего
//     посещения того же списка); строка, если не видна, прокручивается к середине экрана.
//   • Записей во вкладке — не больше KEEP, самые старые удаляются.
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
  const KEEP = 50;
  const ALL = 'sklad:visit:';
  const mine = ALL + (table.dataset.listUser || '') + ':';
  const list = location.pathname + '?' + table.dataset.listKey;      // полное состояние списка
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
  // номер посещения — в записи истории вкладки; новый переход сюда — новый номер
  const visit = (function () {
    if (!store) return null;
    try {
      const state = history.state && typeof history.state === 'object' ? history.state : {};
      if (typeof state.skladVisit === 'string' && /^[0-9a-z]{1,32}$/.test(state.skladVisit)) return state.skladVisit;
      const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
      history.replaceState(Object.assign({}, state, { skladVisit: id }), '');
      return id;
    } catch (e) { return null; }
  })();
  const key = mine + (visit || 'list:' + list);      // номера нет — одна запись на адрес списка

  function parse(raw) {
    try {
      const saved = JSON.parse(raw || 'null');
      return saved && typeof saved.y === 'number' && typeof saved.t === 'number' ? saved : null;
    } catch (e) { return null; }
  }
  function records(prefix) {
    const out = [];
    for (let i = 0; i < store.length; i++) {
      const k = store.key(i);
      if (k && k.indexOf(prefix) === 0) {
        const saved = parse(store.getItem(k));
        if (saved) out.push({ key: k, saved: saved });
      }
    }
    return out;
  }
  function read() {
    if (!store) return null;
    const saved = parse(store.getItem(key));
    return saved && saved.list === list ? saved : null;
  }
  // «Закрыть»: посещение этого списка, из которого открыли строку, иначе последнее посещение
  function source(row) {
    if (!store) return null;
    try {
      let best = null;
      for (const item of records(mine)) {
        const saved = item.saved;
        if (item.key === key || saved.list !== list) continue;
        const rank = [String(saved.row) === row ? 1 : 0, saved.t];
        if (!best || rank[0] > best.rank[0] || (rank[0] === best.rank[0] && rank[1] > best.rank[1])) {
          best = { rank: rank, saved: saved };
        }
      }
      return best && best.saved;
    } catch (e) { return null; }
  }
  function save() {
    if (!store) return;
    try {
      store.setItem(key, JSON.stringify({ list: list, y: Math.round(window.scrollY), row: lastRow, t: Date.now() }));
      const all = records(ALL);
      if (all.length > KEEP) {
        all.sort((a, b) => b.saved.t - a.saved.t).slice(KEEP).forEach((item) => store.removeItem(item.key));
      }
    } catch (e) { /* нет места */ }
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
    const hash = /^#row-([0-9]+)$/.exec(location.hash);
    if (!hash && !again) return;
    // «Назад», «Вперёд», обновление — запись этого посещения: строка, из которой ушли
    // последней (адрес мог остаться от прошлого «Закрыть»); «Закрыть» — строка из адреса
    const own = again ? read() : null;
    const saved = again ? own : source(hash[1]);
    const row = again ? findRow(own && own.row) || findRow(hash && hash[1]) : findRow(hash[1]);
    // сразу, без плавной прокрутки (Bootstrap включает её для всей страницы) — как браузер
    if (saved) window.scrollTo({ top: saved.y, left: 0, behavior: 'instant' });
    if (row) {
      lastRow = row.dataset.rowId;
      row.classList.add('list-row-return');
      if (!visible(row)) row.scrollIntoView({ block: 'center', behavior: 'instant' });
    }
    save();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', restore);
  else restore();
})();
