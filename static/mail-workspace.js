  const icon = name => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
  const text = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[char]);
  const byId = id => document.getElementById(id);
  const linkedId = Number(/^\/mail\/thread\/(\d+)$/.exec(location.pathname)?.[1]);
  const outgoing = typeof mailCompose !== 'undefined' && mailCompose.outgoing;
  const isOutgoing = id => Boolean(outgoing && (id === 'archive-drafts' || id === 'outbox'));
  const folderList = [
    ['inbox', 'Входящие', 'inbox'], ['favorites', 'Избранное', 'star'], ['important', 'Важно', 'important'],
    ...(outgoing ? [['archive-drafts','Черновики архива','draft']] : []),
    ...(outgoing && mailCompose.queued ? [['outbox','Отложенные','outgoing']] : []),
    ['archive-trash', 'Корзина архива', 'trash'],
  ];
  let threads = [];
  let folder = linkedId ? 'linked' : 'inbox', filter = 'all', selected;
  let listRequest, listStatus = '', hasMore = false, serverFolder = null, catalogItems = [], offlineInbox = false;
  let backgroundListRequest, refreshAfterPage, nextPageTimer, listOffset = 0;
  function mergeThreadPage(page, append) {
    // A delivery between requests can shift the boundary by one or more
    // rows. Advance offsets by scanned rows, not by rendered unique rows.
    const result = append ? threads : [];
    const seen = new Set(result.map(t => t.id));
    for (const t of page) {
      if (seen.has(t.id)) continue;
      seen.add(t.id);
      result.push(t);
    }
    return result;
  }
  let agentFolders = [], agentFolder = null;
  let catalogByPath = new Map();
  let provisionalCatalog = false;
  let fileLibrary, directoryDesk;
  let readerAccountContext, representativeView, historyGeneration = 0;
  let explicitRead;
  let groupPageRequest;
  let mailSearch;
  let trashFolder;
  const trashPurgeDialog = byId('trashPurgeDialog');
  const outgoingFolder = () => isOutgoing(folder) && !serverFolder && !agentFolder && !mailSearch;
  const inArchiveTrash = () => folder === 'archive-trash' && !serverFolder && !agentFolder && !mailSearch;
  let savedSearches, mailCommands;
  const pendingReads = new Map();
  const failedReads = new Map();
  let refreshLiveReadList = false;
  const savedReads = new Map(), heldUnreadCounts = new Map();
  let readRevision = 0;
  const readerTextCache = new Map();
  const readerHistoryCache = new Map();
  const readerHistoryTTL = 120_000, readerHistoryByteLimit = 512 * 1024, readerHistoryEntryLimit = 3;
  let readerHistoryBytes = 0, readerHistoryDisconnected = false;
  const readerTextTTL = 120_000, readerTextByteLimit = 512 * 1024, readerTextEntryLimit = 24;
  let readerTextBytes = 0, readerTextExpiry, readerPageSuspended = false;
  let serverPage, moveEnabled = false, moveCatalogAvailable = false, mailDrag, moveDropTarget, movePending = false, moveNotice, moveSession;
  const mailDragType = 'application/x-workspace-mail-move';
  const liveFolderKey = 'workspace.liveFoldersAfterMove';
  const blockedMoveKey = 'workspace.uncertainMoveAnchors';
  const liveFolders = new Set();
  const archiveBeforeMove = new Map();
  let moveGeneration = 0;
  const blockedMoveSources = new Set();
  try {
    const paths = JSON.parse(sessionStorage.getItem(liveFolderKey) || '[]');
    if (Array.isArray(paths)) paths.filter(path => typeof path === 'string').forEach(path => liveFolders.add(path));
  } catch {}
  try {
    const sources = JSON.parse(sessionStorage.getItem(blockedMoveKey) || '[]');
    if (Array.isArray(sources)) sources.filter(source => typeof source === 'string').forEach(source => blockedMoveSources.add(source));
  } catch {}
  const collapsedKey = 'serverFoldersCollapsed';
  const agentCollapsedKey = 'agentFoldersCollapsed';
  const readerOrderKey = 'mailReaderOrder';
  let readerOrder = 'newest';
  try { if (localStorage.getItem(readerOrderKey) === 'oldest') readerOrder = 'oldest'; } catch {}
  let collapsedFolders = new Set();
  let collapsedAgentFolders = new Set();
  try { collapsedFolders = new Set(JSON.parse(localStorage.getItem(collapsedKey) || '[]')); } catch {}
  try { collapsedAgentFolders = new Set(JSON.parse(localStorage.getItem(agentCollapsedKey) || '[]')); } catch {}
  const hiddenByCollapse = item => {
    for (let up = catalogByPath.get(item.parent); up; up = catalogByPath.get(up.parent)) {
      if (collapsedFolders.has(up.path)) return true;
    }
    return false;
  };
  function setFolderCollapsed(path, collapsed) {
    if (collapsed) collapsedFolders.add(path); else collapsedFolders.delete(path);
    try { localStorage.setItem(collapsedKey, JSON.stringify([...collapsedFolders])); } catch {}
  }
  function setAgentFolderCollapsed(id, collapsed) {
    if (collapsed) collapsedAgentFolders.add(id); else collapsedAgentFolders.delete(id);
    try { localStorage.setItem(agentCollapsedKey, JSON.stringify([...collapsedAgentFolders])); } catch {}
  }
  const isInbox = item => item?.path.toUpperCase() === 'INBOX';
  let preferImap = false, archiveSelection;
  const folderArchiveReady = path => catalogByPath.get(path)?.archive_ready === true;
  const folderReadLiveOnly = path => !catalogByPath.get(path)?.archive_only &&
    (liveFolders.has(path) || preferImap || (moveEnabled && !folderArchiveReady(path)));
  const serverInbox = () => !offlineInbox && catalogItems.find(item => item.selectable && isInbox(item));
  let conversationTabs, tabReader, tabPosition, heldReader, personal, flagDesk, planner, selection, importantBadge;
  // A list selection is scoped to its folder. A displayed conversation may
  // outlive that list, even if the new folder happens to use the same UID.
  const browsingFolder = () => heldReader && selected === 'tab-reader';
  const current = () => browsingFolder() ? heldReader.thread :
    tabReader && tabReader.id === selected ? tabReader : threads.find(thread => thread.id === selected);
  const readerPage = thread => browsingFolder() && heldReader.thread === thread ? heldReader.page : serverPage;
  const folderName = () => mailSearch ? 'Результаты поиска' : folder === 'linked' ? 'Ветка по ссылке' : agentFolder?.name ?? serverFolder?.label ?? folderList.find(([id]) => id === folder)[1];
  const plural = n => `${n} ${{one: 'письмо', few: 'письма'}[pluralRules.select(n)] || 'писем'}`;
  const pluralRules = new Intl.PluralRules('ru');
  const dateFormat = new Intl.DateTimeFormat('ru', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'});
  const folderIcons = {inbox: 'inbox', sent: 'send', drafts: 'draft', trash: 'trash'};

  function localDate(value) {
    return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
  }

  function shortTime(value) {
    if (!value) return '';
    return dateFormat.format(localDate(value));
  }

  async function loadJSON(path, options, {readConflict = false, readBusy = false, readForbidden = false, readValidation = false} = {}) {
    const response = await fetch(path, options);
    if (!response.ok) {
      const error = Object.assign(new Error(`HTTP ${response.status}`), {status: response.status});
      if ((readConflict && response.status === 409) || (readBusy && response.status === 503) ||
          (readForbidden && response.status === 403) || (readValidation && response.status === 422)) {
        const payload = await response.json().catch(() => null);
        error.code = payload?.detail?.code;
        if (readValidation && response.status === 422 && typeof payload?.detail === 'string') {
          error.validation = payload.detail;
        }
        if (error.code === 'read_sync_busy') error.retryAfter = response.headers.get('Retry-After');
      }
      if (response.status === 401 || response.status === 403 && error.code !== 'move_disabled') {
        directoryDesk?.reset();
        fileLibrary?.reset();
        mailAssistant.clear();
        conversationTabs?.forgetReaders();
        flagDesk?.reset();
        planner?.reset();
        personal?.reset();
        evictReaderHistory();
      }
      throw error;
    }
    return response.json();
  }

  let archiveEnabled = false, searchTimer;
  const globalFavorites = () => ['favorites','important'].includes(folder) && !serverFolder && !agentFolder;
  function currentReadSource() {
    if (globalFavorites()) return preferImap ? 'server' : 'archive';
    const path = serverFolder?.path;
    return path && !serverFolder.archive_only && (folderReadLiveOnly(path) || !folderArchiveReady(path)) ? 'server' : 'archive';
  }
  function chooseFolderSource(value) {
    if (value === currentReadSource()) return;
    releaseHeldReader();
    conversationTabs?.detach();
    // A selected archive and the complete server mailbox have different
    // trees. Keep the current one usable until its replacement arrives.
    if (archiveSelection) return loadFolderCatalog(false, undefined, value);
    if (globalFavorites()) {
      preferImap = value === 'server';
      refreshImportant();
      paintCatalogUnread();
      selected = undefined;
      renderFolderTitle();
      return loadThreads();
    }
    if (value === 'server' && (!serverFolder || serverFolder.archive_only)) {
      const inbox = serverInbox();
      if (!inbox || inbox.archive_only) return;
      preferImap = true;
      return selectServerFolder(inbox);
    }
    if (!serverFolder || serverFolder.archive_only || !folderArchiveReady(serverFolder.path) ||
        liveFolders.has(serverFolder.path) || (value === 'server') === folderReadLiveOnly(serverFolder.path)) return;
    preferImap = value === 'server';
    paintCatalogUnread();
    reloadFolderSource();
  }
  byId('sourceSegments').addEventListener('click', event => {
    const option = event.target.closest('[data-read-source]');
    if (option) chooseFolderSource(option.dataset.readSource);
  });
  byId('sourcePicker').addEventListener('change', event => chooseFolderSource(event.target.value));

  function reloadFolderSource() {
    clearTimeout(searchTimer);
    stopRepresentative();
    mailViewing = undefined;
    void loadServerThreads(false, false, {reset: true});
  }

  function updateArchiveBadge(archive, unavailable = false) {
    const badge = byId('modeBadge');
    const state = unavailable ? 'error' : archive?.state ?? 'disabled';
    const labels = {ready: 'Архив синхронизирован', starting: 'Архив синхронизируется',
      error: 'Сбой синхронизации', disabled: 'Архив отключён'};
    const label = unavailable ? 'Статус архива недоступен' : labels[state];
    const count = archive?.folders_total ? `${archive.folders_archived}/${archive.folders_total} папок` : '';
    badge.dataset.state = state;
    if (badge.textContent !== label) badge.textContent = label;
    badge.title = archive ? [count,
      `${archive.messages_archived.toLocaleString('ru-RU')} писем в архиве`,
      archive.last_scan_at && `Последний проход ${new Date(archive.last_scan_at).toLocaleString('ru-RU')}`,
      archive.errors && `Ошибок за проход: ${archive.errors}`,
    ].filter(Boolean).join(' · ') : '';
  }

  let catalogRequest, unreadCatalog, needsAccountCatalog = false;
  const unreadCount = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  const catalogContext = value => typeof value === 'string' && value || undefined;

  function unreadField(item) {
    return !item.archive_only && (folderReadLiveOnly(item.path) || (item.selectable && !folderArchiveReady(item.path)))
      ? 'imap_unread_count' : 'unread_count';
  }

  function folderCounts(item) {
    return {unread_count: unreadCount(item.unread_count),
      imap_unread_count: unreadCount(Object.hasOwn(item, 'imap_unread_count') ? item.imap_unread_count : item.unread_count)};
  }

  function displayCount(item, field) {
    const hold = heldUnreadCounts.get(JSON.stringify([item.path, field]));
    return hold && (hold.writes || (item.readStamp ?? 0) < hold.revision) ? hold.value : item[field];
  }

  function updateUnreadTotals() {
    for (const item of catalogItems) item.unread_total = item.selectable ? displayCount(item, unreadField(item)) : 0;
    for (const item of catalogItems) {
      if (!item.selectable) continue;
      for (let up = catalogByPath.get(item.parent); up; up = catalogByPath.get(up.parent)) {
        // A subtree badge uses its parent's source, including for archive-only children.
        const field = unreadField(up);
        if (field === 'imap_unread_count' && item.archive_only) continue;
        const count = displayCount(item, field);
        up.unread_total = count === null || up.unread_total === null ? null : unreadCount(up.unread_total + count);
      }
    }
  }

  function sameUnreadCatalog(base, full) {
    const fields = ['delimiter', 'kind', 'selectable', 'move_target'];
    const seen = new Set();
    const folders = new Map(base.folders.map(item => [item.path, item]));
    return full?.unread_deferred === false && full.catalog_context === base.catalog_context &&
      full.reader_account_context === base.reader_account_context &&
      base.enabled === true && full.enabled === base.enabled && typeof base.move_enabled === 'boolean' &&
      full.move_enabled === base.move_enabled && full.account_key === base.account_key &&
      Array.isArray(full.folders) && full.folders.length === base.folders.length &&
      folders.size === base.folders.length && full.folders.every(next => {
        const item = folders.get(next?.path);
        if (!item || seen.has(item.path)) return false;
        seen.add(item.path);
        return typeof item.path === 'string' && item.path.length > 0 &&
          (item.delimiter === null || typeof item.delimiter === 'string') && typeof item.kind === 'string' &&
          typeof item.selectable === 'boolean' && typeof item.move_target === 'boolean' &&
          fields.every(key => next[key] === item[key]) &&
          [next.unread_count, next.imap_unread_count].every(count => count == null || unreadCount(count) !== null);
      });
  }

  function updateUnreadBadge(parent, count) {
    let badge = parent.querySelector('.counter');
    if (!count) {
      badge?.remove();
      return;
    }
    if (!badge) {
      badge = document.createElement('span');
      badge.className = 'counter';
      parent.append(badge);
    }
    if (badge.textContent !== String(count)) badge.textContent = String(count);
    const label = `${count} непрочитанных`;
    if (badge.getAttribute('aria-label') !== label) badge.setAttribute('aria-label', label);
  }

  function paintCatalogUnread() {
    updateUnreadTotals();
    byId('serverFolderList').querySelectorAll('[data-server-folder]').forEach(button => {
      updateUnreadBadge(button, catalogItems[button.dataset.serverFolder]?.unread_total);
    });
  }

  function clearCatalogUnread() {
    unreadCatalog = undefined;
    for (const item of catalogItems) item.unread_count = item.imap_unread_count = null;
    paintCatalogUnread();
  }

  function invalidateCatalogAccount(message) {
    needsAccountCatalog = true;
    moveCatalogAvailable = false;
    readerAccountContext = undefined;
    resetReaderAccountView();
    byId('catalogNote').textContent = message;
  }

  async function fetchCatalogUnread(request) {
    const read = () => fetch('/api/workspace/folders?unread=full&archive_first=' + !(archiveSelection && preferImap), {signal: request.signal, cache: 'no-store'});
    let response = await read();
    if (response.status === 503) {
      const error = await response.json();
      if (error?.detail?.code !== 'unread_busy' || request !== catalogRequest) return null;
      await new Promise(resolve => setTimeout(resolve, 750));
      if (request.signal.aborted || request !== catalogRequest) return null;
      response = await read();
    }
    if ([401, 403].includes(response.status)) throw Object.assign(Error('Unread access denied'), {status: response.status});
    return response.ok ? response.json() : null;
  }

  async function hydrateCatalogUnread(catalog, request, readerGeneration) {
    const readStamp = readRevision;
    const active = () => request === catalogRequest &&
      (readerGeneration === undefined || readerGeneration === historyGeneration);
    try {
      const full = await fetchCatalogUnread(request);
      if (!active() || full?.unread_deferred !== false) return;
      const observedAccount = catalogContext(full.reader_account_context);
      const observedCatalog = catalogContext(full.catalog_context);
      const disabled = full.enabled === false && full.move_enabled === false &&
        full.reader_account_context === null && full.catalog_context === null &&
        Array.isArray(full.folders) && full.folders.length === 0;
      if (disabled || (full.enabled === true && observedAccount && observedAccount !== readerAccountContext)) {
        invalidateCatalogAccount('Почтовый аккаунт изменился или недоступен. Обнови папки.');
        return;
      }
      if (full.enabled === true && observedCatalog && observedCatalog !== catalog.catalog_context) {
        clearCatalogUnread();
        return;
      }
      if (!sameUnreadCatalog(catalog, full)) return;
      for (const item of full.folders) Object.assign(catalogByPath.get(item.path), folderCounts(item), {readStamp});
      full.readStamp = readStamp;
      unreadCatalog = full;
      paintCatalogUnread();
    } catch (error) {
      if (active() && [401, 403].includes(error.status)) {
        invalidateCatalogAccount('Нет доступа к письмам.');
      }
      // Folder names and MOVE eligibility are already usable without unread counts.
    }
  }

  async function loadFolderCatalog(initial = false, readerGeneration, source, route) {
    const readStamp = readRevision;
    if (readerPageSuspended) return;
    catalogRequest?.abort();
    const request = new AbortController();
    catalogRequest = request;
    const deadline = setTimeout(() => request.abort(), 45000);
    const movesAtRequest = moveGeneration;
    const list = byId('serverFolderList');
    const note = byId('catalogNote');
    const refresh = byId('refreshCatalog');
    refresh.disabled = true;
    if (!list.children.length) note.textContent = 'Загружаем папки…';
    try {
      const live = Boolean(archiveSelection && (source ? source === 'server' : preferImap));
      const catalog = await loadJSON('/api/workspace/folders?unread=deferred&archive_first=' + !live, {
        signal: request.signal, cache: 'no-store',
      });
      if (request !== catalogRequest || (readerGeneration !== undefined && readerGeneration !== historyGeneration)) return;
      if (route && (!route.valid() || !catalog.folders.some(item => item.selectable && item.path === route.path))) return false;
      const nextReaderAccount = catalogContext(catalog.reader_account_context);
      const accountChanged = needsAccountCatalog || (nextReaderAccount !== readerAccountContext &&
        (readerAccountContext !== undefined || serverPage?.archived === false));
      needsAccountCatalog = false;
      if (accountChanged) resetReaderAccountView();
      readerAccountContext = nextReaderAccount;
      conversationTabs?.account(readerAccountContext);
      personal?.account(readerAccountContext);
      planner?.account(readerAccountContext);
      savedSearches?.account(readerAccountContext);
      if (typeof mailCompose !== "undefined") mailCompose.account?.(readerAccountContext);
      const previouslyEnabled = moveEnabled;
      const previouslyLive = serverFolder && folderReadLiveOnly(serverFolder.path);
      const previouslyReady = serverFolder && folderArchiveReady(serverFolder.path);
      if (live && !catalog.folders.some(item => item.selectable)) {
        note.textContent = 'На сервере нет доступных папок.';
        return false;
      }
      archiveSelection = catalog.archive_selection;
      if (archiveSelection) preferImap = live;
      archiveEnabled = Boolean(catalog.archive);
      for (const id of ['mailLibraryOpen','mailContactsOpen','mailProjectsOpen']) byId(id).hidden=!archiveEnabled;
      updateArchiveBadge(catalog.archive);
      // During a restart a persisted archive can lack all server metadata.
      // Keep the last confirmed tree only on a same-account background refresh.
      if (readerGeneration !== undefined && catalog.enabled && catalog.archive_provisional === true &&
          !accountChanged && nextReaderAccount && !provisionalCatalog && catalogItems.length) {
        moveCatalogAvailable = false;
        note.textContent = 'Сверяем папки с сервером…';
        return false;
      }
      provisionalCatalog = catalog.archive_provisional === true;
      const paths = new Set(catalog.folders.map(item => item.path));
      // Deferred LIST intentionally omits counts. Keep the last full result
      // only for exactly the same catalog and authenticated reader context.
      const previousUnread = !accountChanged && nextReaderAccount && catalog.unread_deferred === true &&
        typeof catalog.catalog_context === 'string' && catalog.catalog_context &&
        sameUnreadCatalog(catalog, unreadCatalog)
        ? new Map(unreadCatalog.folders.map(item => [item.path, item])) : null;
      if (!previousUnread) unreadCatalog = undefined;
      catalogItems = catalog.folders.map(item => {
        const parts = item.delimiter ? item.path.split(item.delimiter) : [item.path];
        const depth = parts.length > 1 && paths.has(parts.slice(0, -1).join(item.delimiter)) ? Math.min(parts.length - 1, 4) : 0;
        const label = isInbox(item) ? 'Входящие' : (depth && parts.at(-1) || item.path);
        const parent = depth ? parts.slice(0, -1).join(item.delimiter) : null;
        return {...item, depth, label, parent, readStamp: previousUnread ? unreadCatalog.readStamp : readStamp,
          ...folderCounts(previousUnread?.get(item.path) ?? item), has_children: false};
      });
      catalogByPath = new Map(catalogItems.map(item => [item.path, item]));
      document.dispatchEvent(new Event('mail-rule-folders'));
      // Only a catalog requested after the MOVE can retire its live-read guard.
      // A reopened tab has just the old path marker; wait for its next distinct full scan.
      if (movesAtRequest === moveGeneration && liveFolders.size) {
        let changed = false;
        for (const path of liveFolders) {
          const item = catalogByPath.get(path);
          if (item?.archive_ready === false) archiveBeforeMove.set(path, null);
          if (item?.archive_ready !== true || !Number.isFinite(Date.parse(item.archive_synced_at))) continue;
          if (!archiveBeforeMove.has(path)) archiveBeforeMove.set(path, item.archive_synced_at);
          if (archiveBeforeMove.get(path) === item.archive_synced_at) continue;
          liveFolders.delete(path);
          archiveBeforeMove.delete(path);
          changed = true;
        }
        if (changed) {
          try { sessionStorage.setItem(liveFolderKey, JSON.stringify([...liveFolders])); } catch {}
        }
      }
      for (const item of catalogItems) {
        const parent = catalogByPath.get(item.parent);
        if (parent) parent.has_children = true;
      }
      moveEnabled = catalog.move_enabled === true;
      moveCatalogAvailable = true;
      offlineInbox = false;
      note.textContent = !catalog.enabled ? 'IMAP отключён в настройках.' : catalog.folders.length ? ''
        : archiveSelection === 'deferred' ? 'Загрузка писем в архив отложена.'
        : archiveSelection ? 'Выбранные папки появятся после синхронизации.'
        : 'Сервер не вернул папок.';

      const inbox = serverInbox() || (archiveSelection && catalogItems.find(item => item.selectable));
      const active = catalogItems.find(item => item.selectable && item.path === serverFolder?.path);
      // A route will open its exact folder. Navigating here too would
      // detach a pending tab and briefly load the wrong folder.
      if (!route && source && globalFavorites()) {
        selected = undefined;
        void loadThreads();
      } else if (!route && active) {
        serverFolder = active;
        if (accountChanged || source) {
          void loadServerThreads(false, false, {reset: true});
        } else if (previouslyReady !== folderArchiveReady(active.path) && !liveFolders.has(active.path) &&
            !preferImap) {
          reloadFolderSource();
        } else if (representativeView && (moveEnabled !== previouslyEnabled ||
            previouslyLive !== folderReadLiveOnly(active.path))) {
          representativeView.thread.moveAnchor = null;
          clearRepresentativeMove(representativeView);
          cancelRepresentativeHistory(representativeView);
          void loadServerThreads(false, true, {readerGeneration: historyGeneration, refreshRepresentative: true});
        } else if (previouslyLive !== folderReadLiveOnly(active.path)) {
          clearTimeout(searchTimer);
          loadServerThreads(false, false, {reset: true});
        }
      } else if (!route && (source || !liveFolders.has(serverFolder?.path))) {
        // Do not switch a live-only view to a local copy if the folder disappears.
        if (inbox && (source || (!agentFolder && (serverFolder || folder === 'inbox')))) selectServerFolder(inbox);
        else if (serverFolder) selectAgentFolder('inbox');
        else if (accountChanged) void loadThreads();
      }
      renderFolders();
      renderServerFolders();
      renderFolderTitle();
      if (catalog.unread_deferred === true && typeof catalog.catalog_context === 'string' && catalog.catalog_context) {
        void hydrateCatalogUnread(catalog, request, readerGeneration);
      }
      return true;
    } catch (error) {
      if (request !== catalogRequest || (readerGeneration !== undefined && readerGeneration !== historyGeneration)) return;
      if ([401, 403].includes(error.status)) {
        readerAccountContext = undefined;
        resetReaderAccountView();
      }
      moveCatalogAvailable = false;
      updateArchiveBadge(null, true);
      note.textContent = list.children.length
        ? 'Не удалось обновить. Показан предыдущий список.'
        : 'Не удалось получить папки. Попробуй обновить.';
    } finally {
      clearTimeout(deadline);
      if (request === catalogRequest) {
        refresh.disabled = false;
        if (source) byId('sourcePicker').value = currentReadSource();
        syncMoveRows();
        if (initial && !listRequest) loadThreads();
      }
    }
  }

  function folderToggle(item, expanded, label) {
    if (!item.has_children) return '';
    const action = expanded ? 'Свернуть' : 'Развернуть';
    return `<button class="folder-toggle" type="button" aria-expanded="${expanded}"
      title="${action} подпапки" aria-label="${action} подпапки «${text(label)}»">${icon('chevron')}</button>`;
  }
  function folderMore(data, label) {
    return `<button class="tree-more" type="button" ${data} aria-controls="treeFolderMenu" aria-expanded="false"
      aria-label="Действия с папкой ${text(label)}" aria-haspopup="menu">${icon('more')}</button>`;
  }
  function folderRow(list, event) {
    const row = event.target.closest('li.server-folder');
    if (!row || row.parentElement !== list || event.target.closest('.tree-more')) return;
    return row.querySelector('.folder');
  }
  function focusToggle(list, selector) {
    list.querySelector(selector)?.closest('li')?.querySelector('.folder-toggle')?.focus({preventScroll:true});
  }

  let serverFolderMarkup;
  function renderServerFolders() {
    const conflicts = catalogItems.filter(item => item.folder_conflict);
    const conflictNotice = byId('folderConflictNotice');
    conflictNotice.hidden = !conflicts.length;
    const warning = conflicts.length ? `Письма из одноимённых папок IMAP временно не архивируются: ${conflicts.map(f => f.path).join(', ')}. Переименуй совпадающую папку на IMAP, чтобы возобновить синхронизацию.` : '';
    if (conflictNotice.textContent !== warning) conflictNotice.textContent = warning;
    const markup = catalogItems.map((item, index) => {
      if ((isInbox(item) && item !== serverInbox()) || hiddenByCollapse(item)) return '';
      const expanded = !collapsedFolders.has(item.path);
      const archiveOnly = item.archive_only && (!provisionalCatalog || item.archive_move_target);
      const glyph = archiveOnly ? 'archive' : Object.hasOwn(folderIcons, item.kind) ? folderIcons[item.kind] : (isInbox(item) ? 'inbox' : 'folder');
      return `
      <li class="server-folder" style="--depth:${item.depth}">
        ${folderToggle(item, expanded, item.path)}
        <button class="folder" type="button" data-server-folder="${index}" aria-pressed="${serverFolder?.path === item.path}"
          title="${text(item.path)}" ${item.selectable || item.has_children ? '' : 'disabled'}>
          ${icon(glyph)}<bdi>${text(item.label)}${item.folder_conflict ? '<small class="folder-conflict">Совпадает с папкой IMAP</small>' : ''}</bdi>
        </button>
        ${folderMore(`data-tree-path="${text(item.path)}"`, item.path)}
      </li>`;
    }).join('');
    if (serverFolderMarkup !== markup) {
      if (byId('serverFolderList').querySelector('.tree-more[aria-expanded=true]')) byId('treeFolderMenu').hidePopover();
      byId('serverFolderList').innerHTML = markup;
      serverFolderMarkup = markup;
    }
    paintCatalogUnread();
  }

  let serverOrderWarned = false;
  let folderCountRequest;
  const folderOrderMode = page => page.order_mode === 'server' ? 'server' : 'received';

  async function readServerFolder(path, q, offset, liveOnly, signal, orderMode, counts = 'deferred', representative = false, listFilter = 'all') {
    const params = new URLSearchParams({path, q, offset, counts});
    if (listFilter === 'important') params.set('important_only','true');
    if (listFilter === 'favorite') params.set('favorites_only', 'true');
    if (listFilter === 'unread') params.set('unread_only', 'true');
    if (liveOnly) params.set('live_only', 'true');
    else params.set('archive_first', 'true');
    if (orderMode === 'server') params.set('order_mode', 'server');
    if (representative) params.set('representative', 'body');
    const data = await loadJSON(`/api/workspace/folders/threads?${params}`, {
      signal, cache: liveOnly || representative || counts === 'full' ? 'no-store' : 'default',
    });
    if (liveOnly && data.archived !== false) throw new Error('Expected live folder');
    return data;
  }

  let trashOwner = {};
  function resetReaderAccountView(resetMoveReads = true) {
    directoryDesk?.reset();
    fileLibrary?.reset();
    trashOwner = {};
    for (const card of toastStack.querySelectorAll('[data-trash-result]')) closeNotification(card, true);
    conversationTabs?.reset();
    flagDesk?.reset();
    planner?.reset();
    personal?.reset();
    heldReader = tabReader = tabPosition = undefined;
    folderSettings.reset();
    filingFilters.reset();
    smartFiling.reset();
    if (treeMenu.matches(':popover-open')) treeMenu.hidePopover();
    if (mailSearch) {
      leaveSearch();
      serverFolder = agentFolder = null;
      filter = 'all';
      folder = linkedId ? 'linked' : 'inbox';
    }
    explicitRead = undefined;
    savedSearches?.reset();
    mailCommands?.clear();
    byId('unreadFromDialog').close();
    pendingReads.clear();
    failedReads.clear();
    refreshLiveReadList = false;
    hideReadHint();
    if (byId('folderReadDialog').open) byId('folderReadDialog').close();
    savedReads.clear();
    heldUnreadCounts.clear();
    mailAssistant.clear(resetMoveReads);
    pendingMarkWrites.clear();
    outgoing?.reset?.();
    leaveArchiveTrash();
    if (byId('messageTrashDialog').open) byId('messageTrashDialog').close();
    if (byId('archiveMoveDialog').open) byId('archiveMoveDialog').close();
    clearCatalogUnread();
    evictReaderHistory();
    evictReaderText();
    stopRepresentative();
    cancelFolderCounts();
    listRequest?.abort();
    threads.forEach(thread => thread.detailRequest?.controller.abort());
    clearTimeout(searchTimer);
    if (resetMoveReads) {
      preferImap = false;
      liveFolders.clear();
      archiveBeforeMove.clear();
      try { sessionStorage.removeItem(liveFolderKey); } catch {}
    }
    threads = [];
    serverPage = undefined;
    selected = mailViewing = undefined;
    hasMore = false;
    listStatus = 'loading';
    byId('folderWindow').hidden = true;
    renderList();
    renderReader();
  }

  function representativeSelector(item, page) {
    const {representative_uid: uid, body_binding: binding, body_context: context} = item;
    if (page.archived === false && imapMailNumber(page.uid_validity) && imapMailNumber(uid) && item.uids.includes(uid) &&
        typeof binding === 'string' && binding && typeof context === 'string' && context) {
      return {uid, binding, context, readBinding:item.read_binding};
    }
  }

  function deleteReaderText(key) {
    readerTextBytes -= readerTextCache.get(key)?.bytes ?? 0;
    readerTextCache.delete(key);
  }

  function evictReaderText(matches = () => true) {
    for (const [key, entry] of readerTextCache) if (matches(entry)) deleteReaderText(key);
    scheduleReaderTextExpiry();
  }

  function readerTextRemaining(entry) {
    return Math.min(entry.expires - performance.now(), entry.wallExpires - Date.now());
  }

  function scheduleReaderTextExpiry() {
    clearTimeout(readerTextExpiry);
    if (!readerTextCache.size) return;
    const remaining = Math.min(...Array.from(readerTextCache.values(), readerTextRemaining));
    readerTextExpiry = setTimeout(() => evictReaderText(entry => readerTextRemaining(entry) <= 0),
      Math.ceil(Math.max(0, remaining)));
  }

  function observeReaderEpoch(folder, epoch) {
    if (!imapMailNumber(epoch)) return;
    evictReaderText(entry => entry.folder === folder && entry.epoch !== epoch);
    evictReaderHistory(entry => entry.cards.some(card => card.folder === folder && card.epoch !== epoch));
  }

  function deleteReaderHistory(key) {
    readerHistoryBytes -= readerHistoryCache.get(key)?.bytes ?? 0;
    readerHistoryCache.delete(key);
  }

  function evictReaderHistory(matches = () => true) {
    for (const [key, entry] of readerHistoryCache) if (matches(entry)) deleteReaderHistory(key);
  }

  function readerHistoryKey(state) {
    const {thread, readerAccount, uid, context} = state;
    if (!readerAccount || readerAccount !== readerAccountContext || thread.readerAccount !== readerAccount ||
        thread.archived !== false || thread.readGeneration !== historyGeneration ||
        readerPageSuspended || readerHistoryDisconnected || movePending) return;
    const {path, uid_validity, uids} = thread.source;
    return JSON.stringify([readerAccount, path, uid_validity, uids, uid, context, historyGeneration]);
  }

  function reuseReaderHistory(state) {
    const key = readerHistoryKey(state);
    evictReaderHistory(entry => readerTextRemaining(entry) <= 0);
    const entry = readerHistoryCache.get(key);
    if (!entry) return;
    // LRU touch does not renew the TTL.
    readerHistoryCache.delete(key);
    readerHistoryCache.set(key, entry);
    return entry;
  }

  function rememberReaderHistory(state, data, representative) {
    const key = readerHistoryKey(state);
    if (!key) return;
    // An authoritative partial result also supersedes a previous complete snapshot.
    deleteReaderHistory(key);
    if (data.partial !== false) return;
    evictReaderHistory(entry => readerTextRemaining(entry) <= 0);
    const {path, uid_validity, uids} = state.thread.source;
    const locations = new Set(), epochs = new Map([[path, uid_validity]]), sourceUids = new Set();
    const header = value => typeof value === 'string' ? value : undefined;
    const recipients = value => Array.isArray(value) ? value.filter(item => typeof item === 'string') : undefined;
    const cards = [];
    const title = validThreadSubject(data.thread_subject);
    let bytes = 2 * (key.length + (title?.length ?? 0)) + 256;
    // Keep only the attachment indicator, never attachment data or action selectors.
    for (const item of data.messages) {
      const observed = item.mailbox_locations?.[0];
      const location = locationImageKey(observed);
      if (!location || observed.folder !== item.folder || observed.uid !== item.uid || locations.has(location) ||
          !header(item.body_context) || typeof item.sender !== 'string' ||
          (epochs.has(item.folder) && epochs.get(item.folder) !== observed.uid_validity)) return;
      locations.add(location);
      epochs.set(item.folder, observed.uid_validity);
      if (item.folder === path) sourceUids.add(String(item.uid));
      const card = {
        folder: item.folder, epoch: observed.uid_validity, uid: item.uid, context: item.body_context,
        sender: item.sender, subject: header(item.subject), to: recipients(item.to), cc: recipients(item.cc),
        received_at: header(item.received_at), sent_at: header(item.sent_at), unread: item.unread === true,
        has_attachments: item.has_attachments === true,
      };
      bytes += 2 * JSON.stringify(card).length + 384 + 48 * ((card.to?.length ?? 0) + (card.cc?.length ?? 0));
      if (bytes > readerHistoryByteLimit) return;
      cards.push(card);
    }
    if (!uids.split(',').every(uid => sourceUids.has(uid))) return;
    readerHistoryCache.set(key, {cards, title, bytes, selectedIndex: data.messages.indexOf(representative),
      expires: performance.now() + readerHistoryTTL,
      wallExpires: Date.now() + readerHistoryTTL});
    readerHistoryBytes += bytes;
    while (readerHistoryCache.size > readerHistoryEntryLimit || readerHistoryBytes > readerHistoryByteLimit) {
      deleteReaderHistory(readerHistoryCache.keys().next().value);
    }
  }

  // These are non-authorizing identities, not the X-Mail-Body-Binding selector.
  function readerTextKey(location, context) {
    if (!readerAccountContext || readerPageSuspended || movePending || !locationImageKey(location) ||
        typeof context !== 'string' || !context) return;
    return JSON.stringify([readerAccountContext, location.folder, location.uid_validity, location.uid, context]);
  }

  function reuseReaderText(location, context) {
    const key = readerTextKey(location, context);
    const entry = readerTextCache.get(key);
    if (!entry) return;
    deleteReaderText(key);
    if (readerTextRemaining(entry) <= 0) {
      scheduleReaderTextExpiry();
      return;
    }
    // LRU touch without revalidating or extending the original TTL.
    readerTextCache.set(key, entry);
    readerTextBytes += entry.bytes;
    return entry.body;
  }

  function rememberReaderText(item) {
    const location = item.mailbox_locations?.[0];
    const key = readerTextKey(location, item.body_context);
    // Header-only history cannot describe MIME capabilities, so rich or
    // truncated messages always get a fresh exact read on a new viewing.
    if (!key || !canViewMail() || !item.body_text.trim() || item.formatted || item.truncated ||
        !Array.isArray(item.attachments) || item.attachments.length || item.attachment_downloads?.length ||
        item.live_attachments?.length || item.pdf_previews?.length || item.manifest_binding || item.attachment_context) return;
    const bytes = 2 * (item.body_text.length + key.length + location.folder.length) + 128;
    if (bytes > readerTextByteLimit) return;
    deleteReaderText(key);
    readerTextCache.set(key, {body: item.body_text, folder: location.folder, epoch: location.uid_validity,
      bytes, expires: performance.now() + readerTextTTL, wallExpires: Date.now() + readerTextTTL});
    readerTextBytes += bytes;
    while (readerTextCache.size > readerTextEntryLimit || readerTextBytes > readerTextByteLimit) {
      deleteReaderText(readerTextCache.keys().next().value);
    }
    scheduleReaderTextExpiry();
  }

  const hasCountContext = page => page?.archived === false && imapMailNumber(page.uid_validity) &&
    ['received', 'server'].includes(page.order_mode) && typeof page.counts_context === 'string' && page.counts_context !== '';

  // Compare the whole page including group order and every UID inside each group.
  // A matching representative alone says nothing about the conversation membership.
  function sameCountPage(a, b) {
    return hasCountContext(a) && hasCountContext(b) && a.counts_context === b.counts_context &&
      a.uid_validity === b.uid_validity && a.account_key === b.account_key &&
      a.order_mode === b.order_mode && a.scanned === b.scanned &&
      Array.isArray(a.threads) && Array.isArray(b.threads) && a.threads.length === b.threads.length &&
      a.threads.every(({uids}, i) => Array.isArray(uids) && uids.length > 0 &&
        Array.isArray(b.threads[i]?.uids) && uids.length === b.threads[i].uids.length &&
        uids.every((uid, j) => imapMailNumber(uid) && uid === b.threads[i].uids[j]));
  }

  function cancelFolderCounts() {
    if (!folderCountRequest) return;
    const {request, segment} = folderCountRequest;
    folderCountRequest = undefined;
    // An interrupted page can still be displayed after appending a new one.
    segment.countAttempted = false;
    request.abort();
  }

  function countSegmentForView(page, newSegments) {
    const pending = segment => !segment.countAttempted && segment.rows.length > 0 &&
      segment.data.counts_deferred === true && hasCountContext(segment.data);
    const fallback = newSegments.findLast(pending);
    const candidates = page.segments.filter(pending);
    if (!candidates.length || (candidates.length === 1 && candidates[0] === fallback)) return fallback;
    const rows = byId('rows');
    const viewport = rows.getBoundingClientRect();
    if (!viewport.height || !viewport.width) return fallback;
    const pendingRows = new Map();
    for (const segment of candidates) for (const thread of segment.rows) pendingRows.set(thread, segment);
    const visible = visibleThreads();
    const rowNodes = rows.querySelectorAll('.thread');
    for (let i = 0; i < rowNodes.length; i++) {
      const segment = pendingRows.get(visible[i]);
      if (!segment) continue;
      const rect = rowNodes[i].getBoundingClientRect();
      if (rect.height && rect.bottom > viewport.top && rect.top < viewport.bottom) return segment;
    }
    return fallback;
  }

  async function hydrateFolderCounts(page, newSegments, isCurrent) {
    if (!isCurrent() || folderCountRequest) return;
    // One attempt per list load: prefer the visible pending page, including one
    // left pending before an append. Never drain the list of pending pages.
    const segment = countSegmentForView(page, newSegments);
    if (!segment) return;
    const request = new AbortController();
    const job = {request, segment};
    folderCountRequest = job;
    segment.countAttempted = true;
    const timeout = setTimeout(() => request.abort(), 15000);
    try {
      const {path, q, liveOnly} = page;
      const data = await readServerFolder(path, q, segment.offset, liveOnly, request.signal, segment.data.order_mode, 'full', false, page.filter);
      if (request.signal.aborted || job !== folderCountRequest || !isCurrent() ||
          serverPage !== page || data.counts_deferred !== false ||
          !sameCountPage(segment.data, data)) return;
      const changed = new Set();
      data.threads.forEach(({message_count: count, message_count_partial: partial}, i) => {
        const thread = segment.rows[i];
        if (!Number.isSafeInteger(count) || count <= 0 || typeof partial !== 'boolean' ||
            (count === thread.messageCount && partial === thread.messageCountPartial)) return;
        thread.messageCount = count;
        thread.messageCountPartial = partial;
        changed.add(thread);
      });
      if (!changed.size) return;
      // Touch only existing badges; keep scroll, focus, the selected reader and drag nodes intact.
      const visible = visibleThreads();
      byId('rows').querySelectorAll('.thread').forEach((row, i) => {
        const thread = visible[i];
        const badge = changed.has(thread) && row.querySelector('.msg-count');
        if (badge) badge.outerHTML = renderMessageCount(thread);
      });
    } catch {
      // Counts are optional; keep showing the page and any known counts.
    } finally {
      clearTimeout(timeout);
      if (folderCountRequest === job) folderCountRequest = undefined;
    }
  }

  function moveRestoreCount(page) {
    const rows = byId('rows');
    const viewport = rows.getBoundingClientRect();
    const needed = new Set([...rows.querySelectorAll('[data-thread]')].filter(row => {
      const rect = row.getBoundingClientRect();
      return rect.height && rect.bottom > viewport.top && rect.top < viewport.bottom;
    }).map(row => row.dataset.thread));
    needed.add(current()?.id);
    // Keep the addressable prefix through the viewport and the selected thread.
    // Entirely off-screen, unselected tail pages can be loaded again on demand.
    const segment = page?.segments.findLast(segment => segment.rows.some(row => needed.has(row.id)));
    return segment ? segment.offset + segment.data.scanned : 0;
  }

  let moveListRequest;
  // A new reply can replace both the list key and the representative. Only
  // follow a unique group that still contains the original local messages.
  function expandedFolderRow(previous, rows) {
    const archived = previous.archived;
    const members = archived ? previous.localArchiveIds ?? [previous.archiveAnchor]
      : previous.source.uids.split(',').filter(Boolean);
    if (!members.length || (archived && !members.includes(previous.archiveAnchor))) return;
    const candidates = rows.filter(row => {
      const next = archived ? row.localArchiveIds : row.source.uids.split(',');
      if (!next || next.length <= members.length) return false;
      const ids = new Set(next);
      return members.every(id => ids.has(id)) && (!archived || ids.has(row.archiveAnchor));
    });
    if (candidates.length === 1) return candidates[0];
  }

  async function loadServerThreads(append = false, quiet = false, {
    reset = false, notifyOrder = true, moveRefresh = false, readerGeneration, refreshRepresentative = false, returnTo,
  } = {}) {
    if (readerPageSuspended || needsAccountCatalog) return 'interrupted';
    if (append && moveListRequest && listRequest === moveListRequest) return 'interrupted';
    if (quiet && deferListRefresh()) return 'interrupted';
    cancelFolderCounts();
    listRequest?.abort();
    const request = new AbortController();
    listRequest = request;
    if (moveRefresh) moveListRequest = request;
    if (quiet) backgroundListRequest = request;
    const deadline = quiet && readerGeneration !== undefined ? setTimeout(() => request.abort(), 45000) : undefined;
    const path = serverFolder.path;
    const readerAccount = readerAccountContext;
    const readGeneration = historyGeneration;
    const initialLiveMode = folderReadLiveOnly(path);
    const readStamp = readRevision;
    // Revalidate the visible live letter even if only MOVE capability changed.
    const keepLive = !browsingFolder() && (append || quiet || moveRefresh) && (initialLiveMode || !folderArchiveReady(path)) &&
      representativeView?.thread && representativeView.thread === current();
    const liveOnly = Boolean(initialLiveMode || keepLive);
    const q = ''; // Header search has its own paginated message endpoint.
    const oldPage = serverPage?.path === path ? serverPage : null;
    const activeFilter = filter;
    const previous = oldPage?.q === q && oldPage.liveOnly === liveOnly && oldPage.filter === activeFilter ? oldPage : null;
    const restorePrevious = keepLive && oldPage?.archived === false ? oldPage : previous;
    const old = !browsingFolder() && current()?.source?.path === path ? current() : null;
    const previousCount = previous?.scanned ?? 0;
    append = append && !reset && previousCount > 0;
    const isCurrent = () => listRequest === request && !request.signal.aborted &&
      serverFolder?.path === path && filter === activeFilter && folderReadLiveOnly(path) === initialLiveMode &&
      (readerGeneration === undefined || readerGeneration === historyGeneration);
    if ((quiet || moveRefresh) && old?.detailMoveAccount) {
      old.detailMoveAccount = undefined;
      syncMoveRows();
    }
    if (!append && !quiet && !moveRefresh) {
      threads.forEach(thread => { if (thread !== heldReader?.thread) thread.detailRequest?.controller.abort(); });
      threads = [];
      serverPage = undefined;
      hasMore = false;
    }
    if (!quiet && !moveRefresh) {
      listStatus = append ? 'more' : 'loading';
      if (append) startListAppend();
      else {
        byId('folderWindow').hidden = true;
        renderList();
        if (!browsingFolder()) renderReader();
      }
    }
    try {
      const read = (offset, mode) => readServerFolder(path, q, offset, liveOnly, request.signal, mode, 'deferred', true, activeFilter);
      // Offsets are only compatible in the same account, backing store, epoch and order.
      const compatible = (a, b) => a && b && a.uid_validity === b.uid_validity &&
        a.archived === b.archived && a.account_key === b.account_key && a.counts_context === b.counts_context &&
        folderOrderMode(a) === folderOrderMode(b);
      const sameReadPage = (a, b) => keepLive
        ? a && b && a.uid_validity === b.uid_validity && a.archived === false && b.archived === false &&
          a.counts_context === b.counts_context && folderOrderMode(a) === folderOrderMode(b)
        : compatible(a, b);
      const offset = append ? previousCount : 0;
      const keepOrder = append || ((quiet || reset || moveRefresh || returnTo) &&
        (liveOnly || !folderArchiveReady(path) || restorePrevious?.archived === true));
      let data = await read(offset, keepOrder ? restorePrevious?.order_mode : undefined);
      let segments = [{offset, data}];
      if (!isCurrent()) return 'interrupted';
      if (append && !compatible(previous, data)) {
        append = false;
        threads.forEach(thread => { if (thread !== heldReader?.thread) thread.detailRequest?.controller.abort(); });
        threads = [];
        serverPage = undefined;
        hasMore = false;
        listStatus = 'loading';
        renderList();
        if (!browsingFolder()) renderReader();
        data = await read(0, folderOrderMode(data));
        if (!isCurrent()) return 'interrupted';
        segments = [{offset: 0, data}];
      }
      const restoreCount = moveRefresh ? moveRestoreCount(previous)
        : (quiet || reset || returnTo) ? restorePrevious?.scanned ?? 0 : 0;
      // After a cold start, reuse only the previous window size. Rebuild all
      // pages from offset zero, checking the new epoch between each pair.
      const warmingArchive = () => !append && quiet && previous?.provisional && !provisionalCatalog &&
        previous.archived && data.archived && previous.uid_validity === 0 && data.uid_validity > 0 &&
        readerAccount && readerAccount === readerAccountContext;
      while ((sameReadPage(restorePrevious, data) || warmingArchive()) &&
          data.has_more && data.scanned > 0 && data.scanned < restoreCount) {
        const page = await read(data.scanned, folderOrderMode(data));
        if (!isCurrent()) return 'interrupted';
        if (!compatible(page, data)) {
          data = await read(0, folderOrderMode(page));
          if (!isCurrent()) return 'interrupted';
          segments = [{offset: 0, data}];
          break;
        }
        segments.push({offset: data.scanned, data: page});
        data = {...data, scanned: data.scanned + page.scanned, has_more: page.has_more && page.scanned > 0};
      }
      const changedReadAccount = oldPage?.archived === false && data.archived === false &&
        oldPage.counts_context && data.counts_context && oldPage.counts_context !== data.counts_context;
      if (changedReadAccount) {
        evictReaderText();
        evictReaderHistory();
      }
      for (const segment of segments) {
        // Matching local UID groups do not prove that cross-folder members
        // survived a new read. Start this snapshot from its fresh seed counts.
        segment.rows = segment.data.threads.map(item => ({
          id: item.archive_id ? `archive-${item.group_anchor_id ?? item.archive_id}` : `imap-${item.uids.at(-1)}`, subject: item.subject, sender: item.sender, time: shortTime(item.received_at),
          ...threadMarks(item), receivedAt: item.received_at,
          preview: item.body_preview ?? '', messageCount: item.message_count ?? item.uids.length,
          messageCountPartial: item.message_count == null || item.message_count_partial === true,
          archived: data.archived, archiveRevision: item.archive_revision, unread: item.unread, searchText: item.search_text,
          archiveAnchor: item.archive_id, localArchiveIds: item.archive_ids, unreadUid: item.unread_uid, shownUid: item.shown_uid,
          unreadArchiveIds: item.unread_archive_ids, readStamp,
          source: {path, uid_validity: data.uid_validity, uids: item.uids.join(',')}, messages: null,
          representative: representativeSelector(item, segment.data),
          readerAccount: changedReadAccount ? undefined : readerAccount, readGeneration,
          archiveMoveAnchor: data.archived === true && positiveMailId(item.archive_id)
            ? {email_id: item.archive_id, folder: path, archive_revision: item.archive_revision} : null,
          moveAnchor: moveEnabled && liveOnly && data.archived === false && imapMailNumber(data.uid_validity) &&
            imapMailNumber(item.uids.at(-1)) && typeof data.account_key === 'string' && data.account_key
            ? {folder: path, uid_validity: data.uid_validity, account_key: data.account_key,
              uid: imapMailNumber(item.representative_uid) && item.uids.includes(item.representative_uid)
                ? item.representative_uid : item.uids.at(-1)} : null,
        }));
      }
      const nextThreads = segments.flatMap(segment => segment.rows);
      if (data.archived === false) observeReaderEpoch(path, data.uid_validity);
      const openThread = browsingFolder() ? null : (quiet || append || moveRefresh) ? current() : old;
      const listScroll = moveRefresh && compatible(previous, data) ? byId('rows').scrollTop : undefined;
      threads = mergeThreadPage(nextThreads, append);
      const sameLiveAccount = oldPage?.archived !== false || data.archived !== false ||
        !oldPage.counts_context || oldPage.counts_context === data.counts_context;
      const detached = quiet && !!openThread && openThread===tabReader && sameLiveAccount &&
        (openThread.archived || openThread.source?.path !== path || openThread.source.uid_validity === data.uid_validity);
      let sameValidity = !detached && sameLiveAccount && !openThread?.refreshBeforeOpen && openThread?.source?.path === path &&
        openThread.source.uid_validity === data.uid_validity &&
        (!openThread.moveAnchor || !data.account_key || openThread.moveAnchor.account_key === data.account_key);
      // The next unread target may change, or the row may disappear altogether.
      // Preserve the reader after our write; a fresh row click uses the new target.
      const expanded = quiet && !append && previous && sameValidity &&
        openThread.archived === data.archived && openThread.readerAccount === readerAccount &&
        expandedFolderRow(openThread, nextThreads);
      const nextRow = nextThreads.find(t => t.id === openThread?.id);
      const keepReadLetter = !expanded && quiet && previous && sameValidity && activeFilter === 'unread' &&
        openThread.archived === data.archived && openThread.readInFilter && openThread.messages &&
        (!nextRow || ((data.archived || openThread.source.uids === nextRow.source.uids) &&
          (openThread.archiveAnchor !== nextRow.archiveAnchor || openThread.unreadUid !== nextRow.unreadUid)));
      if (keepReadLetter) {
        openThread.nextUnreadRow = nextRow;
        openThread.unread = Boolean(nextRow);
        if (nextRow) threads[threads.indexOf(nextRow)] = openThread;
        else threads.push(openThread);
      }
      if (!append && !keepReadLetter && representativeView && representativeView.thread === openThread) {
        const candidate = expanded || nextThreads.find(t => t.source.uids === openThread.source.uids);
        const expected = representativeView.listRepresentative ?? representativeView;
        // A matching row ID is not enough: it comes from the group's MOVE UID, not its representative.
        sameValidity = sameLiveAccount && openThread.source.uid_validity === data.uid_validity && data.archived === false;
        if (expanded && candidate.representative &&
            !openThread.source.uids.split(',').includes(String(candidate.representative.uid))) {
          // Keep the exact body already on screen. History will verify its
          // original UID and body context against the enlarged group.
          representativeView.listRepresentative = candidate.representative;
        } else if (!sameValidity ||
            candidate?.representative?.context !== expected.context ||
            candidate?.representative?.uid !== expected.uid) {
          stopRepresentative();
          mailViewing = undefined;
          sameValidity = false;
        }
      }
      const same = (quiet || (moveRefresh && previous?.account_key === data.account_key &&
        previous?.liveOnly && previous.archived === data.archived)) && sameValidity && openThread.archived === data.archived &&
        (expanded || threads.find(t => t.id === openThread.id && t.source.uids === openThread.source.uids));
      if (same && !keepReadLetter) {
        if (expanded) {
          selected = same.id;
          openThread.readInFilter = false;
          // A click awaiting the first body belongs to the old anchor, never
          // to a reply received while that request was in flight.
          if (explicitRead?.thread === openThread && !explicitRead.message) {
            if (openThread.archiveAnchor) explicitRead.archiveId ??= openThread.archiveAnchor;
            else if (!representativeView) explicitRead = undefined;
          }
          openThread.detailRequest?.controller.abort();
          openThread.detailRequest = undefined;
          if (groupPageRequest?.thread === openThread) {
            groupPageRequest.controller.abort();
            groupPageRequest = undefined;
          }
          if (representativeView?.thread === openThread) cancelRepresentativeHistory(representativeView);
        }
        const segment = segments.find(segment => segment.rows.includes(same));
        segment.rows[segment.rows.indexOf(same)] = threads[threads.indexOf(same)] =
          Object.assign(openThread, {...same, messages: openThread.messages, nextUnreadRow: undefined});
      }
      if (!append && !same && !detached && !browsingFolder()) {
        const priorUIDs = sameValidity ? new Set(openThread.source.uids.split(',').filter(Boolean)) : null;
        selected = priorUIDs && threads.find(t => t.id === openThread.id ||
          (!openThread.archiveAnchor && t.source.uids.split(',').some(uid => priorUIDs.has(uid))))?.id;
      }
      // A cold archive has no IMAP epoch. Reopen from a fresh row only by an
      // unambiguous archive ID, never by a UID or a cached message body.
      if (!selected && warmingArchive() && readerAccount === openThread?.readerAccount && openThread.source?.path === path &&
          !openThread.refreshBeforeOpen && positiveMailId(openThread.archiveAnchor)) {
        const matches = threads.filter(row => row.archiveAnchor === openThread.archiveAnchor ||
          row.localArchiveIds?.includes(openThread.archiveAnchor));
        if (matches.length === 1) selected = matches[0].id;
      }
      const scanned = (append ? previousCount : 0) + data.scanned;
      serverPage = {path, q, liveOnly, provisional: provisionalCatalog, filter: activeFilter, uid_validity: data.uid_validity, archived: data.archived,
        groupingApplied: data.grouping_applied,
        account_key: data.account_key, counts_context: data.counts_context, order_mode: folderOrderMode(data), scanned,
        segments: append ? previous.segments.concat(segments) : segments};
      hasMore = data.has_more && data.scanned > 0;
      const info = byId('folderWindow');
      info.textContent = `${data.archived ? 'Показано веток' : 'Показано писем'}: ${Math.min(data.total, scanned)} из ${data.total}. Поиск по темам и отправителям.`;
      if (data.archived && serverFolder.archive_synced_at && Number.isFinite(Date.parse(serverFolder.archive_synced_at))) {
        info.textContent += ` Архив обновлён ${dateFormat.format(localDate(serverFolder.archive_synced_at))}.`;
      }
      info.hidden = false;
      listStatus = '';
      if (notifyOrder && !serverOrderWarned && serverPage.order_mode === 'server') {
        serverOrderWarned = true;
        showToast('Письма в этой папке показаны в порядке сервера, а не по времени получения.', 'warning');
      }
      let detail;
      const resumed = browsingFolder() && reconnectReader();
      if (resumed || browsingFolder() || detached || ((append || keepReadLetter) && resumed !== false)) {
        renderList(append);
      } else if ((quiet || moveRefresh) && same) {
        if (expanded && representativeView?.thread === openThread) representativeView.selection = mailBodySelection(true);
        renderList();
        if (moveRefresh && openThread.detailRequest) {
          // A detail request started before this authoritative list may have
          // observed the pre-MOVE thread, even when the row UIDs did not change.
          openThread.detailRequest.controller.abort();
          openThread.detailRequest = undefined;
        }
        if (moveRefresh && representativeView?.thread === openThread) cancelRepresentativeHistory(representativeView);
        detail = openLiveThread(openThread, {
            quiet: true, readerGeneration,
            forceDetail: Boolean(expanded),
            forceHistory: Boolean(expanded) || moveRefresh || (refreshRepresentative && !representativeView?.historyError),
          });
      } else {
        detail = updateSelection();
      }
      if (returnTo) byId('rows').scrollTop = returnTo.scroll;
      if (moveRefresh) byId('rows').scrollTop = listScroll ?? 0;
      hydrateFolderCounts(serverPage, segments, isCurrent);
      conversationTabs?.observe(threads,true);
      // An ordinary SSE list reconcile must not wait for history transport:
      // another sync can supersede history even if its fetch ignores abort.
      if (reset || moveRefresh || (quiet && !representativeView && readerGeneration === undefined)) {
        const detailThread = current();
        if (await detail === 'failed' && isCurrent() && current() === detailThread && (reset || moveRefresh)) return 'failed';
      }
      return isCurrent() ? 'ok' : 'interrupted';
    } catch (error) {
      if (!isCurrent() || error.name === 'AbortError') return 'interrupted';
      if ([401, 403].includes(error.status)) {
        readerAccountContext = undefined;
        resetReaderAccountView();
        byId('catalogNote').textContent = 'Нет доступа к папкам.';
        return 'failed';
      }
      if (quiet) {
        const thread = current();
        if (thread) thread.detailMoveAccount = undefined;
        const state = representativeView;
        if (readerGeneration !== undefined && state && currentRepresentative(state) &&
            (state.attemptGeneration !== readerGeneration || refreshRepresentative) &&
            !state.historyRequest) {
          if (representativeHistoryLoading(state) || state.history?.snapshot) failRepresentativeHistory(state);
          else state.historyVerificationFailed = true;
        }
        syncMoveRows();
        byId('catalogNote').textContent = 'Не удалось обновить список веток.';
        return 'failed';
      }
      if (isInbox(serverFolder) && !append && !liveOnly) {
        offlineInbox = true;
        byId('catalogNote').textContent = 'Серверные «Входящие» недоступны. Показана локальная копия.';
        selectAgentFolder('inbox');
        return 'failed';
      }
      if (moveRefresh) {
        threads.forEach(thread => { if (thread !== heldReader?.thread) thread.detailRequest?.controller.abort(); });
        threads = [];
        serverPage = undefined;
        selected = undefined;
        hasMore = false;
        byId('folderWindow').hidden = true;
      }
      listStatus = 'error';
      renderList();
      if (!append && !browsingFolder()) renderReader();
      return 'failed';
    } finally {
      clearTimeout(deadline);
      if (moveListRequest === request) moveListRequest = undefined;
      finishListPage(request);
    }
  }

  function leaveLinkedThread(navigation) {
    const thread = current();
    const fromTab = navigation === 'tab';
    const keep = navigation === 'browse' && conversationTabs?.browsing(thread);
    const page = readerPage(thread);
    const viewing = mailViewing;
    if (!fromTab && !keep) conversationTabs?.detach();
    if (mailSearch) leaveSearch(keep);
    if (keep) {
      // Retain only the original selection context, never the entire old list.
      heldReader = {thread, page:page && {path:page.path, uid_validity:page.uid_validity,
        counts_context:page.counts_context, liveOnly:page.liveOnly, account_key:page.account_key,
        archived:page.archived}};
      selected = 'tab-reader';
      mailViewing = viewing;
    } else {
      heldReader = tabReader = tabPosition = mailViewing = undefined;
      selected = undefined;
    }
    outgoing?.leave?.();
    leaveArchiveTrash();
    if (folder !== 'linked') return;
    if (!keep) thread?.detailRequest?.controller.abort();
    folder = 'inbox';
    history.replaceState(null, '', '/');
  }

  function favoriteThreadSource(item) {
    const importantEntry = folder === 'important';
    if (item.legacy_key) {
      if (importantEntry) return {id: `important-${item.anchor_id}`, importantEntry,
        legacyAnchor: item.anchor_id, legacyKey: item.legacy_key, archived: item.legacy_archived};
      // A legacy conversation has separate active and archived partitions.
      // Keep the row stable even if its starred anchor is later removed.
      return {id: `favorite-${item.legacy_key}-${item.legacy_archived}`,
        legacyKey: item.legacy_key, archived: item.legacy_archived};
    }
    const identity = preferImap ? JSON.stringify([item.folder, item.uid_validity, item.uid]) : item.anchor_id;
    return {id: `${importantEntry ? 'important' : 'favorite'}-${identity}`, importantEntry, archived: !preferImap, globalFavorite: true,
      archiveAnchor: item.anchor_id, archiveRevision: item.archive_revision, linked: !preferImap && !item.folder,
      source: item.folder ? {path: item.folder, uid_validity: item.uid_validity, uids: item.uid ? String(item.uid) : ''} : null};
  }

  async function loadThreads(append = false, quiet = false, options) {
    if (mailSearch) return quiet ? undefined : fetchSearchPage(append);
    if (outgoingFolder()) {
      if (!outgoing.is(folder)) {
        listRequest?.abort();
        stopRepresentative();
        threads.forEach(thread=>thread.detailRequest?.controller.abort());
        threads = [];
        serverPage = selected = explicitRead = undefined;
        hasMore = false;
        listStatus = '';
        byId('folderWindow').hidden = true;
        cancelFolderCounts();
        byId('rows').scrollTop = 0;
        outgoing.load(folder);
        renderList();
        renderReader();
      } else if (!quiet) outgoing.edited();
      return;
    }
    if (inArchiveTrash()) return loadTrashFolder(append, quiet);
    if (folder === 'linked') {
      // A mailbox event does not identify this archive conversation. The link opens a
      // snapshot; explicit refresh and filing actions re-read the complete group.
      if (quiet && current()) return;
      let thread = current();
      if (!thread) {
        thread = {id: 'linked-' + linkedId, archiveAnchor: linkedId, linked: true, archived: true,
          subject: 'Ветка по ссылке', sender: '', preview: '', time: '', messages: null};
        threads = [thread];
        selected = thread.id;
        explicitRead = {thread, archiveId: linkedId};
      }
      listStatus = '';
      renderList();
      return openLiveThread(thread, {quiet: quiet || Boolean(thread.messages)});
    }
    if (agentFolder) return loadAgentThreads(append, quiet, options);
    if (serverFolder) return loadServerThreads(append, quiet, options);
    cancelFolderCounts();
    listRequest?.abort();
    const request = new AbortController();
    listRequest = request;
    if (quiet) backgroundListRequest = request;
    if (!quiet) listStatus = append ? 'more' : 'loading';
    byId('folderWindow').hidden = folder !== 'inbox';
    if (folder === 'inbox') {
      byId('folderWindow').textContent = 'Локальная копия: только письма, уже импортированные агентом.';
    }
    if (!append && !quiet) {
      threads = [];
      hasMore = false;
      listOffset = 0;
    }
    if (append) startListAppend();
    else if (!quiet) renderList();
    if (!append && !quiet && !browsingFolder()) renderReader();
    const favorites = globalFavorites();
    const endpoint = favorites ? '/api/workspace/' + folder : '/api/workspace/threads';
    const params = new URLSearchParams({
      unread: filter === 'unread', q: '',
      offset: append ? listOffset : 0,
    });
    if (favorites) {
      params.set('limit', '50');
      if (preferImap) params.set('live_only', 'true');
    } else params.set('archived', String(folder === 'archive'));
    try {
      if (!favorites && filter === 'favorite') params.set('favorites_only', 'true');
      const data = await loadJSON(`${endpoint}?${params}`, {signal: request.signal});
      if (listRequest !== request) return;
      const restoreCount = quiet ? listOffset : options?.returnTo?.listOffset ?? 0;
      while (data.has_more && data.threads.length && data.threads.length < restoreCount) {
        params.set('offset', data.threads.length);
        const page = await loadJSON(`${endpoint}?${params}`, {signal: request.signal});
        if (listRequest !== request) return;
        data.threads.push(...page.threads);
        data.has_more = page.has_more && page.threads.length > 0;
      }
      const old = current();
      listOffset = (append ? listOffset : 0) + data.threads.length;
      threads = mergeThreadPage(data.threads.map(item => ({
        ...(favorites ? favoriteThreadSource(item) : {id: item.key, archived: params.get('archived')}),
        subject: item.subject, sender: item.sender, time: shortTime(item.received_at),
        ...threadMarks(item), preview: item.preview, messageCount: item.message_count, unread: item.unread, messages: null,
      })), append);
      hasMore = data.has_more && data.threads.length > 0;
      listStatus = '';
      if (browsingFolder() || (quiet && old && old===tabReader)) { renderList(append); return; }
      const same = quiet && old && current()?.messageCount === old.messageCount && old.id === current()?.id;
      if (same) threads[threads.indexOf(current())] = Object.assign(old, {...current(), messages: old.messages});
      if (!current()) selected = threads[0]?.id;
      renderList(append);
      if (same) await openLiveThread(old, {quiet: true});
      else if (!append && !same) openLiveThread(current());
    } catch (error) {
      if (listRequest !== request || error.name === 'AbortError') return;
      listStatus = 'error';
      renderList();
      if (!append && !browsingFolder()) renderReader();
    } finally {
      finishListPage(request);
    }
  }

  async function loadAgentFolders() {
    try {
      agentFolders = await loadJSON('/api/workspace/agent-folders');
      document.dispatchEvent(new Event('mail-rule-folders'));
      byId('agentNote').textContent = '';
      if (agentFolder) agentFolder = agentFolders.find(item => item.id === agentFolder.id) ?? null;
    } catch {
      byId('agentNote').textContent = 'Не удалось загрузить папки по фильтру.';
    }
    renderAgentFolders();
  }

  function buildAgentTree() {
    const byId = new Map(agentFolders.map(item => [item.id, {...item, children: [], depth: 0, unread_total: 0, has_children: false}]));
    const roots = [];
    for (const item of byId.values()) {
      if (item.parent_id == null) roots.push(item);
      else byId.get(item.parent_id)?.children.push(item);
    }
    function walk(items, depth, prefix = "") {
      for (const item of items) {
        item.depth = depth;
        item.has_children = item.children.length > 0;
        item.path = prefix + item.name;
        walk(item.children, depth + 1, item.path + ' / ');
        item.unread_total = item.unread + item.children.reduce((sum, child) => sum + child.unread_total, 0);
      }
    }
    walk(roots, 0);
    function flatten(items) {
      return items.flatMap(item => [item, ...flatten(item.children)]);
    }
    return flatten(roots);
  }

  const hiddenByAgentCollapse = (item, tree) => {
    for (let parent = tree.find(f => f.id === item.parent_id); parent; parent = tree.find(f => f.id === parent.parent_id)) {
      if (collapsedAgentFolders.has(parent.id)) return true;
    }
    return false;
  };

  let agentFolderMarkup;
  function renderAgentFolders() {
    const tree = buildAgentTree();
    const markup = tree.map(item => {
      if (hiddenByAgentCollapse(item, tree)) return '';
      const expanded = !collapsedAgentFolders.has(item.id);
      const unread = item.unread_total;
      return `
      <li class="server-folder" style="--depth:${item.depth}">
        ${folderToggle(item, expanded, item.name)}
        <button class="folder" type="button" data-agent-folder="${item.id}" title="${text(item.path)}"
          aria-pressed="${agentFolder?.id === item.id}">
          ${icon('filter')}<bdi>${text(item.name)}</bdi>${unread ? `<span class="counter" aria-label="${unread} непрочитанных">${unread}</span>` : ''}
        </button>
        ${folderMore(`data-tree-agent="${item.id}"`, item.name)}
      </li>`;
    }).join('');
    if (agentFolderMarkup !== markup) {
      if (byId('agentFolderList').querySelector('.tree-more[aria-expanded=true]')) byId('treeFolderMenu').hidePopover();
      byId('agentFolderList').innerHTML = markup;
      agentFolderMarkup = markup;
    }
  }

  function selectFolderOfAgent(item, navigation) {
    leaveLinkedThread(navigation);
    clearTimeout(searchTimer);
    agentFolder = item;
    serverFolder = null;
    filter = 'all';
    byId('search').value = '';
    syncMailList();
    renderFolders();
    renderServerFolders();
    renderAgentFolders();
    return loadAgentThreads();
  }

  async function loadAgentThreads(append = false, quiet = false, {returnTo} = {}) {
    cancelFolderCounts();
    listRequest?.abort();
    const request = new AbortController();
    listRequest = request;
    const target = agentFolder;
    if (quiet) backgroundListRequest = request;
    const loaded = listOffset;
    if (!append && !quiet) {
      threads = [];
      hasMore = false;
    }
    if (!quiet) {
      listStatus = append ? 'more' : 'loading';
      if (append) startListAppend();
      else {
        byId('folderWindow').hidden = true;
        renderList();
        if (!browsingFolder()) renderReader();
      }
    }
    try {
      const params = new URLSearchParams(quiet ? {offset: 0, limit: Math.min(Math.max(loaded, 50), 500)} : {offset: append ? loaded : 0});
      if (filter === 'important') params.set('important_only','true');
      if (filter === 'favorite') params.set('favorites_only', 'true');
      const data = await loadJSON(`/api/workspace/agent-folders/${target.id}/threads?${params}`, {signal: request.signal});
      if (listRequest !== request) return;
      const restoreCount = quiet ? loaded : returnTo?.listOffset ?? 0;
      while (data.has_more && data.threads.length && data.threads.length < restoreCount) {
        params.set('offset', data.threads.length);
        const page = await loadJSON(`/api/workspace/agent-folders/${target.id}/threads?${params}`, {signal: request.signal});
        if (listRequest !== request) return;
        data.threads.push(...page.threads);
        data.has_more = page.has_more && page.threads.length > 0;
      }
      const old = current();
      const next = data.threads.map(item => ({
        id: `agent-${item.anchor_id}`, subject: item.subject, sender: item.sender, time: shortTime(item.received_at),
        ...threadMarks(item), preview: '', messageCount: item.message_count, unread: item.unread, searchText: item.search_text,
        archived: false, messages: null,
        archiveRevision: typeof item.follow_up_revision === 'string' ? 'flags:' + item.follow_up_revision : undefined,
        agentSource: {folderId: target.id, anchorId: item.anchor_id},
      }));
      listOffset = (append ? loaded : 0) + next.length;
      threads = mergeThreadPage(next, append);
      hasMore = data.has_more && next.length > 0;
      const info = byId('folderWindow');
      info.textContent = `Показано веток: ${threads.length} из ${data.total}. Ветка показана целиком, у каждого письма указана его папка на сервере.`;
      info.hidden = false;
      listStatus = '';
      if (browsingFolder() || (quiet && old && old===tabReader)) { renderList(append); return; }
      const same = quiet && old && threads.find(t => t.id === old.id && t.messageCount === old.messageCount);
      if (same) threads[threads.indexOf(same)] = Object.assign(old, {...same, messages: old.messages});
      else if (quiet && old) selected = threads.some(t => t.id === old.id) ? old.id : undefined;
      if (append) renderList(true);
      else if (quiet && (same || !old)) {
        renderList();
        if (same && old.archiveRevision !== old.detailArchiveRevision) {
          await openLiveThread(old, {quiet: true});
        }
      }
      else updateSelection();
      if (returnTo) byId('rows').scrollTop = returnTo.scroll;
    } catch (error) {
      if (listRequest !== request || error.name === 'AbortError') return;
      if (quiet) { byId('agentNote').textContent = 'Не удалось обновить список веток.'; return; }
      listStatus = 'error';
      renderList();
    } finally {
      finishListPage(request);
    }
  }

  function validThreadSubject(subject) {
    return typeof subject === 'string' && subject.trim() ? subject : undefined;
  }

  function mailBodyFields(item, exactLocation) {
    // A verified body can supply bindings only for the physical card it read,
    // not for the selected list row or for an archive/image alias.
    const liveAttachmentFieldsMatch = !exactLocation ||
      attachmentLocationKey(exactLocation) === attachmentLocationKey(item.attachment_location);
    return {
      body: item.body_text, formatted: item.formatted, truncated: item.truncated,
      attachments: item.attachments, attachmentDownloads: item.attachment_downloads,
      liveAttachments: liveAttachmentFieldsMatch ? item.live_attachments : undefined,
      attachmentManifestBinding: liveAttachmentFieldsMatch ? item.manifest_binding : undefined,
      attachmentContext: liveAttachmentFieldsMatch ? item.attachment_context : undefined,
      attachmentLocation: liveAttachmentFieldsMatch ? item.attachment_location : undefined,
      attachmentExpiresAt: item.attachment_expires_at, attachmentServerTime: item.attachment_server_time,
      attachmentObservedAt: observeAttachmentTime(),
    };
  }

  function detailMessage(item, source, grouped, moveAccount) {
    const {imageKeys, stableImageKey} = mailImageKeys(item, source);
    const bodyBinding = source && typeof item.body_binding === 'string' && item.body_binding || undefined;
    const observed = item.observed_location ?? item.mailbox_locations?.[0];
    return {
      id: item.id, sender: item.sender, initials: item.sender.trim().split(/\s+/).slice(0, 2).map(word => word[0]).join('').toUpperCase(),
      to: item.to, cc: item.cc, subject: item.subject, hasAttachments: item.has_attachments === true,
      viewingKey: imageKeys[0], imageKeys, stableImageKey, imageIdentityUnavailable: item.image_identity_unavailable === true,
      date: item.sent_at || item.received_at ? dateFormat.format(localDate(item.sent_at || item.received_at)) : '',
      unread: item.unread, archiveId: item.archive_id, originalAvailable: item.original_available,
      messageId: item.message_id,
      copyFolders: [...new Set([item.folder, ...(item.mailbox_locations || []).map(location => location.folder)].filter(Boolean))],
      sortDate: item.sent_at || item.received_at || '',
      readBinding: item.read_binding, readSyncPending: item.read_sync_pending === true,
      folderAnchor: Boolean(source && item.archive_id && item.mailbox_locations?.some(location =>
        location.folder === source.path && location.uid_validity === source.uid_validity &&
        String(location.uid) === source.uids.split(',', 1)[0])),
      moveAnchor: checkedMessageMoveAnchor(item.move_anchor, moveAccount, source),
      reportedFolder: item.folder,
      detachedFolder: item.archive_folder_detached === true || Boolean(item.archive_id && item.folder && !imapMailNumber(item.uid)),
      // Grouped detail must identify an archived original explicitly; live image aliases are not download IDs.
      hasArchiveSource: item.has_archive_source ?? Boolean(item.archive_id),
      attachmentEmailId: item.archive_id ?? (!grouped ? item.id : undefined),
      followUp: item.follow_up, isImportant: item.is_important, isFavorite: item.is_favorite,
      bodyBinding, bodyContext: typeof item.body_context === 'string' && item.body_context || undefined,
      bodyLocation: observed?.uid === item.uid && observed?.folder === item.folder ? locationImageKey(observed) : undefined,
      bodyEpoch: observed?.uid_validity,
      bodyUid: item.uid,
      ...(!bodyBinding && mailBodyFields(item, item.body_context ? observed : undefined)),
      folder: item.folder && item.folder !== source?.path
        ? (catalogItems.find(folder => folder.path === item.folder)?.label || item.folder) : '',
    };
  }

  // A list/search hit already identifies one physical message. Fetch it without
  // waiting for cross-folder grouping, MIME conversion and the rest of the bodies.
  async function loadPriorityLetter(thread, request, isCurrent) {
    const {source, agentSource, searchHit:hit} = thread;
    const live = request.liveOnly;
    const id = agentSource?.anchorId ?? thread.archiveAnchor;
    if (live ? !hit?.uid : !positiveMailId(id)) return;
    const params = live ? {path:hit.folder, uid_validity:hit.uid_validity, uid:hit.uid}
      : {email_id:id, ...(source?.path && {path:source.path})};
    const controller = request.priority = new AbortController();
    try {
      const data = await loadJSON('/api/workspace/search/message?' + new URLSearchParams(params),
        {signal:controller.signal, cache:'no-store', priority:'high'});
      if (!isCurrent() || controller.signal.aborted || thread.messages ||
          explicitRead?.thread !== thread || !canViewMail() || data.messages?.length !== 1) return;
      const item = data.messages[0], observed = item.observed_location;
      if (live ? observed?.folder !== hit.folder || observed.uid_validity !== hit.uid_validity ||
          observed.uid !== hit.uid || item.folder !== hit.folder || item.uid !== hit.uid || !item.read_binding :
          item.archive_id !== id || (source?.path && item.folder !== source.path)) return;
      if (item.body_binding || typeof item.body_text !== 'string') return;
      // In an unread-only folder the latest anchor might itself be read.
      // Let the history resolve the intended unread sibling in that case.
      if (filter === 'unread' && serverFolder && !item.unread && !hit) return;
      const message = detailMessage(item, source, true);
      message.folderAnchor = true;
      if (live) message.bodyHydrated = true;
      if (hit && thread.searchReceipt === operationKey(thread, message)) message.unread = false;
      promoteMailImageBlock(message);
      request.letter = message;
      thread.messages = [message];
      thread.loadingHistory = true;
      finishReaderBody(thread, 'Письмо загружено.');
      renderReader();
    } catch (error) {
      // The full conversation remains the fallback if the fast path is unavailable.
      if (isCurrent() && [401,403].includes(error.status)) invalidateCatalogAccount('Нет доступа к письмам.');
    }
  }

  async function openLiveThread(thread, {quiet = false, forceHistory = false, readerGeneration, forceDetail = false} = {}) {
    if (representativeView && representativeView.thread !== thread) stopRepresentative();
    if (!thread) { if (!quiet) renderReader(); return; }
    if (thread.refreshBeforeOpen) { renderReader(); return; }
    if (representativeView?.thread === thread) {
      const state = representativeView;
      if ((forceHistory && (readerGeneration === undefined || readerGeneration === historyGeneration)) ||
          (quiet && readerGeneration === historyGeneration &&
          state.attemptGeneration !== readerGeneration && (!state.historyError || state.history))) {
        return loadRepresentativeHistory(state);
      }
      if (!quiet) renderReader({keepScroll: true});
      return;
    }
    if (!thread.messages && thread.representative && current() === thread && mailBodySelection()) {
      return openRepresentative(thread);
    }
    const {archived, source, agentSource} = thread;
    const single = singleSearchResult(thread);
    const pageOrder = !single && !thread.linked && (agentSource || source && archived && thread.archiveAnchor) ? readerOrder : undefined;
    if (thread.groupPage?.cursor && thread.groupPage.order !== readerOrder) {
      thread.messages = thread.groupPage = null;
    }
    const liveOnly = thread.searchHit ? Boolean(source && !archived) : thread.globalFavorite ? !archived : Boolean(source && folderReadLiveOnly(source.path));
    const revision = agentSource ? thread.archiveRevision : source && archived === true && !liveOnly && folderArchiveReady(source.path) &&
      typeof thread.archiveRevision === 'string' && thread.archiveRevision || undefined;
    // A verified, already displayed archive detail survives quiet catalog/list polling.
    // The live reader still revalidates its header and attachment bindings.
    const refreshDetail = quiet && (forceDetail || (revision ? revision !== thread.detailArchiveRevision : !agentSource));
    const moveAccount = moveEnabled && liveOnly && archived === false ? liveMoveAccount(thread) : undefined;
    const pending = thread.detailRequest;
    if (!quiet) {
      thread.detailError = false;
      thread.tabError = undefined;
      renderReader();
    }
    if (pending && pending.archived === archived && pending.liveOnly === liveOnly && pending.revision === revision &&
        pending.moveAccount === moveAccount && pending.pageOrder === pageOrder &&
        (!pending.viewing || pending.viewing === mailViewing)) return;
    pending?.controller.abort();
    if (thread.messages && !thread.loadingHistory && !refreshDetail && (!revision || revision === thread.detailArchiveRevision) &&
        (!source || (thread.detailArchived === archived && thread.detailLiveOnly === liveOnly &&
        !(moveAccount && (quiet || thread.detailMoveAccount !== moveAccount))))) {
      thread.detailRequest = undefined;
      // Resume an interrupted continuation only for the reselected list entry.
      if (!quiet && thread.groupPage?.cursor && !thread.groupPage.error) void loadGroupPage();
      return;
    }
    const request = {archived, liveOnly, revision, moveAccount, pageOrder, markWrites: new Map(), viewing: refreshDetail ? mailViewing : undefined,
      controller: new AbortController()};
    if (refreshDetail) cancelMailBodyRequests(true);
    thread.detailRequest = request;
    request.readStamp = readRevision;
    if (thread.loadingHistory && thread.messages?.length === 1) {
      request.letter = thread.messages[0];
      thread.loadingHistory = true;
      renderReader({keepScroll:true});
    }
    request.controller.signal.addEventListener('abort', () => request.priority?.abort(), {once:true});
    thread.detailMoveAccount = undefined;
    syncMoveRows();
    if (!thread.messages && current() === thread) beginReaderBody(thread);
    const isCurrent = () => thread.detailRequest === request && !request.controller.signal.aborted &&
      thread.archived === archived && current() === thread && (!revision || revision === thread.archiveRevision) &&
      (!source || thread.searchHit || thread.globalFavorite || folderReadLiveOnly(source.path) === liveOnly) &&
       (!refreshDetail || request.viewing === mailViewing);
    try {
      if (!single && !thread.messages && !thread.legacyKey && explicitRead?.thread === thread &&
          (thread.searchHit || thread.linked || thread.importantEntry || thread.messageCount > 1 || thread.messageCountPartial)) {
        void loadPriorityLetter(thread, request, isCurrent);
      }
      const grouped = single || source || agentSource || thread.linked;
      const params = source && new URLSearchParams(source);
      const detailUrl = single ? null : agentSource
        ? `/api/workspace/agent-folders/${agentSource.folderId}/threads/${agentSource.anchorId}/messages?order=${pageOrder}`
        : pageOrder ? `/api/workspace/archive/thread?${new URLSearchParams({path:source.path, email_id:thread.archiveAnchor, order:pageOrder})}` : null;
      if (liveOnly) params.set('live_only', 'true');
      else if (source) params.set('archive_first', 'true');
      if (source && archived === false) params.set('layout', 'lazy');
      const data = await loadJSON(single
        ? searchMessageUrl(thread, liveOnly)
        : thread.linked
        ? thread.taskEntry ? `/api/workspace/flag-tasks/thread?email_id=${thread.archiveAnchor}`
          : `/api/workspace/archive/linked-thread?email_id=${thread.archiveAnchor}`
        : detailUrl
        ? detailUrl
        : source
        ? `/api/workspace/folders/messages?${params}`
        : `/api/workspace/threads/${encodeURIComponent(thread.legacyKey ?? thread.id)}?archived=${archived}`,
         {signal: request.controller.signal, cache: single || source || refreshDetail ? 'no-store' : 'default'});
      if (!isCurrent()) return;
      request.priority?.abort();
      const messages = grouped ? data.messages : data;
      if (single && (!Array.isArray(messages) || messages.length !== 1 ||
          (!liveOnly && source?.path && messages[0].folder !== source.path))) {
        throw Object.assign(new Error('Unexpected search message'), {status: 409});
      }
      const detailMoveAccount = moveAccount && liveMoveAccount(thread) === moveAccount ? moveAccount : undefined;
      const next = messages.map(item => {
        const message = detailMessage(item, source, grouped, detailMoveAccount);
        for (const [field, property] of [['follow_up', 'followUp'], ['is_favorite', 'isFavorite'], ['is_important','isImportant']]) {
          const key = markKey(message, field);
          if (request.markWrites.has(key)) message[property] = request.markWrites.get(key);
        }
        if (thread.searchHit) {
          const hit = thread.searchHit;
          const observed = item.observed_location;
          message.folderAnchor = liveOnly
            ? observed?.folder === hit.folder && observed.uid_validity === hit.uid_validity && observed.uid === hit.uid &&
              item.folder === hit.folder && item.uid === hit.uid
            : hit.archive_id === (item.archive_id ?? (!grouped ? item.id : undefined));
          // A conversation requested just after the single card can still
          // carry the pre-write flag. Only carry our own receipt for this hit.
          if (message.folderAnchor && thread.searchReceipt !== undefined &&
              thread.searchReceipt === operationKey(thread, message)) message.unread = false;
        } else if (thread.legacyAnchor) {
          message.folderAnchor = item.id === thread.legacyAnchor;
        } else if (thread.globalFavorite && liveOnly && source) {
          message.folderAnchor = item.folder===source.path && String(item.uid)===source.uids;
        } else if (thread.archiveAnchor) message.folderAnchor = thread.archiveAnchor === message.archiveId;
        else if (thread.unreadUid) message.folderAnchor = item.folder === source.path && item.uid === thread.unreadUid;
        if (request.letter) {
          const key = operationKey(thread, message);
          if (key === operationKey(thread, request.letter) &&
              (pendingReads.get(key)?.optimistic || savedReads.get(key) > request.readStamp)) message.unread = false;
        }
        return message;
      });
      if (thread.searchHit && !next.some(message => message.folderAnchor)) throw Object.assign(new Error(), {status: 404});
      // A detached or multiply filed archive copy can have a different first
      // mailbox alias in history. Its archive ID remains authoritative.
      if (request.letter && !next.some(message => liveOnly
        ? readIdentity(message) === readIdentity(request.letter)
        : message.archiveId === request.letter.archiveId)) {
        throw Object.assign(new Error('Selection changed'), {status:409});
      }
      const hadPriority = Boolean(thread.loadingHistory);
      thread.loadingHistory = false;
      next.forEach(promoteMailImageBlock);
      thread.groupPage = detailUrl && (data.page_order || data.next_cursor) ? {
        cursor:data.next_cursor, total:data.message_count, order:pageOrder, url:detailUrl,
      } : null;
      if (thread.groupPage) {
        const anchorId = agentSource?.anchorId ?? thread.archiveAnchor;
        for (const message of next) message.folderAnchor = message.archiveId === anchorId;
        next.sort(compareGroupMessages);
      }
      thread.partial = !single && grouped && data.partial;
      if (!grouped && messages[0]) thread.emailId = messages[0].id;
      thread.messages = refreshMailDetails(thread.messages, next, {freshOrder: Boolean(thread.groupPage || thread.linked || (source && archived))});
      // The indexed archive returns chronological history. Other live endpoints return newest first.
      thread.oldestFirst = Boolean(thread.linked || (source && archived && data.archive_revision));
      thread.detailArchived = archived;
      thread.detailCheckedAt = Date.now();
      thread.detailLiveOnly = liveOnly;
      thread.detailArchiveRevision = agentSource ? revision : revision && revision === data.archive_revision ? revision : undefined;
      thread.detailMoveAccount = detailMoveAccount;
      thread.detailError = false;
      const detailSubject = grouped ? data.thread_subject : messages.find(item => validThreadSubject(item.thread_subject))?.thread_subject;
      thread.detailThreadSubject = validThreadSubject(single ? messages[0].subject : detailSubject);
      if (thread.linked && !single && !thread.importantEntry) {
        const anchor = messages.find(item => item.archive_id === thread.archiveAnchor);
        thread.subject = thread.detailThreadSubject || anchor?.subject || 'Без темы';
        thread.sender = anchor?.sender || '';
        thread.time = anchor?.received_at ? shortTime(anchor.received_at) : '';
        thread.messageCount = messages.length;
        Object.assign(thread, threadMarks(data));
        thread.attachmentMessages = attachmentHeaders(messages);
        renderList();
      } else if (source && !archived && !thread.searchHit && !thread.importantEntry) {
        completeAttachmentList(thread, data);
      }
      renderReader({keepScroll: quiet || hadPriority, keepAnchor: hadPriority});
      if (thread.groupPage?.cursor) void loadGroupPage();
      finishReaderBody(thread, messages.length ? 'Письмо загружено.' : 'В этой переписке нет писем.');
    } catch (error) {
      if (isCurrent() && thread.loadingHistory &&
          (!error.status || error.status >= 500 || error.status === 429)) {
        // Keep the already verified body available through a transient history failure.
        thread.loadingHistory = 'retry';
        renderReader({keepScroll:true});
        return 'failed';
      }
      if (isCurrent() && thread.loadingHistory) {
        thread.loadingHistory = false;
        thread.messages = null;
        mailViewing = undefined;
      }
      if (isCurrent() && (thread.searchHit || request.letter) && [401, 403].includes(error.status)) {
        invalidateCatalogAccount('Нет доступа к письмам.');
        return 'failed';
      }
      if (isCurrent() && thread.linked && !thread.searchHit && [401, 403, 404].includes(error.status)) {
        thread.messages = null;
        thread.detailThreadSubject = thread.sender = thread.time = '';
        thread.subject = 'Ветка по ссылке';
        thread.messageCount = undefined;
        Object.assign(thread, threadMarks({}));
        renderList();
      }
      if (isCurrent() && !thread.messages) {
        thread.tabError = error.status;
        thread.detailError = thread.searchHit && [404, 409].includes(error.status) ? (thread.taskPreview ? 'Письмо недоступно. Обновите список задач.' : 'Письмо больше недоступно по этому адресу. Обнови поиск.') :
          thread.linked && error.status === 404 ? 'Письмо по этой ссылке недоступно в архиве.' :
          error.status === 409 ? 'Папка изменилась. Выбери «Обновить список» в меню папки.' : 'Не удалось загрузить письма.';
        renderReader();
        finishReaderBody(thread, thread.detailError);
        return 'failed';
      }
      return 'failed';
    } finally {
      request.priority?.abort();
      if (thread.detailRequest === request) {
        thread.detailRequest = undefined;
        syncMailBodyCards();
      }
    }
  }

  function stopRepresentative() {
    const state = representativeView;
    if (!state) return;
    representativeView = undefined;
    clearTimeout(state.statusTimer);
    cancelRepresentativeNoticeExit(state);
    state.bodyRequest?.abort();
    cancelRepresentativeHistory(state);
    // This is a read of the current row, not a cache across viewings.
    Object.assign(state.thread, {messages: null, detailMoveAccount: undefined, partial: false});
  }

  function cancelRepresentativeHistory(state) {
    const request = state.historyRequest;
    state.historyRequest = undefined;
    request?.abort();
  }

  function onRepresentativeSync() {
    historyGeneration++;
    evictReaderHistory();
    // Keep an already-visible placeholder in place while its request is invalidated.
    cancelMailBodyRequests(true);
    const state = representativeView;
    if (!state) return;
    cancelRepresentativeHistory(state);
    state.thread.detailMoveAccount = undefined;
    if (state.history?.snapshot) {
      state.showHistoryLoading = false;
      state.historyError = readerHistoryDisconnected;
      syncRepresentativeStatus(state);
    }
    syncMoveRows();
  }

  function clearRepresentativeMove(state) {
    const {thread, history} = state;
    thread.detailMoveAccount = undefined;
    thread.messages?.forEach(message => { message.moveAnchor = undefined; });
    if (history) {
      history.account = history.anchor = undefined;
      history.messages.forEach(message => { message.moveAnchor = undefined; });
    }
    syncMoveRows();
  }

  function invalidateRepresentative(state) {
    if (representativeView !== state) return;
    evictReaderHistory();
    evictReaderText();
    const {thread} = state;
    stopRepresentative();
    // Don't repeat the expired selector or guess another message from the UID group.
    thread.representative = undefined;
    thread.detailError = 'Письмо или почтовая папка изменились. Обнови список писем.';
    thread.refreshBeforeOpen = true;
    mailViewing = undefined;
    if (current() === thread) {
      renderReader();
      publishReaderLoad(readerBodyLive, thread.detailError);
    }
  }

  function currentRepresentative(state) {
    const expected = state.listRepresentative ?? state;
    return representativeView === state && current() === state.thread &&
      mailBodySelection(true) === state.selection && state.thread.representative?.context === expected.context &&
      state.thread.representative.uid === expected.uid;
  }

  function representativeLocation(state, item) {
    const observed = item?.mailbox_locations?.[0];
    const {path, uid_validity} = state.thread.source;
    return item?.folder === path && item.uid === state.uid && observed?.folder === path &&
      observed.uid === state.uid && observed.uid_validity === uid_validity;
  }

  function historyCardMoveAnchor(item, account, source) {
    const anchor = checkedMessageMoveAnchor(item.move_anchor, account, source);
    const observed = item.mailbox_locations?.[0];
    if (anchor && anchor.folder === item.folder && anchor.uid === item.uid &&
        observed?.folder === anchor.folder && observed.uid === anchor.uid && observed.uid_validity === anchor.uid_validity) {
      return anchor;
    }
  }

  function openRepresentative(thread) {
    thread.detailRequest?.controller.abort();
    thread.detailRequest = undefined;
    const state = representativeView = {
      ...thread.representative, thread, selection: mailBodySelection(true), title: thread.subject,
      sender: thread.sender,
      readerAccount: thread.readerAccount,
    };
    thread.detailError = false;
    thread.detailMoveAccount = undefined;
    const {path, uid_validity} = thread.source;
    const location = {folder: path, uid_validity, uid: state.uid};
    const snapshot = reuseReaderHistory(state);
    if (snapshot) {
      state.warmSnapshot = true;
      const readHeader = card => detailMessage({
        ...card, mailbox_locations: [{folder: card.folder, uid_validity: card.epoch, uid: card.uid}],
        body_context: card.context, image_identity_unavailable: true,
      }, thread.source, true);
      const headers = snapshot.cards.map(readHeader);
      const [selectedHeader] = headers.splice(snapshot.selectedIndex, 1);
      state.history = {generation: historyGeneration, snapshot: true, expires: snapshot.expires,
        wallExpires: snapshot.wallExpires, title: snapshot.title, partial: false,
        selectedIndex: snapshot.selectedIndex,
        messages: headers.map(message => Object.assign(message, {snapshotOnly: true, snapshotBodyPending: true}))};
      state.silentHistory = true;
      state.attemptGeneration = historyGeneration;
      const body = reuseReaderText(location, state.context);
      if (body !== undefined) {
        state.message = Object.assign(selectedHeader, {body, bodyHydrated: true, cachedText: true, snapshotOnly: true});
        state.cachedHeadersPending = true;
      }
      thread.messages = state.message ? [state.message] : [];
      applyRepresentativeHistory(state, false);
      if (!state.message) return loadRepresentativeBody(state);
      return;
    }
    // An append only proves its new rows, not the prior pages it leaves in place.
    const cached = thread.readerAccount === readerAccountContext && thread.readGeneration === historyGeneration
      ? reuseReaderText(location, state.context) : undefined;
    if (cached !== undefined) {
      // Display only current list metadata until the new history response
      // proves the headers and actions. The cache never retains either.
      const message = state.message = detailMessage({
        folder: path, uid: state.uid, mailbox_locations: [location],
        sender: thread.sender, subject: thread.subject, body_text: cached, body_context: state.context,
        has_attachments: thread.attachmentMessages?.some(item => item.uid === state.uid && item.folder === path),
        received_at: thread.receivedAt, unread: thread.unread, to: ['Уточняем…'],
      }, thread.source, true);
      Object.assign(message, {bodyHydrated: true, cachedText: true});
      state.cachedHeadersPending = true;
      thread.messages = [message];
      renderReader();
      void loadRepresentativeHistory(state);
      return;
    }
    // Start the exact PEEK before history discovery. Neither request waits for the other.
    const body = loadRepresentativeBody(state);
    void loadRepresentativeHistory(state);
    return body;
  }

  async function loadRepresentativeBody(state) {
    if (!currentRepresentative(state) || state.message || state.bodyTerminal || state.bodyRequest) return;
    const {thread} = state;
    const request = state.bodyRequest = new AbortController();
    state.bodyError = undefined;
    renderReader();
    beginReaderBody(state);
    try {
      const item = await loadJSON('/api/workspace/folders/message-body', {
        signal: request.signal, cache: 'no-store',
        headers: {'X-Mail-Body-Binding': state.listRepresentative ? state.binding : thread.representative.binding},
      });
      if (!currentRepresentative(state) || request.signal.aborted) return;
      if (!representativeLocation(state, item) || item.body_context !== state.context ||
          item.body_binding || item.move_anchor || typeof item.body_text !== 'string') {
        invalidateRepresentative(state);
        return 'failed';
      }
      const message = state.message = detailMessage(item, thread.source, true);
      message.bodyHydrated = true;
      promoteMailImageBlock(message);
      // The exact body can finish during a quiet revalidation. Introduce it
      // at its last known position; only fresh history can renew its actions.
      thread.messages = [...(thread.messages ?? [])];
      thread.messages.splice(state.history?.selectedIndex ?? 0, 0, message);
      finishReaderBody(state, 'Письмо загружено.');
      if (!applyRepresentativeHistory(state)) renderReader({keepScroll: Boolean(state.history)});
      if (state.readerAccount === readerAccountContext &&
          byId('reader').querySelector('[data-reader-selected][open] > .letter > .letter-body')) rememberReaderText(item);
    } catch (error) {
      if (!currentRepresentative(state) || request.signal.aborted) return;
      if ([401, 403].includes(error.status)) {
        readerAccountContext = undefined;
        resetReaderAccountView();
        byId('catalogNote').textContent = 'Нет доступа к письмам.';
      } else if ([404, 409, 410].includes(error.status)) {
        invalidateRepresentative(state);
      } else if (error.status === 422) {
        state.bodyTerminal = true;
        state.bodyError = 'Содержимое выбранного письма недоступно для просмотра.';
        if (!state.history?.snapshot) thread.messages = [];
        finishReaderBody(state, state.bodyError);
        if (!applyRepresentativeHistory(state)) renderReader();
      } else {
        state.bodyError = 'Не удалось загрузить выбранное письмо.';
        finishReaderBody(state, state.bodyError);
        renderReader();
      }
      return 'failed';
    } finally {
      if (state.bodyRequest === request) state.bodyRequest = undefined;
    }
  }

  async function loadRepresentativeHistory(state, {interactive = false} = {}) {
    if (!currentRepresentative(state) || state.historyRequest) return;
    const {thread} = state;
    const request = state.historyRequest = new AbortController();
    const generation = state.attemptGeneration = historyGeneration;
    const active = () => currentRepresentative(state) && state.historyRequest === request &&
      !request.signal.aborted && generation === historyGeneration;
    const moveAccount = moveEnabled ? liveMoveAccount(thread) : undefined;
    if (thread.detailMoveAccount) {
      thread.detailMoveAccount = undefined;
      syncMoveRows();
    }
    state.showHistoryLoading = interactive || !state.history;
    state.historyError = false;
    state.historyVerificationFailed = false;
    syncRepresentativeStatus(state);
    if (state.warmSnapshot) syncMoveRows();
    try {
      const params = new URLSearchParams({...thread.source, live_only: 'true', layout: 'history'});
      const data = await loadJSON(`/api/workspace/folders/messages?${params}`,
        {signal: request.signal, cache: 'no-store'}, {readConflict: true});
      if (!active()) return;
      const matches = data.messages.filter(item => item.folder === thread.source.path && item.uid === state.uid);
      if (matches.some(item => !representativeLocation(state, item) ||
          (item.body_context && item.body_context !== state.context))) {
        invalidateRepresentative(state);
        return 'failed';
      }
      // History can omit the selected UID when the server returns a partial result.
      // Without the account-bound representative context, its membership is not proven.
      if (matches.length !== 1 || matches[0].body_context !== state.context) {
        if (state.history?.snapshot) {
          state.history = undefined;
          thread.messages = state.message ? [state.message] : [];
          renderReader({keepScroll: true});
        }
        if (state.cachedHeadersPending) {
          // This may be a partial result, not proof of deletion. Remove
          // provisional text and use the ordinary exact path to verify it.
          evictReaderText(entry => entry.folder === thread.source.path);
          state.cachedHeadersPending = false;
          state.message = undefined;
          thread.messages = null;
          void loadRepresentativeBody(state);
        }
        throw Error('Unverified history');
      }
      const account = moveAccount && liveMoveAccount(thread) === moveAccount ? moveAccount : undefined;
      const messages = data.messages.filter(item => item !== matches[0]).map(item => ({
        ...detailMessage(item, thread.source, true), bodyReadGeneration: generation,
        moveAnchor: historyCardMoveAnchor(item, account, thread.source),
      }));
      for (const message of messages) {
        if (message.bodyLocation) observeReaderEpoch(message.reportedFolder, message.bodyEpoch);
      }
      if (state.cachedHeadersPending) {
        const {sender, initials, to, cc, unread, date, subject} = detailMessage(matches[0], thread.source, true, account);
        Object.assign(state.message, {sender, initials, to, cc, unread, date, subject});
        state.cachedHeadersPending = false;
      } else if (state.message && typeof matches[0].unread === 'boolean') {
        state.message.unread = matches[0].unread;
      }
      if (state.message) {
        const representative = matches[0];
        Object.assign(state.message, {
          readBinding: representative.read_binding,
          isImportant: representative.is_important, isFavorite: representative.is_favorite, followUp: representative.follow_up,
        });
      }
      rememberReaderHistory(state, data, matches[0]);
      completeAttachmentList(thread, data);
      state.silentHistory = data.partial !== true && (state.history?.snapshot || state.silentHistory === true);
      state.history = {
        generation,
        account, partial: data.partial === true, title: validThreadSubject(data.thread_subject),
        selectedIndex: data.messages.indexOf(matches[0]),
        anchor: historyCardMoveAnchor(matches[0], account, thread.source),
        imageIdentity: matches[0],
        messages,
      };
      state.showHistoryLoading = false;
      applyRepresentativeHistory(state);
      return 'ok';
    } catch (error) {
      if (!active()) return;
      deleteReaderHistory(readerHistoryKey(state));
      if ([401, 403].includes(error.status)) {
        readerAccountContext = undefined;
        resetReaderAccountView();
        byId('catalogNote').textContent = 'Нет доступа к письмам.';
      } else if (error.status === 410 || (error.status === 404 && state.message?.cachedText) ||
          (error.status === 409 && error.code === 'source_epoch_changed')) {
        invalidateRepresentative(state);
      } else {
        if (error.status === 409) {
          evictReaderHistory();
          evictReaderText();
          // The response did not prove which cached neighboring locations
          // survived. Keep the selected letter for an explicitly neighbor-only conflict.
          if (error.code !== 'history_epoch_changed' && state.message?.cachedText) {
            invalidateRepresentative(state);
            void loadServerThreads(false, true, {notifyOrder: false, readerGeneration: generation});
            return 'failed';
          }
          if (state.history) {
            state.history = undefined;
            thread.messages = state.message ? [state.message] : [];
            thread.detailMoveAccount = undefined;
            renderReader({keepScroll: true});
          }
        }
        failRepresentativeHistory(state);
        if (error.status === 409 && error.code !== 'history_epoch_changed') {
          // A legacy conflict doesn't identify the folder whose epoch changed.
          // Recheck the exact live row; do not infer a source change or retry history.
          void loadServerThreads(false, true, {notifyOrder: false, readerGeneration: generation});
        }
      }
      return 'failed';
    } finally {
      if (state.historyRequest === request) {
        state.historyRequest = undefined;
        syncMailBodyCards();
        if (state.warmSnapshot) syncMoveRows();
      }
    }
  }

  function failRepresentativeHistory(state) {
    state.showHistoryLoading = false;
    state.historyError = true;
    syncRepresentativeStatus(state);
  }

  function applyRepresentativeHistory(state, keepScroll = true) {
    const {thread, message, history} = state;
    if (history?.generation !== historyGeneration || (!message && !state.bodyTerminal && !thread.messages)) return false;
    const account = history.account && liveMoveAccount(thread) === history.account ? history.account : undefined;
    // Update only the write anchor obtained from validated history, never from the read-only selector.
    if (message) {
      if (!message.moveAnchor || !history.anchor || moveSourceKey(message.moveAnchor) !== moveSourceKey(history.anchor)) {
        message.moveAnchor = history.anchor;
      }
      if (history.imageIdentity) {
        if (history.imageIdentity.has_attachments) message.hasAttachments = true;
        promoteRepresentativeImageIdentity(message, history.imageIdentity, thread.source);
      }
    }
    if (!history.snapshot) history.messages.forEach(promoteMailImageBlock);
    const previous = thread.messages.filter(item => item !== message);
    const ordered = history.snapshot ? [...history.messages] : refreshMailDetails(previous, history.messages, {
      exactReader: true, freshOrder: true,
    });
    if (message) ordered.splice(history.selectedIndex, 0, message);
    thread.messages = ordered;
    thread.detailArchived = false;
    thread.detailLiveOnly = Boolean(account);
    thread.detailMoveAccount = account;
    thread.partial = history.partial;
    renderReader({keepScroll});
    return true;
  }

  function promoteRepresentativeImageIdentity(message, item, source) {
    if (item.image_identity_unavailable === true) return;
    const {imageKeys, stableImageKey} = mailImageKeys(item, source);
    if (message.stableImageKey && stableImageKey && message.stableImageKey !== stableImageKey) return;
    // Only the already verified physical card can learn aliases. Do not change
    // its viewing key, body, or automatic-load eligibility in this viewing.
    message.imageKeys = [...new Set([...message.imageKeys, ...imageKeys])];
    message.stableImageKey ??= stableImageKey;
    promoteMailImageBlock({...message, imageIdentityUnavailable: false});
  }

  function sameMailOwner(old, item) {
    if (old === item) return true;
    if (Boolean(old.own) !== Boolean(item.own) ||
        (old.stableImageKey && item.stableImageKey && old.stableImageKey !== item.stableImageKey) ||
        Boolean(old.moveAnchor) !== Boolean(item.moveAnchor) ||
        (old.moveAnchor && moveSourceKey(old.moveAnchor) !== moveSourceKey(item.moveAnchor))) return false;
    const previousOwner = old.imageKeys?.[0], nextOwner = item.imageKeys?.[0];
    if (!previousOwner || !nextOwner) return false;
    // Allow a verified live/archived alias transition, not merely two secondary aliases in common.
    return previousOwner === nextOwner ||
      (previousOwner === old.stableImageKey && old.imageKeys.includes(nextOwner)) ||
      (nextOwner === item.stableImageKey && item.imageKeys.includes(previousOwner));
  }

  function sameMailHtml(before, after) {
    if (before === after) return true;
    if (!before || !after) return false;
    // The sanitizer may serialize equivalent attributes in a different order.
    // Compare inert parsed HTML; never mount it just to compare refreshes.
    const previous = document.createElement('template'), next = document.createElement('template');
    previous.innerHTML = before;
    next.innerHTML = after;
    return previous.content.isEqualNode(next.content);
  }

  function sameMailContent(old, item) {
    if (old.bodyBinding || item.bodyBinding) {
      return Boolean(old.bodyBinding && item.bodyBinding && old.bodyLocation &&
        old.bodyLocation === item.bodyLocation && (old.bodyContext
          ? old.bodyContext === item.bodyContext : old.bodyBinding === item.bodyBinding));
    }
    return old.body === item.body && Boolean(old.truncated) === Boolean(item.truncated) &&
      Boolean(old.formatted) === Boolean(item.formatted) &&
      sameMailHtml(old.formatted?.html ?? '', item.formatted?.html ?? '') &&
      sameMailHtml(old.formatted?.html_with_media ?? '', item.formatted?.html_with_media ?? '');
  }

  const sameReaderBodyIdentity = (old, item) => Boolean(old.bodyLocation && old.bodyContext &&
    old.bodyLocation === item.bodyLocation && old.bodyContext === item.bodyContext);

  function refreshMailDetails(previous, next, {exactReader = false, freshOrder = false} = {}) {
    if (!previous?.length) return next;
    const matches = previous.map(old => next.filter(item => exactReader
      ? sameReaderBodyIdentity(old, item) : sameMailOwner(old, item)));
    const claims = new Map();
    for (const items of matches) for (const item of items) claims.set(item, (claims.get(item) ?? 0) + 1);
    const paired = matches.map(items => items.length === 1 && claims.get(items[0]) === 1 ? items[0] : undefined);
    const pairedItems = new Set(paired);
    const unpaired = next.filter(item => !pairedItems.has(item));
    const merge = (old, item) => {
      if (exactReader && item.bodyBinding) {
        // Preserve the connected card/body only for an exact, freshly verified identity.
        const {viewingKey, bodyBinding, archiveId, attachmentEmailId, ...metadata} = item;
        Object.assign(old, metadata, {snapshotBodyPending: false,
          bodyBinding: old.bodyHydrated ? undefined : bodyBinding});
        return old;
      }
      if (item.bodyBinding && old.bodyHydrated && old.bodyContext && old.bodyContext === item.bodyContext &&
          old.bodyLocation === item.bodyLocation) {
        // The descriptor proves the same content version without reissuing attachment links.
        const {bodyBinding, viewingKey, moveAnchor, archiveId, attachmentEmailId, ...metadata} = item;
        Object.assign(old, metadata);
        return old;
      }
      if (!sameMailContent(old, item)) return item;
      const {body, formatted, viewingKey, truncated, moveAnchor, bodyBinding, ...metadata} = item;
      Object.assign(old, metadata);
      old.bodyBinding = bodyBinding;
      if (exactReader) Object.assign(old, {moveAnchor, snapshotBodyPending: false});
      return old;
    };
    if (freshOrder || previous.length !== next.length) {
      // Membership changed: use the new order while retaining verified hydrated bodies.
      const earlier = new Map(paired.map((item, index) => [item, previous[index]]));
      return next.map(item => earlier.has(item) && (exactReader || item.bodyBinding ||
        (item.archiveId && earlier.get(item).archiveId === item.archiveId)) ? merge(earlier.get(item), item) : item);
    }
    let unmatched = 0;
    // Keep proven matches in order, but keep the old object and media only for unchanged content.
    return previous.map((old, index) => paired[index] ? merge(old, paired[index]) : unpaired[unmatched++]);
  }

  const notificationTypes = {
    success: {title: 'Готово', icon: 'check', duration: 4000},
    info: {title: 'Информация', icon: 'info', duration: 4000},
    warning: {title: 'Внимание', icon: 'warning', duration: 9000},
    error: {title: 'Ошибка', icon: 'error', duration: 9000},
    progress: {title: 'В процессе', icon: 'progress', duration: 5000},
  };
  const notifications = document.querySelector('.notifications');
  const toastStack = byId('toast');
  const notificationLifetimes = new WeakMap();
  const reducedNoticeMotion = matchMedia('(prefers-reduced-motion: reduce)');

  function syncNotifications() {
    notifications.hidden = !notifications.querySelector('.notification-card:not([hidden])');
  }

  function closeNotification(card, immediate = false) {
    const lifetime = notificationLifetimes.get(card);
    if (!lifetime || (lifetime.leaving && !immediate)) return;
    clearTimeout(lifetime.timer);
    const finish = () => {
      clearTimeout(lifetime.entryTimer);
      notificationLifetimes.delete(card);
      card.classList.remove('is-entering', 'is-leaving');
      card.inert = false;
      lifetime.onClose();
      syncNotifications();
    };
    if (immediate || reducedNoticeMotion.matches) return finish();
    lifetime.leaving = true;
    card.inert = true;
    card.classList.remove('is-entering');
    card.classList.add('is-leaving');
    lifetime.timer = setTimeout(finish, 180);
  }

  function syncNotificationTimer(card) {
    const lifetime = notificationLifetimes.get(card);
    if (!lifetime || lifetime.leaving) return;
    const paused = document.hidden || document.querySelector('dialog:modal') || card.matches(':hover, :focus-within') || Boolean(card.querySelector('details[open]:not([hidden])'));
    if (paused && lifetime.timer !== undefined) {
      clearTimeout(lifetime.timer);
      lifetime.timer = undefined;
      lifetime.remaining = Math.max(0, lifetime.ends - performance.now());
    } else if (!paused && lifetime.timer === undefined) {
      lifetime.ends = performance.now() + lifetime.remaining;
      lifetime.timer = setTimeout(() => closeNotification(card), lifetime.remaining);
    }
  }

  function showNotification(card, {type, title, text: message}, onClose) {
    const previous = notificationLifetimes.get(card);
    clearTimeout(previous?.timer);
    const {title: defaultTitle, icon: glyph, duration} = notificationTypes[type];
    const heading = title ?? defaultTitle;
    card.dataset.type = type;
    card.querySelector('.notification-icon').innerHTML = icon(glyph);
    card.querySelector('.notification-title').textContent = heading;
    card.querySelector('.notification-text').textContent = message;
    card.querySelector('button.notification-dismiss').setAttribute('aria-label', `Закрыть уведомление: ${heading}`);
    card.inert = false;
    card.classList.remove('is-leaving');
    let entryTimer = previous?.entryTimer;
    if ((!previous || previous.leaving) && !reducedNoticeMotion.matches) {
      clearTimeout(entryTimer);
      card.classList.add('is-entering');
      entryTimer = setTimeout(() => card.classList.remove('is-entering'), 220);
    }
    card.hidden = false;
    notificationLifetimes.set(card, {remaining: duration, onClose, entryTimer});
    syncNotifications();
    syncNotificationTimer(card);
    byId('notificationLive').textContent = `${heading}. ${message}`;
  }

  function bindNotification(card) {
    const sync = () => syncNotificationTimer(card);
    card.addEventListener('pointerenter', sync);
    card.addEventListener('pointerleave', sync);
    card.addEventListener('focusin', sync);
    card.addEventListener('focusout', () => queueMicrotask(sync));
    card.querySelector('details')?.addEventListener('toggle', sync);
    card.querySelector('.notification-dismiss').addEventListener('click', () => closeNotification(card));
  }

  function showToast(label, type = 'info', decorate) {
    const cards = [...toastStack.children];
    const duplicate = !decorate && cards.find(card => !card.hasAttribute('data-trash-result') && card.dataset.type === type &&
      card.querySelector('.notification-text').textContent === label);
    if (duplicate) {
      showNotification(duplicate, {type, text: label}, () => duplicate.remove());
      return;
    }
    if (cards.length >= 4) {
      const remove = cards.slice().reverse().find(card => !card.matches(':hover, :focus-within') &&
        (type === 'error' || type === 'warning' || ['info', 'success'].includes(card.dataset.type)));
      if (!remove) return;
      closeNotification(remove, true);
    }
    const card = byId('notificationCard').content.firstElementChild.cloneNode(true);
    decorate?.(card);
    bindNotification(card);
    toastStack.prepend(card);
    showNotification(card, {type, text: label}, () => card.remove());
  }

  bindNotification(byId('moveNotice'));
  function updateNoticeTimers() {
    for (const card of notifications.querySelectorAll('.notification-card:not([hidden])')) syncNotificationTimer(card);
  }
  document.addEventListener('visibilitychange', updateNoticeTimers);
  document.addEventListener('toggle', event=>{
    if (event.target instanceof HTMLDialogElement) updateNoticeTimers();
  },true);

  function leaveSearch(keepReader=false) {
    if (!mailSearch) return;
    clearTimeout(searchTimer);
    clearTimeout(nextPageTimer);
    nextPageTimer = undefined;
    mailSearch.request?.abort();
    if (!keepReader) current()?.detailRequest?.controller.abort();
    const origin = mailSearch.origin;
    mailSearch = undefined;
    byId('searchScope').value = defaultSearchScope;
    byId('search').value = '';
    folder = origin.folder;
    serverFolder = origin.serverFolder;
    agentFolder = origin.agentFolder;
    filter = origin.filter;
    selected = origin.selected;
    threads = [];
    explicitRead = mailViewing = undefined;
    hasMore = false;
    listStatus = '';
    return origin;
  }

  function closeSearch() {
    if (mailSearch) conversationTabs?.detach();
    const origin = leaveSearch();
    if (!origin) return;
    renderFolders();
    renderServerFolders();
    renderAgentFolders();
    showPane('list');
    void loadThreads(false, false, {returnTo: origin});
  }

  function focusMailSearch() {
    if (byId('flagTasksOpen')?.getAttribute('aria-pressed')==='true') byId('flagTasksOpen').click();
    if (!document.querySelector('.mast.is-searching') && byId('toggleFolderSearch').getClientRects().length)
      byId('toggleFolderSearch').click();
    byId('search').focus();
    byId('search').select();
  }
  function startSearch(immediate = false, preset) {
    clearTimeout(searchTimer);
    const q = byId('search').value.trim();
    const conditions = byId('searchScope').value==='archive'
      ? (preset ? preset.conditions : mailSearch?.params?.conditions) : null;
    if (!q && !conditions?.sender && !conditions?.period && !conditions?.clip) { closeSearch(); return; }
    if (!mailSearch) {
      // Preserve list position without retaining any message bodies or stale rows.
      const scroll = byId('rows').scrollTop;
      mailSearch = {origin: {folder, serverFolder, agentFolder, filter, selected, scroll, listOffset, name: folderName(),
        source: currentReadSource() === 'server' ? 'imap' : 'archive'}};
      outgoing?.leave?.();
      leaveArchiveTrash();
      stopRepresentative();
      listRequest?.abort();
      listRequest = undefined;
      cancelFolderCounts();
      serverFolder = agentFolder = null;
      folder = 'search';
      syncMailList();
      byId('folderWindow').hidden = true;
      renderFolders();
      renderServerFolders();
      renderAgentFolders();
    }
    if (preset) {
      filter = preset.filter;
      mailSearch.savedTarget = preset.scope === 'folder' ? preset : null;
    }
    const {origin, savedTarget} = mailSearch;
    const scope = byId('searchScope').value;
    const params = {q, scope, filter, limit: 30};
    if (conditions) params.conditions=conditions;
    if (scope === 'folder' && savedTarget) {
      Object.assign(params, savedTarget, {q,filter});
    } else if (scope === 'folder') {
      params.source = origin.source;
      if (origin.agentFolder) params.agent_folder_id = origin.agentFolder.id;
      else if (origin.serverFolder) params.path = origin.serverFolder.path;
      else params.collection = {favorites: 'favorites', important:'important', archive: 'archived', inbox: 'active'}[origin.folder];
    }
    mailSearch.request?.abort();
    clearTimeout(nextPageTimer);
    nextPageTimer = undefined;
    current()?.detailRequest?.controller.abort();
    conversationTabs?.detach();
    heldReader = undefined;
    selected = explicitRead = mailViewing = undefined;
    threads = [];
    Object.assign(mailSearch, {params, cursor: null, request: null, items: null, status: 'loading', partial: false});
    hasMore = false;
    showPane('list');
    renderList();
    renderReader();
    byId('rows').scrollTop = 0;
    if (immediate) void fetchSearchPage();
    else searchTimer = setTimeout(fetchSearchPage, 300);
  }

  function searchThread(hit, fromImap, params) {
    const identity = fromImap ? [hit.folder, hit.uid_validity, hit.uid] : (hit.personalId && params.scope === "personal" ? [hit.archive_id, hit.personalId] : [hit.archive_id]);
    const inFolder = params.scope === 'folder' && !fromImap;
    const source = fromImap ? {path: hit.folder, uid_validity: hit.uid_validity, uids: String(hit.uid)} :
      inFolder && params.path ? {path:params.path, uids:''} : null;
    const agentSource = inFolder && params.agent_folder_id ? {folderId:params.agent_folder_id, anchorId:hit.archive_id} : null;
    const legacyKey = !source && !agentSource && hit.legacy_key;
    return {id: 'search-' + encodeURIComponent(JSON.stringify(identity)), searchHit: hit, source, agentSource, legacyKey,
      linked: !source && !agentSource && !legacyKey,
      archived: !fromImap && (legacyKey ? hit.legacy_archived : true), archiveAnchor: fromImap ? null : hit.archive_id,
      subject: hit.subject || 'Без темы', sender: hit.sender || '', unread: hit.unread === true,
      preview: hit.preview || '', time: hit.received_at ? shortTime(hit.received_at) : '', messages: null};
  }

  function singleSearchResult(thread) {
    return thread?.searchHit && (thread.searchOpening === 'message-thread' || thread.searchOpening === 'message');
  }

  function searchMessageUrl(thread, live) {
    const hit = thread.searchHit;
    const params = live ? {path: hit.folder, uid_validity: hit.uid_validity, uid: hit.uid}
      : {email_id: hit.archive_id, ...(thread.source?.path && {path: thread.source.path})};
    return '/api/workspace/search/message?' + new URLSearchParams(params);
  }

  function resetSearchRequest(thread) {
    thread.detailRequest?.controller.abort();
    thread.detailRequest = undefined;
    if (groupPageRequest?.thread === thread) {
      groupPageRequest.controller.abort();
      groupPageRequest = undefined;
    }
  }

  function setResultOpening(thread, opening) {
    // Keep the result object and its read receipt. A conversation and a single
    // message have different payloads and must never reuse each other's cache.
    const wasSingle = singleSearchResult(thread);
    thread.searchOpening = opening;
    thread.focusSearchHit = true;
    if (wasSingle === singleSearchResult(thread)) return;
    resetSearchRequest(thread);
    mailViewing = undefined;
    thread.messages = thread.groupPage = null;
    thread.loadingHistory = false;
    thread.detailThreadSubject = thread.detailArchiveRevision = undefined;
    thread.partial = false;
    thread.subject = thread.searchHit.subject || 'Без темы';
  }

  async function fetchSearchPage(append = false) {
    const state = mailSearch;
    if (!state || (append && (!state.cursor || state.request))) return;
    clearTimeout(searchTimer);
    if (!append) {
      state.request?.abort();
      state.cursor = null;
      state.seenCursors = new Set();
      state.items = null;
      state.partial = false;
      current()?.detailRequest?.controller.abort();
      threads = [];
      selected = explicitRead = mailViewing = undefined;
      renderReader();
    }
    const request = new AbortController();
    const params = {...state.params, ...(append && {cursor: state.cursor})};
    state.request = request;
    state.status = 'loading';
    renderList();
    try {
      // A private query must never reach IMAP, mail search or the model.
      const privateOnly=params.scope==='personal';
      const data = privateOnly ? {results:[]} : await loadJSON('/api/workspace/search', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(params), signal: request.signal, cache: 'no-store'});
      if (personal && !params.conditions && !append) {
        const extra = privateOnly ? await personal.search(params) : await personal.search(params).catch(()=>[]);
        data.results.push(...extra);
      }
      if (mailSearch !== state || state.request !== request || request.signal.aborted) return;
      const fromImap = params.scope === 'imap' || params.source === 'imap';
      if (data.next_cursor && state.seenCursors.has(data.next_cursor)) throw Object.assign(new Error('Repeated cursor'), {status: 409});
      if (data.next_cursor) state.seenCursors.add(data.next_cursor);
      const seen = new Set(threads.map(t => t.id));
      for (const hit of data.results) {
        const t = searchThread(hit, fromImap, hit.personalId && !privateOnly ? {scope:"archive"} : params);
        if (!seen.has(t.id)) { threads.push(t); seen.add(t.id); }
      }
      state.cursor = data.next_cursor;
      state.partial ||= data.partial === true;
      state.status = 'ready';
    } catch (error) {
      if (mailSearch !== state || state.request !== request || request.signal.aborted) return;
      state.status = error.status === 409 ? 'expired' : error.status === 503 ? 'offline' : 'error';
      if (error.status === 409) state.cursor = null;
      if (error.status === 401 || error.status === 403) {
        state.status = 'signed-out';
        state.cursor = null;
        state.items = null;
        current()?.detailRequest?.controller.abort();
        threads = [];
        selected = explicitRead = mailViewing = undefined;
        renderReader();
      }
    } finally {
      if (mailSearch === state && state.request === request && !request.signal.aborted) {
        state.request = null;
        renderList();
      }
    }
  }

  function canContinueList() {
    if (document.hidden || readerPageSuspended || needsAccountCatalog) return false;
    if (mailSearch) {
      if (!mailSearch.cursor || mailSearch.status !== 'ready' || mailSearch.request) return false;
    } else {
      if (listStatus || folder === 'linked' || !listRequest ||
          listRequest === moveListRequest || listRequest === backgroundListRequest) return false;
      if (inArchiveTrash() ? (!trashFolder || trashFolder.saving || trashFolder.offset >= trashFolder.total) : !hasMore) return false;
    }
    const rows = byId('rows');
    return rows.clientHeight > 0 && rows.scrollHeight - rows.scrollTop - rows.clientHeight < 160;
  }

  function queueNextPage() {
    if (nextPageTimer || !canContinueList()) return;
    // Re-check the active list after the debounce, including on an empty
    // intermediate page. Its request owner prevents concurrent appends.
    nextPageTimer = setTimeout(() => {
      nextPageTimer = undefined;
      if (canContinueList()) void loadThreads(true);
    }, 40);
  }

  function deferListRefresh() {
    if (mailSearch || !listRequest || !['loading', 'more'].includes(listStatus)) return false;
    refreshAfterPage = listRequest;
    return true;
  }

  function finishListPage(request) {
    if (backgroundListRequest === request) backgroundListRequest = undefined;
    if (refreshAfterPage === request) {
      refreshAfterPage = undefined;
      if (listRequest === request && !listStatus) refreshMarksList();
    }
    if (listRequest === request) queueNextPage();
  }

  function startListAppend() {
    const rows = byId('rows');
    rows.querySelector(':scope > .list-more')?.remove();
    rows.insertAdjacentHTML('beforeend', '<div class="list-more" role="status">Загружаем…</div>');
  }

  // The compact design shows the number alone. Keep the inflected label
  // available for screen readers and for the classic layout.
  function setListTotal(number, label = plural(number).split(' ')[1]) {
    const count = document.createElement('span');
    count.dataset.countNumber = '';
    count.textContent = number;
    const unit = document.createElement('span');
    unit.dataset.countLabel = '';
    unit.textContent = ' ' + label;
    byId('threadTotal').replaceChildren(count, unit);
  }

  function renderSearchResults() {
    const {params, status, cursor, partial, origin} = mailSearch;
    renderFolderTitle();
    const matches = threads.filter(t => (filter !== 'unread' || t.searchHit.unread !== false || readFeedback(t)) &&
      (filter !== 'important' || t.searchHit.is_important !== false) &&
      (filter !== 'favorite' || t.searchHit.is_favorite !== false));
    byId('threadTotal').hidden = !matches.length;
    setListTotal(matches.length);
    byId('threadTotal').title = 'Писем в загруженных результатах';
    const scopeLabel = {folder: mailSearch.savedTarget ? ((params.path==="INBOX" ? "Входящие" : params.path) || agentFolders.find(f=>f.id===params.agent_folder_id)?.name ||
      ({favorites:'Избранное',important:'Важно',archived:'Архив',active:'Входящие'})[params.collection] || 'Папка') : origin.name, archive: 'Весь архив', imap: 'Сервер (IMAP)', personal:'Заметки и названия'}[params.scope];
    const error = ['error', 'offline', 'expired', 'signed-out'].includes(status);
    const statusText = status === 'loading' || (!error && cursor && !matches.length) ? 'Идёт поиск…' :
      status === 'offline' ? 'Сервер поиска недоступен. Повтори попытку.' :
      status === 'signed-out' ? 'Доступ к поиску закрыт. Войди в почтовую панель.' :
      status === 'expired' ? 'Список изменился. Обнови результаты поиска.' : error ? 'Не удалось выполнить поиск.' :
      !matches.length && !cursor && !partial ? 'Писем не найдено.' : partial ? 'Часть писем или папок не удалось проверить.' : '';
    document.querySelectorAll('[data-filter]').forEach(button => {
      button.hidden = false;
      button.setAttribute('aria-pressed', String(button.dataset.filter === filter));
    });
    // Keep existing result buttons attached while more pages arrive, including the
    // button under a pointer and the row to which mobile Back restores focus.
    const rows = byId('rows');
    if (!mailSearch.items) {
      rows.innerHTML = `<div class="search-context">${icon('search')}${text(scopeLabel)}${params.q ? ' · '+text(params.q) : ''}</div><div class="search-items"></div><div id="searchStatus" class="search-status" role="status"></div><div class="list-more" hidden><button type="button" id="searchMore" class="button"></button></div>`;
      mailSearch.items = new Map();
    }
    const items = mailSearch.items;
    const list = rows.querySelector('.search-items');
    const results = threads.filter(t => !items.has(t.id)).map(t => {
      const hit = t.searchHit;
      const recipients = [hit.to?.length && `Кому: ${hit.to.join(', ')}`, hit.cc?.length && `Копия: ${hit.cc.join(', ')}`].filter(Boolean).join(' · ');
      return `<div class="search-hit-wrap"><button type="button" class="thread search-hit${t.unread ? ' unread' : ''}" data-thread="${text(t.id)}" data-search-hit="${text(t.id)}" aria-pressed="${t.id === selected}">
        <span class="row-top">${t.unread ? '<span class="dot" aria-label="Непрочитанное"></span>' : ''}<span class="person">${text(hit.sender)}</span><time>${text(t.time)}</time>${attachmentIndicator(hit.has_attachments)}</span>
        <span class="subject">${text(hit.subject || 'Без темы')}</span>
        ${recipients ? `<span class="snippet" title="${text(recipients)}">${text(recipients)}</span>` : ''}
        ${hit.preview ? `<span class="snippet">${text(hit.preview)}</span>` : ''}
        <span class="search-location">${icon('folder')}${text(hit.folder==='INBOX' ? 'Входящие' : hit.folder || 'Архив')}</span>
      </button>${mailCommands ? '<button type="button" data-quick-preview aria-label="Быстрый просмотр" title="Быстрый просмотр · Пробел"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/></svg></button>' : ''}</div>`;
    }).join('');
    if (results) {
      const last = list.lastElementChild;
      list.insertAdjacentHTML('beforeend', results);
      for (let node = last ? last.nextElementSibling : list.firstElementChild; node; node = node.nextElementSibling) items.set(node.firstElementChild.dataset.thread, node.firstElementChild);
    }
    const shown = new Set(matches.map(t => t.id));
    for (const t of threads) {
      const node = items.get(t.id);
      node.parentElement.hidden = node.hidden = !shown.has(t.id);
      node.classList.toggle('unread', t.unread);
      node.setAttribute('aria-pressed', String(t.id === selected));
      syncReadDot(node, t);
    }
    personal?.list();
    const more = byId('searchMore');
    more.parentElement.hidden = !error;
    more.textContent = 'Повторить поиск';
    const statusNode = byId('searchStatus');
    if (statusNode.textContent !== statusText) statusNode.textContent = statusText;
    queueNextPage();
  }

  function visibleThreads() {
    const rows = filter === 'unread' ? threads.filter(t => t.unread || readFeedback(t)) : threads;
    const awake=planner && serverFolder && !mailSearch && !globalFavorites() ? planner.visible(rows,filter) : rows;
    return conversationTabs?.sort(awake) ?? awake;
  }

  function renderFolders() {
    byId('folders').innerHTML = folderList.map(([id, label, glyph], index) => {
      if (id === 'inbox' && (serverInbox() || (archiveSelection && catalogItems.some(item => item.selectable)))) return '';
      const special = id === 'archive-drafts' ? ' data-new-mail-drafts' :
        id === 'outbox' ? ' id="mailDeliveryOpen" data-delivery="queue"' :
        id === 'archive-trash' ? ` id="archiveTrashOpen"${currentReadSource() === 'server' ? ' hidden' : ''}` : '';
      return `${index === 3 ? '<hr>' : ''}<button class="folder"${special} data-folder="${id}" aria-pressed="${!serverFolder && !agentFolder && folder === id}">${icon(glyph)} ${text(label)}</button>`;
    }).join('');
    outgoing?.badges?.();
    refreshImportant();
  }

  function renderFolderTitle() {
    const title = byId('listTitle');
    byId('searchScope').hidden = false;
    const origin = mailSearch?.origin;
    const folderScope = byId('searchScope').querySelector('[value="folder"]');
    const wasDisabled = folderScope.disabled;
    folderScope.disabled = folder === 'linked' || origin?.folder === 'linked' ||
      outgoingFolder() || inArchiveTrash() || ((origin?.folder === 'archive-trash' || isOutgoing(origin?.folder)) && !origin.serverFolder && !origin.agentFolder);
    if (mailSearch?.savedTarget) folderScope.disabled = false;
    if (byId('searchScope').selectedOptions[0]?.disabled) byId('searchScope').value = 'archive';
    if (wasDisabled && !folderScope.disabled && !mailSearch) byId('searchScope').value = defaultSearchScope;
    document.querySelector('.list .tabs').hidden = folder === 'linked';
    const path = serverFolder?.path;
    const activeSource = currentReadSource();
    byId('markFolderRead').hidden = !currentReadFolder()?.selectable;
    const trashLink = byId('archiveTrashOpen');
    if (trashLink) trashLink.hidden = activeSource === 'server';
    document.querySelector('.trash-selection-actions').hidden = !inArchiveTrash();
    document.querySelector('.list-menu').hidden = inArchiveTrash() || outgoingFolder();
    const switchable = Boolean(archiveSelection || (globalFavorites() ? serverInbox() || preferImap : path && !serverFolder.archive_only ?
      folderArchiveReady(path) && !liveFolders.has(path) : serverInbox() && !serverInbox().archive_only));
    byId('workspaceSource').hidden = Boolean(mailSearch);
    byId('searchClose').hidden = !mailSearch;
    for (const button of byId('sourceSegments').querySelectorAll('[data-read-source]')) {
      const active = button.dataset.readSource === activeSource;
      button.setAttribute('aria-pressed', String(active));
      button.disabled = !active && !switchable;
      button.title = !globalFavorites() && button.dataset.readSource === 'server' && (!path || serverFolder?.archive_only)
        ? 'Открыть Входящие на сервере IMAP' : button.textContent;
      if (!active && switchable) button.id = 'folderSource';
      else button.removeAttribute('id');
    }
    byId('sourcePicker').value = activeSource;
    byId('sourcePicker').disabled = !switchable;
    byId('editFolder').hidden = !agentFolder;
    byId('threadingSettings').hidden = !(agentFolder || serverFolder?.selectable);
    byId('smartFilingSettings').hidden = !smartFilingSource();
    const showArchiveRules = Boolean(serverFolder && serverPage?.path === serverFolder.path &&
      serverPage.archived === false && serverPage.groupingApplied === false);
    byId('groupingNotice').hidden = !showArchiveRules;
    byId('openGroupedArchive').hidden = !showArchiveRules || !folderArchiveReady(serverFolder.path) || liveFolders.has(serverFolder.path);
    const criteria = mailSearch?.params?.conditions;
    const edit = byId('hermesSearchFilters');
    edit.hidden = !criteria;
    if (criteria) {
      const summary = ['Условия Hermes',criteria.sender && 'От: '+criteria.sender,criteria.clip && 'С вложениями',
        {week:'За неделю',today:'Сегодня'}[criteria.period],
        {unread:'Непрочитанные',important:'Важно',favorite:'Избранное'}[mailSearch.params.filter],mailSearch.params.q].filter(Boolean).join(' · ');
      edit.textContent = summary;
      edit.title = 'Изменить условия поиска · '+summary;
    } else edit.textContent = edit.title = '';
    savedSearches?.sync(mailSearch?.params);
    const label = mailSearch && savedSearches?.title() || folderName();
    if (title.firstChild?.nodeType !== Node.TEXT_NODE || title.firstChild.data !== label) title.textContent = label;
  }

  function threadMarks(item) {
    return {importantCount: item.important_count ?? 0, favoriteCount: item.favorite_count ?? 0, followUpCounts: item.follow_up_counts ?? {},
      hasDraft: item.has_draft === true, attachmentMessages: item.attachment_messages ?? []};
  }

  function markBadge(kind, count) {
    const glyphs = {todo: 'flag', in_progress: 'progress', done: 'check', favorite: 'star', important:'important', draft: 'pencil'};
    const label = followUpLabels[kind] ?? (kind === 'important' ? 'Важно' : kind === 'favorite' ? 'Избранное' : 'Черновик');
    const caption = count == null ? label : `${label} · ${count}`;
    const flag = count == null && Object.hasOwn(followUpLabels, kind);
    return `<span class="mail-mark${flag ? ' mail-flag-state' : ''}" ${flag ? `data-follow-up="${kind}"` : ''} data-mark="${kind}" role="img" title="${caption}" aria-label="${caption}">${icon(glyphs[kind])}<span>${count ?? label}</span></span>`;
  }

  function threadMarkBadges(thread) {
    const marks = Object.keys(followUpLabels).filter(key => thread.followUpCounts?.[key] > 0)
      .map(key => markBadge(key, thread.followUpCounts[key]));
    if (thread.importantCount > 0) marks.push(markBadge('important', thread.importantCount));
    if (thread.favoriteCount > 0) marks.push(markBadge('favorite', thread.favoriteCount));
    return marks.length ? `<span class="mark-set" role="group" aria-label="Отметки писем ветки">${marks.join('')}</span>` : '';
  }

  function rowPreview(t) {
    const snippet = t.preview;
    const marks = threadMarkBadges(t);
    if (!t.hasDraft && !marks && !snippet) return '';
    return `<span class="mark-preview">${t.hasDraft ? markBadge('draft') : ''}${snippet ? `<span class="snippet">${text(snippet)}</span>` : ''}${marks}</span>`;
  }

  function renderMessageCount(thread) {
    const count = thread.messageCount ?? thread.messages?.length;
    if (!Number.isSafeInteger(count) || count <= 0) return '';
    const partial = thread.messageCountPartial;
    return `<span class="msg-count" aria-label="${partial ? 'Как минимум ' : ''}${plural(count)}"><span data-count-number>${partial ? '≥' : ''}${count}</span> ${plural(count).split(' ')[1]}</span>`;
  }

  function attachmentIndicator(present) {
    return present ? `<span class="mail-clip" role="img" aria-label="Есть вложения" title="Есть вложения">${icon('clip')}</span>` : '';
  }

  function attachmentHeaders(messages) {
    return messages.filter(item => item.has_attachments).map(({sender, folder, uid, received_at, sent_at}) =>
      ({sender, folder, uid, received_at, sent_at}));
  }

  function completeAttachmentList(thread, data) {
    // Live list pages can miss a related letter outside the current folder.
    // Only enrich from fresh, complete history. Keep bodies out of the list.
    if (data.partial || !data.messages || !threads.includes(thread)) return;
    const files = attachmentHeaders(data.messages);
    // History can arrive before the selected body, while thread.messages is
    // still empty. A lone local sender may now be part of a larger group.
    const known = thread.attachmentMessages ?? [];
    const moreLetters = files.length > 0 && data.messages.length > (thread.messageCount ?? 0);
    if (!moreLetters && known.length === files.length && files.every(file =>
      known.some(item => item.folder === file.folder && item.uid === file.uid))) return;
    if (moreLetters) thread.messageCount = data.messages.length;
    thread.attachmentMessages = files;
    const focused = document.activeElement?.dataset.thread;
    renderList();
    if (focused) byId('rows').querySelector(`[data-thread="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
  }

  function attachmentList(messages) {
    return messages.map(message => {
      const location = catalogByPath.get(message.folder)?.label || message.folder;
      const when = shortTime(message.sent_at || message.received_at);
      return `<li><bdi>${text(message.sender || 'Без отправителя')}</bdi>
        <small>${text([location, when].filter(Boolean).join(' · '))}</small></li>`;
    }).join('');
  }

  function threadRow(t, expanded) {
    const pin = conversationTabs?.pinIndex(t) >= 0 ?
      '<svg class="icon thread-pin" viewBox="0 0 24 24" role="img" aria-label="Закреплено в папке"><path d="m15 3 6 6-3 1-4 5-1 5-9-9 5-1 5-4zM8 16l-5 5"/></svg>' : '';
    const files = t.attachmentMessages ?? [];
    const grouped = files.length && (files.length > 1 || t.messageCount > 1 || t.messages?.length > 1 || t.messageCountPartial);
    const button = `<button type="button" class="thread${t.unread ? ' unread' : ''}" data-thread="${text(t.id)}" aria-pressed="${t.id === selected}">
      <span class="row-top">${t.unread ? '<span class="dot" aria-label="Непрочитано"></span>' : ''}${pin}<span class="person">${text(t.sender)}</span><time>${text(t.time)}</time>${attachmentIndicator(files.length && !grouped)}</span>
      <span class="thread-title-line"><span class="subject">${text(t.subject)}</span>${renderMessageCount(t)}</span>
      ${rowPreview(t)}
    </button>`;
    if (!grouped) return button;
    const label = `Письма с вложениями · ${files.length}`;
    return `<div class="clip-group">${button}
      <button type="button" class="mail-clip" data-clip-toggle="${text(t.id)}" aria-expanded="${expanded}" aria-label="${label}" title="${label}">${icon('clip')}</button>
      <ul class="clip-items" data-clip-list aria-label="${label}"${expanded ? '' : ' hidden'}>${expanded ? attachmentList(files) : ''}</ul>
    </div>`;
  }

  function renderList(append = false) {
    if (mailSearch) { renderSearchResults(); personal?.list(); selection?.render([]); return; }
    if (outgoingFolder()) { selection?.render([]); renderFolderTitle(); return outgoing.renderList(); }
    if (inArchiveTrash()) { selection?.render([]); return renderTrashList(); }
    // A folder refresh can still observe the unread flag during a scan. Keep
    // only the explicitly opened message optimistic until its write settles.
    for (const operation of pendingReads.values()) {
      if (operation.optimistic && operation.thread.messages) updateThreadUnread(operation.thread);
    }
    for (const row of threads) {
      if (row.archived && Array.isArray(row.unreadArchiveIds) && !row.readInFilter) {
        row.unread = row.unreadArchiveIds.some(id => {
          const key = archiveReadKey(id, row.source.path);
          return !pendingReads.get(key)?.optimistic && (savedReads.get(key) ?? 0) <= row.readStamp;
        });
      } else if (row.archived === false && row.unread && row.source?.uids && savedReads.size) {
        // A quiet IMAP refresh can replace a row while the user is reading
        // a different one. Only clear a whole local group if every UID was
        // acknowledged after that snapshot, in the same folder and epoch.
        const {path, uid_validity, uids} = row.source;
        if (uids.split(',').every(uid => {
          const location = imapMailImageKey(path, uid_validity, Number(uid));
          return location && savedReads.get('imap:' + location) > row.readStamp;
        })) row.unread = false;
      }
    }
    const items = visibleThreads();
    const total = byId('threadTotal');
    total.hidden = !items.length;
    if (items.length) {
      setListTotal(items.length, {one: 'ветка', few: 'ветки'}[pluralRules.select(items.length)] || 'веток');
      total.title = hasMore ? 'Ветки в загруженной части списка' : 'Ветки в списке';
    }
    renderFolderTitle();
    document.querySelectorAll('[data-filter]').forEach(button => {
      button.setAttribute('aria-pressed', button.dataset.filter === filter);
      if (button.dataset.filter === 'important') button.hidden = globalFavorites() || (!serverFolder && !agentFolder && !mailSearch);
      if (button.dataset.filter === 'favorite') button.hidden = globalFavorites();
    });
    const empty = listStatus === 'loading' ? 'Загружаем переписку…' : listStatus === 'error' ? 'Не удалось загрузить переписку.' : filter === 'important' || (globalFavorites() && folder === 'important') ? 'Нет важных писем.' : filter === 'favorite' || globalFavorites() ? 'Нет избранных писем.' : 'Веток не найдено.';
    const footer = listStatus === 'error'
      ? '<div class="list-more"><button type="button" class="button" data-more>Повторить загрузку</button></div>'
      : listStatus === 'more' || (!items.length && hasMore) ? '<div class="list-more" role="status">Загружаем…</div>' : '';
    if (listStatus === 'loading' && !items.length) {
      const row = `<div class="skeleton-thread" aria-hidden="true">
        <span class="skeleton"></span><span class="skeleton"></span><span class="skeleton"></span>
      </div>`;
      byId('rows').innerHTML = `<div aria-label="Загрузка веток" aria-busy="true">${row.repeat(6)}</div>`;
      selection?.render([]);
      syncMoveRows();
      return;
    }
    const rows = byId('rows');
    if (append === true && items.length) {
      const existing = [...rows.querySelectorAll('[data-thread]')];
      if (existing.length && existing.every((node, i) => node.dataset.thread === items[i]?.id)) {
        rows.querySelector(':scope > .list-more')?.remove();
        rows.insertAdjacentHTML('beforeend', items.slice(existing.length).map(t => threadRow(t, false)).join(''));
        personal?.list();
        selection?.render(items);
        syncListReadFeedback(items);
        syncMoveRows();
        queueNextPage();
        return;
      }
    }
    const expanded = new Set([...rows.querySelectorAll('[data-clip-toggle][aria-expanded="true"]')].map(button => button.dataset.clipToggle));
    const focused = document.activeElement?.dataset.clipToggle;
    const activeRow = document.activeElement?.dataset.thread;
    const scroll = rows.scrollTop;
    const body = items.length ? items.map(t => threadRow(t, expanded.has(t.id))).join('')
      : footer && listStatus !== 'error' ? '' : `<p class="empty" role="status">${empty}</p>`;
    rows.innerHTML = body + footer;
    personal?.list();
    selection?.render(items);
    rows.scrollTop = scroll;
    syncListReadFeedback(items);
    if (activeRow) rows.querySelector(`[data-thread="${CSS.escape(activeRow)}"]`)?.focus({preventScroll: true});
    if (focused) rows.querySelector(`[data-clip-toggle="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
    syncMoveRows();
    queueNextPage();
  }

  const mailBodySkeleton = `<div class="mail-body-skeleton" data-mail-body-skeleton aria-hidden="true">
    <div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div></div>`;

  function renderMailBodyPlaceholder() {
    return `<div class="mail-loading-stack"><div class="message mail-body-placeholder">
      <div class="letter" role="group" aria-label="Загрузка письма" aria-busy="true">${mailBodySkeleton}</div></div></div>`;
  }

  const mailHeaderNames = new Map(Object.entries({
    from:'From|От|От кого|Отправитель|发件人|發件人|寄件人',
    date:'Sent|Date|Отправлено|Дата|日期|时间|時間|发送时间|發送時間|发送日期|發送日期|寄件日期|发件时间|發件時間',
    to:'To|Кому|收件人', subject:'Subject|Тема|主题|主題|主旨',
    cc:'Cc|Bcc|Копия|Скрытая копия|抄送|抄送人|副本|密送',
  }).flatMap(([name, aliases]) => aliases.split('|').map(alias => [alias.toLowerCase().replace(/\s/gu, ''), name])));

  function mailHeaderEnd(lines, start, afterChineseMarker = false) {
    const fields = new Map();
    let end = -1;
    let requireFullHeader = afterChineseMarker;
    for (let i = start; i < Math.min(lines.length, start + 14); i++) {
      if (!lines[i].value.trim()) continue;
      if (lines[i].depth !== lines[start].depth) break;
      const field = /^\s*([^:：]{1,16})[:：]\s*(\S.*)$/u.exec(lines[i].value);
      if (!field) break;
      const name = mailHeaderNames.get(field[1].toLowerCase().replace(/\s/gu, ''));
      if (!name || (!fields.size && !afterChineseMarker && name !== 'from') || (name === 'from' && fields.has('from'))) break;
      if (name === 'from' && /\p{Script=Han}/u.test(field[1])) requireFullHeader = true;
      fields.set(name, field[2]);
      end = i;
    }
    if (!fields.has('from') || !fields.has('date') || !(fields.has('to') || fields.has('subject'))) return -1;
    if (requireFullHeader && (!fields.has('to') || !fields.has('subject') ||
        !/[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+/u.test(fields.get('from')))) return -1;
    return end;
  }

  const mailAttribution = /^(?:On .+\bwrote|.+\s(?:написал(?:а|\(а\)|и)?|писал(?:а|\(а\)|и)?|пишет)(?:\s+\d{1,2}[.\/-]\d{1,2}[.\/-]\d{2,4}(?:[,\s]+\d{1,2}:\d{2})?)?|.+(?:写道|寫道))\s*[:：]$/iu;

  function splitReply(body) {
    const lines = (body || '').replace(/\r\n?/g, '\n').split('\n').map(line => {
      const prefix = /^[ \t]*(?:>[ \t]?)+/.exec(line)?.[0] || '';
      return {depth: prefix.split('>').length - 1, value: line.slice(prefix.length)};
    });
    const blocks = [];
    const inferred = [];
    let previousDepth = 0;
    function nextNonempty(index) {
      while (index < lines.length && !lines[index].value.trim()) index++;
      return index;
    }
    for (let i = 0; i < lines.length; i++) {
      const {depth, value} = lines[i];
      const line = value.trim();
      if (!line) {
        blocks.at(-1)?.lines.push('');
        continue;
      }
      if (depth < previousDepth) {
        // Keep the enclosing unprefixed original when a nested ">" passage ends.
        // Inline replies outside a prefixed original have no inferred level.
        while (inferred.length && inferred.at(-1) > depth) inferred.pop();
      }
      previousDepth = depth;
      let end = mailHeaderEnd(lines, i);
      let attribution = '';
      if (/^[-_=–—]{2,}\s*原始[邮郵]件\s*[-_=–—]{2,}$/u.test(line)) {
        const next = nextNonempty(i + 1);
        end = next < lines.length && lines[next].depth === depth ? mailHeaderEnd(lines, next, true) : -1;
      } else if (/^[-_=–—]{2,}\s*(?:original message|forwarded message|исходное (?:сообщение|письмо)|пересылаемое сообщение)\s*[-_=–—]{2,}$/iu.test(line)) {
        const next = nextNonempty(i + 1);
        end = next < lines.length && lines[next].depth === depth ? Math.max(i, mailHeaderEnd(lines, next)) : i;
      } else if (end < i && line.length <= 512) {
        let authorLine = line, authorEnd = i;
        const continuation = lines[i + 1];
        // A mail client can hard-wrap its attribution between the date and sender.
        const datedStart = /^(?:On\s.+\d|(?:在|於|于)?\d{4}[-/年]|\d{1,2}[./]\d{1,2}[./])/iu.test(line);
        if (datedStart && !/[:：]$/u.test(line) && continuation?.depth === depth && continuation.value.length <= 512 &&
            !/^(?:On\s|(?:在|於|于)?\d{4}[-/年]|\d{1,2}[./]\d{1,2}[./])/iu.test(continuation.value.trim())) {
          authorLine += ' '+continuation.value.trim();
          authorEnd++;
        }
        if (authorLine.length <= 512 && mailAttribution.test(authorLine)) {
          const next = lines[nextNonempty(authorEnd + 1)];
          const datedOrAddressed = /@|\b\d{4}\b|\d{1,2}[./]\d{1,2}/u.test(authorLine);
          if (next && (next.depth > depth || (next.depth === depth && datedOrAddressed))) {
            attribution = authorLine;
            end = authorEnd;
          }
        }
      }
      const header = end >= i;
      const level = depth + inferred.length + Number(header);
      if (header && lines[nextNonempty(end + 1)]?.depth === depth) inferred.push(depth);
      if (header || blocks.at(-1)?.depth !== level) blocks.push({depth:level, header, attribution, lines:[]});
      const block = blocks.at(-1);
      if (attribution) {
        i = end;
      } else {
        block.lines.push(value);
        while (i < end) block.lines.push(lines[++i].value);
      }
    }
    return blocks.map(block => ({depth:block.depth, header:block.header, attribution:block.attribution, value:displayPlainLines(block.lines)}))
      .filter(block => block.value || block.attribution);
  }

  // Lay out long plain-text letters in groups of complete lines. Keep each
  // newline and URL intact for copy, find-in-page and the linkifier.
  function plainTextMarkup(value) {
    if (value.length < 65536 || !CSS.supports('content-visibility','auto') ||
        !CSS.supports('contain-intrinsic-block-size','auto 96lh')) return text(value);
    const pieces = [];
    let start = 0;
    for (let i=0, lines=0; i<value.length; i++) {
      if (value[i] !== '\n' || ++lines < 96 || value[i+1] === '\n') continue;
      pieces.push('<span data-text-lines="'+lines+'">'+text(value.slice(start,i+1))+'</span>');
      start = i+1;
      lines = 0;
    }
    return pieces.join('') + text(value.slice(start));
  }

  function renderPlainHistory(blocks) {
    const html = [], levels = [];
    for (const block of blocks) {
      while (levels.length && (levels.at(-1) > block.depth || (block.header && levels.at(-1) === block.depth))) {
        levels.pop();
        html.push('</details>');
      }
      // Some inline replies resume at ">>" after an unquoted answer. Only open
      // levels that actually contain text, avoiding empty disclosure controls.
      if (block.depth > (levels.at(-1) || 0)) {
        levels.push(block.depth);
        html.push('<details class="quote"'+(collapse.quotes ? '' : ' open')+'><summary>'+text(block.attribution || 'Цитата предыдущих писем')+'</summary>');
      }
      if (block.value) html.push('<div class="letter-body">'+plainTextMarkup(block.value)+'</div>');
    }
    return html.join('')+'</details>'.repeat(levels.length);
  }

  function displayPlainLines(lines) {
    const visible = [];
    let paragraphBreak = false;
    for (const line of lines) {
      if (/^[\s\u200b]*$/u.test(line)) {
        paragraphBreak = visible.length > 0;
        continue;
      }
      if (paragraphBreak) visible.push('');
      visible.push(line);
      paragraphBreak = false;
    }
    return visible.join('\n');
  }

  const mailImageTemplates = new WeakMap();
  const externalImages = new WeakMap();
  const mailImageFrameLimit = 32;

  function zeroSizeImage(image) {
    const zero = /^0+(?:\.0+)?(?:px|%)?$/i;
    return ['width','height'].some(key => zero.test(image.getAttribute(key)?.trim()) ||
      zero.test(image.style[key]) || zero.test(image.style.getPropertyValue('max-'+key)));
  }

  function mailImageTemplate(formatted) {
    if (!formatted?.html_with_media) return null;
    if (!mailImageTemplates.has(formatted)) {
      const template = document.createElement('template');
      template.innerHTML = formatted.html_with_media;
      template.content.querySelectorAll('audio, video, source, iframe, object, embed').forEach(node => node.remove());
      for (const image of template.content.querySelectorAll('img')) {
        // A tracking pixel with explicit zero dimensions must not grow into a preview.
        if (zeroSizeImage(image)) image.remove();
      }
      const images = template.content.querySelectorAll('img');
      const external = [...images].some(image => /^https:\/\//i.test(image.getAttribute('src')));
      mailImageTemplates.set(formatted, images.length ? {template, external} : null);
    }
    return mailImageTemplates.get(formatted);
  }

  function imageNotice(title, blocked = false) {
    const note = document.createElement('span');
    note.className = blocked ? 'mail-image-blocked' : 'mail-image-unavailable';
    const label = blocked ? 'Внешнее изображение' : 'Изображение недоступно';
    note.textContent = title ? label+' · '+title : label;
    return note;
  }

  // Keep the approved iframe in the same document position, even while
  // zooming. Moving it to a dialog would repeat the external request.
  let activePhoto;
  // Scale the already decoded image in place. Never reload or move a consented iframe.
  function photoControls(view, media, tools, zoom, dismiss, follow, events) {
    const fit = document.createElement('button');
    fit.type = 'button';
    fit.textContent = 'Вписать';
    const scale = document.createElement('output');
    scale.setAttribute('aria-label','Масштаб');
    const minus = document.createElement('button');
    minus.type = 'button';
    minus.setAttribute('aria-label','Уменьшить');
    minus.textContent = '−';
    zoom.setAttribute('aria-label','Увеличить');
    zoom.textContent = '+';
    dismiss.textContent = '×';
    zoom.before(fit, scale, minus);
    const footer = document.createElement('span');
    footer.className = 'photo-nav';
    const directions = {
      ArrowLeft: ['←','влево',1,0], ArrowUp: ['↑','вверх',0,1],
      ArrowDown: ['↓','вниз',0,-1], ArrowRight: ['→','вправо',-1,0],
    };
    for (const [arrow,label] of Object.values(directions)) {
      const button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('aria-label','Сдвинуть '+label);
      button.textContent = arrow;
      footer.append(button);
    }
    const arrows = [...footer.children];
    if (follow) footer.append(follow);
    view.append(footer);
    view.classList.add('photo-plus');
    let factor = 1, x = 0, y = 0, ignoreTap = false;
    const clamp = (n, extent) => Math.max(-extent, Math.min(n, extent));
    const pointers = new Map();
    function draw() {
      const width = view.clientWidth, height = view.clientHeight - tools.offsetHeight - footer.offsetHeight;
      const [w,h] = media.naturalWidth ? [media.naturalWidth, media.naturalHeight] :
        media.style.aspectRatio.split('/').map(Number);
      const ratio = w && h ? w/h : width/height;
      const dx = Math.max(0, (Math.min(width, height*ratio)*factor-width)/2);
      const dy = Math.max(0, (Math.min(height, width/ratio)*factor-height)/2);
      x = clamp(x, dx);
      y = clamp(y, dy);
      media.style.transform = 'translate('+x+'px,'+y+'px) scale('+factor+')';
      const percent = Math.round(factor*100)+'%';
      if (scale.value !== percent) scale.value = percent;
      zoom.setAttribute('aria-pressed',String(factor>1));
      for (const [i, button] of arrows.entries()) {
        button.setAttribute('aria-disabled',String([x>=dx,y>=dy,y<=-dy,x<=-dx][i]));
      }
      minus.setAttribute('aria-disabled',String(factor===1));
      zoom.setAttribute('aria-disabled',String(factor===8));
    }
    function resize(next, from = {x:0,y:0}, to = from) {
      const value = Math.max(1, Math.min(8, next));
      x = to.x - (from.x-x)*value/factor;
      y = to.y - (from.y-y)*value/factor;
      factor = value;
      draw();
    }
    function command(target) {
      if (target === fit) resize(1);
      else if (target === zoom) resize(factor*1.5);
      else if (target === minus) resize(factor/1.5);
      else if (arrows.includes(target)) {
        const [,,sx,sy] = Object.values(directions)[arrows.indexOf(target)];
        x += 64*sx;
        y += 64*sy;
        draw();
      } else if (target === view || target === media) {
        if (!ignoreTap) resize(factor>1 ? 1 : 2);
      }
    }
    const position = e => ({x:e.clientX-view.clientWidth/2, y:e.clientY-tools.offsetHeight-media.clientHeight/2});
    const gesture = () => {
      const [a,b] = pointers.values();
      return b ? {center:{x:(a.x+b.x)/2,y:(a.y+b.y)/2}, distance:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))}
        : {center:a,distance:1};
    };
    let start;
    view.addEventListener('pointerdown', e => {
      if (e.button!==0 || pointers.size>=2 || (e.target!==view && e.target!==media)) return;
      view.setPointerCapture(e.pointerId);
      pointers.set(e.pointerId,position(e));
      ignoreTap = pointers.size>1;
      start = position(e);
    }, events);
    view.addEventListener('pointermove', e => {
      if (!pointers.has(e.pointerId)) return;
      const before = gesture(), point = position(e);
      if (Math.hypot(start.x-point.x,start.y-point.y)>4) ignoreTap=true;
      pointers.set(e.pointerId,point);
      const after = gesture();
      resize(factor*after.distance/before.distance,before.center,after.center);
    }, events);
    for (const type of ['pointerup','pointercancel','lostpointercapture']) {
      view.addEventListener(type, e => pointers.delete(e.pointerId), events);
    }
    view.addEventListener('wheel', e => {
      e.preventDefault();
      resize(factor*Math.exp(-clamp(e.deltaY,160)*0.004),position(e));
    }, {...events,passive:false});
    view.addEventListener('keydown', e => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const target = ({'+':zoom,'=':zoom,'-':minus,'0':fit})[e.key] || arrows[Object.keys(directions).indexOf(e.key)];
      if (target) { e.preventDefault(); e.stopPropagation(); command(target); }
    }, events);
    const observer = new ResizeObserver(draw);
    observer.observe(media);
    draw();
    return {command, close() {
      observer.disconnect();
      media.style.removeProperty('transform');
      view.classList.remove('photo-plus');
      footer.remove();
    }};
  }

  function mailPhoto(media, title) {
    const host = document.createElement('span');
    host.className = 'mail-photo';
    const view = document.createElement('span');
    view.className = 'mail-photo-view';
    const open = document.createElement('button');
    open.type = 'button';
    open.disabled = true;
    open.className = 'mail-photo-open';
    open.innerHTML = icon('search');
    open.title = title ? 'Увеличить · '+title : 'Увеличить изображение';
    open.setAttribute('aria-label', open.title);
    open.setAttribute('aria-haspopup', 'dialog');
    view.append(media);
    host.append(view, open);
    open.addEventListener('click', event => {
      event.preventDefault();
      activePhoto?.close();
      const tools = document.createElement('span');
      tools.className = 'mail-photo-tools';
      tools.innerHTML = '<button type="button" aria-pressed="false">Увеличить</button><button type="button" aria-label="Закрыть просмотр">Закрыть</button>';
      const [zoom, dismiss] = tools.children;
      const link = host.closest('a[href]');
      let follow;
      if (link && /^https?:\/\//i.test(link.getAttribute('href'))) {
        follow = document.createElement('button');
        follow.type = 'button';
        follow.textContent = 'Ссылка ↗';
        follow.title = link.href;
        tools.prepend(follow);
      }
      const actions = new AbortController();
      let enhanced;
      const label = document.createElement('bdi');
      label.textContent = title;
      tools.prepend(label);
      const close = () => {
        if (activePhoto?.host !== host) return;
        activePhoto = undefined;
        actions.abort();
        enhanced?.close();
        if (view.hidePopover && view.matches(':popover-open')) view.hidePopover();
        view.removeAttribute('popover');
        view.removeAttribute('role');
        view.removeAttribute('aria-label');
        view.removeAttribute('aria-modal');
        view.removeEventListener('keydown', keydown);
        view.removeEventListener('click', click);
        view.classList.remove('enlarged', 'magnified');
        tools.remove();
        host.style.removeProperty('width');
        host.style.removeProperty('height');
        open.focus({preventScroll:true});
      };
      const keydown = event => {
        if (event.key === 'Escape') close();
        else if (event.key === 'Tab') {
          const buttons = [...view.querySelectorAll('button')];
          const index = buttons.indexOf(document.activeElement);
          buttons[(index + (event.shiftKey ? -1 : 1) + buttons.length) % buttons.length].focus();
        }
        else return;
        event.preventDefault();
        event.stopPropagation();
      };
      const click = event => {
        event.preventDefault();
        if (event.target === dismiss) close();
        else if (event.target === follow) link.click();
        else if (enhanced) enhanced.command(event.target);
        else if (event.target === zoom || event.target === media || event.target === view) {
          const large = view.classList.toggle('magnified');
          zoom.setAttribute('aria-pressed', String(large));
          zoom.textContent = large ? 'Вписать' : 'Увеличить';
          view.scrollTo((view.scrollWidth - view.clientWidth) / 2, (view.scrollHeight - view.clientHeight) / 2);
        }
      };
      activePhoto = {host, close};
      const bounds = host.getBoundingClientRect();
      host.style.width = bounds.width+'px';
      host.style.height = bounds.height+'px';
      view.setAttribute('role','dialog');
      view.setAttribute('aria-modal','true');
      view.setAttribute('aria-label',title || 'Просмотр изображения');
      view.addEventListener('keydown', keydown);
      view.addEventListener('click', click);
      view.prepend(tools);
      view.classList.add('enlarged');
      if (view.showPopover) {
        view.popover = 'manual';
        view.showPopover();
      }
      if (document.documentElement.dataset.design === 'next') {
        enhanced = photoControls(view, media, tools, zoom, dismiss, follow, {signal:actions.signal});
      }
      dismiss.focus({preventScroll:true});
    });
    return host;
  }

  function mailImageFragment(formatted) {
    const media = mailImageTemplate(formatted);
    if (!media) return;
    // Work in the inert template document. No URL from the original img is
    // attached to the active document, except a validated local raster.
    const fragment = media.template.content.cloneNode(true);
    for (const image of fragment.querySelectorAll('img')) {
      const source = image.getAttribute('src') ?? '';
      const title = image.alt.trim();
      if (/^data:image\/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+$/i.test(source)) {
        const raster = document.createElement('img');
        raster.alt = title;
        const width = Number(image.getAttribute('width'));
        if (width > 0) raster.width = Math.min(width, 2048);
        const photo = mailPhoto(raster, title);
        raster.addEventListener('error', () => photo.replaceWith(imageNotice(title)), {once: true});
        raster.addEventListener('load', () => { photo.querySelector('button').disabled = false; }, {once: true});
        image.replaceWith(photo);
        raster.src = source;
      } else if (/^https:\/\//i.test(source)) {
        const note = imageNotice(title, true);
        const pixels = key => Number(/^(\d{1,5})(?:px)?$/i.exec(image.getAttribute(key)?.trim())?.[1]) || 0;
        externalImages.set(note, {source, title, width:pixels('width'), height:pixels('height')});
        image.replaceWith(note);
      } else image.replaceWith(imageNotice(title));
    }
    return fragment;
  }

  function renderLetter(m, blocks = m.formatted ? [] : splitReply(m.body)) {
    const formatted = Boolean(m.formatted);
    const hasImages = mailImageTemplate(m.formatted)?.external;
    const controls = m.blockedTrashImages ? '<p class="mail-empty">Изображения в корзине скрыты.</p>' : hasImages ? `<div class="mail-controls">
      <button class="button" type="button" data-mail-action="media" title="Внешние изображения">Показать изображения…</button>
      <span class="mail-image-status" data-mail-image-status role="status"></span>
    </div>` : '';
    const contents = formatted ? (
      '<div class="mail-content" data-mail-content></div>' +
      (m.formatted.html || m.blockedTrashImages ? '' : `<p class="mail-empty" data-mail-empty>Нет текста для показа.${hasImages ? ' Изображения заблокированы.' : ''}</p>`)
    ) : blocks.length ? renderPlainHistory(blocks) : '<small>Текстовая версия недоступна.</small>';
    return `${controls}${contents}<div data-mail-letter-meta>${renderLetterMeta(m)}</div>`;
  }

  const validAttachmentVersion = value => typeof value === 'string' && value.length === 64 && /^[0-9a-f]{64}$/.test(value);
  const validAttachmentOrdinal = part => Number.isSafeInteger(part?.part_id) && part.part_id >= 0 && typeof part.filename === 'string';
  const versionedAttachment = part => validAttachmentOrdinal(part) && validAttachmentVersion(part.original_sha256);

  const liveAttachmentPath = '/api/workspace/folders/attachments';
  const unavailableAttachmentReasons = new Map([
    ['too-large', 'Файл слишком большой для скачивания.'],
    ['empty', 'Пустой файл.'],
    ['unsupported-encoding', 'Кодировка вложения не поддерживается.'],
  ]);
  // Only the current reader's cards can own a manifest or a request.
  const attachmentCards = new Map();
  let attachmentViewing, attachmentScope;
  const attachmentExpiryMargin = 15000;

  function observeAttachmentTime() {
    return {wall: Date.now(), monotonic: performance.now(), elapsed: 0};
  }

  function attachmentRemaining({expiresAt, serverTime, observedAt} = {}) {
    if (!observedAt || !Number.isSafeInteger(expiresAt) || !Number.isSafeInteger(serverTime)) return 0;
    // Use server time for the initial lifetime. Wall elapsed covers suspension
    // when the monotonic clock pauses; neither clock may revive an expired link.
    observedAt.elapsed = Math.max(observedAt.elapsed, Date.now() - observedAt.wall,
      performance.now() - observedAt.monotonic);
    return Math.min((expiresAt - serverTime) * 1000, 5 * 60 * 1000) - observedAt.elapsed;
  }

  function attachmentTiming(data, observedAt = data.observedAt) {
    return {expiresAt: data.attachment_expires_at, serverTime: data.attachment_server_time, observedAt};
  }

  function detailAttachmentTiming(message) {
    return {expiresAt: message.attachmentExpiresAt, serverTime: message.attachmentServerTime,
      observedAt: message.attachmentObservedAt};
  }

  function attachmentLink(state, message, part) {
    if (!state || !part) return;
    const manifest = state.manifest;
    const display = {part, timing: manifest ? attachmentTiming(manifest) : detailAttachmentTiming(message)};
    const renewed = state.renewedParts?.get(part.display_index);
    return renewed?.manifest === manifest && sameAttachmentPart(part, renewed?.part) &&
      attachmentRemaining(renewed.timing) >= attachmentRemaining(display.timing) ? renewed : display;
  }

  function attachmentLocationKey(location) {
    return typeof location?.folder === 'string' && location.folder && imapMailNumber(location.uid_validity) &&
      imapMailNumber(location.uid) ? JSON.stringify([location.folder, location.uid_validity, location.uid]) : undefined;
  }

  function attachmentState(message) {
    const state = attachmentCards.get(message?.attachmentContext);
    return state?.locationKey === attachmentLocationKey(message?.attachmentLocation) ? state : undefined;
  }

  function validAttachmentBinding(binding) {
    return typeof binding === 'string' && binding.length > 0 && binding.length <= 6144 &&
      !/[^A-Za-z0-9_-]/.test(binding);
  }

  function liveAttachmentBindings(files, descriptors) {
    const bindings = new Map();
    if (!Array.isArray(descriptors)) return bindings;
    for (const part of descriptors) {
      if (!validAttachmentOrdinal(part) || part.part_id >= 1024 || !part.filename || !Number.isSafeInteger(part.display_index) ||
          part.display_index < 0 || part.display_index >= files.length || files[part.display_index] !== part.filename ||
          !validAttachmentBinding(part.binding)) continue;
      // An IMAP section binds to its own metadata version, not a hash of the whole MIME original.
      const versioned = part.section_version == null ? validAttachmentVersion(part.original_sha256) :
        part.original_sha256 == null && validAttachmentVersion(part.section_version);
      if (!versioned) continue;
      // Ambiguous descriptors must not pick a different part for the same chip.
      bindings.set(part.display_index, bindings.has(part.display_index) ? null : part);
    }
    return bindings;
  }

  function attachmentTile(anchor, name) {
    if (!/\.(?:png|jpe?g|gif|webp|txt|csv|xlsx)$/i.test(name)) return anchor;
    const label = text(name);
    return '<span class="file-preview-tile">'+anchor+
      '<button type="button" data-preview-file="'+label+'" aria-haspopup="dialog" aria-label="Предпросмотр: '+label+'">Просмотр</button></span>';
  }

  async function previewBytes(href, maxMiB, signal) {
    const response = await fetch(href, {signal, mode:'same-origin', credentials:'same-origin', cache:'no-store', redirect:'error'});
    if (response.status === 401 || response.status === 403) {
      mailAssistant.clear();
      location.reload();
      throw Error('Требуется вход.');
    }
    const limit = maxMiB * 1024 * 1024;
    if (!response.ok || !response.body || /^(?:text\/html|application\/(?:xhtml\+xml|xml)|image\/svg\+xml)\b/i.test(response.headers.get('Content-Type') || '')) {
      await response.body?.cancel();
      throw Error('Attachment not available');
    }
    const reader = response.body.getReader();
    const chunks = [];
    let length = 0;
    try {
      if (Number(response.headers.get('Content-Length')) > limit) return null;
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        length += value.byteLength;
        if (length > limit) return null;
        chunks.push(value);
      }
    } finally {
      await reader.cancel().catch(() => {});
    }
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk,offset); offset += chunk.byteLength; }
    return bytes;
  }

  function previewRaster(bytes, filename) {
    const starts = (...signature) => signature.every((n,i) => bytes[i]===n);
    const type = starts(137,80,78,71,13,10,26,10) ? 'image/png' :
      starts(255,216,255) ? 'image/jpeg' :
      starts(71,73,70,56,55,97) || starts(71,73,70,56,57,97) ? 'image/gif' :
      starts(82,73,70,70) && String.fromCharCode(...bytes.subarray(8,12))==='WEBP' ? 'image/webp' : '';
    if (!type) throw Error('Unsupported raster');
    return new Promise((resolve,reject) => {
      const reader = new FileReader();
      reader.addEventListener('error', reject);
      reader.addEventListener('load', () => {
        const img = document.createElement('img');
        img.alt = filename;
        img.addEventListener('error', reject);
        img.addEventListener('load', () => resolve(img));
        img.src = reader.result;
      });
      reader.readAsDataURL(new Blob([bytes],{type}));
    });
  }

  function previewText(bytes) {
    const pre = document.createElement('pre');
    const encoding = bytes[0]===255 && bytes[1]===254 ? 'utf-16le' :
      bytes[0]===254 && bytes[1]===255 ? 'utf-16be' : 'utf-8';
    let value;
    try { value = new TextDecoder(encoding,{fatal:true}).decode(bytes); }
    catch { value = new TextDecoder('windows-1251').decode(bytes); }
    if (value.includes('\0')) throw Error('Binary content');
    pre.textContent = value || 'Пустой файл';
    return pre;
  }

  function showFilePreview(trigger) {
    if (document.documentElement.dataset.design!=='next' || (!inArchiveTrash() && !canViewMail())) return;
    const name = trigger.dataset.previewFile;
    const link = trigger.previousElementSibling;
    if (!link?.matches('a.attachment') || !/\.(?:png|jpe?g|gif|webp|txt|csv|xlsx)$/i.test(name)) return;
    const liveIndex = link.dataset.liveAttachment;
    const card = trigger.closest('details.message');
    if (!card?.open) return;
    const state = liveIndex === undefined ? null : attachmentState(messageForCard(card));
    const workbook = /\.xlsx$/i.test(name);
    const plain = /\.(?:txt|csv)$/i.test(name);
    const maxMiB = workbook ? 8 : plain ? 1 : 12;
    const dialog = document.createElement('dialog');
    dialog.id = 'filePreviewDialog';
    dialog.setAttribute('aria-labelledby','filePreviewName');
    dialog.innerHTML = '<header><strong id="filePreviewName" dir="auto"></strong>'+
      '<button type="button" class="close" autofocus aria-label="Закрыть просмотр">×</button></header>'+
      '<div class="file-preview-body" tabindex="0"></div>'+
      '<footer><span role="status"></span><button type="button" class="button" data-file-retry hidden>Повторить</button>'+
      '<span class="file-preview-zoom" hidden><button type="button" data-file-zoom="out" aria-label="Уменьшить">−</button>'+
      '<output aria-label="Масштаб"></output><button type="button" data-file-zoom="in" aria-label="Увеличить">+</button>'+
      '<button type="button" data-file-zoom="fit">Вписать</button></span></footer>';
    dialog.querySelector('strong').textContent = name;
    const body = dialog.querySelector('.file-preview-body');
    const message = dialog.querySelector('[role=status]');
    const retry = dialog.querySelector('[data-file-retry]');
    const zoom = dialog.querySelector('.file-preview-zoom');
    const controller = new AbortController();
    const {signal} = controller;
    const source = () => state?.card?.querySelector('a[data-live-attachment="'+liveIndex+'"]') || link;
    dialog.querySelector('.close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('keydown', event => event.stopPropagation());
    dialog.addEventListener('close', () => {
      controller.abort();
      dialog.remove();
      if (dialog.childElementCount) source().nextElementSibling?.focus({preventScroll:true});
    });
    document.body.append(dialog);
    dialog.showModal();
    async function load() {
      retry.hidden = true;
      message.textContent = 'Загружаем вложение…';
      try {
        const anchor = source();
        if (!anchor.isConnected || !anchor.closest('details.message')?.open ||
            anchor.nextElementSibling?.dataset.previewFile !== name) throw Error('Attachment changed');
        const href = liveIndex === undefined ? anchor.getAttribute('href') : await openLiveAttachment(null,anchor,true);
        if (!dialog.open) return;
        if (!href || !(liveIndex === undefined ?
            /^\/api\/workspace\/archive\/(?:trash\/)?\d+\/attachments\/\d+\?original_sha256=[a-f0-9]{64}$/.test(href) :
            href.startsWith(liveAttachmentPath+'/'))) throw Error('Invalid attachment URL');
        const bytes = await previewBytes(href,maxMiB,signal);
        if (!dialog.open) return;
        if (!bytes) {
          message.textContent = 'Для просмотра доступно до '+maxMiB+' МБ. Скачайте файл из письма.';
          return;
        }
        let content;
        if (workbook) {
          const {renderWorkbookPreview} = await import('/static/mail-workbook.js?v=ce-070');
          content = await renderWorkbookPreview(bytes.buffer);
        } else content = plain ? previewText(bytes) : await previewRaster(bytes,name);
        if (!dialog.open) return;
        body.replaceChildren(content);
        message.textContent = '';
        if (!plain && !workbook) {
          let factor = 1;
          const apply = () => {
            content.style.width = content.style.height = factor*100+'%';
            zoom.querySelector('output').value = Math.round(factor*100)+'%';
            zoom.querySelector('[data-file-zoom=out]').disabled = factor===1;
            zoom.querySelector('[data-file-zoom=in]').disabled = factor===8;
            body.scrollTo((body.scrollWidth-body.clientWidth)/2,(body.scrollHeight-body.clientHeight)/2);
          };
          zoom.hidden = false;
          zoom.addEventListener('click', event => {
            const action = event.target.dataset.fileZoom;
            if (!action) return;
            factor = action==='fit' ? 1 : Math.max(1,Math.min(8, factor*(action==='in'?2:0.5)));
            apply();
          });
          apply();
        }
      } catch {
        if (!dialog.open) return;
        message.textContent = 'Не удалось открыть вложение. Попробуйте ещё раз или скачайте файл из письма.';
        retry.hidden = false;
      }
    }
    retry.addEventListener('click', load);
    void load();
  }


  function renderLetterMeta(m) {
    const manifestBinding = m.attachmentManifestBinding;
    const state = attachmentState(m);
    const manifest = state?.manifest;
    // A MIME part is keyed by its ordinal, not its potentially non-unique name.
    const downloadable = new Map();
    if (positiveMailId(m.attachmentEmailId) && Array.isArray(m.attachmentDownloads)) {
      for (const part of m.attachmentDownloads) {
        if (versionedAttachment(part)) downloadable.set(part.part_id, downloadable.has(part.part_id) ? null : part);
      }
    }
    const files = manifest?.attachments ?? (Array.isArray(m.attachments) ? m.attachments : []);
    const bindings = liveAttachmentBindings(files, manifest?.live_attachments ?? m.liveAttachments);
    const unavailable = new Map();
    if (Array.isArray(manifest?.unavailable_attachments)) {
      for (const item of manifest.unavailable_attachments) {
        const index = item?.display_index;
        const reason = unavailableAttachmentReasons.get(item?.reason);
        if (Number.isSafeInteger(index) && index >= 0 && index < files.length) unavailable.set(index, reason);
      }
    }
    const attachments = files.map((name, index) => {
      const part = downloadable.get(index);
      const label = text(name);
      const contents = `${icon('clip')} ${label}`;
      const binding = !unavailable.has(index) && attachmentLink(state, m, bindings.get(index))?.part.binding;
      const href = binding ? `${liveAttachmentPath}/${binding}` : !manifest && part?.filename === name
        ? `/api/workspace/archive/${m.trashed ? 'trash/' : ''}${m.attachmentEmailId}/attachments/${index}?original_sha256=${part.original_sha256}` : '';
      const reason = unavailable.get(index);
      return href
        ? attachmentTile(`<a class="attachment" href="${href}"${binding ? ` data-live-attachment="${index}"` : ''} aria-label="Открыть вложение: ${label}">${contents}</a>`, name)
        : `<div class="attachment">${contents}${reason ? ` <small>${reason}</small>` : ''}</div>`;
    }).join('');
    const manifestControl = state && m.truncated && validAttachmentBinding(manifestBinding) && !manifest
      ? `<div class="mail-controls attachment-manifest">
          <button type="button" class="button" data-mail-action="attachment-manifest">Показать вложения</button>
          <span data-attachment-status role="status"></span>
        </div>` : manifest
      ? `<p class="attachment-status" data-attachment-status tabindex="-1" role="status">${files.length ? `Найдено вложений: ${files.length}.` : 'Вложений нет.'}</p>`
       : state && Array.from(bindings.values()).some(Boolean)
       ? '<p class="attachment-status" data-attachment-status tabindex="-1" role="status"></p>'
      : '';
    return `
       ${attachments}
       ${m.archiveId && (m.originalAvailable ?? m.attachments?.length) ? `<p><a href="/api/workspace/archive/${m.trashed ? 'trash/' : ''}${encodeURIComponent(m.archiveId)}/original">Скачать оригинал письма (.eml)</a></p>` : ''}
      ${m.truncated ? '<p><small>Показано начало письма.</small></p>' : ''}
      ${manifestControl}`;
  }

  function orderedMessages(thread) {
    const oldestFirst = thread.groupPage || (thread.detailArchived && thread.oldestFirst);
    return (readerOrder === 'oldest') === Boolean(oldestFirst) ? thread.messages : [...thread.messages].reverse();
  }

  function compareGroupMessages(a, b) {
    return localDate(a.sortDate) - localDate(b.sortDate) || a.archiveId - b.archiveId;
  }

  function setReaderOrder(value) {
    const order = value === 'oldest' ? 'oldest' : 'newest';
    if (readerOrder === order) return;
    readerOrder = order;
    byId('menuReaderOrder').value = order;
    try { localStorage.setItem(readerOrderKey, order); } catch {}
    const thread = current();
    if (thread?.groupPage?.cursor || thread?.detailRequest?.pageOrder) {
      if (groupPageRequest?.thread === thread) {
        groupPageRequest.controller.abort();
        groupPageRequest = undefined;
      }
      thread.detailRequest?.controller.abort();
      thread.detailRequest = undefined;
      thread.messages = thread.groupPage = null;
      void openLiveThread(thread);
    } else {
      renderReader({keepScroll:true});
    }
  }

  async function loadGroupPage(continuing = false) {
    const thread = current(), page = thread?.groupPage;
    if (!page?.cursor || groupPageRequest) return;
    if (page.expired) {
      thread.messages = thread.groupPage = null;
      mailViewing = explicitRead = undefined;
      await openLiveThread(thread);
      return;
    }
    const request = groupPageRequest = {thread, controller:new AbortController()};
    page.error = '';
    // A continuation already has its progress indicator from the preceding
    // render. Don't re-render every existing card twice for each page.
    if (!continuing) renderReader({keepScroll:true});
    const active = () => current() === thread && thread.groupPage === page && readerOrder === page.order && !request.controller.signal.aborted;
    try {
      const url = new URL(page.url, location.origin);
      url.searchParams.set('cursor', page.cursor);
      const data = await loadJSON(url.pathname + url.search, {cache:'no-store',signal:request.controller.signal});
      if (!active()) return;
      const ids = new Set(thread.messages.map(message => message.archiveId));
      const priorSize = ids.size;
      const merged = [...thread.messages];
      for (const item of data.messages) {
        if (ids.has(item.archive_id)) continue;
        const message = detailMessage(item,thread.source,true);
        promoteMailImageBlock(message);
        merged.push(message);
        ids.add(message.archiveId);
      }
      if (data.next_cursor && (data.next_cursor === page.cursor || ids.size === priorSize)) {
        throw Object.assign(new Error('History cursor did not advance'), {status:409});
      }
      thread.messages = merged.sort(compareGroupMessages);
      page.cursor = data.next_cursor;
      thread.partial = data.partial;
    } catch (error) {
      if (!active()) return;
      page.expired = [404,409].includes(error.status);
      page.error = page.expired ? 'Состав ветки изменился.' : 'Не удалось загрузить продолжение.';
    } finally {
      const more = active() && page.cursor && !page.error;
      if (groupPageRequest === request) groupPageRequest = undefined;
      if (active()) {
        if (more) void loadGroupPage(true);
        renderReader({keepScroll:true, keepAnchor:true});
      }
    }
  }

  function readerSort(thread, fast) {
    if (singleSearchResult(thread)) {
      return thread.searchOpening === 'message-thread' && thread.messages?.length
        ? `<button type="button" class="button search-open-thread" data-action="open-search-thread">${icon('thread')}Открыть ветку</button>` : '';
    }
    const showOrder = (thread?.loadingHistory ? thread.messageCount : thread?.messages?.length ?? thread?.messageCount) > 1 || (fast && (!fast.history || fast.history.partial));
    return showOrder ? `<span class="reader-sort">${icon('order')}<select class="reader-order" aria-label="Порядок писем в переписке">
      <option value="newest">Сначала новые</option><option value="oldest">Сначала старые</option></select>${icon('chevron')}</span>` : '';
  }

  // Where a table or inline answer separates two originals, only the child
  // disclosure follows its parent. The intervening content stays in place.
  function syncLinkedMailQuotes(content) {
    if (!content?.querySelector('[data-mail-quote-parent]')) return;
    const parents = new Map();
    const depths = new Map();
    const blue = depth => 'var(--quote-blue-'+Math.min(depth, 6)+')';
    for (const quote of content.querySelectorAll('details.mail-quote')) {
      const container = quote.parentElement.closest('details.mail-quote');
      const nativeDepth = depths.get(container) || 0;
      const parentId = quote.dataset.mailQuoteParent;
      const parent = parents.get(parentId);
      const depth = 1 + Math.max(nativeDepth, depths.get(parent) || 0);
      depths.set(quote, depth);
      quote.style.setProperty('--quote-line', blue(depth));
      if (parentId) {
        const closed = parent?.closest('details:not([open]), details[hidden]');
        quote.hidden = Boolean(closed && content.contains(closed));
        const missing = Math.min(5, depth - nativeDepth - 1);
        quote.style.setProperty('--offset', 'calc('+missing+' * var(--step))');
        quote.style.setProperty('--ancestor-start', blue(nativeDepth + 1));
        quote.style.setProperty('--ancestor-end', blue(Math.max(1, depth - 1)));
      }
      if (quote.dataset.mailQuoteId) parents.set(quote.dataset.mailQuoteId, quote);
    }
  }

  byId('reader').addEventListener('toggle', event => {
    if (event.target.matches('details.mail-quote')) syncLinkedMailQuotes(event.target.closest('.mail-content'));
  }, true);

  function prepareNewsletter(table, wrap) {
    // Builders use stacks of borderless, single-column tables purely for
    // positioning. Keep actual data tables and tables in quotes untouched.
    const layout = item => item.getAttribute('border') === '0' && item.rows.length &&
      [...item.rows].every(row => row.cells.length === 1 && row.cells[0].tagName === 'TD');
    if (!layout(table) || table.closest('.mail-quote,.mail-signature') ||
        !table.querySelector('h1,h2,h3,ul,.mail-image-blocked,.mail-photo')) return;
    const nested = [...table.querySelectorAll('table')].filter(layout);
    if (nested.length < 3) return;
    wrap.classList.add('mail-newsletter');
    for (const item of [table, ...nested]) {
      item.classList.add('mail-layout');
      item.setAttribute('role','presentation');
    }
    for (const node of table.querySelectorAll('div')) {
      // Some Outlook templates lost display:inline-block during sanitizing.
      // Recover two or more capped columns only when each holds a table.
      if (node.childElementCount > 1 && [...node.children].every(child =>
        child.tagName === 'DIV' && child.style.maxWidth && child.querySelector('table.mail-layout'))) {
        node.classList.add('mail-columns');
      }
      if (/^\d{2,4}px$/.test(node.style.maxWidth) && node.querySelector(':scope > :is(.mail-photo,.mail-image-blocked,a)')) {
        node.style.setProperty('--image-width',node.style.maxWidth);
        node.classList.add('mail-image-slot');
      }
    }
    for (const link of table.querySelectorAll('a[href]')) {
      if (link.textContent.trim() && (link.style.backgroundColor || link.firstElementChild?.style.backgroundColor) &&
          !link.querySelector('img,.mail-image-blocked')) link.classList.add('mail-newsletter-action');
    }
    for (const paragraph of table.querySelectorAll('p')) {
      if (!paragraph.textContent.trim() && !paragraph.querySelector('img,.mail-photo,.mail-image-blocked,a[href]')) {
        paragraph.hidden = true;
      }
    }
    for (const preview of wrap.parentNode.children) {
      if (preview === wrap) break;
      if (preview.tagName === 'DIV' && preview.style.maxWidth === '0px' &&
          parseFloat(preview.style.fontSize) <= 1) preview.hidden = true;
    }
  }

  function hydrateMailContent(card, message) {
    if (card.open) hydrateLetterBody(card, message);
  }

  function hydrateLetterBody(card, message) {
    const content = card.querySelector('[data-mail-content]');
    if (content && message.formatted && !content.dataset.ready) {
      const fragment = mailImageFragment(message.formatted);
      content.dataset.ready = '1';
      delete content.dataset.linked;
      if (!fragment) content.innerHTML = message.formatted.html;
      // Do not move a live iframe: reparenting it would restart its request.
      for (const table of (fragment || content).querySelectorAll('table')) {
        if (table.parentElement?.closest('table')) continue;
        const wrap = document.createElement('div');
        wrap.className = 'mail-table-scroll';
        table.replaceWith(wrap);
        wrap.append(table);
        prepareNewsletter(table, wrap);
      }
      if (fragment) {
        const empty = card.querySelector('[data-mail-empty]');
        if (empty) empty.hidden = true;
        content.replaceChildren(fragment);
      }
      if (!collapse.quotes) for (const quote of content.querySelectorAll('details.mail-quote')) quote.open = true;
      if (!collapse.signatures) for (const signature of content.querySelectorAll('details.mail-signature')) signature.open = true;
      syncLinkedMailQuotes(content);
    }
    for (const root of card.querySelectorAll('.letter-body:not([data-linked]), [data-mail-content]:not([data-linked])')) {
      root.dataset.linked = '1';
      if (root.classList.contains('letter-body')) for (const piece of root.children) {
        if (!piece.dataset.textLines) continue;
        piece.style.display = 'block';
        piece.style.contentVisibility = 'auto';
        piece.style.containIntrinsicBlockSize = 'auto '+piece.dataset.textLines+'lh';
      }
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode()) {
        if (!walker.currentNode.parentElement.closest('a, .mail-photo, .mail-image-unavailable, .mail-image-blocked')) nodes.push(walker.currentNode);
      }
      for (const node of nodes) {
        const source = node.data;
        let end = 0;
        const fragment = document.createDocumentFragment();
        for (const match of source.matchAll(/\b(?:https?:\/\/|www\.)[^\s<>"'«»]+/giu)) {
          let label = match[0].replace(/[.,;:!?…]+$/u, '');
          while (label.endsWith(')') && label.split(')').length > label.split('(').length) label = label.slice(0, -1);
          let url;
          try { url = new URL(/^www\./i.test(label) ? `https://${label}` : label); } catch { continue; }
          if (url.username || url.password || label.includes('\\')) continue;
          const a = document.createElement('a');
          a.href = url.href;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          a.textContent = label;
          fragment.append(source.slice(end, match.index), a);
          end = match.index + label.length;
        }
        if (end) { fragment.append(source.slice(end)); node.replaceWith(fragment); }
      }
    }
  }

  function messagePreview(m) {
    return (m.body || '').slice(0, 400).split('\n').find(line => line.trim() && !line.trimStart().startsWith('>')) || '';
  }

  const followUpLabels = {todo: 'К исполнению', in_progress: 'В процессе', done: 'Завершено'};
  const pendingMarkWrites = new Map();
  const markIdentity = message => positiveMailId(message?.attachmentEmailId) ? message.attachmentEmailId :
    message?.readBinding && (message.bodyLocation || message.readBinding);
  const markKey = (message, field) => JSON.stringify([markIdentity(message), field]);

  // Match the exact endpoint that populated this reader, including custom folder groups.
  function assistantGroup(thread) {
    if (thread?.linked && positiveMailId(thread.archiveAnchor)) return {thread_anchor: thread.archiveAnchor};
    const agent = thread?.agentSource;
    if (positiveMailId(agent?.anchorId) && positiveMailId(agent?.folderId)) {
      return {agent_folder_id: agent.folderId, thread_anchor: agent.anchorId};
    }
    if (thread?.archived === true && thread.source?.path && positiveMailId(thread.archiveAnchor)) {
      return {folder_path: thread.source.path, thread_anchor: thread.archiveAnchor};
    }
    return null;
  }

  function composeSource(message) {
    if (!mailCompose.enabled || !message) return null;
    if (positiveMailId(message.attachmentEmailId)) return {archive_id: message.attachmentEmailId};
    return message.readBinding ? {read_binding: message.readBinding} : null;
  }

  function assistantThreadKey(thread, group = assistantGroup(thread)) {
    return group ? mailAssistant.keyFor(group) : undefined;
  }

  function assistantLauncher(thread) {
    return assistantGroup(thread) ? `<button class="button assistant-launcher" type="button" data-action="hermes"
      aria-haspopup="dialog" aria-label="Hermes по этой ветке" title="Спросить Hermes по этой ветке" aria-controls="mailAssistant" aria-expanded="false"><img src="/static/ai-mark.svg" width="22" height="22" alt="">
      <span>Hermes</span></button>` : '';
  }

  async function openRelated(result, proposal) {
    if (archiveSelection && preferImap && !await loadFolderCatalog(false, undefined, 'archive',
        {path: result.path, valid: () => true})) {
      showToast('Папка недоступна в архиве.', 'error');
      return;
    }
    const target = catalogByPath.get(result.path);
    if (!target || !positiveMailId(result.anchor_id)) {
      showToast('Не удалось открыть папку сохранённого правила. Обновите список папок.', 'error');
      return;
    }
    preferImap = false;
    const loaded = await selectServerFolder(target);
    if (loaded !== 'ok' || serverFolder?.path !== result.path || agentFolder || mailSearch || selected) return;
    const anchor = result.anchor_id;
    let row = threads.find(item => item.archived && (item.archiveAnchor === anchor || item.localArchiveIds?.includes(anchor)));
    if (!row) {
      // The confirmed group may be older than the loaded list page.
      row = {id:'archive-' + anchor, archived:true, archiveAnchor:anchor, archiveRevision:result.revision,
        source:{path:result.path, uid_validity:serverPage?.uid_validity, uids:''}, messages:null,
        subject:proposal.rule.name, messageCount:proposal.messages.length};
      threads.push(row);
    }
    selected = row.id;
    explicitRead = {thread:row};
    showPane('reader');
    renderList();
    await openLiveThread(row, {forceHistory:true});
  }

  function assistantAnchor(thread, message, trigger) {
    const group = assistantGroup(thread);
    const id = message?.attachmentEmailId;
    if (!group || !positiveMailId(id)) return;
    const threadKey = assistantThreadKey(thread, group);
    function cardFor(sourceId) {
      if (assistantThreadKey(current()) !== threadKey) return;
      return [...byId('reader').querySelectorAll('[data-mail-index]')].find(card =>
        messageForCard(card)?.attachmentEmailId === sourceId);
    }
    function revealSource(sourceId) {
      const card = cardFor(sourceId);
      if (!card) return false;
      showPane('reader');
      const target = messageForCard(card);
      explicitRead = {thread: current(), message: target};
      card.open = true;
      selectMailCard(card);
      readOpenedMessage(current(), target, card);
      card.scrollIntoView({block: 'nearest'});
      card.querySelector(':scope > summary').focus({preventScroll: true});
      return true;
    }
    return {
      id, thread, threadKey, group, trigger, revealSource, openRelated,
      senderLabel: [message.sender, message.date].filter(Boolean).join(' · '),
      subject: thread.detailThreadSubject || thread.subject,
      label: [message.subject || thread.subject, message.sender, message.date].filter(Boolean).join(' · '),
      refreshMessage(sourceId) {
        const card = cardFor(sourceId);
        if (card) mailAssistant.syncDraft(card, sourceId, threadKey);
      },
      revealDraft(sourceId, body, draftId) {
        if (revealSource(sourceId)) return mailCompose.apply({archive_id: sourceId}, body, draftId);
      },
    };
  }

  function enableFragmentActions() {
    const actions=byId('fragmentActions'), reader=byId('reader');
    const note=byId('fragmentNote'), ask=byId('fragmentHermes');
    let target, pinned=false, frame;
    function hide() {
      actions.hidden=true;
      target=null;
    }
    function selectionTarget() {
      if (!canViewMail() || readerPageSuspended || needsAccountCatalog || reader.closest('[inert]') ||
          inArchiveTrash() || outgoingFolder() || document.querySelector('dialog:modal')) return;
      const selection=getSelection();
      if (!selection || selection.rangeCount!==1 || selection.isCollapsed) return;
      const range=selection.getRangeAt(0);
      const common=range.commonAncestorContainer;
      const el=common.nodeType===Node.ELEMENT_NODE ? common : common.parentElement;
      const content=el?.closest('.letter-body,[data-mail-content],.hermes-translation[data-state="ready"] > p');
      const card=content?.closest('details.message[open][data-mail-index]');
      if (!card || !reader.contains(card) || el.closest('button,textarea,summary,[contenteditable]')) return;
      const noteId=personal?.quoteId(card);
      const text=selection.toString().trim();
      if (!text) return;
      const message=messageForCard(card);
      const trigger=reader.querySelector('[data-action="hermes"]');
      const anchor=trigger && assistantAnchor(current(),message,trigger);
      const translation=content.closest('.hermes-translation');
      const job=anchor && translation && mailAssistant.translationJob(anchor);
      const info=anchor && (!translation || job) ? {
        key:anchor.threadKey,id:anchor.id,text:text.slice(0,6001),subject:message.subject || anchor.subject,job
      } : null;
      if (!info && !noteId) return;
      return {card,range,info,noteId,quote:text.slice(0,16001)};
    }
    function show() {
      if (pinned) return;
      const selected=selectionTarget();
      if (!selected) { hide(); return; }
      const {range,...snapshot}=selected;
      ask.hidden=!snapshot.info;
      note.hidden=!snapshot.noteId;
      if (snapshot.info) mailAssistant.captureSelection(snapshot.info);
      const rect=range.getBoundingClientRect(), bounds=reader.getBoundingClientRect();
      const pad=8, left=Math.max(pad,bounds.left+pad), edge=Math.min(innerWidth,bounds.right)-pad;
      actions.style.maxWidth=Math.floor(edge-left)+'px';
      actions.hidden=false;
      const h=actions.offsetHeight, w=actions.offsetWidth, right=edge-w;
      const bottom=Math.min(innerHeight,bounds.bottom)-h-pad;
      const top=rect.bottom+h+24<bottom+h ? rect.bottom+16 : rect.top-h-12;
      if (!rect.height || rect.bottom<bounds.top || rect.top>bounds.bottom || right<left) { hide(); return; }
      target=snapshot;
      actions.style.left=Math.max(left,Math.min(right,(rect.left+rect.right-w)/2))+'px';
      actions.style.top=Math.max(pad,Math.min(bottom,top))+'px';
    }
    document.addEventListener('selectionchange',()=>{
      cancelAnimationFrame(frame);
      frame=requestAnimationFrame(show);
    });
    document.addEventListener('scroll',hide,true);
    window.addEventListener('resize',hide);
    window.addEventListener('pagehide',hide);
    document.addEventListener('pointerdown',event=>{
      pinned=actions.contains(event.target);
      if (!pinned) hide();
      else if (event.pointerType==='mouse') event.preventDefault();
    },true);
    window.addEventListener('pointercancel',()=>{ pinned=false; hide(); });
    window.addEventListener('pointerup',()=>{ pinned=false; });
    document.addEventListener('keydown',event=>{ if (event.key==='Escape') hide(); });
    actions.addEventListener('click',event=>{
      const button=event.target.closest('button');
      if (!button || button.hidden || actions.hidden) return;
      const next=target;
      hide();
      if (!next?.card.isConnected || !next.card.open || !canViewMail()) return;
      if (button===ask && next.info) {
        const trigger=reader.querySelector('[data-action="hermes"]');
        const anchor=trigger && assistantAnchor(current(),messageForCard(next.card),trigger);
        if (!anchor || anchor.id!==next.info.id || anchor.threadKey!==next.info.key) return;
        selectMailCard(next.card);
        getSelection()?.removeAllRanges();
        mailAssistant.openSelection(anchor,next.info);
        return;
      }
      if (button!==note || personal?.quoteId(next.card)!==next.noteId) return;
      selectMailCard(next.card);
      getSelection()?.removeAllRanges();
      void personal.quote(next.card,next.noteId,next.quote);
    });
  }
  const hermesFilters = byId('hermesSearchFilters');
  const currentSearch = () => mailSearch?.params?.conditions ? mailSearch.params : null;
  mailAssistant.attachDesk(showToast, {
    currentSearch,
    results(params) {
      if (byId('flagTasksOpen')?.getAttribute('aria-pressed')==='true') byId('flagTasksOpen').click();
      byId('search').value = params.q;
      byId('searchScope').value = 'archive';
      startSearch(true,params);
      hermesFilters.focus({preventScroll:true});
    },
    openMessage(id,subject,sender) {
      if (byId('flagTasksOpen')?.getAttribute('aria-pressed')==='true') byId('flagTasksOpen').click();
      void openFlaggedMessage({archive_id:id,key:'today-'+id,subject,sender},false,true);
    }
  });
  hermesFilters.addEventListener('click',()=>mailAssistant.openMailbox(null,'search'));
  enableFragmentActions();

  function syncAssistantSelection(thread, message) {
    const trigger = byId('reader').querySelector('[data-action="hermes"]');
    const anchor = trigger && assistantAnchor(thread, message, trigger);
    if (trigger) trigger.disabled = !anchor;
    mailAssistant.syncSelection(anchor);
  }

  byId('mailboxHermes').hidden = false;
  byId('mailboxHermes').addEventListener('click', () => {
    const trigger = byId('reader').querySelector('[data-action="hermes"]');
    const card = byId('reader').querySelector('[data-active-mail]');
    const anchor = trigger && card && assistantAnchor(current(), messageForCard(card), trigger);
    mailAssistant.openMailbox(anchor);
  });

  function syncMessageActions(card, message) {
    const slot = card.querySelector('[data-message-actions]');
    if (!slot) return;
    const id = message?.attachmentEmailId;
    mailAssistant.syncDraft(card, id, assistantThreadKey(current()));
    const archived = positiveMailId(id);
    const canCompose = Boolean(composeSource(message));
    const canTrash = Boolean(messageTrashSource(message));
    slot.toggleAttribute('data-compose-enabled', canCompose);
    slot.hidden = !archived && !canCompose && !canTrash && !planner?.messageTarget(current(), message);
    for (const control of slot.querySelectorAll('[data-compose-mode]')) control.hidden = !canCompose;
    slot.querySelector('[data-action="archive-trash"]').hidden = !canTrash;
    slot.querySelector('[data-action="archive-move"]').hidden = !archived;
    if (slot.hidden) return;
    const supported = Boolean(assistantGroup(current()));
    const archiveLink = slot.querySelector('[data-assistant-archive]');
    archiveLink.hidden = !archived || supported || !(message.originalAvailable || positiveMailId(message.archiveId));
    slot.querySelector('.compose-more').hidden = !archived && !canTrash;
    if (!archiveLink.hidden) archiveLink.href = '/mail/thread/' + id;
    const priority = slot.querySelector('[data-action="important"]');
    priority.hidden = !markIdentity(message);
    priority.setAttribute('aria-pressed',String(message.isImportant===true));
    priority.disabled = pendingMarkWrites.has(markKey(message,'is_important'));
    priority.title = message.isImportant ? 'Снять отметку «Важно»' : 'Отметить как важное';
    priority.setAttribute('aria-label',priority.title);
    const favorite = slot.querySelector('[data-action="favorite"]');
    favorite.hidden = !markIdentity(message);
    favorite.setAttribute('aria-pressed', String(message.isFavorite === true));
    favorite.disabled = pendingMarkWrites.has(markKey(message, 'is_favorite'));
    favorite.title = message.isFavorite ? 'Убрать из избранного' : 'В избранное';
    favorite.setAttribute('aria-label', favorite.title);
    const flag = slot.querySelector('[data-mail-follow-up]');
    flag.hidden = !markIdentity(message) || (message.followUp === undefined && !message.readBinding);
    const control = flag.querySelector('select');
    const pending = pendingMarkWrites.get(markKey(message, 'follow_up'));
    control.value = (pending ? pending.value : message.followUp) ?? '';
    const flagLabel = 'Флаг задачи: ' + (followUpLabels[control.value] ?? 'без флага');
    control.title = flagLabel;
    control.setAttribute('aria-label', flagLabel);
    flag.classList.toggle('is-flagged', Boolean(control.value));
    flag.dataset.followUp = control.value;
    control.setAttribute('aria-disabled', String(Boolean(pending)));
  }

  // Split only an unambiguous display name and mailbox. Keep raw addresses as supplied.
  function displayContact(value, recipient = false) {
    const parts = typeof value === 'string' && /^([^<>]+?)\s*<([^<>\s]+@[^<>\s]+)>$/.exec(value);
    if (!parts || !parts[1].trim() || parts[1].trim() === parts[2]) {
      return recipient ? `<span class="address-chip">${text(value)}</span>` : text(value);
    }
    const label = `${text(parts[1])} <span class="contact-mailbox">&lt;${text(parts[2])}&gt;</span>`;
    if (!recipient) return label;
    return `<button type="button" class="address-chip" data-contact aria-expanded="false"
      title="${text(parts[2])}" aria-label="${text(value)}">${label}</button>`;
  }

  function renderMessageSummary(m, t, threadSubject) {
    const folderLabel = m.folder || catalogByPath.get(m.reportedFolder)?.label || m.reportedFolder;
    const subject = typeof m.subject === 'string' && m.subject.trim() &&
      comparableSubject(m.subject) !== comparableSubject(threadSubject) ? m.subject : '';
    return `<span class="avatar${m.own ? ' own' : ''}" aria-hidden="true">${text(m.initials)}</span><span class="msg-heading"><strong>${archiveEnabled && !m.trashed && contactEmail(m.sender)
        ? `<button type="button" aria-haspopup="dialog" class="sender-contact" title="Открыть карточку контакта">${displayContact(m.sender)}</button>`
        : displayContact(m.sender)}</strong>${attachmentIndicator(m.hasAttachments)}
      ${subject ? `<span class="msg-subject"><span class="msg-subject-label">Тема: </span>${text(subject)}</span>` : ''}
       <small class="msg-preview">${text(messagePreview(m))}</small>
      <small class="msg-role">${folderLabel ? `Папка: ${text(folderLabel)}` : t.source ? 'Письмо' : (m.own ? 'Исходящее' : 'Входящее')}</small>
      ${Object.hasOwn(followUpLabels, m.followUp) || m.isImportant || m.isFavorite ? `<span class="mark-set">${m.isImportant ? markBadge('important') : ''}${Object.hasOwn(followUpLabels, m.followUp) ? markBadge(m.followUp) : ''}${m.isFavorite ? markBadge('favorite') : ''}</span>` : ''}</span>
       <span class="date">${text(m.date)}</span><span class="arrow">${icon('chevron')}</span>`;
  }

  function comparableSubject(subject) {
    return (typeof subject === 'string' ? subject : '')
      .replace(/^(?:\s*(?:re|fw|fwd|aw|ре|фв|ответ|пересл)\s*(?:\[\d+\]|\(\d+\))?\s*:)+/iu, '')
      .replace(/\s+/gu, ' ').trim().toLowerCase();
  }

  const recipientLabels = {to: 'Кому', cc: 'Копия'};
  const visibleRecipients = 3;

  function recipientList(message, field) {
    const addresses = message[field].filter(value => typeof value === 'string' && value.trim());
    if (!addresses.length) return field === 'to' ? 'Не указано' : '';
    const viewing = message.trashed ? message : mailViewing;
    const expanded = viewing.expandedRecipients?.get(mailSelectionKey(message))?.has(field) ?? false;
    const shown = expanded ? addresses : addresses.slice(0, visibleRecipients);
    const chips = shown.map(address => displayContact(address, true)).join(' ');
    if (addresses.length <= visibleRecipients) return chips;
    const caption = expanded ? 'Свернуть' : `Ещё ${addresses.length - visibleRecipients}`;
    return chips + ` <button type="button" class="recipient-toggle" data-recipient-toggle="${field}" aria-expanded="${expanded}" aria-label="${caption} · ${recipientLabels[field]}">${caption}</button>`;
  }

  function renderMessageHeaders(message) {
    return Object.entries(recipientLabels).map(([field, label]) => {
      if (!Array.isArray(message[field])) return '';
      const contents = recipientList(message, field);
      return contents ? `<dt>${label}:</dt><dd>${contents}</dd>` : '';
    }).join('');
  }

  function toggleRecipients(button) {
    const card = button.closest('details.message');
    const message = inArchiveTrash() ? trashFolder.message : messageForCard(card);
    if (!message) return;
    const viewing = message.trashed ? message : mailViewing;
    const expanded = viewing.expandedRecipients ??= new Map();
    const key = mailSelectionKey(message);
    const fields = expanded.get(key) ?? new Set();
    const field = button.dataset.recipientToggle;
    if (fields.has(field)) fields.delete(field);
    else fields.add(field);
    expanded.set(key, fields);
    const list = button.parentElement;
    list.innerHTML = recipientList(message, field);
    if (!message.trashed) renderedMail.headers[Number(card.dataset.mailIndex)] = renderMessageHeaders(message);
    list.querySelector(`[data-recipient-toggle="${field}"]`).focus({preventScroll: true});
  }

  // Only an explicit row/card activation creates this intent. Rendering, sorting,
  // loading a history snapshot and opening <details> programmatically never do.
  function readIdentity(message) {
    if (!message) return undefined;
    if (message.bodyLocation) return `imap:${message.bodyLocation}`;
    const id = message.archiveId ?? message.id;
    return Number.isSafeInteger(id) && id > 0 ? `archive:${id}` : undefined;
  }

  function archiveReadKey(id, path) { return JSON.stringify([id, path ?? null]); }
  function operationKey(thread, message) {
    if (thread?.archived !== false && !(!message.archiveId && message.readBinding)) {
      return archiveReadKey(message.archiveId ?? message.id, message.reportedFolder);
    }
    return readIdentity(message) ?? message.readBinding;
  }

  // A list reload can replace a row object before its write settles. Match
  // the stable row within the account, folder and (for IMAP) UID epoch.
  const readRowKey = t => JSON.stringify([t.id, t.source?.path, t.source?.uid_validity, t.agentSource?.folderId]);
  function readFeedback(thread) {
    if (!pendingReads.size && !failedReads.size) return;
    const key = readRowKey(thread);
    for (const op of pendingReads.values()) {
      if (op.rowKey === key && op.optimistic) return {state: 'pending', label: 'Сохраняем отметку прочтения…'};
    }
    if (thread.unread) {
      for (const failure of failedReads.values()) if (failure.rowKey === key) return failure;
    }
  }

  const readHint = document.createElement('div');
  readHint.id = 'readHint';
  readHint.setAttribute('role', 'tooltip');
  readHint.hidden = true;
  document.body.append(readHint);
  let hintOwner;
  function hideReadHint() {
    hintOwner?.removeAttribute('aria-describedby');
    hintOwner = undefined;
    readHint.hidden = true;
  }
  function showReadHint(row) {
    const dot = row?.querySelector('.dot');
    if (!dot || !row.dataset.readState || !dot.getClientRects().length) return;
    hideReadHint();
    hintOwner = row;
    row.setAttribute('aria-describedby', readHint.id);
    readHint.textContent = dot.getAttribute('aria-label');
    readHint.hidden = false;
    const rect = dot.getBoundingClientRect();
    const {width, height} = readHint.getBoundingClientRect();
    readHint.style.left = Math.max(8, Math.min(rect.left - 8, innerWidth - width - 8)) + 'px';
    readHint.style.top = Math.max(8, rect.bottom + height + 18 < innerHeight ?
      rect.bottom + 10 : rect.top - height - 10) + 'px';
  }
  const readDotSelector = '.thread[data-read-state] .dot';
  const readRows = byId('rows');
  readRows.addEventListener('pointerover', event => {
    if (event.pointerType !== 'touch' && event.target.matches(readDotSelector)) showReadHint(event.target.closest('.thread'));
  });
  readRows.addEventListener('pointerout', event => {
    if (event.pointerType !== 'touch' && event.target.matches(readDotSelector)) hideReadHint();
  });
  readRows.addEventListener('focusin', event => {
    if (event.target.matches('.thread[data-read-state]:focus-visible')) showReadHint(event.target);
  });
  readRows.addEventListener('focusout', hideReadHint);
  readRows.addEventListener('scroll', hideReadHint, {passive: true});
  window.addEventListener('resize', hideReadHint);
  document.addEventListener('pointerdown', hideReadHint, true);
  document.addEventListener('keydown', event => { if (event.key === 'Escape') hideReadHint(); });

  function syncReadDot(row, thread) {
    const status = readFeedback(thread);
    // A replacement row can still have the server's pre-write unread flag.
    // Keep that flag for rollback, but don't flash bold text before the ACK.
    if (thread.archived === false && thread.source && !thread.source.uids.includes(',')) {
      const {path, uid_validity, uids} = thread.source;
      const location = imapMailImageKey(path, uid_validity, Number(uids));
      row.classList.toggle('unread', Boolean(thread.unread && !(location && pendingReads.get('imap:' + location)?.optimistic)));
    }
    if (status) row.dataset.readState = status.state;
    else delete row.dataset.readState;
    let dot = row.querySelector('.dot');
    if (!thread.unread && !status) dot?.remove();
    else {
      if (!dot) {
        dot = document.createElement('span');
        dot.className = 'dot';
        row.querySelector('.row-top').prepend(dot);
      }
      dot.setAttribute('aria-label', status?.label ?? 'Непрочитано');
    }
    if (hintOwner === row) {
      if (status) showReadHint(row);
      else hideReadHint();
    } else if (status && row.matches(':focus-visible')) {
      showReadHint(row);
    }
  }

  function syncListReadFeedback(items) {
    if (hintOwner && !hintOwner.isConnected) hideReadHint();
    if (!pendingReads.size && !failedReads.size) return;
    readRows.querySelectorAll('[data-thread]').forEach((row, i) => syncReadDot(row, items[i]));
  }

  function paintReadProgress(card, message) {
    const operation = pendingReads.get(operationKey(current(), message));
    if (operation) card.classList.remove('unread');
  }

  function repaintReadProgress() {
    byId('reader').querySelectorAll('[data-mail-index]').forEach(card => {
      const message = messageForCard(card);
      if (message) paintReadProgress(card, message);
    });
  }

  async function saveOpenedMessage(payload, active) {
    const options = {method: 'POST', headers: {'Content-Type': 'application/json',
      ...(payload.archive_id && {Prefer: 'respond-async'})}, body: JSON.stringify(payload)};
    for (let attempt = 0; active(); attempt++) {
      try {
        return await loadJSON('/api/workspace/message-read', options, {readBusy: true});
      } catch (error) {
        // Only a refused queue admission proves the server did not start a write.
        if (error.status !== 503 || error.code !== 'read_sync_busy' || attempt >= 2 || !active()) throw error;
        const seconds = /^\d+$/.test(error.retryAfter ?? '') ? Number(error.retryAfter) : 2;
        if (seconds > 15) throw error;
        await new Promise(resolve => setTimeout(resolve, Math.max(1, seconds) * 1000));
      }
    }
  }

  function updateThreadUnread(thread) {
    // IMAP list rows describe their local UID group. Cross-folder history can
    // contain unread messages belonging to another row.
    let members = thread.messages ?? [];
    let complete = !thread.partial && (!representativeView || Boolean(representativeView.history));
    if (thread.searchHit || thread.importantEntry) {
      members = members.filter(message => message.folderAnchor);
      complete = members.length === 1;
    } else if (thread.source && thread.archived && thread.localArchiveIds?.length) {
      const ids = new Set(thread.localArchiveIds);
      members = members.filter(message => ids.has(message.archiveId));
      complete = members.length === ids.size;
    } else if (thread.source && thread.archived === false) {
      const uids = new Set(thread.source.uids.split(','));
      members = members.filter(m => m.reportedFolder === thread.source.path && uids.has(String(m.bodyUid)));
      complete = members.length === uids.size;
    }
    const optimistic = m => pendingReads.get(operationKey(thread, m))?.optimistic;
    if (members.some(m => m.unread && !optimistic(m))) thread.unread = true;
    else if (complete && members.length && members.every(m => m.unread === false || optimistic(m))) thread.unread = false;
  }

  function updateReadAppearance(thread, message, unread) {
    message.unread = unread;
    if (thread.searchHit && message.folderAnchor) {
      thread.searchHit.unread = thread.unread = unread;
    }
    const key = readIdentity(message);
    for (const other of thread.messages ?? []) {
      if (other === message || (key && readIdentity(other) === key)) other.unread = unread;
    }
    updateThreadUnread(thread);
    if (renderedMail?.thread === thread) {
      byId('reader').querySelectorAll('[data-mail-index]').forEach(card => {
        const m = messageForCard(card);
        if (typeof m?.unread === 'boolean') card.classList.toggle('unread', m.unread &&
          !pendingReads.get(operationKey(thread, m))?.optimistic);
      });
    }
    if (!threads.includes(thread)) return;
    if (filter === 'unread') { renderList(); return; }
    const row = [...byId('rows').querySelectorAll('[data-thread]')].find(button => button.dataset.thread === thread.id);
    if (!row) return;
    row.classList.toggle('unread', thread.unread);
    syncReadDot(row, thread);
  }

  function readOpenedMessage(thread, message, card) {
    if (!explicitRead || explicitRead.thread !== thread || !canViewMail() || !card?.open || !message) return;
    // A non-leading IMAP hit can initially be just a header. Wait for the
    // verified body before marking it read, including after a retry.
    if (thread.searchHit && message.bodyBinding) return;
    if (explicitRead.archiveId && message.archiveId !== explicitRead.archiveId) return;
    const key = readIdentity(message);
    if (explicitRead.message && explicitRead.message !== message && (!key || readIdentity(explicitRead.message) !== key)) return;
    if (message.unread !== true && !message.readSyncPending) { explicitRead = undefined; return; }
    const liveMessage = thread.source && thread.archived === false;
    if (liveMessage && !message.readBinding) {
      const fast = representativeView;
      if (fast?.thread === thread && fast.history?.snapshot && !fast.historyRequest && !fast.historyError) {
        void loadRepresentativeHistory(fast);
      }
      return;
    }
    const archiveId = message.archiveId ?? message.id;
    if (!liveMessage && !(Number.isSafeInteger(archiveId) && archiveId > 0)) return;
    const payload = liveMessage ? {read_binding: message.readBinding} :
      {archive_id: archiveId, ...(message.reportedFolder && {folder: message.reportedFolder})};
    explicitRead = undefined;
    submitOpenedMessage(thread,message,payload,liveMessage);
  }

  function submitOpenedMessage(thread,message,payload,liveMessage) {
    const key = readIdentity(message);
    const requestKey = operationKey(thread, message);
    if (pendingReads.has(requestKey)) return;
    const operation = {thread, rowKey: readRowKey(thread), optimistic: true}, account = readerAccountContext;
    failedReads.delete(requestKey);
    pendingReads.set(requestKey, operation);
    const active = () => pendingReads.get(requestKey) === operation &&
      readerAccountContext === account && !readerPageSuspended && !needsAccountCatalog;
    const folderEntry = catalogByPath.get(message.reportedFolder);
    const countField = liveMessage ? 'imap_unread_count' : 'unread_count';
    const before = folderEntry && displayCount(folderEntry, countField);
    const countKey = JSON.stringify([message.reportedFolder, countField]);
    let hold;
    const decrement = message.unread === true && before > 0;
    if (decrement) {
      hold = heldUnreadCounts.get(countKey) ?? {writes:0};
      hold.value = before - 1;
      hold.writes++;
      heldUnreadCounts.set(countKey, hold);
      paintCatalogUnread();
    }
    const previouslyUnread = message.unread === true;
    updateReadAppearance(thread, message, false);
    operation.promise=saveOpenedMessage(payload, active).then(result => {
      if (!active()) return;
      if (result?.is_read !== true) throw Error('Read was not saved');
      if (thread.searchHit && message.folderAnchor) thread.searchReceipt = requestKey;
      if (thread.inlineTask) flagDesk?.refresh(true);
      savedReads.set(requestKey, ++readRevision);
      if (savedReads.size > 2048) savedReads.delete(savedReads.keys().next().value);
      if (serverFolder && filter === 'unread' && current() === thread) thread.readInFilter = true;
      if (liveMessage && !threads.includes(thread) && serverFolder?.path === thread.source.path &&
          serverPage?.archived === false && serverPage.uid_validity === thread.source.uid_validity) {
        refreshLiveReadList = true;
      }
      message.readSyncPending = result.imap === 'pending';
      for (const other of thread.messages ?? []) {
        if (key && readIdentity(other) === key) other.readSyncPending = message.readSyncPending;
      }
      updateReadAppearance(thread, message, false);
      if (liveMessage) evictReaderHistory(entry => entry.cards.some(m => m.folder === message.reportedFolder &&
        m.epoch === message.bodyEpoch && m.uid === message.bodyUid));
    }).catch(error => {
      if (!active()) return;
      operation.optimistic = false;
      if (hold) {
        hold.value++;
        paintCatalogUnread();
      }
      const reason = error.code === 'read_sync_busy' ? 'Сервер занят.' :
        error.status === 409 ? 'Письмо изменилось. Обновите список.' :
        [401, 403].includes(error.status) ? 'Требуется повторный вход.' :
        [502, 503, 504].includes(error.status) ? 'Сервер не подтвердил сохранение. Откройте письмо повторно.' :
        'Откройте письмо ещё раз, чтобы повторить.';
      updateReadAppearance(thread, message, previouslyUnread);
      if (!previouslyUnread) return;
      const label = 'Не удалось сохранить отметку прочтения. ' + reason;
      // The reader can outlive a filtered row or contain mail from another
      // folder. Don't invent an unread dot on a locally read conversation.
      if (threads.some(row => row.unread && readRowKey(row) === operation.rowKey)) {
        failedReads.set(requestKey, {rowKey: operation.rowKey, state: 'error', label});
        if (failedReads.size > 128) failedReads.delete(failedReads.keys().next().value);
      } else {
        showToast(label, 'warning');
      }
    }).finally(() => {
      if (pendingReads.get(requestKey) === operation) {
        const refreshCounts = active();
        pendingReads.delete(requestKey);
        if (hold) { hold.writes--; hold.revision = ++readRevision; }
        if (threads.length && !inArchiveTrash()) renderList();
        repaintReadProgress();
        if (refreshCounts && !pendingReads.size) {
          void loadFolderCatalog();
          const refresh = refreshLiveReadList || filter === 'unread';
          refreshLiveReadList = false;
          if (serverFolder && refresh && listStatus !== 'error') void loadServerThreads(false, true);
        }
      }
    });
  }

  function renderMessage(m, i, t, summary, headers, representative = false, initiallyOpen = i === 0) {
    const unread = m.unread ?? ((representative || (!representativeView && i === 0)) && t.unread);
    const moveHint = '<dl class="message-headers" data-move-hint hidden><dt>Перенос:</dt><dd></dd></dl>';
    const pending = !initiallyOpen || m.bodyBinding;
    return `<details class="message${unread ? ' unread' : ''}" data-mail-index="${i}"${representative ? ' data-reader-selected' : ''} ${initiallyOpen ? 'open' : ''}>
       <summary data-message-summary>${summary}</summary>
       <dl class="message-headers" data-message-headers>${headers}</dl>
       ${representative ? '' : moveHint}
       <div class="letter"${pending ? ' data-pending' : ''}>${pending ? '' : renderLetter(m)}</div>
       <div class="message-actions" data-message-actions role="group" aria-label="Действия с письмом" hidden>
         ${Object.entries(mailCompose.modes).map(([mode, label]) => `<button class="message-tool" type="button" data-compose-mode="${mode}" aria-label="${label}" title="${label}">${icon(mode)}<span class="compose-action-label">${text(label)}</span></button>`).join('')}
         ${mailCommands ? '<button class="message-tool" type="button" data-mail-commands title="Команды письма" aria-label="Команды письма" aria-haspopup="dialog">'+byId('mailCommandsOpen').innerHTML+'</button>' : ''}
         <button class="message-tool compose-more" type="button" data-compose-more aria-label="Другие действия письма" aria-expanded="false">${icon('more')}</button>
         <a class="button" data-assistant-archive hidden>Открыть архивную ветку для AI</a>
         <button class="message-tool" type="button" data-action="important" aria-pressed="false" aria-label="Важно" hidden>${icon('important')}</button>
         <button class="message-tool" type="button" data-action="favorite" aria-pressed="false" aria-label="В избранное" hidden>${icon('star')}</button>
         <label class="message-tool" data-mail-follow-up hidden>${icon('flag')}<select aria-label="Флаг задачи">
           <option value="">Без флага</option><option value="todo">К исполнению</option>
           <option value="in_progress">В процессе</option><option value="done">Завершено</option>
         </select></label>
         <button class="message-tool" type="button" data-action="archive-move" aria-haspopup="dialog"
           aria-label="Переместить письмо в папку" title="Переместить письмо в папку">${icon('folder-move')}</button>
         <button class="message-tool" type="button" data-action="archive-trash" aria-haspopup="dialog" aria-keyshortcuts="Delete"
           aria-label="Удалить письмо" title="Удалить письмо (Delete)">${icon('trash')}</button>
       </div>
       ${representative ? moveHint : ''}
     </details>`;
  }

  const moveSourceKey = source => JSON.stringify(source.email_id
    ? ['archive', source.folder, source.email_id, source.archive_revision]
    : [source.account_key, source.folder, source.uid_validity, source.uid]);
  const threadMoveTarget = (anchor, item) => anchor.email_id
    ? item?.path !== anchor.folder && archiveDestination(item, true)
    : moveEnabled && validMoveTarget(item);
  // A target matching the anchor folder may still receive checked messages from
  // other folders; the preview marks messages already at the destination.
  const validMoveTarget = item => item?.move_target === true && item.selectable && !item.folder_conflict;
  const messageMoveState = item => item?.selectable === true && !item.folder_conflict &&
    (item.kind === 'sent' && item.move_target === false ? 'sent_opt_in' :
      (item.kind === 'folder' || item.kind === 'inbox') && validMoveTarget(item) && 'eligible');
  const messageSummarySelector = '#reader > .reader-inner > .messages > .message > summary[data-message-summary]';

  function liveMoveAccount(thread) {
    const account = thread?.moveAnchor?.account_key;
    const source = thread?.source;
    if (account && source && source.path === serverFolder?.path && catalogByPath.get(source.path)?.selectable && !catalogByPath.get(source.path)?.folder_conflict &&
        serverPage?.path === serverFolder?.path &&
        serverPage.liveOnly && serverPage.archived === false && thread.archived === false &&
        serverPage.uid_validity === source.uid_validity && serverPage.account_key === account) return account;
  }

  function checkedMessageMoveAnchor(anchor, account, source) {
    if (account && anchor?.account_key === account && typeof anchor.folder === 'string' && anchor.folder &&
        imapMailNumber(anchor.uid_validity) && imapMailNumber(anchor.uid) &&
        (anchor.folder !== source.path || anchor.uid_validity === source.uid_validity)) {
      return {folder: anchor.folder, uid_validity: anchor.uid_validity, uid: anchor.uid, account_key: account};
    }
  }

  function availableMoveAnchor(row) {
    if (!row?.isConnected || !row.closest('#rows') || movePending || moveSession ||
        !moveCatalogAvailable ||
        listStatus === 'loading' || listStatus === 'error') return;
    const thread = threads.find(thread => thread.id === row.dataset.thread);
    if (thread?.archiveMoveAnchor && serverPage?.archived === true) {
      const anchor = thread.archiveMoveAnchor;
      const source = catalogByPath.get(anchor.folder);
      if (anchor.folder === serverFolder?.path && source?.selectable && !source.folder_conflict &&
          !blockedMoveSources.has(moveSourceKey(anchor)) && catalogItems.some(item => threadMoveTarget(anchor, item))) return anchor;
      return;
    }
    const anchor = thread?.moveAnchor;
    if (moveEnabled && anchor && anchor.folder === serverFolder?.path && catalogByPath.has(anchor.folder) &&
        serverPage?.account_key === anchor.account_key && serverPage.uid_validity === anchor.uid_validity &&
        !blockedMoveSources.has(moveSourceKey(anchor)) && catalogItems.some(validMoveTarget)) return anchor;
  }

  function confirmedMessageMoveAnchor(summary) {
    if (!summary?.isConnected || !summary.matches(messageSummarySelector) ||
        !canViewMail() || !moveEnabled || !moveCatalogAvailable ||
        listStatus === 'loading' || listStatus === 'error') return;
    const thread = current();
    const anchor = messageForCard(summary.parentElement)?.moveAnchor;
    if (anchor && thread?.detailLiveOnly && thread.detailMoveAccount === anchor.account_key &&
        liveMoveAccount(thread) === anchor.account_key && !blockedMoveSources.has(moveSourceKey(anchor))) return anchor;
  }

  function messageMoveAnchor(summary) {
    if (!narrowWorkspace.matches) return confirmedMessageMoveAnchor(summary);
  }

  const hasMessageMoveDestination = folder => catalogItems.some(item => item.path !== folder && validMoveTarget(item));

  function availableMessageMoveAnchor(summary) {
    if (movePending || moveSession) return;
    const anchor = messageMoveAnchor(summary);
    if (anchor && messageMoveState(catalogByPath.get(anchor.folder)) &&
        hasMessageMoveDestination(anchor.folder)) return anchor;
  }

  function currentDragAnchor(drag) {
    if (drag.scope !== 'message') return availableMoveAnchor(drag.row);
    if (catalogByPath.get(drag.anchor.folder) === drag.source) return availableMessageMoveAnchor(drag.row);
  }

  function canVerifyWarmMessageMove(summary) {
    const state = representativeView;
    const message = messageForCard(summary?.parentElement);
    if (!summary?.isConnected || !summary.matches(messageSummarySelector) ||
        !state?.warmSnapshot || !message?.bodyLocation || !message.bodyContext || !currentRepresentative(state) ||
        !canViewMail() || narrowWorkspace.matches || !moveEnabled || !moveCatalogAvailable || movePending || moveSession ||
        listStatus === 'loading' || listStatus === 'error' || availableMessageMoveAnchor(summary)) return false;
    const account = liveMoveAccount(state.thread);
    const {reportedFolder: folder, bodyEpoch: uid_validity, bodyUid: uid} = message;
    return Boolean(account && messageMoveState(catalogByPath.get(folder)) && hasMessageMoveDestination(folder) &&
      !blockedMoveSources.has(moveSourceKey({account_key: account, folder, uid_validity, uid})));
  }

  function inactiveMessageMoveReason(summary) {
    if (!moveEnabled) return '';
    if (movePending || moveSession) return 'Дождитесь завершения текущего переноса.';
    if (!moveCatalogAvailable) return 'Список серверных папок недоступен.';
    const message = messageForCard(summary.parentElement);
    const folder = catalogByPath.get(message?.moveAnchor?.folder ?? message?.reportedFolder);
    if (folder?.selectable && folder.move_target === false && folder.kind !== 'sent') {
      return 'Письма из этой папки защищены от переноса.';
    }
    if (message?.moveAnchor && blockedMoveSources.has(moveSourceKey(message.moveAnchor))) {
      return 'Результат предыдущего переноса не подтверждён.';
    }
    const confirmed = confirmedMessageMoveAnchor(summary);
    if (confirmed && messageMoveState(folder)) {
      if (!hasMessageMoveDestination(confirmed.folder)) return 'Нет доступной папки назначения.';
      if (narrowWorkspace.matches) return 'Для перетаскивания расширьте окно.';
    }
    return 'Расположение письма на сервере не подтверждено.';
  }

  function syncMoveRows() {
    for (const row of byId('rows').querySelectorAll('[data-thread]')) {
      const canMove = Boolean(availableMoveAnchor(row));
      row.draggable = canMove;
      if (canMove) {
        row.setAttribute('aria-keyshortcuts', 'Shift+M');
        row.title = narrowWorkspace.matches ? (selection && selectionContext() ? 'Удерживайте для выбора' : 'Удерживайте для переноса') : 'Перетащите в папку или нажмите Shift+M';
      } else {
        row.removeAttribute('aria-keyshortcuts');
        row.removeAttribute('title');
      }
    }
    for (const summary of byId('reader').querySelectorAll(messageSummarySelector)) {
      const canMove = Boolean(availableMessageMoveAnchor(summary));
      const hint = summary.parentElement.querySelector(':scope > [data-move-hint]');
      const archiveMove = summary.parentElement.querySelector('[data-action="archive-move"]');
      const canFile = archiveMove && canMoveArchiveMessage(messageForCard(summary.parentElement));
      if (archiveMove) archiveMove.hidden = !canFile;
      const reason = canMove || canFile ? '' : inactiveMessageMoveReason(summary);
      const verify = canVerifyWarmMessageMove(summary);
      const details = hint.lastElementChild;
      if (details.textContent !== reason) details.textContent = reason;
      let button = summary.querySelector('[data-action="history-move-verify"]');
      if (verify) {
        if (!button) {
          button = document.createElement('button');
          button.type = 'button';
          button.className = 'button';
          button.dataset.action = 'history-move-verify';
          button.textContent = 'Проверить для переноса';
          summary.insertBefore(button, summary.querySelector('.arrow'));
        }
        button.setAttribute('aria-disabled', String(Boolean(representativeView.historyRequest)));
      } else if (button) {
        const focused = document.activeElement === button;
        button.remove();
        if (focused) summary.focus({preventScroll: true});
      }
      hint.hidden = !reason;
      if (canMove) {
        summary.draggable = true;
        summary.title = 'Перетащи в серверную папку, чтобы сразу перенести только это письмо';
      } else {
        summary.removeAttribute('draggable');
        summary.removeAttribute('title');
      }
    }
    if (mailDrag && currentDragAnchor(mailDrag) !== mailDrag.anchor) clearMailDrag();
  }

  function highlightMoveTarget(target) {
    moveDropTarget?.classList.remove('mail-drop-target');
    target?.classList.add('mail-drop-target');
    moveDropTarget = target;
  }

  function clearMailDrag() {
    mailDrag = undefined;
    highlightMoveTarget();
  }

  let renderedMoveNotice;
  function renderMoveNotice() {
    const panel = byId('moveNotice');
    const retry = byId('retryMoveReads');
    retry.disabled = Boolean(movePending);
    byId('dismissMoveNotice').disabled = Boolean(movePending && moveNotice?.type === 'progress');
    if (!moveNotice || renderedMoveNotice === moveNotice) return;
    const replaceDetails = renderedMoveNotice?.details !== moveNotice.details;
    renderedMoveNotice = moveNotice;
    const details = byId('moveResultDetails');
    details.hidden = !moveNotice?.details?.length;
    if (replaceDetails) byId('moveResultList').replaceChildren(...(moveNotice.details ?? []).map(line => {
      const item = document.createElement('li');
      item.textContent = line;
      return item;
    }));
    if (details.hidden) details.open = false;
    retry.hidden = !moveNotice?.failed?.length;
    showNotification(panel, moveNotice, () => {
      panel.hidden = true;
      details.open = false;
    });
  }

  async function refreshMovedFolder(path) {
    if (serverFolder?.path === path) {
      clearTimeout(searchTimer);
      const result = await loadServerThreads(false, false, {moveRefresh: true, notifyOrder: false});
      if (result !== 'interrupted') return result;
    }
    // Navigation or an SSE reconciliation can supersede the active loader.
    // An independent server read verifies access, but has no right to render.
    try {
      await readServerFolder(path, '', 0, true);
      return 'background';
    } catch {
      return 'failed';
    }
  }

  async function refreshMoveReads(outcome, paths, details) {
    const notice = {...outcome, text: `${outcome.text} Обновляем серверные папки…`, details};
    moveNotice = notice;
    renderMoveNotice();
    const active = serverFolder?.path;
    const ordered = paths.includes(active) ? [active, ...paths.filter(path => path !== active)] : paths;
    const results = await Promise.all(ordered.map(refreshMovedFolder));
    if (moveNotice !== notice) return;
    const failed = ordered.filter((path, index) => results[index] !== 'ok' &&
      // For the visible folder, a detached GET does not prove the current list
      // owner rendered fresh rows. Offer a retry rather than claiming success.
      !(results[index] === 'background' && serverFolder?.path !== path));
    if (!failed.length) {
      // Do not restart the timer or resurrect an already dismissed outcome.
      if (!byId('moveNotice').hidden && !byId('moveNotice').inert) {
        byId('moveNoticeText').textContent = `${outcome.text} Серверные папки обновлены.`;
      }
      return;
    }
    const labels = failed.map(path => `«${catalogByPath.get(path)?.label ?? path}»`).join(', ');
    moveNotice = {
      type: outcome.type === 'success' ? 'warning' : outcome.type,
      title: outcome.type === 'success' ? 'Перенос выполнен, папки не обновлены' : outcome.title,
      text: `${outcome.text} Не удалось обновить: ${labels}.`,
      failed, outcome, details,
    };
  }

  const moveDialog = byId('moveDialog');
  const moveStates = {
    eligible: 'Можно перенести', sent_opt_in: 'Отправленное', already_at_destination: 'Уже в папке назначения',
    protected: 'Перенос недоступен',
  };
  const moveStatuses = {
    moved: 'Перенесено', not_moved: 'Не перенесено', unknown: 'Результат неизвестен', not_attempted: 'Не выполнялось',
  };
  // Only status/code pairs emitted before execute_selection are definitive.
  // move_store_unavailable is not on this list: the store wrapper also spans execution.
  const movePreflightRejections = new Map([
    ['409:move_busy', 'Сервер уже обрабатывает другой перенос.'],
    ['409:preview_expired', 'Время проверки истекло или список устарел.'],
    ['409:account_changed', 'Учётная запись изменилась.'],
    ['409:stale_source', 'Исходная папка или письма изменились.'],
    ['409:stale_destination', 'Папка назначения изменилась.'],
    ['409:sync_required', 'Дождись завершения синхронизации папок.'],
    ['409:folder_name_conflict', 'Имена архивной и серверной папок совпадают.'],
    ['409:move_unsupported', 'Почтовый сервер не поддерживает перенос.'],
    ['409:reconciliation_required', 'Сначала нужно сверить предыдущие переносы.'],
    ['503:preflight_timeout', 'Сервер не успел проверить письма перед переносом.'],
    ['503:imap_unavailable', 'Сервер почты недоступен.'],
    ['404:folder_unavailable', 'Серверная папка недоступна.'],
    ['403:move_disabled', 'Перенос отключён.'],
    ['403:protected_source', 'Исходная папка защищена от переноса.'],
    ['403:protected_destination', 'Папка назначения защищена от переноса.'],
    ['403:source_not_read_write', 'Исходная папка доступна только для чтения.'],
    ['422:invalid_request', 'Сервер отклонил запрос на перенос.'],
    ['422:invalid_selection', 'Сервер отклонил выбранные письма.'],
    ['422:invalid_source_identity', 'Сервер не смог подтвердить выбранные письма.'],
    ['422:same_folder', 'Одно из выбранных писем уже в папке назначения.'],
  ]);
  const movePreviewRejections = new Map([
    ['409:preview_too_large', 'Ветка слишком большая для проверки.'],
    ['429:preview_capacity', 'Сервер уже хранит слишком много списков для переноса.'],
    ['503:move_store_unavailable', 'Сервис подготовки переноса недоступен.'],
  ]);
  function movePreviewRejection(error) {
    const key = `${error?.status}:${error?.code}`;
    return movePreflightRejections.get(key) ?? movePreviewRejections.get(key);
  }
  async function movePost(action, body, signal, anchor = body.anchor) {
    const mode = anchor?.email_id ? 'archive' : 'folders';
    const response = await fetch(`/api/workspace/${mode}/move/${action}`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body), signal, cache: 'no-store',
    });
    if (response.ok) return response.json();
    const data = await response.json().catch(() => null);
    throw Object.assign(new Error(`HTTP ${response.status}`), {status: response.status, code: data?.detail?.code});
  }

  function restoreMoveFocus(session) {
    const {trigger, anchor, threadId} = session;
    const replacement = [...document.querySelectorAll('#rows [data-thread]')].find(row => {
      const source = availableMoveAnchor(row);
      return source && row.dataset.thread === threadId && moveSourceKey(source) === moveSourceKey(anchor);
    });
    const targets = [trigger, replacement,
      byId('search'), document.querySelector('[data-pane-target="list"]'), byId('mailSettingsButton')];
    targets.find(target => target?.isConnected && !target.disabled && target.getClientRects().length)?.focus({preventScroll: true});
  }

  function closeMoveDialog() {
    const session = moveSession;
    if (!session) return;
    moveSession = undefined;
    session.controller?.abort();
    clearTimeout(session.expiryTimer);
    if (moveDialog.open) moveDialog.close();
    byId('moveRows').replaceChildren();
    syncMoveRows();
    restoreMoveFocus(session);
  }

  const maxMoveSelection = 50; // workspace_move.MAX_SELECTION
  function renderMoveDialog(session) {
    const {phase, destination, rows, checks} = session;
    const ready = phase === 'ready';
    const confirming = phase === 'confirming';
    const choose = phase === 'choose';
    const includeSent = byId('includeSentMove');
    const checked = ready || confirming ? checkedMoveRows(session) : [];
    const sentCount = checked.filter(row => row.state === 'sent_opt_in').length;
    const bulkAction = moveBulkAction(session, checked.length);
    const bulkButton = byId('moveWholeThread');
    const one = byId('moveOne');
    one.disabled = !ready || !rows?.some(canSelectMoveRow);
    one.setAttribute('aria-pressed', String(Boolean(session.single)));
    byId('moveDestinationField').hidden = !choose;
    byId('moveDestinationText').textContent = destination ? `Папка назначения: «${destination.label}»` : '';
    byId('moveExplanation').hidden = choose;
    const overLimit = checked.length > maxMoveSelection;
    const hint = session.single && !checked.length && ready ? 'Выбери одно доступное письмо из списка.' : '';
    byId('moveMessage').textContent = overLimit ? `За один раз можно перенести до ${maxMoveSelection} писем. Сними лишние отметки.` :
      [session.note, hint].filter(Boolean).join(' ');
    byId('chooseMoveDestination').hidden = !choose;
    byId('moveChecklist').hidden = !rows;
    byId('moveChecklist').disabled = !ready;
    byId('includeSentMoveField').hidden = !rows?.some(row => row.state === 'sent_opt_in');
    includeSent.disabled = !ready;
    checks?.forEach(({row, input}) => {
      const type = session.single ? 'radio' : 'checkbox';
      if (input.type !== type) input.type = type;
      input.disabled = !ready || !canSelectMoveRow(row);
    });
    bulkButton.hidden = !bulkAction;
    bulkButton.disabled = !ready || !bulkAction;
    bulkButton.textContent = bulkAction === 'clear' ? 'Снять выбор' : 'Вся ветка';
    byId('moveSelection').textContent = rows ? `Выбрано: ${checked.length}. Из «Отправленных»: ${sentCount}.` : '';
    byId('confirmMove').hidden = !rows;
    byId('confirmMove').disabled = !ready || !checked.length || overLimit;
    byId('confirmMove').textContent = `Перенести: ${checked.length} (отправленных: ${sentCount})`;
    byId('cancelMove').disabled = confirming;
    byId('cancelMove').textContent = phase === 'error' || phase === 'expired' ? 'Закрыть' : 'Отмена';
  }

  const canSelectMoveRow = row => row.state === 'eligible' ||
    (row.state === 'sent_opt_in' && byId('includeSentMove').checked);
  const checkedMoveRows = session => (session.checks ?? [])
    .filter(({row, input}) => input.checked && canSelectMoveRow(row)).map(({row}) => row);

  function moveBulkAction(session, checkedCount) {
    if (!session.complete) return checkedCount ? 'clear' : undefined;
    const eligibleCount = session.rows.filter(canSelectMoveRow).length;
    if (eligibleCount) return checkedCount === eligibleCount ? 'clear' : 'select';
  }

  function openMoveDialog(anchor, row, destination) {
    if (movePending || moveSession) return;
    const session = {anchor, threadId: row.dataset.thread, trigger: row, phase: 'choose'};
    moveSession = session;
    byId('includeSentMove').checked = false;
    const choices = byId('moveDestination');
    choices.replaceChildren(new Option('Выбери папку', ''));
    if (!destination) {
      for (const item of catalogItems.filter(item => threadMoveTarget(anchor, item))) {
        choices.add(new Option(item.path, item.path));
      }
    } else {
      session.destination = destination;
      session.phase = 'loading';
    }
    byId('chooseMoveDestination').disabled = true;
    renderMoveDialog(session);
    moveDialog.showModal();
    syncMoveRows();
    (destination ? byId('cancelMove') : choices).focus();
    if (destination) loadMovePreview(session, destination);
  }

  function expireMovePreview(session, note = 'Время проверки истекло. Закрой окно и заново выбери папку для переноса.') {
    session.phase = 'expired';
    session.note = note;
    renderMoveDialog(session);
    byId('cancelMove').focus();
  }

  async function loadMovePreview(session, destination) {
    if (moveSession !== session || session.controller) return;
    session.destination = destination;
    session.phase = 'loading';
    session.note = 'Загружаем список писем…';
    session.controller = new AbortController();
    renderMoveDialog(session);
    byId('cancelMove').focus();
    try {
      const data = await movePost('preview', {
        anchor: session.anchor, destination_folder: destination.path,
      }, session.controller.signal);
      if (moveSession !== session || !moveDialog.open) return;
      const expires = Date.parse(data?.expires_at);
      if (typeof data?.preview_id !== 'string' || !data.preview_id || !Number.isFinite(expires) ||
          data.destination_folder !== destination.path || typeof data.complete !== 'boolean' || !Array.isArray(data.rows) ||
           !data.rows.every(row => row && typeof row.row_id === 'string' && row.row_id && typeof row.folder === 'string' &&
            row.folder && Object.hasOwn(moveStates, row.state)) ||
          new Set(data.rows.map(row => row.row_id)).size !== data.rows.length) throw new Error('Invalid preview');
      if (expires <= Date.now()) return expireMovePreview(session);
      Object.assign(session, {phase: 'ready', previewId: data.preview_id, rows: data.rows, expires, complete: data.complete});
      session.note = [
        !session.complete && 'Ветка найдена не полностью. Можно выбрать только отдельные письма из списка.',
        !session.rows.length ? 'Писем для переноса не найдено.' :
          !session.rows.some(row => ['eligible', 'sent_opt_in'].includes(row.state)) && 'Нет писем, доступных для переноса.',
      ].filter(Boolean).join(' ');
      session.checks = session.rows.map(row => {
        const label = document.createElement('label');
        label.className = 'move-check';
        const input = document.createElement('input');
        input.name = 'move-letter';
        input.type = 'checkbox';
        const content = document.createElement('span');
        const subject = document.createElement('strong');
        subject.textContent = row.subject || '(Без темы)';
        const meta = document.createElement('small');
        const date = row.date && localDate(row.date);
        const scope = row.scope === 'archive_and_imap' ? 'Архив и IMAP' : row.scope === 'archive' ? 'Только архив' : '';
        meta.textContent = [row.sender, date && Number.isFinite(+date) ? dateFormat.format(date) : '', `Папка: ${row.folder}`, scope, moveStates[row.state]]
          .filter(Boolean).join(' · ');
        content.append(subject, meta);
        label.append(input, content);
        return {row, input, label};
      });
      byId('moveRows').replaceChildren(...session.checks.map(({label}) => label));
      session.expiryTimer = setTimeout(() => {
        if (moveSession === session && session.phase === 'ready') expireMovePreview(session);
      }, Math.min(2_147_483_647, expires - Date.now()));
      renderMoveDialog(session);
    } catch (error) {
      if (moveSession !== session || !moveDialog.open) return;
      session.phase = 'error';
      const reason = movePreviewRejection(error) ?? 'Не удалось подготовить перенос.';
      session.note = `Письма не перемещены. ${reason} Закрой окно и обнови список.`;
      renderMoveDialog(session);
    }
  }

  async function confirmMoveSelection() {
    const session = moveSession;
    if (!session || !moveDialog.open || session.phase !== 'ready' || movePending) return;
    if (session.expires <= Date.now()) return expireMovePreview(session);
    const rows = checkedMoveRows(session);
    if (!rows.length || rows.length > maxMoveSelection) return;
    const includeSent = byId('includeSentMove').checked;
    const paths = [...new Set([...rows.map(row => row.folder), session.destination.path, session.anchor.folder])];
    movePending = true;
    session.phase = 'confirming';
    session.note = 'Переносим выбранные письма…';
    closeNotification(byId('moveNotice'), true);
    byId('moveMessage').focus();
    renderMoveDialog(session);
    renderMoveNotice();
    try {
      await executeMoveSelection(session, rows, includeSent, paths, true);
    } finally {
      movePending = false;
      renderMoveNotice();
      syncMoveRows();
    }
  }

  async function executeMoveSelection({anchor, destination, previewId}, rows, includeSent, paths, threadChecklist) {
    // Include the destination even if the write's receipt never arrives.
    onRepresentativeSync();
    evictReaderText(entry => paths.includes(entry.folder));
    let statuses = new Map();
    const selectedIds = new Set(rows.map(row => row.row_id));
    let rejection;
    try {
      const data = await movePost('confirm', {preview_id: previewId, selected_row_ids: [...selectedIds], include_sent: includeSent}, undefined, anchor);
      if (Array.isArray(data?.results) && data.results.length === selectedIds.size &&
          data.results.every(result => result && selectedIds.has(result.row_id) &&
            typeof result.status === 'string' && Object.hasOwn(moveStatuses, result.status)) &&
          new Set(data.results.map(result => result.row_id)).size === selectedIds.size) {
        statuses = new Map(data.results.map(result => [result.row_id, result.status]));
      }
    } catch (error) {
      if (typeof error?.code === 'string') rejection = movePreflightRejections.get(`${error.status}:${error.code}`);
      if (rejection) rows.forEach(row => statuses.set(row.row_id, 'not_attempted'));
    }
    const counts = {moved: 0, not_moved: 0, unknown: 0, not_attempted: 0};
    const details = rows.map(row => {
      const status = statuses.get(row.row_id) ?? 'unknown';
      counts[status]++;
      const subject = typeof row.subject === 'string' && row.subject ? row.subject : '(Без темы)';
      return `${moveStatuses[status]}: ${subject} — ${row.folder}`;
    });
    moveGeneration++;
    if (!anchor.email_id) for (const path of paths) {
      liveFolders.add(path);
      const stamp = catalogByPath.get(path)?.archive_synced_at;
      if (stamp) archiveBeforeMove.set(path, stamp);
      else archiveBeforeMove.delete(path);
    }
    if ((counts.moved || counts.unknown) && browsingFolder() && paths.includes(heldReader.thread.source?.path)) {
      releaseHeldReader();
    }
    if (counts.unknown) blockedMoveSources.add(moveSourceKey(anchor));
    try {
      if (!anchor.email_id) sessionStorage.setItem(liveFolderKey, JSON.stringify([...liveFolders]));
      if (counts.unknown) sessionStorage.setItem(blockedMoveKey, JSON.stringify([...blockedMoveSources]));
    } catch {}
    const summary = Object.entries(counts).filter(([, count]) => count)
      .map(([status, count]) => `${moveStatuses[status]}: ${count}`).join(' · ');
    const [type, title] = counts.unknown ? ['warning', 'Результат переноса неизвестен'] :
      counts.moved === rows.length ? ['success', 'Перенос выполнен'] :
        counts.moved ? ['warning', 'Перенос выполнен частично'] : ['error', 'Перенос не выполнен'];
    const message = [`Перенос в «${destination.label}».`, `${summary}.`, rejection,
      counts.unknown && 'Проверь папки; не повторяй перенос.'].filter(Boolean).join(' ');
    if (threadChecklist) closeMoveDialog();
    if (anchor.email_id) {
      moveNotice = {type, title, text: message, details};
      renderMoveNotice();
      const active = serverFolder?.path;
      await loadFolderCatalog();
      if (active && active === serverFolder?.path && paths.includes(active)) await loadThreads(false, false);
      return;
    }
    await refreshMoveReads({type, title, text: message}, paths, details);
  }

  async function moveDroppedMessage(drag, {button, item: destination}) {
    if (movePending || moveSession || availableMessageMoveAnchor(drag.row) !== drag.anchor) return;
    const {anchor, source} = drag;
    const operation = {anchor, destination};
    const threadId = current()?.id;
    const openFolder = serverFolder?.path;
    const state = messageMoveState(source);
    const stillValid = () => {
      const liveAnchor = messageMoveAnchor(drag.row);
      return movePending === operation && !moveSession && current()?.id === threadId &&
        serverFolder?.path === openFolder && liveAnchor && moveSourceKey(liveAnchor) === moveSourceKey(anchor) &&
        catalogByPath.get(anchor.folder) === source && messageMoveState(source) === state &&
        catalogByPath.get(destination.path) === destination && validMoveTarget(destination) &&
        anchor.folder !== destination.path && button.isConnected && !button.disabled &&
        byId('serverFolderList').contains(button) && catalogItems[Number(button.dataset.serverFolder)] === destination;
    };
    const noMove = reason => { moveNotice = {type: 'error', title: 'Перенос не выполнен',
      text: `Письмо не перемещено. Папка назначения: «${destination.label}». ${reason}`}; };
    movePending = operation;
    moveNotice = {type: 'progress', title: 'Проверяем перенос', text: `Письмо → «${destination.label}».`};
    renderMoveNotice();
    syncMoveRows();
    try {
      if (!state || !stillValid()) return noMove('Письмо или папка больше не доступны для этого переноса.');
      let plan;
      try {
        plan = await movePost('preview', {scope: 'message', anchor, destination_folder: destination.path});
      } catch (error) {
        return noMove(movePreviewRejection(error) ?? 'Не удалось проверить перенос.');
      }
      if (!stillValid()) return noMove('Письмо или папка больше не доступны для этого переноса.');
      const expires = typeof plan?.expires_at === 'string' ? Date.parse(plan.expires_at) : NaN;
      const row = plan?.rows?.[0];
      // The scoped plan exposes an opaque row ID; its physical UID/epoch are
      // bound by the request anchor server-side, not repeated in the response.
      if (typeof plan?.preview_id !== 'string' || !plan.preview_id || plan.destination_folder !== destination.path ||
          plan.complete !== true || !Number.isFinite(expires) ||
          !Array.isArray(plan.rows) || plan.rows.length !== 1 || typeof row?.row_id !== 'string' || !row.row_id ||
          row.folder !== anchor.folder) return noMove('Не удалось однозначно подтвердить письмо.');
      if (expires <= Date.now()) return noMove('Время проверки истекло.');
      if (row.state === 'already_at_destination') return noMove('Оно уже в папке назначения.');
      if (row.state === 'protected') return noMove('Сервер не разрешил перенос этого письма.');
      if (row.state !== state) return noMove('Сервер не подтвердил доступность письма для переноса.');
      moveNotice = {type: 'progress', title: 'Переносим письмо', text: `Папка назначения: «${destination.label}».`};
      renderMoveNotice();
      // If the reader shows a related message from a third folder, refresh
      // that live list/detail as well. Refresh retries never send a POST.
      const paths = [...new Set([anchor.folder, destination.path, openFolder])];
      await executeMoveSelection({...operation, previewId: plan.preview_id}, [row], state === 'sent_opt_in', paths, false);
    } finally {
      movePending = false;
      renderMoveNotice();
      syncMoveRows();
    }
  }

  function dragMoveDestination(event) {
    if (!mailDrag || !event.dataTransfer?.types.includes(mailDragType) ||
        currentDragAnchor(mailDrag) !== mailDrag.anchor) return;
    const button = event.target.closest('[data-server-folder]');
    const item = button && catalogItems[Number(button.dataset.serverFolder)];
    if (threadMoveTarget(mailDrag.anchor, item) && (mailDrag.scope !== 'message' ||
        (event.isTrusted && mailDrag.anchor.folder !== item.path))) return {button, item};
  }

  // Keep the live nodes mounted while the reader swaps placeholders or cards.
  // Neither region contains letter content or sits under aria-busy.
  function makeReaderLiveStatus(kind) {
    const node = document.createElement('div');
    node.className = 'mail-reader-live-status';
    node.dataset.readerLive = kind;
    node.setAttribute('role', 'status');
    node.setAttribute('aria-atomic', 'true');
    byId('reader').before(node);
    return node;
  }

  const readerBodyLive = makeReaderLiveStatus('body');
  const readerHistoryLive = makeReaderLiveStatus('history');
  let readerStatusViewing, readerBodyOwner;

  function publishReaderLoad(node, value = '') {
    if (value && !canViewMail()) return;
    if (node.textContent !== value) node.textContent = value;
  }

  function beginReaderBody(owner) {
    readerBodyOwner = owner;
    publishReaderLoad(readerBodyLive, 'Загрузка письма…');
  }

  function finishReaderBody(owner, value) {
    if (readerBodyOwner !== owner) return;
    readerBodyOwner = undefined;
    publishReaderLoad(readerBodyLive, value);
  }

  const historyLoadingLabel = 'Загружаем историю…';
  const historySpinner = '<span class="history-spinner" aria-hidden="true"></span>';
  const representativeStatus = `<div class="history-progress" data-history-progress>
    <div class="history-status" aria-live="off">${historySpinner}<span data-history-label></span></div>
    <button type="button" class="button history-retry" data-action="history-retry" aria-disabled="true">Повторить</button></div>`;

  const representativeHistoryLoading = state => state.showHistoryLoading || (!state.history && !state.historyError);
  const historySuccessLabel = 'История загружена.';
  const reducedReaderMotion = matchMedia('(prefers-reduced-motion: reduce)');

  function cancelRepresentativeNoticeExit(state) {
    const animation = state.noticeExit;
    if (!animation) return;
    state.noticeExit = undefined;
    animation.effect.target.removeAttribute('data-history-exiting');
    animation.cancel();
  }

  function moveFocusFromRepresentativeNotice(progress) {
    if (progress.contains(document.activeElement)) {
      const summary = progress.parentElement.querySelector('[data-reader-selected] > summary') ??
        progress.parentElement.querySelector('[data-mail-index] > summary');
      summary?.focus({preventScroll: true});
    }
  }

  function finishRepresentativeNotice(state) {
    if (!currentRepresentative(state) || state.noticeText !== historySuccessLabel) return;
    state.noticePhase = 'dismissed';
    const reader = byId('reader');
    const progress = reader.querySelector('[data-history-progress]');
    if (progress) {
      moveFocusFromRepresentativeNotice(progress);
      const anchor = progress.nextElementSibling;
      // Keep the reading position for instantaneous dismissal above the viewport.
      const top = anchor && progress.getBoundingClientRect().bottom <= reader.getBoundingClientRect().top
        ? anchor.getBoundingClientRect().top : undefined;
      progress.remove();
      if (top !== undefined) reader.scrollTop += anchor.getBoundingClientRect().top - top;
    }
    cancelRepresentativeNoticeExit(state);
    publishReaderLoad(readerHistoryLive);
  }

  function animateRepresentativeNoticeExit(state, progress) {
    if (state.noticeExit?.effect.target === progress) return;
    cancelRepresentativeNoticeExit(state);
    if (reducedReaderMotion.matches) return finishRepresentativeNotice(state);
    moveFocusFromRepresentativeNotice(progress);
    const style = getComputedStyle(progress);
    const start = {blockSize: `${progress.getBoundingClientRect().height}px`, opacity: 1, transform: 'translateY(0)'};
    const end = {blockSize: '0px', opacity: 0, transform: 'translateY(-6px)'};
    // Measure the actual notice immediately before exit, including wrapped text.
    for (const property of ['paddingBlockStart', 'paddingBlockEnd', 'borderBlockStartWidth',
      'borderBlockEndWidth', 'marginBlockStart', 'marginBlockEnd']) {
      start[property] = style[property];
      end[property] = '0px';
    }
    progress.setAttribute('data-history-exiting', '');
    const animation = state.noticeExit = progress.animate([start, end], {duration: 200, easing: 'ease-out', fill: 'forwards'});
    animation.finished.then(() => {
      if (state.noticeExit === animation) finishRepresentativeNotice(state);
    }, () => {}); // Navigation or a new notice cancels the old animation.
  }

  reducedReaderMotion.addEventListener('change', event => {
    const state = representativeView;
    if (event.matches && state?.noticePhase === 'exiting') finishRepresentativeNotice(state);
  });

  function syncRepresentativeStatus(state) {
    if (!state || !currentRepresentative(state) || (!state.message && !state.bodyTerminal)) return;
    const messages = byId('reader').querySelector('.messages');
    if (!messages) return;
    const loading = representativeHistoryLoading(state);
    if (state.silentHistory && !loading && !state.historyError) {
      const existing = messages.querySelector(':scope > [data-history-progress]');
      if (existing) {
        moveFocusFromRepresentativeNotice(existing);
        existing.remove();
      }
      publishReaderLoad(readerHistoryLive);
      return;
    }
    const labelText = state.historyError ? 'Не удалось загрузить историю.' : !loading && state.history
      ? state.history.partial ? 'История может быть неполной.' :
        state.bodyTerminal && !state.history.messages.length ? 'Других писем не найдено.' : historySuccessLabel
      : historyLoadingLabel;
    if (state.noticeText !== labelText) {
      clearTimeout(state.statusTimer);
      cancelRepresentativeNoticeExit(state);
      state.noticeText = labelText;
      state.noticePhase = undefined;
      if (labelText === historySuccessLabel) {
        state.statusTimer = setTimeout(() => {
          if (!currentRepresentative(state) || state.noticeText !== historySuccessLabel) return;
          if (reducedReaderMotion.matches) return finishRepresentativeNotice(state);
          state.noticePhase = 'exiting';
          syncRepresentativeStatus(state);
        }, 2200);
      }
    }
    if (state.noticePhase === 'dismissed') return;
    let progress = messages.querySelector(':scope > [data-history-progress]');
    if (!progress) {
      const selectedCard = messages.querySelector(':scope > [data-reader-selected]');
      if (selectedCard) selectedCard.insertAdjacentHTML('afterend', representativeStatus);
      else messages.insertAdjacentHTML('afterbegin', representativeStatus);
      progress = messages.querySelector(':scope > [data-history-progress]');
    }
    // Keep retries next to the selected card. A partial-history warning
    // belongs after the entire conversation, regardless of sort direction.
    const selectedCard = messages.querySelector(':scope > [data-reader-selected]');
    if (!loading && !state.historyError && state.history?.partial) {
      if (progress !== messages.lastElementChild) messages.append(progress);
    } else if (selectedCard && selectedCard.nextElementSibling !== progress) {
      if (messages.moveBefore) messages.moveBefore(progress, selectedCard.nextElementSibling);
      else selectedCard.after(progress);
    }
    const label = progress.querySelector('[data-history-label]');
    if (label.textContent !== labelText) label.textContent = labelText;
    progress.setAttribute('aria-busy', String(loading));
    progress.querySelector('.history-spinner').hidden = !loading;
    progress.toggleAttribute('data-history-complete', labelText === historySuccessLabel);
    progress.querySelector('[data-action="history-retry"]').setAttribute('aria-disabled', String(!state.historyError));
    publishReaderLoad(readerHistoryLive, labelText);
    if (state.noticePhase === 'exiting') animateRepresentativeNoticeExit(state, progress);
  }

  function syncRepresentativeHistoryHeading(messages, fast) {
    const title = fast.history?.title;
    const existing = messages.querySelector(':scope > [data-history-heading]');
    if (!title && fast.thread.messages.length <= (fast.message ? 1 : 0)) return existing?.remove();
    const heading = existing ?? document.createElement('h2');
    heading.className = 'history-heading';
    heading.dataset.historyHeading = '';
    const label = title ? `История переписки: ${title}` : 'История переписки';
    if (heading.textContent !== label) heading.textContent = label;
    // Keep the title outside the reading area above the selected letter.
    // It labels the discovered history without forcing an offset in a short reader.
    const progress = messages.querySelector(':scope > [data-history-progress]');
    const selected = messages.querySelector(':scope > [data-reader-selected]');
    const previous = progress ?? selected;
    if (previous && previous.nextElementSibling !== heading) {
      if (existing && messages.moveBefore) messages.moveBefore(heading, previous.nextElementSibling);
      else previous.after(heading);
    } else if (!previous && !existing) messages.prepend(heading);
  }

  function representativeReaderHeader(fast, title) {
    return `<div class="reader-title-line"><h1>${text(title)}</h1>${threadMarkBadges(fast.thread)}${readerSort(fast.thread, fast)}</div>`;
  }

  function alignReaderCards(container, ordered, summaries, headers, thread, state) {
    const cards = [...container.querySelectorAll(':scope > [data-mail-index]')];
    const previous = renderedMail.messages;
    const indices = new Map(previous.map((message, index) => [message, index]));
    const retained = new Set(ordered);
    const nextCard = card => {
      while (card && !card.hasAttribute('data-mail-index')) card = card.nextElementSibling;
      return card;
    };
    cards.forEach((card, index) => {
      const message = previous[index];
      if (retained.has(message)) return;
      clearMailImageView(card);
      autoImageObserver.unobserve(card);
      const key = message.viewingKey ?? message;
      if (mailViewing.cards.get(key) === mailCardViewing.get(card)) mailViewing.cards.delete(key);
      card.remove();
    });
    let position = nextCard(container.firstElementChild);
    return ordered.flatMap((message, index) => {
      const oldIndex = indices.get(message);
      let card = cards[oldIndex];
      if (!card) {
        const isRepresentative = message === state?.message;
        const matches = cards.filter((_, oldIndex) => sameReaderBodyIdentity(previous[oldIndex], message));
        const sameIdentity = matches.length === 1 &&
          ordered.filter(item => sameReaderBodyIdentity(item, message)).length === 1;
        const template = document.createElement('template');
        template.innerHTML = renderMessage(message, index, thread, summaries[index], headers[index],
          isRepresentative, isRepresentative);
        card = template.content.firstElementChild;
        container.insertBefore(card, position);
        mountMailCard(card, message, {initiallyOpen: isRepresentative || (sameIdentity && matches[0].open), restore: false});
        if (sameIdentity && readerBodyOwner === matches[0] && card.open && message.bodyBinding) readerBodyOwner = card;
      } else {
        if (card !== position) {
          // Atomic reordering retains focus and connected media where supported.
          if (container.moveBefore) container.moveBefore(card, position);
          else container.insertBefore(card, position);
        }
        card.dataset.mailIndex = index;
      }
      position = nextCard(card.nextElementSibling);
      return oldIndex === undefined ? [] : [{card, index, oldIndex}];
    });
  }

  function representativeScrollAnchor(reader) {
    const viewport = reader.getBoundingClientRect();
    for (const card of reader.querySelectorAll('.messages > [data-mail-index]')) {
      if (card.getBoundingClientRect().bottom <= viewport.top) continue;
      const letter = card.open && card.querySelector(':scope > .letter:not([data-pending])');
      const node = letter && letter.getBoundingClientRect().top <= viewport.top ? letter : card;
      const top = node.getBoundingClientRect().top;
      if (top < viewport.bottom) return {node, top};
    }
  }

  function allRepresentativeCardsFitAtTop(reader) {
    const cards = reader.querySelectorAll('.messages > [data-mail-index]');
    if (cards.length < 2) return false;
    const viewportTop = reader.getBoundingClientRect().top + reader.clientTop;
    const offset = reader.scrollTop - viewportTop;
    return cards[0].getBoundingClientRect().top + offset >= -1 &&
      cards[cards.length - 1].getBoundingClientRect().bottom + offset <= reader.clientHeight + 1;
  }

  function renderReader({keepScroll = false, keepAnchor = false} = {}) {
    byId('fragmentActions').hidden=true;
    if (groupPageRequest && (groupPageRequest.thread !== current())) {
      groupPageRequest.controller.abort(); groupPageRequest = undefined;
    }
    // Never use a lone preview as a complete cached conversation on return.
    const previous = renderedMail?.thread;
    if (previous?.loadingHistory && (previous !== current())) {
      previous.detailRequest?.controller.abort();
      previous.detailRequest = undefined;
      previous.messages = null;
      previous.loadingHistory = false;
    }
    const reader = byId('reader'), scroll = reader.scrollTop;
    let initialArchiveCard;
    const t = current();
    const assistantThread = t?.messages?.length ? t : undefined;
    mailAssistant.syncThread(assistantThread, assistantThreadKey(assistantThread));
    if (representativeView && !currentRepresentative(representativeView)) stopRepresentative();
    const fast = representativeView;
    const anchor = keepScroll && (keepAnchor || fast || scroll > 0) && renderedMail?.thread === t && representativeScrollAnchor(reader);
    const focusedCardControl = (fast || keepAnchor) && document.activeElement?.closest('[data-mail-index]') && document.activeElement;
    const title = fast?.title ?? t?.detailThreadSubject ?? t?.subject;
    reader.toggleAttribute('data-representative-reader', Boolean(fast));
    const focusedAttachment = document.activeElement?.closest('[data-mail-action="attachment-manifest"], [data-live-attachment]');
    const focusedState = focusedAttachment && attachmentState(messageForCard(focusedAttachment.closest('[data-mail-index]')));
    const focusedVerify = document.activeElement?.closest('[data-action="history-move-verify"]');
    const focusedVerifySummary = focusedVerify?.closest('summary');
    // A refresh can render before the browser delivers a queued details toggle.
    for (const card of reader.querySelectorAll('[data-mail-index]')) {
      const state = mailCardViewing.get(card);
      if (!state) continue;
      if (!card.open && state.open) closeMailCard(card);
      else state.open = card.open;
    }
    syncMailViewing(t);
    if (readerStatusViewing !== mailViewing || !t) {
      readerStatusViewing = mailViewing;
      readerBodyOwner = undefined;
      publishReaderLoad(readerBodyLive);
      publishReaderLoad(readerHistoryLive);
    }
    prepareAttachmentCards(t?.messages ? t : undefined);
    if (!t?.messages) {
      clearMailImageViews();
      autoImageObserver.disconnect();
      renderedMail = undefined;
    }
    if (inArchiveTrash() || outgoingFolder()) {
      if (outgoingFolder()) outgoing.renderReader();
      else renderTrashReader();
      personal?.render();
      mailCompose.sync(null, [], readerOrder);
      return;
    } else if (!t) {
      reader.setAttribute('aria-label', 'Открытая переписка');
      reader.innerHTML = '<div class="empty">Выбери ветку, чтобы открыть переписку.</div>';
    } else if (!t.messages) {
      reader.setAttribute('aria-label', t.taskPreview ? 'Письмо задачи' : singleSearchResult(t) ? 'Найденное письмо' : 'Открытая переписка');
      const error = fast?.bodyError ?? t.detailError;
      const retry = fast ? error && 'representative-retry' :
        t.detailError && (t.refreshBeforeOpen ? 'representative-refresh' : 'retry');
      reader.innerHTML = `<div class="reader-inner">${fast ? representativeReaderHeader(fast, title) : `<div class="reader-title-line"><h1>${text(title)}</h1>${threadMarkBadges(t)}${readerSort(t)}</div>`}
        ${error ? `<p class="thread-meta">${text(error)}</p>` : renderMailBodyPlaceholder()}
        ${retry ? `<div><button type="button" class="button" data-action="${retry}">${t.refreshBeforeOpen ? 'Обновить список' : 'Повторить'}</button></div>` : ''}</div>`;
    } else {
      reader.setAttribute('aria-label', t.taskPreview ? 'Письмо задачи' : singleSearchResult(t) ? 'Найденное письмо' : 'Открытая переписка');
      // The selected title stays stable; the opening subject labels the chronological history.
      const before = fast ? `${representativeReaderHeader(fast, title)}
        ${fast.bodyError ? `<p class="thread-meta">${text(fast.bodyError)}</p>${fast.bodyTerminal ? '' :
          '<button type="button" class="button" data-action="representative-retry">Повторить</button>'}` :
          !fast.message ? renderMailBodyPlaceholder() : ''}` : `
        <div class="reader-title-line"><h1>${text(title)}</h1>${threadMarkBadges(t)}${readerSort(t)}${assistantLauncher(t)}</div>`;
      const page = t.groupPage;
      const more = page?.cursor ? `<div class="list-more"><span role="status">${text(page.error || '')}</span>
        <button type="button" class="button" data-load-group-page ${groupPageRequest?.thread === t ? 'disabled' : ''}>${page.expired ? 'Обновить ветку' : groupPageRequest?.thread === t ? 'Загрузка…' : 'Ещё письма'} · ${t.messages.length} / ${text(page.total)}</button></div>` : '';
      const warning = t.loadingHistory === 'retry'
        ? '<div class="history-progress"><span class="history-status" role="status">Не удалось загрузить историю.</span><button type="button" class="button history-retry" data-action="retry">Повторить</button></div>'
        : t.loadingHistory ? `<div class="history-progress" data-priority-history role="status">
            <span class="history-status">${historySpinner}${historyLoadingLabel}</span></div>` :
        !fast && t.partial ? '<p class="thread-meta" data-history-incomplete>История может быть неполной.</p>' : '';
      const after = more + warning;
       const ordered = orderedMessages(t);
       const anchor = fast ? fast.message : (t.searchHit || t.globalFavorite || t.legacyAnchor || t.unreadUid || t.groupPage || (t.archived === true && (t.source || t.linked))
         ? ordered.find(message => message.folderAnchor) : undefined) ?? ordered[0];
       const chooseUnread = filter === 'unread' && serverFolder && t.source?.path === serverFolder.path &&
         explicitRead?.thread === t && !explicitRead.message && !anchor?.unread;
       const pendingArchive = explicitRead?.thread === t && explicitRead.archiveId;
       const requested = pendingArchive && ordered.find(m => m.archiveId === pendingArchive);
       if (pendingArchive && !requested) explicitRead = undefined;
       const resume = tabPosition?.thread === t ? tabPosition.tab : null;
       const focused = resume?.focus && ordered.find(m=>tabCardKey(m)===resume.focus);
       const initialMessage = focused || requested || chooseUnread && ordered.find(m => m.unread && m.reportedFolder === t.source.path &&
         (t.archived ? t.localArchiveIds?.includes(m.archiveId) : t.source.uids.split(',').includes(String(m.bodyUid)))) || anchor;
       const summaries = ordered.map(m => renderMessageSummary(m, t, title));
       const headers = ordered.map(renderMessageHeaders);
      const letterMeta = ordered.map(renderLetterMeta);
      const reversed = renderedMail?.thread === t && renderedMail.order !== readerOrder &&
        renderedMail.messages.length === ordered.length &&
        ordered.every((message, index) => message === renderedMail.messages[ordered.length - 1 - index]);
      const readerPreviousOpen = keepAnchor && reader.querySelector('[data-active-mail][open]');
      const added = renderedMail?.thread === t && ordered.length > renderedMail.messages.length &&
        renderedMail.messages.some(message => ordered.includes(message));
        if (renderedMail?.thread === t && renderedMail.viewing === mailViewing &&
           (fast || reversed || added || (renderedMail.messages.length === ordered.length && (t.archived !== true || !t.source ||
             ordered.every((m, i) => m.archiveId === renderedMail.messages[i].archiveId))))) {
        // Keep the cards connected: moving an iframe or replacing its card restarts its request.
        const messages = reader.querySelector('.messages');
        if (renderedMail.before !== before) {
          while (messages.previousSibling) messages.previousSibling.remove();
          messages.insertAdjacentHTML('beforebegin', before);
        }
        if (renderedMail.after !== after) {
          while (messages.nextSibling) messages.nextSibling.remove();
          messages.insertAdjacentHTML('afterend', after);
        }
        const cards = fast || reversed || added
          ? alignReaderCards(messages, ordered, summaries, headers, t, fast)
          : [...messages.querySelectorAll(':scope > [data-mail-index]')].map((card, index) => ({card, index, oldIndex: index}));
        cards.forEach(({card, index, oldIndex}) => {
          const message = ordered[index];
          const previousMessage = renderedMail.messages[oldIndex];
          if (previousMessage !== message) {
            clearMailImageView(card);
            autoImageObserver.unobserve(card);
            const previousKey = previousMessage.viewingKey ?? previousMessage;
            if (mailViewing.cards.get(previousKey) === mailCardViewing.get(card)) mailViewing.cards.delete(previousKey);
            if (!message) return card.remove();
            const template = document.createElement('template');
            template.innerHTML = renderMessage(message, index, t, summaries[index], headers[index], false,
              message === initialMessage && !fast?.bodyTerminal);
            const replacement = template.content.firstElementChild;
            card.replaceWith(replacement);
            const location = attachmentLocationKey(message.attachmentLocation);
            const sameBodyLocation = sameLazyBodyLocation(previousMessage, message);
            const sameLocation = (location && location === attachmentLocationKey(previousMessage.attachmentLocation)) ||
              sameBodyLocation || (t.archived === true && message.archiveId && message.archiveId === previousMessage.archiveId);
            mountMailCard(replacement, message, {
              initiallyOpen: attachmentState(message)?.card?.open ?? Boolean(sameLocation && card.open),
              restore: false,
            });
            if (readerBodyOwner === card && sameBodyLocation && replacement.open && message.bodyBinding) {
              readerBodyOwner = replacement;
            }
            return;
          }
          card.classList.toggle('unread', Boolean(message.unread ?? ((fast ? message === fast.message : index === 0) && t.unread)));
          if (renderedMail.summaries[oldIndex] !== summaries[index]) card.querySelector('summary').innerHTML = summaries[index];
          if (renderedMail.headers[oldIndex] !== headers[index]) card.querySelector('[data-message-headers]').innerHTML = headers[index];
          if (renderedMail.letterMeta[oldIndex] !== letterMeta[index]) {
            const meta = card.querySelector('[data-mail-letter-meta]');
            if (meta) meta.innerHTML = letterMeta[index];
          }
          if (!card.open) return;
          const imageView = mailImageViews.get(card);
          if (imageView && (readMailImageBlock(message) === true ||
              (imageView.automatic && message.imageIdentityUnavailable))) clearMailImageView(card, true);
          updateMailImageBlockNotice(card, message);
          watchMailCard(card, message);
        });
      } else {
        clearMailImageViews();
        autoImageObserver.disconnect();
         const cards = ordered.map((m, i) => renderMessage(m, i, t, summaries[i], headers[i],
           m === fast?.message, m === initialMessage)).join('');
        const contents = cards || (fast ? '' : '<p class="thread-meta">В этой переписке нет писем.</p>');
        reader.innerHTML = `<div class="reader-inner">${before}<div class="messages">${contents}</div>${after}</div>`;
        const initial = !mailViewing.cards.size || (keepAnchor &&
          renderedMail?.thread === t && !!readerPreviousOpen);
        reader.querySelectorAll('[data-mail-index]').forEach((card, index) => {
          mountMailCard(card, ordered[index], {
             initiallyOpen: attachmentState(ordered[index])?.card?.open ??
               (resume && focused ? resume.opened.includes(tabCardKey(ordered[index])) : initial && ordered[index] === initialMessage),
          });
          if (initial && index > 0 && ordered[index] === initialMessage && initialMessage.folderAnchor) initialArchiveCard = card;
        });
      }
      if (fast) {
        syncRepresentativeStatus(fast);
        syncRepresentativeHistoryHeading(reader.querySelector('.messages'), fast);
      }
       renderedMail = {thread: t, viewing: mailViewing, summaries, headers, letterMeta, messages: ordered, before, after, order: readerOrder};
      const activeKey = mailViewing.activeKey;
      const activeMessage = ordered.find(message => activeKey === mailSelectionKey(message)) ?? initialMessage;
      if (activeMessage) mailViewing.activeKey = mailSelectionKey(activeMessage);
      syncAssistantSelection(t, activeMessage);
      reader.querySelectorAll('[data-mail-index]').forEach((card, index) => {
        paintActiveMail(card, ordered[index] === activeMessage);
        if (ordered[index] === initialMessage && ((explicitRead?.thread === t && !explicitRead.message) || t.focusSearchHit)) {
          card.open = true;
          if ((t.searchHit && t.focusSearchHit) || (t.linked && requested)) {
            t.focusSearchHit = false;
            requestAnimationFrame(() => {
              if (!card.isConnected || current() !== t || !canViewMail()) return;
              card.scrollIntoView({block: 'nearest'});
              card.querySelector('summary')?.focus({preventScroll: true});
            });
          }
        }
        syncMessageActions(card, ordered[index]);
        paintReadProgress(card, ordered[index]);
        if (explicitRead?.message || ordered[index] === initialMessage) readOpenedMessage(t, ordered[index], card);
        const state = attachmentState(ordered[index]);
        if (state) state.card = card;
      });
    }
    const timeline = reader.querySelector('.messages');
    const revealOriginal = key => {
      if (!timeline || current() !== t) return;
      const card = [...timeline.querySelectorAll('[data-mail-index]')].find(item => JSON.stringify(composeSource(messageForCard(item))) === key);
      if (!card) return;
      if (!card.open) card.querySelector('summary').click();
      selectMailCard(card);
      card.scrollIntoView({block: 'nearest'});
      card.querySelector('summary').focus({preventScroll: true});
      return card;
    };
    const help = timeline && assistantGroup(t) ? (id, draftId) => {
      const card = revealOriginal(JSON.stringify({archive_id: id}));
      if (!card) return;
      const anchor = assistantAnchor(t, messageForCard(card), reader.querySelector('[data-action="hermes"]'));
      if (anchor) mailAssistant.open(anchor, 'draft', draftId);
    } : null;
    mailCompose.sync(timeline || null, timeline && mailCompose.enabled ? t.messages.map(message => ({
      source: composeSource(message), label: [message.sender, message.date].filter(Boolean).join(' · '),
      preview: () => {
        const card = [...timeline.querySelectorAll('[data-mail-index]')].find(item => messageForCard(item) === message);
        return message.body?.trim() || card?.querySelector('[data-mail-content]')?.innerText.trim() ||
          [...(card?.querySelectorAll('.letter-body') || [])].map(part => part.innerText).join('\n').trim();
      },
    })).filter(entry => entry.source) : [], readerOrder, help, revealOriginal,
      timeline ? t.messages.filter(message => message.messageId).map(message => ({
        messageId: message.messageId, folders: message.copyFolders || [],
      })) : [], timeline ? assistantGroup(t) : null);
    personal?.render();
    flagDesk?.render(t);
    planner?.render(t);
    const orderSelect = reader.querySelector('.reader-order');
    if (orderSelect) orderSelect.value = readerOrder;
    if (focusedCardControl?.isConnected && document.activeElement === document.body) {
      focusedCardControl.focus({preventScroll: true});
    }
    // At the top of a short conversation, prioritize seeing all cards in
    // chronological order over freezing the selected card's pixel offset.
    if (anchor?.node?.isConnected && (scroll > 0 || !allRepresentativeCardsFitAtTop(reader))) {
      reader.scrollTop += anchor.node.getBoundingClientRect().top - anchor.top;
    } else {
      reader.scrollTop = keepScroll ? scroll : 0;
      if ((!keepScroll || keepAnchor) && initialArchiveCard && initialArchiveCard.getBoundingClientRect().top >= reader.getBoundingClientRect().bottom) {
        reader.scrollTop += initialArchiveCard.getBoundingClientRect().top - reader.getBoundingClientRect().top;
      }
    }
    if (readerBodyOwner instanceof HTMLElement && !readerBodyOwner.isConnected) finishReaderBody(readerBodyOwner);
    syncMailBodyCards();
    syncAttachmentCards();
    if (focusedState?.card?.open && !focusedAttachment.isConnected && attachmentCards.get(focusedState.context) === focusedState) {
      const index = focusedAttachment.dataset.liveAttachment;
      focusedState.card.querySelector(index === undefined ? '[data-mail-action="attachment-manifest"]' :
        `[data-live-attachment="${index}"]`)?.focus({preventScroll: true});
    }
    syncMoveRows();
    if (t?.messages && conversationTabs) {
      conversationTabs.rendered(t,assistantThreadKey(t),t.messages.map(composeSource).filter(Boolean).map(source=>JSON.stringify(source)));
      if (tabPosition?.thread===t) {
        reader.scrollTop = tabPosition.tab.scroll || 0;
        if (!t.loadingHistory && !t.groupPage?.cursor && (!fast || fast.history || fast.historyError)) {
          tabPosition = undefined;
        }
      }
    }
    if (focusedVerify && !focusedVerify.isConnected && focusedVerifySummary?.isConnected) {
      (focusedVerifySummary.querySelector('[data-action="history-move-verify"]') ?? focusedVerifySummary).focus({preventScroll: true});
    }
  }

  function syncMailList() {
    queueNextPage();
    syncMoveRows();
  }

  function updateSelection() {
    if (!serverFolder && !agentFolder) return loadThreads();
    if (browsingFolder()) return renderList();
    if (!visibleThreads().some(t => t.id === selected)) selected = undefined;
    renderList();
    return openLiveThread(current());
  }

  function selectAgentFolder(id, navigation) {
    leaveLinkedThread(id === 'archive-trash' || isOutgoing(id) ? undefined : navigation);
    serverFolder = null;
    agentFolder = null;
    renderAgentFolders();
    folder = id;
    filter = 'all';
    byId('search').value = '';
    syncMailList();
    renderFolders();
    renderServerFolders();
    return updateSelection();
  }

  function selectServerFolder(next, focusIndex, navigation) {
    leaveLinkedThread(navigation);
    clearTimeout(searchTimer);
    if (serverFolder?.path !== next.path) serverOrderWarned = false;
    serverFolder = next;
    agentFolder = null;
    renderAgentFolders();
    filter = 'all';
    byId('search').value = '';
    syncMailList();
    renderFolders();
    renderServerFolders();
    if (focusIndex !== undefined) {
      byId('serverFolderList').querySelector(`[data-server-folder="${focusIndex}"]`)?.focus({preventScroll: true});
    }
    return loadServerThreads();
  }

  let pendingMedia, renderedMail, mailViewing, autoImageResetFailed = false;
  const mailImageViews = new Map();
  const mailCardViewing = new WeakMap();
  const mailBodyRequests = new Map();
  let reconcilingBodyViewing;
  const autoImagesKey = 'workspace.autoLoadMailImages';
  const mailImageBlockPrefix = 'workspace.mailImageBlocked.v1:';
  const unsavedMailImageBlocks = new Set();
  const mailImagesBlockedNotice = 'Изображения скрыты для этого письма.';
  const mailImageDialog = byId('mediaDialog');
  const alwaysLoadImages = byId('alwaysLoadImages');
  const narrowWorkspace = matchMedia('(max-width: 700px)');
  const readerIsHidden = () => narrowWorkspace.matches && document.body.dataset.pane !== 'reader';
  const canViewMail = () => !document.hidden && !readerIsHidden();
  let autoImagesEnabled = readAutoImagePreference();
  const autoImageObserver = new IntersectionObserver(entries => {
    // A foreground tab can resume before a queued reset from another tab reaches it.
    if (autoImagesEnabled && !readAutoImagePreference()) return applyAutoImagePreference(false);
    for (const {target: card, intersectionRect} of entries) {
      const message = messageForCard(card);
      if (intersectionRect.width && intersectionRect.height && shouldAutoLoadMailImages(card, message)) {
        showMailImages(card, message, true);
      }
    }
  }, {threshold: [0, Number.EPSILON]});

  function readAutoImagePreference() {
    try { return localStorage.getItem(autoImagesKey) === '1'; }
    catch { return false; }
  }

  const positiveMailId = value => Number.isSafeInteger(value) && value > 0;
  const imapMailNumber = value => positiveMailId(value) && value <= 4_294_967_295;
  const imapMailImageKey = (folder, validity, uid) =>
    typeof folder === 'string' && folder.length && imapMailNumber(validity) && imapMailNumber(uid)
      ? mailImageBlockPrefix + JSON.stringify(['imap', folder, validity, uid]) : undefined;
  const locationImageKey = location => imapMailImageKey(location?.folder, location?.uid_validity, location?.uid);
  const emailMailImageKey = id => positiveMailId(id) ? mailImageBlockPrefix + JSON.stringify(['email', id]) : undefined;

  function mailImageKeys(item, source) {
    const localKey = emailMailImageKey(item.archive_id ?? (!source ? item.id : undefined));
    const resolvedKey = emailMailImageKey(item.image_email_id);
    const stableImageKey = localKey ?? resolvedKey;
    const locations = Array.isArray(item.mailbox_locations) ? item.mailbox_locations : [];
    // For live details the server puts the original, EXAMINE-verified tuple first.
    // Matching only the folder and UID among aliases cannot distinguish UIDVALIDITYs.
    const own = locations[0];
    const liveKey = source && !localKey && own?.folder === item.folder && own?.uid === item.uid
      ? locationImageKey(own) : undefined;
    const selectedKey = source && item.folder === source.path
      ? imapMailImageKey(item.folder, source.uid_validity, item.uid) : undefined;
    const imageKeys = [...new Set([liveKey ?? selectedKey, localKey, ...locations.map(locationImageKey), stableImageKey].filter(Boolean))];
    return {imageKeys, stableImageKey};
  }

  function storedMailImageAliases(value) {
    if (!value?.startsWith('[')) return [];
    try {
      const aliases = JSON.parse(value);
      if (!Array.isArray(aliases)) return [];
      return aliases.filter(key => {
        if (typeof key !== 'string' || !key.startsWith(mailImageBlockPrefix + '["imap",')) return false;
        try {
          const [, folder, validity, uid] = JSON.parse(key.slice(mailImageBlockPrefix.length));
          return key === imapMailImageKey(folder, validity, uid);
        } catch { return false; }
      });
    } catch { return []; }
  }

  function saveStableMailImageBlock(key, value, aliases) {
    const known = [...new Set([...storedMailImageAliases(value), ...aliases])].sort();
    const next = known.length ? JSON.stringify(known) : '1';
    if (value !== next) localStorage.setItem(key, next);
    unsavedMailImageBlocks.delete(key);
  }

  function promoteMailImageBlock(message) {
    const {imageKeys, stableImageKey, imageIdentityUnavailable} = message;
    if (!stableImageKey || imageIdentityUnavailable) return;
    // Promote only an existing block on a confirmed overlap. Keep blocked aliases
    // for explicit show even after the backend stops reporting an old location.
    try {
      const value = localStorage.getItem(stableImageKey);
      const blockedAliases = imageKeys.filter(key => key !== stableImageKey &&
        (unsavedMailImageBlocks.has(key) || localStorage.getItem(key) !== null));
      if (blockedAliases.length) saveStableMailImageBlock(stableImageKey, value, blockedAliases);
    } catch { /* The original keys still apply while they are known. */ }
  }

  function readMailImageBlock(message) {
    // No verified identity (e.g. a live cross-folder reply), or unavailable storage: ask manually.
    if (!message?.imageKeys?.length) return null;
    if (message.imageKeys.some(key => unsavedMailImageBlocks.has(key))) return true;
    try { return message.imageKeys.some(key => localStorage.getItem(key) !== null); }
    catch { return null; }
  }

  function writeMailImageBlock(message, blocked) {
    let saved = true;
    const {imageKeys = [], stableImageKey} = message;
    const aliases = imageKeys.filter(key => key !== stableImageKey);
    let value;
    if (stableImageKey) {
      try {
        value = localStorage.getItem(stableImageKey);
        if (!blocked) aliases.push(...storedMailImageAliases(value));
      } catch { saved = false; }
    }
    for (const key of new Set(aliases)) {
      try {
        if (blocked) localStorage.setItem(key, '1');
        else localStorage.removeItem(key);
        unsavedMailImageBlocks.delete(key);
      } catch {
        if (blocked) unsavedMailImageBlocks.add(key);
        saved = false;
      }
    }
    if (stableImageKey) {
      try {
        if (blocked) saveStableMailImageBlock(stableImageKey, value, aliases);
        else if (saved) {
          localStorage.removeItem(stableImageKey);
          unsavedMailImageBlocks.delete(stableImageKey);
        }
      } catch {
        if (blocked) unsavedMailImageBlocks.add(stableImageKey);
        saved = false;
      }
    }
    return saved;
  }

  function applyAutoImagePreference(enabled) {
    if (byId('settingsAutoImages')) byId('settingsAutoImages').checked = enabled;
    if (autoImagesEnabled === enabled) return;
    autoImagesEnabled = enabled;
    if (!enabled) clearMailImageViews(true);
    syncMailImageVisibility();
  }

  window.addEventListener('storage', event => {
    if (event.key !== autoImagesKey && event.key !== null && !event.key.startsWith(mailImageBlockPrefix)) return;
    try { if (event.storageArea !== localStorage) return; }
    catch { return applyAutoImagePreference(false); }
    if (event.key === autoImagesKey || event.key === null) {
      autoImageResetFailed = false;
      applyAutoImagePreference(readAutoImagePreference());
    }
    if (event.key !== autoImagesKey) {
      for (const card of byId('reader').querySelectorAll('[data-mail-index][open]')) {
        const message = messageForCard(card);
        if (!message || (event.key !== null && !message.imageKeys?.includes(event.key))) continue;
        if (readMailImageBlock(message) === true && mailImageViews.has(card)) {
          clearMailImageView(card, true);
        }
        updateMailImageBlockNotice(card, message);
        watchMailCard(card, message);
      }
    }
  });

  function messageForCard(card) {
    if (card && renderedMail && renderedMail.thread === current()) return renderedMail.messages[Number(card.dataset.mailIndex)];
  }

  async function saveMessageMark(card, field, value) {
    const message = messageForCard(card);
    if (!markIdentity(message)) return;
    const key = markKey(message, field);
    if (pendingMarkWrites.has(key)) {
      syncMessageActions(card, message);
      return;
    }
    const sourceId = message.attachmentEmailId;
    const fieldName = markProperty(field);
    const operation = {value};
    pendingMarkWrites.set(key, operation);
    syncMessageActions(card, message);
    try {
      const byArchiveId = positiveMailId(sourceId);
      const endpoint = byArchiveId ? `/api/emails/${sourceId}/${field === 'follow_up' ? 'follow-up' : field === 'is_important' ? 'important' : 'favorite'}` :
        '/api/workspace/message-marks';
      const body = {[field]: value};
      if (!byArchiveId) body.read_binding = message.readBinding;
      const saved = await loadJSON(endpoint, {method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      if (pendingMarkWrites.get(key) !== operation) return;
      if (saved[field] !== value || (byArchiveId && saved.id !== sourceId)) throw Error('Unexpected mark response');
      message[fieldName] = value;
      if (field==='is_important') refreshImportant(true);
      flagDesk?.refresh();
      for (const thread of new Set([...threads,current(),...(conversationTabs?.cachedRows()||[])])) {
        if (!thread) continue;
        thread.detailRequest?.markWrites?.set(key, value);
        for (const item of thread.messages || []) {
          if (markKey(item, field) === key) {
            item[fieldName] = value;
            if (thread.searchHit && item.folderAnchor && field !== 'follow_up') thread.searchHit[field] = value;
          }
        }
      }
      if (mailSearch) renderList();
      refreshMarksList();
    } catch {
      if (pendingMarkWrites.get(key) === operation) {
        showToast(field === 'follow_up' ? 'Не удалось сохранить флаг письма. Попробуйте ещё раз.' :
          field==='is_important' ? 'Не удалось сохранить отметку «Важно».' : 'Не удалось сохранить звезду. Попробуйте ещё раз.', 'error');
      }
    } finally {
      if (pendingMarkWrites.get(key) === operation) {
        pendingMarkWrites.delete(key);
        if (current()?.messages) renderReader({keepScroll: true});
      }
    }
  }

  function refreshMarksList() {
    if (needsAccountCatalog || readerPageSuspended) return;
    if (deferListRefresh()) return;
    if (folder === 'linked') void openLiveThread(current(), {quiet: true});
    else void loadThreads(false, true);
  }
  window.addEventListener('mail-draft-changed', refreshMarksList);
  function outgoingThread(source) {
    const thread = current();
    return !needsAccountCatalog && !readerPageSuspended &&
      thread?.messages?.some(message => JSON.stringify(composeSource(message)) === source) ? thread : null;
  }
  window.addEventListener('mail-outgoing-drafts', ({detail}) => {
    const thread = outgoingThread(detail.source);
    if (thread && thread.hasDraft !== detail.hasDraft) {
      thread.hasDraft = detail.hasDraft;
      renderList();
    }
  });
  window.addEventListener('mail-outgoing-sent', ({detail}) => {
    const thread = outgoingThread(detail.source);
    if (thread) void openLiveThread(thread, {quiet: true, forceHistory: true, forceDetail: true});
  });
  window.addEventListener('mail-outgoing-notice', ({detail}) => showToast(detail.message, detail.type));

  byId('reader').addEventListener('change', event => {
    const control = event.target.closest('[data-mail-follow-up] select');
    if (control && (!control.value || Object.hasOwn(followUpLabels, control.value))) {
      void saveMessageMark(control.closest('[data-mail-index]'), 'follow_up', control.value || null);
    }
  });

  function liveSearchSelection(thread) {
    const source = thread?.source;
    if ((mailSearch || browsingFolder()) && thread?.searchHit && source && !thread.archived && thread === current()) {
      return JSON.stringify(['search', thread.id, source.path, source.uid_validity, source.uids, readerAccountContext]);
    }
  }

  function mailBodySelection(readerOnly = Boolean(representativeView)) {
    const thread = current();
    const source = thread?.source;
    if (thread?.searchHit) return liveSearchSelection(thread);
    if (thread?.globalFavorite && source && !thread.archived && (globalFavorites() || browsingFolder())) {
      return JSON.stringify(['favorites', source.path, source.uid_validity, source.uids, readerAccountContext]);
    }
    const page = readerPage(thread);
    if (source && page?.path === source.path && (browsingFolder() || serverFolder?.path === source.path)) {
      return JSON.stringify([source.path, source.uid_validity, source.uids, thread.archiveAnchor, thread.archived,
        page.counts_context, ...(readerOnly ? [readerAccountContext] : [page.liveOnly, page.account_key])]);
    }
  }

  function sameLazyBodyLocation(old, message) {
    return (old.bodyBinding || old.bodyHydrated || message.bodyBinding || message.bodyHydrated) &&
      message.bodyLocation && old.bodyLocation === message.bodyLocation && sameMailOwner(old, message);
  }

  function showMailBodyStatus(card, status, {busy = false, retry = false} = {}) {
    const letter = card.querySelector('.letter[data-pending]');
    if (!letter) return;
    if (!letter.firstElementChild) {
      letter.innerHTML = '<p data-mail-body-status></p><button type="button" class="button" data-mail-action="body-retry" hidden>Повторить</button>';
    }
    const skeleton = letter.querySelector('[data-mail-body-skeleton]');
    if (busy && !skeleton) letter.insertAdjacentHTML('beforeend', mailBodySkeleton);
    else if (!busy) skeleton?.remove();
    const statusNode = letter.querySelector('[data-mail-body-status]');
    if (statusNode.textContent !== status) statusNode.textContent = status;
    if (letter.getAttribute('aria-busy') !== String(busy)) letter.setAttribute('aria-busy', String(busy));
    if (busy) {
      statusNode.setAttribute('aria-hidden', 'true');
      letter.setAttribute('role', 'group');
      if (letter.getAttribute('aria-label') !== status) letter.setAttribute('aria-label', status);
    } else {
      statusNode.removeAttribute('aria-hidden');
      clearMailBodyLoadingLabel(letter);
    }
    letter.querySelector('[data-mail-action="body-retry"]').hidden = !retry;
  }

  function clearMailBodyLoadingLabel(letter) {
    letter.removeAttribute('aria-label');
    letter.removeAttribute('role');
  }

  function clearMailBodyLoading(card) {
    const letter = card.querySelector('.letter[data-pending][aria-busy="true"]');
    if (!letter) return;
    letter.removeAttribute('aria-busy');
    clearMailBodyLoadingLabel(letter);
    letter.replaceChildren();
  }

  function cancelMailBodyRequest(card, keepLoading = false) {
    const request = mailBodyRequests.get(card);
    mailBodyRequests.delete(card);
    request?.controller.abort();
    if (!keepLoading) clearMailBodyLoading(card);
  }

  function cancelMailBodyRequests(keepLoading = false) {
    for (const card of mailBodyRequests.keys()) cancelMailBodyRequest(card, keepLoading);
  }

  function loadSnapshotMailBody(card, message, retry, foreground) {
    const state = representativeView, history = state?.history;
    if (!state || !history?.snapshot || !currentRepresentative(state) || movePending) return;
    if (state.historyError && !retry) {
      showMailBodyStatus(card, 'Не удалось проверить письмо.', {retry: true});
      finishReaderBody(card, 'Не удалось проверить письмо.');
      return;
    }
    if (!retry && history.generation === historyGeneration && readerTextRemaining(history) > 0) {
      const body = reuseReaderText({folder: message.reportedFolder, uid_validity: message.bodyEpoch, uid: message.bodyUid},
        message.bodyContext);
      if (body !== undefined) {
        Object.assign(message, {body, bodyHydrated: true, cachedText: true, snapshotBodyPending: false});
        presentMailBody(card, message, state.thread);
        return;
      }
    }
    if (retry && card.contains(document.activeElement)) card.querySelector('summary')?.focus({preventScroll: true});
    if (foreground) beginReaderBody(card);
    showMailBodyStatus(card, 'Проверяем письмо…', {busy: true});
    if (reconcilingBodyViewing !== mailViewing && !state.historyRequest) void loadRepresentativeHistory(state);
  }

  async function retryDisconnectedMailBody(card, message, cardState, readerState) {
    if (cardState.httpBodyRetry || readerState.historyRequest || movePending) return;
    const generation = historyGeneration;
    cardState.httpBodyRetry = true;
    if (card.contains(document.activeElement)) card.querySelector('summary')?.focus({preventScroll: true});
    beginReaderBody(card);
    showMailBodyStatus(card, 'Проверяем письмо…', {busy: true});
    let outcome;
    try {
      outcome = await loadRepresentativeHistory(readerState);
    } finally {
      cardState.httpBodyRetry = false;
    }
    if (!currentRepresentative(readerState) || !card.isConnected || !card.open || readerIsHidden() ||
        mailCardViewing.get(card) !== cardState || messageForCard(card) !== message) return;
    if (historyGeneration !== generation) return syncMailBodyCards();
    if (outcome !== 'ok' || message.bodyReadGeneration !== generation ||
        readerState.history?.generation !== generation || !message.bodyBinding) {
      showMailBodyStatus(card, 'Не удалось проверить письмо.', {retry: true});
      finishReaderBody(card, 'Не удалось проверить письмо.');
      return;
    }
    cardState.bodyFailure = undefined;
    return loadMailBody(card, message, true, true, true);
  }

  async function loadMailBody(card, message, retry = false, foreground = retry, verifiedHttpRetry = false) {
    const state = mailCardViewing.get(card);
    const thread = current();
    const viewing = mailViewing;
    const selection = mailBodySelection();
    if (readerIsHidden() || !card.open || !card.isConnected || !state || !selection ||
        !message || messageForCard(card) !== message || state.message !== message) return;
    const progressive = representativeView;
    if (readerHistoryDisconnected && progressive?.thread === thread && !verifiedHttpRetry &&
        (message.snapshotBodyPending || message.bodyBinding) && !state.bodyFailure?.terminal) {
      if (retry) return retryDisconnectedMailBody(card, message, state, progressive);
      if (!state.httpBodyRetry && !mailBodyRequests.has(card)) {
        showMailBodyStatus(card, 'Не удалось проверить письмо.', {retry: true});
        finishReaderBody(card, 'Не удалось проверить письмо.');
      }
      return;
    }
    if (message.snapshotBodyPending) return loadSnapshotMailBody(card, message, retry, foreground);
    if (!message.bodyBinding) return;
    if (mailBodyRequests.has(card)) {
      if (foreground) beginReaderBody(card);
      return;
    }
    if (state.bodyFailure?.terminal) {
      showMailBodyStatus(card, state.bodyFailure.text);
      return;
    }
    const announceLoad = (foreground && (!state.bodyFailure || retry)) ||
      (!representativeView && readerBodyOwner === thread && card.dataset.mailIndex === '0');
    if (thread.detailRequest || (!verifiedHttpRetry && reconcilingBodyViewing === viewing)) {
      if (!state.bodyFailure) {
        if (announceLoad) beginReaderBody(card);
        if (foreground) showMailBodyStatus(card, 'Загрузка письма…', {busy: true});
      }
      return;
    }
    const focusRetry = () => document.activeElement === card.querySelector('[data-mail-action="body-retry"]');
    if (progressive?.thread === thread && message.bodyReadGeneration !== historyGeneration) {
      if (retry && !readerHistoryDisconnected) {
        if (focusRetry()) card.querySelector('summary')?.focus({preventScroll: true});
        beginReaderBody(card);
        showMailBodyStatus(card, 'Загрузка письма…', {busy: true});
        void loadRepresentativeHistory(progressive);
      } else if (progressive.historyError || progressive.historyVerificationFailed || readerHistoryDisconnected) {
        showMailBodyStatus(card, 'Не удалось проверить письмо.', {retry: true});
        finishReaderBody(card, 'Не удалось проверить письмо.');
      } else if (foreground) {
        beginReaderBody(card);
        showMailBodyStatus(card, 'Загрузка письма…', {busy: true});
      }
      return;
    }
    if (state.bodyFailure && !retry) {
      showMailBodyStatus(card, state.bodyFailure.text, {retry: true});
      return;
    }
    const expired = state.bodyFailure?.refresh;
    if (focusRetry()) card.querySelector('summary')?.focus({preventScroll: true});
    const startedAccount = readerAccountContext;
    const cacheScope = progressive?.thread === thread && progressive.readerAccount === startedAccount;
    const {bodyBinding, bodyContext, bodyUid, bodyLocation, reportedFolder, bodyEpoch} = message;
    if (!retry && !state.bodyFailure && bodyLocation && cacheScope &&
        message.bodyReadGeneration === historyGeneration && progressive.history?.generation === historyGeneration) {
      const body = reuseReaderText({folder: reportedFolder, uid_validity: bodyEpoch, uid: bodyUid}, bodyContext);
      if (body !== undefined) {
        Object.assign(message, {body, bodyBinding: undefined, bodyHydrated: true, cachedText: true});
        presentMailBody(card, message, thread);
        return;
      }
    }
    if (announceLoad) beginReaderBody(card);
    if (expired) {
      showMailBodyStatus(card, 'Обновляем письмо…', {busy: true});
      const outcome = await openLiveThread(thread, {quiet: true, forceHistory: true});
      if (card.isConnected && mailCardViewing.get(card) === state && messageForCard(card) === message &&
          state.bodyFailure?.refresh) {
        if (outcome !== 'failed') {
          state.bodyFailure = undefined;
          loadMailBody(card, message);
        } else if (card.open && !readerIsHidden()) {
          showMailBodyStatus(card, state.bodyFailure.text, {retry: true});
          finishReaderBody(card, state.bodyFailure.text);
        }
      }
      return;
    }
    state.bodyFailure = undefined;
    const request = {selection, thread, viewing, message, binding: bodyBinding, controller: new AbortController()};
    const active = () => mailBodyRequests.get(card) === request && !request.controller.signal.aborted &&
      card.open && card.isConnected && !readerIsHidden() && current() === thread &&
      mailViewing === viewing && messageForCard(card) === message && message.bodyBinding === bodyBinding &&
      mailBodySelection() === selection;
    mailBodyRequests.set(card, request);
    showMailBodyStatus(card, 'Загрузка письма…', {busy: true});
    try {
      const item = await loadJSON('/api/workspace/folders/message-body', {
        signal: request.controller.signal, cache: 'no-store', headers: {'X-Mail-Body-Binding': bodyBinding},
      });
      if (!active()) return;
      const observed = item.mailbox_locations?.[0];
      if (!bodyLocation || !imapMailNumber(bodyUid) || item.uid !== bodyUid || item.folder !== reportedFolder ||
          observed?.uid !== bodyUid || observed?.folder !== reportedFolder || locationImageKey(observed) !== bodyLocation ||
          (bodyContext && bodyContext !== item.body_context) || item.body_binding || typeof item.body_text !== 'string') {
        evictReaderHistory(entry => entry.cards.some(card => card.folder === reportedFolder));
        evictReaderText(entry => entry.folder === reportedFolder);
        throw Error('Reader body identity mismatch');
      }
      mailBodyRequests.delete(card);
      const {imageKeys, stableImageKey} = mailImageKeys(item, thread.source);
      Object.assign(message, mailBodyFields(item, observed), {
        hasAttachments: item.has_attachments === true || (item.truncated && message.hasAttachments),
        readBinding: item.read_binding,
        bodyBinding: undefined, bodyHydrated: true, snapshotOnly: false,
        imageKeys, stableImageKey, imageIdentityUnavailable: item.image_identity_unavailable === true,
        archiveId: item.archive_id, attachmentEmailId: item.archive_id,
        followUp: item.follow_up, isImportant: item.is_important, isFavorite: item.is_favorite,
      });
      promoteMailImageBlock(message);
      presentMailBody(card, message, thread);
      if (cacheScope && bodyContext && startedAccount === readerAccountContext &&
          card.isConnected && card.open && card.querySelector(':scope > .letter > .letter-body')) rememberReaderText(item);
    } catch (error) {
      if (!active()) return;
      if ([401, 403].includes(error.status)) {
        readerAccountContext = undefined;
        resetReaderAccountView();
        byId('catalogNote').textContent = 'Нет доступа к письмам.';
        return;
      }
      const terminal = error.status === 422;
      const refresh = [404, 409, 410].includes(error.status);
      if (terminal || refresh) {
        evictReaderHistory(entry => entry.cards.some(card => card.folder === reportedFolder));
        evictReaderText(entry => entry.folder === reportedFolder);
      }
      const text = terminal ? 'Содержимое письма недоступно для просмотра.' :
        refresh ? 'Письмо изменилось или ссылка устарела.' : 'Не удалось загрузить письмо.';
      state.bodyFailure = {terminal, refresh, text};
      showMailBodyStatus(card, text, {retry: !terminal});
      finishReaderBody(card, text);
    } finally {
      if (mailBodyRequests.get(card) === request) mailBodyRequests.delete(card);
    }
  }

  function presentMailBody(card, message, thread) {
    // The full MIME may reveal a file missing from the header-only response.
    card.querySelector('.msg-preview').textContent = messagePreview(message);
    const heading = card.querySelector('.msg-heading');
    const clip = heading.querySelector('.mail-clip');
    if (!message.hasAttachments) clip?.remove();
    else if (!clip) heading.querySelector('strong').insertAdjacentHTML('afterend', attachmentIndicator(true));
    renderedMail.summaries[Number(card.dataset.mailIndex)] =
      renderMessageSummary(message, thread, thread.detailThreadSubject ?? thread.subject);
    finishReaderBody(card, 'Письмо загружено.');
    renderReader({keepScroll: true});
    activateMailCard(card, message);
  }

  function syncMailBodyCards() {
    const selection = mailBodySelection();
    for (const [card, request] of mailBodyRequests) {
      if (!card.isConnected || !card.open || readerIsHidden() || current() !== request.thread ||
          mailViewing !== request.viewing || messageForCard(card) !== request.message ||
          selection !== request.selection) cancelMailBodyRequest(card);
      else if (request.message.bodyBinding !== request.binding) cancelMailBodyRequest(card, Boolean(request.message.bodyBinding));
    }
    const cards = byId('reader').querySelectorAll('[data-mail-index][open]');
    if (readerIsHidden()) {
      cards.forEach(clearMailBodyLoading);
      return;
    }
    for (const card of cards) {
      const message = messageForCard(card);
      if (message?.bodyBinding || message?.snapshotBodyPending) loadMailBody(card, message);
    }
  }

  function resetAttachmentCard(state) {
    state.request?.controller.abort();
    state.request = state.manifest = state.notice = state.renewedParts = undefined;
    state.retryManifest = false;
  }

  function prepareAttachmentCards(thread) {
    const source = thread?.source;
    const page = readerPage(thread);
    const scope = thread?.searchHit ? liveSearchSelection(thread) : source && page?.path === source.path
      ? JSON.stringify([source.path, source.uid_validity, thread.archived, readerAccountContext,
        page?.counts_context, page?.account_key]) : undefined;
    if (scope !== attachmentScope || mailViewing !== attachmentViewing) {
      for (const state of attachmentCards.values()) resetAttachmentCard(state);
      attachmentCards.clear();
      attachmentScope = scope;
      attachmentViewing = mailViewing;
    }
    if (!scope) return;
    const identities = new Map();
    for (const message of thread.messages) {
      const context = message.attachmentContext;
      const locationKey = attachmentLocationKey(message.attachmentLocation);
      if (!validAttachmentVersion(context) || !locationKey) continue;
      identities.set(context, identities.has(context) ? null : {
        locationKey, manifestAvailable: message.truncated && validAttachmentBinding(message.attachmentManifestBinding),
      });
    }
    for (const [context, state] of attachmentCards) {
      const identity = identities.get(context);
      if (identity?.locationKey !== state.locationKey) {
        resetAttachmentCard(state);
        attachmentCards.delete(context);
      } else if (state.manifestAvailable && !identity.manifestAvailable) {
        resetAttachmentCard(state);
      }
    }
    for (const [context, identity] of identities) {
      if (!identity) continue;
      const previous = attachmentCards.get(context);
      if (previous) Object.assign(previous, identity);
      else attachmentCards.set(context, {context, ...identity});
    }
  }

  function attachmentSelectionKey() {
    if (current()?.searchHit) return liveSearchSelection(current());
    const source = current()?.source;
    const page = readerPage(current());
    if (source && page?.path === source.path) {
      return JSON.stringify([source.path, source.uid_validity, source.uids, current()?.archiveAnchor, readerAccountContext,
        page?.counts_context, page?.account_key]);
    }
  }

  function activeAttachmentRequest(state, request) {
    return state.request === request && !request.controller.signal.aborted &&
      state.card?.isConnected && state.card.open && !readerIsHidden() &&
      attachmentState(messageForCard(state.card)) === state && attachmentSelectionKey() === request.selection;
  }

  function syncAttachmentCardStatus(state) {
    const card = state.card;
    if (!card?.isConnected) return;
    const button = card.querySelector('[data-mail-action="attachment-manifest"]');
    if (button) {
      if (state.request) button.setAttribute('aria-disabled', 'true');
      else button.removeAttribute('aria-disabled');
    }
    const statusNode = card.querySelector('[data-attachment-status]');
    const count = state.manifest?.attachments.length;
    const status = state.request?.status ?? state.notice ??
      (count === undefined ? '' : count ? `Найдено вложений: ${count}.` : 'Вложений нет.');
    if (statusNode && statusNode.textContent !== status) statusNode.textContent = status;
  }

  function syncAttachmentCards() {
    for (const state of attachmentCards.values()) {
      if (!state.card?.open || readerIsHidden()) clearAttachmentCard(state.card);
      else if (state.request && !activeAttachmentRequest(state, state.request)) {
        state.request.controller.abort();
        state.request = undefined;
      }
      syncAttachmentCardStatus(state);
    }
  }

  function clearAttachmentCard(card) {
    const message = messageForCard(card);
    const state = attachmentState(message);
    if (!state || state.card !== card) return;
    const changedLinks = state.manifest || state.renewedParts;
    resetAttachmentCard(state);
    if (changedLinks) {
      const meta = card.querySelector('[data-mail-letter-meta]');
      if (meta) meta.innerHTML = renderedMail.letterMeta[Number(card.dataset.mailIndex)] = renderLetterMeta(message);
    }
    syncAttachmentCardStatus(state);
  }

  function startAttachmentRequest(state, status) {
    const selection = attachmentSelectionKey();
    if (!selection || !state || state.request) return;
    const request = {selection, status, controller: new AbortController()};
    state.request = request;
    if (!activeAttachmentRequest(state, request)) {
      state.request = undefined;
      return;
    }
    state.notice = undefined;
    syncAttachmentCardStatus(state);
    return request;
  }

  async function readAttachmentCard(state, request) {
    const {folder: path, uid_validity, uid} = messageForCard(state.card).attachmentLocation;
    const params = new URLSearchParams({path, uid_validity, uid});
    const data = await loadJSON(`${liveAttachmentPath}/refresh?${params}`, {signal: request.controller.signal, cache: 'no-store'});
    if (!activeAttachmentRequest(state, request) || data?.attachment_context !== state.context ||
        attachmentLocationKey(data.attachment_location) !== state.locationKey) throw Error('Attachment card changed');
    return {...data, observedAt: observeAttachmentTime()};
  }

  async function readAttachmentManifest(state, request, binding) {
    if (!activeAttachmentRequest(state, request) || !validAttachmentBinding(binding)) throw Error('Missing manifest binding');
    const data = await loadJSON(`${liveAttachmentPath}/manifest/${binding}`, {signal: request.controller.signal, cache: 'no-store'});
    if (!activeAttachmentRequest(state, request) || data?.attachment_context !== state.context ||
        attachmentLocationKey(data.attachment_location) !== state.locationKey ||
        !Array.isArray(data.attachments) || !data.attachments.every(name => typeof name === 'string') ||
        !Array.isArray(data.live_attachments)) throw Error('Invalid attachment manifest');
    return {...data, observedAt: observeAttachmentTime()};
  }

  async function showAttachmentManifest(card) {
    const message = messageForCard(card);
    const state = attachmentState(message);
    if (!state || state.manifest || !message.truncated || !validAttachmentBinding(message.attachmentManifestBinding)) return;
    const request = startAttachmentRequest(state, 'Проверяем вложения…');
    if (!request) return;
    let returnFocus = false;
    try {
      let binding = message.attachmentManifestBinding;
      if (state.retryManifest || attachmentRemaining(detailAttachmentTiming(message)) <= attachmentExpiryMargin) {
        const fresh = await readAttachmentCard(state, request);
        if (attachmentRemaining(attachmentTiming(fresh)) <= attachmentExpiryMargin) throw Error('Stale manifest binding');
        binding = fresh.manifest_binding;
      }
      const manifest = await readAttachmentManifest(state, request, binding);
      if (!activeAttachmentRequest(state, request)) return;
      state.manifest = manifest;
      state.retryManifest = false;
      returnFocus = document.activeElement === state.card.querySelector('[data-mail-action="attachment-manifest"]');
    } catch {
      if (activeAttachmentRequest(state, request)) {
        state.retryManifest = true;
        state.notice = 'Не удалось получить список вложений. Попробуйте ещё раз.';
      }
    } finally {
      if (state.request === request) {
        state.request = undefined;
        if (state.manifest) {
          renderReader({keepScroll: true});
          if (returnFocus) (state.card.querySelector('a.attachment') ??
            state.card.querySelector('[data-attachment-status]'))?.focus({preventScroll: true});
        } else syncAttachmentCardStatus(state);
      }
    }
  }

  function attachmentPart(files, descriptors, index, unavailable) {
    if (Array.isArray(files) && !(Array.isArray(unavailable) && unavailable.some(item => item?.display_index === index))) {
      return liveAttachmentBindings(files, descriptors).get(index);
    }
  }

  function sameAttachmentPart(a, b) {
    return b && a.part_id === b.part_id && a.display_index === b.display_index && a.filename === b.filename &&
      (a.original_sha256 ?? null) === (b.original_sha256 ?? null) &&
      (a.section_version ?? null) === (b.section_version ?? null);
  }

  async function openLiveAttachment(event, link, preview = false) {
    if (!preview && (event.defaultPrevented || event.button > 1)) return;
    const card = link.closest('[data-mail-index]');
    const message = messageForCard(card);
    const state = attachmentState(message);
    const manifest = state?.manifest;
    const index = Number(link.dataset.liveAttachment);
    const part = manifest ? attachmentPart(manifest.attachments, manifest.live_attachments, index, manifest.unavailable_attachments)
      : attachmentPart(message?.attachments, message?.liveAttachments, index);
    const record = attachmentLink(state, message, part);
    const valid = state?.card === card && card.open && canViewMail() && record &&
      link.getAttribute('href') === `${liveAttachmentPath}/${record.part.binding}`;
    if (valid && attachmentRemaining(record.timing) > attachmentExpiryMargin) {
      return preview ? link.getAttribute('href') : undefined;
    }
    if (!preview) event.preventDefault();
    if (!valid) return;
    const request = startAttachmentRequest(state, 'Обновляем ссылку на вложение…');
    if (!request) return;
    try {
      const fresh = await readAttachmentCard(state, request);
      let data = fresh;
      if (manifest) {
        if (attachmentRemaining(attachmentTiming(fresh)) <= attachmentExpiryMargin) throw Error('Stale manifest binding');
        data = await readAttachmentManifest(state, request, fresh.manifest_binding);
      }
      const renewed = attachmentPart(data.attachments, data.live_attachments, index, data.unavailable_attachments);
      const timing = attachmentTiming(data);
      const currentMessage = messageForCard(state.card);
      const displayed = manifest ? state.manifest === manifest && part :
        attachmentPart(currentMessage?.attachments, currentMessage?.liveAttachments, index);
      if (!activeAttachmentRequest(state, request) || !canViewMail() ||
          !sameAttachmentPart(part, renewed) || !sameAttachmentPart(part, displayed) ||
          attachmentRemaining(timing) <= attachmentExpiryMargin) throw Error('Attachment is no longer available');
      state.renewedParts ??= new Map();
      state.renewedParts.set(index, {part: renewed, timing, manifest});
      renderReader({keepScroll: true});
      if (preview) return liveAttachmentPath+'/'+renewed.binding;
      // Navigate only after identity and freshness checks; the browser handles the
      // original response and its Content-Disposition without fetching a blob.
      const anchor = document.createElement('a');
      anchor.href = new URL(`${liveAttachmentPath}/${renewed.binding}`, location.origin).href;
      anchor.click();
    } catch {
      if (activeAttachmentRequest(state, request)) {
        state.notice = 'Не удалось обновить ссылку на вложение. Попробуйте ещё раз.';
      }
    } finally {
      if (state.request === request) {
        state.request = undefined;
        syncAttachmentCardStatus(state);
      }
    }
  }

  function syncMailViewing(thread) {
    if (!thread && listStatus !== 'loading') {
      mailViewing = undefined;
      return;
    }
    if (!thread) return; // Retain the viewing across a refresh placeholder.
    const source = thread.source;
    const scope = source ? JSON.stringify(['server', source.path, source.uid_validity])
      : thread.agentSource ? JSON.stringify(['agent', thread.agentSource.folderId])
      : JSON.stringify(['local', folder]);
    const uids = source?.uids.split(',');
    // A refreshed IMAP thread may acquire a new anchor but keeps its viewing if UIDs overlap.
    let continues = mailViewing?.scope === scope;
    if (continues && uids) {
      // Archived copies can have a new anchor UID, or no live UID at all.
      continues = thread.archived && mailViewing.archiveAnchor && thread.localArchiveIds?.length
        ? thread.localArchiveIds.includes(mailViewing.archiveAnchor)
        : uids.some(uid => mailViewing.uids.includes(uid));
    } else if (continues && mailViewing.threadId !== thread.id) {
      // A passive local regroup may also replace the selected thread key. Wait for its messages.
      if (!thread.messages) return;
      continues = thread.messages.some(message => mailViewing.cards.has(message.viewingKey ?? message));
    }
    if (!continues) mailViewing = {scope, cards: new Map()};
    Object.assign(mailViewing, {uids, threadId: thread.id, archiveAnchor: thread.archiveAnchor});
  }

  function shouldAutoLoadMailImages(card, message) {
    const viewing = mailCardViewing.get(card);
    return !message?.snapshotOnly && autoImagesEnabled && canViewMail() && card.isConnected && card.open &&
      viewing && !viewing.attempted && pendingMedia?.card !== card && !message?.imageIdentityUnavailable &&
      Boolean(card.querySelector('[data-mail-action="media"]')) && readMailImageBlock(message) === false;
  }

  function watchMailCard(card, message = messageForCard(card)) {
    if (shouldAutoLoadMailImages(card, message)) autoImageObserver.observe(card);
    else autoImageObserver.unobserve(card);
  }

  function updateMailImageBlockNotice(card, message) {
    const status = card.querySelector('[data-mail-image-status]');
    if (status && !mailImageViews.has(card)) {
      status.textContent = mailCardViewing.get(card)?.notice ||
        (readMailImageBlock(message) === true ? mailImagesBlockedNotice : '');
    }
  }

  function activateMailCard(card, message, foreground = false) {
    const viewing = mailCardViewing.get(card);
    if (!viewing) return;
    viewing.open = true;
    if (message.bodyBinding || message.snapshotBodyPending) return loadMailBody(card, message, false, foreground);
    const letter = card.querySelector('.letter[data-pending]');
    if (letter) {
      letter.innerHTML = renderLetter(message);
      letter.removeAttribute('aria-busy');
      clearMailBodyLoadingLabel(letter);
      delete letter.dataset.pending;
    }
    hydrateMailContent(card, message);
    updateMailImageBlockNotice(card, message);
    watchMailCard(card, message);
  }

  // The representative is a history-loading anchor. The active letter is the
  // owner's selection; other letters stay expanded while that selection moves.
  function mailSelectionKey(message) {
    return readIdentity(message) ?? message.viewingKey ?? message;
  }

  function paintActiveMail(card, active) {
    card.toggleAttribute('data-active-mail', active);
    const summary = card.querySelector(':scope > summary');
    if (active) summary.setAttribute('aria-current', 'true');
    else summary.removeAttribute('aria-current');
  }

  function selectMailCard(card) {
    const message = messageForCard(card);
    if (!mailViewing || !message) return;
    mailViewing.activeKey = mailSelectionKey(message);
    const previous = byId('reader').querySelector('[data-active-mail]');
    if (previous && previous !== card) paintActiveMail(previous, false);
    paintActiveMail(card, true);
    syncAssistantSelection(current(), message);
  }

  function mountMailCard(card, message, {initiallyOpen = false, restore = true} = {}) {
    const key = message.viewingKey ?? message;
    let state = restore && mailViewing.cards.get(key);
    if (!state || !sameMailOwner(state.message, message) || !sameMailContent(state.message, message)) {
      const sameBodyLocation = state && (sameLazyBodyLocation(state.message, message) ||
        (current()?.archived === true && message.archiveId && message.archiveId === state.message.archiveId));
      state = {open: sameBodyLocation ? state.open : initiallyOpen, attempted: false, notice: '', message};
      mailViewing.cards.set(key, state);
    } else state.message = message;
    mailCardViewing.set(card, state);
    card.open = state.open;
    if (state.open) activateMailCard(card, message);
  }

  function syncMailImageVisibility() {
    autoImageObserver.takeRecords();
    autoImageObserver.disconnect();
    if (readerIsHidden()) clearMailImageViews(true);
    else if (document.hidden) {
      for (const [card, state] of mailImageViews) {
        if (state.automatic && state.pending.size) clearMailImageView(card, true, 'Загрузка отменена.');
      }
    }
    if (autoImagesEnabled && canViewMail()) {
      byId('reader').querySelectorAll('[data-mail-index][open]').forEach(card => watchMailCard(card));
    }
  }
  function syncReaderVisibility() {
    if (!canViewMail()) {
      readerBodyOwner = undefined;
      publishReaderLoad(readerBodyLive);
      publishReaderLoad(readerHistoryLive);
    } else if (explicitRead?.archiveId && renderedMail?.thread === explicitRead.thread) {
      // A linked thread opened in a background tab counts only on first view.
      for (const card of byId('reader').querySelectorAll('[data-mail-index][open]')) {
        readOpenedMessage(current(), messageForCard(card), card);
      }
    }
    syncMailBodyCards();
    for (const state of attachmentCards.values()) {
      const message = messageForCard(state.card);
      if (message) attachmentRemaining(detailAttachmentTiming(message));
      if (state.manifest) attachmentRemaining(attachmentTiming(state.manifest));
      for (const record of state.renewedParts?.values() ?? []) attachmentRemaining(record.timing);
    }
    syncAttachmentCards();
    syncMailImageVisibility();
    syncMoveRows();
  }
  document.addEventListener('visibilitychange', syncReaderVisibility);
  narrowWorkspace.addEventListener('change', syncReaderVisibility);
  window.addEventListener('pagehide', event => {
    mailAssistant.clear(false);
    readerPageSuspended = true;
    evictReaderHistory();
    evictReaderText();
    if (event.persisted) {
      // Do not leave a cached letter in the restored DOM while checking
      // authorization again after Back (including a logout in another page).
      historyGeneration++;
      catalogRequest?.abort();
      catalogRequest = undefined;
      resetReaderAccountView(false);
    }
    cancelMailBodyRequests();
    for (const state of attachmentCards.values()) clearAttachmentCard(state.card);
  });
  window.addEventListener('pageshow', async event => {
    readerPageSuspended = false;
    if (!event.persisted) return;
    const prior = listRequest;
    if (await loadFolderCatalog() && prior === listRequest) void loadThreads();
  });

  function leaveArchiveTrash() {
    if (trashPurgeDialog.open) trashPurgeDialog.close();
    trashFolder?.detailRequest?.abort();
    trashFolder = undefined;
  }

  function syncTrashSelection() {
    const state = trashFolder;
    const button = byId('trashRestoreSelected');
    const count = state?.checked.size || 0;
    const purge = byId('trashPurgeSelected');
    purge.hidden = button.hidden = !inArchiveTrash() || !count;
    purge.disabled = button.disabled = Boolean(state?.saving);
    purge.setAttribute('aria-label', `Удалить навсегда выбранные письма (${count})`);
    const clear = byId('trashClearSelected');
    const selected = byId('trashSelectedCount');
    selected.hidden = clear.hidden = button.hidden;
    clear.disabled = button.disabled;
    selected.textContent = count ? `Выбрано ${count}` : '';
    button.textContent = 'Восстановить';
    button.setAttribute('aria-label', `Восстановить выбранные письма (${count})`);
    for (const single of document.querySelectorAll('#trashRestoreMessage, #trashPurgeMessage')) {
      single.disabled = Boolean(state?.saving);
    }
  }

  function renderTrashList() {
    renderFolderTitle();
    const state = trashFolder;
    const total = byId('threadTotal');
    total.hidden = !state?.total;
    setListTotal(state?.total || 0);
    total.title = 'Писем в корзине архива';
    const rows = state?.rows.map(mail => {
      const subject = text(mail.subject || 'Без темы');
      return `<div class="trash-row">
        <label class="trash-check"><input type="checkbox" data-trash-select="${mail.id}" aria-label="Выбрать письмо: ${subject}"${state.checked.has(mail.id) ? ' checked' : ''}${state.saving ? ' disabled' : ''}></label>
        <button type="button" class="thread" data-trash-message="${mail.id}" aria-pressed="${mail.id === state.selected}">
          <span class="row-top"><span class="person">${text(mail.sender)}</span><time>${text(shortTime(mail.received_at))}</time>${attachmentIndicator(mail.has_attachments)}</span>
          <span class="thread-title-line"><span class="subject">${subject}</span></span>
          ${mail.preview ? `<span class="snippet">${text(mail.preview)}</span>` : ''}
        </button></div>`;
    }).join('') || '';
    let tail = '';
    if (state?.listError) {
      tail = '<div class="list-more"><span role="status">Не удалось загрузить корзину.</span> <button type="button" class="button" id="trashRetryList">Повторить</button></div>';
    } else if (state?.offset < state?.total && listStatus === 'more') {
      tail = '<div class="list-more" role="status">Загружаем…</div>';
    } else if (!rows) {
      tail = `<p class="empty" role="status">${!state || listStatus === 'loading' ? 'Загружаем письма…' : 'Корзина архива пуста.'}</p>`;
    }
    const contents = rows + tail;
    if (!state || state.listMarkup !== contents) {
      const list = byId('rows');
      const focused = list.contains(document.activeElement) ? document.activeElement.dataset : null;
      list.innerHTML = contents;
      if (state) state.listMarkup = contents;
      if (focused?.trashMessage) list.querySelector(`[data-trash-message="${focused.trashMessage}"]`)?.focus({preventScroll: true});
      if (focused?.trashSelect) list.querySelector(`[data-trash-select="${focused.trashSelect}"]`)?.focus({preventScroll: true});
    }
    syncTrashSelection();
    queueNextPage();
  }

  async function loadTrashFolder(append, quiet = false) {
    if (!trashFolder) {
      trashFolder = {rows: [], checked: new Set(), total: 0, offset: 0};
      stopRepresentative();
      threads.forEach(thread => thread.detailRequest?.controller.abort());
      threads = [];
      serverPage = selected = explicitRead = undefined;
      hasMore = false;
      byId('folderWindow').hidden = true;
      cancelFolderCounts();
      renderReader();
    }
    const state = trashFolder;
    if (quiet && (state.saving || listStatus === 'more')) return;
    listRequest?.abort();
    const request = listRequest = new AbortController();
    const active = () => inArchiveTrash() && state === trashFolder && listRequest === request;
    let offset = append ? state.offset : 0;
    const items = new Map((append ? state.rows : []).map(mail => [mail.id, mail]));
    const target = append ? 0 : state.offset;
    state.listError = false;
    listStatus = append ? 'more' : 'loading';
    if (!quiet) renderTrashList();
    try {
      let total;
      do {
        const page = await loadJSON(`/api/workspace/archive/trash?offset=${offset}`, {cache: 'no-store', signal: request.signal});
        if (!active()) return;
        total = page.total;
        for (const mail of page.emails) if (positiveMailId(mail.id)) items.set(mail.id, mail);
        offset += page.emails.length;
        if (!page.emails.length) { total = Math.min(total, offset); break; }
      } while (offset < target && offset < total);
      // Restoring and trashing the same ID again creates a new deletion.
      // Do not silently transfer an existing checkmark to that new copy.
      const changed = new Set(state.rows.filter(row => row.trashed_at !== items.get(row.id)?.trashed_at)
        .map(row => row.id));
      state.rows = [...items.values()];
      state.total = total;
      state.offset = offset;
      state.checked = new Set([...state.checked].filter(id => !changed.has(id) && items.has(id)));
      listStatus = '';
      if (state.selected && (changed.has(state.selected) || !items.has(state.selected))) {
        state.detailRequest?.abort();
        state.selected = state.message = state.detailError = undefined;
        renderTrashReader();
        if (narrowWorkspace.matches && document.body.dataset.pane === 'reader') showPane('list');
      }
      renderTrashList();
    } catch (error) {
      if (!active() || error.name === 'AbortError') return;
      if (error.status === 401 || error.status === 403) {
        state.rows = [];
        state.offset = state.total = 0;
        state.checked.clear();
        state.detailRequest?.abort();
        state.selected = state.message = undefined;
        renderTrashReader();
      }
      state.listError = true;
      state.retryAppend = append;
      listStatus = 'error';
      renderTrashList();
    }
  }

  function renderTrashReader() {
    const reader = byId('reader'), state = trashFolder;
    const mail = state?.rows.find(row => row.id === state.selected);
    reader.setAttribute('aria-label', 'Письмо из корзины архива');
    if (!mail) {
      reader.innerHTML = '<div class="empty">Выберите письмо в корзине для просмотра.</div>';
      return;
    }
    const m = state.message;
    const title = mail.subject || 'Без темы';
    let body;
    if (state.detailError) {
      body = '<p class="thread-meta" role="status">Не удалось открыть письмо.</p><div><button type="button" class="button" id="trashRetryMessage">Повторить</button></div>';
    } else if (!m) {
      body = renderMailBodyPlaceholder();
    } else {
      body = `<div class="trash-letter"><details class="message" open>
        <summary>${renderMessageSummary(m, {}, title)}</summary>
        <dl class="message-headers">${renderMessageHeaders(m)}${m.folder ? `<dt>Из папки:</dt><dd>${text(m.folder)}</dd>` : ''}
        ${m.trashedAt ? `<dt>В корзине с:</dt><dd>${text(shortTime(m.trashedAt))}</dd>` : ''}</dl>
        <div class="letter">${renderLetter(m)}</div>
        <div class="message-actions">
          <button type="button" class="button" id="trashRestoreMessage" ${state.saving ? 'disabled' : ''}>${icon('folder')} Восстановить</button>
          <button type="button" class="button trash-purge" id="trashPurgeMessage" aria-haspopup="dialog" ${state.saving ? 'disabled' : ''}>${icon('trash')} Удалить навсегда</button>
        </div>
      </details></div>`;
    }
    reader.innerHTML = `<div class="reader-inner"><div class="reader-title-line"><h1>${text(title)}</h1></div>${body}</div>`;
    if (m) hydrateMailContent(reader.querySelector('details.message'), m);
  }

  async function openTrashMessage(id) {
    const state = trashFolder;
    if (!inArchiveTrash() || !state?.rows.some(mail => mail.id === id)) return;
    state.detailRequest?.abort();
    const request = state.detailRequest = new AbortController();
    const active = () => inArchiveTrash() && state === trashFolder && !request.signal.aborted;
    state.selected = id;
    state.message = state.detailError = undefined;
    for (const row of byId('rows').querySelectorAll('[data-trash-message]')) {
      row.setAttribute('aria-pressed', Number(row.dataset.trashMessage) === id);
    }
    if (narrowWorkspace.matches) showPane('reader');
    byId('reader').scrollTop = 0;
    renderTrashReader();
    try {
      const data = await loadJSON(`/api/workspace/archive/trash/${id}`, {cache: 'no-store', signal: request.signal});
      if (!active()) return;
      const item = data.message;
      if (item.archive_id !== id) throw Error('Trash message identity mismatch');
      const sender = item.sender || '';
      state.message = {
        ...mailBodyFields(item), formatted: item.formatted && {html: item.formatted.html},
        blockedTrashImages: Boolean(mailImageTemplate(item.formatted)),
        trashed: true, trashedAt: data.trashed_at, archiveId: id, attachmentEmailId: id,
        originalAvailable: item.original_available, sender, subject: item.subject, hasAttachments: item.has_attachments === true,
        initials: sender.trim().split(/\s+/).slice(0, 2).map(word => word[0]).join('').toUpperCase(),
        folder: data.folders.map(path => catalogByPath.get(path)?.label || path).join(', '),
        date: shortTime(item.sent_at || item.received_at), to: item.to, cc: item.cc,
      };
    } catch (error) {
      if (!active()) return;
      state.detailError = true;
      if (error.status === 404) void loadTrashFolder(false, true);
    }
    renderTrashReader();
  }

  function removeTrashRows(state, ids) {
    const removed = new Set(ids);
    const countBefore = state.rows.length;
    state.rows = state.rows.filter(mail => !removed.has(mail.id));
    state.total = Math.max(0, state.total - (countBefore - state.rows.length));
    ids.forEach(id => state.checked.delete(id));
    if (removed.has(state.selected)) {
      state.detailRequest?.abort();
      state.selected = state.message = state.detailError = undefined;
      renderTrashReader();
      if (narrowWorkspace.matches && document.body.dataset.pane === 'reader') showPane('list');
    }
  }

  async function restoreTrashMessages(ids) {
    const state = trashFolder;
    if (!inArchiveTrash() || !state || state.saving || !ids.length) return;
    state.saving = true;
    renderTrashList();
    const account = readerAccountContext;
    try {
      const result = await loadJSON('/api/emails/archive-restore', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({email_ids: ids}),
      });
      if (readerAccountContext !== account) return;
      showToast(result.updated ? `Восстановлено: ${plural(result.updated)}.` : 'Письма уже восстановлены.', 'success');
      if (trashFolder === state) {
        removeTrashRows(state, ids);
        await loadTrashFolder(false);
      } else {
        await loadThreads(false, true);
      }
      await loadFolderCatalog();
    } catch {
      if (state === trashFolder) showToast('Не удалось подтвердить восстановление. Повторите попытку.', 'warning');
    } finally {
      if (state === trashFolder) {
        state.saving = false;
        renderTrashList();
      }
    }
  }

  const purgeApply = byId('trashPurgeApply');
  const purgeClose = byId('trashPurgeClose');
  const purgeStatus = byId('trashPurgeStatus');
  function confirmTrashPurge(single) {
    const state = trashFolder;
    if (!inArchiveTrash() || !state || state.saving || trashPurgeDialog.open || !trashAvailable()) return;
    // Keep the exact deletion timestamps shown to the user, including fractions.
    const items = single
      ? [{id: state.message?.archiveId, trashed_at: state.message?.trashedAt}]
      : state.rows.filter(row => state.checked.has(row.id)).map(({id, trashed_at}) => ({id, trashed_at}));
    if (!items.length || items.length !== (single ? 1 : state.checked.size) ||
        items.some(item => !positiveMailId(item.id) || !item.trashed_at)) {
      showToast('Обновите корзину и снова выберите письма.', 'warning');
      return;
    }
    state.purge = items;
    byId('trashPurgeTitle').textContent = `Удалить навсегда ${plural(items.length)}?`;
    const target = single ? state.message : state.rows.find(row => row.id === items[0].id);
    byId('trashPurgeSubject').textContent = items.length === 1 ? target.subject || 'Без темы' : '';
    purgeStatus.textContent = '';
    purgeClose.textContent = 'Отмена';
    purgeApply.hidden = purgeApply.disabled = purgeClose.disabled = false;
    trashPurgeDialog.showModal();
  }
  purgeClose.addEventListener('click', () => trashPurgeDialog.close());
  trashPurgeDialog.addEventListener('cancel', event => { if (trashFolder?.saving) event.preventDefault(); });
  trashPurgeDialog.addEventListener('close', () => {
    if (trashPurgeDialog.open) return;
    byId('trashPurgeSubject').textContent = '';
    if (trashFolder) trashFolder.purge = undefined;
  });
  purgeApply.addEventListener('click', async () => {
    const state = trashFolder;
    const items = state?.purge;
    if (!inArchiveTrash() || !trashPurgeDialog.open || !items || state.saving || purgeApply.disabled) return;
    if (!trashAvailable()) return;
    const owner = trashOwner;
    state.saving = owner.busy = true;
    trashPurgeDialog.close();
    renderTrashList();
    try {
      const result = await loadJSON('/api/workspace/archive/trash/purge', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({items}),
      });
      if (owner !== trashOwner || readerPageSuspended || needsAccountCatalog) return;
      if (result?.deleted !== items.length) throw Error('Unconfirmed deletion');
      evictReaderHistory();
      evictReaderText();
      if (state === trashFolder) removeTrashRows(state, items.map(item => item.id));
      if (result.cleanup_pending) {
        showToast('Письма удалены из архива. Очистка файлов продолжится при синхронизации.', 'warning');
      } else {
        showToast(`Удалено навсегда: ${plural(items.length)}.`, 'success');
      }
    } catch (error) {
      if (owner !== trashOwner || readerPageSuspended || needsAccountCatalog) return;
      if ([401, 403].includes(error.status)) {
        invalidateCatalogAccount('Нет доступа к письмам.');
        return;
      }
      showToast(error.status === 409
        ? 'Состав корзины изменился. Проверьте выбор перед повторным удалением.'
        : 'Не удалось подтвердить удаление. Проверьте содержимое корзины.', 'warning');
    } finally {
      owner.busy = false;
      if (owner === trashOwner && state === trashFolder) {
        state.saving = false;
        state.purge = undefined;
        void loadTrashFolder(false);
      }
    }
  });
  byId('trashPurgeSelected').addEventListener('click', () => confirmTrashPurge(false));
  byId('trashClearSelected').addEventListener('click', () => {
    if (!inArchiveTrash() || !trashFolder || trashFolder.saving) return;
    const boxes = byId('rows').querySelectorAll('[data-trash-select]:checked');
    trashFolder.checked.clear();
    for (const box of boxes) box.checked = false;
    syncTrashSelection();
    boxes[0]?.focus({preventScroll: true});
  });
  byId('trashRestoreSelected').addEventListener('click', () => {
    if (trashFolder) void restoreTrashMessages([...trashFolder.checked]);
  });
  byId('rows').addEventListener('change', event => {
    const box = event.target.closest('[data-trash-select]');
    if (!box || !trashFolder) return;
    const id = Number(box.dataset.trashSelect);
    if (box.checked && trashFolder.checked.size >= 500) {
      box.checked = false;
      showToast('За один раз можно выбрать до 500 писем.', 'warning');
    } else if (box.checked) trashFolder.checked.add(id);
    else trashFolder.checked.delete(id);
    trashFolder.listMarkup = undefined;
    syncTrashSelection();
  });
  byId('reader').addEventListener('click', event => {
    if (!inArchiveTrash() || !trashFolder?.selected) return;
    if (event.target.closest('#trashRestoreMessage')) void restoreTrashMessages([trashFolder.selected]);
    if (event.target.closest('#trashPurgeMessage')) confirmTrashPurge(true);
    if (event.target.closest('#trashRetryMessage')) void openTrashMessage(trashFolder.selected);
  });

  const messageTrashDialog = byId('messageTrashDialog');
  const messageTrashSelection = byId('messageTrashSelection');
  const messageTrashScopes = byId('messageTrashScopes');
  const messageTrashStatus = byId('messageTrashStatus');
  const messageTrashApply = byId('messageTrashApply');
  const messageTrashClose = byId('messageTrashClose');
  let messageTrash;

  function messageTrashSource(message) {
    if (message?.readBinding) return {read_binding: message.readBinding};
    if (!positiveMailId(message?.attachmentEmailId)) return null;
    const source = {archive_id: message.attachmentEmailId};
    if (message.reportedFolder) source.folder = message.reportedFolder;
    return source;
  }

  function trashPost(action, payload, signal) {
    return loadJSON('/api/workspace/message-trash/' + action, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, cache: 'no-store',
      body: JSON.stringify(payload), signal,
    });
  }

  // The reader can remain open while browsing a different folder or source.
  // Use only the selected letter's own source, never the header switch or both.
  async function chooseTrash(message, thread, messages, entry) {
    const source = messageTrashSource(message);
    const scope = thread?.archived === true && source?.archive_id ? 'archive'
      : thread?.archived === false && source?.read_binding ? 'imap' : null;
    if (!scope || window.MailDeletePreferences?.confirm(entry) !== false) {
      return openMessageTrash(message, messages);
    }
    if (messageTrashDialog.open || !trashAvailable()) return;
    const owner = trashOwner, same = trashOrigin();
    owner.busy = true;
    let preview;
    try {
      preview = await trashPost('preview', {messages:[source]});
    } catch {
      if (owner === trashOwner) showToast('Не удалось проверить расположение письма. Удаление отменено.', 'warning');
      return;
    } finally {
      owner.busy = false;
    }
    if (owner !== trashOwner || readerPageSuspended || needsAccountCatalog) return;
    const item = preview.items?.length === 1 && preview.items[0];
    if (!item?.token || item[scope] !== true || (scope === 'imap' && preview.imap_available === false)) {
      if (same() && !document.querySelector('dialog:modal')) return openMessageTrash(message, messages);
      return showToast('Не удалось подтвердить выбранную копию. Удаление отменено.', 'warning');
    }
    const label = [message.subject || 'Без темы', message.sender, message.date].filter(Boolean).join(' · ');
    startTrash(scope, [{items:[{token:item.token, archive:scope === 'archive', imap:scope === 'imap'}]}],
      new Map([[item.token,label]]), same);
  }

  function rowTrashAction(row) {
    const context = selectionContext(), key = row.primaryKey;
    if (!context || !selection?.members || !row.memberKeys?.length || !row.source ||
        row.source.path !== serverFolder.path || row.archived !== (currentReadSource() === 'archive')) return;
    const owner = trashOwner;
    return async item => {
      if (owner !== trashOwner || context !== selectionContext() || !trashAvailable()) return;
      if (key !== item.primaryKey) return showToast('Ветка изменилась. Выберите письмо снова.', 'warning');
      // Fetch headers only, without selecting a tab or marking any letter read.
      owner.busy = true;
      let members;
      try {
        members = await selection.members(item);
      } catch {
        if (owner === trashOwner) showToast('Не удалось проверить состав ветки. Обновите папку.', 'warning');
        return;
      } finally {
        owner.busy = false;
      }
      if (owner !== trashOwner || context !== selectionContext() || needsAccountCatalog || readerPageSuspended ||
          document.querySelector('dialog:modal')) return;
      const currentRow = threads.find(t => t.id === item.id);
      if (!currentRow || currentRow.primaryKey !== key) return showToast('Ветка изменилась. Выберите письмо снова.', 'warning');
      const messages = members.map(m => ({subject:m.subject, sender:m.sender, date:m.date,
        readBinding:m.target.read_binding, attachmentEmailId:m.target.archive_id, reportedFolder:m.target.folder}));
      // A missing or ambiguous representative must never silently select a sibling.
      const index = members.findIndex(m => m.here && m.key === key);
      void chooseTrash(messages[index], item, messages, 'list');
    };
  }

  function openMessageTrash(message, messages) {
    if (messageTrashDialog.open || !trashAvailable()) return;
    if (messageTrash) finishMessageTrash();
    const choices = new Map();
    for (const mail of [message, ...messages]) {
      const source = messageTrashSource(mail);
      if (!source) continue;
      const key = JSON.stringify(source);
      if (!choices.has(key)) choices.set(key, {source, mail});
    }
    const session = {choices: [...choices.values()]};
    messageTrash = session;
    const items = byId('messageTrashItems');
    items.replaceChildren();
    for (const [index, choice] of session.choices.entries()) {
      const label = document.createElement('label');
      label.className = 'check';
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.name = 'trash-message';
      box.value = String(index);
      box.checked = Boolean(message) && index === 0;
      const caption = document.createElement('span');
      caption.textContent = choice.mail.subject || 'Без темы';
      const detail = document.createElement('small');
      detail.textContent = [choice.mail.sender, choice.mail.date].filter(Boolean).join(' · ');
      caption.append(detail);
      label.append(box, caption);
      items.append(label);
    }
    messageTrashSelection.disabled = messageTrashScopes.disabled = messageTrashClose.disabled = false;
    messageTrashClose.textContent = 'Отмена';
    messageTrashDialog.showModal();
    void previewMessageTrash();
  }

  async function previewMessageTrash() {
    const session = messageTrash;
    session.request?.abort();
    const request = session.request = new AbortController();
    const chosen = [...messageTrashSelection.querySelectorAll('input:checked')].map(box => session.choices[box.value]);
    const messages = chosen.map(choice => choice.source);
    session.preview = null;
    session.retryPreview = false;
    messageTrashApply.disabled = true;
    messageTrashApply.textContent = 'Удалить';
    messageTrashScopes.hidden = true;
    for (const radio of messageTrashScopes.querySelectorAll('input')) radio.checked = false;
    if (!messages.length || messages.length > 100) {
      messageTrashStatus.textContent = messages.length ? 'За один раз можно выбрать до 100 писем.' : 'Выберите хотя бы одно письмо.';
      return;
    }
    messageTrashStatus.textContent = 'Проверяем расположение писем…';
    try {
      const preview = await trashPost('preview', {messages}, request.signal);
      if (messageTrash !== session || request.signal.aborted) return;
      session.preview = preview.items;
      session.labels = new Map(preview.items.map((item, index) => {
        const mail = chosen[index].mail;
        return [item.token, [mail.subject || 'Без темы', mail.sender, mail.date].filter(Boolean).join(' · ')];
      }));
      const {archive_count: archive, imap_count: imap} = preview;
      for (const radio of messageTrashScopes.querySelectorAll('input')) {
        const available = radio.value === 'both' ? imap && archive : radio.value === 'imap' ? imap : archive;
        radio.disabled = !available;
        radio.parentElement.hidden = !available;
      }
      messageTrashScopes.hidden = !archive && !imap;
      const serverCount = preview.imap_available === false ? 'IMAP проверить не удалось.' : `На сервере доступно: ${imap}.`;
      messageTrashStatus.textContent = `Выбрано писем: ${messages.length}. ${serverCount} В архиве доступно: ${archive}.`;
    } catch (error) {
      if (messageTrash !== session || request.signal.aborted) return;
      if (error.status === 409 || error.status === 403 || error.status === 401) {
        messageTrashStatus.textContent = error.status === 409
          ? 'Расположение письма изменилось. Обновите переписку и выберите письма снова.'
          : 'Для удаления войдите в почтовую панель.';
        return;
      }
      messageTrashStatus.textContent = 'Не удалось проверить расположение писем.';
      session.retryPreview = true;
      messageTrashApply.textContent = 'Проверить ещё раз';
      messageTrashApply.disabled = false;
    }
  }

  messageTrashSelection.addEventListener('change', previewMessageTrash);
  messageTrashScopes.addEventListener('change', () => {
    messageTrashApply.disabled = !messageTrashScopes.querySelector('input:checked:not(:disabled)');
  });
  messageTrashClose.addEventListener('click', () => messageTrashDialog.close());
  function finishMessageTrash() {
    messageTrash?.request?.abort();
    messageTrash = undefined;
    byId('messageTrashItems').replaceChildren();
  }
  messageTrashDialog.addEventListener('close', () => {
    if (!messageTrashDialog.open) finishMessageTrash();
  });

  function trashAvailable() {
    if (!trashOwner.busy) return true;
    showToast('Предыдущее удаление ещё выполняется.', 'info');
    return false;
  }

  // Never reuse a new folder's selection or navigate back to the original message.
  function trashOrigin() {
    const thread = current(), search = mailSearch;
    const context = () => JSON.stringify([folder, serverFolder?.path, agentFolder?.id, preferImap, filter]);
    const original = context();
    return () => thread === current() && search === mailSearch && context() === original;
  }

  async function refreshAfterTrash(owner, sameView) {
    conversationTabs?.forgetReaders();
    evictReaderHistory();
    evictReaderText();
    flagDesk?.refresh();
    refreshImportant(true);
    if (!sameView()) return;
    await loadFolderCatalog();
    if (owner !== trashOwner || readerPageSuspended || needsAccountCatalog || !sameView()) return;
    await loadThreads(false, !mailSearch && folder !== 'linked', {moveRefresh:true, notifyOrder:false});
  }

  function showTrashReport(job) {
    const {completed, problems, pending} = job;
    const report = `В корзине сервера: ${completed.imap}. В корзине архива: ${completed.archive}.`;
    if (!problems.size) return showToast(report, 'success');
    showToast(report + ' Проверьте незавершённые операции.', 'warning', card => {
      card.dataset.trashResult = '';
      card.classList.add('move-notice');
      const details = document.createElement('details');
      details.className = 'move-result-details';
      const summary = document.createElement('summary');
      summary.textContent = 'Результаты по письмам';
      const list = document.createElement('ul');
      for (const text of problems.values()) {
        const row = document.createElement('li');
        row.textContent = text;
        list.append(row);
      }
      details.append(summary, list);
      card.append(details);
      if (pending.length) {
        const retry = document.createElement('button');
        retry.className = 'button';
        retry.type = 'button';
        retry.dataset.trashRetry = '';
        retry.textContent = 'Повторить для ошибок';
        retry.addEventListener('click', () => {
          if (job.owner !== trashOwner || !trashAvailable() || !card.isConnected) return;
          closeNotification(card, true);
          void runTrash(job);
        });
        card.querySelector('.notification-content').append(retry);
      }
    });
  }

  // Both entry points retain immutable targets. A retry may only include the
  // failed sides of the original signed tokens, never an uncertain operation.
  async function runTrash(job) {
    const {owner, scope, labels, completed, problems} = job;
    const valid = () => owner === trashOwner && !readerPageSuspended && !needsAccountCatalog;
    owner.busy = true;
    // IMAP establishes a connection per message within one server deadline.
    const size = scope === 'archive' ? 100 : 5;
    const batches = [];
    for (const batch of job.pending) {
      const field = batch.items ? 'items' : 'choices';
      const entries = batch[field];
      for (let i=0; i<entries.length; i+=size) batches.push({[field]:entries.slice(i,i+size)});
    }
    job.pending = [];
    let applied = false;
    try {
      for (const batch of batches) {
        if (!valid()) return;
        let items = batch.items;
        if (!items) {
          let preview;
          try {
            preview = await trashPost('preview', {messages: batch.choices.map(m => m.target)});
          } catch (error) {
            if (!valid()) return;
            if (error.status !== 409) throw error;
            // A stale locator invalidates the whole preview. Split only before apply.
            if (batch.choices.length === 1) {
              const choice = batch.choices[0];
              problems.set(choice, choice.label + ' — расположение изменилось, проверьте папку');
            } else {
              const mid = Math.floor(batch.choices.length / 2);
              batches.push({choices:batch.choices.slice(0,mid)}, {choices:batch.choices.slice(mid)});
            }
            continue;
          }
          if (!valid()) return;
          if (preview.items.length !== batch.choices.length) throw Error('Incomplete preview');
          items = [];
          for (const [index, choice] of batch.choices.entries()) {
            const {token, archive, imap} = preview.items[index];
            if (!token || (scope !== 'imap' && !archive) ||
                (scope !== 'archive' && (!imap || preview.imap_available === false))) {
              problems.set(choice, choice.label + ' — нет подтверждения выбранных копий');
              continue;
            }
            labels.set(token, choice.label);
            items.push({token, archive: scope !== 'imap', imap: scope !== 'archive'});
          }
        }
        if (!items.length) continue;
        applied = true;
        const {results} = await trashPost('apply', {scope, items});
        if (!valid()) return;
        const statuses = new Map(results.map(result => [result.token, result]));
        const retry = [];
        for (const item of items) {
          const result = statuses.get(item.token);
          const next = {token: item.token, archive: false, imap: false};
          for (const source of ['imap', 'archive']) {
            if (!item[source]) continue;
            const key = item.token + '/' + source;
            problems.delete(key);
            if (result?.[source] === 'done') completed[source]++;
            else {
              const failed = result?.[source] === 'failed';
              if (failed) next[source] = true;
              const location = source === 'imap' ? 'IMAP' : 'архив';
              problems.set(key, `${labels.get(item.token)} — ${location}, ${failed ? 'можно повторить' : 'проверьте папку'}`);
            }
          }
          if (next.archive || next.imap) retry.push(next);
        }
        if (retry.length) job.pending.push({items: retry});
      }
    } catch (error) {
      if (!valid()) return;
      const explanation = [401, 403].includes(error.status)
        ? 'Доступ изменился. Проверьте папки после входа в почтовую панель.'
        : 'Не удалось подтвердить все операции. Обновите папку и проверьте расположение писем.';
      problems.set('interrupted', explanation);
    } finally {
      owner.busy = false;
    }
    if (!valid()) return;
    showTrashReport(job);
    if (applied) void refreshAfterTrash(owner, job.sameView);
  }

  function startTrash(scope, pending, labels = new Map(), sameView = trashOrigin()) {
    if (!trashAvailable() || !['archive','imap','both'].includes(scope)) return false;
    void runTrash({owner: trashOwner, sameView, scope, pending, labels,
      completed: {imap: 0, archive: 0}, problems: new Map()});
    return true;
  }

  function deleteMessages(items, scope) {
    if (!items.every(item => item.context && item.context === selectionContext())) return false;
    const pending = [];
    for (let i = 0; i < items.length; i += 100) {
      pending.push({choices: items.slice(i, i + 100).map(item => ({target: item.target,
        label: [item.subject || 'Без темы', item.sender, item.date].filter(Boolean).join(' · ')}))});
    }
    return startTrash(scope, pending);
  }

  byId('messageTrashForm').addEventListener('submit', event => {
    event.preventDefault();
    const session = messageTrash;
    if (!session || messageTrashApply.disabled || !messageTrashDialog.open) return;
    if (session.retryPreview) return previewMessageTrash();
    const scope = messageTrashScopes.querySelector('input:checked:not(:disabled)')?.value;
    if (!scope || !session.preview) return;
    const items = session.preview.map(item => ({
      token: item.token, archive: item.archive && scope !== 'imap', imap: item.imap && scope !== 'archive',
    })).filter(item => item.archive || item.imap);
    if (!items.length || !trashAvailable()) return;
    messageTrashDialog.close();
    finishMessageTrash();
    startTrash(scope, [{items}], session.labels);
  });

  const archiveMoveDialog = byId('archiveMoveDialog');
  const archiveMoveTarget = byId('archiveMoveTarget');
  const archiveMoveSent = byId('archiveMoveSent');
  const archiveMoveApply = byId('archiveMoveApply');
  let archiveMoveSession;

  function archiveDestination(item, detached) {
    return !item?.folder_conflict && ((moveEnabled && validMoveTarget(item)) || Boolean(detached && item?.selectable && item.archive_move_target));
  }

  function canMoveArchiveMessage(message) {
    const source = catalogByPath.get(message?.reportedFolder);
    return Number.isSafeInteger(message?.attachmentEmailId) && message.attachmentEmailId > 0 &&
      moveCatalogAvailable && source?.selectable && !source.folder_conflict &&
      (message.detachedFolder || source.archive_only || messageMoveState(source)) &&
      catalogItems.some(item => item.path !== source.path && archiveDestination(item, message.detachedFolder));
  }

  function updateArchiveMove() {
    const session = archiveMoveSession;
    byId('archiveMoveClose').disabled = Boolean(session?.saving);
    archiveMoveTarget.disabled = archiveMoveSent.disabled = Boolean(session?.saving || session?.uncertain);
    archiveMoveApply.disabled = !session || session.saving || session.uncertain ||
      !archiveDestination(catalogByPath.get(archiveMoveTarget.value), session.detached) || (session.sent && !archiveMoveSent.checked);
  }

  function openArchiveMove(message) {
    if (!canMoveArchiveMessage(message)) return;
    const source = catalogByPath.get(message.reportedFolder);
    archiveMoveSession = {id: message.attachmentEmailId, source: source.path, detached:message.detachedFolder, sent: source.kind === 'sent' && !message.detachedFolder};
    byId('archiveMoveMail').textContent = [message.subject || 'Без темы', message.sender, source.path].join(' · ');
    archiveMoveTarget.replaceChildren(new Option('Выберите папку', ''));
    for (const item of catalogItems) {
      if (item.path !== source.path && archiveDestination(item, message.detachedFolder)) archiveMoveTarget.add(new Option(item.path, item.path));
    }
    archiveMoveSent.checked = false;
    byId('archiveMoveSentLabel').hidden = !archiveMoveSession.sent;
    byId('archiveMoveStatus').textContent = !message.detachedFolder && catalogItems.some(item => item.archive_only && item.archive_move_target)
      ? 'У письма есть копия на IMAP. Выбери серверную папку.' : '';
    updateArchiveMove();
    archiveMoveDialog.showModal();
  }

  archiveMoveTarget.addEventListener('change', updateArchiveMove);
  archiveMoveSent.addEventListener('change', updateArchiveMove);
  byId('archiveMoveClose').addEventListener('click', () => archiveMoveDialog.close());
  archiveMoveDialog.addEventListener('cancel', event => { if (archiveMoveSession?.saving) event.preventDefault(); });
  archiveMoveDialog.addEventListener('close', () => { archiveMoveSession = undefined; });
  byId('archiveMoveForm').addEventListener('submit', async event => {
    event.preventDefault();
    updateArchiveMove();
    const session = archiveMoveSession;
    if (archiveMoveApply.disabled || !session) return;
    const destination = archiveMoveTarget.value;
    session.saving = true;
    updateArchiveMove();
    byId('archiveMoveStatus').textContent = 'Перемещение…';
    try {
      const result = await loadJSON(`/api/workspace/archive/${session.id}/move`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({source_folder: session.source, destination_folder: destination, include_sent: session.sent && archiveMoveSent.checked}),
      }, {readConflict: true});
      if (archiveMoveSession !== session) return;
      archiveMoveDialog.close();
      conversationTabs?.forgetReaders();
      releaseHeldReader();
      showToast(result.scope === 'archive' ? 'Письмо перемещено в архиве' : 'Письмо перемещено в архиве и на IMAP', 'success');
    } catch (error) {
      if (archiveMoveSession === session) {
        session.saving = false;
        session.uncertain = !error.status || error.code === 'outcome_unknown' || error.code === 'reconciliation_required';
        const status = byId('archiveMoveStatus');
        if (session.uncertain) status.textContent = 'Результат не подтверждён. Дождитесь синхронизации и проверьте обе папки.';
        else if (error.code === 'sync_required') status.textContent = 'Дождитесь завершения синхронизации и повторите перенос.';
        else if (error.code === 'ambiguous_source') status.textContent = 'На сервере несколько копий письма в этой папке. Выберите нужную копию через IMAP.';
        else if (error.code === 'live_copy_requires_imap_folder') status.textContent = 'У письма есть копия на IMAP. Выбери серверную папку.';
        else if (error.status === 409 || error.status === 404) status.textContent = 'Расположение письма или папки изменилось. Обновите список папок.';
        else status.textContent = 'Не удалось переместить письмо. Проверьте доступность папки.';
        updateArchiveMove();
      }
      return;
    }
    await loadFolderCatalog();
    await loadThreads(false, false);
  });

  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.repeat || event.isComposing ||
        event.key !== 'Delete' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey ||
        activePhoto || document.querySelector('dialog[open]')) return;
    const target = event.target;
    if (!(target instanceof HTMLElement) || target.isContentEditable ||
        target.closest('input,textarea,select,[role="textbox"]') || !window.getSelection()?.isCollapsed) return;
    const button = target.closest('#reader details.message[open]')?.querySelector('[data-action="archive-trash"]');
    if (!button || button.hidden || button.disabled || button.closest('[data-message-actions]').hidden) return;
    event.preventDefault();
    const message = messageForCard(button.closest('details.message[open]'));
    if (messageTrashSource(message)) openMessageTrash(message, renderedMail.messages);
  });
  document.querySelectorAll('[data-icon]').forEach(node => node.innerHTML = icon(node.dataset.icon));
  let listReturn;
  const listScope = () => JSON.stringify([folder, serverFolder?.path, agentFolder?.id, preferImap, filter, byId('search').value]);
  function showPane(name) {
    hideReadHint();
    const previous = document.body.dataset.pane;
    const rows = byId('rows');
    if (narrowWorkspace.matches && previous === 'list' && name === 'reader') {
      listReturn = {scope: listScope(), scroll: rows.scrollTop, thread: selected};
    }
    if (name !== 'reader' && narrowWorkspace.matches) explicitRead = undefined;
    document.body.dataset.pane = name;
    if (narrowWorkspace.matches && previous === 'reader' && name === 'list' && listReturn?.scope === listScope()) {
      rows.scrollTop = listReturn.scroll;
      const row = outgoingFolder() ? rows.querySelector('.outgoing-row[aria-pressed=true]') :
        inArchiveTrash() ? rows.querySelector('[data-trash-message][aria-pressed=true]') :
        [...rows.querySelectorAll('[data-thread]')].find(row => row.dataset.thread === listReturn.thread);
      row?.focus({preventScroll: true});
    }
    syncReaderVisibility();
    if (name === 'list') queueNextPage();
    document.querySelectorAll('[data-pane-target]').forEach(button =>
      button.setAttribute('aria-pressed', button.dataset.paneTarget === name));
  }
  showPane('list');
  byId('rows').addEventListener('scroll', queueNextPage, {passive: true});
  new ResizeObserver(queueNextPage).observe(byId('rows'));
  document.addEventListener('visibilitychange', queueNextPage);
  document.querySelectorAll('[data-pane-target]').forEach(button => button.addEventListener('click', () => {
    const pane = button.dataset.paneTarget;
    showPane(pane);
  }));
  if (outgoing) outgoing.bind({
    active:()=>outgoingFolder() ? folder : null, showPane,
    open:id=>{ showPane('list'); selectAgentFolder(id); },
    total:(count,more)=>{
      const total = byId('threadTotal');
      total.hidden = !count;
      total.title = more ? 'Загружено писем' : 'Писем в папке';
      setListTotal(more ? count + '+' : count, '');
    },
  });
  byId('folders').addEventListener('click', event => {
    const target = event.target.closest('[data-folder]');
    if (target) { showPane('list'); selectAgentFolder(target.dataset.folder,'browse'); }
  });
  byId('serverFolderList').addEventListener('click', event => {
    const list = event.currentTarget;
    const button = folderRow(list, event);
    if (!button) return;
    const index = Number(button.dataset.serverFolder);
    const next = catalogItems[index];
    if (!next) return;
    if (next.has_children && (!next.selectable || event.target.closest('.folder-toggle'))) {
      setFolderCollapsed(next.path, !collapsedFolders.has(next.path));
      renderServerFolders();
      focusToggle(list, `[data-server-folder="${index}"]`);
      return;
    }
    if (next.selectable) { showPane('list'); selectServerFolder(next,index,'browse'); }
  });
  function startMailDrag(event, row, anchor, scope) {
    const token = crypto.getRandomValues(new Uint32Array(4)).join('-');
    mailDrag = {anchor, row, token, scope, source: scope === 'message' ? catalogByPath.get(anchor.folder) : undefined};
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData(mailDragType, token);
  }
  byId('rows').addEventListener('dragstart', event => {
    clearMailDrag();
    const row = event.target.closest('[data-thread]');
    if (!row || !event.dataTransfer) return;
    const anchor = availableMoveAnchor(row);
    if (!anchor) { event.preventDefault(); return; }
    startMailDrag(event, row, anchor);
  });
  byId('reader').addEventListener('dragstart', event => {
    clearMailDrag();
    const summary = event.target;
    // Only an actual message summary is a move handle; links, selections and
    // other native drags in the body should keep their default behavior.
    if (!event.isTrusted || !event.dataTransfer || !summary.matches?.(messageSummarySelector)) return;
    const anchor = availableMessageMoveAnchor(summary);
    if (!anchor) { event.preventDefault(); return; }
    startMailDrag(event, summary, anchor, 'message');
  });
  // On phones the folder pane is off screen. A stationary hold opens the
  // same destination picker as Shift+M, without opening or reading the mail.
  const moveList = byId('rows');
  let hold, suppressHoldClickUntil = 0;
  function cancelMoveHold() {
    clearTimeout(hold?.timer);
    hold?.events.abort();
    hold = undefined;
  }
  moveList.addEventListener('touchstart', event => {
    cancelMoveHold();
    suppressHoldClickUntil = 0;
    if ((selection && selectionContext()) || !narrowWorkspace.matches || event.touches.length !== 1) return;
    const row = event.target.closest('[data-thread]');
    const anchor = availableMoveAnchor(row);
    if (!anchor) return;
    const {clientX: x, clientY: y} = event.touches[0];
    const key = moveSourceKey(anchor), threadId = row.dataset.thread;
    // Touch events keep their original target even if a refresh detaches it.
    // Observe the gesture there so the next tap in the dialog is independent.
    const events = new AbortController();
    const options = {signal:events.signal, passive:false};
    event.target.addEventListener('touchend', finishMoveHold, options);
    event.target.addEventListener('touchcancel', cancelMoveHold, options);
    event.target.addEventListener('touchmove', trackMoveHold, {signal:events.signal, passive:true});
    hold = {row, x, y, events, timer: setTimeout(() => {
      // Sync may have replaced the row. The gesture must never turn into
      // a tap on another message, even if the original disappeared.
      hold.opened = true;
      if (!narrowWorkspace.matches) return;
      const current = [...moveList.querySelectorAll('[data-thread]')].find(
        item => item.dataset.thread === threadId);
      const source = availableMoveAnchor(current);
      if (source && moveSourceKey(source) === key) openMoveDialog(source, current);
    }, 460)};
  }, {passive: true});
  function trackMoveHold(event) {
    if (!hold || hold.opened) return;
    const touch = event.touches[0];
    if (!touch || Math.hypot(touch.clientX - hold.x, touch.clientY - hold.y) > 9) cancelMoveHold();
  }
  function finishMoveHold(event) {
    if (hold?.opened) {
      suppressHoldClickUntil = performance.now() + 700;
      if (event.cancelable) event.preventDefault();
    }
    cancelMoveHold();
  }
  moveList.addEventListener('click', event => {
    if (performance.now() >= suppressHoldClickUntil ||
        !(event.pointerType === 'touch' || event.sourceCapabilities?.firesTouchEvents)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  moveList.addEventListener('contextmenu', event => {
    if (hold?.row.contains(event.target)) event.preventDefault();
  });
  byId('rows').addEventListener('keydown', event => {
    if (event.defaultPrevented || event.repeat || !event.shiftKey || event.ctrlKey || event.altKey || event.metaKey ||
        event.code !== 'KeyM') return;
    const row = event.target.closest('[data-thread]');
    const anchor = availableMoveAnchor(row);
    if (!anchor) return;
    event.preventDefault();
    openMoveDialog(anchor, row);
  });
  document.addEventListener('dragend', clearMailDrag, true);
  document.addEventListener('drop', clearMailDrag);
  byId('serverFolderList').addEventListener('dragover', event => {
    const destination = dragMoveDestination(event);
    highlightMoveTarget(destination?.button);
    if (destination) {
      event.preventDefault();
      event.dataTransfer.dropEffect = 'move';
    }
  });
  byId('serverFolderList').addEventListener('dragleave', event => {
    if (!moveDropTarget?.contains(event.relatedTarget)) highlightMoveTarget();
  });
  byId('serverFolderList').addEventListener('drop', event => {
    const destination = dragMoveDestination(event);
    const drag = mailDrag;
    if (!destination || event.dataTransfer.getData(mailDragType) !== drag.token) return;
    event.preventDefault();
    clearMailDrag();
    if (drag.scope === 'message') moveDroppedMessage(drag, destination);
    else openMoveDialog(drag.anchor, drag.row, destination.item);
  });
  moveDialog.addEventListener('cancel', event => {
    event.preventDefault();
    if (moveSession?.phase !== 'confirming') closeMoveDialog();
  });
  moveDialog.addEventListener('close', () => {
    if (!moveDialog.open && moveSession?.phase !== 'confirming') closeMoveDialog();
  });
  byId('cancelMove').addEventListener('click', () => {
    if (moveSession?.phase !== 'confirming') closeMoveDialog();
  });
  byId('moveDestination').addEventListener('change', event => {
    byId('chooseMoveDestination').disabled = !event.target.value;
  });
  byId('chooseMoveDestination').addEventListener('click', () => {
    const session = moveSession;
    if (session?.phase !== 'choose') return;
    const destination = catalogByPath.get(byId('moveDestination').value);
    if (!moveCatalogAvailable || !threadMoveTarget(session.anchor, destination)) {
      byId('moveMessage').textContent = 'Эта папка недоступна для переноса. Выбери другую или закрой окно.';
      return;
    }
    loadMovePreview(session, destination);
  });
  byId('includeSentMove').addEventListener('change', event => {
    const session = moveSession;
    if (session?.phase !== 'ready') return;
    if (!event.target.checked) {
      session.checks.forEach(({row, input}) => { if (row.state === 'sent_opt_in') input.checked = false; });
    }
    renderMoveDialog(session);
  });
  byId('moveRows').addEventListener('change', event => {
    const session = moveSession;
    if (session?.phase !== 'ready') return;
    if (session.single && event.target.checked) {
      session.checks.forEach(({input}) => { input.checked = input === event.target; });
    }
    renderMoveDialog(session);
  });
  byId('moveOne').addEventListener('click', () => {
    const session = moveSession;
    if (session?.phase !== 'ready') return;
    session.single = !session.single;
    if (session.single) {
      // IMAP previews put the anchor first. Archive previews mark it explicitly.
      // Never substitute a different message if that one is protected.
      const selected = session.checks.filter(({row,input}) => input.checked && canSelectMoveRow(row));
      const chosen = selected.length === 1 ? selected[0] :
        session.checks.find(({row}) => row.is_anchor) ?? (!session.anchor.email_id && session.checks[0]);
      session.checks.forEach(check => { check.input.checked = check === chosen && canSelectMoveRow(check.row); });
    }
    renderMoveDialog(session);
  });
  byId('moveWholeThread').addEventListener('click', event => {
    const session = moveSession;
    if (session?.phase !== 'ready') return;
    const action = moveBulkAction(session, checkedMoveRows(session).length);
    if (!action) return;
    session.single = false;
    session.checks.forEach(({row, input}) => {
      input.type = 'checkbox';
      input.checked = action === 'select' && canSelectMoveRow(row);
    });
    renderMoveDialog(session);
    if (event.currentTarget.hidden) session.checks.find(({input}) => !input.disabled)?.input.focus();
  });
  byId('confirmMove').addEventListener('click', confirmMoveSelection);
  byId('retryMoveReads').addEventListener('click', async () => {
    if (movePending || moveSession || !moveNotice?.failed?.length || byId('moveNotice').hidden || byId('moveNotice').inert) return;
    const {outcome, failed, details} = moveNotice;
    movePending = true;
    syncMoveRows();
    try {
      await refreshMoveReads(outcome, failed, details);
    } finally {
      movePending = false;
      renderMoveNotice();
      syncMoveRows();
    }
  });
  byId('agentFolderList').addEventListener('click', event => {
    const list = event.currentTarget;
    const button = folderRow(list, event);
    if (!button) return;
    const id = Number(button.dataset.agentFolder);
    if (event.target.closest('.folder-toggle')) {
      setAgentFolderCollapsed(id, !collapsedAgentFolders.has(id));
      renderAgentFolders();
      focusToggle(list, `[data-agent-folder="${id}"]`);
      return;
    }
    const original = agentFolders.find(f => f.id === id);
    if (original) { showPane('list'); selectFolderOfAgent(original,'browse'); }
  });
  function folderTarget(physical, virtual) {
    if (virtual) return {virtual, label:virtual.name, query:new URLSearchParams({agent_folder_id:virtual.id}).toString()};
    if (physical) return {physical, label:physical.path, query:new URLSearchParams({path:physical.path}).toString()};
  }
  function canConfigureFiling(item) {
    return item?.selectable && !item.archive_only && !item.folder_conflict;
  }
  const filingFilters = createMailFilingFilters({byId, text, icon, loadJSON});
  const smartFiling = createSmartFiling({byId, text, icon, plural, shortTime, loadJSON});
  const folderReadDialog = byId('folderReadDialog');
  let folderReadPlan;
  function currentReadFolder() {
    if (mailSearch || agentFolder) return null;
    return serverFolder || (folder === 'inbox' ? serverInbox() : null);
  }
  const postFolderRead = (step, data) => loadJSON('/api/workspace/folder-read/' + step,
    {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
  async function openFolderRead(item) {
    if (!item?.selectable) return;
    const source = item.archive_only || currentReadSource() !== 'server' ? 'archive' : 'imap';
    const plan = folderReadPlan = {path:item.path, source};
    const summary = byId('folderReadSummary'), apply = byId('folderReadApply');
    summary.textContent = 'Считаем непрочитанные письма…';
    apply.disabled = true;
    folderReadDialog.showModal();
    try {
      const {count, token} = await postFolderRead('preview', plan);
      if (plan !== folderReadPlan || !folderReadDialog.open) return;
      const scope = (source === 'archive' ? 'Архив' : 'Сервер (IMAP)') + ' · ' + item.path;
      summary.textContent = count ? scope + ' · ' + plural(count) + '. ' + (source === 'archive' ?
        'У связанных копий обновится и отметка на IMAP.' : 'Обновятся отметки в этой папке на IMAP и у связанных архивных копий.') :
        scope + ' · Непрочитанных писем нет.';
      plan.token = token;
      apply.disabled = !count;
    } catch { if (plan === folderReadPlan) summary.textContent = 'Не удалось получить список писем. Откройте подтверждение ещё раз.'; }
  }
  folderReadDialog.addEventListener('close', () => { folderReadPlan = undefined; });
  byId('folderReadCancel').addEventListener('click', () => folderReadDialog.close());
  byId('folderReadApply').addEventListener('click', async () => {
    const plan = folderReadPlan;
    if (!plan?.token || byId('folderReadApply').disabled) return;
    byId('folderReadApply').disabled = true;
    byId('folderReadSummary').textContent = 'Сохраняем отметки прочтения…';
    try {
      const {count, pending} = await postFolderRead('apply', plan);
      if (plan === folderReadPlan) {
        folderReadDialog.close();
        showToast('Прочитано: ' + count + (pending ? '. IMAP ещё не подтвердил: ' + pending : ''),
          pending ? 'warning' : 'success');
      }
    } catch {
      if (plan === folderReadPlan) byId('folderReadSummary').textContent = 'Обновите список и откройте подтверждение ещё раз: состав папки мог измениться.';
    } finally {
      if (!readerPageSuspended) {
        await loadFolderCatalog();
        if (serverFolder?.path === plan.path) await loadThreads(false, true);
      }
    }
  });
  byId('markFolderRead').addEventListener('click', event => {
    event.target.closest('details').open = false;
    void openFolderRead(currentReadFolder());
  });
  function smartFilingSource() {
    if (agentFolder || mailSearch) return;
    const item = serverFolder || (folder === 'inbox' && serverInbox());
    if (item?.move_target && canConfigureFiling(item)) return item;
  }
  const folderSettings = createMailFolderSettings({
    byId, text, icon, loadJSON, source:() => currentReadSource() === 'server' ? 'imap' : 'archive',
    buildAgentTree,
    async afterView(saved) {
      const wasOpen = agentFolder;
      const previousList = listRequest;
      await loadAgentFolders();
      if (previousList !== listRequest || mailSearch) return;
      if (!saved) {
        if (wasOpen && !agentFolder && !serverFolder) {
          const inbox = serverInbox();
          return inbox ? selectServerFolder(inbox) : selectAgentFolder('inbox');
        }
        return;
      }
      const target = agentFolders.find(item => item.id === saved.id);
      if (!target) { showToast('Папка сохранена. Обновите список папок.', 'warning'); return; }
      for (let up = target.parent_id; up != null; up = agentFolders.find(item => item.id === up)?.parent_id) {
        setAgentFolderCollapsed(up, false);
      }
      byId('agentFolders').open = true;
      showPane('list');
      selectFolderOfAgent(target);
    },
    async afterCreate(result, source) {
      await loadFolderCatalog();
      const item = catalogByPath.get(result.path);
      if (!item) { showToast('Папка создана. Обнови каталог, чтобы открыть её.', 'warning'); return; }
      for (let up = catalogByPath.get(item.parent); up; up = catalogByPath.get(up.parent)) setFolderCollapsed(up.path, false);
      byId('serverFolders').open = true;
      preferImap = source === 'imap';
      showPane('list');
      await selectServerFolder(item);
      showToast(result.created === false ? 'Папка уже существует' : 'Папка создана', 'success');
    },
    afterRules(target) {
      showToast('Настройки веток сохранены', 'success');
      if (target.query !== folderTarget(serverFolder,agentFolder)?.query) return;
      threads.forEach(t => t.detailRequest?.controller.abort());
      stopRepresentative(); evictReaderHistory(); cancelMailBodyRequests();
      threads = []; selected = explicitRead = mailViewing = serverPage = undefined;
      void loadThreads();
    },
  });
  let treeTarget, treeTrigger;
  const treeMenu = byId('treeFolderMenu');
  const menuItems = () => [...treeMenu.querySelectorAll('button:not([hidden]):enabled')];
  function placeTreeMenu() {
    if (!treeMenu.matches(':popover-open')) return;
    if (!treeTrigger?.isConnected || !treeTrigger.getClientRects().length) {
      treeMenu.hidePopover();
      return;
    }
    const rect = treeTrigger.getBoundingClientRect();
    const width = treeMenu.offsetWidth, height = treeMenu.offsetHeight;
    const top = rect.bottom + height <= innerHeight - 4 ? rect.bottom : rect.top - height;
    treeMenu.style.left = Math.max(4, Math.min(rect.right - width, innerWidth - width - 4)) + 'px';
    treeMenu.style.top = Math.max(4, Math.min(top, innerHeight - height - 4)) + 'px';
  }
  const treeScroll = document.querySelector('.tree-scroll');
  treeScroll.addEventListener('scroll', () => {
    if (treeMenu.matches(':popover-open')) treeMenu.hidePopover();
  }, {passive:true});
  window.addEventListener('resize', placeTreeMenu);
  treeMenu.addEventListener('beforetoggle', event => {
    treeTrigger?.setAttribute('aria-expanded', String(event.newState === 'open'));
  });
  treeMenu.addEventListener('keydown', event => {
    const buttons = menuItems();
    const i = buttons.indexOf(document.activeElement);
    const n = buttons.length;
    if (event.key === 'Escape' || event.key === 'Tab') {
      if (event.key === 'Escape') event.preventDefault();
      treeMenu.hidePopover();
      treeTrigger?.focus({preventScroll:true});
      return;
    }
    if (!n) return;
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? n-1 :
      event.key === 'ArrowDown' ? (i+1)%n : event.key === 'ArrowUp' ? (i+n-1)%n : -1;
    if (next < 0) return;
    event.preventDefault();
    buttons[next].focus();
  });
  // A light-dismiss popover can close between pointerdown and click.
  let dismissTrigger;
  treeScroll.addEventListener('pointerdown', event => {
    dismissTrigger = treeMenu.matches(':popover-open') ? event.target.closest('.tree-more') : null;
  });
  treeScroll.addEventListener('click', event => {
    const trigger = event.target.closest('.tree-more');
    if (!trigger) return;
    if (trigger === treeTrigger && (treeMenu.matches(':popover-open') || (event.detail && dismissTrigger === trigger))) {
      if (treeMenu.matches(':popover-open')) treeMenu.hidePopover();
      trigger.focus({preventScroll:true});
      return;
    }
    const physical = catalogByPath.get(trigger.dataset.treePath);
    const virtual = agentFolders.find(item => item.id === Number(trigger.dataset.treeAgent));
    treeTarget = folderTarget(physical, virtual);
    if (!treeTarget) return;
    treeTrigger = trigger;
    byId('treeMenuTitle').textContent = virtual
      ? buildAgentTree().find(item => item.id === virtual.id)?.path || virtual.name
      : physical.path;
    byId('treeEditFilter').hidden = !virtual;
    byId('treeMarkRead').hidden = !physical?.selectable;
    byId('treeSmartFiling').hidden = !canConfigureFiling(physical) || !physical.move_target;
    byId('treeCreateChild').disabled = Boolean(physical?.folder_conflict);
    byId('treeEditThreading').hidden = !virtual && !physical?.selectable;
    treeMenu.showPopover({source:trigger});
    placeTreeMenu();
    menuItems()[0]?.focus({preventScroll:true});
  });
  treeMenu.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || !treeTarget) return;
    treeMenu.hidePopover();
    treeTrigger?.focus({preventScroll:true});
    if (button.id === 'treeMarkRead') return openFolderRead(treeTarget.physical);
    if (button.id === 'treeSmartFiling') return smartFiling.open(treeTarget.physical.path, treeTrigger);
    if (button.id === 'treeEditThreading') return folderSettings.openThreading(treeTarget);
    if (button.id === 'treeEditFilter') return folderSettings.openView(treeTarget.virtual);
    if (treeTarget.virtual) return folderSettings.openView(null, treeTarget.virtual.id);
    folderSettings.openCreate(treeTarget.physical.path, treeTarget.physical.archive_only || currentReadSource() !== 'server' ? 'archive' : 'imap');
  });
  byId('newFolder').addEventListener('click', () => folderSettings.openCreate());
  byId('smartFilingSettings').addEventListener('click', event => {
    const menu = event.target.closest('details');
    menu.open = false;
    const item = smartFilingSource();
    if (item) smartFiling.open(item.path, menu.querySelector('summary'));
  });
  byId('reader').addEventListener('click', event => { if (event.target.closest('[data-load-group-page]')) void loadGroupPage(); });
  byId('threadingSettings').addEventListener('click', () => {
    const target = folderTarget(serverFolder, agentFolder);
    if (target) folderSettings.openThreading(target);
  });
  byId('openGroupedArchive').addEventListener('click', () => chooseFolderSource('archive'));
  byId('editFolder').addEventListener('click', () => agentFolder && folderSettings.openView(agentFolder));
  byId('search').addEventListener('input', () => startSearch());
  byId('search').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      startSearch(true);
    } else if (event.key === 'Escape' && mailSearch) {
      event.preventDefault();
      closeSearch();
    }
  });
  byId('searchScope').addEventListener('change', () => { if (byId('search').value.trim() || currentSearch()) startSearch(true); });
  byId('searchClose').addEventListener('click', () => {
    closeSearch();
    byId('search').focus();
  });
  const collapse = {quotes:true, signatures:true};
  let defaultSearchScope = 'folder';
  window.mailSettingsWorkspace = {
    syncNotifications,
    loadJSON,
    setScope(value) {
      defaultSearchScope = value;
      if (mailSearch) return;
      const scope = byId('searchScope');
      scope.value = value;
      if (scope.selectedOptions[0]?.disabled) scope.value = 'archive';
    },
    setCollapse(kind, value) {
      collapse[kind] = value;
      const selector = kind === 'quotes' ? 'details.quote, details.mail-quote' : 'details.mail-signature';
      for (const item of byId('reader').querySelectorAll(selector)) item.open = !value;
      for (const content of byId('reader').querySelectorAll('.mail-content')) syncLinkedMailQuotes(content);
    },
    get autoImages() { return autoImagesEnabled; },
    setAutoImages(value) {
      try {
        if (value) localStorage.setItem(autoImagesKey, '1');
        else localStorage.removeItem(autoImagesKey);
        autoImageResetFailed = false;
      } catch {
        if (!value) {
          autoImageResetFailed = true;
          applyAutoImagePreference(false);
        }
        return false;
      }
      applyAutoImagePreference(value);
      return true;
    },
    ruleFolders() {
      const origin = mailSearch?.origin || {serverFolder, agentFolder};
      const current = folderTarget(origin.serverFolder || serverInbox(), origin.agentFolder)?.query;
      const targets = catalogItems.filter(item => item.selectable).map(item => folderTarget(item))
        .concat(agentFolders.map(item => folderTarget(null, item)));
      return targets.map(target => ({
        key:target.query, label:target.label, selected:target.query === current,
        group:target.virtual ? 'Виртуальные папки' : target.physical.archive_only ? 'Архив' : 'Сервер (IMAP)',
        threading:() => folderSettings.openThreading(target),
      }));
    },
  };
  byId('menuReaderOrder').value = readerOrder;
  byId('menuReaderOrder').addEventListener('change', event => {
    setReaderOrder(event.target.value);
  });
  byId('menuRefresh').addEventListener('click', () => {
    evictReaderHistory();
    loadThreads();
  });
  byId('refreshCatalog').addEventListener('click', () => loadFolderCatalog());
  const listMenu = document.querySelector('.list-menu');
  const filterButton = byId('listShowFilters'), listFilters = byId('listFilters');
  function showListFilters(open) {
    listFilters.hidden = !open;
    filterButton.setAttribute('aria-expanded', String(open));
    listMenu.classList.toggle('filters-open', open);
    if (open) {
      const current = listFilters.querySelector('[data-filter][aria-pressed=true]:not([hidden])');
      (current || listFilters.querySelector('[data-filter]:not([hidden])'))?.focus();
    }
  }
  showListFilters(false);
  listMenu.addEventListener('toggle', () => { if (!listMenu.open) showListFilters(false); });
  filterButton.addEventListener('click', event => {
    event.stopPropagation(); // Keep the parent menu open when switching levels.
    showListFilters(listFilters.hidden);
  });
  function returnToListMenu(event) {
    event.preventDefault();
    event.stopPropagation();
    showListFilters(false);
    filterButton.focus();
  }
  byId('listFiltersBack').addEventListener('click', returnToListMenu);
  filterButton.closest('.tabs').addEventListener('keydown', event => {
    if (!listFilters.hidden && ['Escape', 'ArrowLeft'].includes(event.key)) return returnToListMenu(event);
    if (event.key === 'ArrowRight' && event.target === filterButton) {
      event.preventDefault();
      showListFilters(true);
    }
  });
  document.querySelectorAll('[data-filter]').forEach(button => button.addEventListener('click', () => {
    const needsReload = filter === 'important' || button.dataset.filter === 'important' || filter === 'favorite' || button.dataset.filter === 'favorite' ||
      (serverFolder && (filter === 'unread' || button.dataset.filter === 'unread'));
    filter = button.dataset.filter;
    showListFilters(false);
    listMenu.open = false;
    listMenu.querySelector('summary').focus({preventScroll:true});
    syncMailList();
    if (mailSearch) return startSearch(true);
    if (needsReload) loadThreads(); else updateSelection();
  }));
  byId('rows').addEventListener('click', event => {
    if (event.target.matches(readDotSelector)) {
      showReadHint(event.target.closest('.thread'));
      return;
    }
    const toggle = event.target.closest('[data-clip-toggle]');
    if (toggle) {
      const list = toggle.nextElementSibling;
      if (list.hidden) {
        const thread = threads.find(item => item.id === toggle.dataset.clipToggle);
        if (!thread?.attachmentMessages?.length) return;
        list.innerHTML = attachmentList(thread.attachmentMessages);
      }
      list.hidden = !list.hidden;
      toggle.setAttribute('aria-expanded', String(!list.hidden));
      return;
    }
    if (inArchiveTrash()) {
      const row = event.target.closest('[data-trash-message]');
      if (row) return openTrashMessage(Number(row.dataset.trashMessage));
      if (event.target.closest('#trashRetryList')) return loadTrashFolder(trashFolder.retryAppend);
      return;
    }
    if (event.target.closest('#searchMore')) return fetchSearchPage(Boolean(mailSearch?.cursor));
    if (event.target.closest('[data-more]')) return loadThreads(hasMore && listStatus === 'error');
    const row = event.target.closest('[data-thread]');
    if (!row) return;
    const thread = threads.find(t=>t.id===row.dataset.thread);
    if (!thread) return;
    if (conversationTabs?.open(thread,{click:true,background:!selectionContext() && (event.ctrlKey || event.metaKey),keep:event.detail>1})) return;
    conversationTabs?.detach();
    return openWorkspaceRow(thread);
  });
  function openWorkspaceRow(thread, passive=false) {
    const index = threads.findIndex(t => t.id === thread.id);
    if (representativeView?.listRepresentative && representativeView.thread === threads[index]) {
      stopRepresentative();
      mailViewing = undefined;
    }
    if (index >= 0 && threads[index].nextUnreadRow) {
      threads[index] = threads[index].nextUnreadRow;
      mailViewing = undefined;
    }
    if (selected !== thread.id) {
      if (current()?.searchHit) resetSearchRequest(current());
      mailViewing = undefined;
    }
    else if (mailViewing) mailViewing.activeKey = undefined;
    heldReader = undefined;
    tabReader = index < 0 ? thread : undefined;
    selected = thread.id;
    syncMailList();
    if (narrowWorkspace.matches) showPane('reader');
    explicitRead = passive ? undefined : {thread: current()};
    if (current()?.searchHit) setResultOpening(current(),
      thread.taskPreview ? 'message-thread' :
      thread.taskEntry || (thread.tabRoute && thread.tabRoute.kind !== 'search') ? 'thread' : window.mailPreferences?.searchOpening() ?? 'thread');
    byId('rows').querySelectorAll('[data-thread]').forEach(button => button.setAttribute('aria-pressed', button.dataset.thread === selected));
    const opened = openLiveThread(current());
    if (explicitRead && current()?.messages) renderReader({keepScroll: true});
    return opened;
  }
  byId('reader').addEventListener('change', event => {
    if (event.target.matches('.reader-order')) {
      setReaderOrder(event.target.value);
      return;
    }
  });
  byId('reader').addEventListener('toggle', event => {
    const card = event.target;
    if (!card.matches('[data-mail-index]') || !card.isConnected) return;
    if (!card.open) return closeMailCard(card);
    const message = messageForCard(card);
    if (explicitRead?.message) readOpenedMessage(current(), message, card);
    if (message) activateMailCard(card, message, !mailCardViewing.get(card)?.open);
  }, true);
  mailImageDialog.addEventListener('submit', event => {
    event.preventDefault();
    const intent = pendingMedia;
    pendingMedia = undefined;
    const load = event.submitter?.value === 'load';
    const remember = load && alwaysLoadImages.checked;
    alwaysLoadImages.checked = false;
    mailImageDialog.close(load ? 'load' : 'cancel');
    if (!intent || !canViewMail() || !intent.card.isConnected || !intent.card.open ||
        messageForCard(intent.card) !== intent.message) return;
    if (!load) return;
    if (readMailImageBlock(intent.message) === true && !writeMailImageBlock(intent.message, false)) {
      showToast('Не удалось изменить настройку письма. Изображения разрешены для этого просмотра.', 'warning');
    }
    showMailImages(intent.card, intent.message);
    if (remember) {
      try {
        localStorage.setItem(autoImagesKey, '1');
        autoImageResetFailed = false;
      } catch {
        showToast('Не удалось запомнить настройку. Изображения разрешены только для этого просмотра.');
        return;
      }
      applyAutoImagePreference(true);
    }
  });
  mailImageDialog.addEventListener('close', () => {
    if (mailImageDialog.open) return;
    // Escape closes without submitting; a late close event must not clear a newer dialog.
    pendingMedia = undefined;
    alwaysLoadImages.checked = false;
  });

  function closeMailCard(card) {
    cancelMailBodyRequest(card);
    finishReaderBody(card);
    clearAttachmentCard(card);
    clearMailImageView(card, true);
    autoImageObserver.unobserve(card);
    const viewing = mailCardViewing.get(card);
    if (viewing) Object.assign(viewing, {open: false, attempted: false, notice: ''});
    const status = card.querySelector('[data-mail-image-status]');
    if (status) status.textContent = '';
  }

  function clearMailImageView(card, restore = false, notice = '') {
    if (activePhoto && card.contains(activePhoto.host)) activePhoto.close();
    if (notice) mailCardViewing.get(card).notice = notice;
    if (pendingMedia?.card === card) {
      pendingMedia = undefined;
      if (mailImageDialog.open) mailImageDialog.close('cancel');
    }
    const state = mailImageViews.get(card);
    if (!state) return;
    mailImageViews.delete(card);
    clearTimeout(state.timer);
    for (const {current, note} of state.slots.values()) current.replaceWith(note);
    if (!restore) return;
    card.querySelector('[data-mail-action="media"]').textContent = 'Показать изображения…';
    card.querySelector('[data-mail-image-status]').textContent = notice;
  }

  function clearMailImageViews(restore = false) {
    activePhoto?.close();
    if (pendingMedia) clearMailImageView(pendingMedia.card);
    for (const card of mailImageViews.keys()) clearMailImageView(card, restore);
  }

  function updateMailImageStatus(card, state) {
    card.querySelector('[data-mail-action="media"]').textContent =
      state.pending.size ? 'Отменить загрузку' : 'Убрать изображения';
    const status = state.pending.size
      ? 'Загружаем изображения…'
      : state.failed ? `Не удалось загрузить ${state.failed} из ${state.slots.size} внешних изображений.`
      : 'Изображения показаны.';
    card.querySelector('[data-mail-image-status]').textContent = state.skipped
      ? `${status} Лимит — ${mailImageFrameLimit} внешних изображений. Пропущено: ${state.skipped}.`
      : status;
  }

  function settleMailImage(card, state, frame, ok, width, height) {
    state.pending.delete(frame);
    const slot = state.slots.get(frame);
    if (ok) {
      // Only accept intrinsic dimensions from this frame's settled notification.
      // Preserve the image ratio as the reader, or a newsletter column, narrows.
      if ([width,height].every(value => Number.isInteger(value) && value > 0 && value <= 65535)) {
        const image = externalImages.get(slot.note);
        const intended = image.width || (image.height ? image.height * width / height : width);
        frame.width = Math.max(1, Math.round(Math.min(intended, 960, 960 * width / height)));
        frame.style.aspectRatio = width+' / '+height;
        frame.removeAttribute('height');
      }
      slot.current.querySelector('button').disabled = false;
    }
    else {
      state.failed++;
      const failed = imageNotice(externalImages.get(slot.note).title);
      slot.current.replaceWith(failed);
      slot.current = failed;
    }
    if (!state.pending.size) clearTimeout(state.timer);
    updateMailImageStatus(card, state);
  }

  window.addEventListener('message', event => {
    if (!event.source || event.origin !== 'null' || event.data?.type !== 'mail-image-settled' ||
        typeof event.data.ok !== 'boolean') return;
    for (const [card, state] of mailImageViews) {
      if (!card.isConnected || !card.open) continue;
      for (const frame of state.pending) {
        if (frame.contentWindow !== event.source) continue;
        settleMailImage(card, state, frame, event.data.ok, event.data.width, event.data.height);
        return;
      }
    }
  });
  window.addEventListener('pagehide', () => clearMailImageViews(true));
  window.addEventListener('pageshow', event => {
    if (event.persisted && !autoImageResetFailed) applyAutoImagePreference(readAutoImagePreference());
    syncMailImageVisibility();
  });

  function showMailImages(card, message, automatic = false) {
    if (!mailImageTemplate(message.formatted)?.external || mailImageViews.has(card)) return;
    const viewing = mailCardViewing.get(card);
    viewing.attempted = true;
    viewing.notice = '';
    autoImageObserver.unobserve(card);
    // Replace only the consented slots. Preserve open quotes, inline images
    // and table scroll positions when external loading is toggled.
    const slots = new Map();
    let skipped = 0;
    for (const note of card.querySelectorAll('[data-mail-content] .mail-image-blocked')) {
      const image = externalImages.get(note);
      if (!image) continue;
      const {source} = image;
      let url;
      try { url = new URL(source); } catch { /* Unsupported source. */ }
      const title = image.title || 'Внешнее изображение';
      if (url?.protocol !== 'https:' || url.username || url.password) {
        note.replaceWith(imageNotice(image.title));
        continue;
      }
      if (slots.size >= mailImageFrameLimit) {
        skipped++;
        continue;
      }
      const frame = document.createElement('iframe');
      frame.className = 'mail-image-frame';
      frame.title = title;
      frame.tabIndex = -1;
      frame.setAttribute('sandbox', 'allow-scripts');
      frame.setAttribute('referrerpolicy', 'no-referrer');
      // Use explicit dimensions when supplied; constrain the frame to the reader.
      frame.width = Math.min(image.width || 480, 960);
      if (image.width && image.height) frame.style.aspectRatio = image.width+' / '+image.height;
      else frame.height = Math.min(image.height || 40, 540);
      frame.src = `/static/mail-image.html#${encodeURIComponent(source)}`;
      const current = mailPhoto(frame, image.title);
      slots.set(frame, {note, current});
      note.replaceWith(current);
    }
    if (!slots.size) {
      viewing.notice = 'В письме нет поддерживаемых изображений.';
      card.querySelector('[data-mail-image-status]').textContent = viewing.notice;
      return;
    }
    const state = {slots, pending: new Set(slots.keys()), failed: 0, skipped, automatic};
    mailImageViews.set(card, state);
    if (state.pending.size) {
      state.timer = setTimeout(() => {
        for (const frame of state.pending) settleMailImage(card, state, frame, false);
      }, 30000);
    }
    updateMailImageStatus(card, state);
  }

  byId('reader').addEventListener('auxclick', event => {
    const link = event.target.closest('[data-live-attachment]');
    if (link) openLiveAttachment(event, link);
  });
  byId('reader').addEventListener('click', async event => {
    const profile=event.target.closest('summary[data-message-summary] .sender-contact');
    if (profile) {
      event.preventDefault();
      const email=contactEmail(messageForCard(profile.closest('[data-mail-index]'))?.sender);
      if (email) void openDirectory('contacts',email);
      return;
    }
    const fileTrigger = event.target.closest('[data-mail-letter-meta] .file-preview-tile > [data-preview-file]');
    if (fileTrigger) return showFilePreview(fileTrigger);
    const contact = event.target.closest('.message > .message-headers > dd > [data-contact]');
    if (contact) {
      contact.setAttribute('aria-expanded', String(contact.getAttribute('aria-expanded') !== 'true'));
      return;
    }
    const recipients = event.target.closest('.message > .message-headers > dd > [data-recipient-toggle]');
    if (recipients) return toggleRecipients(recipients);
    const link = event.target.closest('[data-live-attachment]');
    if (link) return openLiveAttachment(event, link);
    const verifyMove = event.target.closest('[data-action="history-move-verify"]');
    if (verifyMove) {
      event.preventDefault();
      const state = representativeView;
      if (state && !state.historyRequest && canVerifyWarmMessageMove(verifyMove.closest('summary'))) {
        return loadRepresentativeHistory(state);
      }
      return;
    }
    const summary = event.target.closest('[data-mail-index] > summary');
    const letter = event.target.closest('details[open] > .letter');
    if (summary && !event.defaultPrevented) {
      selectMailCard(summary.parentElement);
    }
    if (letter && !event.target.closest('a,button,input,select,textarea,summary') && !getSelection()?.toString()) {
      const card = letter.parentElement;
      selectMailCard(card);
      const message = messageForCard(card);
      explicitRead = {thread: current(), message};
      readOpenedMessage(current(), message, card);
    }
    if (summary && !summary.parentElement.open && !event.defaultPrevented) {
      explicitRead = {thread: current(), message: messageForCard(summary.parentElement)};
    } else if (summary?.parentElement.open) explicitRead = undefined;
    if (summary?.parentElement.open && !event.defaultPrevented) {
      cancelMailBodyRequest(summary.parentElement);
      clearAttachmentCard(summary.parentElement);
      clearMailImageView(summary.parentElement, true);
    }
    const mailControl = event.target.closest('[data-mail-action]');
    if (mailControl) {
      const card = mailControl.closest('[data-mail-index]');
      if (mailControl.dataset.mailAction === 'attachment-manifest') return showAttachmentManifest(card);
      const message = messageForCard(card);
      if (mailControl.dataset.mailAction === 'body-retry') return loadMailBody(card, message, true);
      const viewing = mailCardViewing.get(card);
      if (!viewing || !canViewMail() || !card.open || !mailImageTemplate(message?.formatted)) return;
      const state = mailImageViews.get(card);
      if (state) {
        const cancelled = Boolean(state.pending.size);
        clearMailImageView(card, true, cancelled ? 'Загрузка отменена.' : 'Изображения убраны.');
        if (!cancelled && !writeMailImageBlock(message, true)) {
          // If a block could not be saved, do not leave a durable automatic permission behind.
          try { localStorage.removeItem(autoImagesKey); autoImageResetFailed = false; }
          catch { autoImageResetFailed = true; }
          applyAutoImagePreference(false);
          showToast(autoImageResetFailed
            ? 'Не удалось сохранить исключение. Автозагрузка остановлена на этой странице.'
            : 'Не удалось сохранить исключение. Автозагрузка отключена для этого браузера.', 'warning');
        }
        card.querySelector('[data-mail-action="media"]').focus({preventScroll: true});
      } else {
        pendingMedia = {card, message};
        // Asking manually also blocks any automatic attempt in this viewing if the dialog is declined.
        viewing.attempted = true;
        autoImageObserver.unobserve(card);
        alwaysLoadImages.checked = false;
        mailImageDialog.returnValue = 'cancel';
        mailImageDialog.showModal();
      }
      return;
    }
    const more = event.target.closest('[data-compose-more]');
    if (more) {
      more.setAttribute('aria-expanded', String(more.parentElement.toggleAttribute('data-show-more')));
      return;
    }
    const composeButton = event.target.closest('[data-compose-mode]');
    if (composeButton) {
      const source = composeSource(messageForCard(composeButton.closest('details.message')));
      if (source) mailCompose.open(source, composeButton.dataset.composeMode);
      return;
    }
    const action = event.target.closest('[data-action]')?.dataset.action;
    const t = current();
    if (!action || !t) return;
    if (action === 'open-search-thread' && (mailSearch || t.taskPreview) && t.searchOpening === 'message-thread') {
      // The hit was already explicitly opened. Expanding context should
      // focus it without submitting a second mark-as-read request.
      explicitRead = undefined;
      setResultOpening(t, 'thread');
      if (t.taskPreview) {
        t.taskPreview=false;
        if (t.tabRoute && conversationTabs?.open(t,{keep:true})) return;
      }
      return openLiveThread(t);
    }
    if (action === 'important') {
      const card = event.target.closest('[data-mail-index]');
      void saveMessageMark(card,'is_important',!messageForCard(card)?.isImportant);
      return;
    }
    if (action === 'favorite') {
      const card = event.target.closest('[data-mail-index]');
      void saveMessageMark(card, 'is_favorite', !messageForCard(card)?.isFavorite);
      return;
    }
    if (action === 'hermes') {
      const card = byId('reader').querySelector('[data-active-mail]');
      const anchor = assistantAnchor(t, messageForCard(card), event.target.closest('[data-action="hermes"]'));
      if (anchor) mailAssistant.open(anchor);
      return;
    }
    if (action === 'archive-trash' || action === 'archive-move') {
      const card = event.target.closest('details.message[open]');
      const message = messageForCard(card);
      if (action === 'archive-trash') {
        if (messageTrashSource(message)) void chooseTrash(message, t, renderedMail.messages, 'message');
      }
      else if (positiveMailId(message?.attachmentEmailId)) openArchiveMove(message);
      return;
    }
    if (action === 'history-retry' && representativeView?.thread === t && representativeView.historyError) {
      return loadRepresentativeHistory(representativeView, {interactive: true});
    }
    if (action === 'representative-retry' && representativeView?.thread === t) return loadRepresentativeBody(representativeView);
    if (action === 'representative-refresh') return loadServerThreads();
    if (action === 'retry') return openLiveThread(t);
  });
  renderFolders();
  function tabCardKey(message) {
    if (message?.archiveId) return 'a'+message.archiveId;
    if (message?.bodyUid && message.bodyEpoch && message.reportedFolder) {
      return JSON.stringify([message.reportedFolder,message.bodyEpoch,message.bodyUid]);
    }
  }
  function captureTab(thread) {
    if (renderedMail?.thread !== thread) return {};
    const reader = byId('reader');
    return {scroll:reader.scrollTop,order:readerOrder,
      focus:tabCardKey(messageForCard(reader.querySelector('[data-active-mail]'))),
      opened:Array.from(reader.querySelectorAll('[data-mail-index][open]'),c=>tabCardKey(messageForCard(c))).filter(Boolean)};
  }
  function clearTabReader() {
    current()?.detailRequest?.controller.abort();
    selected = explicitRead = mailViewing = tabReader = tabPosition = heldReader = undefined;
    renderList();
    renderReader();
  }
  // The list remains authoritative. Never re-use a body based on a title,
  // on a UID without its epoch, or after a change of archive membership.
  function sameArchiveDetail(row, prior) {
    return !!readerAccountContext && row?.archived === true && prior?.archived === true &&
      row.readerAccount === readerAccountContext && prior.readerAccount === readerAccountContext &&
      row.source?.path === prior.source?.path && row.archiveAnchor === prior.archiveAnchor &&
      row.source?.uid_validity === prior.source?.uid_validity && row.id === prior.id &&
      !!row.archiveRevision && row.archiveRevision === prior.detailArchiveRevision &&
      !prior.loadingHistory && !prior.partial && !prior.detailError && !prior.refreshBeforeOpen &&
      !prior.groupPage?.cursor && prior.messages?.length && !prior.detailRequest;
  }

  function releaseHeldReader() {
    if (!browsingFolder()) return;
    conversationTabs.detach();
    clearTabReader();
  }

  // Return true for a reattached card, false to open a changed row, or
  // undefined while the list still belongs to another folder or page.
  function reconnectReader() {
    const {thread, page} = heldReader;
    if (thread.searchHit || thread.globalFavorite || thread.source?.path !== serverPage.path ||
        thread.archived !== serverPage.archived) return;
    if (!thread.archived && (thread.source.uid_validity !== serverPage.uid_validity ||
        page?.account_key !== serverPage.account_key || page?.counts_context !== serverPage.counts_context ||
        thread.readerAccount !== readerAccountContext)) {
      releaseHeldReader();
      return;
    }
    const uid = thread.representative?.uid ?? thread.source.uids.split(',').at(-1);
    const matches = threads.filter(row=>thread.archived ?
      row.archiveAnchor===thread.archiveAnchor || row.localArchiveIds?.includes(thread.archiveAnchor) :
      row.source.uids.split(',').includes(String(uid)));
    if (matches.length !== 1) return;
    const row = matches[0];
    const sameLive = !thread.archived && thread.source.uids===row.source.uids &&
      row.representative?.uid === thread.representative?.uid &&
      row.representative?.context === thread.representative?.context;
    const reuse = sameLive || sameArchiveDetail(row,thread);
    selected = row.id;
    heldReader = undefined;
    if (!reuse) {
      thread.detailRequest?.controller.abort();
      explicitRead = mailViewing = undefined;
      return false;
    }
    // Reattach the same object so its DOM, draft and reading position survive.
    const segment = serverPage.segments.find(page=>page.rows.includes(row));
    Object.assign(thread,{...row,messages:thread.messages});
    threads[threads.indexOf(row)] = thread;
    if (segment) segment.rows[segment.rows.indexOf(row)] = thread;
    if (sameLive) {
      if (representativeView?.thread===thread) representativeView.selection = mailBodySelection(true);
      void openLiveThread(thread,{quiet:true,readerGeneration:historyGeneration});
    }
    return true;
  }

  async function activateTab(tab,row,valid,automatic,prior) {
    const route = tab.route;
    const imap = route.source === 'imap';
    const direct = !!row;
    if (tab.order==='oldest' || tab.order==='newest') {
      readerOrder = tab.order;
      byId('menuReaderOrder').value = readerOrder;
    }
    if (!row) {
      if (route.kind === 'folder') {
        const switching = archiveSelection && preferImap !== imap;
        if (switching) {
          if (automatic && imap) return false;
          if (!await loadFolderCatalog(false, undefined, imap ? 'server' : 'archive', {path: route.folder, valid}) ||
              !valid()) return false;
        }
        const next = catalogByPath.get(route.folder);
        if (!next?.selectable || (imap && next.archive_only)) { clearTabReader(); return false; }
        if (switching || mailSearch || serverFolder?.path !== next.path || folderReadLiveOnly(next.path) !== imap) {
          preferImap = imap;
          // Render a recently verified archive tab in the same frame. The
          // refreshed list will reattach it or resolve a changed revision.
          const warm = !imap && !readerHistoryDisconnected && !needsAccountCatalog &&
            !movePending && !readerPageSuspended && !folderReadLiveOnly(next.path) &&
            prior?.source?.path===next.path && prior.readGeneration===historyGeneration &&
            Date.now() >= prior.detailCheckedAt && Date.now()-prior.detailCheckedAt < readerHistoryTTL &&
            sameArchiveDetail(prior,prior);
          const loading = selectServerFolder(next,undefined,'tab');
          if (warm && valid()) {
            heldReader = {thread:prior};
            selected = 'tab-reader';
            tabPosition = {tab,thread:prior};
            explicitRead = undefined;
            if (narrowWorkspace.matches) showPane('reader');
            renderReader();
          }
          await loading;
          if (!valid()) return false;
          if (warm && !browsingFolder() && current()) return true;
        }
        if (folderReadLiveOnly(next.path) !== imap || (imap && serverPage?.uid_validity !== route.epoch)) {
          clearTabReader(); return false;
        }
      } else if (route.kind === 'agent' && (mailSearch || agentFolder?.id !== route.agent)) {
        const next = agentFolders.find(item=>item.id===route.agent);
        if (!next) { clearTabReader(); return false; }
        await selectFolderOfAgent(next,'tab');
        if (!valid()) return false;
      } else if (inArchiveTrash() || outgoingFolder()) {
        await selectAgentFolder('inbox','tab');
        if (!valid()) return false;
      }
      const found = threads.filter(t=>conversationTabs.matches(route,t));
      // Separate personal matches can legitimately point to one exact original.
      const sameOriginal=route.source==='archive' && route.kind==='search' &&
        found.every(t=>t.searchHit?.personalId && t.archiveAnchor===route.id);
      if (found.length>1 && !sameOriginal) { clearTabReader(); return false; }
      row = found.find(t=>t.id===selected) || found[0];
      // A filtered or paginated list may omit the saved anchor. Resolve only
      // its exact mailbox address, never a similar subject or an unchecked UID.
      if (!row) {
        const hit = {subject:tab.title,folder:route.folder,...(imap ?
          {uid_validity:route.epoch,uid:route.id} : {archive_id:route.id})};
        const params = route.kind==='folder' || route.inFolder ? {scope:'folder',path:route.folder} :
          route.agent ? {scope:'folder',agent_folder_id:route.agent} : {};
        row = searchThread(hit,imap,params);
        row.taskEntry = route.kind==='flag';
        row.id = 'restored-'+tab.key;
        row.tabRoute = route;
      }
    }
    if (!valid()) return false;
    if (row !== prior && !row.messages && sameArchiveDetail(row,prior)) {
      const {messages,detailArchiveRevision,detailArchived,detailLiveOnly,detailThreadSubject,
        groupPage,oldestFirst,partial,detailCheckedAt} = prior;
      Object.assign(row,{messages,detailArchiveRevision,detailArchived,detailLiveOnly,detailThreadSubject,
        groupPage,oldestFirst,partial,detailCheckedAt});
    }
    const restore = !direct && tab.opened ? tab : null;
    tabPosition = restore && {tab,thread:row};
    // Expanding a task that was already opened needs only the conversation.
    const fromTask = direct && row.taskEntry && row===current() && !row.taskPreview;
    const result = await openWorkspaceRow(row,automatic || !!restore || fromTask);
    return direct || result !== 'failed' || !!row.messages || ![404,409].includes(row.tabError);
  }

  if (document.querySelector('meta[name="mail-personal"]') && window.createPersonalMail && window.createMailNotes) {
    personal=window.createPersonalMail({
      notesChanged:()=>flagDesk?.notesChanged(),
      syncResults(items) {
        if (!mailSearch) return;
        if (!items && (mailSearch.params?.scope==='personal' || threads.some(t=>t.searchHit?.personalId))) {
          leaveSearch();
          byId('rows').replaceChildren();
          return;
        }
        if (!items || !threads.some(t=>t.searchHit?.personalId)) return;
        const byRecord=new Map(items.map(item=>[item.id,item]));
        threads=threads.filter(t=>{
          const id=t.searchHit?.personalId;
          if (!id) return true;
          const item=byRecord.get(id);
          if (!item) {
            // Removing a private hit must not detach the open message or leave
            // the old preview in the reader cache.
            t.preview=t.searchHit.preview='';
            delete t.searchHit.personalId;
            if (t.id===selected) tabReader=t;
            return false;
          }
          t.preview=t.searchHit.preview=item.text.slice(0,200);
          return true;
        });
        mailSearch.items=null;
        renderList();
      },
      icon, json:loadJSON, toast:showToast, rows:()=>threads, message:messageForCard,
      current:()=>!inArchiveTrash() ? current() : undefined,
      single:singleSearchResult, tabs:()=>conversationTabs?.draw(),
      assistant:(t,id)=>{
        const m=t.messages?.find(msg=>msg.attachmentEmailId===id) || {attachmentEmailId:id};
        const thread=assistantGroup(t) ? t : {...t,linked:true,archiveAnchor:id};
        return assistantAnchor(thread,m,byId('reader').querySelector('[data-action="hermes"]'));
      },
      reveal:id=>{
        const card=[...byId('reader').querySelectorAll('[data-mail-index]')].find(el=>messageForCard(el)?.attachmentEmailId===id);
        if (!card) { showToast('Загрузите остальную часть переписки, чтобы перейти к письму.','warning'); return; }
        showPane('reader');
        if (!card.open) card.querySelector('summary').click();
        selectMailCard(card);
        card.scrollIntoView({block:'nearest'});
      }
    });
    document.querySelector('.session-logout')?.addEventListener('submit',()=>personal.reset());
    window.addEventListener('pageshow',e=>{if(e.persisted) personal.account(readerAccountContext);});
  }
  // A task is an exact message address. Always pass the original subject and
  // a narrow set of fields; personal previews must not enter tabs or replies.
  async function readExactLetter(item,signal) {
    const owner=readerAccountContext, live=!item.archive_id;
    const {archive_id,folder,uid_validity,uid}=item;
    const thread=searchThread({archive_id,folder,uid_validity,uid},live,{scope:live?'imap':'archive'});
    const data=await loadJSON(searchMessageUrl(thread,live),{signal,cache:'no-store'});
    const message=data.messages?.[0], location=message?.observed_location;
    if (signal.aborted || owner!==readerAccountContext || readerPageSuspended ||
        data.messages?.length!==1 || !message || message.body_binding ||
        (live ? !message.read_binding || location?.folder!==folder || location.uid_validity!==uid_validity ||
          location.uid!==uid || message.uid!==uid || message.folder!==folder : message.archive_id!==archive_id)) {
      throw Error('Task source changed');
    }
    return detailMessage(message,thread.source,true);
  }
  async function loadTaskLetter(item,signal) {
    const owner=readerAccountContext, {archive_id}=item, live=!archive_id;
    const thread=searchThread(item,live,{scope:live?'imap':'archive'});
    const m=await readExactLetter(item,signal);
    const body=document.createElement('div');
    body.className='letter';
    const recipients=[m.to?.length && 'Кому: '+m.to.join(', '),m.cc?.length && 'Копия: '+m.cc.join(', ')].filter(Boolean);
    if (recipients.length) {
      const addresses=document.createElement('div');
      addresses.className='td-envelopes';
      addresses.textContent=recipients.join(' · ');
      body.append(addresses);
    }
    // Use the reader's sanitized markup and quote folding. Never enable
    // external media from an expanded task or insert raw MIME content.
    const content=document.createElement('div');
    if (m.formatted) {
      content.className='mail-content';
      content.dataset.mailContent='';
      content.addEventListener('toggle',()=>syncLinkedMailQuotes(content),true);
    } else content.innerHTML=renderPlainHistory(splitReply(m.body || ''));
    body.append(content);
    hydrateLetterBody(body,m);
    if (!content.hasChildNodes()) content.textContent='Нет текста для показа.';
    const external=mailImageTemplate(m.formatted)?.external;
    if (m.attachments?.length || m.truncated || external) {
      const meta=document.createElement('div');
      meta.className='td-meta';
      meta.textContent=[m.attachments?.length && 'Вложения: '+m.attachments.join(', '),
        m.truncated && 'Показана часть письма.', external && 'Внешние изображения скрыты.']
        .filter(Boolean).join(' · ');
      body.append(meta);
    }
    return {body,closePhoto(){
      if (activePhoto && body.contains(activePhoto.host)) activePhoto.close();
    },read(){
      if ((!m.unread && !m.readSyncPending) || signal.aborted || !body.isConnected ||
          needsAccountCatalog || readerPageSuspended || readerAccountContext!==owner) return;
      thread.inlineTask=true;
      m.folderAnchor=true;
      thread.messages=[m];
      const payload=live ? {read_binding:m.readBinding} : {archive_id,...(m.reportedFolder && {folder:m.reportedFolder})};
      submitOpenedMessage(thread,m,payload,live);
    }};
  }

  async function openFlaggedMessage(item,notes,fullThread,routeKind='flag') {
    const owner=readerAccountContext;
    if (inArchiveTrash() || outgoingFolder()) await selectAgentFolder('inbox','tab');
    if (owner!==readerAccountContext || needsAccountCatalog || readerPageSuspended) return;
    const {folder,uid,uid_validity,archive_id,legacy_key,legacy_archived,subject,sender,received_at,unread,is_favorite}=item;
    const hit={folder,uid,uid_validity,archive_id,legacy_key,legacy_archived,subject,sender,received_at,unread,is_favorite};
    const imap=!archive_id;
    const row=searchThread(hit,imap,{scope:imap?'imap':'archive'});
    row.id='flag-'+item.key;
    row.taskEntry=routeKind==='flag';
    // A list item keeps its single-letter reader. Only the board's explicit
    // conversation action or a saved note needs the entire thread up front.
    row.taskPreview=!fullThread && (!notes || !item.noteId);
    if (notes && item.canNote) row.taskNote={id:archive_id,note:item.noteId};
    if (!legacy_key) {
      row.tabRoute={kind:routeKind,source:imap?'imap':'archive',folder:folder||'',id:archive_id||uid,epoch:imap?uid_validity:undefined};
      if (!row.taskPreview && conversationTabs?.open(row,{keep:true})) return;
    }
    conversationTabs?.detach();
    await openWorkspaceRow(row);
  }
  function applyTaskFlag(task,value) {
    const ids=new Set((task.live_keys||[]).map(locationImageKey).filter(Boolean));
    const matches=m=>task.archive_id && task.archive_id===m.attachmentEmailId ||
      ids.has(m.bodyLocation) && (!m.attachmentEmailId || m.attachmentEmailId===task.archive_id);
    const keys=[...ids];
    if (task.archive_id) keys.push(task.archive_id);
    for (const t of new Set([...threads,current(),...(conversationTabs?.cachedRows()||[])])) {
      if (!t) continue;
      if (t.detailRequest?.markWrites) for (const id of keys) t.detailRequest.markWrites.set(JSON.stringify([id,'follow_up']),value);
      const hasMessage=t.messages?.some(matches);
      const hasSource=task.archive_id && (t.archiveAnchor===task.archive_id || t.localArchiveIds?.includes(task.archive_id));
      if (!hasMessage && !hasSource) continue;
      for (const m of t.messages||[]) if (matches(m)) m.followUp=value;
      if (t.followUpCounts) {
        const counts={...t.followUpCounts};
        counts[task.follow_up]=Math.max(0,(counts[task.follow_up]||0)-1);
        if (value) counts[value]=(counts[value]||0)+1;
        t.followUpCounts=counts;
      }
    }
    if (representativeView?.message && matches(representativeView.message)) representativeView.message.followUp=value;
    renderList();
    if (current()?.messages) renderReader({keepScroll:true});
    refreshMarksList();
  }
  function selectionContext() {
    return !mailSearch && serverFolder && !needsAccountCatalog
      ? JSON.stringify([readerAccountContext,serverFolder.path,currentReadSource(),filter]) : null;
  }

  function refreshImportant(force=false) {
    const key=JSON.stringify([readerAccountContext,preferImap]);
    const button=byId('folders').querySelector('[data-folder="important"]');
    if (!button) return;
    if (importantBadge?.key===key && !force) {
      if (importantBadge.total!=null) paint(importantBadge.total);
      return;
    }
    const request=importantBadge={key};
    function paint(total) {
      const row=byId('folders').querySelector('[data-folder="important"]');
      if (!row) return;
      row.querySelector('.counter')?.remove();
      if (!total) return;
      const label=document.createElement('span');
      label.className='counter';
      label.textContent=String(total);
      label.setAttribute('aria-label','Важных писем: '+total);
      row.append(label);
    }
    loadJSON('/api/workspace/important/count'+(preferImap?'?live_only=true':''),{cache:'no-store'}).then(data=>{
      if (importantBadge!==request || !Number.isSafeInteger(data.important_count)) return;
      paint(request.total=data.important_count);
    }).catch(()=>{if (importantBadge===request) importantBadge=undefined;});
  }
  function markProperty(field) {
    return {follow_up:'followUp',is_important:'isImportant',is_favorite:'isFavorite',unread:'unread'}[field];
  }
  function selectionChanged(item,field,value,id) {
    const location=locationImageKey(item.location);
    const archiveId=item.archiveId || id;
    const matches=m=>(archiveId && (m.archiveId===archiveId || m.attachmentEmailId===archiveId)) ||
        (location && (m.bodyLocation===location || m.imageKeys?.includes(location))) ||
        (item.target.read_binding && m.readBinding===item.target.read_binding);
    for (const t of new Set([...threads,current(),...(conversationTabs?.cachedRows()||[])])) {
      if (!t) continue;
      const matched=t.messages?.filter(matches) || [];
      if (t.detailRequest?.markWrites) for (const identity of [archiveId,location,item.target.read_binding].filter(Boolean))
        t.detailRequest.markWrites.set(JSON.stringify([identity,field]),value);
      for (const m of matched) m[markProperty(field)]=value;
      if (matched.length && field==='unread') updateThreadUnread(t);
      if (t.searchHit && matched.some(m=>m.folderAnchor)) t.searchHit[field]=value;
    }
    if (representativeView?.message && matches(representativeView.message)) representativeView.message[markProperty(field)]=value;
  }
  if (window.connectMailSelection && window.setupMailSelection) {
    selection=window.connectMailSelection({
      json:loadJSON,context:selectionContext,movePost,deleteMessages,changed:selectionChanged,
      catalog:()=>catalogItems,date:when=>dateFormat.format(localDate(when)),
      rejected:error=>movePreflightRejections.has(error.status+':'+error.code),
      dropPath:index=>catalogItems[index]?.path,
      destinations:()=>catalogItems.filter(item=>item.path!==serverFolder?.path &&
        (currentReadSource()==='server' ? moveEnabled && validMoveTarget(item) : archiveDestination(item,true)))
        .map(item=>({path:item.path,label:item.path})),
      askScope:()=>byId('settingsAskScope')?.checked===true,
      background:row=>conversationTabs?.open(row,{background:true}),
      menu:(row,x,y)=>conversationTabs?.options(row,x,y),toast:showToast,
      refresh:async()=>{
        evictReaderHistory();
        evictReaderText();
        flagDesk?.refresh();
        refreshImportant(true);
        if (current()?.messages) renderReader({keepScroll:true});
        const origin=selectionContext();
        if (!origin) return;
        await loadFolderCatalog();
        if (selectionContext()===origin) await loadThreads(false,true,{moveRefresh:true,notifyOrder:false});
      }
    });
  }
  if (document.querySelector('meta[name="mail-saved-searches"]')) {
    savedSearches = window.createSavedSearches?.({
      loadJSON, icon, text, notify:showToast, refreshTitle:renderFolderTitle,
      folderNameById:id=>agentFolders.find(f=>f.id===id)?.name,
      open:(params,edit)=>{
        if (!readerAccountContext || ![...byId('searchScope').options].some(o=>o.value===params.scope)) return false;
        if (byId('flagTasksOpen')?.getAttribute('aria-pressed')==='true') byId('flagTasksOpen').click();
        byId('search').value = params.q;
        byId('searchScope').value = params.scope;
        startSearch(true,params);
        if (edit && params.conditions) hermesFilters.click();
        else if (edit) focusMailSearch();
        return true;
      }
    });
  }
  async function unreadFromHere(ctx,item) {
    const dialog=byId('unreadFromDialog'), apply=byId('unreadFromApply'), status=byId('unreadFromSummary');
    const valid=()=>ctx.owner===readerAccountContext && !readerPageSuspended && !needsAccountCatalog;
    if (!valid() || dialog.open || current()!==ctx.thread) return;
    let scope;
    if (ctx.imap) {
      const rows=ctx.messages.map(m=>m.raw).sort((a,b)=>localDate(a.sortDate)-localDate(b.sortDate) || a.bodyUid-b.bodyUid);
      const tail=rows.slice(rows.indexOf(item.raw));
      if (tail.length>512 || tail.some(m=>!m.readBinding)) {
        showToast('Не удалось подтвердить диапазон IMAP. Откройте ветку в архиве.','warning');
        return;
      }
      scope={read_bindings:tail.map(m=>m.readBinding)};
    } else scope={archive_id:item.raw.attachmentEmailId,...assistantGroup(ctx.thread)};
    const request=new AbortController();
    const post=(path,body,signal)=>loadJSON('/api/workspace/unread-from/'+path,{
      method:'POST',headers:{'Content-Type':'application/json'},cache:'no-store',signal,body:JSON.stringify(body)
    });
    apply.disabled=true;
    status.textContent='Проверяем состав переписки…';
    dialog.returnValue='';
    dialog.showModal();
    const closed=new Promise(resolve=>dialog.addEventListener('close',()=>{
      request.abort();
      resolve(dialog.returnValue==='apply');
    },{once:true}));
    try {
      await Promise.all([...pendingReads.values()].map(op=>op.promise));
      if (!valid() || !dialog.open || request.signal.aborted) return;
      const preview=await post('preview',scope,request.signal);
      if (!valid() || !dialog.open || request.signal.aborted) return;
      status.textContent='Писем: '+preview.count+'. Выбранное письмо и все более новые в этой переписке станут непрочитанными.'+
        (preview.partial || ctx.imap && ctx.partial ? ' История может быть неполной. Учитываются только найденные письма.' : '');
      apply.disabled=!preview.count;
      if (!await closed || !valid()) return;
      const result=await post('apply',{...scope,token:preview.token});
      if (valid()) showUnreadResult(ctx,result);
    } catch (error) {
      if (!valid() || error.name==='AbortError') return;
      const message=error.status===409 ? 'Переписка изменилась. Откройте её заново.' : 'Не удалось изменить отметки. Повторите попытку.';
      if (!request.signal.aborted && dialog.open) status.textContent=message;
      else showToast(message,'warning');
    }
  }

  // A peek reads just the row's anchor, without opening a tab, scheduling
  // a read receipt or touching the reader's active selection.
  async function peekRow(row, signal) {
    const thread = threads.find(t=>t.id===row.dataset.thread);
    if (!thread || inArchiveTrash() || outgoingFolder()) return;
    const owner = readerAccountContext;
    const {source,searchHit:hit} = thread;
    const liveUid = thread.archived===false && source;
    const id = thread.agentSource?.anchorId ?? thread.archiveAnchor;
    let message;
    if (liveUid || positiveMailId(id)) {
      const uid = hit?.uid || thread.representative?.uid || thread.unreadUid || thread.shownUid || Number(source?.uids.split(',').at(-1));
      message = await readExactLetter(liveUid ?
        {folder:source.path, uid_validity:source.uid_validity, uid} : {archive_id:id}, signal);
    } else {
      const rows = await loadJSON('/api/workspace/threads/'+encodeURIComponent(thread.legacyKey ?? thread.id)+
        '?archived='+thread.archived,{signal,cache:'no-store'});
      const item = thread.legacyAnchor ? rows.find(row => row.id === thread.legacyAnchor) : rows[0];
      if (!item) return;
      message = detailMessage(item,null,false);
    }
    if (owner!==readerAccountContext || signal.aborted) return;
    return {...commandContext(thread,[message],message),peek:true,owner};
  }

  function commandContext(thread, rows, selected) {
    const imap = thread.archived===false && !!thread.source;
    const waiting = Boolean(thread.loadingHistory || thread.groupPage?.cursor ||
      (representativeView?.thread===thread && (!representativeView.history || representativeView.historyVerificationFailed)));
    const messages = rows.map(m=>{
      // Large threads can have thousands of closed cards. Build sanitized
      // markup only for the chosen letter or when printing that card.
      let content;
      return {raw:m, sender:m.sender, date:m.date, to:m.to?.join(', '), cc:m.cc?.join(', '),
        linkable:m.hasArchiveSource && positiveMailId(m.attachmentEmailId),
        canUnread:imap ? !!m.readBinding && !waiting && !singleSearchResult(thread) : m.hasArchiveSource && positiveMailId(m.attachmentEmailId),
        get body() {
          if (m.bodyBinding) return null;
          if (!content) {
            content=document.createElement('div');
            content.className='letter';
            if (m.formatted) {
              content.innerHTML='<div class="mail-content" data-mail-content></div>';
              hydrateLetterBody(content,m);
            } else content.innerHTML=renderPlainHistory(splitReply(m.body || ''));
          }
          return content;
        }};
    });
    return {thread,owner:readerAccountContext,subject:thread.subject || selected.subject || 'Без темы',messages,
      selected:messages.find(m=>m.raw===selected) || messages[0],
      partial:Boolean(waiting || thread.partial || rows.some(m=>m.truncated)),waiting,imap};
  }

  function commandCurrent(card) {
    const t=current();
    if (!canViewMail() || !t?.messages?.length || inArchiveTrash() || outgoingFolder()) return;
    const rows=orderedMessages(t);
    const m=card && messageForCard(card) || rows.find(m=>mailSelectionKey(m)===mailViewing?.activeKey) || rows[0];
    return commandContext(t,rows,m);
  }

  function openCommandLetter(ctx, item) {
    if (ctx.owner!==readerAccountContext) return;
    if (ctx.peek) {
      const row=byId('rows').querySelector('[data-thread="'+CSS.escape(ctx.thread.id)+'"]');
      if (row && threads.some(t=>t.id===ctx.thread.id)) { row.click(); return; }
    } else if (current()===ctx.thread) {
      const card=[...byId('reader').querySelectorAll('[data-mail-index]')].find(el=>messageForCard(el)===item.raw);
      if (card) {
        showPane('reader');
        card.open=true;
        selectMailCard(card);
        explicitRead={thread:ctx.thread,message:item.raw};
        readOpenedMessage(ctx.thread,item.raw,card);
        card.scrollIntoView({block:'nearest'});
        return;
      }
    }
    showToast('Список обновился. Выберите письмо ещё раз.','warning');
  }

  async function printable(ctx, item, signal) {
    const thread=ctx.thread, owner=ctx.owner;
    const valid=()=>!signal.aborted && owner===readerAccountContext && !readerPageSuspended;
    // The reader is already paging through the group. Reuse those requests
    // and offer an explicit partial export if history could not be verified.
    if (!item && ctx.waiting) {
      const deadline=Date.now()+15000;
      while (valid() && thread===current() && Date.now()<deadline &&
             (thread.detailRequest || groupPageRequest?.thread===thread || representativeView?.historyRequest)) {
        await new Promise(resolve=>setTimeout(resolve,100));
      }
      if (thread.messages?.length) ctx=commandContext(thread,orderedMessages(thread),ctx.selected.raw);
    }
    const rows=(item ? [item] : ctx.messages).map(m=>m.raw);
    for (const [i,m] of rows.entries()) {
      if (!valid()) throw Error('Cancelled');
      if (m.bodyBinding) rows[i]=await readExactLetter({folder:m.reportedFolder,uid_validity:m.bodyEpoch,uid:m.bodyUid},signal);
    }
    if (!valid()) throw Error('Cancelled');
    return commandContext(thread,rows,rows[0]);
  }

  if (window.createMailCommands) {
    mailCommands=window.createMailCommands({
      current:commandCurrent, preview:peekRow, open:openCommandLetter, printable,
      link:(_,m)=>new URL('/mail/thread/'+m.raw.attachmentEmailId,location.origin).href,
      unread:unreadFromHere, toast:showToast, search:focusMailSearch,
      canManage:()=>Boolean(savedSearches && readerAccountContext),
      canSave:()=>Boolean(savedSearches && readerAccountContext && mailSearch?.params),
      manage:()=>savedSearches?.manage(),save:()=>savedSearches?.save(),
      items:()=>savedSearches?.items() || [], openSaved:id=>savedSearches?.open(id)
    });
    byId('mailCommandsOpen').hidden=false;
  }
  async function openArchiveSource({id,subject,sender,folder_path,agent_folder_id}) {
    if (byId('flagTasksOpen')?.getAttribute('aria-pressed')==='true') byId('flagTasksOpen').click();
    if (folder_path || agent_folder_id) {
      const owner=readerAccountContext;
      if (inArchiveTrash() || outgoingFolder()) await selectAgentFolder('inbox','tab');
      if (owner!==readerAccountContext || needsAccountCatalog || readerPageSuspended) return;
      const row=searchThread({archive_id:id,subject,sender,folder:folder_path||''},false,
        {scope:'folder',path:folder_path,agent_folder_id});
      row.id='project-entry-'+id;
      row.tabRoute=agent_folder_id ? {kind:'agent',source:'archive',folder:'',id,agent:agent_folder_id} :
        {kind:'folder',source:'archive',folder:folder_path,id};
      if (!conversationTabs?.open(row,{keep:true})) {
        conversationTabs?.detach();
        void openWorkspaceRow(row);
      }
    } else void openFlaggedMessage({archive_id:id,key:'library-'+id,subject,sender},false,true,'linked');
  }
  async function openDirectory(page,email) {
    const owner=readerAccountContext;
    try {
      const {createDirectory}=await import('/static/mail-directory.js?v=ce-070');
      if (readerPageSuspended || owner!==readerAccountContext) return;
      fileLibrary?.reset();
      directoryDesk??=createDirectory({
        icon,json:loadJSON,owner:()=>readerAccountContext,openMessage:openArchiveSource,openLibrary,
        active() {
          const t=current();
          if (!t || (!t.archived && !t.agentSource) || inArchiveTrash() || outgoingFolder() || readerPageSuspended) return;
          const id=t.agentSource?.anchorId ?? t.archiveAnchor;
          if (!positiveMailId(id)) return;
          return {id,subject:t.subject,folder_path:t.source?.path,agent_folder_id:t.agentSource?.folderId};
        }
      });
      directoryDesk.open(page,email);
    } catch {
      showToast('Не удалось открыть раздел. Обновите страницу.','error');
    }
  }
  function contactEmail(value) {
    return typeof value==='string' && (/<([^<>\s]+@[^<>\s]+)>$/.exec(value.trim())?.[1] ||
      (/^[^<>\s]+@[^<>\s]+$/.test(value.trim())?value.trim():null));
  }
  async function openLibrary(scope) {
    const owner=readerAccountContext;
    try {
      const {createLibrary}=await import('/static/mail-library.js?v=ce-080');
      if (readerPageSuspended || owner!==readerAccountContext) return;
      fileLibrary??=createLibrary({
        icon,json:loadJSON,previewBytes,askDocuments:mailAssistant.askDocuments,owner:()=>readerAccountContext,
        folders:()=>catalogItems.filter(f=>f.archive_ready).map(f=>f.path),
        openMessage:openArchiveSource, contactEmail, contact:email=>openDirectory('contacts',email)
      });
      if (!scope?.returnTo) directoryDesk?.reset();
      fileLibrary.open(scope);
    } catch {
      scope?.returnTo?.();
      showToast('Не удалось открыть библиотеку вложений. Обновите страницу.','error');
    }
  }
  {
    byId('mailContactsOpen').addEventListener('click',()=>openDirectory('contacts'));
    byId('mailProjectsOpen').addEventListener('click',()=>openDirectory('projects'));
    const libraryButton=byId('mailLibraryOpen');
    libraryButton.addEventListener('click',()=>openLibrary());
  }
  if (window.createThreadFiles) {
    window.createThreadFiles({
      icon, json:loadJSON, previewBytes, previewRaster, previewText, openLibrary,
      current:()=>!inArchiveTrash() && !readerPageSuspended ? current() : undefined,
      owner:()=>readerAccountContext, message:messageForCard, selectMailCard,
      liveAttachmentBindings, attachmentLocationKey, validAttachmentBinding,
      historyState:t=>{
        const state=representativeView;
        if (!state || state.thread!==t) return '';
        if (state.historyRequest) return 'loading';
        if (state.historyError || state.historyVerificationFailed) return 'retry';
        if (state.history?.snapshot) return 'snapshot';
        return state.history ? '' : 'loading';
      },
      verifyHistory:t=>{
        if (representativeView?.thread===t && current()===t) {
          return loadRepresentativeHistory(representativeView,{interactive:true});
        }
      },
      draft:mailCompose.enabled ? files=>mailCompose.newWithFiles(files) : null,
    });
  }
  if (personal && window.createFlagTasks && window.attachFlagTasks) {
    planner=window.createMailPlanner?.({json:loadJSON,toast:showToast,renderList,current,messageForCard,
      reload:()=>{if (serverFolder && !mailSearch && !inArchiveTrash()) void loadThreads(false,true);},
      repeat:(...args)=>mailCompose.remind?.(...args),tasks:()=>flagDesk?.refresh(true)});
    flagDesk=window.attachFlagTasks({planner,repeat:(...args)=>mailCompose.remind?.(...args),json:loadJSON,personal,loadLetter:loadTaskLetter,openMail:openFlaggedMessage,changed:applyTaskFlag});
  }
  const postUnread = (path, body, signal) => loadJSON('/api/workspace/unread-from/'+path,{
    method:'POST',headers:{'Content-Type':'application/json'},cache:'no-store',signal,body:JSON.stringify(body)
  });
  const pendingRowUnread = new Set();
  function rowUnreadAction(row) {
    const context=selectionContext(), key=row.primaryKey;
    if (!context || !row.source || row.source.path!==serverFolder.path || !key || !row.memberKeys?.includes(key) ||
        row.archived!==(currentReadSource()==='archive')) return;
    // The unread dot describes the group. Never infer the displayed letter from it.
    if (!row.archived && !row.shownUid && !row.representative?.uid && row.memberKeys.length!==1) return;
    const owner=readerAccountContext, operation=JSON.stringify([context,key]);
    return async item=>{
      if (pendingRowUnread.has(operation)) return;
      const currentRow=()=>threads.find(t=>t.id===item.id);
      const active=()=>owner===readerAccountContext && !readerPageSuspended && !needsAccountCatalog;
      const valid=()=>active() && context===selectionContext() && currentRow()?.primaryKey===key &&
        currentRow().memberKeys?.includes(key);
      const stale=()=>showToast('Ветка изменилась. Выберите письмо снова.','warning');
      if (!valid()) return stale();
      pendingRowUnread.add(operation);
      try {
        await Promise.all([...pendingReads.values()].map(op=>op.promise));
        if (!valid()) return stale();
        let scope;
        if (item.archived) {
          scope={single:true,archive_id:item.archiveAnchor,folder_path:item.source.path};
        } else {
          const rep=item.representative;
          let binding=rep && (!item.shownUid || rep.uid===item.shownUid) && rep.readBinding;
          if (!binding) {
            const members=await selection.members(item);
            binding=members.find(m=>m.here && m.key===key)?.target.read_binding;
          }
          if (!binding || !valid()) return stale();
          scope={single:true,read_bindings:[binding]};
        }
        const preview=await postUnread('preview',scope);
        if (!valid() || !preview.token || preview.count!==1 || preview.partial) return stale();
        const result=await postUnread('apply',{...scope,token:preview.token});
        if (!active()) return;
        if (result.count!==1 || result.imap_failed) {
          return showToast('Не удалось отметить письмо непрочитанным. IMAP не подтвердил изменение.','warning');
        }
        showUnreadResult({thread:context===selectionContext() ? currentRow() : item},result);
      } catch (error) {
        if (active()) {
          if (error.status===409) stale();
          else showToast('Не удалось отметить письмо непрочитанным. Обновите папку и повторите попытку.','warning');
        }
      } finally {
        pendingRowUnread.delete(operation);
      }
    };
  }
  function showUnreadResult(ctx,result) {
    const ids=new Set(result.archive_ids);
    const locations=new Set(result.locations.map(locationImageKey));
    const copies=new Set(result.archive_copies?.map(c=>archiveReadKey(c.archive_id,c.folder)));
    const affected=(id,path)=>ids.has(id) && (!copies.size || !path || copies.has(archiveReadKey(id,path)));
    for (const key of copies) { savedReads.delete(key); failedReads.delete(key); }
    for (const location of locations) { savedReads.delete('imap:'+location); failedReads.delete('imap:'+location); }
    readRevision++;
    if (explicitRead?.thread===ctx.thread) explicitRead=undefined;
    for (const t of new Set([...threads,current(),ctx.thread])) {
      if (!t) continue;
      for (const m of t.messages || []) {
        if (t.source && t.archived===false ? !locations.has(m.bodyLocation) :
            !affected(m.attachmentEmailId,m.reportedFolder)) continue;
        const key=operationKey(t,m);
        savedReads.delete(key);
        failedReads.delete(key);
        m.readSyncPending=false;
        m.unread=true;
        if (m.folderAnchor) delete t.searchReceipt;
      }
      if (t.messages?.length) updateThreadUnread(t);
      const hit=t.searchHit;
      if (hit && (affected(hit.archive_id,hit.folder) || locations.has(locationImageKey(hit)))) {
        hit.unread=t.unread=true;
        delete t.searchReceipt;
      }
      if (!hit && t.archived===false && t.source?.uids && t.source.uids.split(',').some(uid=>
          locations.has(imapMailImageKey(t.source.path,t.source.uid_validity,Number(uid))))) t.unread=true;
      if (!hit && t.archived && t.source) {
        const local=(t.localArchiveIds || [t.archiveAnchor]).filter(id=>affected(id,t.source.path));
        if (local.length) {
          t.unread=true;
          for (const id of local) savedReads.delete(archiveReadKey(id,t.source.path));
          if (t.unreadArchiveIds) t.unreadArchiveIds=[...new Set([...t.unreadArchiveIds,...local])];
        }
      }
    }
    evictReaderHistory();
    conversationTabs?.forgetReaders();
    if (!inArchiveTrash()) {
      renderList();
      if (current()?.messages) renderReader({keepScroll:true});
    }
    void loadFolderCatalog();
    flagDesk?.refresh(true);
    showToast('Отмечено непрочитанными: '+result.count+
      (result.imap_failed ? '. Сервер не подтвердил: '+result.imap_failed : ''),result.imap_failed?'warning':'success');
  }

  if (window.createMailTabs && window.createMailTabsView) {
    conversationTabs = window.createMailTabs({
      move:(item,execute=false)=>{
        const row=byId('rows').querySelector('[data-thread="'+CSS.escape(item.id)+'"]');
        const anchor=availableMoveAnchor(row);
        if (anchor && execute) openMoveDialog(anchor,row);
        return Boolean(anchor);
      },
      icon, current, held:(...args)=>selection?.held(...args), deepLink:!!linkedId, capture:captureTab, open:activateTab,
      peek:mailCommands && (t=>{
        const row=byId('rows').querySelector('[data-thread="'+CSS.escape(t.id)+'"]');
        if (row) mailCommands.peek(row);
      }),
      planner,rename:personal?.rename, personalTitle:personal?.tabTitle,
      unread:rowUnreadAction, trash:rowTrashAction,
      find:id=>id && threads.find(t=>t.id===id), list:()=>renderList(), empty:clearTabReader,
      compose:()=>document.querySelector('[data-new-mail]')?.click(),
      search:title=>{
        const search = byId('search');
        search.value = title.slice(0,200);
        search.focus();
        startSearch(true);
      }
    });
  }

  function startWorkspace() {
    byId('menuRefresh').hidden = false;
    byId('newFolder').hidden = false;
    byId('refreshCatalog').hidden = false;
    byId('refreshCatalog').append(byId('modeBadge'));
    byId('serverFolders').hidden = false;
    byId('agentFolders').hidden = false;
    loadAgentFolders();
    listStatus = 'loading';
    renderList();
    renderReader();
    let syncing = false, pending = false, settling, events, revisionRequest;
    let observedRevision, displayedRevision;
    let eventSequence = 0;
    async function reconcile() {
      if (readerPageSuspended) return;
      flagDesk?.refresh();
      refreshImportant(true);
      pending = true;
      if (syncing) return;
      syncing = true;
      reconcilingBodyViewing = mailViewing;
      try {
        do {
          pending = false;
          const prior = listRequest;
          const readerGeneration = historyGeneration;
          const revision = observedRevision;
          const catalogReady = await loadFolderCatalog(false, readerGeneration);
          if (catalogReady === false) continue;
          if (readerGeneration === historyGeneration && prior === listRequest) {
            if (!['loading', 'more'].includes(listStatus)) {
              const result = await loadThreads(false, true, {readerGeneration});
              if (browsingFolder() && representativeView && currentRepresentative(representativeView)) {
                void openLiveThread(heldReader.thread,{quiet:true,readerGeneration});
              }
              // An event can arrive during an append, a folder switch or a
              // failed read. Only acknowledge the revision we actually drew.
              if (catalogReady && readerGeneration === historyGeneration && !listStatus &&
                  (result === 'ok' || result === undefined)) displayedRevision = revision;
            } else if (representativeView && currentRepresentative(representativeView)) {
              // A visible list append already owns the list request. The exact
              // card context still validates an independent history read.
              void openLiveThread(representativeView.thread, {quiet: true, readerGeneration});
            }
          }
        } while (pending && !readerPageSuspended);
      } finally {
        syncing = false;
        reconcilingBodyViewing = undefined;
        syncMailBodyCards();
      }
    }
    if (linkedId) {
      showPane('reader');
      void loadThreads();
    }
    function connectEvents() {
      if (readerPageSuspended || events || !window.EventSource) return;
      events = new EventSource('/api/workspace/events');
      events.addEventListener('error', () => {
        if (readerHistoryDisconnected) return;
        readerHistoryDisconnected = true;
        clearTimeout(settling);
        onRepresentativeSync();
        syncMailBodyCards();
      });
      events.addEventListener('sync', event => {
        eventSequence++;
        let revision;
        try { revision = JSON.parse(event.data).revision; } catch { /* Older streams send an empty notification. */ }
        observedRevision = typeof revision === 'string' ? revision : undefined;
        readerHistoryDisconnected = false;
        onRepresentativeSync();
        reconcile();
        // Rules may move the message just after EXISTS. Reconcile once after the burst.
        clearTimeout(settling);
        settling = setTimeout(reconcile, 2000);
      });
    }

    async function checkRevision() {
      if (document.hidden || readerPageSuspended || revisionRequest) return;
      const request = revisionRequest = new AbortController();
      const sequence = eventSequence;
      const timeout = setTimeout(() => request.abort(), 10000);
      try {
        const {revision} = await loadJSON('/api/workspace/events/revision', {signal: request.signal, cache: 'no-store'});
        if (sequence !== eventSequence || request.signal.aborted || readerPageSuspended || document.hidden ||
            typeof revision !== 'string' || revision === displayedRevision) return;
        if (revision !== observedRevision) {
          observedRevision = revision;
          onRepresentativeSync();
        }
        // A live EventSource can be silent even after the archive changes.
        // A missed revision uses the same guarded refresh as a push event.
        void reconcile();
      } catch (error) {
        if (error.status === 401 || error.status === 403) invalidateCatalogAccount('Нет доступа к письмам.');
      } finally {
        clearTimeout(timeout);
        if (revisionRequest === request) revisionRequest = undefined;
      }
    }
    loadFolderCatalog(!linkedId).finally(connectEvents);
    setInterval(checkRevision, 30000);
    window.addEventListener('online', checkRevision);
    document.addEventListener('visibilitychange', checkRevision);
    window.addEventListener('pagehide', () => {
      mailCommands?.clear();
      byId('unreadFromDialog').close();
      savedSearches?.reset();
      clearTimeout(settling);
      revisionRequest?.abort();
      revisionRequest = undefined;
      events?.close();
      events = undefined;
    });
    window.addEventListener('pageshow', event => {
      if (event.persisted) { savedSearches?.account(readerAccountContext); connectEvents(); }
    });
  }
  startWorkspace();
