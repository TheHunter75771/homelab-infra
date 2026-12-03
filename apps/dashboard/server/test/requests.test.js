// Account requests (contract C1 sealing, C3 dashboard side): the poller and its push, the approve job and its
// resume after a failure at each step, presets and policy fields, deny, the HTTP API and its guards, and secrets.
// Fakes only (test/helpers/requests.js): no network, placeholder hosts.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DEFAULT_INTEGRATIONS } from '../src/catalog.js';
import { accessSummary, applyPolicy, generatePassword, OptionsError, PASSWORD_ALPHABET, POLICY_FIELDS, QUALITY, resolveOptions, USERNAME_RE } from '../src/requests/policy.js';
import { decodePublicKey, seal, SealError } from '../src/requests/seal.js';
import { cleanText, createRequests, normalizeSiteUrl, sanitizeRow, watchUrlFor } from '../src/requests/service.js';
import { createSettings } from '../src/settings.js';
import { KEYS, NOW } from './helpers/host.js';
import { captureLogger, stubWebpush, tempDir } from './helpers/push-fixtures.js';
import { browserKeys, fakeJellyfin, requestsFetch, SITE, TOKEN, unsealLikeBrowser } from './helpers/requests.js';
import { getJson, postJson, request, startDashboard, WRITE_HEADERS } from './helpers/server.js';

const LIBS = { movies: 'f00000000000000000000000000000a1', shows: 'f00000000000000000000000000000a2', kids: 'f00000000000000000000000000000a3' };
const mode = (p) => fs.statSync(p).mode & 0o777;

function setup(t, { integrations = {}, fx = requestsFetch() } = {}) {
  const dir = tempDir(t);
  const settings = createSettings({ stateDir: dir });
  settings.update({ integrations: { jellyfinApiKey: KEYS.jellyfin, jellyseerrApiKey: KEYS.jellyseerr, requestsUrl: SITE, requestsToken: TOKEN, ...integrations } });
  const pushes = [];
  const push = {
    async send(m) {
      pushes.push(m);
      return { sent: 1, total: 1 };
    },
  };
  const cap = captureLogger();
  let changes = 0;
  const make = () =>
    createRequests({
      cfg: { stateDir: dir, integrations: DEFAULT_INTEGRATIONS },
      settings,
      push,
      log: cap.log,
      clock: () => NOW,
      fetchImpl: fx.fetchImpl,
      timeoutMs: 300,
      resolveDelayMs: 5,
      onChange: () => {
        changes += 1;
      },
    });
  return { dir, settings, pushes, make, svc: make(), changes: () => changes, ...fx, ...cap };
}

const jordanUsers = (jf) => jf.users.filter((u) => u.Name.toLowerCase() === 'jordan');

// ---- sealing (C1) ---------------------------------------------------------------------------------------------

test('seal: the pickup page opens it with WebCrypto the way a browser does, bound to the request id', async () => {
  const keys = await browserKeys();
  const id = 'AAAAAAAAAAAAAAAAAAAAAA';
  const payload = { username: 'jordan', password: generatePassword(), server: 'https://watch.example.test/watch' };
  const sealed = await seal({ publicKey: keys.pubKey, id, payload });
  assert.deepEqual(Object.keys(sealed), ['v', 'epk', 'iv', 'ct']);
  assert.equal(sealed.v, 1);
  const epk = Buffer.from(sealed.epk, 'base64url');
  assert.equal(epk.length, 65);
  assert.equal(epk[0], 0x04, 'raw uncompressed ephemeral public key');
  assert.equal(Buffer.from(sealed.iv, 'base64url').length, 12);
  assert.equal(Buffer.from(sealed.ct, 'base64url').length, Buffer.byteLength(JSON.stringify(payload)) + 16, 'ciphertext + 16-byte tag');
  for (const v of [sealed.epk, sealed.iv, sealed.ct]) assert.match(v, /^[A-Za-z0-9_-]+$/, 'base64url without padding');
  const opened = await unsealLikeBrowser(sealed, { jwk: keys.jwk, id });
  assert.deepEqual(opened, payload);
  assert.deepEqual(Object.keys(opened), ['username', 'password', 'server']);
  // the additional data is the request id: another id (or another key) can't open it
  await assert.rejects(unsealLikeBrowser(sealed, { jwk: keys.jwk, id: 'BBBBBBBBBBBBBBBBBBBBBB' }));
  await assert.rejects(unsealLikeBrowser(sealed, { jwk: (await browserKeys()).jwk, id }));
  // a fresh ephemeral key and IV every time
  const again = await seal({ publicKey: keys.pubKey, id, payload });
  assert.notEqual(again.epk, sealed.epk);
  assert.notEqual(again.iv, sealed.iv);
});

test('seal: refuses anything but a raw 65-byte uncompressed P-256 point', async () => {
  const keys = await browserKeys();
  const raw = Buffer.from(keys.pubKey, 'base64url');
  const bad = ['', 'not base64!', Buffer.from(raw.subarray(0, 33)).toString('base64url'), Buffer.concat([Buffer.from([0x02]), raw.subarray(1)]).toString('base64url'), Buffer.alloc(65, 4).toString('base64url'), 42, null];
  for (const k of bad) await assert.rejects(seal({ publicKey: k, id: 'AAAAAAAAAAAAAAAAAAAAAA', payload: { username: 'a', password: 'b', server: 'c' } }), SealError, String(k));
  assert.equal(decodePublicKey(keys.pubKey).length, 65);
});

// ---- policy, presets, password, username ------------------------------------------------------------------

test('password: 20 characters from the unambiguous alphabet, grouped by 4 with dashes, never repeating', () => {
  for (const c of '0O1lIio') assert.ok(!PASSWORD_ALPHABET.includes(c), `alphabet has no "${c}"`);
  const seen = new Set();
  for (let i = 0; i < 300; i++) {
    const pw = generatePassword();
    assert.match(pw, /^[^-]{4}(-[^-]{4}){4}$/);
    assert.equal(pw.replace(/-/g, '').length, 20);
    for (const c of pw.replace(/-/g, '')) assert.ok(PASSWORD_ALPHABET.includes(c));
    seen.add(pw);
  }
  assert.equal(seen.size, 300);
});

test('username rule: ^[a-z0-9._-]{2,32}$ after trim + lowercase', () => {
  for (const ok of ['jo', 'jordan', 'a.b_c-d', '0123456789abcdefghijklmnopqrstuv']) assert.ok(USERNAME_RE.test(ok), ok);
  for (const bad of ['j', 'Jordan', 'jo dan', 'jö', 'x'.repeat(33), 'a/b', '<b>', '']) assert.ok(!USERNAME_RE.test(bad), bad);
});

const LIBRARIES = [
  { id: LIBS.movies, name: 'Movies' },
  { id: LIBS.shows, name: 'Shows' },
  { id: LIBS.kids, name: 'Kids' },
];

test('presets: Family and Friend are fixed by the server; Custom takes the fields as sent', () => {
  const family = resolveOptions({ preset: 'family', downloads: false, maxSessions: 1 }, LIBRARIES); // client fields ignored
  assert.deepEqual(family, { preset: 'family', allLibraries: true, libraryIds: [], libraryNames: [], maxBitrate: null, maxSessions: 4, downloads: true, canRequest: true });
  const friend = resolveOptions({ preset: 'friend' }, LIBRARIES);
  assert.deepEqual(friend, { preset: 'friend', allLibraries: false, libraryIds: [LIBS.movies, LIBS.shows], libraryNames: ['Movies', 'Shows'], maxBitrate: 20_000_000, maxSessions: 2, downloads: false, canRequest: true });
  assert.equal(resolveOptions({ preset: 'friend' }, [{ id: 'x1', name: 'TV Shows' }, { id: 'x2', name: 'Films' }, { id: 'x3', name: 'Home videos' }]).libraryIds.join(), 'x1,x2');
  assert.throws(() => resolveOptions({ preset: 'friend' }, [{ id: 'x3', name: 'Kids' }]), /no library named Movies or Shows/);
  const custom = resolveOptions({ preset: 'custom', libraries: [LIBS.kids], maxBitrate: QUALITY['720p'], maxSessions: 1, downloads: true, canRequest: false }, LIBRARIES);
  assert.deepEqual(custom, { preset: 'custom', allLibraries: false, libraryIds: [LIBS.kids], libraryNames: ['Kids'], maxBitrate: 8_000_000, maxSessions: 1, downloads: true, canRequest: false });
  assert.equal(resolveOptions({ preset: 'custom', allLibraries: true, maxBitrate: null, maxSessions: 3, downloads: false, canRequest: true }, LIBRARIES).allLibraries, true);
  const bad = [
    { preset: 'admin' },
    { preset: 'custom', libraries: [], maxSessions: 2, downloads: false, canRequest: false },
    { preset: 'custom', libraries: ['nope'], maxSessions: 2, downloads: false, canRequest: false },
    { preset: 'custom', libraries: [LIBS.kids], maxSessions: 0, downloads: false, canRequest: false },
    { preset: 'custom', libraries: [LIBS.kids], maxSessions: 11, downloads: false, canRequest: false },
    { preset: 'custom', libraries: [LIBS.kids], maxSessions: 2, maxBitrate: 5, downloads: false, canRequest: false },
    { preset: 'custom', libraries: [LIBS.kids], maxSessions: 2, downloads: 'yes', canRequest: false },
    { preset: 'custom', allLibraries: 'yes', maxSessions: 2, downloads: false, canRequest: false },
  ];
  for (const b of bad) assert.throws(() => resolveOptions(b, LIBRARIES), OptionsError, JSON.stringify(b));
});

test('policy: only the listed fields change; never admin, remote control of others or deletion, whatever Jellyfin had', () => {
  const current = { ...fakeJellyfin().defaultPolicy(), IsAdministrator: true, EnableRemoteControlOfOtherUsers: true, EnableContentDeletion: true, EnableContentDeletionFromFolders: ['x'], SomeFutureField: 7 };
  for (const preset of ['family', 'friend']) {
    const opts = resolveOptions({ preset }, LIBRARIES);
    const p = applyPolicy(current, opts);
    assert.equal(p.IsAdministrator, false);
    assert.equal(p.EnableRemoteControlOfOtherUsers, false);
    assert.equal(p.EnableContentDeletion, false);
    assert.deepEqual(p.EnableContentDeletionFromFolders, []);
    for (const k of Object.keys(current)) if (!POLICY_FIELDS.includes(k)) assert.deepEqual(p[k], current[k], `${k} kept`);
    if (preset === 'family') {
      assert.deepEqual([p.EnableAllFolders, p.EnabledFolders, p.RemoteClientBitrateLimit, p.MaxActiveSessions, p.EnableContentDownloading], [true, [], 0, 4, true]);
    } else {
      assert.deepEqual([p.EnableAllFolders, p.EnabledFolders, p.RemoteClientBitrateLimit, p.MaxActiveSessions, p.EnableContentDownloading], [false, [LIBS.movies, LIBS.shows], 20_000_000, 2, false]);
    }
  }
  assert.throws(() => applyPolicy(null, resolveOptions({ preset: 'family' }, LIBRARIES)), OptionsError);
});

test('access line: libraries, quality cap, screens, downloads, requests', () => {
  assert.equal(accessSummary(resolveOptions({ preset: 'friend' }, LIBRARIES), { requestsOk: true }), 'Movies and Shows · up to 1080p · up to 2 screens · can request titles');
  assert.equal(accessSummary(resolveOptions({ preset: 'friend' }, LIBRARIES)), 'Movies and Shows · up to 1080p · up to 2 screens');
  assert.equal(accessSummary(resolveOptions({ preset: 'family' }, LIBRARIES), { requestsOk: true }), 'All libraries · up to 4 screens · downloads allowed · can request titles');
  const three = resolveOptions({ preset: 'custom', libraries: [LIBS.movies, LIBS.shows, LIBS.kids], maxBitrate: QUALITY['720p'], maxSessions: 1, downloads: false, canRequest: false }, LIBRARIES);
  assert.equal(accessSummary(three), 'Movies, Shows and Kids · up to 720p · up to 1 screen');
});

test('untrusted rows: checked, capped, control and bidi characters stripped; unusable rows dropped', async () => {
  const keys = await browserKeys();
  const row = sanitizeRow({
    id: 'AAAAAAAAAAAAAAAAAAAAAA',
    name: '  Jor\u202edan\u0000<script>' + 'x'.repeat(100),
    username: ' Jordan ',
    contact: 'call\nme',
    createdAt: '2026-11-30T10:00:00Z',
    pubKey: keys.pubKey,
    state: 'pending',
    extra: 'ignored',
  });
  assert.equal(row.name.length, 60);
  assert.ok(!/[\u0000-\u001f\u202e]/.test(row.name));
  assert.equal(row.username, 'jordan');
  assert.equal(row.contact, 'call me');
  assert.equal(row.extra, undefined);
  assert.equal(sanitizeRow({ ...row, username: 'not valid!' }).username, null);
  assert.equal(sanitizeRow({ ...row, pubKey: 'garbage' }).pubKey, null);
  assert.equal(sanitizeRow({ ...row, name: '' }).name, 'Someone');
  for (const bad of [null, {}, { ...row, id: '../../etc/passwd' }, { ...row, id: 'short' }, { ...row, state: 'hacked' }]) assert.equal(sanitizeRow(bad), null);
  assert.equal(cleanText('a\u2028b\u200bc', 10), 'a b c');
});

test('site address: https origin only; the watch address is derived from it', () => {
  assert.equal(normalizeSiteUrl('https://site.example.test/'), 'https://site.example.test');
  assert.equal(normalizeSiteUrl(''), '');
  for (const bad of ['http://site.example.test', 'https://u:p@site.example.test', 'https://site.example.test/path', 'https://site.example.test/?q=1', 'ftp://x', 'nope', 7]) assert.throws(() => normalizeSiteUrl(bad), String(bad));
  assert.equal(watchUrlFor('https://site.example.test'), 'https://watch.site.example.test/watch');
});

// ---- the poller ---------------------------------------------------------------------------------------------

test('poller: a new pending request pushes exactly once, also across a restart; answered ones never push', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add({ name: 'Jordan' });
  await s.site.add({ name: 'Old friend', state: 'denied' });
  await s.svc.poll();
  assert.deepEqual(s.pushes, [{ title: 'New account request', body: 'Jordan wants a streaming account.', tag: `account-request-${row.id}`, url: '/#requests' }]);
  assert.deepEqual(s.site.calls.map((c) => [c.method, c.path, c.auth]), [['GET', '/api/admin/requests', `Bearer ${TOKEN}`]]);
  await s.svc.poll();
  assert.equal(s.pushes.length, 1, 'second poll: no push');
  const restarted = s.make(); // a new process on the same state dir
  await restarted.poll();
  assert.equal(s.pushes.length, 1, 'after a restart: no push');
  await s.site.add({ name: 'Aunt Dee', username: null });
  await restarted.poll();
  assert.equal(s.pushes.length, 2);
  assert.equal(s.pushes[1].body, 'Aunt Dee wants a streaming account.');
  assert.deepEqual(restarted.summary(), { enabled: true, state: 'ok', message: null, since: null, pending: 2, answered: 1, lock: null });
  // the local store: dir 0700, files 0600
  assert.equal(mode(path.join(s.dir, 'requests')), 0o700);
  assert.equal(mode(path.join(s.dir, 'requests/jobs')), 0o700);
  assert.equal(mode(path.join(s.dir, 'requests/state.json')), 0o600);
  const list = restarted.list();
  assert.deepEqual(list.requests.map((r) => [r.name, r.state]), [['Aunt Dee', 'pending'], ['Jordan', 'pending'], ['Old friend', 'denied']]);
  assert.ok(!JSON.stringify(list).includes('pubKey'), 'the pickup key stays on the server');
});

test('poller: site down -> error state with backoff, never a crash; it recovers; a bad token is "unauthorized"', async (t) => {
  const s = setup(t);
  await s.site.add();
  s.site.down = true;
  await s.svc.poll();
  let st = s.svc.status();
  assert.equal(st.state, 'error');
  assert.equal(st.message, "The request site isn't reachable.");
  assert.equal(st.failures, 1);
  assert.equal(st.nextDelayMs, 120_000);
  await s.svc.poll();
  await s.svc.poll();
  assert.equal(s.svc.status().nextDelayMs, 480_000, 'backs off');
  for (let i = 0; i < 10; i++) await s.svc.poll();
  assert.equal(s.svc.status().nextDelayMs, 15 * 60_000, 'capped at 15 min');
  assert.equal(s.pushes.length, 0);
  s.site.down = false;
  s.site.hang = true;
  await s.svc.poll();
  assert.match(s.svc.status().message, /didn't answer within 1 s/);
  s.site.hang = false;
  await s.svc.poll();
  st = s.svc.status();
  assert.equal(st.state, 'ok');
  assert.equal(st.nextDelayMs, 60_000, 'back to every 60 s');
  assert.equal(s.pushes.length, 1);
  s.settings.update({ integrations: { requestsToken: 'wrong-token-1234' } });
  s.svc.settingsChanged();
  await s.svc.poll();
  assert.equal(s.svc.status().state, 'unauthorized');
  assert.equal(s.svc.summary().message, 'The request site refused the token. Check it in Settings.');
  s.site.status = 500;
  s.settings.update({ integrations: { requestsToken: TOKEN } });
  s.svc.settingsChanged();
  await s.svc.poll();
  assert.equal(s.svc.summary().message, 'The request site answered HTTP 500.');
  assert.equal(s.svc.list().requests.length, 1, 'the last good copy is kept while the site fails');
  assert.ok(s.changes() > 0, 'the summary hears about state changes');
});

test('poller: off without an address or token (no call made); malformed site answers are an error', async (t) => {
  const s = setup(t, { integrations: { requestsToken: null } });
  await s.svc.poll();
  assert.equal(s.svc.summary().state, 'off');
  assert.equal(s.svc.summary().message, 'Add the request site token in Settings.');
  assert.equal(s.site.calls.length, 0);
  const t2 = setup(t, {
    fx: requestsFetch(),
  });
  t2.site.handle = async () => new Response('not json', { status: 200 });
  await t2.svc.poll();
  assert.equal(t2.svc.summary().state, 'error');
  t2.site.handle = async () => new Response(JSON.stringify({ nope: 1 }), { status: 200 });
  await t2.svc.poll();
  assert.equal(t2.svc.summary().message, 'The request site sent an unexpected answer.');
});

// ---- approve ------------------------------------------------------------------------------------------------

async function approved(s, keys, id, preset = 'friend') {
  const row = s.site.find(id);
  assert.equal(row.state, 'approved');
  const ticket = await unsealLikeBrowser(row.sealed, { jwk: keys.jwk, id });
  const users = jordanUsers(s.jellyfin);
  assert.equal(users.length, 1, 'exactly one Jellyfin user');
  assert.equal(s.jellyfin.created.length, 1, 'POST /Users/New made one user');
  const user = users[0];
  assert.equal(ticket.username, 'jordan');
  assert.equal(ticket.password, s.jellyfin.passwords[user.Id], 'the sealed password is the account password');
  assert.match(ticket.password, /^[^-]{4}(-[^-]{4}){4}$/);
  assert.equal(ticket.server, 'https://watch.requests.example.test/watch');
  const p = s.jellyfin.policies[user.Id];
  assert.equal(p.IsAdministrator, false);
  assert.equal(p.EnableRemoteControlOfOtherUsers, false);
  assert.equal(p.EnableContentDeletion, false);
  assert.equal(p.AuthenticationProviderId, s.jellyfin.defaultPolicy().AuthenticationProviderId, 'the rest of the policy is kept');
  if (preset === 'friend') assert.deepEqual([p.EnableAllFolders, p.EnabledFolders, p.RemoteClientBitrateLimit, p.MaxActiveSessions, p.EnableContentDownloading], [false, [LIBS.movies, LIBS.shows], 20_000_000, 2, false]);
  assert.equal(s.svc.store.hasPassword(id), false, 'the password file is gone after the approve POST');
  return { row, ticket, user };
}

test('approve: happy path (Friend) creates one user, sets the policy, imports into Jellyseerr, seals and posts', async (t) => {
  const s = setup(t);
  const { row, keys } = await s.site.add();
  await s.svc.poll();
  const res = await s.svc.approve(row.id, { username: ' Jordan ', preset: 'friend' });
  assert.equal(res.ok, true);
  assert.equal(res.request.state, 'approved');
  assert.equal(res.request.canAnswer, false);
  assert.deepEqual(res.request.job.steps.map((x) => x.step), ['username-checked', 'user-created', 'policy-set', 'jellyseerr-imported', 'sealed', 'posted']);
  assert.equal(res.request.job.status, 'done');
  const { user } = await approved(s, keys, row.id);
  assert.deepEqual(s.jellyseerr.imported, [user.Id]);
  assert.equal(s.site.find(row.id).access, 'Movies and Shows · up to 1080p · up to 2 screens · can request titles');
  assert.ok(!JSON.stringify(res).includes(s.jellyfin.passwords[user.Id]), 'the password is never in the response');
  const job = JSON.parse(fs.readFileSync(path.join(s.dir, 'requests/jobs', `${row.id}.json`), 'utf8'));
  assert.equal(mode(path.join(s.dir, 'requests/jobs', `${row.id}.json`)), 0o600);
  assert.ok(!JSON.stringify(job).includes(s.jellyfin.passwords[user.Id]), 'the step log never holds the password');
  assert.equal(job.sealed, undefined, 'the ciphertext is dropped once posted');
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'answered' });
  await assert.rejects(s.svc.deny(row.id, {}), { status: 409, code: 'answered' });
});

test('approve: Family and Custom presets; no Jellyseerr when "can request" is off', async (t) => {
  const s = setup(t);
  const a = await s.site.add({ username: 'jordan' });
  const b = await s.site.add({ name: 'Kid', username: 'kiddo' });
  await s.svc.poll();
  await s.svc.approve(a.row.id, { username: 'jordan', preset: 'family' });
  const fam = s.jellyfin.policies[jordanUsers(s.jellyfin)[0].Id];
  assert.deepEqual([fam.EnableAllFolders, fam.EnabledFolders, fam.RemoteClientBitrateLimit, fam.MaxActiveSessions, fam.EnableContentDownloading, fam.IsAdministrator], [true, [], 0, 4, true, false]);
  assert.equal(s.site.find(a.row.id).access, 'All libraries · up to 4 screens · downloads allowed · can request titles');
  await s.svc.approve(b.row.id, { username: 'kiddo', preset: 'custom', libraries: [LIBS.kids], maxBitrate: QUALITY['720p'], maxSessions: 1, downloads: false, canRequest: false });
  const kid = s.jellyfin.users.find((u) => u.Name === 'kiddo');
  const pol = s.jellyfin.policies[kid.Id];
  assert.deepEqual([pol.EnableAllFolders, pol.EnabledFolders, pol.RemoteClientBitrateLimit, pol.MaxActiveSessions, pol.EnableContentDownloading, pol.EnableRemoteControlOfOtherUsers], [false, [LIBS.kids], 8_000_000, 1, false, false]);
  assert.equal(s.jellyseerr.imported.length, 1, 'only the Family user was imported');
  assert.equal(s.site.find(b.row.id).access, 'Kids · up to 720p · up to 1 screen');
});

test('approve: username must match the rule and be free in Jellyfin (case-insensitive); live check', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add();
  await s.svc.poll();
  await assert.rejects(s.svc.approve(row.id, { username: 'J', preset: 'friend' }), { status: 400, code: 'username-invalid' });
  await assert.rejects(s.svc.approve(row.id, { username: 'ADMIN', preset: 'friend' }), { status: 409, code: 'username-taken', message: 'The username "admin" is already taken in Jellyfin. Pick another one.' });
  assert.equal(s.jellyfin.created.length, 0);
  assert.deepEqual(await s.svc.checkUsername('Admin'), { username: 'admin', valid: true, available: false, message: 'Taken in Jellyfin' });
  assert.deepEqual(await s.svc.checkUsername(' Jordan'), { username: 'jordan', valid: true, available: true, message: 'Available in Jellyfin' });
  assert.equal((await s.svc.checkUsername('no spaces')).valid, false);
  s.jellyfin.down = true;
  await new Promise((r) => setTimeout(r, 1)); // the 5 s users cache is per clock; NOW is fixed, so force a miss:
  const s2 = setup(t);
  s2.jellyfin.down = true;
  const r = await s2.svc.checkUsername('jordan');
  assert.equal(r.available, null);
  assert.equal(r.message, "Can't check: Jellyfin isn't reachable.");
  s.jellyfin.down = false;
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'nope' }), { status: 400, code: 'invalid' });
  await assert.rejects(s.svc.approve('../../etc', { username: 'jordan', preset: 'friend' }), { status: 404 });
  await assert.rejects(s.svc.approve('ZZZZZZZZZZZZZZZZZZZZZZ', { username: 'jordan', preset: 'friend' }), { status: 404 });
});

test('approve: refused without the Jellyfin key, while answering another, with no usable pickup key', async (t) => {
  const s = setup(t, { integrations: { jellyfinApiKey: null } });
  const { row } = await s.site.add();
  await s.svc.poll();
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'jellyfin-key' });
  const s2 = setup(t);
  const bad = await s2.site.add();
  s2.site.find(bad.row.id).pubKey = 'broken';
  await s2.svc.poll();
  await assert.rejects(s2.svc.approve(bad.row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'bad-key' });
  const two = await s2.site.add({ username: 'sam' });
  await s2.svc.poll();
  s2.jellyfin.fail.libraries = 'timeout';
  const first = s2.svc.approve(two.row.id, { username: 'sam', preset: 'friend' });
  await assert.rejects(s2.svc.approve(two.row.id, { username: 'sam', preset: 'friend' }), { status: 409, code: 'busy', message: 'Already working on this request.' });
  await assert.rejects(s2.svc.deny(bad.row.id, {}), { status: 409, code: 'busy' });
  await assert.rejects(first, { status: 502 });
});

// A failure at each step, then a retry: it resumes, and Jellyfin ends with exactly one user.
const RESUME = [
  ['username check (GET /Users)', (s) => (s.jellyfin.fail.users = 'network'), 'jellyfin-unreachable', null],
  ['create, nothing made (timeout)', (s) => (s.jellyfin.fail.create = 'timeout'), 'jellyfin-unreachable', 'user-created'],
  ['create refused (HTTP 500)', (s) => (s.jellyfin.fail.create = 500), 'jellyfin-error', 'user-created'],
  ['read the new user', (s) => (s.jellyfin.fail.user = 'network'), 'jellyfin-unreachable', 'policy-set'],
  ['set the policy', (s) => (s.jellyfin.fail.policy = 503), 'jellyfin-error', 'policy-set'],
  ['post to the site (network)', (s) => (s.site.approveFail = 'network'), 'worker-unreachable', 'posted'],
  ['post to the site (HTTP 502)', (s) => (s.site.approveFail = 502), 'worker-error', 'posted'],
  ['post went through, answer lost', (s) => (s.site.approveFail = 'lost'), 'worker-unreachable', 'posted'],
];
for (const [name, breakIt, code, step] of RESUME) {
  test(`approve resumes after a failure: ${name}`, async (t) => {
    const s = setup(t);
    const { row, keys } = await s.site.add();
    await s.svc.poll();
    breakIt(s);
    const err = await s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }).then(
      () => assert.fail('should fail'),
      (e) => e,
    );
    assert.equal(err.code, code, err.message);
    assert.equal(err.status, 502);
    if (step) {
      assert.equal(err.job.status, 'failed');
      assert.equal(err.job.error.step, step);
      assert.match(err.message, /Retry picks up from there\.$/);
      assert.equal(s.svc.store.hasPassword(row.id), true, 'the password waits on disk (0600) for the retry');
      assert.equal(mode(path.join(s.dir, 'requests/jobs', `${row.id}.password`)), 0o600);
    }
    assert.ok(jordanUsers(s.jellyfin).length <= 1);
    // the retry, from a fresh process too (the step log and the last list are on disk)
    const again = s.make();
    s.svc = again;
    const res = await again.approve(row.id, { username: 'jordan', preset: 'friend' });
    assert.equal(res.request.state, 'approved');
    await approved(s, keys, row.id);
  });
}

test('approve: Jellyseerr failing is reported, never rolls back the Jellyfin user, and the friend still gets in', async (t) => {
  const s = setup(t);
  const { row, keys } = await s.site.add();
  await s.svc.poll();
  s.jellyseerr.fail = 500;
  const res = await s.svc.approve(row.id, { username: 'jordan', preset: 'friend' });
  assert.equal(res.request.job.jellyseerr.ok, false);
  assert.match(res.request.job.jellyseerr.error, /^Jellyseerr answered HTTP 500\. The Jellyfin account works; import the user in Jellyseerr by hand/);
  assert.ok(res.request.job.steps.some((x) => x.step === 'jellyseerr-failed'));
  await approved(s, keys, row.id);
  assert.equal(s.site.find(row.id).access, 'Movies and Shows · up to 1080p · up to 2 screens', 'no "can request titles"');
  // no Jellyseerr key at all: the same, with that reason
  const s2 = setup(t, { integrations: { jellyseerrApiKey: null } });
  const r2 = await s2.site.add();
  await s2.svc.poll();
  const res2 = await s2.svc.approve(r2.row.id, { username: 'jordan', preset: 'friend' });
  assert.match(res2.request.job.jellyseerr.error, /^No Jellyseerr API key in Settings/);
});

test('approve: after a user was made, a retry keeps its username; the poll finishes a POST whose answer was lost', async (t) => {
  const s = setup(t);
  const { row, keys } = await s.site.add();
  await s.svc.poll();
  s.jellyfin.fail.policy = 500;
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { code: 'jellyfin-error' });
  await assert.rejects(s.svc.approve(row.id, { username: 'other', preset: 'family' }), { status: 409, code: 'username-locked' });
  s.site.approveFail = 'lost';
  await assert.rejects(s.svc.approve(row.id, {}), { code: 'worker-unreachable' }, 'an empty body retries with the kept choices');
  assert.equal(s.svc.store.hasPassword(row.id), true);
  await s.svc.poll(); // the site says approved: the job is done and the password file goes
  assert.equal(s.svc.store.hasPassword(row.id), false);
  assert.equal(s.svc.list().requests[0].job.status, 'done');
  await approved(s, keys, row.id);
});

test('approve: refused when the request was answered elsewhere', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add();
  await s.svc.poll();
  s.site.find(row.id).state = 'denied';
  await s.svc.poll();
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'answered' });
  const s2 = setup(t);
  const r2 = await s2.site.add();
  await s2.svc.poll();
  s2.site.find(r2.row.id).state = 'denied'; // denied on the site between our poll and our POST
  await assert.rejects(s2.svc.approve(r2.row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'answered', message: /already answered \(denied\)\. The Jellyfin user "jordan" was made/ });
});

// ---- deny ---------------------------------------------------------------------------------------------------

test('deny: with an optional note (at most 200 characters); then the request is answered', async (t) => {
  const s = setup(t);
  const a = await s.site.add();
  const b = await s.site.add({ name: 'Spam', username: 'spam' });
  await s.svc.poll();
  await assert.rejects(s.svc.deny(a.row.id, { note: 'x'.repeat(201) }), { status: 400 });
  await assert.rejects(s.svc.deny(a.row.id, { note: 7 }), { status: 400 });
  const res = await s.svc.deny(a.row.id, { note: '  Sorry, the server is family only.\n' });
  assert.equal(res.request.state, 'denied');
  assert.equal(res.warning, null);
  assert.equal(s.site.find(a.row.id).note, 'Sorry, the server is family only.');
  await s.svc.deny(b.row.id, {});
  assert.equal(s.site.find(b.row.id).note, null, 'no note sent when empty');
  assert.deepEqual(s.site.calls.filter((c) => c.method === 'POST').map((c) => c.body), [{ note: 'Sorry, the server is family only.' }, {}]);
  await assert.rejects(s.svc.deny(a.row.id, {}), { status: 409, code: 'answered' });
  await assert.rejects(s.svc.approve(a.row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'answered' });
  const c = await s.site.add({ username: 'late' });
  await s.svc.poll();
  s.site.find(c.row.id).state = 'approved';
  await assert.rejects(s.svc.deny(c.row.id, {}), { status: 409, code: 'answered' }, 'the site says 409');
  assert.equal(s.jellyfin.created.length, 0);
});

test('deny after a stopped approval warns that the Jellyfin user exists, and drops its password', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add();
  await s.svc.poll();
  s.jellyfin.fail.policy = 500;
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }));
  const res = await s.svc.deny(row.id, { note: 'Changed my mind' });
  assert.match(res.warning, /The Jellyfin user "jordan" from an earlier try still exists/);
  assert.equal(s.svc.store.hasPassword(row.id), false);
});

// ---- HTTP API, guards, summary, secrets ---------------------------------------------------------------------

async function dashboardWithRequests(t, opts = {}) {
  const fx = requestsFetch();
  const webpush = stubWebpush();
  const d = await startDashboard(t, 'normal', { fetch: fx.fetchImpl, webpush, ...opts });
  if (opts.access) {
    // a remote client may not set the request site (review 1): set it the way the tailnet would
    d.dash.settings.update({ integrations: { requestsUrl: SITE, requestsToken: TOKEN } });
    return { d, ...fx, webpush };
  }
  const put = await request(d.base, 'PUT', '/api/settings', { body: { integrations: { requestsUrl: `${SITE}/`, requestsToken: TOKEN } } });
  assert.equal(put.status, 200, put.text);
  assert.deepEqual(put.json.integrations.requests, { configured: true, last4: TOKEN.slice(-4), url: SITE });
  return { d, ...fx, webpush };
}

test('HTTP: list, libraries, username check; approve and deny under the write guards; summary counts', async (t) => {
  const { d, site, webpush } = await dashboardWithRequests(t);
  const a = await site.add({ name: 'Jordan', contact: '<img src=x onerror=alert(1)>' });
  const b = await site.add({ name: 'Spam', username: 'spam' });
  await d.dash.requests.poll();
  const requestPushes = webpush.calls.map((c) => JSON.parse(c.payload)).filter((p) => p.title === 'New account request');
  assert.equal(requestPushes.length, 2 * 3, 'two requests, three devices');
  assert.equal(requestPushes[0].url, '/#requests');
  const list = await getJson(d.base, '/api/requests');
  assert.equal(list.status, 200);
  assert.equal(list.json.state, 'ok');
  assert.equal(list.json.requests.length, 2);
  assert.equal(list.json.requests.find((r) => r.id === a.row.id).contact, '<img src=x onerror=alert(1)>', 'text as text: the web renders it with textContent');
  const libs = await getJson(d.base, '/api/requests/libraries');
  assert.deepEqual(libs.json.libraries.map((l) => l.name), ['Movies', 'Shows', 'Kids']);
  assert.equal((await getJson(d.base, '/api/requests/username?name=Admin')).json.available, false);
  assert.equal((await getJson(d.base, '/api/requests/username?name=jordan')).json.available, true);
  const sum = await getJson(d.base, '/api/summary');
  assert.deepEqual(sum.json.requests, { enabled: true, state: 'ok', message: null, since: null, pending: 2, answered: 0, lock: null });
  assert.ok(!sum.text.includes('Jordan'), 'names stay out of the summary');

  // guards: X-Homelab, Sec-Fetch-Site, Content-Type
  const noHeader = await request(d.base, 'POST', `/api/requests/${a.row.id}/approve`, { body: { username: 'jordan', preset: 'friend' }, headers: { 'Content-Type': 'application/json' } });
  assert.equal(noHeader.status, 403);
  const cross = await request(d.base, 'POST', `/api/requests/${a.row.id}/deny`, { body: {}, headers: { ...WRITE_HEADERS, 'Sec-Fetch-Site': 'cross-site' } });
  assert.equal(cross.status, 403);
  assert.equal((await getJson(d.base, '/api/requests', { 'Sec-Fetch-Site': 'cross-site' })).status, 403);
  assert.equal((await request(d.base, 'POST', `/api/requests/${a.row.id}/approve`, { body: 'x'.repeat(9000) })).status, 413);
  assert.equal(site.calls.filter((c) => c.method === 'POST').length, 0, 'nothing reached the site');

  const ok = await postJson(d.base, `/api/requests/${a.row.id}/approve`, { username: 'jordan', preset: 'friend' });
  assert.equal(ok.status, 200, ok.text);
  assert.equal(ok.json.request.state, 'approved');
  const again = await postJson(d.base, `/api/requests/${a.row.id}/approve`, { username: 'jordan', preset: 'friend' });
  assert.deepEqual([again.status, again.json.code, again.json.error], [409, 'answered', 'This request was already approved.']);
  const taken = await postJson(d.base, `/api/requests/${b.row.id}/approve`, { username: 'jordan', preset: 'friend' });
  assert.deepEqual([taken.status, taken.json.code], [409, 'username-taken']);
  const denied = await postJson(d.base, `/api/requests/${b.row.id}/deny`, { note: 'No thanks' });
  assert.equal(denied.status, 200);
  assert.equal((await postJson(d.base, '/api/requests/nope/approve', {})).status, 404);
  await d.dash.summary.refreshCore();
  assert.deepEqual((await getJson(d.base, '/api/summary')).json.requests.pending, 0);
});

test('HTTP: approve and deny are tailnet-only (403 for remote); the summary shows the lock', async (t) => {
  const { d, site } = await dashboardWithRequests(t, { access: { decide: async () => 'remote' } });
  const { row } = await site.add();
  await d.dash.requests.poll();
  for (const verb of ['approve', 'deny']) {
    const r = await postJson(d.base, `/api/requests/${row.id}/${verb}`, { username: 'jordan', preset: 'friend' });
    assert.deepEqual([r.status, r.json.error], [403, 'Only available on the tailnet'], verb);
  }
  assert.equal((await getJson(d.base, '/api/requests')).status, 200, 'reading is allowed');
  assert.equal((await getJson(d.base, '/api/summary')).json.requests.lock, 'Only available on the tailnet');
  assert.equal(site.find(row.id).state, 'pending');
});

test('HTTP: Jellyfin and site errors come back clear, with where the approval stopped', async (t) => {
  const { d, site, jellyfin } = await dashboardWithRequests(t);
  const { row } = await site.add();
  await d.dash.requests.poll();
  jellyfin.fail.policy = 'network';
  const r = await postJson(d.base, `/api/requests/${row.id}/approve`, { username: 'jordan', preset: 'friend' });
  assert.equal(r.status, 502);
  assert.equal(r.json.code, 'jellyfin-unreachable');
  assert.equal(r.json.error, "Jellyfin isn't reachable. Stopped while setting the permissions. Retry picks up from there.");
  assert.deepEqual(r.json.job.steps.map((x) => x.step), ['username-checked', 'user-created']);
  site.approveFail = 'network';
  const r2 = await postJson(d.base, `/api/requests/${row.id}/approve`, {});
  assert.equal(r2.json.code, 'worker-unreachable');
  assert.equal(r2.json.error, "The request site isn't reachable. Stopped while sending the answer to the request site. Retry picks up from there.");
  site.approveFail = null;
  const r3 = await postJson(d.base, `/api/requests/${row.id}/approve`, {});
  assert.equal(r3.status, 200);
  assert.equal(jellyfin.created.length, 1);
});

test('secrets: the token, the API keys and the new password never reach a response or a log line', async (t) => {
  const { d, site, jellyfin } = await dashboardWithRequests(t);
  const { row } = await site.add();
  const bodies = [];
  const keep = (r) => {
    bodies.push(r.text);
    return r;
  };
  await d.dash.requests.poll();
  jellyfin.fail.policy = 500;
  keep(await postJson(d.base, `/api/requests/${row.id}/approve`, { username: 'jordan', preset: 'friend' }));
  const password = d.dash.requests.store.readPassword(row.id);
  assert.ok(password);
  keep(await getJson(d.base, '/api/requests'));
  keep(await postJson(d.base, `/api/requests/${row.id}/approve`, {}));
  keep(await getJson(d.base, '/api/requests'));
  keep(await getJson(d.base, '/api/summary'));
  keep(await getJson(d.base, '/api/settings'));
  site.down = true;
  await d.dash.requests.poll();
  d.log.info('a line that quotes the token', { note: `bearer ${TOKEN}`, text: `the token is ${TOKEN}` });
  const all = `${bodies.join('\n')}\n${d.text()}`;
  for (const secret of [TOKEN, password, KEYS.jellyfin, KEYS.jellyseerr]) assert.ok(!all.includes(secret), `leaked: ${secret.slice(0, 6)}…`);
  assert.ok(d.text().includes('requests: approved'), 'the log does record the approval');
  assert.ok(!d.text().includes('Jordan'), 'names and contacts are not logged either');
});

// ---- the Worker's wire format as built (Lead note, 2026-11-30) ----------------------------------------------

test('wire: pickedUp is the pickup time or null; a 409 body names the current state; access has no < or >', async (t) => {
  const keys = await browserKeys();
  const base = { id: 'AAAAAAAAAAAAAAAAAAAAAA', name: 'J', username: 'jordan', createdAt: '2026-11-30T12:00:00Z', pubKey: keys.pubKey, state: 'approved', answeredAt: '2026-11-30T12:05:00Z' };
  assert.deepEqual([sanitizeRow({ ...base, pickedUp: '2026-11-30T13:00:00Z' }).pickedUp, sanitizeRow({ ...base, pickedUp: '2026-11-30T13:00:00Z' }).pickedUpAt], [true, '2026-11-30T13:00:00.000Z']);
  assert.deepEqual([sanitizeRow({ ...base, pickedUp: null }).pickedUp, sanitizeRow({ ...base, pickedUp: null }).pickedUpAt], [false, null]);

  // approved by an earlier POST whose answer was lost: the 409 body says "approved", no second list call
  const s = setup(t);
  const { row, keys: k } = await s.site.add();
  await s.svc.poll();
  s.site.approveFail = 'lost';
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }));
  const listsBefore = s.site.calls.filter((c) => c.method === 'GET').length;
  await s.svc.approve(row.id, {});
  assert.equal(s.site.calls.filter((c) => c.method === 'GET').length, listsBefore, 'the 409 body was enough');
  await approved(s, k, row.id);

  // a library name with angle brackets never puts them into `access` (the Worker refuses < and >)
  const s2 = setup(t);
  s2.jellyfin.libraries.push({ Name: '<Home> videos', ItemId: 'f00000000000000000000000000000a4', CollectionType: 'homevideos' });
  const r2 = await s2.site.add();
  await s2.svc.poll();
  await s2.svc.approve(r2.row.id, { username: 'jordan', preset: 'custom', libraries: ['f00000000000000000000000000000a4'], maxBitrate: null, maxSessions: 2, downloads: false, canRequest: false });
  assert.equal(s2.site.find(r2.row.id).access, 'Home videos · up to 2 screens');
});

test('wire: a retried deny whose first answer was lost (409 state "denied") counts as success', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add();
  await s.svc.poll();
  s.site.denyFail = 'lost';
  await assert.rejects(s.svc.deny(row.id, { note: 'No' }), { status: 502, code: 'worker-unreachable' });
  const res = await s.svc.deny(row.id, { note: 'No' });
  assert.equal(res.request.state, 'denied');
  const s2 = setup(t);
  const r2 = await s2.site.add();
  await s2.svc.poll();
  s2.site.find(r2.row.id).state = 'approved';
  await assert.rejects(s2.svc.deny(r2.row.id, {}), { status: 409, code: 'answered', message: 'The request site says this request was already answered (approved).' });
});

// ---- review fixes (2026-11-30) ------------------------------------------------------------------------------

test('review 1: only the tailnet may change the request site; a new address clears the token', async (t) => {
  const { d } = await dashboardWithRequests(t);
  const s = await getJson(d.base, '/api/settings');
  assert.equal(s.json.integrations.requests.configured, true);
  // same address (normalised) keeps the token
  let r = await request(d.base, 'PUT', '/api/settings', { body: { integrations: { requestsUrl: SITE } } });
  assert.equal(r.json.integrations.requests.configured, true);
  r = await request(d.base, 'PUT', '/api/settings', { body: { integrations: { requestsUrl: 'https://other.example.test' } } });
  assert.deepEqual(r.json.integrations.requests, { configured: false, last4: null, url: 'https://other.example.test' }, 'the token must be entered again');
  assert.equal(d.dash.requests.summary().state, 'off');
  r = await request(d.base, 'PUT', '/api/settings', { body: { integrations: { requestsUrl: SITE, requestsToken: TOKEN } } });
  assert.equal(r.json.integrations.requests.configured, true, 'address and token together is the re-entry');
  const remote = await startDashboard(t, 'normal', { fetch: requestsFetch().fetchImpl, access: { decide: async () => 'remote' } });
  for (const integrations of [{ requestsUrl: 'https://evil.example.test' }, { requestsToken: 'abcdefghijkl' }, { requestsUrl: null }]) {
    const x = await request(remote.base, 'PUT', '/api/settings', { body: { integrations } });
    assert.deepEqual([x.status, x.json.error], [403, 'Only available on the tailnet'], JSON.stringify(integrations));
  }
  assert.equal((await request(remote.base, 'PUT', '/api/settings', { body: { thresholds: { diskWarnPct: 80 } } })).status, 200, 'other settings still work remotely');
  // the settings module on its own: the token is dropped on an address change, kept otherwise
  const dir = tempDir(t);
  const st = createSettings({ stateDir: dir });
  st.update({ integrations: { requestsUrl: SITE, requestsToken: TOKEN } });
  st.update({ integrations: { jellyfinApiKey: KEYS.jellyfin } });
  assert.equal(st.get().integrations.requestsToken, TOKEN);
  st.update({ integrations: { requestsUrl: 'https://www.example.test' } });
  assert.equal(st.get().integrations.requestsToken, '');
  assert.equal(createSettings({ stateDir: dir }).get().integrations.requestsToken, '', 'on disk too');
});

test('review 2: a flood of new ids costs at most 3 pushes plus one summary; rows and pushed-ids are capped', async (t) => {
  const s = setup(t);
  const keys = await browserKeys();
  for (let i = 0; i < 10; i++) await s.site.add({ name: `Friend ${i}`, keys });
  await s.svc.poll();
  assert.equal(s.pushes.length, 4);
  assert.ok(s.pushes.slice(0, 3).every((p) => p.title === 'New account request'));
  assert.deepEqual(s.pushes[3], { title: '7 new account requests', body: '7 more people want a streaming account. Open Requests to see them all.', tag: 'account-requests', url: '/#requests' });
  await s.svc.poll();
  assert.equal(s.pushes.length, 4, 'all ten were marked pushed');
  // a site sending 300 rows: 200 are kept
  const many = setup(t);
  const rows = Array.from({ length: 300 }, (_, i) => ({ id: `flood${String(i).padStart(17, '0')}`, name: 'x', username: null, contact: null, createdAt: '2026-11-30T10:00:00Z', pubKey: keys.pubKey, state: 'pending', answeredAt: null, pickedUp: null }));
  many.site.handle = async () => new Response(JSON.stringify({ requests: rows }), { status: 200 });
  await many.svc.poll();
  assert.equal(many.svc.list().requests.length, 200);
  assert.equal(many.pushes.length, 4);
  // pushed-ids beyond 1000 lose the oldest
  const store = many.svc.store;
  const fake = Array.from({ length: 1100 }, (_, i) => `old${String(i).padStart(17, '0')}`);
  for (let i = 0; i < fake.length; i++) store.replace(store.requests(), { notify: [fake[i]], at: new Date(NOW - (fake.length - i) * 1000).toISOString() });
  const kept = JSON.parse(fs.readFileSync(path.join(many.dir, 'requests/state.json'), 'utf8')).notified;
  assert.equal(Object.keys(kept).length, 1000);
  assert.ok(!Object.hasOwn(kept, fake[0]) && Object.hasOwn(kept, fake.at(-1)), 'the oldest went first');
});

test('review 5: the sign-in address drops a leading www.', () => {
  assert.equal(watchUrlFor('https://www.site.example.test'), 'https://watch.site.example.test/watch');
  assert.equal(watchUrlFor('https://WWW.site.example.test'), 'https://watch.site.example.test/watch');
  assert.equal(watchUrlFor('https://wwwx.example.test'), 'https://watch.wwwx.example.test/watch');
});

test('review 6: the access line passes the Worker rules whatever the library names', async (t) => {
  const odd = ['\u202eEvil\u200b<b>name</b>', 'Tabs\tand\nnewlines\u2028', '\u0000\u0007', 'x'.repeat(300)];
  const libs = odd.map((name, i) => ({ id: `id${i}`, name }));
  const line = accessSummary(resolveOptions({ preset: 'custom', libraries: libs.map((l) => l.id), maxBitrate: 12_345_678, maxSessions: 10, downloads: true, canRequest: true }, libs), { requestsOk: true });
  assert.ok(line.length >= 1 && line.length <= 200, String(line.length));
  assert.doesNotMatch(line, /[<>\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]/);
  // end to end: the fake site applies the Worker's own check (validApproveBody) and would answer 400
  const s = setup(t);
  for (const [i, name] of odd.entries()) s.jellyfin.libraries.push({ Name: name, ItemId: `e00000000000000000000000000000b${i}`, CollectionType: 'movies' });
  const { row } = await s.site.add();
  await s.svc.poll();
  await s.svc.approve(row.id, { username: 'jordan', preset: 'custom', libraries: odd.map((_, i) => `e00000000000000000000000000000b${i}`), maxBitrate: null, maxSessions: 2, downloads: false, canRequest: false });
  assert.equal(s.site.find(row.id).state, 'approved');
});

// ---- review round 2 (2026-11-30) ----------------------------------------------------------------------------


test('round 2, 2: the row cap keeps every waiting request; answered rows fill the rest, newest first', async (t) => {
  const s = setup(t);
  const keys = await browserKeys();
  const at = (m) => new Date(NOW - m * 60_000).toISOString();
  const denied = Array.from({ length: 205 }, (_, i) => ({ id: `deny${String(i).padStart(18, '0')}`, name: 'x', username: null, contact: null, createdAt: at(1000 - i), pubKey: keys.pubKey, state: 'denied', answeredAt: at(500 - i), pickedUp: null }));
  const waiting = { id: `wait${'0'.repeat(18)}`, name: 'Old friend', username: 'oldfriend', contact: null, createdAt: at(5000), pubKey: keys.pubKey, state: 'pending', answeredAt: null, pickedUp: null };
  s.site.handle = async () => new Response(JSON.stringify({ requests: [...denied.slice().reverse(), waiting] }), { status: 200 }); // newest first, the pending one last
  await s.svc.poll();
  const list = s.svc.list().requests;
  assert.equal(list.length, 200);
  assert.equal(list[0].id, waiting.id, 'the waiting request is kept');
  assert.deepEqual(s.pushes.map((p) => p.body), ['Old friend wants a streaming account.']);
  assert.equal(s.svc.summary().pending, 1);
  assert.ok(list.some((r) => r.id === denied.at(-1).id) && !list.some((r) => r.id === denied[0].id), 'the newest answered rows are the ones kept');
});

test('round 2, 3: trimming the pushed-ids never drops an id the site still lists', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add(); // pushed first, so the oldest
  await s.svc.poll();
  assert.equal(s.pushes.length, 1);
  const store = s.svc.store;
  const live = store.requests();
  for (let i = 0; i < 1000; i++) store.replace(live, { notify: [`newer${String(i).padStart(17, '0')}`], at: new Date(NOW + (i + 1) * 1000).toISOString() });
  const kept = JSON.parse(fs.readFileSync(path.join(s.dir, 'requests/state.json'), 'utf8')).notified;
  assert.equal(Object.keys(kept).length, 1000);
  assert.ok(Object.hasOwn(kept, row.id), 'the live id stays although it is the oldest');
  await s.make().poll();
  assert.equal(s.pushes.length, 1, 'so it is never pushed again');
});

test('round 2, 4: the summary push says "1 new account request" for one', async (t) => {
  const s = setup(t);
  const keys = await browserKeys();
  for (let i = 0; i < 4; i++) await s.site.add({ name: `Friend ${i}`, keys });
  await s.svc.poll();
  assert.equal(s.pushes.length, 4);
  assert.deepEqual(s.pushes[3], { title: '1 new account request', body: '1 more person wants a streaming account. Open Requests to see it.', tag: 'account-requests', url: '/#requests' });
});

// ---- round 3: an unclear create is settled in the same run ---------------------------------------------------

for (const [label, fail] of [['answers 500', { applied: 500 }], ['answers 502', { applied: 502 }], ['answers 504', { applied: 504 }], ['answer is lost', 'lost']]) {
  test(`round 3: Jellyfin makes the user and the ${label}: adopted in the same run, policy and password set`, async (t) => {
    const s = setup(t);
    const { row, keys } = await s.site.add();
    await s.svc.poll();
    s.jellyfin.fail.create = fail;
    const res = await s.svc.approve(row.id, { username: 'jordan', preset: 'friend' });
    assert.equal(res.request.state, 'approved', 'no retry needed');
    const { user, ticket } = await approved(s, keys, row.id); // one user, Friend policy, no password file
    assert.equal(s.jellyfin.passwords[user.Id], ticket.password);
    const step = s.svc.store.job(row.id).steps.find((x) => x.step === 'user-created');
    assert.deepEqual([step.userId, step.adopted, step.when], [user.Id, true, 'same-run'], 'its id is in the step log');
  });
}

test('round 3: a 2xx without a usable id is unclear too: adopted in the same run', async (t) => {
  const s = setup(t);
  const { row, keys } = await s.site.add();
  await s.svc.poll();
  const real = s.jellyfin.handle;
  let once = true;
  s.jellyfin.handle = async (u, init) => {
    const res = await real(u, init);
    if (once && init.method === 'POST' && u.pathname.endsWith('/Users/New')) {
      once = false;
      return new Response(JSON.stringify({ Name: 'jordan' }), { status: 200 });
    }
    return res;
  };
  await s.svc.approve(row.id, { username: 'jordan', preset: 'friend' });
  await approved(s, keys, row.id);
});

test('round 3: an unclear answer with nothing made is cleared in the same run; definite refusals clear at once', async (t) => {
  for (const fail of [500, 502, 408, 'timeout']) {
    const s = setup(t);
    const { row } = await s.site.add();
    await s.svc.poll();
    s.jellyfin.fail.create = fail;
    const before = s.jellyfin.calls.length;
    await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { status: 502 });
    const job = s.svc.store.job(row.id);
    assert.deepEqual([job.creating, job.uncertainAt ?? null], [false, null], String(fail));
    assert.ok(s.jellyfin.calls.slice(before).filter((c) => c.path === '/Users').length >= 3, 'snapshot, then a re-list after the create');
    assert.equal(s.jellyfin.created.length, 0);
    await s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }); // nothing was made: a plain retry
    assert.equal(s.jellyfin.created.length, 1);
  }
  for (const status of [400, 401, 403, 404, 409, 422]) {
    const s = setup(t);
    const { row } = await s.site.add();
    await s.svc.poll();
    s.jellyfin.fail.create = status;
    await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }));
    assert.equal(s.svc.store.job(row.id).creating, false, String(status));
  }
});

test('round 3: a duplicate name that existed before the POST (id in the snapshot) is refused in the same run, untouched', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add();
  await s.svc.poll();
  const dupId = 'c0000000000000000000000000000003';
  // made between the username check (GET /Users #1) and the snapshot right before the POST (#2)
  s.jellyfin.onUsers = (n) => {
    if (n === 2 && !s.jellyfin.users.some((u) => u.Id === dupId)) s.jellyfin.users.push({ Id: dupId, Name: 'Jordan', Policy: s.jellyfin.defaultPolicy() });
  };
  s.jellyfin.fail.create = 500;
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { status: 409, code: 'username-taken' });
  assert.ok(s.svc.store.job(row.id).existingUserIds.includes(dupId));
  assert.equal(s.jellyfin.created.length, 0);
  assert.equal(s.jellyfin.passwords[dupId], undefined, 'its password was never set');
  assert.equal(s.jellyfin.policies[dupId], undefined, 'its policy was never set');
});

test('round 3: Jellyfin down right after the create: stays unclear, says so, and a later retry adopts only under the rule', async (t) => {
  const s = setup(t);
  const { row, keys } = await s.site.add();
  await s.svc.poll();
  s.jellyfin.fail.create = 'lost-then-down';
  const err = await s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }).then(() => assert.fail('should fail'), (e) => e);
  assert.deepEqual([err.status, err.code], [502, 'jellyfin-uncertain']);
  assert.equal(err.message, 'Jellyfin was unreachable during creation; check Users for "jordan" before retrying.');
  const job = s.svc.store.job(row.id);
  assert.equal(job.creating, true);
  assert.equal(job.uncertainAt, new Date(NOW).toISOString(), 'the time of the unclear create is kept');
  const view = s.svc.list().requests[0].job;
  assert.deepEqual(view.uncertain, { at: job.uncertainAt, message: err.message }, 'the UI gets the warning');
  assert.equal(view.error.code, 'jellyfin-uncertain');
  // Jellyfin is back; the user it made never signed in and wasn't in the snapshot: the retry adopts it
  s.jellyfin.down = false;
  await s.svc.approve(row.id, {});
  await approved(s, keys, row.id);
  assert.equal(s.svc.list().requests[0].job.uncertain, null);
});

test('round 3: after an unreachable create, a same-name user that signed in meanwhile is refused, never a second user', async (t) => {
  const s = setup(t);
  const { row } = await s.site.add();
  await s.svc.poll();
  s.jellyfin.fail.create = 'lost-then-down';
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { code: 'jellyfin-uncertain' });
  s.jellyfin.down = false;
  jordanUsers(s.jellyfin)[0].LastLoginDate = '2026-11-30T11:00:00Z';
  await assert.rejects(s.svc.approve(row.id, {}), { status: 409, code: 'username-taken' });
  assert.equal(s.jellyfin.created.length, 1, 'never a second user');
});

test('round 3 nit: a retry that creates the user itself drops the stale "check Users" warning', async (t) => {
  const s = setup(t);
  const { row, keys } = await s.site.add();
  await s.svc.poll();
  s.jellyfin.fail.create = 'down'; // nothing made, and Jellyfin unreachable for the re-list
  await assert.rejects(s.svc.approve(row.id, { username: 'jordan', preset: 'friend' }), { code: 'jellyfin-uncertain' });
  assert.ok(s.svc.list().requests[0].job.uncertain, 'the warning is shown');
  s.jellyfin.down = false;
  s.jellyfin.fail.policy = 500; // the retry creates the user, then stops later
  await assert.rejects(s.svc.approve(row.id, {}), { code: 'jellyfin-error' });
  assert.equal(s.jellyfin.created.length, 1);
  const view = s.svc.list().requests[0].job;
  assert.equal(view.uncertain, null, 'no stale warning');
  assert.equal(view.error.step, 'policy-set');
  assert.equal(s.svc.store.job(row.id).uncertainAt, null);
  await s.svc.approve(row.id, {});
  await approved(s, keys, row.id);
});
