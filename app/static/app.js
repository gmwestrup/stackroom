'use strict';
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const N = n => Number(n || 0).toLocaleString(), pl = (n, w) => `${N(n)} ${w}${n === 1 ? '' : 's'}`;
const size = b => b > 1e9 ? (b / 1e9).toFixed(1) + ' GB' : b > 1e6 ? (b / 1e6).toFixed(1) + ' MB' : Math.ceil((b || 0) / 1e3) + ' KB';
const dur = s => s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.round(s % 3600 / 60)} min` : `${Math.max(1, Math.round(s / 60))} min`;
const store = {get(k, d) { try { return JSON.parse(localStorage.getItem('sr-' + k)) ?? d } catch { return d } }, set(k, v) { try { localStorage.setItem('sr-' + k, JSON.stringify(v)) } catch {} }};
const LABEL = {title: 'Title', subtitle: 'Subtitle', author: 'Author', series: 'Series', series_index: 'Number', year: 'First published', publisher: 'Publisher', language: 'Language', isbn: 'ISBN', asin: 'ASIN', narrator: 'Narrator', tags: 'Tags', description: 'Description'};
const LEVEL = {verified: 'Verified', yours: 'Confirmed by you', likely: 'Probably right', check: 'Needs your eye', none: 'Not found online'};
let S = {}, sel = new Set(), selAll = null, view = {}, navN = 0;

async function api(url, body) {
  const o = body === undefined ? {} : {method: 'POST', headers: {'X-Stackroom': '1', ...(body instanceof FormData ? {} : {'Content-Type': 'application/json'})}, body: body instanceof FormData ? body : JSON.stringify(body)};
  let r;
  try { r = await fetch(url, o) } catch { throw Error('Stackroom isn’t answering. Check that it is still running.') }
  const j = await r.json().catch(() => ({}));
  if (r.status === 401 && url !== '/api/login') { login(); throw Error('Please sign in.') }
  if (!r.ok) throw Error(j.error || `That didn’t work (error ${r.status}).`);
  return j;
}
function toast(msg, undo) {
  const t = $('#toast'); t.innerHTML = `<div><span>${esc(msg)}</span>${undo ? '<button>Undo</button>' : ''}</div>`;
  if (undo) $('button', t).onclick = async () => { try { await api('/api/undo/' + undo, {}); toast('Undone'); refresh() } catch (e) { toast(e.message) } };
  clearTimeout(toast.t); toast.t = setTimeout(() => t.innerHTML = '', undo ? 12000 : 6000);
}
const guard = fn => async (...a) => { const b = a[0]?.currentTarget; if (b?.tagName === 'BUTTON') b.disabled = true; try { return await fn(...a) } catch (e) { toast(e.message) } finally { if (b?.tagName === 'BUTTON') b.disabled = false } };
const on = (s, ev, fn, r = document) => $$(s, r).forEach(e => e.addEventListener(ev, guard(fn)));

function login() {
  document.body.innerHTML = `<main style="grid-column:1/-1;display:grid;place-items:center;height:100vh"><form class="empty"><h1>Stackroom</h1><p class="soft">Enter the password for this library.</p><div class="bar"><input type="password" aria-label="Password" autofocus autocomplete="current-password"><button class="btn go">Open</button></div><p class="err"></p></form></main>`;
  $('form').onsubmit = async e => { e.preventDefault(); try { await api('/api/login', {password: $('input').value}); location.reload() } catch (x) { $('.err').textContent = x.message } };
}

/* ---------- navigation ---------- */
const KIND = {ebook: ['Books', 'book'], audio: ['Audiobooks', 'audiobook'], comic: ['Comics', 'comic'], magazine: ['Magazines', 'issue']};
const here = () => { const [p, q] = (location.hash.slice(2) || 'books?kind=ebook').split('?'), f = new URLSearchParams(q || ''), k = f.get('kind'), one = ['need', 'reading', 'fav', 'status'].find(x => f.get(x));
  if (p === 'shelf' || (p === 'books' && !one && ['comic', 'magazine'].includes(k))) return `#/shelf?kind=${k || 'comic'}`;
  if (p !== 'books') return `#/${p}`; if (one) return one === 'need' && f.get(one) === 'check' ? '#/books?need=check&sort=author' : `#/books?${one}=${f.get(one)}`; return k ? `#/books?kind=${k}` : '#/books' };
async function summary() {
  S = await api('/api/summary');
  const k = S.kinds, cur = here();
  const d = (h, t, n, skip) => skip ? '' : `<button class="drawer" data-h="${h}" ${cur === h ? 'aria-current="page"' : ''}><span class="tag"><span>${t}</span>${n === undefined ? '' : `<b>${N(n)}</b>`}</span></button>`;
  $('#rail').innerHTML = `<div class="brand">Stackroom</div>` +
    d('#/books?kind=ebook', 'Books', k.ebook || 0) + d('#/books?kind=audio', 'Audiobooks', S.listen) + d('#/shelf?kind=comic', 'Comics', k.comic || 0) + d('#/shelf?kind=magazine', 'Magazines', k.magazine || 0) +
    `<div class="grp">Look around</div>` + d('#/books', 'Everything', S.total) + d('#/authors', 'Authors', S.authors) + d('#/series', 'Series', S.series) +
    d('#/books?reading=1', 'Reading now') + d('#/books?fav=1', 'Favourites') +
    `<div class="grp">Get it right</div>` + d('#/lookup', 'Web lookup', S.nolookup) + d('#/fixups', 'Fix-ups', S.fixups) + d('#/books?need=check&sort=author', 'Needs checking', S.check) +
    d('#/merge', 'Merge authors') + d('#/dupes', 'Duplicates', S.dupes) + d('#/books?need=problem', 'Damaged files', S.problems, !S.problems) + d('#/books?status=missing', 'Missing files', S.missing, !S.missing) +
    `<div class="grp">Set up</div>` + d('#/libraries', 'Libraries', S.libraries.length) + d('#/export', 'Clean copy') + d('#/sync', 'Two-way sync', S.sync || undefined) + d('#/history', 'History') + d('#/settings', 'Settings');
  $$('#rail .drawer').forEach(b => b.onclick = () => { if (location.hash === b.dataset.h) route(); else location.hash = b.dataset.h });
}
async function route() {
  const me = ++navN; sel.clear(); selAll = null;
  const [p, q] = (location.hash.slice(2) || 'books?kind=ebook').split('?');
  view = {p, q: Object.fromEntries(new URLSearchParams(q || ''))};
  const f = VIEWS[p] || VIEWS.books;
  try { const s = summary(); if (!S.libraries || ['libraries', 'lookup', 'shelf'].includes(p)) await s; else s.catch(() => {}); if (!S.libraries.length && !['libraries', 'settings', 'history'].includes(p)) return welcome(); await f(() => me === navN) }
  catch (e) { if (me === navN && $('#main')) $('#main').innerHTML = `<div class="empty"><h2>This page didn’t load</h2><p>${esc(e.message)}</p><button class="btn go">Try again</button></div>`, $('#main .btn').onclick = route }
}
const refresh = () => { const y = scrollY; return route().then(() => scrollTo(0, y)) };
const go = (p, q) => { const s = new URLSearchParams(Object.entries(q || {}).filter(([, v]) => v !== '' && v != null)); location.hash = `#/${p}${s.size ? '?' + s : ''}` };
const main = h => { $('#main').innerHTML = h };
const head = (t, sub, right = '') => `<div class="head"><div class="grow"><h1>${t}</h1>${sub ? `<p>${sub}</p>` : ''}</div>${right}</div>`;

function welcome() {
  main(`<div class="empty"><h1>Point Stackroom at your books</h1><p style="margin-top:10px">Add your Calibre library, or any folder of ebooks, audiobooks or comics. Stackroom only reads it: nothing on disk is moved, renamed or rewritten.</p><button class="btn go">Add a library</button></div>`);
  $('#main .btn').onclick = addLibrary;
}

/* ---------- pages ---------- */
const pager = (page, pages) => pages < 2 ? '' : `<form class="pager" aria-label="Pages"><button type="button" class="btn" data-pg="0" ${page ? '' : 'disabled'}>First</button><button type="button" class="btn" data-pg="${page - 1}" ${page ? '' : 'disabled'}>Previous</button><label>Page <input type="text" inputmode="numeric" class="num" value="${page + 1}" size="${Math.max(3, String(pages).length)}" aria-label="Page number, 1 to ${pages}"></label><span class="num">of ${N(pages)}</span><button type="button" class="btn" data-pg="${page + 1}" ${page + 1 < pages ? '' : 'disabled'}>Next</button><button type="button" class="btn" data-pg="${pages - 1}" ${page + 1 < pages ? '' : 'disabled'}>Last</button></form>`;
function turnPages(pages, to) {
  const f = $('.pager'); if (!f) return; const i = $('input', f), move = n => { to(n || ''); scrollTo(0, 0) };
  $$('[data-pg]', f).forEach(b => b.onclick = () => move(+b.dataset.pg)); i.onfocus = () => i.select();
  f.onsubmit = e => { e.preventDefault(); const n = parseInt(i.value.replace(/\D/g, ''), 10); if (!n) return i.select(); move(Math.min(pages, Math.max(1, n)) - 1) };
}

/* ---------- book cards ---------- */
const sq = b => b.kind === 'audio' ? ' sq' : '';
const cover = (b, l) => `<div class="cv${sq(b)}"><div class="no">${esc(b.title)}<small>${esc(b.author)}</small></div><img loading="lazy" alt="" src="/cover/${b.id}?v=${b.cover_v || 0}${l ? '&l=1' : ''}" onerror="this.remove()">${b.pct > 0 ? `<div class="pg" style="width:${b.pct * 100}%"></div>` : ''}</div>`;
const place = b => b.series ? esc(b.series) + (b.series_index && b.kind !== 'magazine' ? ` #${esc(b.series_index)}` : '') : '';
function card(b) {
  const m = b.health ? '<span class="mark x" title="Damaged file">!</span>' : ['verified', 'yours'].includes(b.match) ? `<span class="mark" title="${LEVEL[b.match]}">✓</span>` : b.conf < 50 && ['ebook', 'audio'].includes(b.kind) ? '<span class="mark q" title="Needs checking">?</span>' : '';
  return `<div class="bk"><input type="checkbox" data-id="${b.id}" aria-label="Select ${esc(b.title)}"><button data-open="${b.id}">${cover(b).replace('</div></div>', '</div></div>')}${m}<div class="foot-t"><div class="t">${esc(b.title)}</div><div class="a">${esc(b.author) || (['comic', 'magazine'].includes(b.kind) ? '' : '<em>No author</em>')}</div><div class="s">${place(b)}</div></div></button></div>`;
}
document.addEventListener('click', e => { const o = e.target.closest('[data-open]'); if (o) openBook(+o.dataset.open) });

const LOOKS = {'Library green': ['#16382d', '#c9a04a'], 'Navy': ['#1c2f55', '#e0a93e'], 'Burgundy': ['#531d2a', '#dcb671'], 'Plum': ['#3a2550', '#d59ac0'], 'Teal': ['#0e4650', '#f2a65a'], 'Slate': ['#2c353d', '#e5894d'], 'Walnut': ['#46301f', '#8fbf9f'], 'Black': ['#1d1d1f', '#5fb0e5']};
const deep = h => { let c = [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16)); const lum = c => c.map(v => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4).reduce((a, v, i) => a + v * [.2126, .7152, .0722][i], 0); while (lum(c) > .13) c = c.map(v => Math.floor(v * .92)); return '#' + c.map(v => v.toString(16).padStart(2, '0')).join('') };
const VIEWS = {
  async books(live) {
    const q = {sort: 'title', ...view.q}, page = +q.page || 0;
    const j = await api('/api/books?' + new URLSearchParams({...q, page})); if (!live()) return;
    const names = {check: ['Needs checking', 'The folder, file name and file didn’t agree, or there was no author. Look these up first.'], problem: ['Damaged files', 'These won’t open. Replace them with a good copy.']};
    const t = q.author || q.series || (names[q.need] || [])[0] || (q.status === 'missing' ? 'Missing files' : q.status === 'removed' ? 'Removed' : q.fav ? 'Favourites' : q.reading ? 'Reading now' : (KIND[q.kind] || ['Everything'])[0]);
    const sub = (names[q.need] || [])[1] || (q.status === 'missing' ? 'These were in the library before, but the last scan didn’t find them.' : '');
    const pages = Math.ceil(j.total / 60), opt = (v, o, cur) => `<option value="${v}"${v === (cur || '') ? ' selected' : ''}>${o}</option>`;
    let gaps = '';
    if (q.series && j.total < 200) { const n = new Set((await api('/api/books?per=200&' + new URLSearchParams({series: q.series, kind: q.kind || ''}))).books.map(b => +b.series_index).filter(x => x > 0 && x < 1000)); const mx = Math.max(0, ...n), miss = []; for (let i = 1; i < mx; i++) if (!n.has(i)) miss.push(i); if (miss.length && miss.length < 40) gaps = `You don’t have ${miss.length === 1 ? 'number' : 'numbers'} ${miss.join(', ')}.` }
    main(`<div id="sel" hidden></div>` + head(esc(t), [pl(j.total, (KIND[q.kind] || [0, 'item'])[1]), sub, gaps].filter(Boolean).join('. ').replace(/\.\. /g, '. ')) +
      `<div class="bar"><input type="search" id="q" placeholder="Search title, author, series, ISBN" aria-label="Search" value="${esc(q.q)}">
      <select id="sort" aria-label="Sort by">${opt('title', 'By title', q.sort)}${opt('author', 'By author', q.sort)}${opt('series', 'By series', q.sort)}${opt('added', 'Newest first', q.sort)}${opt('year', 'By year', q.sort)}${opt('rating', 'By rating', q.sort)}${opt('size', 'Largest first', q.sort)}</select>
      <select id="need" aria-label="Show">${opt('', 'Everything', q.need)}${opt('verified', 'Verified', q.need)}${opt('unverified', 'Not verified', q.need)}${opt('check', 'Needs checking', q.need)}${opt('notfound', 'Not found online', q.need)}${opt('author', 'No author', q.need)}${opt('series', 'No series', q.need)}${opt('isbn', 'No ISBN', q.need)}${opt('description', 'No description', q.need)}</select>
      ${j.total ? `<button class="btn" id="pickall">Select all ${N(j.total)}</button>` : ''}</div>` +
      (j.books.length ? `<div class="grid">${j.books.map(card).join('')}</div>` : `<div class="empty"><h2>Nothing here</h2><p>${q.q ? 'Nothing matches that search. Try fewer words.' : q.kind === 'audio' && !S.listen ? 'No audio has been read yet. Under Libraries, check that your audiobook folder is listed, that it says “Audiobooks” or “Books and audiobooks”, then press Rescan.' : 'Nothing matches this view.'}</p></div>`) +
      pager(page, pages));
    const ch = o => go('books', {...view.q, page: '', ...o});
    let tm; $('#q').oninput = e => { clearTimeout(tm); tm = setTimeout(() => { VIEWS.focus = e.target.selectionStart; ch({q: e.target.value.trim()}) }, 350) };
    if (VIEWS.focus != null) { $('#q').focus(); $('#q').setSelectionRange(VIEWS.focus, VIEWS.focus); VIEWS.focus = null }
    $('#sort').onchange = e => ch({sort: e.target.value}); $('#need').onchange = e => ch({need: e.target.value});
    turnPages(pages, n => ch({page: n}));
    if (j.total) $('#pickall').onclick = () => { selAll = {...view.q}; delete selAll.page; selAll.n = j.total; $$('.bk input').forEach(i => i.checked = true); selBar() };
    if (q.reading && !page) { const u = await api('/api/upnext'); if (live() && u.length) $('#main').insertAdjacentHTML('beforeend', `<div class="sec"><h2>Up next</h2><div class="grid">${u.map(card).join('')}</div></div>`) }
    $$('.bk input').forEach(i => i.onchange = () => { selAll = null; i.checked ? sel.add(+i.dataset.id) : sel.delete(+i.dataset.id); selBar() });
  },
  async shelf(live) {
    const q = {kind: 'comic', ...view.q}, page = +q.page || 0, [t, w] = KIND[q.kind] || KIND.comic, j = await api('/api/series?per=60&' + new URLSearchParams(q)); if (!live()) return;
    const pages = Math.ceil(j.total / 60), mag = q.kind === 'magazine';
    main(head(t, `${pl(j.total, mag ? 'magazine' : 'series').replace('seriess', 'series')}, ${pl(S.kinds[q.kind] || 0, w)}`, `<button class="btn" id="every">${mag ? 'Every issue' : 'Every comic'}</button>`) +
      `<div class="bar"><input type="search" id="q" placeholder="Find a ${mag ? 'magazine' : 'series'}" aria-label="Find" value="${esc(q.q)}"></div>` +
      (j.items.length ? `<div class="grid">${j.items.map(i => `<div class="bk"><button data-v="${esc(i.name)}">${cover({id: i.id, title: i.name, author: '', cover_v: i.cover_v, kind: i.kind})}<div class="foot-t"><div class="t">${esc(i.name)}</div><div class="s">${pl(i.n, w)}</div></div></button></div>`).join('')}</div>` : `<div class="empty"><h2>Nothing here</h2><p>${q.q ? 'Nothing matches that search.' : `No ${t.toLowerCase()} yet. Add their folder under Libraries. If they landed under ${mag ? 'Comics' : 'Magazines'}, open them there, select them and press “Move to ${t}”.`}</p></div>`) + pager(page, pages));
    let tm; $('#q').oninput = e => { clearTimeout(tm); tm = setTimeout(() => { VIEWS.focus = e.target.selectionStart; go('shelf', {kind: q.kind, q: e.target.value.trim()}) }, 300) };
    if (VIEWS.focus != null) { $('#q').focus(); $('#q').setSelectionRange(VIEWS.focus, VIEWS.focus); VIEWS.focus = null }
    $('#every').onclick = () => go('books', {kind: q.kind, sort: 'series'}); turnPages(pages, n => go('shelf', {...q, page: n}));
    $$('[data-v]').forEach(b => b.onclick = () => go('books', {kind: q.kind, series: b.dataset.v, sort: 'series'}));
  },
  async authors(live) { await list(live, 'authors', 'Authors', 'author') },
  async series(live) { await list(live, 'series', 'Series', 'series') },
  async lookup(live) {
    const st = await api('/api/settings'); if (!live()) return;
    const tot = (S.kinds.ebook || 0) + (S.kinds.audio || 0);
    main(head('Web lookup', `${N(S.verified)} of ${N(tot)} books verified. ${N(S.nolookup)} not looked up yet.`) +
      `<div class="lib"><h2>Look up the next batch</h2><p>Each book is checked against every service below. It counts as <b>verified</b> when its ISBN matches, or when separate services agree on both title and author.</p>
      <div class="form" style="max-width:640px"><label for="lw">Which books</label><select id="lw"><option value="check">The doubtful ones first (${N(S.check)})</option><option value="nolookup" selected>Everything not looked up yet (${N(S.nolookup)})</option><option value="ebook">Ebooks not looked up yet</option><option value="audio">Audiobooks not looked up yet</option><option value="notfound">Try again: not found last time</option></select>
      <label for="ln">How many</label><select id="ln"><option>100</option><option selected>500</option><option>1000</option><option>5000</option></select></div>
      <fieldset style="margin-top:14px"><label class="opt"><input type="radio" name="la" value="fill" checked><span><b>Fill in blanks, ask before changing</b><br><span class="soft">Verified books get missing details and covers. Any change to an existing title, author or series waits in Fix-ups.</span></span></label>
      <label class="opt"><input type="radio" name="la" value="fix"><span><b>Also correct title, author and series when verified</b><br><span class="soft">Faster. Your own edits are never touched, and History can undo the whole batch.</span></span></label>
      <label class="opt"><input type="radio" name="la" value="none"><span><b>Ask about everything</b></span></label></fieldset>
      <button class="btn go" id="run">Look them up</button> <span class="soft small">Expect roughly 20 to 40 books a minute. The services limit how fast anyone may ask.</span></div>
      <div class="lib"><h2>Where the details come from</h2><dl class="meta"><dt>Open Library</dt><dd>Titles, authors, first publication year</dd><span class="from">Always on</span><dt>Audible</dt><dd>Audiobooks and narrators, plus series numbers for ebooks</dd><span class="from">Always on</span>
      <dt>Hardcover</dt><dd>Best for series and order, descriptions, covers</dd><span class="from">${st.hardcover ? 'On' : 'Needs a free token'}</span><dt>Google Books</dt><dd>Descriptions, publishers, ISBNs</dd><span class="from">${st.google ? 'On' : 'Needs a free key'}</span></dl>
      <div class="bar" style="margin-top:14px"><button class="btn" id="test">Test the services</button><button class="btn" id="keys">Add keys</button></div><div id="tr"></div></div>`);
    $('#keys').onclick = () => go('settings');
    on('#test', 'click', async () => { $('#tr').innerHTML = '<p class="soft">Asking each service about The Way of Kings…</p>'; const r = await api('/api/sources/test'); $('#tr').innerHTML = r.map(x => `<p><b>${esc(x.source)}</b> <span class="${x.ok === false ? 'err' : 'soft'}">${esc(x.msg)}</span></p>`).join('') });
    on('#run', 'click', async () => { const w = $('#lw').value, f = w === 'ebook' || w === 'audio' ? {need: 'nolookup', kind: w} : {need: w}; await api('/api/run/metadata', {filter: f, limit: +$('#ln').value, auto: $('[name=la]:checked').value, again: w === 'notfound'}); toast('Started. You can keep using Stackroom.'); poll() });
  },
  async fixups(live) {
    const q = {kind: 'online', ...view.q};
    let j = await api('/api/fixups?' + new URLSearchParams(q));
    if (!view.q.kind && !j.total) { const c = await api('/api/fixups?kind=clean'); if (c.total) { q.kind = 'clean'; j = c } }
    if (!live()) return;
    const tab = (k, t) => `<button class="btn${q.kind === k ? ' go' : ''}" data-k="${k}">${t}</button>`;
    main(head('Fix-ups', 'Suggested corrections, waiting for you. Untick anything you don’t want, then apply.') +
      `<div class="bar">${tab('online', 'From the web')}${tab('clean', 'Title tidy-up')}<select id="lv" aria-label="How sure"><option value="">All (${N(j.total)})</option><option value="sure"${q.level === 'sure' ? ' selected' : ''}>Surest first group only</option><option value="check"${q.level === 'check' ? ' selected' : ''}>Less certain only</option></select>
      ${j.total ? `<button class="btn go" id="page">Apply these ${j.items.length}</button><button class="btn" id="all">Apply all ${N(j.total)}</button>` : ''}</div>` +
      (j.items.map(i => `<article class="rev" data-id="${i.id}"><button class="link" data-open="${i.book_id}" aria-label="Open ${esc(i.title)}">${cover({id: i.book_id, title: i.title, author: i.author, cover_v: i.cover_v})}</button><div><b>${esc(i.title)}</b> <span class="soft">${esc(i.author)}</span><div class="small soft">${esc(i.reason)}</div><div class="diff">${diff(i.changes, i.source)}${i.cover_url ? '<label><input type="checkbox" checked disabled><span>Cover</span><ins>New cover</ins></label>' : ''}</div></div><div class="acts"><button class="btn go" data-a="yes">Apply</button><button class="btn" data-a="no">Dismiss</button></div></article>`).join('') ||
      `<div class="empty"><h2>All clear</h2><p>${q.kind === 'online' ? 'Nothing from the web is waiting. Run a web lookup to check more books.' : 'No titles need tidying.'}</p></div>`) + pager(+q.page || 0, Math.ceil(j.total / 50)));
    turnPages(Math.ceil(j.total / 50), n => go('fixups', {...q, page: n}));
    $$('[data-k]').forEach(b => b.onclick = () => go('fixups', {kind: b.dataset.k})); $('#lv').onchange = e => go('fixups', {...view.q, kind: q.kind, page: '', level: e.target.value});
    const only = a => $$('input:not([disabled])', a).some(i => !i.checked) ? {[a.dataset.id]: $$('input:checked:not([disabled])', a).map(i => i.value)} : {};
    on('[data-a]', 'click', async e => { const a = e.target.closest('.rev'); if (e.target.dataset.a === 'yes') { const r = await api('/api/fixups/apply', {ids: [+a.dataset.id], only: only(a)}); toast('Applied', r.batch) } else await api('/api/fixups/reject', {ids: [+a.dataset.id]}); a.remove(); summary(); if (!$('.rev')) refresh() });
    if (j.total) {
      on('#page', 'click', async () => { const as = $$('.rev'); const r = await api('/api/fixups/apply', {ids: as.map(a => +a.dataset.id), only: Object.assign({}, ...as.map(only))}); toast(`${pl(r.applied, 'fix-up')} applied`, r.batch); refresh() });
      on('#all', 'click', async () => { if (!await ask(`Apply all ${N(j.total)} fix-ups?`, 'You can undo the whole batch in History.', 'Apply all')) return; const r = await api('/api/fixups?all=1&' + new URLSearchParams(q)); const x = await api('/api/fixups/apply', {ids: r.ids}); x.job ? poll() : (toast('Applied', x.batch), refresh()) });
    }
  },
  async merge(live) {
    main(head('Merge authors', 'Looking for names that are probably the same person…'));
    const g = await api('/api/author-groups'); if (!live()) return;
    const T = {high: 'Same name, written differently', medium: 'Probably the same', low: 'Might be the same', glued: 'Two people in one name'};
    const sure = g.filter(x => x.level === 'high');
    main(head('Merge authors', g.length ? `${pl(g.length, 'group')} to look at. Merges are remembered, so new books follow them.` : '', sure.length > 1 ? `<button class="btn go" id="sure">Merge the ${N(sure.length)} sure ones</button>` : '') +
      (g.slice(0, 150).map((x, i) => `<article class="lib" data-i="${i}"><div class="small soft">${T[x.level]}</div>${x.names.map(([n, c]) => `<label class="opt"><input type="checkbox" ${x.level === 'low' && n !== x.canonical ? '' : 'checked'} value="${esc(n)}"><span><b>${esc(n)}</b> <a href="#/books?author=${encodeURIComponent(n)}" class="soft">${pl(c, 'book')}</a></span></label>`).join('')}
      <div class="bar"><label>Keep as <input type="text" value="${esc(x.canonical)}" size="34"></label><button class="btn go" data-m>${x.level === 'glued' ? 'Split' : 'Merge'}</button><button class="btn" data-n>${x.level === 'glued' ? 'It’s one name' : 'Different people'}</button></div></article>`).join('') || '<div class="empty"><h2>No doubles</h2><p>Every author appears under one name.</p></div>') + (g.length > 150 ? `<p class="soft">Showing the first 150. More appear as you work through these.</p>` : ''));
    if ($('#sure')) on('#sure', 'click', async () => { const r = await api('/api/authors/merge', {merges: sure.map(x => ({names: x.names.map(n => n[0]), canonical: x.canonical}))}); toast(`${pl(r.books, 'book')} updated`, r.batch); refresh() });
    on('[data-m]', 'click', async e => { const a = e.target.closest('article'); const r = await api('/api/authors/merge', {merges: [{names: $$('.opt input:checked', a).map(i => i.value), canonical: $('input[type=text]', a).value}]}); toast(`${pl(r.books, 'book')} updated`, r.batch); a.remove(); summary() });
    on('[data-n]', 'click', async e => { const a = e.target.closest('article'), x = g[a.dataset.i]; await api('/api/authors/reject', {names: x.names.map(n => n[0]), level: x.level}); a.remove() });
  },
  async dupes(live) {
    const q = view.q, page = +q.page || 0, j = await api('/api/dupes?' + new URLSearchParams(q)); if (!live()) return;
    const scan = `<button class="btn" id="scan">Scan for duplicates</button>`;
    main(head('Duplicates', j.total ? `${pl(j.total, 'group')}. The best copy is already picked; the others are set aside, not deleted.` : '', scan) +
      (j.reasons.length ? `<div class="bar"><select id="why" aria-label="Reason"><option value="">Every reason</option>${j.reasons.map(([r, n]) => `<option value="${esc(r)}"${q.reason === r ? ' selected' : ''}>${esc(r)} (${N(n)})</option>`).join('')}</select>${j.sure ? `<button class="btn go" id="sure">Clean up ${pl(j.sure, 'identical group')}</button>` : ''}</div>` : '') +
      (j.items.map(g => `<article class="lib" data-g="${g.id}"><h3>${esc(g.reason)}${g.detail ? `<span class="soft">, ${esc(g.detail)}</span>` : ''}</h3>${g.books.map(b => `<label class="dcop${b.id === g.keep ? ' keep' : ''}"><input type="radio" name="g${g.id}" value="${b.id}" ${b.id === g.keep ? 'checked' : ''} aria-label="Keep this copy">${cover(b)}<span><b>${esc(b.title)}</b> <span class="soft">${esc(b.author)} ${place(b) ? '(' + place(b) + ')' : ''}</span><br><span class="path">${esc(b.path)}${b.nfiles > 1 ? ` and ${b.nfiles - 1} more` : ''}</span></span><span class="small num" style="text-align:right">${esc(b.formats.toUpperCase())}<br>${size(b.size)}${b.duration ? '<br>' + dur(b.duration) : ''}</span></label>`).join('')}
      <div class="bar">${g.merge ? '<button class="btn go" data-r="merge">Combine formats into one book</button>' : ''}<button class="btn${g.merge ? '' : ' go'}" data-r="keep">Keep only the chosen copy</button><button class="btn" data-r="no">Not duplicates</button><span class="soft small">${g.books.some(b => b.allow_changes) ? 'Other files move to the library’s trash folder.' : 'Other copies are hidden here; files stay where they are.'}</span></div></article>`).join('') || `<div class="empty"><h2>No duplicates waiting</h2><p>Scan again after adding books.</p></div>`) +
      pager(page, Math.ceil(j.total / 20)));
    on('#scan', 'click', async () => { await api('/api/run/dupes', {}); toast('Scanning for duplicates'); poll() });
    if ($('#why')) $('#why').onchange = e => go('dupes', {reason: e.target.value});
    turnPages(Math.ceil(j.total / 20), n => go('dupes', {...q, page: n}));
    if ($('#sure')) on('#sure', 'click', async () => { if (await ask(`Clean up ${pl(j.sure, 'group')} of identical files?`, 'One copy of each stays. History can undo it.', 'Clean up')) { await api('/api/dupes/resolve', {all_sure: true}); poll() } });
    $$('.dcop input').forEach(i => i.onchange = () => $$('.dcop', i.closest('article')).forEach(d => d.classList.toggle('keep', $('input', d).checked)));
    on('[data-r]', 'click', async e => { const a = e.target.closest('article'), id = +a.dataset.g, how = e.target.dataset.r; if (how === 'no') await api('/api/dupes/dismiss', {group: id}); else { const r = await api('/api/dupes/resolve', {group: id, how, keep: +$('input:checked', a).value}); toast(how === 'merge' ? 'Formats combined' : `${pl(r.removed, 'copy').replace('copys', 'copies')} set aside`, r.batch) } a.remove(); summary(); if (!$('main article')) refresh() });
  },
  async libraries(live) {
    const T = {calibre: 'Calibre library', audio: 'Audiobooks', mixed: 'Books and audiobooks', comics: 'Comics and magazines'};
    main(head('Libraries', 'Folders Stackroom reads. Rescan after adding books on disk.', '<button class="btn go" id="add">Add a library</button>') + S.libraries.map(l => `<article class="lib" data-l="${l.id}"><h2>${esc(l.name)}</h2><div class="path">${esc(l.path)}</div><div class="soft">${l.kind === 'calibre' ? T.calibre : `<select data-t aria-label="What this folder holds">${['mixed', 'audio', 'comics'].map(k => `<option value="${k}"${k === l.kind ? ' selected' : ''}>${T[k]}</option>`).join('')}</select>`} ${pl(l.books, 'item')}${l.last_scan ? `, scanned ${new Date(l.last_scan * 1000).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'})}` : ''}</div>
      <label class="opt"><input type="checkbox" data-c ${l.allow_changes ? 'checked' : ''}><span>Allow file changes<br><span class="soft small">Off: Stackroom never touches these files. On: duplicates and removed books move to a trash folder inside the library${l.kind === 'calibre' ? '. Calibre will then report those files as missing, so leave this off while you still use Calibre' : ', and you can add books from here'}.</span></span></label>
      <div class="bar"><button class="btn" data-s>Rescan</button>${l.kind !== 'calibre' && l.allow_changes ? '<label class="btn">Add books<input type="file" multiple hidden data-u></label>' : ''}<button class="btn bad" data-f>Remove from Stackroom</button></div></article>`).join(''));
    const id = e => e.target.closest('article').dataset.l;
    $('#add').onclick = addLibrary;
    on('[data-s]', 'click', async e => { await api('/api/libraries/' + id(e), {action: 'scan'}); poll() });
    on('[data-c]', 'change', async e => { try { await api('/api/libraries/' + id(e), {allow_changes: e.target.checked}); refresh() } catch (x) { e.target.checked = !e.target.checked; throw x } });
    on('[data-t]', 'change', async e => { await api('/api/libraries/' + id(e), {kind: e.target.value}); toast('Reading the folder again'); poll() });
    on('[data-f]', 'click', async e => { const i = id(e), l = S.libraries.find(l => l.id == i); if (await ask(`Remove ${esc(l.name)} from Stackroom?`, 'Your files stay where they are. Corrections you made to these books here are forgotten and can’t be brought back.', 'Remove', 1)) { await api('/api/libraries/' + i, {action: 'forget'}); refresh() } });
    on('[data-u]', 'change', async e => { const f = new FormData(); [...e.target.files].forEach(x => f.append('files', x)); toast('Adding books…'); const r = await api(`/api/libraries/${id(e)}/upload`, f); toast(`${pl(r.added, 'file')} added`); poll() });
  },
  async export() {
    main(head('Clean copy', 'Copy your library into tidy Author / Series / Title folders, ready for Audiobookshelf, Calibre or a backup.') + `<div class="lib"><p>Every copy gets the corrected details written inside it, with a cover and a metadata file alongside. Your originals are only read. Damaged books and books without an author are held back.</p>
      <div class="form" style="max-width:640px"><label for="ek">Which books</label><select id="ek"><option value="">Everything</option><option value="ebook">Books</option><option value="audio">Audiobooks</option><option value="comic">Comics</option><option value="magazine">Magazines</option></select><label for="en">Only if</label><select id="en"><option value="verified">Verified or confirmed</option><option value="">Any</option></select><label for="ec">Comics</label><label class="opt" style="padding:0;color:inherit"><input type="checkbox" id="ec"><span>Turn .cbr files into .cbz</span></label><label for="ed">Copy to</label><span style="display:flex;gap:8px"><input type="text" id="ed" value="${esc(store.get('dest', ''))}"><button class="btn" id="eb">Browse</button></span></div>
      <div class="bar" style="margin-top:16px"><button class="btn go" id="go">Make the copy</button><span class="soft" id="cnt"></span></div></div>`);
    const f = () => ({kind: $('#ek').value, need: ['comic', 'magazine'].includes($('#ek').value) ? '' : $('#en').value}), n = async () => $('#cnt').textContent = pl((await api('/api/books?per=1&' + new URLSearchParams(f()))).total, 'book');
    $('#ek').onchange = $('#en').onchange = n; n();
    $('#eb').onclick = async () => { const p = await pickFolder($('#ed').value); if (p) $('#ed').value = p };
    on('#go', 'click', async () => { store.set('dest', $('#ed').value); await api('/api/run/export', {filter: f(), dest: $('#ed').value, cbz: $('#ec').checked}); poll() });
  },
  async sync(live) {
    const all = await api('/api/sync'), set = all.filter(x => x.ready), q = view.q, v = set.find(x => x.id === q.svc) || set.find(x => x.push + x.pull + x.conflict) || set[0]; if (!live()) return;
    const when = t => t ? new Date(t * 1000).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'}) : 'never';
    const box = x => `<article class="lib" data-svc="${x.id}"><h2>${x.name}</h2>` + (x.ready ? `<p class="soft">${pl(x.linked, x.id === 'abs' ? 'audiobook' : 'book')} in both places. Last checked: ${when(x.last)}.</p>
      <fieldset><label class="opt"><input type="radio" name="m-${x.id}" value="ask" ${x.mode === 'ask' ? 'checked' : ''}><span><b>Show me first</b><br><span class="soft">Changes wait on this page until you press Send or Bring in.</span></span></label><label class="opt"><input type="radio" name="m-${x.id}" value="auto" ${x.mode === 'auto' ? 'checked' : ''}><span><b>Automatic, both ways</b><br><span class="soft">Your changes go to ${x.name} about half a minute after you make them. Changes made there arrive here every half hour.</span></span></label></fieldset>
      <div class="bar" style="margin:0"><button class="btn go" data-run>Check now</button>${x.push + x.pull + x.conflict + x.unsure ? `<button class="btn" data-see>See what differs (${N(x.push + x.pull + x.conflict + x.unsure)})</button>` : '<span class="soft">Nothing is waiting.</span>'}</div>` : `<p>${x.id === 'calibre' ? 'Corrections you make here go into your Calibre library through Calibre’s own Content server. Calibre renames its folders itself.' : 'Corrections you make here go to your Audiobookshelf server, and changes made there come back.'}</p><button class="btn go" data-set>Set it up</button>`) + '</article>';
    const H = {push: ['Changed here', 'send', `Send to ${v?.name}`], pull: [`Changed in ${v?.name}`, 'take', 'Bring in'], conflict: ['Changed in both', '', ''], unsure: ['Different, not sure which is right', 'send', 'Use what’s here']};
    const which = v && (v[q.which] ? q.which : ['push', 'pull', 'conflict', 'unsure'].find(k => v[k])), page = +q.page || 0;
    const items = which ? await api(`/api/sync/${v.id}?which=${which}&page=${page}`) : []; if (!live()) return;
    const cut = t => { t = String(t ?? ''); return t.length > 160 ? t.slice(0, 160) + '…' : t }, line = ([k, th, us, how]) => `<div class="ln"><i></i><span>${LABEL[k] || 'Cover'}</span><span>${how === 'pull' ? `${us ? `<del>${esc(cut(us))}</del> ` : ''}<ins>${esc(cut(th)) || '(blank)'}</ins>` : how === 'push' ? `${th ? `<del>${esc(cut(th))}</del> ` : ''}<ins>${esc(cut(us)) || '(blank)'}</ins>` : `<b>${v.name}:</b> ${esc(cut(th)) || '(blank)'}<br><b>Here:</b> ${esc(cut(us)) || '(blank)'}`}</span></div>`;
    main(head('Two-way sync', 'Keeps Stackroom, Calibre and Audiobookshelf saying the same thing. Before anything is written, the book is read again, so a newer change is never overwritten.') + all.map(box).join('') +
      (which ? `<div class="sec" id="list"><h2>${v.name}</h2><div class="bar">${Object.entries(H).filter(([k]) => v[k]).map(([k, [t]]) => `<button class="btn${k === which ? ' go' : ''}" data-w="${k}">${t} (${N(v[k])})</button>`).join('')}</div>${H[which][1] ? `<div class="bar"><button class="btn go" id="allgo">${H[which][2]}: all ${N(v[which])}</button></div>` : ''}` +
        items.map(i => `<article class="rev" data-id="${i.id}"><button class="link" data-open="${i.id}" aria-label="Open ${esc(i.title)}">${cover(i)}</button><div><b>${esc(i.title)}</b> <span class="soft">${esc(i.author)}</span><div class="diff">${i.diff.map(line).join('')}</div></div><div class="acts"><button class="btn${which === 'push' ? ' go' : ''}" data-do1="send">Use what’s here</button><button class="btn${which === 'pull' ? ' go' : ''}" data-do1="take">Use ${v.name}’s</button><button class="btn" data-do1="leave">Leave both</button></div></article>`).join('') + pager(page, Math.ceil(v[which] / 50)) + '</div>' : ''));
    const svc = e => e.target.closest('[data-svc]').dataset.svc;
    $$('[data-set]').forEach(b => b.onclick = () => { VIEWS.jump = svc({target: b}); go('settings') }); $$('[data-see]').forEach(b => b.onclick = () => { go('sync', {svc: svc({target: b})}); setTimeout(() => $('#list')?.scrollIntoView(), 400) });
    on('[data-run]', 'click', async e => { await api(`/api/sync/${svc(e)}/run`, {}); toast('Checking both sides'); poll() });
    on('[name^=m-]', 'change', async e => { const x = all.find(a => a.id === svc(e)), n = x.push + x.pull; if (e.target.value === 'auto' && !await ask(`Keep ${x.name} in step automatically?`, `${x.last ? `${pl(n, 'waiting change')} will be handled now${x.push ? `: ${N(x.push)} sent to ${x.name}` : ''}${x.pull ? `${x.push ? ', ' : ': '}${N(x.pull)} brought in here` : ''}.` : 'It hasn’t been checked yet, so choose “Show me first” and press Check now if you want to see the changes beforehand.'} Anything changed in both places still waits for you.`, 'Turn it on')) return refresh(); const r = await api(`/api/sync/${x.id}/mode`, {mode: e.target.value}); toast(e.target.value === 'auto' ? 'Automatic sync is on' : 'Changes will wait for you'); if (r.job) poll(); refresh() });
    if (!which) return; const at = o => go('sync', {svc: v.id, which, ...o});
    $$('[data-w]').forEach(b => b.onclick = () => at({which: b.dataset.w})); turnPages(Math.ceil(v[which] / 50), n => at({page: n}));
    if ($('#allgo')) on('#allgo', 'click', async () => { const s = which !== 'pull'; if (await ask(s ? `Send ${pl(v[which], 'book')} to ${v.name}?` : `Bring in ${pl(v.pull, 'book')} from ${v.name}?`, s ? `${v.name} updates its own details${v.id === 'calibre' ? ' and renames folders to match' : ''}. History can put the old details back.` : 'The details here change to match. History can undo it.', s ? 'Send them' : 'Bring them in')) { await api(`/api/sync/${v.id}/${H[which][1]}`, {which}); poll() } });
    on('[data-do1]', 'click', async e => { const a = e.target.closest('.rev'); await api(`/api/sync/${v.id}/${e.target.dataset.do1}`, {ids: [+a.dataset.id]}); a.remove(); poll(); summary() });
  },
  async history(live) {
    const h = await api('/api/history'); if (!live()) return;
    main(head('History', 'Every change you make can be undone, newest first.') + (h.length ? `<div class="lib"><dl class="meta">${h.map(b => `<dt class="small">${new Date(b.ts * 1000).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'})}</dt><dd>${esc(b.label)} <span class="soft small">${pl(b.n, 'change')}</span></dd><span class="from">${b.undone ? 'Undone' : `<button class="link" data-z="${b.id}">Undo</button>`}</span>`).join('')}</dl></div>` : '<div class="empty"><h2>No changes yet</h2></div>'));
    on('[data-z]', 'click', async e => { await api('/api/undo/' + e.target.dataset.z, {}); toast('Undone'); refresh() });
  },
  async settings(live) {
    const s = await api('/api/settings'); if (!live()) return;
    const row = (k, l, has, note) => `<label for="${k}">${l}</label><div><input type="${k === 'contact' ? 'text' : 'password'}" id="${k}" autocomplete="off" placeholder="${has && k !== 'contact' ? 'Saved. Type to replace' : ''}" value="${k === 'contact' ? esc(s.contact) : ''}"><div class="small soft">${note}</div></div>`;
    main(head('Settings') + `<div class="lib" id="look"><h2>Colours</h2><div class="sws">${Object.entries(LOOKS).map(([n, [a, b]]) => `<label><input type="radio" name="sw" value="${a} ${b}" ${s.look.main === a && s.look.acc === b ? 'checked' : ''}><span class="sw" style="background:${a}"><i style="background:${b}"></i></span>${n}</label>`).join('')}</div>
      <div class="form" style="max-width:520px"><label for="cm">Main colour</label><input type="color" id="cm" value="${s.look.main}"><label for="ca">Highlight colour</label><input type="color" id="ca" value="${s.look.acc}"><label for="cd">Background</label><select id="cd"><option value="auto">Same as my device</option><option value="light">Light</option><option value="dark">Dark</option></select></div><p class="soft small" style="margin-top:10px">Changes show straight away and are saved for every device. Very light main colours are darkened so the text stays readable.</p></div>
      <div class="lib"><h2>Better lookups</h2><p>Stackroom works without these. The Hardcover token makes the biggest difference: it knows series and reading order.</p><div class="form">
      ${row('hardcover_token', 'Hardcover', s.hardcover, 'Free. Sign in at hardcover.app, then open Settings and Hardcover API. Tokens expire, so you may need a fresh one each year.')}${row('google_key', 'Google Books', s.google, 'Free. Make an API key at console.cloud.google.com with the Books API turned on.')}${row('comicvine_key', 'ComicVine', s.comicvine, 'Free. For comics. Get it at comicvine.gamespot.com/api.')}${row('contact', 'Your email', 1, 'Optional. Sent only to the book services with each question. Open Library answers people who identify themselves three times faster.')}</div>
      <div class="bar" style="margin-top:14px"><button class="btn go" id="save">Save</button></div></div>
      <div class="lib" id="set-calibre"><h2>Calibre</h2><p>For two-way sync. In Calibre, open Preferences, then <b>Sharing over the net</b>. Turn on <b>Require username and password</b>, add a user under <b>User accounts</b> who may make changes, then start the server.</p><div class="form"><label for="calibre_url">Address</label><input type="text" id="calibre_url" placeholder="http://192.168.1.10:8080" value="${esc(s.calibre_url)}"><label for="calibre_user">User name</label><input type="text" id="calibre_user" autocomplete="off" value="${esc(s.calibre_user)}"><label for="calibre_pass">Password</label><input type="password" id="calibre_pass" autocomplete="new-password" placeholder="${s.calibre ? 'Saved. Type to replace' : ''}"></div>
      <div class="bar" style="margin-top:14px"><button class="btn go" data-test="calibre">Save and test</button><span></span></div></div>
      <div class="lib" id="set-abs"><h2>Audiobookshelf</h2><p>For two-way sync. In Audiobookshelf, sign in as an admin, open Settings, then <b>API Keys</b>, and make a key.</p><div class="form"><label for="abs_url">Address</label><input type="text" id="abs_url" placeholder="http://192.168.1.10:13378" value="${esc(s.abs_url)}"><label for="abs_token">API key</label><input type="password" id="abs_token" autocomplete="off" placeholder="${s.abs ? 'Saved. Type to replace' : ''}"></div>
      <div class="bar" style="margin-top:14px"><button class="btn go" data-test="abs">Save and test</button><span></span></div></div>
      <div class="lib"><h2>Read on other devices</h2><p>Add this address to KOReader, Moon+ Reader, Panels or any app that supports OPDS catalogues:</p><p><b>${esc(location.origin)}/opds</b></p></div>
      <div class="lib"><h2>Good to know</h2><p class="soft">Stackroom ${esc(S.version)}. Its database and covers are in <span class="path">${esc(s.data)}</span>. Back up that folder to keep your corrections. ${S.password ? 'A password is set.' : 'No password is set, so keep it on your home network.'}</p></div>`);
    const paint = guard(async () => { const k = {main: deep($('#cm').value), acc: $('#ca').value, mode: $('#cd').value}, h = document.documentElement; h.style.setProperty('--main', k.main); h.style.setProperty('--acc', k.acc); h.dataset.mode = k.mode; $$('[name=sw]').forEach(x => x.checked = x.value === `${k.main} ${k.acc}`); clearTimeout(paint.t); paint.t = setTimeout(() => api('/api/settings', {look: k}).catch(e => toast(e.message)), 300) });
    $('#cd').value = s.look.mode; $('#cd').onchange = $('#cm').oninput = $('#ca').oninput = () => paint();
    $$('[name=sw]').forEach(x => x.onchange = () => { [$('#cm').value, $('#ca').value] = x.value.split(' '); paint() });
    on('[data-test]', 'click', async e => { const v = e.target.dataset.test, m = e.target.nextElementSibling, b = {}; $$('input', e.target.closest('.lib')).forEach(i => { if (i.type !== 'password' || i.value.trim()) b[i.id] = i.value }); m.className = 'soft'; m.textContent = 'Testing…'; try { await api('/api/settings', b); m.innerHTML = esc((await api(`/api/sync/${v}/test`, {})).msg) + ' <a href="#/sync">Open Two-way sync</a>' } catch (x) { m.className = 'err'; m.textContent = x.message } });
    if (VIEWS.jump) { $('#set-' + VIEWS.jump).scrollIntoView(); VIEWS.jump = null }
    on('#save', 'click', async () => { const b = {contact: $('#contact').value}; for (const k of ['hardcover_token', 'google_key', 'comicvine_key']) if ($('#' + k).value.trim()) b[k] = $('#' + k).value; await api('/api/settings', b); toast('Saved'); refresh() });
  }
};
const diff = (ch, src) => { let p = {}; try { p = JSON.parse(src) } catch {} const cut = s => s.length > 220 ? s.slice(0, 220) + '…' : s; return ch.map(([k, a, b]) => `<label><input type="checkbox" checked value="${k}"><span>${LABEL[k]}</span><span>${a ? `<del>${esc(cut(a))}</del> ` : ''}<ins>${esc(cut(b)) || '(blank)'}</ins>${typeof p === 'object' && p[k] ? ` <span class="soft small">${esc(p[k])}</span>` : ''}</span></label>`).join('') };
async function list(live, what, t, key) {
  const q = view.q, page = +q.page || 0, j = await api(`/api/${what}?` + new URLSearchParams(q)); if (!live()) return;
  main(head(t, `${N(j.total)} ${t.toLowerCase()}`) + `<div class="bar"><input type="search" id="q" placeholder="Find ${t.toLowerCase()}" aria-label="Find" value="${esc(q.q)}"><select id="lk" aria-label="Show"><option value="">Everything</option>${Object.entries(KIND).map(([k, [t]]) => `<option value="${k}"${q.kind === k ? ' selected' : ''}>${t}</option>`).join('')}</select></div>` + (j.items.length ? `<div class="rows">${j.items.map(i => `<button data-v="${esc(i.name)}"><span>${esc(i.name)}</span><span class="soft num">${N(i.n)}</span></button>`).join('')}</div>` : '<div class="empty"><h2>Nothing found</h2></div>') + pager(page, Math.ceil(j.total / 200)));
  let tm; $('#q').oninput = e => { clearTimeout(tm); tm = setTimeout(() => { VIEWS.focus = e.target.selectionStart; go(what, {kind: q.kind, q: e.target.value.trim()}) }, 300) };
  if (VIEWS.focus != null) { $('#q').focus(); $('#q').setSelectionRange(VIEWS.focus, VIEWS.focus); VIEWS.focus = null }
  $$('.rows button').forEach(b => b.onclick = () => go('books', {kind: q.kind, [key]: b.dataset.v, sort: key === 'series' ? 'series' : 'author'}));
  turnPages(Math.ceil(j.total / 200), n => go(what, {...q, page: n}));
  $('#lk').onchange = e => go(what, {q: q.q, kind: e.target.value});
}

/* ---------- acting on several books ---------- */
function selBar() {
  const n = selAll ? selAll.n : sel.size, b = $('#sel'); b.hidden = !n; $('#main').classList.toggle('picking', !!n); if (!n) return;
  b.innerHTML = `<b>${pl(n, 'book')} selected</b><button class="btn" data-x="look">Look up</button><button class="btn" data-x="edit">Edit details</button><button class="btn" data-x="copy">Clean copy</button><button class="btn" data-x="read">Mark read</button><button class="btn" data-x="unread">Mark unread</button>${['comic', 'magazine'].includes(view.q.kind) ? `<button class="btn" data-x="move">Move to ${view.q.kind === 'comic' ? 'Magazines' : 'Comics'}</button>` : ''}<button class="btn" data-x="rm">Remove</button><button class="btn" data-x="none">Clear</button>`;
  const who = () => { if (selAll) { const {n, ...f} = selAll; return {filter: f} } return {ids: [...sel]} };
  on('[data-x]', 'click', async e => {
    const x = e.target.dataset.x;
    if (x === 'none') { sel.clear(); selAll = null; $$('.bk input').forEach(i => i.checked = false); return selBar() }
    if (x === 'look') { await api('/api/run/metadata', {...who(), auto: 'fill', again: true}); toast('Looking them up. Corrections will wait in Fix-ups.'); poll() }
    if (x === 'rm' && await ask(`Remove ${pl(n, 'book')}?`, 'They leave Stackroom, and files move to the library’s trash folder only where you allowed file changes. History can undo this.', 'Remove', 1)) { const r = await api('/api/remove', who()); toast(`${pl(r.removed, 'book')} removed`, r.batch); refresh() }
    if (x === 'copy') { const p = await pickFolder(store.get('dest', '')); if (p) { store.set('dest', p); await api('/api/run/export', {...who(), dest: p}); poll() } }
    if (x === 'move') { const to = view.q.kind === 'comic' ? 'magazine' : 'comic', r = await api('/api/edit', {...who(), fields: {kind: to}}); toast(`${pl(r.changed, 'item')} moved to ${KIND[to][0]}`, r.batch); refresh() }
    if (x === 'read' || x === 'unread') { const r = await api('/api/mark', {...who(), read: x === 'read'}); toast(`${pl(r.n, 'book')} marked ${x}`); refresh() }
    if (x === 'edit') {
      const F = ['author', 'series', 'publisher', 'language', 'tags', 'narrator'];
      const ok = await ask(`Edit ${pl(n, 'book')}`, `Only boxes you fill in are changed.<div class="form" style="margin-top:12px">${F.map(k => `<label for="b-${k}">${LABEL[k]}</label><input type="text" id="b-${k}">`).join('')}</div>`, 'Save changes');
      if (ok) { const f = {}; F.forEach(k => { const v = $('#b-' + k).value.trim(); if (v) f[k] = v }); if (Object.keys(f).length) { const r = await api('/api/edit', {...who(), fields: f}); toast(`${pl(r.changed, 'book')} changed`, r.batch); refresh() } }
    }
  }, b);
}
function ask(t, html, yes, bad) {
  const d = $('#ask'); d.innerHTML = `<h2>${t}</h2><div>${html}</div><div class="bar" style="margin:20px 0 0"><button class="btn ${bad ? 'bad' : 'go'}" data-y>${yes}</button><button class="btn" data-n>Cancel</button></div>`; d.showModal();
  return new Promise(r => { const end = v => { d.onclose = null; d.close(); r(v) }; $('[data-y]', d).onclick = () => end(true); $('[data-n]', d).onclick = () => end(false); d.onclose = () => r(false) });
}
async function folderList(box, path, set) {
  let j; try { j = await api('/api/browse?path=' + encodeURIComponent(path || '')) } catch (e) { if (path) return folderList(box, '', set); throw e }
  set(j.path, j.calibre);
  box.innerHTML = (j.parent !== null ? `<button type="button" data-p="${esc(j.parent)}">Up one folder</button>` : '') + j.dirs.map(d => `<button type="button" data-p="${esc(j.path ? j.path.replace(/[\\/]$/, '') + (j.path.includes('\\') ? '\\' : '/') + d : d)}">${esc(d)}</button>`).join('');
  $$('button', box).forEach(b => b.onclick = guard(() => folderList(box, b.dataset.p, set)));
}
async function pickFolder(start) {
  let cur = ''; const p = ask('Choose a folder', '<b class="path" id="fp"></b><div class="dirs"></div>', 'Use this folder');
  await folderList($('#ask .dirs'), start, x => { cur = x; $('#fp').textContent = x || 'This computer' }).catch(e => toast(e.message)); return await p ? cur : null;
}
async function addLibrary() {
  const p = ask('Add a library', `<p class="soft">Open the folder that holds your books${S.docker ? '. In Docker you’ll find it under the names set in docker-compose.yml' : ''}.</p><div class="form"><label for="np">Folder</label><input type="text" id="np"></div><div class="dirs"></div><div class="form"><label for="nk">Contains</label><select id="nk"><option value="auto">Work it out for me</option><option value="calibre">A Calibre library</option><option value="mixed">Books and audiobooks</option><option value="audio">Only audiobooks</option><option value="comics">Comics and magazines</option></select><label for="nn">Name</label><input type="text" id="nn" placeholder="Optional"></div>`, 'Add and scan');
  $('#nk').value = 'auto'; folderList($('#ask .dirs'), '', (x, c) => { $('#np').value = x; $('#nk').value = c ? 'calibre' : $('#nk').value === 'calibre' ? 'auto' : $('#nk').value }).catch(e => toast(e.message));
  if (await p) try { await api('/api/libraries', {path: $('#np').value, kind: $('#nk').value, name: $('#nn').value.trim()}); toast('Scanning. Books appear as they’re found.'); poll(); go('libraries'); refresh() } catch (e) { toast(e.message) }
}

/* ---------- one book ---------- */
async function openBook(id) {
  const d = $('#panel'); let b; try { b = await api('/api/book/' + id) } catch (e) { return toast(e.message) }
  const own = b.prov['*'] || 'File', lv = b.health ? 'bad' : b.match || (b.conf < 50 ? 'check' : ''), bt = b.health || LEVEL[lv] || 'Not looked up yet', isBook = ['ebook', 'audio'].includes(b.kind);
  const fm = b.files.map(f => f.ext), read = fm.includes('epub') || fm.some(x => /^cb/.test(x)) || fm.includes('pdf'), play = !!b.listen;
  const row = k => b[k] ? `<dt>${LABEL[k]}</dt><dd>${esc(b[k])}</dd><span class="from">${esc(b.prov[k] || own)}</span>` : '';
  d.innerHTML = `<button class="x" aria-label="Close">×</button><div class="in"><div class="top"><div>${cover(b, 1)}</div><div><h1>${esc(b.title)}</h1>${b.subtitle ? `<p style="font:italic 17px/1.4 var(--serif);margin:6px 0 0">${esc(b.subtitle)}</p>` : ''}
    <p style="margin:8px 0">${b.authors.map(a => `<a href="#/books?author=${encodeURIComponent(a)}&sort=series">${esc(a)}</a>`).join(', ') || (isBook ? '<em>No author</em>' : '')}${b.series ? `<br><a href="#/books?series=${encodeURIComponent(b.series)}&sort=series" class="soft">${place(b)}</a>` : ''}</p>
    <p><span class="badge ${lv || 'none'}">${esc(bt)}</span>${b.note && !b.health && !['verified', 'yours'].includes(b.match) ? ` <span class="soft small">${esc(b.note)}</span>` : ''}</p>
    <div class="bar">${read ? `<button class="btn go" data-do="read">${b.pct >= .98 ? 'Read again' : b.pct > 0 ? 'Continue reading' : 'Read'}</button>` : ''}${play ? `<button class="btn go" data-do="play">${b.pct >= .98 ? 'Listen again' : b.pct > 0 ? 'Continue' : 'Listen'}</button>` : ''}<button class="btn" data-do="look">Look up online</button><button class="btn" data-do="edit">Edit</button><button class="btn" data-do="fav" aria-pressed="${!!b.fav}">${b.fav ? '★ Favourite' : '☆ Favourite'}</button></div></div></div>
    <div class="filed"><span class="small soft">Filed as</span><br><b>${b.filed.split('/').map(esc).join('<i>/</i>')}</b></div><div id="work"></div>
    <div id="facts">${b.description ? `<p style="white-space:pre-line;font-family:var(--serif);font-size:16px;line-height:1.6">${esc(b.description)}</p>` : ''}
    <dl class="meta">${['title', 'subtitle', 'author', 'series', 'series_index', 'year', 'publisher', 'language', 'isbn', 'narrator', 'asin', 'tags'].map(row).join('')}${b.duration ? `<dt>Length</dt><dd>${dur(b.duration)}</dd><span class="from"></span>` : ''}${b.description ? `<dt>Description</dt><dd class="soft">Above</dd><span class="from">${esc(b.prov.description || own)}</span>` : ''}</dl>
    <div class="sec"><h2>Files</h2><dl class="meta">${b.files.slice(0, 60).map(f => `<dt>${esc(f.ext.toUpperCase())}, ${size(f.size)}</dt><dd class="path">${esc(f.path)}</dd><span class="from" style="display:block"><a href="/file/${f.id}">Download</a></span>`).join('')}</dl>${b.files.length > 1 ? `<p style="margin-top:10px"><a class="btn" href="/api/book/${id}/zip">Download all as one zip</a></p>` : ''}</div>
    ${b.more.length ? `<div class="sec"><h2>More in ${esc(b.series)}</h2><div class="grid" style="grid-template-columns:repeat(auto-fill,minmax(96px,1fr))">${b.more.slice(0, 18).map(card).join('')}</div></div>` : ''}
    <div class="sec"><button class="btn" data-do="mark">Mark as ${b.pct >= .98 ? 'unread' : 'read'}</button> <button class="btn bad" data-do="rm">Remove this book</button></div></div></div>`;
  if (!d.open) d.showModal(); d.scrollTop = 0;
  $('.x', d).onclick = () => d.close(); d.onclick = e => { if (e.target === d || e.target.closest('a[href^="#"]')) d.close() };
  const again = async () => { await openBook(id); refresh() };
  on('[data-do]', 'click', async e => {
    const x = e.currentTarget.dataset.do;
    if (x === 'read') return fm.includes('epub') ? readEpub(b) : fm.some(f => /^cb/.test(f)) ? readComic(b) : window.open(`/file/${b.files.find(f => f.ext === 'pdf').id}?view=1`);
    if (x === 'play') return playAudio(b);
    if (x === 'fav') { await api('/api/edit', {ids: [id], fields: {fav: b.fav ? 0 : 1}}); return again() }
    if (x === 'rm') { if (await ask(`Remove ${esc(b.title)}?`, b.allow_changes ? 'Its files move to the library’s trash folder. You can undo this.' : 'It leaves Stackroom. The files stay where they are. You can undo this.', 'Remove', 1)) { const r = await api('/api/remove', {ids: [id]}); d.close(); toast('Removed', r.batch); refresh() } return }
    if (x === 'mark') { await api('/api/mark', {ids: [id], read: !(b.pct >= .98)}); return again() }
    if (x === 'edit') return editBook(b, again);
    if (x === 'look') return lookBook(b, again);
  }, d);
}
function editBook(b, again) {
  const w = $('#work'); $('#facts').hidden = true;
  const F = ['title', 'subtitle', 'author', 'series', 'series_index', 'year', 'publisher', 'language', 'isbn', ...(b.listen ? ['narrator', 'asin'] : []), 'tags'];
  w.innerHTML = `<form><div class="form">${F.map(k => `<label for="e-${k}">${LABEL[k]}</label><input type="text" id="e-${k}" value="${esc(b[k])}">`).join('')}<label for="e-description">Description</label><textarea id="e-description">${esc(b.description)}</textarea><label for="e-cover">Cover</label><input type="file" id="e-cover" accept="image/*"></div><p class="soft small" style="margin-top:8px">Put & between two authors.</p><div class="bar"><button class="btn go">Save changes</button><button type="button" class="btn" data-c>Cancel</button></div></form>`;
  $('[data-c]', w).onclick = () => { w.innerHTML = ''; $('#facts').hidden = false };
  $('form', w).onsubmit = async e => { e.preventDefault(); try {
    const f = {}; [...F, 'description'].forEach(k => { const v = $('#e-' + k).value.trim(); if (v !== (b[k] ?? '')) f[k] = v });
    const c = $('#e-cover').files[0]; if (c) { const fd = new FormData(); fd.append('file', c); await api(`/api/book/${b.id}/cover`, fd) }
    const r = await api('/api/edit', {ids: [b.id], fields: f, confirm: ['title', 'author', 'series'].some(k => k in f)}); toast('Saved', r.batch); again() } catch (x) { toast(x.message) } };
}
async function lookBook(b, again, terms) {
  const w = $('#work'); w.innerHTML = `<div class="look"><h2>Asking the book services…</h2><p class="soft">This takes a few seconds.</p></div>`;
  let r, err; try { r = await api(`/api/book/${b.id}/lookup?` + new URLSearchParams(terms || {})) } catch (e) { err = e.message }
  let pick = r ? {...r.fields} : {}, src = r ? r.sources : {};
  const draw = (title) => {
    const ch = Object.entries(pick).filter(([k, v]) => LABEL[k] && String(b[k] ?? '') !== String(v)), can = k => terms ? true : r.fill ? k in r.fill || k in r.change : true;
    const cv = r && r.covers.length ? `<h3 style="margin-top:14px">Cover</h3><div class="cvs"><label><input type="radio" name="cv" value="" checked><img src="/cover/${b.id}?v=${b.cover_v}" alt="Current cover">Keep mine</label>${r.covers.slice(0, 5).map(c => `<label><input type="radio" name="cv" value="${esc(c.url)}"><img src="${esc(c.url)}" alt="Cover from ${esc(c.source)}" referrerpolicy="no-referrer" onerror="this.parentNode.remove()">${esc(c.source)}</label>`).join('')}</div>` : '';
    w.innerHTML = `<div class="look">${err ? `<h2>The lookup didn’t work</h2><p class="err">${esc(err)}</p>` : `<h2>${title}</h2>` + (Object.keys(pick).length ? (ch.length ? `<div class="diff">${ch.map(([k, v]) => diff([[k, String(b[k] ?? ''), String(v)]], JSON.stringify(src)).replace(' checked', can(k) ? ' checked' : '')).join('')}</div>` : '<p>Everything the services know already matches what you have.</p>') + cv + `<div class="bar" style="margin:14px 0 0"><button class="btn go" data-ok>${ch.length ? 'Use ticked details' : 'Confirm it’s right'}</button><button class="btn" data-c>Close</button></div>` : '<p class="soft">Try a shorter title, or type the ISBN from the copyright page.</p>')}
      ${Object.keys(r?.down || {}).length ? `<p class="small soft" style="margin-top:12px">Not answering: ${Object.entries(r.down).map(([k, v]) => esc(`${k} (${v})`)).join(', ')}</p>` : ''}
      <form class="bar" style="margin:18px 0 0"><input type="text" name="title" aria-label="Title" value="${esc(terms?.title ?? b.title)}"><input type="text" name="author" aria-label="Author" value="${esc(terms?.author ?? b.author)}"><input type="text" name="isbn" aria-label="ISBN" placeholder="ISBN" size="14" value="${esc(terms?.isbn ?? '')}"><button class="btn">Search again</button></form>
      ${r?.matches.length ? `<h3 style="margin-top:16px">Pick a different match</h3>${r.matches.map((m, i) => `<div class="match">${m.cover ? `<img src="${esc(m.cover)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'">` : '<span></span>'}<span><b>${esc(m.fields.title)}</b> <span class="soft">${esc(m.fields.author)}${m.fields.year ? ', ' + esc(m.fields.year) : ''}</span><br><span class="small soft">${m.fields.series ? esc(m.fields.series) + (m.fields.series_index ? ' #' + esc(m.fields.series_index) : '') + '. ' : ''}${esc(m.source)}, ${m.score}% match${m.hit ? ', exact edition' : ''}</span></span><button class="btn" data-pick="${i}">Use</button></div>`).join('')}` : ''}</div>`;
    $('form', w).onsubmit = e => { e.preventDefault(); lookBook(b, again, Object.fromEntries(new FormData(e.target))) };
    $$('[data-pick]', w).forEach(x => x.onclick = () => { const m = r.matches[x.dataset.pick]; pick = {...m.fields}; src = Object.fromEntries(Object.keys(pick).map(k => [k, m.source])); terms = terms || {}; draw(`From ${esc(m.source)}`); w.scrollIntoView({block: 'start'}) });
    if ($('[data-c]', w)) $('[data-c]', w).onclick = () => w.innerHTML = '';
    if ($('[data-ok]', w)) on('[data-ok]', 'click', async () => { const f = {}; $$('.diff input:checked', w).forEach(i => f[i.value] = pick[i.value]); const c = $('[name=cv]:checked', w)?.value; if (c) await api(`/api/book/${b.id}/cover`, {url: c}); const x = await api('/api/edit', {ids: [b.id], fields: f, sources: src, confirm: true}); toast('Saved', x.batch); again() }, w);
  };
  draw(err ? '' : {verified: 'Verified match', likely: 'Probable match', check: 'Possible match. Check it carefully', none: 'No good match found'}[r.level]);
}

/* ---------- readers ---------- */
const THEMES = {paper: ['#faf8f2', '#222'], white: ['#fff', '#111'], dusk: ['#23282b', '#cfd6d3'], black: ['#000', '#b8b8b8']};
let closeReader = null;
function shell(b, tools) {
  const r = $('#reader'); r.hidden = false; $('#panel').close();
  r.innerHTML = `<header><button data-q>Close</button><b>${esc(b.title)}</b>${tools}</header><div class="stage"></div><footer></footer>`;
  const bye = () => { r.hidden = true; r.innerHTML = ''; document.removeEventListener('keydown', keys); closeReader = null; refresh() }; let keys = () => {};
  $('[data-q]', r).onclick = () => closeReader(); closeReader = bye;
  return {r, stage: $('.stage', r), foot: $('footer', r), keys: f => { keys = f; document.addEventListener('keydown', f) }, bye};
}
const save = (id, pos, pct) => { clearTimeout(save.t); save.t = setTimeout(() => api(`/api/book/${id}/progress`, {pos, pct}).catch(() => {}), 600) };
const posOf = b => { try { return JSON.parse(b.pos) || {} } catch { return {} } };
async function readEpub(b) {
  const e = await api(`/api/book/${b.id}/epub`), total = e.sizes.reduce((a, c) => a + c, 0) || 1;
  let {c = 0, f = 0} = posOf(b), set = store.get('epub', {size: 19, theme: 'paper'}), pg = 0, pages = 1, last = false;
  const {r, stage, foot, keys} = shell(b, `${e.toc.length ? `<select aria-label="Chapter"><option value="">Contents</option>${e.toc.map(t => `<option value="${t.i}">${esc(t.t)}</option>`).join('')}</select>` : ''}<button data-m aria-label="Smaller text">A−</button><button data-p aria-label="Larger text">A+</button><button data-t>Page colour</button>`);
  stage.innerHTML = '<iframe sandbox="allow-same-origin" title="Book page"></iframe>'; foot.innerHTML = '<button class="link" data-b>Previous page</button><span style="flex:1;text-align:center"></span><button class="link" data-n>Next page</button>';
  const fr = $('iframe', stage), doc = () => fr.contentDocument;
  const css = () => { const [bg, ink] = THEMES[set.theme] || THEMES.paper; r.style.setProperty('--rb', bg); r.style.setProperty('--ri', ink); const W = fr.clientWidth, pad = Math.max(22, (W - 760) / 2), w = W - 2 * pad;
    let s = doc().getElementById('sr-css'); if (!s) { s = doc().createElement('style'); s.id = 'sr-css'; (doc().head || doc().documentElement).append(s) }
    s.textContent = `html{height:100%!important;margin:0!important;overflow:hidden!important;background:${bg}!important}body{height:calc(100vh - 56px)!important;margin:28px ${pad}px!important;padding:0!important;width:${w}px!important;max-width:none!important;column-width:${w}px!important;column-gap:${2 * pad}px!important;column-fill:auto!important;color:${ink}!important;background:transparent!important;font-size:${set.size}px!important;line-height:1.6!important;overflow-wrap:break-word}body *{max-width:100%!important}img,svg{max-height:calc(100vh - 80px)!important;object-fit:contain}${['dusk', 'black'].includes(set.theme) ? 'body *{color:inherit!important;background-color:transparent!important}' : ''}a{color:inherit}`;
    pages = Math.max(1, Math.round((doc().body.scrollWidth + 2 * pad) / W)) };
  const show = () => { pg = Math.max(0, Math.min(pg, pages - 1)); const el = doc().scrollingElement || doc().documentElement; el.scrollLeft = pg * fr.clientWidth; doc().body.scrollLeft = pg * fr.clientWidth; if (el.scrollLeft < pg * fr.clientWidth - 5) doc().body.style.transform = `translateX(${-pg * fr.clientWidth + el.scrollLeft}px)`; else doc().body.style.transform = '';
    f = pages > 1 ? pg / pages : 0; const done = e.sizes.slice(0, c).reduce((a, x) => a + x, 0) + e.sizes[c] * ((pg + 1) / pages), pct = done / total; $('span', foot).textContent = `${Math.round(pct * 100)}%`; save(b.id, {c, f}, pct) };
  const load = i => { c = i; fr.src = `/read/${b.id}/` + e.spine[c].split('/').map(encodeURIComponent).join('/') };
  const turn = d => { if (pg + d >= pages) { if (c + 1 < e.spine.length) { f = 0; last = false; load(c + 1) } } else if (pg + d < 0) { if (c) { last = true; load(c - 1) } } else { pg += d; show() } };
  const key = ev => { if (['ArrowRight', 'PageDown', ' '].includes(ev.key)) { ev.preventDefault(); turn(1) } else if (['ArrowLeft', 'PageUp'].includes(ev.key)) { ev.preventDefault(); turn(-1) } else if (ev.key === 'Escape') closeReader() };
  fr.onload = () => { if (!doc()?.body) return; css(); const h = decodeURIComponent(fr.contentWindow.location.hash.slice(1)), t = h && doc().getElementById(h); pg = last ? pages - 1 : t ? Math.floor(t.getBoundingClientRect().left / fr.clientWidth) : Math.round(f * pages); last = false; show(); doc().fonts?.ready.then(() => { const k = f; css(); if (pg) pg = Math.round(k * pages); show() });
    doc().addEventListener('keydown', key); let x0; doc().addEventListener('touchstart', q => x0 = q.touches[0].clientX, {passive: true}); doc().addEventListener('touchend', q => { const dx = q.changedTouches[0].clientX - x0; if (Math.abs(dx) > 45) turn(dx < 0 ? 1 : -1) });
    doc().addEventListener('click', q => { const a = q.target.closest('a[href]'); if (a) { q.preventDefault(); const u = new URL(a.href), pre = `/read/${b.id}/`; if (u.origin === location.origin && u.pathname.startsWith(pre)) { const i = e.spine.indexOf(decodeURIComponent(u.pathname.slice(pre.length))); if (i >= 0) { f = 0; c = i; fr.src = u.pathname + u.hash; if (u.pathname === fr.contentWindow.location.pathname) fr.onload() } } else if (/^https?:/.test(u.protocol)) window.open(u.href, '_blank', 'noopener'); return } const X = q.clientX % fr.clientWidth; if (X > fr.clientWidth * .65) turn(1); else if (X < fr.clientWidth * .35) turn(-1) }) };
  const opt = o => { set = {...set, ...o}; store.set('epub', set); const k = f; css(); pg = Math.round(k * pages); show() };
  $('[data-m]', r).onclick = () => opt({size: Math.max(13, set.size - 2)}); $('[data-p]', r).onclick = () => opt({size: Math.min(36, set.size + 2)});
  $('[data-t]', r).onclick = () => { const k = Object.keys(THEMES); opt({theme: k[(k.indexOf(set.theme) + 1) % k.length]}) };
  $('[data-b]', foot).onclick = () => turn(-1); $('[data-n]', foot).onclick = () => turn(1);
  if ($('select', r)) $('select', r).onchange = v => { if (v.target.value !== '') { f = 0; load(+v.target.value); v.target.value = '' } };
  const rs = () => { if (!r.hidden && doc()?.body) opt({}) }; addEventListener('resize', rs); const was = closeReader; closeReader = () => { removeEventListener('resize', rs); was() };
  keys(key); load(Math.min(c, e.spine.length - 1));
}
async function readComic(b) {
  const {pages} = await api(`/api/book/${b.id}/pages`), k = 'comic-' + (b.series || b.id); let set = store.get(k, {}), {p = 0} = posOf(b); if (p >= pages - 1) p = 0;
  const {r, stage, foot, keys} = shell(b, '<button data-o="two">Two pages</button><button data-o="rtl">Right to left</button><button data-o="fit">Fit width</button>');
  r.style.setProperty('--rb', '#0c0f0e'); r.style.setProperty('--ri', '#dfe6e2');
  foot.innerHTML = `<input type="range" min="1" max="${pages}" aria-label="Page"><span class="num"></span>`;
  const next = b.more.find(m => +m.series_index > +b.series_index);
  const wide = {}; let step = 1;                  // landscape double-page spreads always stand alone
  const look = n => n < pages && wide[n] === undefined ? new Promise(r => { const i = new Image(); i.onload = () => r(wide[n] = i.naturalWidth > i.naturalHeight); i.onerror = () => r(wide[n] = false); i.src = `/page/${b.id}/${n}` }) : 0;
  const draw = async () => { if (set.two) { const at = p; await look(p); await look(p + 1); if (at !== p) return } const two = set.two && p > 0 && p + 1 < pages && !wide[p] && !wide[p + 1]; step = two ? 2 : 1; stage.innerHTML = `<div class="pages ${set.two && two ? 'two' : ''} ${set.rtl ? 'rtl' : ''} ${set.fit ? 'fit' : ''}"><img src="/page/${b.id}/${p}" alt="Page ${p + 1}">${two ? `<img src="/page/${b.id}/${p + 1}" alt="Page ${p + 2}">` : ''}</div>`; [1, 2, 3].forEach(i => { if (p + i < pages) new Image().src = `/page/${b.id}/${p + i}` }); $('input', foot).value = p + 1; $('span', foot).textContent = `${p + 1} of ${pages}`; $$('[data-o]', r).forEach(x => x.setAttribute('aria-pressed', !!set[x.dataset.o])); $$('[data-o]', r).forEach(x => x.style.background = set[x.dataset.o] ? '#33463e' : ''); save(b.id, {p}, (p + 1) / pages) };
  const turn = async d => { const s = step; if (d > 0 && p + s >= pages) { if (next && await ask(`Finished ${esc(b.title)}`, `Next: ${esc(next.title)}`, 'Read the next one')) { closeReader(); readComic(await api('/api/book/' + next.id)) } return } p = Math.max(0, p + (d > 0 ? s : -(set.two && p > 2 && !wide[p - 1] && !wide[p - 2] ? 2 : 1))); draw() };
  stage.onclick = e => { const x = e.clientX / innerWidth, d = x > .5 ? 1 : -1; turn(set.rtl ? -d : d) };
  let x0; stage.ontouchstart = e => x0 = e.touches[0].clientX; stage.ontouchend = e => { const dx = e.changedTouches[0].clientX - x0; if (Math.abs(dx) > 45) { e.preventDefault(); turn((dx < 0 ? 1 : -1) * (set.rtl ? -1 : 1)) } };
  $('input', foot).onchange = e => { p = e.target.value - 1; draw() };
  $$('[data-o]', r).forEach(x => x.onclick = () => { set[x.dataset.o] = !set[x.dataset.o]; if (x.dataset.o === 'fit') set.two = false; if (x.dataset.o === 'two') set.fit = false; store.set(k, set); draw() });
  keys(e => { if ($('#ask').open) return; if (e.key === 'ArrowRight') turn(set.rtl ? -1 : 1); else if (e.key === 'ArrowLeft') turn(set.rtl ? 1 : -1); else if (e.key === ' ' || e.key === 'PageDown') { e.preventDefault(); turn(1) } else if (e.key === 'PageUp') turn(-1); else if (e.key === 'Escape') closeReader() }); draw();
}
function playAudio(b) {
  const fl = b.files.filter(f => /^(mp3|m4b|m4a|mp4|flac|ogg|oga|opus|aac|wav|wma|mka|aiff?)$/.test(f.ext)); let {i = 0, t = 0} = posOf(b), off = 0, conv = false; if (i >= fl.length) i = t = 0;
  const {r, stage, keys, bye} = shell(b, `<select aria-label="Speed">${[.8, 1, 1.15, 1.25, 1.5, 1.75, 2].map(s => `<option value="${s}"${s === store.get('speed', 1) ? ' selected' : ''}>${s}×</option>`).join('')}</select>`); const tot = fl.reduce((a, f) => a + f.size, 0) || 1;
  stage.innerHTML = `<div class="audio">${cover({...b, kind: 'audio'}, 1)}<h2>${esc(b.title)}</h2><p class="soft" style="margin:0 auto 12px">${esc(b.author)}${b.narrator ? ', read by ' + esc(b.narrator) : ''}</p><audio controls></audio><p class="soft small num" data-pos hidden style="margin:6px auto 0"></p><div class="bar" style="justify-content:center;margin-top:12px"><button class="btn" data-j="-30">Back 30 s</button><button class="btn" data-j="30">Forward 30 s</button></div>${fl.length > 1 ? `<ol>${fl.map((f, n) => `<li><button data-f="${n}">${esc(f.name)}</button></li>`).join('')}</ol>` : ''}</div>`;
  const a = $('audio', stage), at = () => off + (a.currentTime || 0), clock = s => `${Math.floor(s / 3600)}:${String(Math.floor(s % 3600 / 60)).padStart(2, '0')}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
  // formats the browser can't play are converted on the way by Stackroom; those streams start at the wanted second
  const load = (n, from, play, convert) => { i = n; const f = fl[i]; conv = !!convert || /^(wma|mka|aiff?)$/.test(f.ext); off = conv ? from || 0 : 0; a.src = conv ? `/listen/${f.id}?t=${off}` : `/file/${f.id}?view=1`; $('[data-pos]', stage).hidden = !conv;
    a.onloadedmetadata = () => { if (!conv) a.currentTime = from || 0; a.playbackRate = +$('select', r).value; if (play) a.play().catch(() => {}) };
    a.onerror = () => { if (!conv) load(i, at() || from, play, true); else toast(r.hidden ? '' : 'That file can’t be played here. It may be damaged or copy-protected.') };
    $$('li', stage).forEach((l, x) => l.classList.toggle('on', x === i)) };
  const len = () => conv ? (b.duration || 0) * fl[i].size / tot : a.duration;
  const keep = () => { const d = len(); save(b.id, {i, t: at()}, (fl.slice(0, i).reduce((s, f) => s + f.size, 0) + fl[i].size * (d > 0 ? Math.min(1, at() / d) : 0)) / tot) };
  let lastT = 0; a.ontimeupdate = () => { if (conv) $('[data-pos]', stage).textContent = `At ${clock(at())}`; if (Date.now() - lastT > 5000) { lastT = Date.now(); keep() } }; a.onpause = keep; a.onended = () => { if (i + 1 < fl.length) load(i + 1, 0, 1) };
  $$('[data-j]', stage).forEach(x => x.onclick = () => { const to = Math.max(0, at() + +x.dataset.j); if (conv) load(i, to, 1, 1); else a.currentTime = to }); $$('[data-f]', stage).forEach(x => x.onclick = () => load(+x.dataset.f, 0, 1)); $('select', r).onchange = e => { a.playbackRate = +e.target.value; store.set('speed', +e.target.value) };
  closeReader = () => { a.onerror = null; a.pause(); keep(); a.removeAttribute('src'); a.load(); bye() }; keys(e => { if (e.key === 'Escape') closeReader() }); load(i, t, 1);
}

/* ---------- running jobs ---------- */
let polling, seen = store.get('seen', 0);
async function poll() {
  clearTimeout(polling); let js; try { js = await api('/api/jobs') } catch { return polling = setTimeout(poll, 10000) }
  const run = js.find(j => j.state === 'running') || js.find(j => j.state === 'waiting'), bar = $('#jobbar'); if (!bar) return; bar.hidden = !run;
  if (run) { const p = run.total ? run.done / run.total * 100 : 3, eta = run.eta > 90 ? `, about ${dur(run.eta)} left` : ''; bar.innerHTML = `<b>${esc(run.name)}</b><div class="m" title="${esc(run.msg)}">${esc(run.msg)}</div><div class="trk"><i style="width:${p}%"></i></div><div style="display:flex;justify-content:space-between"><span class="num">${run.total ? `${N(run.done)} of ${N(run.total)}${eta}` : ''}</span><button class="link">Stop</button></div>`; $('button', bar).onclick = () => api(`/api/jobs/${run.id}/stop`, {}).then(() => toast('Stopping after this book')) }
  const fin = js.filter(j => ['done', 'failed', 'stopped'].includes(j.state)), top = Math.max(0, ...fin.map(j => j.id));
  if (top < seen && !run) seen = 0;
  if (top > seen) { const j = fin.find(j => j.id === top); if (poll.on) { toast(`${j.name}: ${j.msg}`); if (!$('#panel').open && $('#reader').hidden && !$('#ask').open && !document.activeElement?.matches('input,textarea')) refresh(); else summary() } seen = top; store.set('seen', seen) }
  poll.on = true; polling = setTimeout(poll, run ? 1200 : 15000);
}
addEventListener('hashchange', () => { if ($('#reader').hidden) { if ($('#panel').open) $('#panel').close(); if (VIEWS.focus == null) scrollTo(0, 0); route() } });
route().then(poll);
