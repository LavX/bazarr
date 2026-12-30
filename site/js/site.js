/* ===========================================================================
   Site behaviour.

   Everything here is an enhancement: with JavaScript off the page reads, the
   FAQ uses native <details>/<summary> so Find-in-Page works, the code blocks
   are keyboard-scrollable and selectable, and the screenshots are still images
   with real alt text.
   =========================================================================== */
(function () {
  "use strict";

  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var supportsScrollTargetGroup =
    typeof CSS !== "undefined" &&
    typeof CSS.supports === "function" &&
    CSS.supports("scroll-target-group", "auto");

  /* -------------------------------------------------------------------------
     Wide tables

     A table that scrolls sideways has to be reachable by keyboard. One that
     fits stays out of the tab order.
     ------------------------------------------------------------------------- */
  var tables = Array.prototype.slice.call(document.querySelectorAll(".table-wrap"));

  function markScrollable() {
    tables.forEach(function (wrap) {
      if (wrap.scrollWidth > wrap.clientWidth) {
        var heading = wrap.previousElementSibling;
        while (heading && !/^H[23]$/.test(heading.tagName)) heading = heading.previousElementSibling;
        wrap.setAttribute("tabindex", "0");
        wrap.setAttribute("role", "region");
        wrap.setAttribute("aria-label", (heading ? heading.textContent.trim() + ", " : "") + "scrollable table");
      } else {
        wrap.removeAttribute("tabindex");
        wrap.removeAttribute("role");
        wrap.removeAttribute("aria-label");
      }
    });
  }

  if (tables.length) {
    markScrollable();
    window.addEventListener("load", markScrollable);
    window.addEventListener("resize", markScrollable);
  }

  /* -------------------------------------------------------------------------
     FAQ legacy deep-link resolver

     Native <details>/<summary> handles toggle state, keyboard interaction,
     and browser Find-in-Page. The pre-redesign page numbered FAQ anchors
     faq-q1 / faq-a1; keep resolving those legacy hashes cleanly.
     ------------------------------------------------------------------------- */
  function resolveLegacy(id) {
    var m = /^faq-([qa]\d+)$/.exec(id);
    return m ? m[1] : id;
  }

  function openFromHash() {
    var id = resolveLegacy(window.location.hash.slice(1));
    if (!id) return;
    var target = document.getElementById(id);
    if (!target) return;
    var details = target.closest("details.faq-item");
    if (details) {
      details.open = true;
      details.scrollIntoView({ block: "center", behavior: reduced ? "auto" : "smooth" });
    }
  }
  window.addEventListener("hashchange", openFromHash);
  openFromHash();

  /* -------------------------------------------------------------------------
     Copy buttons with accessible live-region status announcements
     ------------------------------------------------------------------------- */
  var copyButtons = document.querySelectorAll(".copy");
  var announcer = null;

  if (copyButtons.length) {
    announcer = document.createElement("div");
    announcer.className = "sr-only";
    announcer.setAttribute("role", "status");
    announcer.setAttribute("aria-live", "polite");
    announcer.setAttribute("aria-atomic", "true");
    document.body.appendChild(announcer);
  }

  function announce(msg) {
    if (!announcer) return;
    announcer.textContent = "";
    window.setTimeout(function () {
      announcer.textContent = msg;
    }, 30);
  }

  function flash(btn, cls, label, announcement) {
    var original = btn.dataset.originalLabel || btn.textContent;
    btn.dataset.originalLabel = original;
    btn.textContent = label;
    btn.classList.add(cls);
    announce(announcement);
    if (btn._copyTimer) window.clearTimeout(btn._copyTimer);
    btn._copyTimer = window.setTimeout(function () {
      btn.textContent = original;
      btn.classList.remove(cls);
      btn._copyTimer = 0;
    }, 1800);
  }

  copyButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      var text = btn.dataset.copy;
      if (!text && btn.dataset.copyFrom) {
        var src = document.getElementById(btn.dataset.copyFrom);
        if (src) text = src.textContent;
      }
      if (!text) return;

      var done = function () { flash(btn, "ok", "Copied", "Copied to clipboard."); };
      var failed = function () { flash(btn, "fail", "Press Ctrl+C", "Copy failed. Press Control C to copy."); };

      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done, failed);
      } else {
        /* http on a LAN is the normal case for this audience, and the
           clipboard API is unavailable there */
        try {
          var ta = document.createElement("textarea");
          ta.value = text;
          ta.setAttribute("readonly", "");
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy") ? done() : failed();
          document.body.removeChild(ta);
        } catch (e) {
          failed();
        }
      }
    });
  });

  /* -------------------------------------------------------------------------
     Lightbox

     Uses native <dialog closedby="any"> + showModal() for built-in top-layer
     modal focus trapping, Escape handling, background inertness, and
     declarative light-dismiss, with a progressive-enhancement fallback when
     closedBy is not yet supported.
     ------------------------------------------------------------------------- */
  var lightbox = document.getElementById("lightbox");
  if (lightbox && typeof lightbox.showModal === "function") {
    var closeBtn = lightbox.querySelector(".lightbox-close");
    var zoomBtn = lightbox.querySelector(".lightbox-zoom");
    var stage = lightbox.querySelector(".lightbox-stage");
    var caption = lightbox.querySelector(".lightbox-caption");
    var opener = null;

    function setZoom(on) {
      lightbox.classList.toggle("zoomed", on);
      if (zoomBtn) {
        zoomBtn.setAttribute("aria-pressed", on ? "true" : "false");
        zoomBtn.textContent = on ? "Fit" : "Zoom";
      }
      if (!on && stage) {
        stage.scrollTop = 0;
        stage.scrollLeft = 0;
      }
    }

    function openLightbox(btn) {
      var src = btn.dataset.full;
      if (!src) return;
      opener = btn;

      var img = lightbox.querySelector("img");
      if (!img) {
        img = document.createElement("img");
        img.addEventListener("click", function () {
          setZoom(!lightbox.classList.contains("zoomed"));
        });
        stage.appendChild(img);
      }
      var inner = btn.querySelector("img");
      img.src = src;
      img.alt = inner ? inner.alt : "";
      if (caption) caption.textContent = img.alt;

      setZoom(false);
      if (!lightbox.open) lightbox.showModal();
      if (closeBtn) closeBtn.focus();
    }

    lightbox.addEventListener("close", function () {
      setZoom(false);
      if (opener) {
        opener.focus();
        opener = null;
      }
    });

    document.querySelectorAll("[data-full]").forEach(function (btn) {
      btn.addEventListener("click", function () { openLightbox(btn); });
    });
    if (closeBtn) closeBtn.addEventListener("click", function () { lightbox.close(); });
    if (zoomBtn) {
      zoomBtn.addEventListener("click", function () {
        setZoom(!lightbox.classList.contains("zoomed"));
      });
    }
    if (stage) {
      stage.addEventListener("click", function (e) {
        if (e.target === stage) lightbox.close();
      });
    }
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      lightbox.addEventListener("click", function (e) {
        if (e.target === lightbox) lightbox.close();
      });
    }
  }

  /* -------------------------------------------------------------------------
     Reveal and nav state
     ------------------------------------------------------------------------- */
  var fallback = document.documentElement.dataset.revealFallback;
  if (fallback) {
    window.clearTimeout(Number(fallback));
    delete document.documentElement.dataset.revealFallback;
  }

  var revealables = document.querySelectorAll(".reveal");
  if (reduced || !("IntersectionObserver" in window)) {
    revealables.forEach(function (el) { el.classList.add("seen"); });
  } else {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add("seen");
          io.unobserve(entry.target);
        }
      });
    }, { rootMargin: "0px 0px -12% 0px" });
    revealables.forEach(function (el) { io.observe(el); });
  }

  /* CSS scroll-target-group + :target-current drives active state natively
     where supported; fall back to IntersectionObserver elsewhere. */
  var navLinks = Array.prototype.slice.call(document.querySelectorAll('.nav a[href^="#"]'));
  if (!supportsScrollTargetGroup && navLinks.length && "IntersectionObserver" in window) {
    var sections = navLinks
      .map(function (a) { return document.querySelector(a.getAttribute("href")); })
      .filter(Boolean);

    var navObserver = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        navLinks.forEach(function (a) {
          var on = a.getAttribute("href") === "#" + entry.target.id;
          if (on) a.setAttribute("aria-current", "location");
          else a.removeAttribute("aria-current");
        });
      });
    }, { rootMargin: "-45% 0px -50% 0px" });

    sections.forEach(function (s) { navObserver.observe(s); });
  }
})();

/* ===========================================================================
   Guide table of contents.
   =========================================================================== */
(function () {
  "use strict";

  var rail = document.getElementById("guide-rail");
  var article = document.querySelector(".content");
  if (!rail || !article) return;

  var heads = Array.prototype.slice.call(article.querySelectorAll("h2[id]"));
  if (heads.length < 2) return;   /* a rail over one section is furniture */

  heads.forEach(function (h) {
    var a = document.createElement("a");
    a.href = "#" + h.id;
    a.textContent = h.textContent.trim();
    rail.appendChild(a);
  });

  var supportsScrollTargetGroup =
    typeof CSS !== "undefined" &&
    typeof CSS.supports === "function" &&
    CSS.supports("scroll-target-group", "auto");

  if (supportsScrollTargetGroup || !("IntersectionObserver" in window)) return;

  var links = Array.prototype.slice.call(rail.querySelectorAll("a"));
  var tocObserver = new IntersectionObserver(function (entries) {
    entries.forEach(function (entry) {
      if (!entry.isIntersecting) return;
      links.forEach(function (a) {
        var on = a.getAttribute("href") === "#" + entry.target.id;
        a.classList.toggle("here", on);
        if (on) a.setAttribute("aria-current", "location");
        else a.removeAttribute("aria-current");
      });
    });
  }, { rootMargin: "-90px 0px -70% 0px" });

  heads.forEach(function (h) { tocObserver.observe(h); });
})();
