document.querySelectorAll(".collapse-icon").forEach(element => {
    element.addEventListener("click", (event) => {
        const imgElement = event.currentTarget.querySelector('i');
        if (imgElement.classList.contains('fa-chevron-down')) {
            imgElement.classList = "fas fa-chevron-up";
        } else {
            imgElement.classList = "fas fa-chevron-down";
        }
    });
});


// Hover preview of the image in data-image-url, on every .img-preview element. Global so pages can call it again
// for rows they add later (DM.initPopovers in js/dm-pages.js is the same function).
function initImagePopovers(scope) {
    if (typeof bootstrap === 'undefined' || !bootstrap.Popover) return;
    (scope || document).querySelectorAll('.img-preview').forEach(el => {
        if (bootstrap.Popover.getInstance(el)) return;
        new bootstrap.Popover(el, {
            trigger: 'hover',
            html: true,
            placement: 'auto',
            // Sized by .popover-body img in main.css.
            content: () => {
                if (!el.dataset.imageUrl) return '';
                const img = document.createElement('img');
                img.alt = '';
                img.src = el.dataset.imageUrl;
                return img;
            },
        });
    });
}

initImagePopovers(document);

document.addEventListener('DOMContentLoaded', () => {
    const toggleButtons = document.querySelectorAll('.js-instant-toggle');

    toggleButtons.forEach(button => {
        button.addEventListener('click', () => {
            const targetSelector = button.getAttribute('data-toggle-target');

            if (targetSelector) {
                const targetElement = document.querySelector(targetSelector);

                if (targetElement) {
                    targetElement.classList.toggle('d-none');
                }
            }
        });
    });

    const themeMenu = document.getElementById('pg-theme-menu');
    if (themeMenu) {
        const themeItems = themeMenu.querySelectorAll('[data-pg-theme]');
        const themeColorMeta = document.querySelector('meta[name="theme-color"]');

        const syncThemeUI = (activeTheme) => {
            themeItems.forEach(item => {
                const isActive = item.getAttribute('data-pg-theme') === activeTheme;
                item.classList.toggle('pg-theme-active', isActive);
                if (isActive) {
                    item.setAttribute('aria-current', 'true');
                } else {
                    item.removeAttribute('aria-current');
                }
            });
            if (themeColorMeta) {
                const bg = getComputedStyle(document.documentElement).getPropertyValue('--pg-bg-darkest').trim();
                if (bg) {
                    themeColorMeta.setAttribute('content', bg);
                }
            }
        };

        const applyTheme = (theme) => {
            if (theme) {
                document.documentElement.dataset.theme = theme;
                try { localStorage.setItem('pg-theme', theme); } catch (e) {}
            } else {
                delete document.documentElement.dataset.theme;
                try { localStorage.removeItem('pg-theme'); } catch (e) {}
            }
            syncThemeUI(theme);
            document.dispatchEvent(new CustomEvent('pg:themechange', { detail: { theme } }));
        };

        const initialTheme = document.documentElement.dataset.theme || '';
        syncThemeUI(initialTheme);

        themeItems.forEach(item => {
            item.addEventListener('click', () => {
                applyTheme(item.getAttribute('data-pg-theme') || '');
            });
        });
    }
});


