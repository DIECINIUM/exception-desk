(function () {
  "use strict";

  // Avoid accidental double submits. The server is idempotent either way.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (form.dataset.submitting === "1") {
      event.preventDefault();
      return;
    }
    form.dataset.submitting = "1";
    var submitter = event.submitter;
    // Disable after the browser has captured the clicked button's name/value.
    window.setTimeout(function () {
      form.querySelectorAll("button").forEach(function (button) {
        button.disabled = true;
      });
      if (submitter && form.dataset.busyLabel) {
        submitter.textContent = form.dataset.busyLabel;
      }
    }, 0);
  });

  // "Copy" buttons, for example next to the Stripe test card number.
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy]");
    if (!button || !navigator.clipboard) {
      return;
    }
    navigator.clipboard.writeText(button.dataset.copy).then(function () {
      var label = button.textContent;
      button.textContent = "Copied";
      window.setTimeout(function () {
        button.textContent = label;
      }, 1500);
    });
  });

  // Pages restored from the back/forward cache may show stale state.
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      window.location.reload();
    }
  });

  // While an invoice is being created or awaits payment, poll the database-backed
  // status and reload when it changes (for example after the Stripe webhook marks it Paid).
  var body = document.body;
  var url = body.dataset.statusUrl;
  var status = body.dataset.status;
  var intervals = { creating: 2000, awaiting_payment: 4000, failed: 0 };
  if (!url || !intervals[status]) {
    return;
  }
  var started = Date.now();
  var timer = null;

  function schedule() {
    window.clearTimeout(timer);
    if (Date.now() - started < 30 * 60 * 1000) {
      timer = window.setTimeout(check, intervals[status]);
    }
  }

  function check() {
    fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin", cache: "no-store" })
      .then(function (response) {
        return response.ok ? response.json() : null;
      })
      .then(function (data) {
        if (data && data.status && data.status !== status) {
          window.location.reload();
          return;
        }
        schedule();
      })
      .catch(schedule);
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      check();
    }
  });
  schedule();
})();
