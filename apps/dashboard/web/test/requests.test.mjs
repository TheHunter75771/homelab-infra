// Account requests in the web app: the pure helpers (presets, the form reducer, the approve body, labels), the
// routes, and the Requests screen against the fake API on phone and desktop: list, detail, live username check,
// approve, a stopped approval with Retry, deny with a note, untrusted text rendered as text, and remote access.
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { createFakeApi } from './fake-api.mjs';
import { openApp } from './browser.mjs';
import { REQUEST_LIBRARIES } from './fixtures.mjs';
import { parseHash, toHash, parentOf, titleOf } from '../public/js/route.js';
import { reduce, initialState } from '../public/js/store.js';
import {
  approveBlocker,
  approveBody,
  formReducer,
  initialForm,
  matchPreset,
  noteProblem,
  presetFields,
  requestStateView,
  requestsSummary,
  sortRequests,
  watchUrlFor,
} from '../public/js/requests.js';

const LIBS = REQUEST_LIBRARIES;
const [MOVIES, SHOWS, KIDS] = LIBS.map((l) => l.id);
const run = (state, ...actions) => actions.reduce((s, a) => formReducer(s, { libraries: LIBS, ...a }), state);

// ---- pure helpers -----------------------------------------------------------------------------------------

test('presets fill the form; editing a field away from a preset makes it Custom, and back again', () => {
  assert.deepEqual(presetFields('family', LIBS), { allLibraries: true, libraries: [], quality: 'none', maxSessions: 4, downloads: true, canRequest: true });
  assert.deepEqual(presetFields('friend', LIBS), { allLibraries: false, libraries: [MOVIES, SHOWS], quality: '1080p', maxSessions: 2, downloads: false, canRequest: true });
  let f = initialForm({ username: 'jordan' }, LIBS);
  assert.equal(f.preset, 'friend');
  assert.equal(f.username, 'jordan');
  f = run(f, { type: 'field', field: 'downloads', value: true });
  assert.equal(f.preset, 'custom');
  f = run(f, { type: 'field', field: 'downloads', value: false });
  assert.equal(f.preset, 'friend', 'matching the preset again');
  f = run(f, { type: 'preset', preset: 'family' });
  assert.deepEqual([f.preset, f.allLibraries, f.maxSessions, f.downloads], ['family', true, 4, true]);
  f = run(f, { type: 'field', field: 'maxSessions', value: '99' });
  assert.equal(f.maxSessions, 10, 'clamped to 1-10');
  assert.equal(f.preset, 'custom');
  f = run(f, { type: 'preset', preset: 'friend' }, { type: 'library', id: KIDS, on: true });
  assert.deepEqual(f.libraries, [MOVIES, SHOWS, KIDS], 'library order follows Jellyfin');
  assert.equal(f.preset, 'custom');
  f = run(f, { type: 'library', id: KIDS, on: false });
  assert.equal(f.preset, 'friend');
  assert.equal(matchPreset({ ...presetFields('friend', LIBS), libraries: [SHOWS, MOVIES] }, LIBS), 'friend', 'order does not matter');
  f = run(f, { type: 'preset', preset: 'custom' });
  assert.deepEqual([f.preset, f.libraries], ['custom', [MOVIES, SHOWS]], 'Custom keeps the fields as they are');
  // libraries arriving late: a typed name stays, a preset refills its libraries, Custom keeps its picks
  let g = formReducer({ ...initialForm({ username: '' }, []), username: 'typed' }, { type: 'libraries', libraries: LIBS });
  assert.deepEqual([g.username, g.libraries], ['typed', [MOVIES, SHOWS]]);
  g = formReducer({ ...g, preset: 'custom', libraries: [KIDS] }, { type: 'libraries', libraries: LIBS });
  assert.deepEqual(g.libraries, [KIDS]);
});

test('approve body: Family/Friend send only the name and preset; Custom sends every field', () => {
  const f = initialForm({ username: ' Jordan ' }, LIBS);
  assert.deepEqual(approveBody(f), { username: 'jordan', preset: 'friend' });
  const c = run(f, { type: 'field', field: 'quality', value: '720p' }, { type: 'field', field: 'canRequest', value: false });
  assert.deepEqual(approveBody(c), { username: 'jordan', preset: 'custom', allLibraries: false, libraries: [MOVIES, SHOWS], maxBitrate: 8_000_000, maxSessions: 2, downloads: false, canRequest: false });
  const all = run(c, { type: 'field', field: 'allLibraries', value: true }, { type: 'field', field: 'quality', value: 'none' });
  assert.deepEqual([approveBody(all).allLibraries, approveBody(all).libraries, approveBody(all).maxBitrate], [true, [], null]);
});

test('approve blockers and the note limit', () => {
  const f = initialForm({ username: 'jordan' }, LIBS);
  assert.equal(approveBlocker(f), null);
  assert.equal(approveBlocker({ ...f, username: 'J' }), '2 to 32 characters: a-z, 0-9, dot, dash or underscore.');
  assert.equal(approveBlocker(f, { check: { username: 'jordan', available: false } }), 'That username is taken');
  assert.equal(approveBlocker(f, { check: { username: 'other', available: false } }), null, 'an old answer for another name is ignored');
  assert.equal(approveBlocker({ ...f, preset: 'custom', libraries: [] }), 'Pick at least one library');
  assert.equal(approveBlocker(f, { lock: 'Only available on the tailnet' }), 'Only available on the tailnet');
  assert.equal(approveBlocker(f, { busy: true }), 'Working');
  assert.equal(noteProblem('x'.repeat(200)), null);
  assert.equal(noteProblem('x'.repeat(201)), 'At most 200 characters (201 now).');
});

test('state labels carry a word and an icon; the list sorts pending first', () => {
  assert.deepEqual(requestStateView({ state: 'pending' }), { label: 'Waiting', tone: 'warn', icon: 'hourglass' });
  assert.equal(requestStateView({ state: 'pending', job: { status: 'failed' } }).label, 'Stopped · retry');
  assert.equal(requestStateView({ state: 'approved', pickedUp: true }).label, 'Approved · picked up');
  assert.equal(requestStateView({ state: 'approved', pickedUp: false }).label, 'Approved · not picked up yet');
  assert.equal(requestStateView({ state: 'denied' }).label, 'Denied');
  const sorted = sortRequests([
    { id: 'a', state: 'denied', answeredAt: '2026-11-30T09:00:00Z' },
    { id: 'b', state: 'pending', createdAt: '2026-11-29T09:00:00Z' },
    { id: 'c', state: 'approved', answeredAt: '2026-11-30T10:00:00Z' },
    { id: 'd', state: 'pending', createdAt: '2026-11-30T09:00:00Z' },
  ]);
  assert.deepEqual(sorted.map((r) => r.id), ['d', 'b', 'c', 'a']);
  assert.deepEqual(sortRequests(null), []);
});

test('summary part: counts and lock; remote is always locked; an old server has none', () => {
  assert.deepEqual(requestsSummary({ requests: { enabled: true, state: 'ok', pending: 2, answered: 1, lock: null } }), { available: true, enabled: true, state: 'ok', message: null, pending: 2, answered: 1, lock: null });
  assert.equal(requestsSummary({ access: 'remote', requests: { pending: 1 } }).lock, 'Only available on the tailnet');
  assert.deepEqual(requestsSummary({}), { available: false, enabled: false, state: 'off', message: null, pending: 0, answered: 0, lock: null });
});

test('routes: #requests (the push), #/requests and #/requests/<id>; back on the phone; titles', () => {
  assert.deepEqual(parseHash('#requests'), { name: 'requests' });
  assert.deepEqual(parseHash('#/requests'), { name: 'requests' });
  assert.deepEqual(parseHash('#/requests/reqAAAAAAAAAAAAAAAAAA1'), { name: 'requests', id: 'reqAAAAAAAAAAAAAAAAAA1' });
  assert.deepEqual(parseHash('#/requests/<script>'), { name: 'requests' }, 'only request-id shapes');
  assert.equal(toHash({ name: 'requests', id: 'reqAAAAAAAAAAAAAAAAAA1' }), '#/requests/reqAAAAAAAAAAAAAAAAAA1');
  assert.deepEqual(parentOf({ name: 'requests', id: 'x' }, true), { name: 'requests' });
  assert.deepEqual(parentOf({ name: 'requests' }, true), { name: 'more' });
  assert.equal(parentOf({ name: 'requests' }, false), null);
  assert.equal(titleOf({ name: 'requests' }), 'Account requests');
});

test('store: the request list, load errors, and one row merged after an answer', () => {
  let s = reduce(initialState, { type: 'requests', data: { requests: [{ id: 'a', state: 'pending' }, { id: 'b', state: 'pending' }] }, at: 5 });
  assert.equal(s.requestsLoadedAt, 5);
  assert.equal(reduce(s, { type: 'requests', data: { nope: 1 } }), s, 'a bad answer changes nothing');
  s = reduce(s, { type: 'requests/row', row: { id: 'b', state: 'approved' } });
  assert.deepEqual(s.requests.requests.map((r) => r.state), ['pending', 'approved']);
  s = reduce(s, { type: 'requests/error', error: "the server didn't answer" });
  assert.equal(s.requestsError, "the server didn't answer");
  assert.equal(reduce(s, { type: 'requests', data: { requests: [] } }).requestsError, null);
});

// ---- the screen -------------------------------------------------------------------------------------------

let fake;
let base;
before(async () => {
  fake = createFakeApi({ scenario: 'normal', stepMs: 30, tickMs: 200 });
  base = await fake.listen();
});
after(() => fake.close());

const settle = () => new Promise((r) => setTimeout(r, 450)); // the username check is debounced (350 ms)

test('phone: the list, then one request; HTML in a name or contact stays text; approve sends the Friend preset', async () => {
  fake.setScenario('normal');
  fake.resetRequests();
  const b = await openApp({ base, hash: '#requests', width: 390 });
  try {
    await b.until(() => b.text().includes('Jordan') && b.text().includes('2 waiting · 2 answered'), 'list');
    assert.equal(b.$('.title').textContent, 'Account requests');
    for (const t of ['wants “jordan”', 'no username given', 'Answered', 'Approved · picked up', 'Denied', 'Waiting']) assert.ok(b.text().includes(t), t);
    assert.ok(b.text().includes('<b>Aunt</b> Dee'), 'the name is shown as typed');
    assert.equal(b.$$('.req-list b b, .req-list img').length, 0, 'no element was made from request text');
    assert.ok(b.$('.tab-count .count-badge')?.textContent === '2', 'the More tab shows the count');
    assert.equal(b.$('.tab-count .count-badge').getAttribute('aria-label'), 'Account requests: 2 waiting');
    assert.equal(b.$$('.req-item')[1].getAttribute('href'), '#/requests/reqAAAAAAAAAAAAAAAAAA2');
    await b.go('#/requests/reqAAAAAAAAAAAAAAAAAA2');
    await b.until(() => b.$('.req-detail'), 'detail');
    assert.ok(b.text().includes('reach at <img src=x onerror=alert(1)>'));
    assert.equal(b.$$('.req-detail img').length, 0);
    assert.ok(b.$('.back'), 'back to the list');
    await b.go('#/requests/reqAAAAAAAAAAAAAAAAAA1');
    await b.until(() => b.$('.title')?.textContent === 'Jordan', 'title is the name on the phone');
    await b.until(() => b.text().includes('Available in Jellyfin') && b.button('Approve and create account')?.disabled === false, 'live check');
    assert.ok(b.text().includes('Friend: Movies and Shows, 1080p, 2 screens, no downloads, can request titles.'));
    const boxes = b.$$('.req-check-row input');
    assert.deepEqual(boxes.map((x) => (typeof x.checked === 'boolean' ? x.checked : x.hasAttribute('checked'))), [true, true, false, false], 'Movies + Shows ticked, Kids and All not');
    b.click(b.button('Approve and create account'));
    await b.until(() => fake.requestPosts.length === 1, 'posted');
    assert.deepEqual(fake.requestPosts[0], { id: 'reqAAAAAAAAAAAAAAAAAA1', verb: 'approve', body: { username: 'jordan', preset: 'friend' } });
    await b.until(() => b.text().includes('Approved. The password is on its way'), 'toast');
    await b.until(() => b.text().includes('Approved · not picked up yet') || b.text().includes('Approved'), 'answered state');
    assert.deepEqual(b.errors, []);
  } finally {
    await b.close();
  }
});

test('desktop: two panes, a taken name blocks Approve, Custom fields are sent, a stopped approval shows Retry', async () => {
  fake.setScenario('normal');
  fake.resetRequests();
  const b = await openApp({ base, hash: '#/requests', width: 1440 });
  try {
    await b.until(() => b.$('.req-detail') && b.$('.sidebar'), 'two panes');
    const nav = [...b.$$('.nav-item')].find((a) => a.textContent.includes('Requests'));
    assert.equal(nav.querySelector('.count-badge').textContent, '2');
    assert.equal(nav.getAttribute('aria-current'), 'page');
    assert.ok(b.$('.req-item.selected').textContent.includes('Jordan'), 'the newest waiting request is open');
    await b.until(() => b.$$('.req-check-row').length === 4 && b.button('Approve and create account')?.disabled === false, 'libraries and live');
    const user = b.$('.req-detail input.mono');
    b.type(user, 'marcus');
    await settle();
    await b.until(() => b.text().includes('Taken in Jellyfin'), 'taken');
    const approve = b.button('Approve and create account');
    assert.equal(approve.disabled, true);
    assert.equal(approve.getAttribute('title'), 'That username is taken');
    b.type(user, 'jordan');
    await settle();
    await b.until(() => b.text().includes('Available in Jellyfin'), 'available');
    // Kids too, and downloads: Custom
    const kids = b.$$('.req-check-row').find((l) => l.textContent.includes('Kids')).querySelector('input');
    kids.checked = true;
    kids.dispatchEvent(new b.window.Event('change', { bubbles: true }));
    const dl = b.$$('.req-toggle').find((l) => l.textContent.includes('Downloads')).querySelector('input');
    dl.checked = true;
    dl.dispatchEvent(new b.window.Event('change', { bubbles: true }));
    await b.until(() => b.text().includes('Custom: set each field below.'), 'custom');
    fake.failNextApprove({
      status: 502,
      body: {
        error: "Jellyfin isn't reachable. Stopped while setting the permissions. Retry picks up from there.",
        code: 'jellyfin-unreachable',
        job: { status: 'failed', outcome: null, username: 'jordan', userCreated: true, steps: [{ step: 'username-checked' }, { step: 'user-created' }], error: { code: 'jellyfin-unreachable', message: 'x', step: 'policy-set' }, jellyseerr: null, access: null, preset: 'custom' },
      },
    });
    b.click(b.button('Approve and create account'));
    await b.until(() => b.text().includes('Stopped part way'), 'stopped');
    assert.deepEqual(fake.requestPosts[0].body, { username: 'jordan', preset: 'custom', allLibraries: false, libraries: LIBS.map((l) => l.id), maxBitrate: 20_000_000, maxSessions: 2, downloads: true, canRequest: true });
    for (const t of ["Jellyfin isn't reachable. Stopped while setting the permissions. Retry picks up from there.", 'Username checked', 'Jellyfin user created', 'Retry approval']) assert.ok(b.text().includes(t), t);
    assert.ok(b.$('.err-panel[role="alert"]'));
    await b.until(() => b.$('.req-detail input.mono')?.disabled === true, 'the name is locked after a user was made');
    b.click(b.button('Retry approval'));
    await b.until(() => fake.requestPosts.length === 2, 'retried');
    assert.deepEqual(fake.requestPosts[1].body, {}, 'a retry keeps the first choices');
    assert.deepEqual(b.errors, []);
  } finally {
    await b.close();
  }
});

test('deny with a note: the limit is shown, the note is sent, the request becomes Denied', async () => {
  fake.setScenario('normal');
  fake.resetRequests();
  const b = await openApp({ base, hash: '#/requests/reqAAAAAAAAAAAAAAAAAA1', width: 390 });
  try {
    await b.until(() => b.button('Deny with a note')?.disabled === false, 'deny button');
    b.click(b.button('Deny with a note'));
    await b.until(() => b.text().includes('Note shown on their pickup link'), 'note field');
    const note = b.$$('.req-detail input').find((i) => i.id && i.id.startsWith('req-note'));
    b.type(note, 'x'.repeat(201));
    await b.until(() => b.text().includes('At most 200 characters (201 now).'), 'limit');
    assert.equal(b.button('Deny').disabled, true);
    b.type(note, '  Family only, sorry. ');
    await b.until(() => b.button('Deny').disabled === false, 'enabled');
    b.click(b.button('Deny'));
    await b.until(() => fake.requestPosts.length === 1, 'posted');
    assert.deepEqual(fake.requestPosts[0], { id: 'reqAAAAAAAAAAAAAAAAAA1', verb: 'deny', body: { note: 'Family only, sorry.' } });
    await b.until(() => b.text().includes('Denied. They see it on their pickup link.'), 'toast');
    assert.deepEqual(b.errors, []);
  } finally {
    await b.close();
  }
});

test('remote: reading works, approving and denying are locked with the reason', async () => {
  fake.setScenario('remote');
  fake.resetRequests();
  const b = await openApp({ base, hash: '#/requests/reqAAAAAAAAAAAAAAAAAA1', width: 390 });
  try {
    await b.until(() => b.button('Approve and create account') && b.text().includes('Live'), 'detail');
    for (const label of ['Approve and create account', 'Deny with a note']) {
      assert.equal(b.button(label).disabled, true, label);
      assert.equal(b.button(label).getAttribute('title'), 'Only available on the tailnet');
    }
    assert.ok(b.text().includes('Only available on the tailnet'));
    assert.deepEqual(b.errors, []);
  } finally {
    await b.close();
    fake.setScenario('normal');
  }
});

test('settings: the request site address and token are saved write-only', async () => {
  fake.setScenario('normal');
  const b = await openApp({ base, hash: '#/settings', width: 390 });
  try {
    await b.until(() => b.text().includes('Account requests') && b.text().includes('set · ends 9f3a'), 'card');
    const url = b.$('input[aria-label="Request site address"]');
    await b.until(() => url.value === 'https://site.example', 'saved address shown');
    assert.ok(b.text().includes('Friends sign in at https://watch.site.example/watch.'), 'the derived sign-in address is shown');
    assert.ok(b.text().includes('Changing the address clears the token'));
    b.type(url, 'https://www.other.example');
    await b.until(() => b.text().includes('Friends sign in at https://watch.other.example/watch.'), 'follows the field, without www.');
    assert.ok(!b.document.body.innerHTML.includes('site-admin'), 'the token itself is never on the page');
    assert.deepEqual(b.errors, []);
  } finally {
    await b.close();
  }
});

test('sign-in address: watch.<host>/watch, a leading www. dropped, https only', () => {
  assert.equal(watchUrlFor('https://site.example'), 'https://watch.site.example/watch');
  assert.equal(watchUrlFor('https://www.site.example/'), 'https://watch.site.example/watch');
  assert.equal(watchUrlFor('http://site.example'), null);
  assert.equal(watchUrlFor(''), null);
});

test('an unclear create with Jellyfin unreachable shows the "check Users first" warning on the request', async () => {
  fake.setScenario('normal');
  fake.resetRequests();
  const b = await openApp({ base, hash: '#/requests/reqAAAAAAAAAAAAAAAAAA1', width: 390 });
  try {
    await b.until(() => b.button('Approve and create account')?.disabled === false, 'ready');
    const message = 'Jellyfin was unreachable during creation; check Users for "jordan" before retrying.';
    fake.failNextApprove({
      status: 502,
      body: {
        error: message,
        code: 'jellyfin-uncertain',
        job: { status: 'failed', outcome: null, username: 'jordan', userCreated: false, steps: [{ step: 'username-checked' }], error: { code: 'jellyfin-uncertain', message, step: 'user-created' }, jellyseerr: null, access: null, preset: 'friend', uncertain: { at: new Date().toISOString(), message } },
      },
    });
    b.click(b.button('Approve and create account'));
    await b.until(() => b.$('.req-check[role="note"]')?.textContent.includes(message), 'warning');
    assert.ok(b.button('Retry approval'), 'Retry is offered');
    assert.deepEqual(b.errors, []);
  } finally {
    await b.close();
  }
});
