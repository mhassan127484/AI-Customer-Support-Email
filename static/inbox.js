'use strict';
const $ = (s) => document.querySelector(s);
const PAGE = 100;
const REFRESH_MS = 6000;
const STATUS_LABELS = {
  received: 'AI is working', pending_approval: 'Pending approval', ai_failed: 'AI failed',
  sending: 'Sending', send_failed: 'Send failed', sent: 'Sent', rejected: 'Rejected', no_reply: 'No reply needed'
};

const STATUS_LOOKS = {
  pending_approval: 'bg-amber-100 text-amber-900', sent: 'bg-emerald-100 text-emerald-800',
  ai_failed: 'bg-red-100 text-red-700', send_failed: 'bg-red-100 text-red-700'
};
const GROUPS = {
  inquiry: ['Inquiry', ['inquiry', 'product', 'other']],
  refund: ['Refund', ['refund', 'cancellation']],
  return: ['Return', ['return']],
  issue: ['Customer issues', ['issue', 'shipping', 'warranty']]
};
const groupOf = (intent) => Object.keys(GROUPS).find((g) => GROUPS[g][1].includes(intent));
const groupLabel = (intent) => GROUPS[groupOf(intent)]?.[0] || '';
const statusLook = (s) => STATUS_LOOKS[s] || 'bg-slate-200 text-slate-700';

let user = null;
let status = '';
let group = '';
let search = '';
let field = 'all';
let dateFrom = '';       // as typed in the date boxes
let dateTo = '';
let loading = false;     // the first answer for the chosen filter is on its way
let tickets = [];
let hasMore = false;
let current = null;      // the open ticket, as last drawn
let dirty = false;       // the reviewer has changes that are not saved
let busy = false;        // an action is running
let openRequest = 0;     // drops answers for a ticket that is no longer wanted
let listRequest = 0;
let listHtml = '';
// What the server sent before, so that a click shows something at once. Fresh data follows.
const seenRows = new Map();
const seenTickets = new Map();

const canEdit = () => user && ['admin', 'reviewer'].includes(user.role);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function toast(message, type = '') {
  const el = document.createElement('div');
  el.className = `px-4 py-2.5 rounded-xl text-xs text-white shadow-xl ${
    type === 'ok' ? 'bg-emerald-700' : type === 'err' ? 'bg-red-600' : 'bg-slate-900'}`;
  el.textContent = message;
  $('#toastWrap').appendChild(el);
  setTimeout(() => el.remove(), type === 'err' ? 8000 : 3500);
}

async function api(path, method = 'GET', body) {
  const opts = { method };
  if (body !== undefined) {
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (_) {
    throw new Error('Could not reach the server. Check your connection.');
  }
  if (res.status === 401) {
    if (!dirty) window.location.href = '/login';
    throw new Error('You are signed out. Copy your text, then sign in again.');
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const error = new Error(typeof data?.detail === 'string' ? data.detail : `Something went wrong (${res.status})`);
    error.status = res.status;
    throw error;
  }
  return data;
}

/* ---------- list ---------- */

/* The start of a day on this computer's clock. Null if the date cannot be used. */
function dayStart(value, plusDays = 0) {
  const [y, m, d] = value.split('-').map(Number);
  const day = new Date(y, m - 1, d + plusDays);
  return y >= 2000 && !Number.isNaN(day.getTime()) ? day.toISOString() : null;
}

function ticketQuery(limit, beforeId) {
  const params = new URLSearchParams({ limit });
  if (status) params.set('status', status);
  if (group) params.set('group', group);
  if (search) { params.set('q', search); params.set('field', field); }
  const from = dateFrom && dayStart(dateFrom), to = dateTo && dayStart(dateTo, 1);
  if (from) params.set('date_from', from);
  if (to) params.set('date_to', to);
  if (beforeId) params.set('before_id', beforeId);
  return '/api/tickets?' + params;
}

async function loadList() {
  const request = ++listRequest;
  const limit = Math.min(Math.max(PAGE, tickets.length), 499);
  const rows = await api(ticketQuery(limit + 1));
  if (request !== listRequest) return;
  // Rows beyond what one request can return stay as they were.
  const last = rows.length > limit ? rows[limit - 1].id : 0;
  const older = tickets.length > limit ? tickets.filter((t) => t.id < last) : [];
  hasMore = older.length ? hasMore : rows.length > limit;
  tickets = rows.slice(0, limit).concat(older);
  loading = false;
  for (const row of rows) seenRows.set(row.id, row);
  renderList();
}

async function loadMore() {
  const request = ++listRequest;
  try {
    const rows = await api(ticketQuery(PAGE + 1, tickets[tickets.length - 1].id));
    if (request !== listRequest) return;
    hasMore = rows.length > PAGE;
    tickets = tickets.concat(rows.slice(0, PAGE));
    for (const row of rows) seenRows.set(row.id, row);
    renderList();
  } catch (ex) { toast(ex.message, 'err'); }
}

async function loadStats() {
  const { counts, groups, dry_run: dryRun, mailbox, mailbox_error: why } = await api('/api/stats');
  const n = (...keys) => keys.reduce((sum, k) => sum + (counts[k] || 0), 0);
  $('#kpiPending').textContent = n('pending_approval');
  $('#kpiSent').textContent = n('sent');
  $('#kpiFailed').textContent = n('ai_failed', 'send_failed', 'received');
  $('#kpiTotal').textContent = Object.values(counts).reduce((a, b) => a + b, 0);
  for (const button of document.querySelectorAll('#groups [data-group]')) {
    const { group: g } = button.dataset;
    button.textContent = `${GROUPS[g][0]}${groups[g] ? ` (${groups[g]})` : ''}`;
  }
  const notes = [];
  if (dryRun) notes.push('Test mode is on. Approved replies are not sent.');
  if (mailbox === 'error') notes.push('New email is not arriving, because the mailbox cannot be reached.' + (why ? ` (${why})` : ''));
  if (mailbox === 'off') notes.push('This copy of the app does not read the mailbox, so new email does not appear here.');
  $('#banner').textContent = notes.join(' ');
  $('#banner').classList.toggle('hidden', !notes.length);
}

function renderList() {
  const list = $('#list');
  $('#listCount').textContent = loading ? '' : `${tickets.length}${hasMore ? '+' : ''} ticket${tickets.length === 1 ? '' : 's'}`;
  $('#clearBtn').classList.toggle('hidden', !(search || dateFrom || dateTo));
  if (!tickets.length) {
    list.innerHTML = listHtml = `<div class="p-8 text-center text-xs text-slate-500">${loading ? 'Loading...' : 'No tickets found'}</div>`;
    return;
  }
  const focused = document.activeElement?.closest?.('#list [data-id]')?.dataset.id;
  const html = tickets.map((t) => {
    const active = current?.id === t.id;
    return `<button type="button" data-id="${t.id}" ${active ? 'aria-current="true"' : ''} class="block w-full text-left p-3.5 border-l-[3px] outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-indigo-500 ${
      active ? 'bg-indigo-50 border-indigo-600' : 'border-transparent hover:bg-slate-50'}">
      <span class="flex items-center justify-between gap-2">
        <span class="font-bold text-[13px] truncate">${esc(t.from_name || t.from_email)}</span>
        <span class="shrink-0 text-[10px] font-bold uppercase px-2 py-0.5 rounded ${statusLook(t.status)}">${esc(STATUS_LABELS[t.status])}</span>
      </span>
      <span class="block text-xs text-slate-600 truncate mt-1">${esc(t.subject || '(no subject)')}</span>
      <span class="flex justify-between text-[11px] text-slate-600 mt-1.5">
        <span>#${t.id}${t.intent && t.status !== 'no_reply' ? ` · ${esc(groupLabel(t.intent))}` : ''}${t.attachments.length ? ` · ${t.attachments.length} file${t.attachments.length > 1 ? 's' : ''}` : ''}${t.warnings.length ? ' · check sender' : ''}</span>
        <span>${t.written_at ? esc(new Date(t.written_at).toLocaleString()) : ''}</span>
      </span>
    </button>`;
  }).join('') + (hasMore ? '<button type="button" data-more class="block w-full p-3 text-xs font-semibold text-indigo-700 hover:bg-slate-50">Show older tickets</button>' : '');
  // Redrawing an unchanged list could swallow a click that is under way.
  if (html === listHtml) return;
  list.innerHTML = listHtml = html;
  if (focused) list.querySelector(`[data-id="${focused}"]`)?.focus({ preventScroll: true });
}

function setStatus(next) {
  status = next;
  for (const pill of document.querySelectorAll('#filters .pill')) {
    const active = pill.dataset.status === status;
    pill.setAttribute('aria-pressed', active);
  }
  applyFilters();
}

function applyFilters() {
  const wanted = status ? status.split(',') : null;
  for (const button of document.querySelectorAll('#groups [data-group]')) button.setAttribute('aria-pressed', button.dataset.group === group);
  const picked = [group && GROUPS[group][0], status && $(`#filters [data-status="${status}"]`).textContent].filter(Boolean);
  $('#listTitle').textContent = picked.join(' · ') || 'All Tickets';
  // A search is answered by the server alone. A status can be shown from what is already here.
  tickets = search || dateFrom || dateTo ? [] : [...seenRows.values()]
    .filter((t) => (wanted ? wanted.includes(t.status) : !group || t.status !== 'no_reply') && (!group || groupOf(t.intent) === group)).sort((a, b) => b.id - a.id).slice(0, PAGE);
  hasMore = false;
  loading = true;
  renderList();
  $('#list').scrollTop = 0;
  loadList().catch((ex) => {
    loading = false;
    renderList();
    toast(ex.message, 'err');
  });
}

/* ---------- ticket ---------- */

function mayLeave() {
  return !dirty || confirm('You have changes that are not saved. Leave this ticket and lose them?');
}

function showPane(detail) {
  // On a small screen only one side fits.
  $('#listPane').classList.toggle('hidden', detail);
  $('#listPane').classList.toggle('lg:flex', detail);
  $('#detailPane').classList.toggle('hidden', !detail);
  $('#detailPane').classList.toggle('flex', detail);
}

function closeTicket() {
  openRequest++;
  current = null;
  dirty = false;
  $('#detail').innerHTML = '<div class="h-full grid place-items-center text-slate-500 text-sm">Select a ticket</div>';
  showPane(false);
  renderList();
}

async function openTicket(id) {
  if (busy || (current?.id !== id && !mayLeave())) return;
  if (current?.id === id && dirty) { showPane(true); return; }
  const request = ++openRequest;
  const show = (ticket) => {
    current = ticket;
    dirty = false;
    renderDetail();
    showPane(true);
    renderList();
    $('#detail').scrollTop = 0;
  };
  const known = seenTickets.get(id);
  try {
    if (known) {
      show(known);
      await refreshTicket();
    } else {
      const ticket = await fetchTicket(id);
      if (request === openRequest) show(ticket);
    }
  } catch (ex) {
    if (ex.status === 404) { forget(id); if (current?.id === id) closeTicket(); }
    toast(ex.message, 'err');
  }
}

async function fetchTicket(id) {
  const ticket = await api('/api/tickets/' + id);
  seenTickets.set(id, ticket);
  if (seenTickets.size > 200) seenTickets.delete(seenTickets.keys().next().value);
  return ticket;
}

function forget(id) {
  seenRows.delete(id);
  seenTickets.delete(id);
}

/* Loads a ticket while the pointer rests on it, so that the click opens it at once. */
let hoverTimer;
function prefetch(e) {
  const id = Number(e.target.closest('[data-id]')?.dataset.id);
  clearTimeout(hoverTimer);
  if (id && !seenTickets.has(id)) hoverTimer = setTimeout(() => fetchTicket(id).catch(() => {}), 80);
}

function noteList(items, tone) {
  const look = tone === 'red' ? 'text-red-800 bg-red-50 border-red-200' : 'text-amber-900 bg-amber-50 border-amber-200';
  return items.length ? `<ul class="mb-3 text-xs border rounded-lg p-2.5 space-y-1 ${look}">${
    items.map((w) => `<li>${esc(w)}</li>`).join('')}</ul>` : '';
}

function renderDetail() {
  const t = current;
  const open = ['received', 'pending_approval', 'ai_failed', 'send_failed'].includes(t.status);
  const editable = canEdit() && open;
  const canGenerate = canEdit() && (['received', 'ai_failed', 'rejected', 'no_reply'].includes(t.status)
    || (t.status === 'pending_approval' && !t.draft_body));
  const conf = t.ai_confidence == null ? null : Math.round(Number(t.ai_confidence) * 100);
  const confColor = conf >= 80 ? 'bg-emerald-500' : conf >= 50 ? 'bg-amber-500' : 'bg-red-500';
  const row = (label, value) => `<dt class="text-slate-500 font-semibold">${label}</dt><dd class="break-words min-w-0">${value}</dd>`;

  $('#detail').innerHTML = `
    <button type="button" data-act="back" class="lg:hidden mb-3 min-h-[40px] text-xs font-semibold text-indigo-700">&larr; All tickets</button>
    <div class="flex items-start justify-between gap-4 pb-4 mb-4 border-b border-slate-200">
      <div class="min-w-0">
        <h2 class="text-lg font-extrabold break-words">${esc(t.subject || '(no subject)')}</h2>
        <div class="text-xs text-slate-500 mt-1 break-words">
          <strong class="text-slate-700">${esc(t.from_name || 'Unknown')}</strong>
          &lt;${esc(t.from_email)}&gt; &rarr; ${esc(t.to_email || '')}
          ${t.email_date ? `<div class="mt-0.5">Written ${esc(new Date(t.email_date).toLocaleString())}</div>` : ''}
        </div>
      </div>
      <span class="px-3 py-1 rounded-full text-xs font-bold ${statusLook(t.status)} whitespace-nowrap">${esc(STATUS_LABELS[t.status] || t.status)}</span>
    </div>
    ${noteList(t.warnings, 'amber')}
    ${t.error_detail ? noteList([t.error_detail], 'red') : ''}

    ${t.related.length ? `<div class="mb-3 text-xs border border-slate-200 rounded-lg p-2.5">
      <strong>Other tickets from this customer</strong>
      <ul>${t.related.map((r) => `<li><button type="button" data-ticket="${r.id}" class="text-left underline text-indigo-700 min-h-[32px] sm:min-h-0">#${r.id} ${esc(r.subject || '(no subject)')}</button> · ${esc(STATUS_LABELS[r.status])}</li>`).join('')}</ul></div>` : ''}

    <div class="grid grid-cols-1 xl:grid-cols-[1fr_280px] gap-4 mb-4">
      <section class="bg-slate-50 border border-slate-200 rounded-xl p-4 min-w-0">
        <h3 class="section-title">Original Email</h3>
        <pre class="whitespace-pre-wrap break-words font-sans text-sm bg-white border border-slate-200 rounded-lg p-3 m-0">${esc((t.body || '(empty)').replace(/\n(?:[ \t\r]*\n){2,}/g, '\n\n'))}</pre>
        ${t.attachments.length ? `<p class="mt-2 text-xs text-slate-700 break-words"><strong>Attached files:</strong> ${esc(t.attachments.join(', '))}. Open the mailbox to see them.</p>` : ''}
      </section>
      <section class="bg-slate-50 border border-slate-200 rounded-xl p-4 min-w-0">
        <h3 class="section-title">AI Triage</h3>
        <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5 text-xs">
          ${row('Group', canEdit() && !['received', 'sending'].includes(t.status)
            ? `<select id="groupSelect" aria-label="Group" class="filter-box w-full">${groupOf(t.intent) ? '' : '<option value="">Not sorted yet</option>'}${
              Object.entries(GROUPS).map(([g, [label]]) => `<option value="${g}" ${groupOf(t.intent) === g ? 'selected' : ''}>${label}</option>`).join('')}</select>`
            : esc(groupLabel(t.intent) || '—'))}
          ${row('Topic', esc(t.intent || '—'))}
          ${row('Order', esc(t.order_id || '—'))}
          ${row('Language', esc(t.language || '—'))}
          ${row('Confidence', conf == null ? '—' : `${conf}%<div class="h-1.5 w-full bg-slate-200 rounded-full overflow-hidden mt-1"><div id="confBar" class="h-full ${confColor} rounded-full"></div></div>`)}
          ${row('AI failures', esc(t.retry_count ?? 0))}
          ${row('Summary', esc(t.ai_summary || '—'))}
        </dl>
      </section>
    </div>

    <section class="bg-white border border-slate-200 rounded-xl p-4">
      <h3 class="section-title">${t.status === 'sent' ? 'Reply Sent' : `Reply Draft${editable ? '' : ' (read-only)'}`}</h3>
      ${open ? noteList(t.draft_warnings, 'amber') : ''}
      <div id="changedNote" class="hidden mb-3 text-xs border rounded-lg p-2.5 text-amber-900 bg-amber-50 border-amber-200">
        This ticket was changed while you were typing. Your text is kept here.
        <button type="button" data-act="reload" class="underline font-semibold">Discard mine and show the new version</button>
      </div>
      <label for="subj" class="sr-only">Reply subject</label>
      <input id="subj" value="${esc(t.draft_subject || '')}" ${editable ? '' : 'disabled'} maxlength="300" placeholder="Reply subject" class="field font-semibold mb-2.5" />
      <label for="body" class="sr-only">Reply message</label>
      <textarea id="body" rows="11" ${editable ? '' : 'disabled'} maxlength="50000" placeholder="Reply message..." class="field resize-y">${esc(t.draft_body || '')}</textarea>

      <div id="actions" class="flex gap-2.5 mt-3.5 flex-wrap items-center">
        ${editable ? `
          <button type="button" data-act="approve" class="btn bg-emerald-700 hover:bg-emerald-800 text-white">Approve &amp; Send</button>
          <button type="button" data-act="save" class="btn bg-indigo-600 hover:bg-indigo-700 text-white">Save Edit</button>
          <button type="button" data-act="reject" class="btn bg-white hover:bg-red-50 text-red-700 border border-red-200">Reject</button>
          <button type="button" data-act="noreply" class="btn bg-white hover:bg-slate-50 text-slate-700 border border-slate-300">No reply needed</button>` : ''}
        ${canGenerate ? `<button type="button" data-act="retry" class="btn bg-amber-50 hover:bg-amber-100 text-amber-800 border border-amber-200">${{ rejected: 'Reopen with a new AI draft', no_reply: 'Write a reply with AI' }[t.status] || 'Generate / Retry AI'}</button>` : ''}
        ${user?.role === 'admin' && t.status !== 'sending' ? '<button type="button" data-act="delete" class="btn bg-red-50 hover:bg-red-100 text-red-700 border border-red-200 ml-auto">Delete</button>' : ''}
      </div>

      <div class="mt-4 pt-3.5 border-t border-slate-200 text-xs text-slate-600">
        <h3 class="font-bold mb-1.5">History</h3>
        <ol class="space-y-1">${t.events.map((e) => `<li class="break-words">
          <time class="text-slate-500">${esc(new Date(e.created_at).toLocaleString())}</time>
          <strong>${esc(e.event_type.replaceAll('_', ' '))}</strong> by ${esc(e.actor || 'system')}${e.detail ? `: ${esc(e.detail)}` : ''}</li>`).join('') || '<li>No events yet</li>'}
        </ol>
      </div>
    </section>`;
  if (conf != null) $('#confBar').style.width = `${conf}%`;
  setBusy(busy);
}

function setBusy(on) {
  busy = on;
  for (const el of document.querySelectorAll('#actions button')) el.disabled = on;
}

/* Reads the open ticket again. Text the reviewer has not saved is never replaced. */
async function refreshTicket() {
  if (!current || busy) return;
  const { id, updated_at: seen } = current;
  const request = openRequest;
  const fresh = await fetchTicket(id);
  if (request !== openRequest || busy || current?.id !== id) return;
  if (fresh.updated_at === seen && fresh.status === current.status) return;
  if (dirty) {
    $('#changedNote').classList.remove('hidden');
    return;
  }
  current = fresh;
  renderDetail();
}

async function reloadTicket() {
  const id = current.id;
  dirty = false;
  const fresh = await fetchTicket(id);
  if (current?.id === id) {
    current = fresh;
    renderDetail();
  }
}

const ACTIONS = {
  approve: (id, reply) => api(`/api/tickets/${id}/approve`, 'POST', reply).then(() => 'Reply sent'),
  save: (id, reply) => api(`/api/tickets/${id}`, 'PATCH', { draft_subject: reply.subject, draft_body: reply.body }).then(() => 'Draft saved'),
  reject: (id) => api(`/api/tickets/${id}/reject`, 'POST', { note: 'Rejected from Dashboard' }).then(() => 'Ticket rejected'),
  noreply: (id) => api(`/api/tickets/${id}/no-reply`, 'POST').then(() => 'Moved to No reply needed'),
  retry: (id) => api(`/api/tickets/${id}/retry-ai`, 'POST').then(() => 'The AI is writing a draft...'),
  delete: (id) => api('/api/tickets/' + id, 'DELETE').then(() => 'Ticket deleted')
};

function confirmed(kind) {
  if (kind === 'approve') return confirm(`Send this reply to ${current.from_email}?`);
  if (kind === 'delete') return confirm('Delete this ticket and the customer\'s data permanently?');
  if (kind === 'reject') return !dirty || confirm('Reject this ticket and lose your changes?');
  if (kind === 'noreply') return !dirty || confirm('Close this ticket and lose your changes?');
  if (kind === 'retry') return !dirty || confirm('Replace your changes with a new AI draft?');
  return true;
}

async function act(kind) {
  if (busy || !current) return;
  const id = current.id;
  const reply = { subject: $('#subj').value.trim(), body: $('#body').value.trim() };
  if (kind === 'approve' && (!reply.subject || !reply.body)) {
    toast('The reply needs a subject and a message', 'err');
    return;
  }
  if (!confirmed(kind)) return;

  setBusy(true);
  $('#subj').readOnly = $('#body').readOnly = true;
  try {
    toast(await ACTIONS[kind](id, reply), 'ok');
    if (kind === 'delete') {
      forget(id);
      tickets = tickets.filter((t) => t.id !== id);
      closeTicket();
    } else {
      await reloadTicket();
    }
  } catch (ex) {
    toast(ex.message, 'err');
    // After a failed send the server holds this exact text, with the reason.
    if (ex.status === 502) await reloadTicket().catch(() => {});
  } finally {
    setBusy(false);
    if ($('#subj')) $('#subj').readOnly = $('#body').readOnly = false;
  }
  refreshAll();
}

/* ---------- mailbox ---------- */

const MAIL_STATES = {
  in_app: ['In app', 'bg-emerald-100 text-emerald-800'],
  waiting: ['Arriving', 'bg-slate-100 text-slate-700'],
  missing: ['Not in app', 'bg-red-100 text-red-700'],
  deleted: ['Deleted in app', 'bg-slate-100 text-slate-700']
};
const MAIL_FILTERS = {
  all: ['All', () => true],
  unread: ['Unread', (m) => !m.read],
  read: ['Read', (m) => m.read],
  missing: ['Not in app', (m) => m.state === 'missing']
};
let mail = null;
let mailFilter = 'all';

async function showMailbox() {
  if (busy || !mayLeave()) return;
  closeTicket();
  showPane(true);
  const request = openRequest;
  $('#detail').innerHTML = '<div class="h-full grid place-items-center text-slate-500 text-sm">Reading the Titan mailbox...</div>';
  try {
    const report = await api('/api/mailbox');
    if (request !== openRequest) return;
    mail = report;
    renderMailbox();
  } catch (ex) {
    if (request !== openRequest) return;
    $('#detail').innerHTML = `${noteList([ex.message], 'red')}<button type="button" data-act="mailbox" class="btn bg-indigo-600 text-white">Try again</button>`;
  }
}

function renderMailbox() {
  const count = (key) => mail.emails.filter(MAIL_FILTERS[key][1]).length;
  const missing = count('missing');
  const rows = mail.emails.filter(MAIL_FILTERS[mailFilter][1]);
  const when = (iso) => iso ? esc(new Date(iso).toLocaleString()) : '';
  const notes = [];
  if (mail.auto_check === 'off') notes.push('Automatic mailbox checks are off on this server.');
  if (mail.auto_check === 'error') notes.push('Automatic mailbox checks are failing, so new email is not arriving.');
  if (mail.spam) notes.push(`${mail.spam} emails are in the Titan spam folder. The app does not read that folder, so check it in Titan.`);

  $('#detail').innerHTML = `
    <button type="button" data-act="back" class="lg:hidden mb-3 min-h-[40px] text-xs font-semibold text-indigo-700">&larr; All tickets</button>
    <div class="flex items-start justify-between gap-4 mb-3">
      <div>
        <h2 class="text-lg font-extrabold">Titan mailbox</h2>
        <p class="text-xs text-slate-500 mt-1">Inbox, last ${mail.days} days. ${
          mail.total > mail.emails.length ? `Showing the newest ${mail.emails.length} of ${mail.total}.` : ''}
          ${mail.last_auto_check ? `App last checked for new email: ${when(mail.last_auto_check)}` : ''}</p>
      </div>
      <button type="button" data-act="mailbox" class="btn bg-white border border-slate-200 text-slate-700">Refresh</button>
    </div>
    <div class="mb-3 text-sm font-semibold border rounded-lg p-3 ${missing ? 'text-red-800 bg-red-50 border-red-200' : 'text-emerald-900 bg-emerald-50 border-emerald-200'}">
      ${missing ? `${missing} email${missing > 1 ? 's are' : ' is'} not in the app.` : 'No emails are missing.'}
      ${missing && canEdit() ? `<button type="button" data-act="import" class="btn bg-red-700 text-white ml-2">Add ${missing > 50 ? 'the first 50' : missing > 1 ? 'them' : 'it'} to the app</button>` : ''}
    </div>
    ${noteList(notes, 'amber')}
    <div class="flex flex-wrap gap-1.5 mb-3">${Object.entries(MAIL_FILTERS).map(([key, [label]]) =>
      `<button type="button" data-mail-filter="${key}" aria-pressed="${key === mailFilter}" class="pill">${label} (${count(key)})</button>`).join('')}</div>
    <ul class="border border-slate-200 rounded-xl divide-y divide-slate-100">${rows.map((m) => {
      const [label, look] = MAIL_STATES[m.state];
      return `<li class="p-3 flex items-center gap-3">
        <div class="min-w-0 flex-1">
          <div class="text-[13px] truncate ${m.read ? 'text-slate-600' : 'font-bold'}">${esc(m.from)}</div>
          <div class="text-xs truncate ${m.read ? 'text-slate-500' : 'font-semibold text-slate-800'}">${esc(m.subject)}</div>
          <div class="text-[11px] text-slate-500 mt-0.5">${when(m.received_at)}</div>
        </div>
        <div class="shrink-0 flex flex-col sm:flex-row items-end sm:items-center gap-1.5 text-[11px] font-bold">
          <span class="px-2 py-0.5 rounded ${m.read ? 'bg-slate-100 text-slate-600' : 'bg-indigo-100 text-indigo-800'}">${m.read ? 'Read' : 'Unread'}</span>
          <span class="px-2 py-0.5 rounded ${look}">${label}</span>
          ${m.ticket_id ? `<button type="button" data-ticket="${m.ticket_id}" class="underline text-indigo-700 min-h-[32px] sm:min-h-0">Open #${m.ticket_id}</button>` : ''}
          ${canEdit() && (m.read || ['in_app', 'deleted'].includes(m.state)) ? `<button type="button" data-mark="${m.uid}" class="underline text-slate-600 min-h-[32px] sm:min-h-0">Mark ${m.read ? 'unread' : 'read'}</button>` : ''}
        </div>
      </li>`;
    }).join('') || '<li class="p-6 text-center text-xs text-slate-500">No emails here</li>'}</ul>
    <p class="mt-3 text-xs text-slate-500">"Read" and "Unread" are what Titan shows. The app never marks an email as read by itself, so you can check it in Titan too. An email that was opened in Titan while the app was not running is not picked up automatically, and shows here as "Not in app".</p>`;
}

async function toggleRead(uid) {
  if (busy) return;
  const item = mail.emails.find((m) => m.uid === uid);
  busy = true;
  try {
    await api('/api/mailbox/read', 'POST', { uid, read: !item.read });
    item.read = !item.read;
    if ($('[data-mark]')) renderMailbox();
  } catch (ex) { toast(ex.message, 'err'); }
  busy = false;
}

async function importMissing() {
  if (busy) return;
  const uids = mail.emails.filter(MAIL_FILTERS.missing[1]).slice(0, 50).map((m) => m.uid);
  const button = $('[data-act="import"]');
  busy = true;
  button.disabled = true;
  button.textContent = 'Adding...';
  try {
    const { created } = await api('/api/mailbox/import', 'POST', { uids });
    toast(`${created.length} email${created.length === 1 ? '' : 's'} added. The AI is writing drafts.`, 'ok');
  } catch (ex) { toast(ex.message, 'err'); }
  busy = false;
  await showMailbox();
  refreshAll();
}

/* ---------- events ---------- */

$('#list').addEventListener('click', (e) => {
  const button = e.target.closest('button');
  if (!button) return;
  if ('more' in button.dataset) loadMore();
  else openTicket(Number(button.dataset.id));
});

$('#filters').addEventListener('click', (e) => {
  const pill = e.target.closest('.pill');
  if (pill) setStatus(pill.dataset.status);
});

// A second press on a group shows all groups again.
$('#groups').addEventListener('click', (e) => {
  const chosen = e.target.closest('[data-group]')?.dataset.group;
  if (!chosen) return;
  group = group === chosen ? '' : chosen;
  applyFilters();
});

$('#mailboxBtn').addEventListener('click', showMailbox);

$('#detail').addEventListener('click', (e) => {
  const filter = e.target.closest('[data-mail-filter]')?.dataset.mailFilter;
  if (filter) { mailFilter = filter; renderMailbox(); return; }
  const mark = e.target.closest('[data-mark]')?.dataset.mark;
  if (mark) { toggleRead(Number(mark)); return; }
  const ticket = e.target.closest('[data-ticket]')?.dataset.ticket;
  if (ticket) { openTicket(Number(ticket)); return; }
  const kind = e.target.closest('[data-act]')?.dataset.act;
  if (!kind) return;
  if (kind === 'back') { if (!busy && mayLeave()) closeTicket(); }
  else if (kind === 'mailbox') showMailbox();
  else if (kind === 'import') importMissing();
  else if (kind === 'reload') reloadTicket().catch((ex) => toast(ex.message, 'err'));
  else act(kind);
});

$('#detail').addEventListener('input', (e) => { if (['subj', 'body'].includes(e.target.id)) dirty = true; });
$('#detail').addEventListener('change', async (e) => {
  if (e.target.id !== 'groupSelect' || !e.target.value || !current) return;
  const ticket = current;
  try {
    const saved = await api(`/api/tickets/${ticket.id}/group`, 'PUT', { group: e.target.value });
    // Only these fields change, so a reply that is being written stays.
    if (saved.status === ticket.status) Object.assign(ticket, { intent: saved.intent, updated_at: saved.updated_at });
    if (!dirty && !busy && current === ticket) renderDetail();
    toast(`Moved to ${groupLabel(saved.intent)}`, 'ok');
  } catch (ex) {
    e.target.value = groupOf(ticket.intent) || '';
    toast(ex.message, 'err');
  }
  refreshAll();
});

let searchTimer;
$('#searchInput').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    if (search === e.target.value.trim()) return;
    search = e.target.value.trim();
    applyFilters();
  }, 250);
});
$('#searchForm').addEventListener('submit', (e) => e.preventDefault());
$('#searchField').addEventListener('change', (e) => {
  field = e.target.value;
  if (search) applyFilters();
});
for (const id of ['#dateFrom', '#dateTo']) $(id).addEventListener('change', () => {
  dateFrom = $('#dateFrom').value;
  dateTo = $('#dateTo').value;
  applyFilters();
});
$('#clearBtn').addEventListener('click', () => {
  clearTimeout(searchTimer);
  $('#searchForm').reset();
  search = dateFrom = dateTo = '';
  field = 'all';
  applyFilters();
});

$('#refreshBtn').addEventListener('click', async (e) => {
  const button = e.currentTarget;
  button.disabled = true;
  button.textContent = 'Refreshing...';
  // Also asks Titan for new email. Those tickets appear a moment later.
  const asked = await api('/api/mailbox/check', 'POST').catch(() => null);
  await refreshAll();
  if (asked?.started) for (const wait of [2000, 3000]) {
    await new Promise((done) => setTimeout(done, wait));
    await refreshAll();
  }
  button.disabled = false;
  button.textContent = 'Refresh';
});

$('#list').addEventListener('pointerover', prefetch);
$('#list').addEventListener('focusin', prefetch);

$('#logoutBtn').addEventListener('click', async () => {
  if (!mayLeave()) return;
  try {
    await api('/api/auth/logout', 'POST');
    dirty = false;
    window.location.href = '/login';
  } catch (ex) { toast(ex.message, 'err'); }
});

window.addEventListener('beforeunload', (e) => { if (dirty) e.preventDefault(); });

async function refreshAll() {
  try {
    await Promise.all([loadList(), loadStats(), refreshTicket()]);
    $('#updated').textContent = `· updated ${new Date().toLocaleTimeString()}`;
  } catch (_) {
    // Tried again at the next refresh.
    $('#updated').textContent = '· could not refresh, trying again';
  }
}

// A hidden tab makes no requests, so an idle database can rest.
setInterval(() => { if (!document.hidden) refreshAll(); }, REFRESH_MS);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshAll(); });

(async function init() {
  closeTicket();
  try {
    user = await api('/api/auth/me');
    $('#whoami').textContent = user.username;
    $('#whoamiRole').textContent = user.role;
    $('#userAvatar').textContent = user.username.slice(0, 1).toUpperCase();
    setStatus('');
    await loadStats();
    $('#updated').textContent = `· updated ${new Date().toLocaleTimeString()}`;
  } catch (ex) { toast(ex.message, 'err'); }
})();
