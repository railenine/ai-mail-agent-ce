'use strict';

window.mailChatLayout = (() => {
  const panel = document.getElementById('mailAssistant');
  const divider = document.getElementById('assistantDivider');
  const reader = document.getElementById('reader');
  const shell = document.querySelector('.shell');
  const background = [...document.querySelectorAll('.mast, .pane-nav, .shell')];
  const storageKey = 'mail.assistant.width.v1';
  const minChat = 320;
  const minReader = 480;
  const defaultWidth = 380;
  const viewport = window.visualViewport;
  let preferred = defaultWidth;
  let maximum = minChat;
  let width = defaultWidth;
  let drag;
  try {
    const saved = Number(localStorage.getItem(storageKey));
    if (Number.isFinite(saved) && saved >= minChat) preferred = saved;
  } catch {}

  function layout() {
    if (!panel.open) {
      delete document.body.dataset.assistantLayout;
      background.forEach(element => { element.inert = false; });
      return;
    }
    const bounds = reader.getBoundingClientRect();
    const available = shell.getBoundingClientRect().right - bounds.left;
    const side = innerWidth >= 1001 && bounds.width > 0 && available >= minChat + minReader;
    document.body.dataset.assistantLayout = side ? 'side' : 'single';
    background.forEach(element => { element.inert = !side; });
    panel.setAttribute('aria-modal', String(!side));
    divider.hidden = !side;
    if (side) {
      maximum = Math.floor(available - minReader);
      width = Math.min(maximum, Math.max(minChat, preferred));
      document.body.style.setProperty('--assistant-width', width + 'px');
      panel.style.setProperty('--assistant-top', Math.max(0, bounds.top) + 'px');
      divider.setAttribute('aria-valuemin', String(minChat));
      divider.setAttribute('aria-valuemax', String(maximum));
      divider.setAttribute('aria-valuenow', String(width));
      divider.setAttribute('aria-valuetext', width + ' пикселей');
    } else if (viewport) {
      panel.style.setProperty('--assistant-viewport-top', viewport.offsetTop + 'px');
      panel.style.setProperty('--assistant-viewport-height', viewport.height + 'px');
    }
  }

  function setWidth(value) {
    preferred = Math.max(minChat, Math.min(maximum, value));
    layout();
  }
  function save() {
    try { localStorage.setItem(storageKey, String(preferred)); } catch {}
  }
  divider.addEventListener('pointerdown', event => {
    if (divider.hidden || event.button !== 0 || !event.isPrimary) return;
    drag = {id: event.pointerId, x: event.clientX, width};
    divider.setPointerCapture(event.pointerId);
    divider.setAttribute('data-dragging', '');
  });
  divider.addEventListener('pointermove', event => {
    if (drag?.id === event.pointerId) setWidth(drag.width + drag.x - event.clientX);
  });
  divider.addEventListener('lostpointercapture', () => {
    if (!drag) return;
    drag = null;
    divider.removeAttribute('data-dragging');
    save();
  });
  divider.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const step = event.shiftKey ? 48 : 12;
    setWidth(event.key === 'Home' ? minChat : event.key === 'End' ? maximum :
      width + (event.key === 'ArrowLeft' ? step : -step));
    save();
  });
  function resetWidth() {
    preferred = defaultWidth;
    layout();
    try { localStorage.removeItem(storageKey); return true; } catch { return false; }
  }
  divider.addEventListener('dblclick', resetWidth);
  panel.addEventListener('keydown', event => {
    if (event.key !== 'Tab' || document.body.dataset.assistantLayout !== 'single') return;
    const controls = [...panel.querySelectorAll('button:not(:disabled), textarea:not(:disabled), select:not(:disabled), a[href], summary, [tabindex="0"]')]
      .filter(el => el.getClientRects().length);
    if (!controls.length) return;
    const first = controls[0], last = controls[controls.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  panel.addEventListener('beforetoggle', event => {
    if (event.newState === 'closed') background.forEach(element => { element.inert = false; });
  });
  new MutationObserver(layout).observe(panel, {attributes: true, attributeFilter: ['open']});
  const observer = new ResizeObserver(layout);
  observer.observe(reader);
  observer.observe(shell);
  window.addEventListener('resize', layout);
  viewport?.addEventListener('resize', layout);
  viewport?.addEventListener('scroll', layout);
  return {resetWidth, open() { if (!panel.open) panel.show(); layout(); }};
})();
