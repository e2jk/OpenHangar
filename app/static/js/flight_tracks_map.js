(function () {
  /* WeakSet guard: survives hx-boost history restore (dataset attrs are
     serialised into the sessionStorage snapshot; WeakSet references are not). */
  var _mapInited = typeof WeakSet !== 'undefined' ? new WeakSet() : null;

  // An icon (or spinner) followed by a translated label, added as text.
  function iconText(el, tag, cls, text) {
    var icon = document.createElement(tag);
    icon.className = cls;
    if (tag === 'span') icon.setAttribute('role', 'status');
    el.replaceChildren(icon, document.createTextNode(text));
  }

  function init() {
    var tracksEl = document.getElementById('tracks-data');
    if (!tracksEl) return;
    if (_mapInited ? _mapInited.has(tracksEl) : tracksEl.dataset.ohInited) return;
    if (_mapInited) _mapInited.add(tracksEl); else tracksEl.dataset.ohInited = '1';

    var data   = JSON.parse(tracksEl.textContent);
    var tracks = data.tracks;
    var camera = data.camera || [];
    var cameraPauses = data.cameraPauses || {};
    var opiKey = data.opiKey || null;

    var mapEl    = document.getElementById('tracks-map');
    var playBtn  = document.getElementById('anim-play');
    var stopBtn  = document.getElementById('anim-stop');
    var progress = document.getElementById('anim-progress');
    var pbarWrap = document.getElementById('anim-pbar-wrap');
    if (!mapEl || !playBtn) return;

    var LABEL_ANIMATE = playBtn.dataset.labelAnimate || 'Animate';
    var LABEL_REPLAY  = playBtn.dataset.labelReplay  || 'Replay';

    var pbar = document.createElement('div');
    pbar.id  = 'anim-pbar';
    if (pbarWrap) pbarWrap.appendChild(pbar);

    // Canvas, not SVG: one drawing surface for every track instead of a DOM
    // element per track — much lighter with a hundred or more of them.
    var map = L.map(mapEl, { preferCanvas: true });

    var basemap = window.ohAddBaseLayers(map, opiKey, 0.2);
    var TRACK_COLOUR = '#fffdf4', HISTORY_COLOUR = '#aebbcb', TRACK_OUTLINE = '#24272d';

    function trackOpacity(idx, total) {
      return Math.max(0.55, 0.8 - (total - 1 - idx) * 0.05);
    }

    function makeLayer(t, opacity) {
      var outline = L.geoJSON(t.geojson, {
        interactive: false, style: { color: TRACK_OUTLINE, weight: 6 }
      });
      var line = L.geoJSON(t.geojson, { style: { weight: 4 } });
      var lyr = L.featureGroup([outline, line]);
      lyr.setTrackOpacity = function (value) {
        lyr.finalOpacity = value;
        line.setStyle({ color: value >= 0.8 ? TRACK_COLOUR : HISTORY_COLOUR, opacity: value });
        outline.setStyle({ opacity: value * 0.8 });
      };
      lyr.setTrackOpacity(opacity);
      // As text: Leaflet renders a string tooltip as HTML, and the places
      // are typed by pilots.
      var label = document.createElement('span');
      label.textContent = t.date + ' ' + t.dep + '→' + t.arr;
      line.bindTooltip(label);
      line.on('mouseover', function () { line.setStyle({ color: '#3068fa', opacity: 1 }); });
      line.on('mouseout', function () { lyr.setTrackOpacity(lyr.finalOpacity); });
      line.on('click', function () { window.location.href = t.view_url; });
      return lyr;
    }

    function fitAll(bounds) {
      if (!bounds.length) { map.setView([0, 0], 2); return; }
      var combined = L.latLngBounds([]);
      bounds.forEach(function (box) { combined.extend(box); });
      map.fitBounds(combined, { padding: [20, 20] });
    }

    var allBounds = [], layerObjs = [];
    tracks.forEach(function (t, idx) {
      if (!t.geojson) return;
      var lyr = makeLayer(t, trackOpacity(idx, tracks.length));
      var b = lyr.getBounds();
      if (b.isValid()) allBounds.push(b);
      layerObjs.push(lyr);
    });
    fitAll(allBounds);
    layerObjs.forEach(function (l) { l.addTo(map); });

    var animTimer = null, animRaf = null, animDrawLayer = null;
    var tileReady = null;
    var animIdx = 0, animLayers = [], cameraKey = null;
    // About half a minute in all, however many tracks: 600 ms per track for
    // a few dozen, down to 150 ms each from 200 tracks on.
    var STEP_MS = Math.max(150, Math.min(600, Math.round(30000 / Math.max(tracks.length, 1))));
    var DRAW_MS = Math.round(STEP_MS / 2), PAUSE_MS = STEP_MS - DRAW_MS;
    var MIN_PRE_DRAW_MS = 250, MAX_TILE_WAIT_MS = 900;

    function extractLatLngs(geojson) {
      var pts = [];
      function fromGeom(g) {
        if (!g) return;
        if (g.type === 'LineString') {
          g.coordinates.forEach(function (c) { pts.push([c[1], c[0]]); });
        } else if (g.type === 'MultiLineString') {
          g.coordinates.forEach(function (seg) { seg.forEach(function (c) { pts.push([c[1], c[0]]); }); });
        } else if (g.type === 'Feature') {
          fromGeom(g.geometry);
        } else if (g.type === 'FeatureCollection') {
          (g.features || []).forEach(fromGeom);
        }
      }
      fromGeom(geojson);
      return pts;
    }

    function pointsOf(t) {
      if (!t._pts) t._pts = extractLatLngs(t.geojson);
      return t._pts;
    }

    function fitCamera(view) {
      var key = view.join(',');
      if (key === cameraKey) return;
      cameraKey = key;
      // Geographic jumps are cuts, so the next track is visible from its first point.
      map.fitBounds([[view[1], view[0]], [view[3], view[2]]], {
        padding: [20, 20], animate: false
      });
    }

    function cancelTileWait() {
      if (tileReady) {
        basemap.off('load', tileReady);
        tileReady = null;
      }
    }

    function drawWhenTilesReady(draw) {
      var started = performance.now();
      function scheduleDraw() {
        clearTimeout(animTimer);
        cancelTileWait();
        animTimer = setTimeout(function () {
          if (tracksEl.isConnected) draw();
        }, Math.max(0, MIN_PRE_DRAW_MS - (performance.now() - started)));
      }
      if (!basemap || !basemap.isLoading()) { scheduleDraw(); return; }
      tileReady = scheduleDraw;
      basemap.once('load', tileReady);
      animTimer = setTimeout(tileReady, MAX_TILE_WAIT_MS);
    }

    function animClear() {
      clearTimeout(animTimer);
      cancelTileWait();
      if (animRaf !== null) { cancelAnimationFrame(animRaf); animRaf = null; }
      if (animDrawLayer) { animDrawLayer.remove(); animDrawLayer = null; }
      animLayers.forEach(function (l) { l.remove(); });
      animLayers = []; animIdx = 0; cameraKey = null;
      if (pbar) pbar.style.width = '0%';
    }

    // Only the most recent tracks fade a little more at each step; older
    // ones are already at the lowest opacity (see trackOpacity).
    var FADING = 12;
    function applyAnimOpacities() {
      var n = animLayers.length;
      for (var i = Math.max(0, n - FADING); i < n; i++) {
        var l = animLayers[i], op = trackOpacity(i, n);
        if (l.finalOpacity !== op) l.setTrackOpacity(op);
      }
    }

    function animStep() {
      if (!tracksEl.isConnected) return;
      if (animIdx >= tracks.length) {
        fitAll(allBounds);
        iconText(playBtn, 'i', 'bi bi-arrow-counterclockwise me-1', LABEL_REPLAY);
        playBtn.classList.remove('d-none');
        stopBtn.classList.add('d-none');
        if (progress) progress.textContent = tracks.length + ' / ' + tracks.length;
        return;
      }
      var t = tracks[animIdx];
      var view = camera[animIdx];
      var regionalPause = cameraPauses[animIdx] || 0;
      animIdx++;
      if (progress) progress.textContent = animIdx + ' / ' + tracks.length;
      if (pbar) pbar.style.width = (animIdx / tracks.length * 100) + '%';

      if (!t.geojson) { animTimer = setTimeout(animStep, STEP_MS); return; }

      var pts = pointsOf(t);
      if (view) fitCamera(view);
      else if (pts.length >= 2) fitAll([L.latLngBounds(pts)]);

      if (pts.length < 2) {
        var lyrD = makeLayer(t, 1.0);
        lyrD.addTo(map); animLayers.push(lyrD); applyAnimOpacities();
        animTimer = setTimeout(animStep, STEP_MS); return;
      }

      var outline = L.polyline([pts[0]], {
        interactive: false, color: TRACK_OUTLINE, weight: 6, opacity: 0.8
      });
      var line = L.polyline([pts[0]], { color: TRACK_COLOUR, weight: 4, opacity: 1 });
      animDrawLayer = L.layerGroup([outline, line]).addTo(map);
      var drawStart = null;

      function drawFrame(ts) {
        if (drawStart === null) drawStart = ts;
        var frac = Math.min((ts - drawStart) / DRAW_MS, 1.0);
        var drawn = pts.slice(0, Math.max(2, Math.round(frac * pts.length)));
        outline.setLatLngs(drawn);
        line.setLatLngs(drawn);
        if (frac < 1.0) {
          animRaf = requestAnimationFrame(drawFrame);
        } else {
          animRaf = null;
          var lyr = makeLayer(t, 1.0);
          lyr.addTo(map);
          animDrawLayer.remove(); animDrawLayer = null;
          animLayers.push(lyr); applyAnimOpacities();
          animTimer = setTimeout(animStep, PAUSE_MS + regionalPause);
        }
      }
      drawWhenTilesReady(function () { animRaf = requestAnimationFrame(drawFrame); });
    }

    function animStart() {
      layerObjs.forEach(function (l) { l.remove(); });
      animClear();
      playBtn.classList.add('d-none');
      stopBtn.classList.remove('d-none');
      if (progress) { progress.classList.remove('d-none'); progress.textContent = '0 / ' + tracks.length; }
      if (pbarWrap) pbarWrap.classList.remove('d-none');
      var dashWrap = document.querySelector('.dash-tracks-map-wrap');
      var panel = mapEl.closest('.dash-panel') || mapEl.closest('.ac-form-card') || mapEl.parentElement;
      var mapOffsetInPanel = mapEl.getBoundingClientRect().top - panel.getBoundingClientRect().top;
      mapEl.style.height = (window.innerHeight - mapOffsetInPanel - 32) + 'px';
      if (dashWrap) dashWrap.classList.add('dash-map-animating');
      map.invalidateSize();
      panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
      var firstView = camera.find(function (view) { return view; });
      if (firstView) fitCamera(firstView);
      else fitAll(allBounds);
      animTimer = setTimeout(animStep, 700);
    }

    function animStop() {
      clearTimeout(animTimer);
      cancelTileWait();
      if (animRaf !== null) { cancelAnimationFrame(animRaf); animRaf = null; }
      if (animDrawLayer) { animDrawLayer.remove(); animDrawLayer = null; }
      animLayers.forEach(function (l) { l.remove(); });
      layerObjs.forEach(function (l) { l.addTo(map); });
      fitAll(allBounds);
      iconText(playBtn, 'i', 'bi bi-play-fill me-1', LABEL_ANIMATE);
      playBtn.classList.remove('d-none');
      stopBtn.classList.add('d-none');
      if (progress) { progress.classList.add('d-none'); }
      if (pbarWrap) pbarWrap.classList.add('d-none');
      animIdx = 0;
    }

    playBtn.addEventListener('click', animStart);
    stopBtn.addEventListener('click', animStop);

    var gifBtn = document.getElementById('gif-export-trigger-btn');
    if (gifBtn && gifBtn.dataset.gifUrl) {
      var gifBaseUrl  = gifBtn.dataset.gifUrl;
      var LABEL_EXPORTING = gifBtn.dataset.labelExporting || 'Export GIF…';
      var modalExport = document.getElementById('gif-modal-export-btn');
      var modalExportAll = document.getElementById('gif-modal-export-all-btn');
      var origHtml    = gifBtn.innerHTML;

      /* Fetches one GIF variant and triggers a browser download of the blob.
       * Returns a Promise so callers can sequence multiple downloads. */
      function fetchAndDownload(url) {
        return fetch(url)
          .then(function (r) {
            var cd = r.headers.get('Content-Disposition') || '';
            var m = cd.match(/filename="([^"]+)"/);
            var filename = m ? m[1] : 'tracks.gif';
            return r.blob().then(function (blob) { return { blob: blob, filename: filename }; });
          })
          .then(function (data) {
            var blobUrl = URL.createObjectURL(data.blob);
            var a = document.createElement('a');
            a.href = blobUrl; a.download = data.filename;
            document.body.appendChild(a); a.click(); document.body.removeChild(a);
            setTimeout(function () { URL.revokeObjectURL(blobUrl); }, 1000);
          });
      }

      function gifFetch(url) {
        iconText(gifBtn, 'span', 'spinner-border spinner-border-sm me-1', LABEL_EXPORTING);
        gifBtn.classList.add('disabled');
        gifBtn.setAttribute('aria-disabled', 'true');
        var restore = function () {
          gifBtn.innerHTML = origHtml;
          gifBtn.classList.remove('disabled');
          gifBtn.removeAttribute('aria-disabled');
        };
        fetchAndDownload(url).then(restore).catch(restore);
      }

      if (modalExport) {
        modalExport.addEventListener('click', function () {
          var orientEl = document.querySelector('[name="gif-orientation"]:checked');
          var qualEl   = document.querySelector('[name="gif-quality"]:checked');
          var orient   = orientEl ? orientEl.value : 'landscape';
          var qual     = qualEl   ? qualEl.value   : 'hires';
          var url = gifBaseUrl + '?orientation=' + encodeURIComponent(orient)
                               + '&quality='     + encodeURIComponent(qual);
          var modalEl = document.getElementById('gifExportModal');
          if (modalEl && typeof bootstrap !== 'undefined') {
            var bsModal = bootstrap.Modal.getInstance(modalEl);
            if (bsModal) bsModal.hide();
          }
          gifFetch(url);
        });
      }

      /* "Download all formats" — sequential (not parallel) fetch/download of
       * all four orientation x quality combinations, so the browser doesn't
       * choke on four simultaneous high-res GIF renders. */
      var GIF_ALL_VARIANTS = [
        { orientation: 'landscape', quality: 'lores' },
        { orientation: 'portrait',  quality: 'lores' },
        { orientation: 'landscape', quality: 'hires' },
        { orientation: 'portrait',  quality: 'hires' }
      ];

      if (modalExportAll) {
        var LABEL_GENERATING = modalExportAll.dataset.labelGenerating || 'Generating {i} / {n}…';
        var origAllHtml = modalExportAll.innerHTML;

        modalExportAll.addEventListener('click', function () {
          modalExportAll.classList.add('disabled');
          modalExportAll.setAttribute('aria-disabled', 'true');
          var i = 0;
          function next() {
            if (i >= GIF_ALL_VARIANTS.length) {
              modalExportAll.innerHTML = origAllHtml;
              modalExportAll.classList.remove('disabled');
              modalExportAll.removeAttribute('aria-disabled');
              return;
            }
            i += 1;
            var label = LABEL_GENERATING.replace('{i}', i).replace('{n}', GIF_ALL_VARIANTS.length);
            iconText(modalExportAll, 'span', 'spinner-border spinner-border-sm me-1', label);
            var v = GIF_ALL_VARIANTS[i - 1];
            var url = gifBaseUrl + '?orientation=' + encodeURIComponent(v.orientation)
                                 + '&quality='     + encodeURIComponent(v.quality);
            fetchAndDownload(url).then(next).catch(next);
          }
          next();
        });
      }
    }
  }
  // Leaflet is loaded only for pages with this map (leaflet_loader.js).
  var start = window.ohLeaflet.when('#tracks-map', init);
  document.addEventListener('DOMContentLoaded', start);
  document.addEventListener('htmx:afterSettle', start);
  document.addEventListener('htmx:historyRestore', start);
})();
