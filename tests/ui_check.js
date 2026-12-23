// Browser checks. Start ui_server.py first, then: node tests/ui_check.js [folder for screenshots]
const { chromium } = require('playwright');
const assert = require('assert');
const U = 'http://127.0.0.1:8900';
const shots = process.argv[2];

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1300, height: 850 }, deviceScaleFactor: 2 });
  page.setDefaultTimeout(6000);
  const problems = [];
  page.on('pageerror', (e) => problems.push(e.message));
  page.on('console', (m) => { if (m.type() === 'error' && !/status of 401/.test(m.text())) problems.push(m.text()); });
  let answer = true, dialogs = [];
  page.on('dialog', (d) => { dialogs.push(d.message()); answer ? d.accept() : d.dismiss(); });
  const sent = async () => (await page.request.get(U + '/test/sent')).json();
  const shot = (name) => shots && page.screenshot({ path: `${shots}/${name}.png` });
  const open = async (id) => { await page.click(`#list [data-id="${id}"]`); await page.waitForFunction((n) => current?.id === n, id); };
  const find = async (text) => { await page.fill('#searchInput', text); await page.waitForFunction((t) => search === t && tickets.length && !hasMore, text); };
  const ok = (name) => console.log('ok', name);

  await page.goto(U + '/');
  assert(page.url().endsWith('/login'));
  await shot('login');
  await page.fill('#username', 'admin'); await page.fill('#password', 'bad'); await page.click('#btn');
  await page.waitForSelector('#err:not(.hidden)');
  await page.fill('#password', 'pw'); await page.click('#btn');
  await page.waitForSelector('#list [data-id="120"]');
  ok('sign-in');

  assert.equal(await page.textContent('#kpiTotal'), '120');
  assert.equal(await page.textContent('#kpiPending'), '8');
  await page.click('[data-more]');
  await page.waitForSelector('#list [data-id="1"]');
  await page.evaluate(() => refreshAll());
  assert.equal(await page.locator('#list [data-id]').count(), 120);
  ok('totals and older tickets');

  await find('onerror');
  await open(1); await page.waitForTimeout(300);
  assert(!(await page.evaluate(() => window.XSS)));
  ok('script in an email does not run');

  await page.selectOption('#searchField', 'customer'); await find('c44@');
  await page.selectOption('#searchField', 'id'); await find('#14');
  assert.deepEqual(await page.evaluate(() => tickets.map((t) => t.id)), [14]);
  await page.click('#clearBtn'); await page.waitForSelector('#list [data-id="120"]');
  await page.fill('#dateFrom', '2026-12-21'); await page.fill('#dateTo', '2026-12-21');
  await page.waitForFunction(() => !loading && tickets.length === 1 && tickets[0].id === 7);
  await shot('filters');
  await page.click('#clearBtn'); await page.waitForSelector('#list [data-id="120"]');
  await page.click('#refreshBtn'); await page.waitForSelector('#refreshBtn:has-text("Refresh"):not([disabled])');
  assert(/updated \d/.test(await page.textContent('#updated')));
  ok('filters and refresh');

  await page.click('#groups [data-group="refund"]'); await page.waitForFunction(() => !loading && tickets.length === 8);
  assert.equal(await page.textContent('#groups [data-group="refund"]'), 'Refund (8)');
  await open(3); await page.fill('#body', 'half written'); await page.selectOption('#groupSelect', 'return');
  await page.waitForSelector('text=Moved to Return'); await page.waitForFunction(() => tickets.length === 7);
  assert.equal(await page.inputValue('#body'), 'half written');
  await shot('groups');
  await page.click('#groups [data-group="return"]'); await page.waitForFunction(() => !loading && tickets.length === 1);
  await page.click('#groups [data-group="return"]'); await page.waitForSelector('#list [data-id="120"]');
  ok('groups');

  await page.click('.pill[data-status="pending_approval"]');
  await page.fill('#searchInput', ''); await page.waitForSelector('#list [data-id="8"]');
  await open(7);
  await page.waitForSelector('text=may be forged'); await page.waitForSelector('text=broken.jpg'); await page.waitForSelector('text=90 days.');
  await page.waitForSelector('#detail >> text=/Written .*2026/');
  await shot('ticket');
  ok('warnings and attachments');

  await page.click('#detail [data-ticket="8"]'); await page.waitForSelector('#detail h2:has-text("Order 7")');
  await page.click('#detail [data-ticket="7"]'); await page.waitForSelector('#detail h2:has-text("Order 6")');
  ok('other tickets from the same customer');

  await open(2);
  await page.fill('#body', 'MY CAREFUL EDIT'); await page.focus('#searchInput');
  await page.request.patch(U + '/api/tickets/2', { data: { draft_body: 'someone else' } });
  await page.evaluate(() => refreshAll());
  assert.equal(await page.inputValue('#body'), 'MY CAREFUL EDIT');
  assert(await page.isVisible('#changedNote'));
  answer = false; await page.click('#list [data-id="3"]'); await page.waitForTimeout(200);
  assert.equal(await page.inputValue('#body'), 'MY CAREFUL EDIT');
  answer = true;
  ok('unsaved edits are kept');

  await open(3);
  await page.fill('#body', ''); await page.click('[data-act="approve"]'); await page.waitForTimeout(300);
  assert.deepEqual(await sent(), []);
  ok('an emptied reply is not sent');

  await open(4);
  await page.fill('#body', 'final text');
  await page.evaluate(() => { const b = document.querySelector('[data-act="approve"]'); b.click(); b.click(); });
  await page.waitForSelector('text=Reply sent'); await page.waitForSelector('h3:has-text("Reply Sent")');
  assert.deepEqual(await sent(), ['final text']);
  assert(await page.isDisabled('#body'));
  ok('a double click sends once');

  await open(5);
  await page.click('[data-act="reject"]'); await page.waitForSelector('[data-act="retry"]');
  await page.click('[data-act="retry"]'); await page.waitForTimeout(150);
  await open(6); await page.fill('#body', 'typing on 6'); await page.waitForTimeout(2500);
  await page.evaluate(() => refreshAll());
  assert.equal(await page.evaluate(() => current.id), 6);
  assert.equal(await page.inputValue('#body'), 'typing on 6');
  ok('a retry does not pull the reviewer back');

  await page.click('[data-act="save"]'); await page.waitForSelector('text=Draft saved'); await page.waitForFunction(() => !busy);
  await page.focus('#list [data-id="8"]'); await page.keyboard.press('Enter');
  await page.waitForFunction(() => current?.id === 8);
  ok('keyboard opens a ticket');

  await page.click('#mailboxBtn');
  await page.waitForSelector('text=3 emails are not in the app');
  await shot('mailbox');
  await page.click('[data-mail-filter="unread"]');
  assert.equal(await page.locator('#detail li [data-ticket]').count(), 2);
  await page.click('[data-mail-filter="all"]');
  await page.click('[data-mark="4"]'); await page.waitForSelector('[data-mark="4"]:has-text("Mark read")');
  await page.click('[data-act="import"]'); await page.waitForSelector('text=No emails are missing');
  await page.click('[data-ticket="5"]'); await page.waitForFunction(() => current?.id === 5);
  ok('mailbox page');
  await open(1); await page.click('[data-act="noreply"]');
  await page.waitForSelector('text=Moved to No reply needed'); await page.waitForFunction(() => !busy);
  await page.click('.pill[data-status="no_reply"]'); await page.waitForFunction(() => tickets.length === 1 && tickets[0].id === 1);
  await page.waitForSelector('text=Write a reply with AI');
  assert.equal(await page.locator('[data-act="approve"]').count(), 0);
  await shot('no-reply');
  await page.click('.pill[data-status="pending_approval"]'); await page.waitForSelector('#list [data-id="8"]');
  ok('no reply needed');
  await open(8);

  await page.click('[data-act="delete"]'); await page.waitForSelector('text=Ticket deleted');
  assert.equal(await page.locator('#list [data-id="8"]').count(), 0);
  ok('delete');

  await page.setViewportSize({ width: 390, height: 800 });
  await shot('phone-list');
  for (const b of await page.locator('header button, #filters button').all()) assert((await b.boundingBox()).height >= 36);
  await open(7);
  assert(!(await page.isVisible('#listPane')) && (await page.isVisible('#body')));
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await shot('phone-ticket');
  await page.click('#mailboxBtn'); await page.waitForSelector('text=No emails are missing');
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await shot('phone-mailbox');
  await page.click('[data-act="back"]'); assert(await page.isVisible('#listPane'));
  ok('phone layout');

  await page.click('#logoutBtn'); await page.waitForURL('**/login');
  await page.fill('#username', 'viewer'); await page.fill('#password', 'pw'); await page.click('#btn');
  await page.waitForSelector('#list [data-id="120"]');
  await open(120);
  assert.equal(await page.locator('#actions button').count(), 0);
  ok('a viewer has no action buttons');

  assert.deepEqual(problems, []);
  ok('no page errors or blocked resources');
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
