// Account requests (proposal docs/proposals/account-requests.md): pure helpers for the Requests screen. The
// server decides Family and Friend; these mirror its presets only to fill the form, and the server re-checks
// everything. Every string from a request (name, contact, username) is shown as text, never as HTML.

export const USERNAME_RE = /^[a-z0-9._-]{2,32}$/;
export const USERNAME_RULE = '2 to 32 characters: a-z, 0-9, dot, dash or underscore.';
export const normalizeUsername = (v) => (typeof v === 'string' ? v.trim().toLowerCase() : '');
export const NOTE_MAX = 200;

// Max quality: the value the server takes (bits per second, null = no cap).
export const QUALITY_OPTIONS = [
  { key: 'none', label: 'No cap', bitrate: null },
  { key: '1080p', label: '1080p', bitrate: 20_000_000 },
  { key: '720p', label: '720p', bitrate: 8_000_000 },
];
export const qualityKey = (bitrate) => QUALITY_OPTIONS.find((q) => q.bitrate === (bitrate ?? null))?.key ?? 'none';
export const SESSIONS = [1, 10];

const MOVIES_RE = /^(?:movies?|films?)$/i;
const SHOWS_RE = /^(?:(?:tv\s*)?shows?|tv|series)$/i;
export const friendLibraryIds = (libraries) => (libraries || []).filter((l) => MOVIES_RE.test(l.name.trim()) || SHOWS_RE.test(l.name.trim())).map((l) => l.id);

export const PRESETS = [
  { key: 'family', label: 'Family' },
  { key: 'friend', label: 'Friend' },
  { key: 'custom', label: 'Custom' },
];

// The form's fields for a preset. Custom starts from whatever is in the form.
export function presetFields(preset, libraries, from = null) {
  if (preset === 'family') return { allLibraries: true, libraries: [], quality: 'none', maxSessions: 4, downloads: true, canRequest: true };
  if (preset === 'friend') return { allLibraries: false, libraries: friendLibraryIds(libraries), quality: '1080p', maxSessions: 2, downloads: false, canRequest: true };
  return from ?? presetFields('friend', libraries);
}

export function presetLine(preset) {
  if (preset === 'family') return 'Family: every library, no quality cap, 4 screens, downloads on, can request titles.';
  if (preset === 'friend') return 'Friend: Movies and Shows, 1080p, 2 screens, no downloads, can request titles.';
  return 'Custom: set each field below.';
}

const sameSet = (a, b) => a.length === b.length && a.every((x) => b.includes(x));
// Which preset the fields match (editing a field away from a preset turns it into Custom).
export function matchPreset(f, libraries) {
  for (const key of ['family', 'friend']) {
    const p = presetFields(key, libraries);
    if (
      p.allLibraries === f.allLibraries &&
      (p.allLibraries || sameSet(p.libraries, f.libraries)) &&
      p.quality === f.quality &&
      p.maxSessions === f.maxSessions &&
      p.downloads === f.downloads &&
      p.canRequest === f.canRequest
    ) {
      return key;
    }
  }
  return 'custom';
}

export function initialForm(request, libraries) {
  const username = request?.job?.username || request?.username || '';
  return { username, preset: 'friend', ...presetFields('friend', libraries), note: '', denying: false };
}

// The detail form's reducer. Field edits re-derive the preset; picking a preset fills the fields.
export function formReducer(state, action) {
  switch (action.type) {
    case 'reset':
      return initialForm(action.request, action.libraries);
    case 'username':
      return { ...state, username: String(action.value ?? '').slice(0, 40) };
    case 'preset': {
      if (action.preset === 'custom') return { ...state, preset: 'custom' };
      return { ...state, preset: action.preset, ...presetFields(action.preset, action.libraries) };
    }
    case 'field': {
      const next = { ...state, [action.field]: action.value };
      if (action.field === 'maxSessions') next.maxSessions = Math.max(SESSIONS[0], Math.min(SESSIONS[1], Number.parseInt(action.value, 10) || SESSIONS[0]));
      return { ...next, preset: matchPreset(next, action.libraries) };
    }
    case 'library': {
      const set = new Set(state.libraries);
      if (action.on) set.add(action.id);
      else set.delete(action.id);
      const ids = (action.libraries || []).map((l) => l.id).filter((id) => set.has(id));
      const next = { ...state, libraries: ids };
      return { ...next, preset: matchPreset(next, action.libraries) };
    }
    case 'libraries':
      // The library list arrived or changed: a preset takes its libraries from it; Custom keeps what was picked.
      return state.preset === 'custom' ? state : { ...state, ...presetFields(state.preset, action.libraries) };
    case 'note':
      return { ...state, note: String(action.value ?? '') };
    case 'denying':
      return { ...state, denying: Boolean(action.on) };
    default:
      return state;
  }
}

// POST /api/requests/:id/approve body.
export function approveBody(f) {
  const body = { username: normalizeUsername(f.username), preset: f.preset };
  if (f.preset !== 'custom') return body;
  return {
    ...body,
    allLibraries: f.allLibraries,
    libraries: f.allLibraries ? [] : [...f.libraries],
    maxBitrate: QUALITY_OPTIONS.find((q) => q.key === f.quality)?.bitrate ?? null,
    maxSessions: f.maxSessions,
    downloads: f.downloads,
    canRequest: f.canRequest,
  };
}

// Why Approve is off, or null.
export function approveBlocker(f, { check, busy, lock } = {}) {
  if (lock) return lock;
  if (busy) return 'Working';
  const u = normalizeUsername(f.username);
  if (!USERNAME_RE.test(u)) return USERNAME_RULE;
  if (check && check.username === u && check.available === false) return 'That username is taken';
  if (f.preset === 'custom' && !f.allLibraries && !f.libraries.length) return 'Pick at least one library';
  return null;
}

export function noteProblem(note) {
  return note.trim().length > NOTE_MAX ? `At most ${NOTE_MAX} characters (${note.trim().length} now).` : null;
}

// Status: a word and an icon as well as a colour.
export function requestStateView(r) {
  const job = r?.job;
  if (r?.state === 'pending') {
    if (job?.status === 'failed') return { label: 'Stopped · retry', tone: 'fail', icon: 'warning-octagon' };
    if (job?.status === 'running') return { label: 'Working', tone: 'info', icon: 'circle-notch' };
    return { label: 'Waiting', tone: 'warn', icon: 'hourglass' };
  }
  if (r?.state === 'approved') return r.pickedUp ? { label: 'Approved · picked up', tone: 'ok', icon: 'check-circle' } : { label: 'Approved · not picked up yet', tone: 'ok', icon: 'check' };
  if (r?.state === 'picked_up') return { label: 'Approved · picked up', tone: 'ok', icon: 'check-circle' };
  if (r?.state === 'denied') return { label: 'Denied', tone: 'idle', icon: 'x-circle' };
  return { label: 'Unknown', tone: 'idle', icon: 'question' };
}

// Pending first (newest first), then answered (most recently answered first).
export function sortRequests(list) {
  const t = (r) => Date.parse((r.state === 'pending' ? r.createdAt : r.answeredAt || r.createdAt) || '') || 0;
  return [...(Array.isArray(list) ? list : [])].sort((a, b) => (a.state === 'pending') !== (b.state === 'pending') ? (a.state === 'pending' ? -1 : 1) : t(b) - t(a));
}

export const STEP_LABELS = {
  'username-checked': 'Username checked',
  'user-created': 'Jellyfin user created',
  'policy-set': 'Permissions set',
  'jellyseerr-imported': 'Jellyseerr login made',
  'jellyseerr-failed': 'Jellyseerr login not made',
  sealed: 'Password sealed for the pickup link',
  posted: 'Answer sent to the request site',
  denied: 'Denied',
};

// The summary's `requests` part (counts and the poller's state). Old servers have none.
export function requestsSummary(s) {
  const r = s?.requests && typeof s.requests === 'object' ? s.requests : null;
  const remote = s?.access === 'remote';
  return {
    available: Boolean(r),
    enabled: Boolean(r?.enabled),
    state: typeof r?.state === 'string' ? r.state : 'off',
    message: typeof r?.message === 'string' ? r.message : null,
    pending: Number.isInteger(r?.pending) ? r.pending : 0,
    answered: Number.isInteger(r?.answered) ? r.answered : 0,
    lock: remote ? 'Only available on the tailnet' : typeof r?.lock === 'string' && r.lock ? r.lock : null,
  };
}

export const pendingLabel = (n) => `${n} waiting`;

// Where friends sign in (the server derives the same, CONTRACTS §11.8.1): "watch." + the site host without a
// leading "www.", path /watch. null for anything that isn't an https address.
export function watchUrlFor(siteUrl) {
  try {
    const u = new URL(String(siteUrl || ''));
    if (u.protocol !== 'https:' || !u.hostname) return null;
    return `https://watch.${u.hostname.replace(/^www\./i, '')}/watch`;
  } catch {
    return null;
  }
}
