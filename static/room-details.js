document.querySelectorAll('[data-room-detail]').forEach(button => {
  const dialog = document.getElementById(button.dataset.roomDetail);
  if (!dialog?.showModal) return;
  button.addEventListener('click', event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    dialog.showModal();
    dialog.querySelectorAll('img').forEach(img => {
      img.loading = 'eager';
      if (img.dataset.src && !img.hasAttribute('src')) img.src = img.dataset.src;
    });
  });
});
document.querySelectorAll('.room-detail-dialog').forEach(dialog => {
  dialog.querySelector('[data-room-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
  });
});

const planViewer = document.querySelector('.floor-plan-viewer');
if (planViewer?.showModal) {
  const title = planViewer.querySelector('h2');
  const image = planViewer.querySelector('[data-floor-image]');
  const fullSize = planViewer.querySelector('[data-floor-full]');
  const source = planViewer.querySelector('[data-floor-source]');
  const error = planViewer.querySelector('[data-floor-error]');
  let opener;

  document.querySelectorAll('[data-floor-plan]').forEach(link => {
    link.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      opener = link;
      title.textContent = link.dataset.planTitle;
      image.alt = link.dataset.planTitle;
      image.hidden = false;
      error.hidden = true;
      fullSize.href = link.href;
      source.href = link.dataset.roomSource;
      image.src = link.href;
      planViewer.showModal();
    });
  });
  image.addEventListener('error', () => {
    image.hidden = true;
    error.hidden = false;
  });
  planViewer.addEventListener('close', () => {
    image.removeAttribute('src');
    opener?.focus();
  });
}
