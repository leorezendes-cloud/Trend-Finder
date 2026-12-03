(() => {
  const panel = document.getElementById('home-analytics');
  if (!panel) return;

  const status = panel.querySelector('[role="status"]');
  status.hidden = false;
  panel.setAttribute('aria-busy', 'true');
  const delays = [2000, 5000];
  let retry = 0;
  let timer;
  let controller;
  let finished = false;

  function openLinkedTrend() {
    let id;
    try {
      id = decodeURIComponent(window.location.hash.slice(1));
    } catch (_) {
      return;
    }
    if (!id.startsWith('hot-')) return;
    const card = document.getElementById(id);
    if (card?.matches('details.hot-trend-card') && panel.contains(card)) {
      card.open = true;
      card.scrollIntoView({block: 'center'});
    }
  }

  async function load() {
    if (finished || document.hidden || controller) return;
    controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 18000);
    try {
      const response = await fetch(panel.dataset.url, {
        signal: controller.signal,
        cache: 'no-store'
      });
      if (!response.ok) throw new Error('Trends unavailable');
      const html = await response.text();
      if (finished) return;
      panel.innerHTML = html;
      panel.removeAttribute('aria-busy');
      finished = true;
      openLinkedTrend();
    } catch (_) {
      if (finished) return;
      if (retry < delays.length) {
        timer = setTimeout(load, delays[retry++]);
      } else {
        status.textContent = 'Current trends are temporarily unavailable.';
        panel.removeAttribute('aria-busy');
        finished = true;
      }
    } finally {
      clearTimeout(timeout);
      controller = undefined;
    }
  }

  window.addEventListener('hashchange', openLinkedTrend);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      clearTimeout(timer);
      timer = setTimeout(load, 250);
    }
  });
  window.addEventListener('pagehide', (event) => {
    clearTimeout(timer);
    if (!event.persisted) finished = true;
    controller?.abort();
  });
  window.addEventListener('pageshow', (event) => {
    if (event.persisted && !finished) timer = setTimeout(load, 250);
  });
  timer = setTimeout(load, 250);
})();
