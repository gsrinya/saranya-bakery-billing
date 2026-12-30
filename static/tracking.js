/* SARANYA BAKERY — Order Animations, Pin Pickers, Live Tracking & Demo Mode */
window.SaranyaTracking = (() => {
  const OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
  const OSM_ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors';

  function makeIcon(emoji, cls, title) {
    if (!window.L) return undefined;
    return L.divIcon({
      className: "sb-custom-marker",
      html: `<div class="sb-marker-chip ${cls}" title="${title}">${emoji}</div>`,
      iconSize: [30, 30],
      iconAnchor: [15, 15],
    });
  }

  function formatTime(isoStr) {
    if (!isoStr) return "not yet";
    const t = String(isoStr).replace("T", " ");
    return t.length >= 16 ? t.slice(0, 16) : t;
  }

  function isReducedMotion() {
    return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function openAnimationOverlay(id, autoCloseMs) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.remove("is-hidden", "is-fading");
    let timer = null;
    const closeNow = () => {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      el.classList.add("is-fading");
      setTimeout(() => el.classList.add("is-hidden"), isReducedMotion() ? 0 : 280);
    };
    const closeBtns = el.querySelectorAll("[data-anim-close]");
    closeBtns.forEach((btn) => {
      btn.onclick = closeNow;
    });
    el.onclick = (e) => {
      if (e.target === el) closeNow();
    };
    const onKey = (e) => {
      if (e.key === "Escape" && !el.classList.contains("is-hidden")) {
        closeNow();
        document.removeEventListener("keydown", onKey);
      }
    };
    document.addEventListener("keydown", onKey);
    if (autoCloseMs && autoCloseMs > 0) {
      timer = setTimeout(closeNow, autoCloseMs);
    }
  }

  function initAutoAnimations() {
    document.querySelectorAll("[data-auto-anim]").forEach((el) => {
      if (el.id) openAnimationOverlay(el.id, 6000);
    });
  }

  function initPinPicker(opts) {
    const mapEl = document.getElementById(opts.mapId);
    const latInput = document.getElementById(opts.latInputId);
    const lngInput = document.getElementById(opts.lngInputId);
    const statusEl = opts.statusId ? document.getElementById(opts.statusId) : null;
    const geoBtn = opts.geoBtnId ? document.getElementById(opts.geoBtnId) : null;
    const clearBtn = opts.clearBtnId ? document.getElementById(opts.clearBtnId) : null;
    if (!mapEl || !latInput || !lngInput || !window.L) return null;

    const initLat = latInput.value !== "" ? parseFloat(latInput.value) : opts.defaultLat;
    const initLng = lngInput.value !== "" ? parseFloat(lngInput.value) : opts.defaultLng;
    const map = L.map(mapEl, { zoomControl: true }).setView([initLat, initLng], latInput.value ? 16 : 13);
    L.tileLayer(OSM_TILE_URL, { maxZoom: 19, attribution: OSM_ATTRIBUTION, referrerPolicy: "strict-origin-when-cross-origin" }).addTo(map);

    let marker = null;
    const icon = makeIcon(opts.emoji || "P", opts.markerClass || "sb-marker-home", opts.label || "Pin");

    function setPin(lat, lng, msg) {
      const rLat = Number(lat).toFixed(6);
      const rLng = Number(lng).toFixed(6);
      latInput.value = rLat;
      lngInput.value = rLng;
      if (!marker) {
        marker = L.marker([lat, lng], { draggable: true, icon }).addTo(map);
        marker.on("dragend", () => {
          const pos = marker.getLatLng();
          setPin(pos.lat, pos.lng, "Pin updated.");
        });
      } else {
        marker.setLatLng([lat, lng]);
      }
      if (statusEl) statusEl.textContent = msg || `Pin set at ${rLat}, ${rLng}`;
    }

    if (latInput.value !== "" && lngInput.value !== "") {
      setPin(initLat, initLng, `Saved pin: ${Number(initLat).toFixed(5)}, ${Number(initLng).toFixed(5)}`);
    } else if (statusEl) {
      statusEl.textContent = opts.emptyText || "Tap the map to place your pin.";
    }

    map.on("click", (e) => {
      setPin(e.latlng.lat, e.latlng.lng, `Pin placed: ${e.latlng.lat.toFixed(5)}, ${e.latlng.lng.toFixed(5)}`);
    });

    if (geoBtn) {
      geoBtn.addEventListener("click", () => {
        if (!navigator.geolocation) {
          if (statusEl) statusEl.textContent = "Location is not supported by this browser. Tap the map to drop a pin.";
          return;
        }
        if (statusEl) statusEl.textContent = "Requesting your location permission...";
        navigator.geolocation.getCurrentPosition(
          (pos) => {
            const { latitude, longitude } = pos.coords;
            map.setView([latitude, longitude], 16);
            setPin(latitude, longitude, `Pin placed from your device: ${latitude.toFixed(5)}, ${longitude.toFixed(5)}`);
          },
          () => {
            if (statusEl) statusEl.textContent = "Location permission denied or unavailable. Please tap the map directly.";
          },
          { enableHighAccuracy: true, timeout: 10000, maximumAge: 15000 }
        );
      });
    }

    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        latInput.value = "";
        lngInput.value = "";
        if (marker) {
          map.removeLayer(marker);
          marker = null;
        }
        if (statusEl) statusEl.textContent = "Pin cleared.";
      });
    }

    setTimeout(() => map.invalidateSize(), 200);
    return map;
  }

  function initOrderTracker(opts) {
    const mapEl = document.getElementById(opts.mapId);
    const pillEl = document.getElementById(opts.pillId);
    const msgEl = document.getElementById(opts.msgId);
    const timeEl = document.getElementById(opts.timeId);
    if (!mapEl || !window.L) return null;

    const initial = opts.initial || {};
    const centerLat = (initial.bakery && initial.bakery.lat) ?? (initial.doorstep && initial.doorstep.lat) ?? (initial.rider && initial.rider.lat) ?? 16.9891;
    const centerLng = (initial.bakery && initial.bakery.lng) ?? (initial.doorstep && initial.doorstep.lng) ?? (initial.rider && initial.rider.lng) ?? 82.2475;

    const map = L.map(mapEl, { zoomControl: true }).setView([centerLat, centerLng], 14);
    L.tileLayer(OSM_TILE_URL, { maxZoom: 19, attribution: OSM_ATTRIBUTION, referrerPolicy: "strict-origin-when-cross-origin" }).addTo(map);

    let bakeryMarker = null;
    let doorMarker = null;
    let riderMarker = null;
    let fittedOnce = false;
    let pollTimer = null;

    function renderSnapshot(data) {
      const pts = [];
      if (data.bakery && data.bakery.lat != null && data.bakery.lng != null) {
        if (!bakeryMarker) {
          bakeryMarker = L.marker([data.bakery.lat, data.bakery.lng], {
            icon: makeIcon("B", "sb-marker-bakery", "Bakery"),
          }).addTo(map).bindPopup(data.bakery.label || "Saranya Bakery");
        }
        pts.push([data.bakery.lat, data.bakery.lng]);
      }
      if (data.doorstep && data.doorstep.lat != null && data.doorstep.lng != null) {
        if (!doorMarker) {
          doorMarker = L.marker([data.doorstep.lat, data.doorstep.lng], {
            icon: makeIcon("H", "sb-marker-home", "Delivery doorstep"),
          }).addTo(map).bindPopup("Your delivery doorstep");
        }
        pts.push([data.doorstep.lat, data.doorstep.lng]);
      }

      if (data.tracking_active && data.location_available && data.rider && data.rider.lat != null && data.rider.lng != null) {
        if (!riderMarker) {
          riderMarker = L.marker([data.rider.lat, data.rider.lng], {
            icon: makeIcon("R", "sb-marker-rider", "Delivery rider"),
          }).addTo(map).bindPopup(data.rider_name ? `Rider: ${data.rider_name}` : "Delivery rider");
        } else {
          riderMarker.setLatLng([data.rider.lat, data.rider.lng]);
        }
        pts.push([data.rider.lat, data.rider.lng]);
        if (pillEl) {
          pillEl.className = "sb-live-pill is-live";
          pillEl.textContent = "Live GPS";
        }
        if (msgEl) msgEl.textContent = data.rider_name ? `${data.rider_name} is on the way` : "Rider is on the way";
        if (timeEl) timeEl.textContent = `Updated: ${formatTime(data.rider.updated_at)}`;
      } else {
        if (riderMarker && !data.tracking_active) {
          map.removeLayer(riderMarker);
          riderMarker = null;
        }
        if (pillEl) {
          pillEl.className = data.tracking_active ? "sb-live-pill is-stale" : "sb-live-pill is-off";
          pillEl.textContent = data.tracking_active ? "Waiting for GPS" : (data.status_label || "Tracking off");
        }
        if (msgEl) {
          if (data.order_status === "delivered") {
            msgEl.textContent = "Order delivered. Live location sharing stopped.";
          } else if (data.order_status === "cancelled") {
            msgEl.textContent = "Order cancelled. Live location sharing stopped.";
          } else if (data.tracking_active) {
            msgEl.textContent = data.rider && data.rider.updated_at
              ? "Rider GPS unavailable right now — showing last known status."
              : "Live location not shared yet — showing bakery & doorstep pins.";
          } else {
            msgEl.textContent = `Status: ${data.status_label || data.order_status}. Live tracking begins when out for delivery.`;
          }
        }
        if (timeEl) {
          timeEl.textContent = data.rider && data.rider.updated_at
            ? `Last update: ${formatTime(data.rider.updated_at)}`
            : "No GPS update yet";
        }
      }

      if (!fittedOnce && pts.length > 0) {
        if (pts.length === 1) {
          map.setView(pts[0], 15);
        } else {
          map.fitBounds(pts, { padding: [34, 34], maxZoom: 16 });
        }
        fittedOnce = true;
      }

      // Poll every 10s ONLY while order is actively out for delivery
      if (data.tracking_active && data.order_status === "out_for_delivery" && opts.pollUrl) {
        if (!pollTimer) {
          pollTimer = setInterval(async () => {
            try {
              const resp = await fetch(opts.pollUrl, { headers: { Accept: "application/json" } });
              if (!resp.ok) return;
              const fresh = await resp.json();
              if (fresh && fresh.ok) {
                renderSnapshot(fresh);
                if (!fresh.tracking_active || fresh.order_status !== "out_for_delivery") {
                  clearInterval(pollTimer);
                  pollTimer = null;
                }
              }
            } catch {
              if (pillEl) {
                pillEl.className = "sb-live-pill is-stale";
                pillEl.textContent = "Reconnecting";
              }
            }
          }, 10000);
        }
      } else if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    renderSnapshot(initial);
    setTimeout(() => map.invalidateSize(), 200);
    window.addEventListener("beforeunload", () => {
      if (pollTimer) clearInterval(pollTimer);
    });
    return map;
  }

  function initRiderSharing(csrfToken) {
    let activeWatchId = null;
    let activeInterval = null;
    let activeBtn = null;
    let activeOrderId = null;
    let latestCoords = null;

    function stopSharing(msg) {
      if (activeWatchId !== null && navigator.geolocation) {
        navigator.geolocation.clearWatch(activeWatchId);
        activeWatchId = null;
      }
      if (activeInterval !== null) {
        clearInterval(activeInterval);
        activeInterval = null;
      }
      if (activeBtn) {
        activeBtn.textContent = "Share live location";
        activeBtn.setAttribute("aria-pressed", "false");
        const statusEl = document.getElementById(`rider-loc-status-${activeOrderId}`);
        if (statusEl && msg) statusEl.textContent = msg;
      }
      activeBtn = null;
      activeOrderId = null;
      latestCoords = null;
    }

    async function sendUpdate(orderId, url, lat, lng) {
      const statusEl = document.getElementById(`rider-loc-status-${orderId}`);
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrfToken,
          },
          body: JSON.stringify({ lat, lng }),
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.status === 409 || resp.status === 403) {
          stopSharing(data.error || "Delivery is no longer active. Location sharing stopped.");
          return;
        }
        if (!resp.ok || !data.ok) {
          if (statusEl) statusEl.textContent = data.error || "Could not send location update.";
          return;
        }
        if (statusEl) {
          statusEl.textContent = `Sharing live GPS · last sent ${formatTime(data.updated_at)} (${Number(lat).toFixed(4)}, ${Number(lng).toFixed(4)})`;
        }
      } catch {
        if (statusEl) statusEl.textContent = "Network issue — retrying in 10 seconds.";
      }
    }

    document.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-rider-share]");
      if (!btn) return;
      const orderId = btn.dataset.orderId;
      const url = btn.dataset.url;
      const statusEl = document.getElementById(`rider-loc-status-${orderId}`);

      if (activeOrderId === orderId) {
        stopSharing("Live location sharing paused.");
        return;
      }
      if (activeOrderId !== null) {
        stopSharing("Stopped sharing for previous order.");
      }
      if (!navigator.geolocation) {
        if (statusEl) statusEl.textContent = "GPS is not available on this device/browser. You can still update order status manually.";
        return;
      }
      activeBtn = btn;
      activeOrderId = orderId;
      btn.textContent = "Stop sharing";
      btn.setAttribute("aria-pressed", "true");
      if (statusEl) statusEl.textContent = "Waiting for GPS permission...";

      const pushNow = () => {
        if (latestCoords) {
          sendUpdate(orderId, url, latestCoords.lat, latestCoords.lng);
        }
      };

      activeWatchId = navigator.geolocation.watchPosition(
        (pos) => {
          const isFirst = latestCoords === null;
          latestCoords = { lat: pos.coords.latitude, lng: pos.coords.longitude };
          if (isFirst) pushNow();
        },
        () => {
          stopSharing("Location permission denied or unavailable. Delivery status still works without live GPS.");
        },
        { enableHighAccuracy: true, timeout: 12000, maximumAge: 5000 }
      );
      activeInterval = setInterval(pushNow, 10000);
    });

    // Stop sharing immediately when Rider clicks "Delivered"
    document.addEventListener("submit", (e) => {
      if (e.target.matches("[data-stop-rider-sharing]")) {
        stopSharing("Stopping live GPS sharing...");
      }
    });
    window.addEventListener("beforeunload", () => stopSharing());
  }

  function initDemoTracker(opts) {
    const mapEl = document.getElementById(opts.mapId);
    const msgEl = document.getElementById(opts.msgId);
    const timeEl = document.getElementById(opts.timeId);
    const playBtn = document.getElementById(opts.playBtnId);
    const pauseBtn = document.getElementById(opts.pauseBtnId);
    const resetBtn = document.getElementById(opts.resetBtnId);
    if (!mapEl || !window.L) return null;

    const baseLat = opts.bakeryLat;
    const baseLng = opts.bakeryLng;
    // Clearly simulated sample route offsets for portfolio demo only
    const route = [
      [baseLat, baseLng],
      [baseLat + 0.0022, baseLng + 0.0018],
      [baseLat + 0.0044, baseLng + 0.0031],
      [baseLat + 0.0061, baseLng + 0.0052],
      [baseLat + 0.0082, baseLng + 0.0074],
      [baseLat + 0.0100, baseLng + 0.0091],
    ];
    const dest = route[route.length - 1];

    const map = L.map(mapEl, { zoomControl: true }).setView(route[2], 14);
    L.tileLayer(OSM_TILE_URL, { maxZoom: 19, attribution: OSM_ATTRIBUTION, referrerPolicy: "strict-origin-when-cross-origin" }).addTo(map);
    L.polyline(route, { color: "#4b3f8f", weight: 4, dashArray: "6 6", opacity: 0.7 }).addTo(map);
    L.marker(route[0], { icon: makeIcon("B", "sb-marker-bakery", "Sample bakery") }).addTo(map).bindPopup("DEMO: Sample Bakery");
    L.marker(dest, { icon: makeIcon("H", "sb-marker-home", "Sample doorstep") }).addTo(map).bindPopup("DEMO: Sample Customer Doorstep");
    const riderMarker = L.marker(route[0], { icon: makeIcon("R", "sb-marker-rider", "Simulated rider"), zIndexOffset: 500 }).addTo(map).bindPopup("DEMO: Simulated Rider");
    map.fitBounds(route, { padding: [36, 36], maxZoom: 15 });

    const stepsOrder = ["new", "accepted", "preparing", "out_for_delivery", "delivered"];
    let idx = 0;
    let timer = null;

    function updateTimeline(statusKey) {
      const curIdx = stepsOrder.indexOf(statusKey);
      document.querySelectorAll("[data-demo-step]").forEach((node) => {
        const sIdx = stepsOrder.indexOf(node.dataset.demoStep);
        node.classList.remove("done", "current");
        const dot = node.querySelector(".trk-dot");
        if (sIdx < curIdx) {
          node.classList.add("done");
          if (dot) dot.textContent = "✓";
        } else if (sIdx === curIdx) {
          node.classList.add("current");
          if (dot) dot.textContent = String(sIdx + 1);
        } else {
          if (dot) dot.textContent = String(sIdx + 1);
        }
      });
    }

    function stopSim() {
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
    }

    function setStep(i) {
      idx = Math.max(0, Math.min(route.length - 1, i));
      riderMarker.setLatLng(route[idx]);
      const now = new Date();
      if (timeEl) timeEl.textContent = `Simulated update: ${now.toTimeString().slice(0, 8)}`;
      if (idx === 0) {
        updateTimeline("preparing");
        if (msgEl) msgEl.textContent = "DEMO: Order packed at bakery — press Play to simulate dispatch.";
      } else if (idx < route.length - 1) {
        updateTimeline("out_for_delivery");
        if (msgEl) msgEl.textContent = `DEMO: Simulated rider moving (stop ${idx + 1} of ${route.length}).`;
      } else {
        updateTimeline("delivered");
        if (msgEl) msgEl.textContent = "DEMO: Simulated rider arrived — order delivered!";
        stopSim();
        openAnimationOverlay("anim-delivered", 4200);
      }
    }

    if (playBtn) {
      playBtn.addEventListener("click", () => {
        if (idx >= route.length - 1) setStep(0);
        if (timer) return;
        setStep(idx === 0 ? 1 : idx);
        timer = setInterval(() => setStep(idx + 1), 1600);
      });
    }
    if (pauseBtn) {
      pauseBtn.addEventListener("click", () => {
        stopSim();
        if (msgEl) msgEl.textContent = "DEMO: Simulation paused.";
      });
    }
    if (resetBtn) {
      resetBtn.addEventListener("click", () => {
        stopSim();
        setStep(0);
      });
    }
    document.querySelectorAll("[data-preview-anim]").forEach((btn) => {
      btn.addEventListener("click", () => {
        openAnimationOverlay(btn.dataset.previewAnim, 6000);
      });
    });

    setStep(0);
    setTimeout(() => map.invalidateSize(), 200);
    return map;
  }

  return {
    openAnimationOverlay,
    initAutoAnimations,
    initPinPicker,
    initOrderTracker,
    initRiderSharing,
    initDemoTracker,
  };
})();

document.addEventListener("DOMContentLoaded", () => {
  if (window.SaranyaTracking) {
    window.SaranyaTracking.initAutoAnimations();
  }
});
