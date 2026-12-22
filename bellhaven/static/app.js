// Stop a second click while the CRM is responding. The server also refuses a second decision.
document.addEventListener("submit", (event) => {
  const button = event.submitter;
  button.disabled = true;
  button.textContent = "Saving…";
});
// Going back can restore the page with buttons still disabled, so load it fresh.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});
