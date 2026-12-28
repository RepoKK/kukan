// On a phone a row shows date, name and place; a tap opens the rest of it.
// The width is the one in brunch.css. Listens on the wrapper, which stays when
// htmx replaces the table.
document.addEventListener('DOMContentLoaded', () => {
    const phone = window.matchMedia('(max-width: 768px)');
    document.querySelector('.brunch-list').addEventListener('click', (event) => {
        const row = event.target.closest('tbody tr');
        if (!phone.matches || !row || row.querySelector('td[colspan]')) return;
        const link = event.target.closest('a');
        // The name is most of a closed row: the first tap on it opens, the next one follows it.
        if (link && row.classList.contains('is-open')) return;
        event.preventDefault();
        const open = row.classList.toggle('is-open');
        row.querySelector('a').setAttribute('aria-expanded', open);
    });
});
