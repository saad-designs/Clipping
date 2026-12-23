// The only part that talks to Loose Cut on this PC. A job token is single use and made by Loose Cut.
const API = "http://localhost:8790/api/submit/";
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (m.type === "close") { chrome.tabs.remove(sender.tab.id); return; }
  if (!/^[\w-]{20,80}$/.test(m.token || "")) { reply({ error: "bad token" }); return; }
  const opts = m.type === "report"
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ state: m.state, note: m.note || "" }) } : {};
  fetch(API + m.token, opts).then((r) => (r.ok ? r.json() : { error: "HTTP " + r.status })).then(reply, (e) => reply({ error: String(e) }));
  return true;      // the answer comes later
});
