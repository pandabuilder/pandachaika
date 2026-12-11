/**
 * Media root browser on the folder crawler page (templates/viewer/foldercrawler.html).
 * Lists the folders and archives under MEDIA_ROOT (viewer:directory-parser) and appends the picked paths to the
 * commands box.
 */
(function () {
  'use strict';

  const IDS = {
    TRIGGER: 'dir-browser-open',
    LIST: 'dir-browser-list',
    CURRENT_PATH: 'dir-browser-path',
    STATUS: 'dir-browser-status',
    ADD_CURRENT_TOP: 'dir-browser-add-current-top',
    ADD_CURRENT_BOTTOM: 'dir-browser-add-current-bottom',
    COMMANDS: 'commands',
  };

  const ADD_BUTTON_CLASS = 'btn btn-sm btn-outline-info py-0 px-2';

  let apiUrl = null;

  function icon(className) {
    const i = document.createElement('i');
    i.className = className;
    i.setAttribute('aria-hidden', 'true');
    return i;
  }

  function button(className, iconClass, label, onClick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = className;
    btn.append(icon(iconClass), label);
    btn.addEventListener('click', onClick);
    return btn;
  }

  function setStatus(content) {
    const status = document.getElementById(IDS.STATUS);
    if (status) {
      status.replaceChildren(...content);
    }
  }

  function browse(directory) {
    const url = new URL(apiUrl, window.location.href);
    if (directory) {
      url.searchParams.set('dir', directory);
    }
    setStatus([icon('fas fa-spinner fa-spin me-1'), 'Loading…']);
    fetch(url, { headers: { 'X-Requested-With': 'XMLHttpRequest' }, credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function (response) {
        if (!Array.isArray(response)) {
          throw new Error((response && response.Error) || 'unexpected response');
        }
        setStatus([]);
        render(response);
      })
      .catch(function (err) {
        setStatus(['Error loading directory: ' + err.message]);
      });
  }

  // response: [root, [[name, isFolder], ...]], root is "." for MEDIA_ROOT itself.
  function render(response) {
    const root = response[0];
    const entries = response[1];
    const list = document.getElementById(IDS.LIST);
    if (!list) return;

    document.getElementById(IDS.ADD_CURRENT_TOP)?.remove();
    document.getElementById(IDS.ADD_CURRENT_BOTTOM)?.remove();

    const rows = [headerRow()];
    if (!entries || entries.length === 0) {
      const empty = document.createElement('li');
      empty.className = 'p-3 text-center dm-muted small';
      empty.textContent = 'This directory is empty.';
      rows.push(empty);
    } else {
      entries.forEach(function (entry) {
        rows.push(entryRow(entry[0], entry[1], root));
      });
    }
    list.replaceChildren(...rows);

    const currentPath = document.getElementById(IDS.CURRENT_PATH);
    if (currentPath) {
      currentPath.textContent = root === '.' ? '/' : root;
    }
    if (root !== '.') {
      list.before(addCurrentFolder(root, IDS.ADD_CURRENT_TOP));
      list.after(addCurrentFolder(root, IDS.ADD_CURRENT_BOTTOM));
    }
  }

  function headerRow() {
    const row = document.createElement('li');
    row.className = 'folder-row header';
    const name = document.createElement('div');
    name.className = 'folder-name';
    name.textContent = 'Name';
    const action = document.createElement('div');
    action.className = 'folder-action';
    action.textContent = 'Action';
    row.append(name, action);
    return row;
  }

  function entryRow(name, isFolder, root) {
    const fullPath = root !== '.' ? root + '/' + name : name;
    const isParent = isFolder && name === '..';

    const row = document.createElement('li');
    row.className = 'folder-row ' + (isFolder ? 'is-folder' : 'is-file');

    const nameCell = document.createElement('div');
    nameCell.className = 'folder-name';
    const iconClass = !isFolder ? 'fas fa-file-archive me-2 text-info'
      : isParent ? 'fas fa-level-up-alt me-2 text-info' : 'fas fa-folder me-2 text-warning';
    const label = document.createElement('span');
    label.textContent = name;
    nameCell.append(icon(iconClass), label);
    // Clicking a folder opens it, clicking an archive adds it.
    nameCell.addEventListener('click', function () {
      if (isFolder) {
        browse(fullPath);
      } else {
        addPath(fullPath);
      }
    });

    const actionCell = document.createElement('div');
    actionCell.className = 'folder-action';
    if (!isParent) {
      actionCell.append(button(ADD_BUTTON_CLASS, 'fas fa-plus me-1', 'Add', function (evt) {
        evt.stopPropagation();
        addPath(fullPath);
      }));
    }

    row.append(nameCell, actionCell);
    return row;
  }

  function addCurrentFolder(root, id) {
    const wrap = document.createElement('div');
    wrap.id = id;
    wrap.className = 'my-2';
    wrap.append(button('btn btn-sm btn-outline-success', 'fas fa-folder-plus me-1', 'Add current folder', function () {
      addPath(root);
    }));
    return wrap;
  }

  // Appends the path as a new line of the commands box, unless it's already there.
  function addPath(fullPath) {
    const commands = document.getElementById(IDS.COMMANDS);
    if (!commands) return;
    const current = commands.value || '';
    const lines = current.split(/\r?\n/).map(function (l) { return l.trim(); }).filter(Boolean);
    if (lines.indexOf(fullPath) === -1) {
      commands.value = current.trim() ? current.replace(/\s+$/, '') + '\n' + fullPath : fullPath;
      commands.dispatchEvent(new Event('input', { bubbles: true }));
    }
    commands.focus();
  }

  function init() {
    const trigger = document.getElementById(IDS.TRIGGER);
    if (!trigger || !trigger.dataset.apiUrl) return;
    apiUrl = trigger.dataset.apiUrl;
    trigger.addEventListener('click', function () {
      browse('');
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
