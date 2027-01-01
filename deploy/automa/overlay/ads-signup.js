// Shared, side-effect-free DOM queries for the Ads signup content script.
import { accountEmailKey } from './google-account-email.js';

export const BUTTON = 'button,a[href],material-button,[role="button"],[role="link"]';
export const CHECKBOX = 'input[type="checkbox"],[role="checkbox"]';
export const RADIO = 'input[type="radio"],[role="radio"]';
export const FIELD = 'input:not([type=hidden]):not([type=file]),textarea,select,[role="combobox"]';
export const LABEL = 'label,legend,h1,h2,h3,h4,[role="heading"],p,div,span';

export function visible(element) {
  return element?.isConnected && element.getClientRects().length > 0
    && !element.closest('[hidden],[inert],[aria-hidden="true"]')
    && getComputedStyle(element).visibility === 'visible';
}

export const enabled = el => visible(el) && !el.closest('[disabled],[aria-disabled="true"]')
  && !el.matches(':disabled');
export const clean = value => (value || '').normalize('NFKC').replace(/\p{Cf}/gu, '')
  .replace(/\s+/g, ' ').trim();
export const title = el => clean(el?.innerText);
export const all = (root, selector) => Array.from(root.querySelectorAll(selector)).filter(visible);
export const one = items => items.length === 1 ? items[0] : null;

export function controlName(el) {
  const ids = el.getAttribute('aria-labelledby')?.split(/\s+/) ?? [];
  const own = clean(el.getAttribute('aria-label'))
    || clean(ids.map(id => document.getElementById(id)?.innerText).join(' '))
    || clean(Array.from(el.labels ?? [], title).join(' '))
    || clean(el.getAttribute('placeholder'));
  if (own) return own;
  // Some custom inputs (Material/Google addresses) carry no aria/label
  // association; their visible field label is the nearest ancestor wrapper.
  let parent = el.parentElement;
  for (let depth = 0; depth < 4 && parent; depth += 1, parent = parent.parentElement) {
    const nearby = clean(parent.innerText);
    if (nearby && nearby.length <= 80) return nearby;
  }
  return title(el);
}

export function matches(root, selector, label) {
  const isMatch = text => typeof label === 'string' ? text === label : label.test(text);
  const candidates = all(root, selector).filter(el => isMatch(controlName(el)) || isMatch(title(el)));
  // Google Material often nests a button in another labelled element.
  return candidates.filter(el => !candidates.some(child => el !== child && el.contains(child)));
}

export const find = (root, selector, name) => one(matches(root, selector, name));
export const button = (root, name) => find(root, BUTTON, name);
export const chosen = el => el.checked === true || el.getAttribute('aria-checked') === 'true'
  || el.getAttribute('aria-pressed') === 'true' || Boolean(el.querySelector('input:checked'));

export function currentAccount(params, signup) {
  // Don't accept identity proof from form fields, suggested domains or a message in the page body.
  const cids = new Set();
  const emails = new Map();
  const headers = all(document,
    'account-ids,account-ids .account-info,header,[role="banner"],' +
    '[aria-label*="Google Account"],[aria-label*="Google 账号"],[aria-label*="Google 帳戶"]');
  const texts = headers.flatMap(el => [title(el), el.title, el.getAttribute('aria-label')]);
  // The compact Ads navigation hides the text of the active account. Its
  // dedicated account-ids header still carries the same active customer title.
  // Never read a customer list or infer the customer from URL parameters.
  for (const info of document.querySelectorAll('account-ids .account-info[title]')) {
    const active = clean(info.title).match(/^\d{3}-\d{3}-\d{4}(?=\s|$)/);
    if (active) texts.push(active[0]);
  }
  for (const address of document.querySelectorAll('account-ids .email')) texts.push(address.textContent);
  for (const text of texts.map(clean)) {
    for (const match of text.matchAll(/\b\d{3}-\d{3}-\d{4}\b/g)) cids.add(match[0].replaceAll('-', ''));
    for (const match of text.matchAll(/[a-z0-9_.%+-]+@[a-z0-9.-]+\.[a-z]{2,}/gi)) {
      emails.set(accountEmailKey(match[0]), match[0].toLowerCase());
    }
  }
  // A localized Ads tab may read "Campaigns - 123-456-7890 - Google Ads".
  // Treat all formatted customer numbers in such a title as competing evidence.
  // An arbitrary title, page body, or URL routing ID is never the active CID.
  const tab = clean(document.title);
  if (/^\d{3}-\d{3}-\d{4}\b/.test(tab)
      || /(?:^|\s[-–—|]\s)\d{3}-\d{3}-\d{4}\s[-–—|]\sGoogle (?:Ads|广告|廣告)$/i.test(tab)) {
    for (const match of tab.matchAll(/\b\d{3}-\d{3}-\d{4}\b/g)) cids.add(match[0].replaceAll('-', ''));
  }
  const email = clean(params.email).toLowerCase();
  const identity = {};
  if (emails.size === 1) {
    const [key, observed] = emails.entries().next().value;
    // Keep the verified spelling from the task for later executor checks.
    identity.email = accountEmailKey(email) === key ? email : observed;
  }
  if (cids.size === 1) identity.cid = one([...cids]);
  if (emails.size > 1 || cids.size > 1) return { identity, error: 'identity-ambiguous' };

  const cid = clean(params.cid).replaceAll('-', '');
  if ((cid && identity.cid && cid !== identity.cid) || (email && identity.email && email !== identity.email)) {
    return { identity, error: 'identity-mismatch' };
  }
  if ((!email && !cid) || (email && !identity.email) || (cid && !identity.cid)
      || (signup && !email) || (!signup && !identity.cid)) {
    return { identity, error: 'identity-missing' };
  }
  return { identity };
}

export function activeRoot() {
  const dialogs = all(document, 'dialog[open],[role="dialog"],[role="alertdialog"],[aria-modal="true"]')
    .filter(el => title(el) && (el.getAttribute('aria-modal') === 'true' || all(el, BUTTON + ',' + FIELD).length));
  const foreground = dialogs.filter(el => !dialogs.some(child => child !== el && el.contains(child)));
  return foreground.length ? one(foreground) : document.body;
}

// Stable manual stops from the old runner. Return only fixed codes so that no
// login prompt, payment text, or other page contents reach a task log.
export function signupInterruption(root) {
  const text = title(root).replace(/[’‘]/g, "'");
  if (/suspicious activity|unusual activity|unrecognized activity|可疑活[动動]|异常活动|actividad (?:sospechosa|inusual)|의심스러운 활동/i.test(text)
      && /(?:change|reset|update) (?:your )?password|(?:更改|修改|重设|重置).{0,10}(?:密码|密碼)|cambiar (?:tu |su )?contraseña|비밀번호를 (?:변경|바꾸)/i.test(text)) {
    return 'signup-login-protection';
  }
  if (/\bOR_CCREU_[A-Z0-9_]+\b|We couldn't complete this action.*(?:another|different) payment method|No pudimos completar esta (?:acción|operación).*otr[oa].*pago|无法完成此操作.*(?:其他付款方式|其他支付方式)|이 작업을 완료할 수 없습니다.*다른 결제 수단/i.test(text)) {
    return 'signup-payment-declined';
  }
  const card = /card|mastercard|visa|amex|american express|discover|银行卡|信用卡|借记卡|카드|カード/i;
  const temporary = /temporary (?:charge|transaction)|pending (?:charge|transaction)|临时扣款|临时收费|暫時扣款|임시 승인|仮請求/i;
  if (card.test(text) && (/verify your .{0,26}(?:to keep it secure|with a code)/i.test(text)
      || (temporary.test(text) && /verif(?:y|ication)|security check|验证|驗證|確認|확인|認証/i.test(text)))) {
    return 'signup-card-check';
  }
  if (/enter the verification code|verify you are human|2-step verification|verify your payment information|one.time (?:code|password)|3d secure|验证您是真人|输入验证码|两步验证/i.test(text)) {
    return 'signup-security';
  }
  if (/turn off ad blockers|Google Ads can't work when you're using an ad blocker|(?:关闭|停用|禁用).{0,20}广告拦截|(?:desactiva|deshabilita) (?:los )?bloqueadores de anuncios|광고 차단.{0,30}(?:해제|끄기)|広告ブロッカー.{0,30}(?:オフ|無効)/i.test(text)) {
    // Ads keeps a pre-rendered blocker warning in the page whose wrapper is hidden
    // with opacity:0 when no blocker is active. innerText still includes it, so
    // only report a blocker when the warning itself is actually visible.
    const warnings = Array.from(document.querySelectorAll('.ad-blocker-detected-inner-warning, #ad-blocker-msg'))
      .filter(el => root === document.body || root.contains(el));
    // Real Ads pages always carry the warning element, so hidden copies are ignored.
    // Older/minimal pages may only show the blocker text without that element.
    const warning = warnings.find(el => verificationVisible(el));
    if (warning || !warnings.length) return 'signup-blocker';
  }
  if (/we couldn't complete this action/i.test(text)
      || all(root, '[role="alert"]').some(el => /something went wrong|unable to save|please try again|couldn't (?:save|submit)|请稍后重试|无法提交|无法保存/i.test(title(el)))) {
    return 'signup-form-error';
  }
  return null;
}

// JS word boundaries only delimit the English labels. Chinese actions can end
// directly before punctuation, task details or the end of an accessible name.
const TASK_ACTION = /^(?:(?:Start task|Continue task|Resume task|Start verification|Submit|Pay now)\b|开始任务|继续任务|恢复任务|开始验证|提交|立即付款)/i;
const TASK_NOTICE = /\b(?:complete (?:these|the) tasks to get verified|complete verification tasks)\b|完成这些任务以便通过验证|完成验证任务/i;
const READ_ERROR = /\b(?:something went wrong|an error occurred|please try again|couldn.t (?:save|submit))\b|请稍后重试|出错了|发生错误|出现错误|无法提交|无法保存/i;
const START_TASK = /^(?:(?:Start task|Continue task|Resume task|Start verification|Try again|Retry)\b|开始任务|继续任务|恢复任务|开始验证|重试)/i;
const ORDINARY_TASK = /^Start task(?:\s*[:：]|\s+for\s+).*(?:EU political|organization|pays for|payment method)/i;
const PERSONAL_TASK = /\b(?:SSN|social security|identity|identification|ID|document[s]?|passport|licen[cs]e|verify yourself|start verification)\b|社会保障|社保号|身份|证件|护照|驾照|本人|开始验证/i;

export function verificationVisible(el) {
  if (!visible(el)) return false;
  const rect = el.getBoundingClientRect?.();
  if (rect && (!rect.width || !rect.height)) return false;
  for (let node = el; node; node = node.parentElement) {
    if (getComputedStyle(node).opacity === '0') return false;
  }
  return true;
}

function taskControls(root, pattern) {
  return Array.from(root.querySelectorAll(BUTTON)).filter(el => verificationVisible(el)
    && (pattern.test(controlName(el)) || pattern.test(title(el))));
}

// A Material wrapper may carry the descriptive aria-label while the nested
// native button just says "Start task". Keep both labels and count one target.
export function verificationTask(root) {
  const controls = taskControls(root, START_TASK);
  if (!controls.length) return null;
  const leaves = controls.filter(el => !controls.some(child => el !== child && el.contains(child)));
  const label = el => [controlName(el), title(el)].join(' ');
  const fullLabel = el => {
    const row = el.closest('tr,li,[role="row"],[role="listitem"]');
    return [controlName(el), title(el), title(row)].join(' ');
  };
  const available = leaves.filter(enabled);
  const personal = available.filter(el => PERSONAL_TASK.test(fullLabel(el)));
  let target = null;
  if (personal.length === 1) {
    target = personal[0];
  } else if (personal.length > 1) {
    return { error: 'verification-ambiguous' };
  } else {
    // The verification center can show several ordinary tasks together. The
    // existing identity flow answers EU/organization/payer questions from the
    // task's submitted profile; walk those supported tasks in the original
    // signup order. Disabled tasks (for example SSN before prerequisites) are
    // never clicked.
    const preferences = [
      /EU political ads?/i,
      /organization/i,
      /who pays for your ads|pays for your ads/i,
      /Pay with your payment method/i,
    ];
    for (const preference of preferences) {
      const candidates = available.filter(el => {
        const name = label(el);
        return ORDINARY_TASK.test(name) && preference.test(name);
      });
      if (candidates.length > 1) return { error: 'verification-ambiguous' };
      if (candidates.length === 1) { target = candidates[0]; break; }
    }
  }
  if (!target) {
    if (leaves.length === 1) {
      if (!enabled(leaves[0])) return { error: 'control-disabled' };
      target = leaves[0];
    } else {
      return { error: 'verification-ambiguous' };
    }
  }
  if (PERSONAL_TASK.test(fullLabel(target))) {
    if (!enabled(target)) return { error: 'control-disabled' };
    return { manualVerification: true, target };
  }
  if (!ORDINARY_TASK.test(label(target))) return { error: 'verification-unknown' };
  if (!enabled(target)) return { error: 'control-disabled' };
  return { target };
}

export function verificationStatus(root) {
  const text = title(root);
  if (/\b(?:verification failed|verification was unsuccessful|verification denied|documents? (?:were|was) rejected)\b|验证未通过|验证失败/i.test(text)) {
    return 'rejected';
  }
  if (/More information (?:is )?required|Provide additional (?:information|documents)|需要补充资料/i.test(text)) {
    return 'supplement';
  }
  if (/\b(?:Verification in progress|Your documents are being reviewed|We're reviewing your documents)\b|验证审核中/i.test(text)
      || (/Under review|审核中/i.test(text) && /Advertiser verification|identity verification|广告客户验证/i.test(text))) {
    return 'reviewing';
  }
  if (/Advertiser verification/i.test(text) && /Completed tasks/i.test(text)
      && button(root, /^Reset verification$/i)
      && [/questions about your organi[sz]ation/i, /European Union political ads/i,
        /who pays for your ads/i, /confirmed your SSN number/i].every(pattern => pattern.test(text))) {
    return 'verified';
  }
  if (READ_ERROR.test(text) || all(root, '[aria-invalid="true"]').length) {
    return 'manual';
  }
  if (TASK_NOTICE.test(text) || taskControls(root, TASK_ACTION).length) {
    return 'required';
  }
  // title() folds adjacent headings "Advertiser verification" and "Completed
  // tasks" onto one line. That pair requires the full checklist below.
  if (/\b(?:Advertiser verification completed(?!\s+tasks?\b)|Identity verified|Your verification was successful|Verification successful)\b|广告客户验证已完成|身份验证已通过/i.test(text)) {
    return 'verified';
  }
  return null;
}

// Google can also show a campaign budget, balance and receipts in the same view.
// Only accept an unambiguous, explicitly denominated USD amount for this one-off payment.
export function paymentAmount(root, receipt = false) {
  const caption = receipt
    ? /^(?:amount paid|paid amount|已付金额|实付金额|付款金额)\s*[:：]?\s*(.*)$/i
    : /^(?:one-off payment amount|amount to pay|payment amount|total due|amount|一次性付款金额|应付金额)\s*[:：]?\s*(.*)$/i;
  const amounts = [];
  const lines = root.innerText.split('\n').map(clean).filter(Boolean);
  for (const [index, line] of lines.entries()) {
    const match = caption.exec(line);
    if (!match) continue;
    const value = match[1] || lines[index + 1] || '';
    const money = /^(?:(?:USD\s*\$?|US\$)\s*(\d+)(?:\.(\d{2}))?|\$?\s*(\d+)(?:\.(\d{2}))?\s*USD)$/i.exec(value);
    if (!money) return null;
    amounts.push((money[1] ?? money[3]) + '.' + (money[2] ?? money[4] ?? '00'));
  }
  const amount = one(amounts);
  if (!amount || !/[1-9]/.test(amount)) return null;
  const refs = lines.filter(line => /^(?:payment reference|payment ID|付款编号|付款参考号)\b|^(?:付款编号|付款参考号)/i.test(line));
  if (!refs.length) return { amount, currency: 'USD' };
  const ref = one(refs)?.match(/^(?:payment reference|payment ID|付款编号|付款参考号)\s*[:：]\s*([a-z0-9_-]{1,80})$/i);
  return ref ? { amount, currency:'USD', paymentReference:ref[1] } : null;
}
