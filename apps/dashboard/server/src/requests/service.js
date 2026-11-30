// Account requests (contract C3; proposal docs/proposals/account-requests.md).
//
// A poller asks the request site's admin API (C2) for its list every 60 s and keeps a local copy. A pending
// request seen for the first time gets exactly one push, also across restarts (the id is marked pushed on disk
// before the push goes out). Every field from the site is untrusted text: checked, length-capped and stripped of
// control characters here, and rendered as text only by the web app.
//
// Approve is an idempotent job with a step log per request id:
//   username-checked -> user-created(userId) -> policy-set -> jellyseerr-imported | jellyseerr-failed (only when
//   "can request titles") -> sealed -> posted
// A retry resumes after the last finished step. "creating" is written before POST /Users/New, so after an
// unclear failure (timeout, dropped connection) the retry looks the user up by name instead of making a second
// one. The password is written (0600) before the user is made and deleted once the approve POST succeeded.
import path from 'node:path';
import { createJellyfinClient, createJellyseerrClient, createWorkerClient, UpstreamError } from './clients.js';
import { accessSummary, applyPolicy, generatePassword, normalizeUsername, OptionsError, resolveOptions, USERNAME_RE } from './policy.js';
import { decodePublicKey, seal, SealError } from './seal.js';
import { createRequestStore, isRequestId } from './store.js';

export const POLL_MS = 60_000;
export const MAX_BACKOFF_MS = 15 * 60_000;
export const PUSH_URL = '/#requests';
export const STATES = ['pending', 'approved', 'denied', 'picked_up'];
export const NOTE_MAX = 200;
export const MAX_ROWS = 200; // rows accepted per poll (the site holds at most 50 pending)
export const MAX_PUSHES = 3; // individual pushes per poll; beyond that one summary push
const MAX_RAW_ROWS = 2000; // rows looked at per poll, before the cap
const DEFINITE_REFUSAL = new Set([400, 401, 403, 404, 409, 422]);
const USERS_CACHE_MS = 5000;
const LIBRARIES_CACHE_MS = 60_000;
export const USERNAME_RULE = '2 to 32 characters: a-z, 0-9, dot, dash or underscore.';

export class RequestError extends Error {
  constructor(status, code, message, job = null) {
    super(message);
    this.name = 'RequestError';
    this.status = status;
    this.code = code;
    this.job = job;
  }
}

// Untrusted text from the request site: no control or bidi-override characters, single spaces, capped.
export function cleanText(value, max) {
  if (typeof value !== 'string') return '';
  const t = value
    .replace(/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  return t.length > max ? t.slice(0, max) : t;
}
const isoOrNull = (v) => {
  if (typeof v !== 'string' && typeof v !== 'number') return null;
  const t = typeof v === 'number' ? v : Date.parse(v);
  return Number.isFinite(t) ? new Date(t).toISOString() : null;
};

// One row of GET /api/admin/requests -> the local shape, or null when it can't be used.
export function sanitizeRow(raw) {
  if (!raw || typeof raw !== 'object' || !isRequestId(raw.id)) return null;
  if (!STATES.includes(raw.state)) return null;
  const username = normalizeUsername(raw.username);
  let pubKey = null;
  try {
    decodePublicKey(raw.pubKey);
    pubKey = raw.pubKey;
  } catch {
    // kept null: approving says why
  }
  return {
    id: raw.id,
    name: cleanText(raw.name, 60) || 'Someone',
    username: USERNAME_RE.test(username) ? username : null,
    contact: cleanText(raw.contact, 100) || null,
    createdAt: isoOrNull(raw.createdAt),
    pubKey,
    state: raw.state,
    answeredAt: isoOrNull(raw.answeredAt),
    // The site sends the pickup time (ISO) or null.
    pickedUpAt: isoOrNull(raw.pickedUp),
    pickedUp: isoOrNull(raw.pickedUp) !== null || raw.pickedUp === true || raw.state === 'picked_up',
  };
}

// https origin only, no credentials, path, query or fragment. '' or null clears it.
export function normalizeSiteUrl(value) {
  if (value === null || value === '') return '';
  if (typeof value !== 'string' || value.length > 200) throw new Error('requestsUrl must be an https:// address');
  let u;
  try {
    u = new URL(value.trim());
  } catch {
    throw new Error('requestsUrl must be an https:// address');
  }
  if (u.protocol !== 'https:' || u.username || u.password || u.search || u.hash || (u.pathname !== '/' && u.pathname !== '')) {
    throw new Error('requestsUrl must be a plain https:// address with no path, like https://site.example');
  }
  return u.origin;
}

// Where the friend signs in, sent inside the sealed ticket: the "watch." host of the request site, path /watch
// (contract C1). Derived, so no real host name lives in this public repo. A leading "www." is dropped first.
export function watchUrlFor(siteUrl) {
  try {
    const u = new URL(siteUrl);
    return `https://watch.${u.hostname.replace(/^www\./i, '')}/watch`;
  } catch {
    return null;
  }
}

const sortRows = (rows) =>
  [...rows].sort((a, b) => {
    const pa = a.state === 'pending' ? 0 : 1;
    const pb = b.state === 'pending' ? 0 : 1;
    if (pa !== pb) return pa - pb;
    const ta = Date.parse((pa === 0 ? a.createdAt : a.answeredAt ?? a.createdAt) ?? '') || 0;
    const tb = Date.parse((pb === 0 ? b.createdAt : b.answeredAt ?? b.createdAt) ?? '') || 0;
    return tb - ta;
  });

const has = (job, step) => Boolean(job?.steps?.some((s) => s.step === step));
const frozen = (job) => Boolean(job && !job.done && (job.creating || has(job, 'user-created')));

const STEP_WORDS = {
  'username-checked': 'checking the username',
  'user-created': 'creating the Jellyfin user',
  'policy-set': 'setting the permissions',
  'jellyseerr-imported': 'making the Jellyseerr login',
  sealed: 'sealing the password',
  posted: 'sending the answer to the request site',
};

export const RESOLVE_TRIES = 3;
export const uncertainMessage = (name) => `Jellyfin was unreachable during creation; check Users for "${name}" before retrying.`;

export function createRequests({ cfg, settings, push, log, clock = () => Date.now(), fetchImpl = globalThis.fetch, onChange = () => {}, pollMs = POLL_MS, timeoutMs = 10_000, resolveDelayMs = 2500 }) {
  const store = createRequestStore({ dir: path.join(cfg.stateDir, 'requests'), log, clock });
  const conf = () => {
    const it = settings.get().integrations ?? {};
    return { url: it.requestsUrl || '', token: it.requestsToken || '' };
  };
  const offMessage = () => {
    const c = conf();
    if (!c.url && !c.token) return 'Add the request site address and token in Settings.';
    return !c.url ? 'Add the request site address in Settings.' : 'Add the request site token in Settings.';
  };
  const isOn = () => Boolean(conf().url && conf().token);
  let status = isOn() ? { state: 'pending', message: 'Checking the request site…', since: null } : { state: 'off', message: offMessage(), since: null };
  let checkedAt = null;
  let failures = 0;
  let timer = null;
  let stopped = true;
  let polling = null;
  let busy = null; // the request id a job is running for (one at a time)
  let lastPart = null;
  let lastConf = JSON.stringify(conf());
  const caches = { users: null, libraries: null };
  const now = () => new Date(clock()).toISOString();

  const worker = () => createWorkerClient({ fetchImpl, ...conf(), timeoutMs });
  const jellyfinKey = () => settings.apiKey('jellyfin');
  const jellyfin = () => createJellyfinClient({ fetchImpl, baseUrl: cfg.integrations.jellyfin?.baseUrl, apiKey: jellyfinKey(), timeoutMs });
  const jellyseerr = () => createJellyseerrClient({ fetchImpl, baseUrl: cfg.integrations.jellyseerr?.baseUrl, apiKey: settings.apiKey('jellyseerr'), timeoutMs });

  function summaryPart() {
    const rows = store.requests();
    return {
      enabled: isOn(),
      state: status.state,
      message: status.message,
      since: status.since,
      pending: rows.filter((r) => r.state === 'pending').length,
      answered: rows.filter((r) => r.state !== 'pending').length,
      lock: null,
    };
  }
  function changed() {
    const part = JSON.stringify(summaryPart());
    if (part === lastPart) return;
    lastPart = part;
    try {
      onChange();
    } catch {
      // the summary's problem, not ours
    }
  }
  function setStatus(next) {
    status = next;
    changed();
  }

  async function notify(r) {
    try {
      const res = await push.send({ title: 'New account request', body: `${r.name} wants a streaming account.`, tag: `account-request-${r.id}`, url: PUSH_URL });
      log?.info('account request push', { request: r.id, sent: res.sent, total: res.total });
    } catch (err) {
      log?.warn('account request push failed', { request: r.id, error: err?.message ?? String(err) });
    }
  }

  // A job whose approve POST went through although the answer was lost: the site's list says approved.
  function reconcile(rows) {
    const ids = new Set(store.jobIds());
    for (const r of rows) {
      if (r.state === 'pending') continue;
      const job = ids.has(r.id) ? store.job(r.id) : null;
      if (job && !job.done && (r.state === 'approved' || r.state === 'picked_up') && has(job, 'sealed') && busy !== r.id) {
        job.steps.push({ step: 'posted', at: now(), seenOnSite: true });
        Object.assign(job, { done: true, outcome: 'approved', error: null, sealed: undefined });
        store.saveJob(job);
      }
      if (busy !== r.id && store.hasPassword(r.id) && (!job || job.done || r.state !== 'pending')) store.deletePassword(r.id);
    }
  }

  async function pollOnce() {
    if (!isOn()) {
      failures = 0;
      setStatus({ state: 'off', message: offMessage(), since: null });
      return;
    }
    let raw;
    try {
      raw = await worker().list();
    } catch (err) {
      failures += 1;
      checkedAt = now();
      const unauthorized = err instanceof UpstreamError && err.kind === 'unauthorized';
      const state = unauthorized ? 'unauthorized' : 'error';
      const message = unauthorized ? 'The request site refused the token. Check it in Settings.' : err instanceof UpstreamError ? err.message : "Couldn't check the request site.";
      log?.warn('requests poll failed', { kind: err?.kind ?? null, status: err?.status ?? null, failures });
      setStatus({ state, message, since: status.state === state ? status.since : now() });
      return;
    }
    const clean = [];
    let dropped = 0;
    for (const r of raw.slice(0, MAX_RAW_ROWS)) {
      const c = sanitizeRow(r);
      if (c) clean.push(c);
      else dropped += 1;
    }
    // Every waiting request first, then the newest answered ones up to the cap: the site lists answered rows for
    // 30 days, newest first, and an old pending one must never fall off (review round 2).
    const pending = clean.filter((r) => r.state === 'pending').slice(0, MAX_ROWS);
    const answered = clean.filter((r) => r.state !== 'pending').slice(0, MAX_ROWS - pending.length);
    const rows = [...pending, ...answered];
    dropped += clean.length - rows.length;
    if (dropped) log?.warn('requests: rows dropped', { dropped });
    const fresh = rows.filter((r) => r.state === 'pending' && !store.wasNotified(r.id));
    store.replace(rows, { notify: fresh.map((r) => r.id), at: now() }); // marked before any push goes out
    checkedAt = now();
    failures = 0;
    reconcile(rows);
    setStatus({ state: 'ok', message: null, since: null });
    // A flood of new ids (a broken or hostile site) costs at most MAX_PUSHES + 1 pushes per poll (review 2).
    for (const r of fresh.slice(0, MAX_PUSHES)) await notify(r);
    const rest = fresh.length - MAX_PUSHES;
    if (rest > 0) {
      try {
        const one = rest === 1;
        await push.send({
          title: `${rest} new account request${one ? '' : 's'}`,
          body: `${rest} more ${one ? 'person wants' : 'people want'} a streaming account. Open Requests to see ${one ? 'it' : 'them all'}.`,
          tag: 'account-requests',
          url: PUSH_URL,
        });
      } catch (err) {
        log?.warn('account request push failed', { summary: rest, error: err?.message ?? String(err) });
      }
      log?.info('account request summary push', { requests: rest });
    }
  }

  function poll() {
    polling ??= pollOnce()
      .catch((err) => log?.error('requests poll crashed', { error: err?.message ?? String(err) }))
      .finally(() => {
        polling = null;
      });
    return polling;
  }

  const delay = () => (failures ? Math.min(pollMs * 2 ** Math.min(failures, 8), MAX_BACKOFF_MS) : pollMs);
  function schedule(ms = delay()) {
    if (stopped) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      poll().finally(() => schedule());
    }, ms);
    timer.unref?.();
  }
  function pollSoon() {
    if (stopped) return;
    schedule(200);
  }

  // ---- Jellyfin lookups for the form ----------------------------------------------------------------------
  function upstream(err, step) {
    if (err instanceof RequestError) return err;
    if (err instanceof UpstreamError) {
      const who = err.service;
      if (err.kind === 'unauthorized') {
        const msg = who === 'worker' ? 'The request site refused the token. Check it in Settings.' : `${who === 'jellyfin' ? 'Jellyfin' : 'Jellyseerr'} refused the API key. Check it in Settings.`;
        return new RequestError(502, `${who}-unauthorized`, msg);
      }
      const reachable = ['timeout', 'network'].includes(err.kind);
      const code = `${who}-${reachable ? 'unreachable' : 'error'}`;
      const tail = step ? ` Stopped while ${STEP_WORDS[step] ?? step}. Retry picks up from there.` : '';
      return new RequestError(502, code, `${err.message}${tail}`);
    }
    if (err instanceof OptionsError) return new RequestError(400, 'invalid', err.message);
    if (err instanceof SealError) return new RequestError(409, 'bad-key', "This request's pickup key is broken, so the password can't be sent to it. Deny it and ask them to send a new request.");
    log?.error('requests: unexpected error', { error: err?.message ?? String(err) });
    return new RequestError(500, 'internal', 'Something went wrong on the dashboard (see the server log).');
  }

  async function cached(name, ttl, fn) {
    const c = caches[name];
    if (c && clock() - c.at < ttl && c.key === jellyfinKey()) return c.value;
    const value = await fn();
    caches[name] = { value, at: clock(), key: jellyfinKey() };
    return value;
  }
  const users = (fresh = false) => {
    if (fresh) caches.users = null;
    return cached('users', USERS_CACHE_MS, () => jellyfin().users());
  };
  const libraries = () => cached('libraries', LIBRARIES_CACHE_MS, () => jellyfin().libraries());
  const byName = (list, name) => list.find((u) => u.Name.toLowerCase() === name);

  function needJellyfin() {
    if (!jellyfinKey()) throw new RequestError(409, 'jellyfin-key', 'Add the Jellyfin API key in Settings first.');
  }

  // ---- views ----------------------------------------------------------------------------------------------
  function jobView(job) {
    if (!job) return null;
    return {
      status: job.done ? 'done' : job.error ? 'failed' : busy === job.id ? 'running' : 'started',
      outcome: job.outcome ?? null,
      username: job.username ?? null,
      userCreated: has(job, 'user-created'),
      steps: (job.steps ?? []).map((s) => ({ step: s.step, at: s.at })),
      error: job.error ? { code: job.error.code, message: job.error.message, step: job.error.step ?? null } : null,
      jellyseerr: job.jellyseerr ?? null,
      access: job.access ?? null,
      preset: job.options?.preset ?? null,
      uncertain: job.uncertainAt && !job.done ? { at: job.uncertainAt, message: uncertainMessage(job.username) } : null,
    };
  }
  function rowView(r, jobIds = new Set(store.jobIds())) {
    const job = jobIds.has(r.id) ? store.job(r.id) : null;
    return {
      id: r.id,
      name: r.name,
      username: r.username,
      contact: r.contact,
      createdAt: r.createdAt,
      state: r.state,
      answeredAt: r.answeredAt,
      pickedUp: r.pickedUp,
      pickedUpAt: r.pickedUpAt ?? null,
      canAnswer: r.state === 'pending' && !job?.done,
      job: jobView(job),
    };
  }

  // ---- approve ----------------------------------------------------------------------------------------------
  function record(job, step, extra = {}) {
    job.steps.push({ step, at: now(), ...extra });
    store.saveJob(job);
  }

  // A same-name user is ours only if it wasn't there right before the POST (its id is not in existingUserIds),
  // never signed in, and is not an admin.
  const takenMessage = (name) => `A Jellyfin user named "${name}" already exists and is not the one this dashboard made. Deny this request, or delete that user first.`;
  function candidate(list, job) {
    const found = byName(list, job.username);
    if (!found) return null;
    const ours = Array.isArray(job.existingUserIds) && !job.existingUserIds.includes(found.Id) && found.Policy?.IsAdministrator !== true && !found.LastLoginDate;
    return { found, ours };
  }
  async function adopt(job, found, pw, when) {
    await jellyfin().setPassword(found.Id, pw);
    job.userId = found.Id;
    job.creating = false;
    job.uncertainAt = null;
    caches.users = null;
    record(job, 'user-created', { userId: found.Id, adopted: true, when });
  }
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // Right after an unclear create, in the same run: list the users again (RESOLVE_TRIES times over about 5 s).
  // Ours is there -> adopt it now. Jellyfin answers and it isn't -> nothing was made. Jellyfin never answers ->
  // the create stays unclear (`creating`, `uncertainAt`) and the owner is told to look in Jellyfin first.
  async function resolveCreate(job, pw, err) {
    for (let i = 0; i < RESOLVE_TRIES; i++) {
      if (i) await sleep(resolveDelayMs);
      let list;
      try {
        list = await jellyfin().users();
      } catch {
        continue;
      }
      const c = candidate(list, job);
      if (c?.ours) {
        await adopt(job, c.found, pw, 'same-run');
        log?.warn('requests: unclear create resolved, user adopted', { request: job.id, kind: err?.kind ?? null, status: err?.status ?? null });
        return true;
      }
      job.creating = false;
      job.uncertainAt = null;
      store.saveJob(job);
      if (c) throw new RequestError(409, 'username-taken', takenMessage(job.username));
      throw err;
    }
    job.uncertainAt = now();
    store.saveJob(job);
    log?.warn('requests: create unclear and Jellyfin unreachable', { request: job.id });
    throw new RequestError(502, 'jellyfin-uncertain', uncertainMessage(job.username));
  }

  async function stepCreate(job) {
    const jf = jellyfin();
    let pw = store.readPassword(job.id);
    if (!pw) {
      pw = generatePassword();
      store.writePassword(job.id, pw);
    }
    if (job.creating) {
      // A create whose outcome Jellyfin couldn't tell us (it was unreachable): the user may exist. Never make a
      // second one: adopt it only under the rule above, refuse any other user with that name.
      const c = candidate(await users(true), job);
      if (c && !c.ours) throw new RequestError(409, 'username-taken', takenMessage(job.username));
      if (c) {
        await adopt(job, c.found, pw, 'retry');
        return;
      }
    }
    // The users that exist right before the POST: whatever appears later with this name and an id outside this
    // set can only be ours (or someone's in the same seconds, which the sign-in check then catches).
    job.existingUserIds = (await users(true)).map((x) => x.Id).filter((x) => typeof x === 'string').slice(0, 5000);
    job.creating = true;
    store.saveJob(job);
    let user;
    try {
      user = await jf.createUser(job.username, pw);
    } catch (err) {
      // Only a definite refusal (400, 401, 403, 404, 409, 422) means nothing was made: the username is checked
      // again next time. Everything else is unclear and keeps `creating`: a 5xx (Jellyfin makes the user, then
      // can fail setting its password; a proxy answers 502/504), 408, no answer, or a 2xx without a usable id.
      // The retry then uses the adopt rule above (review rounds 1-2).
      if (err instanceof UpstreamError && DEFINITE_REFUSAL.has(err.status)) {
        job.creating = false;
        store.saveJob(job);
        throw err;
      }
      if (await resolveCreate(job, pw, err)) return;
      throw err;
    }
    job.userId = user.Id;
    job.creating = false;
    job.uncertainAt = null; // a retry made the user itself: no stale "check Users" warning
    caches.users = null;
    record(job, 'user-created', { userId: user.Id });
  }

  async function stepPolicy(job) {
    const jf = jellyfin();
    const user = await jf.user(job.userId);
    await jf.setPolicy(job.userId, applyPolicy(user.Policy, job.options));
    record(job, 'policy-set');
  }

  async function stepJellyseerr(job) {
    if (!settings.apiKey('jellyseerr')) {
      job.jellyseerr = { ok: false, error: 'No Jellyseerr API key in Settings, so no request login was made. Add the key, then import the user in Jellyseerr (Users, Import Jellyfin users).' };
      record(job, 'jellyseerr-failed');
      return;
    }
    try {
      await jellyseerr().importUser(job.userId);
      job.jellyseerr = { ok: true, error: null };
      record(job, 'jellyseerr-imported');
    } catch (err) {
      const why = err instanceof UpstreamError ? err.message : 'Jellyseerr import failed.';
      job.jellyseerr = { ok: false, error: `${why} The Jellyfin account works; import the user in Jellyseerr by hand (Users, Import Jellyfin users).` };
      log?.warn('requests: jellyseerr import failed', { request: job.id, kind: err?.kind ?? null, status: err?.status ?? null });
      record(job, 'jellyseerr-failed');
    }
  }

  async function stepSeal(job, req) {
    let pw = store.readPassword(job.id);
    if (!pw) {
      // The file went missing (deleted by hand): give the user a new password first.
      pw = generatePassword();
      store.writePassword(job.id, pw);
      try {
        await jellyfin().setPassword(job.userId, pw);
      } catch (err) {
        store.deletePassword(job.id);
        throw err;
      }
    }
    const server = watchUrlFor(conf().url);
    job.sealed = await seal({ publicKey: req.pubKey, id: job.id, payload: { username: job.username, password: pw, server } });
    job.access = accessSummary(job.options, { requestsOk: job.jellyseerr?.ok === true });
    record(job, 'sealed');
  }

  async function stepPost(job) {
    try {
      await worker().approve(job.id, { sealed: job.sealed, access: job.access });
    } catch (err) {
      if (!(err instanceof UpstreamError) || err.kind !== 'conflict') throw err;
      // 409 {"error":"state","state":<current>}: already answered. By us (an earlier POST that went through) or
      // someone else? The body says; the list is asked when it doesn't.
      let state = STATES.includes(err.body?.state) ? err.body.state : null;
      if (!state) state = (await worker().list()).map(sanitizeRow).find((r) => r?.id === job.id)?.state ?? null;
      if (state !== 'approved' && state !== 'picked_up') {
        throw new RequestError(409, 'answered', `The request site says this request was already answered${state ? ` (${state})` : ''}. The Jellyfin user "${job.username}" was made; delete it in Jellyfin if it should not exist.`);
      }
    }
    job.steps.push({ step: 'posted', at: now() });
    Object.assign(job, { done: true, outcome: 'approved', error: null, sealed: undefined });
    store.saveJob(job);
    store.deletePassword(job.id);
    store.patchRequest(job.id, { state: 'approved', answeredAt: now() });
  }

  const nextStep = (job) => {
    if (!job || !has(job, 'username-checked')) return 'username-checked';
    for (const s of ['user-created', 'policy-set']) if (!has(job, s)) return s;
    if (job.options?.canRequest && !has(job, 'jellyseerr-imported') && !has(job, 'jellyseerr-failed')) return 'jellyseerr-imported';
    for (const s of ['sealed', 'posted']) if (!has(job, s)) return s;
    return null;
  };

  async function runApprove(req, existing, body) {
    let job = existing && !existing.done ? existing : null;
    const username = normalizeUsername(body?.username);
    if (!frozen(job)) {
      if (!USERNAME_RE.test(username)) throw new RequestError(400, 'username-invalid', `Username: ${USERNAME_RULE}`);
      if (!req.pubKey) throw new RequestError(409, 'bad-key', "This request has no usable pickup key, so the password can't be sent to it. Deny it and ask them to send a new request.");
      let options;
      try {
        options = resolveOptions(body, await libraries());
      } catch (err) {
        throw upstream(err, 'username-checked');
      }
      let list;
      try {
        list = await users(true);
      } catch (err) {
        throw upstream(err, 'username-checked');
      }
      if (byName(list, username)) throw new RequestError(409, 'username-taken', `The username "${username}" is already taken in Jellyfin. Pick another one.`);
      job = { id: req.id, version: 1, startedAt: now(), username, options, steps: [], creating: false, userId: null, jellyseerr: null, error: null, done: false, outcome: null };
      store.writePassword(req.id, generatePassword()); // on disk before the user exists
      record(job, 'username-checked', { username });
    } else if (username && username !== job.username) {
      throw new RequestError(409, 'username-locked', `This request already has the Jellyfin user "${job.username}". A retry keeps that name.`, jobView(job));
    }
    job.error = null;
    let step = null;
    try {
      step = nextStep(job);
      if (step === 'user-created') await stepCreate(job);
      step = nextStep(job);
      if (step === 'policy-set') await stepPolicy(job);
      step = nextStep(job);
      if (step === 'jellyseerr-imported') await stepJellyseerr(job);
      step = nextStep(job);
      if (step === 'sealed') await stepSeal(job, req);
      step = nextStep(job);
      if (step === 'posted') await stepPost(job);
    } catch (err) {
      const e = upstream(err, step);
      job.error = { code: e.code, message: e.message, step, at: now() };
      store.saveJob(job);
      log?.warn('requests: approve stopped', { request: req.id, step, code: e.code });
      e.job = jobView(job);
      throw e;
    }
    log?.info('requests: approved', { request: req.id, preset: job.options.preset, jellyseerr: job.jellyseerr?.ok ?? null });
    pollSoon();
    changed();
    return job;
  }

  function guard(id) {
    if (!isRequestId(id)) throw new RequestError(404, 'not-found', 'No such request.');
    if (!isOn()) throw new RequestError(409, 'off', `Account requests are off. ${offMessage()}`);
    if (busy) throw new RequestError(409, 'busy', busy === id ? 'Already working on this request.' : 'Another request is being answered. Try again in a moment.');
    const req = store.find(id);
    if (!req) throw new RequestError(404, 'not-found', 'No such request. The request site may have deleted it.');
    return req;
  }

  return {
    store,
    summary: summaryPart,
    poll,
    pollSoon,
    status: () => ({ ...status, checkedAt, failures, nextDelayMs: delay() }),

    start() {
      stopped = false;
      schedule(1000);
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
    },
    // Settings saved: a new address or token starts over (no backoff) with a check right away.
    settingsChanged() {
      const c = JSON.stringify(conf());
      if (c === lastConf) return;
      lastConf = c;
      failures = 0;
      caches.users = null;
      caches.libraries = null;
      setStatus(isOn() ? { state: 'pending', message: 'Checking the request site…', since: null } : { state: 'off', message: offMessage(), since: null });
      if (stopped) return;
      schedule(200);
    },

    list() {
      const ids = new Set(store.jobIds());
      return {
        enabled: isOn(),
        state: status.state,
        message: status.message,
        since: status.since,
        checkedAt,
        lastOkAt: store.lastOkAt(),
        jellyfinConfigured: Boolean(jellyfinKey()),
        jellyseerrConfigured: Boolean(settings.apiKey('jellyseerr')),
        requests: sortRows(store.requests()).map((r) => rowView(r, ids)),
      };
    },

    async libraries() {
      needJellyfin();
      try {
        return { libraries: await libraries() };
      } catch (err) {
        throw upstream(err);
      }
    },

    async checkUsername(raw) {
      const username = normalizeUsername(raw);
      if (!USERNAME_RE.test(username)) return { username, valid: false, available: null, message: USERNAME_RULE };
      if (!jellyfinKey()) return { username, valid: true, available: null, message: 'Add the Jellyfin API key in Settings to check.' };
      try {
        const taken = Boolean(byName(await users(), username));
        return { username, valid: true, available: !taken, message: taken ? 'Taken in Jellyfin' : 'Available in Jellyfin' };
      } catch (err) {
        return { username, valid: true, available: null, message: `Can't check: ${err instanceof UpstreamError ? err.message : 'Jellyfin lookup failed.'}` };
      }
    },

    async approve(id, body) {
      const req = guard(id);
      needJellyfin();
      const existing = store.job(id);
      if (existing?.done) throw new RequestError(409, 'answered', existing.outcome === 'denied' ? 'This request was already denied.' : 'This request was already approved.', jobView(existing));
      if (req.state !== 'pending' && !frozen(existing)) throw new RequestError(409, 'answered', `This request was already answered on the request site (${req.state.replace('_', ' ')}).`);
      busy = id;
      try {
        await runApprove(req, existing, body);
      } finally {
        busy = null;
      }
      return { ok: true, request: rowView(store.find(id) ?? req) };
    },

    async deny(id, body) {
      const raw = body?.note ?? '';
      if (typeof raw !== 'string') throw new RequestError(400, 'invalid', 'The note must be text.');
      const note = cleanText(raw, 10_000);
      if (note.length > NOTE_MAX) throw new RequestError(400, 'invalid', `The note can be at most ${NOTE_MAX} characters.`);
      const req = guard(id);
      const existing = store.job(id);
      if (existing?.done) throw new RequestError(409, 'answered', existing.outcome === 'denied' ? 'This request was already denied.' : 'This request was already approved.', jobView(existing));
      if (req.state !== 'pending') throw new RequestError(409, 'answered', `This request was already answered on the request site (${req.state.replace('_', ' ')}).`);
      busy = id;
      try {
        await worker().deny(id, note);
      } catch (err) {
        // 409 {"state":"denied"}: an earlier deny went through and its answer was lost. That is success.
        if (err instanceof UpstreamError && err.kind === 'conflict') {
          if (err.body?.state !== 'denied') throw new RequestError(409, 'answered', `The request site says this request was already answered${err.body?.state ? ` (${err.body.state.replace('_', ' ')})` : ''}.`);
        } else throw upstream(err);
      } finally {
        busy = null;
      }
      const job = existing ?? { id, version: 1, startedAt: now(), username: null, options: null, steps: [], creating: false, userId: null, jellyseerr: null, error: null };
      const warning = job.userId || job.creating ? `The Jellyfin user "${job.username}" from an earlier try still exists. Delete it in Jellyfin if it should not.` : null;
      Object.assign(job, { done: true, outcome: 'denied', error: null, sealed: undefined });
      record(job, 'denied');
      store.deletePassword(id);
      store.patchRequest(id, { state: 'denied', answeredAt: now() });
      log?.info('requests: denied', { request: id, withNote: Boolean(note) });
      pollSoon();
      changed();
      return { ok: true, request: rowView(store.find(id)), warning };
    },
  };
}
