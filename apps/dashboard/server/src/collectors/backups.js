// Backups: /var/lib/homelab-backup/status.json (module E: {last_ok, archive, size_bytes, ok}, written on every
// run) and the helper's last-pull. status: ok | stale | failed | none | unknown
//
// pullStatus judges the off-box copy apart from the nightly run: ok | stale (older than backup_pull_max_age_h) |
// none (no pull on record) | unknown (the helper has not answered yet, or the box is too new for a first pull to be
// due: the status folder, made by the first backup, is younger than the limit) | off (no pull expected: the key is 0).
// lastPull is the PC's last cleanly closed session, so it shows that the PC connected, not what it kept.
import fs from 'node:fs';
import path from 'node:path';
import { readJson } from '../util/fsx.js';
import { isoOrNull } from '../util/time.js';

// When the first backup made its status folder; 0 (long ago) if that can't be told.
function firstBackupMs(statusFile) {
  try {
    return fs.statSync(path.dirname(statusFile)).birthtimeMs || 0;
  } catch {
    return 0;
  }
}

function pullStatus(lastPull, maxAgeH, now, statusFile) {
  if (!maxAgeH) return 'off';
  if (lastPull === undefined) return 'unknown';
  if (lastPull === null) return now - firstBackupMs(statusFile) > maxAgeH * 3_600_000 ? 'none' : 'unknown';
  return now - Date.parse(lastPull) > maxAgeH * 3_600_000 ? 'stale' : 'ok';
}

export function collectBackups({ cfg, settings, now = Date.now(), lastPull }) {
  const maxAgeHours = settings.thresholds.backupMaxAgeH;
  const base = { maxAgeHours, lastPull: lastPull ?? null, pullStatus: pullStatus(lastPull, cfg.backupPullMaxAgeH, now, cfg.backupStatusFile) };
  const r = readJson(cfg.backupStatusFile);
  if (r.missing) return { ...base, status: 'none', lastOk: null, archive: null, sizeBytes: null, lastRunOk: null };
  if (r.error || !r.value || typeof r.value !== 'object') {
    return { ...base, status: 'unknown', error: r.error ?? 'invalid', lastOk: null, archive: null, sizeBytes: null, lastRunOk: null };
  }
  const v = r.value;
  const lastOk = isoOrNull(v.last_ok);
  const lastRunOk = typeof v.ok === 'boolean' ? v.ok : null;
  const ageHours = lastOk ? (now - Date.parse(lastOk)) / 3_600_000 : null;
  let status = 'ok';
  if (lastRunOk === false) status = 'failed';
  else if (!lastOk) status = 'none';
  else if (ageHours > maxAgeHours) status = 'stale';
  return {
    ...base,
    status,
    lastOk,
    archive: typeof v.archive === 'string' ? path.basename(v.archive) : null,
    sizeBytes: Number.isFinite(v.size_bytes) ? v.size_bytes : null,
    lastRunOk,
  };
}
