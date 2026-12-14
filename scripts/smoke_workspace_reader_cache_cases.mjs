// Synthetic RAM-reader cases run by smoke_workspace_history.mjs.
import assert from 'node:assert/strict';

const capacity = 24;
const ttlMs = 120_000;
const short = Array.from({length: capacity + 1}, (_, i) => `Cache small ${i + 1}`);
const long = ['Cache large A', 'Cache large B', 'Cache large C'];
export const cacheThreads = [...short, ...long, 'Cache next page'].map((name, i) => {
  const uid = 1000 + 10 * i;
  return {
    name, uid, uids: [uid, uid + 1], body: `${name}: exact body.${long.includes(name) ? `\n${'x '.repeat(50_000)}` : ''}`,
    otherSender: `${name}: opening sender`, title: `${name}: opening title`,
    binding: `fixture-representative-${uid}`, context: uid.toString(16).padStart(64, '0'),
  };
});

export async function exerciseReaderCache({
  evaluate, until, reset, clickRow, bodyBindings, expectWarmHistory, expectWarmBody, historyView, historyCount,
  rowText, waitForSyncCatalog, staleBody, holdExpiredReads,
}) {
  const marker = thread => thread.body.split('\n', 1)[0];
  const hasBody = thread => evaluate(`[...document.querySelectorAll('#reader details[open] .letter')]
    .some(letter => letter.textContent.includes(${JSON.stringify(marker(thread))}))`);
  const readable = thread => until(`${thread.name}: selected body is open`, () => hasBody(thread));
  const hasHistory = (thread, state) =>
    state.summaries.some(card => !card.open && card.text.includes(thread.otherSender));
  const completeHistory = thread =>
    until(`${thread.name}: complete history is visible`, async () => {
      const state = await historyView();
      return !state.pending && hasHistory(thread, state);
    });
  const cold = async (thread, {warmHeaders = false} = {}) => {
    const before = historyCount(thread);
    await clickRow(thread);
    await readable(thread);
    await completeHistory(thread);
    assert.equal(historyCount(thread), before + Number(!warmHeaders), `${thread.name}: only missing data is fetched`);
  };
  const warm = thread => expectWarmHistory(`${thread.name}: warm complete history`, async () => {
    await clickRow(thread, {warm: true});
    const state = await historyView();
    assert(!state.pending && hasHistory(thread, state), `${thread.name}: immediately shows complete history without a loader`);
    assert(await hasBody(thread), `${thread.name}: immediately shows the selected text`);
  });
  const warmText = thread => expectWarmBody(`${thread.name}: warm text, evicted headers`, async () => {
    const before = historyCount(thread);
    await clickRow(thread, {warm: true});
    assert(await hasBody(thread), `${thread.name}: text remains cached after history eviction`);
    await completeHistory(thread);
    assert.equal(historyCount(thread), before + 1, `${thread.name}: evicted history is fetched again`);
  });

  const [first, second] = cacheThreads;
  await reset('pagination');
  await cold(first);
  await cold(second);
  await warm(first);            // Prove the old row really is cached.
  await warm(second);           // Leave it closed during the append.
  const nextPage = cacheThreads.at(-1);
  assert(!await rowText(`${nextPage.name}: row subject`), 'The next page has not been appended');
  const finishSync = await waitForSyncCatalog();
  try {
    assert(await evaluate(`(() => {
      const list = document.querySelector('#rows');
      list.scrollTop = list.scrollHeight;
      return list.scrollTop > 0 && !list.querySelector('[data-more]')?.checkVisibility();
    })()`), 'Append while SSE reconciliation is held');
    await until('next page appended while original rows are still displayed', async () =>
      (await rowText(`${nextPage.name}: row subject`)) && (await rowText(`${first.name}: row subject`)));
    await evaluate(`(() => {
      const reader = document.querySelector('#reader');
      const stale = ${JSON.stringify(marker(first))};
      const staleHeader = ${JSON.stringify(first.otherSender)};
      function inspect(records) {
        if ([stale, staleHeader].some(marker => reader.textContent.includes(marker) || records.some(record =>
          record.oldValue?.includes(marker) || [...record.addedNodes].some(node => node.textContent.includes(marker))))) {
          window.fixtureSawStaleCacheBody = true;
        }
      }
      window.fixtureSawStaleCacheBody = false;
      const observer = new MutationObserver(inspect);
      observer.observe(reader, {childList: true, subtree: true, characterData: true, characterDataOldValue: true});
      window.fixtureStopWatchingStale = () => {
        inspect(observer.takeRecords());
        observer.disconnect();
        return window.fixtureSawStaleCacheBody;
      };
    })()`);
    const before = bodyBindings().length;
    try {
      await clickRow(first, {warm: true}); // Do not wait for GET if a bad hit painted the body.
      await until('old row requests fresh data instead of painting its prior RAM text', async () => {
        assert(!await evaluate('window.fixtureSawStaleCacheBody'), 'The old row exposed a cached body or header after SSE and append');
        return bodyBindings().length > before;
      });
      assert.deepEqual(bodyBindings().slice(before), [first.binding]);
      const rejectOldBinding = await staleBody(first);
      rejectOldBinding(409);
      await until('the outdated selector asks to refresh the list', () =>
        evaluate(`Boolean(document.querySelector('#reader [data-action="representative-refresh"]'))`));
      assert(!await evaluate('window.fixtureStopWatchingStale()'), 'An invalidated selector never showed stale body or headers');
    } finally {
      await evaluate('window.fixtureStopWatchingStale()');
    }
  } finally {
    finishSync();
  }

  await reset('limits');
  // Advance only the browser's monotonic clock. Real Chrome timeouts and fetch
  // callbacks still run normally; the lookup must enforce TTL even before its timer runs.
  const clock = time => evaluate(`window.fixtureReaderClock = ${time}`);
  await clock(1000);
  await cold(first);
  await clock(1000 + ttlMs - 1);
  await cold(second);
  await warm(first);
  await warm(second);
  await clock(1000 + ttlMs);
  // The touch at TTL − 1 ms must not extend the lifetime of text or history.
  const bodiesBeforeExpiry = bodyBindings().length;
  const historyBeforeExpiry = historyCount(first);
  const waitForFreshReads = holdExpiredReads(first);
  await clickRow(first);
  const [releaseFreshBody, releaseFreshHistory] = await waitForFreshReads();
  assert(!await hasBody(first), 'Expired text is not displayed while the exact body GET is held');
  assert(!hasHistory(first, await historyView()), 'Expired headers are not displayed while both GETs are held');
  // The history loader belongs below the readable letter. An in-flight
  // history GET alone is not a signal that the notice can already be painted.
  releaseFreshBody();
  await readable(first);
  await until('visible history loader below the fresh body while history is held', async () => {
    const state = await historyView();
    assert(!hasHistory(first, state), 'Expired headers are not displayed while the fresh history GET is held');
    return state.pending && state.spinnerVisible && state.belowSelected;
  });
  releaseFreshHistory();
  await completeHistory(first);
  assert.deepEqual(bodyBindings().slice(bodiesBeforeExpiry), [first.binding], 'Expiry requires one fresh exact body GET');
  assert.equal(historyCount(first), historyBeforeExpiry + 1, 'Expiry requires one fresh history GET');
  await warm(second);           // A younger entry stays cached.

  await reset('limits');
  const [, , third, fourth] = cacheThreads;
  for (const thread of [first, second, third]) await cold(thread);
  await warm(first);
  await cold(fourth);
  await warm(first);
  await warmText(second);       // Only the least-recently-used history was evicted at four.

  await reset('limits');
  for (const thread of cacheThreads.slice(0, capacity)) await cold(thread);
  await warmText(first);
  const overflow = cacheThreads[capacity];
  await cold(overflow);
  await warm(first);
  await warm(overflow);
  await cold(second);           // Older small entry evicted at 25; bytes are far below the cap.

  await reset('limits');
  // Each long message is ≈200 KiB in RAM. Two fit, three exceed 512 KiB
  // with the entry count still far below 24.
  const [largeA, largeB, largeC] = cacheThreads.slice(short.length);
  await cold(largeA);
  await cold(largeB);
  await warm(largeA);
  await cold(largeC);
  await warm(largeA);
  await warm(largeC);
  await cold(largeB, {warmHeaders: true}); // Body and header cache budgets are independent.
}
