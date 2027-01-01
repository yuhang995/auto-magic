// This document is created by the local executor inside its verified browser.
// No page, content script, URL fragment or storage change can start a formal run here.
(() => {
  const api = chrome.runtime;
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const ads = 'https://ads.google.com';
  const gmailOrigin = 'https://mail.google.com';
  const accounts = 'https://accounts.google.com';
  const editorUrl = api.getURL('newtab.html');
  const loginRoute = /^\/(?:v[23]\/signin|signin(?:\/v[23])?)\/(accountchooser|identifier|challenge\/(?:pwd|selection|totp)|speedbump\/passkeyenrollment)\/?$/;
  const loginStates = {
    accountchooser: 'chooser', identifier: 'identifier', 'challenge/pwd': 'password',
    'challenge/selection': 'authenticator', 'challenge/totp': 'totp',
    'speedbump/passkeyenrollment': 'passkey',
  };
  const loginReasons = new Set([
    'unsupported-page', 'security-check', 'page-warning', 'account-missing', 'account-mismatch',
    'account-ambiguous', 'choice-unavailable', 'control-missing', 'control-ambiguous',
    'control-disabled', 'invalid-entry', 'existing-value', 'page-changed', 'field-changed',
  ]);
  const loginTabs = new Map();
  let tabId;
  let recoveryTab;
  let gmailTab;
  let adminUntil = 0;
  let editorTab;
  let environment;
  let connection;
  let connectionId;
  let pending;

  function message(request, frameId = 0) {
    return chrome.tabs.sendMessage(tabId, request, { frameId });
  }

  async function documentInfo(target = tabId) {
    const frames = await chrome.webNavigation.getAllFrames({ tabId: target });
    const main = frames?.find(frame => frame.frameId === 0);
    return main && { url: new URL(main.url), documentId: main.documentId, frames };
  }

  function ownLoginTab(tab, email, site) {
    if (!Number.isSafeInteger(tab) || tab <= 0 || !email) return;
    const previous = loginTabs.get(tab);
    if (previous?.email === email && previous.site === site) return;
    loginTabs.set(tab, { email, site, attempted: new Set() });
  }

  function loginSignal(result, tab, doc, email) {
    const owned = loginTabs.get(tab);
    if (owned && (!email || owned.email === email) && doc.documentId
        && doc.url.origin === accounts && !doc.url.username && !doc.url.password) {
      owned.challenge = true;
      return { ...result, loginTab: tab };
    }
    return result;
  }

  async function login({ action, tab, email, step, documentId, value }) {
    const manual = { state: 'manual', reason: 'login-context' };
    const owned = loginTabs.get(tab);
    if (!owned?.challenge || owned.email !== email || !['read', 'submit'].includes(action)) return manual;
    const doc = await documentInfo(tab).catch(() => null);
    if (!doc || doc.url.username || doc.url.password) return manual;
    if (!doc.documentId || doc.url.href === 'about:blank') return { state: 'loading' };
    if (doc.url.origin === owned.site && action === 'read') {
      delete owned.probe;
      return { state: 'done' };
    }
    if (doc.url.origin !== accounts) return manual;
    if (owned.businessReturn && businessReturn(doc.url) !== owned.businessReturn) return manual;
    const route = loginRoute.exec(doc.url.pathname)?.[1];
    if (!route) return { state: 'manual', reason: 'unsupported-page' };
    const expected = loginStates[route];
    const request = { type: 'auto-magic:google-login', action, email };
    if (action === 'submit') {
      const choice = step === 'chooser' || step === 'authenticator' || step === 'passkey';
      const validValue = choice ? value === undefined || value === '' : typeof value === 'string';
      if (step !== expected || doc.documentId !== documentId || owned.probe?.documentId !== documentId
          || owned.probe.state !== step || owned.attempted.has(step) || !validValue) {
        return { state: 'manual', step: expected, reason: 'page-changed' };
      }
      delete owned.probe;
      owned.attempted.add(step);
      request.step = step;
      if (!choice) request.value = value;
    }
    const reply = await chrome.tabs.sendMessage(tab, request, { documentId: doc.documentId }).catch(() => null);
    const blocked = {
      state: 'manual', step: expected,
      reason: loginReasons.has(reply?.reason) ? reply.reason : 'login-unconfirmed',
    };
    if (action === 'submit') return reply?.state === 'submitted' ? { state: 'submitted' } : blocked;
    const state = reply?.state || 'loading';
    if (state === expected && !owned.attempted.has(state)) {
      owned.probe = { state, documentId: doc.documentId };
      return owned.probe;
    }
    delete owned.probe;
    if (state === expected || state === 'loading') return { state: 'loading', step: expected };
    return blocked;
  }

  async function ensureMailbox(email, allowSettings, savedTab, mark) {
    mark('gmail.entry');
    const signIn = new URL('/ServiceLogin', accounts);
    signIn.searchParams.set('service', 'mail');
    signIn.searchParams.set('continue', gmailOrigin + '/mail/');
    const previous = loginTabs.get(gmailTab);
    const candidate = previous?.challenge && previous.email === email ? gmailTab : savedTab;
    const existing = Number.isSafeInteger(candidate) && candidate > 0
      ? await documentInfo(candidate).catch(() => null) : null;
    tabId = existing?.documentId && [gmailOrigin, accounts].includes(existing.url.origin)
      && !existing.url.username && !existing.url.password
      ? candidate : (await chrome.tabs.create({ url: signIn.href })).id;
    gmailTab = tabId;
    ownLoginTab(tabId, email, gmailOrigin);
    const deadline = Date.now() + 45000;
    let account;
    let openedSettings = false;
    let saved = false;
    while (Date.now() < deadline) {
      await wait(400);
      const doc = await documentInfo().catch(() => null);
      if (doc?.url.origin === accounts) return loginSignal({ error: 'sign-in' }, tabId, doc, email);
      if (!doc || doc.url.origin !== gmailOrigin || !/^\/mail\/(?:u\/\d+\/)?$/.test(doc.url.pathname)) continue;
      if (account && account !== doc.url.pathname) return 'identity-mismatch';
      if (!account) mark('gmail.language');
      account = doc.url.pathname;
      const probe = { type: 'auto-magic:gmail-display-language', email, account };
      const state = await message({ ...probe, action: 'read' }).catch(() => null);
      if (!state) continue;
      if (state.mismatch) return 'identity-mismatch';
      if (!openedSettings && !saved && /^en(?:[-_]|$)/i.test(state.language)) return null;
      if (!openedSettings) {
        mark('gmail.settings');
        await chrome.tabs.update(tabId, { url: gmailOrigin + account + '#settings/general' });
        openedSettings = true;
        continue;
      }
      if (!state.settings || !state.selected) continue;
      if (/^en(?:[-_]|$)/i.test(state.selected)) {
        await chrome.tabs.update(tabId, { url: gmailOrigin + account + '#inbox' });
        return null;
      }
      if (!allowSettings) return 'language-authorization';
      if (saved) return 'language-unconfirmed';
      mark('gmail.save');
      const response = await message({ ...probe, action: 'save' }).catch(() => null);
      if (response?.mismatch || response?.status === 'unavailable') return 'language-unconfirmed';
      saved = true;
      await wait(1000);
      await chrome.tabs.reload(tabId);
      openedSettings = false;
    }
    return 'gmail-entry';
  }

  async function openGmail(email, allowSettings, savedTab, mark) {
    const failure = await ensureMailbox(email, allowSettings, savedTab, mark);
    if (failure) return typeof failure === 'string' ? { error: failure } : failure;
    mark('gmail.menu');
    const deadline = Date.now() + 25000;
    let opened = false;
    while (Date.now() < deadline) {
      await wait(400);
      const doc = await documentInfo().catch(() => null);
      if (doc?.url.origin === accounts) return loginSignal({ error: 'sign-in' }, tabId, doc, email);
      if (!doc || doc.url.origin !== gmailOrigin) continue;
      const account = doc.url.pathname;
      if (!opened) {
        const reply = await message({ type: 'auto-magic:google-apps-menu', account, email }).catch(() => null);
        if (reply?.mismatch) return { error: 'identity-mismatch' };
        opened = reply?.opened;
        if (opened) mark('gmail.ads');
      }
      if (!opened) continue;
      const frame = doc.frames.find(item => item.parentFrameId === 0
        && /^https:\/\/ogs\.google\.com\/(?:u\/\d+\/)?widget\/app(?:[/?]|$)/.test(item.url));
      if (!frame) continue;
      const source = tabId;
      const openedTabs = new Set();
      const track = target => {
        if (target.sourceTabId === source && target.sourceFrameId === frame.frameId) openedTabs.add(target.tabId);
      };
      chrome.webNavigation.onCreatedNavigationTarget.addListener(track);
      try {
        let clicked = false;
        while (Date.now() < deadline) {
          if (!clicked) {
            const result = await message({ type: 'auto-magic:google-ads-tile' }, frame.frameId).catch(() => null);
            clicked = result?.clicked;
            if (clicked) mark('gmail.tab');
          }
          if (openedTabs.size > 1) return { error: 'ambiguous-tab' };
          if (clicked && openedTabs.size === 1) {
            tabId = [...openedTabs][0];
            ownLoginTab(tabId, email, ads);
            return { ok: true, tab: tabId };
          }
          await wait(300);
        }
      } finally {
        chrome.webNavigation.onCreatedNavigationTarget.removeListener(track);
      }
    }
    return { error: 'gmail-entry' };
  }

  // Match the signup content script's supported paths. A pending action must
  // be checked on its original tab, never on a fresh account overview.
  const resumePath = /^\/(?:aw\/(?:signup(?:\/.*)?|policy\/account|campaigns|overview|accountoverview)|signup|nav\/selectaccount)\/?$/;
  const recoveryPath = /^\/aw\/signup\/(?:aboutyourbusiness|business)\/?$/;
  const routingKeys = ['ocid', 'euid', '__u', 'uscid', '__c', 'authuser'];

  function businessRoute(url) {
    if (url.origin !== ads || !recoveryPath.test(url.pathname) || url.username || url.password || url.hash) {
      return null;
    }
    const route = { path: url.pathname };
    for (const key of routingKeys) {
      const values = url.searchParams.getAll(key);
      if (!values.length) continue;
      if (values.length !== 1 || !/^\d{1,26}$/.test(values[0])) return null;
      route[key] = values[0];
    }
    return route.ocid ? route : null;
  }

  function savedBusinessUrl(route) {
    if (!route || typeof route.path !== 'string' || !recoveryPath.test(route.path)) return null;
    const url = new URL(route.path, ads);
    for (const key of routingKeys) {
      if (Object.hasOwn(route, key)) url.searchParams.set(key, route[key]);
    }
    return businessRoute(url) ? url : null;
  }

  // A restored Ads signup can leave the browser on Google sign-in. Only
  // recognize the official, account-routed return to the same business page.
  function businessReturn(url) {
    if (url?.origin !== accounts || url.username || url.password || !loginRoute.test(url.pathname)
        || url.searchParams.getAll('service').length !== 1 || url.searchParams.get('service') !== 'adwords'
        || url.searchParams.getAll('continue').length !== 1) return null;
    try {
      const next = new URL(url.searchParams.get('continue'));
      if (next.origin !== ads || next.username || next.password || next.hash || next.pathname !== '/nav/login'
          || next.searchParams.getAll('dst').length !== 1) return null;
      const dst = next.searchParams.get('dst');
      if (!dst.startsWith('/aw/signup/') && !dst.startsWith(ads + '/aw/signup/')) return null;
      const business = new URL(dst, ads);
      const route = businessRoute(business);
      return route ? savedBusinessUrl(route).href : null;
    } catch {
      return null;
    }
  }

  async function recoveryCandidates() {
    // A tab list without URL filters needs no additional tab/host permission.
    // Confirm the real top frame independently, including in restored windows.
    const tabs = await chrome.tabs.query({});
    const candidates = await Promise.all(tabs.filter(({ id }) => Number.isSafeInteger(id) && id > 0)
      .map(async tab => ({ tab, doc: await documentInfo(tab.id).catch(() => null) })));
    const choices = candidates.filter(({ doc }) => (doc?.url.origin === ads && !doc.url.username
      && !doc.url.password && recoveryPath.test(doc.url.pathname)) || businessReturn(doc?.url));
    const blank = candidates.length > 0 && candidates.every(({ doc }) => doc?.url.href === api.getURL('auto-magic.html')
      || /^(?:about:blank|chrome:\/\/(?:newtab|new-tab-page)\/?)$/.test(doc?.url.href));
    return { choices, blank };
  }

  async function recoverIntro({ target, restore }) {
    const { email, cid } = target || {};
    if (editorTab || tabId !== undefined || typeof email !== 'string'
        || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email) || typeof cid !== 'string' || !/^\d{10}$/.test(cid)) {
      return { error: 'recovery-context' };
    }
    const currentTabs = await recoveryCandidates().catch(() => null);
    if (!currentTabs) return { error: 'page-unavailable' };
    const { choices: candidates, blank } = currentTabs;
    if (!candidates.length) {
      if (restore && blank && recoveryTab === undefined) {
        const dest = savedBusinessUrl(restore);
        if (!dest) return { error: 'recovery-context' };
        const opened = await chrome.tabs.create({ url: dest.href }).catch(() => null);
        if (!Number.isSafeInteger(opened?.id) || opened.id <= 0) return { error: 'page-changed' };
        recoveryTab = opened.id;
        return { error: 'page-unavailable' };
      }
      return { error: 'recovery-page-missing' };
    }
    if (candidates.length !== 1) return { error: 'ambiguous-tab' };
    const [{ tab, doc }] = candidates;
    if (!doc.documentId || tab.discarded || tab.hidden) return { error: 'page-unavailable' };
    if (recoveryTab !== undefined && recoveryTab !== tab.id) return { error: 'page-changed' };
    const destination = businessReturn(doc.url);
    if (destination) {
      if (loginTabs.has(tab.id)) return { error: 'sign-in' };
      const current = await documentInfo(tab.id).catch(() => null);
      if (current?.documentId !== doc.documentId || current.url.href !== doc.url.href) {
        return { error: 'page-changed' };
      }
      recoveryTab = tab.id;
      ownLoginTab(tab.id, email, ads);
      loginTabs.get(tab.id).businessReturn = destination;
      return loginSignal({ error: 'sign-in' }, tab.id, doc, email);
    }

    const proof = await chrome.tabs.sendMessage(tab.id, {
      type: 'auto-magic:ads-signup', mode: 'check', action: 'read', probeOnly: true,
      params: { email, cid },
    }, { documentId: doc.documentId }).catch(() => null);
    if (!proof || proof.stage === 'loading' || proof.error === 'page-unavailable'
        || (proof.stage === 'unknown' && !proof.error)) {
      return { error: 'page-unavailable' };
    }
    if (['identity-missing', 'identity-ambiguous', 'identity-mismatch'].includes(proof.error)) {
      return { error: proof.error };
    }
    if (proof.error || proof.stage !== 'business' || proof.account !== 'signup' || proof.onPolicy
        || proof.manualFrame || proof.manualVerification || proof.required || proof.verification
        || proof.billing || proof.termsAccepted) {
      return { error: 'stage-changed' };
    }
    // A matching Gmail alias is returned using the exact target spelling by the
    // content script after it has checked the actual header and customer ID.
    if (proof.identity?.email !== email || proof.identity?.cid !== cid) {
      return { error: 'identity-mismatch' };
    }

    const checked = await recoveryCandidates().catch(() => null);
    if (checked?.choices.length > 1) return { error: 'ambiguous-tab' };
    const current = checked?.choices[0];
    if (!current || current.tab.id !== tab.id || current.tab.discarded || current.tab.hidden
        || current.doc.documentId !== doc.documentId || current.doc.url.href !== doc.url.href
        || editorTab || tabId !== undefined) {
      return { error: 'page-changed' };
    }
    // The caller must independently read back this exact document before
    // adopting it. A login or a routing ID alone is never account proof.
    loginTabs.delete(tab.id);
    tabId = tab.id;
    return { ok: true, tab: tabId, documentId: doc.documentId };
  }

  async function start({ mode, email, tab, loginTab, allowSettings, requireExisting }) {
    if (!editorTab) {
      await chrome.storage.session.set({ adsManaged: true, adsEditor: false });
    }
    // An ID from another browser session cannot be reused. The executor only
    // supplies it after verifying the same HubStudio process and instance.
    tabId = undefined;
    if (Number.isInteger(tab) && tab > 0) {
      const existing = await documentInfo(tab).catch(() => null);
      if (existing?.url.origin === ads && (requireExisting === true
        ? existing.documentId && !existing.url.username && !existing.url.password && resumePath.test(existing.url.pathname)
        : /^\/(?:aw|signup|nav)\b/.test(existing.url.pathname))) {
        tabId = tab;
        ownLoginTab(tabId, email, ads);
        return { ok: true, tab: tabId };
      }
    }
    if (requireExisting === true) return { error: 'missing-tab' };
    if (mode === 'create') {
      const mailSteps = [];
      const started = Date.now();
      const mark = name => mailSteps.push({ name, offset: Date.now() - started });
      const result = await openGmail(email, allowSettings, loginTab, mark);
      return { ...result, mailSteps };
    }
    const target = new URL('/aw/overview', ads);
    if (mode === 'check') target.searchParams.set('hl', 'en');
    if (email) target.searchParams.set('authuser', email);
    tabId = (await chrome.tabs.create({ url: target.href })).id;
    ownLoginTab(tabId, email, ads);
    return { ok: true, tab: tabId };
  }

  function routedUrl(from, path) {
    const next = new URL(path, ads);
    for (const key of ['authuser', 'euid', 'ocid', '__u', 'uscid']) {
      if (from.searchParams.has(key)) next.searchParams.set(key, from.searchParams.get(key));
    }
    return next;
  }

  async function ensureAdsEnglish(source, target) {
    const url = routedUrl(source, '/aw/preferences');
    const account = Object.fromEntries(['ocid','euid','authuser']
      .filter(key => url.searchParams.has(key)).map(key => [key, url.searchParams.get(key)]));
    const probe = { type: 'auto-magic:ads-display-language', target, account };
    await chrome.tabs.update(tabId, { url: url.href });
    const deadline = Date.now() + 35000;
    let savedDocument;
    while (Date.now() < deadline) {
      await wait(450);
      const doc = await documentInfo().catch(() => null);
      if (!doc || doc.url.origin !== ads || doc.url.pathname !== url.pathname) continue;
      const state = await message({ ...probe, action: 'read' }).catch(() => null);
      if (!state || doc.documentId === savedDocument) continue;
      if (savedDocument ? state.englishUS : state.english) return { ok: true };
      if (savedDocument) break;
      savedDocument = doc.documentId;
      const result = await message({ ...probe, action: 'save', allowAutomaticNumberFormat: true }).catch(() => null);
      if (result && !['already-english', 'submitted'].includes(result.status)) break;
      await wait(1500);
      await chrome.tabs.reload(tabId);
    }
    return { error: 'language-unconfirmed' };
  }

  // Only a single direct verification child of the freshly verified Ads
  // document can receive an authorized form command. Passive checks stop at the parent.
  function identityFrame(frame) {
    try {
      const url = new URL(frame.url);
      return ['https://payments.google.com', 'https://pay.google.com'].includes(url.origin)
        && !url.username && !url.password
        && /^\/gp\/w\/(?:u\/\d+\/)?identityverification\/?$/i.test(url.pathname);
    } catch {
      return false;
    }
  }

  async function verificationBoundary(doc, command) {
    const frames = doc.frames.filter(identityFrame);
    if (!frames.length) return null;
    if (frames.length !== 1 || frames[0].parentFrameId !== 0
        || frames[0].parentDocumentId !== doc.documentId || !frames[0].documentId) {
      return { stage: 'verification', error: 'verification-ambiguous' };
    }
    const { email, cid } = command.request?.params || command.target || {};
    const parent = await chrome.tabs.sendMessage(tabId, {
      type: 'auto-magic:ads-signup', action: 'read', mode: 'check',
      params: { email, cid }, manualFrameProbe: true, expectedFrameUrl: frames[0].url,
    }, { documentId: doc.documentId }).catch(() => null);
    if (!parent) return { stage: 'loading', reason: 'parent-not-ready' };
    if (parent.error) return { stage: 'verification', error: parent.error };
    if (parent.hiddenVerificationFrame && !parent.manualFrame) return null;
    const request = command.request;
    // Google Payments may ask to confirm a normalized address in a sibling
    // modaliframe after the identity form is submitted. It is a continuation
    // of the authorized identity action, not a new task or a payment.
    const addressModal = doc.frames.find(frame => frame.parentFrameId === 0
      && frame.documentId && frame.parentDocumentId === doc.documentId
      && /^https:\/\/pay(?:ments)?\.google\.com\/gp\/w\/(?:u\/\d+\/)?modaliframe\/?(?:\?.*)?$/i.test(frame.url));
    if (addressModal && command.op === 'page' && request.allowIdentity === true
        && request.mode !== 'check' && ['read', 'advance'].includes(request.action)
        && (request.params?.identity || request.action === 'advance')) {
      const probe = await chrome.tabs.sendMessage(tabId, {
        type: 'auto-magic:ads-signup-address', action: 'read',
      }, { documentId: addressModal.documentId }).catch(() => null);
      if (probe?.addressConfirm) {
        if (request.action === 'advance' || request.params?.identity) {
          await chrome.tabs.sendMessage(tabId, {
            type: 'auto-magic:ads-signup-address', action: 'advance',
          }, { documentId: addressModal.documentId }).catch(() => null);
        }
        return {
          stage: 'identity', verification: 'required', identityStep: 'ssn', identityScope: 'personal',
          ...(request.action === 'advance' ? { changed: true } : { addressConfirm: true }),
          identity: parent.identity, documentId: doc.documentId, identityDocument: frames[0].documentId,
          onPolicy: /^\/aw\/policy\/account\/?$/.test(doc.url.pathname),
        };
      }
    }
    if (command.op === 'page' && request.allowIdentity === true && request.mode !== 'check'
        && parent.manualFrame && parent.matchedIdentityFrame && parent.identity?.cid) {
      const child = frames[0].documentId;
      if (command.paymentDocument || (command.documentId && command.identityDocument !== child)
          || (request.action !== 'read' && command.documentId !== doc.documentId)
          || (request.params.identity && command.identityDocument !== child)) return {error:'page-changed'};
      const response = await chrome.tabs.sendMessage(tabId, {
        ...request, type:'auto-magic:ads-signup-identity', params:{identity:request.params.identity},
      }, {documentId:child}).catch(() => null);
      if (!response) return request.action === 'read'
        ? {stage:'loading', reason:'parent-not-ready'} : {error:'page-changed'};
      return {...response, identity:parent.identity, documentId:doc.documentId,
        identityDocument:child, onPolicy: /^\/aw\/policy\/account\/?$/.test(doc.url.pathname)};
    }
    return {
      stage: 'verification', verification: 'required', identity: parent.identity,
      manualVerification: true, manualFrame: true, documentId: doc.documentId,
      onPolicy: /^\/aw\/policy\/account\/?$/.test(doc.url.pathname),
    };
  }

  async function framedStep(doc, command) {
    const request = command.request;
    const { email, cid } = request.params;
    const probe = await chrome.tabs.sendMessage(tabId, {
      type: 'auto-magic:ads-signup', action: 'read', mode: 'check',
      params: { email, cid }, frameProbe: true,
    }, { documentId: doc.documentId });
    const { frameUrl, identity, error } = probe || {};
    if (error) return { stage: 'manual', error };
    if (!frameUrl) return null;
    const candidates = doc.frames.filter(f => f.parentFrameId === 0
      && f.documentId && f.url === frameUrl && f.parentDocumentId === doc.documentId);
    if (candidates.length !== 1) return { stage: 'manual', error: 'payment-frame' };
    const paymentDocument = candidates[0].documentId;
    if (command.paymentDocument && command.paymentDocument !== paymentDocument) {
      return { error: 'page-changed' };
    }
    const boundOuter = !command.paymentDocument && (request.action !== 'read' || command.documentId);
    const frameRequest = {
      ...request, type: 'auto-magic:ads-signup-frame', params: { billing: request.params.billing },
    };
    if (boundOuter) {
      // Re-prove the iframe is passive before a bound outer-page command.
      // The probe must never send billing data or execute an iframe action.
      Object.assign(frameRequest, { action: 'read', probeOnly: true, params: {} });
    }
    const state = await chrome.tabs.sendMessage(tabId, frameRequest, { documentId: paymentDocument }).catch(() => null);
    if (state?.outerBilling === true && state.stage === 'billing' && state.error === 'control-missing') {
      return command.paymentDocument ? { error: 'page-changed' } : { outerBilling: true };
    }
    if (!state || state.error === 'unsupported-frame') {
      return command.paymentDocument ? { error: 'payment-frame' } : null;
    }
    if (boundOuter) return { error: 'page-changed' };
    return { ...state, identity, account: 'signup', billing: 'required',
      documentId: doc.documentId, paymentDocument };
  }

  // Only the editor tab can send a draft to the authenticated local editor session.
  api.onConnect.addListener(port => {
    if (port.name !== 'ads-draft' || port.sender?.id !== api.id || port.sender?.tab?.id !== editorTab
        || port.sender?.url?.split(/[?#]/)[0] !== editorUrl || Date.now() >= adminUntil) return;
    if (connection) {
      port.postMessage({ error: '已有调试任务，请先结束当前任务。' });
      return;
    }
    connection = port;
    connectionId = crypto.randomUUID();
    port.onDisconnect.addListener(() => {
      if (connection === port) { connection = null; connectionId = null; pending = null; }
    });
    port.onMessage.addListener(value => {
      if (connection === port && !pending && Date.now() < adminUntil) pending = value;
    });
    port.postMessage({ ready: true, environment });
  });

  // The packaged template owns all UI, settings and block types. Only approved
  // node IDs and the review interval cross the boundary from the catalog.
  async function editorTemplate(source) {
    const template = await (await fetch(api.getURL('ads-onboarding.automa.json'))).json();
    if (!source) return { template, key: 'template', digest: null };
    const { version, nodeIds, intervalSeconds, graph } = source;
    if (typeof version !== 'string' || !/^\d{1,9}\.\d{1,9}\.\d{1,9}$/.test(version)) return null;
    if (graph) {
      // The desktop sends the server's normalized, parameter-free schema 2 path.
      // Reconstruct positions from path order, never replace an edited draft.
      const known = new Map(template.drawflow.nodes.map(n => [n.label,n]));
      if (graph.schemaVersion !== 2 || !Array.isArray(graph.nodes) || graph.nodes.length < 2
          || graph.nodes.length > 40 || graph.nodes[0].label !== 'trigger'
          || !Array.isArray(graph.edges) || graph.edges.length !== graph.nodes.length - 1
          || new Set(graph.nodes.map(n=>n.id)).size !== graph.nodes.length) return null;
      for (const [i,node] of graph.nodes.entries()) {
        if (!/^[A-Za-z0-9_-]{1,80}$/.test(node.id) || (!known.has(node.label) && node.label !== 'ads-action')
            || (i && node.label === 'trigger')) return null;
        if (i) {
          const from = graph.nodes[i-1].id, link = graph.edges[i-1];
          if (link.source !== from || link.target !== node.id || link.sourceHandle !== from+'-output-1'
              || link.targetHandle !== node.id+'-input-1') return null;
        }
      }
      const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(comparable(graph))));
      const digest = Array.from(hash, part => part.toString(16).padStart(2, '0')).join('');
      if (source.digest !== digest) return null;
      template.drawflow.nodes = graph.nodes.map(({label,id,data}, i) => {
        const example = known.get(label);
        const column = i % 4, row = Math.floor(i / 4);
        return {id,label,type:'BlockBasic',position:{x:40+245*(row%2 ? 3-column : column),y:70+225*row},
          data:{ ...example?.data, ...data }};
      });
      template.drawflow.edges = graph.edges.map((edge,i) => ({...edge,id:'edge'+(i+1)}));
      template.name += ' · ' + version;
      return { template,key:version+'-'+digest.slice(0,16),digest };
    }
    const { nodes, edges } = template.drawflow;
    const ids = nodes.map(node => nodeIds?.[node.label]);
    if (!Number.isInteger(intervalSeconds) || intervalSeconds < 10 || intervalSeconds > 60
        || ids.some(id => typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,80}$/.test(id))
        || new Set(ids).size !== ids.length) return null;

    template.drawflow.nodes[0].data.adsSchema = 1;
    // Mirror the sorted, executable projection in contracts/ads_catalog.py.
    const steps = nodes.map((node, index) => {
      const { label } = node;
      const data = label === 'trigger' ? { type: 'manual' }
        : label === 'ads-review' ? { intervalSeconds } : {};
      node.id = ids[index];
      Object.assign(node.data, data);
      return { data, id: node.id, label };
    });
    const links = edges.map((edge, i) => {
      const [source, target] = [ids[i], ids[i + 1]];
      const link = { source, sourceHandle: source + '-output-1', target, targetHandle: target + '-input-1' };
      Object.assign(edge, link);
      return link;
    });
    const bytes = new TextEncoder().encode(JSON.stringify({ edges: links, nodes: steps }));
    const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
    const digest = Array.from(hash, part => part.toString(16).padStart(2, '0')).join('');
    if (source.digest !== digest) return null;
    template.name += ' · ' + version;
    return { template, key: version + '-' + digest.slice(0, 16), digest };
  }

  // Chrome can reorder object keys on storage round trips.
  function comparable(value) {
    return JSON.stringify(value, (_, item) =>
      item && typeof item === 'object' && !Array.isArray(item)
        ? Object.fromEntries(Object.entries(item).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0))
        : item);
  }

  async function editor(command) {
    adminUntil = Date.now() + 45000;
    if (command.op === 'admin') {
      // An open Pinia store can overwrite our changes on its next save.
      const current = await chrome.tabs.query({ url: editorUrl + '*' });
      if (current.length) return { error: 'editor-open' };
      const prepared = await editorTemplate(command.source);
      if (!prepared) return { error: 'catalog-mismatch' };
      const { template, key, digest } = prepared;
      const base = command.source ? 'auto-magic-ads-signup-' + key : 'auto-magic-ads-signup';
      const { workflows = [] } = await chrome.storage.local.get('workflows');
      const saved = new Map(Object.values(workflows).map(flow => [flow.id, flow]));
      let dirty = false;
      const put = flow => {
        if (Array.isArray(workflows)) workflows.push(flow);
        else workflows[flow.id] = flow;
        dirty = true;
      };
      const guideId = 'auto-magic-ads-before-ssn';
      if (!saved.has(guideId)) {
        const guide = await (await fetch(api.getURL('ads-before-ssn.automa.json'))).json();
        put({...guide,id:guideId,createdAt:Date.now(),updatedAt:Date.now()});
      }
      const old = saved.get('auto-magic-ads-signup')?.drawflow?.nodes;
      const trigger = Array.isArray(old) && old.find(n => n.label === 'trigger');
      if (trigger && trigger.data?.adsSchema === undefined) {
        trigger.data = {...trigger.data, adsSchema:2};
        dirty = true;
      }
      let id = base;
      // Never overwrite a user's edited copy or reuse a stale graph.
      for (let i = 1; command.source && saved.has(id); i++) {
        const existing = saved.get(id);
        if (existing.name === template.name && existing.globalData === template.globalData &&
            comparable(existing.drawflow) === comparable(template.drawflow)) break;
        id = base + '-' + i;
      }
      if (!saved.has(id)) {
        const flow = { ...template, id, createdAt: Date.now(), updatedAt: Date.now() };
        put(flow);
      }
      if (dirty) await chrome.storage.local.set({ workflows });
      environment = command.environment;
      await chrome.storage.session.set({ adsManaged: true, adsEditor: true });
      const dashboard = await chrome.windows.create({
        url: editorUrl + '#/workflows/' + id, type: 'popup', focused: true,
        width: 1320, height: 800,
      });
      editorTab = dashboard.tabs[0].id;
      return { editor: editorTab, digest };
    }
    if (command.op === 'take') {
      try { await chrome.tabs.get(command.editor); } catch { return { closed: true }; }
      const job = pending;
      pending = null;
      return { job, connectionId };
    }
    if (command.op === 'notify') {
      if (command.connectionId && command.connectionId !== connectionId) return { connected: false };
      if (command.value) connection?.postMessage(command.value);
      return { connected: !!connection };
    }
  }

  const cloud = 'https://console.cloud.google.com';
  const users = '/aw/accountaccess/users';
  const routes = Object.freeze({
    create: '/projectcreate',
    library: '/apis/library/googleads.googleapis.com',
    metrics: '/apis/api/googleads.googleapis.com/metrics',
    overview: '/google/ads-apis/overview',
    serviceaccounts: '/iam-admin/serviceaccounts',
    serviceaccount: '/iam-admin/serviceaccounts/create',
  });
  const apiState = state => ({ state });
  const cloudPath = (url, project) => {
    if (url.origin !== cloud || url.username || url.password) return false;
    const ids = url.searchParams.getAll('project');
    // After Create, Cloud lands on the new project's dashboard before the
    // runner opens the library route; accept that landing page for this project.
    return url.pathname === routes.create ? ids.length === 0
      : (Object.values(routes).includes(url.pathname) || url.pathname === '/home/dashboard')
        && ids.length === 1 && ids[0] === project;
  };

  async function apiStep({ action, target, tab, cloudTab, screen, documentId, adminId, resolveAccount }) {
    const { email, cid, project, serviceAccount } = target || {};
    const locating = action === 'users' && !cloudTab;
    const discovering = locating && cid === '';
    if (!email || (!discovering && !/^\d{10}$/.test(cid)) || !/^[a-z][a-z0-9-]{4,28}[a-z0-9]$/.test(project)) {
      return apiState('mismatch');
    }
    if (serviceAccount !== undefined && (typeof serviceAccount !== 'string'
        || !/^[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com$/.test(serviceAccount))) {
      return apiState('mismatch');
    }
    if (!tab && action === 'users') {
      if (cloudTab) return apiState('mismatch');
      const dest = new URL(users, ads);
      dest.searchParams.set('hl', 'en');
      dest.searchParams.set('authuser', email);
      const opened = await chrome.tabs.create({ url: dest.href });
      ownLoginTab(opened.id, email, ads);
      return { state: 'opened', tab: opened.id };
    }
    if (!Number.isInteger(tab) || tab <= 0) return apiState('missing');
    const owner = await documentInfo(tab).catch(() => null);
    if (!owner) return apiState('missing');
    if (owner.url.origin === accounts) return loginSignal(apiState('manual'), tab, owner, email);
    if (!owner.documentId || owner.url.href === 'about:blank') return apiState('loading');
    if (owner.url.origin !== ads || owner.url.username || owner.url.password) return apiState('mismatch');
    if (owner.url.pathname !== users) {
      if (!locating) return apiState('mismatch');
      if (owner.url.pathname === '/nav/selectaccount') return apiState('select-account');
      const workspace = resolveAccount === true && /^\/aw\/(?:overview|accountoverview|campaigns)\/?$/.test(owner.url.pathname);
      const policy = /^\/aw\/(?:signup\/.*|policy\/account\/?)$/.test(owner.url.pathname);
      if (!workspace && !policy) return apiState('mismatch');
      const proof = await chrome.tabs.sendMessage(tab, {
        type: 'auto-magic:ads-signup', mode: 'check', action: 'read', params: { email, cid },
      }, { documentId: owner.documentId }).catch(() => null);
      if (!proof || proof.stage === 'loading' || (workspace && proof.error === 'identity-missing')) {
        return apiState('loading');
      }
      const observedCid = proof.identity?.cid;
      const expectedStage = workspace ? proof.stage === 'workspace'
        : proof.stage === 'verified' && proof.verification === 'verified';
      if (!expectedStage || proof.error || proof.manualVerification || !/^\d{10}$/.test(observedCid)
          || (cid && observedCid !== cid) || proof.identity?.email !== email) {
        return apiState('mismatch');
      }
      const dest = routedUrl(owner.url, users);
      dest.searchParams.set('hl', 'en');
      ownLoginTab(tab, email, ads);
      await chrome.tabs.update(tab, { url: dest.href });
      return discovering ? { state: 'opened', tab, cid: observedCid } : { state: 'opened', tab };
    }
    const role = await chrome.tabs.sendMessage(tab, {
      type: 'auto-magic:api-setup', action: 'read', cid, email, ...(serviceAccount ? { serviceAccount } : {}),
    }, { documentId: owner.documentId }).catch(() => null);
    if (!role) return apiState('loading');
    if (role.state !== 'admin') return apiState(role.state);
    ownLoginTab(tab, email, ads);
    if (action === 'users') {
      if (discovering && !/^\d{10}$/.test(role.cid)) return apiState('mismatch');
      return { state: 'admin', adminId: owner.documentId, tab, ...(discovering ? { cid: role.cid } : {}),
        ...(serviceAccount ? { serviceAccountAdded: role.serviceAccountAdded === true } : {}) };
    }
    if (action === 'invite') {
      if (screen !== 'users' || adminId !== owner.documentId || !serviceAccount) return apiState('mismatch');
      ownLoginTab(tab, email, ads);
      const invited = await chrome.tabs.sendMessage(tab, {
        type: 'auto-magic:api-setup', action: 'invite', cid, email, project, serviceAccount,
      }, { documentId: owner.documentId }).catch(() => null);
      if (invited?.state === 'ready' && Number.isFinite(invited.x) && Number.isFinite(invited.y)) {
        let attached = false;
        try {
          await chrome.debugger.attach({ tabId: tab }, '1.3');
          attached = true;
          const point = { x: invited.x, y: invited.y, button: 'left', clickCount: 1, pointerType: 'mouse' };
          await chrome.debugger.sendCommand({ tabId: tab }, 'Input.dispatchMouseEvent', { ...point, type: 'mouseMoved', button: 'none', buttons: 0, clickCount: 0 });
          await chrome.debugger.sendCommand({ tabId: tab }, 'Input.dispatchMouseEvent', { ...point, type: 'mousePressed', buttons: 1 });
          await new Promise(resolve => setTimeout(resolve, 120));
          await chrome.debugger.sendCommand({ tabId: tab }, 'Input.dispatchMouseEvent', { ...point, type: 'mouseReleased', buttons: 0 });
          await new Promise(resolve => setTimeout(resolve, 350));
          const afterClick = await chrome.tabs.sendMessage(tab, {
            type: 'auto-magic:api-setup', action: 'read', cid, email, ...(serviceAccount ? { serviceAccount } : {}),
          }, { documentId: owner.documentId }).catch(() => null);
          if (afterClick?.state === 'manual') {
            await chrome.debugger.sendCommand({ tabId: tab }, 'Input.dispatchKeyEvent', {
              type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13, text: '\r', unmodifiedText: '\r',
            });
            await chrome.debugger.sendCommand({ tabId: tab }, 'Input.dispatchKeyEvent', {
              type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13,
            });
            await new Promise(resolve => setTimeout(resolve, 1200));
          }
          return { state: 'clicked', documentId: owner.documentId };
        } catch {
          return { state: 'manual', documentId: owner.documentId };
        } finally {
          if (attached) await chrome.debugger.detach({ tabId: tab }).catch(() => {});
        }
      }
      return { state: invited?.state || 'loading', documentId: owner.documentId };
    }
    if (adminId !== owner.documentId || !Object.hasOwn(routes, screen)) return apiState('mismatch');
    if (cloudTab != null && (!Number.isInteger(cloudTab) || cloudTab <= 0 || tab === cloudTab)) {
      return apiState('mismatch');
    }
    const current = cloudTab ? await documentInfo(cloudTab).catch(() => null) : null;
    if (cloudTab && !current) return apiState('missing');
    if (current?.url.origin === accounts) return loginSignal(apiState('manual'), cloudTab, current, email);
    if (current && current.url.href === 'about:blank') return apiState('loading');
    if (current && !cloudPath(current.url, project)) return apiState('mismatch');
    if (action === 'open') {
      const dest = new URL(routes[screen], cloud);
      dest.searchParams.set('hl', 'en');
      dest.searchParams.set('authuser', email);
      if (screen !== 'create') dest.searchParams.set('project', project);
      if (!cloudTab) {
        const opened = await chrome.tabs.create({ url: dest.href });
        ownLoginTab(opened.id, email, cloud);
        return { state: 'opened', cloudTab: opened.id };
      }
      ownLoginTab(cloudTab, email, cloud);
      await chrome.tabs.update(cloudTab, { url: dest.href });
      return { state: 'opened', cloudTab };
    }
    if (!current?.documentId || current.url.pathname !== routes[screen]) return apiState('loading');
    const actions = {
      prepare: ['create', 'serviceaccount'],
      create: ['create'],
      enable: ['library'],
      apply: ['overview'],
      service: ['serviceaccount'],
    };
    if (action !== 'read' && (current.documentId !== documentId || !actions[action]?.includes(screen))) {
      return apiState('mismatch');
    }
    const setup = ['create', 'serviceaccount', 'serviceaccounts'].includes(screen);
    const data = await chrome.tabs.sendMessage(cloudTab, {
      type: setup ? 'auto-magic:api-setup' : 'auto-magic:ads-cloud',
      action, email, project, ...(serviceAccount ? { serviceAccount } : {}),
    }, { documentId: current.documentId }).catch(() => null);
    return { state: data?.state || 'loading', documentId: current.documentId };
  }

  globalThis.autoMagicAds = async command => {
    if (command.op === 'api') return apiStep(command);
    if (command.op === 'login') return login(command);
    if (command.op === 'end-editor') {
      adminUntil = 0;
      pending = null;
      connection?.disconnect();
      await chrome.storage.session.set({ adsEditor: false });
      return { ok: true };
    }
    if (['admin','take','notify'].includes(command.op)) return editor(command);
    if (command.op === 'recover-intro') return recoverIntro(command);
    if (command.op === 'start') return start(command);
    if (!tabId) return { error: 'missing-tab' };
    let doc;
    try { doc = await documentInfo(); } catch { return { error: 'missing-tab' }; }
    if (!doc || !doc.documentId) return { stage: 'loading' };
    const { url, documentId } = doc;
    if (url.origin === accounts) return loginSignal({ stage: 'manual', error: 'sign-in' }, tabId, doc);
    if (![ads, 'https://business.google.com'].includes(url.origin)) return { stage: 'loading', reason: 'unrecognized-origin' };
    if (command.op === 'page' && (command.request.action !== 'read' || command.documentId)
        && documentId !== command.documentId) return { error:'page-changed' };
    if (url.origin === ads && /^\/aw\/(?:signup(?:\/.*)?|policy\/account\/?)$/.test(url.pathname)) {
      const boundary = await verificationBoundary(doc, command);
      if (boundary) {
        if (command.op === 'page' && (command.request.action === 'read' || boundary.changed)) return boundary;
        return { error: boundary.error || 'verification-manual' };
      }
    }
    if (command.op === 'policy') {
      if (url.origin !== ads || documentId !== command.documentId || !/^\/aw\/(?:overview|accountoverview|campaigns)\/?$/.test(url.pathname)) {
        return { error: 'page-changed' };
      }
      if (command.ensureEnglish) {
        const result = await ensureAdsEnglish(url, command.target);
        if (!result.ok) return result;
      }
      const next = routedUrl(url, '/aw/policy/account');
      next.searchParams.set('hl','en');
      await chrome.tabs.update(tabId, { url: next.href });
      return { ok: true };
    }
    if (command.op === 'refresh') {
      if (documentId !== command.documentId || url.origin !== ads) {
        return { error: 'page-changed' };
      }
      const state = await chrome.tabs.sendMessage(tabId,
        { type: 'auto-magic:ads-signup', mode: 'check', action: 'read', params: command.target },
        { documentId }).catch(() => null);
      if (!state || state.error || state.manualVerification) return { error: 'page-changed' };
      if (/^\/aw\/policy\/account\/?$/.test(url.pathname)) {
        await chrome.tabs.reload(tabId);
        return { ok: true, reload: true };
      }
      if (state.stage === 'reviewing' && state.identity?.cid && /^\/aw\/signup\//.test(url.pathname)) {
        const policy = routedUrl(url, '/aw/policy/account');
        policy.searchParams.set('hl', 'en');
        await chrome.tabs.update(tabId, { url: policy.href });
        return { ok: true };
      }
      return { error: 'page-changed' };
    }
    if (command.op !== 'page') throw Error('Unsupported command');
    const request = command.request;
    if (command.identityDocument) return {error:'page-changed'};
    if (!request.probeOnly && request.mode !== 'check' && request.action === 'read' && url.origin === ads
        && /^\/aw\/signup\//.test(url.pathname) && url.searchParams.get('hl') !== 'en'
        && !request.params.billing && !request.params.identity) {
      const state = await chrome.tabs.sendMessage(tabId,
        { type: 'auto-magic:ads-signup', action: 'read', mode: 'check', params: request.params },
        { documentId }).catch(() => null);
      if (state?.language && !/^en(?:[-_]|$)/i.test(state.language)
          && !['billing','payment','identity','terms','reviewing','pay'].includes(state.stage)
          && !state.error) {
        url.searchParams.set('hl', 'en');
        await chrome.tabs.update(tabId, { url: url.href });
        return { stage: 'loading' };
      }
    }
    try {
      let allowOuterBilling = false;
      if (request.mode !== 'check' && url.origin === ads && /^\/aw\/signup\//.test(url.pathname)
          && doc.frames.some(frame => frame.parentFrameId === 0
            && /^https:\/\/(?:pay|payments)\.google\.com\//.test(frame.url))) {
        const state = await framedStep(doc, command);
        if (state?.outerBilling === true) allowOuterBilling = true;
        else if (state) return state;
      }
      if (command.paymentDocument) return { error: 'page-changed' };
      const value = await chrome.tabs.sendMessage(tabId,
        { ...request, type: 'auto-magic:ads-signup', allowOuterBilling }, { documentId });
      if (request.action === 'read' && request.mode === 'create' && value?.stage === 'intro'
          && !value.error && value.account === 'signup' && value.identity?.cid
          && value.identity.email === request.params.email) {
        const route = businessRoute(url);
        if (route) value.businessRoute = route;
      }
      return { ...value, documentId, onPolicy: /^\/aw\/policy\/account\/?$/.test(url.pathname) };
    } catch {
      return request.action === 'read' ? { stage: 'loading', reason: 'parent-not-ready' } : { error: 'page-changed' };
    }
  };
})();
