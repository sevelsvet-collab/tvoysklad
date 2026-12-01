// Исходные оплаты возврата покупателю в карточке исходящего платежа.
//
// Список оплат зависит от организации и клиента и запрашивается у сервера. Сама программа
// оплату не выбирает: сумма строки подставляется только после того, как оплату выбрал
// пользователь, и только в пустое поле. При смене клиента, организации или назначения
// введённые строки не пропадают, а помечаются; противоречие не сохранит сервер.
// Суммы считаются целыми копейками (BigInt), без двоичных дробей.
(function () {
  const root = document.getElementById('refund-rows');
  if (!root) return;
  const PURPOSE = 'customer_refund';
  const list = document.getElementById('refund-list');
  const template = document.getElementById('refund-template');
  const total = root.querySelector('input[name="refund-TOTAL_FORMS"]');
  const sumNode = document.getElementById('refund-sum');
  const mismatch = document.getElementById('refund-mismatch');
  const empty = document.getElementById('refund-empty');
  const purpose = document.querySelector('select[name=settlement_purpose]');
  const organization = document.querySelector('[name=organization]');
  const counterparty = document.querySelector('.ac-value[name=counterparty]');
  const amount = document.querySelector('input[name=amount]');
  let sources = JSON.parse(document.getElementById('refund-sources').textContent);
  let loadedFor = `${organization.value}:${counterparty.value}`;   // для чего загружен список
  let request = 0;                                                 // опоздавшие ответы не учитываются

  function cents(text) {
    const m = /^(\d*)(?:[.,](\d{0,2}))?$/.exec(String(text).trim());
    if (!m || (!m[1] && !m[2])) return null;
    return BigInt(m[1] || '0') * 100n + BigInt((m[2] || '').padEnd(2, '0') || '0');
  }

  function plain(value) {
    const s = String(value).padStart(3, '0');
    return s.slice(0, -2) + '.' + s.slice(-2);
  }

  function shown(value) {
    const sign = value < 0n ? '−' : '';
    const s = String(value < 0n ? -value : value).padStart(3, '0');
    return sign + s.slice(0, -2).replace(/\B(?=(\d{3})+$)/g, '\u00a0') + ',' + s.slice(-2);
  }

  function rows() {
    return Array.from(list.querySelectorAll('.refund-row:not(.d-none)'));
  }

  function filled(row) {
    return Boolean(row.querySelector('.refund-source').value || row.querySelector('.refund-amount').value.trim());
  }

  function allocated(except) {
    return rows().reduce((sum, row) => (row === except ? sum
      : sum + (cents(row.querySelector('.refund-amount').value) || 0n)), 0n);
  }

  // Список оплат строки: выбранная остаётся, даже если новому клиенту не подходит
  function fill(row) {
    const select = row.querySelector('.refund-source');
    const value = select.value;
    const known = sources.some((s) => String(s.id) === value);
    const options = [new Option('— выберите оплату —', '')];
    sources.forEach((s) => options.push(new Option(s.text, s.id)));
    if (value && !known) options.push(new Option('Выбранная оплата не подходит этому клиенту и организации', value));
    select.replaceChildren(...options);
    select.value = value;
    select.classList.toggle('is-invalid', Boolean(value) && !known);
    // в узком списке подпись обрезается — полностью она под строкой
    const chosen = sources.find((s) => String(s.id) === value);
    row.querySelector('.refund-info').textContent = chosen ? chosen.text : '';
  }

  function refresh() {
    const isRefund = purpose.value === PURPOSE;
    const used = rows().filter(filled);
    root.classList.toggle('d-none', !isRefund && !used.length);
    const sum = allocated();
    const whole = cents(amount.value) || 0n;
    const rest = whole - sum;
    sumNode.textContent = `Распределено ${shown(sum)} из ${shown(whole)}`
      + (rest > 0n ? `, осталось ${shown(rest)}` : rest < 0n ? `, лишнее ${shown(-rest)}` : '');
    sumNode.classList.toggle('text-danger', rest < 0n);
    const foreign = used.some((row) => row.querySelector('.refund-source').classList.contains('is-invalid'));
    let text = '';
    if (!isRefund && used.length) {
      text = 'Назначение изменено, а исходные оплаты указаны. Уберите строки или верните «Возврат покупателю».';
    } else if (foreign) {
      text = 'Клиент или организация изменены: отмеченные оплаты им не подходят. Выберите другие или уберите строки.';
    }
    mismatch.textContent = text;
    mismatch.classList.toggle('d-none', !text);
    empty.classList.toggle('d-none', !isRefund || sources.length > 0 || !counterparty.value);
  }

  async function load() {
    const key = `${organization.value}:${counterparty.value}`;
    if (purpose.value !== PURPOSE || key === loadedFor) { refresh(); return; }
    const ticket = ++request;
    let next = [];
    if (organization.value && counterparty.value) {
      const params = new URLSearchParams({ organization: organization.value, counterparty: counterparty.value });
      if (root.dataset.refund) params.set('refund', root.dataset.refund);
      try {
        const response = await fetch(`${root.dataset.url}?${params}`, { headers: { 'X-Requested-With': 'XMLHttpRequest' } });
        if (!response.ok) throw new Error(String(response.status));
        next = (await response.json()).sources;
      } catch (e) {
        if (ticket !== request) return;
        mismatch.textContent = 'Не удалось загрузить оплаты клиента. Проверьте связь и выберите клиента ещё раз.';
        mismatch.classList.remove('d-none');
        return;
      }
    }
    if (ticket !== request) return;
    sources = next;
    loadedFor = key;
    rows().forEach(fill);
    refresh();
  }

  function add() {
    const index = parseInt(total.value, 10);
    const holder = document.createElement('div');
    holder.innerHTML = template.innerHTML.replace(/__prefix__/g, index);
    const row = holder.firstElementChild;
    list.appendChild(row);
    total.value = index + 1;
    fill(row);
    row.querySelector('.refund-source').focus();
    refresh();
  }

  document.getElementById('refund-add').addEventListener('click', add);
  list.addEventListener('change', (e) => {
    if (!e.target.matches('.refund-source')) return;
    const row = e.target.closest('.refund-row');
    fill(row);
    const source = sources.find((s) => String(s.id) === e.target.value);
    const input = row.querySelector('.refund-amount');
    if (source && !input.value.trim()) {
      const rest = (cents(amount.value) || 0n) - allocated(row);
      const available = cents(source.available) || 0n;
      const value = rest < available ? rest : available;
      if (value > 0n) input.value = plain(value);
    }
    refresh();
  });
  list.addEventListener('input', refresh);
  list.addEventListener('click', (e) => {
    const button = e.target.closest('.refund-del');
    if (!button) return;
    const row = button.closest('.refund-row');
    const mark = row.querySelector('input[name$="-DELETE"]');
    mark.checked = true;
    mark.dispatchEvent(new Event('change', { bubbles: true }));   // для защиты несохранённых изменений
    row.classList.add('d-none');
    refresh();
  });
  amount.addEventListener('input', refresh);
  purpose.addEventListener('change', load);
  organization.addEventListener('change', load);
  document.addEventListener('ac:select', (e) => { if (e.target.contains(counterparty)) load(); });
  document.addEventListener('ac:clear', (e) => { if (e.target.contains(counterparty)) load(); });
  if (purpose.value === PURPOSE && !sources.length) loadedFor = '';
  load();
})();
