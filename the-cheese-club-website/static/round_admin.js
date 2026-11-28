/* round_admin.js: round start and round times on the tournament page.
   - Admins: a "Start <round> now" button with the reason it can or can't start yet, and a schedule editor
     (how rounds start, the start time before check-in, a time per round that hasn't opened).
   - Everyone: the right wording for a round without a time ("when an admin starts it" vs "when the round before ends").
   Uses the page's own D, TID, act(), esc() and when(). Server rules: _save_schedule / _admin_open_round in main.py. */
(function () {
  const RA = { open: false, draft: null };
  const css = `
  .ra{flex:1 1 100%;display:grid;gap:10px;margin:2px 0 6px;padding:12px 14px;border:1px solid #3a3327;border-radius:10px;background:#111114}
  .ra-next{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center}
  .ra-next p{margin:0;flex:1 1 260px;color:#cfcac0;font-size:12.5px;line-height:1.5}
  .ra-next p b{color:var(--white)}
  .ra-form{display:grid;gap:10px}
  .ra-row{display:grid;grid-template-columns:minmax(110px,150px) 1fr auto;gap:8px;align-items:center}
  .ra-row>span:first-child{color:var(--white);font-weight:700;font-size:12.5px}
  .ra-row input,.ra-mode select{padding:9px 10px;border-radius:8px;border:1px solid #3a3327;background:#0c0c0e;color:var(--white);font:inherit;font-size:12.5px;min-width:0;width:100%;color-scheme:dark}
  .ra-row .ra-fixed{color:#98969a;font-size:12.5px}
  .ra-clear{background:none;border:1px solid #3a3327;color:#b3afa7;border-radius:8px;padding:8px 10px;font:inherit;font-size:12px;cursor:pointer}
  .ra-clear:hover,.ra-clear:focus-visible{border-color:var(--gold);color:var(--white)}
  .ra-mode{display:grid;gap:4px}
  .ra-mode label{color:var(--white);font-weight:700;font-size:12.5px}
  .ra-hint{margin:0;color:#98969a;font-size:12px;line-height:1.5}
  .ra-actions{display:flex;gap:8px;flex-wrap:wrap}
  .ra .btn[disabled]{opacity:.45;cursor:not-allowed}
  .ra :focus-visible{outline:2px solid var(--gold);outline-offset:2px}
  @media (max-width:560px){.ra-row{grid-template-columns:1fr auto}.ra-row>span:first-child{grid-column:1/-1}}`;
  const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);

  const S = () => (typeof D !== 'undefined' && D && D.schedule) || null;     // D is the page's data (a top-level let, not on window)
  const manual = () => (S() || {}).round_start === 'manual';
  const pad = n => String(n).padStart(2, '0');
  const local = iso => { if (!iso) return ''; const d = new Date(iso); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const iso = v => v ? new Date(v).toISOString() : null;

  /* Wording for a round that has no time, used by the page wherever it explains when a round opens. */
  window.ccAfterText = autoText => manual() ? 'when an admin starts it' : autoText;
  /* 1v1 / Team Cup: is this (pending) round waiting for an admin? */
  window.ccRoundWaits = round => { const s = S(); return !!(s && manual() && s.next && s.next.round === round && !s.next.time); };

  function nextLine(s) {
    const n = s.next; if (!n) return '';
    let text, can = n.prev_done;
    if (!n.prev_done) text = `<b>${esc(n.prev_label || 'The round before')}</b> is still being played. <b>${esc(n.label)}</b> can start once it's finished${n.time ? ` (it's planned for ${esc(when(n.time))})` : ''}.`;
    else if (n.time && new Date(n.time) > new Date()) text = `<b>${esc(n.prev_label || 'The round before')}</b> is done. <b>${esc(n.label)}</b> opens by itself ${esc(when(n.time))}, or start it now.`;
    else if (n.waiting_admin) text = `<b>${esc(n.prev_label || 'The round before')}</b> is done. <b>${esc(n.label)}</b> is waiting for you to start it.`;
    else text = `<b>${esc(n.label)}</b> is opening.`;
    return `<div class="ra-next"><p>${text}</p><button class="btn primary" type="button" data-ra="open" ${can ? '' : 'disabled'}
      data-confirm="Start ${esc(n.label)} now? Its players are notified and can press I'm ready straight away.">▶ Start ${esc(n.label)} now</button>
      <button class="btn secondary" type="button" data-ra="edit" aria-expanded="${RA.open}">🕒 ${RA.open ? 'Close schedule' : 'Edit schedule'}</button></div>`;
  }

  function freshDraft(s) {
    return { mode: s.round_start, start: local(D.tournament.starts_at),
             times: s.rounds.map(r => (s.first_is_start && r.round === 1) ? '' : local(r.time)) };
  }

  function editor(s) {
    if (!RA.draft) RA.draft = freshDraft(s);
    const d = RA.draft, auto = d.mode !== 'manual';
    const rows = s.rounds.map((r, i) => {
      let cell, clear = '';
      if (s.first_is_start && r.round === 1) cell = `<span class="ra-fixed">At the start</span>`;
      else if (r.opened) cell = `<span class="ra-fixed">Opened${r.time ? ' ' + esc(when(r.time)) : ''}</span>`;
      else {
        cell = `<input type="datetime-local" data-ra-time="${i}" value="${esc(d.times[i] || '')}" aria-label="${esc(r.label)} starts">`;
        clear = `<button class="ra-clear" type="button" data-ra="clear" data-i="${i}" aria-label="Remove the time for ${esc(r.label)}">No time</button>`;
      }
      return `<div class="ra-row"><span>${esc(r.label)}</span>${cell}${clear || '<span></span>'}</div>`;
    }).join('');
    const start = s.start_editable
      ? `<div class="ra-row"><span>Tournament start</span><input type="datetime-local" data-ra-start value="${esc(d.start)}" aria-label="Tournament start"><span></span></div>`
      : `<div class="ra-row"><span>Tournament start</span><span class="ra-fixed">${esc(when(D.tournament.started_at || D.tournament.starts_at))}${D.tournament.status === 'checkin' ? ' (fixed once check-in is open)' : ''}</span><span></span></div>`;
    return `<form class="ra-form" id="raForm">
      <div class="ra-mode"><label for="raMode">How rounds start</label>
        <select id="raMode" data-ra-mode><option value="manual" ${auto ? '' : 'selected'}>At their time, or when an admin starts them</option>
        <option value="auto" ${auto ? 'selected' : ''}>Automatically when the round before finishes</option></select></div>
      ${start}${rows}
      <p class="ra-hint">Times are in your time zone. A round with no time ${auto ? 'opens as soon as the round before it finishes' : 'waits for an admin to start it'}. A round never opens while the round before it is still being played${auto ? ' (except locked All Random rounds with a time)' : ''}. Players are notified when a time changes.</p>
      <div class="ra-actions"><button class="btn primary" type="submit">Save schedule</button><button class="btn secondary" type="button" data-ra="cancel">Cancel</button></div>
    </form>`;
  }

  /* Called from adminPanel() in tournament_detail.html */
  window.ccRoundAdmin = function () {
    const s = S(); if (!s || !D.is_admin) return '';
    const st = D.tournament.status;
    if (!['signup', 'checkin', 'live'].includes(st)) return '';
    const head = s.next ? nextLine(s)
      : `<div class="ra-next"><p>${st === 'live' ? 'Every round has started.' : `Rounds: <b>${s.round_start === 'manual' ? 'at their time, or when an admin starts them' : 'automatically when the round before finishes'}</b>.`}</p>
         <button class="btn secondary" type="button" data-ra="edit" aria-expanded="${RA.open}">🕒 ${RA.open ? 'Close schedule' : 'Edit schedule'}</button></div>`;
    return `<div class="ra" aria-label="Rounds">${head}${RA.open ? editor(s) : ''}</div>`;
  };

  document.addEventListener('input', e => {
    if (!RA.draft) return;
    const t = e.target;
    if (t.dataset.raTime !== undefined) RA.draft.times[+t.dataset.raTime] = t.value;
    else if (t.dataset.raStart !== undefined) RA.draft.start = t.value;
  });
  document.addEventListener('change', e => {
    if (RA.draft && e.target.dataset.raMode !== undefined) { RA.draft.mode = e.target.value; render(); document.getElementById('raMode')?.focus(); }
  });
  document.addEventListener('click', async e => {
    const b = e.target.closest('[data-ra]'); if (!b) return;
    const a = b.dataset.ra;
    if (a === 'edit') { RA.open = !RA.open; RA.draft = null; render(); if (RA.open) document.getElementById('raMode')?.focus(); return; }
    if (a === 'cancel') { RA.open = false; RA.draft = null; render(); return; }
    if (a === 'clear') { RA.draft.times[+b.dataset.i] = ''; render(); return; }
    if (a === 'open') {
      if (b.disabled || !confirm(b.dataset.confirm)) return;
      b.disabled = true;
      await act(`/api/tournaments/${TID}/admin`, { action: 'open_round' });
    }
  });
  document.addEventListener('submit', async e => {
    if (e.target.id !== 'raForm') return;
    e.preventDefault();
    const s = S(), d = RA.draft;
    const body = { action: 'set_schedule', round_start: d.mode,
                   times: s.rounds.map((r, i) => (r.opened || (s.first_is_start && r.round === 1)) ? null : iso(d.times[i])) };
    if (s.start_editable && d.start) body.starts_at = iso(d.start);
    const btn = e.target.querySelector('[type=submit]'); btn.disabled = true;
    await act(`/api/tournaments/${TID}/admin`, body);
    if (msg && msg.ok) { RA.open = false; RA.draft = null; render(); }
    else btn.disabled = false;
  });
})();
