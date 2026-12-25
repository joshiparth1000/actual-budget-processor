// Redeem the email fragment once. Only a user's submit event can save a form.
const content = document.getElementById("content");
const feedback = document.getElementById("feedback");
function showError(message) {
  feedback.textContent = message;
  feedback.hidden = false;
  feedback.focus();
}
async function send(path, body, opening = false) {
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
    content.replaceChildren(...result.childNodes);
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
          ? "The comparison response was interrupted. Check for a review email before retrying."
          : "We couldn’t confirm the result. Check the transaction before submitting again.",
    );
  } finally {
    content.removeAttribute("aria-busy");
    if (button) button.disabled = false;
  }
}
content.addEventListener("change", (event) => {
  if (["files", "manual_csv"].includes(event.target.name))
    content.querySelector("#mappings")?.replaceChildren();
});
content.addEventListener("click", (event) => {
  if (event.target.id === "bulk")
    content
      .querySelectorAll("[data-import]")
      .forEach((input) => (input.value = "add"));
});
content.addEventListener("submit", (event) => {
  event.preventDefault();
  if (content.hasAttribute("aria-busy")) return;
  const form = event.target;
  const body = new FormData(form);
  send(form.getAttribute("action") || location.pathname, body);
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
