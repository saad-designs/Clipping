// Runs on Vyro. Does nothing unless Loose Cut opened the page (#loosecut=<job>).
// Vyro's form: Submit post -> Use a link instead -> the link (it then fills in the account and the
// campaign itself) -> "My post follows campaign rules" -> Continue. What comes after Continue hasn't been seen yet.
(async () => {
  const token = (location.hash.match(/^#loosecut=([\w-]+)$/) || [])[1];
  if (!token) return;
  const asked = new URLSearchParams(location.search).get("c");
  history.replaceState(history.state, "", location.pathname + location.search);
  const send = (m) => chrome.runtime.sendMessage({ token, ...m });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const until = async (f, ms) => { for (const end = Date.now() + ms; Date.now() < end; await sleep(250)) { const v = f(); if (v) return v; } return null; };
  const shown = (e) => e.getClientRects().length > 0;
  const text = (e) => (e.innerText || e.textContent || "").replace(/\s+/g, " ").trim();
  const off = (b) => b.disabled || b.getAttribute("aria-disabled") === "true";
  const inDialog = (css) => [...document.querySelectorAll("[role=dialog]")].flatMap((d) => [...d.querySelectorAll(css)]).filter(shown);
  const button = (re) => inDialog("button").find((b) => re.test(text(b)));
  const linkBox = () => inDialog("input[name=videoUrl]")[0];
  const next = () => button(/^continue$/i);
  // what the page says: the form's window and pop-up messages, not the rest of the site
  const words = () => new Set([...document.querySelectorAll("[role=dialog] *, [role=alert], [role=alert] *, [role=status] *, [data-sonner-toast] *")]
    .filter((e) => !e.children.length && shown(e)).map(text).filter((w) => w.length > 3));

  const job = await send({ type: "job" });
  if (!job || job.error || !job.url) return;
  // the tab stays open when something is left for the user to look at
  const finish = async (state, note) => { await send({ type: "report", state, note: (note || "").slice(0, 300) }); if (["done", "tested", "locked"].includes(state)) send({ type: "close" }); };
  try {
    if (asked !== job.campaign) return await finish("failed", "Chrome landed on another page. Are you signed in to Vyro?");
    const submit = () => button(/^submit post$/i), join = () => button(/^join campaign$/i);
    await until(() => submit() || join() || !location.pathname.startsWith("/campaigns"), 30000);
    if (!submit()) return await finish("failed", join() ? "You haven't joined this campaign on Vyro yet. Press Join campaign there"
      : !location.pathname.startsWith("/campaigns") ? "You're signed out of Vyro in Chrome" : "The Submit post button isn't on the campaign's page");
    if (!(await until(() => submit() && !off(submit()), 8000))) {      // greyed out: the budget is nearly gone, it may open again
      const why = [...words()].find((w) => /locked|not accepted|paused/i.test(w));
      return await finish(why ? "locked" : "failed", why || "Submit post is switched off on the campaign's page");
    }
    const page = inDialog("*").filter((e) => !e.children.length).map(text);      // the campaign's name is in here
    const byLink = () => button(/^use a link instead$/i);
    for (let i = 0; i < 8 && !byLink() && !linkBox(); i++) { submit()?.click(); await until(() => byLink() || linkBox(), 4000); }
    for (let i = 0; i < 4 && byLink() && !linkBox(); i++) { byLink().click(); await until(linkBox, 3000); }
    const link = linkBox();
    if (!link) return await finish("failed", "The submit window didn't open");
    link.focus();
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(link, job.url);
    link.dispatchEvent(new Event("input", { bubbles: true }));
    link.dispatchEvent(new Event("change", { bubbles: true }));
    const boxes = () => inDialog("[role=combobox]");
    const ticks = () => inDialog("[role=checkbox]");
    const empty = () => boxes().filter((b) => /^(select|choose)\b/i.test(text(b)));      // they fill in one after the other
    await until(() => boxes().length >= 2 && ticks().length && !empty().length, 20000);
    // only the form we know: anything new on it is for the user to read first
    const known = inDialog("label").some((l) => /^my post follows campaign rules\.?$/i.test(text(l)));
    const extra = inDialog("input,textarea,select").filter((e) => e !== linkBox() && !["checkbox", "hidden"].includes(e.type));
    if (boxes().length !== 2 || ticks().length !== 1 || !known || extra.length || !next()) return await finish("failed", "The submit form has changed, so it was left alone. Hand this one in yourself");
    if (empty().length) return await finish("failed", "Vyro left this empty: " + empty().map(text).join(", ") + ". Is the account connected there?");
    // Vyro picks the campaign itself: it has to be the one Loose Cut opened
    const names = boxes().map((b) => [...b.querySelectorAll("*")].filter((e) => !e.children.length).map(text).filter((w) => w.length > 3));
    if (!names.some((n) => n.length > 1 && n.every((w) => page.includes(w)))) return await finish("failed", "Vyro picked another campaign for this link, so it was left alone");
    if (job.test) return await finish(linkBox()?.value === job.url ? "tested" : "failed", linkBox()?.value === job.url ? "" : "The link box didn't take the link");
    const ticked = () => ticks()[0]?.getAttribute("aria-checked") === "true";
    if (!ticked()) ticks()[0].click();
    if (!(await until(ticked, 3000))) return await finish("failed", "The campaign rules box couldn't be ticked");
    const quota = [...words()].find((w) => /posts? today/i.test(w)) || "";
    if (!(await until(() => next() && !off(next()), 8000))) return await finish("failed", "Vyro didn't accept the link: Continue stayed off. " + quota);

    const before = words(), had = new Set(inDialog("button"));
    const news = () => [...words()].filter((w) => !before.has(w)).join(" | ");
    const bad = /ineligible|not eligible|too old|already (been )?submitted|not accepted|not found|does ?n.t (meet|belong|match)|does not (meet|belong|match)|limit reached|try again|error|failed|invalid|rejected|couldn.t|could not|unable|reconnect/i;
    const good = /(posts?|clips?|content|submission) (was |were |has been |have been )?(successfully )?(submitted|received)|submitted successfully|submission received|successfully submitted/i;
    const last = () => inDialog("button").find((b) => !had.has(b) && !off(b) && /^(submit|confirm|send)( ?(posts?|clips?|links?|submission))?$/i.test(text(b)));
    const sure = await send({ type: "report", state: "pressing" });     // from here on it may have arrived
    if (!sure || sure.error) return;                                     // Loose Cut took the job back
    next().click();
    let seen = await until(() => (bad.test(news()) && "bad") || (good.test(news()) && "good") || (last() && "last"), 60000);
    await sleep(800);                                                    // let the rest of the answer appear
    if (bad.test(news())) return await finish("failed", "Vyro said: " + news());
    if (seen === "last") {
      const go = last();
      if (!go) return await finish("unsure", "The post was checked, but its Submit button went away");
      go.click();
      seen = await until(() => (bad.test(news()) && "bad") || (good.test(news()) && "good"), 45000);
    }
    await finish(seen === "good" ? "done" : "unsure", news());
  } catch (e) { await finish("failed", "The add-on stopped: " + e); }
})();
