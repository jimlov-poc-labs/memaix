// SPDX-License-Identifier: AGPL-3.0-or-later
// Colleague relay pairing page: approve, change or remove the role of a client.
// The API (web/api/kollega_pairing.py) does all the checks; this page only shows and sends. Everything is built with
// textContent, never innerHTML (a client id comes from outside).

let csrf = '';

async function post(path, body) {
  const res = await fetch(path, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-Memaix-CSRF': csrf },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: res.statusText }));
    throw new Error(err.error || res.statusText);
  }
  return res.json();
}

function fmt(ts) { return new Date(ts * 1000).toLocaleString(); }

function table(headers, rows) {
  const tbl = document.createElement('table');
  tbl.className = 'admin-table';
  const tr = document.createElement('tr');
  headers.forEach((h) => { const th = document.createElement('th'); th.textContent = h; tr.append(th); });
  const thead = document.createElement('thead');
  thead.append(tr);
  const tbody = document.createElement('tbody');
  rows.forEach((cells) => {
    const row = document.createElement('tr');
    cells.forEach((c) => {
      const td = document.createElement('td');
      if (c instanceof Node) td.append(c); else td.textContent = String(c);
      row.append(td);
    });
    tbody.append(row);
  });
  tbl.append(thead, tbody);
  return tbl;
}

// A role dropdown that starts EMPTY: the owner must choose; there is no default role.
function roleSelect(roles) {
  const sel = document.createElement('select');
  const none = document.createElement('option');
  none.value = ''; none.textContent = t('web_kollega_choose_role');
  sel.append(none);
  roles.forEach((r) => { const o = document.createElement('option'); o.value = r; o.textContent = r; sel.append(o); });
  return sel;
}

function button(label, cls, onClick) {
  const b = document.createElement('button');
  b.className = `btn ${cls}`;
  b.textContent = label;
  b.addEventListener('click', onClick);
  return b;
}

async function act(path, body, okMsg) {
  try {
    await post(path, body);
    toast(okMsg, 'success');
  } catch (e) {
    toast(`${t('web_kollega_failed')}: ${e.message}`, 'error');
  }
  await load();
}

function confirmApprove(clientId, role, path) {
  // Explicit confirmation with the plain-language consequence of the chosen role.
  const box = document.createElement('div');
  const h = document.createElement('h3');
  h.textContent = `${clientId} → ${role}`;
  const p = document.createElement('p');
  p.textContent = t(`web_kollega_role_${role}`);
  box.append(h, p);
  if (role !== 'web') {
    const warn = document.createElement('p');
    warn.className = 'muted';
    warn.textContent = t('web_kollega_warn_local');
    box.append(warn);
  }
  const m = modal(box);
  box.append(
    button(t('web_kollega_confirm'), 'btn-primary', async () => { m.close(); await act(path, { client_id: clientId, role }, t('web_kollega_saved')); }),
    button(t('web_kollega_cancel'), '', () => m.close()),
  );
}

async function load() {
  const body = document.getElementById('kollega-body');
  const denied = document.getElementById('kollega-denied');
  let data;
  try {
    const res = await fetch('/app/api/kollega/pairing', { credentials: 'same-origin', cache: 'no-store' });
    if (res.status === 401) { window.location = '/app/login?next=/app/kollega'; return; }
    if (!res.ok) {
      // Tell the owner what to do next: an admin owner must verify MFA first (on the Admin page), and a relay that is
      // switched off has to be switched on in memaix.yaml. Anyone else just sees that the page is not for them.
      const err = await res.json().catch(() => ({}));
      const key = { mfa_required: 'web_kollega_mfa', disabled: 'web_kollega_off' }[err.error] || 'web_kollega_denied';
      denied.replaceChildren(t(key) + ' ');
      if (err.error === 'mfa_required') {
        const link = document.createElement('a');
        link.href = '/app/admin';
        link.textContent = t('web_nav_admin');
        denied.append(link);
      }
      body.hidden = true; denied.hidden = false; return;
    }
    data = await res.json();
  } catch { body.hidden = true; denied.hidden = false; return; }
  denied.hidden = true; body.hidden = false;
  csrf = data.csrf;

  const pending = document.getElementById('kollega-pending');
  pending.replaceChildren();
  if (!data.pending.length) {
    pending.textContent = t('web_kollega_none_waiting');
  } else {
    pending.append(table(
      [t('web_kollega_client'), t('web_kollega_first'), t('web_kollega_last'), t('web_kollega_calls'), ''],
      data.pending.map((p) => {
        const sel = roleSelect(data.roles);
        const actions = document.createElement('span');
        actions.append(
          sel,
          button(t('web_kollega_approve'), 'btn-primary', () => {
            if (!sel.value) { toast(t('web_kollega_choose_role'), 'error'); return; }
            confirmApprove(p.client_id, sel.value, '/app/api/kollega/pairing/approve');
          }),
          button(t('web_kollega_reject'), '', () => act('/app/api/kollega/pairing/forget', { client_id: p.client_id }, t('web_kollega_forgotten'))),
        );
        return [p.client_id, fmt(p.first_seen), fmt(p.last_seen), p.calls, actions];
      }),
    ));
  }

  const pins = document.getElementById('kollega-pins');
  pins.replaceChildren();
  if (!data.pins.length) {
    pins.textContent = t('web_kollega_none_approved');
  } else {
    pins.append(table(
      [t('web_kollega_client'), t('web_kollega_role'), t('web_kollega_approved_at'), ''],
      data.pins.map((p) => {
        const sel = roleSelect(data.roles);
        const actions = document.createElement('span');
        actions.append(
          sel,
          button(t('web_kollega_change'), '', () => {
            if (!sel.value) { toast(t('web_kollega_choose_role'), 'error'); return; }
            confirmApprove(p.client_id, sel.value, '/app/api/kollega/pairing/approve');
          }),
          button(t('web_kollega_remove'), 'btn-danger', () => act('/app/api/kollega/pairing/remove', { client_id: p.client_id }, t('web_kollega_removed'))),
        );
        return [p.client_id, p.role, fmt(p.approved_at), actions];
      }),
    ));
  }
  document.getElementById('kollega-note').textContent =
    `${t('web_kollega_note')} (${data.max_pending} / ${data.ttl_days} d). ${t('web_kollega_config_pinned')}: ${data.config_pinned}`;
}

await load();
