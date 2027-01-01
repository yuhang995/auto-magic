// Only the managed extension's private bridge can ask for these operations.
(() => {
  'use strict';
  if (window !== window.top) return;
  const shown = el => {
    if (!el.getClientRects().length || el.closest('[aria-hidden=true],[hidden],[inert]')
        || getComputedStyle(el).visibility === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    for (let node = el; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.display === 'none') return false;
    }
    return true;
  };
  // New Cloud Console renders the account chooser inside an open shadow root;
  // walk open shadow roots as well so the signed-in account can be verified.
  const deepAll = (selector, root = document, out = []) => {
    out.push(...Array.from(root.querySelectorAll(selector)));
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) deepAll(selector, el.shadowRoot, out);
    return out;
  };
  const visible = selector => deepAll(selector).filter(shown);
  const enabled = el => !el.matches(':disabled,[aria-disabled=true],[readonly]')
    && !el.closest('[aria-disabled=true],[disabled]') && getComputedStyle(el).pointerEvents !== 'none'
    && getComputedStyle(el).opacity !== '0';
  const context = globalThis.AutoMagicContext;
  const clean = value => context.clean(value).toLowerCase();
  const canonical = context.canonicalEmail;
  const CLOUD = 'https://console.cloud.google.com';
  const SERVICE_ACCOUNTS = '/iam-admin/serviceaccounts';
  const SERVICE_ACCOUNT_CREATE = '/iam-admin/serviceaccounts/create';
  const SERVICE_ACCOUNT_NAME = 'Google Ads API';
  const SERVICE_ACCOUNT_ID = 'google-ads-api';
  const SERVICE_ACCOUNT_DESCRIPTION = 'Auto Magic Google Ads API integration';
  const serviceAccountEmail = project => SERVICE_ACCOUNT_ID + '@' + project + '.iam.gserviceaccount.com';

  function admin({ email, cid, serviceAccount }) {
    if ((cid !== '' && !/^\d{10}$/.test(cid)) || !email) return { state: 'mismatch' };
    const ids = document.querySelectorAll('account-ids .account-info[title]');
    const logins = document.querySelectorAll('account-ids .email');
    if (ids.length !== 1 || logins.length !== 1) return { state: 'unknown' };
    // Cross-check visible CID, structured attributes (title/data/aria-label)
    // and the task target; one source alone or any conflict fails closed.
    const actual = context.accountCid(ids[0]);
    if (actual === null || (cid && actual !== cid) || canonical(logins[0].textContent) !== canonical(email)) {
      return { state: 'mismatch' };
    }
    const rows = visible('tr,[role=row]');
    const addresses = row => (row.innerText.match(/[\w.+-]+@[\w.-]+\.[a-z]{2,}/gi) || []).map(canonical);
    const serviceRows = rows.filter(row => addresses(row).some(address => address.endsWith('.iam.gserviceaccount.com')));
    let serviceAccountAdded = false;
    if (serviceRows.length) {
      if (!serviceAccount) return { state: 'existing' };
      const wanted = canonical(serviceAccount);
      if (serviceRows.length !== 1 || addresses(serviceRows[0]).length !== 1
          || !addresses(serviceRows[0]).includes(wanted)) return { state: 'existing' };
      const serviceRole = context.resolveAccessRole(serviceRows[0]);
      // Google Ads does not allow Admin or Email-only for service accounts.
      if (serviceRole === null || !/^(?:standard|标准|標準)$/.test(clean(serviceRole))) return { state: 'permissions' };
      serviceAccountAdded = true;
    }
    const account = rows.filter(row => addresses(row).includes(canonical(email)));
    if (!account.length) return { state: 'loading' };
    if (account.length !== 1 || addresses(account[0]).length !== 1) return { state: 'unknown' };
    const role = context.resolveAccessRole(account[0]);
    const add = visible('[aria-label]').filter(el => el.matches('button,[role=button],material-button,material-fab') && enabled(el)
      && /^(添加用户|新增使用者|add user|사용자 추가|ユーザーを追加)$/.test(clean(el.getAttribute('aria-label'))));
    if (add.length !== 1 || role === null || !context.isAdminRole(role)) return { state: 'permissions' };
    const result = cid ? { state: 'admin' } : { state: 'admin', cid: actual };
    if (serviceAccount) result.serviceAccountAdded = serviceAccountAdded;
    return result;
  }

  let submitted = false;
  function projectForm({ email, project, action }) {
    if (!/^gmc-ads-[0-9a-f]{12}$/.test(project) || !email || new URL(location.href).searchParams.has('project')) return 'mismatch';
    const accounts = new Set();
    for (const item of visible('[aria-label]')) {
      // Share the same trusted-account semantics as the Cloud API observer:
      // only an interactive account control proves the signed-in identity.
      if (!item.matches('button,[role=button]')) continue;
      const label = item.getAttribute('aria-label');
      if (!context.isAccountLabel(label)) continue;
      const parsed = context.parseAccountLabel(label);
      if (!parsed) return 'mismatch';
      accounts.add(parsed);
    }
    if (!accounts.size) return 'loading';
    if (accounts.size !== 1 || !accounts.has(canonical(email))) return 'mismatch';
    const names = visible('input[id$="name-input"]');
    const parents = visible('input[id$="locked-org-picker"]');
    const text = document.body.innerText;
    if (submitted || !/(?:新建项目|New Project)/i.test(text) || names.length !== 1 || parents.length !== 1
        || !/^(?:无组织|没有组织|No organization|无组织机构)$/i.test(parents[0].value.trim())
        || !enabled(names[0]) || visible('[aria-invalid=true],[role=alert]').length) return 'unknown';
    if (names[0].value !== project) {
      if (names[0].value && !/^(?:My Project|我的项目)\s*\d*$/i.test(names[0].value.trim())) return 'mismatch';
      if (action !== 'prepare') return 'blank';
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      set.call(names[0], project);
      names[0].dispatchEvent(new Event('input', { bubbles: true }));
      names[0].dispatchEvent(new Event('change', { bubbles: true }));
      return 'prepared';
    }
    const ids = Array.from(text.matchAll(/(?:项目\s*ID|Project ID)\s*[:：]\s*([a-z0-9-]+)(?=[\s。.]|$)/gi));
    const buttons = visible('button').filter(el => /^(创建|Create)$/i.test(el.innerText.trim()));
    if (ids.length !== 1 || ids[0][1] !== project || buttons.length !== 1 || !enabled(buttons[0])) return 'unknown';
    if (action !== 'create') return 'ready';
    submitted = true;
    buttons[0].click();
    return 'clicked';
  }

  // Verify the signed-in Cloud identity and active project from explicit
  // interactive controls, never from prose or the URL alone.
  function cloudContext({ email, project, serviceAccount }) {
    if (!email || !/^[a-z][a-z0-9-]{4,28}[a-z0-9]$/.test(project || '')) return 'mismatch';
    let url;
    try { url = new URL(location.href); } catch { return 'mismatch'; }
    if (window !== window.top || url.origin !== CLOUD || url.username || url.password) return 'mismatch';
    if (url.searchParams.getAll('project').length !== 1 || url.searchParams.get('project') !== project) return 'mismatch';
    if (serviceAccount && canonical(serviceAccount) !== canonical(serviceAccountEmail(project))) return 'mismatch';
    const accounts = new Set();
    const projects = new Set();
    for (const item of visible('[aria-label]')) {
      if (!item.matches('button,[role=button]')) continue;
      const label = item.getAttribute('aria-label') || '';
      if (context.isAccountLabel(label)) {
        const parsed = context.parseAccountLabel(label);
        if (!parsed) return 'mismatch';
        accounts.add(parsed);
      }
      const picker = /(?:currently working in|switch projects?|project (?:selector|picker)|current project|selected project|项目选择器|当前项目|正在使用)/i.test(label);
      if (!picker) continue;
      for (const value of [...context.projectIds(label), ...context.projectIds(item.innerText || '')]) projects.add(value.toLowerCase());
      const visibleText = clean(item.innerText || '');
      if (/^[a-z][a-z0-9-]{4,28}[a-z0-9]$/i.test(visibleText)) projects.add(visibleText);
    }
    if (!accounts.size) return 'loading';
    if (accounts.size !== 1 || !accounts.has(canonical(email))) return 'mismatch';
    if (!projects.size) return 'loading';
    if (projects.size !== 1 || !projects.has(project.toLowerCase())) return 'mismatch';
    return null;
  }

  function one(items) {
    return items.length === 1 ? items[0] : null;
  }

  function blockingDialog() {
    return visible('mat-dialog-container,dialog[open],[role=dialog],[aria-modal=true]')
      .some(el => {
        if (el.classList.contains('mat-drawer-collapsed')) return false;
        const text = clean(el.innerText || '');
        // Cloud's first-visit onboarding callout is dismissible and does not
        // gate project creation; closing the real Create button still works.
        if (/Continue where you left off/i.test(text) && /recently viewed/i.test(text)) return false;
        return true;
      });
  }

  function serviceAccountList(cmd) {
    const error = cloudContext(cmd);
    if (error) return error;
    if (new URL(location.href).pathname !== SERVICE_ACCOUNTS) return 'mismatch';
    const email = serviceAccountEmail(cmd.project);
    const text = document.body.innerText || '';
    const escaped = email.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    if (new RegExp('(?:^|[^a-z0-9._%+-])' + escaped + '(?=$|[^a-z0-9._%+-])', 'im').test(text)) return 'created';
    const create = visible('button,[role=button],material-button').filter(el => enabled(el)
      && /^(?:create service account|创建服务账号)$/i.test(clean(el.innerText || el.getAttribute('aria-label') || '')));
    if (create.length === 1) return 'absent';
    if (/no rows to display|暂无.*服务账号|创建服务账号|create service account/i.test(text)) return 'absent';
    return 'loading';
  }

  function fieldDescription(input) {
    const parts = [input.getAttribute('aria-label') || ''];
    for (const id of (input.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)) {
      const label = document.getElementById(id);
      if (label) parts.push(label.innerText || label.textContent || '');
    }
    const parent = input.closest?.('mat-form-field,.mat-mdc-form-field,.mdc-text-field,[class*="form-field"],[class*="text-field"]');
    if (parent) parts.push(parent.innerText || parent.textContent || '');
    return clean(parts.join(' '));
  }

  function serviceAccountInputs() {
    const inputs = visible('input').filter(el => {
      const kind = String(el.type || el.getAttribute('type') || 'text').toLowerCase();
      return kind === 'text' && !/search|搜索/i.test(el.getAttribute('aria-label') || '');
    });
    if (inputs.length !== 3) return null;
    const descriptions = inputs.map(fieldDescription);
    const choose = pattern => one(inputs.filter((_, index) => pattern.test(descriptions[index])));
    let display = choose(/display name for this service account|service account name|服务账号名称|显示名称/i);
    let serviceId = choose(/service account id|服务账号\s*id/i);
    let description = choose(/service account description|describe what this service account will do|服务账号说明|服务账号描述/i);
    if (!display || !serviceId || !description) [display, serviceId, description] = inputs;
    if (new Set([display, serviceId, description]).size !== 3) return null;
    return { display, id: serviceId, description };
  }

  function setInput(input, value) {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (setter) setter.call(input, value);
    else input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function serviceAccountForm(cmd, action) {
    const error = cloudContext(cmd);
    if (error) return error;
    if (new URL(location.href).pathname !== SERVICE_ACCOUNT_CREATE) return 'mismatch';
    if (!/create service account|创建服务账号/i.test(document.body.innerText || document.title || '')) return 'unknown';
    const inputs = serviceAccountInputs();
    if (!inputs) return 'loading';
    const fields = [inputs.display, inputs.id, inputs.description];
    const expected = [SERVICE_ACCOUNT_NAME, SERVICE_ACCOUNT_ID, SERVICE_ACCOUNT_DESCRIPTION];
    const values = fields.map(input => (input.value || '').trim());
    if (values.some((value, index) => value && value !== expected[index])) return 'mismatch';
    if (visible('[aria-invalid=true]').length) return 'unknown';
    const complete = values.every((value, index) => value === expected[index]);
    if (complete) {
      if (action === 'read' || action === 'prepare') return 'ready';
      if (action !== 'service') return 'mismatch';
      const buttons = visible('button,[role=button],material-button').filter(el => enabled(el)
        && /^(?:create and close|创建并关闭)$/i.test(clean(el.innerText || el.getAttribute('aria-label') || '')));
      if (buttons.length !== 1) return 'unknown';
      const key = cmd.project + '/service';
      if (spentAccounts.has(key)) return 'unknown';
      spentAccounts.add(key);
      buttons[0].click();
      return 'clicked';
    }
    if (action !== 'prepare') return 'blank';
    for (let index = 0; index < fields.length; index += 1) {
      if (values[index] !== expected[index]) setInput(fields[index], expected[index]);
    }
    return 'prepared';
  }

  const spentAccounts = new Set();
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

  async function waitFor(read, milliseconds) {
    const deadline = Date.now() + milliseconds;
    while (Date.now() < deadline) {
      const value = read();
      if (value) return value;
      await pause(100);
    }
    return null;
  }

  function rowAddresses(row) {
    return (row.innerText.match(/[\w.+-]+@[\w.-]+\.[a-z]{2,}/gi) || []).map(canonical);
  }

  function inviteEmailInput() {
    return one(visible('input[aria-label="Email address"]'));
  }

  async function inviteServiceAccount(cmd) {
    const { email, cid, project, serviceAccount } = cmd;
    if (!email || !/^\d{10}$/.test(cid || '') || !/^[a-z][a-z0-9-]{4,28}[a-z0-9]$/.test(project || '')
        || !serviceAccount || canonical(serviceAccount) !== canonical(serviceAccountEmail(project))) return 'mismatch';
    const wanted = canonical(serviceAccount);
    if (visible('tr,[role=row]').some(row => rowAddresses(row).includes(wanted))) return 'existing';
    let input = inviteEmailInput();
    if (!input) {
      const add = visible('[aria-label]').filter(el => el.matches('button,[role=button],material-button,material-fab')
        && enabled(el) && /^(?:add user|添加用户|新增使用者|사용자 추가|ユーザーを追加)$/.test(clean(el.getAttribute('aria-label'))));
      if (add.length !== 1) return 'unknown';
      add[0].click();
      input = await waitFor(inviteEmailInput, 5000);
      if (!input) return 'manual';
    }
    setInput(input, serviceAccount);
    await waitFor(() => clean(input.value || '') === wanted, 1500);
    if (clean(input.value || '') !== wanted) return 'unknown';
    const radios = visible('[role=radio],input[type=radio],material-radio').filter(el => {
      if (el.getAttribute('aria-disabled') === 'true') return false;
      const label = clean(el.innerText || el.getAttribute('aria-label') || '').replace(/\bradio_button_(?:un)?checked\b/gi, '').trim();
      return label === 'standard';
    });
    if (radios.length !== 1) return 'unknown';
    const radio = radios[0];
    const checked = () => radio.getAttribute('aria-checked') === 'true' || radio.checked === true || radio.getAttribute('checked') !== null;
    if (!checked()) {
      radio.click();
      await waitFor(checked, 3000);
    }
    if (!checked()) return 'unknown';
    const send = visible('button,[role=button],material-button').filter(el => enabled(el)
      && /^(?:send invitation|add account|发送邀请|添加账号)$/i.test(clean(el.innerText || el.getAttribute('aria-label') || '')));
    if (send.length !== 1) return 'unknown';
    const key = project + '/invite';
    if (spentInvites.has(key)) return 'unknown';
    spentInvites.add(key);
    // The Ads shell can leave its full-viewport loading indicator mounted
    // after the table has loaded; let pointer input reach the real dialog.
    for (const overlay of document.querySelectorAll('ipl-progress-indicator')) {
      overlay.style.setProperty('pointer-events', 'none', 'important');
    }
    try { send[0].scrollIntoView({ block: 'center' }); send[0].focus(); } catch {}
    const rect = send[0].getBoundingClientRect();
    return { state: 'ready', x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  }

  const spentInvites = new Set();

  chrome.runtime.onMessage.addListener((cmd, sender, reply) => {
    if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL('auto-magic.html')
        || cmd?.type !== 'auto-magic:api-setup') return false;
    let result = { state: 'unknown' };
    if (document.readyState !== 'complete') result = { state: 'loading' };
    else if (location.origin === 'https://ads.google.com' && location.pathname === '/aw/accountaccess/users'
        && cmd.action === 'invite') {
      inviteServiceAccount(cmd).then(result => reply(typeof result === 'string' ? { state: result } : result), () => reply({ state: 'unknown' }));
      return true;
    } else if (blockingDialog()) result = { state: 'manual' };
    else if (location.origin === 'https://ads.google.com' && location.pathname === '/aw/accountaccess/users'
        && cmd.action === 'read') result = admin(cmd);
    else if (location.origin === CLOUD && location.pathname === SERVICE_ACCOUNTS
        && cmd.action === 'read') result = { state: serviceAccountList(cmd) };
    else if (location.origin === CLOUD && location.pathname === SERVICE_ACCOUNT_CREATE
        && ['read', 'prepare', 'service'].includes(cmd.action)) result = { state: serviceAccountForm(cmd, cmd.action) };
    else if (location.origin === 'https://console.cloud.google.com' && location.pathname === '/projectcreate'
        && ['read', 'prepare', 'create'].includes(cmd.action)) result = { state: projectForm(cmd) };
    reply(result);
    return false;
  });
})();
