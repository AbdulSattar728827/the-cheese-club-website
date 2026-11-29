/* match_room.js: your running queue match on the Queue page - every step you can do in the Discord thread.
   Team sizes (uneven queues), captain coin flip and pick order, the draft, replacing a captain, confirming or swapping
   teams, the 1v1 map veto (with Skip Map Ban), civ bans, civ picks, lock-in, start and the result.
   Data: GET /api/me/match (queue_room.py decides what you may see). Steps: POST /api/me/match/action; the bot applies
   them with the same rules as the Discord buttons, and the Discord thread updates too.
   Used by queue.html: ccMatchRoom.attach(element, onEnd) and ccMatchRoom.active(). */
(function () {
  const S = { data: null, civs: [], el: null, onEnd: null, timer: null, busy: false, msg: null, seen: false, key: '',
              sel: { stage: '', bans: [], pick: null, swapA: '', swapB: '', cap: {} } };
  const E = s => ccEsc(s == null ? '' : String(s));
  const TEAM_DOT = ['🔴', '🔵'];

  const css = `
  .mr{display:grid;gap:14px;margin:0 0 16px;padding:18px;border:1px solid #4a3d22;border-radius:14px;background:linear-gradient(180deg,#17150f,#111114)}
  .mr-head{display:flex;flex-wrap:wrap;gap:10px 16px;align-items:center;justify-content:space-between}
  .mr-head h2{margin:0;font-size:20px;color:var(--white);display:flex;gap:10px;align-items:center}
  .mr-head h2 i{width:10px;height:10px;border-radius:50%;background:#3ecf6e;box-shadow:0 0 0 4px rgba(62,207,110,.18)}
  .mr-head a{color:var(--gold);font-weight:700;font-size:13px;text-decoration:none}
  .mr-head a:hover,.mr-head a:focus-visible{text-decoration:underline}
  .mr-steps{display:flex;flex-wrap:wrap;gap:6px;margin:0;padding:0;list-style:none}
  .mr-steps li{font-size:11.5px;font-weight:700;letter-spacing:.02em;padding:5px 10px;border-radius:999px;border:1px solid #3a3327;color:#8e8a82}
  .mr-steps li.done{color:#c9c4ba;border-color:#4a4030}
  .mr-steps li.now{color:#17130b;background:var(--gold);border-color:var(--gold)}
  .mr-box{display:grid;gap:10px;padding:14px;border-radius:12px;background:#0d0d10;border:1px solid #2c2a26}
  .mr-box h3{margin:0;font-size:15px;color:var(--white)}
  .mr-box p{margin:0;color:#cfcac0;font-size:13.5px;line-height:1.55}
  .mr-box p b{color:var(--white)}
  .mr-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  .mr-msg{padding:10px 12px;border-radius:10px;font-size:13px;font-weight:600}
  .mr-msg.ok{background:rgba(62,207,110,.12);color:#9ee6b4;border:1px solid rgba(62,207,110,.35)}
  .mr-msg.err{background:rgba(230,80,80,.12);color:#f3a7a7;border:1px solid rgba(230,80,80,.35)}
  .mr-msg.work{background:#16161a;color:#cfcac0;border:1px solid #2c2a26}
  .mr-pending{border-color:#6b5726;background:#1a160c}
  .mr-teams{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}
  .mr-team{padding:10px 12px;border-radius:10px;background:#141418;border:1px solid #2c2a26}
  .mr-team.mine{border-color:#6b5726}
  .mr-team h4{margin:0 0 6px;font-size:13px;color:var(--white);display:flex;gap:6px;align-items:center}
  .mr-team h4 em{margin-left:auto;font-style:normal;font-size:11px;color:var(--gold)}
  .mr-pl{display:flex;justify-content:space-between;gap:8px;padding:5px 0;border-top:1px solid #1f1e1b;font-size:13px;color:#d8d3c9}
  .mr-pl:first-of-type{border-top:0}
  .mr-pl.me{color:var(--gold);font-weight:700}
  .mr-pl small{color:#8e8a82}
  .mr-pick{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
  .mr-pbtn{display:flex;flex-direction:column;align-items:flex-start;gap:2px;padding:10px 12px;border-radius:10px;border:1px solid #3a3327;background:#141418;color:var(--white);font:inherit;font-size:13.5px;font-weight:700;cursor:pointer;text-align:left}
  .mr-pbtn small{font-weight:500;color:#9e9a92;font-size:11.5px}
  .mr-pbtn:hover:not([disabled]),.mr-pbtn:focus-visible{border-color:var(--gold)}
  .mr-pbtn[aria-pressed="true"]{border-color:var(--gold);background:#2a2210}
  .mr-pbtn[disabled]{opacity:.38;cursor:not-allowed}
  .mr-civs{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:6px;max-height:340px;overflow:auto;padding:2px}
  .mr-civ{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:9px;border:1px solid #2f2c27;background:#141418;color:#e8e3d9;font:inherit;font-size:12.5px;cursor:pointer;text-align:left;min-height:40px}
  .mr-civ img{width:22px;height:15px;object-fit:cover;border-radius:2px;flex:none}
  .mr-civ:hover:not([disabled]),.mr-civ:focus-visible{border-color:var(--gold)}
  .mr-civ[aria-pressed="true"]{border-color:var(--gold);background:#2a2210;color:var(--white);font-weight:700}
  .mr-civ[disabled]{opacity:.32;cursor:not-allowed;text-decoration:line-through}
  .mr-chips{display:flex;flex-wrap:wrap;gap:6px}
  .mr-chip{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;background:#1c1b18;border:1px solid #34302a;font-size:12px;color:#d8d3c9}
  .mr-chip img{width:18px;height:12px;object-fit:cover;border-radius:2px}
  .mr-chip.ban{text-decoration:line-through;color:#a29e95}
  .mr select{padding:9px 10px;border-radius:8px;border:1px solid #3a3327;background:#0c0c0e;color:var(--white);font:inherit;font-size:13px;min-width:0;max-width:100%;color-scheme:dark}
  .mr .btn{font-family:inherit;cursor:pointer}
  .mr .btn.primary{background:var(--gold);border:1px solid var(--gold);color:#211808}
  .mr .btn.secondary{background:transparent;border:1px solid #4a4335;color:#eee}
  .mr .btn.secondary:hover:not([disabled]),.mr .btn.secondary:focus-visible{background:#1f1c16;border-color:var(--gold);color:var(--white)}
  .mr .btn.danger{background:#4a1f1b;border:1px solid #8a3a32;color:#ffd8d2}
  .mr .btn.danger:hover:not([disabled]),.mr .btn.danger:focus-visible{background:#5d2722}
  .mr .btn[disabled]{opacity:.45;cursor:not-allowed}
  .mr :focus-visible{outline:2px solid var(--gold);outline-offset:2px}
  .mr-foot{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;align-items:center}
  .mr-foot small{color:#8e8a82;font-size:12px}
  .mr-wait{display:inline-flex;align-items:center;gap:8px;color:#a8a39a;font-size:13px}
  .mr-wait i{width:8px;height:8px;border-radius:50%;background:var(--gold);animation:mrPulse 1.3s infinite}
  @keyframes mrPulse{50%{opacity:.25}}
  @media (prefers-reduced-motion:reduce){.mr-wait i{animation:none}}
  @media (max-width:560px){.mr{padding:14px}.mr-head h2{font-size:17px}.mr-civs{grid-template-columns:repeat(auto-fill,minmax(130px,1fr))}}`;
  const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);

  /* ── data ───────────────────────────────────────────────────────────── */
  async function load() {
    let d;
    try {
      const r = await fetch('/api/me/match' + (S.adminId ? '?id=' + encodeURIComponent(S.adminId) : ''), { credentials: 'same-origin' });
      if (!r.ok) return;
      d = await r.json();
    } catch (e) { return }
    if (!d.match) {
      const had = S.seen; S.data = null; S.loaded = true;
      if (had) { stop(); if (S.onEnd) S.onEnd('Your match has ended. Check the Discord thread for the result.'); return }
      render(); return;
    }
    S.seen = true; S.civs = d.civs || S.civs;
    const key = JSON.stringify(d.match);
    if (key === S.key && !S.dirty) return;
    S.key = key; S.dirty = false; S.data = d.match;
    if (S.sel.stage !== stageKey()) {
      S.sel = { stage: stageKey(), bans: [], pick: null, swapA: '', swapB: '', cap: {} };
      if (S.msg && S.msg.kind !== 'work' && Date.now() - (S.msgAt || 0) > 4000) S.msg = null;   // an old step's message
    }
    render();
  }
  function stageKey() { const m = S.data; return m ? `${m.match_id}:${m.phase}:${m.stage}` : '' }
  function stop() { if (S.timer) clearInterval(S.timer); S.timer = null }
  function userBusy() {                                   // don't redraw under someone's fingers
    const a = document.activeElement;
    return S.busy || (a && S.el && S.el.contains(a) && a.tagName === 'SELECT');
  }

  async function send(action, body, working) {
    if (S.busy || !S.data) return;
    S.busy = true; S.msg = { kind: 'work', text: working || 'Sending to the bot…' }; render();
    try {
      const r = await fetch('/api/me/match/action', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ action, match_id: S.data.match_id }, body || {})) });
      let j = {}; try { j = await r.json() } catch (e) {}
      S.msg = r.ok ? { kind: 'ok', text: j.message || 'Done.' } : { kind: 'err', text: j.detail || 'That didn\'t work. Try again, or use the Discord thread.' };
      S.msgAt = Date.now();
    } catch (e) { S.msg = { kind: 'err', text: 'Couldn\'t reach the website. Check your connection.' } }
    S.busy = false; S.dirty = true; await load(); render();
  }

  /* ── pieces ─────────────────────────────────────────────────────────── */
  const btn = (cls, label, act, data, dis) =>
    `<button class="btn ${cls}" type="button" data-mr="${act}" ${Object.entries(data || {}).map(([k, v]) => `data-${k}="${E(v)}"`).join(' ')} ${dis || S.busy ? 'disabled' : ''}>${label}</button>`;
  const wait = t => `<span class="mr-wait"><i aria-hidden="true"></i>${t}</span>`;
  const flagImg = c => { const f = civFlag(c); return f && f.startsWith('<img') ? f : '' };
  const civChip = (c, ban) => `<span class="mr-chip ${ban ? 'ban' : ''}">${flagImg(c)}${E(c)}</span>`;

  function steps(m) {
    const team = !m.one_v_one;
    const list = team ? [...(m.queue_type && /^(\d)v(\d)$/.test(m.queue_type) && m.queue_type[0] !== m.queue_type[2] ? [['team_size', 'Team sizes']] : []),
      ['flip', 'Coin flip'], ['draft', 'Draft'], ['confirm', 'Teams'], ['civ_ban', 'Civ bans'], ['civ_select', 'Civ picks'], ['play', 'Play']]
      : [['map_veto_coinflip', 'Map coin flip'], ['map_veto', 'Map bans'], ['civ_ban', 'Civ bans'], ['civ_select', 'Civ picks'], ['play', 'Play']];
    let now = m.stage === 'room' ? m.phase : m.stage;
    if (now === 'first_pick') now = 'flip';
    if (now === 'pre_match' || now === 'in_match') now = 'play';
    const idx = list.findIndex(s => s[0] === now);
    return `<ol class="mr-steps" aria-label="Match steps">${list.map((s, i) => `<li class="${i < idx ? 'done' : i === idx ? 'now' : ''}" ${i === idx ? 'aria-current="step"' : ''}>${i < idx ? '✓ ' : ''}${s[1]}</li>`).join('')}</ol>`;
  }

  function teamsBlock(m, showPool, picks) {
    const R = m.room;
    const civOf = (team, i) => { if (!picks || !R || !R.teams) return null; const T = R.teams.find(t => t.team === team); return (T && T.players[i]) || null };   // same order as the bot's team list
    const col = T => `<section class="mr-team ${T.mine ? 'mine' : ''}" aria-label="Team ${T.team}"><h4><span aria-hidden="true">${TEAM_DOT[T.team - 1]}</span>Team ${T.team}${T.mine ? '<em>Your team</em>' : ''}</h4>${
      T.players.map((p, i) => { const c = civOf(T.team, i); return `<div class="mr-pl ${p.me ? 'me' : ''}"><span>${p.captain ? '<span title="Captain" aria-label="Captain">⭐</span> ' : ''}${p.me ? 'You' : E(p.name)}</span><small>${
        c ? (c.civ ? `${flagImg(c.civ)} ${E(c.civ)}` : c.picked ? '✓ picked' : '…') : p.elo ? E(p.elo) : ''}</small></div>` }).join('') || '<small style="color:#8e8a82">—</small>'}</section>`;
    const pool = showPool && m.pool.length ? `<section class="mr-team" aria-label="Still to be picked"><h4>⏳ Still to be picked</h4>${m.pool.map(p => `<div class="mr-pl ${p.me ? 'me' : ''}"><span>${p.me ? 'You' : E(p.name)}</span><small>${p.elo ? E(p.elo) : ''}</small></div>`).join('')}</section>` : '';
    return `<p style="margin:0;color:#8e8a82;font-size:12px">⭐ = captain${m.teams.some(t => t.players.some(p => p.elo)) ? ' · numbers are AoE4World ratings' : ''}</p><div class="mr-teams">${m.teams.map(col).join('')}${pool}</div>`;
  }

  function pendingBlock(m) {
    const P = m.pending; if (!P) return '';
    const capOther = m.my_captain_team && !P.my_side, adm = m.admin;
    const what = { cancel: 'cancel this match', skip_bans: 'skip the civ bans', skip_map: 'skip the map ban (a random map is drawn)' }[P.action];
    const act = { cancel: 'cancel', skip_bans: 'skip_bans', skip_map: 'skip_map_ban' }[P.action];
    let body;
    if (P.action === 'victory') {
      const mine = m.my_team, iWon = P.winner_team === mine;
      if (P.by_me) body = `<p>You reported ${iWon ? 'a win' : 'a loss'}. Waiting for the other captain to confirm, here or in Discord.</p><div class="mr-row">${btn('secondary', 'Withdraw', 'victory', { w: P.winner_team })}</div>`;
      else if (capOther) body = `<p><b>${E(P.by)}</b> says ${iWon ? 'your team won' : 'their team won'}. Is that right?</p><div class="mr-row">${btn('primary', '✓ Yes, confirm', 'victory', { w: P.winner_team })}${btn('danger', '✗ No, we ' + (iWon ? 'lost' : 'won'), 'victory', { w: P.winner_team === 1 ? 2 : 1 })}</div>`;
      else body = `<p><b>${E(P.by)}</b> reported Team ${P.winner_team} as the winner. ${P.my_side ? 'Waiting for the other captain to confirm.' : 'Your captain confirms it.'}</p>`;
    } else {
      if (P.by_me) body = `<p>You asked to ${what}. Waiting for the other ${m.one_v_one ? 'player' : 'captain'} to agree.</p><div class="mr-row">${btn('secondary', 'Withdraw', act)}</div>`;
      else if (capOther) body = `<p><b>${E(P.by)}</b> wants to ${what}. Do you agree?</p><div class="mr-row">${btn(P.action === 'cancel' ? 'danger' : 'primary', '✓ Agree', act)}</div>`;
      else if (adm) body = `<p><b>${E(P.by)}</b> wants to ${what}.</p><div class="mr-row">${btn('primary', 'Do it now (admin)', act)}</div>`;
      else body = `<p><b>${E(P.by)}</b> wants to ${what}. ${P.my_side ? 'Waiting for the other side.' : 'Your captain decides.'}</p>`;
    }
    return `<div class="mr-box mr-pending" role="status"><h3>⏳ Waiting for a confirmation</h3>${body}</div>`;
  }

  function captainChange(m) {
    const C = m.captain_change; if (!C || !Object.keys(C).length) return '';
    return Object.entries(C).map(([team, opts]) => opts.length ? `<div class="mr-row"><label for="mrCap${team}" style="font-size:12.5px;color:#cfcac0">Replace Team ${team}'s captain with</label>
      <select id="mrCap${team}" data-mrsel="cap" data-team="${team}"><option value="">Choose a player…</option>${opts.map(p => `<option value="${E(p.id)}" ${S.sel.cap[team] === p.id ? 'selected' : ''}>${E(p.name)}${p.elo ? ' · ' + E(p.elo) : ''}</option>`).join('')}</select>
      ${btn('secondary', 'Make captain', 'change_captain', { team }, !S.sel.cap[team])}</div>` : '').join('');
  }

  function civGrid(list, mode, unavailable, chosen) {
    const un = new Set(unavailable || []);
    return `<div class="mr-civs" role="group" aria-label="${mode === 'ban' ? 'Civilizations to ban' : 'Civilizations'}">${list.map(c => {
      const on = mode === 'ban' ? chosen.includes(c) : chosen === c;
      return `<button type="button" class="mr-civ" data-mrciv="${E(c)}" data-mode="${mode}" aria-pressed="${on}" ${un.has(c) ? 'disabled title="Not available to you"' : ''}>${flagImg(c)}<span>${E(c)}</span></button>`;
    }).join('')}</div>`;
  }

  /* ── steps before the civs ──────────────────────────────────────────── */
  function draftStage(m) {
    if (m.stage === 'team_size') {
      const z = m.sizes || { big: '?', small: '?' };
      let body;
      if (m.admin) body = `<p>Choose for the captains: which team takes the <b>${z.big}</b>-player side?</p><div class="mr-row">${btn('primary', `🔴 Team 1 takes ${z.big}`, 'team_size', { big: 1, team: 1 })}${btn('primary', `🔵 Team 2 takes ${z.big}`, 'team_size', { big: 1, team: 2 })}</div>`;
      else if (m.can_act) body = `<p>This is an uneven queue. Choose your team's size: the first captain to choose decides.</p><div class="mr-row">${btn('primary', `Take the team of ${z.big}`, 'team_size', { big: 1 })}${btn('secondary', `Take the team of ${z.small}`, 'team_size', { big: 0 })}</div>`;
      else body = `<p>${wait('The captains are choosing which team takes the bigger side.')}</p>`;
      return `<div class="mr-box"><h3>⚖️ Team sizes</h3>${body}</div>`;
    }
    if (m.stage === 'flip') {
      const body = m.can_act ? `<p>${m.flipper_me ? 'You flip' : `Flip for <b>${E(m.flipper)}</b>`}: call it. The winner chooses first or second pick.</p><div class="mr-row">${btn('primary', '🪙 Heads', 'draft_flip', { choice: 'heads' })}${btn('primary', '🪙 Tails', 'draft_flip', { choice: 'tails' })}</div>`
        : `<p>${wait(`<b>${E(m.flipper)}</b> is flipping the coin. The winner chooses first or second pick.`)}</p>`;
      return `<div class="mr-box"><h3>🪙 Coin flip</h3>${body}${captainChange(m)}</div>`;
    }
    if (m.stage === 'first_pick') {
      const body = m.can_act ? `<p>${m.winner_me ? '<b>You won the flip!</b>' : `<b>${E(m.winner)}</b> won the flip.`} Choose the pick order:</p><div class="mr-row">${btn('primary', '⚡ First pick', 'first_pick', { order: 'first' })}${btn('secondary', '🛡️ Second pick', 'first_pick', { order: 'second' })}</div>`
        : `<p>${wait(`<b>${E(m.winner)}</b> won the flip and is choosing the pick order.`)}</p>`;
      return `<div class="mr-box"><h3>🪙 Coin flip</h3>${body}</div>`;
    }
    if (m.stage === 'draft') {
      const order = m.upcoming && m.upcoming.length ? `<div class="mr-chips" aria-label="Pick order">${m.upcoming.map((t, i) => `<span class="mr-chip" ${i === 0 ? 'style="border-color:var(--gold);color:var(--white)"' : ''}>${i === 0 ? 'Now: ' : ''}${TEAM_DOT[t - 1]} Team ${t}</span>`).join('')}</div>` : '';
      const body = m.can_act ? `<p>${m.picker_me ? '<b>Your pick!</b>' : `Pick for <b>${E(m.picker)}</b> (Team ${m.picker_team}).`} Choose a player:</p>
        <div class="mr-pick">${m.pool.map(p => `<button type="button" class="mr-pbtn" data-mr="draft_pick" data-player="${E(p.id)}" ${S.busy ? 'disabled' : ''}>${E(p.name)}<small>${p.elo ? 'Rating ' + E(p.elo) : 'No rating'}</small></button>`).join('')}</div>`
        : `<p>${wait(`<b>${E(m.picker)}</b> (Team ${m.picker_team}) is picking.`)}</p>`;
      return `<div class="mr-box"><h3>🎯 Draft</h3>${order}${body}${captainChange(m)}</div>`;
    }
    if (m.stage === 'confirm') {
      if (!m.can_act) return `<div class="mr-box"><h3>✅ Teams</h3><p>${wait('The captains are confirming the teams.')}</p></div>`;
      const [T1, T2] = m.teams;
      const opt = (T, v) => T.players.map(p => `<option value="${E(p.id)}" ${v === p.id ? 'selected' : ''}>${E(p.name)}${p.captain ? ' ⭐' : ''}</option>`).join('');
      return `<div class="mr-box"><h3>✅ Teams are drafted</h3><p>Confirm the teams to go on to civ bans, or swap two players first. Swapping a captain keeps the captaincy with the team.</p>
        <div class="mr-row">${btn('primary', '✅ Confirm teams', 'teams_confirm')}</div>
        <div class="mr-row"><select data-mrsel="swapA" aria-label="Player from Team 1"><option value="">Team 1 player…</option>${opt(T1, S.sel.swapA)}</select><span aria-hidden="true">⇄</span>
        <select data-mrsel="swapB" aria-label="Player from Team 2"><option value="">Team 2 player…</option>${opt(T2, S.sel.swapB)}</select>${btn('secondary', '🔄 Swap', 'swap', {}, !(S.sel.swapA && S.sel.swapB))}</div></div>`;
    }
    return `<div class="mr-box"><p>${wait('Setting up the match…')}</p></div>`;
  }

  /* ── map veto, civs, start, result (shared with the tournament room's data) ── */
  function roomStage(m) {
    const R = m.room; if (!R) return `<div class="mr-box"><p>${wait('Loading…')}</p></div>`;
    const ph = R.phase, out = [];
    if (m.admin && R.spectator) {
      const lbl = { map_veto_coinflip: 'Map coin flip', map_veto: 'Map bans', civ_ban: 'Civ bans', civ_select: 'Civ picks', pre_match: 'Ready to start', in_match: 'Game in progress' }[ph] || ph;
      let ctl = '';
      if (m.can_skip_map) ctl += btn('secondary', '⏭️ Skip Map Ban (admin)', 'skip_map_ban');
      if (ph === 'civ_ban') ctl += btn('secondary', '⏭️ Skip civ bans (admin)', 'skip_bans');
      if (ph === 'civ_select' && R.admin) R.admin.teams.forEach(t => { ctl += btn('secondary', `🔒 Lock Team ${t.team} civs`, 'civ_lock', { team: t.team }, t.locked || !t.all_picked) });
      if (ph === 'pre_match') ctl += btn('primary', '⚔️ Start match', 'start');
      if (ph === 'in_match') ctl += btn('primary', '🏆 Team 1 won', 'victory', { w: 1 }) + btn('primary', '🏆 Team 2 won', 'victory', { w: 2 });
      return `<div class="mr-box"><h3>🛠️ Watching as an admin · ${E(lbl)}</h3><p>You see the controls, not the hidden bans or picks.</p><div class="mr-row">${ctl || '<small style="color:#8e8a82">Nothing to do at this step.</small>'}</div></div>`;
    }
    const asked = a => m.pending && m.pending.action === a;          // a request is waiting: answer it in the box above
    const skipMap = m.can_skip_map && !asked('skip_map') ? btn('secondary', '⏭️ Skip Map Ban', 'skip_map_ban') : '';
    if (ph === 'map_veto_coinflip') {
      const F = R.flip;
      let body;
      if (!F.winner) body = F.flipper_me ? `<p>You flip the coin. The winner chooses to ban first or second.</p><div class="mr-row">${btn('primary', '🪙 Heads', 'veto_flip', { choice: 'heads' })}${btn('primary', '🪙 Tails', 'veto_flip', { choice: 'tails' })}${skipMap}</div>`
        : `<p>${wait(`<b>${E(F.flipper)}</b> is flipping the coin.`)}</p><div class="mr-row">${skipMap}</div>`;
      else body = F.winner_me ? `<p><b>You won the flip!</b> Choose your map ban order:</p><div class="mr-row">${btn('primary', '🥇 Ban first', 'veto_order', { order: 'first' })}${btn('secondary', '🥈 Ban second', 'veto_order', { order: 'second' })}${skipMap}</div>`
        : `<p>${wait(`<b>${E(F.winner)}</b> won the flip and is choosing the ban order.`)}</p><div class="mr-row">${skipMap}</div>`;
      out.push(`<div class="mr-box"><h3>🗺️ Map veto: coin flip</h3>${body}<p style="font-size:12px;color:#8e8a82">Skip Map Ban: if both of you agree, a random map is drawn and you go straight to civ bans.</p></div>`);
    } else if (ph === 'map_veto') {
      const M = R.map;
      const banned = M.bans.length ? `<div class="mr-chips" aria-label="Banned maps">${M.bans.map(b => `<span class="mr-chip ban">${E(b.map)}<small>by ${E(b.by)}</small></span>`).join('')}</div>` : '';
      const body = M.banner_me ? `<p><b>Your turn to ban a map.</b></p><div class="mr-pick">${M.pool.map(x => `<button type="button" class="mr-pbtn" data-mr="veto_ban" data-map="${E(x)}" ${S.busy ? 'disabled' : ''}>🚫 ${E(x)}</button>`).join('')}</div>`
        : `<p>${wait(`<b>${E(M.banner || 'Your opponent')}</b> is banning a map.`)}</p><div class="mr-chips" aria-label="Maps left">${M.pool.map(x => `<span class="mr-chip">${E(x)}</span>`).join('')}</div>`;
      out.push(`<div class="mr-box"><h3>🗺️ Map veto</h3>${body}${banned}<div class="mr-row">${skipMap}</div></div>`);
    } else if (ph === 'civ_ban') {
      const C = R.civ, n = C.ban_count, list = S.civs.filter(c => c !== 'Random');
      let body;
      if (R.captain && !C.my_ban_locked) {
        body = `<p>Ban <b>${n}</b> civ${n > 1 ? 's' : ''} the other ${m.one_v_one ? 'player' : 'team'} can't pick. Bans stay hidden until both sides lock in. <b>${S.sel.bans.length}/${n}</b> chosen.</p>
          ${civGrid(list, 'ban', [], S.sel.bans)}<div class="mr-row">${btn('primary', `🔒 Lock in ban${n > 1 ? 's' : ''}`, 'civ_ban', {}, S.sel.bans.length !== n)}${asked('skip_bans') ? '' : btn('secondary', '⏭️ Skip bans', 'skip_bans')}</div>`;
      } else if (R.captain) body = `<p>✅ Your ban${n > 1 ? 's are' : ' is'} locked in: ${C.my_bans.map(c => civChip(c)).join(' ')}</p><p>${C.opp_ban_locked ? 'Both sides are in.' : wait('Waiting for the other side to lock in.')}</p>`;
      else body = `<p>${wait(`Your captain <b>${E(R.captain_name)}</b> is choosing the bans.`)}</p>${C.my_bans.length ? `<p>Your team's bans so far: ${C.my_bans.map(c => civChip(c)).join(' ')}</p>` : ''}`;
      out.push(`<div class="mr-box"><h3>🚫 Civ bans</h3>${body}</div>`);
    } else if (ph === 'civ_select') {
      const C = R.civ;
      const bans = C.bans && !C.skipped ? `<p style="font-size:12.5px">Banned: ${[...C.bans.team1, ...C.bans.team2].map(c => civChip(c, true)).join(' ')}</p>` : C.skipped ? '<p style="font-size:12.5px">No civs were banned.</p>' : '';
      const cur = S.sel.pick || C.my_pick;
      let body = '';
      if (!C.my_locked) {
        body = `<p>${C.my_pick ? `✅ Your pick: <b>${E(C.my_pick)}</b>. You can change it until your ${m.one_v_one ? 'pick is locked' : 'captain locks the team in'}.` : 'Choose your civilization.'}</p>
          ${civGrid(S.civs, 'pick', C.unavailable, cur)}<div class="mr-row">${btn('primary', C.my_pick && cur !== C.my_pick ? 'Change pick' : '✓ Pick', 'civ_pick', {}, !cur || cur === C.my_pick)}${
          R.captain ? btn('secondary', m.one_v_one ? '🔒 Lock in' : '🔒 Lock in our civs', 'civ_lock', {}, !C.all_picked) : ''}</div>`;
        if (R.captain && !C.all_picked) body += `<p style="font-size:12px;color:#8e8a82">You can lock in once everyone on your team has picked.</p>`;
      } else body = `<p>🔒 ${m.one_v_one ? 'Your civ is' : 'Your team\'s civs are'} locked in. ${C.opp_locked ? '' : wait('Waiting for the other side.')}</p>`;
      out.push(`<div class="mr-box"><h3>🏰 Civ picks</h3>${bans}${body}</div>`);
    } else if (ph === 'pre_match') {
      out.push(`<div class="mr-box"><h3>⚔️ Ready to play</h3><p>All civs are revealed. ${R.captain ? 'Start the match when everyone is in the game lobby.' : wait('Waiting for a captain to start the match.')}</p>${R.captain ? `<div class="mr-row">${btn('primary', '⚔️ Start match', 'start')}</div>` : ''}</div>`);
    } else if (ph === 'in_match') {
      const mine = m.my_team, other = mine === 1 ? 2 : 1;
      const body = m.can_result && !m.pending ? `<p>Report the result when the game is over. The other captain confirms it.</p><div class="mr-row">${btn('primary', '🏆 We won', 'victory', { w: mine })}${btn('secondary', 'We lost', 'victory', { w: other })}</div>`
        : !m.pending ? `<p>${wait('Game in progress. Your captain reports the result.')}</p>` : '';
      out.push(`<div class="mr-box"><h3>🎮 Game in progress${R.map && R.map.final ? ' · ' + E(R.map.final) : ''}</h3>${body}</div>`);
    }
    return out.join('');
  }

  /* ── page ───────────────────────────────────────────────────────────── */
  function render(force) {
    if (!S.el || (!force && userBusy() && !S.busy)) return;      // the automatic refresh never redraws under an open menu
    const m = S.data;
    if (!m) {                                            // e.g. a tournament game: that one is on its tournament page
      S.el.innerHTML = S.loaded ? `<div class="mr"><div class="mr-box"><h3>🎮 Your match is on</h3><p>It's being played in Discord. Tournament games are on their tournament page under <a href="/my-tournaments" style="color:var(--gold)">My tournaments</a>.</p></div></div>` : '';
      return;
    }
    const focusKey = document.activeElement && S.el.contains(document.activeElement) ? keyOf(document.activeElement) : null;
    const map = m.room && m.room.map && m.room.map.final ? ` · 🗺️ ${E(m.room.map.final)}` : '';
    const picksShown = m.stage === 'room' && ['civ_select', 'pre_match', 'in_match'].includes(m.phase);
    S.el.innerHTML = `<section class="mr" aria-label="Your match" aria-live="polite">
      <div class="mr-head"><h2><i aria-hidden="true"></i>Your ${E(String(m.queue_type || '').toUpperCase())} match #${Number(m.match_id)}${map}</h2>
        ${m.thread_url ? `<a href="${E(m.thread_url)}" target="_blank" rel="noopener noreferrer">Open the Discord thread ↗</a>` : ''}</div>
      ${steps(m)}
      ${S.msg ? `<div class="mr-msg ${S.msg.kind}" role="${S.msg.kind === 'err' ? 'alert' : 'status'}">${E(S.msg.text)}</div>` : ''}
      ${pendingBlock(m)}
      ${m.stage === 'room' ? roomStage(m) : draftStage(m)}
      ${teamsBlock(m, m.stage !== 'room', picksShown)}
      <div class="mr-foot"><small>Everything here also works in the Discord thread; both stay in step.</small>
        ${m.can_cancel && !(m.pending && m.pending.action === 'cancel') && m.phase !== 'in_match' ? btn('danger', '🚫 Cancel match', 'cancel') : ''}</div>
    </section>`;
    if (focusKey) { const el = S.el.querySelector(focusKey); if (el) el.focus() }
  }
  function keyOf(el) {
    if (el.dataset.mrciv) return `[data-mrciv="${CSS.escape(el.dataset.mrciv)}"]`;
    if (el.dataset.mr) return `[data-mr="${CSS.escape(el.dataset.mr)}"]`;
    if (el.dataset.mrsel) return `[data-mrsel="${CSS.escape(el.dataset.mrsel)}"]`;
    return null;
  }

  document.addEventListener('click', e => {
    if (!S.el || !S.el.contains(e.target)) return;
    const c = e.target.closest('[data-mrciv]');
    if (c && !c.disabled) {
      const civ = c.dataset.mrciv, m = S.data, n = m && m.room && m.room.civ ? m.room.civ.ban_count : 1;
      if (c.dataset.mode === 'ban') {
        const i = S.sel.bans.indexOf(civ);
        if (i >= 0) S.sel.bans.splice(i, 1); else { S.sel.bans.push(civ); while (S.sel.bans.length > n) S.sel.bans.shift() }
      } else S.sel.pick = civ;
      S.msg = null; render(); return;
    }
    const b = e.target.closest('[data-mr]'); if (!b || b.disabled) return;
    const a = b.dataset.mr, d = b.dataset;
    if (a === 'cancel' && !(S.data.pending && S.data.pending.action === 'cancel') && !confirm('Ask to cancel this match? The other captain has to agree (an admin cancels straight away).')) return;
    const body = {
      team_size: () => ({ big: d.big === '1', team: d.team ? Number(d.team) : undefined }),
      draft_flip: () => ({ choice: d.choice }), veto_flip: () => ({ choice: d.choice }),
      first_pick: () => ({ order: d.order }), veto_order: () => ({ order: d.order }),
      draft_pick: () => ({ player: d.player }), veto_ban: () => ({ map: d.map }),
      change_captain: () => ({ team: Number(d.team), player: S.sel.cap[d.team] }),
      swap: () => ({ a: S.sel.swapA, b: S.sel.swapB }),
      civ_ban: () => ({ civs: S.sel.bans.slice() }), civ_pick: () => ({ civ: S.sel.pick || (S.data.room && S.data.room.civ.my_pick) }),
      civ_lock: () => (d.team ? { team: Number(d.team) } : {}),
      victory: () => ({ winner: Number(d.w) }),
    }[a];
    send(a, body ? body() : {});
  });
  document.addEventListener('change', e => {
    const s = e.target.closest('[data-mrsel]'); if (!s || !S.el || !S.el.contains(s)) return;
    if (s.dataset.mrsel === 'cap') S.sel.cap[s.dataset.team] = s.value; else S.sel[s.dataset.mrsel] = s.value;
    render(true); const again = S.el.querySelector(`[data-mrsel="${s.dataset.mrsel}"]${s.dataset.team ? `[data-team="${s.dataset.team}"]` : ''}`); if (again) again.focus();
  });

  window.ccMatchRoom = {
    attach(el, onEnd) {
      S.el = el; S.onEnd = onEnd;
      S.adminId = new URLSearchParams(location.search).get('match') || null;
      render(); load();
      if (!S.timer) S.timer = setInterval(() => { if (!document.hidden && !userBusy()) load() }, 3000);
    },
    active() { return !!S.data },
  };
})();
