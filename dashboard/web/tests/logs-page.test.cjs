const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const ts = require('typescript');

test('renders an unavailable alert when the log API rejects', async () => {
  const slots = [];
  let index = 0;
  let effect;
  let requests = 0;
  const jsx = (type, props) => ({ type, props: props || {} });
  const exports = {};
  const sourcePath = path.join(__dirname, '../src/pages/LogsPage.tsx');
  const code = ts.transpileModule(fs.readFileSync(sourcePath, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX }
  }).outputText;
  vm.runInNewContext(code, {
    exports,
    require: name => name === 'react/jsx-runtime'
      ? { jsx, jsxs: jsx }
      : name === 'react'
        ? {
          useEffect(callback) { effect = callback; },
          useMemo(callback) { return callback(); },
          useState(initial) {
            const slot = index++;
            if (!(slot in slots)) slots[slot] = initial;
            return [slots[slot], value => { slots[slot] = typeof value === 'function' ? value(slots[slot]) : value; }];
          }
          }
        : name === '../api/client'
          ? { apiGetWithHeaders: async () => { requests++; throw new Error('private storage path'); } }
          : (() => { throw new Error('unexpected module: ' + name); })()
  });

  function render() {
    index = 0;
    return exports.LogsPage();
  }

  function nodes(node) {
    if (!node || typeof node !== 'object') return [];
    const children = [node.props?.children].flat(Infinity);
    return [node, ...children.flatMap(nodes)];
  }

  render();
  await effect();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests, 1);
  const alert = nodes(render()).find(node => node.props?.role === 'alert');
  assert.ok(alert);
  assert.match(alert.props.children, /Log storage is unavailable/);
  assert.doesNotMatch(alert.props.children, /private storage path/);
});

test('shows when the bounded log listing omits files', async () => {
  const slots = [];
  let index = 0;
  let effect;
  const jsx = (type, props) => ({ type, props: props || {} });
  const exports = {};
  const sourcePath = path.join(__dirname, '../src/pages/LogsPage.tsx');
  const code = ts.transpileModule(fs.readFileSync(sourcePath, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX }
  }).outputText;
  const modules = {
    'react/jsx-runtime': { jsx, jsxs: jsx },
    react: {
      useEffect(callback) { effect = callback; },
      useMemo(callback) { return callback(); },
      useState(initial) {
        const slot = index++;
        if (!(slot in slots)) slots[slot] = initial;
        return [slots[slot], value => { slots[slot] = typeof value === 'function' ? value(slots[slot]) : value; }];
      }
    },
    '../api/client': {
      apiGet: async () => ({ name: 'arteta_bot.log', lines: ['line'] }),
      apiGetWithHeaders: async () => ({
        data: [{ name: 'arteta_bot.log', size: 1, mtime: 1 }],
        headers: new Headers({ 'X-Logs-Truncated': 'true' })
      })
    }
  };
  vm.runInNewContext(code, { exports, require: name => modules[name] });
  function render() {
    index = 0;
    return exports.LogsPage();
  }
  function nodes(node) {
    if (!node || typeof node !== 'object') return [];
    const children = [node.props?.children].flat(Infinity);
    return [node, ...children.flatMap(nodes)];
  }
  render();
  await effect();
  await new Promise(resolve => setImmediate(resolve));
  const notice = nodes(render()).find(node => node.props?.role === 'status');
  assert.match(notice.props.children, /bounded directory scan/);
});
