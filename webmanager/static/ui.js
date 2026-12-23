/* The dashboard's own behaviour: saving settings, the menu, the search, questions. */
(function () {
	'use strict';
	const $1 = (q, el) => (el || document).querySelector(q);
	const all = (q, el) => Array.from((el || document).querySelectorAll(q));
	const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');

	/* ---------- messages ---------- */
	let timer;
	function toast(text, bad) {
		const el = $1('#toast');
		el.textContent = text;
		el.className = 'show' + (bad ? ' bad' : '');
		clearTimeout(timer);
		timer = setTimeout(() => { el.className = ''; }, bad ? 6000 : 2200);
	}
	/* Ask before something that cannot be taken back. Resolves to true or false. */
	function ask(title, text, yes, danger) {
		const box = $1('#ask');
		$1('h2', box).textContent = title;
		$1('p', box).textContent = text;
		const go = $1('[data-yes]', box);
		go.textContent = yes;
		go.className = 'btn ' + (danger ? 'stop' : 'btn-ember');
		return new Promise(done => {
			let answer = false;
			go.onclick = () => { answer = true; box.close(); };
			box.onclose = () => done(answer);
			box.showModal();
		});
	}
	const post = (url, body) => fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
		body: JSON.stringify(body || {})}).then(r => r.json().then(d => {
			if (!r.ok || d.ok === false) throw new Error(d.error || 'the dashboard refused it');
			return d;
		}));
	/* Logged out in the meantime, for example by a new password: back to the login page. */
	const login = () => { location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search + location.hash); };
	const plain = window.fetch;
	window.fetch = (...a) => plain(...a).then(r => { if (r.headers.get('X-TWB-Login')) login(); return r; });
	window.ui = {toast, ask, post, esc, login};

	/* ---------- settings ---------- */
	function read(row) {
		const kind = row.dataset.kind, inputs = all('[data-in]', row);
		if (kind === 'switch') return String(inputs[0].getAttribute('aria-checked') === 'true');
		if (kind === 'troops' || kind === 'three') {
			const out = {};
			inputs.forEach(i => {
				const text = i.value.trim() || '0';
				if (!/^\d+$/.test(text)) throw new Error('Only whole numbers, not "' + i.value + '"');
				if (kind === 'three' || +text) out[i.dataset.part] = +text;
			});
			return JSON.stringify(out);
		}
		if (kind === 'units' || kind === 'units_off') return JSON.stringify(inputs
			.filter(i => i.classList.contains('on') === (kind === 'units')).map(i => i.dataset.part));
		if (kind === 'numbers') return JSON.stringify(inputs.filter(i => i.classList.contains('on')).map(i => +i.dataset.part));
		if (kind === 'periods') return JSON.stringify(all('.period', row).map(p => all('input', p).map(i => gameTime(i.value)))
			.filter(p => p[0] && p[1]).map(p => ({start: p[0], end: p[1]})));
		return inputs[0].value;
	}
	/* "24.12.26 18:00:00", the way the bot reads it, from and to the browser's own field. */
	const gameTime = v => { const m = v.match(/^\d\d(\d\d)-(\d\d)-(\d\d)T(\d\d:\d\d)/); return m ? m[3] + '.' + m[2] + '.' + m[1] + ' ' + m[4] + ':00' : ''; };
	const fieldTime = v => { const m = (v || '').match(/^(\d\d)\.(\d\d)\.(\d\d) (\d\d:\d\d)/); return m ? '20' + m[3] + '-' + m[2] + '-' + m[1] + 'T' + m[4] : ''; };
	function period(el) {
		el.innerHTML = '<input type="datetime-local" aria-label="From" data-in value="' + fieldTime(el.dataset.start) + '">' +
			'<button type="button" class="linkish" data-delperiod>Remove</button>' +
			'<input type="datetime-local" aria-label="Until" data-in value="' + fieldTime(el.dataset.end) + '">';
	}
	function save(row, what) {
		row.classList.add('saving');
		return post('/app/setting', Object.assign({key: row.dataset.key, village: row.dataset.village}, what)).then(d => {
			show(row, d);
			toast(d.message || 'Saved');
		}).catch(e => {
			toast('Not saved: ' + e.message, true);
			return post('/app/setting', {key: row.dataset.key, village: row.dataset.village, look: true}).then(d => show(row, d)).catch(() => {});
		}).finally(() => row.classList.remove('saving'));
	}
	/* The server answers with the setting as it is now, so the page never shows a guess. */
	function show(row, d) {
		const feature = row.closest('.feature');
		if (row.classList.contains('main')) {
			const on = d.value === 'true', sw = $1('.sw', row);
			sw.classList.toggle('on', on);
			sw.setAttribute('aria-checked', on);
			feature.classList.toggle('off', !on);
			return;
		}
		const more = $1('.parts.all', row), fresh = document.createElement('div');
		fresh.innerHTML = d.html;
		const next = fresh.firstElementChild, custom = row.dataset.kind === 'custom' && $1('.sc', row);
		if (custom) $1('.sc', next).replaceWith(custom);
		row.replaceWith(next);
		if (more) $1('.parts', next).classList.add('all');
		all('.period', next).forEach(period);
		const label = next.closest('.adv') && $1('[data-advlabel] em', next.closest('.adv'));
		if (label) {
			const rows = all('.srow', next.closest('.adv')), n = rows.filter(r => 'changed' in r.dataset).length;
			label.textContent = '(' + rows.length + (n ? ', ' + n + (d.village ? ' different' : ' changed') : '') + ')';
		}
	}
	function put(row) {
		let value;
		try { value = read(row); } catch (e) { toast('Not saved: ' + e.message, true); return; }
		save(row, {value: value});
	}
	document.addEventListener('change', e => {
		const row = e.target.closest('.srow');
		if (!row || !e.target.matches('[data-in]')) return;
		if (row.dataset.kind === 'secret' && !e.target.value.trim()) return;
		if (row.dataset.kind === 'periods' && all('.period input', row).some(i => !i.value)) return;
		put(row);
	});
	document.addEventListener('click', e => {
		const t = e.target.closest('button');
		const row = t && t.closest('.srow');
		if (!row) return;
		const d = t.dataset;
		if (t.classList.contains('sw')) {
			const on = t.getAttribute('aria-checked') !== 'true';
			const go = () => { t.setAttribute('aria-checked', on); t.classList.toggle('on', on); put(row); };
			if (on && row.dataset.confirm) ask('Are you sure?', row.dataset.confirm, 'Switch it on', true).then(yes => { if (yes) go(); });
			else go();
		} else if (t.classList.contains('chip')) {
			t.setAttribute('aria-pressed', t.classList.toggle('on'));
			put(row);
		} else if ('reset' in d) save(row, {reset: true});
		else if ('everyone' in d) ask('Make all villages the same?', 'The villages in this list lose their own value for this setting.', 'Make them the same')
			.then(yes => { if (yes) save(row, {everyone: true}); });
		else if ('more' in d) t.parentNode.classList.add('all');
		else if ('addperiod' in d) { const p = document.createElement('div'); p.className = 'period'; period(p); t.before(p); }
		else if ('delperiod' in d) { t.closest('.period').remove(); put(row); }
	});

	/* ---------- colours of this browser ---------- */
	document.addEventListener('click', e => {
		const pick = e.target.closest('button.theme');
		if (!pick) return;
		const name = pick.dataset.theme;
		document.documentElement.dataset.theme = name;
		document.cookie = 'twb_theme=' + name + ';path=/;max-age=31536000;samesite=lax';
		$1('meta[name=theme-color]').content = getComputedStyle(document.documentElement).getPropertyValue('--bar').trim();
		all('button.theme').forEach(b => b.setAttribute('aria-checked', b === pick));
		toast('Saved for this device');
	});

	/* ---------- jump to a setting (?find=key) ---------- */
	function jump() {
		const key = new URLSearchParams(location.search).get('find');
		const row = key && all('.srow').find(r => r.dataset.key === key);
		if (!row) return;
		for (let d = row.closest('details'); d; d = d.parentNode.closest('details')) d.open = true;
		const target = row.classList.contains('main') ? row.closest('.feature') : row;
		target.scrollIntoView({block: 'center'});
		row.classList.add('found');
	}

	/* ---------- tabs that follow the address (#name) ---------- */
	window.ui.tabs = function (id, names) {
		const show = () => {
			const want = location.hash.slice(1), name = names.includes(want) ? want : names[0];
			names.forEach(n => { $1('#pane-' + n).style.display = n === name ? '' : 'none'; });
			all('#' + id + ' .nav-link').forEach(a => a.classList.toggle('active', a.hash === '#' + name));
		};
		addEventListener('hashchange', show);
		show();
	};

	/* On a phone the tabs scroll sideways: bring the open one into view. */
	function showTab() {
		all('.nav-tabs').forEach(bar => { const a = $1('.nav-link.active', bar); if (a) bar.scrollLeft = a.offsetLeft - bar.offsetLeft - (bar.clientWidth - a.offsetWidth) / 2; });
	}
	document.addEventListener('click', e => { if (e.target.closest('.nav-tabs')) setTimeout(showTab, 0); });
	addEventListener('hashchange', () => setTimeout(showTab, 0));

	/* ---------- sheets ---------- */
	const open = id => { all('dialog[open]').forEach(d => d.close()); $1('#' + id).showModal(); };
	document.addEventListener('click', e => {
		const t = e.target.closest('[data-sheet], [data-close], [data-quick], [data-bot]');
		if (e.target.matches('dialog')) { e.target.close(); return; }
		if (!t) return;
		if (t.dataset.sheet) { open(t.dataset.sheet); if (t.dataset.sheet === 'find') find(); }
		else if ('close' in t.dataset) t.closest('dialog').close();
		else if (t.dataset.quick) quick(t);
		else if (t.dataset.bot === 'start') bot('/bot/start', 'Starting the bot');
		else ask('Stop the bot?', 'Nothing is farmed, built or sent until you start it again. Planned commands and snipes will be missed.', 'Stop the bot', true)
			.then(yes => { if (yes) bot('/bot/stop', 'Stopping the bot'); });
	});
	function bot(url, text) { toast(text); fetch(url).then(() => setTimeout(() => location.reload(), 900)); }
	function quick(t) {
		const on = t.getAttribute('aria-checked') !== 'true';
		const set = v => { t.setAttribute('aria-checked', v); t.classList.toggle('on', v); };
		set(on);
		fetch('/app/quick/set?key=' + t.dataset.quick + '&value=' + on).then(r => r.json()).then(d => {
			if (!d.ok) throw 0;
			toast('Saved. Works from the next round');
			all('.srow.main').filter(r => r.dataset.key === d.key).forEach(r => show(r, {value: String(on)}));
		}).catch(() => { set(!on); toast('Not saved', true); });
	}

	/* ---------- search ---------- */
	let index;
	function find() {
		const box = $1('#findbox'), hits = $1('#hits');
		box.focus();
		const draw = () => {
			const words = box.value.toLowerCase().split(/\s+/).filter(Boolean);
			if (!words.length) { hits.innerHTML = '<p class="muted">Type a part of the name, the explanation or the key in config.json.</p>'; return; }
			const score = s => (s.name.toLowerCase().includes(words[0]) ? 0 : 1);
			const found = index.filter(s => { const text = (s.name + ' ' + s.help + ' ' + s.key + ' ' + s.where).toLowerCase(); return words.every(w => text.includes(w)); })
				.sort((a, b) => score(a) - score(b)).slice(0, 30);
			hits.innerHTML = found.length ? found.map(s => '<a class="hit" href="' + esc(s.url) + '"><b>' + esc(s.name) + '</b><span>' + esc(s.where) +
				(s.level === 'advanced' ? ', advanced' : '') + '</span></a>').join('') : '<p class="muted">No setting found. Try another word.</p>';
		};
		box.oninput = draw;
		if (index) draw();
		else fetch('/app/setting/index').then(r => r.json()).then(d => { index = d; draw(); })
			.catch(() => { hits.innerHTML = '<p class="muted">The search could not be loaded. Reload the page and try again.</p>'; });
	}

	/* ---------- tables on a phone ----------
	   With five columns or more a row becomes a card. Each value then needs the
	   head of its column in front of it, also in rows a page adds later. */
	function label(table) {
		const heads = all('thead tr:not(.bulk-row) th', table).map(th => th.textContent.trim());
		all(':scope > tbody > tr, :scope > thead > .bulk-row', table).forEach(tr => Array.from(tr.children).forEach((td, i) => {
			td.dataset.label = heads[i] || '';
			td.classList.toggle('lead', i === +(table.dataset.lead || 0) && td.colSpan < 2);
		}));
	}
	function cards(root) {
		all('main table', root).forEach(table => {
			if (table.dataset.cards || table.dataset.plain !== undefined || all('thead tr:first-child th', table).length < 5) return;
			table.dataset.cards = 1;
			table.classList.add('cards');
			label(table);
			const body = $1('tbody', table);
			if (body) new MutationObserver(() => label(table)).observe(body, {childList: true});
		});
	}

	/* ---------- countdowns ---------- */
	const two = n => (n < 10 ? '0' : '') + n;
	function tick() {
		const now = Math.floor(Date.now() / 1000);
		all('[data-left]').forEach(el => {
			const s = el.dataset.left - now, h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
			el.textContent = s <= 0 ? (el.dataset.done || 'now') : (h ? h + ':' + two(m) : m) + ':' + two(s % 60);
		});
	}
	setInterval(tick, 1000);

	document.addEventListener('DOMContentLoaded', () => {
		all('.period').forEach(period);
		cards();
		new MutationObserver(() => cards()).observe($1('main'), {childList: true, subtree: true});
		tick();
		// After the page's own tabs have picked their pane.
		setTimeout(() => { jump(); showTab(); }, 50);
	});
})();
