(() => {
  const url = document.currentScript.dataset.whatsappEventUrl;
  document.addEventListener('click', (event) => {
    if (!event.target.closest('a[href^="https://wa.me/"]')) return;
    if (window.gtag) {
      window.gtag('event', 'whatsapp_click', { engagement_time_msec: 1 });
    } else {
      const frame = document.createElement('iframe');
      frame.hidden = true;
      frame.title = 'Website event';
      frame.sandbox.add('allow-scripts', 'allow-same-origin');
      frame.referrerPolicy = 'no-referrer';
      frame.src = url;
      document.body.append(frame);
    }
  });
})();
