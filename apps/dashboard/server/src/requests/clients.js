// HTTP clients for account requests: the request site's admin API (contract C2), Jellyfin and Jellyseerr.
// Node fetch, injected (tests use fakes). Every call has a timeout and a body cap, never follows a redirect,
// and fails with an UpstreamError whose message is short and carries no URL, token or body.
export class UpstreamError extends Error {
  constructor(service, kind, message, status = null) {
    super(message);
    this.name = 'UpstreamError';
    this.service = service; // worker | jellyfin | jellyseerr
    this.kind = kind; // timeout | network | http | unauthorized | conflict | not-found | parse | too-big
    this.status = status;
    this.body = null; // the parsed JSON error body, when there was one (only short, known fields are read)
  }
}

const NAMES = { worker: 'The request site', jellyfin: 'Jellyfin', jellyseerr: 'Jellyseerr' };
export const MAX_BODY = 1024 * 1024;

async function readCapped(res, max) {
  if (!res.body?.getReader) return res.text();
  const reader = res.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > max) {
      try {
        await reader.cancel();
      } catch {
        // ignore
      }
      return null;
    }
    chunks.push(value);
  }
  return Buffer.concat(chunks.map((c) => Buffer.from(c))).toString('utf8');
}

// -> {status, json}; throws UpstreamError. `ok`: statuses that count as success (default 2xx).
export async function call(fetchImpl, service, url, { method = 'GET', headers = {}, body, timeoutMs = 10_000, maxBody = MAX_BODY } = {}) {
  const who = NAMES[service];
  let res;
  try {
    res = await fetchImpl(url, {
      method,
      headers: { Accept: 'application/json', ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}), ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
      redirect: 'error',
      cache: 'no-store',
    });
  } catch (err) {
    if (err?.name === 'TimeoutError' || err?.name === 'AbortError') {
      throw new UpstreamError(service, 'timeout', `${who} didn't answer within ${Math.max(1, Math.round(timeoutMs / 1000))} s.`);
    }
    throw new UpstreamError(service, 'network', `${who} isn't reachable.`);
  }
  let text;
  try {
    text = await readCapped(res, maxBody);
  } catch {
    throw new UpstreamError(service, 'network', `${who} closed the connection.`, res.status);
  }
  if (text === null) throw new UpstreamError(service, 'too-big', `${who} sent too much data.`, res.status);
  if (res.status === 401 || res.status === 403) throw new UpstreamError(service, 'unauthorized', `${who} refused the key or token (HTTP ${res.status}).`, res.status);
  if (res.status === 409) {
    const e = new UpstreamError(service, 'conflict', `${who} says this was already done (HTTP 409).`, 409);
    try {
      const b = JSON.parse(text);
      if (b && typeof b === 'object' && typeof b.state === 'string') e.body = { state: b.state.slice(0, 20) };
    } catch {
      // no usable body
    }
    throw e;
  }
  if (res.status === 404) throw new UpstreamError(service, 'not-found', `${who} doesn't know it (HTTP 404).`, 404);
  if (res.status < 200 || res.status > 299) throw new UpstreamError(service, 'http', `${who} answered HTTP ${res.status}.`, res.status);
  if (!text.trim()) return { status: res.status, json: null };
  try {
    return { status: res.status, json: JSON.parse(text) };
  } catch {
    throw new UpstreamError(service, 'parse', `${who} answered with something that isn't JSON.`, res.status);
  }
}

const trimBase = (u) => String(u ?? '').replace(/\/+$/, '');
const seg = (s) => encodeURIComponent(String(s));

// The request site's admin API (C2), bearer token from Settings.
export function createWorkerClient({ fetchImpl, url, token, timeoutMs }) {
  const base = trimBase(url);
  const auth = { Authorization: `Bearer ${token}` };
  return {
    async list() {
      const { json } = await call(fetchImpl, 'worker', `${base}/api/admin/requests`, { headers: auth, timeoutMs });
      if (!json || !Array.isArray(json.requests)) throw new UpstreamError('worker', 'parse', 'The request site sent an unexpected answer.');
      return json.requests;
    },
    async approve(id, { sealed, access }) {
      await call(fetchImpl, 'worker', `${base}/api/admin/requests/${seg(id)}/approve`, { method: 'POST', headers: auth, body: { sealed, access }, timeoutMs });
    },
    async deny(id, note) {
      await call(fetchImpl, 'worker', `${base}/api/admin/requests/${seg(id)}/deny`, { method: 'POST', headers: auth, body: note ? { note } : {}, timeoutMs });
    },
  };
}

const JF_ID_RE = /^[A-Za-z0-9-]{1,64}$/;
export const isJellyfinId = (v) => typeof v === 'string' && JF_ID_RE.test(v);

// Jellyfin on the host, with the API key from Settings (the same base URL and key the Media tiles use).
export function createJellyfinClient({ fetchImpl, baseUrl, apiKey, timeoutMs }) {
  const base = trimBase(baseUrl);
  const auth = { Authorization: `MediaBrowser Token="${apiKey}"` };
  const id = (v) => {
    if (!isJellyfinId(v)) throw new UpstreamError('jellyfin', 'parse', 'Jellyfin sent a user id this dashboard does not accept.');
    return seg(v);
  };
  return {
    async users() {
      const { json } = await call(fetchImpl, 'jellyfin', `${base}/Users`, { headers: auth, timeoutMs });
      if (!Array.isArray(json)) throw new UpstreamError('jellyfin', 'parse', 'Jellyfin sent an unexpected user list.');
      return json.filter((u) => u && typeof u.Name === 'string');
    },
    async user(userId) {
      const { json } = await call(fetchImpl, 'jellyfin', `${base}/Users/${id(userId)}`, { headers: auth, timeoutMs });
      if (!json || typeof json !== 'object') throw new UpstreamError('jellyfin', 'parse', 'Jellyfin sent an unexpected user.');
      return json;
    },
    async createUser(name, password) {
      const { json } = await call(fetchImpl, 'jellyfin', `${base}/Users/New`, { method: 'POST', headers: auth, body: { Name: name, Password: password }, timeoutMs });
      if (!json || !isJellyfinId(json.Id)) throw new UpstreamError('jellyfin', 'parse', 'Jellyfin made the user but sent no usable id.');
      return json;
    },
    async setPassword(userId, password) {
      await call(fetchImpl, 'jellyfin', `${base}/Users/${id(userId)}/Password`, { method: 'POST', headers: auth, body: { NewPw: password, ResetPassword: false }, timeoutMs });
    },
    async setPolicy(userId, policy) {
      await call(fetchImpl, 'jellyfin', `${base}/Users/${id(userId)}/Policy`, { method: 'POST', headers: auth, body: policy, timeoutMs });
    },
    async libraries() {
      const { json } = await call(fetchImpl, 'jellyfin', `${base}/Library/VirtualFolders`, { headers: auth, timeoutMs });
      if (!Array.isArray(json)) throw new UpstreamError('jellyfin', 'parse', 'Jellyfin sent an unexpected library list.');
      return json
        .filter((l) => l && typeof l.ItemId === 'string' && typeof l.Name === 'string' && /^[A-Za-z0-9-]{1,64}$/.test(l.ItemId))
        .map((l) => ({ id: l.ItemId, name: l.Name.replace(/[\u0000-\u001f\u007f]/g, ' ').trim().slice(0, 60), type: typeof l.CollectionType === 'string' ? l.CollectionType.slice(0, 20) : null }));
    },
  };
}

export function createJellyseerrClient({ fetchImpl, baseUrl, apiKey, timeoutMs }) {
  const base = trimBase(baseUrl);
  return {
    async importUser(jellyfinUserId) {
      await call(fetchImpl, 'jellyseerr', `${base}/api/v1/user/import-from-jellyfin`, {
        method: 'POST',
        headers: { 'X-Api-Key': apiKey },
        body: { jellyfinUserIds: [jellyfinUserId] },
        timeoutMs,
      });
    },
  };
}
