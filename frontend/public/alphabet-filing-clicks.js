(() => {
  if (location.pathname.replace(/\/$/, "") !== "/case-studies/googl-2026-q2-8k-cash-flow-comparison") return;

  const article = document.querySelector("article");
  if (!article || article.dataset.filingClicks === "ready") return;
  article.dataset.filingClicks = "ready";
  for (const link of article.querySelectorAll('section[aria-labelledby="sources-heading"] a[href^="https://www.sec.gov/Archives/"]')) {
    link.dataset.filingLink = "sec_source";
  }

  const events = new Map([
    ["sec_source", "googl_sec_source"],
    ["latest_10q", "googl_latest_10q"],
  ]);

  function track(event) {
    if (event.defaultPrevented || !(event.target instanceof Element)) return;
    if (event.type === "auxclick" ? event.button !== 1 : event.button !== 0) return;

    const link = event.target.closest("a[data-filing-link]");
    const name = events.get(link?.dataset.filingLink);
    if (!name) return;

    // Pilot: only the browser test supplies a receiver. Never call live Zaraz.
    try {
      Promise.resolve(window.filingClickTest?.track?.(name)).catch(() => {});
    } catch {
      return;
    }
  }

  article.addEventListener("click", track);
  article.addEventListener("auxclick", track);
})();
