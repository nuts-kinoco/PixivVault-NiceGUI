(() => {
    if (window.pvNavigation) return;
    const narrow = matchMedia('(max-width: 640px)');
    const root = node => node?.closest?.('[data-pv-navigation]');
    const toggle = region => region?.querySelector('[data-testid=nav-toggle]');
    const opened = region => toggle(region)?.getAttribute('aria-expanded') === 'true';
    // A compact menu can extend beyond the short shell. Native Tab scrolling
    // is not repeated when the viewport shrinks after focus has already moved.
    function revealFocusedTab() {
        if (!narrow.matches) return;
        const tab = document.activeElement?.closest?.('.pv-nav .pv-tab');
        if (!tab || !opened(root(tab)) || !tab.matches(':focus-visible')) return;
        const bounds = tab.getBoundingClientRect();
        const menu = tab.closest('.pv-nav').getBoundingClientRect();
        if (bounds.top < Math.max(0, menu.top) || bounds.bottom > Math.min(innerHeight, menu.bottom))
            tab.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'instant'});
    }
    // A status banner can shift the menu after focus or a resize has settled.
    const headerLayout = new ResizeObserver(revealFocusedTab);
    let watchedRegion = null;
    document.addEventListener('focusin', event => {
        const tab = narrow.matches && event.target.closest?.('.pv-nav .pv-tab');
        const region = tab ? root(tab) : null;
        if (region !== watchedRegion) {
            headerLayout.disconnect();
            watchedRegion = region;
            for (let sibling = region?.previousElementSibling; sibling; sibling = sibling.previousElementSibling)
                headerLayout.observe(sibling);
        }
        if (tab) requestAnimationFrame(revealFocusedTab);
    });
    window.addEventListener('resize', () => {
        if (narrow.matches) requestAnimationFrame(revealFocusedTab);
    });
    function setOpen(region, value, restore = false) {
        const button = toggle(region);
        if (!button) return;
        button.setAttribute('aria-expanded', String(value));
        button.querySelector('[data-nav-action]').textContent = value ? '画面一覧を閉じる' : '画面一覧を開く';
        if (restore) button.focus({preventScroll:true});
    }
    document.addEventListener('click', event => {
        const region = root(event.target);
        if (!region || !narrow.matches) return;
        if (toggle(region).contains(event.target)) setOpen(region, !opened(region));
        if (event.target.closest('.pv-tab') && opened(region)) setOpen(region, false);
    });
    document.addEventListener('focusout', event => {
        const region = root(event.target);
        if (opened(region) && event.relatedTarget && !region.contains(event.relatedTarget)) setOpen(region, false);
    });
    const toolbars = new WeakSet();
    const toolbarSelector = 'details[data-pv-toolbar-key]';
    function syncToolbar(details) {
        details.querySelector('summary')?.setAttribute('aria-expanded', String(details.open));
    }
    function setupToolbars() {
        for (const details of document.querySelectorAll(toolbarSelector)) {
            if (toolbars.has(details)) continue;
            toolbars.add(details);
            if (details.dataset.pvToolbarKey !== 'personal') {
                try {
                    const saved = localStorage.getItem('pv-toolbar-' + details.dataset.pvToolbarKey);
                    if (saved !== null) details.open = saved === 'true';
                } catch {}
            }
            syncToolbar(details);
        }
    }
    function start() {
        const region = document.querySelector('[data-pv-navigation]');
        setOpen(region, opened(region));
        new MutationObserver(records => {
            for (const record of records) {
                for (const node of record.addedNodes) {
                    if (node.nodeType !== Node.ELEMENT_NODE) continue;
                    const action = node.matches('[data-nav-action]') ? node : node.querySelector('[data-nav-action]');
                    if (action) setOpen(root(action), opened(root(action)));
                }
            }
            if (records.some(record => [...record.addedNodes].some(node =>
                node.nodeType === Node.ELEMENT_NODE && (node.matches(toolbarSelector) || node.querySelector(toolbarSelector))))) {
                setupToolbars();
            }
        }).observe(document.body, {childList:true, subtree:true});
        setupToolbars();
    }
    if (document.body) start();
    else document.addEventListener('DOMContentLoaded', start, {once:true});
    document.addEventListener('toggle', event => {
        const details = event.target;
        if (!details.matches?.(toolbarSelector)) return;
        syncToolbar(details);
        if (details.dataset.pvToolbarKey !== 'personal') {
            try {
                localStorage.setItem('pv-toolbar-' + details.dataset.pvToolbarKey, String(details.open));
            } catch {}
        }
    }, true);
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || event.isComposing || event.keyCode === 229 || event.defaultPrevented) return;
        const region = document.querySelector('[data-pv-navigation]');
        if (narrow.matches && opened(region) && !event.target.closest('.pv-viewer-overlay, .q-dialog, .q-menu')) {
            event.preventDefault();
            event.stopPropagation();
            setOpen(region, false, true);
            return;
        }
        if (event.target.closest('.pv-candidates-box [aria-expanded=true], .pv-candidate-menu:not([hidden])')) return;
        const details = event.target.closest(toolbarSelector);
        if (details?.open) {
            event.preventDefault();
            event.stopPropagation();
            details.open = false;
            details.querySelector('summary')?.focus({preventScroll:true});
        }
    }, true);
    narrow.addEventListener('change', () => {
        const region = document.querySelector('[data-pv-navigation]');
        if (!region) return;
        const focused = document.activeElement;
        if (narrow.matches && focused?.closest('.pv-nav')) {
            setOpen(region, false, true);
        } else {
            if (opened(region)) setOpen(region, false);
            if (!narrow.matches && focused === toggle(region)) {
                region.querySelector('.pv-tab[aria-current=page]:not(:disabled)')?.focus();
            }
        }
    });

    const workCards = '[data-testid=bookmark-card], .pv-library-page-card';
    const workPages = '[data-testid=bookmark-host], [data-testid=library-view]';
    const lastWork = new WeakMap();
    document.addEventListener('focusin', event => {
        const card = event.target.closest(workCards);
        const page = card?.closest(workPages);
        if (!page) return;
        lastWork.set(page, {
            id: card.dataset.workId,
            page: card.dataset.pageNo,
            action: event.target.closest('[data-testid=bookmark-select]') ? '[data-testid=bookmark-select]' :
                '[data-testid=bookmark-open]'
        });
    });

    function workTarget(page) {
        const last = lastWork.get(page);
        if (!last) return null;
        const matches = [...page.querySelectorAll(workCards)].filter(card =>
            card.dataset.workId === last.id && card.getClientRects().length);
        const card = matches.find(card => card.dataset.pageNo === last.page) || matches[0];
        if (!card) lastWork.delete(page);
        if (!card) return null;
        const control = card.matches('.pv-library-page-card') ? card : card.querySelector(last.action);
        return control?.tabIndex === 0 ? control : null;
    }

    function focusPage(content, opener) {
        if (!content?.isConnected) return;
        const library = [...content.querySelectorAll(workPages)].find(node => node.getClientRects().length);
        if (!narrow.matches && !library) return;
        const page = library || [...content.children].find(node => node.getClientRects().length);
        const selector = '[data-testid=library-detail-heading], [data-pv-focus-heading], .pv-library-heading, .pv-ud-title, [role=heading], h1, h2';
        const detail = page?.querySelector('[data-testid=library-detail-heading]');
        const heading = detail?.getClientRects().length ? detail :
            [...(page?.querySelectorAll(selector) || [])].find(node => node.getClientRects().length);
        const origin = (library && workTarget(library)) || heading || page;
        if (origin) {
            if (!origin.hasAttribute('tabindex')) origin.setAttribute('tabindex', '-1');
            window.pvFocus.restore({origin, excluded: opener, retiring:true});
        }
    }
    window.pvNavigation = {focusPage};
})();
