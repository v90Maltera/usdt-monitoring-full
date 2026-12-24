const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('web/app.js', 'utf8');
const start = source.indexOf('const fmt = v => {');
const end = source.indexOf('\n  const date =', start);
assert.notEqual(start, -1, 'USDT formatter must exist');
assert.notEqual(end, -1, 'USDT formatter must end before date formatter');

const formatterSource = source.slice(start, end).replace(/^const fmt = /, '').replace(/;\\s*$/, '');
const fmt = vm.runInNewContext('(' + formatterSource + ')');

assert.equal(fmt('0.000001'), '0,000001');
assert.equal(fmt('1234567.890123'), '1 234 567,890123');
assert.equal(fmt('123.4'), '123,40');
assert.equal(fmt('1.230000'), '1,23');
assert.equal(fmt('-0.000001'), '-0,000001');

process.stdout.write('USDT frontend formatter: 5 assertions passed\\n');
