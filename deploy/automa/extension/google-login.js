// Sign-in requests come only from the local executor's private extension page.
(() => {
  'use strict';
  if (window !== window.top || location.origin !== 'https://accounts.google.com') return;

  const route = /^\/(?:v[23]\/signin|signin(?:\/v[23])?)\/(accountchooser|identifier|challenge\/(?:pwd|selection|totp)|speedbump\/passkeyenrollment)\/?$/;
  const emailToken = /[a-z0-9_.+%-]+@[a-z0-9.-]+\.[a-z]{2,}/gi;
  const address = new RegExp('^' + emailToken.source + '$', 'i');
  const actions = 'button,[role=button],[role=link]';
  const explicitAuthenticator = /^(?:get a verification code from (?:the |your )?(?:google )?authenticator app|(?:从|使用)\s*Google\s*(?:身份验证器|驗證器).*(?:代码|代碼|验证码|驗證碼))$/i;
  const authenticatorLabel = /^(?:(?:google )?authenticator(?: app)?|Google\s*(?:身份验证器|驗證器))$/i;
  const controls = {
    identifier: [
      'input#identifierId:is([type=email],[type=text]),input[name=identifier][type=email]',
      '#identifierNext button,button#identifierNext',
    ],
    'challenge/pwd': [
      'input[type=password][name=Passwd],input[type=password][autocomplete=current-password]',
      '#passwordNext button,button#passwordNext',
    ],
    'challenge/totp': [
      'input:is(#totpPin,[name=totpPin]):is([type=tel],[type=text],[type=number])',
      '#totpNext button,button#totpNext',
    ],
  };
  const stages = {
    accountchooser: 'chooser', identifier: 'identifier', 'challenge/pwd': 'password',
    'challenge/selection': 'authenticator', 'challenge/totp': 'totp',
    'speedbump/passkeyenrollment': 'passkey',
  };
  const submitted = new Set();

  function visible(el) {
    if (!el.getClientRects().length || el.closest('[hidden],[aria-hidden=true],[inert]')) return false;
    for (let node = el; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.visibility !== 'visible' || style.display === 'none' || style.opacity === '0') return false;
    }
    return true;
  }

  const shown = selector => Array.from(document.querySelectorAll(selector)).filter(visible);
  const enabled = el => !el.matches(':disabled,[readonly]') && !el.closest('[aria-disabled=true]');

  function accountAddresses(el) {
    return [el.getAttribute('data-email'), el.getAttribute('data-identifier'), el.textContent]
      .map(raw => raw?.trim().toLowerCase()).filter(value => value && address.test(value));
  }

  function accountProblem(email) {
    const candidates = new Set();
    for (const el of shown('#profileIdentifier,[data-email],[data-identifier]')) {
      for (const value of accountAddresses(el)) candidates.add(value);
    }
    // The current account switcher displays the address in a child of the link.
    // Its accessible label must independently identify the same account.
    const chips = shown('main [role=link][aria-label] [jsname="bQIQze"]');
    if (chips.length > 1) return 'account-ambiguous';
    for (const chip of chips) {
      const link = chip.closest('[role=link]');
      const value = chip.innerText.trim().toLowerCase();
      const labels = link.getAttribute('aria-label')?.toLowerCase().match(emailToken) || [];
      if (!address.test(value) || !labels.length) return 'account-missing';
      if (labels.length !== 1 || link.innerText.trim().toLowerCase() !== value) return 'account-ambiguous';
      if (labels[0] !== value) return 'account-mismatch';
      candidates.add(value);
    }
    if (!candidates.size) return 'account-missing';
    if (candidates.size > 1) return 'account-ambiguous';
    return candidates.has(email) ? null : 'account-mismatch';
  }

  function accountChoice(email) {
    const choices = new Map();
    for (const entry of shown('[data-identifier],[data-email]')) {
      const button = entry.closest(actions + ',a[href]');
      if (!button || !visible(button)) continue;
      if (!choices.has(button)) choices.set(button, new Set(accountAddresses(button)));
      for (const value of accountAddresses(entry)) choices.get(button).add(value);
    }
    const matches = [...choices].filter(([, addresses]) => addresses.has(email));
    if (matches.length !== 1 || matches[0][1].size !== 1) return null;
    return matches[0][0];
  }

  function authenticatorChoice() {
    const options = shown(actions + ',[data-challengetype]').filter(el => {
      const text = (el.innerText || el.textContent).trim().replace(/\s+/g, ' ');
      return explicitAuthenticator.test(text)
        || (el.closest('[data-challengetype]') && authenticatorLabel.test(text));
    });
    // Nested action wrappers can display the same text. Count independent choices.
    const leaves = options.filter(el => !options.some(other => el !== other && el.contains(other)));
    return leaves.length === 1 ? leaves[0] : null;
  }

  function passkeyProblem(email) {
    const found = [...new Set((document.body.innerText || '').toLowerCase().match(emailToken) || [])];
    if (!found.length) return 'account-missing';
    if (found.length !== 1 || found[0] !== email) return 'account-mismatch';
    return null;
  }

  function passkeyDismiss() {
    const options = shown(actions).filter(el => enabled(el)
      && /^(?:Not now|现在不|暂不|稍后再说)$/i.test((el.innerText || el.textContent).trim().replace(/\s+/g, ' ')));
    // Avoid counting nested wrappers that display the same action text.
    return options.filter(el => !options.some(other => el !== other && el.contains(other)));
  }

  const manual = reason => ({ state: 'manual', reason });

  function inspect(email) {
    const page = route.exec(location.pathname)?.[1];
    if (!page || !address.test(email)) return manual('unsupported-page');
    if (document.readyState !== 'complete') return { state: 'loading' };
    if (shown('dialog[open],[aria-modal=true],iframe[src*="/recaptcha/"]').length
        || shown('h1,[role=heading]').some(el => /couldn.t sign you in|browser or app may not be secure|无法登录|不安全的浏览器/i.test(el.textContent))) {
      return manual('security-check');
    }
    if (shown('[aria-invalid=true]').length || shown('[role=alert]').some(el => el.textContent.trim())) {
      return manual('page-warning');
    }
    const state = stages[page];
    if (submitted.has(state)) return { state: 'loading' };
    if (state === 'passkey') {
      const problem = passkeyProblem(email);
      if (problem) return manual(problem);
      const choices = passkeyDismiss();
      if (choices.length !== 1) return manual(choices.length ? 'choice-unavailable' : 'control-missing');
      return { state, button: choices[0] };
    }
    if (state !== 'identifier' && state !== 'chooser') {
      const problem = accountProblem(email);
      if (problem) return manual(problem);
    }
    if (state === 'chooser' || state === 'authenticator') {
      const button = state === 'chooser' ? accountChoice(email) : authenticatorChoice();
      return button && enabled(button) ? { state, button } : manual('choice-unavailable');
    }
    const [selector, next] = controls[page];
    const fields = shown(selector);
    const buttons = shown(next);
    if (!fields.length || !buttons.length) return manual('control-missing');
    if (fields.length !== 1 || buttons.length !== 1) return manual('control-ambiguous');
    if (!enabled(fields[0]) || !enabled(buttons[0])) return manual('control-disabled');
    const [field] = fields;
    if (page === 'identifier' && field.value && field.value.trim().toLowerCase() !== email) {
      return manual('account-mismatch');
    }
    return { state, field, button: buttons[0] };
  }

  function submit({ step, value }, email, current) {
    if (!current.button || current.state !== step) return manual(current.reason || 'page-changed');
    if (!current.field) {
      if (value !== undefined && value !== '') return manual('invalid-entry');
      submitted.add(step);
      current.button.click();
      return { state: 'submitted' };
    }
    if (typeof value !== 'string') return manual('invalid-entry');
    if (step === 'identifier' && value.toLowerCase() !== email) return manual('account-mismatch');
    if (step !== 'identifier' && current.field.value) return manual('existing-value');
    if (step === 'password' && (!value || value.length > 2048)) return manual('invalid-entry');
    if (step === 'totp' && !/^\d{6}$/.test(value)) return manual('invalid-entry');

    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setValue.call(current.field, value);
    current.field.dispatchEvent(new Event('input', { bubbles: true }));
    current.field.dispatchEvent(new Event('change', { bubbles: true }));
    const checked = inspect(email);
    if (checked.state !== step || checked.field !== current.field || checked.button !== current.button
        || checked.field.value !== value) {
      if (current.field.value === value) setValue.call(current.field, '');
      return manual(checked.reason || 'field-changed');
    }
    submitted.add(step);
    checked.button.click();
    return { state: 'submitted' };
  }

  chrome.runtime.onMessage.addListener((command, sender, reply) => {
    if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL('auto-magic.html')
        || command?.type !== 'auto-magic:google-login') return false;
    const email = typeof command.email === 'string' ? command.email.toLowerCase() : '';
    const current = inspect(email);
    const { state, reason } = command.action === 'read' ? current
      : command.action === 'submit' ? submit(command, email, current) : manual('invalid-entry');
    reply(reason ? { state, reason } : { state });
    return false;
  });
})();
