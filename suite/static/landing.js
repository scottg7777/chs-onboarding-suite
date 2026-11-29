(() => {
  const APPS = ["rcm", "cred"];
  const $ = (id) => document.getElementById(id);
  async function status() {
    let all = true;
    for (const a of APPS) {
      let ok = false;
      try { ok = (await fetch(`/${a}/api/admin/me`, { credentials: "same-origin" })).ok; } catch (e) { ok = false; }
      $(`st-${a}`).textContent = ok ? "signed in" : "signed out";
      $(`st-${a}`).classList.toggle("on", ok);
      all = all && ok;
    }
    $("login").hidden = all;
  }
  $("login").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const pw = $("pw").value; $("msg").textContent = "";
    const res = await Promise.all(APPS.map((a) => fetch(`/${a}/api/admin/login`, {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: pw }) }).then((r) => r.status).catch(() => 0)));
    $("pw").value = "";
    if (res.some((s) => s === 429)) $("msg").textContent = "Too many attempts. Please wait a few minutes.";
    else if (!res.every((s) => s === 200)) $("msg").textContent = "Sign-in failed.";
    status();
  });
  $("logout").addEventListener("click", async () => {
    await Promise.all(APPS.map((a) => fetch(`/${a}/api/admin/logout`, { method: "POST", credentials: "same-origin" }).catch(() => 0)));
    status();
  });
  status();
})();
