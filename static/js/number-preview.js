// Подсказка в карточке счёта до сохранения: как введённый вручную номер изменит
// автоматическую выдачу (apps/core/numbering.py: manual_preview).
//
// Расчёт — на сервере по выбранной организации, году даты и действующему режиму; браузер только
// показывает ответ. Номер и следующий номер передаются и показываются строками: 18-значное
// число в JavaScript Number теряет точность (999999999999999999 → 1e18), поэтому здесь нет
// ни Number(), ни parseInt(), ни арифметики. Номер не резервируется — при сохранении сервер
// проверяет всё заново под блокировкой ряда. Поля формы скрипт не меняет.
//
// Запрос — только после правки номера, организации или даты (через 300 мс после последней).
// При загрузке страницы запроса нет: после неудачного сохранения подсказку выводит сервер в
// разметке. Отправка формы отменяет отложенный запрос и прерывает начатый. data-state —
// pending, пока ответ ожидается, idle — когда показан (по нему тесты ждут ответ).
(function () {
  const box = document.getElementById('number-preview');
  const form = document.getElementById('doc-form');
  if (!box || !form) return;
  const WATCHED = ['number', 'organization', 'date'];
  const STYLE = {
    raise: 'alert alert-warning py-2', exhaust: 'alert alert-warning py-2', stopped: 'alert alert-warning py-2',
    taken: 'text-danger', invalid: 'text-danger', keep: 'text-muted',
  };
  let sequence = 0;
  let timer = null;
  let controller = null;
  box.dataset.state = 'idle';

  function field(name) {
    const element = form.elements.namedItem(name);
    return element && element.value !== undefined ? element.value : '';
  }

  function show(data) {
    if (!data || !data.text) {
      box.hidden = true;
      box.textContent = '';
      delete box.dataset.kind;
      delete box.dataset.next;
      return;
    }
    box.textContent = data.text;
    box.className = 'small mb-2 ' + (STYLE[data.kind] || 'text-muted');
    box.dataset.kind = data.kind;
    box.dataset.next = data.next || '';
    box.hidden = false;
  }

  function finish(current, data) {
    if (current !== sequence) return;       // ответ устарел: поле снова изменили или форму отправили
    controller = null;
    show(data);
    box.dataset.state = 'idle';
  }

  function update() {
    const current = ++sequence;
    const number = field('number').trim();
    if (!number) { finish(current, null); return; }
    const params = new URLSearchParams({
      number: number, organization: field('organization'), date: field('date'), doc: box.dataset.doc || '',
    });
    controller = new AbortController();
    fetch(box.dataset.url + '?' + params.toString(), {
      credentials: 'same-origin', headers: { Accept: 'application/json' }, signal: controller.signal,
    })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) { finish(current, data); })
      .catch(function () { finish(current, null); });
  }

  function schedule(event) {
    const target = event.target;
    if (!target || target.form !== form || WATCHED.indexOf(target.name) === -1) return;
    clearTimeout(timer);
    box.dataset.state = 'pending';
    timer = setTimeout(update, 300);
  }

  // номер и дата стоят в заголовке страницы (form="doc-form"), организация — внутри формы
  document.addEventListener('input', schedule);
  document.addEventListener('change', schedule);
  form.addEventListener('submit', function () {
    clearTimeout(timer);
    sequence++;
    if (controller) controller.abort();
    controller = null;
    box.dataset.state = 'idle';
  });
})();
