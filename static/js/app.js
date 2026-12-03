/* App shell behaviour shared by every page: navigation progress bar, toast
   messages, confirm-before-submit, the mobile "More" sheet and notifications.
   Wrapped in an IIFE so nothing leaks into the global scope that page scripts
   (catalog.js, orders.js, inline scripts) share. */
(function () {
    'use strict';

    const body = document.body;

    /* ---- Confirm-before-submit: <form data-confirm="Are you sure?"> ----
       Capture phase so it runs before other submit handlers; the message is
       read at submit time so pages can update it live (e.g. selected count). */
    document.addEventListener(
        'submit',
        (event) => {
            const form = event.target;
            if (!(form instanceof HTMLFormElement)) {
                return;
            }
            const message = form.dataset.confirm;
            if (message && !window.confirm(message)) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        },
        true
    );

    /* ---- Enter in a quantity or price box only confirms that box ----
       Otherwise the browser "submits" the surrounding order form: in the
       catalog that jumps to Review, on Review it opens the quotation. */
    document.addEventListener(
        'keydown',
        (event) => {
            if (event.key !== 'Enter' || event.isComposing) {
                return;
            }
            const field = event.target;
            if (field instanceof HTMLInputElement && field.matches('.qty-input, .price-input')) {
                event.preventDefault();
                field.blur(); // commits the value (change event) and closes the phone keyboard
            }
        },
        true
    );

    /* ---- Top progress bar while the next page loads ---- */
    let progressTimer = null;
    const startProgress = () => {
        body.classList.add('is-navigating');
        clearTimeout(progressTimer);
        progressTimer = setTimeout(stopProgress, 12000);
    };
    const stopProgress = () => {
        clearTimeout(progressTimer);
        body.classList.remove('is-navigating');
    };
    const looksLikeDownload = (url) => /\/download\b|\/export\b|\.csv(\?|$)|\.pdf(\?|$)|\/sample\b/i.test(url || '');

    document.addEventListener('click', (event) => {
        const link = event.target.closest('a[href]');
        if (!link || event.defaultPrevented || event.button !== 0) {
            return;
        }
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
            return;
        }
        const href = link.getAttribute('href') || '';
        if (
            !href ||
            href.startsWith('#') ||
            href.startsWith('javascript:') ||
            link.target === '_blank' ||
            link.hasAttribute('download') ||
            link.hasAttribute('data-no-progress') ||
            looksLikeDownload(href)
        ) {
            return;
        }
        try {
            const url = new URL(link.href, window.location.href);
            if (url.origin !== window.location.origin || /^(tel|mailto):/i.test(href)) {
                return;
            }
            if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) {
                return;
            }
        } catch (error) {
            return;
        }
        startProgress();
    });

    document.addEventListener('submit', (event) => {
        if (event.defaultPrevented) {
            return;
        }
        const form = event.target;
        const submitter = event.submitter;
        const target = (submitter && submitter.getAttribute('formtarget')) || form.getAttribute('target');
        if (target === '_blank' || form.hasAttribute('data-no-progress')) {
            return;
        }
        if (submitter && (submitter.hasAttribute('data-no-progress') || /export/.test(submitter.dataset.action || ''))) {
            return;
        }
        if (looksLikeDownload((submitter && submitter.getAttribute('formaction')) || form.getAttribute('action'))) {
            return;
        }
        startProgress();
        markBusy(submitter);
    });

    /* The button that sent the form shows a spinner until the next page
       arrives. Not disabled: a disabled submitter would drop its own
       name/value from the request. Pages that draw their own spinner win. */
    const clearBusy = (button) => {
        button.classList.remove('is-busy');
        button.removeAttribute('aria-busy');
    };
    function markBusy(button) {
        if (!button || !button.classList.contains('button') || button.disabled || button.querySelector('.spinner')) {
            return;
        }
        button.classList.add('is-busy');
        button.setAttribute('aria-busy', 'true');
        setTimeout(() => clearBusy(button), 15000);
    }

    window.addEventListener('pageshow', () => {
        stopProgress();
        document.querySelectorAll('.button.is-busy').forEach(clearBusy);
    });

    /* ---- Toasts (flash messages) ---- */
    const dismissToast = (toast) => {
        if (!toast || toast.classList.contains('is-leaving')) {
            return;
        }
        toast.classList.add('is-leaving');
        setTimeout(() => toast.remove(), 260);
    };
    const wireToast = (toast) => {
        toast.querySelector('.flash-close')?.addEventListener('click', () => dismissToast(toast));
        const category = toast.dataset.category || '';
        if (!['error', 'danger', 'warning'].includes(category)) {
            setTimeout(() => dismissToast(toast), toast.dataset.timeout ? Number(toast.dataset.timeout) : 6000);
        }
    };
    document.querySelectorAll('.flash').forEach(wireToast);

    /* Client-side toast with the same look as server flash messages:
       window.appToast('Draft saved', 'success'). */
    window.appToast = (message, category = 'info', { timeout = 3500 } = {}) => {
        let stack = document.querySelector('.flash-stack');
        if (!stack) {
            stack = document.createElement('div');
            stack.className = 'flash-stack';
            stack.setAttribute('role', 'status');
            stack.setAttribute('aria-live', 'polite');
            document.body.appendChild(stack);
        }
        const iconName = category === 'success'
            ? 'check-circle'
            : ['error', 'danger', 'warning'].includes(category) ? 'alert' : 'info';
        const toast = document.createElement('div');
        toast.className = `flash flash-${category}`;
        toast.dataset.category = category;
        toast.dataset.timeout = String(timeout);
        toast.innerHTML = `<svg class="icon" aria-hidden="true" focusable="false"><use href="#i-${iconName}"></use></svg>`
            + '<span></span>'
            + '<button type="button" class="flash-close" aria-label="Dismiss"><svg class="icon" aria-hidden="true" focusable="false"><use href="#i-x"></use></svg></button>';
        toast.querySelector('span').textContent = message;
        stack.appendChild(toast);
        if (['error', 'danger', 'warning'].includes(category)) {
            // Client-side warnings are short-lived hints, not server errors.
            setTimeout(() => dismissToast(toast), Math.max(timeout, 5000));
        }
        wireToast(toast);
        return toast;
    };

    /* ---- Share a file (order PDF) through the phone's share sheet ----
       Phones only allow sharing right after a tap, so the file is fetched
       ahead of time (prefetchShareFile) and shared instantly on tap. Where
       sharing files is not possible (most desktops) it is downloaded. */
    const shareFiles = new Map();
    const fetchShareFile = (url, filename) => {
        if (!shareFiles.has(url)) {
            shareFiles.set(
                url,
                fetch(url, { credentials: 'same-origin' })
                    .then((response) => {
                        if (!response.ok) {
                            throw new Error('download failed');
                        }
                        return response.blob();
                    })
                    .then((blob) => new File([blob], filename, { type: blob.type || 'application/pdf' }))
                    .catch((error) => {
                        shareFiles.delete(url);
                        throw error;
                    })
            );
        }
        return shareFiles.get(url);
    };
    window.prefetchShareFile = (url, filename) => {
        if (navigator.canShare) {
            fetchShareFile(url, filename).catch(() => {});
        }
    };
    window.shareFile = async ({ url, filename, title, text }) => {
        const download = () => {
            const link = document.createElement('a');
            link.href = url;
            link.download = filename;
            document.body.appendChild(link);
            link.click();
            link.remove();
        };
        if (!navigator.canShare) {
            download();
            return 'downloaded';
        }
        try {
            const file = await fetchShareFile(url, filename);
            if (!navigator.canShare({ files: [file] })) {
                download();
                return 'downloaded';
            }
            await navigator.share({ files: [file], title, text });
            return 'shared';
        } catch (error) {
            if (error && error.name === 'AbortError') {
                return 'cancelled';
            }
            download();
            return 'downloaded';
        }
    };

    /* ---- Pop-up layers (More sheet, notifications) ----
       Closing adds .is-closing so the CSS exit can play, then hides. */
    const reducedMotion = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
    const exitTimers = new WeakMap();
    const isLayerOpen = (layer) => Boolean(layer) && !layer.hidden && !layer.classList.contains('is-closing');
    const showLayer = (layer) => {
        clearTimeout(exitTimers.get(layer));
        layer.classList.remove('is-closing');
        layer.hidden = false;
    };
    const hideLayer = (layer) => {
        if (!isLayerOpen(layer)) {
            return;
        }
        if (reducedMotion && reducedMotion.matches) {
            layer.hidden = true;
            return;
        }
        layer.classList.add('is-closing');
        exitTimers.set(
            layer,
            setTimeout(() => {
                layer.hidden = true;
                layer.classList.remove('is-closing');
            }, 200)
        );
    };

    /* ---- Mobile "More" sheet ---- */
    const menuToggle = document.querySelector('.menu-toggle');
    const mobileMenu = document.getElementById('mobile-menu');
    const closeMenu = () => {
        if (!mobileMenu) {
            return;
        }
        hideLayer(mobileMenu);
        menuToggle?.setAttribute('aria-expanded', 'false');
        body.classList.remove('menu-open');
    };
    const openMenu = () => {
        if (!mobileMenu) {
            return;
        }
        showLayer(mobileMenu);
        menuToggle?.setAttribute('aria-expanded', 'true');
        body.classList.add('menu-open');
    };
    menuToggle?.addEventListener('click', () => (isLayerOpen(mobileMenu) ? closeMenu() : openMenu()));
    mobileMenu?.querySelector('.menu-close')?.addEventListener('click', closeMenu);
    mobileMenu?.addEventListener('click', (event) => {
        if (event.target === mobileMenu) {
            closeMenu();
        }
    });

    /* ---- Notifications ---- */
    const panel = document.getElementById('notification-panel');
    const toggles = Array.from(document.querySelectorAll('.notification-toggle'));
    const list = document.getElementById('notification-list');
    const emptyState = document.getElementById('notification-empty');
    const badges = Array.from(document.querySelectorAll('.notification-badge'));
    const desktopButton = document.getElementById('enable-desktop-notifications');
    const seenKey = 'seenNotifications';

    const closeNotifications = () => {
        if (!panel) {
            return;
        }
        hideLayer(panel);
        toggles.forEach((toggle) => toggle.setAttribute('aria-expanded', 'false'));
    };
    const openNotifications = () => {
        if (!panel) {
            return;
        }
        showLayer(panel);
        toggles.forEach((toggle) => toggle.setAttribute('aria-expanded', 'true'));
    };

    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') {
            return;
        }
        closeNotifications();
        closeMenu();
    });

    if (!panel) {
        return;
    }

    toggles.forEach((toggle) =>
        toggle.addEventListener('click', (event) => {
            event.stopPropagation();
            if (isLayerOpen(panel)) {
                closeNotifications();
            } else {
                openNotifications();
            }
        })
    );
    panel.querySelector('.notification-close')?.addEventListener('click', closeNotifications);
    document.addEventListener('click', (event) => {
        if (isLayerOpen(panel) && !panel.contains(event.target) && !toggles.some((toggle) => toggle.contains(event.target))) {
            closeNotifications();
        }
    });

    const loadSeen = () => {
        try {
            const parsed = JSON.parse(localStorage.getItem(seenKey) || '[]');
            return new Set(Array.isArray(parsed) ? parsed : []);
        } catch (error) {
            return new Set();
        }
    };
    const seen = loadSeen();
    const persistSeen = () => {
        try {
            localStorage.setItem(seenKey, JSON.stringify(Array.from(seen).slice(-200)));
        } catch (error) {
            /* storage unavailable */
        }
    };

    let lastUnread = null;
    const readAllButton = document.getElementById('notifications-read-all');
    const updateBadges = (count) => {
        badges.forEach((badge) => {
            badge.textContent = count > 9 ? '9+' : String(count);
            badge.hidden = count === 0;
        });
        if (readAllButton) {
            readAllButton.hidden = count === 0;
        }
        if (lastUnread !== null && count > lastUnread) {
            toggles.forEach((toggle) => {
                toggle.classList.remove('is-ringing');
                void toggle.offsetWidth; // restart the animation
                toggle.classList.add('is-ringing');
            });
        }
        lastUnread = count;
    };

    const formatWhen = (value) => {
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) {
            return '';
        }
        const minutes = Math.round((Date.now() - date.getTime()) / 60000);
        if (minutes < 1) return 'Just now';
        if (minutes < 60) return `${minutes} min ago`;
        const hours = Math.round(minutes / 60);
        if (hours < 24) return `${hours} h ago`;
        return date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
    };

    const markRead = async (id) => {
        const response = await fetch('/notifications/read', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '',
            },
            body: JSON.stringify({ notification_id: id }),
        });
        if (response.ok) {
            seen.add(id);
            persistSeen();
        }
    };

    const render = (items) => {
        list.innerHTML = '';
        if (!items.length) {
            emptyState.hidden = false;
            updateBadges(0);
            return;
        }
        emptyState.hidden = true;
        updateBadges(items.filter((item) => !item.is_read).length);
        items.forEach((item) => {
            const row = document.createElement('li');
            row.className = `notification-item priority-${item.priority} ${item.is_read ? 'is-read' : 'is-unread'}`;

            const meta = document.createElement('div');
            meta.className = 'notification-meta';
            meta.textContent = formatWhen(item.created_at);
            const title = document.createElement('div');
            title.className = 'notification-title';
            title.textContent = item.title;
            const message = document.createElement('div');
            message.className = 'notification-message';
            message.textContent = item.message;
            row.append(meta, title, message);

            const actions = document.createElement('div');
            actions.className = 'notification-actions';
            if (item.action_url) {
                const link = document.createElement('a');
                link.href = item.action_url;
                link.className = 'button small secondary';
                link.textContent = 'Open';
                actions.appendChild(link);
            }
            if (!item.is_read) {
                const markButton = document.createElement('button');
                markButton.type = 'button';
                markButton.className = 'button small ghost';
                markButton.textContent = 'Mark as read';
                markButton.addEventListener('click', async (event) => {
                    event.stopPropagation();
                    await markRead(item.id);
                    item.is_read = true;
                    render(items);
                });
                actions.appendChild(markButton);
            }
            if (actions.children.length) {
                row.appendChild(actions);
            }
            list.appendChild(row);
        });
    };

    const maybeAlert = (items) => {
        if (!('Notification' in window) || Notification.permission !== 'granted') {
            return;
        }
        items.forEach((item) => {
            if (item.is_read || seen.has(item.id)) {
                return;
            }
            seen.add(item.id);
            new Notification(item.title, { body: item.message, tag: `notification-${item.id}` });
        });
        persistSeen();
    };

    const fetchNotifications = async () => {
        try {
            const response = await fetch('/notifications', { cache: 'no-store' });
            if (!response.ok) {
                return;
            }
            const data = await response.json();
            const items = data.notifications || [];
            render(items);
            maybeAlert(items);
        } catch (error) {
            /* offline or session expired; try again on the next tick */
        }
    };

    const updateDesktopButton = () => {
        if (!desktopButton) {
            return;
        }
        const label = desktopButton.querySelector('.label') || desktopButton;
        if (!('Notification' in window)) {
            desktopButton.hidden = true;
            return;
        }
        const status = Notification.permission;
        label.textContent =
            status === 'granted' ? 'Desktop alerts on' : status === 'denied' ? 'Desktop alerts blocked' : 'Enable desktop alerts';
        desktopButton.disabled = status !== 'default';
    };

    desktopButton?.addEventListener('click', async () => {
        if ('Notification' in window) {
            await Notification.requestPermission();
            updateDesktopButton();
        }
    });

    readAllButton?.addEventListener('click', async (event) => {
        event.stopPropagation();
        readAllButton.disabled = true;
        try {
            const response = await fetch('/notifications/read-all', {
                method: 'POST',
                headers: { 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '' },
            });
            if (response.ok) {
                await fetchNotifications();
            }
        } catch (error) {
            /* offline: leave them unread */
        }
        readAllButton.disabled = false;
    });

    updateDesktopButton();
    fetchNotifications();
    setInterval(fetchNotifications, 60000);
})();

if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
        navigator.serviceWorker.register('/service-worker.js').catch(() => {});
    });
}

/* ---- Speed: start loading a page the moment a finger touches its link ----
   A tap takes a fraction of a second from touch to release; the service
   worker uses that time to fetch the page, so it appears sooner. Only pages
   that just show information are fetched early (never sign-out, downloads or
   anything that changes data), and not when the phone asks to save data. */
(function () {
    if (!('serviceWorker' in navigator)) {
        return;
    }
    const PREFETCHABLE = [
        /^\/$/, /^\/customers$/, /^\/customers\/new$/, /^\/customers\/\d+$/, /^\/catalog\/\d+$/,
        /^\/orders$/, /^\/orders-mobile$/, /^\/drafts$/, /^\/dashboard-mobile$/, /^\/account$/,
        /^\/admin$/, /^\/admin\/items$/,
    ];
    const sentAt = new Map();
    const worker = () => navigator.serviceWorker.controller;
    const savingData = () => Boolean(navigator.connection && navigator.connection.saveData);

    const prefetch = (link) => {
        const controller = worker();
        if (!controller || savingData() || !link || !link.href) {
            return;
        }
        if ((link.target && link.target !== '_self') || link.hasAttribute('download') || 'noPrefetch' in link.dataset) {
            return;
        }
        let url;
        try {
            url = new URL(link.href, window.location.href);
        } catch (error) {
            return;
        }
        url.hash = '';
        const here = new URL(window.location.href);
        here.hash = '';
        if (url.origin !== window.location.origin || url.href === here.href) {
            return;
        }
        if (!PREFETCHABLE.some((rule) => rule.test(url.pathname))) {
            return;
        }
        const last = sentAt.get(url.href);
        if (last && Date.now() - last < 10000) {
            return;
        }
        sentAt.set(url.href, Date.now());
        controller.postMessage({ type: 'prefetch', url: url.href });
    };
    const linkFrom = (event) => (event.target && event.target.closest ? event.target.closest('a[href]') : null);

    document.addEventListener('touchstart', (event) => prefetch(linkFrom(event)), { passive: true, capture: true });
    document.addEventListener('mousedown', (event) => prefetch(linkFrom(event)), { passive: true, capture: true });
    let hoverTimer = null;
    document.addEventListener('mouseover', (event) => {
        const link = linkFrom(event);
        window.clearTimeout(hoverTimer);
        if (link) {
            hoverTimer = window.setTimeout(() => prefetch(link), 80);
        }
    }, { passive: true });

    // Pages hand the worker a list of pictures to keep ready (see catalog.js).
    window.warmPictures = (urls) => {
        const controller = worker();
        if (!controller || savingData() || !urls || !urls.length) {
            return;
        }
        controller.postMessage({ type: 'warm', urls: Array.from(urls), version: window.thumbVersion || '' });
    };
})();
