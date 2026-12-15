/* DVP local motion runtime — Rev130.1
 * Native IntersectionObserver + MutationObserver + Web Animations API.
 * React route and active-state changes are observed as well as inserted nodes.
 * Local-only; non-essential motion is disabled for reduced-motion preferences.
 */
(() => {
  "use strict";
  if (typeof window === "undefined" || typeof document === "undefined" || window.DVPMotion) return;

  const TARGET_SELECTOR = [
    ".service-health-card", ".home-metric", ".home-service-card", ".home-module-card", ".home-panel", ".home-new", ".home-list", ".home-workflow-list > li", ".src-top", ".src-tabs", ".src-card", ".src-job-row", ".src-alert-row", ".page-heading", ".page-head",
    ".src-section-head", ".analysis-intro", ".analysis-config-note", ".analysis-stat",
    ".analysis-panel", ".analysis-queue-item", ".analysis-queue-row", ".analysis-result-kpis > div",
    ".analysis-previews figure", ".analysis-tracking-grid article", ".analysis-patterns article", ".analysis-empty", ".analysis-pending",
    ".project-card", ".page-head", ".download-queue-item", ".download-history-item", ".export-stat", ".export-empty", ".export-mobile-card", ".exports-panel",
    ".pcard", ".module-card", ".stat-card", ".bin-item", ".bin-queue > .bq",
    ".tl-block", ".track-mark", ".clip", ".home-new", ".home-list", ".card[data-motion-reveal]",
    ".panel[data-motion-reveal]", ".ai-model-page > .card", ".ai-status-item", ".ai-section-intro",
    ".ai-connector", ".ai-explainer", ".ai-advanced", ".ai-anchor-nav", "[data-dvp-motion='reveal']"
  ].join(",");
  const REDUCED_QUERY = "(prefers-reduced-motion: reduce)";
  let started = false;
  let intersectionObserver = null;
  let mutationObserver = null;
  let mediaQuery = null;
  const pending = new WeakSet();
  const activeAnimations = new Set();
  let lastModuleClass = "";

  function reducedMotion() {
    return document.documentElement.dataset.dvpMotionPreference === "off" || document.documentElement.dataset.dvpMotion === "reduce" || !!mediaQuery?.matches;
  }

  function siblingIndex(element) {
    const parent = element.parentElement;
    if (!parent) return 0;
    const siblings = Array.from(parent.children).filter((node) => node.matches?.(TARGET_SELECTOR));
    const index = siblings.indexOf(element);
    return Math.max(0, index);
  }

  function animateVisible(element) {
    if (!element || element.dataset.dvpMotionDone === "true") return;
    element.classList.remove("dvp-motion-pending");
    element.dataset.dvpMotionDone = "true";
    if (reducedMotion() || typeof element.animate !== "function") return;

    const expressive = document.documentElement.dataset.dvpMotionPreference === "expressive";
    const delay = expressive ? Math.min(siblingIndex(element), 6) * 48 : 0;
    let animation;
    try {
      animation = element.animate(
        [
          { opacity: 0, transform: "translate3d(0, 11px, 0)" },
          { opacity: 1, transform: "translate3d(0, 0, 0)" }
        ],
        { duration: 540, ...(expressive ? {} : { duration: 180 }), delay, easing: "cubic-bezier(.16,1,.3,1)", fill: "both" }
      );
      activeAnimations.add(animation);
      animation.onfinish = () => {
        activeAnimations.delete(animation);
        animation.cancel();
      };
      animation.oncancel = () => activeAnimations.delete(animation);
    } catch {
      element.classList.remove("dvp-motion-pending");
    }
  }

  function register(element) {
    if (!(element instanceof Element) || pending.has(element) || element.dataset.dvpMotionSkip === "true") return;
    pending.add(element);
    if (reducedMotion() || !intersectionObserver) {
      element.dataset.dvpMotionDone = "true";
      return;
    }
    element.classList.add("dvp-motion-pending");
    intersectionObserver.observe(element);
  }

  function scan(root) {
    if (!root) return;
    if (root instanceof Element && root.matches(TARGET_SELECTOR)) register(root);
    root.querySelectorAll?.(TARGET_SELECTOR).forEach(register);
  }

  function animateElement(element, frames, options) {
    if (!element || reducedMotion() || typeof element.animate !== "function") return;
    try {
      const animation = element.animate(frames, options);
      activeAnimations.add(animation);
      animation.onfinish = () => { activeAnimations.delete(animation); animation.cancel(); };
      animation.oncancel = () => activeAnimations.delete(animation);
    } catch { /* Motion is decorative; controls must remain functional without WAAPI. */ }
  }

  function isCurrentNavigation(element) {
    return element.classList.contains("active") ||
      ["page", "location", "true"].includes(element.getAttribute("aria-current")) ||
      element.getAttribute("aria-selected") === "true";
  }

  function animateNavigationState(element) {
    if (!(element instanceof Element) || !element.matches(".admin-nav-item, .ai-anchor-nav button, [role='tab']")) return;
    const current = isCurrentNavigation(element);
    if (!current) {
      delete element.dataset.dvpActiveMotion;
      return;
    }
    if (element.dataset.dvpActiveMotion === "played") return;
    element.dataset.dvpActiveMotion = "played";
    /* Keep the glyph geometry immutable across entrypoints. Animate the fixed-size glyph slot;
       selected tabs without an icon receive opacity-only feedback on their own surface. */
    const slot = element.querySelector(".admin-nav-icon") || element;
    if (slot) animateElement(slot,
      [{ opacity: .68 }, { opacity: 1 }],
      { duration: 300, easing: "cubic-bezier(.16,1,.3,1)" }
    );
  }

  function scanNavigation(root = document) {
    if (!root) return;
    const selector = ".admin-nav-item, .ai-anchor-nav button, [role='tab']";
    if (root instanceof Element && root.matches(selector)) animateNavigationState(root);
    root.querySelectorAll?.(selector).forEach(animateNavigationState);
  }

  function animateModuleEntry(shell) {
    if (!shell || reducedMotion()) return;
    const page = shell.querySelector(".dvp-platform-content .trimmer-workspace-content > .dvp-trimmer-route > .page, .dvp-platform-content > .home, .dvp-platform-content .analysis-page, .dvp-platform-content .src-shell, .dvp-platform-content > .min-h-full > main, .dvp-platform-content > .page");
    if (!page) return;
    animateElement(page,
      [{ opacity: 0, transform: "translate3d(0,13px,0) scale(.996)" }, { opacity: 1, transform: "translate3d(0,0,0) scale(1)" }],
      { duration: 560, easing: "cubic-bezier(.16,1,.3,1)" }
    );
  }

  function currentModuleClass(shell) {
    return Array.from(shell?.classList || []).find((name) => name.startsWith("dvp-platform-module-")) || "";
  }

  function onMediaChange() {
    if (mediaQuery?.matches) {
      document.documentElement.dataset.dvpMotion = "reduce";
      activeAnimations.forEach((animation) => animation.cancel());
      activeAnimations.clear();
      document.querySelectorAll(".dvp-motion-pending").forEach((element) => {
        element.classList.remove("dvp-motion-pending");
        element.dataset.dvpMotionDone = "true";
        intersectionObserver?.unobserve(element);
      });
      return;
    }
    if (document.documentElement.dataset.dvpMotion === "reduce") {
      delete document.documentElement.dataset.dvpMotion;
      scan(document);
    }
  }

  function installPressFeedback() {
    const selector = [
      "button:not(:disabled)", ".btn:not(:disabled)", ".src-btn:not(:disabled)",
      ".mini:not(:disabled)", ".ib:not(:disabled)", ".src-icon-btn", ".btn-icon",
      ".admin-nav-group-toggle", ".seg-track", ".tl-block", ".clip", ".bin-item[draggable='true']"
    ].join(",");
    document.addEventListener("pointerdown", (event) => {
      if (reducedMotion() || event.button !== 0) return;
      const target = event.target instanceof Element ? event.target.closest(selector) : null;
      if (!target) return;
      target.classList.add("dvp-motion-pressed");
      const clear = () => target.classList.remove("dvp-motion-pressed");
      window.addEventListener("pointerup", clear, { once: true, passive: true });
      window.addEventListener("pointercancel", clear, { once: true, passive: true });
      window.setTimeout(clear, 220);
    }, { passive: true, capture: true });

    document.addEventListener("click", (event) => {
      if (reducedMotion()) return;
      const target = event.target instanceof Element ? event.target.closest(
        ".admin-nav-item, .nav-item, .src-tabs [role='tab'], .src-tabs button, .tab, [role='tab']"
      ) : null;
      const visual = target?.matches(".admin-nav-item")
        ? target.querySelector(".admin-nav-icon")
        : target?.querySelector("svg");
      if (!visual || typeof visual.animate !== "function") return;
      try {
        visual.animate(
          [{ opacity: .78 }, { opacity: 1 }],
          { duration: 160, easing: "cubic-bezier(.2,.8,.2,1)" }
        );
      } catch { /* The interaction itself must never depend on motion support. */ }
    }, { passive: true });
  }

  function init() {
    if (started || !document.body) return;
    started = true;
    mediaQuery = window.matchMedia?.(REDUCED_QUERY) || null;
    if (mediaQuery?.matches) document.documentElement.dataset.dvpMotion = "reduce";

    if (typeof window.IntersectionObserver === "function") {
      intersectionObserver = new IntersectionObserver((entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          animateVisible(entry.target);
          intersectionObserver.unobserve(entry.target);
        });
      }, { root: null, rootMargin: "0px 0px -6% 0px", threshold: 0.08 });
    }

    scan(document);
    scanNavigation(document);
    const shell = document.querySelector(".dvp-platform-shell");
    lastModuleClass = currentModuleClass(shell);
    if (typeof window.MutationObserver === "function") {
      mutationObserver = new MutationObserver((records) => {
        for (const record of records) {
          if (record.type === "childList") {
            record.addedNodes.forEach((node) => {
              if (node.nodeType === Node.ELEMENT_NODE) {
                scan(node);
                scanNavigation(node);
              }
            });
            continue;
          }
          if (record.type !== "attributes") continue;
          const target = record.target;
          if (target.matches?.(".admin-nav-item, .ai-anchor-nav button, [role='tab']")) animateNavigationState(target);
          if (target.matches?.(".dvp-platform-shell")) {
            const moduleClass = currentModuleClass(target);
            if (moduleClass && moduleClass !== lastModuleClass) {
              lastModuleClass = moduleClass;
              window.requestAnimationFrame(() => {
                animateModuleEntry(target);
                scanNavigation(target);
              });
            }
          }
        }
      });
      mutationObserver.observe(document.body, {
        childList: true, subtree: true, attributes: true, attributeOldValue: true,
        attributeFilter: ["class", "aria-current", "aria-selected"]
      });
    }
    window.addEventListener("hashchange", () => window.requestAnimationFrame(() => {
      scan(document);
      scanNavigation(document);
      animateModuleEntry(document.querySelector(".dvp-platform-shell"));
    }), { passive: true });
    installPressFeedback();
    mediaQuery?.addEventListener?.("change", onMediaChange);
    window.addEventListener("dvp-appearance", () => {
      if (!reducedMotion()) return;
      activeAnimations.forEach((animation) => animation.cancel());
      activeAnimations.clear();
      document.querySelectorAll(".dvp-motion-pending").forEach((element) => {
        element.classList.remove("dvp-motion-pending");
        element.dataset.dvpMotionDone = "true";
        intersectionObserver?.unobserve(element);
      });
    });
  }

  window.DVPMotion = {
    init,
    refresh: () => { scan(document); scanNavigation(document); animateModuleEntry(document.querySelector(".dvp-platform-shell")); },
    reducedMotion,
    version: "130.1"
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init, { once: true });
  else init();
})();
