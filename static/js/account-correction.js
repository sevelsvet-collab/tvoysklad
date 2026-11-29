// Корректировка остатка: учётный остаток (только чтение), фактический остаток и
// сумма корректировки (со знаком). фактический = учётный + сумма.
//
// Пользователь вводит любое из двух полей; последнее изменённое — введённое (input_mode),
// второе вычисляется для показа. Решает сервер: он читает только введённое поле и считает
// сам. Смена кассы, даты или времени — новый учётный остаток, введённое остаётся.
(function () {
  const root = document.getElementById('correction-calc');
  if (!root) return;

  const doc = (name) => document.querySelector('[name=' + name + ']');
  const mode = doc('input_mode');
  const inputs = { actual: doc('actual_balance'), amount: doc('amount') };
  const moment = ['account', 'date', 'time'].map(doc);
  const output = document.getElementById('calc-base');
  let base = toCents(root.dataset.base || '');
  let request = 0;            // номер последнего запроса: ответы на прежние не учитываются
  let controller = null;

  // ---------- деньги: целые копейки (BigInt), без двоичных дробей

  function toCents(text) {
    const m = /^([+-]?)(\d*)(?:\.(\d{1,2}))?$/.exec(String(text).trim());
    if (!m || (!m[2] && !m[3])) return null;        // пусто или не сумма — это не ноль
    const cents = BigInt(m[2] || '0') * 100n + BigInt((m[3] || '').padEnd(2, '0'));
    return m[1] === '-' ? -cents : cents;
  }

  function fromCents(cents, thousands) {
    const abs = String(cents < 0n ? -cents : cents).padStart(3, '0');
    let whole = abs.slice(0, -2);
    if (thousands) whole = whole.replace(/\B(?=(\d{3})+$)/g, ' ');
    return (cents < 0n ? '-' : '') + whole + (thousands ? ',' : '.') + abs.slice(-2);
  }

  // ---------- второе поле

  function render() {
    const entered = mode.value === 'amount' ? 'amount' : 'actual';
    const computed = entered === 'amount' ? 'actual' : 'amount';
    const value = toCents(inputs[entered].value);
    let result = null;
    if (base !== null && value !== null) result = entered === 'amount' ? base + value : value - base;
    inputs[computed].value = result === null ? '' : fromCents(result);
    inputs[entered].required = true;
    inputs[computed].required = false;
    root.querySelectorAll('[data-entered]').forEach((el) => {
      const shown = value !== null;
      el.textContent = !shown ? '' : (el.dataset.entered === entered ? 'Введено вами.' : 'Рассчитано.');
    });
  }

  Object.entries(inputs).forEach(([name, input]) => {
    input.addEventListener('input', () => {
      mode.value = name;
      render();
    });
  });

  // ---------- учётный остаток

  function showBase(text) {
    output.textContent = text !== undefined ? text : (base === null ? '—' : fromCents(base, true));
    render();
  }

  async function reload() {
    request += 1;
    const current = request;
    if (controller) controller.abort();
    controller = new AbortController();
    base = null;                                     // остаток другой кассы к новой не относится
    if (moment.some((el) => !el.value && el.name !== 'time')) return showBase();
    showBase('считается…');
    const params = new URLSearchParams(moment.map((el) => [el.name, el.value]));
    if (root.dataset.correction) params.set('correction', root.dataset.correction);
    let loaded = null;
    try {
      const response = await fetch(root.dataset.balanceUrl + '?' + params, { signal: controller.signal });
      if (response.ok) loaded = toCents((await response.json()).balance);
    } catch (e) { /* отменён или нет связи: остаток неизвестен, при сохранении посчитает сервер */ }
    if (current !== request) return undefined;       // выбрана уже другая касса, дата или время
    base = loaded;
    return showBase(loaded === null ? 'не удалось получить — посчитает сервер' : undefined);
  }

  moment.forEach((el) => el.addEventListener('change', reload));
  render();
})();
