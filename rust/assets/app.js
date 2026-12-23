
/* ------------------------------------------------------------------ */
/* state                                                               */
/* ------------------------------------------------------------------ */
const S = {
  path:null, name:null, source:'', cleanHtml:'', review:null,
  zoom:17, theme:'light', dirty:false, selected:null,
  filter:'open', pending:null, editing:null,
  find:{q:'', hits:[], i:-1},
  blocks:[], blockMap:{}, svgCache:{}, mermaidReady:false, mermaidError:null,
  headings:[], outlineItems:[], activeSection:-1,
  ready:false
};

/* CSS.escape is present in WebView2, but guard anyway - a crafted data-key from a
   shared .review.json must never build a broken selector. */
function cssEsc(v){
  v = String(v == null ? '' : v);
  return (window.CSS && CSS.escape) ? CSS.escape(v) : v.replace(/["\\\]]/g, '\\$&');
}
function blockEl(key){
  return key ? docRoot().querySelector('[data-key="' + cssEsc(key) + '"]') : null;
}
function blockHost(el){
  return el && el.classList.contains('mermaid-block') ? el : (el ? el.parentNode : null);
}

const LABELS = ['question','bug','clarity','reword','fact-check','missing','nit','blocker'];

/* Shapes only, no <text>: this icon sits inside #doc and must add no characters. */
const MAGNIFIER =
  '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false"'
+ ' style="vertical-align:-1px">'
+ '<circle cx="6.8" cy="6.8" r="4.4" fill="none" stroke="currentColor" stroke-width="1.7"/>'
+ '<line x1="10.2" y1="10.2" x2="14.4" y2="14.4" stroke="currentColor" stroke-width="2"'
+ ' stroke-linecap="round"/></svg>';
const KIND_NAME = {comment:'Comment', replace:'Suggested replacement',
  delete:'Requested deletion', praise:'Looks good', question:'Question'};

const $  = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));
const esc = s => (s==null?'':String(s)).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const uid = () => 'a' + Math.random().toString(36).slice(2,10);
const nowIso = () => new Date().toISOString().replace(/\.\d+Z$/,'Z');

function api(){ return (window.pywebview && window.pywebview.api) || null; }

/* Debounced per key. Ctrl+scroll fires a wheel event per notch, and without this
   every notch crossed the Python bridge and rewrote settings.json. */
const _settingTimers = {};
function saveSetting(key, value){
  if(!api()) return;
  clearTimeout(_settingTimers[key]);
  _settingTimers[key] = setTimeout(() => {
    try { api().set_setting(key, value); } catch(e){}
  }, 500);
}

function toast(msg, ms){
  const t = $('#toast'); t.textContent = msg; t.classList.add('on');
  clearTimeout(t._t); t._t = setTimeout(()=>t.classList.remove('on'), ms||1800);
}

/* ------------------------------------------------------------------ */
/* text offset anchoring                                               */
/* ------------------------------------------------------------------ */
function docRoot(){ return $('#doc'); }

function textNodes(root){
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const out = []; let n;
  while((n = w.nextNode())) out.push(n);
  return out;
}

function pointOffset(root, container, offset){
  const r = document.createRange();
  r.selectNodeContents(root);
  try { r.setEnd(container, offset); } catch(e){ return -1; }
  return r.toString().length;
}

function offsetsOfSelection(){
  const sel = window.getSelection();
  if(!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
  const range = sel.getRangeAt(0);
  const root = docRoot();
  if(!root || !root.contains(range.commonAncestorContainer)) return null;
  const start = pointOffset(root, range.startContainer, range.startOffset);
  const end   = pointOffset(root, range.endContainer, range.endOffset);
  if(start < 0 || end <= start) return null;
  return {start, end, quote: range.toString(), rect: range.getBoundingClientRect()};
}

function rangeFromOffsets(root, start, end){
  const nodes = textNodes(root);
  let acc = 0, r = document.createRange(), started = false;
  for(const n of nodes){
    const len = n.nodeValue.length;
    if(!started && start <= acc + len){ r.setStart(n, Math.max(0, start - acc)); started = true; }
    if(started && end <= acc + len){ r.setEnd(n, Math.max(0, end - acc)); return r; }
    acc += len;
  }
  return null;
}

/* ------------------------------------------------------------------ */
/* rendering                                                           */
/* ------------------------------------------------------------------ */
function visibleAnnotations(){
  const anns = (S.review && S.review.annotations) || [];
  if(S.filter === 'open')     return anns.filter(a => a.status !== 'resolved');
  if(S.filter === 'resolved') return anns.filter(a => a.status === 'resolved');
  return anns;
}

function orderedAnnotations(){
  /* _num is assigned from real DOM order in renderDoc and mixes text-anchored and
     block-anchored annotations correctly. Fall back to offsets before the first render. */
  return ((S.review && S.review.annotations) || []).slice().sort((a,b) => {
    const an = a._num || 0, bn = b._num || 0;
    if(an && bn) return an - bn;
    if(an !== bn) return bn ? 1 : -1;
    return (a.start||0) - (b.start||0);
  });
}
function isBlockAnn(a){ return a && a.anchor === 'block'; }

/* Elements whose only legal children are other structural elements. A <mark>
   inserted here is invalid content and breaks the layout of the table or list. */
const STRUCTURAL = /^(TABLE|THEAD|TBODY|TFOOT|TR|UL|OL|DL|SELECT|OPTGROUP|PICTURE)$/;

/* A markdown file can carry raw HTML, and this page can call the app's API.
   Strip everything that can run or navigate before the document reaches the page.
   A <template> is inert: nothing inside it loads or executes while it is cleaned. */
function safeFragment(html){
  const t = document.createElement('template');
  t.innerHTML = html;
  t.content.querySelectorAll('script,iframe,frame,object,embed,applet,base,meta,link,animate,set,template,noscript')
    .forEach(el => el.remove());
  t.content.querySelectorAll('*').forEach(el => {
    Array.from(el.attributes).forEach(at => {
      const n = at.name.toLowerCase();
      const v = at.value.replace(/[\u0000-\u0020]+/g, '').toLowerCase();
      if(n.startsWith('on') || n === 'srcdoc' || n === 'action' || n === 'formaction'
         || ((n === 'href' || n === 'xlink:href' || n === 'src') && /^(javascript|vbscript):/.test(v)))
        el.removeAttributeNode(at);
    });
  });
  return t.content;
}

function renderDoc(){
  const root = docRoot();
  /* innerHTML reset destroys every find mark; drop the stale hit list with them. */
  S.find = {q: S.find.q, hits: [], i: -1};
  root.replaceChildren(safeFragment(S.cleanHtml));
  if(S.find.q) setTimeout(() => { if(S.find.q) runFind(S.find.q); }, 0);
  const full = root.textContent;
  const list = orderedAnnotations();

  /* pass 1: re-anchor + wrap (adds no text, so offsets stay valid) */
  list.forEach(a => {
    a._orphan = false;
    if(isBlockAnn(a)){
      a._orphan = !blockEl(a.blockKey);   /* the diagram or image is gone */
      return;
    }
    const q = a.quote || '';
    if(q && full.slice(a.start, a.end) !== q){
      const i = full.indexOf(q);
      if(i >= 0){ a.start = i; a.end = i + q.length; a._moved = true; }
      else { a._orphan = true; return; }
    }
    const r = rangeFromOffsets(root, a.start, a.end);
    if(!r){ a._orphan = true; return; }
    wrapRange(root, a.start, a.end, a);
  });

  decorateBlocks();   /* wrappers, tool buttons, cached diagrams: elements only, no text */

  /* pass 2: number in true document order, mixing text and block anchors */
  const anchored = [];
  list.forEach(a => {
    if(a._orphan) return;
    const el = isBlockAnn(a) ? blockEl(a.blockKey)
                             : document.querySelector('#doc mark.anno[data-id="' + cssEsc(a.id) + '"]');
    if(el) anchored.push({a: a, el: el});
    else a._orphan = true;
  });
  anchored.sort((x, y) =>
    (x.el.compareDocumentPosition(y.el) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);

  anchored.forEach((pair, i) => {
    const a = pair.a, n = i + 1;
    a._num = n;
    if(isBlockAnn(a)){
      const el = pair.el, host = blockHost(el);
      el.classList.add('blk-anno', 'k-' + (a.kind || 'comment'));
      if(a.status === 'resolved') el.classList.add('blk-resolved');
      if(host){
        const badge = document.createElement('span');
        badge.className = 'blk-badge' + (a.status === 'resolved' ? ' resolved' : '');
        badge.dataset.id = a.id;
        /* data-n + ::after, never textContent: the badge sits inside #doc, so a
           real digit here would shift every annotation offset after it. */
        badge.dataset.n = String(n);
        badge.title = (a.blockLabel || '') + ': ' + (a.body || '').slice(0, 80);
        host.appendChild(badge);
      }
    } else {
      const marks = $$('#doc mark.anno[data-id="' + cssEsc(a.id) + '"]');
      if(!marks.length) return;
      const sup = document.createElement('sup');
      sup.className = 'anno-num' + (a.status === 'resolved' ? ' resolved' : '');
      sup.dataset.id = a.id;
      sup.dataset.n = String(n);   /* rendered via ::after, stays out of textContent */
      marks[marks.length - 1].after(sup);
    }
  });

  applyVisibility();
  buildOutline();
  if(S.selected) highlightActive(S.selected);
  renderMermaid();   /* async; only uncached diagrams cost anything */
}

/* ------------------------------------------------------------------ */
/* diagrams and images                                                 */
/* ------------------------------------------------------------------ */
function decorateBlocks(){
  const root = docRoot();

  /* A wide table gets its own scroll box so it cannot drag a horizontal
     scrollbar across the entire document. Adds an element, never a character. */
  $$('#doc table').forEach(t => {
    if(t.parentNode && t.parentNode.classList.contains('table-wrap')) return;
    const w = document.createElement('div');
    w.className = 'table-wrap';
    t.parentNode.insertBefore(w, t);
    w.appendChild(t);
  });

  /* Images get a positioned wrapper so a badge and the hover tools have somewhere
     to sit. The wrapper adds elements, never text. */
  $$('#doc img[data-key], #doc .img-missing[data-key]').forEach(img => {
    if(img.parentNode && img.parentNode.classList.contains('img-wrap')) return;
    const w = document.createElement('span');
    w.className = 'img-wrap';
    img.parentNode.insertBefore(w, img);
    w.appendChild(img);
  });

  $$('#doc .mermaid-block[data-key]').forEach(el => {
    const cached = S.svgCache[el.dataset.key];
    if(cached){ paintDiagram(el, cached); }
  });

  $$('#doc .mermaid-block[data-key], #doc .img-wrap').forEach(host => {
    if(host.querySelector(':scope > .blocktools')) return;
    const el = host.classList.contains('mermaid-block')
             ? host : host.querySelector('[data-key]');
    if(!el) return;
    const key = el.dataset.key;
    const tools = document.createElement('span');
    tools.className = 'blocktools';
    const isDiagram = host.classList.contains('mermaid-block');
    const canEnlarge = isDiagram || el.tagName === 'IMG';
    /* Labels via data-lbl + ::after, never as text nodes. These buttons live inside
       #doc, so a text label would land in the character stream the anchors measure.
       The magnifier is an inline SVG for the same reason: shapes, no text. */
    tools.innerHTML =
        (canEnlarge ? '<button data-act="zoom" title="Enlarge">' + MAGNIFIER + '</button>' : '')
      + '<button data-act="comment" data-lbl="Comment" title="Comment on this"></button>'
      + (isDiagram ? '<button data-act="source" data-lbl="Source" title="View the diagram source"></button>' : '');
    host.appendChild(tools);
    tools.querySelectorAll('button').forEach(btn => {
      btn.onclick = ev => {
        ev.stopPropagation(); ev.preventDefault();
        const act = btn.dataset.act;
        if(act === 'comment') startBlockAnnotation(key, 'comment');
        else if(act === 'zoom') openLightbox(key);
        else openSource(key);
      };
    });
    if(canEnlarge){
      host.addEventListener('dblclick', ev => {
        if(ev.target.closest('.blocktools, .blk-badge')) return;
        ev.preventDefault();
        openLightbox(key);
      });
    }
  });
}

function paintDiagram(el, svg){
  try{
    const sh = el.shadowRoot || el.attachShadow({mode: 'open'});
    /* The <slot> is required: once a host has a shadow root its light-DOM children
       stop rendering unless something slots them, and the badge and hover tools are
       light-DOM children. Shadow text still stays out of host.textContent. */
    sh.innerHTML = '<style>:host{display:block}'
      + 'svg{max-width:100%;height:auto;display:block;margin:0 auto}</style>'
      + svg + '<slot></slot>';
    el.dataset.state = 'ok';
    return true;
  }catch(e){
    el.dataset.state = 'error';
    return false;
  }
}

async function ensureMermaid(){
  if(S.mermaidReady) return true;
  if(!api()) return false;
  let res;
  try { res = await api().get_mermaid_js(); }
  catch(e){ S.mermaidError = String(e); return false; }
  if(!res || !res.ok){
    S.mermaidError = (res && res.error) || 'unknown';
    S.mermaidLookedIn = (res && res.looked_in) || [];
    return false;
  }
  try{
    const s = document.createElement('script');
    s.textContent = res.js;          /* the page has no base URL, so src= cannot work */
    document.head.appendChild(s);
  }catch(e){ S.mermaidError = 'inject failed: ' + e; return false; }
  if(!window.mermaid){ S.mermaidError = 'library loaded but window.mermaid is undefined'; return false; }
  try{
    window.mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      theme: S.theme === 'dark' ? 'dark' : 'default',
      flowchart: {useMaxWidth: true},
      sequence: {useMaxWidth: true},
      gantt: {useMaxWidth: true}
    });
  }catch(e){ S.mermaidError = 'initialize failed: ' + e; return false; }
  S.mermaidReady = true;
  return true;
}

/* Mermaid renders through a detached element and, when a diagram fails to parse,
   leaves its "Syntax error in text" graphic behind in <body>. That makes the body
   taller than the window and scrolls the whole app out of view - the toolbar
   vanishes and a giant error banner appears below the status bar. Everything
   below exists to make sure nothing mermaid creates survives outside the sandbox. */
function mermaidSandbox(){
  let sb = document.getElementById('mmdsandbox');
  if(!sb){
    sb = document.createElement('div');
    sb.id = 'mmdsandbox';
    document.body.appendChild(sb);
  }
  return sb;
}

const BODY_ALLOW = new Set(['app','ctx','pop','toast','srcpanel','lightbox','mmdsandbox']);

function sweepStrays(known){
  Array.from(document.body.children).forEach(el => {
    if(known && known.has(el)) return;
    if(el.tagName === 'SCRIPT' || el.tagName === 'STYLE') return;
    if(BODY_ALLOW.has((el.id || '').toLowerCase())) return;
    try { el.remove(); } catch(e){}
  });
  mermaidSandbox().innerHTML = '';
}

let mermaidRunId = 0;
async function renderMermaid(){
  const pending = $$('#doc .mermaid-block').filter(el => el.dataset.state !== 'ok');
  if(!pending.length) return;
  const run = ++mermaidRunId;

  pending.forEach(el => { if(el.dataset.state === 'pending') el.dataset.state = 'loading'; });
  const ok = await ensureMermaid();
  if(run !== mermaidRunId) return;         /* a newer render superseded this one */
  if(!ok){
    pending.forEach(el => el.dataset.state = 'unavailable');
    if(!S.mermaidWarned){
      S.mermaidWarned = true;
      toast('Mermaid could not load: ' + (S.mermaidError || 'unknown') +
            '. Diagrams show as source.', 9000);
    }
    return;
  }

  const sandbox = mermaidSandbox();
  for(const el of pending){
    if(run !== mermaidRunId) return;
    const key = el.dataset.key;
    const blk = S.blockMap[key];
    const src = blk && blk.source;
    if(!src){ el.dataset.state = 'error'; continue; }

    const known = new Set(Array.from(document.body.children));
    try{
      /* parse() with suppressErrors returns false instead of drawing the error
         graphic, so a bad diagram never reaches the renderer at all. */
      let valid = true;
      try { valid = await window.mermaid.parse(src, {suppressErrors: true}); }
      catch(pe){ valid = false; el._mmdError = String(pe); }

      if(valid === false){
        el.dataset.state = 'error';
        if(!el._mmdError){
          try { await window.mermaid.parse(src); }
          catch(pe){ el._mmdError = String(pe); }
        }
        continue;
      }

      const id = 'mmd' + Math.random().toString(36).slice(2, 10);
      const out = await window.mermaid.render(id, src, sandbox);
      if(run !== mermaidRunId){ sweepStrays(known); return; }
      S.svgCache[key] = out.svg;
      paintDiagram(el, out.svg);
    }catch(e){
      el.dataset.state = 'error';
      el._mmdError = String(e);
    }finally{
      sweepStrays(known);   /* whatever mermaid left in <body>, it goes */
    }
  }
}

/* ------------------------------------------------------------------ */
/* lightbox                                                            */
/* ------------------------------------------------------------------ */
const LB = {key:null, type:null, scale:1, x:0, y:0, w:0, h:0, drag:null};

function lbApply(){
  $('#lbinner').style.transform =
    'translate(' + LB.x + 'px,' + LB.y + 'px) scale(' + LB.scale + ')';
  $('#lbval').textContent = Math.round(LB.scale * 100) + '%';
}

function lbFit(){
  const stage = $('#lbstage');
  const sw = stage.clientWidth - 48, sh = stage.clientHeight - 48;
  if(!LB.w || !LB.h){ LB.scale = 1; LB.x = 24; LB.y = 24; lbApply(); return; }
  LB.scale = Math.min(sw / LB.w, sh / LB.h);
  if(!isFinite(LB.scale) || LB.scale <= 0) LB.scale = 1;
  lbCentre();
}

function lbCentre(){
  const stage = $('#lbstage');
  LB.x = Math.max(0, (stage.clientWidth  - LB.w * LB.scale) / 2);
  LB.y = Math.max(0, (stage.clientHeight - LB.h * LB.scale) / 2);
  lbApply();
}

function lbZoomAt(factor, cx, cy){
  const next = Math.max(0.05, Math.min(20, LB.scale * factor));
  const ratio = next / LB.scale;
  /* keep the point under the cursor fixed */
  LB.x = cx - (cx - LB.x) * ratio;
  LB.y = cy - (cy - LB.y) * ratio;
  LB.scale = next;
  lbApply();
}

function openLightbox(key){
  const blk = S.blockMap[key];
  const el = blockEl(key);
  if(!el){ toast('That block is no longer in the document'); return; }
  const inner = $('#lbinner');
  LB.key = key;
  LB.type = blk ? blk.type : (el.tagName === 'IMG' ? 'image' : 'mermaid');

  if(LB.type === 'mermaid'){
    const svg = S.svgCache[key];
    if(!svg){
      toast('That diagram has not been drawn, showing its source instead');
      openSource(key);
      return;
    }
    inner.innerHTML = '<div class="lbwhite">' + svg + '</div>';
    $('#lbsrc').style.display = '';
  } else {
    if(el.tagName !== 'IMG'){ toast('That image could not be loaded'); return; }
    inner.innerHTML = '<img alt="">';
    inner.querySelector('img').src = el.getAttribute('src');
    $('#lbsrc').style.display = 'none';
  }
  $('#lbtitle').textContent = (blk && blk.label) || key;
  $('#lightbox').classList.add('on');

  /* Size is only knowable once it has laid out, and an <img> may still be decoding. */
  const measure = () => {
    const node = inner.firstElementChild;
    if(!node) return;
    const svg = inner.querySelector('svg');
    if(svg){
      const vb = svg.viewBox && svg.viewBox.baseVal;
      if(vb && vb.width){ svg.setAttribute('width', vb.width); svg.setAttribute('height', vb.height); }
    }
    LB.w = node.offsetWidth || node.getBoundingClientRect().width || 1;
    LB.h = node.offsetHeight || node.getBoundingClientRect().height || 1;
    lbFit();
  };
  const img = inner.querySelector('img');
  if(img && !img.complete){ img.onload = measure; img.onerror = measure; setTimeout(measure, 1200); }
  requestAnimationFrame(measure);
}

function closeLightbox(){
  $('#lightbox').classList.remove('on');
  $('#lbinner').innerHTML = '';
  LB.key = null;
}

function openSource(key){
  const blk = S.blockMap[key];
  if(!blk){ toast('No source recorded for that block'); return; }
  const el = blockEl(key);
  const err = el && el._mmdError;
  $('#srctitle').textContent = (blk.label || key) + (blk.line ? '  (line ' + blk.line + ')' : '');
  $('#srcbody').textContent = (err ? '/* ' + err + ' */\n\n' : '') + (blk.source || '');
  $('#srcpanel').classList.add('on');
  $('#srcpanel').dataset.key = key;
}

function startBlockAnnotation(key, kind){
  const el = blockEl(key);
  if(!el){ toast('That block is no longer in the document'); return; }
  const label = el.dataset.blocklabel || (S.blockMap[key] && S.blockMap[key].label) || key;
  openPop({
    mode: 'newblock', kind: kind || 'comment',
    title: (KIND_NAME[kind || 'comment'] || 'Comment') + ' on ' + label,
    quote: '', blockKey: key, blockLabel: label, labels: [],
    rect: el.getBoundingClientRect()
  });
}

function wrapRange(root, start, end, a){
  const nodes = textNodes(root);
  let acc = 0; const pieces = [];
  for(const n of nodes){
    const len = n.nodeValue.length;
    const lo = Math.max(start, acc), hi = Math.min(end, acc + len);
    if(hi > lo) pieces.push([n, lo - acc, hi - acc]);
    acc += len;
    if(acc >= end) break;
  }
  for(const [node0, s, e] of pieces){
    /* Never wrap whitespace between block elements. Markdown output has newline
       text nodes sitting directly inside <tr>, <tbody>, <ul> and so on, and a
       <mark> in those positions is invalid content that visibly wrecks the table
       or list it lands in. The whitespace is invisible anyway, so skipping it
       costs nothing and the highlight still covers every visible character. */
    if(!/\S/.test(node0.nodeValue.slice(s, e))) continue;
    if(STRUCTURAL.test(node0.parentNode && node0.parentNode.tagName)) continue;

    let node = node0;
    if(e < node.nodeValue.length) node.splitText(e);
    if(s > 0) node = node.splitText(s);
    if(!node.parentNode) continue;
    const m = document.createElement('mark');
    m.className = 'anno k-' + (a.kind || 'comment') + (a.status === 'resolved' ? ' resolved' : '');
    m.dataset.id = a.id;
    node.parentNode.insertBefore(m, node);
    m.appendChild(node);
  }
}

function applyVisibility(){
  /* A filtered-out annotation loses its highlight, never its text. The <mark>
     wraps real document content: hiding the element would delete the passage. */
  const vis = new Set(visibleAnnotations().map(a => a.id));
  $$('#doc mark.anno').forEach(el => el.classList.toggle('filtered', !vis.has(el.dataset.id)));
  $$('#doc sup.anno-num').forEach(el => el.classList.toggle('filtered', !vis.has(el.dataset.id)));
  $$('#doc .blk-badge').forEach(el => el.classList.toggle('filtered', !vis.has(el.dataset.id)));
}

function buildOutline(){
  const box = $('#outlinelist');
  const hs = $$('#doc h1, #doc h2, #doc h3, #doc h4, #doc h5, #doc h6');
  S.headings = hs;
  S.outlineItems = [];
  /* The buttons are rebuilt from scratch here, so the remembered index refers to
     elements that no longer exist. Forget it, or the marker is never re-applied
     after an annotation triggers a re-render. */
  S.activeSection = -1;
  if(!hs.length){ box.innerHTML = '<div class="empty">No headings</div>'; return; }
  box.innerHTML = '';
  hs.forEach((h, i) => {
    if(!h.id) h.id = 'hx-' + i;
    const b = document.createElement('button');
    b.className = 'o-item o-' + h.tagName.toLowerCase();
    b.textContent = h.textContent;
    b.onclick = () => {
      h.scrollIntoView({behavior:'smooth', block:'start'});
      /* Pin it. Near the end of a document the remaining content is shorter than
         the window, so the clicked heading physically cannot reach the top and
         the spy would otherwise mark an earlier section than the one clicked.
         The pin is released the moment the reader scrolls for themselves. */
      S.spyLock = i;
      setActiveSection(i, true);
    };
    box.appendChild(b);
    S.outlineItems.push(b);
  });
  updateOutlineSpy();
}

/* ------------------------------------------------------------------ */
/* outline follows the reader                                          */
/* ------------------------------------------------------------------ */
function setActiveSection(i, scrollOutline){
  if(S.activeSection === i && !scrollOutline) return;
  S.activeSection = i;
  (S.outlineItems || []).forEach((b, n) => b.classList.toggle('current', n === i));
  const el = (S.outlineItems || [])[i];
  if(!el) return;
  /* Keep the marker visible without yanking the panel around on every scroll. */
  const panel = $('#outline');
  const er = el.getBoundingClientRect(), pr = panel.getBoundingClientRect();
  if(er.top < pr.top + 8) panel.scrollTop -= (pr.top + 8 - er.top);
  else if(er.bottom > pr.bottom - 8) panel.scrollTop += (er.bottom - (pr.bottom - 8));
}

function releaseSpyLock(){ S.spyLock = null; }

function updateOutlineSpy(){
  const hs = S.headings || [];
  if(!hs.length || !(S.outlineItems || []).length) return;
  if(S.spyLock != null && hs[S.spyLock]){ setActiveSection(S.spyLock, false); return; }
  const wrap = $('#docwrap');
  /* A heading becomes "current" once it reaches the top of the reading pane.
     The margin is deliberately small: a large one makes several short sections
     qualify at once, and clicking an outline entry would then light up a later
     section than the one you asked for. */
  const line = wrap.getBoundingClientRect().top + 16;
  /* One rule, no special cases: the current section is the last heading you have
     scrolled past. A "snap to the last heading at the bottom of the document"
     clamp was tried and removed - it fired whenever the tail of a document was
     shorter than the window, which made clicking an outline entry light up a
     different section than the one that was clicked. */
  let active = 0;
  for(let i = 0; i < hs.length; i++){
    if(hs[i].getBoundingClientRect().top <= line) active = i;
    else break;
  }
  setActiveSection(active, false);
}

let spyTicking = false;
function scheduleOutlineSpy(){
  if(spyTicking) return;
  spyTicking = true;
  requestAnimationFrame(() => { spyTicking = false; updateOutlineSpy(); });
}

/* ------------------------------------------------------------------ */
/* sidebar                                                             */
/* ------------------------------------------------------------------ */
function renderSidebar(){
  const box = $('#annlist');
  const all = orderedAnnotations();
  const list = S.filter === 'all' ? all
    : S.filter === 'open' ? all.filter(a => a.status !== 'resolved')
    : all.filter(a => a.status === 'resolved');

  const open = all.filter(a => a.status !== 'resolved').length;
  $('#count').textContent = all.length + ' annotation' + (all.length===1?'':'s')
    + ' · ' + open + ' open';

  if(!list.length){
    box.innerHTML = '<div class="empty">Select text in the document, then right-click '
      + '(or press Ctrl+M) to add a comment.</div>';
  } else {
    box.innerHTML = list.map(cardHtml).join('');
  }
  renderGlobals();
  wireCards();
}

function cardHtml(a){
  const n = a._num || '·';
  const cls = ['card'];
  if(a.id === S.selected) cls.push('active');
  if(a.status === 'resolved') cls.push('resolved');
  if(a._orphan) cls.push('orphan');
  let body = '';
  if(a.body) body = '<p class="card-body">' + esc(a.body) + '</p>';
  let repl = '';
  if(a.kind === 'replace') repl = '<div class="card-repl">' + esc(a.replacement || '') + '</div>';
  let labs = '';
  if(a.labels && a.labels.length)
    labs = '<div class="card-labels">' + a.labels.map(l => '<span class="lab">'+esc(l)+'</span>').join('') + '</div>';
  let reps = '';
  if(a.replies && a.replies.length)
    reps = '<div class="replies">' + a.replies.map(r =>
      '<div class="reply">' + esc(r.body)
      + '<button class="mini danger rmrep" data-a="'+esc(a.id)+'" data-r="'+esc(r.id)+'">delete</button></div>'
    ).join('') + '</div>';

  /* ids and kind are escaped too: a .review.json travels next to the document and
     may arrive from someone else, so nothing from it goes into markup unescaped. */
  return '<div class="'+cls.join(' ')+'" data-id="'+esc(a.id)+'">'
    + '<div class="card-top">'
      + '<span class="badge'+(a.status==='resolved'?' resolved':'')+'">'+esc(n)+'</span>'
      + '<span class="kind k-'+esc(a.kind)+'">'+esc(KIND_NAME[a.kind]||'Comment')+'</span>'
      + (a._orphan ? '<span class="lab" title="The quoted text is no longer in the document">detached</span>' : '')
    + '</div>'
    + (isBlockAnn(a)
        ? '<div class="card-quote">on ' + esc(a.blockLabel || a.blockKey || 'a block') + '</div>'
        : '<div class="card-quote">'+esc((a.quote||'').slice(0,240))+'</div>')
    + body + repl + labs + reps
    + '<div class="card-acts">'
      + '<button class="mini act-jump">Jump</button>'
      + '<button class="mini act-reply">Reply</button>'
      + '<button class="mini act-edit">Edit</button>'
      + '<button class="mini act-resolve">'+(a.status==='resolved'?'Reopen':'Resolve')+'</button>'
      + '<button class="mini danger act-del">Delete</button>'
    + '</div>'
    + '<div class="meta">'+esc((a.created||'').replace('T',' ').replace('+00:00','Z'))+'</div>'
  + '</div>';
}

function wireCards(){
  $$('#annlist .card').forEach(card => {
    const id = card.dataset.id;
    card.addEventListener('click', e => {
      if(e.target.closest('button')) return;
      select(id);
    });
    const q = s => card.querySelector(s);
    if(q('.act-jump'))    q('.act-jump').onclick    = () => { select(id); jumpTo(id); };
    if(q('.act-reply'))   q('.act-reply').onclick   = () => addReply(id);
    if(q('.act-edit'))    q('.act-edit').onclick    = () => editAnnotation(id);
    if(q('.act-resolve')) q('.act-resolve').onclick = () => toggleResolve(id);
    if(q('.act-del'))     q('.act-del').onclick     = () => deleteAnnotation(id);
  });
  $$('#annlist .rmrep').forEach(b => {
    b.onclick = () => {
      const a = findAnn(b.dataset.a);
      if(!a) return;
      a.replies = (a.replies||[]).filter(r => r.id !== b.dataset.r);
      changed();
    };
  });
}

function renderGlobals(){
  const box = $('#globallist');
  const gcs = (S.review && S.review.globalComments) || [];
  if(!gcs.length){ box.innerHTML = '<div class="empty" style="padding:8px">None yet</div>'; return; }
  box.innerHTML = gcs.map(g =>
    '<div class="gc"><span>'+esc(g.body)+'</span>'
    + '<button class="mini danger gcdel" data-id="'+esc(g.id)+'">x</button></div>'
  ).join('');
  $$('#globallist .gcdel').forEach(b => b.onclick = () => {
    S.review.globalComments = S.review.globalComments.filter(g => g.id !== b.dataset.id);
    changed();
  });
}

/* ------------------------------------------------------------------ */
/* annotation operations                                               */
/* ------------------------------------------------------------------ */
function findAnn(id){ return ((S.review&&S.review.annotations)||[]).find(a => a.id === id); }

function select(id){
  S.selected = id;
  highlightActive(id);
  renderSidebar();
  const card = document.querySelector('#annlist .card[data-id="' + cssEsc(id) + '"]');
  if(card) card.scrollIntoView({block:'nearest'});
}

function highlightActive(id){
  $$('#doc mark.anno').forEach(m => m.classList.toggle('active', m.dataset.id === id));
  const a = findAnn(id);
  $$('#doc [data-key].blk-active').forEach(el => el.classList.remove('blk-active'));
  if(isBlockAnn(a)){
    const el = blockEl(a.blockKey);
    if(el) el.classList.add('blk-active');
  }
}

function jumpTo(id){
  const a = findAnn(id);
  const target = isBlockAnn(a)
    ? blockEl(a.blockKey)
    : document.querySelector('#doc mark.anno[data-id="' + cssEsc(id) + '"]');
  releaseSpyLock();   /* jumping to an annotation is a real move through the doc */
  if(target) target.scrollIntoView({behavior:'smooth', block:'center'});
  else toast(isBlockAnn(a) ? 'That diagram or image is no longer in the document'
                           : 'That annotation is detached from the current text');
}

function toggleResolve(id){
  const a = findAnn(id); if(!a) return;
  a.status = a.status === 'resolved' ? 'open' : 'resolved';
  a.updated = nowIso();
  changed();
}

function deleteAnnotation(id){
  S.review.annotations = S.review.annotations.filter(a => a.id !== id);
  if(S.selected === id) S.selected = null;
  changed();
}

function addReply(id){
  const a = findAnn(id); if(!a) return;
  openPop({mode:'reply', target:id, title:'Reply', quote:a.quote, body:''});
}

function editAnnotation(id){
  const a = findAnn(id); if(!a) return;
  openPop({mode:'edit', target:id, kind:a.kind, title:'Edit ' + (KIND_NAME[a.kind]||'comment'),
           quote:a.quote, body:a.body||'', replacement:a.replacement||'', labels:(a.labels||[]).slice()});
}

/* ------------------------------------------------------------------ */
/* context menu                                                        */
/* ------------------------------------------------------------------ */
function onContextMenu(e){
  const inDoc = e.target.closest('#doc');
  if(!inDoc) return;
  e.preventDefault();
  const onMark = e.target.closest('mark.anno, sup.anno-num, .blk-badge');
  const onBlock = e.target.closest('#doc [data-key]');
  const sel = offsetsOfSelection();
  S.pending = sel;

  const ctx = $('#ctx');
  const items = [];
  if(onBlock){
    const label = onBlock.dataset.blocklabel || 'this block';
    const isDiagram = onBlock.classList.contains('mermaid-block');
    items.push(['b_comment', 'Comment on ' + label, '']);
    items.push(['b_question', 'Question about ' + label, '']);
    items.push(['b_delete', 'Mark ' + label + ' for deletion', '']);
    items.push(['b_praise', 'Mark ' + label + ' as looks good', '']);
    if(isDiagram) items.push(['b_source', 'View diagram source', '']);
    if(sel) items.push(['sep', '', '']);
  }
  if(sel){
    items.push(['comment','Add comment','Ctrl+M']);
    items.push(['question','Mark as question','']);
    items.push(['replace','Suggest replacement','']);
    items.push(['delete','Mark for deletion','']);
    items.push(['praise','Mark as looks good','']);
    items.push(['sep','','']);
    items.push(['copy','Copy selection','Ctrl+C']);
  }
  if(onMark){
    if(items.length) items.push(['sep','','']);
    items.push(['gomark','Open this annotation','']);
    items.push(['resolvemark','Resolve / reopen it','']);
    items.push(['delmark','Delete this annotation','']);
  }
  if(!items.length){
    items.push(['nosel','Select some text first','']);
  }
  const blockKey = onBlock ? onBlock.dataset.key : null;
  ctx.innerHTML = items.map(([k,t,key]) =>
    k === 'sep' ? '<div class="ctx-sep"></div>'
    : '<button class="ctx-item" data-k="'+k+'">'+esc(t)+'<span class="k">'+esc(key)+'</span></button>'
  ).join('');

  ctx.classList.add('on');
  const w = ctx.offsetWidth, h = ctx.offsetHeight;
  ctx.style.left = Math.max(6, Math.min(e.clientX, window.innerWidth - w - 8)) + 'px';
  ctx.style.top  = Math.max(6, Math.min(e.clientY, window.innerHeight - h - 8)) + 'px';

  const markId = onMark ? onMark.dataset.id : null;
  $$('#ctx .ctx-item').forEach(b => b.onclick = () => {
    ctx.classList.remove('on');
    const k = b.dataset.k;
    if(k === 'copy'){
      const t = S.pending ? S.pending.quote : '';
      if(!t){ toast('Nothing selected'); return; }
      copyText(t).then(ok => toast(ok ? 'Copied' : 'Could not reach the clipboard'));
      return;
    }
    if(k === 'nosel') return;
    if(k === 'b_source'){ openSource(blockKey); return; }
    if(k.indexOf('b_') === 0){ startBlockAnnotation(blockKey, k.slice(2)); return; }
    if(k === 'gomark'){ select(markId); jumpTo(markId); return; }
    if(k === 'resolvemark'){ toggleResolve(markId); return; }
    if(k === 'delmark'){ deleteAnnotation(markId); return; }
    startAnnotation(k);
  });
}

function startAnnotation(kind){
  const sel = S.pending;
  if(!sel){ toast('Select some text first'); return; }
  /* A selection of pure whitespace would produce no highlight at all and then
     read as "detached" on the next render. Refuse it up front instead. */
  if(!/\S/.test(sel.quote || '')){ toast('That selection has no text in it'); return; }
  openPop({
    mode:'new', kind:kind, title:'New ' + (KIND_NAME[kind]||'comment').toLowerCase(),
    quote:sel.quote, body:'', replacement: kind==='replace' ? sel.quote : '',
    labels:[], rect:sel.rect, anchor:{start:sel.start, end:sel.end}
  });
}

/* ------------------------------------------------------------------ */
/* popover editor                                                      */
/* ------------------------------------------------------------------ */
function openPop(cfg){
  S.editing = Object.assign({labels:[]}, cfg);
  const pop = $('#pop');
  $('#poptitle').textContent = cfg.title || 'Comment';
  $('#popquote').textContent = (cfg.quote || '').slice(0, 400);
  $('#popquote').style.display = cfg.quote ? '' : 'none';
  $('#popbody').value = cfg.body || '';
  $('#popbody').placeholder = cfg.mode === 'reply'
    ? 'Your reply...'
    : (cfg.kind === 'delete' ? 'Why should this go? (optional)' : 'Your comment...');
  const wantRepl = cfg.kind === 'replace' && cfg.mode !== 'reply';
  $('#poprepl').classList.toggle('on', wantRepl);
  $('#replhint').classList.toggle('on', wantRepl);
  $('#poprepl').value = cfg.replacement || '';
  $('#poplabels').style.display = cfg.mode === 'reply' ? 'none' : '';
  renderLabelChips();

  pop.classList.add('on');
  const r = cfg.rect;
  const w = pop.offsetWidth, h = pop.offsetHeight;
  const vw = window.innerWidth, vh = window.innerHeight;
  let left, top;
  if(r && r.width >= 0 && r.bottom > 0 && r.top < vh){
    left = r.left;
    top  = r.bottom + 8;
    if(top + h > vh - 10) top = r.top - h - 8;   /* flip above the selection */
  } else {
    left = (vw - w) / 2;                          /* selection is off-screen */
    top  = (vh - h) / 2;
  }
  /* hard clamp: never let the editor leave the window */
  left = Math.max(10, Math.min(left, vw - w - 10));
  top  = Math.max(10, Math.min(top,  vh - h - 10));
  pop.style.left = left + 'px';
  pop.style.top  = top + 'px';
  setTimeout(() => $('#popbody').focus(), 20);
}

function renderLabelChips(){
  const cur = S.editing.labels || [];
  $('#poplabels').innerHTML = LABELS.map(l =>
    '<button class="lchip'+(cur.includes(l)?' on':'')+'" data-l="'+l+'">'+l+'</button>'
  ).join('');
  $$('#poplabels .lchip').forEach(b => b.onclick = () => {
    const l = b.dataset.l;
    const set = new Set(S.editing.labels || []);
    set.has(l) ? set.delete(l) : set.add(l);
    S.editing.labels = Array.from(set);
    renderLabelChips();
  });
}

function closePop(){ $('#pop').classList.remove('on'); S.editing = null; }

function commitPop(){
  const e = S.editing; if(!e) return;
  const body = $('#popbody').value.trim();
  const repl = $('#poprepl').value;

  if(e.mode === 'reply'){
    if(!body){ closePop(); return; }
    const a = findAnn(e.target); if(!a){ closePop(); return; }
    a.replies = a.replies || [];
    a.replies.push({id:uid(), body:body, created:nowIso()});
    a.updated = nowIso();
  } else if(e.mode === 'edit'){
    const a = findAnn(e.target); if(!a){ closePop(); return; }
    a.body = body; a.replacement = repl; a.labels = e.labels || [];
    a.updated = nowIso();
  } else if(e.mode === 'newblock'){
    if(!body && e.kind !== 'delete' && e.kind !== 'praise'){ toast('Nothing to save'); return; }
    if(!S.review){ closePop(); return; }
    S.review.annotations.push({
      id: uid(), kind: e.kind || 'comment',
      anchor: 'block', blockKey: e.blockKey, blockLabel: e.blockLabel,
      quote: '', body: body, replacement: '',
      labels: e.labels || [], status: 'open', replies: [],
      created: nowIso(), updated: nowIso()
    });
    if(S.filter === 'resolved') S.filter = 'all';
  } else {
    if(!body && e.kind !== 'delete' && e.kind !== 'praise' && !repl){
      toast('Nothing to save'); return;
    }
    if(!e.anchor){ closePop(); return; }
    S.review.annotations.push({
      id: uid(), kind: e.kind || 'comment', anchor: 'text',
      start: e.anchor.start, end: e.anchor.end,
      quote: e.quote || '',
      body: body, replacement: e.kind === 'replace' ? repl : '',
      labels: e.labels || [], status: 'open', replies: [],
      created: nowIso(), updated: nowIso()
    });
    if(S.filter === 'resolved') S.filter = 'all';
  }
  closePop();
  window.getSelection().removeAllRanges();
  changed();
}

/* ------------------------------------------------------------------ */
/* persistence                                                         */
/* ------------------------------------------------------------------ */
let saveTimer = null;
function changed(){
  renderDoc();
  renderSidebar();
  markDirty(true);
  clearTimeout(saveTimer);
  saveTimer = setTimeout(doSave, 400);
}

/* A save in flight during native window teardown usually does not complete, so
   flush on anything that looks like the user leaving. */
function flushSave(){
  if(!S.dirty || !S.path) return Promise.resolve();
  clearTimeout(saveTimer);
  return doSave(true) || Promise.resolve();
}

function markDirty(on){
  S.dirty = !!on;
  $('#dirty').classList.toggle('on', !!on);
}

function stripInternal(rev){
  const copy = JSON.parse(JSON.stringify(rev));
  (copy.annotations||[]).forEach(a => {
    delete a._num; delete a._orphan; delete a._moved;
  });
  return copy;
}

function doSave(silent){
  if(!S.path || !S.review || !api()) return;
  S.review.summary = $('#summary').value;
  /* The path travels with the payload so Python can refuse to write this review
     into a different document's sidecar if the two ever disagree. */
  const forPath = S.path;
  return api().save_review(JSON.stringify(stripInternal(S.review)), forPath).then(res => {
    if(res && res.ok){
      if(S.path === forPath) markDirty(false);
      $('#saved').textContent = 'Saved ' + new Date().toLocaleTimeString();
    } else {
      const msg = 'Save failed: ' + ((res && res.error) || 'unknown');
      toast(msg, 8000);
      $('#saved').textContent = msg;   /* persists after the toast fades */
    }
  }).catch(err => {
    toast('Save failed: ' + err, 8000);
    $('#saved').textContent = 'Save failed: ' + err;
  });
}

/* ------------------------------------------------------------------ */
/* file loading                                                        */
/* ------------------------------------------------------------------ */
/* Save the current review before another document replaces it. */
function saveThen(next){
  flushSave().then(() => {
    if(S.dirty && S.path && !confirm('The current review could not be saved. '
        + 'Open another file anyway and lose the unsaved changes?')) return;
    next();
  });
}
function openFile(){
  if(!api()) return;
  saveThen(() => api().open_file().then(applyPayload).catch(e => toast('Open failed: ' + e)));
}
function openPath(p){
  if(!api()) return;
  saveThen(() => api().open_path(p).then(applyPayload).catch(e => toast('Open failed: ' + e)));
}

function applyPayload(res){
  if(!res) return;
  if(res.cancelled) return;
  if(!res.ok){ toast(res.error || 'Could not open that file'); return; }

  /* Tear down everything that belongs to the previous document BEFORE swapping
     state. A pending autosave here would otherwise fire after the swap and write
     the old document's review into the new document's sidecar. */
  clearTimeout(saveTimer);
  saveTimer = null;
  closePop();
  closeLightbox();
  $('#srcpanel').classList.remove('on');
  S.pending = null;
  toggleFind(false);
  markDirty(false);

  S.path = res.path; S.name = res.name;
  S.source = res.source; S.cleanHtml = res.html;
  S.blocks = res.blocks || [];
  S.blockMap = {};
  S.blocks.forEach(b => { S.blockMap[b.key] = b; });
  S.svgCache = {};                 /* diagrams belong to the document that defined them */
  S.mermaidWarned = false;
  S.review = res.review;
  S.review.annotations = S.review.annotations || [];
  S.review.globalComments = S.review.globalComments || [];
  S.selected = null; S.filter = 'open';
  $('#welcome').style.display = 'none';
  $('#doc').style.display = '';
  $('#docname').textContent = res.name;
  $('#docpath').textContent = res.path;
  $('#decision').value = S.review.decision || 'none';
  $('#summary').value = S.review.summary || '';
  $('#warn').classList.toggle('on', !!res.review.docChangedSinceReview);
  document.title = res.name + ' - MD Review';
  setFilterChips();
  renderDoc();
  renderSidebar();
  markDirty(false);
  if(res.imageWarning) toast(res.imageWarning, 8000);
  if(res.warning){
    $('#warn').innerHTML = esc(res.warning);
    $('#warn').classList.add('on');
    $('#saved').textContent = 'Existing review could not be read';
  } else {
    $('#warn').innerHTML = 'The document has changed since this review was last saved. '
      + 'Annotations were re-anchored where possible; any marked <b>detached</b> '
      + 'could not be found.';
    $('#saved').textContent = res.reviewExisted ? 'Loaded existing review' : 'New review';
  }
  renderRecent(res.recent || []);
}

function recentLabel(path, all){
  const parts = String(path).split(/[\\/]/);
  const name = parts[parts.length - 1];
  /* Disambiguate same-named files by showing the folder they sit in, otherwise
     the list reads as the same document repeated. */
  const clashes = all.filter(p => String(p).split(/[\\/]/).pop() === name).length > 1;
  return (clashes && parts.length > 1) ? parts[parts.length - 2] + '/' + name : name;
}

function renderRecent(list){
  const items = (list || []).slice(0, 10);
  [['#recent', 'o-item'], ['#recent2', '']].forEach(([sel, cls]) => {
    const box = $(sel);
    if(!box) return;
    if(!items.length){ box.innerHTML = ''; return; }
    box.innerHTML = '<div class="outline-title">Recent</div>'
      + items.map(p => '<button class="'+cls+'" data-p="'+esc(p)+'" title="'+esc(p)+'">'
          + esc(recentLabel(p, items)) + '</button>').join('');
    $$(sel + ' button').forEach(b => b.onclick = () => openPath(b.dataset.p));
  });
}

/* ------------------------------------------------------------------ */
/* zoom, theme, print, find                                            */
/* ------------------------------------------------------------------ */
function setZoom(v){
  S.zoom = Math.max(10, Math.min(38, v));
  const zf = S.zoom / 17;
  const doc = $('#doc'), wrap = $('#docwrap');

  /* CSS zoom rather than font-size, so images and diagrams scale as well as text.
     The page width has to be pinned in CSS pixels first: left at max-width:860px it
     would simply shrink to fit the viewport and cancel the zoom out again, which is
     why a diagram at width:100% did not grow. Pinned, the wrapper scrolls instead,
     which is how a document viewer is expected to behave. */
  const avail = Math.max(320, wrap.clientWidth - 40);
  doc.style.maxWidth = 'none';
  doc.style.width = Math.min(860, avail) + 'px';
  doc.style.zoom = zf;
  $('#zoomval').textContent = Math.round(zf * 100) + '%';
  saveSetting('zoom', S.zoom);
}

function setTheme(t){
  const changed = S.theme !== t;
  S.theme = t;
  document.documentElement.dataset.theme = t;
  $('#themebtn').textContent = t === 'dark' ? 'Light' : 'Dark';
  saveSetting('theme', t);
  if(changed && S.mermaidReady){
    /* Diagrams are drawn with the mermaid theme baked in, so they must be redrawn. */
    S.svgCache = {};
    try{
      window.mermaid.initialize({
        startOnLoad:false, securityLevel:'strict',
        theme: t === 'dark' ? 'dark' : 'default',
        flowchart:{useMaxWidth:true}, sequence:{useMaxWidth:true}, gantt:{useMaxWidth:true}
      });
    }catch(e){}
    $$('#doc .mermaid-block').forEach(el => {
      if(el.shadowRoot) el.shadowRoot.innerHTML = '';
      el.dataset.state = 'pending';
    });
    renderMermaid();
  }
}

function doPrint(){
  if(!S.review){ toast('Open a document first'); return; }
  buildPrintAppendix();
  setTimeout(() => { try { window.print(); } catch(e){ toast('Print failed: ' + e); } }, 60);
}

function buildPrintAppendix(){
  const box = $('#printappendix');
  if(!S.review){ box.innerHTML = ''; return; }
  const list = orderedAnnotations().filter(a => a.status !== 'resolved' && !a._orphan);
  if(!list.length && !(S.review.globalComments||[]).length){ box.innerHTML = ''; return; }
  let h = '<h2>Review notes</h2>';
  (S.review.globalComments||[]).forEach((g,i) => {
    h += '<div class="pa"><b>General '+(i+1)+'.</b> '+esc(g.body)+'</div>';
  });
  list.forEach(a => {
    const target = isBlockAnn(a)
      ? 'on ' + esc(a.blockLabel || a.blockKey || 'a block')
      : esc((a.quote||'').slice(0,300));
    h += '<div class="pa"><b>'+(a._num||'')+'. '+esc(KIND_NAME[a.kind]||'Comment')+'</b>'
      + '<div class="pq">'+target+'</div>'
      + (a.body ? '<div>'+esc(a.body)+'</div>' : '')
      + (a.kind==='replace' ? '<div><i>Replace with:</i> '+esc(a.replacement||'')+'</div>' : '')
      + '</div>';
  });
  box.innerHTML = h;
}

function toggleFind(on){
  const fb = $('#findbox');
  fb.classList.toggle('on', on);
  if(on) setTimeout(() => $('#findinput').select(), 10);
  else { clearFind(); }
}

function clearFind(){
  $$('#doc mark.find').forEach(m => {
    const p = m.parentNode;
    while(m.firstChild) p.insertBefore(m.firstChild, m);
    p.removeChild(m); p.normalize();
  });
  S.find = {q:'', hits:[], i:-1};
  $('#findcount').textContent = '';
}

function runFind(q){
  clearFind();
  if(!q || q.length < 2){ return; }
  const root = docRoot();
  const text = root.textContent;
  const lower = text.toLowerCase(), needle = q.toLowerCase();
  const spots = [];
  let i = lower.indexOf(needle);
  while(i >= 0 && spots.length < 500){ spots.push(i); i = lower.indexOf(needle, i + needle.length); }
  /* wrap from last to first so earlier offsets stay valid */
  for(let k = spots.length - 1; k >= 0; k--){
    const r = rangeFromOffsets(root, spots[k], spots[k] + q.length);
    if(!r) continue;
    try{
      const m = document.createElement('mark');
      m.className = 'find';
      r.surroundContents(m);
    }catch(e){ /* crosses element boundary, skip */ }
  }
  S.find = {q:q, hits: $$('#doc mark.find'), i: -1};
  $('#findcount').textContent = S.find.hits.length ? ('0/' + S.find.hits.length) : 'none';
  if(S.find.hits.length) stepFind(1);
}

function stepFind(d){
  const h = S.find.hits;
  if(!h.length) return;
  if(S.find.i >= 0 && h[S.find.i]) h[S.find.i].classList.remove('cur');
  S.find.i = (S.find.i + d + h.length) % h.length;
  h[S.find.i].classList.add('cur');
  h[S.find.i].scrollIntoView({behavior:'smooth', block:'center'});
  $('#findcount').textContent = (S.find.i + 1) + '/' + h.length;
}

/* ------------------------------------------------------------------ */
/* export                                                              */
/* ------------------------------------------------------------------ */
function doExport(fmt, mode){
  if(!S.path || !api()){ toast('Open a document first'); return; }
  S.review.summary = $('#summary').value;
  const payload = JSON.stringify(stripInternal(S.review));
  const includeResolved = $('#exportresolved').checked;
  if(mode === 'copy'){
    api().export_text(payload, fmt, includeResolved).then(res => {
      if(!res || !res.ok){ toast((res && res.error) || 'Export failed', 6000); return; }
      copyText(res.text).then(ok => {
        if(ok) toast('Copied ' + fmt + ' to clipboard');
        else toast('Could not reach the clipboard. Use Export ' +
                   (fmt === 'json' ? 'JSON' : 'MD') + ' instead.', 6000);
      });
    }).catch(err => toast('Export failed: ' + err, 6000));
  } else {
    api().export_save(payload, fmt, includeResolved).then(res => {
      if(!res || res.cancelled) return;
      if(!res.ok){ toast(res.error || 'Export failed', 6000); return; }
      toast('Saved ' + res.path, 4000);
    }).catch(err => toast('Export failed: ' + err, 6000));
  }
}

function copyFallback(t){
  const ta = document.createElement('textarea');
  ta.value = t;
  ta.style.position = 'fixed'; ta.style.top = '0'; ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.focus(); ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch(e) { ok = false; }
  document.body.removeChild(ta);
  return ok;
}

/* Returns a promise for whether the text actually reached the clipboard.
   writeText() returns a promise, so a rejection cannot be caught by try/catch -
   an earlier version returned early and claimed success on a silent failure. */
function copyText(t){
  return new Promise(resolve => {
    try{
      if(navigator.clipboard && navigator.clipboard.writeText){
        navigator.clipboard.writeText(t)
          .then(() => resolve(true))
          .catch(() => resolve(copyFallback(t)));
        return;
      }
    }catch(e){}
    resolve(copyFallback(t));
  });
}

/* ------------------------------------------------------------------ */
/* filters                                                             */
/* ------------------------------------------------------------------ */
function setFilterChips(){
  $$('#filters .chip').forEach(c => c.classList.toggle('on', c.dataset.f === S.filter));
}

/* ------------------------------------------------------------------ */
/* wiring                                                              */
/* ------------------------------------------------------------------ */
function wire(){
  $('#openbtn').onclick   = openFile;
  $('#savebtn').onclick   = () => { doSave(); toast('Saved'); };
  $('#printbtn').onclick  = doPrint;
  $('#themebtn').onclick  = () => setTheme(S.theme === 'dark' ? 'light' : 'dark');
  $('#zin').onclick       = () => setZoom(S.zoom + 1);
  $('#zout').onclick      = () => setZoom(S.zoom - 1);
  $('#zreset').onclick    = () => setZoom(17);
  $('#toggleoutline').onclick = () => $('#outline').classList.toggle('hidden');
  $('#togglesidebar').onclick = () => $('#sidebar').classList.toggle('hidden');
  $('#findbtn').onclick   = () => toggleFind(!$('#findbox').classList.contains('on'));
  $('#findnext').onclick  = () => stepFind(1);
  $('#findprev').onclick  = () => stepFind(-1);
  $('#findclose').onclick = () => toggleFind(false);
  $('#findinput').addEventListener('input', e => runFind(e.target.value));
  $('#findinput').addEventListener('keydown', e => {
    if(e.key === 'Enter'){ e.preventDefault(); stepFind(e.shiftKey ? -1 : 1); }
    if(e.key === 'Escape') toggleFind(false);
  });

  $('#exportmd').onclick   = () => doExport('markdown', 'save');
  $('#exportjson').onclick = () => doExport('json', 'save');
  $('#copymd').onclick     = () => doExport('markdown', 'copy');

  /* Every one of these is reachable on the welcome screen, where S.review is null. */
  $('#decision').onchange = e => {
    if(!S.review){ toast('Open a document first'); e.target.value = 'none'; return; }
    S.review.decision = e.target.value; changed();
  };
  $('#summary').oninput   = () => {
    if(!S.review) return;
    markDirty(true); clearTimeout(saveTimer); saveTimer = setTimeout(doSave, 700);
  };

  $('#gwtoggle').onclick = () => {
    const b = $('#gwbody');
    const hide = b.style.display !== 'none';
    b.style.display = hide ? 'none' : '';
    $('#gwtoggle').innerHTML = 'General feedback &amp; summary ' + (hide ? '▸' : '▾');
  };

  $('#gcadd').onclick = () => {
    if(!S.review){ toast('Open a document first'); return; }
    const v = $('#gcinput').value.trim();
    if(!v) return;
    S.review.globalComments.push({id:uid(), body:v, created:nowIso()});
    $('#gcinput').value = '';
    changed();
  };
  $('#gcinput').addEventListener('keydown', e => {
    if(e.key === 'Enter' && (e.ctrlKey || e.metaKey)){ e.preventDefault(); $('#gcadd').click(); }
  });

  $$('#filters .chip').forEach(c => c.onclick = () => {
    S.filter = c.dataset.f; setFilterChips(); applyVisibility(); renderSidebar();
  });

  $('#lbclose').onclick = closeLightbox;
  $('#lbfit').onclick   = lbFit;
  $('#lb100').onclick   = () => { LB.scale = 1; lbCentre(); };
  $('#lbsrc').onclick   = () => { const k = LB.key; closeLightbox(); openSource(k); };
  $('#lbin').onclick    = () => { const s = $('#lbstage');
    lbZoomAt(1.25, s.clientWidth / 2, s.clientHeight / 2); };
  $('#lbout').onclick   = () => { const s = $('#lbstage');
    lbZoomAt(1 / 1.25, s.clientWidth / 2, s.clientHeight / 2); };

  const stage = $('#lbstage');
  stage.addEventListener('wheel', e => {
    e.preventDefault();
    const r = stage.getBoundingClientRect();
    lbZoomAt(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX - r.left, e.clientY - r.top);
  }, {passive:false});
  stage.addEventListener('dblclick', lbFit);
  stage.addEventListener('mousedown', e => {
    if(e.button !== 0) return;
    e.preventDefault();
    LB.drag = {px:e.clientX, py:e.clientY, ox:LB.x, oy:LB.y};
    stage.classList.add('dragging');
  });
  window.addEventListener('mousemove', e => {
    if(!LB.drag) return;
    LB.x = LB.drag.ox + (e.clientX - LB.drag.px);
    LB.y = LB.drag.oy + (e.clientY - LB.drag.py);
    lbApply();
  });
  window.addEventListener('mouseup', () => {
    LB.drag = null; stage.classList.remove('dragging');
  });
  /* Clicking the empty backdrop closes; clicking the artwork does not. */
  stage.addEventListener('click', e => { if(e.target === stage) closeLightbox(); });

  $('#srcclose').onclick = () => $('#srcpanel').classList.remove('on');
  $('#srccopy').onclick  = () => copyText($('#srcbody').textContent)
    .then(ok => toast(ok ? 'Source copied' : 'Could not reach the clipboard'));

  $('#popsave').onclick   = commitPop;
  $('#popcancel').onclick = closePop;
  $('#popbody').addEventListener('keydown', e => {
    if(e.key === 'Enter' && (e.ctrlKey || e.metaKey)){ e.preventDefault(); commitPop(); }
    if(e.key === 'Escape'){ e.preventDefault(); closePop(); }
  });

  document.addEventListener('contextmenu', onContextMenu);
  /* Keep the selection alive while the menu is clicked: a default mousedown on the
     menu collapses it, and every action in there needs the selection. */
  $('#ctx').addEventListener('mousedown', e => e.preventDefault());
  document.addEventListener('mousedown', e => {
    if(!e.target.closest('#ctx')) $('#ctx').classList.remove('on');
    if(!e.target.closest('#pop') && !e.target.closest('#ctx') && S.editing) {
      /* click-away keeps the draft open; only Esc/Cancel discards */
    }
  });
  document.addEventListener('submit', e => e.preventDefault());   /* a form in a document */
  $('#doc').addEventListener('click', e => {
    /* The app IS the page. Letting a markdown link navigate the top frame would
       destroy the window, the open review and anything inside the save debounce,
       with no way back. Links open in the real browser instead. */
    const link = e.target.closest('a[href]');
    if(link){
      e.preventDefault();
      const href = link.getAttribute('href') || '';
      if(href.startsWith('#')){
        const t = document.getElementById(href.slice(1))
               || document.querySelector('a[name="' + href.slice(1) + '"]');
        if(t) t.scrollIntoView({behavior:'smooth', block:'start'});
        else toast('No such anchor in this document');
      } else if(api()){
        api().open_external(href).then(r => {
          if(!r || !r.ok){ toast((r && r.error) || 'Could not open that link'); return; }
          if(r.openDoc) openPath(r.openDoc);   /* a sibling .md opens in the app */
        }).catch(() => toast('Could not open that link'));
      }
      return;
    }
    const m = e.target.closest('mark.anno, sup.anno-num, .blk-badge');
    if(m){ select(m.dataset.id); }
  });

  document.addEventListener('keydown', e => {
    const mod = e.ctrlKey || e.metaKey;

    /* While the lightbox is up it owns zoom, and the document shortcuts stand down. */
    if($('#lightbox').classList.contains('on')){
      const st = $('#lbstage');
      if(e.key === 'Escape'){ e.preventDefault(); closeLightbox(); return; }
      if(mod && (e.key === '=' || e.key === '+')){
        e.preventDefault(); lbZoomAt(1.25, st.clientWidth/2, st.clientHeight/2); return; }
      if(mod && e.key === '-'){
        e.preventDefault(); lbZoomAt(1/1.25, st.clientWidth/2, st.clientHeight/2); return; }
      if(mod && e.key === '0'){ e.preventDefault(); lbFit(); return; }
      if(e.key === 'f' || e.key === 'F'){ e.preventDefault(); lbFit(); return; }
      if(mod && e.key.toLowerCase() === 'p'){ return; }   /* let print through */
      if(!mod) return;
    }

    /* Reload would blank the window: the UI is injected HTML, not a URL. */
    if(e.key === 'F5' || (mod && e.key.toLowerCase() === 'r')){
      e.preventDefault();
      toast('Reload is disabled here, it would blank the window');
      return;
    }
    if(mod && e.key.toLowerCase() === 'o'){ e.preventDefault(); openFile(); }
    else if(mod && e.key.toLowerCase() === 's'){ e.preventDefault(); doSave(); toast('Saved'); }
    else if(mod && e.key.toLowerCase() === 'p'){ e.preventDefault(); doPrint(); }
    else if(mod && e.key.toLowerCase() === 'f'){ e.preventDefault(); toggleFind(true); }
    else if(mod && e.key.toLowerCase() === 'm'){
      e.preventDefault();
      const sel = offsetsOfSelection();
      if(sel){ S.pending = sel; startAnnotation('comment'); } else toast('Select some text first');
    }
    else if(mod && (e.key === '=' || e.key === '+')){ e.preventDefault(); setZoom(S.zoom + 1); }
    else if(mod && e.key === '-'){ e.preventDefault(); setZoom(S.zoom - 1); }
    else if(mod && e.key === '0'){ e.preventDefault(); setZoom(17); }
    else if(e.key === 'Escape'){
      if($('#lightbox').classList.contains('on')){ closeLightbox(); return; }
      $('#ctx').classList.remove('on');
      $('#srcpanel').classList.remove('on');
      closePop();
    }
  });

  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { setZoom(S.zoom); updateOutlineSpy(); }, 120);
  });

  $('#docwrap').addEventListener('scroll', scheduleOutlineSpy, {passive:true});
  /* Any scroll the reader drives themselves hands control back to the spy. */
  ['wheel', 'pointerdown', 'touchstart'].forEach(ev =>
    $('#docwrap').addEventListener(ev, releaseSpyLock, {passive:true}));
  document.addEventListener('keydown', e => {
    if(['PageUp','PageDown','ArrowUp','ArrowDown','Home','End',' '].includes(e.key))
      releaseSpyLock();
  }, true);

  $('#docwrap').addEventListener('wheel', e => {
    if(e.ctrlKey){ e.preventDefault(); setZoom(S.zoom + (e.deltaY < 0 ? 1 : -1)); }
  }, {passive:false});

  window.addEventListener('beforeunload', flushSave);
  window.addEventListener('blur', flushSave);
  window.addEventListener('pagehide', flushSave);
  document.addEventListener('visibilitychange', () => {
    if(document.visibilityState === 'hidden') flushSave();
  });
}

function bridgeFailed(detail){
  /* Its own element: #warn carries the document-changed notice and the two must
     not overwrite each other. */
  const w = $('#bridgewarn');
  w.innerHTML = '<b>The app bridge has not connected.</b> Buttons will not work yet. '
    + 'If this persists, run <code>mdreview.exe --debug</code> and check the console. '
    + (detail ? '<br>Detail: ' + esc(detail) : '');
  w.classList.add('on');
}

let wired = false, startupDone = false;
function boot(){
  if(!wired){ wire(); wired = true; }
  if(startupDone) return;
  const a = api();
  if(!a){ bridgeFailed('window.pywebview.api is undefined'); return; }
  startupDone = true;
  $('#bridgewarn').classList.remove('on');   /* the bridge arrived after all */
  a.startup().then(res => {
    res = res || {};
    setTheme(res.theme || 'light');
    setZoom(res.zoom || 17);
    renderRecent(res.recent || []);
    if(res.doc) applyPayload(res.doc);
    if(res.ok === false) toast('Startup warning: ' + (res.error || 'unknown'), 6000);
    S.ready = true;
  }).catch(err => { startupDone = false; bridgeFailed(String(err)); });
}

if(window.pywebview && window.pywebview.api) boot();
else window.addEventListener('pywebviewready', boot);

/* WebView2 can be slow to cold-start on Windows. Poll rather than give up once:
   an earlier version latched a permanent failure at 4s and then ignored the
   bridge when it did arrive, which silently swallowed the command-line file. */
let bootTries = 0;
const bootPoll = setInterval(() => {
  if(startupDone){ clearInterval(bootPoll); return; }
  bootTries++;
  if(window.pywebview && window.pywebview.api){ clearInterval(bootPoll); boot(); return; }
  if(bootTries === 8){ if(!wired){ wire(); wired = true; } bridgeFailed('still waiting for the app bridge'); }
  if(bootTries >= 60){ clearInterval(bootPoll); }   /* 60s, then stop burning cycles */
}, 1000);
