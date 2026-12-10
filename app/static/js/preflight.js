(function () {
  function init() {
    var check = document.getElementById('preflight-check');
    if (!check || check.dataset.ohInited) return;
    check.dataset.ohInited = '1';
    var warning = document.getElementById('preflight-borderline-warning');
    function updateWarning() {
      warning.hidden = check.querySelectorAll('input[value="borderline"]:checked').length < 2;
    }
    check.addEventListener('change', updateWarning);
    updateWarning();
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
