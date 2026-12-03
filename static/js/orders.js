/* Orders management page: row selection, bulk bar, inline status/assign
   saves and the filter panel. Order details live in order-detail.js. */
(function () {
    const bulkForm = document.getElementById('bulk-form');
    const bulkActionInput = document.getElementById('bulk-action');
    const bulkOrderNumbers = document.getElementById('bulk-order-numbers');
    const bulkCount = document.getElementById('bulk-selected-count');
    const bulkClear = document.getElementById('bulk-clear');
    const selectAll = document.querySelector('.orders-table-header input[type="checkbox"]');
    const rowCheckboxes = Array.from(document.querySelectorAll('.orders-table-row input[type="checkbox"]'));
    const filterPanel = document.getElementById('orders-filter-panel');

    // Filters start open on desktop, collapsed on phones (unless filters are active).
    if (filterPanel && window.matchMedia('(min-width: 1024px)').matches) {
        filterPanel.open = true;
    }

    const getSelectedOrders = () =>
        rowCheckboxes.filter((checkbox) => checkbox.checked).map((checkbox) => checkbox.value);

    const updateBulkOrders = () => {
        const selected = getSelectedOrders();
        if (bulkOrderNumbers) {
            bulkOrderNumbers.value = selected.join(',');
        }
        if (bulkCount) {
            bulkCount.textContent = selected.length;
        }
        if (bulkForm) {
            bulkForm.hidden = selected.length === 0;
        }
        document.body.classList.toggle('has-bulk-selection', selected.length > 0);
        rowCheckboxes.forEach((checkbox) => {
            checkbox.closest('.orders-table-row')?.classList.toggle('selected', checkbox.checked);
        });
        if (selectAll) {
            selectAll.checked = selected.length > 0 && selected.length === rowCheckboxes.length;
            selectAll.indeterminate = selected.length > 0 && selected.length < rowCheckboxes.length;
        }
    };

    selectAll?.addEventListener('change', () => {
        rowCheckboxes.forEach((checkbox) => {
            checkbox.checked = selectAll.checked;
        });
        updateBulkOrders();
    });

    rowCheckboxes.forEach((checkbox) => {
        checkbox.addEventListener('change', updateBulkOrders);
    });

    bulkClear?.addEventListener('click', () => {
        rowCheckboxes.forEach((checkbox) => {
            checkbox.checked = false;
        });
        updateBulkOrders();
    });

    bulkForm?.addEventListener('click', (event) => {
        const button = event.target.closest('button[data-action]');
        if (!button) {
            return;
        }
        event.preventDefault();
        updateBulkOrders();
        bulkActionInput.value = button.dataset.action;
        bulkForm.requestSubmit(button);
    });

    // Inline status / assignment: the save button lights up once the value changes.
    document.querySelectorAll('.inline-save').forEach((form) => {
        const select = form.querySelector('select');
        const save = form.querySelector('.save-button');
        if (!select || !save) {
            return;
        }
        const initial = select.value;
        const sync = () => {
            const changed = select.value !== initial;
            save.disabled = !changed;
            save.classList.toggle('is-dirty', changed);
            if (select.classList.contains('status-select')) {
                select.className = `status-select ${select.value}`;
            }
        };
        select.addEventListener('change', sync);
        form.addEventListener('submit', () => {
            save.disabled = true;
            save.innerHTML = '<span class="spinner" aria-hidden="true"></span>';
        });
        sync();
    });

    updateBulkOrders();
})();
