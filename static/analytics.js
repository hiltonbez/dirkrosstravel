(() => {
  const { measurementId, pageLocation, eventName } = document.currentScript.dataset;
  const pageReferrer = !eventName && document.referrer ? new URL(document.referrer).origin : '';
  window.dataLayer = window.dataLayer || [];
  function gtag() {
    window.dataLayer.push(arguments);
  }
  window.gtag = gtag;
  gtag('consent', 'default', {
    ad_storage: 'denied',
    ad_user_data: 'denied',
    ad_personalization: 'denied',
  });
  gtag('js', new Date());
  gtag('config', measurementId, {
    page_location: pageLocation,
    page_referrer: pageReferrer,
    allow_google_signals: false,
    allow_ad_personalization_signals: false,
    send_page_view: !eventName,
  });
  if (eventName) {
    gtag('event', eventName, { engagement_time_msec: 1 });
  }

  const tag = document.createElement('script');
  tag.async = true;
  tag.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(measurementId);
  document.head.append(tag);
})();
