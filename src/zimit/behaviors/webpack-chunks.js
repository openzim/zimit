/*
 * Capture webpack chunks that a plain page visit never requests.
 *
 * A crawl only ever loads each page as a fresh document. On a code-split site
 * that captures exactly the chunks a document load needs, and silently misses
 * every chunk reached only through a lazy `import()` fired during *client-side*
 * navigation -- those 404 on replay.
 *
 * On Gatsby this is not a graceful degradation. `gatsby-plugin-image` lazily
 * imports an IntersectionObserver helper when an image mounts client-side; the
 * resulting `ChunkLoadError` is caught by Gatsby's own stale-deploy recovery
 * handler, which does `window.location.pathname = <previous route>` -- so the
 * target page paints and then the viewer is thrown back to the page they came
 * from, and every in-site link looks broken even though the target page's HTML
 * is in the ZIM. See openzim/zimit#621.
 *
 * This asks the crawler to fetch every chunk webpack knows about, so the whole
 * chunk graph lands in the WARC. On a site with no webpack runtime it is a
 * silent no-op.
 */
class WebpackChunkWarmer {
  static id = "WebpackChunkWarmer";

  /* Never fetch more than this many URLs from one page, as a stop-gap against a
   * pathological chunk map. Real builds are in the tens. */
  static MAX_URLS = 500;

  /* How long to wait for a webpack runtime to show up after page load. Gatsby
   * and friends load their runtime from an `async` script, so it can register
   * after the `load` event. */
  static WEBPACK_TIMEOUT_MS = 10000;

  /*
   * Deliberately always false: this behavior must never be *selected*.
   *
   * `BehaviorManager.selectMainBehavior()` runs only the FIRST site-specific
   * behavior whose `isMatch()` returns true, and skips Autoscroll entirely when
   * one matches. A behavior that matched broadly would therefore shadow both
   * the user's own `--custom-behaviors` script and Autoscroll on every page of
   * every webpack site -- a bad trade for some extra fetches.
   *
   * So the work is kicked off from the static initializer at the bottom of this
   * class instead, which runs when `__bx_behaviors.load()` evaluates this file,
   * once per document, regardless of which behavior is selected. This behavior
   * is purely additive: it only ever issues extra fetches.
   */
  static isMatch() {
    return false;
  }

  static init() {
    return {};
  }

  /* Never called, since isMatch() is always false. Present because
   * `__bx_behaviors.load()` only accepts a behavior class. */
  async *run() {}

  static log(msg, type = "info") {
    try {
      if (typeof self.__bx_log === "function") {
        self.__bx_log({ data: `[${WebpackChunkWarmer.id}] ${msg}`, type });
      }
    } catch (e) {
      /* logging must never break a crawl */
    }
  }

  /*
   * Get hold of `__webpack_require__` without depending on any minified name.
   *
   * webpack 5 exposes its chunk-loading array as `window.webpackChunk<name>`
   * and hands the runtime to the third element of anything pushed onto it. The
   * pushed entry declares a chunk id nothing references and no modules, so it
   * is inert.
   */
  static webpackRequire() {
    let key;
    try {
      key = Object.keys(self).find(
        (k) => k.startsWith("webpackChunk") && Array.isArray(self[k])
      );
    } catch (e) {
      return null;
    }
    if (!key) {
      return null;
    }
    let req = null;
    try {
      self[key].push([["__bx_probe_" + Date.now()], {}, (r) => (req = r)]);
    } catch (e) {
      return null;
    }
    return req && typeof req.u === "function" ? req : null;
  }

  /*
   * The complete set of chunk ids.
   *
   * `__webpack_require__.u` is a small function holding an {id: "name"} map and
   * an {id: "contenthash"} map; the union of their integer keys is every chunk
   * in the build. Reading them off the function source stays correct across
   * rebuilds, where scraping the runtime bundle by filename would not.
   */
  static chunkIds(req) {
    const ids = new Set();
    try {
      for (const m of String(req.u).matchAll(/(\d+)\s*:\s*"/g)) {
        ids.add(Number(m[1]));
      }
    } catch (e) {
      /* unexpected runtime shape, fall through to an empty set */
    }
    return [...ids];
  }

  static chunkUrls(req) {
    const base = typeof req.p === "string" ? req.p : "";
    const urls = new Set();
    const add = (name) => {
      /* An id present in the name map but not the hash map yields
       * "<name>-undefined.js" -- that chunk has no file of that kind (CSS-only
       * chunks do this), so don't ask for a URL guaranteed to 404. */
      if (!name || name.includes("undefined")) {
        return;
      }
      try {
        const url = new URL(base + name, self.location.href);
        if (url.protocol === "http:" || url.protocol === "https:") {
          urls.add(url.href);
        }
      } catch (e) {
        /* unusable publicPath for this entry */
      }
    };
    for (const id of WebpackChunkWarmer.chunkIds(req)) {
      try {
        add(req.u(id));
      } catch (e) {
        /* not a JS chunk */
      }
      if (typeof req.miniCssF === "function") {
        try {
          add(req.miniCssF(id));
        } catch (e) {
          /* not a CSS chunk */
        }
      }
    }
    return [...urls];
  }

  /*
   * Deliberately fetch, never `__webpack_require__.e(id)`.
   *
   * `.e()` runs webpack's real chunk loader, so any chunk that 404s raises
   * exactly the ChunkLoadError this file exists to prevent -- which on Gatsby
   * navigates the crawler off the page mid-crawl. Nothing needs to execute; we
   * only want the bytes in the WARC.
   *
   * `__bx_fetch` hands the URL to the crawler's recorder, which fetches it
   * outside the page, skips duplicates crawl-wide, and is drained before the
   * WARC is flushed. It is unavailable in dry runs and in some contexts, hence
   * the in-page fallback, which the recorder picks up like any other request.
   */
  static async fetchOne(url) {
    try {
      if (typeof self.__bx_fetch === "function") {
        await self.__bx_fetch(url);
      } else {
        await fetch(url);
      }
      return true;
    } catch (e) {
      return false;
    }
  }

  static async waitForWebpack() {
    const deadline = Date.now() + WebpackChunkWarmer.WEBPACK_TIMEOUT_MS;
    for (;;) {
      const req = WebpackChunkWarmer.webpackRequire();
      if (req || Date.now() >= deadline) {
        return req;
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
  }

  static async warm() {
    const req = await WebpackChunkWarmer.waitForWebpack();
    if (!req) {
      return; /* not a webpack page: stay quiet, this runs on every page */
    }

    let urls = WebpackChunkWarmer.chunkUrls(req);
    if (!urls.length) {
      return;
    }
    if (urls.length > WebpackChunkWarmer.MAX_URLS) {
      WebpackChunkWarmer.log(
        `${urls.length} chunks found, capping at ${WebpackChunkWarmer.MAX_URLS}`,
        "warn"
      );
      urls = urls.slice(0, WebpackChunkWarmer.MAX_URLS);
    }

    let errors = 0;
    for (const url of urls) {
      if (!(await WebpackChunkWarmer.fetchOne(url))) {
        errors++;
      }
    }
    /* The recorder reports neither hits nor misses back to the page, so this
     * counts URLs handed over, not bytes captured -- check the recorder's own
     * logs for that. */
    WebpackChunkWarmer.log(
      `Requested capture of ${urls.length} webpack chunks` +
        (errors ? `, ${errors} could not be requested` : "")
    );
  }

  static schedule() {
    const start = () => {
      WebpackChunkWarmer.warm().catch(() => {
        /* never let this reject: an unhandled rejection in the page is exactly
         * the kind of thing some frameworks react badly to */
      });
    };
    if (document.readyState === "complete") {
      start();
    } else {
      self.addEventListener("load", start, { once: true });
    }
  }

  static {
    WebpackChunkWarmer.schedule();
  }
}
