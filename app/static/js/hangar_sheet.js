// Hangar sheet (#666): its Print button.
(function () {
  function init() {
    var btn = document.querySelector('#hangar-sheet [data-oh-print]');
    if (!btn || btn.dataset.ohInited) return;
    btn.dataset.ohInited = '1';
    btn.addEventListener('click', function () {
      window.print();
    });
  }

  document.addEventListener('DOMContentLoaded', init);
  document.body.addEventListener('htmx:afterSettle', init);
})();
