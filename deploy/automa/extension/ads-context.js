// Shared page-context primitives for Auto Magic content scripts.
// This file is injected before ads-api-setup.js and ads-cloud.js and exposes
// one normalization/identity/permission model so both observers agree.
(() => {
  'use strict';
  const clean = value => String(value || '').replace(/\s+/g, ' ').trim();
  const canonicalEmail = value => clean(value).toLowerCase().replace(
    /^([^@]+)@(?:gmail|googlemail)\.com$/,
    (_, name) => name.replaceAll('.', '') + '@gmail.com',
  );
  const ACCOUNT_LABEL = /^(?:Google\s*)?(?:[账帐]号|account)\s*[:：]/i;

  // Account labels have exactly one normalized email, both in the
  // "Name (email)" form and the bare "Google Account: email" form.
  function parseAccountLabel(raw) {
    const label = clean(raw);
    if (!ACCOUNT_LABEL.test(label)) return null;
    const emails = label.match(/[\w.+-]+@[\w.-]+\.[a-z]{2,}/gi) || [];
    if (emails.length !== 1) return null;
    return canonicalEmail(emails[0]);
  }

  // CID evidence is deliberately explicit: formatted 3-3-4 numbers or a
  // labelled CID/客户号 followed by 10 digits. Plain prose digits never count.
  function extractCids(value) {
    const text = clean(value);
    const found = new Set();
    for (const match of text.matchAll(/(?<!\d)(\d{3})-(\d{3})-(\d{4})(?!\d)/g)) {
      found.add(match[1] + match[2] + match[3]);
    }
    for (const match of text.matchAll(/(?:^|[^a-z0-9])(?:cid|客户\s*(?:号|id)|账户\s*id|账号\s*id)\s*[:：]?\s*(\d{10})(?!\d)/gi)) {
      found.add(match[1]);
    }
    return [...found];
  }

  // One account control must show the same CID visibly and in its structured
  // attributes. Missing/conflicting evidence returns null (fail closed).
  function accountCid(control) {
    if (!control) return null;
    const visible = extractCids(control.innerText ?? control.textContent ?? '');
    const structured = [];
    for (const name of ['title', 'data-cid', 'aria-label']) {
      const raw = control.getAttribute?.(name);
      if (raw) structured.push(...extractCids(raw));
    }
    if (control.title) structured.push(...extractCids(control.title));
    if (control.dataset?.cid) structured.push(...extractCids(control.dataset.cid));
    const attrs = [...new Set(structured)];
    if (visible.length !== 1 || attrs.length !== 1 || visible[0] !== attrs[0]) return null;
    return visible[0];
  }

  // Explicit project identifiers mentioned by a project-picker accessible name.
  function projectIds(raw) {
    const label = clean(raw);
    const found = [];
    const patterns = [
      /(?:^|[^a-z0-9-])(?:current\s+|selected\s+|select\s+a\s+|switch\s+)?project(?:\s+id)?\s*[:：]\s*([a-z0-9][a-z0-9._-]{2,40})/gi,
      /\bcurrently\s+working\s+in\s+([a-z0-9][a-z0-9._-]{2,40})/gi,
      /(?:当前|所选)?项目(?:\s*ID)?\s*[:：]\s*([a-z0-9][a-z0-9._-]{2,40})/gi,
      /正在(?:使用|处理)?\s*([a-z0-9][a-z0-9._-]{2,40})/gi,
    ];
    for (const pattern of patterns) {
      for (const match of label.matchAll(pattern)) found.push(match[1].toLowerCase().replace(/[._-]+$/, ''));
    }
    return [...new Set(found)];
  }

  const ACCESS_HEADER = /^(?:access(?:\s+level)?|role|permission(?:\s+level)?|user\s+role|权限|访问权限|权限级别|访问级别|角色|アクセス(?:\s*レベル)?|アクセス権|액세스\s*수준|권한|роль|права\s+доступа|nivel\s+de\s+acceso|rol|rôle|accès|autorisation|berechtigung|zugriffsstufe|zugriff|zugriffsebene)$/i;
  const ADMIN_ROLE = /^(?:admin|administrator|管理员|管理員|관리자|管理者)$/i;

  function spanOf(cell, property, ariaName) {
    const native = Number(cell?.[property]);
    if (Number.isFinite(native) && native > 0) return Math.max(1, Math.floor(native));
    const attr = cell?.getAttribute?.(ariaName) ?? cell?.getAttribute?.(ariaName === 'aria-colspan' ? 'colspan' : 'rowspan');
    const parsed = parseInt(attr ?? '1', 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 1;
  }

  function cellsOf(row) {
    if (!row) return [];
    if (row.cells && Array.from(row.cells).length) return Array.from(row.cells);
    if (typeof row.querySelectorAll === 'function') {
      return Array.from(row.querySelectorAll(
        ':scope > [role="gridcell"],:scope > [role="cell"],:scope > [role="rowheader"],:scope > [role="columnheader"]',
      ));
    }
    return [];
  }

  function locate(row) {
    const table = row?.closest?.('table');
    if (table) return { kind: 'table', root: table };
    const grid = row?.closest?.('[role="grid"],[role="treegrid"],[role="table"]');
    if (grid) return { kind: 'grid', root: grid };
    return null;
  }

  function headerRows(location, targetRow) {
    const root = location.root;
    if (location.kind === 'table') {
      if (root.tHead?.rows?.length) return Array.from(root.tHead.rows);
      if (typeof root.querySelectorAll === 'function') {
        const semantic = Array.from(root.querySelectorAll('thead tr'));
        if (semantic.length) return semantic;
        const all = Array.from(root.rows || root.querySelectorAll('tr'));
        return all.filter(row => row !== targetRow && cellsOf(row).some(
          cell => clean(cell.tagName).toLowerCase() === 'th' || cell.getAttribute?.('role') === 'columnheader',
        ));
      }
      return [];
    }
    if (typeof root.querySelectorAll !== 'function') return [];
    return Array.from(root.querySelectorAll('[role="row"]')).filter(row => row !== targetRow
      && cellsOf(row).some(cell => cell.getAttribute?.('role') === 'columnheader'));
  }

  function cellAtLogicalColumn(cells, accessColumn) {
    let column = 0;
    for (const cell of cells) {
      const colspan = spanOf(cell, 'colSpan', 'aria-colspan');
      if (accessColumn >= column && accessColumn < column + colspan) {
        if (colspan !== 1) return null;
        return clean(cell.innerText ?? cell.textContent);
      }
      column += colspan;
    }
    return null;
  }

  // Body cells must use the same logical column coordinates as headers:
  // a rowspan cell from an earlier body row occupies its columns in later rows.
  function resolveBodyCell(table, row, accessColumn) {
    const body = row.closest?.('tbody');
    let rows = [];
    if (body?.rows) rows = Array.from(body.rows);
    else if (table.tBodies?.length) rows = Array.from(table.tBodies).flatMap(part => Array.from(part.rows || []));
    if (!rows.includes(row)) return cellAtLogicalColumn(cellsOf(row), accessColumn);
    const occupiedUntil = [];
    for (let r = 0; r < rows.length; r += 1) {
      let column = 0;
      for (const cell of cellsOf(rows[r])) {
        while (occupiedUntil[column] >= r) column += 1;
        const colspan = spanOf(cell, 'colSpan', 'aria-colspan');
        let rowspan = spanOf(cell, 'rowSpan', 'aria-rowspan');
        const rawRowspan = cell.rowSpan ?? cell.getAttribute?.('rowspan');
        if (Number(rawRowspan) === 0) rowspan = rows.length - r;
        if (rows[r] === row) {
          if (accessColumn >= column && accessColumn < column + colspan) {
            if (colspan !== 1 || column !== accessColumn) return null;
            return clean(cell.innerText ?? cell.textContent);
          }
        }
        for (let c = column; c < column + colspan; c += 1) {
          occupiedUntil[c] = Math.max(occupiedUntil[c] ?? -1, r + rowspan - 1);
        }
        column += colspan;
      }
      if (rows[r] === row) return null;
    }
    return null;
  }

  // Real table/ARIA column geometry: colspan/rowspan headers are materialized
  // into logical columns, then the target row's cell covering the unique
  // access/role column is read. Anything ambiguous returns null (fail closed).
  function resolveAccessRole(row) {
    try {
      const location = locate(row);
      if (!location) return null;
      const headers = headerRows(location, row);
      if (!headers.length) return null;
      const occupied = [];
      const access = [];
      headers.forEach((header, headerIndex) => {
        occupied[headerIndex] ||= [];
        let column = 0;
        for (const cell of cellsOf(header)) {
          while (occupied[headerIndex][column]) column += 1;
          const colspan = spanOf(cell, 'colSpan', 'aria-colspan');
          const rowspan = spanOf(cell, 'rowSpan', 'aria-rowspan');
          const rawHeader = clean(cell.innerText ?? cell.textContent);
          const text = rawHeader.replace(/(?:^|\s)(?:help_outline|help|info|more_info)(?=\s|$)/gi, ' ').trim();
          if (ACCESS_HEADER.test(text)) access.push({ column, span: colspan });
          for (let r = headerIndex; r < headerIndex + rowspan; r += 1) {
            occupied[r] ||= [];
            for (let c = column; c < column + colspan; c += 1) occupied[r][c] = true;
          }
          column += colspan;
        }
      });
      if (access.length !== 1 || access[0].span !== 1) return null;
      const accessColumn = access[0].column;
      if (location.kind === 'table') return resolveBodyCell(location.root, row, accessColumn);
      return cellAtLogicalColumn(cellsOf(row), accessColumn);
    } catch {
      return null;
    }
  }

  const isAdminRole = value => ADMIN_ROLE.test(clean(value));
  const isAccessHeader = value => ACCESS_HEADER.test(clean(value));
  const isAccountLabel = value => ACCOUNT_LABEL.test(clean(value));
  globalThis.AutoMagicContext = Object.freeze({
    clean, canonicalEmail, parseAccountLabel, extractCids, accountCid, projectIds, resolveAccessRole,
    isAdminRole, isAccessHeader, isAccountLabel,
  });
})();
