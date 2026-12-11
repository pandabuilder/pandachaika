// Archive and gallery detail pages: view options and tools panel.
(function () {
  'use strict';

  // View options ("Show"). Each one is a class on <html>, kept in localStorage. css/detail-pages.css does the showing
  // and hiding, and lights the button while its part of the page is shown.
  // templates/viewer/include/detail_head.html adds the classes before the first paint.
  const TOGGLES = [
    { button: 'btn-toggle-inline-cover', key: 'inlineCoverPreview', className: 'show-inline-cover' },
    { button: 'btn-toggle-filepath', key: 'showArchiveFilePath', className: 'show-archive-filepath' },
    // Stored the other way around: the viewer is shown unless it's been hidden.
    { button: 'btn-toggle-regular-viewer', key: 'hideRegularViewer', className: 'hide-regular-viewer', hides: true },
  ];
  const root = document.documentElement;

  function initToggles() {
    TOGGLES.forEach(function (toggle) {
      const button = document.getElementById(toggle.button);
      if (!button) {
        return;
      }
      const sync = function () {
        const shown = root.classList.contains(toggle.className) !== Boolean(toggle.hides);
        button.setAttribute('aria-pressed', String(shown));
      };
      sync();
      button.addEventListener('click', function () {
        const active = root.classList.toggle(toggle.className);
        try {
          localStorage.setItem(toggle.key, String(active));
        } catch (e) {
          // Storage is blocked: the option still works until the page is left.
        }
        sync();
      });
    });
  }

  // On small screens the tools are in a panel that slides over the page. Elsewhere it's a sidebar that stays in view
  // while the page scrolls.
  function initPanel() {
    const panel = document.getElementById('tools-panel');
    if (!panel) {
      return;
    }

    function closePanel() {
      const offcanvas = bootstrap.Offcanvas.getInstance(panel);
      if (offcanvas) {
        offcanvas.hide();
      }
    }

    // The panel would cover what the tool opens, and keep the focus from the fields of a modal.
    document.addEventListener('show.bs.modal', closePanel);

    ['change-archive-form', 'manage-archive-form'].forEach(function (id) {
      const form = document.getElementById(id);
      if (!form) {
        return;
      }
      form.addEventListener('show.bs.collapse', function (evt) {
        if (evt.target === form) {
          closePanel();
        }
      });
      // The form opens at the start of the page, which may be scrolled.
      form.addEventListener('shown.bs.collapse', function (evt) {
        if (evt.target === form && form.getBoundingClientRect().top < 0) {
          form.scrollIntoView({ block: 'start' });
        }
      });
    });
  }

  // Keyboard shortcuts on the archive page, for the users who get its tools (staff and expand_archive):
  // Shift+E expands or reduces the archive, Shift+V opens it in the viewer.
  const SHORTCUTS = {
    KeyE: function () {
      // Only one of the two is rendered: the action that applies to the archive's current state.
      const button = document.getElementById('btn-reduce-archive') || document.getElementById('btn-extract-archive');
      if (!button) {
        return false;
      }
      button.click();
      return true;
    },
    KeyV: function () {
      const link = document.getElementById('view-online');
      if (!link) {
        return false;
      }
      window.location.assign(link.href);
      return true;
    },
  };

  function isTypingTarget(target) {
    if (!(target instanceof Element)) {
      return false;
    }
    return target.isContentEditable || target.closest('input, textarea, select, [contenteditable]') !== null;
  }

  function initShortcuts() {
    if (!document.getElementById('btn-reduce-archive') && !document.getElementById('btn-extract-archive')
      && !document.getElementById('view-online')) {
      return;
    }
    document.addEventListener('keydown', function (evt) {
      if (evt.defaultPrevented || evt.repeat || !evt.shiftKey || evt.ctrlKey || evt.altKey || evt.metaKey) {
        return;
      }
      if (isTypingTarget(evt.target) || document.querySelector('.modal.show')) {
        return;
      }
      const handler = SHORTCUTS[evt.code];
      if (handler && handler()) {
        evt.preventDefault();
      }
    });
  }

  function init() {
    initToggles();
    initPanel();
    initShortcuts();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
