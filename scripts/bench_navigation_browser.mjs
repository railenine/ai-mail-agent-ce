import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {mkdtemp, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';

class DeadlineExceeded extends Error {}

export async function startBrowser(chrome, fixturePort, viewport, timeout) {
  const base = join(tmpdir(), 'opencode');
  const profile = await mkdtemp(join(existsSync(base) ? base : tmpdir(), 'workspace-navigation-'));
  let child, socket, exit;
  async function close() {
    socket?.close();
    child?.kill();
    if (exit) await exit;
    await rm(profile, {recursive: true, force: true, maxRetries: 8, retryDelay: 100});
  }
  try {
    const env = Object.fromEntries([
      'PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE',
      'LOCALAPPDATA', 'APPDATA', 'ProgramFiles', 'ProgramFiles(x86)', 'LANG', 'LC_ALL', 'XDG_RUNTIME_DIR',
    ].filter(key => process.env[key] !== undefined).map(key => [key, process.env[key]]));
    child = spawn(chrome, [
      '--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
      '--disable-sync', '--disable-component-update', '--disable-extensions', '--remote-debugging-port=0',
      '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
      `--proxy-bypass-list=<-loopback>;127.0.0.1:${fixturePort}`,
      `--user-data-dir=${profile}`, 'about:blank',
    ], {env, stdio: ['ignore', 'ignore', 'pipe']});
    exit = Promise.race([once(child, 'exit'), once(child, 'error')]).catch(() => {});
    const debuggerAddress = new Promise(resolve => {
      let tail = '';
      const onData = chunk => {
        tail = (tail + chunk).slice(-4096);
        const match = tail.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[a-f0-9-]+)/);
        if (match) {
          child.stderr.off('data', onData);
          child.stderr.resume();
          resolve(match[1]);
        }
      };
      child.stderr.on('data', onData);
    });
    // A cold Chrome profile on a shared runner can take longer than a page
    // interaction. Keep the fixture and navigation deadlines independent.
    const address = await Promise.race([debuggerAddress, exit, delay(30000, undefined, {ref: false})]);
    if (typeof address !== 'string') {
      const reason = Array.isArray(address)
        ? 'process exited (' + (address[1] || address[0]) + ')'
        : 'startup timed out after 30s';
      throw Error('Chromium did not start DevTools: ' + reason);
    }
    socket = new WebSocket(address);
    await once(socket, 'open', {signal: AbortSignal.timeout(8000)});
    let id = 0;
    const pending = new Map(), listeners = new Map();
    socket.onmessage = ({data}) => {
      const reply = JSON.parse(data);
      if (reply.id) pending.get(reply.id)?.(reply);
      else listeners.get(reply.sessionId)?.(reply);
    };
    async function send(method, params = {}, sessionId, deadline) {
      const budget = deadline === undefined ? timeout + 5000 : deadline - performance.now();
      if (budget <= 0) throw new DeadlineExceeded();
      const key = ++id;
      let timer;
      try {
        const reply = await new Promise((resolve, reject) => {
          pending.set(key, resolve);
          timer = setTimeout(() => reject(deadline === undefined ? Error('DevTools command timeout')
            : new DeadlineExceeded()), Math.ceil(budget));
          socket.send(JSON.stringify({id: key, method, params, sessionId}));
        });
        if (deadline !== undefined && performance.now() >= deadline) throw new DeadlineExceeded();
        if (reply.error) throw Error('DevTools command failed');
        return reply.result;
      } finally {
        clearTimeout(timer);
        pending.delete(key);
      }
    }
    async function page() {
      const {browserContextId} = await send('Target.createBrowserContext');
      let sessionId;
      const finish = async () => {
        listeners.delete(sessionId);
        await send('Target.disposeBrowserContext', {browserContextId});
      };
      try {
        const {targetId} = await send('Target.createTarget', {url: 'about:blank', browserContextId});
        ({sessionId} = await send('Target.attachToTarget', {targetId, flatten: true}));
        const command = (method, params, deadline) => send(method, params, sessionId, deadline);
        const counts = {runtimeExceptions: 0, blockedHttpDestinations: 0};
        let origin;
        listeners.set(sessionId, ({method, params}) => {
          if (method === 'Runtime.exceptionThrown') counts.runtimeExceptions++;
          if (method === 'Network.requestWillBeSent' && /^https?:/.test(params.request.url) &&
              new URL(params.request.url).origin !== origin) counts.blockedHttpDestinations++;
        });
        await command('Runtime.enable');
        await command('Page.enable');
        await command('Network.enable');
        await command('Network.setCacheDisabled', {cacheDisabled: true});
        await command('Emulation.setDeviceMetricsOverride', {...viewport, deviceScaleFactor: 1, mobile: false});
        async function evaluate(expression, deadline) {
          const {frameTree} = await command('Page.getFrameTree', {}, deadline);
          const {executionContextId} = await command('Page.createIsolatedWorld', {
            frameId: frameTree.frame.id, worldName: 'workspaceNavigationBenchmark',
          }, deadline);
          const result = await command('Runtime.evaluate', {
            contextId: executionContextId, expression, awaitPromise: true, returnByValue: true,
          }, deadline);
          if (result.exceptionDetails) throw Error('Browser probe failed');
          return result.result.value;
        }
        return {
          counts,
          command,
          inspect: evaluate,
          async navigate(url) {
            origin = new URL(url).origin;
            const result = await command('Page.navigate', {url});
            if (result.errorText) throw Error('Fixture navigation failed');
          },
          async initial(url, probeConfig) {
            origin = new URL(url).origin;
            await command('Page.addScriptToEvaluateOnNewDocument', {
              worldName: 'workspaceNavigationBenchmark',
              source: `(${installProbe})(${JSON.stringify({...probeConfig, timeout})}, ` +
                `${visibleText}, ${observeMilestones})`,
            });
            // The same budget covers waiting for the main document and retrieving
            // the browser's observation, which uses its own navigationStart clock.
            const deadline = performance.now() + timeout;
            try {
              const result = await command('Page.navigate', {url}, deadline);
              if (result.errorText) throw Error('Fixture navigation failed');
              return await evaluate('globalThis.workspaceNavigation.initial()', deadline);
            } catch (error) {
              if (error instanceof DeadlineExceeded) return {status: 'timeout'};
              throw error;
            }
          },
          evaluate: method => evaluate(`globalThis.workspaceNavigation.${method}()`),
          checkProbe: () => evaluate(`(${checkProbe})(${visibleText}, ${observeMilestones})`),
          close: finish,
        };
      } catch (error) {
        await finish();
        throw error;
      }
    }
    const {product} = await send('Browser.getVersion');
    return {page, close, product};
  } catch (error) {
    await close();
    throw error;
  }
}

// These helpers are serialized into Chromium and have no Node dependencies.
function visibleText(element) {
  if (!element?.checkVisibility({visibilityProperty: true, opacityProperty: true})) return false;
  const range = document.createRange();
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const textRects = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const first = node.data.search(/\S/u);
    if (first === -1) continue;
    range.setStart(node, first);
    range.setEnd(node, node.data.trimEnd().length);
    textRects.push(...[...range.getClientRects()].filter(rect => rect.width > 0 && rect.height > 0));
  }
  if (!textRects.length) return false;
  let left = 0, top = 0, right = document.documentElement.clientWidth, bottom = document.documentElement.clientHeight;
  for (let node = element; node && node !== document.documentElement; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
    const bounds = node.getBoundingClientRect();
    const x = bounds.left + node.clientLeft, y = bounds.top + node.clientTop;
    if (style.overflowX !== 'visible') {
      left = Math.max(left, x);
      right = Math.min(right, x + node.clientWidth);
    }
    if (style.overflowY !== 'visible') {
      top = Math.max(top, y);
      bottom = Math.min(bottom, y + node.clientHeight);
    }
  }
  return textRects.every(rect => {
    // A sliver in the viewport or a scroller is not readable. Allow less than
    // one CSS pixel of rounding at edges; check the interior for covering UI.
    if (rect.left < left - 0.75 || rect.right > right + 0.75 ||
        rect.top < top - 0.75 || rect.bottom > bottom + 0.75) return false;
    for (const x of [0.12, 0.5, 0.88]) {
      for (const y of [0.2, 0.5, 0.8]) {
        const topmost = document.elementFromPoint(rect.left + rect.width * x, rect.top + rect.height * y);
        if (!topmost || !(topmost === element || element.contains(topmost))) return false;
      }
    }
    return true;
  });
}

function observeMilestones(probes, start, timeout, state, action, now = () => performance.now()) {
  // Pending results share one action deadline. Confirmation must occur on the
  // immediately following rAF, and both checks must finish before the cutoff.
  const deadline = start + timeout;
  return new Promise(resolve => {
    const previous = probes.map(() => undefined), results = probes.map(() => undefined);
    let remaining = probes.length, frame, timer, lastFrameTime;
    const finish = () => {
      clearTimeout(timer);
      cancelAnimationFrame(frame);
      resolve(results.map(result => ({...(result ?? {status: 'timeout'}), loading: state.loading})));
    };
    const onDeadline = () => {
      const budget = deadline - now();
      if (budget > 0) timer = setTimeout(onDeadline, Math.ceil(budget));
      else finish();
    };
    const sample = frameTime => {
      const frameStartedAt = now();
      if (frameStartedAt >= deadline) return finish();
      if (lastFrameTime === frameTime) {
        frame = requestAnimationFrame(sample);
        return;
      }
      lastFrameTime = frameTime;
      for (let i = 0; i < probes.length; i++) {
        if (results[i]) continue;
        const status = probes[i]();
        if (now() >= deadline) return finish();
        if (status && status === previous[i]?.status) {
          results[i] = {status, ms: previous[i].at - start, confirmedMs: frameStartedAt - start};
          remaining--;
        } else previous[i] = status ? {status, at: frameStartedAt} : undefined;
      }
      if (remaining) frame = requestAnimationFrame(sample);
      else finish();
    };
    if (now() >= deadline) return finish();
    action?.();
    frame = requestAnimationFrame(sample);
    onDeadline();
  });
}

function installProbe({timeout, folderA, folderB, subjectA, subjectB, body, cards, partial}, visible, observe) {
  if (location.pathname !== '/') return;
  const q = selector => document.querySelector(selector);
  const statuses = {
    empty: 'Веток не найдено.',
    listError: 'Не удалось загрузить переписку.',
  };
  const folder = path => q(`[data-server-folder][title="${path}"]`);
  const firstSubject = () => q('#rows [data-thread] .subject');
  const initialState = {loading: false};
  const wide = () => !matchMedia('(max-width: 1000px)').matches;
  function watchLoading(root, state) {
    const observer = new MutationObserver(records => {
      for (const record of records) {
        if (record.target !== root()) continue;
        if ([...record.addedNodes].some(node => node.nodeType === 1 && node.matches('[aria-busy=true]'))) {
          state.loading = true;
        }
      }
    });
    observer.observe(document, {childList: true, subtree: true});
    return observer;
  }
  function listProbe(path, subject, state) {
    if (q('#rows [aria-busy=true]')) state.loading = true;
    if (folder(path)?.getAttribute('aria-pressed') !== 'true') return;
    const first = firstSubject(), status = q('#rows > .empty');
    if (first?.textContent === subject && visible(first)) return 'ok';
    if (!visible(status)) return;
    if (status.textContent === statuses.listError) return 'list_error';
    // The initial empty placeholder appears before the first request starts.
    if (state.loading && status.textContent === statuses.empty) return 'empty';
  }
  async function one(probe, start, state, action) {
    const [result] = await observe([probe], start, timeout, state, action);
    return result;
  }
  function selectFolder(path, subject) {
    if (!wide()) q('[data-pane-target="folders"]')?.click();
    const target = folder(path);
    if (!target || target.disabled) return {status: 'missing_control'};
    const state = {loading: false};
    return one(() => listProbe(path, subject, state), performance.now(), state, () => target.click());
  }
  const initialObserver = watchLoading(() => q('#rows'), initialState);
  const initial = one(() => listProbe(folderA, subjectA, initialState), 0, initialState)
    .finally(() => initialObserver.disconnect());
  globalThis.workspaceNavigation = {
    initial: () => initial,
    switchAway: () => selectFolder(folderB, subjectB),
    returnToFolder: () => selectFolder(folderA, subjectA),
    async openThread() {
      const target = firstSubject()?.closest('[data-thread]');
      if (!target) return [{status: 'missing_control'}, {status: 'missing_control'}];
      const start = performance.now(), state = {loading: false};
      const readerError = () => visible(q('#reader [data-action="retry"]')) ? 'detail_error' : undefined;
      const selected = () => target.getAttribute('aria-pressed') === 'true' &&
        q('#reader h1')?.textContent === subjectA;
      const firstCard = '#reader details.message[data-mail-index="0"]';
      // Both clients omit the redundant folder name for cards in the selected folder.
      const cardRole = i => i === 0 ? 'Письмо' : `Папка: ${folderB}`;
      const bodyReady = () => {
        if (!selected()) return;
        if (q('#reader [aria-busy=true]')) state.loading = true;
        if (readerError()) return 'detail_error';
        if (visible(q(`${firstCard} [data-mail-action="body-retry"]:not([hidden])`))) return 'body_error';
        const text = q(`${firstCard}[open] .letter-body`);
        if (text?.textContent === body &&
            q(`${firstCard} .msg-heading strong`)?.textContent === 'Fixture sender 1' &&
            q(`${firstCard} .msg-role`)?.textContent === cardRole(0) && visible(text)) return 'ok';
      };
      const historyReady = () => {
        if (!selected()) return;
        if (readerError()) return 'detail_error';
        if (q('#reader[data-representative-reader]')) {
          const label = q('#reader [data-history-label]')?.textContent;
          if (label !== (partial ? 'История может быть неполной.' : 'История загружена.')) return;
        } else {
          const partialNotice = q('#reader > .reader-inner > [data-history-incomplete]')?.textContent === 'История может быть неполной.';
          if (partialNotice !== partial) return;
        }
        const history = document.querySelectorAll('#reader details.message[data-mail-index]');
        if (history.length === cards && visible(history[0].querySelector('.msg-heading > strong')) &&
            [...history].every((card, i) => card.querySelector('.msg-heading strong')?.textContent ===
              `Fixture sender ${i + 1}` && card.querySelector('.msg-role')?.textContent ===
              cardRole(i))) return 'ok';
      };
      return observe([bodyReady, historyReady], start, timeout, state, () => target.click());
    },
  };
}

async function checkProbe(visible, observe) {
  document.body.innerHTML = '<div id="clip"><div id="text">Synthetic readable paragraph.</div></div><div id="cover"></div>';
  const text = document.querySelector('#text'), clip = document.querySelector('#clip'), cover = document.querySelector('#cover');
  clip.style.cssText = 'position:fixed;left:12px;top:12px;overflow:hidden';
  text.style.cssText = 'font:16px/24px sans-serif;white-space:nowrap';
  const checks = {fullyVisible: visible(text)};
  clip.style.height = '8px';
  checks.clippedVertically = !visible(text);
  clip.style.height = '';
  clip.style.width = '30px';
  checks.clippedHorizontally = !visible(text);
  clip.style.width = '';
  clip.style.left = '-200px';
  checks.offscreen = !visible(text);
  clip.style.left = '12px';
  cover.style.cssText = 'position:fixed;top:12px;left:12px;width:200px;height:24px;background:black;z-index:1';
  checks.occluded = !visible(text);
  cover.style.left = '500px';
  checks.uncoveredAgain = visible(text);
  text.style.opacity = '0';
  checks.invisible = !visible(text);
  const state = {loading: false};
  let frames = 0;
  const [stable] = await observe([() => { frames++; return 'ok'; }], performance.now(), 2000, state);
  checks.confirmedOnSecondFrame = stable.status === 'ok' && frames === 2 && stable.ms < stable.confirmedMs;
  frames = 0;
  const [transient] = await observe([() => ++frames === 1 ? 'ok' : undefined], performance.now(), 250, state);
  checks.transientRejected = transient.status === 'timeout' && frames >= 2;
  const [expired] = await observe([() => 'ok'], performance.now() - 100, 50, state);
  checks.expiredRejected = expired.status === 'timeout';
  let virtualNow = 0;
  frames = 0;
  const [early, late] = await observe([() => 'ok', () => {
    virtualNow = ++frames === 3 ? 1001 : frames;
    return frames >= 2 ? 'ok' : undefined;
  }], 0, 1000, state, undefined, () => virtualNow);
  checks.lateConfirmationRejected = early.status === 'ok' && late.status === 'timeout';
  return checks;
}
