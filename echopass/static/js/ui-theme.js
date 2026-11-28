(function () {
  const STORAGE_KEY = 'echopass_ui_theme';
  const DEFAULT_THEME = 'workbench';
  const THEMES = ['workbench', 'aurora', 'midnight', 'ember', 'forest', 'sweetcool', 'paper'];

  function init({ onThemeChanged } = {}) {
    const buttons = document.querySelectorAll('.theme-pill');
    function apply(id) {
      const theme = THEMES.includes(id) ? id : DEFAULT_THEME;
      if (theme === DEFAULT_THEME) delete document.documentElement.dataset.theme;
      else document.documentElement.dataset.theme = theme;
      for (const button of buttons) {
        button.setAttribute('aria-pressed', String(button.dataset.themeId === theme));
      }
      onThemeChanged?.();
    }

    let saved;
    try { saved = localStorage.getItem(STORAGE_KEY); } catch (_) {}
    apply(saved);
    for (const button of buttons) {
      button.addEventListener('click', () => {
        apply(button.dataset.themeId);
        try { localStorage.setItem(STORAGE_KEY, button.dataset.themeId); } catch (_) {}
      });
    }
  }

  window.EchoPassTheme = { init };
})();
