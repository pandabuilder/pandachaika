// ==UserScript==
// @name        Panda Backup
// @namespace   Panda Backup
// @description Adds link to galleries for JSON crawling
// @include     http://e-hentai.org/*
// @include     http://exhentai.org/*
// @include     https://e-hentai.org/*
// @include     https://exhentai.org/*
// @version     0.3.0
// @grant       GM_xmlhttpRequest
// @grant       GM_setValue
// @grant       GM_getValue
// ==/UserScript==

(function () {
    'use strict';

    const TITLE = 'Panda Backup';
    const CRAWL_ICON = 'https://ehgt.org/g/t.png';

    // Stored settings: name in the script's data, input id in the configuration dialog, label, default.
    const SETTINGS = [
        { key: 'activeUserToken', input: 'pb-user-token', label: 'Token:', fallback: null },
        { key: 'activeUserServerUrl', input: 'pb-server-url', label: 'Server URL (no trailing slash):', fallback: null },
        { key: 'activeUserIconUrl', input: 'pb-icon-url', label: 'Icon URL (for browser notifications):', fallback: null },
        { key: 'activeUserDownloadReason', input: 'pb-download-reason', label: 'Download Reason:', fallback: 'backup' },
    ];

    // Everything is prefixed with "pb-" so the site's own CSS and ids aren't affected.
    const CSS = `
.pb-modal {
    display: none;
    position: fixed;
    z-index: 10001;
    padding-top: 100px;
    left: 0;
    top: 0;
    width: 100%;
    height: 100%;
    overflow: auto;
    background-color: rgba(0, 0, 0, 0.4);
}
.pb-modal.pb-open {
    display: block;
}
.pb-modal-content {
    position: relative;
    background-color: #fefefe;
    margin: auto;
    padding: 0;
    border: 1px solid #888;
    width: 50%;
    box-shadow: 0 4px 8px 0 rgba(0, 0, 0, 0.2), 0 6px 20px 0 rgba(0, 0, 0, 0.19);
    text-align: left;
}
.pb-close {
    color: white;
    float: right;
    font-size: 28px;
    font-weight: bold;
    background: none;
    border: 0;
    cursor: pointer;
}
.pb-close:hover,
.pb-close:focus {
    color: #000;
}
.pb-modal-header,
.pb-modal-footer {
    padding: 2px 16px;
    background-color: #5cb85c;
    color: white;
}
.pb-modal-body {
    padding: 2px 16px;
    color: black;
}
.pb-modal-footer input {
    display: block;
    margin-bottom: 8px;
}
.pb-modal-button {
    background-color: #4CAF50;
    border: none;
    color: white;
    padding: 10px 23px;
    margin: 0 4px 8px 0;
    text-align: center;
    display: inline-block;
    font-size: 16px;
    cursor: pointer;
}
.pb-settings {
    position: fixed;
    top: 10px;
    right: 10px;
    z-index: 10000;
    cursor: pointer;
    background-color: rgba(255, 255, 255, 0.8);
    padding: 5px;
    border: 0;
    border-radius: 5px;
    box-shadow: 0 0 5px rgba(0, 0, 0, 0.5);
}
.pb-crawl {
    cursor: pointer;
}
.pb-toasts {
    position: fixed;
    bottom: 16px;
    right: 16px;
    z-index: 10002;
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-width: 360px;
}
.pb-toast {
    padding: 8px 12px;
    border-radius: 5px;
    color: white;
    background-color: #2d6a2d;
    box-shadow: 0 2px 6px rgba(0, 0, 0, 0.4);
    font-size: 13px;
    text-align: left;
    word-break: break-word;
}
.pb-toast.pb-error {
    background-color: #a33;
}
@keyframes pb-click-feedback {
    0%   { transform: scale(1); filter: brightness(100%); }
    50%  { transform: scale(1.15); filter: brightness(150%); }
    100% { transform: scale(1); filter: brightness(100%); }
}
.pb-clicked {
    animation: pb-click-feedback 0.3s ease-out;
}`;

    // Small DOM builder: el('div', {className: 'x', onclick: fn}, child, 'text', ...).
    function el(tag, props, ...children) {
        const node = document.createElement(tag);
        Object.entries(props || {}).forEach(([name, value]) => {
            if (name.startsWith('on')) {
                node.addEventListener(name.slice(2), value);
            } else if (name in node) {
                node[name] = value;
            } else {
                node.setAttribute(name, value);
            }
        });
        node.append(...children);
        return node;
    }

    function addGlobalStyle(css) {
        const head = document.head || document.getElementsByTagName('head')[0];
        if (head) {
            head.appendChild(el('style', { textContent: css }));
        }
    }

    // Modal with a header, a body and a footer. Closes on the ×, on the backdrop and on Escape.
    function createModal(id, title, body, footer) {
        const modal = el('div', { id: id, className: 'pb-modal', role: 'dialog', 'aria-modal': 'true' },
            el('div', { className: 'pb-modal-content' },
                el('div', { className: 'pb-modal-header' },
                    el('button', { type: 'button', className: 'pb-close', title: 'Close', onclick: () => closeModal(modal) }, '×'),
                    el('h2', {}, title)),
                el('div', { className: 'pb-modal-body' }, ...body),
                el('div', { className: 'pb-modal-footer' }, ...footer)));
        modal.addEventListener('click', (event) => {
            if (event.target === modal) {
                closeModal(modal);
            }
        });
        modal.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') {
                closeModal(modal);
            }
        });
        document.body.appendChild(modal);
        return modal;
    }

    function openModal(modal) {
        modal.classList.add('pb-open');
    }

    function closeModal(modal) {
        modal.classList.remove('pb-open');
    }

    function getConfigModal() {
        const existing = document.getElementById('pb-config-modal');
        if (existing) {
            return existing;
        }
        const fields = [];
        SETTINGS.forEach((setting) => {
            fields.push(el('p', {}, el('label', { htmlFor: setting.input }, setting.label)));
            fields.push(el('input', { type: 'text', id: setting.input, size: 60 }));
        });
        const modal = createModal('pb-config-modal', 'Configuration',
            [el('p', {}, 'Enter the Token, Server URL, Icon URL and Download Reason you want to use for requests to ' +
                'Panda Backup. You can manually reset these values by deleting activeUserToken, activeUserServerUrl, ' +
                'activeUserIconUrl or activeUserDownloadReason from this script\'s data.')],
            [...fields,
                el('button', { type: 'button', className: 'pb-modal-button', onclick: saveConfiguration }, 'Save'),
                el('button', { type: 'button', className: 'pb-modal-button', onclick: () => closeModal(modal) }, 'Cancel')]);
        return modal;
    }

    function showConfigModal() {
        const modal = getConfigModal();
        SETTINGS.forEach((setting) => {
            document.getElementById(setting.input).value = GM_getValue(setting.key, setting.fallback) || '';
        });
        openModal(modal);
        document.getElementById(SETTINGS[0].input).focus();
    }

    function saveConfiguration() {
        SETTINGS.forEach((setting) => {
            let value = document.getElementById(setting.input).value.trim();
            if (setting.key === 'activeUserServerUrl') {
                value = value.replace(/\/+$/, '');
            }
            GM_setValue(setting.key, value);
        });
        closeModal(getConfigModal());
        notify('Settings saved.');
    }

    function checkConfiguration() {
        if (!GM_getValue('activeUserToken', null) || !GM_getValue('activeUserServerUrl', null)) {
            showConfigModal();
        }
    }

    function insertSettingsIcon() {
        document.body.appendChild(el('button', {
            type: 'button',
            className: 'pb-settings',
            title: TITLE + ' Settings',
            onclick: showConfigModal,
        }, '⚙️'));
    }

    // Asks whether the gallery should replace the parent gallery's archive (OK) or be queued next to it (No).
    function displayModalConfirm(message, cbOK, cbNO) {
        let modal = document.getElementById('pb-confirm-modal');
        if (!modal) {
            modal = createModal('pb-confirm-modal', 'Confirm',
                [el('p', { id: 'pb-confirm-message' })],
                [el('button', { type: 'button', id: 'pb-confirm-ok', className: 'pb-modal-button' }, 'OK'),
                    el('button', { type: 'button', id: 'pb-confirm-no', className: 'pb-modal-button' }, 'No'),
                    el('button', { type: 'button', className: 'pb-modal-button', onclick: () => closeModal(modal) }, 'Cancel')]);
        }
        document.getElementById('pb-confirm-message').textContent = message;
        // Replaced on every call, so a previous gallery's callbacks don't run too.
        document.getElementById('pb-confirm-ok').onclick = () => { closeModal(modal); cbOK(); };
        document.getElementById('pb-confirm-no').onclick = () => { closeModal(modal); cbNO(); };
        openModal(modal);
    }

    function canUseNotifications() {
        return typeof Notification !== 'undefined';
    }

    function requestNotificationPermission() {
        if (canUseNotifications() && Notification.permission === 'default') {
            try {
                const result = Notification.requestPermission();
                if (result && typeof result.catch === 'function') {
                    result.catch(() => {});
                }
            } catch (e) {
                // Some browsers only allow asking from a user gesture: in-page messages are used instead.
            }
        }
    }

    // A desktop notification when they're allowed, otherwise a message in the corner of the page.
    function notify(message, isError) {
        const text = isError ? 'ERROR: ' + message : message;
        if (canUseNotifications() && Notification.permission === 'granted') {
            try {
                new Notification(TITLE, { body: text, icon: GM_getValue('activeUserIconUrl', '') || undefined });
                return;
            } catch (e) {
                // e.g. Chrome on Android only allows notifications from a service worker.
            }
        }
        let container = document.getElementById('pb-toasts');
        if (!container) {
            container = el('div', { id: 'pb-toasts', className: 'pb-toasts', role: 'status' });
            document.body.appendChild(container);
        }
        const toast = el('div', { className: 'pb-toast' + (isError ? ' pb-error' : '') }, TITLE + ': ' + text);
        container.appendChild(toast);
        setTimeout(() => toast.remove(), isError ? 8000 : 4000);
    }

    function parseJSON(text) {
        try {
            return JSON.parse(text);
        } catch (e) {
            return null;
        }
    }

    function sendWebCrawlerAction(link, parentLink, action, reason, ignoreGlobalFilters = false) {
        const serverUrl = GM_getValue('activeUserServerUrl', '');
        if (!serverUrl) {
            notify('Set the server URL first.', true);
            showConfigModal();
            return;
        }

        const data = { operation: 'webcrawler', args: { link: link, action: action } };
        if (parentLink !== null) {
            data.args.parentLink = parentLink;
        }
        if (reason !== null) {
            data.args.reason = reason;
        }
        if (ignoreGlobalFilters) {
            data.args.ignore_global_filters = true;
        }

        GM_xmlhttpRequest({
            method: 'POST',
            url: serverUrl.replace(/\/+$/, '') + '/api/v1/remote/',
            data: JSON.stringify(data),
            headers: {
                'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + GM_getValue('activeUserToken', ''),
            },
            timeout: 30000,
            onload: function (response) {
                const jsonResponse = parseJSON(response.responseText);
                if (!jsonResponse || typeof jsonResponse !== 'object') {
                    notify('Could not parse the server response (HTTP ' + response.status + ').', true);
                } else if (jsonResponse.error) {
                    // API error envelope: {"error": {"code": "...", "message": "..."}}
                    const error = jsonResponse.error;
                    notify(typeof error === 'object' ? error.message : String(error), true);
                } else if (jsonResponse.action === 'confirmDeletion') {
                    displayModalConfirm(
                        jsonResponse.message,
                        () => sendWebCrawlerAction(link, parentLink, 'replaceFound', getDownloadReason()),
                        () => sendWebCrawlerAction(link, parentLink, 'queueFound', getDownloadReason())
                    );
                } else {
                    notify(jsonResponse.message || 'Sent.');
                }
            },
            onerror: function () {
                notify('Could not reach the server at ' + serverUrl + '.', true);
            },
            ontimeout: function () {
                notify('The server took too long to answer.', true);
            },
        });
    }

    function getDownloadReason() {
        return GM_getValue('activeUserDownloadReason', 'backup');
    }

    // Plays a short animation on the clicked crawl icon.
    function addClickFeedback(element) {
        const img = element.querySelector('img');
        if (img) {
            img.classList.remove('pb-clicked');
            // Restart the animation when clicked again.
            void img.offsetWidth;
            img.classList.add('pb-clicked');
            setTimeout(() => img.classList.remove('pb-clicked'), 300);
        }
    }

    // The "T" icon that sends the gallery to Panda Backup.
    function crawlButton(galleryLink, parentLink, imgProps, wrapperStyle) {
        const wrapper = el('div', { className: 'pb-crawl', title: galleryLink },
            el('img', Object.assign({ src: CRAWL_ICON, alt: 'T' }, imgProps)));
        Object.assign(wrapper.style, wrapperStyle || {});
        wrapper.addEventListener('click', function () {
            addClickFeedback(wrapper);
            sendWebCrawlerAction(galleryLink, parentLink, null, getDownloadReason());
        });
        return wrapper;
    }

    function hrefOf(node) {
        return node ? node.getAttribute('href') : null;
    }

    // List mode: after each gallery's title.
    function modifyDivList(currentDiv) {
        const galleryLink = hrefOf(currentDiv.querySelector('a'));
        if (galleryLink && currentDiv.parentNode) {
            currentDiv.parentNode.appendChild(crawlButton(galleryLink, null, { className: 'n' }, { margin: '5px 0px 0px 0px' }));
        }
    }

    // Thumbnail mode: next to the download icon.
    function modifyDivThumbnail(currentDiv) {
        const galleryLink = hrefOf(currentDiv.querySelector('.gl3t a'));
        const rightBot = currentDiv.querySelector('.gl5t .gldown');
        if (galleryLink && rightBot && rightBot.parentNode) {
            rightBot.parentNode.appendChild(crawlButton(galleryLink, null, { className: 'tn' },
                { cssFloat: 'right', margin: '5px -20px 0px 10px' }));
        }
    }

    // Extended mode: next to the download icon.
    function modifyDivExtended(currentDiv) {
        const firstDiv = currentDiv.querySelector('div');
        const galleryLink = firstDiv && hrefOf(firstDiv.children[1]);
        const rightBot = firstDiv && firstDiv.querySelector('.gl3e .gldown');
        if (galleryLink && rightBot && rightBot.parentNode) {
            rightBot.parentNode.appendChild(crawlButton(galleryLink, null, { className: 'tn' }, { margin: '0px 0px 0px 2px' }));
        }
    }

    // The parent gallery's link, from the "Parent:" row of a gallery page's details.
    function findParentLink() {
        for (const infoNode of document.getElementsByClassName('gdt1')) {
            const value = infoNode.nextElementSibling;
            const link = value && value.querySelector('a');
            if (infoNode.textContent.includes('Parent:') && link) {
                return link.href;
            }
        }
        return null;
    }

    function insertCrawler() {
        // Gallery page
        const container = document.getElementById('gd5');
        if (container !== null) {
            container.appendChild(crawlButton(document.URL, findParentLink(), { style: 'height: auto; width: auto' }));
            return true;
        }
        // Main page: list, thumbnails or extended mode
        const modes = [['gl3m', modifyDivList], ['gl1t', modifyDivThumbnail], ['gl2e', modifyDivExtended]];
        for (const [className, modify] of modes) {
            const items = document.getElementsByClassName(className);
            if (items.length !== 0) {
                Array.from(items).forEach(modify);
                return true;
            }
        }
        return false;
    }

    addGlobalStyle(CSS);
    insertCrawler();
    requestNotificationPermission();
    checkConfiguration();
    insertSettingsIcon();
})();
