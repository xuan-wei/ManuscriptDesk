"""Dashboard signals shared by Selenium and Playwright. Return no page text."""

# Headings can change before asynchronous rows arrive. Keep the old row nodes
# and IDs in the document so an unchanged table with rebuilt rows is detectable.
QUEUE_STATE = r"""([mode, target]) => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const shown = selector => [...document.querySelectorAll(selector)].filter(visible);
    const norm = el => (el.innerText || '').replace(/\s+/g,' ').trim();
    function kind(el) {
        const label = norm(el).replace(/\s*\(\s*\d+\s*\)\s*$/, '').trim();
        if (/^(?:manuscripts i have co[- ]?authored|co[- ]?authored manuscripts)$/i.test(label)) return 'coauthor';
        if (/^submitted manuscripts$/i.test(label)) return 'submitted';
        if (/^manuscripts with decisions$/i.test(label)) return 'decisions';
        return '';
    }
    const headings = shown('h1,h2,h3,h4,legend,caption,[role=heading]')
        .filter(el => !el.closest('nav,a,[role=navigation]') && !el.querySelector('a'));
    const active = shown('a[aria-current=page],a[aria-current=true],a[aria-selected=true],a.active,li.active > a');
    const signals = new Set([...headings, ...active].map(kind).filter(Boolean));
    const current = signals.size > 1 ? 'conflict' : [...signals][0] || '';
    const table = document.querySelector('#authorDashboardQueue');
    const rows = table ? [...table.querySelectorAll('tr[id^=queue_]')] : [];
    const ids = rows.map(row => row.querySelector('td[data-label="ID" i]')?.innerText.trim() || '');
    if (mode === 'mark') {
        window.__mdQueue = {table, rows, ids, current};
        return current;
    }
    const busy = document.readyState !== 'complete' || shown('#logInButton,input[name=PASSWORD]').length ||
        table?.closest('[aria-busy=true]') || shown('#authorDashboardQueue [aria-busy=true],.dataTables_processing').length;
    if (mode === 'landing') return busy ? 'busy' : current;
    if (busy || current === 'conflict') return false;
    const old = window.__mdQueue;
    // Some themes have a static primary heading even after a table redraw.
    // A conflicting active tab, however, is evidence against accepting it.
    if (current && current !== target && (current !== old?.current || current === 'coauthor' || active.some(kind))) return false;
    if (!rows.length) {
        if (current !== target) return false;
        const empty = /^(?:(?:there are|you have) (?:currently )?)?no (?:matching |submitted |active |co[- ]?authored )?(?:manuscripts?|records?|items?|submissions?|results?|data)(?: (?:available|found|to display|in (?:this |the )?(?:table|queue|list)))?[.!]?$/i;
        const notices = shown('#authorDashboardQueue td,#authorDashboardQueue,.dataTables_empty,[role=status],.alert,p');
        const confirmed = notices.some(el => empty.test(norm(el)) && (table ? table.contains(el) : !el.closest('nav,aside,table')));
        return confirmed ? 'empty' : false;
    }
    if (!visible(table) || !ids.every(Boolean)) return false;
    if (mode === 'current') return current === target ? 'rows' : false;
    // Heading/menu changes and elapsed time alone never establish that the
    // previous primary table is now a coauthor table. A fresh document, a
    // redraw (even with identical text), or new IDs are independent evidence.
    if (!old || old.table !== table) return 'rows';
    const rebuilt = rows.every(row => !old.rows.includes(row));
    const changed = ids.some(id => !old.ids.includes(id));
    return rebuilt || changed ? 'rows' : false;
}"""
