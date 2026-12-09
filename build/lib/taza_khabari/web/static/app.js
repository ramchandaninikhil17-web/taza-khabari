(function () {
  var saved = localStorage.getItem("tk_theme");
  if (saved === "light" || saved === "dark") {
    document.documentElement.setAttribute("data-theme", saved);
  }
  window.toggleTkTheme = function () {
    var cur = document.documentElement.getAttribute("data-theme") || "dark";
    var next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("tk_theme", next);
  };
  window.toggleTkNav = function () {
    var nav = document.getElementById("tk-nav-links");
    if (nav) nav.classList.toggle("open");
  };

  function urlBase64ToUint8Array(base64String) {
    var padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    var base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    var rawData = window.atob(base64);
    var outputArray = new Uint8Array(rawData.length);
    for (var i = 0; i < rawData.length; ++i) {
      outputArray[i] = rawData.charCodeAt(i);
    }
    return outputArray;
  }

  window.subscribeTkPush = async function (btn) {
    var statusEl = document.getElementById("push-status");
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      if (statusEl) statusEl.textContent = "Push notifications are not supported in this browser.";
      return;
    }
    try {
      btn.disabled = true;
      var reg = await navigator.serviceWorker.register("/sw.js");
      var keyResp = await fetch("/api/v1/push/vapid-public-key");
      var keyData = await keyResp.json();
      var perm = await Notification.requestPermission();
      if (perm !== "granted") {
        if (statusEl) statusEl.textContent = "Notification permission denied.";
        btn.disabled = false;
        return;
      }
      var sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(keyData.publicKey)
      });
      var j = sub.toJSON();
      await fetch("/api/v1/push/subscribe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          endpoint: j.endpoint,
          p256dh: (j.keys && j.keys.p256dh) || "",
          auth: (j.keys && j.keys.auth) || ""
        })
      });
      if (statusEl) statusEl.textContent = "Push alerts enabled on this device!";
      btn.textContent = "🔔 Push Enabled";
    } catch (err) {
      if (statusEl) statusEl.textContent = "Push setup failed: " + err.message;
      btn.disabled = false;
    }
  };
})();
