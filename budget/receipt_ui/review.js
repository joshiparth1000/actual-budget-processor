// Redeem the email fragment once. Only a user's submit event can save a form.
const content = document.getElementById("content");
const feedback = document.getElementById("feedback");
function showError(message) {
  feedback.textContent = message;
  feedback.hidden = false;
  feedback.focus();
}
async function send(path, body, opening = false, submitter = null) {
  feedback.hidden = true;
  content.setAttribute("aria-busy", "true");
  const button = content.querySelector("button.primary");
  if (button) button.disabled = true;
  try {
    const response = await fetch(path, {
      method: "POST",
      body,
      redirect: "error",
      mode: "same-origin",
    });
    const doc = new DOMParser().parseFromString(
      await response.text(),
      "text/html",
    );
    const result = doc.getElementById("content");
    if (!result) throw new Error("Unexpected response");
    if (!response.ok && !opening && response.status !== 410) {
      const mappings = content.querySelector("#mappings");
      if (mappings) {
        for (const panel of result.querySelectorAll("[data-columns]")) {
          mappings.querySelector("#" + panel.id)?.remove();
          mappings.append(panel);
        }
      }
      showError(
        result.querySelector("p")?.textContent ||
          "Check the form and try again.",
      );
      if (mappings?.children.length)
        mappings.scrollIntoView({ block: "start" });
      return;
    }
    const forgotten = result.querySelector("#forgotten");
    if (forgotten) {
      const panel = content.querySelector("#aliases");
      submitter.closest("p").remove();
      const remaining = panel.querySelectorAll("button").length;
      if (remaining) {
        panel.querySelector("summary").textContent =
          "Remembered merchants (" + remaining + ")";
      } else panel.remove();
      feedback.textContent = forgotten.textContent;
      feedback.hidden = false;
      return;
    }
    const discarded = result.querySelector("#discarded");
    if (discarded) {
      content
        .querySelector("#unfinished")
        .closest("form")
        .replaceWith(discarded);
      return;
    }
    const comparison = content.querySelector("#comparison");
    const saved = result.querySelector("[data-submitted-change]");
    if (comparison && saved) {
      const projection = comparison.querySelector("#projection");
      projection.dataset.submitted = String(
        Number(projection.dataset.submitted) +
          Number(saved.dataset.submittedChange),
      );
      saved.after(comparison);
    }
    content.replaceChildren(...result.childNodes);
    updateCount();
    document.title =
      (content.querySelector("h1,h2")?.textContent || "Review") +
      " · Actual Budget";
    content.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  } catch {
    if (opening) content.replaceChildren();
    showError(
      opening
        ? "Unable to open the review. Try the latest link from your email."
        : body.has("files")
          ? "The comparison was interrupted. Reopen statement access to resume a pending review or retry the upload."
          : "We couldn’t confirm the result. Check the transaction before submitting again.",
    );
  } finally {
    content.removeAttribute("aria-busy");
    if (button) button.disabled = false;
  }
}
const currency = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
});
function usd(cents) {
  return currency.format(cents / 100);
}
function updateProjection(selected) {
  const panel = content.querySelector("#projection");
  if (!panel) return;
  const { statement, actual, saved, cutoff, submitted } = panel.dataset;
  const delta = selected.reduce(
    (sum, input) =>
      sum +
      (["correct", "add"].includes(input.value)
        ? Number(input.dataset.spending)
        : 0),
    0,
  );
  const projected = Number(actual) + Number(saved) + Number(submitted) + delta;
  function gap(net) {
    const difference = net - Number(statement);
    return difference === 0
      ? "Balanced"
      : usd(Math.abs(difference)) + (difference > 0 ? " higher" : " lower");
  }
  panel.querySelector("#current-gap").textContent = gap(Number(actual));
  panel.querySelector("#projected-net").textContent = usd(projected);
  panel.querySelector("#projected-gap").textContent = gap(projected);
  const adjusted = projected - Number(cutoff);
  if (Number(cutoff)) {
    panel.querySelector("#adjusted-net").textContent = usd(adjusted);
    panel.querySelector("#adjusted-gap").textContent = gap(adjusted);
  }
  const note = ["Selected changes " + usd(delta)];
  if (Number(submitted))
    note.push(
      "Submitted this session " +
        usd(Number(submitted)) +
        " (awaiting verification)",
    );
  panel.querySelector("#projection-note").textContent =
    note.join(" · ") +
    ". Only imports and amount changes affect the projection. Compare again after processing to confirm saved results.";
  const summary = content.querySelector("#live-gap");
  if (summary)
    summary.textContent =
      "Projected · " +
      gap(projected) +
      (Number(cutoff) ? " · Cutoff estimate · " + gap(adjusted) : "");
}
function updateCount() {
  const count = content.querySelector("#selected-count");
  const selected = [...content.querySelectorAll(".choice select")].filter(
    (input) => input.value,
  );
  updateProjection(selected);
  if (!count) return;
  const hidden = selected.filter((input) => input.closest("[hidden]")).length;
  count.textContent = hidden
    ? selected.length - hidden + " visible · " + hidden + " hidden"
    : selected.length + " selected";
  count.closest("footer").querySelector("button").disabled = !selected.length;
}
function filterRows() {
  const query = document.getElementById("find-row").value.trim().toLowerCase();
  const kind = document.getElementById("row-filter").value;
  let visible = 0;
  for (const row of content.querySelectorAll(".reconcile tbody tr")) {
    row.hidden = !!(
      (kind && row.dataset.kind !== kind) ||
      !row.textContent.toLowerCase().includes(query)
    );
    if (!row.hidden) visible++;
  }
  document.getElementById("no-rows").hidden = visible > 0;
  updateCount();
}
content.addEventListener("input", (event) => {
  if (event.target.id === "find-row") filterRows();
});
content.addEventListener("change", (event) => {
  if (event.target.id === "row-filter") filterRows();
  if (event.target.matches(".choice select")) updateCount();
  if (["files", "manual_csv"].includes(event.target.name))
    content.querySelector("#mappings")?.replaceChildren();
});
content.addEventListener("click", (event) => {
  if (event.target.id === "bulk") {
    content.querySelectorAll("[data-import]").forEach((input) => {
      if (!input.value && !input.closest("[hidden]")) input.value = "add";
    });
    updateCount();
  }
});
content.addEventListener("submit", (event) => {
  event.preventDefault();
  if (content.hasAttribute("aria-busy")) return;
  const form = event.target;
  const body = new FormData(form);
  if (event.submitter?.name === "forget") {
    if (!confirm("Forget this merchant mapping for future comparisons?"))
      return;
    body.set("forget", event.submitter.value);
  } else if (event.submitter?.id === "discard-pending") {
    const button = event.submitter;
    if (
      !confirm(
        "Discard all " +
          button.dataset.count +
          " pending statement items across all accounts? Saved decisions and Actual will stay unchanged.",
      )
    )
      return;
    body.delete("resume");
    body.set("discard", button.value);
  } else if (form.querySelector(".reconcile")) {
    const hidden = [...form.querySelectorAll("tr[hidden] select")].filter(
      (input) => input.value,
    ).length;
    if (
      hidden &&
      !confirm(
        "Save all selections including " + hidden + " hidden by the filters?",
      )
    )
      return;
    const count = [...body.entries()].filter(
      ([key, value]) => key.startsWith("pick_") && value === "discard",
    ).length;
    if (
      count &&
      !confirm(
        "Discard " + count + " selected items and save your other choices?",
      )
    )
      return;
  }
  send(
    form.getAttribute("action") || location.pathname,
    body,
    false,
    event.submitter,
  );
});
if (content.querySelector("#opening")) {
  const token = location.hash.slice(1);
  history.replaceState(null, "", "/access");
  if (token) send("/access", new URLSearchParams({ token }), true);
  else
    content.textContent =
      "Open the latest link from your review email. This page can’t reopen a private session.";
}
// Email apps sometimes reuse an open /access tab for a different link.
if (location.pathname === "/access") {
  addEventListener("hashchange", () => {
    if (location.hash) location.reload();
  });
}
