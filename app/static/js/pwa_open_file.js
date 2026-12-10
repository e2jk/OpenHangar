(function () {
  var file = null;
  var pending = null;

  function kindsFor(name) {
    var extension = name.toLowerCase().split('.').pop();
    if (extension === 'csv') return ['gps', 'sheet'];
    if (['gpx', 'kml', 'bin'].includes(extension)) return ['gps'];
    if (['xlsx', 'xls'].includes(extension)) return ['sheet'];
    if (extension === 'pdf') return ['pdf'];
    if (['jpg', 'jpeg', 'png', 'webp'].includes(extension)) return ['photo'];
    return [];
  }

  function showFile(root, selected) {
    file = selected;
    var name = root.querySelector('[data-file-name]');
    var error = root.querySelector('[data-file-error]');
    var kinds = kindsFor(selected.name);
    name.textContent = selected.name;
    name.hidden = false;
    root.querySelector('[data-file-waiting]').hidden = true;
    var choices = Array.from(root.querySelectorAll('[data-file-kind]'));
    var available = choices.filter(function (choice) { return kinds.includes(choice.dataset.fileKind); });
    choices.forEach(function (choice) {
      var onlyChoice = available.length === 1 && available[0] === choice;
      choice.classList.toggle('d-none', available.length > 0 && !available.includes(choice));
      choice.classList.toggle('btn-ac-primary', onlyChoice);
      choice.classList.toggle('btn-ac-ghost', !onlyChoice);
    });
    error.hidden = available.length > 0;
  }

  function init() {
    var root = document.getElementById('pwa-open-file');
    if (!root || root.dataset.ohInited) return;
    root.dataset.ohInited = '1';
    if (!window.launchQueue || typeof window.DataTransfer !== 'function') return;
    window.launchQueue.setConsumer(async function (params) {
      if (!params.files || !params.files.length || !root.isConnected) return;
      try {
        var selected = await params.files[0].getFile();
        if (root.isConnected) showFile(root, selected);
      } catch {
        if (root.isConnected) root.querySelector('[data-file-error]').hidden = false;
      }
    });
  }

  document.addEventListener('click', function (event) {
    var choice = event.target.closest('#pwa-open-file a[data-file-kind]');
    if (!choice || !file || !window.htmx || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey ||
        !kindsFor(file.name).includes(choice.dataset.fileKind)) return;
    pending = { file: file, path: choice.pathname, field: choice.dataset.fileField };
    file = null;
  }, true);

  document.addEventListener('htmx:afterSettle', function () {
    var upload = pending;
    pending = null;
    if (upload && window.location.pathname === upload.path) {
      var input = document.querySelector('input[type="file"][name="' + upload.field + '"]');
      if (input) {
        var transfer = new DataTransfer();
        transfer.items.add(upload.file);
        input.files = transfer.files;
        input.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }
    if (!document.getElementById('pwa-open-file')) file = null;
    init();
  });
  document.addEventListener('oh-offline-identity-lost', function () {
    file = null;
    pending = null;
  });
  document.addEventListener('DOMContentLoaded', init);
})();
