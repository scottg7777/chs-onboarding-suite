document.getElementById("start").addEventListener("click", async () => {
  const msg = document.getElementById("msg");
  msg.textContent = "Creating your private form…";
  try {
    const r = await fetch("/rcm/api/start", { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "Couldn't start the form.");
    location.href = "/rcm/f/" + d.token;
  } catch (e) { msg.textContent = e.message; }
});
