/* ===========================================================================
   The hero is a shot you can operate.

   A multiplane camera works because the planes travel at different rates, so
   the playhead is the only input: it drives the waveform, the two cue lanes
   and the subtitle cues, which appear and disappear on their own real
   timecodes. The lane keys drop a language out of the combined subtitle,
   which is the most direct demonstration this product has of what it adds.

   Nothing here is load-bearing. With JavaScript off or motion reduced, the
   plate is correct in CSS and the first cue stands open. Playback pauses
   automatically when off-screen, hidden in a background tab, or toggled via
   the Pause/Play control.
   =========================================================================== */
(function () {
  "use strict";

  var hero = document.querySelector(".hero");
  if (!hero) return;

  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var range = document.getElementById("playhead");
  var readout = document.getElementById("playhead-time");
  var playBtn = document.getElementById("hero-play-toggle");
  var plateSource = hero.querySelector("#hero-plate source");
  var cues = Array.prototype.slice.call(hero.querySelectorAll("[data-cue]"));
  var lines = Array.prototype.slice.call(hero.querySelectorAll(".cel"));
  var keys = Array.prototype.slice.call(hero.querySelectorAll("button[data-track]"));

  var DURATION = 6;
  var t = 2.4;              /* seconds into the shot */
  var playing = !reduced;
  var userPlayed = false;
  var inView = true;
  var docVisible = !document.hidden;
  var dragging = false;
  var enabled = { dialogue: true, translated: true };

  /* --- timecode --------------------------------------------------------- */
  function timecode(sec) {
    var ms = Math.floor((sec % 1) * 1000);
    var s = Math.floor(sec) % 60;
    var m = Math.floor(sec / 60) % 60;
    var pad = function (n, w) { return String(n).padStart(w, "0"); };
    return "00:" + pad(m, 2) + ":" + pad(s, 2) + "," + pad(ms, 3);
  }

  /* --- plate & playback control sync ------------------------------------ */
  function syncPlate() {
    if (!plateSource) return;
    var active = playing && inView && docVisible;
    if (!active) {
      plateSource.media = "not all";
    } else {
      plateSource.media = userPlayed ? "all" : "(prefers-reduced-motion: no-preference)";
    }
  }

  function syncPlayBtn() {
    if (!playBtn) return;
    playBtn.textContent = playing ? "Pause" : "Play";
    playBtn.setAttribute("aria-label", playing ? "Pause hero animation" : "Play hero animation");
    playBtn.classList.toggle("is-paused", !playing);
  }

  /* --- which cues are on screen at t ------------------------------------ */
  function paint() {
    cues.forEach(function (cue) {
      var inAt = parseFloat(cue.dataset.in || "0");
      var outAt = parseFloat(cue.dataset.out || String(DURATION));
      cue.classList.toggle("is-on", t >= inAt && t <= outAt);
    });

    /* The lane keys drop a language out of the combined subtitle rather than
       hiding the cue, which is the distinction the product actually makes. */
    lines.forEach(function (cel) {
      var track = cel.classList.contains("translated") ? "translated" : "dialogue";
      cel.classList.toggle("is-off", !enabled[track]);
    });

    keys.forEach(function (btn) {
      var on = enabled[btn.dataset.track];
      btn.classList.toggle("off", !on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });

    if (readout) readout.textContent = timecode(t);
    if (range && Math.abs(parseFloat(range.value) - t) > 0.01) range.value = String(t);
  }

  /* --- native Canvas 2D subtitle track ---------------------------------- */
  var host = document.getElementById("track");
  var canvas = null;
  var ctx = null;
  var W = 0;
  var H = 0;
  var dpr = 1;
  var wave = [];
  var rafId = 0;
  var lastTime = 0;

  var CREAM = "#fff8e1";
  var AMBER_BRIGHT = "#ffb347";
  var FLOOR = 0.04;

  var SPEECH = [
    { at: 0.55, to: 2.20, rate: 3.6 },
    { at: 3.30, to: 5.35, rate: 4.2 }
  ];

  var CUES = [
    { lane: 0, at: 0.55, to: 2.55, label: "You need to see this." },
    { lane: 1, at: 0.55, to: 2.55, label: "Ezt l\u00e1tnod kell." },
    { lane: 0, at: 3.30, to: 5.65, label: "It\u2019s why I called you." },
    { lane: 1, at: 3.30, to: 5.65, label: "Ez\u00e9rt h\u00edvtalak." }
  ];

  function loudnessAt(sec) {
    for (var k = 0; k < SPEECH.length; k++) {
      var s = SPEECH[k];
      if (sec < s.at || sec > s.to) continue;
      var into = sec - s.at;
      var span = s.to - s.at;
      var syllable = 0.5 + 0.5 * Math.pow(Math.abs(Math.sin(into * Math.PI * s.rate)), 0.55);
      var phrase = 0.66 + 0.34 * Math.sin((into / span) * Math.PI);
      var edge = Math.min(1, into / 0.07) * Math.min(1, (s.to - sec) / 0.13);
      return syllable * phrase * edge;
    }
    return 0;
  }

  function buildWave() {
    wave = [];
    var seed = 20260826;
    var rnd = function () {
      seed = (seed * 1103515245 + 12345) & 0x7fffffff;
      return seed / 0x7fffffff;
    };
    var N = 220;
    for (var i = 0; i < N; i++) {
      var loud = loudnessAt(((i + 0.5) / N) * DURATION);
      wave.push(FLOOR * (0.55 + 0.9 * rnd()) + loud * (0.66 + 0.34 * rnd()));
    }
  }

  function fillRoundRect(rx, ry, rw, rh, rad) {
    if (ctx.roundRect) {
      ctx.beginPath();
      ctx.roundRect(rx, ry, rw, rh, rad);
      ctx.fill();
    } else {
      ctx.fillRect(rx, ry, rw, rh);
    }
  }

  function resizeTrack() {
    if (!host || !canvas || !ctx) return;
    var r = host.getBoundingClientRect();
    W = Math.max(1, Math.round(r.width));
    H = Math.max(1, Math.round(r.height));
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function drawTrack() {
    if (!ctx || !W || !H) return;
    ctx.clearRect(0, 0, W, H);

    var x = function (sec) { return (sec / DURATION) * W; };
    var waveTop = H * 0.06, waveH = H * 0.36, mid = waveTop + waveH / 2;
    var bw = W / wave.length;
    var barW = Math.max(2, bw * 0.62);
    var px = x(t);

    for (var i = 0; i < wave.length; i++) {
      var h = Math.max(1.5, wave[i] * waveH);
      var played = (i + 0.5) * bw <= px;
      ctx.fillStyle = played ? "rgba(255,248,225,0.34)" : "rgba(255,248,225,0.14)";
      fillRoundRect(i * bw + (bw - barW) / 2, mid - h / 2, barW, h, 1);
    }

    var laneH = H * 0.19, gap = H * 0.022, laneTop = H * 0.54;
    var laneY = [laneTop, laneTop + laneH + gap];

    for (var lane = 0; lane < 2; lane++) {
      ctx.fillStyle = enabled[lane === 0 ? "dialogue" : "translated"]
        ? "rgba(255,248,225,0.05)"
        : "rgba(255,248,225,0.02)";
      fillRoundRect(0, laneY[lane], W, laneH, 3);
    }

    var fontSize = Math.max(10, H * 0.058);
    ctx.font = fontSize + "px 'Geist Variable', system-ui, -apple-system, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";

    for (var j = 0; j < CUES.length; j++) {
      var cue = CUES[j];
      if (!enabled[cue.lane === 0 ? "dialogue" : "translated"]) continue;
      var y = laneY[cue.lane];
      var live = t >= cue.at && t <= cue.to;
      var cx = x(cue.at);
      var cw = x(cue.to) - cx;

      ctx.fillStyle = cue.lane === 0
        ? (live ? "rgba(255,248,225,0.22)" : "rgba(255,248,225,0.09)")
        : (live ? "rgba(230,138,0,0.34)" : "rgba(230,138,0,0.13)");
      fillRoundRect(cx, y, cw, laneH, 3);

      ctx.save();
      ctx.beginPath();
      ctx.rect(cx, y, Math.max(0, cw - 6), laneH);
      ctx.clip();
      ctx.fillStyle = cue.lane === 0 ? CREAM : AMBER_BRIGHT;
      ctx.fillText(cue.label, cx + 9, y + laneH / 2 + 1);
      ctx.restore();
    }

    ctx.fillStyle = AMBER_BRIGHT;
    ctx.fillRect(px - 1, 0, 2, H);
    ctx.beginPath();
    ctx.moveTo(px - 6, 0);
    ctx.lineTo(px + 6, 0);
    ctx.lineTo(px, 8);
    ctx.closePath();
    ctx.fill();
  }

  function shouldRun() {
    return playing && inView && docVisible && !dragging;
  }

  function stopLoop() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
    lastTime = 0;
  }

  function tick(now) {
    rafId = 0;
    if (!shouldRun()) return;
    if (lastTime) {
      t += Math.min((now - lastTime) / 1000, 0.1);
      if (t > DURATION) t -= DURATION;
      paint();
      drawTrack();
    }
    lastTime = now;
    rafId = window.requestAnimationFrame(tick);
  }

  function syncLoop() {
    syncPlate();
    syncPlayBtn();
    if (shouldRun()) {
      if (!rafId) {
        lastTime = 0;
        rafId = window.requestAnimationFrame(tick);
      }
    } else {
      stopLoop();
      drawTrack();
    }
  }

  function pausePlayback() {
    playing = false;
    syncLoop();
  }

  /* --- controls --------------------------------------------------------- */
  if (range) {
    range.max = String(DURATION);
    range.addEventListener("input", function () {
      t = parseFloat(range.value);
      paint();
      pausePlayback();
    });
  }

  if (playBtn) {
    playBtn.addEventListener("click", function () {
      playing = !playing;
      if (playing) userPlayed = true;
      syncLoop();
    });
  }

  keys.forEach(function (btn) {
    btn.addEventListener("click", function () {
      var track = btn.dataset.track;
      enabled[track] = !enabled[track];
      paint();
      drawTrack();
    });
  });

  function scrubFromEvent(e) {
    var r = hero.getBoundingClientRect();
    var xPos = ((e.touches ? e.touches[0].clientX : e.clientX) - r.left) / r.width;
    t = Math.max(0, Math.min(DURATION, xPos * DURATION));
    paint();
    drawTrack();
  }
  hero.addEventListener("pointerdown", function (e) {
    if (e.target.closest("a, button, input, .stats, code")) return;
    dragging = true;
    playing = false;
    hero.classList.add("scrubbing");
    syncLoop();
    scrubFromEvent(e);
  });
  window.addEventListener("pointermove", function (e) { if (dragging) scrubFromEvent(e); });
  function endScrub() {
    if (!dragging) return;
    dragging = false;
    hero.classList.remove("scrubbing");
  }
  window.addEventListener("pointerup", endScrub);
  window.addEventListener("pointercancel", endScrub);

  if (host) {
    canvas = document.createElement("canvas");
    canvas.setAttribute("aria-hidden", "true");
    host.appendChild(canvas);
    ctx = canvas.getContext("2d");
    buildWave();
    resizeTrack();

    if ("ResizeObserver" in window) {
      new ResizeObserver(function () {
        resizeTrack();
        drawTrack();
      }).observe(host);
    } else {
      window.addEventListener("resize", function () {
        resizeTrack();
        drawTrack();
      });
    }
  }

  if ("IntersectionObserver" in window) {
    new IntersectionObserver(function (entries) {
      inView = entries.some(function (entry) { return entry.isIntersecting; });
      syncLoop();
    }, { threshold: 0 }).observe(hero);
  }

  document.addEventListener("visibilitychange", function () {
    docVisible = !document.hidden;
    syncLoop();
  });

  paint();
  syncLoop();
})();
