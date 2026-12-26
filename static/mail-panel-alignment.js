'use strict';

// The reader and its fixed side panels do not share a grid. Measure only
// the subject line, including when a toolbar or the subject wraps.
(() => {
  const reader = document.getElementById('reader');
  if (!reader) return;
  let observed;
  const observer = new ResizeObserver(entries => {
    for (const entry of entries) {
      if (entry.target !== observed) continue;
      const height = entry.borderBoxSize?.[0]?.blockSize ?? observed.getBoundingClientRect().height;
      if (height) document.body.style.setProperty('--mail-subject-height', height + 'px');
    }
  });
  function bind() {
    const line = reader.querySelector('.reader-title-line');
    if (line === observed) return;
    observer.disconnect();
    observed = line;
    if (line) observer.observe(line, {box: 'border-box'});
    else document.body.style.removeProperty('--mail-subject-height');
  }
  new MutationObserver(bind).observe(reader, {childList:true});
  bind();
})();
