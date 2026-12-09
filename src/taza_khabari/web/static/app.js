(function () {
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
      if (statusEl) statusEl.textContent = "Browser push enabled.";
      btn.textContent = "Push Enabled";
    } catch (err) {
      if (statusEl) statusEl.textContent = "Push setup failed: " + err.message;
      btn.disabled = false;
    }
  };

  window.updateTelegramPreview = function () {
    var form = document.getElementById("tg-studio-form");
    var out = document.getElementById("tg-live-preview");
    var btnRow = document.getElementById("tg-btn-preview");
    if (!form || !out) return;

    function val(name, def) {
      var el = form.elements[name];
      return el ? el.value : def;
    }
    function chk(name) {
      var el = form.elements[name];
      return el ? el.checked : false;
    }

    var brand = (val("header_brand", "TAZA KHABARI") || "TAZA KHABARI").trim();
    var emojiStyle = val("emoji_style", "standard");
    var summaryMode = val("summary_mode", "simple");
    var tplMode = val("template_mode", "structured");
    var customTpl = val("custom_template", "");
    var customFooter = (val("custom_footer", "") || "").trim();

    var headline = out.dataset.headline || "RBI keeps repo rate unchanged at 6.25%; issues Sovereign Gold Bond schedule";
    var summary = out.dataset.summary || "The Monetary Policy Committee voted to retain the policy repo rate at 6.25% while outlining upcoming Sovereign Gold Bond redemption dates.";
    var topic = out.dataset.topic || "Gold & Silver";
    var sourceName = out.dataset.source || "RBI Press Releases";
    var url = out.dataset.url || "https://rbi.org.in/press-release/sample-repo-gold";
    var score = out.dataset.score || "87";

    var levelBadge = emojiStyle === "standard" ? "🔴 BREAKING" : "BREAKING";
    var brandPrefix = emojiStyle === "none" ? brand : "💎 " + brand;
    var verIcon = emojiStyle === "none" ? "Confirmed by" : "✅ Confirmed by";
    var clockIcon = emojiStyle === "none" ? "Published" : "🕒 Published";
    var linkIcon = emojiStyle === "none" ? "Source:" : "🔗";
    var infoIcon = emojiStyle === "none" ? "Note:" : "ℹ️";

    var useSummary = (summary && summaryMode !== "simple" && summaryMode !== "headline") ? summary : "";
    var disclaimer = chk("show_disclaimer") ? (infoIcon + " Information only, not investment advice.") : "";

    if (tplMode === "custom" && customTpl.trim()) {
      var vars = {
        brand: brand,
        level: levelBadge,
        topic: topic,
        headline: headline,
        summary: useSummary,
        verification: verIcon + ": " + sourceName,
        sources: sourceName,
        published: "14:32 IST",
        fetched: "14:33 IST",
        score: score,
        links: url,
        disclaimer: disclaimer,
        footer: customFooter
      };
      var rendered = customTpl;
      Object.keys(vars).forEach(function (k) {
        rendered = rendered.split("{" + k + "}").join(vars[k]);
      });
      out.textContent = rendered.replace(/\n{3,}/g, "\n\n").trim();
    } else {
      var headerParts = [brandPrefix];
      if (chk("show_level_badge")) headerParts.push(levelBadge);
      if (chk("show_topic")) headerParts.push(topic);
      var lines = [headerParts.join(" | "), headline];
      if (useSummary) lines.push(useSummary);
      if (chk("show_verification")) {
        lines.push(chk("show_sources") ? (verIcon + ": " + sourceName) : verIcon);
      } else if (chk("show_sources")) {
        lines.push((emojiStyle === "none" ? "Sources: " : "📰 Sources: ") + sourceName);
      }
      if (chk("show_timestamps") && chk("show_score")) {
        lines.push(clockIcon + " 14:32 IST · fetched 14:33 IST · score " + score);
      } else if (chk("show_timestamps")) {
        lines.push(clockIcon + " 14:32 IST · fetched 14:33 IST");
      } else if (chk("show_score")) {
        lines.push("Score " + score);
      }
      if (chk("show_links")) {
        lines.push(linkIcon + " " + url);
      }
      if (disclaimer) lines.push(disclaimer);
      if (customFooter) lines.push(customFooter);
      out.textContent = lines.join("\n");
    }

    if (btnRow) {
      btnRow.style.display = chk("include_inline_buttons") ? "grid" : "none";
    }
  };

  document.addEventListener("DOMContentLoaded", function () {
    var form = document.getElementById("tg-studio-form");
    if (form) {
      form.addEventListener("input", window.updateTelegramPreview);
      form.addEventListener("change", window.updateTelegramPreview);
    }
  });
})();
