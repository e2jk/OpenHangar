(function () {
  function init() {
    var acSelect = document.getElementById('aircraft_id');
    if (!acSelect || acSelect.dataset.ohFlightFormInited) return;
    acSelect.dataset.ohFlightFormInited = '1';

    var form = document.getElementById('flight-form');
    var editMode = !!(form && form.dataset.editMode === 'true');
    var pilotNameHint = form ? (form.dataset.pilotNameHint || '') : '';
    var otherHidden = document.getElementById('other_aircraft_hidden');
    var otherFields = document.getElementById('other-aircraft-fields');
    var otherWarning = document.getElementById('other-aircraft-warning');
    var acLogSection = document.getElementById('aircraft-log-section');
    var pilotLogSection = document.getElementById('pilot-log-section');
    var pilotRoleNoneOpt = document.getElementById('pilot-role-none-option');

    function isOtherAircraft() { return acSelect.value === 'other'; }
    function hasManagedAircraft() {
      // Not-yet-decided (blank dropdown) counts as "managed" too, same as
      // edit mode — only an explicit "other aircraft" pick hides the
      // counters/photos sections. Keeps the new-flight form's field
      // set consistent with editing instead of hiding most of it until a
      // specific aircraft is chosen.
      return !isOtherAircraft();
    }
    function getPilotRole() {
      var checked = document.querySelector('input[name="pilot_role"]:checked');
      return checked ? checked.value : 'none';
    }
    function updateVisibility() {
      var other = isOtherAircraft();
      var managed = hasManagedAircraft();
      var role = getPilotRole();
      if (otherFields) otherFields.classList.toggle('d-none', !other);
      if (otherWarning) otherWarning.classList.toggle('d-none', !other);
      if (otherHidden) otherHidden.value = other ? '1' : '0';
      if (acLogSection) acLogSection.classList.toggle('d-none', !managed);
      if (pilotRoleNoneOpt) pilotRoleNoneOpt.classList.toggle('d-none', other);
      if (other && getPilotRole() === 'none') {
        var picRadio = document.getElementById('pilot_role_pic');
        if (picRadio) picRadio.checked = true;
      }
      if (pilotLogSection) pilotLogSection.classList.toggle('d-none', !(role === 'pic' || role === 'dual'));
    }

    acSelect.addEventListener('change', updateVisibility);
    document.querySelectorAll('input[name="pilot_role"]').forEach(function (r) { r.addEventListener('change', updateVisibility); });
    updateVisibility();

    // Aircraft logbook (counters/photos/fuel) and Pilot logbook start
    // collapsed on a phone-width screen (most flights don't need to touch
    // them) and open at md+ (768px), matching their markup default of
    // `open` in flight_form.html — closing them here rather than defaulting
    // closed in the HTML means a no-JS visitor still sees every field.
    if (window.innerWidth < 768) {
      ['aircraft-log-details', 'pilot-log-details'].forEach(function (id) {
        var el = document.getElementById(id);
        if (el) el.removeAttribute('open');
      });
    }

    if (!editMode && pilotNameHint) {
      var crewName0 = document.getElementById('crew_name_0');
      var crewName1 = document.getElementById('crew_name_1');
      var crewRole1 = document.getElementById('crew_role_1');
      function applyRoleHint() {
        var role = getPilotRole();
        if (role === 'pic') {
          if (crewName0 && !crewName0.value) crewName0.value = pilotNameHint;
          if (crewName1 && crewName1.value === pilotNameHint) { crewName1.value = ''; if (crewRole1) crewRole1.value = 'COPILOT'; }
        } else if (role === 'dual') {
          if (crewName0 && crewName0.value === pilotNameHint) crewName0.value = '';
          if (crewName1 && !crewName1.value) crewName1.value = pilotNameHint;
          if (crewRole1) crewRole1.value = 'STUDENT';
        }
        // Programmatic value changes fire no events: let the crew-invite
        // hint below re-evaluate both names.
        [crewName0, crewName1].forEach(function (el) {
          if (el) el.dispatchEvent(new Event('change'));
        });
      }
      document.querySelectorAll('input[name="pilot_role"]').forEach(function (r) { r.addEventListener('change', applyRoleHint); });
    }

    // Crew name picker: when a name field's text exactly matches one of the
    // tenant-pilot suggestions, store that pilot's user id in the slot's
    // hidden crew_user_id_* field so the server can ask them to confirm the
    // flight (flights/crew_invites.py re-validates id and name). Any other
    // text clears it — the name then stays free text only.
    var crewSection = document.getElementById('crew-section');
    var crewSuggestions = document.getElementById('crew-name-suggestions');
    if (crewSection && crewSuggestions) {
      var currentUserId = crewSection.dataset.currentUserId || '';
      var inviteHint = crewSection.dataset.inviteHint || '';
      [0, 1].forEach(function (idx) {
        var nameInput = document.getElementById('crew_name_' + idx);
        var idInput = document.getElementById('crew_user_id_' + idx);
        var hintEl = document.getElementById('crew_invite_hint_' + idx);
        if (!nameInput || !idInput) return;
        function syncCrewUserId() {
          var typed = nameInput.value.trim().toLowerCase();
          var match = null;
          Array.prototype.forEach.call(crewSuggestions.options, function (opt) {
            if (opt.value.trim().toLowerCase() === typed) match = opt;
          });
          var userId = match ? match.dataset.userId : '';
          idInput.value = userId && userId !== currentUserId ? userId : '';
          // An already-pending invite has its own "waiting for…" line.
          var showHint = idInput.value && idInput.value !== (idInput.dataset.pendingUserId || '');
          if (hintEl) {
            hintEl.textContent = showHint ? inviteHint.replace('__NAME__', match.value) : '';
            hintEl.classList.toggle('d-none', !showHint);
          }
        }
        nameInput.addEventListener('input', syncCrewUserId);
        nameInput.addEventListener('change', syncCrewUserId);
        syncCrewUserId();
      });
    }

    // Counter fields accept either a plain decimal ("972.2") or unambiguous
    // "H:MM" colon notation ("972:12") — mirrors parse_duration_value() in
    // pilots/logbook_import.py, which the server uses for the same fields.
    function parseCounterValue(value) {
      if (!value) return NaN;
      var m = /^(\d+):(\d{2})$/.exec(value.trim());
      if (m) return parseInt(m[1], 10) + parseInt(m[2], 10) / 60;
      var v = parseFloat(value);
      return isNaN(v) ? NaN : v;
    }

    var fuelHint = document.getElementById('fuel-consumption-hint');
    var fuelFlow = fuelHint ? parseFloat(fuelHint.dataset.fuelFlow) : NaN;

    function updateFuelHint() {
      if (!fuelHint || isNaN(fuelFlow)) return;
      var eStart = parseCounterValue((document.getElementById('engine_time_counter_start') || {}).value);
      var eEnd = parseCounterValue((document.getElementById('engine_time_counter_end') || {}).value);
      if (!isNaN(eStart) && !isNaN(eEnd) && eEnd > eStart) {
        fuelHint.textContent = fuelHint.dataset.template.replace('__EST__', ((eEnd - eStart) * fuelFlow).toFixed(1));
      } else {
        fuelHint.textContent = '';
      }
    }
    ['engine_time_counter_start', 'engine_time_counter_end'].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.addEventListener('input', updateFuelHint);
    });
    updateFuelHint();

    var fuelFractionGroup = document.getElementById('fuel-fraction-buttons');
    var fuelRemainingInput = document.getElementById('fuel_remaining_qty');
    var fuelTankPicker = document.getElementById('fuel-tank-picker');
    // Multi-tank aircraft: one input per tank; the total follows their sum
    // (the server recomputes it the same way). Typing a total directly is
    // still allowed — then the per-tank inputs are simply left empty.
    var fuelTankInputs = document.querySelectorAll('.fuel-tank-input');
    function updateFuelTotalFromTanks() {
      if (!fuelRemainingInput) return;
      var sum = 0;
      var any = false;
      fuelTankInputs.forEach(function (input) {
        var v = parseFloat(input.value);
        if (!isNaN(v)) { sum += v; any = true; }
      });
      if (any) fuelRemainingInput.value = sum.toFixed(1);
    }
    fuelTankInputs.forEach(function (input) {
      input.addEventListener('input', updateFuelTotalFromTanks);
    });
    if (fuelRemainingInput && fuelTankInputs.length) {
      // Typing a total by hand replaces any per-tank split (which would
      // otherwise override it on save). Only real typing — the sum above
      // and the fraction buttons set the value programmatically.
      fuelRemainingInput.addEventListener('input', function (e) {
        if (!e.isTrusted) return;
        fuelTankInputs.forEach(function (input) { input.value = ''; });
      });
    }
    if (fuelTankPicker && fuelFractionGroup) {
      // Switching tanks changes which capacity the fraction buttons below
      // compute against, and which input they fill: the total for "All
      // tanks", that tank's own input otherwise.
      fuelTankPicker.addEventListener('change', function () {
        fuelFractionGroup.dataset.capacity = fuelTankPicker.value;
        var opt = fuelTankPicker.options[fuelTankPicker.selectedIndex];
        fuelFractionGroup.dataset.target = (opt && opt.dataset.target) || '';
      });
    }
    if (fuelFractionGroup && fuelRemainingInput) {
      fuelFractionGroup.querySelectorAll('.fuel-fraction-btn').forEach(function (btn) {
        btn.addEventListener('click', function () {
          var capacity = parseFloat(fuelFractionGroup.dataset.capacity);
          if (isNaN(capacity)) return;
          var numerator = parseFloat(btn.dataset.numerator);
          var denominator = parseFloat(btn.dataset.denominator);
          var raw = (numerator / denominator) * capacity;
          var rounded = Math.round(raw / 5) * 5;
          var target = document.getElementById(fuelFractionGroup.dataset.target || '') || fuelRemainingInput;
          if (target === fuelRemainingInput) {
            // A total for all tanks: a per-tank split no longer applies.
            fuelTankInputs.forEach(function (input) { input.value = ''; });
          }
          target.value = rounded.toFixed(1);
          target.dispatchEvent(new Event('input'));
          fuelFractionGroup.querySelectorAll('.fuel-fraction-btn').forEach(function (b) {
            b.classList.toggle('active', b === btn);
          });
        });
      });
    }

    var counterWarn = document.getElementById('counter-warn');
    if (counterWarn) {
      ['flight_time_counter_start', 'engine_time_counter_start'].forEach(function (id) {
        var el = document.getElementById(id);
        if (!el || !el.dataset.expected) return;
        el.addEventListener('input', function () {
          var differs = ['flight_time_counter_start', 'engine_time_counter_start'].some(function (i) {
            var inp = document.getElementById(i);
            if (!inp || !inp.dataset.expected || inp.value === '') return false;
            var v = parseCounterValue(inp.value);
            var expected = parseFloat(inp.dataset.expected);
            return !isNaN(v) && !isNaN(expected) && Math.abs(v - expected) > 0.05;
          });
          counterWarn.classList.toggle('d-none', !differs);
        });
      });
    }

    // engine_time/flight_time are read-only, always recomputed here — the
    // server independently recomputes and validates the same way (see
    // flights/form_parsing.py), so this is purely a live visual aid, not
    // the source of truth. Duration mismatch tolerance mirrors the
    // server's _DURATION_MISMATCH_TOLERANCE_HOURS.
    var DURATION_MISMATCH_TOLERANCE_HOURS = 0.2;
    var mismatchGroups = {};

    function parseTimeToHours(value) {
      if (!value) return NaN;
      var parts = value.split(':');
      if (parts.length !== 2) return NaN;
      var h = parseInt(parts[0], 10);
      var m = parseInt(parts[1], 10);
      if (isNaN(h) || isNaN(m)) return NaN;
      return h + m / 60;
    }
    function clockDuration(startVal, endVal) {
      var s = parseTimeToHours(startVal);
      var e = parseTimeToHours(endVal);
      if (isNaN(s) || isNaN(e)) return NaN;
      var diff = e - s;
      if (diff < 0) diff += 24; // crossed midnight
      return diff;
    }
    // A mismatch asks for an explicit "save anyway" instead of blocking:
    // records can genuinely disagree. Save stays disabled until it's ticked.
    var confirmGroup = document.getElementById('confirm-mismatch-group');
    var confirmBox = document.getElementById('confirm_mismatch');
    function updateSubmitState() {
      var submitBtn = document.getElementById('flight-form-submit');
      if (!submitBtn) return;
      var anyMismatch = Object.keys(mismatchGroups).some(function (k) { return mismatchGroups[k]; });
      if (confirmGroup) confirmGroup.classList.toggle('d-none', !anyMismatch);
      if (confirmBox && !anyMismatch) confirmBox.checked = false;
      submitBtn.disabled = anyMismatch && !(confirmBox && confirmBox.checked);
    }
    if (confirmBox) confirmBox.addEventListener('change', updateSubmitState);
    function wireDurationGroup(key, counterStartId, counterEndId, clockStartId, clockEndId, targetId, hintId) {
      var counterStartEl = document.getElementById(counterStartId);
      var counterEndEl = document.getElementById(counterEndId);
      var clockStartEl = document.getElementById(clockStartId);
      var clockEndEl = document.getElementById(clockEndId);
      var targetEl = document.getElementById(targetId);
      var hintEl = document.getElementById(hintId);
      if (!targetEl) return;
      var defaultHintText = hintEl ? hintEl.textContent : '';
      var mismatchHintText = hintEl ? hintEl.dataset.mismatchText : '';

      function recalc() {
        var counterDur = NaN;
        if (counterStartEl && counterEndEl) {
          var cs = parseCounterValue(counterStartEl.value);
          var ce = parseCounterValue(counterEndEl.value);
          if (!isNaN(cs) && !isNaN(ce) && ce >= cs) counterDur = ce - cs;
        }
        var clockDur = (clockStartEl && clockEndEl)
          ? clockDuration(clockStartEl.value, clockEndEl.value)
          : NaN;

        var mismatch = !isNaN(counterDur) && !isNaN(clockDur) &&
          Math.abs(counterDur - clockDur) > DURATION_MISMATCH_TOLERANCE_HOURS;
        mismatchGroups[key] = mismatch;

        if (mismatch) {
          targetEl.value = '';
          targetEl.classList.add('is-invalid');
          if (hintEl) { hintEl.textContent = mismatchHintText; hintEl.classList.add('text-danger'); }
        } else {
          var dur = !isNaN(counterDur) ? counterDur : clockDur;
          targetEl.value = !isNaN(dur) ? dur.toFixed(1) : '';
          targetEl.classList.remove('is-invalid');
          if (hintEl) { hintEl.textContent = defaultHintText; hintEl.classList.remove('text-danger'); }
        }
        updateSubmitState();
      }
      [counterStartEl, counterEndEl, clockStartEl, clockEndEl].forEach(function (el) {
        if (el) el.addEventListener('input', recalc);
      });
      recalc();
    }
    wireDurationGroup('engine', 'engine_time_counter_start', 'engine_time_counter_end',
      'departure_time', 'arrival_time', 'engine_time', 'engine-time-hint');
    wireDurationGroup('flight', 'flight_time_counter_start', 'flight_time_counter_end',
      'takeoff_time', 'landing_time', 'flight_time', 'flight-time-hint');

    var regInput = document.getElementById('other_ac_reg');
    var typeInput = document.getElementById('other_ac_make_model');
    var icaoInput = document.querySelector('[name="aircraft_type_icao"]');
    if (regInput && typeInput) {
      var lookupUrl = regInput.dataset.regLookupUrl;
      var debounceId = null;
      regInput.addEventListener('input', function () {
        var q = regInput.value.trim();
        clearTimeout(debounceId);
        if (q.length < 2) return;
        debounceId = setTimeout(function () {
          fetch(lookupUrl + '?q=' + encodeURIComponent(q))
            .then(function (r) { return r.json(); })
            .then(function (data) {
              if (data.result && !typeInput.value.trim()) {
                typeInput.value = data.result.aircraft_type || '';
                if (icaoInput) icaoInput.value = data.result.aircraft_type_icao || '';
                typeInput.dispatchEvent(new Event('input'));
              }
            })
            .catch(function () {});
        }, 300);
      });
    }
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
