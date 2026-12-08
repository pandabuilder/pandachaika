/*
 * In-page replacements for the browser's native popups (window.confirm / window.alert / desktop Notification).
 * Loaded by base.html for logged-in users only (styles: css/pg-notify.css).
 *
 *   PG.confirm(message, opts) -> Promise<boolean>
 *       opts.title, opts.confirmText ("Confirm"), opts.cancelText ("Cancel"),
 *       opts.variant: "primary" | "warning" | "danger" (default: "danger" when the message reads destructive).
 *   PG.alert(message, opts)   -> Promise<void>      opts.title, opts.okText ("OK"), opts.variant.
 *   PG.toast(message, opts)   -> { close() }
 *       opts.type: "info" | "success" | "warning" | "error", opts.title, opts.delay (ms, 0 keeps it until closed).
 *   PG.confirmEvent(e, message, opts) -> boolean   in a click/submit handler: stop, ask, replay (see below).
 *   PG.confirmRule(selector, getMessage)  adds a declarative confirm attribute (dm-pages uses it for data-dm-confirm).
 *
 * Declarative (wired on load):
 *   [data-pg-confirm="msg"]   on a button/link: confirm before the click goes through.
 *                             on a <form>: confirm before it submits.
 *   [data-pg-confirm-title], [data-pg-confirm-ok], [data-pg-confirm-variant] tune the dialog.
 *
 * Messages are always set as text (newlines are kept), never as HTML.
 */
window.PG = (function () {
  'use strict';

  const DESTRUCTIVE = /\b(delete|deleted|deleting|remove|purge|permanently|revoke|cancel|clear|cannot be undone|can't be undone|restart)\b/i;

  // --- Dialogs -----------------------------------------------------------------------------------
  // One dialog at a time: later calls wait for the current one to close.
  let queue = Promise.resolve();

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  // An open Bootstrap modal traps focus: it would pull the focus back out of our dialog. Pause its trap meanwhile.
  function pauseBootstrapFocusTraps() {
    const paused = [];
    if (typeof bootstrap === 'undefined' || !bootstrap.Modal) return paused;
    document.querySelectorAll('.modal.show').forEach(function (modalEl) {
      const inst = bootstrap.Modal.getInstance(modalEl);
      const trap = inst && inst._focustrap;
      if (trap && typeof trap.deactivate === 'function') {
        trap.deactivate();
        paused.push(trap);
      }
    });
    return paused;
  }

  function openDialog(kind, message, opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
      const variant = opts.variant || (kind === 'confirm' && DESTRUCTIVE.test(String(message)) ? 'danger' : 'primary');
      const dialog = el('dialog', 'pg-dialog pg-dialog-' + variant);
      dialog.setAttribute('aria-modal', 'true');
      const content = el('div', 'pg-dialog-content');

      const header = el('div', 'pg-dialog-header');
      const icon = el('i', 'pg-dialog-icon fas ' + (
        variant === 'danger' ? 'fa-exclamation-triangle'
          : variant === 'warning' ? 'fa-exclamation-circle'
            : kind === 'confirm' ? 'fa-question-circle' : 'fa-info-circle'));
      icon.setAttribute('aria-hidden', 'true');
      const titleId = 'pg-dialog-title-' + Math.random().toString(36).slice(2);
      const title = el('h2', 'pg-dialog-title', opts.title || (kind === 'confirm' ? 'Please confirm' : 'Notice'));
      title.id = titleId;
      dialog.setAttribute('aria-labelledby', titleId);
      header.append(icon, title);

      const body = el('div', 'pg-dialog-body', String(message));
      const bodyId = titleId + '-body';
      body.id = bodyId;
      dialog.setAttribute('aria-describedby', bodyId);

      const footer = el('div', 'pg-dialog-footer');
      const okBtn = el('button', 'btn btn-sm ' + (variant === 'danger' ? 'btn-danger' : variant === 'warning' ? 'btn-warning' : 'btn-primary'),
        kind === 'confirm' ? (opts.confirmText || 'Confirm') : (opts.okText || 'OK'));
      okBtn.type = 'button';
      if (kind === 'confirm') {
        const cancelBtn = el('button', 'btn btn-sm btn-outline-secondary', opts.cancelText || 'Cancel');
        cancelBtn.type = 'button';
        cancelBtn.addEventListener('click', function () { close(false); });
        footer.append(cancelBtn);
      }
      okBtn.addEventListener('click', function () { close(true); });
      footer.append(okBtn);

      content.append(header, body, footer);
      dialog.append(content);

      const previousFocus = document.activeElement;
      const pausedTraps = pauseBootstrapFocusTraps();
      let done = false;

      function close(result) {
        if (done) return;
        done = true;
        if (dialog.open) dialog.close();
        dialog.remove();
        pausedTraps.forEach(function (trap) { try { trap.activate(); } catch (e) { /* modal already gone */ } });
        if (previousFocus && typeof previousFocus.focus === 'function' && document.contains(previousFocus)) {
          try { previousFocus.focus({ preventScroll: true }); } catch (e) { /* not focusable anymore */ }
        }
        resolve(kind === 'confirm' ? result : undefined);
      }

      // Escape cancels (native "cancel" event). A click on the backdrop (the dialog box itself, outside its content)
      // cancels too.
      dialog.addEventListener('cancel', function (e) { e.preventDefault(); close(false); });
      dialog.addEventListener('mousedown', function (e) { if (e.target === dialog) dialog.dataset.pgBackdrop = '1'; });
      dialog.addEventListener('click', function (e) {
        if (e.target === dialog && dialog.dataset.pgBackdrop === '1') close(false);
        delete dialog.dataset.pgBackdrop;
      });

      document.body.appendChild(dialog);
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
      }
      // Destructive confirms focus Cancel, so a stray Enter doesn't run them.
      const focusTarget = kind === 'confirm' && variant === 'danger' ? footer.querySelector('.btn-outline-secondary') : okBtn;
      focusTarget.focus();
    });
  }

  function enqueue(kind, message, opts) {
    const run = queue.then(function () { return openDialog(kind, message, opts); });
    queue = run.catch(function () {});
    return run;
  }

  function confirm(message, opts) { return enqueue('confirm', message, opts); }
  function alert(message, opts) { return enqueue('alert', message, opts); }

  // --- Toasts ------------------------------------------------------------------------------------
  let toastRegion = null;

  function region() {
    if (toastRegion && document.body.contains(toastRegion)) return toastRegion;
    toastRegion = el('div', 'pg-toasts');
    toastRegion.setAttribute('role', 'region');
    toastRegion.setAttribute('aria-label', 'Notifications');
    document.body.appendChild(toastRegion);
    return toastRegion;
  }

  const TOAST_ICONS = {
    info: 'fa-info-circle',
    success: 'fa-check-circle',
    warning: 'fa-exclamation-circle',
    error: 'fa-exclamation-triangle',
  };

  function toast(message, opts) {
    opts = opts || {};
    let type = opts.type || 'info';
    if (type === 'danger') type = 'error';
    if (!TOAST_ICONS[type]) type = 'info';
    const delay = opts.delay !== undefined ? opts.delay : (type === 'error' ? 8000 : 4500);

    const node = el('div', 'pg-toast pg-toast-' + type);
    node.setAttribute('role', type === 'error' ? 'alert' : 'status');
    node.setAttribute('aria-live', type === 'error' ? 'assertive' : 'polite');
    const icon = el('i', 'pg-toast-icon fas ' + TOAST_ICONS[type]);
    icon.setAttribute('aria-hidden', 'true');
    const text = el('div', 'pg-toast-text');
    if (opts.title) text.append(el('div', 'pg-toast-title', opts.title));
    text.append(el('div', 'pg-toast-body', String(message)));
    const closeBtn = el('button', 'pg-toast-close');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Close');
    const closeIcon = el('i', 'fas fa-times');
    closeIcon.setAttribute('aria-hidden', 'true');
    closeBtn.append(closeIcon);
    node.append(icon, text, closeBtn);

    let timer = null;
    let closed = false;
    function close() {
      if (closed) return;
      closed = true;
      clearTimeout(timer);
      node.classList.remove('pg-toast-show');
      setTimeout(function () { node.remove(); }, 200);
    }
    function arm() {
      clearTimeout(timer);
      if (delay > 0) timer = setTimeout(close, delay);
    }
    closeBtn.addEventListener('click', close);
    // Hovering or focusing pauses the countdown, so a long message can be read.
    node.addEventListener('mouseenter', function () { clearTimeout(timer); });
    node.addEventListener('mouseleave', arm);
    node.addEventListener('focusin', function () { clearTimeout(timer); });
    node.addEventListener('focusout', arm);

    const container = region();
    container.appendChild(node);
    // Keep the stack short: drop the oldest ones.
    const all = container.querySelectorAll('.pg-toast');
    for (let i = 0; i < all.length - 5; i++) all[i].remove();
    requestAnimationFrame(function () { node.classList.add('pg-toast-show'); });
    arm();
    return { close: close };
  }

  // --- Declarative confirms ----------------------------------------------------------------------
  // The click/submit is stopped, the dialog asks, and on Confirm the same click/submit is replayed: everything
  // listening to it (forms, links, htmx, page scripts) then runs as if no confirm was there.
  const rules = [];
  const passClick = new WeakSet();
  const passSubmit = new WeakSet();

  function dialogOptions(el) {
    const d = el.dataset;
    return {
      title: d.pgConfirmTitle,
      confirmText: d.pgConfirmOk,
      variant: d.pgConfirmVariant,
    };
  }

  function confirmRule(selector, getMessage) {
    rules.push({ selector: selector, message: getMessage });
  }

  function matchRule(target, forForm) {
    for (let i = 0; i < rules.length; i++) {
      const found = forForm
        ? (target.matches && target.matches(rules[i].selector) ? target : null)
        : target.closest(rules[i].selector);
      if (found && (forForm || found.tagName !== 'FORM')) return { el: found, rule: rules[i] };
    }
    return null;
  }

  function wire() {
    document.addEventListener('click', function (e) {
      if (!(e.target instanceof Element)) return;
      const match = matchRule(e.target, false);
      if (!match) return;
      const target = match.el;
      if (passClick.has(target)) {
        passClick.delete(target);
        // The confirmed click submits its form: don't ask again for the form itself.
        if (target.form) {
          passSubmit.add(target.form);
          setTimeout(function () { passSubmit.delete(target.form); }, 0);
        }
        return;
      }
      const message = match.rule.message(target);
      if (!message) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      confirm(message, dialogOptions(target)).then(function (ok) {
        if (!ok || !document.contains(target)) return;
        passClick.add(target);
        target.click();
      });
    }, true);

    document.addEventListener('submit', function (e) {
      const form = e.target;
      if (!(form instanceof HTMLFormElement)) return;
      const match = matchRule(form, true);
      if (!match) return;
      if (passSubmit.has(form)) {
        passSubmit.delete(form);
        return;
      }
      const message = match.rule.message(form);
      if (!message) return;
      const submitter = e.submitter || null;
      e.preventDefault();
      e.stopImmediatePropagation();
      confirm(message, dialogOptions(form)).then(function (ok) {
        if (!ok || !document.contains(form)) return;
        passSubmit.add(form);
        if (typeof form.requestSubmit === 'function') {
          form.requestSubmit(submitter && submitter.form === form ? submitter : undefined);
        } else {
          passSubmit.delete(form);
          form.submit();
        }
      });
    }, true);
  }

  // For page scripts that decide in a click/submit handler whether to ask: stops the event, asks, and replays it on
  // Confirm. Returns true when the event is that replay (the handler then goes on), false otherwise.
  //     form.addEventListener('submit', e => { if (!PG.confirmEvent(e, 'Delete them?')) return; ... });
  // el is the element to replay on (default: the form for "submit", e.currentTarget for "click").
  const replayed = new WeakSet();

  function confirmEvent(e, message, opts, el) {
    const isSubmit = e.type === 'submit';
    const target = el || (isSubmit ? e.target : e.currentTarget);
    if (replayed.has(target)) {
      replayed.delete(target);
      return true;
    }
    const submitter = isSubmit ? e.submitter || null : null;
    e.preventDefault();
    e.stopImmediatePropagation();
    confirm(message, opts).then(function (ok) {
      if (!ok || !document.contains(target)) return;
      replayed.add(target);
      if (!isSubmit) {
        target.click();
      } else if (typeof target.requestSubmit === 'function') {
        target.requestSubmit(submitter && submitter.form === target ? submitter : undefined);
      } else {
        replayed.delete(target);
        target.submit();
      }
    });
    return false;
  }

  confirmRule('[data-pg-confirm]', function (el) { return el.dataset.pgConfirm; });
  wire();

  return {
    confirm: confirm,
    alert: alert,
    toast: toast,
    confirmRule: confirmRule,
    confirmEvent: confirmEvent,
  };
})();
