(function () {
  function init() {
    var root = document.getElementById('passport-discovery');
    if (!root || root.dataset.ohInited) return;
    root.dataset.ohInited = '1';
    var form = document.getElementById('passport-discovery-form');
    var sourceOptions = form.querySelectorAll('input[name="source"]');
    var sourceCards = form.querySelectorAll('[data-discovery-source]');
    var landingFilter = document.getElementById('discovery-landing-filter');
    var collectionLandingSlot = document.getElementById('discovery-collection-landing-slot');
    var sharedLandingSlot = document.getElementById('discovery-shared-landing-slot');
    function syncSourceCards() {
      var selectedSource = form.querySelector('input[name="source"]:checked');
      if (!selectedSource) return;
      sourceCards.forEach(function (card) {
        var inactive = selectedSource.value !== 'both' &&
          selectedSource.value !== card.dataset.discoverySource;
        card.hidden = inactive;
        card.querySelector('fieldset').disabled = inactive;
      });
      // This filter applies to both sources. Keep the same checkbox value
      // when moving it next to the place-visit filter or back out of the card.
      var useCollectionSlot = collectionLandingSlot && selectedSource.value !== 'passports';
      var landingSlot = useCollectionSlot ? collectionLandingSlot : sharedLandingSlot;
      if (landingFilter.parentElement !== landingSlot) landingSlot.appendChild(landingFilter);
      sharedLandingSlot.hidden = Boolean(useCollectionSlot);
    }
    sourceOptions.forEach(function (option) {
      option.addEventListener('change', syncSourceCards);
    });
    syncSourceCards();
    var origin = document.getElementById('discovery-origin');
    var originReference = document.getElementById('discovery-origin-key');
    form.querySelectorAll('[data-discovery-origin]').forEach(function (button) {
      button.type = 'button';
      button.addEventListener('click', function () {
        origin.value = button.dataset.discoveryOrigin;
        originReference.value = button.dataset.discoveryReference;
        origin.dispatchEvent(new CustomEvent('airport-ac:selected', {
          detail: { code: origin.value, reference: originReference.value, name: button.dataset.discoveryName }
        }));
      });
    });
    var slider = document.getElementById('discovery-slider');
    var limit = document.getElementById('discovery-limit');
    var mode = document.getElementById('discovery-mode');
    var speedField = document.getElementById('discovery-speed-field');
    var limitLabel = document.getElementById('discovery-limit-label');
    var sliderLabel = document.getElementById('discovery-slider-label');
    // The slider covers a practical range for the mode (nm or minutes); the
    // number field still accepts larger values, pinning the slider at its end.
    function setSliderRange() {
      var timed = mode.value === 'time';
      slider.max = timed ? slider.dataset.maxTime : slider.dataset.maxDistance;
      speedField.hidden = !timed;
      limitLabel.textContent = timed ? limitLabel.dataset.time : limitLabel.dataset.distance;
      sliderLabel.textContent = timed ? sliderLabel.dataset.time : sliderLabel.dataset.distance;
      slider.value = limit.value;
    }
    slider.addEventListener('input', function () { limit.value = slider.value; });
    limit.addEventListener('input', function () { slider.value = limit.value; });
    mode.addEventListener('change', setSliderRange);
    setSliderRange();
    // The form works at once; the map waits for Leaflet (leaflet_loader.js)
    // and is skipped if the page was left in the meantime.
    window.ohLeaflet(function () { if (root.isConnected) drawMap(); });
    function drawMap() {
    var data = JSON.parse(root.dataset.map);
    var map = L.map('passport-discovery-map', { zoomAnimation: false, fadeAnimation: false, markerZoomAnimation: false }).setView([50.5, 5], 5);
    window.ohAddBaseLayers(map, null);
    if (data.origin && data.origin.latitude !== null && data.origin.longitude !== null) {
      var point = [data.origin.latitude, data.origin.longitude];
      var label = document.createElement('span');
      label.textContent = data.origin.name;
      L.circleMarker(point, { radius: 9, color: '#0d6efd' }).bindTooltip(label).addTo(map);
      if (data.radius_nm !== null) {
        var circle = L.circle(point, { radius: data.radius_nm * 1852, color: '#0d6efd', fillOpacity: 0.05 }).addTo(map);
        map.fitBounds(circle.getBounds(), { padding: [20, 20], maxZoom: 12 });
      } else map.setView(point, 8);
    }
    data.fields.forEach(function (field) {
      var link = document.createElement('a');
      link.textContent = field.name + ' · ' + field.distance_nm.toFixed(1) + ' nm';
      // A same-site path built by the server for the passport target page.
      if (typeof field.url === 'string' && /^\/[^/\\]/.test(field.url)) link.href = field.url;
      L.circleMarker([field.latitude, field.longitude], { radius: 6, color: '#6c757d' }).bindPopup(link).addTo(map);
    });
    (data.places || []).forEach(function (place) {
      var link = document.createElement('a');
      link.textContent = place.name;
      if (typeof place.url === 'string' && /^\/[^/\\]/.test(place.url)) link.href = place.url;
      L.circleMarker([place.latitude, place.longitude], { radius: 5, color: '#198754' }).bindPopup(link).addTo(map);
      (place.airfields || []).forEach(function (field) {
        L.polyline([[place.latitude, place.longitude], field], { color: '#198754', weight: 1, dashArray: '4 4' }).addTo(map);
      });
    });
    function cleanup(event) {
      if (event.detail.elt === root || event.detail.elt.contains(root)) {
        map.remove();
        document.removeEventListener('htmx:beforeCleanupElement', cleanup);
      }
    }
    document.addEventListener('htmx:beforeCleanupElement', cleanup);
    }
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
