"""The scripts that run in a page."""

from __future__ import annotations


# Runs before any script of the page, in every frame. WebRTC and WebTransport would bypass the proxy,
# and a "copy" button must not replace what the user has on the clipboard.
INIT_JS = r"""(() => {
  for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport'])
    try { Object.defineProperty(globalThis, name, {value: undefined, writable: false, configurable: false}); } catch {}
  try {
    const clip = globalThis.Clipboard && Clipboard.prototype;
    if (clip) { clip.writeText = async () => {}; clip.write = async () => {}; }
    // A page may close a box against other scripts, but not against the reader. For the page it stays closed.
    const attach = Element.prototype.attachShadow, closed = new WeakSet(), root = Object.getOwnPropertyDescriptor(Element.prototype, 'shadowRoot').get;
    Element.prototype.attachShadow = function (options) {
      const wanted = options && options.mode === 'closed', made = attach.call(this, wanted ? {...options, mode: 'open'} : options);
      if (wanted) closed.add(this);
      return made;
    };
    Object.defineProperty(Element.prototype, 'shadowRoot', {get() { return closed.has(this) ? null : root.call(this); }, configurable: true, enumerable: true});
  } catch {}
  try {
    const run = Document.prototype.execCommand;
    Document.prototype.execCommand = function (name, ...rest) {
      return /^(copy|cut|paste)$/i.test(name) ? false : run.call(this, name, ...rest);
    };
  } catch {}
})();"""

# Buddy's reader. It is registered as a selector engine, because Playwright runs those in a world of their own:
# the page shares the document with it but cannot change its functions. The selector carries a request, and the
# answer comes back as the text of an element that is never added to the page. A page can still give a form field
# the name of a property ("elements", "childNodes"), so properties are read through the prototypes.
READER_JS = r"""(() => {
  const get = (P, k) => { const d = Object.getOwnPropertyDescriptor(P, k); return d && d.get ? n => d.get.call(n) : n => n[k]; };
  const fn = (P, k) => { const f = P[k]; return (n, ...a) => f.apply(n, a); };
  const N = Node.prototype, E = Element.prototype, H = HTMLElement.prototype, D = Document.prototype, S = ShadowRoot.prototype;
  const nodeType = get(N, 'nodeType'), childNodes = get(N, 'childNodes'), parentNode = get(N, 'parentNode'), before = get(N, 'previousSibling'), connected = get(N, 'isConnected');
  const textContent = get(N, 'textContent'), rootOf = fn(N, 'getRootNode'), base = get(N, 'baseURI');
  const tagOf = get(E, 'localName'), attr = fn(E, 'getAttribute'), has = fn(E, 'hasAttribute'), shadow = get(E, 'shadowRoot'), closest = fn(E, 'closest');
  const matches = fn(E, 'matches'), allIn = fn(E, 'querySelectorAll'), rects = fn(E, 'getClientRects'), rect = fn(E, 'getBoundingClientRect'), rendered = fn(E, 'checkVisibility');
  const innerText = get(H, 'innerText'), editable = get(H, 'isContentEditable'), tabIndex = get(H, 'tabIndex');
  const bodyOf = get(D, 'body'), docAll = fn(D, 'querySelectorAll'), docById = fn(D, 'getElementById'), create = fn(D, 'createElement'), command = fn(D, 'execCommand');
  const fragmentAll = fn(DocumentFragment.prototype, 'querySelectorAll'), fragmentById = fn(DocumentFragment.prototype, 'getElementById');
  const html = n => n instanceof HTMLElement;
  const seenText = n => html(n) ? innerText(n) : textContent(n);
  const up = n => { const p = parentNode(n); return !p ? null : p instanceof ShadowRoot ? p.host : p instanceof Element ? p : null; };
  const rootAll = (n, s) => { const r = rootOf(n); return [...(r instanceof Document ? docAll(r, s) : r instanceof DocumentFragment ? fragmentAll(r, s) : r instanceof Element ? allIn(r, s) : [])]; };
  const rootById = (n, id) => { const r = rootOf(n); return r instanceof Document ? docById(r, id) : r instanceof DocumentFragment ? fragmentById(r, id) : null; };
  const within = (n, box) => { for (let p = n; p; p = up(p)) if (p === box) return true; return false; };
  const LONG = 20000;
  // A cut never leaves the first part of a word: it could be a piece of a key that is not recognised any more.
  const drawn = (n, which) => {  // text that a style sheet puts before or after an element
    const c = getComputedStyle(n, which).content;
    if (!c || c === 'none' || c === 'normal') return '';
    return (c.match(/"(?:[^"\\]|\\.)*"/g) || []).map(q => q.slice(1, -1).replace(/\\(.)/g, '$1')).join('').replace(/[\ue000-\uf8ff]/g, '');
  };
  const flat = s => { s = String(s ?? '').replace(/\s+/g, ' ').trim(); return s.length > LONG ? s.slice(0, LONG).replace(/\S+$/, '') : s; };

  const ids = new WeakMap(), nodes = new Map(), token = Math.random().toString(36).slice(2);
  let nextId = 1;
  const idOf = n => { let i = ids.get(n); if (!i) { i = nextId++; ids.set(n, i); nodes.set(i, new WeakRef(n)); } return i; };
  const byId = i => nodes.get(i)?.deref() ?? null;

  const FORM = {button: get(HTMLButtonElement.prototype, 'form'), input: get(HTMLInputElement.prototype, 'form'), select: get(HTMLSelectElement.prototype, 'form'), textarea: get(HTMLTextAreaElement.prototype, 'form')};
  const formOf = n => FORM[tagOf(n)] && html(n) ? FORM[tagOf(n)](n) : null;
  const inputType = get(HTMLInputElement.prototype, 'type'), buttonType = get(HTMLButtonElement.prototype, 'type');
  const typeOf = n => n instanceof HTMLInputElement ? inputType(n) : n instanceof HTMLButtonElement ? buttonType(n) : '';
  const submits = n => tagOf(n) === 'button' ? typeOf(n) === 'submit' : tagOf(n) === 'input' && ['submit', 'image'].includes(typeOf(n));
  const TEXT_TYPES = new Set(['text','search','url','tel','email','number','date','time','datetime-local','month','week','password']);
  const FIELDS = 'input,select,textarea';

  const labelText = n => {
    const by = (attr(n, 'aria-labelledby') || '').split(/\s+/).filter(Boolean).map(i => rootById(n, i)).filter(Boolean).map(seenText).join(' ');
    if (flat(by)) return flat(by);
    if (tagOf(n) !== 'form' && n.labels && n.labels.length) { const t = flat([...n.labels].map(seenText).join(' ')); if (t) return t; }
    return flat(attr(n, 'aria-label')) || flat(attr(n, 'placeholder')) || flat(attr(n, 'title')) || flat(attr(n, 'name'));
  };
  // Old pages have no <label>: the words stand before the field, often in the cell to the left. Only used to find private fields.
  const OTHER = 'h1,h2,h3,h4,h5,h6,a[href],button,input:not([type=hidden]),select,textarea';  // words in or before these belong to something else
  const wordsBefore = n => {
    if ((n.labels && n.labels.length) || ['aria-labelledby', 'aria-label', 'placeholder', 'title'].some(k => flat(attr(n, k)))) return '';
    for (let c = n; c && !matches(c, 'tr,li,table,form,fieldset,section,body'); c = up(c))
      for (let p = before(c); p; p = before(p)) {
        const box = nodeType(p) === 1;
        if ((!box && nodeType(p) !== 3) || (box && (SKIP.has(tagOf(p)) || typeOf(p) === 'hidden'))) continue;
        if (box && (matches(p, OTHER) || allIn(p, OTHER).length)) return '';
        const words = flat(textContent(p));
        if (words) return words.length <= 60 ? words : '';
      }
    return '';
  };
  // What a picture without a text is called: people see it, and a model can often tell from the name of the file.
  const pictureNames = n => [n, ...allIn(n, 'img')].map(e => ['img', 'input'].includes(tagOf(e)) ? attr(e, 'src') || '' : '').filter(s => s && !/^\s*data:/i.test(s))
    .map(s => s.split(/[?#]/)[0].split('/').pop()).filter(Boolean).map(s => 'picture ' + s).slice(0, 3).join(', ');
  const isField = n => {
    const tag = tagOf(n);
    return tag === 'textarea' || tag === 'select' || (tag === 'input' && TEXT_TYPES.has(typeOf(n))) || (html(n) && editable(n))
      || ['textbox','searchbox','combobox','spinbutton'].includes(attr(n, 'role'));
  };
  const hints = n => {
    if (!isField(n)) return null;
    let boxes = false;
    if (tagOf(n) === 'input' && n.maxLength === 1)
      for (let p = up(n), i = 0; p && i < 3 && !boxes; p = up(p), i++) boxes = allIn(p, 'input[maxlength="1"]').length >= 4;
    const masked = getComputedStyle(n).webkitTextSecurity;
    const by = (attr(n, 'aria-describedby') || '').split(/\s+/).filter(Boolean).map(i => rootById(n, i)).filter(Boolean).map(seenText).join(' ');
    const max = n.maxLength > 0 ? n.maxLength : (/^\\d\{(\d+)\}$/.exec(attr(n, 'pattern') || '') || [])[1];
    return {type: typeOf(n), auto: attr(n, 'autocomplete') || '', mode: attr(n, 'inputmode') || (typeOf(n) === 'tel' || typeOf(n) === 'number' ? 'numeric' : ''), max: +(max || 0),
      boxes, masked: !!masked && masked !== 'none',
      texts: [labelText(n), attr(n, 'aria-label'), attr(n, 'placeholder'), attr(n, 'title'), attr(n, 'name'), attr(n, 'id'), by, wordsBefore(n)].map(flat).filter(Boolean)};
  };
  const valueOf = n => {
    const tag = tagOf(n);
    if (tag === 'select') return [...n.selectedOptions].map(o => flat(o.label)).join(', ');
    if (tag === 'input') {
      if (typeOf(n) === 'password') return n.value ? '(filled in)' : '';
      if (typeOf(n) === 'checkbox' || typeOf(n) === 'radio') return n.checked ? 'on' : 'off';
      if (typeOf(n) === 'file') return [...(n.files || [])].map(f => flat(f.name)).join(', ');
    }
    return tag === 'input' || tag === 'textarea' ? flat(n.value) : flat(seenText(n));
  };
  const kindOf = n => {
    const tag = tagOf(n), type = typeOf(n), role = (attr(n, 'role') || '').toLowerCase();
    if ((tag === 'a' || tag === 'area') && has(n, 'href')) return role === 'button' ? 'button' : 'link';
    if (tag === 'button') return ['tab','menuitem','switch','checkbox','radio','option','combobox'].includes(role) ? role : 'button';
    if (tag === 'summary') return 'expander';
    if (tag === 'select') return 'select';
    if (tag === 'textarea') return 'text area';
    if (tag === 'input') {
      if (type === 'hidden') return '';
      if (['button','submit','reset','image'].includes(type)) return 'button';
      if (['checkbox','radio','file','range','color'].includes(type)) return type;
      return type !== 'text' ? type + ' field' : 'text field';
    }
    if (tag === 'label') return n.control && !rendered(n.control) ? (['radio','checkbox'].includes(typeOf(n.control)) ? typeOf(n.control) : 'clickable') : '';
    const p = up(n);
    if (html(n) && editable(n) && !(p && html(p) && editable(p))) return 'editable text';
    if (['button','link','checkbox','radio','tab','menuitem','menuitemcheckbox','menuitemradio','option','switch','combobox','textbox','searchbox','slider','spinbutton','treeitem','gridcell'].includes(role)
        && (role !== 'gridcell' || (html(n) && tabIndex(n) >= 0))) return role;
    if (['body','html','iframe','form'].includes(tag)) return '';
    if (has(n, 'onclick') || (has(n, 'tabindex') && html(n) && tabIndex(n) >= 0)) return 'clickable';
    if (getComputedStyle(n).cursor === 'pointer' && !(p && getComputedStyle(p).cursor === 'pointer')) return 'clickable';
    return '';
  };
  const address = (value, n) => { try { return new URL(value, base(n)).href; } catch { return ''; } };
  // The address as the browser itself builds it. On a page in windows-1254 it writes a Turkish letter in a query in another way.
  const LINK = {a: get(HTMLAnchorElement.prototype, 'href'), area: get(HTMLAreaElement.prototype, 'href')};
  const FORMACTION = {button: get(HTMLButtonElement.prototype, 'formAction'), input: get(HTMLInputElement.prototype, 'formAction')};
  const actionOf = get(HTMLFormElement.prototype, 'action');
  const linkAddress = n => address(attr(n, 'href'), n) && (html(n) ? LINK[tagOf(n)](n) : address(attr(n, 'href'), n));
  const formInfo = n => {
    const box = tagOf(n) === 'label' ? n.control : (closest(n, 'button') || n);
    const form = box && formOf(box);
    if (!form) return null;
    const owned = rootAll(form, 'button,' + FIELDS).filter(e => formOf(e) === form);
    const own = submits(box), button = own ? box : owned.find(submits) || null;
    const other = button && has(button, 'formaction'), raw = other ? attr(button, 'formaction') : attr(form, 'action');
    const method = ((button && has(button, 'formmethod') ? attr(button, 'formmethod') : attr(form, 'method')) || 'get').toLowerCase();
    const listed = owned.filter(e => tagOf(e) !== 'button' && !['submit','button','reset','image'].includes(typeOf(e)) && !matches(e, ':disabled'));
    return {submits: own, action: raw ? address(raw, form) && (other ? FORMACTION[tagOf(button)](button) : actionOf(form)) : document.URL, raw: flat(raw), method: ['get','post','dialog'].includes(method) ? method : 'get',
      button: button && {label: flat(tagOf(button) === 'button' ? seenText(button) : typeOf(button) === 'image' ? attr(button, 'alt') : button.value) || labelText(button) || pictureNames(button), name: flat(attr(button, 'name')), value: flat(attr(button, 'value')), disabled: matches(button, ':disabled')},
      count: listed.length, fields: listed.slice(0, 500).map(e => ({own: e === box, hidden: typeOf(e) === 'hidden', name: flat(attr(e, 'name')),
        label: typeOf(e) === 'hidden' ? flat(attr(e, 'name')) : labelText(e) || typeOf(e) || tagOf(e), value: valueOf(e), hints: hints(e)}))};
  };
  const describe = (n, full) => {
    const tag = tagOf(n), kind = kindOf(n) || 'element', type = typeOf(n);
    const field = ['input','textarea','select'].includes(tag);
    const own = tag === 'input' && ['submit','reset','button'].includes(type) ? (n.value || {submit: 'Submit', reset: 'Reset'}[type] || '')
      : tag === 'img' ? n.alt : tag === 'area' || type === 'image' ? attr(n, 'alt') : field || kind === 'editable text' ? '' : drawn(n, '::before') + seenText(n) + drawn(n, '::after');
    const pictures = [...allIn(n, 'img[alt],svg title')].map(e => tagOf(e) === 'img' ? e.alt : textContent(e)).join(' ');
    const seen = flat(own), other = labelText(n), link = closest(n, 'a[href],area[href]'), leads = link ? linkAddress(link) : '';
    const info = {id: idOf(n), kind, type, label: seen || other || flat(pictures) || (/^https?:/.test(leads) || field && type !== 'image' ? '' : flat(pictureNames(n))), also: seen && other && other !== seen && has(n, 'aria-label') ? other : '',
      hints: hints(n), disabled: matches(n, ':disabled') || attr(n, 'aria-disabled') === 'true', readonly: !!n.readOnly && field,
      focusable: html(n) && (tabIndex(n) >= 0 || has(n, 'tabindex') || editable(n))};
    if (tag === 'area') info.area = true;
    if (link) { info.href = leads || flat(attr(link, 'href')); info.target = flat(attr(link, 'target')); }
    const box = tag === 'label' ? n.control : n;
    if (box && ['checkbox','radio'].includes(typeOf(box))) info.checked = !!box.checked;
    else if (has(n, 'aria-checked')) info.checked = attr(n, 'aria-checked') === 'true';
    if (tag === 'summary') info.expanded = !!(parentNode(n) && parentNode(n).open);
    for (const s of ['selected','expanded','pressed']) if (has(n, 'aria-' + s)) info[s] = attr(n, 'aria-' + s) === 'true';
    if ((field && kind !== 'button' && info.checked === undefined) || kind === 'editable text') info.value = valueOf(n);
    if (tag === 'select') { info.options = [...n.options].slice(0, 2000).map(o => flat(o.label)); info.multiple = n.multiple; }
    if (full) info.form = formInfo(n);
    return info;
  };

  // The place of a node: its position among its siblings, from the top of the document. Two readings are compared by it.
  let positions = new WeakMap();  // emptied for every request, because the page can move everything in between
  const position = n => {
    const p = parentNode(n); if (!p) return 0;
    let known = positions.get(p);
    if (!known || known.get(n) === undefined) { known = new Map(); let i = 0; for (const c of childNodes(p)) if (nodeType(c) === 1) known.set(c, i++); positions.set(p, known); }
    return known.get(n) ?? 0;
  };
  const placeOf = n => {
    const steps = []; const body = bodyOf(document);
    for (let c = n; c && c !== body; c = up(c)) steps.push((parentNode(c) instanceof ShadowRoot ? 's' : '') + position(c));
    return ['b', ...steps.reverse()].join('.');
  };

  const BLOCK = new Set(['address','article','aside','blockquote','details','dialog','dd','div','dl','dt','fieldset','figcaption','figure','footer','form','h1','h2','h3','h4','h5','h6','header','hr','legend','li','main','nav','ol','p','pre','section','table','tr','ul','caption','tbody','thead','tfoot','summary','option']);
  const SKIP = new Set(['script','style','noscript','template','head','meta','link','title','desc','defs','symbol','metadata','clipPath','mask','marker','pattern','video','audio','datalist']);
  const BLIND = new Set(['canvas','object','embed']);
  const LISTS = 'table,ul,ol,dl,[role=table],[role=grid],[role=treegrid],[role=list],[role=listbox],[role=feed],[role=log],[role=tree]';
  const TITLES = 'caption,thead,[role=caption]', HEADS = 'h1,h2,h3,h4,h5,h6,legend,[role=heading]';
  const REAL = 'ul,ol,[role=list],[role=log],[role=feed],[role=listbox],[role=table],[role=grid]';
  const MARKED = 'tr,li,[role=row],[role=option],[role=listitem],[role=tab],[role=treeitem],[role=gridcell]';
  const walk = () => {
    // segs: what stands on the page in reading order. A string is page text, a number is an element, a list is a mark.
    // lists, titles, heads: places. groups: the entries of real lists and tables. blind: what no script can read.
    const lists = [], titles = [], heads = [], groups = [], blind = [];
    const box = b => b.width || b.height ? [b.left, b.top, b.right, b.bottom].map(Math.round) : null;
    const range = fn(D, 'createRange')(document);
    const maps = new Set(), segs = [], metas = [], frames = [], parts = [], blocks = [], started = performance.now(); let size = 0, cut = false, broken = 0;
    const text = (s, place, st, where) => {
      s = s.length > 200000 ? s.slice(0, 200000).replace(/\S+$/, '') : s;
      if ((size += s.length) > 300000) { cut = true; return; }
      const line = s.replace(/\s+/g, ' ');
      segs.push(st.pre ? ['p', s] : line);
      const last = parts[parts.length - 1];
      if (line === ' ') { if (last && last[2] === st.block && typeof last[1] === 'string') last[1] += ' '; return; }
      if (line) parts.push([place, line, st.block, where]);
    };
    const item = (n, kind, place, st) => {
      const info = describe(n, false); info.kind = kind; metas.push(info); size += 20 + info.label.length + (info.value || '').length;
      segs.push(metas.length - 1); parts.push([place + ':e', metas.length - 1, st.block, box(rect(n))]);
      return info;
    };
    const kids = (n, place, st) => {
      let list = childNodes(n), here = place + '.';
      if (tagOf(n) === 'slot') { const given = n.assignedNodes({flatten: true}); if (given.length) { given.forEach((c, i) => visit(c, nodeType(c) === 1 ? placeOf(c) : place + '.t' + i, st)); return; } }
      else if (shadow(n)) { list = childNodes(shadow(n)); here = place + '.s'; }
      let i = 0, t = 0;
      for (const c of list) nodeType(c) === 1 ? visit(c, here + i++, st) : nodeType(c) === 3 ? visit(c, place + ':t' + t++, st) : 0;
    };
    const visit = (n, place, st) => {
      if (cut) return;
      try { nodeType(n) === 3 ? words(n, place, st) : nodeType(n) === 1 && element(n, place, st); } catch { broken++; }
    };
    const words = (n, place, st) => {
      const p = parentNode(n), cs = p instanceof Element ? getComputedStyle(p) : null;
      if (st.quiet || (cs && (cs.visibility !== 'visible' || cs.fontSize === '0px'))) return;
      range.selectNodeContents(n); text(textContent(n), place, st, box(range.getBoundingClientRect()));
    };
    const element = (n, place, st) => {
      const tag = tagOf(n);
      if (SKIP.has(tag)) return;
      const cs = getComputedStyle(n);
      if (cs.display !== 'contents' && !rendered(n)) return;
      const size2 = () => { const b = rect(n); return [Math.round(b.width), Math.round(b.height)]; };
      if (BLIND.has(tag)) { const [w, h] = size2(); if (w > 2 && h > 2) { blind.push([tag, place, w, h]); segs.push(['x', tag]); } return; }
      if (performance.now() - started > 4000) { cut = true; return; }
      const kind = metas.length < 3000 ? kindOf(n) : '';
      if (tag === 'svg' && kind) { item(n, kind, place, st); return; }
      if (cs.opacity === '0' && !st.quiet) st = {...st, quiet: true};
      if (tag === 'br') { segs.push(['n']); return; }
      if (tag === 'hr') { segs.push(['n'], ['m', '----'], ['n']); return; }
      if (tag === 'iframe' || tag === 'frame') { frames.push({id: idOf(n), place, at: parts.length}); segs.push(['f', frames.length - 1]); return; }
      if (tag === 'img') {
        if (kind) item(n, kind, place, st);
        else if (flat(n.alt) && !st.quiet) { segs.push(['m', ' (image: ']); text(flat(n.alt), place + ':a', st, box(rect(n))); segs.push(['m', ') ']); }
        const name = (attr(n, 'usemap') || '').replace(/^.*#/, '').toLowerCase();  // areas are never drawn themselves, only the picture is
        const map = name && !st.quiet && rootAll(n, 'map').find(m => [attr(m, 'name'), attr(m, 'id')].some(k => k && k.toLowerCase() === name));
        if (map && !maps.has(map)) { maps.add(map); for (const a of allIn(map, 'area')) if (kindOf(a)) item(a, kindOf(a), placeOf(a), st); }
        return;
      }
      const cell = tag === 'td' || tag === 'th', block = BLOCK.has(tag) || (!cell && /^(block|flex|grid|list-item|table|table-row)$/.test(cs.display));
      if (cell) segs.push(['c']); else if (block) segs.push([st.cell ? 's' : 'n']);
      if (/^h[1-6]$/.test(tag) && !st.cell) segs.push(['m', '#'.repeat(+tag[1]) + ' ']);
      if (tag === 'li' && !st.cell) segs.push(['m', '- ']);
      if (tag === 'dialog' || ['dialog', 'alertdialog'].includes(attr(n, 'role'))) segs.push(['d']);
      if (matches(n, LISTS)) lists.push(place);
      else {  // boxes side by side that are built alike are a list, whatever the page calls them
        const alike = {}; let all = 0;
        for (const c of childNodes(shadow(n) || n)) if (nodeType(c) === 1) { all++; if (['div','article','section','a','li','figure'].includes(tagOf(c)) && flat(textContent(c).slice(0, 200))) alike[tagOf(c)] = (alike[tagOf(c)] || 0) + 1; }
        if (Object.values(alike).some(k => k >= 3 && k * 2 > all)) lists.push(place);
      }
      if (matches(n, TITLES)) titles.push(place);
      if (matches(n, HEADS)) heads.push(place);
      if (tag === 'table') for (const b of n.tBodies) groups.push([placeOf(b), 'table', [...b.rows].map(placeOf)]);
      else if (matches(n, REAL)) groups.push([place, 'list', [...childNodes(n)].filter(c => nodeType(c) === 1 && rendered(c)).map(placeOf)]);
      // How a row, an option or an entry is marked: people read "the selected one" from its colour.
      if (matches(n, MARKED)) parts.push([place + ':m', {mark: flat(attr(n, 'class')), colour: cs.backgroundColor,
        states: ['selected', 'current', 'checked', 'pressed', 'expanded'].filter(k => has(n, 'aria-' + k)).map(k => k + '=' + attr(n, 'aria-' + k)).join(' ')}, st.block, null]);
      let own = -1;
      if ((block || cell)) {
        let head = '';
        if (cell) { const row = up(n), table = closest(n, 'table'), first = table && table.rows[0]; if (first && first !== row && first.cells[n.cellIndex]) head = flat(textContent(first.cells[n.cellIndex])).slice(0, 80); }
        own = blocks.length; blocks.push([st.block, parts.length, parts.length, head, place]); st = {...st, block: own};
      }
      try {
        if (kind) {
          if (cs.visibility !== 'visible') return;
          const info = item(n, kind, place, st);
          if (['input','textarea','select'].includes(tag) || kind === 'editable text') return;
          const inner = shadow(n) || [...allIn(n, 'a[href],button,input,select,textarea,iframe')].some(e => rendered(e));
          if (!inner && (kind === 'clickable' || info.label.length <= 300)) return;
        }
        if (tag === 'label' && n.control && rendered(n.control) && !allIn(n, 'a[href],button,' + FIELDS).length) return;  // the field shows it
        if (cell) st = {...st, cell: !allIn(n, 'table').length};  // a cell that holds a table is there for the layout, so it keeps its lines
        else if (tag === 'pre') st = {...st, pre: true};
        if (tag === 'details' && !n.open) { const s = [...childNodes(n)].find(c => nodeType(c) === 1 && tagOf(c) === 'summary'); if (s) visit(s, placeOf(s), st); }
        else {
          const parts0 = parts.length, frames0 = frames.length, blind0 = blind.length;
          const first = drawn(n, '::before'), last = drawn(n, '::after');
          if (first) text(first, place + ':before', st, box(rect(n)));
          kids(n, place, st);
          if (last) text(last, place + ':after', st, box(rect(n)));
          if (tag.includes('-') && !shadow(n) && parts.length === parts0 && frames.length === frames0 && blind.length === blind0) {
            const [w, h] = size2(); if (w > 2 && h > 2) { blind.push([tag, place, w, h]); segs.push(['x', tag]); }
          }
        }
      } finally {
        if (own >= 0) blocks[own][2] = parts.length;
        if (block) segs.push([st.cell ? 's' : 'n']);
      }
    };
    const body = bodyOf(document);
    blocks.push([-1, 0, 0, '', 'b']);
    if (body) visit(body, 'b', {block: 0});
    blocks[0][2] = parts.length;
    return {token, segs, metas, parts, blocks, frames, lists, titles, heads, groups, blind, cut, broken};
  };

  // The near part. own: the element, its labels and its form. boxes: the nearest section and dialog, or else the closest
  // box around it that also holds something else. alone: nothing in those boxes stands beside the element, so the reader
  // of the answer adds the nearest text on each side. The whole page never counts as a box.
  const SECTION = 'section,article,form,fieldset,li,tr,header,footer,nav,aside,[role=region],[role=form],[role=row],[role=listitem],[role=banner],[role=contentinfo],[role=navigation],[role=complementary]';
  const DIALOG = 'dialog,[role=dialog],[role=alertdialog]', PAGE = 'body,main,[role=main]';
  const holds = (box, own) => {  // visible text or a field in the box. Other buttons and lone links say nothing about the element.
    for (const c of childNodes(shadow(box) || box)) {
      if (nodeType(c) === 3) { if (/\S/.test(textContent(c)) && getComputedStyle(box).visibility === 'visible') return true; continue; }
      if (nodeType(c) !== 1 || own.includes(c) || SKIP.has(tagOf(c)) || matches(c, 'button,a[href],[role=button],[role=link],input[type=button],input[type=submit],input[type=reset]') || (getComputedStyle(c).display !== 'contents' && !rendered(c))) continue;
      if (['input','select','textarea','canvas','iframe'].includes(tagOf(c)) || drawn(c, '::before') || drawn(c, '::after') || holds(c, own)) return true;
    }
    return false;
  };
  const wholePage = box => {
    for (let c = box; c; c = up(c)) { if (matches(c, PAGE)) return true; const p = up(c); if (!p || holds(p, [c])) return false; }
    return true;
  };
  const zone = n => {
    const labels = [...(tagOf(n) !== 'form' && n.labels ? n.labels : []), ...(attr(n, 'aria-labelledby') || '').split(/\s+/).filter(Boolean).map(i => rootById(n, i)).filter(Boolean)];
    const own = [n, ...labels], form = formOf(closest(n, 'button') || n), boxes = [];
    for (const wanted of [SECTION, DIALOG]) for (let p = up(n); p; p = up(p)) if (matches(p, wanted)) { boxes.push(p); break; }
    if (!boxes.length) { let p = up(n); while (p && !matches(p, PAGE) && !holds(p, own)) p = up(p); if (p && !wholePage(p)) boxes.push(p); }
    if (form && !boxes.includes(form)) boxes.push(form);
    return {own: own.map(placeOf), boxes: boxes.map(placeOf), alone: !boxes.some(b => holds(b, own))};
  };
  const pointed = (x, y) => {
    let n = fn(D, 'elementFromPoint')(document, x, y);
    while (n && shadow(n)) { const inner = fn(S, 'elementFromPoint')(shadow(n), x, y); if (!inner || inner === n) break; n = inner; }
    return n;
  };
  const ACTIVE = 'a[href],button,input,select,textarea,label,iframe';
  // Whether a click at this point goes to the element, and not to something above it or to another control inside it.
  const lands = (n, x, y) => {
    const hit = pointed(x, y);
    if (!hit || !within(hit, n)) return false;
    for (let p = hit; p && p !== n; p = up(p)) if (matches(p, ACTIVE)) return false;
    return true;
  };
  const point = n => {
    let any = null;
    for (const r of rects(n)) {
      const l = Math.max(0, r.left), t = Math.max(0, r.top), w = Math.min(innerWidth, r.right) - l, h = Math.min(innerHeight, r.bottom) - t;
      if (w < 1 || h < 1) continue;
      for (const [fx, fy] of [[.5, .5], [.25, .5], [.75, .5], [.5, .25], [.5, .75], [.08, .5], [.92, .5]]) {
        const x = l + w * fx, y = t + h * fy; any = any || [x, y];
        if (lands(n, x, y)) { const b = rect(n); return {x, y, left: b.left, top: b.top}; }
      }
    }
    if (!any) return {hidden: true};
    const over = pointed(any[0], any[1]);
    return {over: over ? kindOf(over) || tagOf(over) : 'nothing', text: over && over !== bodyOf(document) ? flat(seenText(over)) : ''};
  };
  const focused = () => { let n = get(D, 'activeElement')(document); while (n && shadow(n) && get(S, 'activeElement')(shadow(n))) n = get(S, 'activeElement')(shadow(n)); return n === bodyOf(document) ? null : n; };
  // The check and the change happen in one step, so the page cannot move the focus in between.
  const insert = (n, value, end) => {
    if (focused() !== n) return {moved: true};
    if (tagOf(n) === 'input' || tagOf(n) === 'textarea') n.select();
    else { const s = getSelection(); s.selectAllChildren(n); if (end) s.collapseToEnd(); }
    if (focused() !== n) return {moved: true};
    return {done: value === '' ? command(document, 'delete') : command(document, 'insertText', false, value)};
  };
  const answer = (root, r) => {
    const n = r.id ? (r.token === token ? byId(r.id) : null) : root instanceof Element ? root : null;
    if (r.op === 'read') return walk();
    if (r.op === 'focus') { const f = focused(); return {token, id: f ? idOf(f) : 0, frame: !!f && ['iframe', 'frame'].includes(tagOf(f))}; }
    if (!n || !connected(n)) return {gone: true};
    if (r.op === 'describe') return describe(n, true);
    if (r.op === 'zone') return zone(n);
    if (r.op === 'show') { fn(E, 'scrollIntoViewIfNeeded')(n, true); return {}; }
    if (r.op === 'point') return point(n);
    // Without a doctype a bare :hover matches only links, so it stands inside :is().
    if (r.op === 'lands') return {ok: lands(n, r.x, r.y), hover: matches(n, ':is(:hover)')};
    if (r.op === 'box') { const b = rect(n); return {left: b.left, top: b.top}; }
    if (r.op === 'insert') return insert(n, r.value, r.end);
    if (r.op === 'save') { const a = closest(n, 'a[href]'); try { if (a && new URL(address(attr(a, 'href'), a)).origin === location.origin && !has(a, 'download')) a.setAttribute('download', ''); } catch {} return {}; }
    return {};
  };
  const request = body => JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(body), c => c.charCodeAt(0))));
  const queryAll = (root, body) => {
    const r = request(body); positions = new WeakMap();
    if (r.op === 'nodes') return r.token === token ? r.ids.map(byId).filter(n => n && connected(n)) : [];
    const holder = create(document, 'div');
    let found; try { found = answer(root, r); } catch (e) { found = {error: String(e)}; }
    holder.textContent = JSON.stringify(found);
    return [holder];
  };
  return {queryAll, query: (root, body) => queryAll(root, body)[0] ?? null};
})()"""
QUIET_JS = """([quiet, limit]) => new Promise(done => {
  let timer; const end = v => { watch.disconnect(); clearTimeout(timer); clearTimeout(stop); done(v); };
  const watch = new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(() => end(true), quiet); });
  const stop = setTimeout(() => end(false), limit); timer = setTimeout(() => end(true), quiet);
  watch.observe(document, {subtree: true, childList: true, characterData: true, attributes: true});
})"""
# Without a doctype the root element says how tall it is itself, and the body how tall the page is.
PAGE_HEIGHT_JS = "Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)"
SCROLL_JS = """([direction, pages]) => {
  const root = document.scrollingElement || document.documentElement;
  let box = root;
  if (root.scrollHeight <= innerHeight + 4) {
    let best = 0;
    for (const el of document.querySelectorAll('*')) {
      const o = getComputedStyle(el).overflowY, size = el.clientHeight * el.clientWidth;
      if ((o === 'auto' || o === 'scroll') && el.scrollHeight > el.clientHeight + 4 && size > best) { best = size; box = el; }
    }
  }
  const step = Math.max(100, (box === root ? innerHeight : box.clientHeight) * 0.9) * pages;
  const top = {down: box.scrollTop + step, up: box.scrollTop - step, top: 0, bottom: box.scrollHeight}[direction];
  box.scrollTo({top, behavior: 'instant'});
  const room = box.scrollHeight - box.clientHeight;
  return [Math.round(box.scrollTop), Math.max(0, Math.round(room))];
}"""
