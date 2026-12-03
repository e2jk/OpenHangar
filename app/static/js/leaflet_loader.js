/* Leaflet (JS + CSS) only on pages that show a map (#681): it is about a
 * third of the script time of a page load on a slow phone, and most pages
 * have no map.
 *
 * A map script starts with
 *     var start = window.ohLeaflet.when('#my-map', init);
 * and registers `start` where it registered `init` (DOMContentLoaded,
 * htmx:afterSettle, …): `init` then runs once Leaflet is there, and only
 * when the page has an element matching the selector. `window.ohLeaflet(fn)`
 * runs `fn` once Leaflet is loaded, for a map drawn later (e.g. after a
 * file is chosen).
 *
 * The files are added to <head>, which hx-boost keeps across navigations,
 * so they load once per tab. The script tag carries this tag's nonce: the
 * Content-Security-Policy allows only scripts with the page's nonce. */
(function () {
  var me = document.currentScript;
  var nonce = me.nonce || me.getAttribute('nonce');
  var waiting = null;

  function load(fn) {
    if (waiting) { waiting.push(fn); return; }
    if (window.L) { fn(); return; }
    waiting = [fn];
    // The maps start once both are in: Leaflet's layout comes from its CSS.
    var pending = 2;
    function ready() {
      if (--pending || !waiting) return;
      var queued = waiting;
      waiting = null;
      queued.forEach(function (queuedFn) { queuedFn(); });
    }
    if (!document.querySelector('link[data-oh-leaflet]')) {
      var css = document.createElement('link');
      css.rel = 'stylesheet';
      css.href = me.dataset.css;
      css.dataset.ohLeaflet = '1';
      css.onload = css.onerror = ready;
      document.head.appendChild(css);
    } else {
      pending--;
    }
    var js = document.createElement('script');
    js.nonce = nonce;
    js.src = me.dataset.js;
    js.onload = ready;
    // Offline without a cached copy, or blocked: the maps stay empty, the
    // rest of the page works. A later page tries again.
    js.onerror = function () {
      waiting = null;
      js.remove();
    };
    document.head.appendChild(js);
  }

  load.when = function (selector, init) {
    return function () {
      if (document.querySelector(selector)) load(init);
    };
  };

  window.ohLeaflet = load;
})();
