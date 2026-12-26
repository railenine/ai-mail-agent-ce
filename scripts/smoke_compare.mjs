// Run directly with Node 22+ and Chromium, or reuse the synthetic workbook.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {pathToFileURL} from 'node:url';
import {crc32, deflateRawSync} from 'node:zlib';
import {startBrowser} from './bench_navigation_browser.mjs';

function zip(entries) {
  const local = [], central = [];
  let offset = 0;
  for (const [path, text] of Object.entries(entries)) {
    const name = Buffer.from(path), raw = Buffer.from(text);
    const packed = deflateRawSync(raw);
    const head = Buffer.alloc(30);
    head.writeUInt32LE(0x04034b50);
    head.writeUInt16LE(20,4);
    head.writeUInt16LE(8,8);
    head.writeUInt32LE(crc32(raw),14);
    head.writeUInt32LE(packed.length,18);
    head.writeUInt32LE(raw.length,22);
    head.writeUInt16LE(name.length,26);
    local.push(head,name,packed);
    const item = Buffer.alloc(46);
    item.writeUInt32LE(0x02014b50);
    item.writeUInt16LE(20,4);
    head.copy(item,6,4,30);
    item.writeUInt32LE(offset,42);
    central.push(item,name);
    offset += head.length + name.length + packed.length;
  }
  const end = Buffer.alloc(22), directory = Buffer.concat(central);
  end.writeUInt32LE(0x06054b50);
  end.writeUInt16LE(central.length/2,8);
  end.writeUInt16LE(central.length/2,10);
  end.writeUInt32LE(directory.length,12);
  end.writeUInt32LE(offset,16);
  return Buffer.concat([...local,directory,end]);
}

const escape = text => String(text).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
function sheet(table) {
  return '<worksheet><sheetData>'+table.map((row,i) => '<row r="'+(i+1)+'">'+row.map((v,j) => {
    const ref = String.fromCharCode(65+j)+(i+1);
    if (v == null) return '';
    return typeof v === 'number' ? '<c r="'+ref+'"><v>'+v+'</v></c>' :
      '<c r="'+ref+'" t="inlineStr"><is><t>'+escape(v)+'</t></is></c>';
  }).join('')+'</row>').join('')+'</sheetData></worksheet>';
}

function parts(name, second) {
  return {
    'xl/workbook.xml':'<workbook xmlns:r="urn:rel"><sheets><sheet name="'+escape(name)+'" r:id="a"/>'+
      (second ? '<sheet name="Прайс 2" r:id="b"/>' : '')+'</sheets></workbook>',
    'xl/_rels/workbook.xml.rels':'<Relationships><Relationship Id="a" Target="worksheets/sheet1.xml"/>'+
      '<Relationship Id="b" Target="/xl/worksheets/sheet2.xml"/></Relationships>'
  };
}

export function workbook(matrix, name='Прайс', secondMatrix=null) {
  const entries = parts(name, secondMatrix);
  entries['xl/worksheets/sheet1.xml'] = sheet(matrix);
  if (secondMatrix) entries['xl/worksheets/sheet2.xml'] = sheet(secondMatrix);
  return zip(entries);
}

async function test(chrome) {
  const title = ['Артикул','Цена, USD','MOQ','Срок поставки'];
  const old = [['Прайс'], title, ['A',15,20,7], ['B',42], ['C',22], ['C',23], ['E',3], ['N5',19]];
  const current = [['SKU','Lead Time','Unit Price (USD)','Min order quantity'],
    ['D',9,18,50], ['A',8,21,30], ['C',null,23], ['E',null,'3.00'], ['n5',null,19]];
  const file = workbook(old, 'Прайс №1', current);
  const formula = '<row r="7"><c r="A7" t="s"><v>0</v></c><c r="AA7"><f>8+1</f><v>9</v></c></row>';
  const manual = xml => zip({...parts('Лист'), 'xl/sharedStrings.xml':'<sst><si><t>&lt;br&gt;</t></si></sst>',
    'xl/worksheets/sheet1.xml':'<worksheet><sheetData>'+xml+'</sheetData></worksheet>'});
  const fixtures = new Map([
    ['/price',file], ['/formula',manual(formula)], ['/nocache',manual(formula.replace('<v>9</v>',''))],
    ['/sparse',manual('<row r="5001"/>')], ['/bad',Buffer.alloc(64)],
    ['/dtd',manual('<!DOCTYPE fake>')], ['/over',manual(' '.repeat(4194304))]
  ]);
  const quote = (heading,price='18.50',moq=100) =>
    [['Item No',heading,'MOQ'],['TEST-001',price,moq]];
  const changed = heading => [quote(heading),quote(heading,'19.25')];
  const withCurrency = (code,price) => [['Item No','FOB NINGBO','Currency'],['TEST-001',price,code]];
  const original = 'Price FOB Ningbo CNY';
  const quotes = {
    fob:changed('FOB NINGBO'), suffix:changed('FOB NINGBO Price'),
    prefix:changed('Price FOB Ningbo'), cny:changed('Price CNY'),
    mixed:[quote('FOB NINGBO Price'),quote('FOB NINGBO Price','19.25',150)],
    port:[quote(original),quote('Price FOB Shanghai CNY')],
    basis:[quote('Price EXW Ningbo CNY'),quote(original)],
    spacing:[quote(original),quote('  price  FoB  NINGBO   cny ')],
    different:[quote(original),quote('FOB NINGBO Price USD')],
    omitted:[quote('FOB NINGBO'),quote(original)],
    conflict:changed('FOB Ningbo CNY USD'),
    explicitCurrency:[withCurrency('CNY','18.50'),withCurrency('CNY','19.25')],
    notCurrency:[withCurrency('FOB','18.50'),withCurrency('FOB','19.25')],
    notPrice:[quote('Currency','CNY'),quote('Currency','USD')],
    multiple:[[['Item No','FOB NINGBO','Price EXW','MOQ'],['TEST-001','18.50','17.25',100]],quote(original)],
    uncertain:changed('FOB/CIF Ningbo Price'),
    unsupported:changed('FOB Port'),
    unrecognized:changed('Ningbo_FOB_USD'),
    exact:[quote('Price CNY','18.500000000000001'),quote('Price CNY','18.500000000000002')],
    moq:[[['Item No','MOQ'],['TEST-001',100]],[['Item No','MOQ'],['TEST-001',150]]]
  };
  for (const [key,[a,b]] of Object.entries(quotes)) fixtures.set('/quotes/'+key,workbook(a,'A',b));
  const server = createServer(async (req,res) => {
    const path = new URL(req.url,'http://fixture.invalid').pathname;
    if (path === '/') return res.end('<!doctype html><title>XLSX</title>');
    if (fixtures.has(path)) return res.end(fixtures.get(path));
    if (path === '/static/mail-workbook.js' || path === '/static/mail-compare.js') {
      res.writeHead(200, {'Content-Type':'text/javascript; charset=utf-8'});
      return res.end(await readFile(new URL('..'+path,import.meta.url)));
    }
    res.writeHead(404);
    res.end();
  });
  let browser;
  try {
    server.listen(0,'127.0.0.1');
    await once(server,'listening');
    const {port} = server.address();
    browser = await startBrowser(chrome,port,{width:390,height:850},8000);
    const page = await browser.page();
    await page.navigate('http://127.0.0.1:'+port+'/');
    const check = async keys => {
      const {readBook, compareSheets} = await import('/static/mail-compare.js');
      const read = async url => readBook(await (await fetch(url)).arrayBuffer());
      const book = await read('/price');
      const table = await book.read(0), after = await book.read(1);
      const formula = await (await read('/formula')).read(0);
      const compared = {};
      for (const key of keys) {
        const pair = await read('/quotes/'+key);
        compared[key] = compareSheets(await pair.read(0),await pair.read(1));
      }
      const rejected = [];
      for (const name of ['bad','sparse','dtd','over','nocache']) {
        try { await (await read('/'+name)).read(0); } catch { rejected.push(name); }
      }
      const compare = (a,b) => compareSheets([a,['x',5,4]],[b,['x',6,5]]).rows[0].status;
      let blocked=false;
      try {
        compareSheets([['SKU','Price','Lead time'],['A',1,2],['SKU','Lead time','Price'],['B',2,1]],table);
      } catch(e) {blocked=e.message.includes('заголовков');}
      return {blocked,compared,period:compare(['SKU','Lead time (weeks)'],['SKU','Lead time (days)']),
        names:book.sheets,table,rows:compareSheets(table,after).rows,rejected,formula,
        explicit:compare(['SKU','Model','Price'],['SKU','Model','Price']),
        currency:compare(['SKU','Price USD'],['SKU','Price EUR']),
        missing:compare(['SKU','MOQ'],['SKU','Price']),
        unclear:compare(['SKU','Price USD','Price EUR'],['SKU','Price USD'])};
    };
    const result = await page.command('Runtime.evaluate',
      {expression:'('+check+')('+JSON.stringify(Object.keys(quotes))+')',awaitPromise:true,returnByValue:true});
    assert(!result.exceptionDetails, result.exceptionDetails?.exception?.description);
    const {names,table,rows,rejected,formula:cells,currency,missing,unclear,explicit} = result.result.value;
    assert.deepEqual(names,['Прайс №1','Прайс 2']);
    assert.deepEqual(table,old.map(row=>row.map(String)));
    assert.deepEqual(cells[6],['<br>', ...Array(25).fill(''), '9']);
    assert.deepEqual(rejected,['bad','sparse','dtd','over','nocache']);
    assert(result.result.value.blocked);
    assert.equal(result.result.value.period,'ambiguous');
    assert.equal(explicit,'changed');
    assert.equal(currency,'currency');
    assert.equal(missing,'ambiguous');
    assert.equal(unclear,'ambiguous');
    assert.deepEqual(rows.filter(r=>r.sku==='A').map(r=>[r.status,r.before.ref,r.after.ref]),
      [['changed','B3','C3'],['changed','C3','D3'],['changed','D3','B3']]);
    assert.deepEqual(rows.filter(r=>r.status==='duplicate').map(r=>r.before?.ref || r.after.ref),['A5','A6','A4']);
    assert.equal(rows.find(r=>r.sku==='B').status,'removed');
    assert.equal(rows.find(r=>r.sku==='D').status,'added');
    assert.equal(rows.find(r=>r.sku==='E').status,'same');
    assert.equal(rows.find(r=>r.sku==='N5').status,'ambiguous');
    const {compared} = result.result.value;
    for (const key of ['fob','suffix','prefix','cny','mixed','port','basis','spacing','different','omitted','conflict','uncertain','exact']) {
      const {rows,warnings} = compared[key];
      const [price,moq] = rows;
      assert.equal(rows.length,2,key+' must compare both price and MOQ');
      assert.match(price.field,/^Цена/);
      assert.deepEqual(price.before,{ref:'B2',value:quotes[key][0][1][1]});
      assert.deepEqual(price.after,{ref:'B2',value:quotes[key][1][1][1]});
      assert.deepEqual(moq,{sku:'TEST-001',field:'MOQ',status:key==='mixed'?'changed':'same',
        before:{ref:'C2',value:'100'},after:{ref:'C2',value:key==='mixed'?'150':'100'}});
      if (['fob','suffix','prefix','mixed'].includes(key)) {
        assert.equal(price.field,'Цена');
        assert.equal(price.status,'changed');
        assert.match(warnings.join(' '),/Валюта не указана/);
      } else if (['different','omitted'].includes(key)) {
        assert.equal(price.status,'currency');
        assert.match(warnings.join(' '),/Валюта различается/);
        assert.doesNotMatch(warnings.join(' '),/условия поставки/i);
      } else if (key==='conflict') {
        assert.equal(price.status,'ambiguous');
        assert.match(warnings.join(' '),/валют/i);
      } else if (['port','basis','uncertain'].includes(key)) {
        assert.equal(price.status,'ambiguous');
        assert.match(warnings.join(' '),/условия поставки.*несопоставимы/i);
        for (const sheet of quotes[key]) assert(warnings.join(' ').includes(sheet[0][1]));
      } else {
        assert.equal(price.field,'Цена (CNY)');
        assert.equal(price.status,key==='spacing'?'same':'changed');
        assert.deepEqual(warnings,[]);
      }
    }
    assert.match(compared.multiple.warnings.join(' '),/несколько подходящих столбцов/);
    assert.deepEqual(compared.multiple.rows.map(r=>[r.status,r.before?.ref || r.after.ref]),
      [['ambiguous','B2'],['ambiguous','C2'],['ambiguous','B2'],['same','D2']]);
    assert.match(compared.unsupported.warnings.join(' '),/FOB Port/);
    assert.match(compared.unrecognized.warnings.join(' '),/Ningbo_FOB_USD/);
    assert.deepEqual(compared.explicitCurrency.rows.map(r=>[r.field,r.status]),
      [['Цена (CNY)','changed'],['Валюта','same']]);
    assert.deepEqual(compared.explicitCurrency.warnings,[]);
    assert.equal(compared.notCurrency.rows[0].status,'ambiguous');
    assert.equal(compared.notCurrency.rows[0].field,'Цена');
    assert.match(compared.notCurrency.warnings.join(' '),/валют/i);
    assert.deepEqual(compared.notPrice.rows.map(r=>[r.field,r.status]),[['MOQ','same'],['Валюта','currency']]);
    assert.deepEqual(compared.moq.warnings,[]);
    assert.deepEqual(compared.moq.rows.map(r=>[r.field,r.status]),[['MOQ','changed']]);
    console.log(Object.keys(quotes).length+' synthetic quote pairs: price, MOQ, currency, delivery terms and precision OK');
    assert.equal(page.counts.blockedHttpDestinations,0);
    console.log('XLSX reader, exact source addresses, changed fields, ambiguity and limits OK');
  } finally {
    await browser?.close();
    server.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await test(process.argv[2]);
