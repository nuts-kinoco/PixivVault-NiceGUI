(() => {
    if (window.__pvGlobalShortcutsInstalled) return;
    window.__pvGlobalShortcutsInstalled = true;

    const VIEWER_KEYS = new Set([
        'arrowleft', 'arrowright', 'pageup', 'pagedown', 'i', 'tab', 'escape',
    ]);
    const LEARNING_KEYS = new Set([
        'arrowleft', 'arrowdown', 'arrowright', 'arrowup',
        'a', 's', 'd', 'w', '1', '2', '3', '4',
    ]);

    const visible = (el) => {
        if (!(el instanceof HTMLElement) || !el.isConnected) return false;
        if (el.classList.contains('hidden')) return false;
        if (el.closest('[hidden], .hidden, [inert], [aria-hidden="true"]')) return false;
        const style = getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        return el.getClientRects().length > 0;
    };

    const isEditable = (target) => {
        if (!(target instanceof Element)) return false;
        const tag = target.tagName?.toLowerCase();
        return (['input', 'textarea', 'select'].includes(tag)
                || Boolean(target.isContentEditable)
                || Boolean(target.closest('[contenteditable="true"], [role=slider]')));
    };

    const hasBlockingPopup = () => {
        for (const el of document.querySelectorAll('.q-dialog .q-dialog__inner, .q-menu')) {
            if (visible(el)) return true;
        }
        return false;
    };

    const activeViewer = () => [...document.querySelectorAll('[data-pv-viewer-shortcuts="true"]')]
        .filter(el => el.getAttribute('aria-hidden') === 'false' && visible(el)).at(-1);

    const pendingViewer = () => [...document.querySelectorAll(
        '[data-pv-viewer-shortcuts="true"][data-viewer-pending="true"]')]
        .filter(el => el.isConnected && !el.parentElement?.closest('[hidden], .hidden, [inert], [aria-hidden="true"]'))
        .at(-1);

    document.addEventListener('focusin', (event) => {
        const waiting = pendingViewer();
        const dialog = waiting && document.getElementById(waiting.id + '-loading');
        const viewer = activeViewer() || (visible(dialog) ? dialog : null);
        if (!viewer || viewer.contains(event.target) ||
            visible(event.target.closest('.q-dialog .q-dialog__inner, .q-menu'))) return;
        const previous = event.relatedTarget;
        const control = viewer.contains(previous) && visible(previous) &&
            !previous.matches(':disabled, [aria-disabled="true"]') ? previous :
            viewer.querySelector('[data-testid=viewer-close], [data-testid=viewer-loading-close]') ?? viewer;
        control.focus({preventScroll:true});
    }, true);

    const forward = (target, event) => {
        event.preventDefault();
        event.stopPropagation();
        const synthetic = new KeyboardEvent('keydown', {
            key: event.key,
            code: event.code,
            ctrlKey: event.ctrlKey,
            shiftKey: event.shiftKey,
            altKey: event.altKey,
            metaKey: event.metaKey,
            bubbles: false,
            cancelable: true,
        });
        synthetic.__pvGlobalForwarded = true;
        target.dispatchEvent(synthetic);
    };

    document.addEventListener('keydown', (event) => {
        if (event.defaultPrevented || event.__pvGlobalForwarded ||
            event.repeat || event.isComposing || event.keyCode === 229) return;
        if (isEditable(event.target) || hasBlockingPopup()) return;

        const key = (event.key || '').toLowerCase();
        if (!key) return;

        // 1) 開いている画集ビューアが最優先（表示中は背後の学習タブへ絶対に落とさない）
        const viewer = activeViewer();
        if (viewer) {
            if (!viewer.contains(event.target) &&
                !event.ctrlKey && !event.altKey && !event.metaKey &&
                VIEWER_KEYS.has(key)) {
                forward(viewer, event);
            }
            return;
        }

        // 読み込み中は閉じる操作だけを受け付け、背面へキーを渡さない。
        const waiting = pendingViewer();
        if (waiting) {
            if (!event.ctrlKey && !event.altKey && !event.metaKey) {
                if (key === 'escape') forward(waiting, event);
                if (key === 'tab') event.preventDefault();
            }
            return;
        }

        // 作者ブラウザ等のオーバーレイが開いているときは背後の学習タブへ飛ばさない
        for (const overlay of document.querySelectorAll('[data-testid="author-browse-overlay"]')) {
            if (visible(overlay)) return;
        }

        // 2) アクティブな学習タブ
        const learning = [...document.querySelectorAll('[data-pv-learning-shortcuts="true"][data-active="true"]')]
            .filter(el => el.getAttribute('data-review-open') !== 'true' && visible(el))
            .at(-1) ?? null;
        if (!learning || learning.contains(event.target)) return;
        if (event.target instanceof Element &&
            event.target.closest('[role=dialog], [data-testid=discovery-settings-panel]')) return;

        if (event.altKey) return;
        if (event.ctrlKey || event.metaKey) {
            if (key === 'z' && !event.shiftKey) forward(learning, event);
            return;
        }
        if (key === 'escape' || key === 'esc') {
            if (learning.getAttribute('data-summary-open') === 'true') forward(learning, event);
            return;
        }
        if (LEARNING_KEYS.has(key)) {
            forward(learning, event);
        }
    });
})();
