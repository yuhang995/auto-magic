// Isolated, top-level Cloud observer. Only the packaged executor page can request a click.
(() => {
  'use strict';
  const api = chrome.runtime;
  const origin = 'https://console.cloud.google.com';
  const library = '/apis/library/googleads.googleapis.com';
  const metrics = '/apis/api/googleads.googleapis.com/metrics';
  const overview = '/google/ads-apis/overview';
  const spent = new Set();
  const context = globalThis.AutoMagicContext;
  const clean = value => context.clean(value);
  const denial = 'Your application for explorer level access was not approved.';

  function visible(el) {
    if (!el.isConnected || !el.getClientRects().length) return false;
    for (let node = el; node; node = node.parentElement || node.getRootNode()?.host) {
      if (node.matches('[aria-hidden=true],[hidden],[inert]')) return false;
      const style = getComputedStyle(node);
      if (style.visibility !== 'visible' || style.opacity === '0' || style.display === 'none') return false;
    }
    return true;
  }

  // Cloud's active account and project picker may be inside open shadow roots.
  // A project query string, the page title or a matching email in prose is insufficient.
  function controls(email, project) {
    const roots = [document], users = new Set(), buttons = [];
    let selected = false, dialog = false;
    for (const root of roots) {
      for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) roots.push(el.shadowRoot);
        if (!el.matches('button,[role=button],a,[aria-label],mat-dialog-container,[role=dialog],[role=alertdialog],dialog')
            || !visible(el)) continue;
        if (el.matches('mat-dialog-container,[role=dialog],[role=alertdialog],dialog')
            && !el.matches('.ft-message-bar')) dialog = true;
        const label = clean(el.getAttribute('aria-label'));
        const interactive = el.matches('button,[role=button]');
        if (interactive && context.isAccountLabel(label)) {
          const parsed = context.parseAccountLabel(label);
          if (!parsed) return null;
          users.add(parsed);
        }
        if (!el.matches('button,[role=button],a')) continue;
        const text = clean(el.innerText);
        // Only an interactive control whose accessible name describes the
        // current/selected project (or "currently working in ... / switch
        // projects") proves the active project. A plain link whose text happens
        // to equal the project ID, or a label that is only the project ID,
        // cannot stand in for the vanished picker.
        const picker = interactive && /(?:\b(?:current|selected|select a|switch) projects?\b|\bcurrently working in\b|\bproject (?:selector|picker)\b|^project\s*[:：]|选择项目|当前项目|所选项目|当前正在使用|正在使用|^项目\s*[:：])/i.test(label);
        if (picker) {
          const ids = label.split(/[^a-zA-Z0-9._-]+/);
          const labelProjects = context.projectIds(label);
          const textProjects = context.projectIds(text);
          const mentioned = [...labelProjects, ...textProjects];
          const wanted = project.toLowerCase();
          // Every explicit project identifier in the accessible label and the
          // visible text must agree with the URL/task project.
          if (mentioned.some(value => value !== wanted)) return null;
          if (text !== project && !labelProjects.includes(wanted) && !ids.includes(project)) return null;
          if (/^[a-z][a-z0-9-]{4,28}[a-z0-9]$/i.test(text) && text.toLowerCase() !== wanted) return null;
          selected = true;
        }
        buttons.push({ el, text, label });
      }
    }
    if (!selected || users.size !== 1 || !users.has(context.canonicalEmail(email))) return null;
    return { buttons, dialog };
  }

  function actionButton(buttons, pattern) {
    const matches = buttons.filter(b => pattern.test(b.text) || pattern.test(b.label));
    if (matches.length > 1) return { ambiguous: true };
    if (!matches.length) return {};
    const [{ el, text, label }] = matches;
    if ((text && !pattern.test(text)) || (label && !pattern.test(label))) return { ambiguous: true };
    if (!el.matches('button,[role=button]') || el.matches(':disabled')
        || el.closest('[disabled],[aria-disabled=true]') || getComputedStyle(el).pointerEvents === 'none') {
      return { blocked: true };
    }
    return { button: el };
  }

  function service(path, body, buttons) {
    // Cloud's Enable button uses visible text "Enable" but aria-label
    // "enable this API"; both must match the same pattern or actionButton
    // treats the control as ambiguous and the flow waits forever.
    const enable = actionButton(buttons, /^(?:enable|启用)(?:\s+(?:this\s+)?API)?$/i);
    const managed = path === library && buttons.some(b => /^(?:Manage|管理)$/i.test(b.text || b.label));
    const active = managed || /^(?:status\s*[:：]?\s*enabled|状态\s*[:：]?\s*已启用|disable API|(?:停用|禁用)\s*API)$/im.test(body);
    if (enable.ambiguous || enable.blocked || (active && (enable.button || /^(?:status\s*[:：]?\s*disabled|状态\s*[:：]?\s*已停用)$/im.test(body)))) {
      return { state: 'unknown' };
    }
    if (active) return { state: 'enabled' };
    if (path === metrics && /^(?:status\s*[:：]?\s*disabled|状态\s*[:：]?\s*已停用)$/im.test(body)) {
      return { state: 'disabled' };
    }
    if (path === library && enable.button) return { state: 'disabled', button: enable.button };
    return { state: 'unknown' };
  }

  function access(body, buttons) {
    const denied = body.split('\n').includes(denial);
    // The console appends "Please check back in a few minutes." on the same line,
    // so allow trailing text after the pending sentence.
    const pending = /^Your application for explorer level access is (?:currently )?(?:under review|pending)\.(?:\s+.*)?$/im.test(body)
      || /^您申请的探索者级别访问权限目前正在审核中[。.]?(?:\s+.*)?$/m.test(body);
    const levels = new Set(Array.from(body.matchAll(
      /^(?:current access level|当前访问权限级别)\s*[:：]?\s*(explorer|basic|standard|test|探索者|基本|标准|测试)(?: access)?$/gim
    ), m => m[1].toLowerCase()));
    const grant = body.match(/^You currently have (explorer|basic|standard) access to the API\.?$/im);
    if (grant) levels.add(grant[1].toLowerCase());
    const test = levels.has('test') || levels.has('测试');
    const approved = levels.size === 1 && !test;
    // A Test level may coexist with an explicit rejection or a pending application.
    if (levels.size > 1 || Number(denied) + Number(pending) + Number(approved) > 1) return { state: 'unknown' };
    const other = body.split('\n').filter(line => line !== denial).join('\n');
    if (/not approved|denied|rejected|未获批准|拒绝/i.test(other)) return { state: 'unknown' };
    if (pending) return { state: 'pending' };
    if (/under review|\bpending\b|submitted|正在审核|审核中|待审|已提交/i.test(body)) return { state: 'unknown' };
    if (denied) return { state: 'denied' };
    if (approved) return { state: 'approved' };
    if (!test) return { state: 'unknown' };
    const next = /^(?:next access level|下一个访问权限级别)\s*[:：]?\s*(?:explorer(?: access)?|探索者)$/im.test(body);
    const apply = actionButton(buttons, /^(?:Apply for access|申请访问权限)$/i);
    if (apply.ambiguous || (body.match(/^(?:next access level|下一个访问权限级别)/gim) || []).length > 1) {
      return { state: 'unknown' };
    }
    if (next && apply.button) return { state: 'eligible', button: apply.button };
    return { state: 'test' };
  }

  let consentClickAt = 0;
  function acceptCloudTerms() {
    if (Date.now() - consentClickAt < 800) return true;
    const roots = [document];
    for (let index = 0; index < roots.length; index += 1) {
      for (const el of roots[index].querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
    }
    for (const root of roots) {
      const dialogs = Array.from(root.querySelectorAll(
        'mat-dialog-container,[role=dialog],[role=alertdialog],dialog[open],[aria-modal=true]'
      )).filter(visible);
      for (const dialog of dialogs) {
        if (!/I agree to the (?:Google Cloud|Google Cloud Platform) Terms of Service/i.test(dialog.innerText || '')) continue;
        const agree = Array.from(dialog.querySelectorAll('button,[role=button]')).filter(visible)
          .find(el => /^Agree and continue$/i.test(clean(el.innerText || el.getAttribute('aria-label'))));
        if (!agree) continue;
        const terms = Array.from(dialog.querySelectorAll('mat-checkbox')).find(el =>
          el.getAttribute('formcontrolname') === 'umbrella' || /I agree to/i.test(el.innerText || el.textContent || ''));
        const input = terms?.querySelector('input[type=checkbox]');
        const checked = terms?.classList.contains('mat-mdc-checkbox-checked') || input?.checked;
        if (!checked && terms) (input || terms).click();
        const clickAgree = () => {
          if (agree.isConnected && !agree.disabled && !agree.matches('[disabled]')) agree.click();
        };
        if (agree.disabled || agree.matches('[disabled]')) setTimeout(clickAgree, 350);
        else clickAgree();
        consentClickAt = Date.now();
        return true;
      }
    }
    return false;
  }

  function observe({ email, project }) {
    const url = new URL(location.href);
    const projects = url.searchParams.getAll('project');
    if (window !== window.top || url.origin !== origin || url.username || url.password
        || ![library, metrics, overview].includes(url.pathname)
        || typeof email !== 'string' || !/^[\w.+-]+@[\w.-]+\.[a-z]{2,}$/i.test(email)
        || typeof project !== 'string' || !/^[a-z][a-z0-9-]{4,28}[a-z0-9]$/.test(project)
        || projects.length !== 1 || projects[0] !== project) return { state: 'mismatch' };
    if (document.readyState !== 'complete' || !document.body) return { state: 'loading' };
    const body = document.body.innerText.split(/\r?\n/).map(clean).filter(Boolean).join('\n');
    if (/permission denied|insufficient permissions|missing required permission|权限遭拒|缺少.{0,20}权限|权限不足/i.test(body)) {
      return { state: 'permissions' };
    }
    if (/I agree to the (?:Google Cloud|Google Cloud Platform) Terms of Service/i.test(body)
        && /Agree and continue/i.test(body) && acceptCloudTerms()) {
      return { state: 'loading' };
    }
    const page = controls(email, project);
    if (!page) return { state: 'mismatch' };
    // Product pages mention "Terms of Service" in normal descriptive copy; only
    // an actual consent action/notice (agree and continue, I agree to, accept
    // the terms) is a manual gate.
    if (page.dialog || /verify (?:your identity|it.s you)|confirm your identity|agree (?:and|&) continue|\bi agree to\b|\baccept (?:the )?(?:terms|conditions)\b|身份验证|验证身份|同意并继续|我同意|接受.{0,10}条款|违反|限制政策|policy violation/i.test(body)) {
      return { state: 'manual' };
    }
    if (!/\bGoogle\s*Ads\s*API\b/i.test(body)) return { state: 'unknown' };
    return url.pathname === overview ? access(body, page.buttons) : service(url.pathname, body, page.buttons);
  }

  function perform(request) {
    if (!['read', 'enable', 'apply'].includes(request.action)) return 'unknown';
    // Never reuse an element from a previous read. The client separately seals
    // the intent before dispatch so that navigation or restart cannot spend it again.
    const { state, button } = observe(request);
    if (request.action === 'read') return state;
    const expected = request.action === 'enable' ? 'disabled' : 'eligible';
    if (state !== expected || !button) return state;
    const key = request.project + '/' + request.action;
    if (spent.has(key)) return 'unknown';
    spent.add(key);
    button.click();
    return 'clicked';
  }

  api.onMessage.addListener((request, sender, respond) => {
    if (request?.type !== 'auto-magic:ads-cloud' || sender?.id !== api.id
        || sender.url !== api.getURL('auto-magic.html')) return;
    let state = 'unknown';
    try { state = perform(request); } catch { /* Do not expose page text or account data. */ }
    respond({ state });
    return true;
  });
})();
