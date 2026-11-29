// Защита от потери несохранённых изменений на формах редактирования.
// Если пользователь изменил форму и уходит (кнопка «Закрыть», пункт меню,
// закрытие вкладки) — предлагаем сохранить.
(function () {
  let dirty = false;
  let submitting = false;
  let dirtyForm = null;

  function isEditForm(form) {
    if (!form || (form.method || '').toLowerCase() !== 'post') return false;
    if (form.id === 'doc-action') return false;          // пустая форма действий
    if (form.dataset.noDirty !== undefined) return false; // явно отключено
    // отслеживаем только формы с реальными полями ввода
    return !!form.querySelector(
      'input:not([type=hidden]):not([type=submit]):not([type=button]), select, textarea'
    );
  }

  // Отметка строк списка (static/js/list.js) — выбор для действия, а не правка данных.
  // Остальные флажки меняют сохраняемые данные и считаются правкой, как и прежде.
  function isRowSelection(el) {
    return !!(el && el.matches && el.matches('.list-check, [data-list-select-all]'));
  }

  function markDirty(e) {
    if (isRowSelection(e.target)) return;
    const form = e.target && e.target.form;
    if (isEditForm(form)) { dirty = true; dirtyForm = form; }
  }

  document.addEventListener('input', markDirty);
  document.addEventListener('change', markDirty);
  // Выбор из подсказок без ввода текста меняет скрытое поле — событий ввода при этом нет
  document.addEventListener('ac:select', (e) => {
    const form = e.target.closest('form');
    if (isEditForm(form)) { dirty = true; dirtyForm = form; }
  });
  // Форма показана с ошибкой (data-unsaved): введённое в базе ещё не сохранено
  const unsaved = document.querySelector('form[data-unsaved]');
  if (isEditForm(unsaved)) { dirty = true; dirtyForm = unsaved; }
  // Любая отправка формы (сохранить/провести/удалить) снимает защиту
  document.addEventListener('submit', () => { submitting = true; });

  // Закрытие вкладки / обновление / внешний переход — нативное предупреждение
  window.addEventListener('beforeunload', (e) => {
    // Во всплывающем окне документа крестик — явная отмена. Вопрос браузера
    // появился бы уже после закрытия окна, а «Остаться» оставило бы старую страницу.
    if (window.parent !== window) return;
    if (dirty && !submitting) { e.preventDefault(); e.returnValue = ''; }
  });

  // Клик по внутренней ссылке (Закрыть, меню) — своё окно с выбором
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[href]');
    if (!a || !dirty || submitting) return;
    const href = a.getAttribute('href');
    if (!href || href[0] === '#' || href.startsWith('javascript')) return;
    if (a.target === '_blank' || a.hasAttribute('data-bs-toggle')) return;
    if (a.hasAttribute('hx-get') || a.hasAttribute('hx-post')) return;  // htmx — не навигация
    e.preventDefault();
    e.stopPropagation();
    showUnsavedModal(href, a.dataset.unsavedNote || '');
  }, true);

  // note — пояснение ссылки (data-unsaved-note): что будет с несохранёнными изменениями
  function showUnsavedModal(href, note) {
    let el = document.getElementById('unsavedModal');
    if (!el) {
      el = document.createElement('div');
      el.id = 'unsavedModal';
      el.className = 'modal fade';
      el.tabIndex = -1;
      el.innerHTML =
        '<div class="modal-dialog modal-dialog-centered"><div class="modal-content">' +
        '<div class="modal-header"><h5 class="modal-title">Несохранённые изменения</h5>' +
        '<button type="button" class="btn-close" data-bs-dismiss="modal"></button></div>' +
        '<div class="modal-body">Вы внесли изменения, но не сохранили их. Что сделать?' +
        '<div class="small text-muted mt-2 um-note"></div></div>' +
        '<div class="modal-footer">' +
        '<button type="button" class="btn btn-outline-danger me-auto" id="um-discard">Уйти без сохранения</button>' +
        '<button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">Отмена</button>' +
        '<button type="button" class="btn btn-success" id="um-save"><i class="bi bi-check-lg me-1"></i>Сохранить</button>' +
        '</div></div></div>';
      document.body.appendChild(el);
    }
    el.querySelector('.um-note').textContent = note;
    const modal = new bootstrap.Modal(el);
    el.querySelector('#um-discard').onclick = () => { submitting = true; window.location = href; };
    el.querySelector('#um-save').onclick = () => {
      modal.hide();
      // requestSubmit проверит обязательные поля; при ошибке форма не уйдёт,
      // submit-обработчик снимет защиту только для реально отправленной формы
      if (dirtyForm) dirtyForm.requestSubmit();
    };
    modal.show();
  }
})();
