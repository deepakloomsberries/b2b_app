/* Catalog / order-taking screen: product grid, filters, search, product
   details sheet and the sticky cart bar. */
const _settings = window.appSettings || {};
const SHOW_STOCK = _settings.show_stock !== false;
const SHOW_SKU = _settings.show_sku !== false;
const SHOW_MFR = _settings.show_mfr !== false;
const SHOW_CASH = _settings.show_cash_price !== false;
const SHOW_ORDERED = _settings.show_ordered_before !== false;
const LOW_STOCK_THRESHOLD = typeof _settings.low_stock_threshold === 'number'
    ? _settings.low_stock_threshold
    : 5;
const CURRENCY = typeof _settings.currency_symbol === 'string'
    ? _settings.currency_symbol
    : 'SAR';
const PAGE_SIZE = 24;
/* Pictures: small copies on cards and lists, a larger one in product details. */
const thumb = (src) => (typeof window.thumbUrl === 'function' ? window.thumbUrl(src, 480) : src);
const largePicture = (src) => (typeof window.thumbUrl === 'function' ? window.thumbUrl(src, 1200) : src);
const RENDER_BATCH_SIZE = 24;

const productList = document.getElementById('product-list');
let productCards = [];
const productData = Array.isArray(window.catalogProducts) ? window.catalogProducts : [];
const productIndex = new Map(productData.map((product) => [String(product.sku), product]));
const cardIndex = new Map();
const cardSetters = new Map();

const categoryButtons = Array.from(document.querySelectorAll('.category-chip'));
/* "Ordered before": a shortcut (a button above the categories, or the
   "Order these" link on the buyer page) that lists only what this buyer
   bought earlier. Picking any category leaves it. */
const ORDERED = '__ordered__';
const orderedCounts = window.catalogOrdered && typeof window.catalogOrdered === 'object' ? window.catalogOrdered : {};
const orderedButton = document.getElementById('ordered-before-chip');
const subcategoryButtons = Array.from(document.querySelectorAll('.subcategory-chip'));
const subsubcategoryButtons = Array.from(document.querySelectorAll('.subsubcategory-chip'));
const subcategoryRow = document.getElementById('subcategory-row');
const subsubcategoryRow = document.getElementById('subsubcategory-row');
const inStockToggle = document.getElementById('in-stock-toggle');
const sortSelect = document.getElementById('sort-select');
const resultCountEl = document.getElementById('result-count');
const viewButtons = Array.from(document.querySelectorAll('.view-toggle [data-view]'));
const focusToggle = document.getElementById('toggle-focus');

const totalSkusEl = document.getElementById('total-skus');
const totalQtyEl = document.getElementById('total-qty');
const totalSkusLabel = document.getElementById('total-skus-label');
const totalQtyLabel = document.getElementById('total-qty-label');
const totalAmountEl = document.getElementById('total-amount');
const placeOrderBtn = document.getElementById('place-order-btn');
const saveDraftBtn = document.getElementById('save-draft-btn');
const clearDraftBtn = document.getElementById('clear-draft-btn');
const itemsJsonInput = document.getElementById('items-json');
const customerIdInput = document.querySelector('input[name="customer_id"]');
const orderForm = document.getElementById('order-form');
const cartFooter = document.getElementById('cart-footer');
const cartCount = document.getElementById('cart-count');
const cartButtons = Array.from(document.querySelectorAll('.cart-button'));

const clearDraftModal = document.getElementById('clear-draft-modal');
const confirmClearDraftBtn = document.getElementById('confirm-clear-draft');
const cancelClearDraftBtn = document.getElementById('cancel-clear-draft');

const openSearchBtn = document.getElementById('open-search');
const searchDialog = document.getElementById('search-dialog');
const closeSearchBtn = document.getElementById('close-search');
const searchModalInput = document.getElementById('search-modal-input');
const clearSearchModalBtn = document.getElementById('clear-search-modal');
const searchResults = document.getElementById('search-results');

const categoryHierarchyDialog = document.getElementById('category-hierarchy-dialog');
const openCategoryHierarchyBtn = document.getElementById('open-category-hierarchy');
const closeCategoryHierarchyBtn = document.getElementById('close-category-hierarchy');
const categoryHierarchyTitle = document.getElementById('category-hierarchy-title');
const categoryHierarchyBody = document.getElementById('category-hierarchy-body');

const pdpDialog = document.getElementById('pdp-dialog');
const closePdpBtn = document.getElementById('close-pdp');
const pdpImages = document.getElementById('pdp-images');
const pdpBrand = document.getElementById('pdp-brand');
const pdpTitle = document.getElementById('pdp-title');
const pdpDetails = document.getElementById('pdp-details');
const pdpPrice = document.getElementById('pdp-price');
const pdpCash = document.getElementById('pdp-cash');
const pdpSku = document.getElementById('pdp-sku');
const pdpMfrRow = document.getElementById('pdp-mfr-row');
const pdpMfr = document.getElementById('pdp-mfr');
const pdpStockRow = document.getElementById('pdp-stock-row');
const pdpStock = document.getElementById('pdp-stock');
const pdpStockStatus = document.getElementById('pdp-stock-status');
const pdpAddBtn = document.getElementById('pdp-add');
const pdpInCart = document.getElementById('pdp-in-cart');
const pdpQty = document.getElementById('pdp-qty');
const pdpQtyInput = document.getElementById('pdp-qty-input');
const pdpDoneBtn = document.getElementById('pdp-done');
const pdpCartCount = document.getElementById('pdp-cart-count');

let activeCategory = categoryButtons[0]?.dataset.category || '';
let activeSubcategory =
    subcategoryButtons.find((button) => button.dataset.category === activeCategory)?.dataset.subcategory || '';
let activeSubSubcategory =
    subsubcategoryButtons.find((button) => button.dataset.subcategory === activeSubcategory)?.dataset.subsubcategory || '';
let expandedHierarchyCategories = new Set();

const cart = {};
const cartStoragePrefix = 'sales_cart_';
let visibleCount = PAGE_SIZE;
let renderComplete = false;
let activePdpCard = null;
const pdpState = { images: [], activeIndex: 0 };
let fullscreenOverlay = null;
let fullscreenImage = null;
let emptyResultsEl = null;

/* ---- Small helpers ---- */
const escapeHtml = (value) =>
    String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');

const formatMoney = (value) =>
    (Number(value) || 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const iconSvg = (name, cls = '') =>
    `<svg class="icon${cls ? ` ${cls}` : ''}" aria-hidden="true" focusable="false"><use href="#i-${name}"></use></svg>`;

const notify = (message, category = 'info') => {
    if (typeof window.appToast === 'function') {
        window.appToast(message, category);
    } else {
        window.alert(message);
    }
};

const storageGet = (key) => {
    try {
        return window.localStorage.getItem(key);
    } catch (error) {
        return null;
    }
};

const storageSet = (key, value) => {
    try {
        window.localStorage.setItem(key, value);
    } catch (error) {
        /* storage unavailable (private mode, quota) */
    }
};

const storageRemove = (key) => {
    try {
        window.localStorage.removeItem(key);
    } catch (error) {
        /* storage unavailable */
    }
};

/* Product titles look like "SKU BRAND | Name | detail | detail". Split them
   into a brand eyebrow, a readable name and a details line. */
const parseTitle = (title, sku) => {
    let text = String(title || '').trim();
    const skuText = String(sku || '').trim();
    if (skuText && text.toLowerCase().startsWith(skuText.toLowerCase())) {
        const rest = text.slice(skuText.length);
        if (!rest || /^[\s\-–:|]/.test(rest)) {
            text = rest.replace(/^[\s\-–:|]+/, '');
        }
    }
    const parts = text.split('|').map((part) => part.trim()).filter(Boolean);
    if (!parts.length) {
        return { brand: '', name: text || skuText, details: '' };
    }
    const looksLikeBrand = (value) =>
        value.length <= 24 && /[A-Z]/.test(value) && value === value.toUpperCase();
    if (parts.length >= 2 && looksLikeBrand(parts[0])) {
        return { brand: parts[0], name: parts[1], details: parts.slice(2).join(' · ') };
    }
    return { brand: '', name: parts[0], details: parts.slice(1).join(' · ') };
};

const stockState = (qty) => (qty <= 0 ? 'out-stock' : qty <= LOW_STOCK_THRESHOLD ? 'low-stock' : 'in-stock');

const stockText = (qty) => {
    if (qty <= 0) {
        return 'Out of stock';
    }
    return qty <= LOW_STOCK_THRESHOLD ? `Only ${qty} left` : `${qty} in stock`;
};

const stockLineHtml = (qty, reserved = 0) =>
    `<span class="stock-dot"></span><span>${escapeHtml(stockText(qty))}</span>${
        reserved > 0 && qty > 0 ? `<span class="stock-reserved">· ${reserved} reserved</span>` : ''
    }`;

/* ---- Cart persistence ---- */
const getCartStorageKey = () => {
    const customerId = customerIdInput?.value;
    return customerId ? `${cartStoragePrefix}${customerId}` : null;
};

const persistCart = () => {
    const key = getCartStorageKey();
    if (!key) {
        return;
    }
    const payload = Object.entries(cart)
        .filter(([, qty]) => Number.isFinite(qty) && qty > 0)
        .map(([sku, qty]) => ({ sku, qty }));
    storageSet(key, JSON.stringify(payload));
};

/* ---- Dialog helpers ---- */
const updateBodyScrollLock = () => {
    const openModal = document.querySelector('.modal[open], .modal.is-open');
    const isFullscreenOpen = fullscreenOverlay && !fullscreenOverlay.hidden;
    document.body.classList.toggle('no-scroll', Boolean(openModal || isFullscreenOpen));
};

const openDialog = (dialog) => {
    if (!dialog) {
        return;
    }
    if (typeof dialog.showModal === 'function') {
        if (!dialog.open) {
            dialog.showModal();
        }
    } else {
        dialog.classList.add('is-open');
        dialog.setAttribute('open', '');
    }
    updateBodyScrollLock();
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
    updateBodyScrollLock();
};

/* ---- Category filters ---- */
const syncFilterRows = () => {
    if (subcategoryRow) {
        subcategoryRow.hidden = !subcategoryButtons.some((button) => !button.hidden);
    }
    if (subsubcategoryRow) {
        subsubcategoryRow.hidden = !subsubcategoryButtons.some((button) => !button.hidden);
    }
};

/* Keep the chosen card visible inside its sideways-scrolling rail. */
const revealInRail = (button) => {
    const rail = button?.parentElement;
    if (!rail || rail.scrollWidth <= rail.clientWidth + 1) {
        return;
    }
    const railRect = rail.getBoundingClientRect();
    const rect = button.getBoundingClientRect();
    let delta = 0;
    if (rect.left < railRect.left + 8) {
        delta = rect.left - railRect.left - 16;
    } else if (rect.right > railRect.right - 8) {
        delta = rect.right - railRect.right + 16;
    }
    if (delta) {
        rail.scrollBy({ left: delta, behavior: 'smooth' });
    }
};

const setActiveCategory = (category) => {
    const changed = category !== activeCategory;
    activeCategory = category;
    categoryButtons.forEach((button) => {
        const isActive = button.dataset.category === activeCategory;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', String(isActive));
        if (isActive) {
            revealInRail(button);
        }
    });
    if (orderedButton) {
        const showingOrdered = activeCategory === ORDERED;
        orderedButton.classList.toggle('active', showingOrdered);
        orderedButton.setAttribute('aria-pressed', String(showingOrdered));
    }
    updateSubcategoryOptions();
    const subRail = document.getElementById('subcategory-scroll');
    if (changed && subRail) {
        subRail.scrollLeft = 0;
    }
    applyFilters();
};

const setActiveSubcategory = (subcategory) => {
    const changed = subcategory !== activeSubcategory;
    activeSubcategory = subcategory;
    subcategoryButtons.forEach((button) => {
        const isActive =
            button.dataset.subcategory === activeSubcategory && button.dataset.category === activeCategory;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', String(isActive));
        if (isActive) {
            revealInRail(button);
        }
    });
    updateSubSubcategoryOptions();
    const typeRail = document.getElementById('subsubcategory-scroll');
    if (changed && typeRail) {
        typeRail.scrollLeft = 0;
    }
    applyFilters();
};

const setActiveSubSubcategory = (subsubcategory, { silent = false } = {}) => {
    activeSubSubcategory = subsubcategory;
    subsubcategoryButtons.forEach((button) => {
        const isActive =
            button.dataset.subsubcategory === activeSubSubcategory &&
            button.dataset.subcategory === activeSubcategory;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', String(isActive));
        if (isActive && !silent) {
            revealInRail(button);
        }
    });
    if (!silent) {
        applyFilters();
    }
};

const updateSubcategoryOptions = () => {
    subcategoryButtons.forEach((button) => {
        button.hidden = button.dataset.category !== activeCategory;
    });

    const firstVisible = subcategoryButtons.find((button) => !button.hidden);
    if (!firstVisible) {
        activeSubcategory = '';
    } else if (
        !subcategoryButtons.some(
            (button) => button.dataset.subcategory === activeSubcategory && !button.hidden
        )
    ) {
        activeSubcategory = firstVisible.dataset.subcategory;
    }

    subcategoryButtons.forEach((button) => {
        const isActive = button.dataset.subcategory === activeSubcategory && !button.hidden;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', String(isActive));
    });

    // Always refresh the third level too, otherwise a stale type from the
    // previous category keeps filtering (and can hide every product).
    updateSubSubcategoryOptions();
};

const updateSubSubcategoryOptions = () => {
    subsubcategoryButtons.forEach((button) => {
        button.hidden = !activeSubcategory || button.dataset.subcategory !== activeSubcategory;
    });

    const firstVisible = subsubcategoryButtons.find((button) => !button.hidden);
    if (!firstVisible) {
        activeSubSubcategory = '';
    } else if (
        !subsubcategoryButtons.some(
            (button) => button.dataset.subsubcategory === activeSubSubcategory && !button.hidden
        )
    ) {
        activeSubSubcategory = firstVisible.dataset.subsubcategory;
    }

    setActiveSubSubcategory(activeSubSubcategory, { silent: true });
    syncFilterRows();
};

const getUniqueValues = (buttons, key, filterFn) =>
    Array.from(new Set(buttons.filter(filterFn).map((button) => button.dataset[key]).filter(Boolean)));

const buildHierarchyData = () =>
    categoryButtons
        .map((button) => button.dataset.category)
        .filter(Boolean)
        .map((category) => {
            const subcategories = getUniqueValues(
                subcategoryButtons,
                'subcategory',
                (button) => button.dataset.category === category
            );
            return {
                category,
                subcategories: subcategories.map((subcategory) => ({
                    name: subcategory,
                    subsubcategories: getUniqueValues(
                        subsubcategoryButtons,
                        'subsubcategory',
                        (button) => button.dataset.subcategory === subcategory
                    ),
                })),
            };
        });

const renderCategoryHierarchy = () => {
    if (!categoryHierarchyBody) {
        return;
    }
    categoryHierarchyBody.innerHTML = '';
    categoryHierarchyTitle.textContent = 'Categories';

    buildHierarchyData().forEach(({ category, subcategories }) => {
        const group = document.createElement('div');
        group.className = 'category-hierarchy-group';
        const row = document.createElement('div');
        row.className = 'category-hierarchy-row';

        const labelButton = document.createElement('button');
        labelButton.type = 'button';
        labelButton.className = 'category-hierarchy-label';
        labelButton.textContent = category;
        labelButton.classList.toggle('active', category === activeCategory);
        labelButton.addEventListener('click', () => {
            setActiveCategory(category);
            if (subcategories.length) {
                expandedHierarchyCategories.add(category);
                renderCategoryHierarchy();
                return;
            }
            closeDialog(categoryHierarchyDialog);
        });
        row.appendChild(labelButton);

        const isExpanded = expandedHierarchyCategories.has(category);
        if (subcategories.length) {
            const toggleButton = document.createElement('button');
            toggleButton.type = 'button';
            toggleButton.className = 'icon-button small category-hierarchy-toggle';
            toggleButton.innerHTML = iconSvg('chevron-down');
            toggleButton.setAttribute('aria-expanded', String(isExpanded));
            toggleButton.setAttribute('aria-label', `${isExpanded ? 'Collapse' : 'Expand'} ${category}`);
            toggleButton.addEventListener('click', () => {
                if (expandedHierarchyCategories.has(category)) {
                    expandedHierarchyCategories.delete(category);
                } else {
                    expandedHierarchyCategories.add(category);
                }
                renderCategoryHierarchy();
            });
            row.appendChild(toggleButton);
        }
        group.appendChild(row);

        if (subcategories.length && isExpanded) {
            const childList = document.createElement('div');
            childList.className = 'category-hierarchy-children';
            subcategories.forEach(({ name, subsubcategories }) => {
                const subButton = document.createElement('button');
                subButton.type = 'button';
                subButton.className = 'category-hierarchy-subitem';
                subButton.textContent = name;
                subButton.classList.toggle('active', name === activeSubcategory && category === activeCategory);
                subButton.addEventListener('click', () => {
                    setActiveCategory(category);
                    setActiveSubcategory(name);
                    if (!subsubcategories.length) {
                        closeDialog(categoryHierarchyDialog);
                    } else {
                        renderCategoryHierarchy();
                    }
                });
                childList.appendChild(subButton);

                if (subsubcategories.length) {
                    const subChildList = document.createElement('div');
                    subChildList.className = 'category-hierarchy-subchildren';
                    subsubcategories.forEach((subsub) => {
                        const subSubButton = document.createElement('button');
                        subSubButton.type = 'button';
                        subSubButton.className = 'category-hierarchy-subitem subsub';
                        subSubButton.textContent = subsub;
                        subSubButton.classList.toggle(
                            'active',
                            subsub === activeSubSubcategory &&
                                name === activeSubcategory &&
                                category === activeCategory
                        );
                        subSubButton.addEventListener('click', () => {
                            setActiveCategory(category);
                            setActiveSubcategory(name);
                            setActiveSubSubcategory(subsub);
                            closeDialog(categoryHierarchyDialog);
                        });
                        subChildList.appendChild(subSubButton);
                    });
                    childList.appendChild(subChildList);
                }
            });
            group.appendChild(childList);
        }
        categoryHierarchyBody.appendChild(group);
    });
};

/* ---- Product cards ---- */
const getImages = (product) =>
    [product.image_url_1, product.image_url_2, product.image_url_3, product.image_url_4, product.image_url]
        .filter(Boolean)
        .filter((value, index, list) => list.indexOf(value) === index);

const createProductCard = (product) => {
    const images = getImages(product);
    const stockQty = parseInt(product.available_qty || 0, 10) || 0;
    const reservedQty = parseInt(product.reserved_qty || 0, 10) || 0;
    const state = stockState(stockQty);
    const priceBase = product.price ?? product.price_credit ?? 0;
    const priceCash = product.price_cash ?? priceBase;
    const showCashPrice =
        SHOW_CASH &&
        priceCash !== null &&
        priceCash !== undefined &&
        Math.abs(parseFloat(priceCash) - parseFloat(priceBase || 0)) >= 0.005;
    const fullTitle = String(product.title || '');
    const { brand, name, details } = parseTitle(fullTitle, product.sku);
    const mfr = String(product.mfr_no || '').trim();
    const isOut = stockQty <= 0;

    const card = document.createElement('div');
    card.className = `product-card ${state}`;
    card.dataset.sku = product.sku || '';
    card.dataset.title = fullTitle.toLowerCase();
    card.dataset.fullTitle = fullTitle;
    card.dataset.search = `${fullTitle} ${product.sku || ''} ${mfr}`.toLowerCase();
    card.dataset.mfr = mfr;
    card.dataset.category = product.category || '';
    card.dataset.subcategory = product.subcategory || '';
    card.dataset.subsubcategory = product.sub_subcategory || '';
    card.dataset.image = images[0] || '';
    card.dataset.images = JSON.stringify(images);
    card.dataset.price = priceBase;
    card.dataset.priceBase = priceBase;
    card.dataset.priceCash = priceCash;
    card.dataset.stock = stockQty;
    card.dataset.reserved = reservedQty;
    card.dataset.sequence = product.sort_order || '';
    const timesOrdered = Number(orderedCounts[product.sku]) || 0;
    card.dataset.ordered = timesOrdered ? '1' : '';

    card.innerHTML = `
        <div class="product-image">
            ${
                images.length
                    ? `<img src="${escapeHtml(thumb(images[0]))}" alt="" loading="lazy" decoding="async" width="240" height="240">`
                    : `<div class="placeholder">${iconSvg('image')}</div>`
            }
            <span class="in-cart-badge" aria-hidden="true">${iconSvg('cart')}<span class="in-cart-qty">0</span></span>
        </div>
        <div class="product-info">
            <div class="product-text">
                ${brand ? `<div class="product-brand">${escapeHtml(brand)}</div>` : ''}
                <div class="product-title" title="${escapeHtml(fullTitle)}">${escapeHtml(name)}</div>
                ${details ? `<div class="product-details">${escapeHtml(details)}</div>` : ''}
                ${SHOW_ORDERED && timesOrdered ? `<div class="product-bought">${iconSvg('history')}<span>Ordered ${timesOrdered === 1 ? 'once' : `${timesOrdered} times`}</span></div>` : ''}
                ${SHOW_SKU || (SHOW_MFR && mfr) ? `<div class="product-codes">
                    ${SHOW_SKU ? `<span class="product-sku">SKU ${escapeHtml(product.sku || '')}</span>` : ''}
                    ${SHOW_MFR && mfr ? `<span class="product-mfr">MFR ${escapeHtml(mfr)}</span>` : ''}
                </div>` : ''}
            </div>
            <div class="product-buy">
                <div class="product-price-row">
                    <span class="product-price-main">${CURRENCY} ${formatMoney(priceBase)}</span>
                    ${showCashPrice ? `<span class="product-price-alt">Cash ${CURRENCY} ${formatMoney(priceCash)}</span>` : ''}
                </div>
                ${SHOW_STOCK ? `<div class="product-stock-line ${state}">${stockLineHtml(stockQty, reservedQty)}</div>` : ''}
                <div class="product-actions">
                    <button type="button" class="button add-to-cart" ${isOut ? 'disabled' : ''}>
                        ${isOut ? '' : iconSvg('plus')}<span>${isOut ? 'Out of stock' : 'Add'}</span>
                    </button>
                    <div class="qty-control">
                        <button type="button" class="qty-btn" data-action="minus" aria-label="Decrease quantity" ${isOut ? 'disabled' : ''}>${iconSvg('minus')}</button>
                        <input type="number" min="0" max="${stockQty}" value="0" class="qty-input" inputmode="numeric" aria-label="Quantity" ${isOut ? 'disabled' : ''}>
                        <button type="button" class="qty-btn" data-action="plus" aria-label="Increase quantity" ${isOut ? 'disabled' : ''}>${iconSvg('plus')}</button>
                    </div>
                </div>
            </div>
        </div>
    `;
    return card;
};

const priceForSku = (sku) => {
    const card = cardIndex.get(sku);
    if (card) {
        return parseFloat(card.dataset.price || '0') || 0;
    }
    const product = productIndex.get(sku);
    return parseFloat(product?.price_credit ?? product?.price ?? 0) || 0;
};

/* Restart a one-shot CSS animation on the element (cart count going up). */
const bump = (element) => {
    if (!element || element.hidden) {
        return;
    }
    element.classList.remove('is-bumping');
    void element.offsetWidth;
    element.classList.add('is-bumping');
};
let lastTotalQty = null;

const updateTotals = () => {
    const skus = Object.keys(cart).filter((sku) => cart[sku] > 0);
    const totalQty = skus.reduce((sum, sku) => sum + cart[sku], 0);
    const totalAmount = skus.reduce((sum, sku) => sum + priceForSku(sku) * cart[sku], 0);
    totalSkusEl.textContent = skus.length;
    totalQtyEl.textContent = totalQty;
    if (totalSkusLabel) {
        totalSkusLabel.textContent = skus.length === 1 ? 'SKU' : 'SKUs';
    }
    if (totalQtyLabel) {
        totalQtyLabel.textContent = totalQty === 1 ? 'unit' : 'units';
    }
    totalAmountEl.textContent = formatMoney(totalAmount);
    [cartCount, pdpCartCount].forEach((badge) => {
        if (badge) {
            badge.textContent = totalQty > 99 ? '99+' : String(totalQty);
            badge.hidden = totalQty === 0;
            if (lastTotalQty !== null && totalQty > lastTotalQty) {
                bump(badge);
            }
        }
    });
    lastTotalQty = totalQty;
    placeOrderBtn.disabled = totalQty === 0;
    cartFooter?.classList.toggle('is-empty', totalQty === 0);
    document.body.classList.toggle('has-cart', totalQty > 0);
    itemsJsonInput.value = JSON.stringify(skus.map((sku) => ({ sku, qty: cart[sku] })));
    persistCart();
    syncPdp();
};

const registerProductCard = (card) => {
    const sku = card.dataset.sku;
    const input = card.querySelector('.qty-input');
    const buttons = card.querySelectorAll('.qty-btn');
    const addToCartBtn = card.querySelector('.add-to-cart');
    const badgeQty = card.querySelector('.in-cart-qty');
    const availableQty = parseInt(card.dataset.stock || '0', 10);
    cardIndex.set(sku, card);

    if (!(sku in cart)) {
        cart[sku] = 0;
    }

    const updateAvailability = (qty) => {
        const disablePlus = qty >= availableQty;
        buttons.forEach((btn) => {
            if (btn.dataset.action === 'plus') {
                btn.disabled = disablePlus || availableQty <= 0;
            }
        });
        if (addToCartBtn) {
            addToCartBtn.disabled = disablePlus || availableQty <= 0;
        }
    };

    const setValue = (value, options = {}) => {
        const qty = Math.max(0, Math.min(Number.isFinite(value) ? value : 0, availableQty));
        if (input) {
            input.value = qty;
        }
        cart[sku] = qty;
        updateAvailability(qty);
        card.classList.toggle('in-cart', qty > 0);
        if (badgeQty) {
            badgeQty.textContent = qty;
        }
        if (!options.silent) {
            updateTotals();
        }
    };
    cardSetters.set(sku, setValue);

    buttons.forEach((btn) => {
        btn.addEventListener('click', () => {
            if (btn.disabled) {
                return;
            }
            const current = parseInt(input?.value || '0', 10) || 0;
            setValue(btn.dataset.action === 'plus' ? current + 1 : current - 1);
        });
    });

    input?.addEventListener('change', () => {
        const value = parseInt(input.value || '0', 10);
        setValue(Number.isNaN(value) ? 0 : value);
    });

    input?.addEventListener('focus', () => input.select());

    addToCartBtn?.addEventListener('click', () => {
        const current = parseInt(input?.value || '0', 10) || 0;
        setValue(current + 1);
    });

    card.addEventListener('click', (event) => {
        if (event.target.closest('button, input, a, select, label')) {
            return;
        }
        openPdp(card);
    });

    setValue(cart[sku] || 0, { silent: true });
};

const addOne = (sku) => {
    const setter = cardSetters.get(sku);
    if (setter) {
        setter((cart[sku] || 0) + 1);
    }
};

const renderProducts = () => {
    if (!productList) {
        return;
    }
    if (!productData.length) {
        renderComplete = true;
        productList.innerHTML = `
            <div class="empty-state catalog-empty">
                <span class="empty-icon">${iconSvg('package')}</span>
                <strong>No products in the catalogue yet</strong>
                <span>Ask an admin to upload the catalogue.</span>
            </div>`;
        if (resultCountEl) {
            resultCountEl.textContent = '0 products';
        }
        return;
    }

    let renderIndex = 0;
    const appendBatch = () => {
        const fragment = document.createDocumentFragment();
        const newCards = [];
        for (
            let i = 0;
            i < RENDER_BATCH_SIZE && renderIndex < productData.length;
            i += 1, renderIndex += 1
        ) {
            const card = createProductCard(productData[renderIndex]);
            fragment.appendChild(card);
            newCards.push(card);
            productCards.push(card);
        }
        productList.appendChild(fragment);
        newCards.forEach(registerProductCard);

        if (renderIndex < productData.length) {
            applyFilters({ keepVisible: true });
            if ('requestIdleCallback' in window) {
                requestIdleCallback(appendBatch);
            } else {
                setTimeout(appendBatch, 0);
            }
        } else {
            renderComplete = true;
            sortProducts({ keepVisible: true });
            updateTotals();
        }
    };
    appendBatch();
};

const ensureEmptyResults = () => {
    if (!emptyResultsEl && productList) {
        emptyResultsEl = document.createElement('div');
        emptyResultsEl.className = 'empty-state catalog-empty';
        emptyResultsEl.hidden = true;
        productList.after(emptyResultsEl);
    }
    return emptyResultsEl;
};

const applyFilters = ({ keepVisible = false } = {}) => {
    const requireStock = inStockToggle.checked;
    const matchingCards = [];

    productCards.forEach((card) => {
        const stockQty = parseInt(card.dataset.stock || '0', 10);
        const inView =
            activeCategory === ORDERED
                ? card.dataset.ordered === '1'
                : (!activeCategory || card.dataset.category === activeCategory) &&
                  (!activeSubcategory || card.dataset.subcategory === activeSubcategory) &&
                  (!activeSubSubcategory || card.dataset.subsubcategory === activeSubSubcategory);
        const matches = inView && (!requireStock || stockQty > 0);
        card.style.display = matches ? '' : 'none';
        if (matches) {
            matchingCards.push(card);
        }
    });

    if (!keepVisible) {
        visibleCount = PAGE_SIZE;
    }
    setVisibleCards(matchingCards);

    if (resultCountEl) {
        const count = matchingCards.length;
        resultCountEl.textContent =
            `${count}${renderComplete ? '' : '+'} product${count === 1 ? '' : 's'}` +
            (activeCategory === ORDERED ? ' ordered before' : '');
    }

    const empty = ensureEmptyResults();
    if (empty) {
        const showEmpty = renderComplete && productCards.length > 0 && matchingCards.length === 0;
        empty.hidden = !showEmpty;
        if (showEmpty) {
            const hint = requireStock
                ? 'Everything here is out of stock. Turn off “In stock” to see all products.'
                : 'Try another category or search by name, SKU or MFR number.';
            empty.innerHTML = `
                <span class="empty-icon">${iconSvg('package')}</span>
                <strong>No products to show</strong>
                <span>${hint}</span>
                ${requireStock ? '<button type="button" class="button small secondary" data-show-all>Show out-of-stock items</button>' : ''}`;
            empty.querySelector('[data-show-all]')?.addEventListener('click', () => {
                inStockToggle.checked = false;
                applyFilters();
            });
        }
    }
    window.requestAnimationFrame(handleScrollLoad);
    warmCategoryPictures();
};

/* Ask the phone to fetch the rest of this category's pictures while idle,
   so scrolling down shows them straight away. */
let warmTimer = null;
const warmCategoryPictures = () => {
    if (typeof window.warmPictures !== 'function') {
        return;
    }
    window.clearTimeout(warmTimer);
    warmTimer = window.setTimeout(() => {
        const inView = (product) =>
            activeCategory === ORDERED
                ? Boolean(orderedCounts[product.sku])
                : !activeCategory || product.category === activeCategory;
        const urls = productData
            .filter(inView)
            .map((product) => getImages(product)[0])
            .filter(Boolean)
            .map(thumb);
        window.warmPictures(urls);
    }, 1500);
};

const setVisibleCards = (cards) => {
    cards.forEach((card, index) => {
        card.hidden = index >= visibleCount;
    });
};

const sortProducts = ({ keepVisible = false } = {}) => {
    const value = sortSelect.value;
    const sorted = [...productCards].sort((a, b) => {
        if (value === 'sequence') {
            const aSeq = parseInt(a.dataset.sequence || '999999', 10);
            const bSeq = parseInt(b.dataset.sequence || '999999', 10);
            return aSeq - bSeq;
        }
        if (value === 'sku') {
            return a.dataset.sku.localeCompare(b.dataset.sku, undefined, { numeric: true });
        }
        if (value === 'price') {
            return parseFloat(a.dataset.price) - parseFloat(b.dataset.price);
        }
        if (value === 'stock') {
            return parseInt(b.dataset.stock, 10) - parseInt(a.dataset.stock, 10);
        }
        return a.dataset.title.localeCompare(b.dataset.title);
    });
    sorted.forEach((card) => productList.appendChild(card));
    productCards = sorted;
    applyFilters({ keepVisible });
};

/* Load the next page of cards when the user nears the bottom, and keep
   loading until the screen is filled (tall desktop screens). */
const handleScrollLoad = () => {
    const matchingCards = productCards.filter((card) => card.style.display !== 'none');
    if (visibleCount >= matchingCards.length) {
        return;
    }
    const nearBottom = window.innerHeight + window.scrollY >= document.body.offsetHeight - 600;
    if (nearBottom) {
        visibleCount += PAGE_SIZE;
        setVisibleCards(matchingCards);
        window.requestAnimationFrame(handleScrollLoad);
    }
};

/* ---- Product details sheet ---- */
const ensureFullscreenOverlay = () => {
    if (fullscreenOverlay) {
        return;
    }
    fullscreenOverlay = document.createElement('div');
    fullscreenOverlay.className = 'pdp-fullscreen';
    fullscreenOverlay.hidden = true;
    fullscreenOverlay.innerHTML = `
        <button type="button" class="icon-button exit-fullscreen" aria-label="Close image">${iconSvg('x')}</button>
        <button type="button" class="icon-button fullscreen-nav prev" aria-label="Previous image">${iconSvg('chevron-left')}</button>
        <img src="" alt="Product image">
        <button type="button" class="icon-button fullscreen-nav next" aria-label="Next image">${iconSvg('chevron-right')}</button>
    `;
    (pdpDialog || document.body).appendChild(fullscreenOverlay);
    fullscreenImage = fullscreenOverlay.querySelector('img');
    fullscreenOverlay.addEventListener('click', (event) => {
        if (event.target === fullscreenOverlay) {
            closeFullscreen();
        }
    });
    fullscreenOverlay.querySelector('.exit-fullscreen').addEventListener('click', closeFullscreen);
    fullscreenOverlay.querySelector('.prev').addEventListener('click', () => stepFullscreen(-1));
    fullscreenOverlay.querySelector('.next').addEventListener('click', () => stepFullscreen(1));
    document.addEventListener('keydown', (event) => {
        if (!fullscreenOverlay || fullscreenOverlay.hidden) {
            return;
        }
        if (event.key === 'Escape') {
            event.preventDefault();
            closeFullscreen();
        } else if (event.key === 'ArrowLeft') {
            stepFullscreen(-1);
        } else if (event.key === 'ArrowRight') {
            stepFullscreen(1);
        }
    });
};

const setActivePdpImage = (index) => {
    if (!pdpState.images.length) {
        return;
    }
    const nextIndex = (index + pdpState.images.length) % pdpState.images.length;
    pdpState.activeIndex = nextIndex;
    const mainImage = pdpImages?.querySelector('.pdp-main-image img');
    if (mainImage) {
        mainImage.src = largePicture(pdpState.images[nextIndex]);
    }
    pdpImages?.querySelectorAll('.pdp-thumb').forEach((thumb, thumbIndex) => {
        thumb.classList.toggle('active', thumbIndex === nextIndex);
    });
    if (fullscreenImage && fullscreenOverlay && !fullscreenOverlay.hidden) {
        fullscreenImage.src = largePicture(pdpState.images[nextIndex]);
    }
};

const stepFullscreen = (delta) => setActivePdpImage(pdpState.activeIndex + delta);

const openFullscreen = (index = pdpState.activeIndex) => {
    if (!pdpState.images.length) {
        return;
    }
    ensureFullscreenOverlay();
    fullscreenOverlay.classList.toggle('single', pdpState.images.length < 2);
    fullscreenOverlay.hidden = false;
    setActivePdpImage(index);
    fullscreenImage.src = largePicture(pdpState.images[pdpState.activeIndex]);
    updateBodyScrollLock();
};

const closeFullscreen = () => {
    if (!fullscreenOverlay) {
        return;
    }
    fullscreenOverlay.hidden = true;
    updateBodyScrollLock();
};

const buildImageGallery = (images = []) => {
    pdpImages.innerHTML = '';
    const limitedImages = images.slice(0, 5);
    pdpState.images = limitedImages;
    pdpState.activeIndex = 0;
    const main = document.createElement('div');
    main.className = 'pdp-main-image';
    if (!limitedImages.length) {
        main.innerHTML = `<div class="placeholder">${iconSvg('image')}</div>`;
        pdpImages.appendChild(main);
        return;
    }
    const mainImage = document.createElement('img');
    mainImage.src = largePicture(limitedImages[0]);
    mainImage.alt = pdpTitle?.textContent || 'Product image';
    main.appendChild(mainImage);
    const zoomHint = document.createElement('span');
    zoomHint.className = 'pdp-zoom-hint';
    zoomHint.innerHTML = `${iconSvg('focus')}<span>Tap to zoom</span>`;
    main.appendChild(zoomHint);
    main.addEventListener('click', () => openFullscreen(pdpState.activeIndex));
    pdpImages.appendChild(main);

    if (limitedImages.length > 1) {
        const thumbs = document.createElement('div');
        thumbs.className = 'pdp-thumbnails';
        limitedImages.forEach((img, index) => {
            const thumbButton = document.createElement('button');
            thumbButton.type = 'button';
            thumbButton.className = 'pdp-thumb';
            thumbButton.setAttribute('aria-label', `Image ${index + 1}`);
            thumbButton.classList.toggle('active', index === 0);
            const thumbImage = document.createElement('img');
            thumbImage.src = thumb(img);
            thumbImage.alt = '';
            thumbButton.appendChild(thumbImage);
            thumbButton.addEventListener('click', () => setActivePdpImage(index));
            thumbs.appendChild(thumbButton);
        });
        pdpImages.appendChild(thumbs);
    }
};

function syncPdp() {
    if (!activePdpCard || !pdpAddBtn) {
        return;
    }
    const sku = activePdpCard.dataset.sku;
    const qty = cart[sku] || 0;
    const available = parseInt(activePdpCard.dataset.stock || '0', 10);
    pdpAddBtn.hidden = qty > 0;
    pdpAddBtn.disabled = available <= 0;
    const label = pdpAddBtn.querySelector('span');
    if (label) {
        label.textContent = available <= 0 ? 'Out of stock' : 'Add to cart';
    }
    if (pdpInCart) {
        pdpInCart.hidden = qty === 0;
    }
    if (pdpQtyInput) {
        pdpQtyInput.value = qty;
        pdpQtyInput.max = String(available);
    }
    pdpQty?.querySelectorAll('.qty-btn').forEach((btn) => {
        if (btn.dataset.action === 'plus') {
            btn.disabled = qty >= available;
        }
    });
}

function openPdp(card) {
    if (!pdpDialog) {
        return;
    }
    const images = JSON.parse(card.dataset.images || '[]');
    const stockQty = parseInt(card.dataset.stock || '0', 10);
    const reservedQty = parseInt(card.dataset.reserved || '0', 10);
    const { brand, name, details } = parseTitle(card.dataset.fullTitle, card.dataset.sku);
    const basePrice = parseFloat(card.dataset.priceBase || '0');
    const cashPrice = parseFloat(card.dataset.priceCash || '0');

    pdpBrand.hidden = !brand;
    pdpBrand.textContent = brand;
    pdpTitle.textContent = name || card.dataset.fullTitle || 'Product';
    pdpDetails.hidden = !details;
    pdpDetails.textContent = details;
    pdpPrice.textContent = `${CURRENCY} ${formatMoney(basePrice)}`;
    const showCash = SHOW_CASH && Math.abs(cashPrice - basePrice) >= 0.005;
    pdpCash.hidden = !showCash;
    pdpCash.textContent = showCash ? `Cash price ${CURRENCY} ${formatMoney(cashPrice)}` : '';
    pdpSku.textContent = card.dataset.sku;
    const mfr = card.dataset.mfr || '';
    pdpMfrRow.hidden = !mfr;
    pdpMfr.textContent = mfr;
    pdpStockRow.hidden = !SHOW_STOCK;
    if (SHOW_STOCK) {
        const state = stockState(stockQty);
        pdpStock.textContent = stockQty > 0 ? `${stockQty} available` : '';
        pdpStockStatus.className = `stock-badge ${state}`;
        pdpStockStatus.textContent =
            state === 'out-stock' ? 'Out of stock' : state === 'low-stock' ? 'Low stock' : 'In stock';
        if (reservedQty > 0) {
            pdpStock.textContent += ` · ${reservedQty} reserved`;
        }
    }
    buildImageGallery(images);
    activePdpCard = card;
    syncPdp();
    openDialog(pdpDialog);
}

/* ---- Search ---- */
function renderSearchResults(term) {
    if (!searchResults) {
        return;
    }
    const words = String(term || '').toLowerCase().split(/\s+/).filter(Boolean);
    searchResults.innerHTML = '';
    if (!words.length) {
        searchResults.innerHTML = `
            <div class="search-hint">
                ${iconSvg('search')}
                <span>Search all ${productCards.length} products by name, SKU or MFR number.</span>
            </div>`;
        return;
    }
    const matches = productCards.filter((card) => {
        const haystack = card.dataset.search || '';
        return words.every((word) => haystack.includes(word));
    });
    if (!matches.length) {
        searchResults.innerHTML = `
            <div class="empty-state">
                <span class="empty-icon">${iconSvg('search')}</span>
                <strong>No products found</strong>
                <span>Check the spelling or try fewer words.</span>
            </div>`;
        return;
    }
    const fragment = document.createDocumentFragment();
    matches.slice(0, 30).forEach((card) => {
        const sku = card.dataset.sku;
        const stockQty = parseInt(card.dataset.stock || '0', 10);
        const { brand, name } = parseTitle(card.dataset.fullTitle, sku);
        const basePrice = parseFloat(card.dataset.priceBase || '0');
        const image = card.dataset.image;
        const mfr = card.dataset.mfr;
        const item = document.createElement('div');
        item.className = 'search-card';
        item.innerHTML = `
            <div class="search-thumb">
                ${image ? `<img src="${escapeHtml(thumb(image))}" alt="" loading="lazy">` : `<div class="placeholder">${iconSvg('image')}</div>`}
            </div>
            <div class="search-content">
                <div class="search-title">${brand ? `<span class="search-brand">${escapeHtml(brand)}</span> ` : ''}${escapeHtml(name)}</div>
                <div class="search-meta">SKU ${escapeHtml(sku)}${mfr ? ` · MFR ${escapeHtml(mfr)}` : ''}</div>
                <div class="search-price">
                    <strong>${CURRENCY} ${formatMoney(basePrice)}</strong>
                    ${SHOW_STOCK ? `<span class="product-stock-line ${stockState(stockQty)}">${stockLineHtml(stockQty)}</span>` : ''}
                </div>
            </div>
            <div class="search-action">
                <button type="button" class="button small add-to-cart" ${stockQty <= 0 ? 'disabled' : ''}>${iconSvg('plus')}<span>Add</span></button>
                <span class="search-qty" hidden></span>
            </div>
        `;
        const addBtn = item.querySelector('.add-to-cart');
        const qtyLabel = item.querySelector('.search-qty');
        const refresh = () => {
            const qty = cart[sku] || 0;
            qtyLabel.hidden = qty === 0;
            qtyLabel.textContent = `${qty} in cart`;
            addBtn.disabled = stockQty <= 0 || qty >= stockQty;
        };
        addBtn.addEventListener('click', () => {
            addOne(sku);
            refresh();
        });
        item.addEventListener('click', (event) => {
            if (event.target.closest('button')) {
                return;
            }
            openPdp(card);
        });
        refresh();
        fragment.appendChild(item);
    });
    searchResults.appendChild(fragment);
    if (matches.length > 30) {
        const more = document.createElement('p');
        more.className = 'search-more';
        more.textContent = `Showing 30 of ${matches.length} matches. Type more to narrow it down.`;
        searchResults.appendChild(more);
    }
}

/* ---- Cart actions ---- */
const clearDraft = () => {
    Object.keys(cart).forEach((sku) => {
        const setter = cardSetters.get(sku);
        if (setter) {
            setter(0, { silent: true });
        } else {
            cart[sku] = 0;
        }
    });
    updateTotals();
};

const postDraft = (itemsJson) =>
    fetch('/save_draft', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/x-www-form-urlencoded',
            'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '',
        },
        body: new URLSearchParams({ customer_id: customerIdInput.value, items_json: itemsJson }),
    });

const handleCartClick = () => {
    if (!placeOrderBtn.disabled) {
        orderForm?.requestSubmit(placeOrderBtn);
        return;
    }
    notify('Your cart is empty. Tap “Add” on a product to start the order.', 'info');
};

/* ---- Focus mode & layout preferences ---- */
const applyFocusMode = (enabled) => {
    document.body.classList.toggle('focus-mode', enabled);
    if (focusToggle) {
        const label = enabled ? 'Show filters' : 'Hide filters';
        focusToggle.classList.toggle('active', enabled);
        focusToggle.setAttribute('aria-pressed', String(enabled));
        focusToggle.setAttribute('aria-label', label);
        focusToggle.title = label;
    }
};

const applyView = (view) => {
    const isList = view === 'list';
    productList?.classList.toggle('list-view', isList);
    productList?.classList.toggle('grid-view', !isList);
    viewButtons.forEach((button) => {
        const isActive = button.dataset.view === (isList ? 'list' : 'grid');
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', String(isActive));
    });
};

/* ---- Wire up events ---- */
categoryButtons.forEach((button, index) => {
    button.classList.toggle('active', index === 0);
    button.setAttribute('aria-pressed', String(index === 0));
    button.addEventListener('click', () => setActiveCategory(button.dataset.category));
});

// Tapping the shortcut again goes back to the category you were in.
let categoryBeforeOrdered = activeCategory;
orderedButton?.addEventListener('click', () => {
    if (activeCategory === ORDERED) {
        setActiveCategory(categoryBeforeOrdered);
    } else {
        categoryBeforeOrdered = activeCategory;
        setActiveCategory(ORDERED);
    }
});

subcategoryButtons.forEach((button) => {
    button.addEventListener('click', () => setActiveSubcategory(button.dataset.subcategory));
});

subsubcategoryButtons.forEach((button) => {
    button.addEventListener('click', () => setActiveSubSubcategory(button.dataset.subsubcategory));
});

inStockToggle.addEventListener('change', () => applyFilters());
sortSelect.addEventListener('change', () => sortProducts());

viewButtons.forEach((button) => {
    button.addEventListener('click', () => {
        applyView(button.dataset.view);
        storageSet('catalogView', button.dataset.view);
    });
});

focusToggle?.addEventListener('click', () => {
    const next = !document.body.classList.contains('focus-mode');
    storageSet('catalogFocusMode', String(next));
    applyFocusMode(next);
});

saveDraftBtn.addEventListener('click', async () => {
    if (placeOrderBtn.disabled) {
        notify('Add products before saving a draft.', 'warning');
        return;
    }
    saveDraftBtn.disabled = true;
    try {
        const response = await postDraft(itemsJsonInput.value);
        if (response.ok) {
            notify('Draft saved. You can find it under Drafts.', 'success');
        } else {
            notify('Could not save the draft. Please try again.', 'error');
        }
    } catch (error) {
        notify('No connection. The cart is still kept on this device.', 'error');
    } finally {
        saveDraftBtn.disabled = false;
    }
});

clearDraftBtn.addEventListener('click', () => openDialog(clearDraftModal));

confirmClearDraftBtn.addEventListener('click', () => {
    clearDraft();
    closeDialog(clearDraftModal);
    // Also clear the buyer's saved draft so the items don't return next visit.
    postDraft('[]').catch(() => {});
    notify('Cart cleared.', 'success');
});

cancelClearDraftBtn.addEventListener('click', () => closeDialog(clearDraftModal));

openSearchBtn?.addEventListener('click', () => {
    if (!searchDialog) {
        return;
    }
    const scrollY = window.scrollY;
    openDialog(searchDialog);
    searchModalInput.value = '';
    renderSearchResults('');
    window.requestAnimationFrame(() => {
        window.scrollTo({ top: scrollY });
        try {
            searchModalInput.focus({ preventScroll: true });
        } catch (error) {
            searchModalInput.focus();
        }
    });
});

let searchTimer;
searchModalInput?.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => renderSearchResults(searchModalInput.value), 120);
});

clearSearchModalBtn?.addEventListener('click', () => {
    searchModalInput.value = '';
    renderSearchResults('');
    searchModalInput.focus();
});

closeSearchBtn?.addEventListener('click', () => closeDialog(searchDialog));

openCategoryHierarchyBtn?.addEventListener('click', () => {
    if (!categoryHierarchyDialog) {
        return;
    }
    expandedHierarchyCategories = new Set(activeCategory ? [activeCategory] : []);
    renderCategoryHierarchy();
    openDialog(categoryHierarchyDialog);
});

closeCategoryHierarchyBtn?.addEventListener('click', () => closeDialog(categoryHierarchyDialog));

[clearDraftModal, searchDialog, pdpDialog, categoryHierarchyDialog].forEach((dialog) => {
    dialog?.addEventListener('click', (event) => {
        if (event.target === dialog) {
            closeDialog(dialog);
        }
    });
    dialog?.addEventListener('close', updateBodyScrollLock);
});

closePdpBtn?.addEventListener('click', () => {
    closeFullscreen();
    closeDialog(pdpDialog);
});

pdpDialog?.addEventListener('cancel', (event) => {
    // Escape closes the zoomed image first, then the sheet.
    if (fullscreenOverlay && !fullscreenOverlay.hidden) {
        event.preventDefault();
        closeFullscreen();
    }
});

pdpDialog?.addEventListener('close', () => {
    closeFullscreen();
    activePdpCard = null;
});

pdpAddBtn?.addEventListener('click', () => {
    if (activePdpCard) {
        addOne(activePdpCard.dataset.sku);
    }
});

pdpQty?.querySelectorAll('.qty-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
        if (!activePdpCard || btn.disabled) {
            return;
        }
        const sku = activePdpCard.dataset.sku;
        const current = cart[sku] || 0;
        cardSetters.get(sku)?.(btn.dataset.action === 'plus' ? current + 1 : current - 1);
    });
});

pdpQtyInput?.addEventListener('change', () => {
    if (!activePdpCard) {
        return;
    }
    const value = parseInt(pdpQtyInput.value || '0', 10);
    cardSetters.get(activePdpCard.dataset.sku)?.(Number.isNaN(value) ? 0 : value);
});

pdpDoneBtn?.addEventListener('click', () => closeDialog(pdpDialog));

cartButtons.forEach((button) => button.addEventListener('click', handleCartClick));

window.addEventListener('scroll', handleScrollLoad, { passive: true });
window.addEventListener('resize', () => window.requestAnimationFrame(handleScrollLoad), { passive: true });

/* ---- Restore the cart ---- */
const loadDraft = () => {
    const savedItems = [];
    if (Array.isArray(window.catalogDraft) && window.catalogDraft.length) {
        savedItems.push(...window.catalogDraft);
    } else {
        const key = getCartStorageKey();
        const localCart = key ? storageGet(key) : null;
        if (localCart) {
            try {
                const parsed = JSON.parse(localCart);
                if (Array.isArray(parsed)) {
                    savedItems.push(...parsed);
                }
            } catch (error) {
                storageRemove(key);
            }
        }
    }
    savedItems.forEach((item) => {
        const sku = item?.sku;
        const qty = parseInt(item?.qty || 0, 10);
        if (sku) {
            cart[String(sku)] = Number.isNaN(qty) ? 0 : qty;
        }
    });
};

applyFocusMode(storageGet('catalogFocusMode') === 'true');
applyView(storageGet('catalogView') || productList?.dataset.defaultView || 'grid');
loadDraft();
updateSubcategoryOptions();
updateTotals();
renderProducts();
// Every card picture on this page (other categories' subcategories too), so
// switching category shows them at once.
window.setTimeout(() => {
    if (typeof window.warmPictures === 'function') {
        const cards = Array.from(document.querySelectorAll('.catalog-filters img')).map((img) => img.getAttribute('src'));
        window.warmPictures(cards.filter(Boolean));
    }
}, 2500);
if (Object.keys(orderedCounts).length && new URLSearchParams(window.location.search).get('show') === 'ordered') {
    setActiveCategory(ORDERED);
}
