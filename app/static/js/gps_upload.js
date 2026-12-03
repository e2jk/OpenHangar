(function () {
  var _mapInited = typeof WeakSet !== 'undefined' ? new WeakSet() : null;

  function init() {
    var gpsFile = document.querySelector('[data-gps-upload-init]');
    if (!gpsFile) return;
    if (_mapInited ? _mapInited.has(gpsFile) : gpsFile.dataset.ohInited) return;
    if (_mapInited) _mapInited.add(gpsFile); else gpsFile.dataset.ohInited = '1';

    var pfx = gpsFile.dataset.prefix;
    var statusEl = document.getElementById(gpsFile.dataset.statusId);
    var helpEl = document.getElementById(gpsFile.dataset.helpId);
    var parseUrl = gpsFile.dataset.parseUrl;
    var fieldMap = JSON.parse((document.getElementById(pfx + '-field-map') || { textContent: '{}' }).textContent);
    var i18n = JSON.parse((document.getElementById(pfx + '-i18n') || { textContent: '{}' }).textContent);
    var opiKey = gpsFile.dataset.openaipKey || null;
    // An existing flight: the file is added to its GPS track on save, and
    // the flight's own data (times, route, date…) is never replaced by it.
    var existingFlight = gpsFile.dataset.existingFlight === '1';

    function hhmm(iso) {
      var m = /T(\d{2}:\d{2})/.exec(iso || '');
      return m ? m[1] : '?';
    }

    var _map = null, _layer = null;

    // The map is drawn once a track is there; Leaflet is loaded for it then
    // (leaflet_loader.js), not with the form.
    function renderMap(geojsonStr) {
      if (!geojsonStr) return;
      window.ohLeaflet(function () { drawMap(geojsonStr); });
    }

    function drawMap(geojsonStr) {
      var mapEl = document.getElementById(pfx + '-map');
      if (!mapEl || !geojsonStr) return;
      var geojson;
      try { geojson = JSON.parse(geojsonStr); } catch (e) { return; }
      mapEl.style.display = '';
      if (!_map) {
        _map = L.map(mapEl);
        window.ohAddBaseLayers(_map, opiKey);
        _layer = L.geoJSON(geojson, { style: { color: '#d526e0', weight: 3 } }).addTo(_map);
      } else {
        _layer.clearLayers().addData(geojson);
      }
      var b = _layer.getBounds();
      if (b.isValid()) _map.fitBounds(b, { padding: [16, 16] });
    }

    /* parts: a string, or an array of strings/DOM nodes. Strings are always
     * inserted as text nodes (never parsed as HTML) — server-derived values
     * (parse errors, duplicate-flight details) flow through here, so this
     * must never go through innerHTML. */
    function setStatus(ok, parts) {
      if (!statusEl) return;
      var cls = ok ? 'alert-info' : 'alert-warning';
      var icon = ok ? 'check-circle' : 'exclamation-triangle';
      var div = document.createElement('div');
      div.className = 'alert ' + cls + ' py-2 small';
      var i = document.createElement('i');
      i.className = 'bi bi-' + icon + ' me-1';
      div.appendChild(i);
      (Array.isArray(parts) ? parts : [parts]).forEach(function (part) {
        div.appendChild(part && part.nodeType ? part : document.createTextNode(String(part)));
      });
      statusEl.replaceChildren(div);
    }

    var initScript = document.getElementById(pfx + '-initial-geojson');
    var geojsonInp = document.getElementById(pfx + '-inp-geojson');
    if (initScript) {
      var initStr = initScript.textContent.trim();
      if (geojsonInp) geojsonInp.value = initStr;
      renderMap(initStr);
      if (helpEl) helpEl.style.display = 'none';
    } else if (geojsonInp && geojsonInp.value) {
      renderMap(geojsonInp.value);
      if (helpEl) helpEl.style.display = 'none';
    }

    gpsFile.addEventListener('change', function () {
      if (!gpsFile.files[0]) return;
      var fd = new FormData();
      fd.append('gps_file', gpsFile.files[0]);
      var acSelect = document.getElementById('aircraft_id');
      if (acSelect && acSelect.value) fd.append('aircraft_id', acSelect.value);
      if (statusEl) {
        var spinnerDiv = document.createElement('div');
        spinnerDiv.className = 'alert alert-secondary py-2 small';
        var spinner = document.createElement('span');
        spinner.className = 'spinner-border spinner-border-sm me-1';
        spinner.setAttribute('role', 'status');
        spinnerDiv.appendChild(spinner);
        spinnerDiv.appendChild(document.createTextNode(i18n.parsing));
        statusEl.replaceChildren(spinnerDiv);
      }
      gpsFile.disabled = true;
      fetch(parseUrl, { method: 'POST', body: fd })
        .then(function (r) { return r.json(); })
        .then(function (resp) {
          if (resp.success) {
            var d = resp.data;
            if (!existingFlight) {
              Object.keys(fieldMap).forEach(function (gpsKey) {
                var el = document.getElementById(fieldMap[gpsKey]);
                var val = d[gpsKey];
                if (el && val !== undefined && val !== null && String(val) !== '') el.value = val;
              });
            }
            var groundInp = document.getElementById(pfx + '-inp-ground-only');
            if (groundInp) groundInp.value = d.ground_only ? '1' : '';
            document.getElementById(pfx + '-inp-filename').value = d.filename || '';
            var archiveInp = document.getElementById(pfx + '-inp-archive');
            if (archiveInp) archiveInp.value = d.archive_name || '';
            document.getElementById(pfx + '-inp-device-id').value = d.device_id || '';
            document.getElementById(pfx + '-inp-block-off').value = d.block_off_utc || '';
            document.getElementById(pfx + '-inp-block-on').value = d.block_on_utc || '';
            document.getElementById(pfx + '-inp-geojson').value = d.geojson || '';
            renderMap(d.geojson || '');
            if (helpEl) helpEl.style.display = 'none';
            if (resp.suggested_aircraft_id) {
              var ac = document.getElementById('aircraft_id');
              if (ac && !ac.value) { ac.value = String(resp.suggested_aircraft_id); ac.dispatchEvent(new Event('change')); }
            }
            var parts = [existingFlight ? (i18n.readOnly || '').replace('{name}', d.filename || '') : resp.message];
            if (existingFlight) {
              var note = (d.ground_only ? i18n.addedGroundNote : i18n.addedNote) || '';
              parts.push(document.createElement('br'),
                note.replace('{start}', hhmm(d.block_off_utc)).replace('{end}', hhmm(d.block_on_utc)));
            }
            if (resp.duplicate) {
              var dup = resp.duplicate;
              var dupIcon = document.createElement('i');
              dupIcon.className = 'bi bi-exclamation-triangle me-1';
              var dupLabel = document.createElement('strong');
              dupLabel.textContent = i18n.dupLabel;
              parts.push(
                document.createElement('br'),
                dupIcon,
                dupLabel,
                ' ' + dup.dep + '→' + dup.arr + ' ' + dup.date + ' ' + i18n.exists + ' ' + i18n.review
              );
            }
            setStatus(true, parts);
          } else {
            setStatus(false, resp.error || i18n.parseError);
          }
        })
        .catch(function () { setStatus(false, i18n.parseError); })
        .finally(function () { gpsFile.disabled = false; });
    });
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
  document.addEventListener('htmx:historyRestore', init);
})();
