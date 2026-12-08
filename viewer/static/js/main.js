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


const popoverTriggerList = document.querySelectorAll('.img-preview')
const popoverList = [...popoverTriggerList].map(popoverTriggerEl => new bootstrap.Popover(popoverTriggerEl, {
    trigger : 'hover',
    html : true,
    content : function(){
        return popoverTriggerEl.dataset['height'] ?
        '<img alt="" height="' + popoverTriggerEl.dataset['height'] + '" width="' + popoverTriggerEl.dataset['width'] + '" src="'+popoverTriggerEl.dataset['imageUrl']+'">' :
            '<img alt="" src="'+popoverTriggerEl.dataset['imageUrl']+'">';
    }
}))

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


