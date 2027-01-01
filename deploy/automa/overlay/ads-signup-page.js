import {
  BUSINESS_FIELDS, normalizeWebsiteUrl,
} from '@/workflowEngine/ads-onboarding';
import controls from '@/utils/ads-actions.json';
import {
  BUTTON, CHECKBOX, FIELD, LABEL, RADIO, activeRoot, all, button, chosen, clean, controlName,
  currentAccount, enabled, find, matches, one, paymentAmount, title, verificationStatus,
  signupInterruption, verificationTask, verificationVisible, visible,
} from './ads-signup.js';

const TYPE = 'auto-magic:ads-signup';
const SELECT = 'select,[role="combobox"],[role="button"][aria-haspopup="listbox"]';
const CHIP = 'material-chip,mat-chip,material-chip-item,chip-item,[role="listitem"]';
const SIGNUP_PATH = /^\/(?:aw\/)?signup(?:\/|$)/;
const WORKSPACE_PATH = /^\/aw\/(?:campaigns|overview|accountoverview)\/?$/;
const POLICY_PATH = /^\/aw\/policy\/account\/?$/;
const IDENTITY_FRAME_PATH = /^\/gp\/w\/(?:u\/\d+\/)?identityverification\/?$/i;
const TARGETS = /^\/(?:aw\/(?:signup(?:\/.*)?|policy\/account|campaigns|overview|accountoverview)|signup|nav\/selectaccount)?\/?$/;
const SUBMIT = /^(?:Submit|Submit answer|提交|提交回答)$/i;
const TEXT_FIELD = 'input[type=text],input[type=url],input[type=search],input:not([type]),textarea';
const actionsUsed = new Set();

// Compact non-reversible fingerprint of the visible business state. It lets the
// executor distinguish real field/step progress from a widget that replies
// "changed" while the page and its values remain identical. Raw field values
// are only hashed here and never returned.
function progressDigest(value) {
  let hash = 2166136261;
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0).toString(16).padStart(8, '0');
}

function pageProgressKey(stage, redactValues = false) {
  try {
    const root = activeRoot() || document.body;
    if (!root) return '';
    const parts = [String(stage || '')];
    for (const el of Array.from(root.querySelectorAll('input,textarea,select,[role="combobox"],[role="checkbox"],[role="radio"]'))) {
      if (!verificationVisible(el)) continue;
      parts.push([
        el.tagName, el.type || '', clean(controlName(el)), clean(el.getAttribute('aria-label')),
        el.checked === true ? '1' : '0',
        redactValues ? (el.value ? (el.tagName === 'SELECT' ? 'selected' : 'filled:' + String(el.value).length) : '') : clean(el.value ?? ''),
        el.getAttribute('aria-expanded') || '',
        el.getAttribute('aria-invalid') || '', el.disabled ? '1' : '0', el.files ? String(el.files.length) : '',
      ].join('~'));
    }
    for (const el of Array.from(root.querySelectorAll('button,a[href],[role="button"]'))) {
      if (!verificationVisible(el)) continue;
      parts.push('B~' + clean(title(el)) + '~' + (el.disabled ? '1' : '0') + '~' + (el.getAttribute('aria-disabled') || ''));
    }
    // Deliberately exclude free-form page text/notification counters from the
    // progress fingerprint; only fields, controls and stage changes count.
    return progressDigest(parts.join('\u0001'));
  } catch {
    return '';
  }
}

// Keep ordinary navigation translations scoped to the account-only wizard.
// Never interpret "accept", "agree", "confirm" or "submit" as a localized Next.
const NEXT = /^(?:Next|下一步|다음|次へ|Siguiente|Suivant|Weiter|Avanti|Próximo|Volgende|Dalej|İleri|Berikutnya|Tiếp theo|ถัดไป|Далее|التالي|आगे)$/i;
const SKIP = /^(?:Skip|跳过|略過|건너\s?뛰기|スキップ|Omitir|Saltar|Überspringen|Passer|Pular|Salta|Overslaan|تخطي)$/i;
const SITE_RADIO = /^(?:A website|Your website|我的网站|我的網站|내 웹사이트|Mi sitio web|Sitio web|ウェブサイト|Mon site Web)(?:$|\s)/i;
const SITE_URL = /^(?:Website URL|Enter (?:a )?(?:web ?page |website )?URL|网站网址|网站 URL|웹페이지 URL 입력|URL del sitio web|Introduce la URL de (?:tu|su) sitio web|URL du site Web|ウェブサイトの URL)(?:\s*(?:[,(]\s*(?:required|必填|필수|obligatorio|obligatoire|必須)\s*\)?|\*))?$/i;
const SITE_PATH = /^\/aw\/signup\/(?:aboutyourbusiness|business)\/?$/;
const LINK_SCREENS = [
  ['products', /^(?:Connect other Google products|Connected Google products|다른 Google 제품 연결|연결된 Google 제품|连接其他 Google 产品|关联其他 Google 产品|Conectar otros productos de Google|Productos de Google conectados|他の Google サービスをリンク|Associer d['’]autres produits Google|Weitere Google-Produkte verknüpfen|Conectar outros produtos do Google)$/i],
  ['linked', /^(?:Linked accounts|연결된 계정|关联账号|关联的账号|已連結的帳戶|Cuentas vinculadas|リンク アカウント|Comptes associés|Verknüpfte Konten|Contas vinculadas|Account collegati)$/i],
  ['more', /^Link more accounts$/i],
];
const REVIEW_DESCRIPTION = /^(?:Describe what makes your business unique|Business description)$/i;
const REVIEW_PRODUCTS = /^(?:What specific products or services are you advertising in this campaign|What products or services is your business advertising)\??$|^Enter product or service$/i;
const REVIEW_PRODUCT_INPUT = 'input[type=text],input:not([type]),input[type=search]';
const REVIEW_PAGES = /^Select web pages to get relevant image suggestions for your ads$/i;

// A read computes a single possible action without touching the page. Only the
// trusted bridge can execute it, after rechecking the expected stage and grant.
const blocked = error => ({ error });
const missing = needs => ({ needs });
const advance = (run, required, actionId) => ({ run, required, actionId });

function click(element, required, actionId) {
  if (!element) return blocked('control-missing');
  if (!enabled(element)) return blocked('control-disabled');
  if (element.matches('a[href]')) {
    const href = new URL(element.href, location.href);
    if (href.origin !== location.origin || !TARGETS.test(href.pathname)) return blocked('unexpected-link');
  }
  return advance(() => element.click(), required, actionId);
}

function addressConfirmModal(request) {
  if (!['https://pay.google.com', 'https://payments.google.com'].includes(location.origin)
      || !/^\/gp\/w\/(?:u\/\d+\/)?modaliframe\/?$/i.test(location.pathname)) return blocked('unsupported-frame');
  const root = activeRoot();
  if (!root) return blocked('ambiguous-dialog');
  const text = title(root);
  if (!/^(?:Confirm your address|确认您的地址)\b/i.test(text)) return { addressConfirm: false };
  const suggested = matches(root, RADIO, /^(?:Suggested address|建议的地址)\b/i);
  if (suggested.length !== 1) return { addressConfirm: true, error: 'address-choice-ambiguous' };
  if (request.action !== 'advance') return { addressConfirm: true };
  if (!chosen(suggested[0])) return { ...click(suggested[0]), addressConfirm: true };
  const confirm = button(root, /^(?:Confirm|确认)$/i);
  if (!confirm) return { addressConfirm: true, error: 'control-missing' };
  if (!enabled(confirm)) return { addressConfirm: true, busy: true };
  confirm.click();
  return { addressConfirm: true, changed: true };
}

function setValue(input, value) {
  if (!enabled(input) || input.readOnly) return blocked('field-disabled');
  return advance(() => {
    const prototype = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, 'value').set.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
    // Google address/city/zip comboboxes clear a programmatically set value
    // when change/blur fires before a suggestion is chosen. Real typing emits
    // input events only; keep the value focused for the page to accept it.
    if (input.matches('[role="combobox"],[aria-autocomplete="list"]')) return;
    input.dispatchEvent(new Event('change', { bubbles: true }));
    input.blur();
  });
}

function selectOption(element, match) {
  if (!element) return blocked('selection-missing');
  if (element.tagName === 'SELECT') {
    if (match(clean(element.selectedOptions[0]?.textContent), element.value)) return null;
    const choice = one([...element.options].filter(opt => !opt.disabled && match(clean(opt.textContent), opt.value)));
    if (!choice || !enabled(element)) return blocked('option-unavailable');
    return advance(() => {
      element.value = choice.value;
      element.dispatchEvent(new Event('input', { bubbles: true }));
      element.dispatchEvent(new Event('change', { bubbles: true }));
    });
  }
  const labelled = (element.getAttribute('aria-labelledby') || '').split(/\s+/)
    .map(id => document.getElementById(id)).filter(Boolean);
  const selected = clean(element.getAttribute('aria-valuetext') || element.value
    || (labelled.length > 1 ? labelled.at(-1).innerText : element.innerText))
    .replace(/ arrow_drop_down$/, '');
  if (match(selected, element.getAttribute('data-value'))) return null;
  if (element.getAttribute('aria-expanded') !== 'true') return click(element);
  const controlled = document.getElementById(element.getAttribute('aria-controls'));
  const list = controlled && all(controlled, '[role="option"]').length ? controlled
    : one(all(document, '[role="listbox"]').filter(box => all(box, '[role="option"]').length));
  if (!list) return blocked('listbox-missing');
  const option = one(all(list, '[role="option"]').filter(opt => match(title(opt), opt.getAttribute('data-value'))));
  return click(option);
}

function section(root, label, selector, otherLabels) {
  const anchor = find(root, LABEL, label);
  for (let el = anchor?.parentElement; el && el !== root; el = el.parentElement) {
    if (otherLabels.some(other => matches(el, LABEL, other).length)) return null;
    if (all(el, selector).length) return el;
  }
  return null;
}

function controlLabel(selectors, key) {
  return typeof selectors?.[key] === 'string' ? clean(selectors[key]) : '';
}

function namedButton(root, pattern, selectors, key) {
  const label = controlLabel(selectors, key);
  // An authored label can select among the recognized controls for this
  // operation. It cannot redefine a submit or navigation into a different action.
  return label ? one(matches(root, BUTTON, pattern).filter(el => (
    controlName(el) === label || title(el) === label
  ))) : button(root, pattern);
}

function websiteInput(root, selectors, radio) {
  const label = controlLabel(selectors, 'business.website');
  if (label) {
    return one(all(root, TEXT_FIELD).filter(el => controlName(el) === label || title(el) === label
      || Array.from(el.labels ?? []).some(tag => visible(tag) && title(tag) === label)));
  }
  const candidates = matches(root, 'input', SITE_URL);
  if (candidates.length) return one(candidates);
  return one(all(radio?.parentElement || root, 'input[type=url],input[type=text]'));
}

function website(root, params, selectors, operation) {
  const desired = normalizeWebsiteUrl(params.website_url);
  if (!desired) return missing('website_url');
  const radios = matches(root, RADIO, SITE_RADIO);
  if (radios.length > 1) return blocked('signup-choice-ambiguous');
  const radio = one(radios);
  if (radio && !chosen(radio)) return operation ? blocked('website-missing') : click(radio);
  const input = websiteInput(root, selectors, radio);
  if (!input || input.type === 'password') return blocked('website-missing');
  if (normalizeWebsiteUrl(input.value) !== desired) {
    return operation === 'business.next' ? blocked('website-invalid') : setValue(input, desired);
  }
  if (input.getAttribute('aria-invalid') === 'true' || !input.validity.valid) return blocked('website-invalid');
  if (operation === 'business.website') return { operationDone: true };
  const next = namedButton(root, NEXT, selectors, 'business.next');
  const more = namedButton(root, /^(?:Continue|继续|繼續|계속|Continuar)$/i, selectors, 'business.next');
  return { ...click(next || more), navigation: true };
}

function reviewFields(root, selectors) {
  const fields = [REVIEW_DESCRIPTION, REVIEW_PRODUCTS, REVIEW_PAGES];
  const area = (index, selector) => section(root, fields[index], selector, fields.filter((_, i) => i !== index));
  // Some signup pages place description and products beneath one shared parent.
  const insights = one(all(root, 'business-insights-view'));
  const combined = insights && fields.every(label => find(insights, LABEL, label)) ? insights : null;
  const description = area(0, 'textarea') || combined;
  const productInput = find(root, 'input', REVIEW_PRODUCTS);
  const productGroup = productInput?.closest('section,fieldset,[role="group"]');
  const products = area(1, 'input,' + CHIP) || combined
    || (productGroup && one(all(productGroup, REVIEW_PRODUCT_INPUT)) === productInput ? productGroup : productInput?.parentElement);
  const pages = area(2, CHECKBOX + ',[aria-pressed]');
  const descriptionLabel = controlLabel(selectors, 'review.description');
  const productLabel = controlLabel(selectors, 'review.product');
  const textarea = descriptionLabel ? find(root, 'textarea', descriptionLabel)
    : description ? one(all(description, 'textarea')) : find(root, 'textarea', REVIEW_DESCRIPTION);
  const product = productLabel ? find(root, REVIEW_PRODUCT_INPUT, productLabel)
    : products && one(all(products, REVIEW_PRODUCT_INPUT));
  return { textarea, product, products, pages };
}

function review(root, selectors) {
  const { textarea, product, products, pages } = reviewFields(root, selectors);
  const choices = pages ? all(pages, CHECKBOX + ',[aria-pressed]')
    : matches(root, CHECKBOX + ',[aria-pressed]', REVIEW_PAGES);
  const labelled = matches(root, 'input', REVIEW_PRODUCTS);
  if (!textarea || !product || !products || !choices.length || labelled.length > 1
      || (labelled.length && product !== labelled[0])) return blocked('signup-review-incomplete');
  if (textarea.value) return setValue(textarea, '');
  if (product.value) return setValue(product, '');
  const chips = all(products, CHIP);
  if (chips.length) {
    return click(find(chips[0], BUTTON + ',material-icon,[title]', /^(?:Remove|Delete|移除|删除)(?:\s.*)?$|^(?:close|×|✕)$/i));
  }
  const remove = matches(products, BUTTON, /^(?:Remove|Delete)\s+.+$/i);
  if (remove.length) return click(remove[0]);
  const checked = choices.find(chosen);
  if (checked) return click(checked);
  return { ...click(namedButton(root, NEXT, selectors, 'review.next')), navigation: true };
}

// The signup flow currently authorizes only this region. Old Google views
// sometimes use the selected value, not the field label, as the button name.
const SETTING_FIELDS = [
  {
    name: /^(?:Billing country(?: or territory)?|Country(?:\/Region)?|Select a country(?: or territory)?|国家\/地区|选择国家(?:\/地区)?|账单国家(?:\/地区)?|帐单邮寄地址所在国家\/地区)$/i,
    selected: /^(?:United States(?: of America)?|US|USA|美国|美國)$/i,
  },
  {
    name: /^(?:Time\s?zone|Select a time\s?zone|时区|选择时区)$/i,
    selected: /^(?:\((?:GMT|UTC)[−-]0?[78]:00\)\s*)?(?:America\/Los_Angeles|Los Angeles(?: Time)?|Pacific(?: (?:Standard|Daylight))?(?: Time)?|洛杉矶(?:时间)?|太平洋时间)$/i,
  },
  {
    name: /^(?:Currency|Select a currency|货币|币种|选择货币)$/i,
    selected: /^(?:USD|(?:US Dollar|美元)(?:\s*\(USD(?: (?:US)?\$)?\))?)$/i,
  },
];

function settings(root, params, selectors) {
  if ((params.country && params.country !== 'US') || (params.currency && params.currency !== 'USD')
      || (params.timezone && params.timezone !== 'America/Los_Angeles')) return blocked('region-mismatch');
  const controls = new Set();
  const selector = SELECT + ',button,material-button,[role="button"]';
  for (const field of SETTING_FIELDS) {
    const labelled = matches(root, selector, field.name);
    const group = section(root, field.name, SELECT, SETTING_FIELDS.filter(f => f !== field).map(f => f.name));
    const candidates = labelled.length ? labelled
      : group ? all(group, SELECT) : matches(root, selector, field.selected);
    const control = one(candidates);
    if (candidates.length > 1 || controls.has(control)) return blocked('signup-choice-ambiguous');
    controls.add(control);
    const change = selectOption(control, (text, value) => field.selected.test(text || clean(value)));
    if (change) return change;
  }
  return click(namedButton(root, /^(?:Continue|继续)$/i, selectors, 'settings.continue'), 'settings', 'settings');
}

function radioChoice(group, label) {
  const options = all(group, RADIO + ',material-radio,mat-radio-button').map(el => ({
    el,
    label: clean(title(el) || controlName(el)).replace(/\bradio_button_(?:un)?checked\b/gi, '').trim(),
  })).filter(option => option.label);
  const matching = options.filter(option => label.test(option.label));
  const unique = matching.filter(option => !matching.some(other => option !== other && option.el.contains(other.el)));
  if (unique.length !== 1) return blocked('choice-ambiguous');
  const radio = unique[0].el;
  return chosen(radio) ? null : click(radio);
}

function booleanChoice(group, answer) {
  if (typeof answer !== 'boolean') return blocked('answer-required');
  return radioChoice(group, answer ? /^(?:Yes|是)(?:$|[ ,，])/i : /^(?:No|否)(?:$|[ ,，])/i);
}

const personalFields = [
  ['full_name', /^(?:Full name|Legal name|Name on ID|法定姓名|全名)$/i],
  ['street', /^(?:Street address|Address line 1|街道地址)$/i],
  ['city', /^(?:City|城市)$/i],
  ['state', /^(?:State|State\/Province|州|州\/省)$/i],
  ['zip', /^(?:Zip(?: code)?|Postal code|邮政编码|邮编)$/i],
  ['dob', /^(?:Date of birth|Birth date|出生日期)$/i],
  ['ssn', /^(?:Last (?:4|four) (?:numbers|digits)|.*\b(?:SSN|Social Security number|ITIN)\b.*|.*社会保障号.*)$/i],
];
const US_STATES = {
  AL: 'Alabama', AK: 'Alaska', AZ: 'Arizona', AR: 'Arkansas', CA: 'California', CO: 'Colorado',
  CT: 'Connecticut', DE: 'Delaware', FL: 'Florida', GA: 'Georgia', HI: 'Hawaii', ID: 'Idaho',
  IL: 'Illinois', IN: 'Indiana', IA: 'Iowa', KS: 'Kansas', KY: 'Kentucky', LA: 'Louisiana',
  ME: 'Maine', MD: 'Maryland', MA: 'Massachusetts', MI: 'Michigan', MN: 'Minnesota', MS: 'Mississippi',
  MO: 'Missouri', MT: 'Montana', NE: 'Nebraska', NV: 'Nevada', NH: 'New Hampshire', NJ: 'New Jersey',
  NM: 'New Mexico', NY: 'New York', NC: 'North Carolina', ND: 'North Dakota', OH: 'Ohio', OK: 'Oklahoma',
  OR: 'Oregon', PA: 'Pennsylvania', RI: 'Rhode Island', SC: 'South Carolina', SD: 'South Dakota',
  TN: 'Tennessee', TX: 'Texas', UT: 'Utah', VT: 'Vermont', VA: 'Virginia', WA: 'Washington',
  WV: 'West Virginia', WI: 'Wisconsin', WY: 'Wyoming', DC: 'District of Columbia',
};
const paymentFields = [
  ['card_number', /^(?:Card number|卡号|信用卡号码)$/i],
  ['expiry', /^(?:MM\s*\/\s*YY|Expiration date(?:, 2 digit month, 2 digit year)?|有效期)$/i],
  ['cvv', /^(?:Security code|CVC|CVV|安全码)$/i],
  ['name', /^(?:Cardholder name|Name on card|持卡人姓名)$/i],
];
const billingFields = [
  ['name', /^(?:Legal name|Full name|法定姓名|全名)$/i],
  ...personalFields.slice(1, 5),
];

function fieldValue(field, key, raw) {
  if (key === 'dob' && field.type !== 'date' && /^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    const [year, month, day] = raw.split('-');
    return month + '/' + day + '/' + year;
  }
  if (key === 'ssn') {
    if (/^Last (?:4|four) (?:numbers|digits)/i.test(controlName(field))) return raw.slice(-4);
    return raw.replace(/[\s-]/g, '');
  }
  return raw;
}

function fill(root, fields, data, required, scope, selectors) {
  const found = new Set();
  for (const [key, label] of fields) {
    const known = matches(root, FIELD, label);
    const name = controlLabel(selectors, scope + '.' + key);
    const candidates = name ? known.filter(el => controlName(el) === name || title(el) === name) : known;
    if (name && known.length && !candidates.length) return blocked('field-missing');
    if (candidates.length > 1) return blocked('field-ambiguous');
    const input = one(candidates);
    if (!input) continue;
    found.add(key);
    if (!data[key]) return blocked('field-required');
    const value = fieldValue(input, key, data[key]);
    if (key === 'ssn' && !/^Last (?:4|four)/i.test(controlName(input)) && value.length !== 9) {
      return blocked('field-required');
    }
    if (input.matches(SELECT) && !input.matches('input,textarea')) {
      const stateName = key === 'state' && /^[A-Za-z]{2}$/.test(value)
        ? (US_STATES[value.toUpperCase()] || '') : '';
      const option = selectOption(input, (name, id) => name === value || id === value
        || (Boolean(stateName) && name.toLowerCase() === stateName.toLowerCase()));
      if (option) return option;
      continue;
    }
    if (!input.matches('input,textarea') || input.matches('[type=radio],[type=checkbox],[type=submit]')) {
      return blocked('field-type');
    }
    const compare = ['card_number', 'expiry', 'ssn'].includes(key)
      ? text => clean(text).replace(/[\s-]/g, '') : clean;
    const maskedSsn = key === 'ssn' && /^[•●*·]+$/.test(compare(input.value))
      && compare(input.value).length === compare(value).length;
    if (!maskedSsn && compare(input.value) !== compare(value)) return setValue(input, value);
    if (input.getAttribute('aria-invalid') === 'true' || !input.validity.valid) return blocked('field-invalid');
  }
  if (!required.every(key => found.has(key))) return blocked('field-missing');
  return null;
}

const CREATE_PROFILE = /^(?:Create (?:a |new )?payments profile|创建付款资料)$/i;
const ADD_METHOD = /^(?:Add payment method|Add credit or debit card|添加付款方式|添加信用卡)$/i;
const ADD_CARD = /^(?:Add credit or debit card|添加信用卡或借记卡)(?:$|\s)/i;
const CREATE = /^(?:Create|创建)$/i;
const PROFILE_TYPE = /^(?:Profile type|Account type|资料类型|账号类型)(?:\s+(?:Organization|Individual|Nonprofit|Government|个人|组织|非营利组织|政府))?$/i;
const BILLING_DIALOG = /Create (?:a |new )?payments profile|Add payment method|Add credit or debit card|创建付款资料|添加付款方式|添加信用卡或借记卡/i;
const BILLING_CONFIRMATION = /By continuing, you agree to the Google Ads Terms|Confirm your account and payment settings|Want personalized guidance|确认您的(?:账号|账户)和付款设置|个性化指导/i;
const SAVED_CARD = /ending in\s*\d{4}\s*Change|Payment method saved|(?:Visa|Mastercard|American Express|Discover)\s*[•*·]{2,}\s*\d{4}\s*Change/i;

function disclosure(root, params) {
  const expected = clean(params?.identity?.full_name || params?.billing?.name || '').toLowerCase();
  if (!expected) return missing('identity');
  const options = all(root, RADIO + ',material-radio,mat-radio-button').map(el => ({
    el,
    label: clean(title(el) || controlName(el)).replace(/\bradio_button_(?:un)?checked\b/gi, '').trim(),
  })).filter(option => option.label);
  const matches = options.filter(option => {
    const label = option.label.toLowerCase();
    return label === expected || label.startsWith(expected + ' ');
  });
  const unique = matches.filter(option => !matches.some(other => option !== other && option.el.contains(other.el)));
  if (unique.length !== 1) return blocked('choice-unavailable');
  if (!chosen(unique[0].el)) return click(unique[0].el);
  const submit = one(matches(root, BUTTON, /^(?:Submit|提交)$/i));
  return click(submit, 'submit_billing', 'disclosure.submit');
}

function billing(root, params, selectors, allowOuterBilling = false) {
  const submit = namedButton(root, SUBMIT, selectors, 'billing.submit');
  if (allowOuterBilling && !submit) return blocked('payment-frame');
  const data = params.billing;
  if (!data) return missing('billing');
  const cardOptions = matches(root, '[role="option"]', ADD_CARD);
  const profiles = matches(root, BUTTON, CREATE_PROFILE);
  const methods = matches(root, BUTTON, ADD_METHOD);
  const create = button(root, CREATE);
  const profileForm = matches(root, FIELD, billingFields[0][1]).length > 0;
  if (cardOptions.length > 1 || profiles.length > 1 || methods.length > 1) return blocked('choice-ambiguous');
  const addCard = one(cardOptions);
  const profile = one(profiles);
  const method = one(methods);
  if (addCard) return { ...click(addCard), profileCreated: !profile && !create && !profileForm };
  if (profile && !profileForm) return click(profile);
  if (method && enabled(method)) return { ...click(method), profileCreated: !profile && !create && !profileForm };

  if (create && /payments profile|付款资料/i.test(title(root))) {
    const types = matches(root, SELECT, PROFILE_TYPE);
    if (types.length > 1) return blocked('choice-ambiguous');
    const type = one(types);
    if (type) {
      const choice = selectOption(type, name => /^(?:Individual|个人)(?:\s|$)/i.test(name));
      if (choice) return choice;
    }
    const field = fill(root, billingFields, data, ['name', 'zip'], 'billing', selectors);
    return field || click(create, 'submit_billing', 'billing.profile');
  }
  if (!allowOuterBilling
      && all(root, 'iframe').some(frame => /payments\.google|pay\.google|payments\.googleusercontent/.test(frame.src))) {
    return blocked('payment-frame');
  }
  for (const [pattern, answer] of [
    [/Want personalized guidance|个性化指导/i, data.advisor_contact ?? false],
    [/Get tips, promo offers|new feature invitations by email|通过电子邮件.*优惠/i, data.email_promotions],
  ]) {
    if (typeof answer !== 'boolean') continue;
    const groups = matches(root, '[role="radiogroup"],fieldset', pattern);
    if (!groups.length && !pattern.test(title(root))) continue;
    if (groups.length !== 1) return blocked('choice-ambiguous');
    const selection = booleanChoice(groups[0], answer);
    if (selection) return selection;
  }
  const terms = matches(root, CHECKBOX, TERMS);
  const plan = click(submit, 'submit_billing', 'billing.submit');
  // Only an unchecked terms box would mean this action accepts terms on the
  // user's behalf. If the account owner has already ticked every terms box,
  // submitting the remaining billing form does not consent for them.
  return { ...plan, acceptsTerms: terms.some(el => !chosen(el)) };
}

function payment(root, params, selectors) {
  if (!params.billing) return missing('billing');
  const field = fill(root, paymentFields, params.billing, ['card_number', 'expiry', 'cvv'], 'payment', selectors);
  return field || click(namedButton(root, /^(?:Save(?: card)?|保存(?:卡|卡片)?)$/i, selectors, 'payment.save'), 'save_payment', 'payment.card');
}

function paymentFrame(root) {
  const frames = all(root, 'iframe[src]').filter(el => {
    const url = new URL(el.src);
    return ['https://pay.google.com', 'https://payments.google.com'].includes(url.origin)
      && !url.username && !url.password && !IDENTITY_FRAME_PATH.test(url.pathname);
  });
  const modals = frames.filter(el => {
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0
      && (el.id === 'paymentsModalIframe' || /\/modaliframe\/?$/.test(new URL(el.src).pathname));
  });
  return one(modals.length ? modals : frames)?.src;
}

// A framed payment form has no authority to select a customer. The bridge
// binds it to the visible frame of a separately verified Ads signup document.
function observePaymentFrame(request) {
  if (window === window.top || location.ancestorOrigins?.length !== 1
      || location.ancestorOrigins[0] !== 'https://ads.google.com'
      || !['https://pay.google.com', 'https://payments.google.com'].includes(location.origin)
      || request.mode === 'check') return blocked('unsupported-frame');
  const root = activeRoot();
  if (!root) return blocked('ambiguous-dialog');
  const interruption = signupInterruption(root);
  if (interruption) return { stage: 'manual', error: interruption };
  if (/verify your payment|verification code|one.time (?:code|password)|3d secure|验证码/i.test(title(root))) {
    return {stage: 'manual', error: 'manual'};
  }
  if (matches(root, 'input', paymentFields[0][1]).length === 1) {
    if (request.probeOnly) return { stage: 'payment' };
    if (request.operation) return { stage: 'payment', error: 'operation-wrong-stage' };
    return {stage: 'payment', ...payment(root, request.params, request.selectors)};
  }
  const text = title(root);
  const dialog = BILLING_DIALOG.test(text);
  const confirmation = BILLING_CONFIRMATION.test(text) || SAVED_CARD.test(text);
  if (dialog || confirmation) {
    const hasControls = [CREATE_PROFILE, ADD_METHOD, CREATE, SUBMIT].some(label => matches(root, BUTTON, label).length)
      || matches(root, '[role="option"]', ADD_CARD).length || all(root, FIELD + ',' + CHECKBOX + ',' + RADIO).length;
    // Only a known, inert confirmation panel permits looking for Submit in Ads.
    if (confirmation && !dialog && !hasControls) {
      return {stage: 'billing', error: 'control-missing', outerBilling: true};
    }
    if (request.probeOnly) return { stage: 'billing' };
    if (request.operation) return { stage: 'billing', error: 'operation-wrong-stage' };
    return {stage: 'billing', ...billing(root, request.params, request.selectors)};
  }
  return blocked('unsupported-frame');
}

// Recognize a personal task without sending any data on the initial probe.
const DOCUMENT_TYPE = /^(?:ID type|Select ID type|Document type|证件类型)\b/i;
const PERSONAL_CHALLENGE = /live selfie|face scan|capture your face|liveness|人脸识别|活体检测/i;

function personalVerification(root, policy) {
  if (all(root, 'input[type="file"]').length || matches(root, SELECT, DOCUMENT_TYPE).length) return true;
  if (personalFields.some(([key, label]) =>
    (policy || key === 'ssn' || key === 'dob') && matches(root, FIELD, label).length)) return true;
  return /\b(?:(?:verify|prove) (?:your )?identity|identity documents?|(?:enter|provide|confirm) (?:your )?(?:SSN|social security number)|upload (?:an? |your )?(?:ID|passport))\b|验证您的身份|请验证身份|上传证件|输入社会保障号/i.test(title(root));
}

const assignedFiles = new WeakMap();
const uploadedSides = new Set();
function upload(input, file, side, actionId = '') {
  if (!file || !['image/jpeg', 'image/png'].includes(file.mimeType) || typeof file.data !== 'string'
      || !file.data.length || file.data.length > 16 * 1024 * 1024) return blocked('document-invalid');
  if (!input.isConnected || input.matches(':disabled') || input.multiple) return blocked('document-control');
  const bytes = Uint8Array.from(atob(file.data), char => char.charCodeAt(0));
  const ext = file.mimeType === 'image/png' ? '.png' : '.jpg';
  const filename = 'document-' + side + ext;
  if (input.files.length) {
    const existing = input.files[0];
    if (assignedFiles.get(input) !== existing || existing.name !== filename || existing.type !== file.mimeType || existing.size !== bytes.length) {
      return blocked('document-unconfirmed');
    }
    uploadedSides.add(side);
    return null;
  }
  return advance(() => {
    const transfer = new DataTransfer();
    transfer.items.add(new File([bytes], filename, { type: file.mimeType }));
    input.files = transfer.files;
    assignedFiles.set(input, input.files[0]);
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }, 'submit_identity', actionId || 'identity.' + side);
}

function documentForm(root, data) {
  const types = matches(root, SELECT, DOCUMENT_TYPE);
  if (types.length > 1) return blocked('document-control');
  const type = one(types);
  if (!['passport', 'drivers_license'].includes(data.document_type)) return blocked('document-type');
  const passport = data.document_type === 'passport';
  if (!data.front || (!passport && !data.back)) return blocked('field-required');
  if (type) {
    const pattern = passport ? /^(?:Passport|护照)$/i : /^(?:Driver['’]s license|驾照)$/i;
    const choice = selectOption(type, name => pattern.test(name));
    if (choice) return choice;
  }
  const inputs = all(root, 'input[type="file"]');
  const expectedInputs = passport ? 1 : 2;
  const uploadButtons = all(root, 'button').filter(el => enabled(el) && verificationVisible(el)
    && /(?:^|\s)Upload$/i.test(title(el)));
  const labelledInputs = inputs.length === expectedInputs
    && inputs.every(el => /(?:Front of ID|Back of ID|Passport|证件正面|证件背面|护照)$/i.test(controlName(el)));
  if (!labelledInputs && (uploadButtons.length || inputs.length || uploadedSides.size)) {
    const sides = passport ? ['front'] : ['front', 'back'];
    for (const input of inputs) {
      const existing = assignedFiles.get(input);
      if (existing && input.files.length && input.files[0] === existing) {
        if (existing.name.includes('-front.')) uploadedSides.add('front');
        if (existing.name.includes('-back.')) uploadedSides.add('back');
      }
    }
    const remaining = sides.find(side => !uploadedSides.has(side));
    if (remaining) {
      const empty = inputs.find(el => !el.files.length);
      if (empty) return upload(empty, data[remaining], remaining, 'identity.upload_' + remaining);
      if (!uploadButtons.length) return blocked('document-control');
      return click(uploadButtons[0], 'submit_identity', 'identity.' + remaining);
    }
    return click(button(root, /^(?:Next|Submit|下一步|提交)$/i), 'submit_identity', 'identity.document');
  }
  if (inputs.length !== expectedInputs) {
    return blocked('document-control');
  }
  const sides = passport ? ['front'] : ['front', 'back'];
  const fields = {};
  for (const side of sides) {
    const pattern = side === 'front' ? /^(?:Front of ID|Passport|证件正面|护照)$/i : /^(?:Back of ID|证件背面)$/i;
    const input = one(inputs.filter(el => pattern.test(controlName(el))));
    if (!input) return blocked('document-control');
    fields[side] = input;
  }
  for (const side of sides) {
    const action = upload(fields[side], data[side], side);
    if (action) return action;
  }
  return click(button(root, /^(?:Next|Submit|下一步|提交)$/i), 'submit_identity', 'identity.document');
}

const questions = [
  ['eu', /Do you plan to.*(?:EU|European Union) political ads|是否.*欧盟政治广告/i, ['eu_political']],
  ['organization', /manage.*Google Ads accounts.*other|是否为其他组织管理|What legal name should appear in the ad disclosure/i, ['full_name', 'manages_others']],
  ['payer', /Who pays for|谁负责.*支付广告费用/i, ['payer_self', 'full_name']],
];

function question(text) {
  return one(questions.filter(([, pattern]) => pattern.test(text)));
}

function identityForm(root, params, selectors) {
  const data = params.identity;
  if (!data) return missing('identity');
  const text = title(root);
  const kind = question(text)?.[0];
  const submit = id => click(button(root, SUBMIT), 'submit_identity', 'identity.' + id);
  if (kind === 'eu') {
    return booleanChoice(root, data.eu_political) || submit('eu');
  }
  if (kind === 'organization') {
    const wanted = clean(data.full_name || '').toLowerCase();
    const nameOptions = all(root, RADIO + ',material-radio,mat-radio-button').map(el => ({
      el,
      label: clean(title(el) || controlName(el)).replace(/\bradio_button_(?:un)?checked\b/gi, '').trim(),
    })).filter(option => option.label);
    const nameOption = wanted ? nameOptions.find(option => {
      const label = option.label.toLowerCase();
      return label === wanted || label.startsWith(wanted + ' ');
    })?.el : null;
    if (nameOption && !chosen(nameOption)) return click(nameOption);
    if (!nameOption && /What legal name should appear/i.test(text)) return blocked('identity-name');
    return booleanChoice(root, data.manages_others) || submit('organization');
  }
  if (kind === 'payer') {
    if (data.payer_self !== true || !data.full_name) return blocked('payer-manual');
    const wanted = clean(data.full_name).toLowerCase();
    const ownOptions = all(root, RADIO + ',material-radio,mat-radio-button').map(el => ({
      el,
      label: clean(title(el) || controlName(el)).replace(/\bradio_button_(?:un)?checked\b/gi, '').trim().toLowerCase(),
    })).filter(option => option.label);
    const own = one(ownOptions.filter(option =>
      option.label.startsWith(wanted + ' pays for ') || option.label.startsWith(wanted + ' is paying for ')).map(option => option.el));
    return own && chosen(own) ? submit('payer') : click(own);
  }
  const hasDocuments = all(root, 'input[type="file"]').length > 0 || matches(root, SELECT, DOCUMENT_TYPE).length > 0;
  const hasSsn = matches(root, FIELD, personalFields[6][1]).length > 0;
  const required = hasDocuments ? [] : hasSsn ? ['ssn'] : ['street', 'city', 'zip'];
  const given = matches(root, FIELD, /^(?:First name|Given name|名字)$/i);
  const family = matches(root, FIELD, /^(?:Last name|Family name|姓氏)$/i);
  if (given.length || family.length) {
    const names = clean(data.full_name).split(' ');
    if (given.length !== 1 || family.length !== 1 || names.length < 2) return blocked('field-required');
    const givenName = names.slice(0, -1).join(' ');
    const familyName = names.at(-1);
    const splitName = fill(root, [['given', /^(?:First name|Given name|名字)$/i],
      ['family', /^(?:Last name|Family name|姓氏)$/i]], {given:givenName, family:familyName},
      ['given','family'], 'identity', selectors);
    if (splitName) return splitName;
  }
  const field = fill(root, personalFields, data, required, 'identity', selectors);
  if (field) return field;
  if (hasDocuments) return documentForm(root, data);
  return click(button(root, /^(?:Submit|Next|Verify|Confirm|Submit documents|提交|下一步|验证|确认)$/i),
    'submit_identity', hasSsn ? 'identity.ssn' : 'identity.address');
}

// Only allow known fields after the executor verified this Ads account, scope and document.
function identityPage(root, request) {
  const confirmTitle = /\bConfirm your address\b|确认您的地址/i.test(title(root));
  const addressConfirmButton = confirmTitle ? button(root, /^(?:Confirm|确认)$/i) : null;
  if (confirmTitle && addressConfirmButton) {
    const confirmState = { stage: 'identity', verification: 'required', identityStep: 'address',
      identityScope: 'personal', identityFields: [] };
    if (request.mode === 'check' || request.allowIdentity !== true) {
      return { stage: 'verification', verification: 'required', manualVerification: true };
    }
    if (request.probeOnly) return confirmState;
    if (request.operation) return { ...confirmState, error: 'stage-changed' };
    const suggested = one(matches(root, RADIO, /^(?:Suggested address|建议的地址)\b/i));
    return { ...confirmState, ...advance(() => {
      if (suggested && !chosen(suggested)) suggested.click();
      addressConfirmButton.click();
    }, 'submit_identity', 'identity.address_confirm') };
  }
  const uploadInstead = button(root, /^(?:Upload your ID instead|上传证件代替|改用上传证件)$/i);
  if (uploadInstead) {
    const fallbackState = {
      stage: 'identity', verification: 'required', identityScope: 'document', identityStep: 'document',
      identityFields: ['document_type', 'front', 'back'],
    };
    if (request.mode === 'check' || request.allowIdentity !== true) {
      return { stage: 'verification', verification: 'required', manualVerification: true };
    }
    if (request.probeOnly) return fallbackState;
    if (request.operation || (request.params.identity
        && (request.identityScope !== fallbackState.identityScope
          || JSON.stringify(request.identityFields) !== JSON.stringify(fallbackState.identityFields)))) {
      return { ...fallbackState, error: 'stage-changed' };
    }
    return { ...fallbackState, ...click(uploadInstead, 'submit_identity', 'identity.document') };
  }
  const file = all(root, 'input[type="file"]').length;
  const ssn = matches(root, FIELD, personalFields[6][1]).length;
  const address = matches(root, FIELD, personalFields[1][1]).length;
  const documentFields = file || matches(root, SELECT, DOCUMENT_TYPE).length;
  if (!documentFields && !ssn && !address) {
    const start = button(root, /^(?:Start verification|开始验证)$/i);
    if (start && request.allowIdentity === true && request.mode !== 'check'
        && /What you.ll need for verification|Your social security number|Accepted documents|验证所需资料/i.test(title(root))) {
      return {stage:'identity', identityStep:'start', verification:'required',
        ...(request.probeOnly ? {} : click(start,'submit_identity','identity.start'))};
    }
    return {stage:'verification', verification:'required', manualVerification:true};
  }
  if (documentFields && ssn) return { stage:'manual', error:'verification-ambiguous' };
  const identityScope = documentFields ? 'document' : 'personal';
  const identityStep = documentFields ? 'document' : ssn ? 'ssn' : 'address';
  const identityFields = personalFields.filter(([,pattern]) => matches(root, FIELD, pattern).length)
    .map(([name]) => name);
  if (matches(root, FIELD, /^(?:First name|Given name|名字|Last name|Family name|姓氏)$/i).length
      && !identityFields.includes('full_name')) identityFields.push('full_name');
  if (documentFields) {
    identityFields.push('document_type','front','back');
  }
  const state = {stage:'identity', verification:'required', identityScope, identityStep, identityFields};
  if (request.mode === 'check' || request.allowIdentity !== true) {
    return {stage:'verification', verification:'required', manualVerification:true};
  }
  if (request.probeOnly) return state;
  if (request.operation || (request.params.identity && (request.identityScope !== identityScope
      || JSON.stringify(request.identityFields) !== JSON.stringify(identityFields)))) {
    return {...state,error:'stage-changed'};
  }
  if (/Required document is missing|document image.*(?:blurry|unreadable)|重新上传|无法验证此证件/i.test(title(root))) {
    return {...state,error:'document-rejected'};
  }
  return {...state,...identityForm(root, request.params, request.selectors)};
}

function observeIdentityFrame(request) {
  if (window === window.top || location.ancestorOrigins?.length !== 1
      || location.ancestorOrigins[0] !== 'https://ads.google.com'
      || !['https://pay.google.com','https://payments.google.com'].includes(location.origin)
      || !IDENTITY_FRAME_PATH.test(location.pathname) || request.mode === 'check'
      || request.allowIdentity !== true) return blocked('unsupported-frame');
  const root = activeRoot();
  if (!root) return blocked('ambiguous-dialog');
  const error = signupInterruption(root);
  if (error) return {stage:'manual',error};
  if (PERSONAL_CHALLENGE.test(title(root))) {
    return {stage:'verification',verification:'required',manualVerification:true};
  }
  return identityPage(root,request);
}

const TERMS = /^(?:I agree to the Google Ads Terms|I accept the Google Ads Terms|我同意.*Google Ads.*条款)/i;
const ACCOUNT_ONLY = /^(?:Set up an account only|Create an account without a campaign|创建不包含广告系列的账号)$/i;
const TAG_LATER = /^(?:I['’]?ll do this later|Set ?up later|Do this later|Set up (?:your )?Google Tag later|Skip for now|稍后再做|稍后再设置|稍后设置|以后再做|以后再说|暂不设置|稍後設定|나중에 설정|나중에 하기|後で設定|Configurar más tarde|Más tarde|Später einrichten|Configurer plus tard|Configurar mais tarde|الإعداد لاحقًا)$/i;
const CONTINUE_ACCOUNT = /^(?:Continue|Continue to your account|继续|继续前往您的账号|계정으로 계속|アカウントに進む|Continuar a tu cuenta)$/i;

function linkKey(root) {
  const lines = (root.innerText || '').split(/\r?\n/).map(clean);
  const candidates = LINK_SCREENS.filter(([, pattern]) => lines.some(text => pattern.test(text))
    || matches(root, 'h1,h2,h3,[role="heading"]', pattern).length);
  if (!candidates.length) return '';
  return one(candidates)?.[0] || 'ambiguous';
}

function linkAccounts(root, selectors) {
  const key = linkKey(root);
  if (!key || key === 'ambiguous') return blocked('signup-link-ambiguous');
  // Keep the existing explicit Skip route. A localized Next is only for the
  // separate, read-only list screens, never for an account permission prompt.
  const skip = matches(root, BUTTON, SKIP);
  if (skip.length) return { ...click(namedButton(root, SKIP, selectors, 'link.skip')), navigationKey: key };
  if (controlLabel(selectors,'link.skip')) return blocked('signup-link-ambiguous');
  if (key === 'more' || root !== document.body || !SITE_PATH.test(location.pathname)
      || all(root, FIELD + ',' + CHECKBOX + ',' + RADIO + ',[role="switch"]').length
      || /grant access|allow access|share data|授权访问|同意并继续/i.test(title(root))) {
    return blocked('signup-link-ambiguous');
  }
  const next = matches(root, BUTTON, NEXT);
  if (next.length !== 1) return blocked('signup-link-ambiguous');
  return { ...click(next[0]), navigationKey: key };
}

function tagKey(text) {
  if (/Want to set up your Google Tag later|以后再设置.*Google.*代码/i.test(text)) return 'confirm';
  if (/To enable conversion measurement|要启用转化衡量/i.test(text)) return 'warning';
  return 'later';
}

function introButton(root, selectors) {
  const label = controlLabel(selectors, 'intro.start');
  return one(matches(root, BUTTON, /^Create your first campaign$/i).filter(element =>
    (!label || controlName(element) === label || title(element) === label)
    && (element.closest('dialog[open],[aria-modal="true"],[role="dialog"],[role="alertdialog"]')
        || (root !== document.body && /Create your first campaign in a few simple steps/i.test(title(root))))
    && !element.closest('awsm-breadcrumbs,nav,[role="navigation"],header,[role="banner"]')));
}

function classify(root, signup, policy) {
  const text = title(root);
  if (!text || /Analyzing your business website/i.test(text)) return 'loading';
  if (/Enter the verification code|Verify you are human|2-Step Verification|Verify your payment information|We couldn.t complete this action|OR_CCREU_|输入验证码/i.test(text)) {
    return 'manual';
  }
  if (signup) {
    if (button(root, /^Leave campaign creation$/i) && button(root, /^Cancel$/i)) return 'leave';
    // The same first-campaign wording and even the account-only shortcut
    // may appear on the business review. Never skip over the review form.
    if (text.includes(BUSINESS_FIELDS.description) || text.includes(BUSINESS_FIELDS.products)
        || text.includes(BUSINESS_FIELDS.pages) || /What products or services is your business advertising/i.test(text)
        || matches(root, 'input', REVIEW_PRODUCTS).length || matches(root, 'textarea', REVIEW_DESCRIPTION).length) {
      return 'review';
    }
    if (/Confirm your account settings|确认您的账号设置|确认您的账户设置/i.test(text)) return 'settings';
    if (/What legal name should appear in the ad disclosure|Answer a few questions about your organization/i.test(text)) return 'disclosure';
    if (/Tell us about your business/i.test(text) || (SITE_PATH.test(location.pathname)
        && matches(root, 'input', SITE_URL).length)) return 'business';
    if (linkKey(root)) return 'link';
    if (matches(root, BUTTON, ACCOUNT_ONLY).length) return 'goal';
    if (/Choose an advertising goal|Choose a campaign type|Choose a goal|Create your first campaign|选择广告目标|选择广告系列类型/i.test(text)
        && matches(root, BUTTON, SKIP).length) return 'goal';
    if (introButton(root)) return 'intro';
    if (/Your account was created|Your Google Ads account has been created|您的账号已创建/i.test(text)) return 'created';
    if (/Google Tag|Google.*代码|conversion measurement|conversion tracking|增强型转化|要启用转化衡量/i.test(text)
        && button(root, TAG_LATER)) return 'tag';
    if (matches(root, 'input', paymentFields[0][1]).length) return 'payment';
    const terms = matches(root, CHECKBOX, TERMS);
    if (terms.some(el => !chosen(el))) return 'terms';
    if (terms.length || BILLING_DIALOG.test(text) || BILLING_CONFIRMATION.test(text) || SAVED_CARD.test(text)) {
      return 'billing';
    }
  }
  if (policy || signup) {
    if (/one-off payment|一次性付款/i.test(text) && button(root, /^(?:Pay now|立即付款)$/i)) return 'pay';
    if (/Payment successful|付款成功|支付成功/i.test(text) && /Amount paid|Paid amount|已付金额|实付金额|付款金额/i.test(text)) return 'receipt';
    const status = verificationStatus(root);
    if (status && status !== 'required') return status;
    // The verification center can mention "answer a question about who pays
    // for your ads" in explanatory copy. If Start task controls are still on
    // screen, this is the task list, not the questionnaire itself.
    if (policy && all(root, BUTTON).some(el =>
      START_TASK.test(controlName(el)) || START_TASK.test(title(el)))) return 'verification';
    if (policy && question(text)) return 'identity';
    if (policy && (status === 'required' || /Advertiser verification|广告客户验证/i.test(text))) return 'verification';
  }
  return 'unknown';
}

function startSignup(root) {
  const links = matches(root, 'a[href]', /^(?:Start now|立即开始|Empezar ahora)$/i);
  const destinations = links.map(el => new URL(el.href, location.href));
  if (!links.length || destinations.some(url => url.origin !== 'https://ads.google.com'
      || url.pathname !== '/signup' || url.username || url.password)
      || new Set(destinations.map(url => url.href)).size !== 1) return blocked('signup-link');
  const target = destinations[0].href;
  return advance(() => location.assign(target));
}

// The chooser can list several unrelated customers. Only follow an exact
// customer navigation link. Recheck the active account after navigation.
function accountDestination(params) {
  const cid = clean(params?.cid).replaceAll('-', '');
  if (!/^\d{10}$/.test(cid)) return null;
  const links = all(document, 'a[href]').filter(link => {
    const ids = clean(title(link) + ' ' + link.getAttribute('aria-label')).match(/\b\d{3}-\d{3}-\d{4}\b/g);
    if (!ids?.length || !ids.every(value => value.replaceAll('-', '') === cid)) return false;
    const url = new URL(link.href);
    return url.origin === 'https://ads.google.com' && WORKSPACE_PATH.test(url.pathname)
      && !url.username && !url.password && !url.hash
      && [...url.searchParams.keys()].every(key => ['ocid', 'euid', 'authuser', 'uscid', '__u', 'hl'].includes(key));
  });
  return one(links)?.href;
}

const BUTTON_TARGETS = {
  'review.next': /^(?:Next|下一步)$/i,
  'link.skip': /^(?:Skip|跳过)$/i,
  'leave.confirm': /^Leave campaign creation$/i,
  'tag.later': TAG_LATER,
  'receipt.dismiss': /^(?:OK|Done|确定)$/i,
};

function managedClick(root, control, selectors) {
  if (control === 'intro.start') return click(introButton(root, selectors));
  if (control === 'goal.account') {
    if (matches(root, BUTTON, ACCOUNT_ONLY).length > 1) return blocked('signup-choice-ambiguous');
    const account = namedButton(root, ACCOUNT_ONLY, selectors, control);
    return click(account || namedButton(root, SKIP, selectors, control));
  }
  const pattern = BUTTON_TARGETS[control];
  return pattern ? click(namedButton(root, pattern, selectors, control)) : blocked('unknown-operation');
}

function standaloneAction(stage, root, params, operation, relatedSelectors) {
  const { control, label } = operation;
  const spec = Object.hasOwn(controls, control) && controls[control];
  if (!spec?.standalone || spec.stage !== stage) return blocked('operation-wrong-stage');
  const selectors = { [control]: label };
  if (control === 'business.next') {
    selectors['business.website'] = controlLabel(relatedSelectors, 'business.website');
  }
  if (control === 'business.website' || control === 'business.next') {
    return website(root, params, selectors, control);
  }
  if (control === 'review.description' || control === 'review.product') {
    const { textarea, product } = reviewFields(root, selectors);
    const input = control === 'review.description' ? textarea : product;
    if (!input) return blocked('field-missing');
    return input.value ? setValue(input, '') : { operationDone: true };
  }
  return managedClick(root, control, selectors);
}

function nextAction(stage, root, params, selectors, allowOuterBilling) {
  switch (stage) {
    case 'landing': return startSignup(root);
    case 'intro': return managedClick(root, 'intro.start', selectors);
    case 'business': return website(root, params, selectors);
    case 'review': return review(root, selectors);
    case 'link': return linkAccounts(root, selectors);
    case 'goal': return managedClick(root, 'goal.account', selectors);
    case 'leave': return managedClick(root, 'leave.confirm', selectors);
    case 'settings': return settings(root, params, selectors);
    case 'disclosure': return disclosure(root, params);
    case 'billing': return billing(root, params, selectors, allowOuterBilling);
    case 'payment': return payment(root, params, selectors);
    case 'terms': return click(find(root, CHECKBOX, TERMS), 'terms', 'terms');
    case 'pay': {
      const money = paymentAmount(root);
      if (!money) return blocked('amount-unconfirmed');
      return { ...click(button(root, /^(?:Pay now|立即付款)$/i), 'pay', 'pay'), ...money };
    }
    case 'receipt': return managedClick(root, 'receipt.dismiss', selectors);
    case 'created': return click(button(root, CONTINUE_ACCOUNT));
    case 'tag': return { ...managedClick(root, 'tag.later', selectors), navigationKey: tagKey(title(root)) };
    case 'identity': return identityForm(root, params, selectors);
    default: return {};
  }
}

// The parent identifies the visible iframe. Only the bridge can bind and
// message its specific child document after checking account and authorization.
function verificationFrames() {
  return Array.from(document.querySelectorAll('iframe[src]')).filter(el => {
    try {
      const url = new URL(el.src);
      return ['https://pay.google.com', 'https://payments.google.com'].includes(url.origin)
        && !url.username && !url.password
        && IDENTITY_FRAME_PATH.test(url.pathname);
    } catch {
      return false;
    }
  });
}

function observedPage(request) {
  const url = new URL(location.href);
  const landing = (url.origin === 'https://business.google.com' && /^\/[a-z]{2}(?:-[a-z]{2})?\/google-ads\/?$/i.test(url.pathname))
    || (url.origin === 'https://ads.google.com' && url.pathname === '/');
  if (window !== window.top || (!landing && (url.origin !== 'https://ads.google.com' || !TARGETS.test(url.pathname)))) {
    return { stage: 'unknown', error: 'unsupported-page', identity: {} };
  }
  const signup = SIGNUP_PATH.test(url.pathname);
  const policy = POLICY_PATH.test(url.pathname);
  const frames = signup || policy ? verificationFrames() : [];
  const displayed = frames.filter(verificationVisible);
  if (displayed.length) {
    const account = currentAccount(request.params ?? {}, signup);
    if (displayed.length > 1) return { stage: 'verification', ...account, error: 'verification-ambiguous' };
    return { stage: 'verification', verification: 'required', manualVerification: true, manualFrame: true,
      ...(request.manualFrameProbe ? {matchedIdentityFrame:request.expectedFrameUrl === displayed[0].src} : {}), ...account };
  }
  const state = observeDocument(request, url, landing, signup, policy);
  if (request.manualFrameProbe === true && frames.length) state.hiddenVerificationFrame = true;
  return state;
}

function observeDocument(request, url, landing, signup, policy) {
  const root = activeRoot();
  if (!root) return { stage: 'manual', error: 'ambiguous-dialog', identity: {} };
  const params = request.params ?? {};
  if (url.pathname === '/nav/selectaccount') {
    return accountDestination(params)
      ? { stage: 'accounts' }
      : { stage: 'accounts', error: 'identity-ambiguous' };
  }
  const account = currentAccount(params, signup);
  const interruption = signupInterruption(root);
  if (interruption) return { stage: 'manual', ...account, error: account.error || interruption };
  if (landing) {
    if (account.error && account.error !== 'identity-missing') return { stage: 'landing', ...account };
    const state = { stage: 'landing', identity: account.identity };
    if (request.mode !== 'create' || !params.email || request.probeOnly) return state;
    if (request.operation) return { ...state, error: 'operation-wrong-stage' };
    return { ...state, ...startSignup(root) };
  }
  const task = signup || policy ? verificationTask(root) : null;
  const personal = task?.manualVerification || ((signup || policy) && !task?.target && personalVerification(root, policy));
  if (personal && !task?.error) {
    const handoff = { stage:'verification', verification:'required', manualVerification:true, ...account };
    if (request.mode === 'check' || !request.allowIdentity || account.error || !account.identity?.cid
        || PERSONAL_CHALLENGE.test(title(root))) return handoff;
    if (task?.target) {
      return {stage:'verification', verification:'required', ...account, ...(request.probeOnly ? {} : click(task.target))};
    }
    return {...account, ...identityPage(root,request)};
  }
  if (task?.error) {
    return { stage: 'verification', verification: 'required', error: task.error, ...account };
  }
  const stage = WORKSPACE_PATH.test(url.pathname) ? 'workspace' : classify(root, signup, policy);
  const state = { stage, language: document.documentElement.lang, ...account };
  if (account.error) return state;
  if (signup && request.frameProbe) {
    state.frameUrl = paymentFrame(root);
    return state;
  }
  if (policy || stage === 'workspace') state.account = 'existing';
  else if (stage === 'created') state.account = 'created';
  else if (signup) state.account = 'signup';
  if (SAVED_CARD.test(title(root))) state.billing = 'saved';
  else if (['billing', 'payment', 'terms'].includes(stage)) state.billing = 'required';
  if (['reviewing', 'verified', 'rejected', 'supplement'].includes(stage)) state.verification = stage;
  else if (['verification', 'identity'].includes(stage)) state.verification = 'required';
  const consentBoxes = matches(root, CHECKBOX, TERMS);
  if (consentBoxes.length && consentBoxes.every(chosen)) state.termsAccepted = true;
  if (stage === 'receipt') Object.assign(state,paymentAmount(root,true) || {});
  if (stage === 'identity') {
    const [step, , fields] = question(title(root));
    state.identityScope = 'questions';
    state.identityStep = step;
    state.identityFields = fields;
    if (request.params.identity && (!request.allowIdentity || request.identityScope !== 'questions'
        || JSON.stringify(request.identityFields) !== JSON.stringify(fields))) return {...state,error:'stage-changed'};
  }
  if (request.mode === 'check' || request.probeOnly) return state;
  if (stage === 'verification') {
    return { ...state, ...(task ? click(task.target) : blocked('verification-unknown')) };
  }
  if (request.mode === 'create' && !params.email) return { ...state, error: 'identity-missing' };
  const plan = request.operation ? standaloneAction(stage, root, params, request.operation, request.selectors)
    : nextAction(stage, root, params, request.selectors, request.allowOuterBilling === true);
  return { ...state, ...plan };
}

function blockedAction(request, plan) {
  if (request.mode === 'check') return 'read-only';
  if (request.identityStep && plan.identityStep !== request.identityStep) return 'stage-changed';
  if (plan.manualVerification) return plan.error || 'verification-manual';
  if (request.expectedStage !== plan.stage) return 'stage-changed';
  if ((request.expectedNavigationKey !== undefined && request.expectedNavigationKey !== plan.navigationKey)
      || (request.expectedNavigation !== undefined && request.expectedNavigation !== plan.navigation)) return 'stage-changed';
  if (plan.error) return plan.error;
  if (!plan.run) return 'step-unavailable';
  if (plan.required !== (request.permit || undefined)) return 'authorization-required';
  if (plan.required && plan.actionId !== request.actionId) return 'action-changed';
  if (plan.required === 'pay' && (plan.amount !== request.amount || plan.currency !== request.currency || plan.paymentReference !== request.paymentReference)) {
    return 'amount-changed';
  }
  if (plan.stage === 'receipt' && request.receipt && (plan.amount !== request.receipt.amount
      || plan.currency !== request.receipt.currency || plan.paymentReference !== request.receipt.paymentReference)) {
    return 'receipt-unconfirmed';
  }
  if (plan.required && actionsUsed.has(plan.actionId)) return 'already-submitted';
  return null;
}

export async function handleSignup(request) {
  if (request?.type === TYPE + '-address') return addressConfirmModal(request);
  if (request?.action === 'select-account' && window.top === window
      && location.origin === 'https://ads.google.com' && location.pathname === '/nav/selectaccount') {
    const destination = accountDestination(request.params);
    if (!destination) return { error: 'identity-ambiguous' };
    location.assign(destination);
    return { changed: true };
  }
  if (!['create', 'resume', 'check'].includes(request?.mode) || !['read', 'advance'].includes(request.action)) {
    return { stage: 'unknown', identity: {}, error: 'invalid-request' };
  }
  let plan = request.type === TYPE + '-identity' ? observeIdentityFrame(request)
    : request.type === TYPE + '-frame' ? observePaymentFrame(request) : observedPage(request);
  if (request.action === 'read') {
    const { run, ...publicState } = plan;
    if (plan.stage && !['unknown', 'loading'].includes(plan.stage)) {
      // Payment/billing forms are slow multi-action flows. Keep a progress
      // fingerprint so real field/dialog progress renews the executor budget,
      // but never expose or hash sensitive values: only filled/empty state and
      // length are included for those stages.
      const sensitive = ['payment','billing','identity','verification','pay','receipt'].includes(plan.stage);
      const progressKey = pageProgressKey(plan.stage, sensitive);
      if (progressKey) publicState.progressKey = progressKey;
    }
    return publicState;
  }
  const error = blockedAction(request, plan);
  if (error) return { stage: plan.stage, error };
  if (plan.required === 'settings') {
    // Selecting a country may reset both dependent selectors after an async render.
    for (let pass = 0; pass < 3; pass += 1) {
      await new Promise(resolve => setTimeout(resolve, 350));
      plan = observedPage(request);
      const guard = blockedAction(request, plan);
      if (guard) return { stage: plan.stage, error: guard };
    }
  }
  if (plan.acceptsTerms && request.termsAllowed !== true) return {stage:plan.stage, error:'authorization-required'};
  if (plan.required) actionsUsed.add(plan.actionId);
  plan.run();
  return { stage: plan.stage, changed: true };
}

chrome.runtime.onMessage.addListener((request, sender, respond) => {
  if (![TYPE, TYPE + '-frame', TYPE + '-identity', TYPE + '-address'].includes(request?.type) || sender.id !== chrome.runtime.id
      || sender.url !== chrome.runtime.getURL('auto-magic.html')) return;
  handleSignup(request).then(respond, () => respond({ stage: 'unknown', error: 'page-unavailable', identity: {} }));
  return true;
});
