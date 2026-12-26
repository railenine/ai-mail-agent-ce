// Read a small XLSX sample locally. No parts are extracted to disk or rendered
// as markup. Only stored values of the first sheet are used, never formulas.
const limit = 4 * 1024 * 1024;
const decoder = new TextDecoder('utf-8', {fatal:true});
function requirePart(ok) {
  if (!ok) throw Error('Таблица не поддерживается для предварительного просмотра.');
}

export function parts(buffer) {
  const zip = new DataView(buffer);
  const u32 = offset => zip.getUint32(offset, true);
  const u16 = offset => zip.getUint16(offset, true);
  // Standard single-volume ZIP. Ignore unrelated media, links and embedded files.
  let end = buffer.byteLength - 22;
  const min = Math.max(0, end - 65535);
  while (end >= min && (u32(end) !== 0x06054b50 || end + 22 + u16(end+20) !== buffer.byteLength)) end--;
  requirePart(end >= min && !u32(end+4) && u16(end+10) <= 2048);
  let index = u32(end+16);
  requirePart(index + u32(end+12) === end);
  const files = new Map();
  for (let n=0; n<u16(end+10); n++) {
    requirePart(u32(index) === 0x02014b50);
    const length = u16(index+28);
    const name = decoder.decode(new Uint8Array(buffer, index+46, length));
    requirePart(!files.has(name));
    files.set(name, index);
    index += 46 + length + u16(index+30) + u16(index+32);
  }
  requirePart(index === end);
  return async (path, optional=false) => {
    const pos = files.get(path);
    if (pos == null && optional) return;
    requirePart(pos != null && !(u16(pos+8) & 1));
    const method = u16(pos+10), offset = u32(pos+42), length = u32(pos+24);
    requirePart(length <= limit && (method === 0 || method === 8) && u32(offset) === 0x04034b50);
    const start = offset + 30 + u16(offset+26) + u16(offset+28);
    const packed = new Uint8Array(buffer, start, u32(pos+20));
    let bytes = packed;
    if (method === 8) {
      const stream = new Blob([packed]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
      bytes = new Uint8Array(length);
      let used = 0;
      const reader = stream.getReader();
      try {
        for (;;) {
          const {value,done} = await reader.read();
          if (done) break;
          requirePart(used+value.length <= length);
          bytes.set(value,used);
          used += value.length;
        }
      } finally { await reader.cancel(); }
      requirePart(used === length);
    }
    requirePart(bytes.length === length);
    let crc = -1;
    for (const byte of bytes) {
      crc ^= byte;
      for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
    requirePart((~crc >>> 0) === u32(pos+16));
    const xml = decoder.decode(bytes);
    requirePart(!/<!DOCTYPE|<!ENTITY|<\?xml-stylesheet/i.test(xml));
    // Bound node count before parsing, independently of the visible sample.
    let nodes = 0;
    for (const ch of xml) if (ch === '<') requirePart(++nodes <= 150000);
    const doc = new DOMParser().parseFromString(xml,'application/xml');
    requirePart(!doc.getElementsByTagName('parsererror').length);
    return doc;
  };
}

const tags = (node,name) => node.getElementsByTagNameNS('*',name);
const maxRows = 100, maxColumns = 20;
export async function renderWorkbookPreview(buffer) {
  const part = parts(buffer);
  const workbook = await part('xl/workbook.xml');
  const sheet = tags(workbook,'sheet')[0];
  const id = sheet?.getAttribute('r:id');
  requirePart(id);
  const relations = await part('xl/_rels/workbook.xml.rels');
  const rel = Array.from(tags(relations,'Relationship')).find(node => node.getAttribute('Id') === id);
  const path = rel?.getAttribute('Target')?.replace(/^\/xl\//,'');
  requirePart(rel && !rel.hasAttribute('TargetMode') && /^worksheets\/[\w.-]+\.xml$/.test(path));
  const table = await part('xl/'+path);
  const strings = await part('xl/sharedStrings.xml',true);
  const shared = strings && tags(strings,'si');
  const cache = new Map();
  const rows = tags(table,'row');
  const output = document.createElement('table');
  output.className = 'file-grid';
  const caption = output.createCaption();
  caption.textContent = (sheet.getAttribute('name') || 'Лист 1') +
    ' · первые 100 строк данных и 20 столбцов · сохранённые значения без форматирования';
  let cells = 0, remaining = 200000;
  for (let i=0; i<Math.min(rows.length,maxRows) && remaining>0; i++) {
    const row = output.insertRow();
    const label = document.createElement('th');
    label.scope = 'row';
    label.textContent = String(Number(rows[i].getAttribute('r')) || i+1);
    row.append(label);
    let last = -1;
    for (const cell of rows[i].children) {
      if (cell.localName !== 'c') continue;
      const ref = cell.getAttribute('r');
      const col = ref ? /^[A-T]\d+$/.test(ref) ? ref.charCodeAt(0)-65 : maxColumns : row.cells.length-1;
      if (col >= maxColumns || remaining<=0) break;
      requirePart(col > last);
      last = col;
      while (row.cells.length <= col+1) row.insertCell();
      const type = cell.getAttribute('t');
      const value = tags(cell,'v')[0]?.textContent;
      let raw = value;
      if (type === 's') {
        requirePart(/^\d+$/.test(value) && shared?.[Number(value)]);
        const index = Number(value);
        if (!cache.has(index)) cache.set(index,shared[index].textContent.slice(0,2001));
        raw = cache.get(index);
      } else if (type === 'inlineStr') raw = tags(cell,'is')[0]?.textContent;
      if (raw == null && tags(cell,'f').length) raw = 'Нет сохранённого значения';
      const text = raw || '';
      const count = Math.min(remaining, 2000);
      row.cells[col+1].textContent = text.length > count ? text.slice(0,count)+'…' : text;
      remaining -= Math.min(count,text.length);
      cells++;
    }
  }
  requirePart(cells);
  if (remaining<=0) caption.textContent += ' · показана часть данных';
  return output;
}
