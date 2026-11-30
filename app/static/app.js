// TicketDesk: keyboard shortcuts and quick replies. No libraries.
(function () {
  function typing(el) {
    return el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable);
  }
  document.addEventListener('keydown', function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey || typing(document.activeElement)) return;
    if (e.key === '/') {
      var box = document.querySelector('.content [data-search]') || document.querySelector('[data-search]');
      if (box) { e.preventDefault(); box.focus(); }
    } else if (e.key === 'n') {
      window.location.href = '/tickets/new';
    }
  });
  document.querySelectorAll('[data-reply]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var area = document.getElementById('body');
      if (!area) return;
      area.value = area.value ? area.value + '\n' + btn.dataset.reply : btn.dataset.reply;
      area.focus();
    });
  });
})();
