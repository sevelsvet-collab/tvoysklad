// Табличная часть документа (стиль МойСклад): нумерация, автострока,
// показ остатка/доступного, скидка в % или ₽, пересчёт сумм.
(function () {
  function money(n) {
    return (Math.round(n * 100) / 100).toLocaleString('ru-RU', {
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    });
  }
  function qtyFmt(n) {
    return n.toLocaleString('ru-RU', { maximumFractionDigits: 3 });
  }
  function num(el) {
    if (!el) return 0;
    return parseFloat(String(el.value).replace(/\s/g, '').replace(',', '.')) || 0;
  }
  function trimNum(n) {
    return String(parseFloat(n.toFixed(3)));
  }

  function rowHasProduct(tr) {
    var p = tr.querySelector('.line-product');
    return !!(p && p.value);
  }
  function isActiveRow(tr) {
    var del = tr.querySelector('input[type=checkbox][name$="-DELETE"]');
    return !tr.classList.contains('d-none') && !(del && del.checked);
  }
  function discountPercent(tr) {
    var d = tr.querySelector('.line-discount-value');
    return d ? (parseFloat(d.value) || 0) : 0;
  }
  function rowBase(tr) {
    return num(tr.querySelector('.line-qty')) * num(tr.querySelector('.line-price'));
  }

  function rowValues(tr) {
    var qty = num(tr.querySelector('.line-qty'));
    var priceEl = tr.querySelector('.line-price');
    var sumCell = tr.querySelector('.line-sum');
    var sum = 0;
    if (priceEl) {
      var pct = discountPercent(tr);
      sum = qty * num(priceEl) * (1 - pct / 100);
      if (sum < 0) sum = 0;
      if (sumCell) sumCell.textContent = money(sum);
    }
    return { qty: qty, sum: sum };
  }

  function recalc(root) {
    var totalSum = 0, totalQty = 0, count = 0;
    root.querySelectorAll('.line-row').forEach(function (tr) {
      var numEl = tr.querySelector('.line-num');
      if (!isActiveRow(tr) || !rowHasProduct(tr)) {
        if (numEl) numEl.textContent = '';
        return;
      }
      count += 1;
      if (numEl) numEl.textContent = count;
      var v = rowValues(tr);
      totalSum += v.sum; totalQty += v.qty;
    });
    var ts = root.querySelector('.total-sum'); if (ts) ts.textContent = money(totalSum);
    var tq = root.querySelector('.total-qty'); if (tq) tq.textContent = qtyFmt(totalQty);
    var tc = root.querySelector('.total-count'); if (tc) tc.textContent = count;
    showFreeRows(root);
    showVatNotice(root);
  }

  // Номера показанных строк с товаром, для которых test(tr) — истина
  function rowNumbers(root, test) {
    var found = [], number = 0;
    root.querySelectorAll('.line-row').forEach(function (tr) {
      if (!isActiveRow(tr) || !rowHasProduct(tr)) return;
      number += 1;
      if (test(tr)) found.push(number);
    });
    return found;
  }
  function rowsTitle(numbers) {
    return (numbers.length === 1 ? 'строке ' : 'строках ') + numbers.join(', ');
  }

  // ---------- Строки с нулевой стоимостью (счёт, отгрузка) ----------

  // Черновик с ними сохраняется, выставить счёт или провести отгрузку нельзя — те же правила,
  // что на сервере (apps/core/line_rules.py). Не изменённая строка проведённого документа
  // не пересматривается.
  function freeProblem(tr) {
    var price = tr.querySelector('.line-price');
    if (!price || price.value.trim() === '') return '';        // пустая цена: своя подсказка, сервер её не примет
    if (num(price) === 0) return 'Цена 0 ₽ — укажите цену';
    if (discountPercent(tr) >= 100) return 'Скидка 100 % — строка бесплатная';
    var sum = rowBase(tr) * (1 - discountPercent(tr) / 100);
    if (num(tr.querySelector('.line-qty')) > 0 && sum >= 0 && sum <= 0.005) return 'Сумма после округления — 0,00 ₽';
    return '';
  }
  function savedUnchanged(tr) {
    var mark = tr.querySelector('.line-num');
    if (!rowIsSaved(tr) || !mark.dataset.savedValues) return false;
    var saved = mark.dataset.savedValues.split('|').map(parseFloat);
    return num(tr.querySelector('.line-qty')) === saved[0] && num(tr.querySelector('.line-price')) === saved[1] &&
      Math.abs(discountPercent(tr) - saved[2]) < 0.0005;
  }
  function freeRow(root, tr) {
    return root.dataset.posted && savedUnchanged(tr) ? '' : freeProblem(tr);
  }
  // Ни одной позиции: пустые и удалённые строки не считаются. Старый документ, проведённый пустым, не трогаем.
  function noPositions(root) {
    return !root.dataset.wasEmpty && !rowNumbers(root, function () { return true; }).length;
  }
  function showFreeRows(root) {
    if (!root.dataset.freeAction) return;
    root.querySelectorAll('.line-row').forEach(function (tr) {
      var text = isActiveRow(tr) && rowHasProduct(tr) ? freeRow(root, tr) : '';
      var note = tr.querySelector('.line-free-note');
      tr.classList.toggle('table-warning', !!text && !tr.classList.contains('table-danger'));
      if (!text) { if (note) note.remove(); return; }
      if (!note) {
        note = document.createElement('div');
        note.className = 'line-free-note text-danger small mt-1';
        tr.querySelector('.line-price').parentElement.appendChild(note);
      }
      if (note.textContent !== text) note.textContent = text;
    });
    var rows = rowNumbers(root, function (tr) { return !!freeRow(root, tr); });
    var summary = root.querySelector('[data-free-summary]');
    var empty = noPositions(root);
    // пустая таблица — обычное начало нового документа: о ней говорит только отказ (guardFreeRows)
    var quiet = !root.dataset.saved && !summary.classList.contains('alert-danger');
    summary.classList.toggle('d-none', !rows.length && (!empty || quiet));
    if (!rows.length && !empty) { summary.classList.replace('alert-danger', 'alert-warning'); return; }
    if (empty) {
      summary.textContent = root.dataset.posted
        ? 'В проведённом документе должна остаться хотя бы одна позиция с указанной стоимостью.'
        : 'В документе нет ни одной позиции. Черновик сохранить можно, ' + root.dataset.freeAction +
          ' — нет: добавьте хотя бы одну позицию с указанной стоимостью.';
      return;
    }
    summary.textContent = 'Нулевая стоимость в ' + rowsTitle(rows) + '. ' + (root.dataset.posted
      ? 'Документ уже проведён — с такими изменениями он не сохранится: укажите цену.'
      : 'Черновик сохранить можно, ' + root.dataset.freeAction + ' — нет, пока не указана цена.');
  }

  // Кнопка, которая всё равно получит отказ, форму не отправляет: введённое остаётся на странице,
  // причина — перед глазами. Сервер проверяет то же самое сам.
  function guardFreeRows(root) {
    var form = root.closest('form');
    if (!form || !root.dataset.freeAction) return;
    form.addEventListener('click', function (e) {
      var button = e.target.closest && e.target.closest('button[type=submit]');
      if (!button || button.form !== form || button.name !== 'action') return;
      if (!root.dataset.posted && button.value !== 'save_post') return;
      var empty = noPositions(root);
      if (!empty && !rowNumbers(root, function (tr) { return !!freeRow(root, tr); }).length) return;
      e.preventDefault();
      e.stopPropagation();
      var summary = root.querySelector('[data-free-summary]');
      summary.classList.replace('alert-warning', 'alert-danger');
      showFreeRows(root);
      summary.scrollIntoView({ block: 'center' });
      if (empty) {                                            // сразу к выбору товара
        var row = lastActiveRow(root) || addRow(root, false), search = row.querySelector('.ac-input');
        if (search) search.focus({ preventScroll: true });
      }
    }, true);
  }

  // ---------- НДС из организации документа ----------

  // { charges: выставляет ли фирма НДС, rate: её ставка } для выбранной организации
  function orgVat(root) {
    var map = {};
    try { map = JSON.parse(root.dataset.orgVat || '{}'); } catch (e) { map = {}; }
    var select = document.querySelector('[name=' + (root.dataset.orgField || 'organization') + ']');
    var info = select && map[select.value];
    if (info) return info;
    var fallback = root.dataset.defaultVat || '20';
    return { charges: fallback !== 'none', rate: fallback };
  }

  // Ставка строки: неплательщик — «Без НДС», плательщик — ставка товара
  function lineVat(root, productVat) {
    var org = orgVat(root);
    if (!org.charges) return 'none';
    return productVat || org.rate;
  }

  function setRowVat(tr, rate) {
    var vatSel = tr.querySelector('select[name$="-vat_rate"]');
    if (vatSel && rate) vatSel.value = rate;
  }

  // Сохранённая строка с тем же товаром: цена, скидка и ставка НДС в ней — уже данные документа
  function rowIsSaved(tr) {
    var mark = tr.querySelector('.line-num');
    var product = tr.querySelector('.line-product');
    return !!(mark && mark.dataset.savedProduct && product && product.value === mark.dataset.savedProduct);
  }

  // Организация сменилась, а в сохранённых строках ставки прежние: программа их не меняет —
  // показывает, что не сходится, и предлагает заменить по кнопке
  function showVatNotice(root) {
    var notice = root.querySelector('[data-vat-notice]');
    if (!notice) return;
    var select = document.querySelector('[name=' + (root.dataset.orgField || 'organization') + ']');
    var org = orgVat(root);
    var changed = !!root.dataset.savedOrg && !!select && select.value !== root.dataset.savedOrg;
    var rows = !changed ? [] : rowNumbers(root, function (tr) {
      var vat = tr.querySelector('select[name$="-vat_rate"]');
      return rowIsSaved(tr) && !!vat && (vat.value === 'none') === !!org.charges;
    });
    notice.classList.toggle('d-none', !rows.length);
    if (!rows.length) { notice.textContent = ''; return; }
    notice.textContent = org.charges
      ? 'Новая организация выставляет НДС, а в ' + rowsTitle(rows) + ' указано «Без НДС». Программа ставки не меняла — проверьте их. '
      : 'Новая организация не выставляет НДС, а в ' + rowsTitle(rows) + ' указана ставка НДС. Так документ не сохранится: выберите «Без НДС» или верните прежнюю организацию. ';
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-link btn-sm p-0 align-baseline';
    button.textContent = org.charges ? 'Поставить ставки товаров' : 'Поставить «Без НДС»';
    button.addEventListener('click', function () {
      root.querySelectorAll('.line-row').forEach(function (tr) {
        if (!isActiveRow(tr) || !rowIsSaved(tr)) return;
        var vat = tr.querySelector('select[name$="-vat_rate"]');
        if ((vat.value === 'none') !== !!org.charges) return;
        setRowVat(tr, lineVat(root, tr.querySelector('.ac').dataset.productVat));
        vat.dispatchEvent(new Event('change', { bubbles: true }));       // для защиты несохранённых изменений
      });
      recalc(root);
    });
    notice.appendChild(button);
  }

  // Сменили организацию — ставки новых строк берутся по ней, сохранённые не меняются
  function applyOrgVat(root) {
    var org = orgVat(root);
    root.dataset.defaultVat = org.charges ? org.rate : 'none';
    root.querySelectorAll('.line-row').forEach(function (tr) {
      if (!isActiveRow(tr) || rowIsSaved(tr)) return;
      var ac = tr.querySelector('.ac');
      var productVat = ac && ac.dataset.productVat;
      setRowVat(tr, rowHasProduct(tr) ? lineVat(root, productVat) : root.dataset.defaultVat);
    });
    recalc(root);
  }

  // ---------- Остаток / Доступно ----------

  function warehouseSelect(root) {
    var name = root.dataset.warehouseField || 'warehouse';
    return document.querySelector('[name=' + name + ']');
  }

  function fillStockCell(el, val) {
    if (!el) return;
    if (val === null || val === undefined) { el.textContent = '—'; el.className = el.className.replace(/\btext-(danger|muted)\b/g, ''); return; }
    el.textContent = qtyFmt(val);
    el.classList.toggle('text-danger', val <= 0);
    el.classList.toggle('text-muted', val > 0);
  }

  function renderRowStock(tr, stock, available, unit) {
    var unitEl = tr.querySelector('.line-unit');
    if (unitEl && unit) unitEl.textContent = unit;
    fillStockCell(tr.querySelector('.line-available'), available === undefined ? stock : available);
    fillStockCell(tr.querySelector('.line-stock'), stock);
  }

  function refreshStocks(root) {
    var url = root.dataset.stockUrl;
    if (!url) return;
    var wh = warehouseSelect(root);
    var whId = wh && wh.value;
    // остаток — организации документа: товар других организаций на складе не её
    var org = document.querySelector('[name=' + (root.dataset.orgField || 'organization') + ']');
    var orgId = org && org.value;
    var rowsById = {};
    root.querySelectorAll('.line-row').forEach(function (tr) {
      var p = tr.querySelector('.line-product');
      if (isActiveRow(tr) && p && p.value) rowsById[p.value] = tr;
    });
    var ids = Object.keys(rowsById);
    if (!ids.length) return;
    fetch(url + '?ids=' + ids.join(',') + (whId ? '&warehouse=' + whId : '') + (orgId ? '&organization=' + orgId : ''))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        Object.keys(rowsById).forEach(function (pid) {
          var info = data.stock[pid];
          if (info) renderRowStock(rowsById[pid], info.stock, info.available, info.unit);
        });
      })
      .catch(function () {});
  }

  // ---------- Скидка (% ⇄ ₽) ----------

  function bindDiscount(tr, root) {
    var input = tr.querySelector('.line-discount-input');
    var hidden = tr.querySelector('.line-discount-value');
    var modeBtn = tr.querySelector('.line-discount-mode');
    if (!input || !hidden || !modeBtn) return null;

    function syncFromInput() {
      var v = parseFloat(input.value) || 0;
      if (v < 0) v = 0;
      if (modeBtn.dataset.mode === 'percent') {
        if (v > 100) v = 100;
        hidden.value = trimNum(v);
      } else {
        var base = rowBase(tr);
        var pct = base > 0 ? (v / base * 100) : 0;
        if (pct > 100) pct = 100;
        hidden.value = trimNum(pct);
      }
      recalc(root);
    }

    input.addEventListener('input', syncFromInput);
    modeBtn.addEventListener('click', function () {
      var base = rowBase(tr);
      var pct = parseFloat(hidden.value) || 0;
      if (modeBtn.dataset.mode === 'percent') {
        modeBtn.dataset.mode = 'money';
        modeBtn.textContent = '₽';
        input.value = (base * pct / 100).toFixed(2);
      } else {
        modeBtn.dataset.mode = 'percent';
        modeBtn.textContent = '%';
        input.value = trimNum(pct);
      }
    });

    // При изменении количества/цены: пересчитать процент (если скидка в ₽) и сумму
    return function onBaseChange() {
      if (modeBtn.dataset.mode === 'money') syncFromInput();
      else recalc(root);
    };
  }

  // ---------- Товар в строке: ссылка вместо поля ввода ----------

  // Выбранный товар показываем ссылкой на карточку, пустую строку — полем поиска.
  // Так название нельзя случайно «исправить» прямо в строке документа.
  function syncProductView(tr) {
    var view = tr.querySelector('.line-product-view');
    var input = tr.querySelector('.line-product-text');
    if (!view || !input) return;
    var chosen = rowHasProduct(tr);
    if (chosen) {
      var link = view.querySelector('.line-product-link');
      if (link && input.value) link.textContent = input.value;
    }
    view.classList.toggle('d-none', !chosen);
    input.classList.toggle('d-none', chosen);
  }

  function bindProductView(tr) {
    var input = tr.querySelector('.line-product-text');
    var change = tr.querySelector('.line-product-change');
    if (!input) return;
    if (change) change.addEventListener('click', function () {
      // «Заменить товар»: открываем поиск; прежний товар остаётся, пока не выбран новый
      tr.querySelector('.line-product-view').classList.add('d-none');
      input.classList.remove('d-none');
      input.value = '';
      input.focus();
    });
    input.addEventListener('blur', function () {
      // Ушли из поиска, ничего не выбрав, — возвращаем ссылку на прежний товар
      setTimeout(function () {
        if (document.activeElement !== input) syncProductView(tr);
      }, 200);
    });
    syncProductView(tr);
  }

  // ---------- Строка ----------

  // Цена строки: ручная не меняется при выборе товара (в том числе введённый 0);
  // подставленная и пустая заменяются ценой товара. Ненулевая цена с сервера
  // считается указанной пользователем: неизвестно, вводили её или нет.
  function priceIsUsers(price) {
    if (price.dataset.priceManual) return price.value.trim() !== '';
    if (price.dataset.priceAuto) return false;
    return !!parseFloat(price.value);
  }

  function applyProductPrice(price, item) {
    if (!price || item.price === undefined || item.price === null) return;
    if (priceIsUsers(price)) return;
    price.value = item.price;
    price.dataset.priceAuto = '1';
    delete price.dataset.priceManual;
  }

  // Замена товара в строке продажи (data-replace-price="product" у таблицы): цена
  // прежнего товара — и сохранённая, и введённая вручную — к новому не относится.
  // Берётся цена нового товара из того же источника, что и при выборе; 0 в карточке
  // не отличается от «цена не указана» — тогда поле пустое и подсказка: цену вводит
  // пользователь. Пустую цену не принимает сервер, 0 — только в черновике.
  function priceIsKnown(value) {
    return value !== undefined && value !== null && String(value).trim() !== '' && !!parseFloat(value);
  }

  function showPriceHint(tr, show) {
    var price = tr.querySelector('.line-price');
    var hint = tr.querySelector('.line-price-hint');
    if (!show) {
      if (hint) hint.remove();
      return;
    }
    if (!price || hint) return;
    hint = document.createElement('div');
    hint.className = 'line-price-hint text-danger small mt-1';
    hint.textContent = 'У товара не указана цена — введите цену';
    price.insertAdjacentElement('afterend', hint);
  }

  function applyReplacementPrice(tr, price, item) {
    if (!price) return;
    var known = priceIsKnown(item.price);
    price.value = known ? item.price : '';
    price.dataset.priceAuto = '1';
    delete price.dataset.priceManual;
    showPriceHint(tr, !known);
  }

  // ---------- Ожидание выбора товара (счёт, отгрузка) ----------

  // Подтверждённый выбор — товар, созданный в окне, или Enter в поиске до ответа —
  // приходит в строку с ответом сервера (autocomplete.js: ac:waiting / ac:settled).
  // До ответа в строке прежний товар: сохранение записало бы его с ценой, введённой
  // для нового. Пока выбор ждёт ответа, форма документа не отправляется; после ответа
  // пользователь сохраняет сам. При сбое или отмене цена строки возвращается к той,
  // что была до выбора.
  //
  // Ожидание ограничено сроком WAIT_LIMIT_MS: дольше выбор не ждёт — он отменяется,
  // как кнопкой «Отменить ожидание» в строке (она появляется, если ответ задерживается
  // дольше WAIT_SHOW_MS, или сразу при попытке сохранить). Опоздавший ответ на
  // отменённый выбор строку не меняет.
  var WAIT_LIMIT_MS = 30000;
  var WAIT_SHOW_MS = 1000;
  var WAIT_TEXT = 'Дождитесь завершения выбора товара или отмените ожидание в строке.';
  var WAIT_DONE_TEXT = 'Выбор товара закончен. Документ ещё не сохранён — проверьте строки и сохраните его.';

  // Почему выбор не попал в строку — под полем товара. Созданный в окне товар на сервере
  // уже есть: повторно его не создавать, а найти поиском.
  function waitEndText(info, outcome) {
    var created = info && info.created !== undefined;
    var name = created ? '«' + (info.created || '') + '» ' : '';
    var why = outcome === 'timeout' ? 'сервер не ответил за ' + (WAIT_LIMIT_MS / 1000) + ' секунд' : 'ожидание отменено';
    if (created) {
      return 'Товар ' + name + 'создан, но в строку не подставлен: ' + why + '. ' +
        'Перед повторным созданием проверьте каталог — найдите товар поиском по названию.';
    }
    return 'Выбор товара не завершён: ' + why + '. Строка не изменена.';
  }

  // «Ждём ответа сервера… Отменить ожидание» под полем товара. Кнопка отменяет только
  // то ожидание, при котором появилась: более новое — своя кнопка.
  function showWaitIndicator(tr, show) {
    var el = tr.querySelector('.line-wait');
    if (!show) {
      if (el) el.remove();
      return;
    }
    var ac = tr.querySelector('.ac');
    var op = ac && ac._ac && ac._ac.waiting;
    if (el || !op) return;
    el = document.createElement('div');
    el.className = 'line-wait small text-muted mt-1';
    var text = document.createElement('span');
    text.textContent = 'Ждём ответа сервера… ';
    var cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn-link btn-sm p-0 align-baseline line-wait-cancel';
    cancel.textContent = 'Отменить ожидание';
    cancel.addEventListener('click', function () {
      if (ac._ac.waiting !== op) return;
      tr.dataset.waitCancelled = String(op);   // отменил пользователь — объясняем, что вышло
      ac._ac.cancelWaiting('cancelled', op);
    });
    el.appendChild(text);
    el.appendChild(cancel);
    ac.insertAdjacentElement('afterend', el);
  }

  function rowWaiting(tr) {
    var ac = tr.querySelector('.ac');
    return isActiveRow(tr) && !!(ac && ac._ac && ac._ac.waiting);
  }

  function anyRowWaiting(root) {
    return Array.prototype.some.call(root.querySelectorAll('.line-row'), rowWaiting);
  }

  // Сообщение — под панелью действий формы, рядом с кнопками сохранения
  function waitMessage(form, create) {
    var el = form.querySelector('.doc-lines-wait');
    if (el || !create) return el;
    el = document.createElement('div');
    el.setAttribute('role', 'alert');
    var bar = form.querySelector('[type=submit][name=action]');
    while (bar && bar.parentElement !== form) bar = bar.parentElement;
    if (bar) bar.insertAdjacentElement('afterend', el);
    else form.insertAdjacentElement('afterbegin', el);
    return el;
  }

  function setWaitMessage(el, waiting) {
    el.className = 'doc-lines-wait alert py-2 px-3 small ' + (waiting ? 'alert-warning' : 'alert-info');
    el.textContent = waiting ? WAIT_TEXT : WAIT_DONE_TEXT;
  }

  // Сообщение показано после попытки сохранить. Ожидание закончилось — оно остаётся:
  // документ ещё не сохранён; началось новое — снова просит подождать
  function refreshWaitMessage(root) {
    var form = root.closest('form');
    var el = form && waitMessage(form, false);
    if (el) setWaitMessage(el, anyRowWaiting(root));
  }

  function guardSubmit(root) {
    var form = root.closest('form');
    if (!form) return;
    function saveButton(target) {
      var button = target && target.closest && target.closest('button[type=submit], input[type=submit]');
      return !!button && button.form === form;
    }
    function stop(e) {
      e.preventDefault();
      // Дальше событие не идёт: подсказки (autocomplete.js) не закроются по клику мимо —
      // это отменило бы выбор по Enter; dirty-form.js не снимет защиту от ухода со
      // страницы; submit-once.js не заблокирует кнопки
      e.stopPropagation();
      setWaitMessage(waitMessage(form, true), true);
      // В ждущих строках сразу видно, что ждём и как отменить
      root.querySelectorAll('.line-row').forEach(function (tr) {
        if (rowWaiting(tr)) showWaitIndicator(tr, true);
      });
    }
    // Кнопки сохранения (и Enter в поле формы — браузер нажимает кнопку сам) проверяются
    // в фазе захвата, раньше обработчиков клика на странице. Фокус при нажатии остаётся
    // где был: уход из поиска товара тоже закрыл бы подсказки.
    form.addEventListener('mousedown', function (e) {
      if (saveButton(e.target) && anyRowWaiting(root)) e.preventDefault();
    }, true);
    form.addEventListener('click', function (e) {
      if (saveButton(e.target) && anyRowWaiting(root)) stop(e);
    }, true);
    // Остальные пути отправки (requestSubmit из окна несохранённых изменений) — на submit
    form.addEventListener('submit', function (e) {
      if (anyRowWaiting(root)) stop(e);
    });
  }

  function showRestoredNote(tr, show) {
    var price = tr.querySelector('.line-price');
    var note = tr.querySelector('.line-price-restored');
    if (!show) {
      if (note) note.remove();
      return;
    }
    if (!price || note) return;
    note = document.createElement('div');
    note.className = 'line-price-restored text-muted small mt-1';
    note.textContent = 'Цена возвращена: новый товар в строку не подставлен';
    price.parentElement.appendChild(note);
  }

  function bindRow(tr, root) {
    var price = tr.querySelector('.line-price');
    var qty = tr.querySelector('.line-qty');
    var onBaseChange = bindDiscount(tr, root);
    bindProductView(tr);
    var replacePrice = root.dataset.replacePrice === 'product';
    var productField = tr.querySelector('.line-product');
    // Товар, который сейчас в строке: выбор другого — замена, того же — нет
    var lineProduct = productField ? productField.value : '';
    // Строка вернулась с ошибкой без цены (после замены) — подсказка остаётся
    if (replacePrice && lineProduct && price && price.value.trim() === '') showPriceHint(tr, true);

    // Товар может прийти позже, чем пользователь ушёл из поиска: созданный в окне —
    // по ответу сервера, выбор по Enter — по ответу поиска. Цену, введённую вручную
    // после ухода из поиска, такая подстановка не затирает. Порядок событий строки —
    // по счётчику: уход из поиска и ввод цены получают возрастающие номера.
    var step = 0, searchLeftAt = null, priceTypedAt = 0;
    var search = tr.querySelector('.line-product-text');
    if (search) {
      search.addEventListener('focus', function () { searchLeftAt = null; });
      search.addEventListener('blur', function () { searchLeftAt = ++step; });
    }
    function typedAfterLeavingSearch() {
      return searchLeftAt !== null && priceTypedAt > searchLeftAt &&
        !!price.dataset.priceManual && price.value.trim() !== '';
    }

    var ac = tr.querySelector('.ac');

    // Цена строки до подтверждённого выбора. Ожидание, вытесненное новым выбором, её
    // не меняет: возвращается цена до первого из них.
    var beforeWait = null;
    function priceState() {
      return {
        value: price.value, manual: price.dataset.priceManual, auto: price.dataset.priceAuto,
        hint: !!tr.querySelector('.line-price-hint'), typedAt: priceTypedAt,
      };
    }
    function setFlag(name, value) {
      if (value === undefined) delete price.dataset[name];
      else price.dataset[name] = value;
    }
    function restorePrice(state) {
      var changed = price.value !== state.value;
      price.value = state.value;
      setFlag('priceManual', state.manual);
      setFlag('priceAuto', state.auto);
      priceTypedAt = state.typedAt;
      showPriceHint(tr, state.hint);
      showRestoredNote(tr, changed);
      // Пользователь ещё в поле цены: следующий ввод заменит значение, а не допишет
      if (changed && document.activeElement === price) price.select();
      if (onBaseChange) onBaseChange(); else recalc(root);
    }
    // Срок ожидания и показ кнопки отмены — у каждого выбора свои: новый выбор
    // начинает их заново, старые таймеры снимаются.
    var limitTimer = null, showTimer = null;
    function clearWaitTimers() {
      clearTimeout(limitTimer);
      clearTimeout(showTimer);
      limitTimer = showTimer = null;
    }
    if (replacePrice && ac && price) {
      ac.addEventListener('ac:waiting', function (e) {
        var op = (e.detail || {}).op;
        if (!beforeWait) beforeWait = priceState();
        clearWaitTimers();
        showWaitIndicator(tr, false);
        if (ac._ac) ac._ac.clearError();     // сообщение о прежнем выборе к новому не относится
        showTimer = setTimeout(function () { showWaitIndicator(tr, true); }, WAIT_SHOW_MS);
        limitTimer = setTimeout(function () { ac._ac.cancelWaiting('timeout', op); }, WAIT_LIMIT_MS);
        refreshWaitMessage(root);
      });
      ac.addEventListener('ac:settled', function (e) {
        var detail = e.detail || {};
        var state = beforeWait;
        var byButton = detail.outcome === 'cancelled' && tr.dataset.waitCancelled === String(detail.op);
        delete tr.dataset.waitCancelled;
        beforeWait = null;
        clearWaitTimers();
        showWaitIndicator(tr, false);
        // Сбой, отмена, срок: в строке прежний товар — и цена прежняя, а не введённая для нового
        if (state && detail.outcome !== 'selected') restorePrice(state);
        // Срок вышел или ожидание отменили кнопкой — объясняем под полем товара. Уход из
        // поиска после Enter и удаление строки, как и раньше, — без сообщения.
        if ((byButton || detail.outcome === 'timeout') && isActiveRow(tr) && ac._ac) {
          ac._ac.showError(waitEndText(detail.info, detail.outcome));
        }
        refreshWaitMessage(root);
      });
    }

    if (ac) {
      ac.addEventListener('ac:label', function () { syncProductView(tr); });
      ac.addEventListener('ac:select', function (e) {
        showRestoredNote(tr, false);
        syncProductView(tr);
        var item = e.detail || {};
        var chosen = item.id === undefined || item.id === null ? '' : String(item.id);
        var replaced = replacePrice && lineProduct !== '' && chosen !== lineProduct;
        lineProduct = chosen;
        if (replaced && price && typedAfterLeavingSearch()) showPriceHint(tr, false);
        else if (replaced) applyReplacementPrice(tr, price, item);
        else applyProductPrice(price, item);
        searchLeftAt = null;
        if (qty && !parseFloat(qty.value)) qty.value = 1;
        // НДС: у неплательщика — «Без НДС», у плательщика — ставка товара
        ac.dataset.productVat = item.vat_rate || '';
        if (!rowIsSaved(tr)) setRowVat(tr, lineVat(root, item.vat_rate));     // тот же товар — прежняя ставка
        renderRowStock(tr, item.stock, item.available, item.unit);
        // как при вводе цены: скидка в рублях пересчитывается от новой суммы строки
        if (onBaseChange) onBaseChange(); else recalc(root);
        ensureTrailingRow(root, true);
      });
    }
    if (price) price.addEventListener('input', function () {
      price.dataset.priceManual = '1';
      delete price.dataset.priceAuto;
      priceTypedAt = ++step;
      showPriceHint(tr, false);
      showRestoredNote(tr, false);
    });
    [qty, price].forEach(function (el) {
      if (el) el.addEventListener('input', function () {
        if (onBaseChange) onBaseChange(); else recalc(root);
      });
    });
    var del = tr.querySelector('.line-del');
    if (del) del.addEventListener('click', function () {
      var chk = tr.querySelector('input[type=checkbox][name$="-DELETE"]');
      if (chk) {
        chk.checked = true;
        chk.dispatchEvent(new Event('change', { bubbles: true }));  // для защиты несохранённых изменений
      }
      tr.classList.add('d-none');
      recalc(root);
      // Строка удалена — её выбор больше не ждут (таймеры снимаются вместе с ожиданием):
      // опоздавший ответ строку не изменит
      if (replacePrice && ac && ac._ac) ac._ac.cancelWaiting('cancelled');
    });
  }

  function lastActiveRow(root) {
    var rows = root.querySelectorAll('.line-row');
    for (var i = rows.length - 1; i >= 0; i--) {
      if (isActiveRow(rows[i])) return rows[i];
    }
    return null;
  }

  function ensureTrailingRow(root, focus) {
    var last = lastActiveRow(root);
    if (!last || rowHasProduct(last)) return addRow(root, focus);
    return null;
  }

  function addRow(root, focus) {
    var tbody = root.querySelector('.lines-body');
    var totalForms = root.querySelector('input[name$="-TOTAL_FORMS"]');
    var tmpl = root.querySelector('.empty-form');
    var idx = parseInt(totalForms.value, 10);
    var tr = document.createElement('tr');
    tr.className = 'line-row';
    tr.innerHTML = tmpl.innerHTML.replace(/__prefix__/g, idx);
    // Проставляем НДС по умолчанию из организации
    var defaultVat = root.dataset.defaultVat;
    if (defaultVat) {
      var vatSel = tr.querySelector('select[name$="-vat_rate"]');
      if (vatSel) vatSel.value = defaultVat;
    }
    tbody.appendChild(tr);
    totalForms.value = idx + 1;
    bindRow(tr, root);
    if (window.initAutocomplete) window.initAutocomplete(tr);
    if (focus) {
      var search = tr.querySelector('.ac-input');
      if (search) search.focus();
    }
    recalc(root);
    return tr;
  }

  document.querySelectorAll('.doc-lines').forEach(function (root) {
    root.querySelectorAll('.line-row').forEach(function (tr) { bindRow(tr, root); });
    var addBtn = root.querySelector('.add-line');
    if (addBtn) addBtn.addEventListener('click', function () { addRow(root, true); });
    if (root.dataset.replacePrice === 'product') guardSubmit(root);
    guardFreeRows(root);
    root.addEventListener('change', function (e) {
      if (e.target.name && /-vat_rate$/.test(e.target.name)) showVatNotice(root);
    });
    ensureTrailingRow(root, false);
    recalc(root);
    refreshStocks(root);

    var wh = warehouseSelect(root);
    if (wh) wh.addEventListener('change', function () { refreshStocks(root); });
    // сервер отказал провести из-за позиций (sales/views.py: lines_anchor) — показываем, где исправить
    if (location.hash === '#doc-lines') root.classList.add('border', 'border-danger');

    var orgSelect = document.querySelector('[name=' + (root.dataset.orgField || 'organization') + ']');
    if (orgSelect) orgSelect.addEventListener('change', function () { applyOrgVat(root); refreshStocks(root); });
  });
})();
