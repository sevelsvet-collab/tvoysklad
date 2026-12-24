// «Скачать PDF (ZIP)» в списках счетов и отгрузок: печатные формы отмеченных строк одним архивом
// (apps/documents/archive.py, окно — templates/documents/_archive_dialog.html).
//
// Архив запрашивается без перехода: отметки, фильтры, страница и прокрутка списка остаются и
// после скачивания, и после ошибки. Сервер отвечает либо готовым архивом целиком, либо JSON с
// причиной; оборванная передача — тоже ошибка, неполный файл не сохраняется.
// Пока архив формируется, кнопка недоступна; закрыть окно — отменить ожидание. Пределы и права
// проверяет сервер, здесь — только подсказки.
(function () {
  const dialog = document.getElementById('archive-dialog');
  if (!dialog) return;
  const form = dialog.querySelector('form');
  const button = form.querySelector('[type=submit]');
  const choices = form.querySelector('fieldset');
  const status = form.querySelector('.archive-status');
  const error = form.querySelector('.archive-error');
  const close = form.querySelector('.archive-close');
  const limit = Number(dialog.dataset.limit);
  let request = null;        // идущий запрос: AbortController

  function selected() {
    const checks = document.querySelectorAll('#bulk-form .list-check:checked');
    return Array.from(new Set(Array.from(checks, (check) => check.value)));
  }
  function chosen() { return form.querySelector('[name=form]:checked'); }

  function show(el, text) {
    el.textContent = text || '';
    el.classList.toggle('d-none', !text);
  }

  function refresh() {
    const count = selected().length;
    form.querySelector('.archive-count').textContent = count;
    const over = count - limit;
    if (over > 0 && !request) {
      show(error, 'В одном архиве — не больше ' + limit + '. Снимите отметку с лишних строк (' + over +
        ') или скачайте документы частями.');
    }
    button.disabled = !!request || !count || over > 0 || !chosen();
    choices.disabled = !!request;
    close.textContent = request ? 'Отменить' : 'Закрыть';
  }

  // причина отказа: текст и, если есть, документы, из-за которых архива нет
  function fail(text, documents, more) {
    show(status, '');
    show(error, text);
    if (!documents || !documents.length) return;
    const list = document.createElement('ul');
    list.className = 'mb-0 mt-1 ps-3';
    documents.concat(more ? ['…и ещё ' + more] : []).forEach((name) => {
      const item = document.createElement('li');
      item.textContent = name;
      list.appendChild(item);
    });
    error.appendChild(list);
  }

  function reason(response) {
    if (response.redirected) return 'Вход в программу завершён. Обновите страницу и войдите снова.';
    if (response.status === 403) return 'Нет доступа, или страница устарела. Обновите её и повторите.';
    return 'Сервер не смог сформировать архив (ответ ' + response.status + '). Скачайте документы частями или повторите позже.';
  }

  function filename(response) {
    const match = /filename\*=UTF-8''([^;]+)/.exec(response.headers.get('Content-Disposition') || '');
    return match ? decodeURIComponent(match[1]) : 'Документы.zip';
  }

  function save(blob, name) {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  }

  async function download(ids, choice, signal) {
    const data = new FormData(form);
    data.set('form', choice.value);
    ids.forEach((id) => data.append('ids', id));
    const response = await fetch(form.action, {
      method: 'POST', body: data, signal: signal, headers: { 'X-Requested-With': 'XMLHttpRequest' },
    });
    const type = response.headers.get('Content-Type') || '';
    if (response.ok && type.startsWith('application/zip')) {
      const blob = await response.blob();
      const length = response.headers.get('Content-Length');
      if (length && !response.headers.get('Content-Encoding') && Number(length) !== blob.size) throw new TypeError('обрыв');
      const name = filename(response);
      save(blob, name);
      const note = response.headers.get('X-Archive-Note');
      show(status, 'Готово: «' + name + '», документов — ' + ids.length + '. Отметки строк сохранены.' +
        (note ? ' ' + decodeURIComponent(note) : ''));
    } else if (type.startsWith('application/json')) {
      const answer = await response.json();
      fail(answer.error, answer.documents, answer.more);
    } else {
      fail(reason(response));
    }
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const ids = selected();
    const choice = chosen();
    if (request || !ids.length || ids.length > limit || !choice) { refresh(); return; }
    const mine = request = new AbortController();
    show(error, '');
    show(status, 'Формируется архив: «' + choice.dataset.title + '», документов — ' + ids.length +
      '. Обычно меньше минуты, не закрывайте страницу.');
    refresh();
    try {
      await download(ids, choice, mine.signal);
    } catch (reasonOfStop) {
      if (mine.signal.aborted) return;      // окно закрыли — отменено
      fail('Связь с сервером прервалась, архив не скачан. Документы не изменились — повторите.');
    } finally {
      if (request === mine) { request = null; refresh(); }
    }
  });

  form.addEventListener('change', () => { show(error, ''); show(status, ''); refresh(); });
  dialog.addEventListener('show.bs.modal', () => { show(error, ''); show(status, ''); refresh(); });
  dialog.addEventListener('hide.bs.modal', () => {
    if (!request) return;
    request.abort();
    request = null;
  });
})();
