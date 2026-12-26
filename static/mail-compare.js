// Compare saved values only. Reuse the preview's bounded ZIP/XML reader,
// but never infer removals from the preview's truncated sample.
import {parts} from './mail-workbook.js?v=ce-070';

function check(ok, reason = 'Не удалось прочитать структуру XLSX.') {
  if (!ok) throw Error(reason);
}

const children = (node, tag) => Array.from(node.children).filter(el => el.localName === tag);
const first = (node, tag) => children(node, tag)[0];

function stringValue(node) {
  check(node);
  // Exclude phonetic annotations in shared strings.
  return Array.from(node.children, el => el.localName === 't' ? el.textContent :
    el.localName === 'r' ? first(el, 't')?.textContent : '').join('');
}

function saved(cell, strings) {
  const value = first(cell, 'v')?.textContent;
  const type = cell.getAttribute('t');
  if (type === 'inlineStr') return stringValue(first(cell, 'is'));
  if (type === 's') {
    check(/^\d+$/.test(value) && strings[Number(value)] !== undefined);
    return strings[Number(value)];
  }
  check(type !== 'e', 'В таблице есть ячейки с ошибками. Проверьте и пересохраните файл.');
  check(!type || ['n','str','b','d'].includes(type));
  check(value || !first(cell, 'f'), 'У формулы нет сохранённого значения. Пересчитайте и сохраните файл в Excel.');
  return value ?? '';
}

function column(index) {
  return (index < 26 ? '' : column(Math.floor(index / 26) - 1)) + String.fromCharCode(65 + index % 26);
}

function matrix(doc, strings) {
  const data = first(doc.documentElement, 'sheetData');
  check(data);
  const rows = [];
  let count = 0, chars = 0;
  for (const row of children(data, 'row')) {
    const number = Number(row.getAttribute('r') ?? rows.length + 1);
    check(Number.isInteger(number) && number > rows.length);
    check(number <= 5000, 'Лист выходит за пределы 5 000 строк.');
    while (rows.length < number) rows.push([]);
    const line = rows[number-1];
    for (const cell of children(row, 'c')) {
      const ref = cell.getAttribute('r') ?? column(line.length) + number;
      const match = /^([A-Z]{1,3})(\d+)$/.exec(ref);
      check(match && Number(match[2]) === number);
      const n = [...match[1]].reduce((i,c) => i*26 + c.charCodeAt(0)-64, 0);
      check(n > line.length);
      check(n <= 100 && ++count <= 30000, 'Предел сравнения — 100 столбцов и 30 000 ячеек на лист.');
      const text = saved(cell, strings);
      chars += text.length;
      check(text.length <= 4096 && chars <= 1000000, 'Слишком много текста в таблице для сравнения.');
      while (line.length < n-1) line.push('');
      line.push(text);
    }
  }
  return rows;
}

export async function readBook(buffer) {
  check(buffer.byteLength <= 8 * 1024 * 1024, 'Для сравнения нужен XLSX до 8 МиБ.');
  const part = parts(buffer);
  const workbook = await part('xl/workbook.xml');
  const sheets = first(workbook.documentElement, 'sheets');
  check(sheets);
  const entries = children(sheets, 'sheet');
  check(entries.length && entries.length <= 128, 'Для сравнения нужна книга с 1–128 листами.');
  const names = entries.map(el => el.getAttribute('name'));
  check(names.every(name => name?.trim() && name.length <= 128) && new Set(names).size === names.length);
  const relations = await part('xl/_rels/workbook.xml.rels');
  const links = children(relations.documentElement, 'Relationship');
  const shared = await part('xl/sharedStrings.xml', true);
  const strings = shared ? children(shared.documentElement, 'si').map(stringValue) : [];
  return {
    sheets: names,
    async read(index) {
      check(Number.isInteger(index) && entries[index]);
      const id = Array.from(entries[index].attributes).find(a => a.localName === 'id')?.value;
      const refs = links.filter(el => el.getAttribute('Id') === id);
      check(id && refs.length === 1);
      const path = refs[0].getAttribute('Target')?.replace(/^\/xl\//,'');
      check(!refs[0].hasAttribute('TargetMode') && /^worksheets\/[\w.-]+\.xml$/.test(path),
        'Выберите лист с таблицей без внешних ссылок на данные.');
      return matrix(await part('xl/'+path), strings);
    }
  };
}

const fields = {price:'Цена', moq:'MOQ', lead:'Срок поставки', currency:'Валюта'};
const trim = value => String(value ?? '').trim();
const normal = value => trim(value).normalize('NFKC').toLowerCase().replace(/\s+/g,' ');
const headerText = value => normal(value).replace(/[._\-()/]+/g,' ').replace(/\s+/g,' ').trim();
const incoterm = /\b(?:exw|fca|cpt|cip|dap|dpu|ddp|fas|fob|cfr|cif)\b/;
const priceWord = /\bprice\b|цена|стоимость|单价|价格/;
const currencyToken = /(?<![a-z])(?:usd|eur|gbp|rub|rmb|cny|jpy|hkd|twd|cad|aud|aed|kzt|inr|chf)(?![a-z])|руб|[₽€£元]/g;

function label(value) {
  if (!value || value.length > 256) return;
  const title = headerText(value);
  if (/^(артикул( товара)?|арт|код( товара)?|sku( code| id)?|product (code|id|sku)|item( code| no| number| #)?|part (no|number)|货号)$/.test(title)) return 'sku';
  if (/^(модель|model( no| number)?|型号|产品型号)$/.test(title)) return 'model';
  if (/^(валюта( цены)?|currency|currency code|币种|货币)$/.test(title)) return 'currency';
  if (/^(moq|m o q|мин(имальная)? партия|мин(имальный)? заказ|мин(имальное)? кол(ичество| во)|min(imum)? (order( quantity)?|qty)|起订量|最小订购量)( |,|$)/.test(title)) return 'moq';
  if (/^(срок(и)?|дата (отгрузки|поставки)|lead ?time|delivery( time| date| period)?|eta|etd|交期|交货期)( |,|$)/.test(title)) return 'lead';
  // A basis and named place can stand in for "Price". Ports and other
  // logistical fields may also mention that basis without containing a quote.
  if (incoterm.test(title)) {
    if (/\b(?:moq|delivery|lead time|currency|weight|date)\b/.test(title)) return;
    if (priceWord.test(title) || (incoterm.test(title.split(' ')[0]) && !/\b(?:port|place|terms?)\b/.test(title))) return 'price';
    return;
  }
  if (/^(цена|стоимость|((unit|usd|eur|cny|purchase|retail|list) )*price|单价|价格)( |,|$)/.test(title)) return 'price';
}

function catalog(table, version, warnings) {
  const isHeader = row => {
    const keys = row.map(label);
    return (keys.includes('sku') || keys.includes('model')) && keys.some(k => ['price','lead','moq'].includes(k));
  };
  const top = table.findIndex(isHeader);
  check(top >= 0, 'Версия '+version+' — нужен заголовок с артикулом и ценой, MOQ или сроком.');
  const cols = {};
  table[top].map(label).forEach((key, index) => {
    if (key) (cols[key] ??= []).push(index);
    else {
      const title = headerText(table[top][index]);
      if (incoterm.test(title) || priceWord.test(title)) warnings.push(
        'Версия '+version+' — возможный столбец цены '+column(index)+' «'+trim(table[top][index]).slice(0,256)+'» не сопоставлен.');
    }
  });
  // A supplier can list both the article number and the descriptive model.
  // Never silently match a model in one version against a SKU in another.
  const keyType = cols.sku ? 'sku' : 'model';
  cols.sku ??= cols.model;
  check(cols.sku.length === 1, 'Версия '+version+' — несколько столбцов артикула. Выберите лист с одним ключом.');
  const key = cols.sku[0];
  const items = new Map(), uncertain = [];
  for (let i=top+1; i<table.length; i++) {
    const row = table[i];
    if (!row.some(value => trim(value))) continue;
    if (isHeader(row)) {
      check(JSON.stringify(row.map(normal)) === JSON.stringify(table[top].map(normal)),
        'Версия '+version+' — на листе несколько разных заголовков. Разделите таблицы по листам.');
      continue;
    }
    const sku = trim(row[key]);
    const cell = col => ({ref:column(col)+(i+1),value:String(row[col] ?? '')});
    const item = {sku,cell,source:cell(key)};
    if (!sku || label(sku) === keyType) {
      uncertain.push(item);
      continue;
    }
    const token = normal(sku);
    if (!items.has(token)) items.set(token, []);
    items.get(token).push(item);
  }
  check(items.size || !uncertain.length, 'Версия '+version+' — не найдены позиции с артикулом.');
  if (uncertain.length) warnings.push('Версия '+version+' — строк без однозначного артикула: '+uncertain.length+'.');
  return {cols, keyType, items, uncertain, header:table[top]};
}

function currency(value) {
  const symbol = {руб:'RUB', '₽':'RUB', '€':'EUR', '£':'GBP', rmb:'CNY', '元':'CNY'};
  const codes = normal(value).match(currencyToken);
  return codes?.map(code => symbol[code] || code.toUpperCase()) ?? [];
}

function deliveryTerms(header) {
  const title = normal(header).replace(/_/g,' ');
  const basis = title.match(incoterm);
  if (!basis) return '';
  if (incoterm.test(title.slice(basis.index+basis[0].length))) return null;
  // Ignore price labels and currency, but preserve the named place. A missing
  // basis on one side also needs review. No shipping costs are inferred.
  return title.replace(currencyToken,' ').replace(/\b(?:unit|price)\b|цена|стоимость|单价|价格/g,' ')
    .replace(/[.$¥￥,():/\s]+/g,' ').trim();
}

function period(header) {
  const title=normal(header);
  if (/weeks?|недел|周/.test(title)) return 'нед.';
  if (/months?|месяц|个月/.test(title)) return 'мес.';
  if (/days?|дн[еяи.]|день|天/.test(title)) return 'дн.';
  if (/hours?|час|小时/.test(title)) return 'ч';
  return '';
}

function unit(side, item) {
  const price = item.cell(side.cols.price[0]);
  const title = side.header[side.cols.price[0]];
  const explicit = (side.cols.currency ?? []).map(item.cell).map(c => normal(c.value)).filter(Boolean);
  const codes = new Set([...currency(title), ...currency(price.value)]);
  for (const text of explicit) {
    const labels = currency(text);
    if (!labels.length) codes.add(/^[a-z]{3}$/.test(text) && !incoterm.test(text) ? text.toUpperCase() : '?');
    else for (const code of labels) codes.add(code);
  }
  // Bare symbols can represent several currencies. Don't assume USD or CNY.
  if (!codes.size && /[$¥￥]/.test(title+price.value)) codes.add('?');
  return codes.size > 1 ? '?' : codes.values().next().value;
}

// Compare decimal strings exactly, without lossy conversion to floating point.
function comparable(value) {
  const str = trim(value);
  return /^-?\d+\.\d+$/.test(str) ? str.replace(/0+$/, '').replace(/\.$/, '') : str;
}

export function compareSheets(left, right) {
  const warnings = [], rows = [];
  const a = catalog(left, 1, warnings), b = catalog(right, 2, warnings);
  check(a.keyType === b.keyType, 'Несовместимые ключи. В одной версии артикул, в другой только модель.');
  if (a.keyType === 'model') warnings.push('Артикул не найден. Позиции сопоставлены по модели.');
  const emit = (sku, field, status, before, after) => rows.push({sku, field, status, before, after});
  function unmatched(group, status, first) {
    for (const item of group) emit(item.sku || 'Без артикула', 'Артикул', status,
      first ? item.source : null, first ? null : item.source);
  }
  unmatched(a.uncertain,'ambiguous',true);
  unmatched(b.uncertain,'ambiguous',false);
  const keys = Object.keys(fields).filter(key => a.cols[key] || b.cols[key]);
  for (const key of keys) {
    if (!a.cols[key] || !b.cols[key]) warnings.push(fields[key]+' — столбец есть только в одной версии.');
    if (a.cols[key]?.length > 1 || b.cols[key]?.length > 1) warnings.push(fields[key]+' — несколько подходящих столбцов.');
  }
  const changes = new Set();
  let unknown = false, unclearCurrency = false, unclearTerms = false;
  if (a.cols.price?.length === 1 && b.cols.price?.length === 1) {
    const first = a.header[a.cols.price[0]], last = b.header[b.cols.price[0]];
    const oldTerms = deliveryTerms(first), newTerms = deliveryTerms(last);
    unclearTerms = oldTerms === null || oldTerms !== newTerms;
    if (unclearTerms) warnings.push('Условия поставки несопоставимы: «'+first+'» → «'+last+'». Цены не пересчитывались.');
  }
  for (const key of new Set([...a.items.keys(), ...b.items.keys()])) {
    const old = a.items.get(key) ?? [], current = b.items.get(key) ?? [];
    const x = old[0], y = current[0];
    if (old.length > 1 || current.length > 1) {
      unmatched(old,'duplicate',true);
      unmatched(current,'duplicate',false);
    } else if (!x || !y) {
      // A missing SKU on the opposite side could be this item.
      const uncertain = (x ? b : a).uncertain.length;
      unmatched(x ? old : current, uncertain ? 'ambiguous' : x ? 'removed' : 'added', !!x);
    } else if (x.sku !== y.sku) {
      emit(x.sku,'Артикул','ambiguous',x.source,y.source);
    } else {
      const start = rows.length;
      for (const name of keys) {
        const first = (a.cols[name] ?? []).map(x.cell), last = (b.cols[name] ?? []).map(y.cell);
        let field = fields[name];
        if (![...first, ...last].some(cell => trim(cell.value))) continue;
        if (first.length !== 1 || last.length !== 1) {
          for (const cell of first) emit(x.sku, field, 'ambiguous', cell, null);
          for (const cell of last) emit(x.sku, field, 'ambiguous', null, cell);
          continue;
        }
        const before = first[0], after = last[0];
        let status = comparable(before.value) === comparable(after.value) ? 'same' : 'changed';
        if (name === 'lead') {
          const leftUnit=period(a.header[a.cols.lead[0]]), rightUnit=period(b.header[b.cols.lead[0]]);
          if (leftUnit!==rightUnit) {
            status='ambiguous';
            field+=' ('+(leftUnit||'?')+' → '+(rightUnit||'?')+')';
          } else if (leftUnit) field+=' ('+leftUnit+')';
        }
        if (name === 'price') {
          const one = unit(a,x), two = unit(b,y);
          if (one === '?' || two === '?') {
            status = 'ambiguous';
            unclearCurrency = true;
          } else if (one !== two) {
            status = 'currency';
            const change = (one || 'не указана')+' → '+(two || 'не указана');
            changes.add(change);
            field += ' ('+change+')';
          } else if (!one) unknown = true;
          else field += ' ('+one+')';
          if (unclearTerms) status = 'ambiguous';
        }
        if (name === 'currency' && status !== 'same') status = 'currency';
        emit(x.sku, field, status, before, after);
      }
      if (rows.length === start) emit(x.sku, 'Артикул', 'ambiguous', x.source, y.source);
    }
  }
  if (changes.size) warnings.push('Валюта различается ('+[...changes].slice(0,4).join(', ')+'). Цены не пересчитывались.');
  if (unknown) warnings.push('Валюта не указана в обеих версиях. Сопоставлены только сохранённые значения.');
  if (unclearCurrency) warnings.push('Валюту цены нельзя определить однозначно. Проверьте обозначения валюты.');
  return {rows, warnings};
}
