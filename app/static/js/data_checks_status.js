/* Data checks page: while a check runs in the background, ask the server
 * whether it is done. Done within about a second of the page loading: the
 * page reloads itself (the user hasn't had time to do anything on it yet).
 * Done later: the banner says so, with a link to show the new results, and
 * the page isn't reloaded under the user's feet.
 */
(function () {
  var QUICK_MS = 1500;   // done this soon after loading: reload at once
  var FIRST_MS = 400;    // first questions come quickly…
  var LATER_MS = 3000;   // …then every few seconds
  var GIVE_UP_MS = 10 * 60 * 1000;

  function init() {
    var banner = document.getElementById('data-checks-running');
    if (!banner || banner.dataset.ohInited) return;
    banner.dataset.ohInited = '1';
    var url = banner.dataset.statusUrl;
    var started = Date.now();

    function done() {
      if (Date.now() - started < QUICK_MS) {
        window.location.reload();
        return;
      }
      banner.classList.remove('alert-info');
      banner.classList.add('alert-success');
      banner.querySelector('[data-running-text]').textContent = banner.dataset.doneText;
      var link = banner.querySelector('a');
      if (link) link.textContent = banner.dataset.reloadText;
    }

    function ask() {
      if (!banner.isConnected || Date.now() - started > GIVE_UP_MS) return;
      fetch(url, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (body) {
          if (body && body.status !== 'running') {
            done();
          } else {
            next();
          }
        })
        .catch(next);
    }

    function next() {
      var elapsed = Date.now() - started;
      window.setTimeout(ask, elapsed < QUICK_MS ? FIRST_MS : LATER_MS);
    }

    next();
  }

  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
