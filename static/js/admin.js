/* Admin page: section navigation, catalogue upload safety, picture and buyer
   filters, file pickers with previews, bulk product delete and the reset
   password dialog. Sections are addressed by the URL hash (#settings or
   #settings/brand), so links, the browser back button and the redirect after
   saving all land on the right section. */
(function () {
    'use strict';

    /* ---- Sections ---- */
    const tabs = Array.from(document.querySelectorAll('.admin-tab'));
    const panels = Array.from(document.querySelectorAll('.admin-tab-panel'));
    const defaultTab = 'overview';

    const showSection = (hash, { scroll = false } = {}) => {
        const [requested, sub] = String(hash || '').replace(/^#/, '').split('/');
        const tab = tabs.find((item) => item.dataset.tab === requested) || tabs.find((item) => item.dataset.tab === defaultTab) || tabs[0];
        if (!tab) {
            return;
        }
        const id = tab.dataset.tab;
        tabs.forEach((item) => {
            const active = item === tab;
            item.classList.toggle('active', active);
            if (active) {
                item.setAttribute('aria-current', 'page');
            } else {
                item.removeAttribute('aria-current');
            }
        });
        panels.forEach((panel) => {
            const active = panel.dataset.tab === id;
            panel.hidden = !active;
            panel.classList.toggle('active', active);
        });
        // Keep the active item visible in the sideways-scrolling strip (phones).
        const strip = tab.closest('.admin-nav');
        if (strip && strip.scrollWidth > strip.clientWidth + 1) {
            const stripRect = strip.getBoundingClientRect();
            const tabRect = tab.getBoundingClientRect();
            strip.scrollLeft += tabRect.left - stripRect.left - (stripRect.width - tabRect.width) / 2;
        }
        const target = sub ? document.getElementById(`set-${sub}`) : null;
        if (target) {
            window.requestAnimationFrame(() => target.scrollIntoView({ block: 'start', behavior: 'smooth' }));
            target.classList.remove('is-flash');
            void target.offsetWidth;
            target.classList.add('is-flash');
        } else if (scroll) {
            const top = document.querySelector('.admin-layout');
            if (top && top.getBoundingClientRect().top < 0) {
                top.scrollIntoView({ block: 'start' });
            }
        }
    };

    tabs.forEach((tab) => {
        tab.addEventListener('click', () => {
            window.history.replaceState(null, '', `#${tab.dataset.tab}`);
            showSection(tab.dataset.tab, { scroll: true });
        });
    });
    window.addEventListener('hashchange', () => showSection(window.location.hash, { scroll: true }));
    showSection(window.location.hash);

    /* ---- Catalogue upload: warn before "replace everything" ---- */
    const uploadForm = document.getElementById('catalogue-upload-form');
    const modeSelect = document.getElementById('upload-mode-select');
    const replaceWarning = document.getElementById('replace-mode-warning');
    const syncReplaceWarning = () => {
        if (replaceWarning && modeSelect) {
            replaceWarning.hidden = modeSelect.value !== 'replace';
        }
    };
    modeSelect?.addEventListener('change', syncReplaceWarning);
    syncReplaceWarning();
    uploadForm?.addEventListener('submit', (event) => {
        if (modeSelect?.value === 'replace') {
            const confirmed = window.confirm(
                'This will DELETE every product not in this file, including images and stock links. ' +
                    'This cannot be undone. Are you sure you want to replace the entire catalogue?'
            );
            if (!confirmed) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }
    });

    /* ---- File pickers: show the chosen name, preview pictures ---- */
    document.querySelectorAll('.file-drop input[type="file"]').forEach((input) => {
        const label = input.closest('.file-drop');
        const text = label?.querySelector('.file-drop-text');
        const original = text?.textContent || '';
        input.addEventListener('change', () => {
            const file = input.files && input.files[0];
            label?.classList.toggle('has-file', Boolean(file));
            if (text) {
                text.textContent = file ? file.name : original;
            }
            const previewId = input.dataset.preview;
            const preview = previewId ? document.getElementById(previewId) : null;
            if (preview && file && file.type.startsWith('image/')) {
                const img = document.createElement('img');
                img.alt = 'New logo';
                img.src = URL.createObjectURL(file);
                preview.replaceChildren(img);
            }
        });
    });

    /* ---- Pictures: level switch and name filter ---- */
    const levelButtons = Array.from(document.querySelectorAll('.picture-levels button'));
    const pictureGrids = Array.from(document.querySelectorAll('.picture-grid'));
    const pictureSearch = document.getElementById('picture-search');
    const pictureNoMatch = document.getElementById('picture-no-match');
    const filterPictures = () => {
        const query = (pictureSearch?.value || '').trim().toLowerCase();
        const grid = pictureGrids.find((item) => !item.hidden);
        if (!grid) {
            return;
        }
        let shown = 0;
        grid.querySelectorAll('.picture-tile').forEach((tile) => {
            const match = !query || (tile.dataset.name || '').includes(query);
            tile.hidden = !match;
            shown += match ? 1 : 0;
        });
        if (pictureNoMatch) {
            pictureNoMatch.hidden = !query || shown > 0;
        }
    };
    levelButtons.forEach((button) => {
        button.addEventListener('click', () => {
            levelButtons.forEach((item) => item.classList.toggle('active', item === button));
            pictureGrids.forEach((grid) => {
                grid.hidden = grid.dataset.level !== button.dataset.level;
            });
            filterPictures();
        });
    });
    pictureSearch?.addEventListener('input', filterPictures);

    /* ---- Buyers: filter the list ---- */
    const buyerSearch = document.getElementById('buyer-search');
    const buyerRows = Array.from(document.querySelectorAll('.buyer-admin-list > li[data-search]'));
    const buyerCount = document.getElementById('buyer-count');
    const buyerNoMatch = document.getElementById('buyer-no-match');
    buyerSearch?.addEventListener('input', () => {
        const query = buyerSearch.value.trim().toLowerCase();
        let shown = 0;
        buyerRows.forEach((row) => {
            const match = !query || row.dataset.search.includes(query);
            row.hidden = !match;
            shown += match ? 1 : 0;
        });
        if (buyerCount) {
            buyerCount.textContent = query
                ? `${shown} of ${buyerRows.length} buyers`
                : `${buyerRows.length} buyer${buyerRows.length === 1 ? '' : 's'}`;
        }
        if (buyerNoMatch) {
            buyerNoMatch.hidden = shown > 0 || !query;
        }
    });

    /* ---- Settings: live order number preview ---- */
    const prefixInput = document.getElementById('order-prefix-input');
    const prefixPreview = document.getElementById('order-prefix-preview');
    if (prefixInput && prefixPreview) {
        const rest = prefixPreview.textContent.replace(/^[^-]*/, '');
        prefixInput.addEventListener('input', () => {
            const cleaned = prefixInput.value.toUpperCase().replace(/[^A-Z0-9-]/g, '').slice(0, 8).replace(/^-+|-+$/g, '');
            prefixPreview.textContent = `${cleaned || 'ORD'}${rest}`;
        });
    }

    /* ---- Products: bulk delete ---- */
    const productCheckboxes = Array.from(document.querySelectorAll('.admin-row-select'));
    const bulkDeleteButton = document.getElementById('bulk-delete-btn');
    const bulkCount = document.getElementById('bulk-select-count');
    const selectAll = document.getElementById('select-all-products');
    const bulkForm = document.getElementById('bulk-delete-products-form');
    const syncBulk = () => {
        const checked = productCheckboxes.filter((box) => box.checked).length;
        if (bulkCount) {
            bulkCount.textContent = `${checked} selected`;
        }
        if (bulkDeleteButton) {
            bulkDeleteButton.disabled = checked === 0;
        }
        if (bulkForm) {
            bulkForm.dataset.confirm =
                `Delete ${checked} selected product${checked === 1 ? '' : 's'}? ` +
                'This permanently removes them from the catalogue and cannot be undone.';
        }
        if (selectAll) {
            selectAll.checked = checked > 0 && checked === productCheckboxes.length;
            selectAll.indeterminate = checked > 0 && checked < productCheckboxes.length;
        }
    };
    productCheckboxes.forEach((box) => box.addEventListener('change', syncBulk));
    selectAll?.addEventListener('change', () => {
        productCheckboxes.forEach((box) => {
            box.checked = selectAll.checked;
        });
        syncBulk();
    });
    syncBulk();

    /* ---- Users: reset password dialog ---- */
    const resetModal = document.getElementById('reset-password-modal');
    const resetUserId = document.getElementById('reset-user-id');
    const resetUserLabel = document.getElementById('reset-user-label');
    const openDialog = (dialog) => {
        if (!dialog) {
            return;
        }
        if (typeof dialog.showModal === 'function') {
            dialog.showModal();
        } else {
            dialog.classList.add('is-open');
            dialog.setAttribute('open', '');
        }
    };
    const closeDialog = (dialog) => {
        if (!dialog) {
            return;
        }
        if (typeof dialog.close === 'function') {
            dialog.close();
        } else {
            dialog.classList.remove('is-open');
            dialog.removeAttribute('open');
        }
    };
    document.querySelectorAll('.reset-password-btn').forEach((button) => {
        button.addEventListener('click', () => {
            if (resetUserId) {
                resetUserId.value = button.dataset.userId;
            }
            if (resetUserLabel) {
                resetUserLabel.textContent = `User: ${button.dataset.userName}`;
            }
            openDialog(resetModal);
        });
    });
    document.getElementById('close-reset-modal')?.addEventListener('click', () => closeDialog(resetModal));
    resetModal?.addEventListener('click', (event) => {
        if (event.target === resetModal) {
            closeDialog(resetModal);
        }
    });
})();
