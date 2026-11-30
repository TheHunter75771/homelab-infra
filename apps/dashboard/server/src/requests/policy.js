// Account requests (contract C3): username rules, the random password, the access presets, the Jellyfin policy
// fields they change, and the short access line the friend's pickup page shows.
import { randomInt } from 'node:crypto';

export const USERNAME_RE = /^[a-z0-9._-]{2,32}$/;
export const normalizeUsername = (value) => (typeof value === 'string' ? value.trim().toLowerCase() : '');

// No 0/O/o, 1/I/l/i: the friend may have to type it on a TV remote.
export const PASSWORD_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789';
export const PASSWORD_LENGTH = 20;

// 20 characters from the alphabet (crypto.randomInt, no modulo bias), shown in groups of 4: "Abcd-efgh-…".
export function generatePassword() {
  let out = '';
  for (let i = 0; i < PASSWORD_LENGTH; i++) {
    if (i && i % 4 === 0) out += '-';
    out += PASSWORD_ALPHABET[randomInt(PASSWORD_ALPHABET.length)];
  }
  return out;
}

// Max quality (Jellyfin RemoteClientBitrateLimit, bits per second; 0 = no cap). C3: 1080p = 20000000.
export const QUALITY = Object.freeze({ '1080p': 20_000_000, '720p': 8_000_000 });
export const PRESETS = ['family', 'friend', 'custom'];
export const MAX_SESSIONS = [1, 10];

export class OptionsError extends Error {
  constructor(message, field) {
    super(message);
    this.name = 'OptionsError';
    this.field = field;
  }
}

// The Friend preset's libraries: the ones named Movies and Shows (by name, from /Library/VirtualFolders).
const MOVIES_RE = /^(?:movies?|films?)$/i;
const SHOWS_RE = /^(?:(?:tv\s*)?shows?|tv|series)$/i;
export function friendLibraries(libraries) {
  return libraries.filter((l) => MOVIES_RE.test(l.name.trim()) || SHOWS_RE.test(l.name.trim()));
}

// body: the approve request ({preset, libraries[], allLibraries?, maxBitrate|null, maxSessions, downloads,
// canRequest}). libraries: [{id, name}] from Jellyfin. Family and Friend are fixed by the server; Custom takes
// the fields as sent. Returns the options the job keeps.
export function resolveOptions(body, libraries) {
  const preset = body?.preset;
  if (!PRESETS.includes(preset)) throw new OptionsError('preset must be family, friend or custom', 'preset');
  if (preset === 'family') {
    return { preset, allLibraries: true, libraryIds: [], libraryNames: [], maxBitrate: null, maxSessions: 4, downloads: true, canRequest: true };
  }
  if (preset === 'friend') {
    const picked = friendLibraries(libraries);
    if (!picked.length) throw new OptionsError('Jellyfin has no library named Movies or Shows. Use Custom and pick the libraries.', 'libraries');
    return {
      preset,
      allLibraries: false,
      libraryIds: picked.map((l) => l.id),
      libraryNames: picked.map((l) => l.name),
      maxBitrate: QUALITY['1080p'],
      maxSessions: 2,
      downloads: false,
      canRequest: true,
    };
  }
  const allLibraries = body.allLibraries === true;
  if (body.allLibraries !== undefined && typeof body.allLibraries !== 'boolean') throw new OptionsError('allLibraries must be true or false', 'allLibraries');
  let libraryIds = [];
  let libraryNames = [];
  if (!allLibraries) {
    if (!Array.isArray(body.libraries) || body.libraries.length === 0) throw new OptionsError('Pick at least one library.', 'libraries');
    if (body.libraries.length > 50) throw new OptionsError('Too many libraries.', 'libraries');
    const byId = new Map(libraries.map((l) => [l.id, l]));
    const ids = [...new Set(body.libraries)];
    for (const id of ids) if (typeof id !== 'string' || !byId.has(id)) throw new OptionsError('A picked library is not in Jellyfin any more. Reload and pick again.', 'libraries');
    libraryIds = ids;
    libraryNames = ids.map((id) => byId.get(id).name);
  }
  const maxBitrate = body.maxBitrate ?? null;
  if (maxBitrate !== null && (!Number.isInteger(maxBitrate) || maxBitrate < 500_000 || maxBitrate > 1_000_000_000)) {
    throw new OptionsError('maxBitrate must be null (no cap) or a whole number of bits per second', 'maxBitrate');
  }
  const maxSessions = body.maxSessions;
  if (!Number.isInteger(maxSessions) || maxSessions < MAX_SESSIONS[0] || maxSessions > MAX_SESSIONS[1]) {
    throw new OptionsError(`Screens at once must be ${MAX_SESSIONS[0]} to ${MAX_SESSIONS[1]}.`, 'maxSessions');
  }
  for (const f of ['downloads', 'canRequest']) if (typeof body[f] !== 'boolean') throw new OptionsError(`${f} must be true or false`, f);
  return { preset, allLibraries, libraryIds, libraryNames, maxBitrate, maxSessions, downloads: body.downloads, canRequest: body.canRequest };
}

// The fields this feature changes on the user's CURRENT policy (fetched from Jellyfin); everything else is kept
// as Jellyfin had it. Never admin, never remote control of other users, never content deletion.
export const POLICY_FIELDS = [
  'IsAdministrator',
  'EnableRemoteControlOfOtherUsers',
  'EnableContentDeletion',
  'EnableContentDeletionFromFolders',
  'EnableAllFolders',
  'EnabledFolders',
  'RemoteClientBitrateLimit',
  'MaxActiveSessions',
  'EnableContentDownloading',
];
export function applyPolicy(current, opts) {
  if (!current || typeof current !== 'object' || Array.isArray(current)) throw new OptionsError('Jellyfin sent no policy for the new user', 'policy');
  return {
    ...current,
    IsAdministrator: false,
    EnableRemoteControlOfOtherUsers: false,
    EnableContentDeletion: false,
    EnableContentDeletionFromFolders: [],
    EnableAllFolders: opts.allLibraries,
    EnabledFolders: opts.allLibraries ? [] : [...opts.libraryIds],
    RemoteClientBitrateLimit: opts.maxBitrate ?? 0,
    MaxActiveSessions: opts.maxSessions,
    EnableContentDownloading: opts.downloads,
  };
}

const joinAnd = (names) => (names.length <= 1 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`);
export function qualityLabel(bitrate) {
  if (bitrate === null || bitrate === undefined || bitrate === 0) return null;
  if (bitrate === QUALITY['1080p']) return '1080p';
  if (bitrate === QUALITY['720p']) return '720p';
  return `${Math.round(bitrate / 1e5) / 10} Mbps`;
}

// No control, zero-width, bidi or line-separator characters, no < or >; single spaces (the Worker's access rules).
export const accessText = (s) =>
  String(s)
    .replace(/[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff<>]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();

// "Movies and Shows · up to 1080p · up to 2 screens". requestsOk: the Jellyseerr login was made. Always 1-200
// characters that pass the Worker's rules, whatever the library names (review 6).
export function accessSummary(opts, { requestsOk = false } = {}) {
  const clean = (s) => accessText(s).slice(0, 40).trim();
  const parts = [opts.allLibraries ? 'All libraries' : joinAnd(opts.libraryNames.map(clean).filter(Boolean)) || 'Some libraries'];
  const q = qualityLabel(opts.maxBitrate);
  if (q) parts.push(`up to ${q}`);
  parts.push(`up to ${opts.maxSessions} screen${opts.maxSessions === 1 ? '' : 's'}`);
  if (opts.downloads) parts.push('downloads allowed');
  if (opts.canRequest && requestsOk) parts.push('can request titles');
  const text = accessText(parts.join(' · '));
  return text.length > 200 ? `${text.slice(0, 199)}…` : text;
}
