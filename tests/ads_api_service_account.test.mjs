import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../deploy/automa/extension/ads-api-setup.js', import.meta.url), 'utf8');
const contextSource = readFileSync(new URL('../deploy/automa/extension/ads-context.js', import.meta.url), 'utf8');
const PROJECT = 'gmc-ads-497d1910cd53';
const ACCOUNT = 'member@example.test';
const CID = '1234567890';
const SERVICE = 'google-ads-api@' + PROJECT + '.iam.gserviceaccount.com';
const sender = { id: 'test', url: 'chrome-extension://test/auto-magic.html' };

class FakeEvent {
  constructor(type, options = {}) {
    this.type = type;
    this.bubbles = options.bubbles === true;
  }
}

class Element {
  constructor({ tag = 'div', text = '', label, role, attrs = {}, hidden = false, disabled = false } = {}) {
    this.tagName = tag.toUpperCase();
    this.tag = tag;
    this.innerText = text;
    this.textContent = text;
    this.isConnected = true;
    this.hidden = hidden;
    this.disabled = disabled;
    this.role = role;
    this.attrs = { ...attrs };
    if (label !== undefined) this.attrs['aria-label'] = label;
    this.events = [];
    this.clicks = 0;
    this.classList = { contains: name => name === 'mat-drawer-collapsed' && this.collapsed === true };
  }
  matches(selector) {
    return selector.split(',').map(part => part.trim()).some(part => {
      if (part === ':disabled' || part === '[disabled]') return this.disabled;
      if (part === '[aria-disabled=true]') return this.disabled;
      if (part === '[readonly]') return false;
      if (part === '[role=button]') return this.role === 'button';
      if (part === '[role=radio]') return this.role === 'radio';
      if (part === 'button') return this.tag === 'button';
      if (part === 'material-button' || part === 'material-fab' || part === 'material-radio') return this.tag === part;
      return false;
    });
  }
  closest() { return null; }
  getAttribute(name) { return this.attrs[name] ?? null; }
  getClientRects() { return this.hidden ? [] : [{}]; }
  getBoundingClientRect() {
    return this.hidden ? { left: 0, top: 0, width: 0, height: 0 } : { left: 0, top: 0, width: 120, height: 24 };
  }
  click() { this.clicks += 1; this.onClick?.(); }
  dispatchEvent(event) { this.events.push(event); }
}

class Field extends Element {
  constructor({ value = '', ...options } = {}) {
    super({ tag: 'input', ...options });
    this._value = value;
  }
  get value() { return this._value; }
  set value(next) { this._value = next; }
}

function build({ url, title = '', body = '', labels = [], buttons = [], inputs = [], radios = [], rows = [], dialogs = [] }) {
  const document = {
    readyState: 'complete',
    title,
    body: { innerText: body },
    querySelectorAll(selector) {
      if (selector === '[aria-label]') return labels;
      if (selector === 'button,[role=button],material-button') return buttons;
      if (selector === 'input') return inputs;
      if (selector === 'input[aria-label="Email address"]') return inputs.filter(input => input.getAttribute('aria-label') === 'Email address');
      if (selector === '[role=radio],input[type=radio],material-radio') return radios;
      if (selector === 'tr,[role=row]') return rows;
      if (selector === 'mat-dialog-container,dialog[open],[role=dialog],[aria-modal=true]') return dialogs;
      if (selector === '[aria-invalid=true]') return [];
      if (selector === '*') return [];
      return [];
    },
    getElementById() { return null; },
  };
  let listener;
  const runtime = {
    id: sender.id,
    getURL: name => 'chrome-extension://test/' + name,
    onMessage: { addListener(handler) { listener = handler; } },
  };
  const browser = {
    URL, Date, setTimeout, clearTimeout, Promise, Event: FakeEvent, HTMLInputElement: Field,
    document, location: new URL(url), chrome: { runtime },
    getComputedStyle: () => ({ visibility: 'visible', opacity: '1', pointerEvents: 'auto', display: 'block' }),
  };
  browser.window = browser;
  browser.top = browser;
  vm.runInNewContext(contextSource + '\n' + source, browser, { timeout: 1000 });
  const request = (action, overrides = {}) => ({
    type: 'auto-magic:api-setup', action, email: ACCOUNT, cid: CID, project: PROJECT, serviceAccount: SERVICE, ...overrides,
  });
  const send = (action, overrides = {}) => new Promise((resolve, reject) => {
    try {
      const returned = listener(request(action, overrides), sender, value => resolve({ ...value }));
      if (returned !== true && returned !== false) reject(new Error('listener returned ' + returned));
    } catch (error) { reject(error); }
  });
  return { document, runtime, send, request };
}

function cloudControls() {
  return [
    new Element({ tag: 'button', label: 'Account: Demo (' + ACCOUNT + ')' }),
    new Element({
      tag: 'button',
      label: "You're currently working in " + PROJECT + ". Hit enter to switch projects, folders, or organizations",
      text: PROJECT,
    }),
  ];
}

test('Service account list is missing until the deterministic account email is visible', async () => {
  const labels = cloudControls();
  const create = new Element({ tag: 'button', text: 'Create service account', label: 'Create service account', role: 'button' });
  labels.push(create);
  const page = build({
    url: 'https://console.cloud.google.com/iam-admin/serviceaccounts?project=' + PROJECT + '&hl=en',
    body: 'Service accounts\nNo rows to display\nCreate service account',
    labels, buttons: [create],
  });
  assert.deepEqual(await page.send('read'), { state: 'absent' });
  page.document.body.innerText = 'Service accounts\n' + SERVICE + '\nCreate service account';
  assert.deepEqual(await page.send('read'), { state: 'created' });
  assert.deepEqual(await page.send('read', { serviceAccount: 'google-ads-api@other-local.iam.gserviceaccount.com' }), { state: 'mismatch' });
  page.document.body.innerText = 'Service accounts\n' + SERVICE;
  page.runtime;
  const wrong = build({
    url: 'https://console.cloud.google.com/iam-admin/serviceaccounts?project=other-local',
    body: 'Create service account', labels, buttons: [create],
  });
  assert.deepEqual(await wrong.send('read'), { state: 'mismatch' });
});

test('Service account form fills deterministic fields and Create and close fires once', async () => {
  const labels = cloudControls();
  const display = new Field({ label: 'Display name for this service account' });
  const id = new Field({ label: 'Service account ID' });
  const desc = new Field({ label: 'Service account description' });
  const topSearch = new Field({ label: 'Enter query to search for resources, docs, products, and more', attrs: { type: 'search' } });
  const close = new Element({ tag: 'button', text: 'Create and close', role: 'button' });
  const page = build({
    url: 'https://console.cloud.google.com/iam-admin/serviceaccounts/create?project=' + PROJECT + '&hl=en',
    title: 'Create service account – IAM & Admin',
    body: 'Create service account\nService account name\nService account ID\nService account description',
    labels, buttons: [close], inputs: [display, id, desc, topSearch],
  });
  assert.deepEqual(await page.send('read'), { state: 'blank' });
  assert.equal(close.clicks, 0);
  assert.deepEqual(await page.send('service'), { state: 'blank' });
  assert.deepEqual(await page.send('prepare'), { state: 'prepared' });
  assert.deepEqual(
    [display.value, id.value, desc.value],
    ['Google Ads API', 'google-ads-api', 'Auto Magic Google Ads API integration'],
  );
  assert.deepEqual(display.events.map(e => e.type), ['input', 'change']);
  assert.deepEqual(await page.send('read'), { state: 'ready' });
  assert.equal(close.clicks, 0);
  assert.deepEqual(await page.send('service'), { state: 'clicked' });
  assert.deepEqual(await page.send('service'), { state: 'unknown' });
  assert.equal(close.clicks, 1);
});

test('Service account form never overwrites a different existing value', async () => {
  const labels = cloudControls();
  const display = new Field({ value: 'someone-elses-api', label: 'Display name for this service account' });
  const id = new Field({ label: 'Service account ID' });
  const desc = new Field({ label: 'Service account description' });
  const close = new Element({ tag: 'button', text: 'Create and close', role: 'button' });
  const page = build({
    url: 'https://console.cloud.google.com/iam-admin/serviceaccounts/create?project=' + PROJECT,
    body: 'Create service account', labels, buttons: [close], inputs: [display, id, desc],
  });
  assert.deepEqual(await page.send('prepare'), { state: 'mismatch' });
  assert.equal(id.value, '');
  assert.equal(close.clicks, 0);
});

test('Invite dialog fills the Cloud service account as Standard and returns the trusted-click target', async () => {
  const tableHeader = ['Email', 'Access level help_outline'].map(text => new Element({ text }));
  const table = { tHead: { rows: [{ cells: tableHeader }] } };
  const row = (cells) => {
    const item = new Element({ text: cells.join('\t') });
    item.cells = cells.map(text => new Element({ text }));
    item.closest = selector => selector === 'table' ? table : null;
    return item;
  };
  const accountRow = row([ACCOUNT + ' - You', 'Admin']);
  const serviceRow = row([SERVICE, 'Standard']);
  const rows = [row(['User', 'Access level']), accountRow];
  const labels = [];
  const add = new Element({ tag: 'material-fab', label: 'Add user' });
  labels.push(add);
  const email = new Field({ label: 'Email address', hidden: true });
  const admin = new Element({ tag: 'material-radio', role: 'radio', text: 'radio_button_unchecked Standard', attrs: { 'aria-checked': 'false', 'aria-disabled': 'false' } });
  admin.onClick = () => admin.attrs['aria-checked'] = 'true';
  const sendButton = new Element({ tag: 'button', text: 'Add account', role: 'button', disabled: true });
  sendButton.onClick = () => { if (!sendButton.disabled) rows.push(serviceRow); };
  const sync = (fn, delay = 0) => new Promise(resolve => setTimeout(() => resolve(fn()), delay));
  add.onClick = () => {
    email.hidden = false;
    admin.hidden = false;
    sendButton.hidden = false;
    sendButton.disabled = false;
  };
  admin.hidden = true;
  sendButton.hidden = true;
  const page = build({
    url: 'https://ads.google.com/aw/accountaccess/users?ocid=1&hl=en',
    body: 'Access and security Users', labels, rows,
    buttons: [sendButton], inputs: [email], radios: [admin],
  });
  // Add the IDs/logins used by the admin observer.
  page.document.querySelectorAll = ((original) => selector => {
    if (selector === 'account-ids .account-info[title]') {
      return [Object.assign(new Element({ text: '123-456-7890', attrs: { title: '123-456-7890 Ads' } }), { title: '123-456-7890 Ads' })];
    }
    if (selector === 'account-ids .email') return [new Element({ text: ACCOUNT })];
    return original(selector);
  })(page.document.querySelectorAll);
  assert.equal((await page.send('read')).state, 'admin');
  assert.equal((await page.send('read')).serviceAccountAdded, false);
  const result = await page.send('invite');
  assert.deepEqual(result, { state: 'ready', x: 60, y: 12 });
  assert.equal(add.clicks, 1);
  assert.equal(email.value, SERVICE);
  assert.equal(admin.getAttribute('aria-checked'), 'true');
  // The bridge performs the trusted Add account click through chrome.debugger.
  assert.equal(sendButton.clicks, 0);
  sendButton.click();
  assert.equal(sendButton.clicks, 1);
  const after = await page.send('read');
  assert.equal(after.state, 'admin');
  assert.equal(after.serviceAccountAdded, true);
  assert.deepEqual(await page.send('invite'), { state: 'existing' });
  assert.equal(sendButton.clicks, 1);
  assert.equal(sync instanceof Function, true);
});
