(() => {
  const $ = (id) => document.getElementById(id);
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const status = $("remoteStatus");
  const controls = $("remoteControls");
  const startButton = $("remoteStart");
  const stopButton = $("remoteStop");
  const touchSurface = $("touchSurface");
  let controlId = null;
  let heartbeatTimer = null;
  let moveTimer = null;
  let pendingX = 0;
  let pendingY = 0;
  let requestChain = Promise.resolve();
  let dragging = false;
  let scrollRemainder = 0;
  const pointers = new Map();

  function setStatus(message, connected = Boolean(controlId), error = false) {
    status.textContent = message;
    status.classList.toggle("is-connected", connected);
    status.classList.toggle("is-error", error);
  }

  function enqueue(url, payload, { keepalive = false } = {}) {
    if (!controlId && url !== "/api/remote-mouse/start") return Promise.resolve(null);
    const body = url === "/api/remote-mouse/start" ? payload : { ...payload, control_id: controlId };
    const request = () => fetch(url, {
      method: "POST",
      credentials: "same-origin",
      keepalive,
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(body),
    }).then(async (response) => {
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || data.description || "Remote mouse connection failed.");
      return data;
    });
    const result = requestChain.then(request);
    requestChain = result.catch((error) => {
      if (controlId) disconnect(error.message || "Remote mouse disconnected.", true, true);
    });
    return result;
  }

  function clearTimers() {
    if (heartbeatTimer) clearInterval(heartbeatTimer);
    if (moveTimer) clearInterval(moveTimer);
    heartbeatTimer = moveTimer = null;
  }

  function disconnect(message = "Not connected", tellServer = true, error = false) {
    const oldId = controlId;
    controlId = null;
    clearTimers();
    pointers.clear();
    pendingX = pendingY = 0;
    scrollRemainder = 0;
    dragging = false;
    $("dragToggle").setAttribute("aria-pressed", "false");
    $("dragToggle").classList.remove("is-pressed");
    $("dragToggle").textContent = "Hold to drag";
    controls.hidden = true;
    startButton.hidden = false;
    startButton.disabled = false;
    setStatus(message, false, error);
    if (tellServer && oldId) {
      fetch("/api/remote-mouse/stop", {
        method: "POST", credentials: "same-origin", keepalive: true,
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({ control_id: oldId }),
      }).catch(() => {});
    }
  }

  startButton.addEventListener("click", async () => {
    startButton.disabled = true;
    setStatus("Connecting…", false);
    try {
      const data = await enqueue("/api/remote-mouse/start", {});
      controlId = data.control_id;
      controls.hidden = false;
      startButton.hidden = true;
      setStatus("Connected · move the cursor", true);
      heartbeatTimer = setInterval(() => enqueue("/api/remote-mouse/heartbeat", {}).catch(() => {}), 3000);
      moveTimer = setInterval(flushMovement, 40);
      touchSurface.focus({ preventScroll: true });
    } catch (error) {
      startButton.disabled = false;
      setStatus(error.message, false, true);
    }
  });

  stopButton.addEventListener("click", () => disconnect("Remote control stopped"));
  $("leftClick").addEventListener("click", () => enqueue("/api/remote-mouse/input", { action: "click", button: "left" }).catch(() => {}));
  $("rightClick").addEventListener("click", () => enqueue("/api/remote-mouse/input", { action: "click", button: "right" }).catch(() => {}));
  $("dragToggle").addEventListener("click", async (event) => {
    const next = !dragging;
    try {
      await enqueue("/api/remote-mouse/input", { action: "button", button: "left", pressed: next });
      dragging = next;
      event.currentTarget.setAttribute("aria-pressed", String(dragging));
      event.currentTarget.classList.toggle("is-pressed", dragging);
      event.currentTarget.textContent = dragging ? "Release drag" : "Hold to drag";
    } catch (_) { /* The queue handler updates the connection status. */ }
  });

  function averagePointerY() {
    let sum = 0;
    for (const point of pointers.values()) sum += point.y;
    return sum / pointers.size;
  }

  touchSurface.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    touchSurface.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  });

  touchSurface.addEventListener("pointermove", (event) => {
    if (!pointers.has(event.pointerId)) return;
    event.preventDefault();
    const beforeScrollY = pointers.size > 1 ? averagePointerY() : 0;
    const previous = pointers.get(event.pointerId);
    const dx = event.clientX - previous.x;
    const dy = event.clientY - previous.y;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size > 1) {
      const afterScrollY = averagePointerY();
      scrollRemainder += afterScrollY - beforeScrollY;
      while (Math.abs(scrollRemainder) >= 36) {
        const amount = scrollRemainder < 0 ? 1 : -1;
        scrollRemainder += scrollRemainder < 0 ? 36 : -36;
        enqueue("/api/remote-mouse/input", { action: "scroll", amount }).catch(() => {});
      }
    } else {
      pendingX += dx;
      pendingY += dy;
    }
  });

  function releasePointer(event) {
    pointers.delete(event.pointerId);
    if (touchSurface.hasPointerCapture(event.pointerId)) touchSurface.releasePointerCapture(event.pointerId);
  }
  touchSurface.addEventListener("pointerup", releasePointer);
  touchSurface.addEventListener("pointercancel", releasePointer);
  touchSurface.addEventListener("lostpointercapture", releasePointer);
  touchSurface.addEventListener("contextmenu", (event) => event.preventDefault());

  function flushMovement() {
    if (!controlId || (!pendingX && !pendingY)) return;
    const dx = Math.max(-250, Math.min(250, Math.round(pendingX)));
    const dy = Math.max(-250, Math.min(250, Math.round(pendingY)));
    pendingX -= dx;
    pendingY -= dy;
    enqueue("/api/remote-mouse/input", { action: "move", dx, dy }).catch(() => {});
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden && controlId) disconnect("Remote control stopped when this page was hidden");
  });
  window.addEventListener("pagehide", () => {
    if (controlId) disconnect("Remote control stopped", true);
  });
})();
