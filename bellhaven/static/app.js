// Keep the open item in view in the list after a decision reloads the page.
document.querySelector(".queue [aria-current='true']")?.scrollIntoView({ block: "nearest" });

// Stop a second click while the CRM is responding. The server also refuses a second decision.
document.addEventListener("submit", (event) => {
  if (event.target.method !== "post") return;
  const button = event.submitter ?? event.target.querySelector("button");
  button.disabled = true;
  button.textContent = button.dataset.busy ?? "Saving…";
});

// Going back can restore the page with buttons still disabled, so load it fresh.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});
