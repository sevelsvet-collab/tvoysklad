// Личная настройка «При открытии раздела» (templates/partials/_section_start.html): выбор
// сохраняется сразу, страница и вкладка не меняются. Не сохранилось — отметка возвращается
// на прежнее место. Пока идёт сохранение, следующий выбор ждёт: последний запрос — последний выбор.
(function () {
  const form = document.getElementById('section-start');
  if (!form) return;
  const status = document.getElementById('section-start-status');
  let saved = selected();
  let busy = false;

  function selected() {
    const radio = form.querySelector('input[name=start]:checked');
    return radio ? radio.value : null;
  }

  function mark(value) {
    form.querySelectorAll('input[name=start]').forEach(function (radio) { radio.checked = radio.value === value; });
  }

  function say(text, failed) {
    status.textContent = text;
    status.classList.toggle('text-danger', Boolean(failed));
    status.classList.toggle('text-success', Boolean(text) && !failed);
  }

  async function save() {
    if (busy) return;
    busy = true;
    while (selected() !== null && selected() !== saved) {
      const value = selected();
      say('', false);
      let ok = false;
      try {
        const response = await fetch(form.action, {
          method: 'POST', body: new FormData(form), credentials: 'same-origin', headers: { Accept: 'application/json' },
        });
        ok = response.ok && (await response.json()).start === value;
      } catch (error) { ok = false; }
      if (!ok) {
        mark(saved);
        say('Не сохранено. Проверьте связь и выберите ещё раз.', true);
        break;
      }
      saved = value;
      const lost = document.getElementById('section-start-lost');
      if (lost) lost.remove();
      say('Сохранено', false);
    }
    busy = false;
  }

  form.addEventListener('change', save);
  form.addEventListener('submit', function (event) { event.preventDefault(); save(); });
})();
