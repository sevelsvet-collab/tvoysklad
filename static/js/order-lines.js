// Предварительные позиции заказа: добавление и удаление строк, предварительный итог.
// Пустая цена — «не согласована»: в итог не входит и нулём не становится. Цена товара
// из карточки сама не подставляется. Суммы — целыми числами (BigInt), без двоичных дробей.
(function () {
  const root = document.querySelector('.order-lines');
  if (!root) return;
  const body = root.querySelector('.order-lines-body');
  const total = root.querySelector('input[name$="-TOTAL_FORMS"]');
  const template = root.querySelector('.order-line-template');

  // «12.5» при scale=3 → 12500n; пусто или не число → null
  function scaled(text, scale) {
    const m = /^(\d*)(?:\.(\d*))?$/.exec(String(text).trim());
    if (!m || (!m[1] && !m[2]) || (m[2] || '').length > scale) return null;
    return BigInt(m[1] || '0') * 10n ** BigInt(scale) + BigInt((m[2] || '').padEnd(scale, '0') || '0');
  }

  function money(cents) {
    const s = String(cents).padStart(3, '0');
    return s.slice(0, -2).replace(/\B(?=(\d{3})+$)/g, '\u00a0') + ',' + s.slice(-2);
  }

  function recalc() {
    let sum = 0n;
    let unknown = 0;
    body.querySelectorAll('.order-line:not(.d-none)').forEach((row) => {
      const cell = row.querySelector('.order-line-sum');
      const qty = scaled(row.querySelector('.order-line-qty').value, 3);
      const price = scaled(row.querySelector('.order-line-price').value, 2);
      const chosen = row.querySelector('.order-line-product').value;
      if (price === null || qty === null) {
        cell.textContent = '—';
        if (chosen && price === null) unknown += 1;
        return;
      }
      const raw = qty * price;                          // тысячные доли копейки
      let cents = raw / 1000n;
      const rest = raw % 1000n;                         // как Decimal.quantize: половина — к чётному
      if (rest > 500n || (rest === 500n && cents % 2n === 1n)) cents += 1n;
      cell.textContent = money(cents);
      sum += cents;
    });
    root.querySelector('.order-total').textContent = money(sum);
    root.querySelector('.order-total-note').textContent =
      unknown ? 'и позиции без согласованной цены: ' + unknown : '';
  }

  function add(focus) {
    const index = parseInt(total.value, 10);
    const holder = document.createElement('div');
    holder.innerHTML = template.innerHTML.replace(/__prefix__/g, index);
    const row = holder.firstElementChild;
    body.appendChild(row);
    total.value = index + 1;
    if (window.initAutocomplete) window.initAutocomplete(row);
    if (focus) row.querySelector('.ac-input').focus();
    recalc();
  }

  root.querySelector('.order-line-add').addEventListener('click', () => add(true));
  body.addEventListener('input', recalc);
  body.addEventListener('ac:select', recalc);
  body.addEventListener('click', (e) => {
    const button = e.target.closest('.order-line-del');
    if (!button) return;
    const row = button.closest('.order-line');
    const mark = row.querySelector('input[name$="-DELETE"]');
    mark.checked = true;
    mark.dispatchEvent(new Event('change', { bubbles: true }));   // для защиты несохранённых изменений
    row.classList.add('d-none');
    recalc();
  });
  recalc();
})();
