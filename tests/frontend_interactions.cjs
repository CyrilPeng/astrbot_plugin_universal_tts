'use strict';

// Offline interaction tests: run the unmodified view against a DOM/bridge fixture.
// The fixture models the controls we exercise, not layout or browser permissions.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const view = resolve(__dirname, '../views/engines');
const app = readFileSync(resolve(view, 'app.js'), 'utf8');
const markup = readFileSync(resolve(view, 'index.html'), 'utf8');
const tick = () => new Promise(done => setImmediate(done));

class Control {
  constructor(tag, doc) {
    Object.assign(this, { tag, doc, children: [], events: {}, dataset: {}, style: {},
      classList: { toggle() {} }, disabled: false, value: '' });
  }
  set innerHTML(value) { assert.equal(value, ''); this.replaceChildren(); }
  replaceChildren(...nodes) { this.children = nodes; }
  appendChild(node) { this.children.push(node); return node; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(type, fn) { (this.events[type] ??= []).push(fn); }
  emit(type) { return Promise.all((this.events[type] || []).map(fn => fn({ target: this }))); }
  click() { if (!this.disabled) return this.emit('click'); }
  showModal() { this.open = true; }
  close() { this.open = false; return this.emit('close'); }
  focus() { this.doc.activeElement = this; }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) { const found = child.find(predicate); if (found) return found; }
    return null;
  }
  querySelector(selector) {
    const [, name] = /^\[name="([\w-]+)"\]$/.exec(selector);
    return this.find(node => node.name === name);
  }
}

const template = { items: { instance_name: { type: 'string' }, model: { type: 'string' },
  api_base: { type: 'string', default: 'https://voice.invalid/v1' },
  voice_sample_name: { type: 'string' } } };
const sample = name => ({ name, path: 'files/voice_clone_samples/' + name, exists: true });
function fixture() {
  const data = { rev: 1, calls: [], accepted: [], samples: [sample('one.wav')],
    engines: ['A', 'B'].map(instance_name => ({ __template_key: 'fixture', instance_name,
      model: 'initial', voice_sample_name: 'one.wav' })) };
  const token = () => 'v' + data.rev;
  const samples = () => ({ token: token(), samples: structuredClone(data.samples) });
  const snapshot = () => ({ token: token(), templates: { fixture: template }, engines: structuredClone(data.engines) });
  const bridge = {
    ready: async () => {},
    async apiGet(route) {
      if (route === 'engines') return snapshot();
      if (route === 'samples') return samples();
      throw Error('unexpected GET ' + route);
    },
    async apiPost(route, payload) {
      data.calls.push({ route, ...structuredClone(payload) });
      if (payload.token !== token()) throw Error('配置已被其他方式修改，请刷新后重试');
      data.accepted.push(route);
      if (route === 'engines/reorder') data.engines = payload.order.map(i => data.engines[i]);
      else if (route === 'engines/save') data.engines[payload.index] = structuredClone(payload.engine);
      else if (route === 'samples/rename') data.samples = data.samples.map(s => s.path === payload.path ? sample(payload.new_name) : s);
      else if (route === 'samples/delete') data.samples = data.samples.filter(s => s.path !== payload.path);
      else throw Error('unexpected accepted request: ' + route);
      data.rev++;
      return route.startsWith('engines/') ? snapshot() : { ...samples(), name: payload.new_name };
    },
    async upload(route, file) {
      assert.equal(route, 'samples/upload');
      data.samples.push(sample(file.name)); data.rev++;
      return { ...samples(), name: file.name };
    },
  };
  return { data, bridge };
}

async function windowFor(bridge) {
  const doc = {};
  doc.createElement = tag => new Control(tag, doc);
  doc.body = doc.createElement('body');
  const ids = new Map(Array.from(markup.matchAll(/<([\w-]+)\b[^>]*?\bid="([\w-]+)"[^>]*>/g),
    ([, tag, id]) => [id, doc.createElement(tag)]));
  doc.getElementById = id => ids.get(id);
  const context = { document: doc, window: { AstrBotPluginView: bridge }, CSS: { escape: String }, setTimeout };
  await vm.runInNewContext('"use strict";\n' + app, context, { filename: 'app.js' });
  const id = doc.getElementById;
  const button = (row, caption) => {
    const node = row.find(n => n.tag === 'button' && n.textContent === caption);
    assert.ok(node, 'missing button: ' + caption); return node;
  };
  return { id, doc, button, row: n => id('list').children[n],
    field: name => id('fields').querySelector(`[name="${name}"]`) };
}

for (const first of ['btn-save', 'btn-preview']) {
  test(`two windows: ${first} rejects the opening revision; retry keeps the draft`, async () => {
    const { data, bridge } = fixture();
    const [firstView, second] = await Promise.all([windowFor(bridge), windowFor(bridge)]);
    const { id, button, row, field } = firstView;
    await button(row(0), '编辑').click();
    assert.equal(field('api_base').value, 'https://voice.invalid/v1');
    const typed = field('model'); typed.value = 'unsaved';
    await second.button(second.row(0), '↓').click();
    await id(first).click(); await tick();
    assert.equal(data.calls.at(-1).token, 'v1');
    assert.equal(data.calls.at(-1).route, first === 'btn-save' ? 'engines/save' : 'engines/test');
    assert.equal(id('editor').open, true);
    assert.match(id('editor-error').textContent, /重新打开/);
    assert.equal(field('model'), typed); assert.equal(typed.value, 'unsaved');
    assert.ok(id('btn-save').disabled && id('btn-preview').disabled);
    const attempts = data.calls.length;
    await id('btn-save').click(); await id('btn-preview').click(); await tick();
    assert.equal(data.calls.length, attempts);
    assert.deepEqual(data.accepted, ['engines/reorder']);
    await id('btn-close').click();
    await button(row(1), '编辑').click();
    field('model').value = 'confirmed';
    await id('btn-save').click();
    assert.equal(data.calls.at(-1).token, 'v2');
    assert.equal(data.calls.at(-1).index, 1);
    assert.equal(data.engines[0].model, 'initial');
    assert.equal(data.engines[1].model, 'confirmed');
  });
}

test('a new list arriving in the same window freezes the old draft before submission', async () => {
  const { data, bridge } = fixture();
  const { id, button, row, field } = await windowFor(bridge);
  const post = bridge.apiPost;
  let finish;
  bridge.apiPost = async (route, payload) => {
    const response = await post(route, payload);
    return route === 'engines/reorder' ? new Promise(done => { finish = () => done(response); }) : response;
  };
  const pending = button(row(0), '↓').click();
  await tick();
  await button(row(0), '编辑').click();
  const typed = field('model'); typed.value = 'keep this';
  finish(); await pending;
  assert.equal(id('editor').open, true);
  assert.equal(field('model'), typed); assert.equal(typed.value, 'keep this');
  assert.match(id('editor-error').textContent, /重新打开/);
  assert.ok(id('btn-save').disabled && id('btn-preview').disabled);
  await id('btn-save').click(); await id('btn-preview').click();
  assert.deepEqual(data.calls.map(c => c.route), ['engines/reorder']);
});

for (const success of [true, false]) {
  test(`late sample lookup (${success ? 'success' : 'error'}) preserves typing, focus and selection`, async () => {
    const { data, bridge } = fixture();
    const { id, button, row, field, doc } = await windowFor(bridge);
    const originalGet = bridge.apiGet;
    let finish;
    bridge.apiGet = route => route !== 'samples' ? originalGet(route) : new Promise((ok, fail) => {
      finish = () => success ? ok({ token: 'v1', samples: [sample('two.wav')] }) : fail(Error('offline'));
    });
    await button(row(0), '编辑').click();
    const typed = field('model'); typed.value = 'keep this'; typed.focus();
    const select = field('voice_sample_name'); assert.equal(select.value, 'one.wav');
    finish(); await tick();
    assert.equal(doc.activeElement, typed); assert.equal(field('model'), typed);
    assert.equal(field('voice_sample_name'), select); assert.equal(select.value, 'one.wav');
    assert.equal(select.children.some(option => option.value === 'two.wav'), success);
    await id('btn-save').click();
    assert.equal(data.engines[0].model, 'keep this');
    assert.equal(data.engines[0].voice_sample_name, 'one.wav');
  });
}

test('upload, rename and delete an unused sample without refreshing the page', async () => {
  const { data, bridge } = fixture();
  const { doc, id, button } = await windowFor(bridge);
  await id('tab-samples-btn').click();
  await id('btn-upload-sample').click();
  const picker = doc.body.find(n => n.type === 'file');
  picker.files = [{ name: 'fresh.wav' }]; await picker.emit('change');
  const lastRow = () => id('samples-list').children.at(-1);
  await button(lastRow(), '重命名').click();
  lastRow().find(n => n.tag === 'input').value = 'renamed.wav';
  await button(lastRow(), '保存').click();
  const pending = button(lastRow(), '删除').click();
  assert.equal(id('confirm').open, true);
  await id('confirm-ok').click(); await pending;
  assert.deepEqual(data.calls.map(c => [c.route, c.token]), [['samples/rename', 'v2'], ['samples/delete', 'v3']]);
  assert.deepEqual(data.samples.map(s => s.name), ['one.wav']);
});
