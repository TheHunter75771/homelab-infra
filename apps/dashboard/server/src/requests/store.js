// Local state for account requests, under <state_dir>/requests/ (0700): every file 0600 and written atomically.
//   state.json          the last copy of the request site's list, which ids were already pushed, last good poll
//   jobs/<id>.json      the approve/deny step log for one request (never the password)
//   jobs/<id>.password  the new user's password, only between "user created" and a successful approve POST
// Request ids from the request site are checked against ID_RE before they are used in a file name.
import nodeFs from 'node:fs';
import path from 'node:path';
import { readJson, writeFileAtomic, writeJsonAtomic } from '../util/fsx.js';

export const ID_RE = /^[A-Za-z0-9_-]{16,64}$/;
export const isRequestId = (v) => typeof v === 'string' && ID_RE.test(v);
const NOTIFIED_KEEP_MS = 45 * 86_400_000; // the site deletes rows after 30 days
export const NOTIFIED_MAX = 1000; // pushed-ids kept; the oldest go first (review 2)

export function createRequestStore({ dir, log, clock = () => Date.now(), fs = nodeFs }) {
  const jobsDir = path.join(dir, 'jobs');
  const stateFile = path.join(dir, 'state.json');
  for (const d of [dir, jobsDir]) {
    fs.mkdirSync(d, { recursive: true, mode: 0o700 });
    fs.chmodSync(d, 0o700);
  }

  let state = { version: 1, requests: [], notified: {}, lastOkAt: null };
  const loaded = readJson(stateFile, fs);
  if (loaded.error) {
    // Kept aside, never overwritten in place: someone may want to look at it.
    const aside = `${stateFile}.corrupt-${clock()}`;
    try {
      fs.renameSync(stateFile, aside);
    } catch {
      // nothing to move
    }
    log?.error('requests state unreadable; starting empty', { reason: loaded.error });
  } else if (loaded.value && typeof loaded.value === 'object') {
    const v = loaded.value;
    state = {
      version: 1,
      requests: Array.isArray(v.requests) ? v.requests.filter((r) => isRequestId(r?.id)) : [],
      notified: v.notified && typeof v.notified === 'object' && !Array.isArray(v.notified) ? v.notified : {},
      lastOkAt: typeof v.lastOkAt === 'string' ? v.lastOkAt : null,
    };
  }

  const save = () => writeJsonAtomic(stateFile, state, { mode: 0o600, fs });
  const jobFile = (id) => {
    if (!isRequestId(id)) throw new Error('bad request id');
    return path.join(jobsDir, `${id}.json`);
  };
  const passwordFile = (id) => {
    if (!isRequestId(id)) throw new Error('bad request id');
    return path.join(jobsDir, `${id}.password`);
  };

  return {
    dir,
    requests: () => state.requests,
    find: (id) => state.requests.find((r) => r.id === id) ?? null,
    lastOkAt: () => state.lastOkAt,
    wasNotified: (id) => Object.hasOwn(state.notified, id),

    // The site's list replaces the local copy (it is the source of truth); `notify` ids are marked pushed in the
    // same write, before any push goes out, so a restart can never push them again.
    replace(rows, { notify = [], at = new Date(clock()).toISOString() } = {}) {
      state.requests = rows;
      state.lastOkAt = at;
      for (const id of notify) state.notified[id] = at;
      const cutoff = clock() - NOTIFIED_KEEP_MS;
      const live = new Set(rows.map((r) => r.id));
      for (const [id, when] of Object.entries(state.notified)) if (!live.has(id) && Date.parse(when) < cutoff) delete state.notified[id];
      // Over the cap, the oldest go first, but never an id the site still lists (it would be pushed again).
      const ids = Object.keys(state.notified);
      if (ids.length > NOTIFIED_MAX) {
        const evictable = ids.filter((id) => !live.has(id)).sort((a, b) => (Date.parse(state.notified[a]) || 0) - (Date.parse(state.notified[b]) || 0));
        for (const id of evictable.slice(0, ids.length - NOTIFIED_MAX)) delete state.notified[id];
      }
      save();
    },
    patchRequest(id, patch) {
      const r = state.requests.find((x) => x.id === id);
      if (!r) return;
      Object.assign(r, patch);
      save();
    },

    job(id) {
      const r = readJson(jobFile(id), fs);
      return r.value && typeof r.value === 'object' ? r.value : null;
    },
    saveJob(job) {
      writeJsonAtomic(jobFile(job.id), job, { mode: 0o600, fs });
    },
    jobIds() {
      try {
        return fs
          .readdirSync(jobsDir)
          .filter((f) => f.endsWith('.json'))
          .map((f) => f.slice(0, -5))
          .filter(isRequestId);
      } catch {
        return [];
      }
    },

    readPassword(id) {
      try {
        const text = fs.readFileSync(passwordFile(id), 'utf8').trim();
        return text || null;
      } catch (err) {
        if (err.code === 'ENOENT') return null;
        throw err;
      }
    },
    writePassword(id, password) {
      writeFileAtomic(passwordFile(id), `${password}\n`, { mode: 0o600, fs });
    },
    deletePassword(id) {
      try {
        fs.unlinkSync(passwordFile(id));
      } catch (err) {
        if (err.code !== 'ENOENT') throw err;
      }
    },
    hasPassword: (id) => fs.existsSync(passwordFile(id)),
  };
}
