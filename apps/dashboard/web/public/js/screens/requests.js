// Account requests: the list (pending first, then answered) and one request's detail with the approve form.
// Desktop shows both side by side; the phone shows the list at #/requests and one request at #/requests/<id>.
// Every string from a request is untrusted and rendered as text (Preact text nodes), never as HTML.
import { html, Icon, Btn, Chip, Reason, useMedia, DESKTOP_QUERY, hrefFor, useId } from '../ui.js';
import { useState, useEffect, useRef } from '../../vendor/hooks.mjs';
import { fmtWhen, fmtStamp } from '../format.js';
import {
  approveBlocker,
  approveBody,
  formReducer,
  initialForm,
  normalizeUsername,
  noteProblem,
  NOTE_MAX,
  PRESETS,
  presetLine,
  QUALITY_OPTIONS,
  requestStateView,
  sortRequests,
  STEP_LABELS,
  USERNAME_RE,
  USERNAME_RULE,
} from '../requests.js';

const POLL_MS = 60000;

function StatusPanel({ data, summary }) {
  const state = data?.state ?? summary.state;
  const message = data?.message ?? summary.message;
  if (state === 'ok' || state === 'pending') return null;
  const off = state === 'off';
  return html`<div class=${`err-panel span-all${off ? ' info' : ''}`} role=${off ? 'note' : 'alert'}>
    <span class="err-title"><${Icon} name=${off ? 'info' : 'plugs'} />${off ? 'Account requests are off' : "Can't check the request site"}</span>
    <span class="text2">${message || (off ? 'Add the request site address and token in Settings.' : 'Retrying automatically.')}${!off ? ' The list below is the last copy.' : ''}</span>
    <${Btn} icon="gear-six" label="Open Settings" href="#/settings" />
  </div>`;
}

function ReqItem({ r, selected, now }) {
  const st = requestStateView(r);
  const wanted = r.username ? `wants “${r.username}”` : 'no username given';
  return html`<a class=${`req-item${selected ? ' selected' : ''}`} href=${hrefFor({ name: 'requests', id: r.id })} aria-current=${selected ? 'true' : undefined}>
    <span class="req-item-top"><b>${r.name}</b><span class="text2">${fmtWhen(r.state === 'pending' ? r.createdAt : r.answeredAt || r.createdAt, now)}</span></span>
    <span class="req-item-sub">${r.state === 'pending' ? wanted : ''}<${Chip} tone=${st.tone} icon=${st.icon} label=${st.label} spin=${st.icon === 'circle-notch'} /></span>
  </a>`;
}

function ReqList({ list, selectedId, now }) {
  const pending = list.filter((r) => r.state === 'pending');
  const answered = list.filter((r) => r.state !== 'pending');
  return html`<nav class="req-list" aria-label="Requests">
    ${pending.length ? pending.map((r) => html`<${ReqItem} key=${r.id} r=${r} selected=${r.id === selectedId} now=${now} />`) : html`<span class="empty">No one is waiting.</span>`}
    ${answered.length > 0 && html`<span class="label req-answered">Answered</span>`}
    ${answered.map((r) => html`<${ReqItem} key=${r.id} r=${r} selected=${r.id === selectedId} now=${now} />`)}
  </nav>`;
}

function Toggle({ label, checked, disabled, onChange }) {
  return html`<label class="req-row req-toggle">
    <span>${label}</span>
    <input type="checkbox" role="switch" class="switch" checked=${checked} disabled=${disabled} onChange=${(e) => onChange(e.currentTarget.checked)} />
    <span class="sr-only">${checked ? 'on' : 'off'}</span>
    <span class="switch-word" aria-hidden="true">${checked ? 'On' : 'Off'}</span>
  </label>`;
}

function UsernameField({ form, dispatch, locked, check, inputId }) {
  const u = normalizeUsername(form.username);
  let line = null;
  if (locked) line = { tone: 'info', icon: 'lock-simple', text: 'This name is already a Jellyfin user from an earlier try. A retry keeps it.' };
  else if (!u) line = { tone: 'idle', icon: 'info', text: USERNAME_RULE };
  else if (!USERNAME_RE.test(u)) line = { tone: 'warn', icon: 'warning', text: USERNAME_RULE };
  else if (!check || check.username !== u) line = { tone: 'idle', icon: 'circle-notch', text: 'Checking…', spin: true };
  else if (check.available === true) line = { tone: 'ok', icon: 'check-circle', text: check.message || 'Available in Jellyfin' };
  else if (check.available === false) line = { tone: 'fail', icon: 'x-circle', text: check.message || 'Taken in Jellyfin' };
  else line = { tone: 'warn', icon: 'warning', text: check.message || "Can't check right now" };
  return html`<div class="req-field">
    <label class="label" for=${inputId}>Username</label>
    <input class="input mono" id=${inputId} type="text" autocomplete="off" autocapitalize="none" spellcheck=${false} maxlength="40" value=${form.username} disabled=${locked}
      aria-describedby=${`${inputId}-check`} onInput=${(e) => dispatch({ type: 'username', value: e.currentTarget.value })} />
    <span class=${`req-check tc tone-${line.tone}`} id=${`${inputId}-check`} aria-live="polite"><${Icon} name=${line.icon} spin=${line.spin} />${line.text}</span>
  </div>`;
}

function Detail({ r, libs, ctx, lock, actions, now }) {
  const [form, setForm] = useState(() => initialForm(r, libs.libraries));
  const [check, setCheck] = useState(null);
  const [busy, setBusy] = useState(null); // 'approve' | 'deny'
  const [error, setError] = useState(null); // {text, job}
  const ids = { user: useId('req-user'), note: useId('req-note'), sessions: useId('req-sess'), quality: useId('req-q') };
  const dispatch = (a) => setForm((f) => formReducer(f, { ...a, libraries: libs.libraries }));
  // A new request: start the form over. The libraries arriving later only refill a preset's fields, so nothing
  // typed is lost.
  useEffect(() => {
    setForm(initialForm(r, libs.libraries));
    setError(null);
    setCheck(null);
  }, [r.id]);
  useEffect(() => dispatch({ type: 'libraries' }), [libs.libraries.length]);
  const job = r.job;
  const locked = Boolean(job && job.status !== 'done' && job.userCreated);
  const u = normalizeUsername(form.username);
  // Live "available / taken": debounced, the last answer wins.
  useEffect(() => {
    if (!r.canAnswer || locked || !USERNAME_RE.test(u)) return undefined;
    const ctl = new AbortController();
    const t = setTimeout(async () => {
      const res = await actions.checkRequestUsername(u, { signal: ctl.signal });
      if (res && !ctl.signal.aborted) setCheck(res);
    }, 350);
    return () => {
      clearTimeout(t);
      ctl.abort();
    };
  }, [u, r.id, locked, r.canAnswer]);

  const st = requestStateView(r);
  const off = ctx.paused || lock;
  const meta = [`Sent ${fmtWhen(r.createdAt, now)}`, r.contact ? `reach at ${r.contact}` : null, r.username ? `asked for “${r.username}”` : null].filter(Boolean);

  const approve = async () => {
    setBusy('approve');
    setError(null);
    const res = await actions.approveRequest(r.id, locked ? {} : approveBody(form));
    setBusy(null);
    if (!res.ok) setError({ text: res.error, job: res.job });
    else actions.loadRequests();
  };
  const deny = async () => {
    setBusy('deny');
    setError(null);
    const res = await actions.denyRequest(r.id, form.note.trim());
    setBusy(null);
    if (!res.ok) setError({ text: res.error });
    else actions.loadRequests();
  };

  const head = html`<div class="req-head">
    <h2>${r.name}</h2>
    <span class="text2">${meta.join(' · ')}</span>
    ${!r.canAnswer && html`<span><${Chip} tone=${st.tone} icon=${st.icon} label=${st.label} /></span>`}
  </div>`;
  const doneJob = job && job.status === 'done' ? job : null;

  if (!r.canAnswer) {
    return html`<section class="card req-detail" aria-label=${`Request from ${r.name}`}>
      ${head}
      ${r.answeredAt && html`<span class="text2">Answered ${fmtStamp(r.answeredAt, now)}${r.pickedUpAt ? ` · picked up ${fmtStamp(r.pickedUpAt, now)}` : ''}</span>`}
      ${doneJob?.username && html`<span>Jellyfin user <span class="mono">${doneJob.username}</span>${doneJob.access ? ` · ${doneJob.access}` : ''}</span>`}
      ${doneJob?.jellyseerr && doneJob.jellyseerr.ok === false && html`<span class="req-check tc tone-warn"><${Icon} name="warning" />${doneJob.jellyseerr.error}</span>`}
      ${r.state === 'approved' && !r.pickedUp && html`<span class="caption">They haven't opened their pickup link yet. The site deletes the request 30 days after the answer.</span>`}
    </section>`;
  }

  const blocker = approveBlocker(form, { check: locked ? null : check, busy: busy !== null, lock: off || null });
  const noteBad = noteProblem(form.note);
  const failed = error?.job ?? (job?.status === 'failed' ? job : null);
  const errText = error?.text ?? (job?.status === 'failed' ? job.error?.message : null);
  const fieldsOff = Boolean(off) || busy !== null || locked;
  return html`<section class="card req-detail" aria-label=${`Request from ${r.name}`} aria-busy=${busy ? 'true' : undefined}>
    ${head}
    <${UsernameField} form=${form} dispatch=${dispatch} locked=${locked} check=${check} inputId=${ids.user} />

    <fieldset class="req-field" disabled=${fieldsOff}>
      <legend class="label">Access level</legend>
      <div class="seg" role="radiogroup" aria-label="Access level">
        ${PRESETS.map(
          (p) => html`<label class=${`seg-opt${form.preset === p.key ? ' on' : ''}`}>
            <input type="radio" name=${`preset-${r.id}`} value=${p.key} checked=${form.preset === p.key} onChange=${() => dispatch({ type: 'preset', preset: p.key })} />
            ${form.preset === p.key && html`<${Icon} name="check" />`}${p.label}
          </label>`,
        )}
      </div>
      <span class="caption">${presetLine(form.preset)}${locked ? ' The access chosen on the first try is kept.' : ''}</span>
    </fieldset>

    <div class="req-cols">
      <fieldset class="req-field" disabled=${fieldsOff}>
        <legend class="label">Libraries</legend>
        ${libs.error && html`<span class="req-check tc tone-warn"><${Icon} name="warning" />Can't list the libraries: ${libs.error}</span>`}
        ${libs.loading && html`<span class="text2"><${Icon} name="circle-notch" spin />Loading libraries…</span>`}
        ${libs.libraries.map(
          (l) => html`<label class="req-check-row" key=${l.id}>
            <input type="checkbox" checked=${form.allLibraries || form.libraries.includes(l.id)} disabled=${form.allLibraries}
              onChange=${(e) => dispatch({ type: 'library', id: l.id, on: e.currentTarget.checked })} />${l.name}
          </label>`,
        )}
        <label class="req-check-row">
          <input type="checkbox" checked=${form.allLibraries} onChange=${(e) => dispatch({ type: 'field', field: 'allLibraries', value: e.currentTarget.checked })} />All libraries, and new ones automatically
        </label>
      </fieldset>
      <fieldset class="req-field" disabled=${fieldsOff}>
        <legend class="label">Limits</legend>
        <label class="req-row" for=${ids.quality}><span>Max quality</span>
          <select class="input req-select" id=${ids.quality} value=${form.quality} onChange=${(e) => dispatch({ type: 'field', field: 'quality', value: e.currentTarget.value })}>
            ${QUALITY_OPTIONS.map((q) => html`<option value=${q.key} selected=${form.quality === q.key}>${q.label}</option>`)}
          </select>
        </label>
        <label class="req-row" for=${ids.sessions}><span>Screens at once</span>
          <input class="input req-num" id=${ids.sessions} type="number" inputmode="numeric" min="1" max="10" value=${form.maxSessions}
            onChange=${(e) => dispatch({ type: 'field', field: 'maxSessions', value: e.currentTarget.value })} />
        </label>
        <${Toggle} label="Downloads" checked=${form.downloads} disabled=${fieldsOff} onChange=${(v) => dispatch({ type: 'field', field: 'downloads', value: v })} />
        <${Toggle} label="Can request titles" checked=${form.canRequest} disabled=${fieldsOff} onChange=${(v) => dispatch({ type: 'field', field: 'canRequest', value: v })} />
      </fieldset>
    </div>

    ${job?.uncertain &&
    html`<span class="req-check tc tone-warn" role="note"><${Icon} name="warning" />${job.uncertain.message}</span>`}
    ${errText &&
    html`<div class="err-panel" role="alert">
      <span class="err-title"><${Icon} name="warning-octagon" />${failed?.userCreated ? 'Stopped part way' : "Couldn't approve"}</span>
      <span>${errText}</span>
      ${failed?.steps?.length > 0 &&
      html`<ul class="req-steps" aria-label="Done so far">
        ${failed.steps.map((s) => html`<li key=${s.step}><${Icon} name="check" cls="tc tone-ok" />${STEP_LABELS[s.step] || s.step}</li>`)}
      </ul>`}
    </div>`}

    ${busy === 'approve' &&
    html`<div class="req-progress" role="status"><${Icon} name="circle-notch" spin />Creating the Jellyfin user, setting its access and sealing the password…</div>`}

    ${form.denying &&
    html`<div class="req-field">
      <label class="label" for=${ids.note}>Note shown on their pickup link (optional)</label>
      <input class="input" id=${ids.note} type="text" maxlength=${NOTE_MAX + 20} value=${form.note} disabled=${busy !== null || Boolean(off)}
        aria-describedby=${`${ids.note}-n`} onInput=${(e) => dispatch({ type: 'note', value: e.currentTarget.value })} />
      <span class=${`caption${noteBad ? ' tc tone-warn' : ''}`} id=${`${ids.note}-n`}>${noteBad || `${form.note.trim().length} / ${NOTE_MAX}`}</span>
    </div>`}

    <div class="req-actions">
      ${!form.denying
        ? html`<${Btn} primary lg icon="user-plus" label=${failed ? 'Retry approval' : 'Approve and create account'} busy=${busy === 'approve'} reason=${busy === 'approve' ? null : blocker} onClick=${approve} />
            <${Btn} lg icon="x" label="Deny with a note" reason=${off || (busy ? 'Working' : null)} onClick=${() => dispatch({ type: 'denying', on: true })} />`
        : html`<${Btn} lg danger icon="x-circle" label="Deny" busy=${busy === 'deny'} reason=${busy === 'deny' ? null : off || noteBad || (busy ? 'Working' : null)} onClick=${deny} />
            <${Btn} lg label="Back to approving" reason=${busy ? 'Working' : null} onClick=${() => dispatch({ type: 'denying', on: false })} />`}
    </div>
    <${Reason} text=${off} />
    <span class="caption">Approving creates the Jellyfin user with a random password. The password goes to ${r.name}'s private pickup link, encrypted so only that link can read it.</span>
  </section>`;
}

export function Requests({ view, state, ctx, actions, route }) {
  const desktop = useMedia(DESKTOP_QUERY);
  const [libs, setLibs] = useState({ libraries: [], error: null, loading: true });
  const summary = view.requests;
  const data = state.requests;
  const now = view.now;
  useEffect(() => {
    actions.loadRequests();
    let alive = true;
    actions.loadRequestLibraries().then((r) => alive && setLibs({ ...r, loading: false }));
    const t = setInterval(() => actions.loadRequests(), POLL_MS);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, []);
  // The summary's counts moved (a new request, or one answered elsewhere): reload the list.
  const counts = `${summary.pending}/${summary.answered}`;
  const firstCounts = useRef(counts);
  useEffect(() => {
    if (firstCounts.current === counts) return;
    firstCounts.current = counts;
    actions.loadRequests();
  }, [counts]);

  const list = sortRequests(data?.requests);
  const selectedId = route.id || (desktop ? (list.find((r) => r.state === 'pending') || list[0])?.id : null);
  const selected = list.find((r) => r.id === selectedId) || null;
  const pendingN = data ? list.filter((r) => r.state === 'pending').length : summary.pending;
  const answeredN = data ? list.length - pendingN : summary.answered;

  const top = html`<div class="req-top span-all">
    <span class="caption">From the request site. Checked every minute.</span>
    <span class="text2">${pendingN} waiting · ${answeredN} answered</span>
  </div>`;
  const loadErr =
    state.requestsError &&
    html`<div class="err-panel span-all" role="alert">
      <span class="err-title"><${Icon} name="plugs" />Couldn't load the requests</span>
      <span class="text2">${state.requestsError}.</span>
      <${Btn} icon="arrow-clockwise" label="Retry" onClick=${() => actions.loadRequests()} />
    </div>`;
  const loading = !data && !state.requestsError && html`<div class="req-progress" role="status"><${Icon} name="circle-notch" spin />Loading requests…</div>`;
  const detail = selected
    ? html`<${Detail} key=${selected.id} r=${selected} libs=${libs} ctx=${ctx} lock=${summary.lock} actions=${actions} now=${now} />`
    : route.id && data
      ? html`<section class="card req-detail"><span class="empty">This request is gone. The request site deletes answered requests after 30 days.</span><${Btn} label="All requests" href="#/requests" /></section>`
      : null;

  if (!desktop && route.id) {
    return html`<div class="req-page">${loadErr}${loading}${detail}</div>`;
  }
  return html`<div class="req-page">
    ${top}
    <${StatusPanel} data=${data} summary=${summary} />
    ${loadErr}${loading}
    ${data &&
    html`<div class="req-layout">
      <${ReqList} list=${list} selectedId=${desktop ? selectedId : null} now=${now} />
      ${desktop && (detail || html`<section class="card req-detail"><span class="empty">No requests yet. They show up here within a minute of being sent.</span></section>`)}
    </div>`}
  </div>`;
}
