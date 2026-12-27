(function () {
  const input = document.getElementById("password");
  const toggle = document.getElementById("toggle-password");
  if (!input || !toggle) return;

  toggle.addEventListener("click", () => {
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    toggle.setAttribute("aria-pressed", String(show));
    toggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
  });
})();
