// The Synedara Console: small plain JavaScript (guide Phase 7.0). Pages work without it; it only adds
// live job progress (polling), moves focus to an error summary, and trims the AI forms to what a provider needs.
(function () {
  "use strict";
  var errors = document.querySelector(".errors");
  if (errors) { errors.focus(); }

  // The Rules page: the previews follow the editor (rules, then the generated part in data-tail).
  var rules = document.getElementById("rules");
  var previews = document.querySelectorAll("pre[data-tail]");
  if (rules && previews.length) {
    // The characters Python's str.strip() removes (the CLI strips the saved text the same way).
    var edges = /^[\t\n\x0b\x0c\r\x1c-\x1f\x85 \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\x0b\x0c\r\x1c-\x1f\x85 \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;
    rules.addEventListener("input", function () {
      var text = rules.value.replace(edges, "");
      previews.forEach(function (pre) {
        pre.textContent = (text ? text + "\n\n" : "") + pre.getAttribute("data-tail");
      });
    });
  }
  // A copy button copies the exact text of the field named in data-copy. The clipboard API exists only on a
  // secure origin (the Console over HTTPS); over plain HTTP the field is selected and copied the older way.
  document.querySelectorAll("button[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var source = document.getElementById(button.getAttribute("data-copy"));
      var done = document.getElementById("copy-status");
      function say(text) { if (done) { done.textContent = text; } }
      function fallback() {
        source.focus();
        source.select();
        var copied = false;
        try { copied = document.execCommand("copy"); } catch (error) { copied = false; }
        say(copied ? "Copied." : "Not copied: the text is selected; copy it with the keyboard.");
      }
      if (window.isSecureContext && navigator.clipboard) {
        navigator.clipboard.writeText(source.value).then(function () { say("Copied."); }, fallback);
      } else {
        fallback();
      }
    });
  });

  // The AI forms: each LLM shows only the fields its provider needs (the option's data-needs; without
  // JavaScript every field shows with its hint), and a model fetch says it is asking the provider.
  document.querySelectorAll("fieldset.llm[data-entry]").forEach(function (set) {
    var select = set.querySelector("select[data-provider]");
    if (!select) { return; }
    function show() {
      var option = select.options[select.selectedIndex];
      var known = option && option.hasAttribute("data-needs");  // without it (inherit, kept, not loaded): all
      var needs = known ? option.getAttribute("data-needs").split(" ") : [];
      set.querySelectorAll("[data-need]").forEach(function (part) {
        part.hidden = known && !part.getAttribute("data-need").split(" ").some(function (need) {
          return need && needs.indexOf(need) !== -1;
        });
        // a hidden field is not sent: a value typed for another provider never reaches this one
        part.querySelectorAll("input, textarea, button").forEach(function (field) { field.disabled = part.hidden; });
      });
    }
    select.addEventListener("change", show);
    show();
  });
  document.querySelectorAll("button[data-fetch]").forEach(function (button) {
    button.addEventListener("click", function () {
      var said = document.getElementById("fetch-status");
      if (said) { said.textContent = "Asking the provider for its models (up to 30 seconds) ..."; }
    });
  });

  // Every running job on the page (its status carries data-job and names its output in data-output).
  document.querySelectorAll("strong[data-job][data-output]").forEach(function (status) {
    var output = document.getElementById(status.getAttribute("data-output"));
    if (!output || status.textContent !== "running") { return; }
    var count = parseInt(status.getAttribute("data-count"), 10) || 0;
    var job = status.getAttribute("data-job");

    function poll() {
      fetch("/jobs/" + encodeURIComponent(job) + "/events?after=" + count, { credentials: "same-origin" })
        .then(function (response) {
          if (!response.ok) { throw new Error("HTTP " + response.status); }
          return response.json();
        })
        .then(function (data) {
          data.events.forEach(function (event) {
            if (event.event === "line") { output.appendChild(document.createTextNode(event.text + "\n")); }
          });
          count = data.count;
          status.textContent = data.status;
          if (data.status === "running") { setTimeout(poll, 1000); } else { window.location.reload(); }
        })
        .catch(function (error) {
          status.textContent = "running (progress not read: " + error.message + "; reload the page)";
        });
    }
    setTimeout(poll, 1000);
  });
})();
