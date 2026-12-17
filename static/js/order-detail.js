/* Order details sheet shared by the Orders pages.
   Needs #order-detail-modal (with #order-detail-title, #order-detail-content
   and #close-order-detail) and buttons with .view-order[data-order-number]. */
(function () {
    const modal = document.getElementById('order-detail-modal');
    if (!modal) {
        return;
    }
    const titleEl = document.getElementById('order-detail-title');
    const contentEl = document.getElementById('order-detail-content');
    const closeBtn = document.getElementById('close-order-detail');
    let requestId = 0;

    const esc = (value) =>
        String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');

    const money = (value) =>
        (Number(value) || 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

    const icon = (name) =>
        `<svg class="icon" aria-hidden="true" focusable="false"><use href="#i-${name}"></use></svg>`;

    const openModal = () => {
        if (typeof modal.showModal === 'function') {
            if (!modal.open) {
                modal.showModal();
            }
        } else {
            modal.classList.add('is-open');
            modal.setAttribute('open', '');
        }
    };

    const closeModal = () => {
        if (typeof modal.close === 'function') {
            modal.close();
        } else {
            modal.classList.remove('is-open');
            modal.removeAttribute('open');
        }
    };

    const renderLoading = (orderNumber) => {
        titleEl.textContent = `Order ${orderNumber}`;
        contentEl.innerHTML = `<div class="order-detail-loading"><span class="spinner" aria-hidden="true"></span><span>Loading order…</span></div>`;
    };

    const renderError = (orderNumber) => {
        titleEl.textContent = `Order ${orderNumber}`;
        contentEl.innerHTML = `
            <div class="empty-state">
                <span class="empty-icon">${icon('alert')}</span>
                <strong>Could not load this order</strong>
                <span>Check your connection and try again.</span>
            </div>`;
    };

    const render = (data) => {
        const currency = esc(data.currency || 'SAR');
        const items = Array.isArray(data.items) ? data.items : [];
        const units = items.reduce((sum, item) => sum + (Number(item.qty) || 0), 0);
        const subtotal = items.reduce((sum, item) => sum + (Number(item.qty) || 0) * (Number(item.price) || 0), 0);
        const vatRate = Number(data.vat_rate) || 0;
        const vat = subtotal * vatRate;
        const status = String(data.order_status || 'submitted');

        titleEl.textContent = `Order ${data.order_number}`;
        const itemRows = items.length
            ? items.map((item) => {
                const qty = Number(item.qty) || 0;
                const price = Number(item.price) || 0;
                return `
                    <div class="order-detail-item">
                        <div class="order-detail-image">
                            ${item.image_url ? `<img src="${esc(window.thumbUrl ? window.thumbUrl(item.image_url, 480) : item.image_url)}" alt="" loading="lazy">` : `<div class="placeholder">${icon('image')}</div>`}
                        </div>
                        <div class="order-detail-body">
                            ${item.brand ? `<small class="order-detail-brand">${esc(item.brand)}</small>` : ''}
                            <strong>${esc(item.name || item.display_title || item.title || item.sku)}</strong>
                            ${item.details ? `<span class="order-detail-details">${esc(item.details)}</span>` : ''}
                            <span>SKU ${esc(item.sku)}</span>
                        </div>
                        <div class="order-detail-amount">
                            <span>${qty} × ${currency} ${money(price)}</span>
                            <strong>${currency} ${money(qty * price)}</strong>
                        </div>
                    </div>`;
            }).join('')
            : `<div class="empty-state"><span class="empty-icon">${icon('package')}</span><strong>No items in this order</strong></div>`;

        contentEl.innerHTML = `
            <div class="order-detail-meta">
                <div class="order-detail-buyer">
                    <strong>${esc(data.customer_name || 'Unknown buyer')}</strong>
                    <span class="status-pill ${esc(status)}">${esc(status)}</span>
                    ${data.export_status === 'export_failed' ? '<span class="badge red">Sheet export failed</span>' : ''}
                </div>
                <dl class="order-detail-facts">
                    <div><dt>Placed</dt><dd>${esc(data.created_label || '')}</dd></div>
                    <div><dt>Salesman</dt><dd>${esc(data.submitted_by || '')}</dd></div>
                    <div><dt>Items</dt><dd>${items.length} SKU${items.length === 1 ? '' : 's'} · ${units} unit${units === 1 ? '' : 's'}</dd></div>
                </dl>
                ${data.remarks ? `<p class="order-detail-remarks">${icon('message')}<span>${esc(data.remarks)}</span></p>` : ''}
            </div>
            <div class="order-detail-items">${itemRows}</div>
            ${items.length ? `
            <dl class="order-detail-totals">
                <div><dt>Subtotal</dt><dd>${currency} ${money(subtotal)}</dd></div>
                <div><dt>VAT (${(vatRate * 100).toFixed(1)}%)</dt><dd>${currency} ${money(vat)}</dd></div>
                <div class="total"><dt>Total</dt><dd>${currency} ${money(subtotal + vat)}</dd></div>
            </dl>` : ''}
            <div class="order-detail-actions">
                ${data.reorder_url && items.length ? `<button type="button" class="button" data-reorder>${icon('refresh')}<span>Order again</span></button>` : ''}
                ${data.pdf_url ? `<button type="button" class="button secondary" data-share-pdf>${icon('share')}<span>Share PDF</span></button>` : ''}
                ${data.download_url ? `<a class="button ghost" href="${esc(data.download_url)}" data-no-progress>${icon('download')}<span>CSV</span></a>` : ''}
            </div>
            ${data.customer_url ? `<a class="order-detail-buyer-link" href="${esc(data.customer_url)}">Open ${esc(data.customer_name || 'buyer')}${icon('chevron-right')}</a>` : ''}`;

        const pdfName = `${data.order_number}.pdf`;
        if (data.pdf_url && window.prefetchShareFile) {
            window.prefetchShareFile(data.pdf_url, pdfName);
        }
        contentEl.querySelector('[data-share-pdf]')?.addEventListener('click', () => {
            window.shareFile({
                url: data.pdf_url,
                filename: pdfName,
                title: `Order ${data.order_number}`,
                text: `Order ${data.order_number} - ${data.customer_name || ''} - ${data.currency || ''} ${money(subtotal + vat)}`,
            });
        });
        contentEl.querySelector('[data-reorder]')?.addEventListener('click', () => {
            const buyer = data.customer_name || 'this buyer';
            if (!window.confirm(`Start a cart for ${buyer} with the items from ${data.order_number}? A saved cart for this buyer is replaced.`)) {
                return;
            }
            const form = document.createElement('form');
            form.method = 'post';
            form.action = data.reorder_url;
            const token = document.createElement('input');
            token.type = 'hidden';
            token.name = 'csrf_token';
            token.value = document.querySelector('meta[name="csrf-token"]')?.content || '';
            form.appendChild(token);
            document.body.appendChild(form);
            form.submit();
        });
    };

    const showOrder = async (orderNumber) => {
        const current = ++requestId;
        renderLoading(orderNumber);
        openModal();
        try {
            const response = await fetch(`/orders/${encodeURIComponent(orderNumber)}/items`, {
                headers: { Accept: 'application/json' },
                cache: 'no-store',
            });
            if (current !== requestId) {
                return;
            }
            if (!response.ok) {
                renderError(orderNumber);
                return;
            }
            render(await response.json());
        } catch (error) {
            if (current === requestId) {
                renderError(orderNumber);
            }
        }
    };

    document.addEventListener('click', (event) => {
        const button = event.target.closest('.view-order[data-order-number]');
        if (button) {
            event.preventDefault();
            showOrder(button.dataset.orderNumber);
        }
    });

    closeBtn?.addEventListener('click', closeModal);
    modal.addEventListener('click', (event) => {
        if (event.target === modal) {
            closeModal();
        }
    });

    window.OrderDetail = { show: showOrder };
})();
