import subprocess
import shutil
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = ROOT / "dashboard" / "web"


RUNTIME_CHECK = r'''
const fs = require('fs');
const esbuild = require('esbuild');

function check(condition, message) {
  if (!condition) throw new Error(message);
}

function compile(path, loader) {
  return esbuild.transformSync(fs.readFileSync(path, 'utf8'), {
    loader,
    format: 'cjs',
    target: 'es2020',
    jsx: 'automatic',
  }).code;
}

function loadModule(code, modules) {
  const module = { exports: {} };
  const requireModule = (name) => modules[name] || new Proxy({}, {
    get: (_target, property) => String(property),
  });
  new Function('require', 'module', 'exports', code)(requireModule, module, module.exports);
  return module.exports;
}

function createHooks() {
  const values = [];
  let cursor = 0;
  let firstRender = true;
  const effects = [];
  const react = {
    useRef(initial) {
      const index = cursor++;
      if (!(index in values)) values[index] = { current: initial };
      return values[index];
    },
    useState(initial) {
      const index = cursor++;
      if (!(index in values)) values[index] = initial;
      return [values[index], (next) => {
        values[index] = typeof next === 'function' ? next(values[index]) : next;
      }];
    },
    useEffect(effect) {
      if (firstRender) effects.push(effect);
    },
  };
  return {
    react,
    render(component) {
      cursor = 0;
      const tree = component();
      if (firstRender) {
        firstRender = false;
        effects.splice(0).forEach((effect) => effect());
      }
      return tree;
    },
  };
}

const jsxRuntime = {
  jsx: (type, props) => ({ type, props: props || {} }),
  jsxs: (type, props) => ({ type, props: props || {} }),
  Fragment: 'Fragment',
};

function findElementWithText(node, text) {
  if (!node || typeof node !== 'object') return null;
  if (node.props && node.props.children === text) return node;
  const children = node.props && node.props.children;
  const entries = Array.isArray(children) ? children : [children];
  for (const child of entries) {
    const found = findElementWithText(child, text);
    if (found) return found;
  }
  return null;
}

function findElementByType(node, type) {
  if (!node || typeof node !== 'object') return null;
  if (node.type === type) return node;
  const children = node.props && node.props.children;
  const entries = Array.isArray(children) ? children : [children];
  for (const child of entries) {
    const found = findElementByType(child, type);
    if (found) return found;
  }
  return null;
}

async function tick() {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

async function main() {
  const listeners = {};
  global.localStorage = {
    values: { arteta_dashboard_token: 'expired-token' },
    getItem(key) { return this.values[key] || null; },
    setItem(key, value) { this.values[key] = String(value); },
    removeItem(key) { delete this.values[key]; },
  };
  global.Event = class Event { constructor(type) { this.type = type; } };
  global.window = {
    addEventListener(type, handler) { (listeners[type] || (listeners[type] = [])).push(handler); },
    removeEventListener(type, handler) {
      listeners[type] = (listeners[type] || []).filter((item) => item !== handler);
    },
    dispatchEvent(event) { (listeners[event.type] || []).forEach((handler) => handler(event)); },
  };
  let fetchResponse = { status: 200, json: async () => ({ ok: true, data: { token: 'fresh-token' } }) };
  global.fetch = async () => fetchResponse;

  const client = loadModule(compile('src/api/client.ts', 'ts'), {});
  fetchResponse = { status: 409, ok: false, json: async () => ({ detail: '档案已被更新，请重新加载后保存。' }) };
  let conflict = '';
  await client.apiPost('/api/groups/g1/users/u1/profile', {}).catch(error => { conflict = error.message; });
  check(conflict === '档案已被更新，请重新加载后保存。', 'profile conflict must surface FastAPI detail');
  fetchResponse = { status: 200, ok: true, json: async () => ({ ok: true, data: { token: 'fresh-token' } }) };
  const loginHooks = createHooks();
  let successfulLogins = 0;
  const login = loadModule(compile('src/pages/LoginPage.tsx', 'tsx'), {
    react: loginHooks.react,
    'react/jsx-runtime': jsxRuntime,
    '../api/client': client,
  });
  let loginTree = loginHooks.render(() => login.LoginPage({ onLogin: () => { successfulLogins += 1; } }));
  findElementByType(loginTree, 'input').props.onChange({ target: { value: 'correct-password' } });
  loginTree = loginHooks.render(() => login.LoginPage({ onLogin: () => { successfulLogins += 1; } }));
  await findElementByType(loginTree, 'form').props.onSubmit({ preventDefault() {} });
  check(localStorage.getItem('arteta_dashboard_token') === 'fresh-token', 'successful login must save its token');
  check(successfulLogins === 1, 'successful login must enter the dashboard exactly once');

  const failedLoginHooks = createHooks();
  let failedLoginCallbacks = 0;
  const failedLogin = loadModule(compile('src/pages/LoginPage.tsx', 'tsx'), {
    react: failedLoginHooks.react,
    'react/jsx-runtime': jsxRuntime,
    '../api/client': client,
  });
  fetchResponse = { status: 401, json: async () => ({ ok: false }) };
  let failedLoginTree = failedLoginHooks.render(() => failedLogin.LoginPage({ onLogin: () => { failedLoginCallbacks += 1; } }));
  findElementByType(failedLoginTree, 'input').props.onChange({ target: { value: 'wrong-password' } });
  failedLoginTree = failedLoginHooks.render(() => failedLogin.LoginPage({ onLogin: () => { failedLoginCallbacks += 1; } }));
  await findElementByType(failedLoginTree, 'form').props.onSubmit({ preventDefault() {} });
  failedLoginTree = failedLoginHooks.render(() => failedLogin.LoginPage({ onLogin: () => { failedLoginCallbacks += 1; } }));
  check(failedLoginCallbacks === 0, 'failed login must not enter the dashboard');
  check(JSON.stringify(failedLoginTree).includes('UNAUTHORIZED'), 'failed login must render an error');

  client.setToken('fresh-token');
  const appHooks = createHooks();
  const app = loadModule(compile('src/App.tsx', 'tsx'), {
    react: appHooks.react,
    'react/jsx-runtime': jsxRuntime,
    './api/client': client,
    './pages/LoginPage': { LoginPage: 'LoginPage' },
  });
  let appTree = appHooks.render(app.App);
  check(appTree.type === 'main', 'App must start on the launch page');
  findElementWithText(appTree, '开始').props.onClick();
  appTree = appHooks.render(app.App);
  check(appTree.type === 'LoginPage', 'launch action must show LoginPage');
  appTree.props.onLogin();
  appTree = appHooks.render(app.App);
  check(appTree.type === 'Shell', 'successful login callback must show Shell');
  fetchResponse = { status: 401, json: async () => ({ ok: false }) };
  await client.apiGet('/api/config/providers').catch((error) => {
    check(error.message === 'UNAUTHORIZED', '401 must reject as unauthorized');
  });
  check(!localStorage.getItem('arteta_dashboard_token'), '401 must clear the stale token');
  appTree = appHooks.render(app.App);
  check(appTree.type === 'LoginPage', '401 must return App to LoginPage');

  let calls = 0;
  const configClient = {
    apiGet: async () => {
      calls += 1;
      if (calls === 1) throw new Error('provider endpoint unavailable');
      return [{ id: 'magpie', label: 'Magpie', description: 'text route', model: 'group/artetabot' }];
    },
    apiPost: async (path, payload) => {
      check(path === '/api/config/providers/magpie/test', 'test must use the read-only endpoint');
      check(Object.keys(payload).length === 0, 'test must not send configuration values');
      return { provider: 'magpie', ok: true, duration_ms: 8 };
    },
  };
  const configHooks = createHooks();
  const config = loadModule(compile('src/pages/ConfigPage.tsx', 'tsx'), {
    react: configHooks.react,
    'react/jsx-runtime': jsxRuntime,
    '../api/client': configClient,
    '../components/ConfirmDialog': { ConfirmDialog: 'ConfirmDialog' },
  });
  configHooks.render(config.ConfigPage);
  await tick();
  let configTree = configHooks.render(config.ConfigPage);
  check(JSON.stringify(configTree).includes('provider endpoint unavailable'), 'load failure must be rendered');
  const retry = findElementWithText(configTree, '刷新');
  check(retry && typeof retry.props.onClick === 'function', 'load failure must provide retry action');
  retry.props.onClick();
  await tick();
  configTree = configHooks.render(config.ConfigPage);
  check(JSON.stringify(configTree).includes('Magpie'), 'retry must render recovered provider data');
  check(!findElementByType(configTree, 'input'), 'connectivity page must not contain key inputs');
  findElementWithText(configTree, '测试连通性').props.onClick();
  await tick();
  configTree = configHooks.render(config.ConfigPage);
  check(JSON.stringify(configTree).includes('连接成功'), 'successful probe must render its result');
  configClient.apiPost = async () => { throw new Error('HTTP 503'); };
  findElementWithText(configTree, '测试连通性').props.onClick();
  await tick();
  configTree = configHooks.render(config.ConfigPage);
  check(JSON.stringify(configTree).includes('HTTP 503'), 'failed probe must display the error');
  check(!JSON.stringify(configTree).includes('连接成功'), 'failed retest must clear stale success');
}

main().catch((error) => {
  console.error(error.stack || error);
  process.exit(1);
});
'''


def _run_frontend_check(source):
    if shutil.which("node") is None:
        pytest.skip("Node.js is required for Dashboard frontend runtime checks")
    esbuild_probe = subprocess.run(
        ["node", "-e", "require.resolve('esbuild')"],
        cwd=str(WEB_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    if esbuild_probe.returncode != 0:
        pytest.skip("Dashboard frontend dependencies are required for runtime checks")
    result = subprocess.run(
        ["node", "-e", source],
        cwd=str(WEB_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_dashboard_frontend_runtime_auth_and_config_recovery():
    _run_frontend_check(RUNTIME_CHECK)


def test_pending_profile_save_cannot_replace_a_different_users_editor():
    harness, _, _ = RUNTIME_CHECK.partition("async function main() {")
    _run_frontend_check(harness + r'''
async function main() {
  const hooks = createHooks();
  const requests = [];
  let completeFirstSave;
  const userDetail = (id, text) => ({
    user_id: id, personality_profile: { personality: text }, recent_messages: [], nicknames: [],
  });
  const client = {
    apiGet: async path => {
      if (path === '/api/groups') return [{ group_id: 'g1' }];
      if (path.endsWith('/users')) return [{ user_id: 'u1', nickname: 'First' }, { user_id: 'u2', nickname: 'Second' }];
      return path.endsWith('/u1') ? userDetail('u1', 'first profile') : userDetail('u2', 'second profile');
    },
    apiPost: async (path, payload) => {
      requests.push({ path, payload });
      if (path.endsWith('/u1/profile')) {
        return new Promise(resolve => { completeFirstSave = resolve; });
      }
      return userDetail('u2', 'second profile');
    },
  };
  const { GroupsPage } = loadModule(compile('src/pages/GroupsPage.tsx', 'tsx'), {
    react: hooks.react, 'react/jsx-runtime': jsxRuntime, '../api/client': client,
  });
  const render = () => hooks.render(GroupsPage);
  const containsText = (node, label) => node === label ||
    Boolean(node?.props && [node.props.children].flat(Infinity).some(child => containsText(child, label)));
  const findNode = (node, match) => {
    if (!node || typeof node !== 'object') return undefined;
    if (match(node)) return node;
    return [node.props?.children].flat(Infinity).map(child => findNode(child, match)).find(Boolean);
  };
  const clickRow = (tree, label) => findNode(tree, node => node.type === 'button' && containsText(node, label)).props.onClick();
  render();
  await tick();
  await clickRow(render(), '群号 g1');
  await clickRow(render(), 'First');
  const staleSave = clickRow(render(), '保存档案');
  await clickRow(render(), 'Second');
  completeFirstSave(userDetail('u1', 'stale first profile'));
  await staleSave;
  const tree = render();
  check(findNode(tree, node => node.type === 'textarea').props.value === 'second profile', 'stale response replaced the selected profile');
  await clickRow(tree, '保存档案');
  check(requests[1].path.endsWith('/u2/profile'), 'save did not target the selected user');
  check(requests[1].payload.base_profile.personality === 'second profile', 'save used another user’s baseline');
  check(requests[1].payload.profile.personality === 'second profile', 'save used another user’s profile');
}
main().catch(error => { console.error(error.stack); process.exit(1); });
''')
