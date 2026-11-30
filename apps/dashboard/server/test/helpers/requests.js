// Fakes for account requests: the request site's admin API (contract C2), Jellyfin and Jellyseerr, all behind one
// fetch. No network: every host is a placeholder. A browser-style key pair (WebCrypto, as the request page makes
// it) lets tests open the sealed ticket the way the pickup page does.
import { webcrypto } from 'node:crypto';
import { makeFetch } from './host.js';

const { subtle } = webcrypto;
export const SITE = 'https://requests.example.test';
export const TOKEN = `site-admin-${'t'.repeat(20)}-9f3a`; // built at runtime, never a real token
const JF_KEY_DEFAULT = 'e'.repeat(31) + '5';

const json = (body, status = 200) =>
  new Response(body === undefined ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const noContent = () => new Response(null, { status: 204 });
const networkError = () => Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } });
// AbortSignal.timeout's timer doesn't keep the event loop alive; in the real process the HTTP server does. Here a
// ref'd timer stands in for it until the caller gives up.
const hangUntilAbort = (init) =>
  new Promise((_, reject) => {
    const keepAlive = setTimeout(() => {}, 60_000);
    init.signal?.addEventListener(
      'abort',
      () => {
        clearTimeout(keepAlive);
        reject(init.signal.reason);
      },
      { once: true },
    );
  });

// The friend's browser: an extractable ECDH P-256 pair; pubKey = b64url(raw 65 bytes), private JWK {d, x, y}.
export async function browserKeys() {
  const pair = await subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
  const raw = Buffer.from(await subtle.exportKey('raw', pair.publicKey)).toString('base64url');
  const { d, x, y } = await subtle.exportKey('jwk', pair.privateKey);
  return { pubKey: raw, jwk: { d, x, y } };
}

// What the /ticket page does (contract C1), written independently of src/requests/seal.js.
export async function unsealLikeBrowser(sealed, { jwk, id }) {
  const enc = new TextEncoder();
  const b = (s) => new Uint8Array(Buffer.from(s, 'base64url'));
  const priv = await subtle.importKey('jwk', { kty: 'EC', crv: 'P-256', ...jwk, ext: true }, { name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits']);
  const epk = await subtle.importKey('raw', b(sealed.epk), { name: 'ECDH', namedCurve: 'P-256' }, false, []);
  const bits = await subtle.deriveBits({ name: 'ECDH', public: epk }, priv, 256);
  const hk = await subtle.importKey('raw', bits, 'HKDF', false, ['deriveKey']);
  const key = await subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt: new Uint8Array(32), info: enc.encode('homebknet-ticket-v1') },
    hk,
    { name: 'AES-GCM', length: 256 },
    false,
    ['decrypt'],
  );
  const pt = await subtle.decrypt({ name: 'AES-GCM', iv: b(sealed.iv), additionalData: enc.encode(id) }, key, b(sealed.ct));
  return JSON.parse(new TextDecoder().decode(pt));
}

// The Worker's own check of an approve body (C2, as built): sealed has exactly v, epk, iv, ct; epk a 65-byte raw
// point, iv 12 bytes, all base64url without padding; access 1-200 characters with no < or >.
export function validApproveBody(body) {
  const s = body?.sealed;
  const b64 = (v) => typeof v === 'string' && /^[A-Za-z0-9_-]+$/.test(v);
  if (!s || typeof s !== 'object' || Object.keys(s).sort().join() !== 'ct,epk,iv,v' || s.v !== 1) return false;
  if (![s.epk, s.iv, s.ct].every(b64)) return false;
  const epk = Buffer.from(s.epk, 'base64url');
  if (epk.length !== 65 || epk[0] !== 4 || Buffer.from(s.iv, 'base64url').length !== 12) return false;
  return typeof body.access === 'string' && body.access.length >= 1 && body.access.length <= 200 && !/[<>]/.test(body.access);
}

let idSeq = 0;
export const requestId = () => Buffer.from(`req-${String((idSeq += 1)).padStart(12, '0')}`).toString('base64url').slice(0, 22);

// The request site (C2 admin API) as a fake.
export function fakeSite({ token = TOKEN } = {}) {
  const rows = [];
  const calls = [];
  const site = {
    rows,
    calls,
    down: false,
    hang: false,
    status: null, // force an HTTP status on every call
    approveFail: null, // 'network' (nothing applied) | 'lost' (applied, then the answer is lost) | number (HTTP)
    denyFail: null,
    async add({ name = 'Jordan', username = 'jordan', contact = null, state = 'pending', keys } = {}) {
      const k = keys ?? (await browserKeys());
      const row = { id: requestId(), name, username, contact, createdAt: new Date(Date.parse('2026-11-30T10:00:00Z') + rows.length * 60_000).toISOString().replace('.000Z', 'Z'), pubKey: k.pubKey, state, answeredAt: null, pickedUp: null };
      rows.unshift(row);
      return { row, keys: k };
    },
    find: (id) => rows.find((r) => r.id === id),
    async handle(u, init) {
      const method = init.method ?? 'GET';
      const body = init.body ? JSON.parse(init.body) : undefined;
      calls.push({ method, path: u.pathname, body, auth: init.headers?.Authorization ?? null });
      if (site.down) throw networkError();
      if (site.hang) return hangUntilAbort(init);
      if (site.status) return json({ error: 'x' }, site.status);
      if (init.headers?.Authorization !== `Bearer ${token}`) return json({ error: 'unauthorized' }, 401);
      if (method === 'GET' && u.pathname === '/api/admin/requests') return json({ requests: rows.map((r) => ({ ...r })) });
      const m = u.pathname.match(/^\/api\/admin\/requests\/([^/]+)\/(approve|deny)$/);
      if (m && method === 'POST') {
        const row = site.find(decodeURIComponent(m[1]));
        if (!row) return json({ error: 'not found' }, 404);
        const fail = m[2] === 'approve' ? site.approveFail : site.denyFail; // fails once
        if (m[2] === 'approve') site.approveFail = null;
        else site.denyFail = null;
        if (fail === 'network') throw networkError();
        if (typeof fail === 'number') return json({ error: 'x' }, fail);
        if (row.state !== 'pending') return json({ error: 'state', state: row.state }, 409);
        if (m[2] === 'approve' && !validApproveBody(body)) return json({ error: 'invalid' }, 400);
        Object.assign(row, { state: m[2] === 'approve' ? 'approved' : 'denied', answeredAt: new Date().toISOString() });
        if (m[2] === 'approve') Object.assign(row, { sealed: body.sealed, access: body.access });
        else row.note = body.note ?? null;
        if (fail === 'lost') throw networkError();
        return noContent();
      }
      return json({ error: 'no route' }, 404);
    },
  };
  return site;
}

// Jellyfin's user and library API, with a full default policy (as Jellyfin returns it) for new users.
export function fakeJellyfin({ apiKey = JF_KEY_DEFAULT } = {}) {
  let seq = 0;
  const jf = {
    users: [{ Id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa01', Name: 'Admin', LastLoginDate: '2026-11-01T00:00:00Z', Policy: { IsAdministrator: true } }],
    libraries: [
      { Name: 'Movies', ItemId: 'f00000000000000000000000000000a1', CollectionType: 'movies' },
      { Name: 'Shows', ItemId: 'f00000000000000000000000000000a2', CollectionType: 'tvshows' },
      { Name: 'Kids', ItemId: 'f00000000000000000000000000000a3', CollectionType: 'movies' },
    ],
    created: [],
    policies: {},
    passwords: {},
    calls: [],
    down: false,
    // fail[step] = 'network' | 'timeout' | 'lost' (applied, answer lost: POST /Users/New only) | HTTP status
    //   | {applied: status} (POST /Users/New only: the user is made, then this status comes back)
    onUsers: null, // (callCount) => void, run before each GET /Users answer
    fail: {},
    defaultPolicy: () => ({
      IsAdministrator: false,
      IsHidden: true,
      IsDisabled: false,
      EnableRemoteControlOfOtherUsers: true, // Jellyfin's own default is true: the dashboard must turn it off
      EnableSharedDeviceControl: true,
      EnableRemoteAccess: true,
      EnableContentDeletion: false,
      EnableContentDeletionFromFolders: [],
      EnableContentDownloading: true,
      EnableAllFolders: true,
      EnabledFolders: [],
      RemoteClientBitrateLimit: 0,
      MaxActiveSessions: 0,
      AuthenticationProviderId: 'Jellyfin.Server.Implementations.Users.DefaultAuthenticationProvider',
      PasswordResetProviderId: 'Jellyfin.Server.Implementations.Users.DefaultPasswordResetProvider',
    }),
    async handle(u, init) {
      const method = init.method ?? 'GET';
      const path = u.pathname.replace(/^\/watch/, '');
      const body = init.body ? JSON.parse(init.body) : undefined;
      jf.calls.push({ method, path });
      if (jf.down) throw networkError();
      if (init.headers?.Authorization !== `MediaBrowser Token="${apiKey}"`) return json({ error: 'unauthorized' }, 401);
      const step =
        method === 'GET' && path === '/Users' ? 'users' : method === 'POST' && path === '/Users/New' ? 'create' : method === 'GET' && /^\/Users\/[^/]+$/.test(path) ? 'user' : /\/Policy$/.test(path) ? 'policy' : /\/Password$/.test(path) ? 'password' : path === '/Library/VirtualFolders' ? 'libraries' : null;
      const f = jf.fail[step];
      if (f) delete jf.fail[step]; // fails once
      if (f === 'network') throw networkError();
      if (f === 'timeout') return hangUntilAbort(init);
      if (f === 'down') {
        jf.down = true; // Jellyfin goes away before making anything
        throw networkError();
      }
      if (typeof f === 'number') return json({ error: 'x' }, f);
      if (step === 'users') {
        jf.usersCalls = (jf.usersCalls ?? 0) + 1;
        jf.onUsers?.(jf.usersCalls);
        return json(jf.users.map((x) => ({ ...x })));
      }
      if (step === 'libraries') return json(jf.libraries);
      if (step === 'create') {
        if (jf.users.some((x) => x.Name.toLowerCase() === String(body.Name).toLowerCase())) return json({ error: 'exists' }, 400);
        seq += 1;
        const user = { Id: `b${String(seq).padStart(31, '0')}`, Name: body.Name, Policy: jf.defaultPolicy() };
        jf.users.push(user);
        jf.created.push(user.Id);
        jf.passwords[user.Id] = body.Password;
        if (f === 'lost') throw networkError();
        if (f === 'lost-then-down') {
          jf.down = true; // Jellyfin goes away right after making the user
          throw networkError();
        }
        if (f && typeof f === 'object' && f.applied) return json({ error: 'x' }, f.applied);
        return json(user);
      }
      const id = path.split('/')[2];
      const user = jf.users.find((x) => x.Id === id);
      if (!user) return json({ error: 'no user' }, 404);
      if (step === 'user') return json({ ...user, Policy: { ...user.Policy } });
      if (step === 'policy' && method === 'POST') {
        user.Policy = body;
        jf.policies[id] = body;
        return noContent();
      }
      if (step === 'password' && method === 'POST') {
        jf.passwords[id] = body.NewPw;
        return noContent();
      }
      return json({ error: 'no route' }, 404);
    },
  };
  return jf;
}

export function fakeJellyseerr({ apiKey = 'MTY5ODc2NTQzMjEwOTg3NjU0MzIx' } = {}) {
  const js = {
    imported: [],
    fail: null, // 'network' | HTTP status
    async handle(u, init) {
      if (init.headers?.['X-Api-Key'] !== apiKey) return json({ error: 'unauthorized' }, 401);
      if (u.pathname !== '/api/v1/user/import-from-jellyfin' || init.method !== 'POST') return json({ error: 'no route' }, 404);
      if (js.fail === 'network') throw networkError();
      if (typeof js.fail === 'number') return json({ error: 'x' }, js.fail);
      const ids = JSON.parse(init.body).jellyfinUserIds;
      js.imported.push(...ids);
      return json(ids.map((id) => ({ id: js.imported.length, jellyfinUserId: id })), 201);
    },
  };
  return js;
}

// One fetch for everything: the request site, Jellyfin's user/library API and Jellyseerr's import; everything
// else (the Media tiles) goes to the scenario fake from host.js.
export function requestsFetch({ site = fakeSite(), jellyfin = fakeJellyfin(), jellyseerr = fakeJellyseerr(), media = {} } = {}) {
  const fallback = makeFetch(media);
  const fetchImpl = async (url, init = {}) => {
    const u = new URL(url);
    if (u.origin === SITE) return site.handle(u, init);
    if (u.port === '8096' && !u.pathname.startsWith('/watch/Sessions')) return jellyfin.handle(u, init);
    if (u.port === '5055' && u.pathname.includes('import-from-jellyfin')) return jellyseerr.handle(u, init);
    return fallback(url, init);
  };
  return { fetchImpl, site, jellyfin, jellyseerr };
}
