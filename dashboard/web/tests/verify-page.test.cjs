const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const ts = require('typescript');

function harness(streamFailure = false, postFailure = false, listFailure = false, reconnectFailure = false, reportFailure = false) {
  const slots = [];
  let index = 0;
  let starts = 0;
  let listCalls = 0;
  const streams = [];
  const jsx = (type, props) => ({ type, props: props || {} });
  const exports = {};
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/pages/VerifyPage.tsx'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX }
  }).outputText;
  const modules = {
    react: {
      useEffect() {},
      useState(initial) {
        const slot = index++;
        if (!(slot in slots)) slots[slot] = initial;
        return [slots[slot], value => { slots[slot] = typeof value === 'function' ? value(slots[slot]) : value; }];
      }
    },
    'react/jsx-runtime': { jsx, jsxs: jsx },
    '../api/client': {
      apiGet: async url => {
        if (url === '/api/verify/latest-report' && reportFailure) throw new Error('report unavailable');
        listCalls++;
        if (listFailure) throw new Error('list unavailable');
        if (postFailure) return [{ run_id: 'unrelated-run', status: 'uncompleted' }];
        return [];
      },
      apiPost: async () => {
        starts++;
        if (postFailure === 'rejected') throw Object.assign(new Error('readonly'), { status: 403 });
        if (postFailure === true || (postFailure === 'second' && starts === 2)) throw new Error('response lost');
        return { run_id: 'retained-run', audit_status: 'failed', warning: 'audit persistence failed' };
      },
      getToken: () => 'fixture-token'
    }
  };
  vm.runInNewContext(code, {
    exports, require: name => modules[name], TextDecoder,
    fetch: async url => {
      streams.push(url);
      if (streamFailure && streams.length === 1) throw new Error('lost connection');
      if (reconnectFailure === 'http' && streams.length > 1) return new Response('', { status: 503 });
      if (reconnectFailure && streams.length > 1) throw new Error('reconnect lost connection');
      const line = streams.length === 1 ? '[dashboard] stream time limit reached; reconnect for output and completion status' : '[dashboard] verification exited with code 0';
      return new Response('data: accepted output\n\ndata: ' + line + '\n\n');
    }
  });
  function render() { index = 0; return exports.VerifyPage(); }
  function nodes(node) {
    if (!node || typeof node !== 'object') return [];
    const children = [node.props?.children].flat(Infinity);
    return [node, ...children.flatMap(nodes)];
  }
  function button(label) { return nodes(render()).find(node => node.type === 'button' && node.props.children === label).props; }
  function buttonAt(position) { return nodes(render()).filter(node => node.type === 'button')[position].props; }
  function output() { return nodes(render()).filter(node => node.type === 'pre').map(node => node.props.children).join('\n'); }
  return { button, buttonAt, output, streams, starts: () => starts, listCalls: () => listCalls };
}

for (const failed of [false, true]) {
  test('retains run ID and reconnects without another POST after ' + (failed ? 'network failure' : 'stream limit'), async () => {
    const page = harness(failed);
    await page.buttonAt(0).onClick();
    assert.equal(page.starts(), 1);
    assert.equal(page.buttonAt(1).disabled, false);
    if (!failed) assert.match(page.output(), /audit persistence failed/);
    else assert.match(page.output(), /任务 ID 已保留/);
    await page.buttonAt(1).onClick();
    assert.equal(page.starts(), 1);
    assert.deepEqual(page.streams, ['/api/verify/runs/retained-run/events', '/api/verify/runs/retained-run/events']);
    assert.equal(page.output().split('accepted output').length - 1, 1);
    assert.match(page.output(), /verification exited with code 0/);
  });
}

test('lost POST response never adopts an unrelated concurrent run or replays', async () => {
  const page = harness(false, true);
  await page.buttonAt(0).onClick();
  assert.equal(page.starts(), 1);
  assert.equal(page.buttonAt(1).disabled, true);
  assert.match(page.output(), /任务状态未知/);
  assert.equal(page.listCalls(), 1);
  assert.deepEqual(page.streams, []);
  await page.button('选择此任务').onClick();
  assert.equal(page.buttonAt(1).disabled, false);
  await page.buttonAt(1).onClick();
  assert.deepEqual(page.streams, ['/api/verify/runs/unrelated-run/events']);
  assert.equal(page.starts(), 1);
});

test('unavailable discovery never prevents POST and is a separate inspection failure', async () => {
  const page = harness(false, false, true);
  await page.buttonAt(0).onClick();
  assert.equal(page.starts(), 1);
  assert.deepEqual(page.streams, ['/api/verify/runs/retained-run/events']);
  await page.buttonAt(2).onClick();
  assert.match(page.output(), /任务列表暂时不可用/);
  assert.equal(page.starts(), 1);
});

test('a new unknown submission clears the prior accepted ID before recovery', async () => {
  const page = harness(false, 'second');
  await page.buttonAt(0).onClick();
  assert.equal(page.buttonAt(1).disabled, false);
  await page.buttonAt(0).onClick();
  assert.equal(page.starts(), 2);
  assert.equal(page.buttonAt(1).disabled, true);
  assert.match(page.output(), /任务状态未知/);
  assert.deepEqual(page.streams, ['/api/verify/runs/retained-run/events']);
});

test('unknown POST and unavailable list keep no reconnect ID and no replay', async () => {
  const page = harness(false, true, true);
  await page.buttonAt(0).onClick();
  assert.equal(page.starts(), 1);
  assert.equal(page.buttonAt(1).disabled, true);
  assert.match(page.output(), /任务状态未知/);
  assert.match(page.output(), /任务列表暂时不可用/);
  assert.deepEqual(page.streams, []);
});

test('a received rejection is definitive and never discovers or replays a run', async () => {
  const page = harness(false, 'rejected');
  await page.buttonAt(0).onClick();
  assert.equal(page.starts(), 1);
  assert.equal(page.listCalls(), 0);
  assert.equal(page.buttonAt(1).disabled, true);
  assert.match(page.output(), /提交被拒绝 \(403\)/);
  assert.doesNotMatch(page.output(), /状态未知/);
  assert.deepEqual(page.streams, []);
});

for (const failure of ['network', 'http']) {
  test(`${failure} reconnect failure keeps the selected run and previous output`, async () => {
    const page = harness(false, false, false, failure);
    await page.buttonAt(0).onClick();
    await page.buttonAt(1).onClick();
    assert.equal(page.buttonAt(1).disabled, false);
    assert.match(page.output(), /accepted output/);
    assert.match(page.output(), /audit persistence failed/);
    assert.match(page.output(), /Reconnect failed; the run is still selected/);
    assert.equal(page.starts(), 1);
    assert.deepEqual(page.streams, ['/api/verify/runs/retained-run/events', '/api/verify/runs/retained-run/events']);
  });
}

test('report loading failure does not claim that a completed output stream was interrupted', async () => {
  const page = harness(false, false, false, false, true);
  await page.buttonAt(0).onClick();
  assert.match(page.output(), /accepted output/);
  assert.match(page.output(), /latest report could not be loaded/);
  assert.match(page.output(), /最新报告暂时不可用/);
  assert.doesNotMatch(page.output(), /output connection interrupted/);
  assert.equal(page.starts(), 1);
});
