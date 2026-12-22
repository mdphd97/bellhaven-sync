// Stop a second click while the CRM is responding. The server also refuses a second decision.
document.addEventListener("submit", (event) => {
  const button = event.target.querySelector("button");
  button.disabled = true;
  button.textContent = button.classList.contains("approve") ? "Saving…" : "Rejecting…";
});
// Going back can restore the page with buttons still disabled, so load it fresh.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});
