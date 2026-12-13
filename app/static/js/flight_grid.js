// Several flights at once (#885): a grid of flights, one per line.
// Values carry down from one line to the next (date, registration, pilot,
// role, the destination as the next departure, the counters' end as the next
// start); typing in the last line adds a new one; times that disagree with
// their counters turn red, missing values amber (a warning only: the server
// saves the flights anyway).
(function () {
  var CARRIED = ['date', 'registration', 'pilot', 'role'];
  var USED = ['to', 'off', 'takeoff', 'landing', 'on', 'flight_end', 'flight_time',
    'engine_end', 'engine_time', 'landings', 'night_landings', 'night', 'pax', 'fuel', 'notes'];
  // As the flight form's check (form_parsing._DURATION_MISMATCH_TOLERANCE_HOURS).
  var TOLERANCE = 0.2 + 1e-9;
  var PAIRS = {
    flight: ['takeoff', 'landing'],
    engine: ['off', 'on']
  };

  function regKey(text) {
    return (text || '').replace(/[\s-]/g, '').toUpperCase();
  }

  function number(text) {
    if (!text) return null;
    var value = parseFloat(String(text).replace(',', '.'));
    return isNaN(value) ? null : value;
  }

  function minutes(text) {
    var m = /^([01]?\d|2[0-3]):?([0-5]\d)$/.exec((text || '').trim());
    return m ? m[1] * 60 + +m[2] : null;
  }

  function hhmm(total) {
    total = ((total % 1440) + 1440) % 1440;
    return ('0' + Math.floor(total / 60)).slice(-2) + ':' + ('0' + total % 60).slice(-2);
  }

  function clockHours(start, end) {
    var re = /^([01]?\d|2[0-3]):?([0-5]\d)$/;
    var a = re.exec((start || '').trim());
    var b = re.exec((end || '').trim());
    if (!a || !b) return null;
    var minutes = (b[1] * 60 + +b[2] - a[1] * 60 - +a[2] + 1440) % 1440;
    return minutes / 60;
  }

  // A typed date (DD/MM, DD/MM/YY, DD.MM.YYYY or YYYY-MM-DD) as YYYY-MM-DD.
  function isoDate(text) {
    text = (text || '').trim();
    if (/^\d{4}-\d{2}-\d{2}$/.test(text)) return text;
    var m = /^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}|\d{4}))?$/.exec(text);
    if (!m) return '';
    var year = m[3] ? +m[3] : new Date().getFullYear();
    if (year < 100) year += 2000;
    return year + '-' + ('0' + m[2]).slice(-2) + '-' + ('0' + m[1]).slice(-2);
  }

  function init() {
    var form = document.getElementById('flight-grid');
    if (!form || form.dataset.ohInited) return;
    form.dataset.ohInited = '1';
    var aircraft = JSON.parse(form.dataset.aircraft || '{}');
    var ownName = form.dataset.ownName || '';
    var maxLines = parseInt(form.dataset.maxLines, 10) || 200;
    var body = form.querySelector('tbody');
    var rowsInput = form.querySelector('[data-grid-rows]');
    // For a new line cloned from a locked one (a recorded flight).
    var calTemplate = form.querySelector('[data-grid-cal]');
    var acField = form.querySelector('[data-airport-ac]');
    var acUrl = acField ? acField.dataset.airportAc : '';
    var missingNote = form.querySelector('[data-grid-missing]');
    var confirmNote = form.querySelector('[data-grid-confirm]');

    function lines() {
      return Array.prototype.slice.call(body.querySelectorAll('[data-grid-line]'));
    }
    function field(line, name) {
      return line && line.querySelector('[data-col="' + name + '"]');
    }
    function val(line, name) {
      var el = field(line, name);
      return el ? el.value.trim() : '';
    }
    // Set a value the page fills in (never over one the user typed).
    function fill(line, name, value) {
      // A recorded flight (logbook photos) only takes what's typed or read.
      if (line.classList.contains('oh-grid-recorded')) return;
      var el = field(line, name);
      if (!el || (el.value && !el.dataset.auto)) return;
      if (el.value === value) return;
      el.value = value;
      el.dataset.auto = '1';
    }
    // Typed by the user (not carried down or calculated by the page).
    function typed(line, name) {
      var el = field(line, name);
      return !!el && el.value.trim() !== '' && !el.dataset.auto;
    }
    // A calculated value: shown in italics, recalculated whenever what it
    // comes from changes, and never over a value the user typed.
    function calc(line, name, value) {
      var el = field(line, name);
      if (typed(line, name)) { el.classList.remove('oh-grid-calc'); return; }
      fill(line, name, value);
      el.classList.toggle('oh-grid-calc', value !== '');
    }
    function used(line) {
      var include = line.querySelector('[data-grid-include]');
      if (include && !include.checked) return false; // left out
      return USED.some(function (name) { return val(line, name) !== ''; });
    }

    function addLine() {
      var all = lines();
      if (all.length >= maxLines) return;
      var last = all[all.length - 1];
      var copy = last.cloneNode(true);
      var index = all.length;
      // A logbook-photo line's paper row, tick box and lock stay with it.
      copy.classList.remove('oh-grid-recorded');
      copy.querySelectorAll('[data-grid-number] input, [data-grid-number] i')
        .forEach(function (el) { el.remove(); });
      copy.querySelectorAll('[readonly], [disabled]').forEach(function (el) {
        el.readOnly = false; el.disabled = false;
        el.classList.remove('oh-grid-locked', 'oh-grid-doubt', 'oh-grid-conflict');
      });
      copy.querySelectorAll('.oh-grid-doubt, .oh-grid-conflict').forEach(function (el) {
        el.classList.remove('oh-grid-doubt', 'oh-grid-conflict');
      });
      copy.querySelectorAll('[name]').forEach(function (el) {
        el.name = el.name.replace(/^r\d+_/, 'r' + index + '_');
        el.classList.remove('is-invalid', 'oh-grid-bad', 'oh-grid-missing', 'oh-grid-calc');
        el.title = el.getAttribute('aria-label') || '';
        delete el.dataset.auto;
        delete el.dataset.user;
        delete el.dataset.byPilot;
        if (el.tagName === 'SELECT') el.value = 'pic'; else el.value = '';
      });
      copy.querySelectorAll('.airport-ac-hint, .airport-ac-list, .oh-grid-date-picker')
        .forEach(function (el) { el.remove(); });
      delete copy.dataset.done;
      var number = copy.querySelector('[data-grid-index]') || copy.querySelector('[data-grid-number]');
      number.textContent = index + 1;
      body.appendChild(copy);
      copy.querySelectorAll('[data-col="date"]').forEach(function (el) {
        if (!el.parentNode.querySelector('[data-grid-cal]') && calTemplate) {
          el.after(calTemplate.cloneNode(true));
        }
      });
      copy.querySelectorAll('[data-col="from"], [data-col="to"]').forEach(function (el) {
        if (!el.dataset.airportAc && acUrl) el.dataset.airportAc = acUrl;
      });
      copy.querySelectorAll('[data-airport-ac]').forEach(function (el) {
        delete el.dataset.ohInited;
        if (window.ohAirportAc) window.ohAirportAc(el);
      });
      rowsInput.value = index + 1;
      carry(last, copy);
    }

    // The counters a line starts from: the nearest line above on the same
    // aircraft, else the aircraft's latest saved flight.
    function starts(line) {
      var key = regKey(val(line, 'registration'));
      var known = aircraft[key];
      var all = lines();
      var result = {flight: '', engine: ''};
      ['flight', 'engine'].forEach(function (counter) {
        for (var i = all.indexOf(line) - 1; i >= 0; i--) {
          if (regKey(val(all[i], 'registration')) !== key) continue;
          var end = val(all[i], counter + '_end') || val(all[i], counter + '_start');
          if (end) { result[counter] = end; return; }
        }
        if (known && known[counter] !== null && known[counter] !== undefined) {
          result[counter] = Number(known[counter]).toFixed(1);
        }
      });
      return result;
    }

    function carry(from, to) {
      if (!from || !to) return;
      CARRIED.forEach(function (name) {
        var el = field(to, name);
        if (name === 'role' && (el.dataset.user || el.dataset.byPilot || el.disabled ||
            to.classList.contains('oh-grid-recorded'))) return;
        if (name === 'role') { el.value = val(from, 'role'); return; }
        fill(to, name, val(from, name));
      });
      fill(to, 'from', val(from, 'to'));
      var s = starts(to);
      var inFleet = !!aircraft[regKey(val(to, 'registration'))];
      fill(to, 'flight_start', inFleet ? s.flight : '');
      fill(to, 'engine_start', inFleet ? s.engine : '');
    }

    function check(line) {
      var inFleet = !!aircraft[regKey(val(line, 'registration'))];
      var known = aircraft[regKey(val(line, 'registration'))] || {};
      ['flight', 'engine'].forEach(function (counter) {
        var clocks = PAIRS[counter];
        var endName = counter + '_end';
        var start = number(val(line, counter + '_start'));
        var t0 = minutes(val(line, clocks[0]));
        // Typed values stay as typed; the others are worked out from them:
        // the end counter from both times, the end time from both counters.
        var clockEnd = typed(line, clocks[1]) ? minutes(val(line, clocks[1])) : null;
        calc(line, endName, start !== null && t0 !== null && clockEnd !== null
          ? (Math.round((start + ((clockEnd - t0 + 1440) % 1440) / 60) * 10) / 10).toFixed(1)
          : '');
        var typedEnd = typed(line, endName) ? number(val(line, endName)) : null;
        calc(line, clocks[1], start !== null && typedEnd !== null && t0 !== null && typedEnd >= start
          ? hhmm(t0 + Math.round((typedEnd - start) * 60))
          : '');
        var end = number(val(line, endName));
        var clock = clockHours(val(line, clocks[0]), val(line, clocks[1]));
        var length = start !== null && end !== null && end >= start ? end - start : null;
        var shown = length !== null ? length : clock;
        calc(line, counter + '_time', shown === null ? '' : shown.toFixed(1));
        // Red: the times disagree with the counters, or the counter runs
        // backwards (an end typed below a start carried from above).
        var bad = (length !== null && clock !== null && Math.abs(length - clock) > TOLERANCE) ||
          (start !== null && end !== null && end < start);
        clocks.concat([counter + '_start', counter + '_end']).forEach(function (name) {
          field(line, name).classList.toggle('oh-grid-bad', bad);
        });
      });
      var isUsed = used(line);
      line.classList.toggle('oh-grid-unused', !isUsed);
      var wanted = [];
      if (isUsed) {
        wanted.push('from', 'to');
        if (inFleet) {
          wanted.push('takeoff', 'landing');
          if (known.flight !== null || val(line, 'flight_start')) wanted.push('flight_end');
          if (known.engine !== null || val(line, 'engine_start')) wanted.push('engine_end');
        }
        if (val(line, 'role') !== 'none') wanted.push('off', 'on');
      }
      // Amber only once the line is done (left, or the form sent): not
      // while it is still being typed. A recorded flight (logbook photos)
      // isn't asked for what it lacks: it is saved already.
      if (line.classList.contains('oh-grid-recorded')) wanted = [];
      var missing = false;
      USED.concat(['from']).forEach(function (name) {
        var el = field(line, name);
        var empty = wanted.indexOf(name) >= 0 && el.value.trim() === '';
        el.classList.toggle('oh-grid-missing', empty && !!line.dataset.done);
        missing = missing || empty;
      });
      return missing;
    }

    // Top to bottom: a line's calculated end counter is the next line's
    // start, so each line is completed before the next one takes it over.
    function refresh() {
      var all = lines();
      var shown = false;
      all.forEach(function (line, i) {
        if (i > 0) carry(all[i - 1], line);
        if (check(line) && line.dataset.done) shown = true;
      });
      missingNote.hidden = !shown || !confirmNote.hidden;
    }

    function markDone(line) {
      if (line && used(line) && !line.dataset.done) {
        line.dataset.done = '1';
        refresh();
      }
    }

    // Leaving a line (to another line or out of the grid) marks it done.
    form.addEventListener('focusout', function (event) {
      var line = event.target.closest && event.target.closest('[data-grid-line]');
      var next = event.relatedTarget;
      if (!line || (next && line.contains(next))) return;
      // Going to the Save button: the submit check below shows what's
      // missing (and asks once), rather than the save going straight through.
      if (next && form.contains(next) && !next.closest('[data-grid-line]')) return;
      markDone(line);
    });

    // Missing values warn, never block: the first Save shows the ones not
    // seen yet and asks again; the next one saves.
    form.addEventListener('submit', function (event) {
      var unseen = lines().some(function (line) {
        return used(line) && !line.dataset.done && check(line);
      });
      lines().forEach(function (line) { if (used(line)) line.dataset.done = '1'; });
      if (unseen && !form.dataset.warned) {
        event.preventDefault();
        form.dataset.warned = '1';
        confirmNote.hidden = false;
      }
      refresh();
    });

    function changed(el) {
      delete el.dataset.auto;
      el.classList.remove('oh-grid-calc');
      var line = el.closest('[data-grid-line]');
      if (el.dataset.col === 'role') el.dataset.user = '1';
      if (el.dataset.col === 'pilot') {
        var role = field(line, 'role');
        if (!role.dataset.user) {
          // Set from this line's pilot: no longer copied from the line above.
          if (el.value.trim() === ownName) role.value = 'pic';
          else if (role.value === 'pic') role.value = 'none';
          role.dataset.byPilot = '1';
        }
      }
      if (el.dataset.col === 'registration') {
        ['flight_start', 'engine_start'].forEach(function (name) {
          var start = field(line, name);
          if (start.dataset.auto) { start.value = ''; }
        });
        var s = starts(line);
        var inFleet = !!aircraft[regKey(el.value)];
        fill(line, 'flight_start', inFleet ? s.flight : '');
        fill(line, 'engine_start', inFleet ? s.engine : '');
      }
      var all = lines();
      if (line === all[all.length - 1] && used(line)) addLine();
      refresh();
    }

    form.addEventListener('input', function (event) {
      var el = event.target;
      if (el.dataset && el.dataset.col) changed(el);
    });
    // An airfield picked from the search list (set without an input event).
    form.addEventListener('airport-ac:chosen', function (event) {
      var el = event.target;
      var hint = el.parentElement.querySelector('.airport-ac-hint');
      if (hint && hint.textContent) el.title = hint.textContent;
      changed(el);
    });

    // The calendar next to a date: the browser's own date picker, written
    // back as DD/MM/YYYY.
    function openPicker(input) {
      var picker = document.createElement('input');
      picker.type = 'date';
      picker.className = 'oh-grid-date-picker';
      picker.tabIndex = -1;
      picker.setAttribute('aria-hidden', 'true');
      input.parentElement.appendChild(picker);
      picker.value = isoDate(input.value);
      picker.addEventListener('change', function () {
        if (picker.value) {
          var p = picker.value.split('-');
          input.value = p[2] + '/' + p[1] + '/' + p[0];
          changed(input);
        }
        picker.remove();
        input.focus();
      });
      picker.addEventListener('blur', function () {
        setTimeout(function () { if (picker.isConnected && !picker.value) picker.remove(); }, 300);
      });
      try { picker.showPicker(); } catch (e) { picker.focus(); }
    }
    form.addEventListener('click', function (event) {
      var button = event.target.closest('[data-grid-cal]');
      if (button) openPicker(button.parentElement.querySelector('[data-col="date"]'));
    });
    form.addEventListener('change', function (event) {
      var el = event.target;
      if (el.dataset && (el.dataset.col || 'gridInclude' in el.dataset)) refresh();
    });

    // Enter and the up/down arrows move between lines, like a spreadsheet
    // (Enter never sends the form half-typed).
    form.addEventListener('keydown', function (event) {
      var el = event.target;
      if (event.defaultPrevented || !el.dataset || !el.dataset.col) return;
      if (el.dataset.col === 'date' && event.altKey && event.key === 'ArrowDown') {
        event.preventDefault();
        openPicker(el);
        return;
      }
      // Arrows step a date or a choice: only Enter moves from those.
      var arrows = el.tagName !== 'SELECT' && el.type !== 'date';
      var step = 0;
      if (event.key === 'Enter' || (event.key === 'ArrowDown' && arrows)) step = 1;
      if (event.key === 'ArrowUp' && arrows) step = -1;
      if (!step) return;
      event.preventDefault();
      var all = lines();
      var next = all[all.indexOf(el.closest('[data-grid-line]')) + step];
      var target = field(next, el.dataset.col);
      if (target) target.focus();
    });

    // A page sent back with corrections keeps each line's role as chosen.
    lines().forEach(function (line, index) {
      // A line not used yet only holds values carried from above (or put
      // back by the browser): they keep following the line above.
      if (index > 0 && !used(line)) {
        CARRIED.concat(['from', 'flight_start', 'engine_start']).forEach(function (name) {
          var el = field(line, name);
          if (el.tagName !== 'SELECT' && el.value) el.dataset.auto = '1';
        });
      }
      if (used(line)) {
        field(line, 'role').dataset.user = '1';
        line.dataset.done = '1';
      }
    });
    refresh();
  }

  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
