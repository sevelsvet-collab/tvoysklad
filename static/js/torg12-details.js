// Раздел «Дополнительные реквизиты ТОРГ-12» в карточке отгрузки. Сохраняется без перезагрузки страницы:
// несохранённые строки и шапка отгрузки остаются на месте. Без JavaScript форма отправляется как обычно.
(function () {
  var section = document.getElementById('torg12-details');
  if (!section) return;
  var edited = false, sending = false;

  function form() { return section.querySelector('form'); }
  function warning() { return section.querySelector('[data-torg12-unsaved]'); }

  ['input', 'change'].forEach(function (type) {
    section.addEventListener(type, function () { edited = true; });
  });
  section.addEventListener('reset', function () {
    edited = false;
    warning().classList.add('d-none');
  });

  section.addEventListener('submit', function (e) {
    e.preventDefault();
    // дальше событие не идёт: dirty-form.js счёл бы, что страница уходит, и снял защиту изменений отгрузки
    e.stopPropagation();
    if (sending) return;
    sending = true;
    var data = new FormData(form());
    var button = form().querySelector('[type=submit]');
    button.disabled = true;
    fetch(window.location.href, { method: 'POST', body: data, headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(function (response) {
        if (response.redirected || (response.status !== 200 && response.status !== 422)) throw new Error('HTTP ' + response.status);
        return response.text().then(function (html) {
          section.innerHTML = html;
          edited = response.status === 422;
          var target = section.querySelector('.is-invalid') || section.querySelector('[type=submit]');
          if (target) target.focus();
        });
      })
      .catch(function () {
        button.disabled = false;
        warning().textContent = 'Не удалось сохранить: нет связи или закончился вход в систему. Введённое осталось здесь — повторите попытку.';
        warning().classList.remove('d-none');
      })
      .then(function () { sending = false; });
  });

  // Сохранение отгрузки, проведение и другие действия перезагружают страницу — введённое здесь пропало бы
  document.addEventListener('submit', function (e) {
    if (!edited || ['doc-form', 'doc-action', 'basis-form'].indexOf(e.target.id) < 0) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    section.open = true;
    warning().classList.remove('d-none');
    section.scrollIntoView({ block: 'center' });
  }, true);

  window.addEventListener('beforeunload', function (e) {
    if (window.parent !== window) return;
    if (edited) { e.preventDefault(); e.returnValue = ''; }
  });
})();
