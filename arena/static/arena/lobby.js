(() => {
  const tabs = [...document.querySelectorAll('.mode-tab')];
  if (!tabs.length) return;

  const modeFromHash = () => location.hash === '#create-room' ? 'multi' : 'solo';
  const updatePreferredGame = () => {
    const preferred = window.Prefs?.roomDefaults?.().game;
    document.querySelectorAll('.multiplayer-games .game-card').forEach((card) => {
      const link = card.querySelector('.game-card-main');
      const key = new URL(link.href).pathname.replaceAll('/', '');
      card.classList.toggle('preferred-game', Boolean(preferred && key === preferred));
    });
  };
  const setMode = (mode) => {
    document.querySelectorAll('[data-mode-panel]').forEach((panel) => {
      panel.hidden = panel.dataset.modePanel !== mode;
    });
    document.querySelectorAll('[data-heading]').forEach((heading) => {
      heading.hidden = heading.dataset.heading !== mode;
    });
    tabs.forEach((tab) => {
      tab.setAttribute('aria-current', tab.dataset.mode === mode ? 'page' : 'false');
    });
  };

  setMode(modeFromHash());
  updatePreferredGame();
  tabs.forEach((tab) => tab.addEventListener('click', (event) => {
    event.preventDefault();
    const hash = tab.getAttribute('href');
    history.pushState(null, '', hash);
    setMode(tab.dataset.mode);
  }));
  window.addEventListener('hashchange', () => setMode(modeFromHash()));
  window.addEventListener('popstate', () => setMode(modeFromHash()));
  window.addEventListener('arena:room-defaults', updatePreferredGame);
})();
