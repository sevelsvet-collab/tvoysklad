// Форма договора (templates/partners/contract_form.html).
//
// Смена вида договора заменяет блок условий (#constructor) вопросами нового вида:
// — если на странице есть ответы, которые пропадут (изменённые, показанные после
//   ошибки сохранения или сохранённые в договоре), сначала спрашиваем;
//   отказ оставляет прежний вид и всё заполнение;
// — пока новые условия грузятся, прежние недоступны для правки, а договор не
//   сохраняется: сочетание «новый вид + прежние условия» на сервер не уходит;
// — действует последний выбор: опоздавший ответ на более ранний не применяется;
// — сбой или зависание загрузки возвращают прежний вид и прежние условия.
// Сервер дополнительно проверяет, что условия в форме — того вида, что выбран
// (скрытое поле constructor_template, apps/partners/contract_answers.py).
//
// Ещё здесь: «Свой вариант» показывает поле для текста; ссылки сводки ошибок
// ведут к полю с ошибкой; уведомление о незаполненных реквизитах обновляется по тому, что
// выбрано на странице. «Заполнить реквизиты» открывает карточку в окне поверх договора:
// страница не перезагружается, всё заполненное и место на ней остаются.
(function () {
  const form = document.getElementById('contract-form');
  if (!form) return;
  const select = document.getElementById('id_template');
  const box = document.getElementById('constructor');
  const status = document.getElementById('constructor-status');
  const LOAD_LIMIT_MS = 15000;

  function shownKind() {
    const marker = box.querySelector('input[name=constructor_template]');
    return marker ? marker.value : '';
  }

  function hasQuestions() {
    return !!box.querySelector('.contract-question');
  }

  function kindName(value) {
    const option = Array.from(select.options).find((o) => o.value === value);
    return option ? option.textContent.trim() : '';
  }

  // Вид, условия которого сейчас на странице
  let committed = shownKind() || select.value;
  // На странице есть ответы, которые пропадут при смене вида
  let valuable = form.hasAttribute('data-unsaved') || box.hasAttribute('data-saved');
  let pending = null;   // загрузка условий: { seq, value, controller, timer }
  let seq = 0;

  function say(text, kind) {
    status.textContent = text;
    status.className = 'small mb-2' + (kind === 'error' ? ' alert alert-danger py-2' : kind === 'wait' ? ' text-muted' : '');
  }

  // Прежние условия на время загрузки: видны, но не правятся
  function freeze(on) {
    box.querySelectorAll('input, textarea').forEach((el) => {
      if (on && !el.disabled) {
        el.disabled = true;
        el.dataset.frozen = '1';
      } else if (!on && el.dataset.frozen) {
        el.disabled = false;
        delete el.dataset.frozen;
      }
    });
    box.classList.toggle('opacity-50', on);
    box.setAttribute('aria-busy', on ? 'true' : 'false');
  }

  // Загрузка больше не нужна: её ответ, если придёт, не применяется (номер seq уже другой)
  function stopLoading() {
    if (!pending) return;
    clearTimeout(pending.timer);
    pending = null;
  }

  // Назад к виду, условия которого на странице
  function revert() {
    stopLoading();
    select.value = committed;
    freeze(false);
  }

  function load(value) {
    stopLoading();
    if (!value) {   // вид не выбран — условий нет
      freeze(false);
      box.innerHTML = '<div class="alert alert-info mb-0"><i class="bi bi-arrow-up me-1"></i>' +
        'Выберите вид договора вверху — здесь появятся условия с готовыми формулировками на выбор.</div>';
      committed = '';
      valuable = false;
      say('');
      return;
    }
    const mine = ++seq;
    const name = kindName(value);
    const controller = new AbortController();
    pending = { seq: mine, value: value, controller: controller,
                timer: setTimeout(() => controller.abort(), LOAD_LIMIT_MS) };
    freeze(true);
    say('Загружаем условия вида «' + name + '»… Пока они не загрузились, договор не сохраняется.', 'wait');
    fetch(box.dataset.questionsUrl + '?template=' + encodeURIComponent(value),
          { signal: controller.signal, credentials: 'same-origin' })
      .then((response) => {
        // Перенаправление — например, на страницу входа после окончания сессии
        if (!response.ok || response.redirected) throw new Error('HTTP ' + response.status);
        return response.text();
      })
      .then((html) => {
        if (!pending || pending.seq !== mine) return;   // опоздал: выбран другой вид или выбор отменён
        const holder = document.createElement('div');
        holder.innerHTML = html;
        const marker = holder.querySelector('input[name=constructor_template]');
        if (!marker || marker.value !== value) throw new Error('не те условия');
        clearTimeout(pending.timer);
        pending = null;
        box.replaceChildren(...holder.childNodes);
        box.classList.remove('opacity-50');
        box.setAttribute('aria-busy', 'false');
        committed = value;
        valuable = false;
        say('');
        checkRequisites();
      })
      .catch(() => {
        if (!pending || pending.seq !== mine) return;
        revert();
        say('Не удалось загрузить условия вида «' + name + '». Оставлен прежний вид договора ' +
            'с заполненными условиями — чтобы сменить вид, выберите его ещё раз.', 'error');
      });
  }

  // Окно вопроса о смене вида. Пока прежнее окно закрывается, Bootstrap не открывает
  // новое — следующий вопрос ждёт полного закрытия (queued).
  let asking = null;     // { value, decided } — вопрос в открытом окне
  let modalOpen = false; // от show() до hidden.bs.modal
  let queued = null;

  function modalElement() {
    let el = document.getElementById('templateSwitchModal');
    if (el) return el;
    el = document.createElement('div');
    el.id = 'templateSwitchModal';
    el.className = 'modal fade';
    el.tabIndex = -1;
    el.setAttribute('aria-hidden', 'true');
    el.setAttribute('aria-labelledby', 'templateSwitchTitle');
    el.innerHTML =
      '<div class="modal-dialog modal-dialog-centered"><div class="modal-content">' +
      '<div class="modal-header py-2"><h6 class="modal-title mb-0" id="templateSwitchTitle">Сменить вид договора?</h6>' +
      '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Закрыть"></button></div>' +
      '<div class="modal-body switch-text"></div>' +
      '<div class="modal-footer py-2">' +
      '<button type="button" class="btn btn-outline-secondary btn-sm switch-keep" data-bs-dismiss="modal">Оставить прежний вид</button>' +
      '<button type="button" class="btn btn-danger btn-sm switch-ok">Сменить вид</button>' +
      '</div></div></div>';
    document.body.appendChild(el);
    // По умолчанию — безопасный выбор: Enter не уничтожит заполнение
    el.addEventListener('shown.bs.modal', () => el.querySelector('.switch-keep').focus());
    el.querySelector('.switch-ok').addEventListener('click', () => {
      if (!asking || asking.decided) return;   // повторное нажатие, пока окно закрывается
      asking.decided = true;
      bootstrap.Modal.getOrCreateInstance(el).hide();
      load(asking.value);
    });
    // Отказ — «Оставить прежний вид», крестик или Escape
    el.addEventListener('hidden.bs.modal', () => {
      modalOpen = false;
      const done = asking;
      asking = null;
      if (done && !done.decided) {
        revert();
        say('');
      }
      if (queued !== null) {
        const next = queued;
        queued = null;
        ask(next);
        return;
      }
      select.focus();
    });
    return el;
  }

  function ask(value) {
    const text = 'Условия договора на странице заменятся вопросами вида «' + kindName(value) +
      '» с вариантами по умолчанию. Выбранные варианты и свой текст пропадут' +
      (box.hasAttribute('data-saved') ? ', а после сохранения договора заменятся и сохранённые условия.' : '.');
    if (!window.bootstrap) {   // окна Bootstrap нет — системный вопрос
      if (window.confirm('Сменить вид договора?\n' + text)) load(value);
      else { revert(); say(''); }
      return;
    }
    if (modalOpen) {           // прежнее окно ещё закрывается
      queued = value;
      return;
    }
    const el = modalElement();
    el.querySelector('.switch-text').textContent = text;
    asking = { value: value, decided: false };
    modalOpen = true;
    bootstrap.Modal.getOrCreateInstance(el, { backdrop: 'static' }).show();
  }

  select.addEventListener('change', function () {
    const value = select.value;
    if (value === committed) {   // вернулись к виду, условия которого на странице
      queued = null;
      revert();
      say('');
      return;
    }
    if (valuable && hasQuestions()) ask(value);
    else load(value);
  });

  box.addEventListener('input', () => { valuable = true; });
  box.addEventListener('change', function (e) {
    valuable = true;
    // «Свой вариант» — показываем поле для текста
    const radio = e.target;
    if (radio.type !== 'radio' || !radio.name.startsWith('q_')) return;
    const text = document.getElementById('ctext' + radio.name.slice(2));
    if (text) text.classList.toggle('d-none', radio.value !== 'custom');
  });

  // ---------- Незаполненные реквизиты ----------
  const requisites = document.getElementById('contract-requisites');
  let checkSeq = 0;
  let checkTimer = null;

  // Проверка — подсказка: не удалась (нет связи, вышел срок входа) — остаётся прежнее уведомление
  function checkRequisites() {
    clearTimeout(checkTimer);
    checkTimer = setTimeout(function () {
      if (pending) return;                      // условия ещё грузятся: проверка — после них
      const mine = ++checkSeq;
      const data = new FormData(form);
      data.delete('scan');
      fetch(requisites.dataset.url, { method: 'POST', body: data, credentials: 'same-origin' })
        .then((response) => {
          if (!response.ok || response.redirected) throw new Error('HTTP ' + response.status);
          return response.text();
        })
        .then((html) => { if (mine === checkSeq) requisites.innerHTML = html; })
        .catch(() => {});
    }, 250);
  }

  document.getElementById('id_organization').addEventListener('change', checkRequisites);
  box.addEventListener('change', checkRequisites);
  // контрагент выбран, очищен или его карточка закрыта (карандаш) — static/js/autocomplete.js, entity-modal.js
  ['ac:select', 'ac:clear', 'ac:label'].forEach((name) => form.addEventListener(name, checkRequisites));
  // карточку могли заполнить в соседней вкладке
  window.addEventListener('focus', () => { if (requisites.querySelector('.requisites-open')) checkRequisites(); });

  requisites.addEventListener('click', function (e) {
    const link = e.target.closest('.requisites-open');
    // без окна (нет Bootstrap) и с Ctrl/Shift ссылка открывает карточку в новой вкладке
    if (!link || !window.openEntityModal || !window.bootstrap || e.ctrlKey || e.shiftKey || e.metaKey) return;
    e.preventDefault();
    window.openEntityModal(link.getAttribute('href') + '?embed=1', { title: link.dataset.title, onClose: checkRequisites });
  });

  // Пока грузятся условия нового вида, договор не сохраняется (любой способ отправки формы)
  form.addEventListener('submit', function (e) {
    if (!pending) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    say('Дождитесь загрузки условий договора, затем сохраните его.', 'wait');
  }, true);

  // Сводка ошибок: ссылка ведёт к полю и ставит в него курсор
  document.addEventListener('click', function (e) {
    const link = e.target.closest('.contract-error-link');
    if (!link) return;
    const target = document.getElementById(link.dataset.errorTarget);
    if (!target) return;
    e.preventDefault();
    let field = target;
    if (target.type === 'hidden') {            // контрагент: видимое поле поиска
      const ac = target.closest('.ac');
      field = ac && ac.querySelector('.ac-input');
    } else if (target.getAttribute('role') === 'radiogroup') {   // пункт условий
      field = target.querySelector('textarea.is-invalid:not(.d-none)') ||
        target.querySelector('input[type=radio]:checked') || target.querySelector('input[type=radio]');
    }
    field = field || target;
    field.scrollIntoView({ block: 'center' });
    field.focus({ preventScroll: true });
  });

  // Форма вернулась с ошибками: курсор — на сводку, от неё Tab ведёт по ссылкам к полям
  const summary = document.getElementById('contract-errors');
  if (summary) summary.focus();
})();
