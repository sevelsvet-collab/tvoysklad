// Номер в карточке счёта до сохранения (apps/core/numbering.py: suggestion, manual_preview).
//
// Номер в поле — предложенный программой или вписанный сотрудником. Отметка — скрытое поле
// number_suggested: пока номер в поле равен ей, сервер при сохранении выдаёт следующий номер
// ряда. Правка номера снимает отметку, и дальше скрипт поле НЕ меняет — только кнопками
// «Подобрать» и «Использовать …». Сменили организацию или дату: предложенный номер подбирается
// заново, вписанный — проверяется в новом ряду.
//
// Расчёт — на сервере; номера передаются и показываются строками: 18-значное число в JavaScript
// Number теряет точность, поэтому здесь нет ни Number(), ни parseInt(), ни арифметики. Номер не
// резервируется — при сохранении сервер проверяет всё заново под блокировкой ряда.
//
// Устаревший ответ не показывается и поле не меняет: любая правка сразу увеличивает sequence и
// прерывает начатый запрос — ещё до того, как уйдёт следующий. Проверка — через 300 мс после
// последней правки или сразу при уходе из поля. При загрузке страницы запроса нет: подсказку,
// если она нужна, выводит сервер. data-state — pending, пока ответ ожидается, idle — когда показан.
(function () {
  const box = document.getElementById('number-preview');
  const form = document.getElementById('doc-form');
  if (!box || !form) return;
  const input = form.elements.namedItem('number');
  const mark = form.elements.namedItem('number_suggested');
  const button = document.getElementById('number-suggest');
  if (!input || !mark) return;
  const text = box.querySelector('[data-number-text]');
  const note = box.querySelector('[data-number-note]');
  const offer = box.querySelector('[data-number-use]');
  const WATCHED = ['number', 'organization', 'date'];
  const STYLE = {
    keep: 'text-success-emphasis', raise: 'text-success-emphasis', free: 'text-success-emphasis',
    used: 'text-warning-emphasis', exhaust: 'text-warning-emphasis', stopped: 'text-warning-emphasis',
    taken: 'text-danger', invalid: 'text-danger',
  };
  const FAILED = 'Не удалось проверить номер. Программа проверит его при сохранении.';
  // предложенный номер подбирается сам; в сохранённом счёте номер свой, его никто не подбирает
  let automatic = !box.dataset.doc && input.value === mark.value;
  let sequence = 0;
  let timer = null;
  let controller = null;
  box.dataset.state = 'idle';

  function field(name) {
    const element = form.elements.namedItem(name);
    return element && element.value !== undefined ? element.value : '';
  }

  function show(data) {
    const shown = Boolean(data && data.text);
    text.textContent = shown ? data.text : '';
    note.textContent = shown ? data.note || '' : '';
    offer.dataset.numberUse = shown ? data.offer || '' : '';
    offer.textContent = 'Использовать ' + offer.dataset.numberUse;
    offer.hidden = !offer.dataset.numberUse;
    box.className = 'number-preview ' + (shown ? STYLE[data.kind] || '' : '');
    box.hidden = !shown;
    if (shown) { box.dataset.kind = data.kind; box.dataset.next = data.next || ''; }
    else { delete box.dataset.kind; delete box.dataset.next; }
  }

  // Прежние запрос и отложенная проверка больше не действуют
  function cancel() {
    clearTimeout(timer);
    timer = null;
    sequence += 1;
    if (controller) controller.abort();
    controller = null;
  }

  function fill(number) {
    input.value = number;
    mark.value = number;
    automatic = true;
  }

  // Номер поменял сотрудник кнопкой — это правка документа (static/js/dirty-form.js)
  function changed() {
    mark.dispatchEvent(new Event('change', { bubbles: true }));
  }

  // Ошибки прошлой отправки относятся к номеру, которого в поле уже нет
  function forgetRefusal() {
    ['number-reuse', 'number-conflict'].forEach(function (id) {
      const block = document.getElementById(id);
      if (block) block.remove();
    });
    const old = document.querySelector('#heading-errors [data-number-use]');
    if (old) old.parentElement.remove();
    input.classList.remove('is-invalid');
  }

  // done — что сделать с ответом сервера; ответ, пришедший после новой правки, отбрасывается
  function ask(suggest, done) {
    cancel();
    const current = sequence;
    box.dataset.state = 'pending';
    const params = new URLSearchParams({
      number: suggest ? '' : field('number').trim(), organization: field('organization'), date: field('date'),
      doc: box.dataset.doc || '',
    });
    if (suggest) params.set('suggest', '1');
    const own = controller = new AbortController();
    const finish = function (data) {
      if (current !== sequence) return;
      controller = null;
      done(data);
      box.dataset.state = 'idle';
    };
    fetch(box.dataset.url + '?' + params.toString(), {
      credentials: 'same-origin', headers: { Accept: 'application/json' }, signal: own.signal,
    })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(finish)
      .catch(function () { finish(null); });
  }

  function check() {
    ask(false, function (data) { show(data || { kind: 'failed', text: FAILED }); });
  }

  // manual — подбор по кнопке: заменяет и вписанный номер
  function suggest(manual) {
    ask(true, function (data) {
      if (!data) { show({ kind: 'failed', text: FAILED }); return; }
      if (data.number || !manual) fill(data.number || '');
      show(data);
      if (manual && data.number) { forgetRefusal(); changed(); }
    });
  }

  function refresh() {
    if (automatic) suggest(false); else check();
  }

  function edited(event) {
    const target = event.target;
    if (!target || target.form !== form || WATCHED.indexOf(target.name) === -1) return;
    if (target === input) {
      if (event.type === 'input') {
        automatic = false;
        mark.value = '';
        forgetRefusal();
      } else if (automatic || timer === null) {
        return;             // уход из поля: проверять нечего или уже проверено
      }
    } else if (event.type === 'input' && target.tagName === 'SELECT') {
      return;               // у списка сразу два события; хватит change
    }
    cancel();
    box.dataset.state = 'pending';
    if (event.type === 'change' && (target === input || target.tagName === 'SELECT')) refresh();
    else timer = setTimeout(refresh, 300);
  }

  // номер и дата стоят в заголовке страницы (form="doc-form"), организация — внутри формы
  document.addEventListener('input', edited);
  document.addEventListener('change', edited);
  if (button) button.addEventListener('click', function () { suggest(true); });
  document.addEventListener('click', function (event) {
    const use = event.target.closest('[data-number-use]');
    if (!use || !use.dataset.numberUse) return;
    const number = use.dataset.numberUse;
    cancel();
    box.dataset.state = 'idle';
    fill(number);
    forgetRefusal();
    show({ kind: 'suggest', text: 'Номер ' + number + ' — следующий свободный.', next: number });
    changed();
    input.focus();
  });
  form.addEventListener('submit', function () {
    cancel();
    box.dataset.state = 'idle';
  });
})();
