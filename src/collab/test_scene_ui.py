"""场景与工具组前端 UI 契约及轻量行为回归测试（Python 3.9 标准库，不启动真实服务）。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import List, Optional

UI_HTML_PATH = Path(__file__).resolve().parent / "overlay" / "ui.html"


def _extract_script(html: str) -> str:
    matches = re.findall(r"<script>([\s\S]*?)</script>", html)
    if not matches:
        raise AssertionError("ui.html 缺少 <script> 标签")
    return matches[-1]


class TestSceneUIStaticContract(unittest.TestCase):
    """验证 ui.html 的静态结构、安全约束与场景契约字段。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = UI_HTML_PATH.read_text(encoding="utf-8")
        cls.script = _extract_script(cls.html)

    def test_no_inner_html_or_external_links(self) -> None:
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(forbidden, self.html, f"不允许使用 {forbidden}")
        self.assertNotRegex(self.html, r"<script[^>]+src=")
        self.assertNotRegex(self.html, r"<link[^>]+href=")
        # 仅允许 SVG 命名空间常量，不允许任何外链 URL
        urls = re.findall(r"https?://[^\s'\"<>)]+", self.html)
        non_svg = [u for u in urls if u != "http://www.w3.org/2000/svg"]
        self.assertEqual(non_svg, [], f"发现非预期的外链 URL: {non_svg}")

    def test_scene_contract_tokens_and_copy(self) -> None:
        for token in (
            "/api/scenes",
            "/api/projects",
            "/api/projects/update",
            "preset_version",
            "enabled_groups",
            "config_rev",
            "default_groups",
            "stages",
            "通用项目",
            "新单只能选受限动作或人工协作",
            "空白场景",
            "人工",
            "候选",
            "逐单授权",
            "历史",
            "启用后不能切回通用项目",
        ):
            self.assertIn(token, self.html, f"缺少契约或中文文案关键字: {token}")

    def test_existing_message_card_and_delivery_drawer_preserved(self) -> None:
        for symbol in ("function buildCard(", "function openDeliveryDrawer(", "function renderPickupBar(", "function renderRecentBar("):
            self.assertIn(symbol, self.script)


_NODE_HARNESS = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const htmlPath = process.argv[1];
const html = fs.readFileSync(htmlPath, 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
const scriptSrc = scripts[scripts.length - 1][1];

const innerHtmlWrites = [];

function makeClassList(el) {
  const set = new Set();
  return {
    add(...names) { names.forEach(n => n && set.add(n)); el._syncClassFromSet(set); },
    remove(...names) { names.forEach(n => set.delete(n)); el._syncClassFromSet(set); },
    toggle(name, force) {
      const has = set.has(name);
      const next = force === undefined ? !has : Boolean(force);
      if (next) set.add(name); else set.delete(name);
      el._syncClassFromSet(set);
      return next;
    },
    contains(name) { return set.has(name); },
    _sync(str) {
      set.clear();
      String(str || '').split(/\s+/).filter(Boolean).forEach(n => set.add(n));
    },
    _toString() { return [...set].join(' '); },
  };
}

class MockNode {
  contains(node) { return node === this || this.children.some(child => child.contains(node)); }
  constructor(nodeType, tagName = '') {
    this.nodeType = nodeType;
    this.tagName = String(tagName || '').toUpperCase();
    this.parentNode = null;
    this.children = [];
    this.childNodes = [];
    this.listeners = new Map();
    this.attributes = new Map();
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.type = '';
    this.id = '';
    this.title = '';
    this.placeholder = '';
    this.maxLength = 0;
    this.tabIndex = -1;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.scrollHeight = 100;
    this.clientHeight = 100;
    this.clientWidth = 430;
    this.scrollWidth = 430;
    this._text = '';
    this._className = '';
    this.classList = makeClassList(this);
  }
  set innerHTML(v) { innerHtmlWrites.push(String(v)); throw new Error('innerHTML is forbidden'); }
  get innerHTML() { return ''; }
  get className() { return this._className; }
  set className(v) { this._className = String(v || ''); this.classList._sync(this._className); }
  _syncClassFromSet(set) { this._className = [...set].join(' '); }
  get textContent() {
    if (this.nodeType === 3) return this._text;
    if (this.childNodes.length) return this.childNodes.map(c => c.textContent).join('');
    return this._text;
  }
  set textContent(v) {
    this._text = v == null ? '' : String(v);
    this.children = [];
    this.childNodes = [];
  }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get childElementCount() { return this.children.length; }
  get options() { return this.children.filter(c => c.tagName === 'OPTION'); }
  get isConnected() {
    if (this === doc.body) return true;
    return this.parentNode ? this.parentNode.isConnected : false;
  }
  setAttribute(k, v) {
    this.attributes.set(k, String(v));
    if (k === 'id') this.id = String(v);
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  removeAttribute(k) { this.attributes.delete(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(evt) {
    const e = Object.assign({ target: this, currentTarget: this, preventDefault() {}, stopPropagation() {} }, evt);
    for (const fn of (this.listeners.get(e.type) || [])) fn(e);
  }
  click() {
    if (this.tagName === 'INPUT' && this.type === 'checkbox') {
      this.checked = !this.checked;
      this.dispatchEvent({ type: 'change' });
    } else {
      this.dispatchEvent({ type: 'click', detail: 1 });
    }
  }
  focus() { doc.activeElement = this; }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
    this.parentNode.childNodes = this.parentNode.childNodes.filter(c => c !== this);
    this.parentNode = null;
  }
  _insertNodes(nodes, atStart) {
    const flat = [];
    for (const n of nodes) {
      if (n == null) continue;
      if (typeof n === 'string') {
        const tn = new MockNode(3, '');
        tn._text = n;
        flat.push(tn);
      } else if (n.nodeType === 11) {
        flat.push(...n.childNodes);
        n.children = [];
        n.childNodes = [];
      } else {
        n.remove();
        flat.push(n);
      }
    }
    for (const c of flat) c.parentNode = this;
    const elems = flat.filter(c => c.nodeType === 1);
    if (atStart) {
      this.childNodes = [...flat, ...this.childNodes];
      this.children = [...elems, ...this.children];
    } else {
      this.childNodes.push(...flat);
      this.children.push(...elems);
    }
  }
  append(...nodes) { this._insertNodes(nodes, false); }
  prepend(...nodes) { this._insertNodes(nodes, true); }
  replaceChildren(...nodes) {
    for (const c of this.childNodes) c.parentNode = null;
    this.children = [];
    this.childNodes = [];
    this._text = '';
    this._insertNodes(nodes, false);
  }
  matches(sel) {
    return String(sel).split(',').map(s => s.trim()).filter(Boolean).some(part => {
      let rest = part;
      const attrMatch = rest.match(/\[([^\]=]+)(?:=([^\]]+))?\]/);
      if (attrMatch) {
        const attrName = attrMatch[1].trim();
        rest = rest.replace(attrMatch[0], '');
        if (attrName.startsWith('data-')) {
          const dk = attrName.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
          if (this.dataset[dk] === undefined) return false;
        } else if (!this.attributes.has(attrName)) {
          return false;
        }
      }
      if (rest.includes(':enabled')) {
        rest = rest.replace(':enabled', '');
        if (this.disabled) return false;
      }
      if (rest.startsWith('#')) return this.id === rest.slice(1);
      const clsParts = rest.split('.').filter(Boolean);
      const startsWithDot = rest.startsWith('.');
      if (!startsWithDot && clsParts.length) {
        const tag = clsParts.shift().toUpperCase();
        if (tag && this.tagName !== tag) return false;
      }
      return clsParts.every(c => this.classList.contains(c));
    });
  }
  closest(sel) {
    let cur = this;
    while (cur && cur.nodeType === 1) {
      if (cur.matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (c.matches(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  getBoundingClientRect() { return { left: 0, top: 0, right: 430, bottom: 620, width: 430, height: 620 }; }
  getClientRects() { return this.hidden ? [] : [{ width: 10, height: 10 }]; }
}

const doc = {
  body: new MockNode(1, 'BODY'),
  activeElement: null,
  listeners: new Map(),
  createElement(tag) { return new MockNode(1, tag); },
  createElementNS(_, tag) { return new MockNode(1, tag); },
  createTextNode(txt) { const n = new MockNode(3, ''); n._text = String(txt); return n; },
  createDocumentFragment() { return new MockNode(11, ''); },
  getElementById(id) {
    if (this.body.id === id) return this.body;
    return this.body.querySelector('#' + id);
  },
  querySelector(sel) { return this.body.querySelector(sel); },
  querySelectorAll(sel) { return this.body.querySelectorAll(sel); },
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  },
};
doc.activeElement = doc.body;

function buildInitialDom() {
  const mk = (tag, id, cls) => {
    const n = doc.createElement(tag);
    if (id) n.setAttribute('id', id);
    if (cls) n.className = cls;
    return n;
  };
  const hud = mk('div', 'hud');
  const topbar = mk('header', 'topbar');
  const brand = mk('div', '', 'brand');
  const sdot = mk('svg', 'sdot', 'collab-mark cm-b state-idle');
  const mini = mk('span', 'mini-summary');
  brand.append(sdot, mini);
  const topCtrl = mk('div', '', 'top-ctrl');
  const proj = mk('div', 'proj');
  const projWrap = mk('div', 'proj-wrap', 'proj-wrap');
  const project = mk('select', 'project');
  projWrap.append(project);
  const btnProj = mk('button', 'btn-project', 'ibtn');
  const btnEdit = mk('button', 'btn-project-edit', 'ibtn');
  proj.append(projWrap, btnProj, btnEdit);
  const acts = mk('div', '', 'acts');
  const btnSummary = mk('button', 'btn-summary', 'ibtn');
  const btnFilter = mk('button', 'btn-filter', 'ibtn');
  const btnRefresh = mk('button', 'btn-refresh', 'ibtn');
  acts.append(btnSummary, btnFilter, btnRefresh);
  topCtrl.append(proj, acts);
  topbar.append(brand, topCtrl);

  const qpop = mk('div', 'qpop');
  const chanbar = mk('div', 'chanbar');
  const channels = mk('div', 'channels');
  const allUsage = mk('button', 'all-usage');
  chanbar.append(channels, allUsage);
  const fpop = mk('div', 'fpop');
  const pickupBar = mk('div', 'pickup-bar');
  const syncError = mk('div', 'sync-error');
  const feed = mk('main', 'feed');
  const recentBar = mk('section', 'recent-bar');
  const footer = mk('footer', 'footer');
  const stats = mk('span', 'stats');
  const pulseWrap = mk('span', 'pulse-wrap');
  const pulseBackoff = mk('span', 'pulse-backoff');
  footer.append(stats, pulseWrap, pulseBackoff);
  const modal = mk('div', 'modal');
  const mbox = mk('div', '', 'mbox');
  const mhead = mk('div', '', 'mhead');
  const mtitle = mk('span', 'mtitle');
  const mclose = mk('button', 'mclose', 'mclose');
  const mcontent = mk('div', 'mcontent');
  mhead.append(mtitle, mclose);
  mbox.append(mhead, mcontent);
  modal.append(mbox);

  const scopes = mk('div', 'scope-row');
  scopes.append(mk('nav','peer-bar'), mk('nav','work-links'));
  hud.append(topbar, qpop, chanbar, fpop, scopes, pickupBar, syncError, feed, recentBar, footer, modal);
  doc.body.append(hud);
}
buildInitialDom();

const storage = new Map();
const requests = [];
let mockScenesResponse = () => ({
  ok: true,
  status: 200,
  data: {
    ok: true,
    presets: [
      { id: 'video', label: '视频', version: 1, stages: ['脚本', '分镜', '渲染', '验收'], default_groups: ['probe', 'render', 'verify'] },
      { id: 'blank', label: '空白', version: 1, stages: [], default_groups: [] },
    ],
    groups: [
      { id: 'probe', label: '素材探测', description: '检查视频和音频元数据', requirement: 'ffprobe', status: 'available', reason: '' },
      { id: 'render', label: '合成渲染', description: '执行剪辑与导出', requirement: 'ffmpeg', status: 'available', reason: '' },
      { id: 'verify', label: '成片核验', description: '抽帧与时长核查', requirement: 'ffmpeg', status: 'degraded', reason: '抽帧耗时较长' },
      { id: 'generate', label: '生成工具', description: '外部媒体生成', requirement: 'API Key', status: 'unavailable', reason: '未配置密钥' },
    ],
  },
});

let mockProjects = [
  { id: 'default', name: '默认项目', collaborators: ['agy', 'codex'] },
  { id: 'old-proj', name: '旧通用项目', collaborators: ['agy', 'codex'], cwd: '/tmp/old' },
  {
    id: 'video-proj',
    name: '现有视频项目',
    collaborators: ['agy', 'codex'],
    cwd: '/tmp/vid',
    scene: { preset: 'video', preset_version: 1, enabled_groups: ['probe', 'render'], config_rev: 3 },
  },
];

let nextPostUpdateHandler = null;
let nextPostCreateHandler = null;

async function mockFetch(url, opts = {}) {
  const path = String(url).split('?')[0];
  const method = String(opts.method || 'GET').toUpperCase();
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, url: String(url), body });

  const respond = (status, data) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => 'application/json' },
    async json() { return data; },
    async text() { return JSON.stringify(data); },
  });

  if (path === '/api/scenes') {
    const res = mockScenesResponse();
    if (res instanceof Error) throw res;
    return respond(res.status, res.data);
  }
  if (path === '/api/projects' && method === 'GET') {
    return respond(200, {
      projects: mockProjects,
      agents: [
        { id: 'agy', name: 'Agy', enabled: true },
        { id: 'codex', name: 'Codex', enabled: true },
      ],
    });
  }
  if (path === '/api/projects' && method === 'POST') {
    if (nextPostCreateHandler) {
      const custom = nextPostCreateHandler(body);
      nextPostCreateHandler = null;
      return respond(custom.status, custom.data);
    }
    const created = {
      id: 'new-' + requests.length,
      name: body.name || '新项目',
      collaborators: body.collaborators || [],
    };
    if (body.scene) {
      created.scene = {
        preset: body.scene.preset,
        preset_version: 1,
        enabled_groups: body.scene.enabled_groups,
        config_rev: 1,
      };
    }
    mockProjects.push(created);
    return respond(200, { ok: true, project: created });
  }
  if (path === '/api/projects/update' && method === 'POST') {
    if (nextPostUpdateHandler) {
      const custom = nextPostUpdateHandler(body);
      nextPostUpdateHandler = null;
      return respond(custom.status, custom.data);
    }
    const target = mockProjects.find(p => p.id === body.id);
    if (target) {
      if (body.name !== undefined) target.name = body.name;
      if (body.cwd !== undefined) target.cwd = body.cwd;
      if (body.collaborators !== undefined) target.collaborators = body.collaborators;
      if (body.scene) {
        target.scene = {
          preset: body.scene.preset,
          preset_version: 1,
          enabled_groups: body.scene.enabled_groups,
          config_rev: Number(body.scene.config_rev || 0) + 1,
        };
      }
    }
    return respond(200, { ok: true, project: target });
  }
  if (path === '/api/messages') return respond(200, { messages: [], agents: ['agy', 'codex'] });
  if (path === '/api/quota') return respond(200, { channels: [] });
  if (path === '/api/inbox-pulse') return respond(200, { next_interval_sec: 15 });
  return respond(404, { ok: false, error: 'not found' });
}

const flush = async () => {
  for (let i = 0; i < 12; i++) await Promise.resolve();
};

const win = {
  addEventListener() {},
  webkit: null,
};

const sandbox = {
  window: win,
  document: doc,
  location: { search: '' },
  localStorage: {
    getItem: k => storage.has(k) ? storage.get(k) : null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  },
  URLSearchParams,
  fetch: mockFetch,
  matchMedia: () => ({ matches: true }),
  ResizeObserver: class { observe() {} },
  requestAnimationFrame: () => 0,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
};

(async () => {
  vm.runInNewContext(scriptSrc, sandbox);
  await flush();

  const btnCreate = doc.getElementById('btn-project');
  const btnEdit = doc.getElementById('btn-project-edit');
  const selProj = doc.getElementById('project');
  const modal = doc.getElementById('modal');
  const mcontent = doc.getElementById('mcontent');

  // 1. 新建通用项目（默认不带 scene）
  btnCreate.click();
  await flush();
  assert(modal.classList.contains('open'), '新建弹窗应打开');
  const generalPill = mcontent.querySelectorAll('button[data-preset]').find(b => b.dataset.preset === '');
  assert(generalPill && generalPill.classList.contains('on'), '默认应选中通用项目');
  doc.getElementById('pname').value = '普通项目A';
  mcontent.querySelectorAll('button').find(b => b.textContent === '创建').click();
  await flush();
  let req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects').pop();
  assert.strictEqual(req.body.name, '普通项目A');
  assert(!('scene' in req.body), '新建通用项目不应发送 scene 字段');
  assert(!modal.classList.contains('open'), '创建成功后应关闭弹窗');

  // 2. 新建视频项目（config_rev=0，含默认工具组与阶段）
  btnCreate.click();
  await flush();
  const videoPill = mcontent.querySelectorAll('button[data-preset]').find(b => b.dataset.preset === 'video');
  assert(videoPill, '应展示视频预设');
  videoPill.click();
  await flush();
  assert(mcontent.textContent.includes('脚本 → 分镜 → 渲染 → 验收'), '应展示视频场景阶段');
  doc.getElementById('pname').value = '视频项目B';
  mcontent.querySelectorAll('button').find(b => b.textContent === '创建').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects').pop();
  assert.deepStrictEqual(req.body.scene, {
    preset: 'video',
    enabled_groups: ['probe', 'render', 'verify'],
    config_rev: 0,
  });

  // 3. 新建空白项目（零组允许发人工单）
  btnCreate.click();
  await flush();
  mcontent.querySelectorAll('button[data-preset]').find(b => b.dataset.preset === 'blank').click();
  await flush();
  assert(mcontent.textContent.includes('空白场景可直接派人工单'), '应提示空白零组允许发人工单');
  doc.getElementById('pname').value = '空白项目C';
  mcontent.querySelectorAll('button').find(b => b.textContent === '创建').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects').pop();
  assert.deepStrictEqual(req.body.scene, {
    preset: 'blank',
    enabled_groups: [],
    config_rev: 0,
  });

  // 4. 编辑旧项目：不启用场景时不带 scene；启用场景时提示原通用 CLI 受限且 config_rev=0
  selProj.value = 'old-proj';
  selProj.dispatchEvent({ type: 'change' });
  await flush();
  btnEdit.click();
  await flush();
  doc.getElementById('pname').value = '旧通用项目-改名';
  mcontent.querySelectorAll('button').find(b => b.textContent === '保存').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects/update').pop();
  assert(!('scene' in req.body), '未启用场景编辑旧项目时不应带 scene');

  btnEdit.click();
  await flush();
  mcontent.querySelectorAll('button[data-preset]').find(b => b.dataset.preset === 'video').click();
  await flush();
  assert(mcontent.textContent.includes('新单只能选受限动作或人工协作'), '旧项目启用场景应提示 CLI 受限');
  mcontent.querySelectorAll('button').find(b => b.textContent === '保存').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects/update').pop();
  assert.deepStrictEqual(req.body.scene, {
    preset: 'video',
    enabled_groups: ['probe', 'render', 'verify'],
    config_rev: 0,
  });

  // 5. 编辑已有场景项目：不允许删除场景；仅改名称不带 scene；修改工具组带旧 config_rev
  selProj.value = 'video-proj';
  selProj.dispatchEvent({ type: 'change' });
  await flush();
  btnEdit.click();
  await flush();
  assert(!mcontent.querySelectorAll('button[data-preset]').some(b => b.dataset.preset === ''), '已有场景项目不得提供关闭/删除场景选项');
  doc.getElementById('pname').value = '现有视频项目-改名';
  mcontent.querySelectorAll('button').find(b => b.textContent === '保存').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects/update').pop();
  assert(!('scene' in req.body), '未改动场景时不应带 scene');

  btnEdit.click();
  await flush();
  const renderCb = mcontent.querySelectorAll('input[data-group]').find(i => i.dataset.group === 'render');
  assert(renderCb && renderCb.checked, '原有 enabled_groups 应勾选');
  renderCb.click();
  await flush();
  mcontent.querySelectorAll('button').find(b => b.textContent === '保存').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects/update').pop();
  assert.deepStrictEqual(req.body.scene, {
    preset: 'video',
    enabled_groups: ['probe'],
    config_rev: 3,
  });

  // 6. 接口失败降级：/api/scenes 500 时不影响新建通用项目与保留已有场景配置，POST 冲突不关弹窗
  mockScenesResponse = () => ({ ok: false, status: 500, data: { ok: false, error: 'boom' } });
  btnEdit.click();
  await flush();
  const probeCb = mcontent.querySelectorAll('input[data-group]').find(i => i.dataset.group === 'probe');
  assert(probeCb && probeCb.checked, 'scenes 接口失败时仍应保留已配置的候选工具组');
  mcontent.querySelectorAll('button[data-preset]').find(b => b.dataset.preset === 'blank').click();
  await flush();
  nextPostUpdateHandler = () => ({ status: 409, data: { ok: false, error: 'config_rev 冲突' } });
  mcontent.querySelectorAll('button').find(b => b.textContent === '保存').click();
  await flush();
  assert(modal.classList.contains('open'), '保存失败时应保持弹窗打开');
  assert(mcontent.textContent.includes('config_rev 冲突'), '应显示后端失败原因');
  doc.getElementById('mclose').click();

  assert.strictEqual(innerHtmlWrites.length, 0, '运行期间不得写入 innerHTML');

  // 7. 冷启动即遇到 /api/scenes 500：仍可新建通用项目、编辑旧项目、且不重置已有场景项目
  doc.listeners.clear();
  storage.clear();
  doc.body.replaceChildren();
  buildInitialDom();
  requests.length = 0;
  mockProjects = [
    { id: 'default', name: '默认项目', collaborators: ['agy', 'codex'] },
    { id: 'old-proj', name: '旧通用项目', collaborators: ['agy', 'codex'] },
    {
      id: 'video-proj',
      name: '已有视频项目',
      collaborators: ['agy', 'codex'],
      scene: { preset: 'video', preset_version: 1, enabled_groups: ['probe', 'render'], config_rev: 5 },
    },
  ];
  mockScenesResponse = () => ({ ok: false, status: 500, data: { ok: false, error: 'scenes down' } });
  vm.runInNewContext(scriptSrc, sandbox);
  await flush();

  doc.getElementById('btn-project').click();
  await flush();
  assert(doc.getElementById('mcontent').textContent.includes('场景目录加载失败'), '冷启动失败应显示降级提示');
  doc.getElementById('pname').value = '降级通用项目';
  doc.getElementById('mcontent').querySelectorAll('button').find(b => b.textContent === '创建').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects').pop();
  assert(!('scene' in req.body), 'scenes 失败时仍应能创建通用项目');

  const sel2 = doc.getElementById('project');
  sel2.value = 'video-proj';
  sel2.dispatchEvent({ type: 'change' });
  await flush();
  doc.getElementById('btn-project-edit').click();
  await flush();
  const cbs2 = doc.getElementById('mcontent').querySelectorAll('input[data-group]');
  assert.strictEqual(cbs2.length, 2, 'scenes 失败时应回退展示已有场景的工具组而不丢失');
  assert(cbs2.every(c => c.checked), '已有工具组应保持勾选');
  doc.getElementById('pname').value = '已有视频项目-仅改名';
  doc.getElementById('mcontent').querySelectorAll('button').find(b => b.textContent === '保存').click();
  await flush();
  req = requests.filter(r => r.method === 'POST' && r.path === '/api/projects/update').pop();
  assert(!('scene' in req.body), 'scenes 失败时仅改项目名不应重置或发送 scene');

  assert.strictEqual(innerHtmlWrites.length, 0, '运行期间不得写入 innerHTML');
  console.log('ALL_SCENE_UI_NODE_CHECKS_PASSED');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""


class TestSceneUIBehaviorWithNode(unittest.TestCase):
    """在 Node vm 中运行 ui.html 真实脚本，验证新建/编辑项目场景状态机与错误降级。"""

    def test_scene_ui_flows(self) -> None:
        node_bin: Optional[str] = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available in PATH")
        proc = subprocess.run(
            [node_bin, "-e", _NODE_HARNESS, str(UI_HTML_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node UI 回归脚本失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("ALL_SCENE_UI_NODE_CHECKS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
