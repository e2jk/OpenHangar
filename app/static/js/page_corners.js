// Place the corners of a logbook page on its photo by hand (#888), when the
// reader can't find the page: four handles per page (eight on a photo of a
// whole spread), a magnifier while dragging, and a preview of the page
// straightened from them, the way the reader will straighten it.
(function () {
  var PREVIEW_WIDTH = 520;   // px, per page
  var SOURCE_SIDE = 1400;    // px: the photo is sampled at this size
  var STEP = 0.002;          // arrow keys (Shift: five times more)

  // TL, TR, BR, BL by position, as the reader sorts them.
  function ordered(points) {
    var sum = points.map(function (p) { return p[0] + p[1]; });
    var diff = points.map(function (p) { return p[1] - p[0]; });
    function at(values, pick) {
      return points[values.indexOf(pick.apply(null, values))];
    }
    return [at(sum, Math.min), at(diff, Math.min), at(sum, Math.max), at(diff, Math.max)];
  }

  // The 3x3 matrix taking the four points `from` onto the four points `to`.
  function homography(from, to) {
    var a = [], b = [];
    for (var i = 0; i < 4; i++) {
      var x = from[i][0], y = from[i][1], u = to[i][0], v = to[i][1];
      a.push([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.push(u);
      a.push([0, 0, 0, x, y, 1, -v * x, -v * y]); b.push(v);
    }
    // Gaussian elimination with partial pivoting.
    for (var c = 0; c < 8; c++) {
      var pivot = c;
      for (var r = c + 1; r < 8; r++) {
        if (Math.abs(a[r][c]) > Math.abs(a[pivot][c])) pivot = r;
      }
      if (Math.abs(a[pivot][c]) < 1e-12) return null;
      var row = a[c]; a[c] = a[pivot]; a[pivot] = row;
      var val = b[c]; b[c] = b[pivot]; b[pivot] = val;
      for (r = c + 1; r < 8; r++) {
        var f = a[r][c] / a[c][c];
        for (var k = c; k < 8; k++) a[r][k] -= f * a[c][k];
        b[r] -= f * b[c];
      }
    }
    var h = new Array(8);
    for (r = 7; r >= 0; r--) {
      var s = b[r];
      for (k = r + 1; k < 8; k++) s -= a[r][k] * h[k];
      h[r] = s / a[r][r];
    }
    return h.concat([1]);
  }

  function distance(p, q) { return Math.hypot(p[0] - q[0], p[1] - q[1]); }

  function initEditor(root) {
    if (root.dataset.ohInited) return;
    root.dataset.ohInited = '1';
    var form = root.closest('form');
    var input = form.querySelector('input[name="' + root.dataset.input + '"]');
    var quads = JSON.parse(root.dataset.corners);
    var labels = JSON.parse(root.dataset.labels);
    var stage = root.querySelector('.oh-corners-stage');
    var img = stage.querySelector('img');
    var svg = stage.querySelector('svg');
    var loupe = stage.querySelector('.oh-corners-loupe');
    var previewBox = root.querySelector('.oh-corners-preview');
    var source = null;  // {data, width, height}
    var pending = false;
    var NS = 'http://www.w3.org/2000/svg';

    var outlines = quads.map(function (_q, page) {
      var poly = document.createElementNS(NS, 'polygon');
      poly.setAttribute('class', 'oh-corners-outline oh-corners-page-' + page);
      svg.appendChild(poly);
      return poly;
    });
    var canvases = quads.map(function () {
      var canvas = document.createElement('canvas');
      canvas.className = 'oh-corners-canvas border rounded';
      previewBox.appendChild(canvas);
      return canvas;
    });
    var handles = [];
    quads.forEach(function (quad, page) {
      var pageName = quads.length === 1 ? labels.page : (page === 0 ? labels.left : labels.right);
      quad.forEach(function (_point, corner) {
        var handle = document.createElement('button');
        handle.type = 'button';
        handle.className = 'oh-corners-handle oh-corners-page-' + page;
        handle.setAttribute('aria-label', pageName + ', ' + labels.corners[corner]);
        handle.title = handle.getAttribute('aria-label');
        handle.dataset.page = page;
        handle.dataset.corner = corner;
        stage.appendChild(handle);
        handles.push(handle);
      });
    });

    function point(handle) {
      return quads[handle.dataset.page][handle.dataset.corner];
    }

    function draw() {
      handles.forEach(function (handle) {
        var p = point(handle);
        handle.style.left = (p[0] * 100) + '%';
        handle.style.top = (p[1] * 100) + '%';
      });
      outlines.forEach(function (poly, page) {
        poly.setAttribute('points', ordered(quads[page]).map(function (p) {
          return (p[0] * 1000) + ',' + (p[1] * 1000);
        }).join(' '));
      });
      input.value = JSON.stringify(quads.map(function (quad) {
        return quad.map(function (p) {
          return [Math.round(p[0] * 10000) / 10000, Math.round(p[1] * 10000) / 10000];
        });
      }));
      if (!pending) {
        pending = true;
        window.requestAnimationFrame(function () { pending = false; preview(); });
      }
    }

    // The page straightened from its corners: each preview pixel is looked
    // up on the photo (nearest pixel: a preview, not the reading itself).
    function preview() {
      if (!source) return;
      quads.forEach(function (quad, page) {
        var corners = ordered(quad).map(function (p) {
          return [p[0] * source.width, p[1] * source.height];
        });
        var w = Math.max(distance(corners[0], corners[1]), distance(corners[3], corners[2]));
        var h = Math.max(distance(corners[0], corners[3]), distance(corners[1], corners[2]));
        var canvas = canvases[page];
        if (w < 4 || h < 4) { canvas.width = canvas.height = 0; return; }
        var scale = Math.min(1, PREVIEW_WIDTH / w);
        var cw = Math.max(1, Math.round(w * scale)), ch = Math.max(1, Math.round(h * scale));
        var m = homography([[0, 0], [cw, 0], [cw, ch], [0, ch]], corners);
        if (!m) return;
        canvas.width = cw; canvas.height = ch;
        var ctx = canvas.getContext('2d');
        var out = ctx.createImageData(cw, ch);
        var src = source.data, sw = source.width, sh = source.height;
        for (var y = 0; y < ch; y++) {
          for (var x = 0; x < cw; x++) {
            var d = m[6] * x + m[7] * y + 1;
            var sx = Math.round((m[0] * x + m[1] * y + m[2]) / d);
            var sy = Math.round((m[3] * x + m[4] * y + m[5]) / d);
            var o = (y * cw + x) * 4;
            if (sx >= 0 && sy >= 0 && sx < sw && sy < sh) {
              var i = (sy * sw + sx) * 4;
              out.data[o] = src[i]; out.data[o + 1] = src[i + 1]; out.data[o + 2] = src[i + 2];
            }
            out.data[o + 3] = 255;
          }
        }
        ctx.putImageData(out, 0, 0);
      });
    }

    function loadSource() {
      var scale = Math.min(1, SOURCE_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
      var canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
      canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
      var ctx = canvas.getContext('2d');
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      source = {
        data: ctx.getImageData(0, 0, canvas.width, canvas.height).data,
        width: canvas.width,
        height: canvas.height
      };
      preview();
    }
    if (img.complete && img.naturalWidth) loadSource();
    else img.addEventListener('load', loadSource);

    function showLoupe(p) {
      var rect = stage.getBoundingClientRect();
      var zoom = 3;
      loupe.hidden = false;
      loupe.style.left = (p[0] * 100) + '%';
      loupe.style.top = (p[1] * 100) + '%';
      loupe.style.backgroundImage = 'url("' + img.currentSrc + '")';
      loupe.style.backgroundSize = (rect.width * zoom) + 'px ' + (rect.height * zoom) + 'px';
      var half = loupe.offsetWidth / 2;
      loupe.style.backgroundPosition =
        (half - p[0] * rect.width * zoom) + 'px ' + (half - p[1] * rect.height * zoom) + 'px';
    }

    var dragging = null;
    stage.addEventListener('pointerdown', function (event) {
      var handle = event.target.closest('.oh-corners-handle');
      if (!handle) return;
      event.preventDefault();
      dragging = handle;
      handle.focus();
      handle.setPointerCapture(event.pointerId);
      stage.classList.add('oh-corners-dragging');
      showLoupe(point(handle));
    });
    stage.addEventListener('pointermove', function (event) {
      if (!dragging) return;
      var rect = stage.getBoundingClientRect();
      var p = point(dragging);
      p[0] = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
      p[1] = Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
      showLoupe(p);
      draw();
    });
    function stop() {
      dragging = null;
      loupe.hidden = true;
      stage.classList.remove('oh-corners-dragging');
    }
    stage.addEventListener('pointerup', stop);
    stage.addEventListener('pointercancel', stop);

    stage.addEventListener('keydown', function (event) {
      var handle = event.target.closest('.oh-corners-handle');
      var moves = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]};
      if (!handle || !moves[event.key]) return;
      event.preventDefault();
      var step = event.shiftKey ? STEP * 5 : STEP;
      var p = point(handle);
      p[0] = Math.min(1, Math.max(0, p[0] + moves[event.key][0] * step));
      p[1] = Math.min(1, Math.max(0, p[1] + moves[event.key][1] * step));
      draw();
    });

    draw();
  }

  function init() {
    document.querySelectorAll('[data-corners-editor]').forEach(initEditor);
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
