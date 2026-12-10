/* After an upgrade, load the next page in full.
 *
 * hx-boost swaps only the <body>: the stylesheets and scripts of the page a
 * tab was opened on stay in use however long it is kept open, so after the
 * app is upgraded such a tab shows the new pages with the old styles. Each
 * response says which version of those files it was made with (the
 * X-OpenHangar-Assets header); this page's own is in <meta name="oh-assets">.
 * When they differ, the boosted swap is dropped and the page loaded in full
 * instead, which fetches the new files: no prompt, nothing lost (a form
 * already posted isn't sent again; its result page is loaded).
 */
(function () {
  var meta = document.querySelector('meta[name="oh-assets"]');
  if (!meta) return;
  var loaded = meta.getAttribute('content');

  document.addEventListener('htmx:beforeSwap', function (evt) {
    var detail = evt.detail;
    if (!detail || !detail.boosted || !detail.xhr) return;
    var served = detail.xhr.getResponseHeader('X-OpenHangar-Assets');
    if (!served || served === loaded) return;
    detail.shouldSwap = false;
    window.location.assign(detail.xhr.responseURL || detail.pathInfo.requestPath);
  });
})();
