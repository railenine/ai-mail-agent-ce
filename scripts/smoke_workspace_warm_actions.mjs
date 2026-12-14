import assert from 'node:assert/strict';

const subject = 'Warm actions';
const thread = (name, uid) => ({
  name: `${subject} ${name}`, uid, uids: [uid, uid + 1], binding: `warm-representative-${uid}`,
  context: uid.toString(16).padStart(64, '0'), body: `${subject} ${name}: exact representative body.`,
  otherSender: `${subject} ${name}: opening sender`, title: `${subject} ${name}: thread title`,
});
const [survive, remove, move, media, away] = [
  thread('survives', 3501), thread('disappears', 3511), thread('MOVE', 3521),
  thread('images', 3531), thread('away', 3541),
];
export const warmThreads = [survive, remove, move, media, away];
const mediaUrl = 'https://warm-images.fixture.invalid/reader.png';
export const warmImagePattern = 'https://warm-images.fixture.invalid/*';
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/qp0AAAAASUVORK5CYII=';

export function warmImageResponse(request) {
  assert.equal(request.request.url, mediaUrl, 'Only the expected synthetic image may be requested');
  assert.equal(request.resourceType, 'Image');
  return {
    requestId: request.requestId, responseCode: 200, body: png,
    responseHeaders: [{name: 'Content-Type', value: 'image/png'}, {name: 'Cache-Control', value: 'no-store'}],
  };
}

export function warmActionFixture({message, sourceSibling, accountKey}) {
  const waiters = new Map();
  let nextHistory = new Map(), bodies = new Map();
  const neighborSender = 'Unread off-folder neighbor', replacementSender = 'Unopened distractor';
  const card = (thread, sender, uid, binding, {folder = 'Filed', context = uid.toString(16).padStart(64, '0')} = {}) => {
    const base = message(thread, true, true), location = {folder, uid_validity: base.uid_validity, uid};
    return {...base, ...location, mailbox_locations: [location], sender, subject: sender, unread: true,
      body_context: context, body_binding: binding};
  };
  const firstNeighbor = thread => card(thread, neighborSender, thread.uid + 100, `old-neighbor-${thread.uid}`);
  const freshNeighbor = thread => ({...firstNeighbor(thread), body_binding: `fresh-neighbor-${thread.uid}`});
  const anchor = item => ({...item.mailbox_locations[0], account_key: accountKey()});
  const hydrated = (header, text, formatted = null) => ({
    ...header, body_binding: null, body_text: text, formatted,
  });
  function response(thread, revision = 'initial') {
    const primary = message(thread, false, true), sibling = sourceSibling(thread);
    let tail = [message(thread, true, true), sibling];
    if ([survive, remove, media].includes(thread)) {
      tail = [firstNeighbor(thread), sibling];
      if (revision === 'fresh') {
        const visible = freshNeighbor(thread);
        // Different folder, same UID. Its different context and exact location must not be confused
        // with the originally clicked neighbor, even when it occupies the old DOM index.
        const distractor = card(thread, replacementSender, visible.uid, `distractor-${thread.uid}`,
          {folder: 'INBOX', context: 'f'.repeat(64)});
        tail = thread === survive ? [distractor, sibling, visible]
          : thread === remove ? [distractor, sibling, card(thread, 'New off-folder member', thread.uid + 101,
            `new-member-${thread.uid}`)] : [visible, sibling];
      }
    }
    if (thread === move) {
      if (revision === 'initial') primary.move_anchor = anchor(primary);
      tail[0].move_anchor = anchor(tail[0]);
    }
    return {thread_subject: thread.title, partial: false, messages: [primary, ...tail]};
  }
  return {
    reset() { nextHistory = new Map(); waiters.clear(); bodies = new Map(); },
    hold(thread) { nextHistory.set(thread, 'held'); },
    release(thread) {
      nextHistory.set(thread, 'fresh');
      switch (thread) {
        case survive: {
          const neighbor = freshNeighbor(thread);
          bodies.set(neighbor.body_binding, hydrated(neighbor, 'Verified unread neighbor body.'));
          break;
        }
        case media: {
          const neighbor = freshNeighbor(thread);
          const text = 'Fresh rich neighbor body.';
          bodies.set(neighbor.body_binding, hydrated(neighbor, text, {
            html: `<p>${text}</p>`,
            html_with_media: `<p>${text}</p><img src="${mediaUrl}" alt="Synthetic warm-view image">`,
          }));
          break;
        }
      }
      waiters.get(thread)(response(thread, 'fresh'));
      waiters.delete(thread);
    },
    waiting: thread => waiters.has(thread),
    history(thread, json) {
      const revision = nextHistory.get(thread);
      if (revision === 'held') {
        assert(!waiters.has(thread), 'One canonical history request for the explicitly checked thread');
        waiters.set(thread, json);
        return;
      }
      return json(response(thread, revision));
    },
    body: binding => bodies.get(binding),
    neighborSender, replacementSender,
  };
}

export async function exerciseWarmActions({
  evaluate, until, clickRow, expectWarmHistory, openCardText, fixture, reset, requests, historyRoute, bodyRoute,
  imageRequests,
}) {
  const reads = () => requests.filter(({pathname}) => pathname === historyRoute || pathname === bodyRoute);
  const viewers = () => requests.filter(({pathname}) => pathname === '/static/mail-image.html').length;
  const card = (sender, expression) => evaluate(`(() => {
    const card = [...document.querySelectorAll('#reader details[data-mail-index]')].find(node =>
      node.querySelector(':scope > summary').innerText.includes(${JSON.stringify(sender)}));
    return card ? (${expression}) : null;
  })()`);
  const waitForCard = sender => until(`reader contains ${sender}`, () => card(sender, 'true'));
  const clickCard = async sender => assert(await card(sender, `(card.querySelector('summary').click(), card.open)`),
    `${sender} expands`);
  const frames = () => evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))');
  const draggable = sender => card(sender, 'card.querySelector("summary").draggable');
  const verifyButton = '[data-action="history-move-verify"]';
  const warm = async (thread, sender) => {
    await clickRow(thread);
    await waitForCard(sender);
    await until('cold representative is readable before warming another thread',
      () => openCardText(`${thread.name}: selected sender`, thread.body));
    await clickRow(away, {warm: true});
    await until('second thread is independently readable',
      () => openCardText(`${away.name}: selected sender`, away.body));
    await expectWarmHistory(thread.name, async () => {
      await clickRow(thread, {warm: true});
      await waitForCard(sender);
      assert(await openCardText(`${thread.name}: selected sender`, thread.body), 'Warm representative is readable');
    });
  };
  const held = (thread, start) => until(`${thread.name}: explicit history revalidation is held`, () => {
    if (!fixture.waiting(thread)) return false;
    assert.deepEqual(reads().slice(start).map(({pathname}) => pathname), [historyRoute],
      'Snapshot-only action first verifies history; no stale body selector is used');
    return true;
  });

  await reset(false);
  // Warm up the away row once; the remaining transitions can reuse it.
  await clickRow(away);
  await waitForCard(away.otherSender);
  for (const thread of [survive, remove]) {
    const {neighborSender, replacementSender} = fixture;
    await warm(thread, neighborSender);
    const originalIndex = await card(neighborSender, 'card.dataset.mailIndex');
    fixture.hold(thread);
    const start = reads().length;
    await clickCard(neighborSender); // Never previously expanded/hydrated.
    await held(thread, start);
    fixture.release(thread);
    await waitForCard(replacementSender);
    assert.equal(await card(replacementSender, 'card.dataset.mailIndex'), originalIndex,
      'The refreshed history occupies the old index with another identity');
    assert.equal(await card(replacementSender, 'card.open'), false,
      'The card that inherited the index is not opened or hydrated');
    if (thread === survive) {
      assert.notEqual(await card(neighborSender, 'card.dataset.mailIndex'), originalIndex);
      await until('the originally clicked unread card remains open with its exact body',
        () => openCardText(neighborSender, 'Verified unread neighbor body.'));
      assert.deepEqual(reads().slice(start).map(({pathname, binding}) => [pathname, binding]),
        [[historyRoute, undefined], [bodyRoute, `fresh-neighbor-${thread.uid}`]]);
    } else {
      assert.equal(await card(neighborSender, 'true'), null, 'The removed identity is not retained');
      await frames();
      assert.deepEqual(reads().slice(start).map(({pathname}) => pathname), [historyRoute],
        'A disappeared card does not authorize any other body read');
    }
  }

  const primarySender = `${move.name}: selected sender`;
  await clickRow(move);
  await until('both cold MOVE anchors work', async () =>
    await draggable(primarySender) && await draggable(move.otherSender));
  await clickRow(away, {warm: true});
  await waitForCard(away.otherSender);
  await expectWarmHistory(move.name, async () => {
    await clickRow(move, {warm: true});
    await waitForCard(move.otherSender);
    for (const sender of [primarySender, move.otherSender]) {
      assert.equal(await draggable(sender), false, 'Neither old per-card anchor is reused');
    }
  });
  fixture.hold(move);
  const moveStart = reads().length;
  assert(await card(primarySender, `(() => {
    const button = card.querySelector('${verifyButton}');
    if (!button?.checkVisibility() || button.getAttribute('aria-disabled') === 'true') return false;
    button.click();
    return true;
  })()`), 'An explicit check is available on the warm card');
  await held(move, moveStart);
  assert.equal(await draggable(move.otherSender), false, 'No MOVE while validation is in flight');
  fixture.release(move);
  await until('fresh history restores only the validated MOVE anchor', () => draggable(move.otherSender));
  assert.equal(await draggable(primarySender), false, 'Fresh history revoked the old representative anchor');
  assert.deepEqual(reads().slice(moveStart).map(({pathname}) => pathname), [historyRoute]);

  const openFreshMedia = async (expected, label, {revisit = false} = {}) => {
    const {neighborSender} = fixture;
    const imagesBefore = imageRequests.length, viewersBefore = viewers();
    if (revisit) {
      await clickRow(away, {warm: true});
      await waitForCard(away.otherSender);
      await expectWarmHistory(label, async () => {
        await clickRow(media, {warm: true});
        await waitForCard(neighborSender);
      });
      assert.equal(await card(neighborSender, 'Boolean(card.querySelector("[data-mail-action=media], iframe"))'), false,
        `${label}: snapshot-only header cannot expose previously available media`);
    } else {
      await warm(media, neighborSender);
    }
    const start = reads().length;
    fixture.hold(media);
    await clickCard(neighborSender);
    await held(media, start);
    await frames();
    assert.equal(viewers(), viewersBefore, `${label}: snapshot-only card does not mount an image viewer`);
    assert.equal(imageRequests.length, imagesBefore);
    fixture.release(media);
    await until(`${label}: fresh rich body is opened`, () => card(neighborSender,
      'card.open && card.querySelector("[data-mail-content] p")?.textContent.trim() === "Fresh rich neighbor body."'));
    assert.deepEqual(reads().slice(start).map(({pathname, binding}) => [pathname, binding]),
      [[historyRoute, undefined], [bodyRoute, `fresh-neighbor-${media.uid}`]]);
    await card(neighborSender, '(card.scrollIntoView({block: "nearest"}), true)');
    if (expected) {
      await until('opted-in fresh card starts the intercepted image request',
        () => imageRequests.length > imagesBefore);
      await until('image viewer displays the synthetic image', () => card(neighborSender,
        'card.querySelector("[data-mail-image-status]")?.textContent === "Изображения показаны."'));
    }
    await frames();
    assert.equal(viewers() - viewersBefore, Number(expected), `${label}: viewer request count`);
    assert.equal(imageRequests.length - imagesBefore, Number(expected), `${label}: synthetic image request count`);
  };
  await openFreshMedia(false, 'No opt-in');

  await reset(true);
  await clickRow(away);
  await waitForCard(away.otherSender);
  await openFreshMedia(true, 'Opt-in');
  assert(await card(fixture.neighborSender, `(() => {
    const button = card.querySelector('[data-mail-action="media"]');
    if (!/убрать/i.test(button.textContent)) return false;
    button.click();
    return true;
  })()`), 'User explicitly hides the automatically displayed image');
  assert.equal(await card(fixture.neighborSender, 'Boolean(card.querySelector("iframe"))'), false);
  // Reopen through a different row; rich bytes are not cached and auto-load must still respect that hide.
  await openFreshMedia(false, 'Explicit hide despite opt-in', {revisit: true});
  assert.match(await card(fixture.neighborSender, 'card.querySelector("[data-mail-image-status]").textContent'),
    /изображения скрыты/i, 'Fresh body hydration respects the explicit per-message hide');
  assert(requests.every(({method}) => method === 'GET'), 'MOVE availability was checked without any write');
}
