(() => {
  const section = document.querySelector('[data-seasonal-offers]');
  if (!section) return;
  const money = value => 'R ' + Math.ceil(value).toLocaleString('en-ZA', {maximumFractionDigits: 0});
  const csrf = section.querySelector('[name="csrf_token"]').value;
  const glanceSelect = section.querySelector('[data-glance-select]');
  const summaries = new Map();
  const renderGlance = () => {
    const result = summaries.get(glanceSelect.value);
    const priced = result && result.status === 'priced' && result.expires * 1000 > Date.now();
    const write = (selector, value) => { section.querySelector(selector).textContent = value; };
    write('[data-glance-flights]', priced ? 'Flights included in this supplier quote.' + (result.carriers?.length ? ' Airline: ' + result.carriers.join(', ') + '. Confirm the schedule before booking.' : ' Confirm the airline and schedule before booking.') : 'Flights requested. Ask Dirk to confirm flight options for these dates.');
    write('[data-glance-transfers]', !priced || result.transfers_included == null ? 'Confirm inclusion, transfer type and arrival arrangements with Dirk.' : result.transfers_included ? 'Transfers included in this supplier quote.' + (result.transfer_type ? ' ' + result.transfer_type + '.' : '') + ' Confirm arrival arrangements with Dirk.' : 'Transfers are not included in this supplier quote. Ask Dirk to arrange them separately.');
    write('[data-glance-room]', priced ? result.room + ', for 2 adults sharing.' : 'Room category to be confirmed, for 2 adults sharing.');
    write('[data-glance-meal]', priced ? result.meal : 'Meal plan');
    write('[data-glance-meal-note]', priced ? 'Meal plan in this supplier quote. Confirm restaurant, drink and dining inclusions before booking.' : 'Meal plan to be confirmed for these dates.');
    write('[data-glance-note]', priced ? result.availability + ' - subject to confirmation. Nothing is held or booked.' : 'Supplier details need checking for these dates. Nothing is held or booked.');
  };
  glanceSelect.addEventListener('change', renderGlance);
  const set = (card, selector, value) => {
    const element = card.querySelector(selector);
    element.textContent = value;
    element.hidden = false;
  };
  const cards = [...section.querySelectorAll('[data-seasonal-offer]')];
  const pricedFields = ['[data-offer-price]', '[data-offer-basis]', '[data-offer-total]', '[data-offer-room-group]'];
  const timers = new Map();
  const show = (card, result) => {
    clearTimeout(timers.get(card));
    const priced = result?.status === 'priced' && result.expires * 1000 > Date.now();
    const unavailable = result?.status === 'unavailable';
    card.dataset.priceState = priced ? 'priced' : unavailable ? 'unavailable' : 'idle';
    card.dataset.availability = priced && result.availability.toLowerCase().includes('on request') ? 'request' : 'other';
    for (const selector of pricedFields) card.querySelector(selector).hidden = !priced;
    card.querySelector('[data-offer-check]').hidden = Boolean(priced || unavailable);
    card.querySelector('[data-offer-enquire]').hidden = !unavailable;
    card.querySelector('[data-offer-form]').hidden = unavailable;
    if (priced) {
      summaries.set(card.dataset.offerKey, result);
      set(card, '[data-offer-status]', 'Checked ' + result.checked + ' · ' + result.availability);
      set(card, '[data-offer-price]', 'From ' + money(result.person));
      set(card, '[data-offer-total]', money(result.total) + ' total for 2 adults');
      set(card, '[data-offer-room]', result.room);
      set(card, '[data-offer-meal]', result.meal);
      timers.set(card, setTimeout(() => show(card), result.expires * 1000 - Date.now()));
    } else {
      summaries.delete(card.dataset.offerKey);
      set(card, '[data-offer-status]', result?.message || 'Price and availability on request');
      if (unavailable && result.expires * 1000 > Date.now()) {
        timers.set(card, setTimeout(() => show(card), result.expires * 1000 - Date.now()));
      }
    }
    renderGlance();
  };
  const checking = new Set();
  const load = async (card) => {
    if (checking.has(card)) return;
    if (checking.size >= 2) {
      set(card, '[data-offer-status]', 'Two prices are being checked. Try again shortly.');
      return;
    }
    checking.add(card);
    const button = card.querySelector('[data-offer-check]');
    button.disabled = true;
    set(card, '[data-offer-status]', 'Checking these dates with Beachcomber…');
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 18000);
    try {
      const response = await fetch(card.dataset.priceUrl, {method: 'POST', signal: controller.signal,
        headers: {'X-CSRFToken': csrf, 'Accept': 'application/json'}});
      if (!response.ok) throw new Error('Price unavailable');
      show(card, await response.json());
    } catch (_) {
      show(card, {message: 'This check is taking longer than usual. Try again shortly or request a quote.'});
    } finally {
      clearTimeout(timeout);
      checking.delete(card);
      button.disabled = false;
    }
  };
  for (const card of cards) {
    show(card, card.dataset.priceSnapshot ? JSON.parse(card.dataset.priceSnapshot) : null);
    card.querySelector('[data-offer-check]').addEventListener('click', () => load(card));
  }
  if ('IntersectionObserver' in window && cards[0]?.dataset.priceState === 'idle') {
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { observer.disconnect(); load(cards[0]); }
    });
    observer.observe(cards[0]);
  }
  for (const button of section.querySelectorAll('[data-season-filter]')) {
    button.addEventListener('click', () => {
      for (const option of section.querySelectorAll('[data-season-filter]')) option.setAttribute('aria-pressed', String(option === button));
      for (const card of section.querySelectorAll('[data-seasonal-offer]')) card.hidden = button.dataset.seasonFilter !== 'all' && card.dataset.season !== button.dataset.seasonFilter;
      const selectedCard = [...section.querySelectorAll('[data-seasonal-offer]')].find(card => card.dataset.offerKey === glanceSelect.value);
      if (selectedCard?.hidden) {
        glanceSelect.value = section.querySelector('[data-seasonal-offer]:not([hidden])').dataset.offerKey;
        renderGlance();
      }
    });
  }
  section.querySelector('[data-family-quote]').addEventListener('click', () => {
    const children = document.querySelector('#quote [name="nbrChildren"]');
    if (children) setTimeout(() => children.focus({preventScroll: true}), 100);
  });
})();
