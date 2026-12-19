// SPDX-License-Identifier: MIT
// Base class for pages, and the loading/error/ok holder they share.
import { LitElement } from './vendor/lit-core.min.js';
import { isAbort } from './api.js';

/**
 * A page is a custom element in the light DOM (so styles.css applies).
 * The shell sets:
 *   query  the address's query string as an object; a new object on each change
 *   me     /api/whoami's answer, or null if it could not be read
 * Use this.signal for every request so leaving the page cancels them, and
 * this.every() for polling so the timer dies with the page.
 */
export class EpPage extends LitElement {
  static properties = {
    query: { attribute: false },
    me: { attribute: false },
  };

  constructor() {
    super();
    this.query = {};
    this.me = null;
    this._timers = [];
    this._ac = new AbortController();
  }

  createRenderRoot() { return this; }

  connectedCallback() {
    super.connectedCallback();
    if (this._ac.signal.aborted) this._ac = new AbortController();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this._ac.abort();
    this._timers.forEach(clearInterval);
    this._timers = [];
  }

  get signal() { return this._ac.signal; }

  /** Run fn every ms while the tab is visible, until the page is left. */
  every(ms, fn) {
    this._timers.push(setInterval(() => { if (!document.hidden) fn(); }, ms));
  }
}

/**
 * One piece of server data and its state: 'idle' | 'loading' | 'ok' | 'error'.
 *   this.threads = new Resource(this);
 *   this.threads.load(() => api('/api/...', {signal: this.signal}));
 * and in render(): resourceView(this.threads, (data) => html`...`) from ui.js.
 * A newer load() wins over an older one that answers late.
 */
export class Resource {
  constructor(host) {
    this.host = host;
    this.state = 'idle';
    this.data = null;
    this.error = null;
    this._seq = 0;
    this._fn = null;
  }

  /** quiet: keep showing the data already there while reloading (polling). */
  async load(fn, { quiet = false } = {}) {
    const seq = ++this._seq;
    this._fn = fn;
    const keep = quiet && this.state === 'ok';
    if (!keep) {
      this.state = 'loading';
      this.host.requestUpdate();
    }
    try {
      const data = await fn();
      if (seq !== this._seq) return;
      this.data = data;
      this.error = null;
      this.state = 'ok';
    } catch (e) {
      if (isAbort(e) || seq !== this._seq) return;
      if (keep) return;           // a failed background refresh leaves the last good data
      this.error = e;
      this.state = 'error';
    }
    this.host.requestUpdate();
  }

  reload(opts) { return this._fn ? this.load(this._fn, opts) : undefined; }
}
