const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const esbuild = require('esbuild');

function harness(apiPost) {
  const values = [];
  let cursor = 0;
  const react = {
    useState(initial) {
      const index = cursor++;
      if (!(index in values)) values[index] = initial;
      return [values[index], value => { values[index] = typeof value === 'function' ? value(values[index]) : value; }];
    },
    useRef(initial) {
      const index = cursor++;
      if (!(index in values)) values[index] = { current: initial };
      return values[index];
    },
  };
  const jsx = (type, props) => ({ type, props: props || {} });
  const source = fs.readFileSync(path.join(__dirname, '../src/pages/BotChatPage.tsx'), 'utf8');
  const code = esbuild.transformSync(source, { loader: 'tsx', format: 'cjs', jsx: 'automatic' }).code;
  const modules = { react, 'react/jsx-runtime': { jsx, jsxs: jsx }, '../api/client': { apiPost } };
  const loaded = { exports: {} };
  let sequence = 0;
  new Function('require', 'module', 'exports', 'crypto', code)(
    name => modules[name], loaded, loaded.exports, { getRandomValues: buffer => buffer.fill(++sequence) },
  );
  function render() {
    cursor = 0;
    return loaded.exports.BotChatPage({ onOpenVerify() {} });
  }
  function find(node, predicate) {
    if (!node || typeof node !== 'object') return null;
    if (predicate(node)) return node;
    const children = node.props?.children;
    for (const child of Array.isArray(children) ? children.flat(Infinity) : [children]) {
      const found = find(child, predicate);
      if (found) return found;
    }
    return null;
  }
  function typeMessage(text) {
    find(render(), node => node.type === 'textarea').props.onChange({ target: { value: text } });
  }
  function sendButton() {
    return find(render(), node => node.type === 'button' && node.props.children === '发送消息');
  }
  return { typeMessage, sendButton };
}

test('same-render duplicate sends share one admission and one POST', async () => {
  const calls = [];
  let complete;
  const page = harness(async (_url, payload) => {
    calls.push(payload);
    return await new Promise(resolve => { complete = resolve; });
  });
  page.typeMessage('hello');
  const button = page.sendButton();
  const first = button.props.onClick();
  await button.props.onClick();
  assert.equal(calls.length, 1);
  complete({ reply: 'answer', favor_level: 'player', favor: 0, favor_delta: 0, verify_hints: [] });
  await first;
});

test('explicit identical retry keeps the key after lost response; successful new turns get new keys', async () => {
  const calls = [];
  const page = harness(async (_url, payload) => {
    calls.push(payload);
    if (calls.length === 1) throw new Error('response lost');
    return { reply: 'answer', favor_level: 'player', favor: 0, favor_delta: 0, verify_hints: [] };
  });
  for (let count = 0; count < 3; count++) {
    page.typeMessage('same payload');
    await page.sendButton().props.onClick();
  }
  assert.equal(calls[0].request_id, calls[1].request_id);
  assert.notEqual(calls[1].request_id, calls[2].request_id);
});
