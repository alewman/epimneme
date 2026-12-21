// SPDX-License-Identifier: MIT
// Graph: entities and their relations, or memories joined by similarity, as a
// force-directed drawing, with the same nodes and edges as tables for keyboard
// and screen-reader users.
// Address: /ui/graph?mode=similarity&project=emu&limit=200&threshold=0.8&size=access&sel=<node id>
//
// d3 (vendor/d3.min.js, d3's own UMD build) is loaded here only, on first use.
// Imported as a module it sets globalThis.d3. It draws with setAttribute and
// textContent; the few styles it sets go through element.style, which the
// policy (style-src 'self') allows. Colours come from classes in styles.css.
//
// Nodes are coloured by kind from the categorical tokens --cat-1..9 (--cat-0
// is "other"); each is checked at 3:1 or more against the drawing's
// background in both themes (tests/test_ui.py). Colour is never the only cue:
// the legend names each kind, the tables give it in text, and so does each
// node's title.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { when, count, truncate, dataTable, resourceView, empty } from '../ui.js';

let d3Promise = null;
function loadD3() {
  if (!d3Promise) {
    d3Promise = import('../vendor/d3.min.js').then(() => {
      if (!globalThis.d3 || !globalThis.d3.forceSimulation) throw new Error('The drawing library (d3) did not load.');
      return globalThis.d3;
    });
    d3Promise.catch(() => { d3Promise = null; });
  }
  return d3Promise;
}

const LOAD_KEYS = ['mode', 'project', 'limit', 'threshold'];
const clampInt = (v, lo, hi, dflt) => { const n = parseInt(v, 10); return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : dflt; };
const clampNum = (v, lo, hi, dflt) => { const n = parseFloat(v); return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : dflt; };
const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

// Known kinds keep their colour from one drawing to the next (EntityKind and
// MemoryKind in core/models.py); any other kind takes a free colour in order
// of how common it is, and past nine kinds the rest share --cat-0 ("other").
const FIXED = {
  project: 1, file: 2, module: 3, concept: 4, tool: 5, person: 6, library: 7, config: 8, command: 9,
  fact: 1, decision: 2, procedure: 3, pattern: 4, preference: 5, observation: 6, issue: 7,
};
/** [{kind, count, slot}] most common first, and a kind -> slot map. */
export function kindSlots(nodes) {
  const counts = new Map();
  for (const n of nodes) counts.set(n.kind, (counts.get(n.kind) || 0) + 1);
  const kinds = [...counts.entries()].sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])));
  const slot = new Map();
  const used = new Set();
  for (const [k] of kinds) if (FIXED[k]) { slot.set(k, FIXED[k]); used.add(FIXED[k]); }
  let next = 1;
  for (const [k] of kinds) {
    if (slot.has(k)) continue;
    while (used.has(next) && next <= 9) next += 1;
    slot.set(k, next <= 9 ? next : 0);
    if (next <= 9) used.add(next);
  }
  return { legend: kinds.map(([kind, count]) => ({ kind, count, slot: slot.get(kind) })), slot };
}
const kindKey = (slots, kind) => html`<span class="kind-key"><span class="swatch cat-${slots.slot.get(kind) ?? 0}" aria-hidden="true"></span>${kind}</span>`;

class EpGraph extends EpPage {
  constructor() {
    super();
    this.projects = new Resource(this);   // [{id, name}]
    this.graph = new Resource(this);      // {d3, data, mode}
    this._loadKey = null;
    this._drawn = null;                   // {data, el} last drawn
    this._sim = null;
    this._marks = null;                   // d3 selections, for highlighting
  }

  connectedCallback() {
    super.connectedCallback();
    this.projects.load(async () => (await api('/api/projects', { signal: this.signal })).projects
      .map((p) => ({ id: p.id, name: p.name })).sort((a, b) => a.name.localeCompare(b.name)));
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    if (this._sim) this._sim.stop();
    this._sim = null;
    this._drawn = null;
  }

  get _mode() { return this.query.mode === 'similarity' ? 'similarity' : 'entities'; }

  willUpdate(changed) {
    if (!changed.has('query')) return;
    const key = JSON.stringify(LOAD_KEYS.map((k) => this.query[k] || ''));
    if (key !== this._loadKey) { this._loadKey = key; this._load(); }
  }

  _load() {
    const q = this.query;
    const mode = this._mode;
    const limit = clampInt(q.limit, 10, 1000, mode === 'similarity' ? 100 : 200);
    const params = mode === 'similarity'
      ? { project: q.project, limit, threshold: clampNum(q.threshold, 0.5, 0.99, 0.75) }
      : { project: q.project, limit };
    this.graph.load(async () => {
      const [d3, data] = await Promise.all([
        loadD3(),
        api(mode === 'similarity' ? '/api/graph/similarity' : '/api/graph/entities', { signal: this.signal, params }),
      ]);
      const nodes = data.nodes || [];
      const ids = new Set(nodes.map((n) => n.id));
      const edges = (data.edges || []).filter((e) => ids.has(e.source) && ids.has(e.target));
      return { d3, mode, nodes, edges, stats: data.stats || {}, slots: kindSlots(nodes) };
    });
  }

  updated(changed) {
    super.updated(changed);
    const el = this.querySelector('.graph-canvas');
    const d = this.graph.state === 'ok' ? this.graph.data : null;
    if (el && d && d.nodes.length && (!this._drawn || this._drawn.data !== d || this._drawn.el !== el || this._drawn.size !== (this.query.size || ''))) {
      this._draw(d, el);
      this._drawn = { data: d, el, size: this.query.size || '' };
    }
    this._highlight();
  }

  _projectName(id) {
    if (!id || this.projects.state !== 'ok') return null;
    const p = this.projects.data.find((x) => x.id === id);
    return p ? p.name : null;
  }

  _radius(nodes) {
    if (this.query.size === 'access') {
      const max = Math.max(1, ...nodes.map((n) => n.access_count || 0));
      return (n) => 5 + 12 * ((n.access_count || 0) / max);
    }
    return (n) => Math.min(18, Math.max(5, (n.weight || 0) * 1.5 + 4));
  }

  _draw({ d3, mode, nodes: rawNodes, edges, slots }, el) {
    if (this._sim) this._sim.stop();
    el.replaceChildren();
    const width = el.clientWidth || 800;
    const height = Math.max(380, Math.min(720, window.innerHeight - 280));
    const nodes = rawNodes.map((n) => ({ ...n }));
    const links = edges.map((e) => ({ ...e }));
    const r = this._radius(nodes);

    const svg = d3.select(el).append('svg')
      .attr('class', 'graph-svg')
      .attr('viewBox', [0, 0, width, height])
      .attr('aria-hidden', 'true');       // the tables below say the same in text
    const g = svg.append('g');
    let touched = false;   // once the reader pans or zooms, stop fitting the drawing for them
    const zoom = d3.zoom().scaleExtent([0.1, 8]).on('zoom', (e) => {
      if (e.sourceEvent) touched = true;
      g.attr('transform', e.transform);
    });
    svg.call(zoom);
    const fit = () => {
      if (touched || !nodes.length) return;
      const xs = nodes.map((n) => n.x); const ys = nodes.map((n) => n.y);
      const x0 = Math.min(...xs) - 40; const x1 = Math.max(...xs) + 120;   // room for labels on the right
      const y0 = Math.min(...ys) - 30; const y1 = Math.max(...ys) + 30;
      const k = Math.min(2, width / (x1 - x0), height / (y1 - y0));
      svg.call(zoom.transform, d3.zoomIdentity.translate((width - k * (x0 + x1)) / 2, (height - k * (y0 + y1)) / 2).scale(k));
    };

    if (mode === 'entities') {
      svg.append('defs').append('marker')
        .attr('id', 'graph-arrow').attr('viewBox', '0 -5 10 10').attr('refX', 18).attr('refY', 0)
        .attr('markerWidth', 6).attr('markerHeight', 6).attr('orient', 'auto')
        .append('path').attr('class', 'graph-arrow').attr('d', 'M0,-5L10,0L0,5');
    }

    const sim = d3.forceSimulation(nodes)
      .force('link', d3.forceLink(links).id((d) => d.id).distance(mode === 'similarity' ? 80 : 60))
      .force('charge', d3.forceManyBody().strength(mode === 'similarity' ? -100 : -150))
      .force('center', d3.forceCenter(width / 2, height / 2))
      .force('collision', d3.forceCollide().radius((d) => r(d) + 2));
    this._sim = sim;

    const link = g.append('g').selectAll('line').data(links).join('line')
      .attr('class', 'graph-link')
      .attr('stroke-width', (d) => (typeof d.similarity === 'number' ? Math.max(0.75, d.similarity * 3) : 1))
      .attr('marker-end', mode === 'entities' ? 'url(#graph-arrow)' : null);
    const edgeLabel = mode === 'entities' && links.length < 200
      ? g.append('g').selectAll('text').data(links).join('text').attr('class', 'graph-elabel').attr('text-anchor', 'middle').text((d) => d.relation)
      : null;
    const node = g.append('g').selectAll('circle').data(nodes).join('circle')
      .attr('class', (d) => `graph-node cat-${slots.slot.get(d.kind) ?? 0}`)
      .attr('r', r)
      .on('click', (e, d) => { e.stopPropagation(); setQuery({ sel: this.query.sel === d.id ? '' : d.id }, { replace: true }); })
      .call(d3.drag()
        .on('start', (e, d) => { touched = true; if (!e.active) sim.alphaTarget(0.3).restart(); d.fx = d.x; d.fy = d.y; })
        .on('drag', (e, d) => { d.fx = e.x; d.fy = e.y; })
        .on('end', (e, d) => { if (!e.active) sim.alphaTarget(0); d.fx = null; d.fy = null; }));
    node.append('title').text((d) => `${d.name} (${d.kind})${d.weight ? `, ${d.weight} connections` : ''}`);
    const label = g.append('g').selectAll('text').data(nodes).join('text')
      .attr('class', 'graph-label').attr('dx', 10).attr('dy', 3)
      .text((d) => truncate(d.name, 26));

    const place = () => {
      link.attr('x1', (d) => d.source.x).attr('y1', (d) => d.source.y).attr('x2', (d) => d.target.x).attr('y2', (d) => d.target.y);
      if (edgeLabel) edgeLabel.attr('x', (d) => (d.source.x + d.target.x) / 2).attr('y', (d) => (d.source.y + d.target.y) / 2);
      node.attr('cx', (d) => d.x).attr('cy', (d) => d.y);
      label.attr('x', (d) => d.x).attr('y', (d) => d.y);
    };
    if (reducedMotion()) {
      sim.stop();
      sim.tick(300);
      place();
      fit();
    } else {
      sim.on('tick', place).on('end', fit);
    }
    this._marks = { svg, node, link, label, links };
  }

  _highlight() {
    const m = this._marks;
    if (!m) return;
    const sel = this.query.sel || '';
    const near = new Set();
    if (sel) {
      for (const l of m.links) {
        const s = typeof l.source === 'object' ? l.source.id : l.source;
        const t = typeof l.target === 'object' ? l.target.id : l.target;
        if (s === sel) near.add(t);
        if (t === sel) near.add(s);
      }
    }
    m.svg.classed('has-sel', !!sel);
    m.node.classed('is-sel', (d) => d.id === sel).classed('is-near', (d) => near.has(d.id));
    m.label.classed('is-on', (d) => d.id === sel || near.has(d.id));
    m.link.classed('is-on', (d) => d.source.id === sel || d.target.id === sel);
  }

  _controls() {
    const q = this.query;
    const mode = this._mode;
    const submit = (e) => {
      e.preventDefault();
      const f = new FormData(e.target);
      setQuery({ limit: f.get('limit'), threshold: f.get('threshold') || '', sel: '' });
    };
    return html`<form class="card card-pad" @submit=${submit} aria-label="What to draw">
      <div class="row">
        <label for="g-mode" class="lbl">Show</label>
        <select id="g-mode" class="in" @change=${(e) => setQuery({ mode: e.target.value === 'similarity' ? 'similarity' : '', limit: '', threshold: '', sel: '' })}>
          <option value="" ?selected=${mode === 'entities'}>entities and their relations</option>
          <option value="similarity" ?selected=${mode === 'similarity'}>memories joined by similarity</option>
        </select>
        <label for="g-proj" class="lbl">Project</label>
        <select id="g-proj" class="in" @change=${(e) => setQuery({ project: e.target.value, sel: '' })}>
          <option value="" ?selected=${!q.project}>all projects</option>
          ${(this.projects.data || []).map((p) => html`<option value=${p.name} ?selected=${p.name === q.project}>${p.name}</option>`)}
          ${q.project && !(this.projects.data || []).some((p) => p.name === q.project) ? html`<option value=${q.project} selected>${q.project}</option>` : nothing}
        </select>
        <label for="g-size" class="lbl">Size by</label>
        <select id="g-size" class="in" @change=${(e) => setQuery({ size: e.target.value }, { replace: true })}>
          <option value="" ?selected=${q.size !== 'access'}>connections</option>
          <option value="access" ?selected=${q.size === 'access'}>times recalled</option>
        </select>
      </div>
      <div class="row">
        <label for="g-limit" class="lbl">At most</label>
        <input id="g-limit" name="limit" class="in g-num" type="number" min="10" max="1000" step="10"
          .value=${String(clampInt(q.limit, 10, 1000, mode === 'similarity' ? 100 : 200))}>
        <span class="muted">${mode === 'similarity' ? 'memories' : 'entities, newest first'}</span>
        ${mode === 'similarity' ? html`<label for="g-thr" class="lbl">Similarity at least</label>
          <input id="g-thr" name="threshold" class="in g-num" type="number" min="0.5" max="0.99" step="0.01"
            .value=${String(clampNum(q.threshold, 0.5, 0.99, 0.75))}>` : nothing}
        <button class="btn" type="submit">Draw</button>
      </div>
    </form>`;
  }

  _selected(d) {
    const id = this.query.sel;
    if (!id) return html`<p class="muted">Pick a node in the drawing or the table to see it and its neighbours.</p>`;
    const n = d.nodes.find((x) => x.id === id);
    if (!n) return html`<p class="muted">The selected node is not in this drawing.</p>`;
    const proj = this._projectName(n.project_id);
    const open = d.mode === 'similarity'
      ? html`<a href=${href('memories', { id: n.id })}>Open in Memories</a>`
      : html`<a href=${href('entities', { name: n.name, in: proj || '' })}>Open in Entities</a>`;
    const near = d.edges.filter((e) => e.source === id || e.target === id).length;
    return html`<dl class="kv">
        <dt>Name</dt><dd class="mono">${n.name}</dd>
        <dt>Kind</dt><dd>${kindKey(d.slots, n.kind)}</dd>
        ${d.mode === 'entities' ? html`<dt>Project</dt><dd>${proj ? html`<span class="mono">${proj}</span>` : html`<span class="muted">none</span>`}</dd>` : nothing}
        <dt>Edges shown</dt><dd>${near}</dd>
        <dt>Recalled</dt><dd>${count(n.access_count || 0)} times${d.mode === 'entities' ? ' (its linked memories, summed)' : ''}</dd>
        <dt>Last recalled</dt><dd>${when(n.last_accessed)}</dd>
        ${n.content_preview ? html`<dt>Starts</dt><dd>${n.content_preview}</dd>` : nothing}
      </dl>
      <div class="row">${open}<button class="btn" type="button" @click=${() => setQuery({ sel: '' }, { replace: true })}>Clear selection</button></div>`;
  }

  _tables(d) {
    const name = new Map(d.nodes.map((n) => [n.id, n.name]));
    const sel = this.query.sel || '';
    return html`<details class="card graph-tables">
      <summary class="card-pad strong">The same as tables: ${count(d.nodes.length)} nodes, ${count(d.edges.length)} edges</summary>
      <div class="col">
        <h3 class="lbl card-pad">Nodes</h3>
        ${dataTable({
          label: 'Nodes',
          rows: d.nodes,
          rowHeader: 0,
          selected: (n) => n.id === sel,
          columns: [
            { label: 'Name', cell: (n) => html`<button class="linkbtn mono" type="button" aria-pressed=${String(n.id === sel)}
              @click=${() => setQuery({ sel: n.id === sel ? '' : n.id }, { replace: true })}>${truncate(n.name, 80)}</button>` },
            { label: 'Kind', cell: (n) => kindKey(d.slots, n.kind) },
            { label: 'Edges', cls: 'c-num', cell: (n) => count(n.weight || d.edges.filter((e) => e.source === n.id || e.target === n.id).length) },
            { label: 'Recalled', cls: 'c-num', cell: (n) => count(n.access_count || 0) },
          ],
        })}
        <h3 class="lbl card-pad">Edges</h3>
        ${dataTable({
          label: 'Edges',
          rows: d.edges,
          empty: 'No edges among these nodes.',
          columns: [
            { label: 'From', cell: (e) => html`<span class="mono">${truncate(name.get(e.source), 60)}</span>` },
            { label: d.mode === 'similarity' ? 'Similarity' : 'Relation', cell: (e) => (d.mode === 'similarity' ? e.similarity : e.relation) },
            { label: 'To', cell: (e) => html`<span class="mono">${truncate(name.get(e.target), 60)}</span>` },
          ],
        })}
      </div>
    </details>`;
  }

  _view(d) {
    if (!d.nodes.length) {
      this._marks = null;
      return html`<section class="card">${empty(d.mode === 'similarity'
        ? 'No memory pairs here are that alike. Lower the similarity, or pick another project.'
        : 'No entities here to draw. Pick another project, or let the agents track some first.')}</section>`;
    }
    const rels = Object.entries(d.stats.relations || {}).sort((a, b) => b[1] - a[1]).slice(0, 5);
    return html`
      <div class="row small muted">
        <span>${count(d.nodes.length)} nodes, ${count(d.edges.length)} edges${d.mode === 'similarity' ? `, similarity at least ${d.stats.threshold ?? ''}` : ''}.</span>
        ${rels.length ? html`<span>Most common relations: ${rels.map(([k, n]) => `${k} (${n})`).join(', ')}</span>` : nothing}
      </div>
      <div class="split">
        <section class="card pane-main" aria-label="Drawing">
          <div class="card-pad">
            <h2 class="sr" id="g-legend-h">Colour key: node kinds</h2>
            <ul class="legend small" aria-labelledby="g-legend-h">${d.slots.legend.map((k) => html`<li>
              <span class="swatch cat-${k.slot}" aria-hidden="true"></span><span>${k.kind}</span> <span class="faint">${count(k.count)}</span></li>`)}
            </ul>
          </div>
          <div class="graph-canvas"></div>
          <div class="card-foot"><span>Drag to pan, scroll or pinch to zoom, drag a node to move it, click one to select it.</span></div>
        </section>
        <section class="card pane-side" aria-labelledby="g-sel-h">
          <div class="card-head"><h2 id="g-sel-h">Selected</h2></div>
          <div class="card-pad" aria-live="polite">${this._selected(d)}</div>
        </section>
      </div>
      ${this._tables(d)}`;
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Graph</h1><span class="muted">${this._mode === 'similarity' ? 'Memories joined where their meanings are close' : 'Entities and the relations between them'}</span></div>
      ${this._controls()}
      ${resourceView(this.graph, (d) => this._view(d), { label: 'Reading the graph' })}
    </div>`;
  }
}

customElements.define('ep-graph', EpGraph);
