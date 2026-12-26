// Runs on Clipster. Does nothing unless Loose Cut opened the page (#loosecut=<job>).
// Clipster's form: Submit Content -> Paste links -> the link, "I agree to the campaign terms" -> Check posts.
(async () => {
  const token = (location.hash.match(/^#loosecut=([\w-]+)$/) || [])[1];
  if (!token) return;
  history.replaceState(history.state, "", location.pathname + location.search);
  const send = (m) => chrome.runtime.sendMessage({ token, ...m });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const until = async (f, ms) => { for (const end = Date.now() + ms; Date.now() < end; await sleep(250)) { const v = f(); if (v) return v; } return null; };
  const shown = (e) => e.getClientRects().length > 0;
  const text = (e) => (e.innerText || e.textContent || "").replace(/\s+/g, " ").trim();
  const off = (b) => b.disabled || b.getAttribute("aria-disabled") === "true";
  const inDialog = (css) => [...document.querySelectorAll("[role=dialog]")].flatMap((d) => [...d.querySelectorAll(css)]).filter(shown);
  const named = (css, re) => inDialog(css).find((b) => re.test(text(b)));
  const linkBox = () => inDialog("textarea[name=content_url]")[0];
  const checkButton = () => named("button", /^check posts?$/i);
  // what the page says: the campaign's window and pop-up messages, not the rest of the site
  const words = () => new Set([...document.querySelectorAll("[role=dialog] *, [role=alert], [role=alert] *, [data-sonner-toast] *")]
    .filter((e) => !e.children.length && shown(e)).map(text).filter((w) => w.length > 3));

  const job = await send({ type: "job" });
  if (!job || job.error || !job.url) return;
  // the tab stays open when something is left for the user to look at
  const finish = async (state, note) => { await send({ type: "report", state, note: (note || "").slice(0, 300) }); if (state === "done" || state === "tested") send({ type: "close" }); };
  try {
    if (!location.search.includes(job.campaign)) return await finish("failed", "Chrome landed on another page. Are you signed in to Clipster?");
    const open = await until(() => named("button", /^submit content$/i), 30000);
    if (!open) return await finish("failed", [...document.querySelectorAll("a,button")].some((e) => shown(e) && /^log ?in$/i.test(text(e)))
      ? "You're signed out of Clipster in Chrome" : "The Submit Content button isn't on the campaign's page");
    if (!(await until(() => !off(open), 5000))) return await finish("failed", "The campaign isn't taking clips right now (paused or out of budget?)");
    const paste = () => named("[role=radio],[role=tab]", /^paste links?$/i);
    for (let i = 0; i < 8 && !paste(); i++) { (named("button", /^submit content$/i) || open).click(); await until(paste, 4000); }
    for (let i = 0; i < 4 && paste() && !linkBox(); i++) { paste().click(); await until(linkBox, 3000); }
    const link = linkBox();
    if (!link) return await finish("failed", "The submit window didn't open");
    link.focus();
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(link, job.url);
    link.dispatchEvent(new Event("input", { bubbles: true }));
    link.dispatchEvent(new Event("change", { bubbles: true }));
    // only the form we know: anything new on it is for the user to read first
    const ticks = inDialog("[role=checkbox]");
    const known = inDialog("label").some((l) => /^i agree to the campaign terms\.?$/i.test(text(l)));
    const extra = inDialog("input,textarea,select").filter((e) => e !== link && !["checkbox", "radio", "hidden"].includes(e.type));
    if (ticks.length !== 1 || !known || extra.length || !checkButton()) return await finish("failed", "The submit form has changed, so it was left alone. Hand this one in yourself");
    if (job.test) {
      await sleep(500);
      const ok = linkBox()?.value === job.url;
      inDialog("button[aria-label='Close submission form']")[0]?.click();
      return await finish(ok ? "tested" : "failed", ok ? "" : "The link box didn't take the link");
    }
    const ticked = () => inDialog("[role=checkbox]")[0]?.getAttribute("aria-checked") === "true";
    if (!ticked()) ticks[0].click();
    if (!(await until(ticked, 3000))) return await finish("failed", "The campaign terms box couldn't be ticked");
    if (!(await until(() => checkButton() && !off(checkButton()), 8000))) return await finish("failed", "Clipster didn't accept the link: Check posts stayed off");

    const before = words(), had = new Set(inDialog("button")), openers = inDialog("button").filter((b) => /^submit content$/i.test(text(b))).length;
    const news = () => [...words()].filter((w) => !before.has(w)).join(" | ");
    const bad = /ineligible|not eligible|too old|already (been )?submitted|not accepted|not found|does ?n.t meet|does not meet|requirements? not met|maximum number|try again|error|failed|invalid|rejected|couldn.t|could not|unable|reconnect|link account|verify your|must be/i;
    const good = /(posts?|clips?|content|submission) (was |were |has been |have been )?(successfully )?(submitted|received)|submitted successfully|submission received/i;
    // after the check: a button that sends it, which wasn't there before
    const last = () => {
      const all = inDialog("button").filter((b) => /^(submit|confirm|send)( \d+)?( ?(posts?|clips?|links?|content|submission))?$/i.test(text(b)));
      const same = all.filter((b) => /^submit content$/i.test(text(b)));
      return all.find((b) => !had.has(b) && !off(b) && (!same.includes(b) || same.length > openers));
    };
    const sure = await send({ type: "report", state: "pressing" });     // from here on it may have arrived
    if (!sure || sure.error) return;                                     // Loose Cut took the job back
    checkButton().click();
    let seen = await until(() => (bad.test(news()) && "bad") || (good.test(news()) && "good") || (last() && "last"), 60000);
    await sleep(800);                                                    // let the rest of the answer appear
    if (bad.test(news())) return await finish("failed", "Clipster said: " + news());
    if (seen === "last") {
      const go = last();
      if (!go) return await finish("unsure", "The post was checked, but its Submit button went away");
      go.click();
      seen = await until(() => (bad.test(news()) && "bad") || (good.test(news()) && "good"), 45000);
    }
    await finish(seen === "good" ? "done" : "unsure", news());
  } catch (e) { await finish("failed", "The add-on stopped: " + e); }
})();
