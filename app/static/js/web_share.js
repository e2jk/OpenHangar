// Share buttons (#654): the device's share sheet via navigator.share. A
// button stays hidden where the browser can't share. Its file (a track image
// or GIF) is fetched and attached where files can be shared; otherwise, or
// if fetching it fails, the text and link are shared alone.
(function () {
  async function share(btn) {
    var data = {
      title: btn.dataset.shareTitle,
      text: btn.dataset.shareText,
      url: btn.dataset.shareUrl,
    };
    if (btn.dataset.shareFile) {
      try {
        var resp = await fetch(btn.dataset.shareFile, { credentials: 'same-origin' });
        var blob = await resp.blob();
        var file = new File([blob], btn.dataset.shareFileName || 'file', { type: blob.type });
        if (resp.ok && navigator.canShare && navigator.canShare({ files: [file] })) {
          data.files = [file];
        }
      } catch (_err) {
        // No file then: the text and link are shared on their own.
      }
    }
    try {
      await navigator.share(data);
    } catch (err) {
      if (err.name !== 'AbortError') console.warn('Share failed', err);
    }
  }

  function init() {
    if (!navigator.share) return;
    document.querySelectorAll('[data-oh-share]').forEach(function (btn) {
      if (btn.dataset.ohInited) return;
      btn.dataset.ohInited = '1';
      btn.classList.remove('d-none');
      btn.addEventListener('click', function () { share(btn); });
    });
  }

  document.addEventListener('DOMContentLoaded', init);
  document.body.addEventListener('htmx:afterSettle', init);
})();
