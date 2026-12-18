(() => {
  if (window !== top || window.__benchmarkObserver) return;

  const decoded = new WeakMap();
  const blockers = [
    "[data-lazy-fallback]", ".sk", ".skeleton", ".spin", ".spinner",
    '[aria-busy="true"]', '[role="alert"]:not(:empty)', ".error", ".empty:has(.eicon.bad)",
  ].join(",");

  function rendered(element) {
    return element.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  }

  function contentRoot(ready) {
    if (!document.body || ready() !== true) return null;
    const root = document.activeElement?.closest("dialog[open]") || document.querySelector("dialog[open]") ||
      document.querySelector("main") || document.body;
    if (root.matches(blockers)) return null;
    for (const blocker of root.querySelectorAll(blockers)) {
      if (rendered(blocker)) return null;
    }
    for (const message of root.querySelectorAll('[role="status"]')) {
      if (rendered(message) && /^\s*(Checking|Loading)\b/i.test(message.innerText)) return null;
    }
    if (/(Checking|Loading)/i.test(root.textContent) &&
        /^\s*(Checking|Loading)\b.*(?:…|\.\.\.)\s*$/im.test(root.innerText)) return null;
    return root;
  }

  function inViewport(image) {
    const rect = image.getBoundingClientRect();
    return rect.width && rect.height && rect.bottom > 0 && rect.top < innerHeight &&
      rect.right > 0 && rect.left < innerWidth && rendered(image);
  }

  function isDecoded(image) {
    const source = image.currentSrc;
    if (!image.complete || !source || !image.naturalWidth) return false;
    const entry = decoded.get(image);
    if (entry?.source === source) return entry.done;
    const current = { source, done: false };
    decoded.set(image, current);
    image.decode().then(() => { current.done = true; }, () => {
      if (decoded.get(image) === current) decoded.delete(image);
    });
    return false;
  }

  function artwork() {
    let visible = 0;
    let pending = false;
    for (const image of document.images) {
      if (!inViewport(image)) continue;
      visible++;
      if (!isDecoded(image)) pending = true;
    }
    return pending ? null : visible;
  }

  function measuring(start, ready, navigation) {
    const gaps = [];
    let previous = navigation ? null : start;
    let dom = null;
    let visible = null;
    let upper = null;
    let settled = null;
    let frame;
    const entries = [];
    const timing = new PerformanceObserver(list => entries.push(...list.getEntries()));
    const entryTypes = PerformanceObserver.supportedEntryTypes.filter(type =>
      type === "resource" || type === "longtask");
    const longTasks = entryTypes.includes("longtask");
    const resourceTiming = entryTypes.includes("resource");
    if (entryTypes.length) timing.observe({ entryTypes });

    // Start decoding at the DOM change or load, without waiting a polling frame.
    function changed() {
      if (dom === null && contentRoot(ready)) {
        dom = performance.now();
        artwork();
      }
    }
    const changes = new MutationObserver(changed);
    changes.observe(document, { childList: true, subtree: true, attributes: true, characterData: true });
    document.addEventListener("load", changedImage, true);
    function changedImage(event) {
      const image = event.target;
      if (image instanceof HTMLImageElement && dom !== null && inViewport(image)) isDecoded(image);
    }

    function stop() {
      cancelAnimationFrame(frame);
      changes.disconnect();
      timing.disconnect();
      document.removeEventListener("load", changedImage, true);
    }

    function tick() {
      const now = performance.now();
      if (previous !== null) gaps.push(now - previous);
      previous = now;
      frame = requestAnimationFrame(tick);

      const root = contentRoot(ready);
      if (!root) {
        dom = visible = upper = settled = null;
        return;
      }
      dom ??= performance.now();
      const images = artwork();
      const poster = root.querySelector(".lib-open");
      if (poster) {
        const rect = poster.getBoundingClientRect();
        if (!poster.contains(document.elementFromPoint(rect.left + 10, rect.top + 10))) {
          visible = upper = settled = null;
          return;
        }
      }
      if (images === null || document.activeViewTransition || document.hidden ||
          !rendered(root) || root.closest("[inert]") || getComputedStyle(root).pointerEvents === "none") {
        visible = upper = settled = null;
        return;
      }

      const moving = document.getAnimations().some(animation =>
        (animation.pending || animation.playState === "running") &&
        Number.isFinite(animation.effect?.getComputedTiming().endTime));
      const at = performance.now();
      if (visible === null) visible = at;
      else upper ??= now;
      if (moving) {
        settled = null;
        return;
      }
      if (settled === null) {
        settled = at;
        return;
      }

      // A second sample confirms stability. Only the first eligible frame is billed.
      entries.push(...timing.takeRecords());
      stop();
      const resources = entries.filter(e => e.entryType === "resource" &&
        /^https?:/.test(e.name) && e.startTime >= start && e.startTime <= settled);
      if (navigation) resources.push(...performance.getEntriesByType("navigation"));
      let cached = 0;
      let unknown = 0;
      let bytes = 0;
      for (const { deliveryType, transferSize } of resources) {
        const hit = deliveryType === "cache";
        if (hit) cached++;
        if (Number.isSafeInteger(transferSize) && (transferSize > 0 || (transferSize === 0 && hit))) {
          bytes += transferSize;
        } else {
          unknown++;
        }
      }
      const tasks = entries.filter(e => e.entryType === "longtask" &&
        e.startTime + e.duration > start && e.startTime <= settled);
      let overflow = 0;
      for (const container of document.querySelectorAll("html, .scroll, dialog[open]")) {
        overflow = Math.max(overflow, container.scrollWidth - container.clientWidth);
      }
      observer.result = {
        start: performance.timeOrigin + start,
        end: performance.timeOrigin + settled,
        dom_ms: dom - start,
        visible_ms: visible - start,
        visible_lower_ms: visible - start,
        visible_upper_ms: upper - start,
        settled_ms: settled - start,
        settled_upper_ms: now - start,
        visible_images: images,
        overflow_px: overflow,
        resource_names: resourceTiming ? resources.map(e => e.name) : null,
        resource_entries: resourceTiming ? resources.length : null,
        cached_entries: resourceTiming && "deliveryType" in PerformanceResourceTiming.prototype ? cached : null,
        unknown_transfer_entries: resourceTiming ? unknown : null,
        known_transfer_bytes: resourceTiming && (!unknown || unknown < resources.length) ? bytes : null,
        frame_gaps_ms: gaps,
        max_frame_gap_ms: Math.max(...gaps),
        stalls: gaps.filter(gap => gap > 50).length,
        long_tasks: longTasks ? tasks.length : null,
        long_task_durations_ms: longTasks ? tasks.map(task => task.duration) : null,
        dropped_frames: null,
      };
    }
    frame = requestAnimationFrame(tick);
    return () => {
      stop();
      return { dom_ready: dom !== null, visible_ready: visible !== null, settled_ready: settled !== null };
    };
  }

  let link;
  function onLink(event) {
    link[event.type]++;
    window.__benchmarkLink({ ...link });
  }

  function watchLink(attempt, incoming) {
    link = { attempt, incoming, offline: 0, online: 0 };
    window.addEventListener("offline", onLink);
    window.addEventListener("online", onLink);
  }

  let pending;
  let finish;
  const observer = window.__benchmarkObserver = {
    result: null,
    cancel() {
      window.removeEventListener("offline", onLink);
      window.removeEventListener("online", onLink);
      const progress = finish?.() ?? { dom_ready: false, visible_ready: false, settled_ready: false };
      const triggered = Boolean(finish);
      pending = finish = null;
      observer.result = null;
      return { online_end: navigator.onLine, link, triggered, ...progress };
    },
    arm(trigger, ready, attempt) {
      observer.cancel();
      watchLink(attempt, false);
      if (trigger !== "navigation") {
        // document.open() can discard listeners without replacing the window.
        window.addEventListener(trigger, onTrigger, true);
        pending = { trigger, ready };
      }
      return navigator.onLine;
    },
    navigate() {
      const { ready, attempt } = window.__benchmarkNavigation;
      watchLink(attempt, true);
      finish = measuring(0, ready, true);
      delete window.__benchmarkNavigation;
    },
  };

  function onTrigger(event) {
    if (pending?.trigger !== event.type) return;
    const { ready } = pending;
    pending = null;
    finish = measuring(event.timeStamp, ready, false);
  }

  for (const type of ["click", "keydown", "input", "hashchange"]) {
    window.addEventListener(type, onTrigger, true);
  }
  if (window.__benchmarkNavigation) observer.navigate();
})();
