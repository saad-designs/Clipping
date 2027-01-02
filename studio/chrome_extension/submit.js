// Runs on Content Rewards. Does nothing unless Loose Cut opened the page (#loosecut=<job>).
(async () => {
  const token = (location.hash.match(/^#loosecut=([\w-]+)$/) || [])[1];
  if (!token) return;
  history.replaceState(history.state, "", location.pathname + location.search);
  const send = (m) => chrome.runtime.sendMessage({ token, ...m });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const until = async (f, ms) => { for (const end = Date.now() + ms; Date.now() < end; await sleep(250)) { const v = f(); if (v) return v; } return null; };
  const shown = (e) => e.getClientRects().length > 0;
  const text = (e) => (e.innerText || e.textContent || "").replace(/\s+/g, " ").trim();
  const buttons = (root) => [...root.querySelectorAll("button")].filter((b) => shown(b) && /^submit( clip)?$/i.test(text(b)));
  // the submit window: a dialog with a link box in it
  const form = () => [...document.querySelectorAll("[role=dialog]")].find((d) => shown(d) && d.querySelector("input[type=url]"));
  const words = (root) => new Set([...root.querySelectorAll("*")].filter((e) => !e.children.length && shown(e)).map(text).filter(Boolean));

  const job = await send({ type: "job" });
  if (!job || job.error || !job.url) return;
  const finish = async (state, note) => { await send({ type: "report", state, note }); if (state !== "failed") send({ type: "close" }); };
  try {
    if (!location.pathname.includes(job.campaign)) return await finish("failed", "Chrome landed on another page. Are you signed in to Content Rewards?");
    const open = await until(() => /\/login/.test(location.pathname) ? "login" : buttons(document)[0], 30000);
    if (open === "login") return await finish("failed", "You're signed out of Content Rewards in Chrome");
    if (!open) return await finish("failed", "The Submit clip button isn't on the campaign's page");
    if (!(await until(() => !open.disabled && open.getAttribute("aria-disabled") !== "true", 5000)))
      return await finish("failed", "The campaign isn't taking clips right now (paused or out of budget?)");
    // the button can be there before the page reacts to it: click again until the window opens
    let box = null;
    for (let i = 0; i < 8 && !box; i++) {
      (buttons(document)[0] || open).click();
      box = await until(form, 4000);
    }
    if (!box) return await finish("failed", "The submit window didn't open");
    const link = box.querySelector("input[type=url]");
    link.focus();
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(link, job.url);
    link.dispatchEvent(new Event("input", { bubbles: true }));
    link.dispatchEvent(new Event("change", { bubbles: true }));
    // only the one box we know: anything new on this form is for the user to read first
    // (the campaign's page has a plain checkbox, the form on Home a drawn one)
    let ticks = [...box.querySelectorAll("[role=checkbox]")].filter(shown);
    if (!ticks.length) ticks = [...box.querySelectorAll("input[type=checkbox]")].filter(shown);
    const ticked = () => ticks[0].checked === true || ticks[0].getAttribute("aria-checked") === "true";
    const known = /read the (submission )?requirements/i.test(text(box));
    const extra = [...box.querySelectorAll("input,textarea,select")].filter((e) => shown(e) && e !== link && e.type !== "checkbox" && e.type !== "hidden");
    if (ticks.length !== 1 || !known || extra.length) return await finish("failed", "The submit form has changed, so it was left alone. Hand this one in yourself");
    const go = buttons(box)[0];
    if (!go) return await finish("failed", "The submit window has no Submit button");
    if (job.test) {
      const ok = link.value === job.url;
      [...box.querySelectorAll("button")].find((b) => /^cancel$/i.test(text(b)))?.click();      // no Cancel on the campaign's page: the tab just closes
      return await finish(ok ? "tested" : "failed", ok ? "" : "The link box didn't take the link");
    }
    if (!ticked()) ticks[0].click();
    if (!(await until(ticked, 3000))) return await finish("failed", "The requirements box couldn't be ticked");
    if (!(await until(() => !go.disabled && go.getAttribute("aria-disabled") !== "true", 8000)))
      return await finish("failed", "Content Rewards didn't accept the link: " + (text(box).match(/[^.]*(invalid|must|not )[^.]*/i) || ["Submit stayed off"])[0].slice(0, 160));
    const before = words(document.body);
    const sure = await send({ type: "report", state: "pressing" });     // from here on it may have arrived
    if (!sure || sure.error) return;                                     // Loose Cut took the job back
    go.click();
    const unread = () => /couldn.t read that from the platform/i.test(text(box));
    await until(() => !form() || !shown(box) || unread(), 45000);
    const gone = !form() || !shown(box);
    await sleep(1500);
    const news = [...words(document.body)].filter((w) => !before.has(w) && w.length > 3).join(" | ").slice(0, 300);
    // the post is too new for them to read: Loose Cut tries again in a few minutes, in a new tab
    if (!gone && unread()) {
      await finish("failed", "We couldn't read that from the platform");
      return send({ type: "close" });
    }
    const bad = /\b(error|failed|invalid|already|rejected|couldn.t|could not|unable|not eligible|too old|try again)\b/i.test(news);
    await finish(gone && !bad ? "done" : gone ? "unsure" : "failed", news || (gone ? "" : "The submit window stayed open"));
  } catch (e) { await finish("failed", "The add-on stopped: " + e); }
})();
