/**
 * Directory Browser Module
 * Provides functionality to browse directories and add paths to the command area.
 */
const DirBrowser = (function () {
  const DOM_IDS = {
    FOLDER_LIST: 'id01',
    CURRENT_PATH: 'id03',
    LOADING_INDICATOR: 'id03b',
    COMMANDS_AREA: 'commands',
    ADD_CURRENT_TOP: 'id04',
    ADD_CURRENT_BOTTOM: 'id05',
  };

  const CSS_CLASSES = {
    FOLDER_ROW: 'folder-row',
    FOLDER_NAME: 'folder-name',
    FOLDER_ACTION: 'folder-action',
    HEADER: 'header',
    FOLDER: 'id02d',
    FILE: 'id02f',
    CURRENT_FOLDER: 'current-folder',
    ADD_BUTTON: 'btn btn-sm btn-outline-info py-0 px-2',
  };

  function init(directory) {
    const url = buildApiUrl(directory);
    const loadingNode = document.getElementById(DOM_IDS.LOADING_INDICATOR);
    if (loadingNode) {
      loadingNode.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Loading…';
    }
    fetchDirectoryData(url, loadingNode);
  }

  function buildApiUrl(directory) {
    const trigger = document.getElementById('folder-browser');
    const configuredBase = trigger && trigger.dataset && trigger.dataset.apiUrl;
    let baseUrl = configuredBase;
    if (!baseUrl) {
      const currentUrl = window.location.href.split('?')[0];
      const urlParts = currentUrl.split('/');
      baseUrl = urlParts.slice(0, -2).join('/') + '/dir-browser/';
    }
    return directory ? `${baseUrl}?dir=${encodeURIComponent(directory)}` : baseUrl;
  }

  function fetchDirectoryData(url, loadingNode) {
    fetch(url, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function (response) {
        if (loadingNode) loadingNode.textContent = '';
        displayFolders(response);
      })
      .catch(function (err) {
        if (loadingNode) {
          loadingNode.textContent = 'Error loading directory: ' + err.message;
        }
      });
  }

  function displayFolders(response) {
    const [root, folders] = response;
    const list = document.getElementById(DOM_IDS.FOLDER_LIST);
    if (!list) return;

    clearList(list);
    removeById(DOM_IDS.ADD_CURRENT_TOP);
    removeById(DOM_IDS.ADD_CURRENT_BOTTOM);

    createHeader(list);

    if (!folders || folders.length === 0) {
      const emptyRow = document.createElement('div');
      emptyRow.className = 'p-3 text-center dm-muted small';
      emptyRow.textContent = 'This directory is empty.';
      list.appendChild(emptyRow);
    } else {
      folders.forEach(function (folder, index) {
        list.appendChild(createFolderRow(folder, root, index));
      });
    }

    updateCurrentPathDisplay(root, list);
  }

  function clearList(list) {
    while (list.firstChild) {
      list.removeChild(list.firstChild);
    }
  }

  function createHeader(list) {
    const header = document.createElement('div');
    header.className = `${CSS_CLASSES.FOLDER_ROW} ${CSS_CLASSES.HEADER}`;

    const nameCell = document.createElement('div');
    nameCell.className = CSS_CLASSES.FOLDER_NAME;
    nameCell.textContent = 'Name';

    const actionCell = document.createElement('div');
    actionCell.className = CSS_CLASSES.FOLDER_ACTION;
    actionCell.textContent = 'Action';

    header.appendChild(nameCell);
    header.appendChild(actionCell);
    list.appendChild(header);
  }

  function createFolderRow(folder, root) {
    const [name, isFolder] = folder;
    const fullPath = root !== '.' ? `${root}/${name}` : name;

    const row = document.createElement('div');
    row.className = `${CSS_CLASSES.FOLDER_ROW} ${isFolder ? CSS_CLASSES.FOLDER : CSS_CLASSES.FILE}`;

    const nameCell = document.createElement('div');
    nameCell.className = CSS_CLASSES.FOLDER_NAME;

    const icon = document.createElement('i');
    icon.className = isFolder
      ? (name === '..' ? 'fas fa-level-up-alt me-2 text-info' : 'fas fa-folder me-2 text-warning')
      : 'fas fa-file-archive me-2 text-info';
    nameCell.appendChild(icon);

    const nameText = document.createElement('span');
    nameText.textContent = name;
    nameCell.appendChild(nameText);

    const actionCell = document.createElement('div');
    actionCell.className = CSS_CLASSES.FOLDER_ACTION;

    if (isFolder) {
      nameCell.addEventListener('click', function () {
        init(fullPath);
      });
      if (name !== '..') {
        const addButton = document.createElement('button');
        addButton.type = 'button';
        addButton.className = CSS_CLASSES.ADD_BUTTON;
        addButton.innerHTML = '<i class="fas fa-plus me-1"></i>Add';
        addButton.addEventListener('click', function (e) {
          e.stopPropagation();
          addPathToArea(fullPath);
        });
        actionCell.appendChild(addButton);
      }
    } else {
      nameCell.addEventListener('click', function () {
        addPathToArea(fullPath);
      });
      const addButton = document.createElement('button');
      addButton.type = 'button';
      addButton.className = CSS_CLASSES.ADD_BUTTON;
      addButton.innerHTML = '<i class="fas fa-plus me-1"></i>Add';
      addButton.addEventListener('click', function (e) {
        e.stopPropagation();
        addPathToArea(fullPath);
      });
      actionCell.appendChild(addButton);
    }

    row.appendChild(nameCell);
    row.appendChild(actionCell);
    return row;
  }

  function updateCurrentPathDisplay(root, list) {
    const currentPathElement = document.getElementById(DOM_IDS.CURRENT_PATH);
    if (!currentPathElement) return;

    if (root === '.') {
      currentPathElement.textContent = '/';
    } else {
      currentPathElement.textContent = root;
      createAddCurrentFolderButton(root, list, DOM_IDS.ADD_CURRENT_TOP, true);
      createAddCurrentFolderButton(root, list, DOM_IDS.ADD_CURRENT_BOTTOM, false);
    }
  }

  function createAddCurrentFolderButton(root, list, id, insertBefore) {
    const wrap = document.createElement('div');
    wrap.id = id;
    wrap.className = 'my-2';

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-sm btn-outline-success ' + CSS_CLASSES.CURRENT_FOLDER;
    button.innerHTML = '<i class="fas fa-folder-plus me-1"></i>Add current folder';
    button.addEventListener('click', function () {
      addPathToArea(root);
    });
    wrap.appendChild(button);

    if (insertBefore) {
      list.parentNode.insertBefore(wrap, list);
    } else {
      list.parentNode.appendChild(wrap);
    }
  }

  function addPathToArea(fullPath) {
    const commandsArea = document.getElementById(DOM_IDS.COMMANDS_AREA);
    if (!commandsArea) return;
    const current = commandsArea.value || '';
    const existingLines = current.split(/\r?\n/).map(function (l) { return l.trim(); }).filter(Boolean);
    if (existingLines.indexOf(fullPath) === -1) {
      commandsArea.value = current.trim() ? current.replace(/\s+$/, '') + '\n' + fullPath : fullPath;
      commandsArea.dispatchEvent(new Event('input', { bubbles: true }));
    }
    commandsArea.focus();
  }

  function removeById(id) {
    const element = document.getElementById(id);
    if (element && element.parentNode) {
      element.parentNode.removeChild(element);
    }
  }

  return {
    init: init,
  };
})();

document.addEventListener('DOMContentLoaded', function () {
  window.dirBrowser = DirBrowser.init;
});
