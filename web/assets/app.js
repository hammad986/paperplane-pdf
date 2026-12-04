// ======================================================================
// Paperplane PDF Platform  -  Next-Gen Enterprise Studio Controller
// ======================================================================

const bootstrap = JSON.parse(document.getElementById('paperplane-bootstrap')?.textContent || '{}');
const state = {
  operations: bootstrap.operations || {},
  operation: 'merge',
  category: 'Organize',
  files: [],
  user: null,
  planLimits: {
    free_operations_per_day: 10,
    ai_document_page_limit: 120,
    ai_chat_question_max_chars: 4000,
    guest_max_file_size_mb: 50,
    // Signed-in Free has no plan-specific cap; the platform ceiling is the
    // hard maximum used when server-provided limits are not yet available.
    free_max_file_size_mb: 500,
    exam_pass_max_file_size_mb: 500,
    pro_max_file_size_mb: 500,
    platform_max_file_size_mb: 500,
    max_batch_files: 10,
    ...bootstrap.planLimits
  },
  clientSideMode: false,
  serverFallbackForCurrentRun: false,
  activeView: 'home', // 'home', 'tool-desk', 'desk', 'studio', 'ai'
  activeToolResult: null,
  
  // PDF Studio Engine State
  studio: {
    pdfDoc: null,
    currentPage: 1,
    scale: 1.0,
    totalCount: 0,
    srcFile: null,
    currentPassword: '',
    isLoading: false,
    pageObserver: null,
    pageRenderTasks: new Map(),
    pageRenderQueues: new Map(),
    renderedPages: new Set(),
    renderSession: null,
    renderWorkerDisabled: false,
    renderWorkerFailure: '',
    canvasAreaWidth: 0,
    activeTool: 'pan', // 'pan', 'draw', 'highlight', 'text', 'redact'
    isDrawing: false,
    annotations: [], // array of draw paths and stamps per page
    drawContext: null
  },
  aiConversation: [],
  aiContextPage: 1
};

const CLIENT_SIDE_SUPPORTED_OPERATIONS = new Set(['merge', 'split', 'remove', 'rotate', 'organize', 'scan_pdf', 'jpg_to_pdf', 'pdf_to_jpg', 'grayscale', 'forms', 'flatten', 'metadata', 'pdf_to_text', 'pdf_to_markdown', 'pdf_to_word', 'page_numbers', 'crop', 'watermark', 'edit', 'sign', 'compare', 'annotate']);
const CLIENT_SIDE_IMAGE_OPERATIONS = new Set(['photo_compress', 'photo_resize', 'photo_merge', 'photo_resizer']);
const SERVER_DEFAULT_OPERATIONS = new Set(['pdf_to_word']);
const PROCESSING_MODE_KEY = 'paperplane-pdf-processing-mode';
const LOCAL_WORD_OPTIN_KEY = 'paperplane-local-word-optin';

function withBrowserTimeout(promise, ms = 15000, message = 'Browser operation timed out after 15s. Choose Server Processing to continue.') {
  let timerId = null;
  return Promise.race([
    Promise.resolve(promise).finally(() => { if (timerId) clearTimeout(timerId); }),
    new Promise((_, reject) => {
      timerId = setTimeout(() => reject(new Error(message)), ms);
    }),
  ]);
}

let _recentQuotaCheck = { ts: 0, scope: '', result: null };
async function checkDailyQuotaBeforeUpload(signal) {
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return { allowed: true };
  const scope = typeof localWorkScope === 'function' ? localWorkScope() : 'guest';
  if (_recentQuotaCheck.result && _recentQuotaCheck.scope === scope && Date.now() - _recentQuotaCheck.ts < 1500) {
    return _recentQuotaCheck.result;
  }
  try {
    const resp = await paperplaneNativeFetch('/api/quota/check', {
      credentials: 'same-origin',
      cache: 'no-store',
      signal,
    });
    if (!resp.ok) return { allowed: true };
    const info = await resp.json();
    if (info && info.tier) {
      updateBillingUI({ ...(state.billing || {}), ...info });
    }
    if (info && Number.isFinite(Number(info.usage_today))) {
      broadcastQuotaOperationsToday(info.usage_today, { emitStorage: false });
    }
    const normalized = info || { allowed: true };
    _recentQuotaCheck = { ts: Date.now(), scope, result: normalized };
    return normalized;
  } catch (err) {
    if (err?.name === 'AbortError') throw err;
    return { allowed: true };
  }
}
const MAX_PHOTO_BATCH = 12;
const externalSdkPromises = new Map();
function loadExternalSdk(src, isReady, timeoutMs = 15000) {
  if (isReady()) return Promise.resolve();
  if (externalSdkPromises.has(src)) return externalSdkPromises.get(src);
  const script = document.createElement('script');
  script.src = src;
  script.async = true;
  const pending = new Promise((resolve, reject) => {
    let settled = false;
    const finish = error => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      script.onload = null;
      script.onerror = null;
      if (error) { script.remove(); reject(error); }
      else if (isReady()) resolve();
      else { script.remove(); reject(new Error('The external service SDK loaded without its expected interface.')); }
    };
    const timeout = setTimeout(() => finish(new Error('The external service SDK timed out.')), timeoutMs);
    script.onload = () => finish();
    script.onerror = () => finish(new Error('The external service SDK could not be loaded.'));
    document.head.appendChild(script);
  }).catch(error => {
    externalSdkPromises.delete(src);
    throw error;
  });
  externalSdkPromises.set(src, pending);
  return pending;
}

let preferLocalProcessing = true;
let activeLocalRequest = null;
let localProgressDisplayToken = null;
try { preferLocalProcessing = localStorage.getItem(PROCESSING_MODE_KEY) !== 'server'; } catch { /* Storage may be disabled. */ }

let generatedControlId = 0;
function addMissingControlLabel(control) {
  if (!(control instanceof Element) || !control.matches('input, select, textarea')) return;
  if (control.type === 'hidden' || control.closest('label') || control.labels?.length) return;
  if (!control.id) control.id = `paperplane-control-${++generatedControlId}`;
  const label = document.createElement('label');
  label.className = 'sr-only';
  label.htmlFor = control.id;
  label.textContent = control.getAttribute('aria-label') || control.title || control.placeholder || control.name || control.id.replace(/[-_]/g, ' ');
  control.parentElement?.insertBefore(label, control);
}

function addMissingControlLabels(root) {
  if (root instanceof Element) addMissingControlLabel(root);
  if (root.querySelectorAll) root.querySelectorAll('input, select, textarea').forEach(addMissingControlLabel);
}

function yieldToBrowser(callback, background = false) {
  if (background && 'scheduler' in window && 'postTask' in window.scheduler) {
    window.scheduler.postTask(callback, { priority: 'background' }).catch(() => window.setTimeout(callback, 0));
  } else if ('scheduler' in window && 'yield' in window.scheduler) {
    window.scheduler.yield().then(callback, () => window.setTimeout(callback, 0));
  } else {
    window.setTimeout(callback, 0);
  }
}

function scheduleInitialControlLabels() {
  const start = () => {
    const controls = document.querySelectorAll('input, select, textarea');
    let index = 0;
    const processBatch = () => {
      const deadline = performance.now() + 8;
      while (index < controls.length && performance.now() < deadline) {
        addMissingControlLabel(controls[index++]);
      }
      if (index < controls.length) yieldToBrowser(processBatch);
    };
    yieldToBrowser(processBatch, true);
  };
  if ('requestIdleCallback' in window) window.requestIdleCallback(start, { timeout: 1200 });
  else window.setTimeout(start, 0);
}

scheduleInitialControlLabels();
new MutationObserver(records => {
  records.forEach(record => record.addedNodes.forEach(node => {
    if (node.nodeType === Node.ELEMENT_NODE) addMissingControlLabels(node);
  }));
}).observe(document.body, { childList: true, subtree: true });

// Tool-session values remain in memory while navigating. The two active
// workspaces may also save their source PDF and lightweight state in this
// browser's IndexedDB; the clear controls remove those local records.
const toolSessionCache = new Map();
let workspaceNavigationVersion = 0;
let localWorkDbPromise = null;
let pendingStudioRestore = null;
let studioPositionSaveTimer = null;
let studioPageJumpLockUntil = 0;
let studioWorkspaceEpoch = 0;
let studioRestorePending = false;
let studioRestorePromise = null;
let aiWorkspaceRestored = false;
let aiWorkspaceRestorePromise = null;
let aiWorkspaceEpoch = 0;
const LOCAL_WORK_ACCOUNT_SCOPE_KEY = 'paperplane-local-work-account-id';

function openLocalWorkDb() {
  if (!('indexedDB' in window)) return Promise.reject(new Error('Local browser storage is unavailable.'));
  if (!localWorkDbPromise) {
    const pending = new Promise((resolve, reject) => {
      const request = indexedDB.open('paperplane-local-work', 1);
      request.onupgradeneeded = () => {
        if (!request.result.objectStoreNames.contains('work')) request.result.createObjectStore('work');
      };
      request.onsuccess = () => {
        const db = request.result;
        const resetCachedHandle = () => {
          if (localWorkDbPromise === pending) localWorkDbPromise = null;
        };
        db.onversionchange = () => {
          resetCachedHandle();
          db.close();
        };
        db.onclose = resetCachedHandle;
        resolve(db);
      };
      request.onerror = () => reject(request.error || new Error('Could not open local browser storage.'));
      request.onblocked = () => reject(new Error('Local browser storage is busy in another tab.'));
    });
    localWorkDbPromise = pending.catch(error => {
      if (localWorkDbPromise === retryable) localWorkDbPromise = null;
      throw error;
    });
    const retryable = localWorkDbPromise;
  }
  return localWorkDbPromise;
}

function localWorkScope() {
  let cachedUserId = '';
  try { cachedUserId = sessionStorage.getItem(LOCAL_WORK_ACCOUNT_SCOPE_KEY) || ''; } catch { /* storage may be disabled */ }
  const userId = String(state.user?.user_id || cachedUserId).trim();
  return userId ? `account:${userId}` : 'guest';
}

function persistLocalWorkScope(userId) {
  try {
    if (userId) sessionStorage.setItem(LOCAL_WORK_ACCOUNT_SCOPE_KEY, String(userId));
    else sessionStorage.removeItem(LOCAL_WORK_ACCOUNT_SCOPE_KEY);
  } catch { /* session storage may be disabled */ }
}

let hasInitializedTabAuth = false;
let boundTabUserId = '';
let isVerifyingBillingReturn = false;

async function setAuthenticatedWorkspaceUser(data, { explicitAuthTransition = false, fromOtherTab = false } = {}) {
  let cachedUserId = '';
  try { cachedUserId = sessionStorage.getItem(LOCAL_WORK_ACCOUNT_SCOPE_KEY) || ''; } catch { /* storage may be disabled */ }
  const previousUserId = String(boundTabUserId || state.user?.user_id || cachedUserId).trim();
  const nextUserId = data?.authenticated ? String(data.user_id || '').trim() : '';
  const unexpectedChange = hasInitializedTabAuth && !explicitAuthTransition && Boolean(previousUserId) && previousUserId !== nextUserId;
  if (unexpectedChange || (previousUserId && previousUserId !== nextUserId)) {
    try { activeDeskAiController?.abort(); } catch {}
    try { summaryRequestController?.abort(); } catch {}
    try { activeAIChatController?.abort(); } catch {}
    aiWorkspaceEpoch += 1;
    await unloadStudioPdf();
    state.files = [];
    for (const session of toolSessionCache.values()) {
      if (session.result?.downloadUrl?.startsWith('blob:')) URL.revokeObjectURL(session.result.downloadUrl);
    }
    toolSessionCache.clear();
    clearResultPanel();
    renderFiles();
    state.aiConversation = [];
    aiWorkspaceRestored = false;
    aiWorkspaceRestorePromise = null;
    renderAiConversation([]);
    if (unexpectedChange || (fromOtherTab && previousUserId !== nextUserId)) {
      showToast(
        nextUserId
          ? 'Account session changed in another tab. Active tasks were stopped to keep accounts separated.'
          : 'Signed out in another tab. Active workspace state was cleared.',
        'warning',
        8000
      );
    }
  }
  hasInitializedTabAuth = true;
  boundTabUserId = nextUserId;
  state.user = data?.authenticated ? data : null;
  persistLocalWorkScope(nextUserId || null);
  document.dispatchEvent(new CustomEvent('paperplane:auth-changed', { detail: { userId: nextUserId || null } }));
}

function localWorkStoreKey(key, scope = localWorkScope()) {
  return `${scope}:${key}`;
}

function studioPositionSessionKey() {
  return `paperplane-studio-position:${localWorkScope()}`;
}

function studioUnsavedSessionKey() {
  return `paperplane-studio-unsaved:${localWorkScope()}`;
}

function studioEditsSessionKey() {
  return `paperplane-studio-edits:${localWorkScope()}`;
}

function localWorkSessionKey(key) {
  return `${key}:${localWorkScope()}`;
}

async function readLocalWork(key) {
  const scopedKey = localWorkStoreKey(key);
  const db = await openLocalWorkDb();
  return new Promise((resolve, reject) => {
    const request = db.transaction('work', 'readonly').objectStore('work').get(scopedKey);
    request.onsuccess = () => resolve(request.result ?? null);
    request.onerror = () => reject(request.error || new Error('Could not read saved work.'));
  });
}

window.isPaperplanePaidAccount = () => Boolean(
  (typeof isPaidTierData === 'function' && (isPaidTierData(state.user) || isPaidTierData(state.billing)))
);
window.getPaperplaneExpectedUserId = () => String(state.user?.user_id || '').trim();

function isQuotaStorageError(error) {
  const name = String(error?.name || '');
  const message = String(error?.message || '');
  return (
    name === 'QuotaExceededError'
    || name === 'InvalidStateError'
    || name === 'AbortError'
    || name === 'TransactionInactiveError'
    || name === 'DataCloneError'
    || name === 'SecurityError'
    || name === 'NotAllowedError'
    || name === 'UnknownError'
    || /quota|closing|closed|backing store|serialized|internal error|storage/i.test(message)
  );
}

async function writeLocalWorkOnce(scopedKey, normalizedValue) {
  const db = await openLocalWorkDb();
  return new Promise((resolve, reject) => {
    let tx;
    try {
      tx = db.transaction('work', 'readwrite');
    } catch (err) {
      reject(err);
      return;
    }
    tx.objectStore('work').put(normalizedValue, scopedKey);
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error || new Error('Could not save work in this browser.'));
    tx.onabort = () => reject(tx.error || new Error('Saving work was interrupted.'));
  });
}

async function writeLocalWork(key, value) {
  const scopedKey = localWorkStoreKey(key);
  let normalizedValue = value;
  if (normalizedValue && typeof normalizedValue === 'object' && normalizedValue.blob instanceof Blob && !(normalizedValue.bytes instanceof ArrayBuffer)) {
    try {
      const buf = await normalizedValue.blob.arrayBuffer();
      normalizedValue = {
        bytes: buf,
        name: normalizedValue.name || normalizedValue.blob.name || 'document.pdf',
        type: normalizedValue.type || normalizedValue.blob.type || 'application/pdf',
        lastModified: Number.isFinite(Number(normalizedValue.lastModified)) ? Number(normalizedValue.lastModified) : Date.now(),
      };
    } catch { /* fall back to original record */ }
  }
  try {
    return await writeLocalWorkOnce(scopedKey, normalizedValue);
  } catch (err) {
    const errName = String(err?.name || '');
    const errMsg = String(err?.message || '');
    if (['InvalidStateError', 'AbortError', 'TransactionInactiveError', 'UnknownError'].includes(errName) || /closing|closed|inactive/i.test(errMsg)) {
      localWorkDbPromise = null;
      return writeLocalWorkOnce(scopedKey, normalizedValue);
    }
    throw err;
  }
}

async function removeLocalWork(...keys) {
  const scope = localWorkScope();
  const db = await openLocalWorkDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('work', 'readwrite');
    const store = tx.objectStore('work');
    keys.forEach(key => {
      store.delete(localWorkStoreKey(key, scope));
      store.delete(key); // Remove pre-account-scope records from the older global store.
    });
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error || new Error('Could not clear saved work.'));
    tx.onabort = () => reject(tx.error || new Error('Clearing saved work was interrupted.'));
  });
}

async function clearLocalWorkStore() {
  const prefix = `${localWorkScope()}:`;
  const db = await openLocalWorkDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('work', 'readwrite');
    const store = tx.objectStore('work');
    const legacyWorkspaceKeys = new Set(['studio-pdf', 'studio-position', 'studio-edits', 'ai-pdf', 'ai-conversation']);
    const request = store.getAllKeys();
    request.onsuccess = () => {
      request.result.forEach(key => {
        if (typeof key === 'string' && (key.startsWith(prefix) || legacyWorkspaceKeys.has(key))) store.delete(key);
      });
    };
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error || new Error('Could not clear saved browser workspace data.'));
    tx.onabort = () => reject(tx.error || new Error('Clearing saved browser workspace data was interrupted.'));
  });
}

function localPdfRecord(file) {
  const lm = Number(file?.lastModified);
  return {
    blob: file,
    name: file.name || 'document.pdf',
    type: file.type || 'application/pdf',
    lastModified: Number.isFinite(lm) ? lm : Date.now()
  };
}

function studioSourceIdentity(file) {
  const lm = Number(file?.lastModified);
  return {
    name: String(file?.name || 'document.pdf'),
    size: Number(file?.size) || 0,
    lastModified: Number.isFinite(lm) ? lm : 0,
  };
}

function buildSerializedStudioEditsRecord() {
  const editor = window.PaperplaneEditor;
  const source = editor?.editorState?.sourceFile;
  if (!source || !(source instanceof Blob)) return null;
  const objects = editor.editorState.serialize().map(object => {
    const clean = { ...object };
    delete clean._imgEl;
    return clean;
  });
  return {
    version: 1,
    source: studioSourceIdentity(source),
    objects,
    updatedAt: Date.now(),
  };
}

function mirrorStudioEditsRecordToSession(record) {
  try {
    const key = studioEditsSessionKey();
    if (!record) {
      sessionStorage.removeItem(key);
      return;
    }
    const serialized = JSON.stringify(record);
    if (serialized.length <= 262144) sessionStorage.setItem(key, serialized);
  } catch { /* sessionStorage may be disabled or full */ }
}

function studioEditRecordMatchesFile(record, file) {
  const saved = record?.source;
  const current = studioSourceIdentity(file);
  return record?.version === 1 && saved?.name === current.name
    && saved?.size === current.size && saved?.lastModified === current.lastModified
    && Array.isArray(record.objects);
}

let studioEditPersistTimer = null;
let studioEditFlushInFlight = null;
async function flushStudioEditsToLocal({ suppressWarning = false, record: providedRecord = null } = {}) {
  clearTimeout(studioEditPersistTimer);
  studioEditPersistTimer = null;
  const record = providedRecord || buildSerializedStudioEditsRecord();
  if (!record) return false;
  mirrorStudioEditsRecordToSession(record);
  const writePromise = writeLocalWork('studio-edits', record);
  studioEditFlushInFlight = writePromise;
  try {
    await writePromise;
    return true;
  } catch (error) {
    if (!suppressWarning && !isQuotaStorageError(error)) {
      console.warn('Paperplane could not save Studio annotations locally:', error);
    } else if (error?.name === 'QuotaExceededError' && !suppressWarning) {
      showToast('Browser storage quota is full for offline backups. Export the PDF before closing this tab.', 'warning', 7000);
    }
    return false;
  } finally {
    if (studioEditFlushInFlight === writePromise) studioEditFlushInFlight = null;
  }
}

window.persistPaperplaneStudioEdits = ({ immediate = false, suppressWarning = false } = {}) => {
  clearTimeout(studioEditPersistTimer);
  const record = buildSerializedStudioEditsRecord();
  if (record) mirrorStudioEditsRecordToSession(record);
  if (immediate) {
    return flushStudioEditsToLocal({ suppressWarning, record });
  }
  studioEditPersistTimer = setTimeout(() => {
    void flushStudioEditsToLocal({ suppressWarning });
  }, 120);
  return Promise.resolve(false);
};

window.clearPaperplaneStudioUnsavedState = async () => {
  clearTimeout(studioEditPersistTimer);
  studioEditPersistTimer = null;
  if (studioEditFlushInFlight) {
    try { await studioEditFlushInFlight; } catch { /* ignore in-flight storage errors */ }
  }
  try { sessionStorage.removeItem(studioEditsSessionKey()); } catch { /* ignore */ }
  try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* ignore */ }
  const srcFile = state.studio.srcFile;
  try {
    await writeLocalWork('studio-edits', {
      version: 1,
      source: srcFile ? studioSourceIdentity(srcFile) : null,
      objects: [],
      updatedAt: Date.now(),
    });
  } catch { /* ignore storage errors */ }
};

function fileFromLocalRecord(record) {
  const payload = record?.bytes || record?.blob;
  if (!payload) return null;
  const lm = Number(record?.lastModified);
  return new File([payload], record.name || 'document.pdf', {
    type: record.type || 'application/pdf',
    lastModified: Number.isFinite(lm) ? lm : 0
  });
}

function saveStudioPagePosition() {
  if (!state.studio.pdfDoc) return;
  const position = { page: state.studio.currentPage };
  try { sessionStorage.setItem(studioPositionSessionKey(), JSON.stringify(position)); } catch { /* IndexedDB remains the durable store. */ }
  clearTimeout(studioPositionSaveTimer);
  studioPositionSaveTimer = setTimeout(() => {
    writeLocalWork('studio-position', position).catch(error => {
      console.warn('Paperplane could not save the Studio page position:', error);
    });
  }, 180);
}

function persistAiConversation() {
  writeLocalWork('ai-conversation', state.aiConversation).catch(error => {
    console.warn('Paperplane could not save AI chat locally:', error);
  });
}

function addAiConversationTurn(question, answer, citations = []) {
  state.aiConversation.push({ role: 'user', text: question });
  state.aiConversation.push({ role: 'assistant', text: answer, citations });
  persistAiConversation();
}

window.confirmAction = async function confirmAction(message, { confirmLabel = 'Continue', danger = false } = {}) {
  if (!('HTMLDialogElement' in window) || typeof HTMLDialogElement.prototype.showModal !== 'function') {
    return window.confirm(message);
  }
  const dialog = document.createElement('dialog');
  dialog.className = 'app-confirm-dialog';
  dialog.setAttribute('aria-labelledby', 'app-confirm-title');
  const title = document.createElement('h2');
  title.id = 'app-confirm-title';
  title.textContent = 'Please confirm';
  const copy = document.createElement('p');
  copy.textContent = message;
  const actions = document.createElement('div');
  actions.className = 'app-confirm-actions';
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.className = 'app-confirm-cancel';
  cancel.textContent = 'Cancel';
  const approve = document.createElement('button');
  approve.type = 'button';
  approve.className = danger ? 'app-confirm-accept danger' : 'app-confirm-accept';
  approve.textContent = confirmLabel;
  actions.append(cancel, approve);
  dialog.append(title, copy, actions);
  document.body.append(dialog);
  return new Promise(resolve => {
    const finish = value => {
      if (dialog.open) dialog.close();
      dialog.remove();
      resolve(value);
    };
    cancel.addEventListener('click', () => finish(false), { once: true });
    approve.addEventListener('click', () => finish(true), { once: true });
    dialog.addEventListener('cancel', event => { event.preventDefault(); finish(false); }, { once: true });
    dialog.showModal();
    cancel.focus();
  });
};

async function restoreAiWorkspace() {
  if (aiWorkspaceRestored) return false;
  if (aiWorkspaceRestorePromise) return aiWorkspaceRestorePromise;
  const restoreEpoch = aiWorkspaceEpoch;
  aiWorkspaceRestorePromise = (async () => {
  try {
    const [savedFile, savedMessages] = await Promise.all([
      readLocalWork('ai-pdf'),
      readLocalWork('ai-conversation')
    ]);
    if (restoreEpoch !== aiWorkspaceEpoch) return false;
    const savedChat = Array.isArray(savedMessages) ? savedMessages : [];
    const file = fileFromLocalRecord(savedFile);
    const restoredBanner = $('#ai-restored-banner');
    const restoredText = $('#ai-restored-text');
    const resumeBtn = $('#ai-restored-resume-btn');
    if (state.files.length || state.aiConversation.length) {
      if (restoredBanner) restoredBanner.hidden = true;
      aiWorkspaceRestored = true;
      return false;
    }
    if (restoredBanner && (file || savedChat.length)) {
      if (restoredText) {
        restoredText.textContent = file
          ? `Previous AI session saved locally: ${file.name}`
          : 'Previous AI chat saved locally.';
      }
      if (resumeBtn) {
        resumeBtn.hidden = false;
        resumeBtn.onclick = () => {
          if (file) {
            state.files = [file];
            state.filesOrigin = 'ai';
          }
          state.aiConversation = Array.isArray(savedChat) ? [...savedChat] : [];
          updateAiDocBar();
          renderAiConversation(state.aiConversation);
          const emptyEl = $('#ai-empty-state');
          if (emptyEl) emptyEl.hidden = Boolean(state.files.length || state.aiConversation.length);
          const chatBox = $('#chat-messages');
          if (chatBox) requestAnimationFrame(() => { chatBox.scrollTop = chatBox.scrollHeight; });
          rememberLocalWork(file?.name || 'AI chat', 'ai');
          resumeBtn.hidden = true;
          restoredBanner.hidden = true;
          showToast(file ? `Restored ${file.name} and your AI session.` : 'Restored your previous AI conversation.', 'success');
        };
      }
      restoredBanner.hidden = false;
    } else if (restoredBanner) {
      restoredBanner.hidden = true;
    }
    updateAiDocBar();
    renderAiConversation(state.aiConversation);
    aiWorkspaceRestored = true;
    return Boolean(file || savedChat.length);
  } catch (error) {
    console.warn('Paperplane could not restore AI work from this browser:', error);
    if (restoreEpoch === aiWorkspaceEpoch) aiWorkspaceRestored = true;
    return false;
  }
  })();
  return aiWorkspaceRestorePromise;
}

async function restoreStudioWorkspace() {
  if (state.studio.pdfDoc || state.studio.isLoading) return false;
  if (studioRestorePromise) return studioRestorePromise;
  studioRestorePending = true;
  showStudioLoading('Checking for saved PDF...');
  const restoreEpoch = studioWorkspaceEpoch;
  studioRestorePromise = (async () => {
    try {
      let hadUnsavedFlag = false;
      try {
        hadUnsavedFlag = sessionStorage.getItem(studioUnsavedSessionKey()) === '1';
      } catch { /* Storage may be unavailable. */ }
      let saved = pendingStudioRestore;
      if (!saved) {
        try {
          const [file, position, edits] = await Promise.all([
            readLocalWork('studio-pdf'), readLocalWork('studio-position'), readLocalWork('studio-edits'),
          ]);
          let sessionPosition = null;
          try { sessionPosition = JSON.parse(sessionStorage.getItem(studioPositionSessionKey()) || 'null'); } catch { /* ignore corrupt tab state */ }
          if (file) {
            saved = { file, position: sessionPosition || position, edits };
            if (hadUnsavedFlag) {
              try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* ignore */ }
              hadUnsavedFlag = false;
            }
          }
        } catch (error) { console.warn('Paperplane could not read saved Studio work:', error); }
      } else if (hadUnsavedFlag) {
        try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* ignore */ }
        hadUnsavedFlag = false;
      }
      if (!saved && hadUnsavedFlag) {
        showToast('The last Studio change was not saved in this browser. Reopen your exported PDF.', 'warning', 7000);
        showStudioEmptyState();
        const hint = $('#studio-canvas-area .studio-empty-state p');
        if (hint) hint.textContent = 'The last Studio change was not saved in this browser. Reopen your exported PDF.';
        return false;
      }
      if (restoreEpoch !== studioWorkspaceEpoch) return false;
      if (!saved) return false;
      pendingStudioRestore = null;
      const file = fileFromLocalRecord(saved.file);
      if (!file) return false;
      const requestedPage = Math.max(1, Number(saved.position?.page) || 1);
      const loaded = await loadDocumentIntoStudio(file, { initialPage: requestedPage, persist: false, restoreEpoch });
      if (loaded) {
        let sessionEdits = null;
        try { sessionEdits = JSON.parse(sessionStorage.getItem(studioEditsSessionKey()) || 'null'); } catch { /* ignore */ }
        const matchedIdb = studioEditRecordMatchesFile(saved.edits, file) ? saved.edits : null;
        const matchedSession = studioEditRecordMatchesFile(sessionEdits, file) ? sessionEdits : null;
        const preferredEdits = matchedIdb && matchedSession
          ? (Number(matchedSession.updatedAt || 0) > Number(matchedIdb.updatedAt || 0) ? matchedSession : matchedIdb)
          : (matchedIdb || matchedSession);
        let restoredEdits = 0;
        if (preferredEdits) {
          restoredEdits = window.PaperplaneEditor?.restoreSerialized(preferredEdits.objects) || 0;
        }
        const editNotice = restoredEdits
          ? ` and ${restoredEdits} unsaved Studio edit${restoredEdits === 1 ? '' : 's'}; export to bake them into the PDF`
          : '';
        showToast(`Restored ${file.name}${editNotice} on page ${state.studio.currentPage}`, 'success', 5000);
      }
      return Boolean(loaded);
    } finally {
      if (restoreEpoch === studioWorkspaceEpoch && !state.studio.isLoading) hideStudioLoading();
      studioRestorePending = false;
      studioRestorePromise = null;
    }
  })();
  return studioRestorePromise;
}

async function clearStudioWorkspace() {
  studioWorkspaceEpoch += 1;
  clearTimeout(studioPositionSaveTimer);
  await clearLocalWorkStore();
  try { sessionStorage.removeItem(studioPositionSessionKey()); } catch { /* storage may be disabled */ }
  try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* storage may be disabled */ }
  try { sessionStorage.removeItem(studioEditsSessionKey()); } catch { /* storage may be disabled */ }
  try { sessionStorage.removeItem(localWorkSessionKey('paperplane-last-local-document')); } catch { /* storage may be disabled */ }
  state.files = [];
  state.aiConversation = [];
  aiWorkspaceRestored = false;
  renderAiConversation([]);
  await unloadStudioPdf();
}

async function unloadStudioPdf() {
  studioWorkspaceEpoch += 1;
  state.studio.isLoading = false;
  clearTimeout(studioPositionSaveTimer);
  if (state.studio.pageObserver) state.studio.pageObserver.disconnect();
  state.studio.pageRenderTasks.forEach(task => { try { task.cancel(); } catch { /* already complete */ } });
  state.studio.pageRenderTasks.clear();
  state.studio.renderedPages.clear();
  try { await state.studio.pdfDoc?.destroy?.(); } catch { /* already destroyed */ }
  state.studio.pdfDoc = null;
  state.studio.srcFile = null;
  state.studio.currentPassword = '';
  updateStudioAiHandoffButton();
  state.studio.totalCount = 0;
  state.studio.currentPage = 1;
  $('#studio-page-stack')?.replaceChildren();
  $('#studio-page-count').textContent = '0';
  $('#page-jump-input').value = '1';
  $('#page-jump-input').disabled = true;
  $('#page-total-indicator').textContent = '0';
  if (window.PaperplaneEditor) window.PaperplaneEditor.loadDocument(null, 'document.pdf', 0);
  if (window.PaperplanePageOrganizer) {
    window.PaperplanePageOrganizer.pdfDoc = null;
    window.PaperplanePageOrganizer.sourceFile = null;
    window.PaperplanePageOrganizer.sourceName = 'document.pdf';
    window.PaperplanePageOrganizer.state.setPages(0);
    window.PaperplanePageOrganizer.renderThumbnails();
    window.PaperplanePageOrganizer._updateBatchToolbar();
  }
  showStudioEmptyState();
}

async function clearStudioPdf({ silent = false } = {}) {
  studioWorkspaceEpoch += 1;
  try {
    await removeLocalWork('studio-pdf', 'studio-position', 'studio-edits');
  } catch (error) {
    if (!silent) {
      const blockedByOtherTab = /busy in another tab/i.test(String(error?.message || error));
      showToast(blockedByOtherTab
        ? 'Another Paperplane tab is updating local storage. Close that tab and try clearing Studio again.'
        : 'The saved Studio PDF could not be cleared because browser storage is unavailable. Try again or check this site’s storage permissions.', 'error', 7000);
    }
    console.warn('Could not remove saved Studio PDF:', error);
    return false;
  }
  try { sessionStorage.removeItem(studioPositionSessionKey()); } catch { /* storage may be disabled */ }
  try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* storage may be disabled */ }
  try { sessionStorage.removeItem(studioEditsSessionKey()); } catch { /* storage may be disabled */ }
  await unloadStudioPdf();
  clearLocalWorkMarkerIfEmpty();
  return true;
}

let studioUndoTimer = null;
let activeStudioPageUndoFn = null;
window.triggerPaperplaneStudioPageUndo = () => {
  if (typeof activeStudioPageUndoFn !== 'function') return false;
  const fn = activeStudioPageUndoFn;
  activeStudioPageUndoFn = null;
  void fn();
  return true;
};
window.showStudioUndoMutation = (previousFile, page, description, expectedCurrentFile, previousAnnotations = null) => {
  const banner = $('#studio-undo-banner');
  if (!banner) return;
  clearTimeout(studioUndoTimer);
  banner.replaceChildren();
  const copy = document.createElement('span');
  copy.textContent = `${description}. `;
  const undo = document.createElement('button');
  undo.type = 'button';
  undo.className = 'work-clear-btn';
  undo.textContent = 'Undo';
  let ranUndo = false;
  const executeUndo = async () => {
    if (ranUndo) return;
    ranUndo = true;
    activeStudioPageUndoFn = null;
    clearTimeout(studioUndoTimer);
    if (state.studio.srcFile !== expectedCurrentFile) {
      banner.hidden = true;
      showToast('Undo expired because the document changed again.', 'warning');
      return;
    }
    undo.disabled = true;
    undo.textContent = 'Restoring…';
    const restored = await loadDocumentIntoStudio(previousFile, { initialPage: page });
    if (restored) {
      if (Array.isArray(previousAnnotations) && previousAnnotations.length) {
        window.PaperplaneEditor?.restoreSerialized?.(previousAnnotations);
      }
      banner.hidden = true;
      showToast('Last page action undone.', 'success');
    } else {
      ranUndo = false;
      activeStudioPageUndoFn = executeUndo;
      undo.disabled = false;
      undo.textContent = 'Retry undo';
      showToast('Undo could not restore the prior PDF. Try again before leaving Studio.', 'error', 7000);
    }
  };
  activeStudioPageUndoFn = executeUndo;
  undo.addEventListener('click', executeUndo, { once: true });
  banner.append(copy, undo);
  banner.hidden = false;
  studioUndoTimer = setTimeout(() => {
    banner.hidden = true;
    if (activeStudioPageUndoFn === executeUndo) activeStudioPageUndoFn = null;
  }, 30000);
};

document.getElementById('studio-clear-work-btn')?.addEventListener('click', async () => {
  const confirmed = await window.confirmAction('Clear all saved PDFs, AI chat, and page position from this browser? Download results and export annotations you want to keep first.', { confirmLabel: 'Clear saved work', danger: true });
  if (!confirmed) return;
  try {
    await clearStudioWorkspace();
  } catch (error) {
    showToast('Saved browser data could not be cleared. Close other Paperplane tabs and try again.', 'error', 7000);
    console.warn('Could not clear saved browser workspace data:', error);
    return;
  }
  clearLocalWorkMarkerIfEmpty();
  showToast('Saved browser PDFs, AI chat, and page position cleared', 'success');
});

function renderAiConversation(messages = []) {
  const container = $('#chat-messages');
  if (!container) return;
  container.querySelectorAll('.chat-bubble').forEach(node => node.remove());
  const emptyState = $('#ai-empty-state');
  if (emptyState) container.prepend(emptyState);
  const visibleMessages = state.files[0]
    ? messages
    : messages.filter(message => message.kind !== 'document-greeting');
  visibleMessages.forEach(message => {
    const bubble = document.createElement('div');
    const isDocumentRequired = message.kind === 'document-required';
    bubble.className = `chat-bubble ${message.role === 'user' ? 'user' : 'ai'}${isDocumentRequired ? ' ai-document-required' : ''}`;
    if (message.role === 'user') {
      const label = document.createElement('strong');
      label.textContent = 'You: ';
      bubble.append(label, document.createTextNode(message.text || ''));
    } else if (isDocumentRequired) {
      const label = document.createElement('strong');
      label.textContent = 'Paperplane AI:';
      const guidance = document.createElement('p');
      guidance.textContent = message.text || 'Upload PDF to chat and ask questions about a document. General questions work without a PDF.';
      bubble.append(label, guidance);
    } else if (message.kind === 'document-greeting') {
      const label = document.createElement('strong');
      label.textContent = 'Paperplane AI:';
      const greeting = document.createElement('p');
      greeting.textContent = message.text || 'Your PDF is ready. Ask a question to get an answer with page citations.';
      bubble.append(label, greeting);
      const suggestions = document.createElement('div');
      suggestions.className = 'ai-question-suggestions';
      (Array.isArray(message.suggestions) ? message.suggestions : []).forEach(question => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'ai-question-suggestion';
        button.textContent = question;
        button.addEventListener('click', () => {
          const input = $('#chat-input');
          if (!input) return;
          input.value = question;
          $('#chat-form')?.requestSubmit();
        });
        suggestions.appendChild(button);
      });
      bubble.appendChild(suggestions);
    } else {
      const label = document.createElement('strong');
      label.textContent = 'Paperplane AI:';
      const answer = document.createElement('div');
      answer.className = 'chat-markdown';
      answer.innerHTML = renderMarkdown(message.text || '');
      bubble.append(label, answer);
      const citations = document.createElement('div');
      citations.className = 'chat-citation-tags';
      citations.innerHTML = uniqueAiCitationPages(message.citations).map(aiPageCitationTag).join('');
      bubble.appendChild(citations);
    }
    container.appendChild(bubble);
  });
  updateAiDocBar();
}

function rememberLocalWork(filename, area = 'desk') {
  if (area !== 'ai' && area !== 'studio') return;
  try {
    sessionStorage.setItem(
      localWorkSessionKey('paperplane-last-local-document'),
      JSON.stringify({ name: filename || 'PDF work', area })
    );
  } catch { /* storage may be disabled */ }
}

function hasInMemoryWork() {
  const cachedWork = [...toolSessionCache.values()].some(session => session.files?.length || session.result);
  return Boolean(state.activeToolResult || cachedWork || window.PaperplaneEditor?.editorState?.dirty);
}

function clearLocalWorkMarkerIfEmpty() {
  if (hasInMemoryWork()) return;
  try { sessionStorage.removeItem(localWorkSessionKey('paperplane-last-local-document')); } catch { /* storage may be disabled */ }
}

const AUTH_SHELL_SESSION_KEY = 'paperplane-last-auth-shell-email';
const AUTH_SYNC_KEY = 'paperplane-auth-changed';
let authRequestVersion = 0;

function clearAuthShellEmail() {
  try { sessionStorage.removeItem(AUTH_SHELL_SESSION_KEY); } catch { /* Storage may be disabled. */ }
}

function broadcastAuthChange() {
  try { localStorage.setItem(AUTH_SYNC_KEY, String(Date.now()) + ':' + Math.random()); } catch { /* Storage may be disabled. */ }
}

window.addEventListener('storage', event => {
  if (event.key === AUTH_SYNC_KEY) void checkAuthStatus({ fromOtherTab: true });
});

// Flush unsaved Studio edits immediately when leaving/hiding the tab (ID 467).
window.addEventListener('pagehide', () => {
  if (window.PaperplaneEditor?.editorState?.dirty) {
    void flushStudioEditsToLocal({ suppressWarning: true });
  }
});
window.addEventListener('beforeunload', event => {
  if (!window.PaperplaneEditor?.editorState?.dirty) return;
  void flushStudioEditsToLocal({ suppressWarning: true });
  event.preventDefault();
  event.returnValue = '';
});

function captureToolFormValues() {
  const form = $('#job-form');
  if (!form) return {};
  return Object.fromEntries([...form.elements]
    .filter(control => control.id && control.id !== 'signature_data' && control.type !== 'file' && control.type !== 'submit' && control.type !== 'button')
    .map(control => [control.id, {
      value: control.value,
      checked: control.type === 'checkbox' || control.type === 'radio' ? control.checked : undefined
    }]));
}

function restoreToolFormValues(values = {}) {
  Object.entries(values).forEach(([id, saved]) => {
    const control = document.getElementById(id);
    if (!control) return;
    if (typeof saved.checked === 'boolean') control.checked = saved.checked;
    else if (saved.value !== undefined) {
      if (id === 'fields' && !String(saved.value || '').trim() && String(control.value || '').trim()) {
        return;
      }
      control.value = saved.value;
    }
    if (id === 'split_mode' || id === 'preset') {
      control.dispatchEvent(new Event('change', { bubbles: false }));
    }
  });
}

function saveToolSession(operation) {
  if (!operation || state.filesOrigin === 'ai') return;
  toolSessionCache.set(operation, {
    files: [...state.files],
    splitPageCount: state.splitPageCount ?? null,
    formValues: captureToolFormValues(),
    result: state.activeToolResult ? { ...state.activeToolResult } : null
  });
}

const $ = s => document.querySelector(s);
const $$ = s => document.querySelectorAll(s);

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

// Category Grouping for Crisp Navigation
const CATEGORY_MAP = {
  'Organize': ['merge', 'split', 'remove', 'rotate', 'organize', 'scan_pdf', 'grayscale'],
  'Optimize': ['compress', 'repair', 'ocr'],
  'Convert': [
    'word_to_pdf', 'excel_to_pdf', 'powerpoint_to_pdf', 'jpg_to_pdf', 'html_to_pdf',
    'pdf_to_word', 'pdf_to_excel', 'pdf_to_powerpoint', 'pdf_to_jpg', 'pdf_to_pdfa',
    'pdf_to_text', 'pdf_to_markdown'
  ],
  'Edit': ['edit', 'annotate', 'watermark', 'page_numbers', 'crop', 'compare', 'flatten', 'metadata'],
  'Security': ['sign', 'protect', 'unlock', 'redact', 'forms', 'mask_aadhaar'],
  'AI': ['ai_chat', 'ai_extract', 'summarize', 'translate'],
  'Photo': ['photo_resizer', 'photo_compress', 'photo_resize', 'photo_merge'],
  'All': [] // Dynamically holds every operation returned by the server catalog.
};

// Stable public URLs shared with the FastAPI SEO router.  Internal operation
// ids remain unchanged so existing API payloads and local state keep working.
const TOOL_SLUGS = {
  merge: 'merge-pdf',
  split: 'split-pdf',
  remove: 'remove-pages-pdf',
  rotate: 'rotate-pdf',
  organize: 'organize-pdf',
  scan_pdf: 'scan-to-pdf',
  compress: 'compress-pdf',
  repair: 'repair-pdf',
  ocr: 'ocr-pdf',
  jpg_to_pdf: 'jpg-to-pdf',
  word_to_pdf: 'word-to-pdf',
  excel_to_pdf: 'excel-to-pdf',
  powerpoint_to_pdf: 'powerpoint-to-pdf',
  html_to_pdf: 'html-to-pdf',
  pdf_to_jpg: 'pdf-to-jpg',
  pdf_to_word: 'pdf-to-word',
  pdf_to_excel: 'pdf-to-excel',
  pdf_to_powerpoint: 'pdf-to-powerpoint',
  pdf_to_pdfa: 'pdf-to-pdfa',
  pdf_to_text: 'pdf-to-text',
  pdf_to_markdown: 'pdf-to-markdown',
  edit: 'edit-pdf',
  annotate: 'annotate-pdf',
  crop: 'crop-pdf',
  redact: 'redact-pdf',
  watermark: 'watermark-pdf',
  page_numbers: 'add-page-numbers-to-pdf',
  protect: 'protect-pdf',
  unlock: 'unlock-pdf',
  sign: 'sign-pdf',
  compare: 'compare-pdf',
  forms: 'fill-pdf-form',
  metadata: 'pdf-metadata',
  ai_chat: 'ai-pdf-chat',
  ai_extract: 'extract-pdf-data',
  summarize: 'summarize-pdf',
  translate: 'translate-pdf',
  photo_resizer: 'ssc-photo-resizer',
  photo_compress: 'compress-image-online',
  photo_resize: 'resize-image-dimensions',
  photo_merge: 'merge-photos-online',
  mask_aadhaar: 'mask-aadhaar-card-online',
  grayscale: 'convert-pdf-to-grayscale',
  flatten: 'flatten-pdf'
};
const OPERATION_BY_SLUG = Object.fromEntries(
  Object.entries(TOOL_SLUGS).map(([operation, slug]) => [slug, operation])
);

function operationPath(operation) {
  return `/${TOOL_SLUGS[operation] || operation}`;
}

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function showToast(message, type = 'success', duration = 3500) {
  const upgradeModal = $('#upgrade-modal');
  if (upgradeModal && !upgradeModal.hidden) return;
  const existing = $('.toast-notice');
  if (existing) existing.remove();
  const toast = document.createElement('div');
  const icon = type === 'success' ? 'OK' : type === 'error' ? '!' : type === 'warning' ? '•' : 'i';
  toast.className = `toast-notice toast-${type}`;
  toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
  toast.setAttribute('aria-live', type === 'error' ? 'assertive' : 'polite');
  toast.setAttribute('aria-atomic', 'true');
  const isResultAwareSuccessToast = type === 'success';
  if (isResultAwareSuccessToast) toast.classList.add('toast-result-aware-success');
  toast.innerHTML = `<span style="font-weight: 700; font-size: 11px; padding: 1px 5px; border-radius: 3px; background: rgba(255,255,255,0.15);">${icon}</span> <span>${escapeHtml(message)}</span>`;
  document.body.appendChild(toast);
  const positionStudioToast = () => {
    if (document.querySelector('.modal-backdrop:not([hidden])')) {
      toast.style.left = '';
      toast.style.right = '24px';
      toast.style.top = '16px';
      toast.style.bottom = '';
      toast.style.width = '';
      toast.style.maxWidth = '';
      return;
    }
    if (!document.body.classList.contains('studio-active') && !document.documentElement.classList.contains('studio-active')) return;
    const toolbar = $('.studio-toolbar');
    if (!toolbar) return;
    toast.classList.remove('toast-visually-hidden');
    const toastHeight = toast.getBoundingClientRect().height;
    const toolbarBottom = toolbar.getBoundingClientRect().bottom;
    const canvas = $('#pdf-canvas');
    const pageSheet = canvas?.closest('.studio-page-sheet') || canvas;
    const dock = $('#studio-mobile-dock') || $('.mobile-workspace-bar');
    const canvasRect = canvas?.getBoundingClientRect();
    const pageRect = pageSheet?.getBoundingClientRect() || canvasRect;
    const dockRect = dock?.getBoundingClientRect();
    const pageVisible = pageRect && pageRect.width > 0 && pageRect.height > 0;
    const bottomBoundary = dockRect && dockRect.width > 0 && dockRect.height > 0
      ? dockRect.top
      : window.innerHeight;
    const clearGapTop = pageVisible ? pageRect.bottom + 12 : toolbarBottom + 8;
    const gapPlacementFits = pageVisible && clearGapTop + toastHeight <= bottomBoundary - 8;
    if (pageVisible && !gapPlacementFits) {
      const leftGap = pageRect.left - 8;
      const rightGap = window.innerWidth - pageRect.right - 8;
      if (window.innerWidth > 900 && rightGap >= toast.getBoundingClientRect().width + 8) {
        toast.style.left = 'auto';
        toast.style.right = '8px';
        toast.style.setProperty('--studio-toast-top', `${Math.ceil(Math.max(toolbarBottom + 10, pageRect.top))}px`);
        return;
      }
      if (window.innerWidth > 900 && leftGap >= toast.getBoundingClientRect().width + 8) {
        toast.style.left = '8px';
        toast.style.right = 'auto';
        toast.style.setProperty('--studio-toast-top', `${Math.ceil(Math.max(toolbarBottom + 10, pageRect.top))}px`);
        return;
      }
      if (type === 'error' || type === 'warning') {
        toast.style.left = '';
        toast.style.right = '';
        toast.style.setProperty('--studio-toast-top', `${Math.ceil(Math.max(8, toolbarBottom + 10))}px`);
        return;
      }
      // Keep the live announcement, but never cover a visible PDF or the
      // fixed Studio commands when this viewport has no clear placement.
      toast.classList.add('toast-visually-hidden');
      return;
    }
    const toolbarClearTop = Math.max(toolbarBottom + 10, 64);
    if (!pageVisible && toolbarClearTop + toastHeight > window.innerHeight - 12) {
      toast.classList.add('toast-visually-hidden');
      return;
    }
    const top = gapPlacementFits ? clearGapTop : toolbarClearTop;
    toast.style.setProperty('--studio-toast-top', `${Math.ceil(Math.max(8, top))}px`);
  };
  const positionResultToast = () => {
    if (!isResultAwareSuccessToast || !toast.isConnected) return;
    const actions = $('#result .result-actions');
    const actionsRect = actions?.getBoundingClientRect();
    if (!actionsRect || actionsRect.width <= 0 || actionsRect.height <= 0) return;
    if (actionsRect.bottom <= 0 || actionsRect.top >= window.innerHeight) return;

    toast.classList.remove('toast-visually-hidden');
    const toastRect = toast.getBoundingClientRect();

    const runButton = $('#run-button');
    const mobileNav = $('.mobile-workspace-bar');
    const cookieBanner = $('#cookie-consent-banner');
    const runRect = runButton?.getBoundingClientRect();
    const navRect = mobileNav?.getBoundingClientRect();
    const cookieRect = cookieBanner && !cookieBanner.hidden ? cookieBanner.getBoundingClientRect() : null;
    let bottomBoundary = window.innerHeight - 8;
    if (runRect && getComputedStyle(runButton).position === 'fixed' && runRect.height > 0) {
      bottomBoundary = Math.min(bottomBoundary, runRect.top - 8);
    }
    if (navRect && navRect.height > 0) bottomBoundary = Math.min(bottomBoundary, navRect.top - 8);
    if (cookieRect && cookieRect.height > 0 && cookieRect.top < window.innerHeight) {
      bottomBoundary = Math.min(bottomBoundary, cookieRect.top - 8);
    }

    const aboveTop = actionsRect.top - toastRect.height - 8;
    const belowTop = actionsRect.bottom + 8;
    if (belowTop + toastRect.height <= bottomBoundary) {
      toast.style.setProperty('--toast-download-top', `${Math.ceil(belowTop)}px`);
      return;
    }
    if (aboveTop >= 8 && aboveTop + toastRect.height <= bottomBoundary && aboveTop + toastRect.height <= window.innerHeight - 8) {
      toast.style.setProperty('--toast-download-top', `${Math.ceil(aboveTop)}px`);
      return;
    }
    // Keep the live announcement available without painting over the result
    // actions or fixed mobile controls when this viewport has no free gap.
    toast.classList.add('toast-visually-hidden');
  };
  let positionFrame = 0;
  let positionObserver = null;
  let studioClassObserver = null;
  const scheduleStudioToastPosition = () => {
    if (positionFrame) cancelAnimationFrame(positionFrame);
    positionFrame = requestAnimationFrame(() => {
      positionFrame = 0;
      positionStudioToast();
    });
  };
  const scheduleResultToastPosition = () => requestAnimationFrame(positionResultToast);
  // The Studio can become active after a toast is created during restore.
  // Keep positioning responsive to that transition and to later viewport changes.
  positionStudioToast();
  positionResultToast();
  setTimeout(positionResultToast, 100);
  setTimeout(positionResultToast, 300);
  scheduleStudioToastPosition();
  window.addEventListener('resize', scheduleStudioToastPosition);
  window.addEventListener('resize', scheduleResultToastPosition, { passive: true });
  window.addEventListener('scroll', scheduleResultToastPosition, { passive: true });
  studioClassObserver = new MutationObserver(scheduleStudioToastPosition);
  studioClassObserver.observe(document.body, { attributes: true, attributeFilter: ['class'] });
  studioClassObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
  const toolbar = $('.studio-toolbar');
  if ('ResizeObserver' in window) {
    positionObserver = new ResizeObserver(() => {
      scheduleStudioToastPosition();
      scheduleResultToastPosition();
    });
    positionObserver.observe(document.documentElement);
    if (toolbar) positionObserver.observe(toolbar);
    const canvas = $('#pdf-canvas');
    const pageSheet = canvas?.closest('.studio-page-sheet') || canvas;
    const dock = $('#studio-mobile-dock') || $('.mobile-workspace-bar');
    if (pageSheet) positionObserver.observe(pageSheet);
    if (dock) positionObserver.observe(dock);
    const resultActions = $('#result .result-actions');
    if (resultActions) positionObserver.observe(resultActions);
  }
  setTimeout(() => {
    window.removeEventListener('resize', scheduleStudioToastPosition);
    window.removeEventListener('resize', scheduleResultToastPosition);
    window.removeEventListener('scroll', scheduleResultToastPosition);
    if (positionFrame) cancelAnimationFrame(positionFrame);
    positionObserver?.disconnect();
    studioClassObserver?.disconnect();
    if (toast.parentNode) toast.remove();
  }, duration);
}

function triggerConfetti() {
  const styleId = 'paperplane-confetti-style';
  if (!document.getElementById(styleId)) {
    const style = document.createElement('style');
    style.id = styleId;
    style.textContent = `
      @keyframes paperplane-confetti-fall {
        0% { transform: translate3d(0, -12vh, 0) rotate(0deg); opacity: 1; }
        100% { transform: translate3d(var(--confetti-drift), 110vh, 0) rotate(720deg); opacity: 0; }
      }
      .paperplane-confetti-piece {
        position: fixed; top: 0; left: 50%; z-index: 10000;
        width: 8px; height: 13px; pointer-events: none;
        animation: paperplane-confetti-fall var(--confetti-duration) ease-in forwards;
      }
    `;
    document.head.appendChild(style);
  }

  const colors = ['#ff4b26', '#10b981', '#3b82f6', '#f59e0b', '#ec4899', '#ffffff'];
  const container = document.createDocumentFragment();
  for (let index = 0; index < 56; index += 1) {
    const piece = document.createElement('span');
    piece.className = 'paperplane-confetti-piece';
    piece.style.left = `${Math.random() * 100}%`;
    piece.style.background = colors[index % colors.length];
    piece.style.setProperty('--confetti-drift', `${Math.round((Math.random() - 0.5) * 260)}px`);
    piece.style.setProperty('--confetti-duration', `${2.1 + Math.random() * 1.6}s`);
    piece.style.transform = `rotate(${Math.round(Math.random() * 180)}deg)`;
    container.appendChild(piece);
    setTimeout(() => piece.remove(), 4200);
  }
  document.body.appendChild(container);
}

function showUserErrorModal(title, message, options = {}) {
  const modal = $('#error-modal');
  if (!modal) return;
  const iconEl = $('#error-dialog-icon');
  const titleEl = $('#error-dialog-title');
  const msgEl = $('#error-dialog-message');
  const actionsEl = $('#error-dialog-actions');

  if (iconEl) iconEl.textContent = options.icon || "Warning";
  if (titleEl) titleEl.textContent = title || 'Notice';
  if (msgEl) msgEl.textContent = message || 'An unexpected condition occurred.';

  if (actionsEl) {
    actionsEl.replaceChildren();
    if (options.actionText && options.onAction) {
      const actBtn = document.createElement('button');
      actBtn.type = 'button';
      actBtn.className = 'btn-primary-action';
      actBtn.style.flex = '1';
      actBtn.style.justifyContent = 'center';
      actBtn.textContent = options.actionText;
      actBtn.onclick = () => {
        modal.hidden = true;
        options.onAction();
      };
      actionsEl.appendChild(actBtn);

      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'btn-demo-upgrade';
      cancelBtn.style.flex = '1';
      cancelBtn.textContent = 'Dismiss';
      cancelBtn.onclick = () => { modal.hidden = true; };
      actionsEl.appendChild(cancelBtn);
    } else {
      const okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'btn-primary-action';
      okBtn.style.width = '100%';
      okBtn.style.justifyContent = 'center';
      okBtn.textContent = 'Got It';
      okBtn.onclick = () => { modal.hidden = true; };
      actionsEl.appendChild(okBtn);
    }
  }

  modal.hidden = false;
}

function openUpgradeModal(contextMessage = '') {
  const modal = $('#upgrade-modal');
  if (!modal) return;
  document.querySelectorAll('.toast-notice').forEach(el => el.remove());
  const alertEl = $('#upgrade-context-alert');
  if (alertEl) {
    if (contextMessage) {
      alertEl.textContent = contextMessage;
      alertEl.hidden = false;
    } else {
      alertEl.hidden = true;
    }
  }
  modal.style.zIndex = '3600';
  modal.hidden = false;
}

function closeUpgradeModal() {
  const modal = $('#upgrade-modal');
  if (modal && !modal.classList.contains('workspace-inline-panel')) modal.hidden = true;
}

// ----------------------------------------------------------------------
// Bulletproof Safe Fetch Wrapper
// ----------------------------------------------------------------------

async function readStudioResponseError(response, fallback) {
  const data = await response.json().catch(() => null);
  const detail = data?.detail;
  // FastAPI and upstream adapters can return either a string or a structured
  // error. Never let an arbitrary object reach a toast/dialog as
  // "[object Object]"; walk known message fields and keep a safe status fallback.
  const candidates = [
    typeof detail === 'string' ? detail : null,
    detail?.message,
    detail?.message?.message,
    detail?.error?.message,
    detail?.error?.message?.message,
    typeof detail?.error === 'string' ? detail.error : null,
    data?.message,
    data?.message?.message,
    data?.error?.message,
    data?.error?.message?.message,
    typeof data?.error === 'string' ? data.error : null,
  ];
  const message = candidates.find(value =>
    typeof value === 'string' && value.trim() && value.trim() !== '[object Object]'
  )?.trim() || fallback + ' (HTTP ' + response.status + ').';
  if (response.status === 402 || detail?.code === 'TIER_LIMIT_REACHED') {
    openUpgradeModal(message);
    return null;
  }
  return message;
}
window.readStudioResponseError = readStudioResponseError;

function withExpectedUserHeaders(url, existingHeaders = {}) {
  const headers = existingHeaders instanceof Headers ? Object.fromEntries(existingHeaders.entries()) : { ...existingHeaders };
  const expectedId = String(state.user?.user_id || '').trim();
  if (!expectedId) return headers;
  const path = (() => {
    try { return new URL(String(url || ''), window.location.href).pathname; } catch { return String(url || ''); }
  })();
  const authMutationPaths = new Set([
    '/api/auth/login', '/api/auth/register', '/api/auth/verify-login-otp',
    '/api/auth/verify-signup-otp', '/api/auth/google', '/api/auth/logout',
    '/api/auth/forgot-password', '/api/auth/reset-password',
  ]);
  if (path.startsWith('/api/') && !authMutationPaths.has(path) && !('X-Paperplane-Expected-User' in headers)) {
    headers['X-Paperplane-Expected-User'] = expectedId;
  }
  return headers;
}

const QUOTA_SYNC_STORAGE_KEY = 'paperplane_quota_sync';
const quotaSyncChannel = typeof BroadcastChannel === 'function' ? new BroadcastChannel(QUOTA_SYNC_STORAGE_KEY) : null;

function broadcastQuotaOperationsToday(usageToday, { emitStorage = true } = {}) {
  const parsedOps = Number(usageToday);
  if (!Number.isFinite(parsedOps) || parsedOps < 0) return;
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return;
  state.dailyUsage = parsedOps;
  _recentQuotaCheck = { ts: 0, scope: '', result: null };
  state.billing = {
    ...(state.billing && typeof state.billing === 'object'
      ? state.billing
      : { authenticated: Boolean(state.user?.authenticated), tier: state.user?.tier || 'free' }),
    usage_today: parsedOps,
  };
  if (typeof updateBillingUI === 'function') updateBillingUI(state.billing);
  window.dispatchEvent(new CustomEvent('paperplane:operations-today', { detail: { usageToday: parsedOps } }));
  if (emitStorage) {
    const payload = {
      usage_today: parsedOps,
      scope: typeof localWorkScope === 'function' ? localWorkScope() : 'guest',
      ts: Date.now(),
    };
    try {
      localStorage.setItem(QUOTA_SYNC_STORAGE_KEY, JSON.stringify(payload));
    } catch { /* localStorage may be unavailable */ }
    try {
      quotaSyncChannel?.postMessage(payload);
    } catch { /* BroadcastChannel may be unavailable */ }
  }
}
window.withExpectedUserHeaders = withExpectedUserHeaders;
window.applyPaperplaneOperationsTodayHeader = count => broadcastQuotaOperationsToday(count);

async function safeFetch(url, options = {}) {
  options.credentials = options.credentials || 'same-origin';
  options.headers = withExpectedUserHeaders(url, options.headers || {});
  const { onUploadProgress, ...requestOptions } = options;

  let response;
  try {
    if (typeof onUploadProgress === 'function' && typeof XMLHttpRequest !== 'undefined') {
      if (requestOptions.signal?.aborted) {
        throw new DOMException('The operation was aborted.', 'AbortError');
      }
      response = await new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        let settled = false;
        const stallTimeoutMs = Number.isFinite(Number(requestOptions.uploadStallTimeoutMs))
          ? Math.max(0, Number(requestOptions.uploadStallTimeoutMs))
          : 15000;
        const maxUploadDurationMs = Number.isFinite(Number(requestOptions.uploadMaxDurationMs))
          ? Math.max(0, Number(requestOptions.uploadMaxDurationMs))
          : 0;
        let lastStallResetBytes = -1;
        let uploadFinished = false;
        let stallTimer = null;
        let maxUploadTimer = null;
        const clearUploadTimers = () => {
          if (stallTimer !== null) {
            window.clearTimeout(stallTimer);
            stallTimer = null;
          }
          if (maxUploadTimer !== null) {
            window.clearTimeout(maxUploadTimer);
            maxUploadTimer = null;
          }
        };
        const cleanup = () => {
          clearUploadTimers();
          requestOptions.signal?.removeEventListener('abort', onSignalAbort);
        };
        const rejectUploadStall = message => {
          if (settled || uploadFinished) return;
          settled = true;
          cleanup();
          try { xhr.abort(); } catch { /* ignore */ }
          const stallErr = new Error(message);
          stallErr.networkFailure = true;
          stallErr.uploadStalled = true;
          stallErr.status = 408;
          reject(stallErr);
        };
        const armStallWatchdog = () => {
          if (stallTimer !== null) {
            window.clearTimeout(stallTimer);
            stallTimer = null;
          }
          if (settled || uploadFinished || stallTimeoutMs <= 0) return;
          stallTimer = window.setTimeout(() => {
            rejectUploadStall('Upload stalled before reaching server.');
          }, stallTimeoutMs);
        };
        const armMaxUploadWatchdog = () => {
          if (maxUploadTimer !== null) {
            window.clearTimeout(maxUploadTimer);
            maxUploadTimer = null;
          }
          if (settled || uploadFinished || maxUploadDurationMs <= 0) return;
          maxUploadTimer = window.setTimeout(() => {
            rejectUploadStall('Upload took too long before reaching server.');
          }, maxUploadDurationMs);
        };
        const onSignalAbort = () => {
          cleanup();
          if (!settled) {
            settled = true;
            reject(new DOMException('The operation was aborted.', 'AbortError'));
          }
          try { xhr.abort(); } catch { /* ignore */ }
        };
        xhr.open(requestOptions.method || 'GET', url, true);
        xhr.withCredentials = requestOptions.credentials === 'include';
        Object.entries(requestOptions.headers || {}).forEach(([name, value]) => xhr.setRequestHeader(name, value));
        xhr.upload.onprogress = event => {
          if (event.lengthComputable && event.total > 0) {
            const minProgressDelta = Math.min(32768, Math.max(2048, Math.floor(event.total * 0.01)));
            if (
              lastStallResetBytes < 0
              || event.loaded >= event.total
              || (event.loaded - lastStallResetBytes) >= minProgressDelta
            ) {
              lastStallResetBytes = event.loaded;
              armStallWatchdog();
            }
            onUploadProgress(event.loaded, event.total);
          }
        };
        xhr.upload.onload = () => {
          uploadFinished = true;
          clearUploadTimers();
        };
        xhr.upload.onloadend = () => {
          uploadFinished = true;
          clearUploadTimers();
        };
        xhr.onload = () => {
          cleanup();
          if (settled) return;
          settled = true;
          const headers = new Headers();
          xhr.getAllResponseHeaders().trim().split(/[\r\n]+/).filter(Boolean).forEach(line => {
            const separator = line.indexOf(':');
            if (separator > 0) headers.append(line.slice(0, separator).trim(), line.slice(separator + 1).trim());
          });
          const responseBody = [204, 205, 304].includes(xhr.status) ? null : xhr.responseText;
          resolve(new Response(responseBody, { status: xhr.status, statusText: xhr.statusText, headers }));
        };
        xhr.onerror = () => {
          cleanup();
          if (!settled) {
            settled = true;
            reject(new TypeError('Network request failed'));
          }
        };
        xhr.onabort = () => {
          cleanup();
          if (!settled) {
            settled = true;
            reject(new DOMException('The operation was aborted.', 'AbortError'));
          }
        };
        if (requestOptions.signal) {
          if (requestOptions.signal.aborted) {
            onSignalAbort();
            return;
          }
          requestOptions.signal.addEventListener('abort', onSignalAbort, { once: true });
        }
        armStallWatchdog();
        armMaxUploadWatchdog();
        xhr.send(requestOptions.body ?? null);
      });
    } else {
      response = await fetch(url, requestOptions);
    }
    const opsTodayHeader = response.headers.get('X-Paperplane-Operations-Today');
    if (opsTodayHeader !== null && opsTodayHeader !== '') {
      broadcastQuotaOperationsToday(opsTodayHeader);
    }
  } catch (netErr) {
    if (netErr?.name === 'AbortError' || netErr?.name === 'TimeoutError' || netErr?.uploadStalled) throw netErr;
    const connectionError = new Error(`Connection error: Could not reach server. (${netErr.message})`);
    connectionError.networkFailure = true;
    throw connectionError;
  }

  const contentType = response.headers.get('content-type') || '';
  let data;

  if (contentType.includes('application/json')) {
    try {
      data = await response.json();
    } catch {
      data = { detail: 'Server returned an invalid JSON response.' };
    }
  } else {
    const rawText = await response.text();
    const cleanText = rawText.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
    data = { detail: response.status >= 500
      ? 'The service is temporarily unavailable. Please try again.'
      : cleanText.slice(0, 300) || `Server returned HTTP ${response.status} (${response.statusText})` };
  }

  if (!response.ok) {
    const fallbackErrorText = window.formatStudioErrorMessage
      ? window.formatStudioErrorMessage(data, `Request failed with status ${response.status}`, response.status)
      : ((typeof data?.detail === 'string' ? data.detail : data?.detail?.message) || `Request failed with status ${response.status}`);
    if (response.status === 401) {
      const requestPath = (() => {
        try { return new URL(url, window.location.href).pathname; } catch { return String(url || ''); }
      })();
      if (requestPath !== '/api/auth/me' && !isVerifyingBillingReturn && !requestPath.startsWith('/api/billing/verify-order/')) {
        openAuthModal('Authentication required. Sign in or create an account to proceed.');
      }
      throw new Error(fallbackErrorText || 'Authentication required.');
    }
    if (response.status === 409 && (data?.code === 'SESSION_USER_MISMATCH' || /active account session changed/i.test(fallbackErrorText))) {
      void checkAuthStatus({ fromOtherTab: true });
      throw new Error(fallbackErrorText || 'Session changed in another tab. Please refresh before continuing.');
    }

    if (response.status === 402) {
      const errDetail = typeof data.detail === 'object' && data.detail !== null ? data.detail : data;
      const msg = (typeof errDetail.message === 'string' ? errDetail.message : '')
        || (typeof errDetail.detail === 'string' ? errDetail.detail : '')
        || 'Daily operation limit reached on Free Tier.';
      openUpgradeModal(msg);
      throw new Error(msg);
    }

    if (response.status === 413) {
      const detail = typeof data.detail === 'string' ? data.detail : data.detail?.message;
      const msg = detail || 'This file is larger than the upload limit for your plan. Please select a smaller document or compress it first.';
      showUserErrorModal('File Size Limit Exceeded', msg, { icon: 'Archive' });
      throw new Error(msg);
    }

    const requestError = new Error(fallbackErrorText);
    requestError.status = response.status;
    const retryAfterSeconds = Number(response.headers.get('retry-after'));
    if (Number.isFinite(retryAfterSeconds) && retryAfterSeconds > 0) requestError.retryAfterMs = Math.min(5000, retryAfterSeconds * 1000);
    throw requestError;
  }

  return data;
}

const SAFE_UPLOAD_CLONE_MAX_BYTES = 25 * 1024 * 1024;

async function toSafeUploadFile(file) {
  if (!file || typeof file.arrayBuffer !== 'function' || Number(file.size || 0) > SAFE_UPLOAD_CLONE_MAX_BYTES) {
    return file;
  }
  try {
    const buffer = await file.arrayBuffer();
    return new File([buffer], file.name || 'document.pdf', {
      type: file.type || 'application/pdf',
      lastModified: file.lastModified || Date.now(),
    });
  } catch {
    return file;
  }
}
window.toSafeUploadFile = toSafeUploadFile;

async function submitJobWithUploadProgress(form, operation, options, files, signal, onProgress) {
  const safeFiles = await Promise.all((files || []).map(toSafeUploadFile));
  if (form instanceof FormData && safeFiles.length && form.has('files')) {
    form.delete('files');
    safeFiles.forEach(file => form.append('files', file));
  }
  const idempotencyBytes = new Uint8Array(24);
  window.crypto.getRandomValues(idempotencyBytes);
  const idempotencyKey = Array.from(idempotencyBytes, byte => byte.toString(16).padStart(2, '0')).join('');
  const retrySubmission = async (request, { retryOnStall = true } = {}) => {
    for (let attempt = 0; ; attempt += 1) {
      try {
        return await request();
      } catch (error) {
        const transient = (error?.networkFailure && (retryOnStall || !error?.uploadStalled))
          || [502, 503, 504].includes(Number(error?.status));
        if (!transient || attempt >= 2 || signal?.aborted) throw error;
        const delayMs = attempt === 0 ? 250 : 750;
        updateProgress(2, null, `Temporary connection error. Retrying safely (${attempt + 1}/2)…`);
        await new Promise((resolve, reject) => {
          const timer = window.setTimeout(() => {
            signal?.removeEventListener('abort', onAbort);
            resolve();
          }, delayMs);
          const onAbort = () => {
            window.clearTimeout(timer);
            reject(new DOMException('The operation was aborted.', 'AbortError'));
          };
          if (signal?.aborted) onAbort();
          else signal?.addEventListener('abort', onAbort, { once: true });
        });
      }
    }
  };
  const totalDirectBytes = safeFiles.reduce((sum, file) => sum + Number(file?.size || 0), 0);
  const directUploadMaxDurationMs = Math.max(25000, Math.min(45000, Math.round((totalDirectBytes / (128 * 1024)) * 1000) + 12000));
  const useChunks = safeFiles.some(file => file.size > 10 * 1024 * 1024);
  if (!useChunks) {
    try {
      return await retrySubmission(() => safeFetch('/api/jobs', {
        method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: form, signal,
        uploadMaxDurationMs: directUploadMaxDurationMs,
        onUploadProgress: (loaded, total) => onProgress(loaded, total)
      }), { retryOnStall: false });
    } catch (directError) {
      const canFallbackChunked = !signal?.aborted
        && safeFiles.length > 0
        && safeFiles.every(file => Number(file?.size || 0) > 0)
        && (directError?.uploadStalled || directError?.networkFailure || [502, 503, 504].includes(Number(directError?.status)));
      if (!canFallbackChunked) throw directError;
      updateProgress(2, null, 'Switching to resumable chunked upload…');
    }
  }

  const totalBytes = safeFiles.reduce((sum, file) => sum + file.size, 0);
  const session = await safeFetch('/api/uploads/chunked', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ operation, files: safeFiles.map(file => ({ name: file.name, size: file.size })) }),
    signal
  });
  let completedBytes = 0;
  try {
    for (let fileIndex = 0; fileIndex < safeFiles.length; fileIndex += 1) {
      const file = safeFiles[fileIndex];
      const chunkCount = session.chunk_counts[fileIndex];
      for (let chunkIndex = 0; chunkIndex < chunkCount; chunkIndex += 1) {
        if (signal?.aborted) throw new DOMException('The operation was aborted.', 'AbortError');
        const start = chunkIndex * session.chunk_bytes;
        const chunk = file.slice(start, Math.min(file.size, start + session.chunk_bytes));
        $('#progress-status-title').textContent = `Uploading file ${fileIndex + 1} of ${safeFiles.length}…`;
        await retrySubmission(() => safeFetch(`/api/uploads/chunked/${encodeURIComponent(session.upload_id)}/${fileIndex}/${chunkIndex}`, {
          method: 'PUT', body: chunk, signal,
          onUploadProgress: (loaded, total) => onProgress(completedBytes + Math.min(loaded, total), totalBytes)
        }));
        completedBytes += chunk.size;
        onProgress(completedBytes, totalBytes);
      }
    }
    return await retrySubmission(() => safeFetch(`/api/uploads/chunked/${encodeURIComponent(session.upload_id)}/commit`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({ operation, options }), signal
    }));
  } catch (error) {
    try {
      await safeFetch(`/api/uploads/chunked/${encodeURIComponent(session.upload_id)}`, { method: 'DELETE' });
    } catch { /* the original upload error is more useful to the user */ }
    throw error;
  }
}

// ----------------------------------------------------------------------
// App Shell Layout & Sidebar Controller
// ----------------------------------------------------------------------

// Toggle Sidebar Collapse
$('#collapse-sidebar-btn').onclick = () => {
  if (window.matchMedia('(max-width: 900px)').matches && $('#sidebar')?.classList.contains('mobile-open')) {
    closeMobileSidebar();
    return;
  }
  $('#app-shell').classList.toggle('sidebar-collapsed');
};

// Workspace View Switcher (directory, workbench, Studio, AI and public pages)
const studioMobileOrigins = new Map();
let seoContentRequestVersion = 0;

function placeStudioControl(selector, slotId, mobile) {
  const slot = document.getElementById(slotId);
  // Once a control has moved into its mobile slot, selectors scoped to its
  // original parent no longer match it. Find it in the slot so a later
  // desktop resize can restore the same node and its event handlers.
  const control = document.querySelector(selector) || slot?.firstElementChild;
  if (!control || !slot) return;
  if (!studioMobileOrigins.has(control)) {
    studioMobileOrigins.set(control, { parent: control.parentElement, next: control.nextElementSibling });
  }
  const origin = studioMobileOrigins.get(control);
  if (mobile) {
    if (control.parentElement !== slot) {
      if (typeof slot.moveBefore === 'function') slot.moveBefore(control, null);
      else slot.appendChild(control);
    }
    return;
  }
  if (control.parentElement === origin.parent) return;
  if (origin.next?.parentElement === origin.parent) {
    if (typeof origin.parent.moveBefore === 'function') origin.parent.moveBefore(control, origin.next);
    else origin.parent.insertBefore(control, origin.next);
  } else if (typeof origin.parent.moveBefore === 'function') origin.parent.moveBefore(control, null);
  else origin.parent.appendChild(control);
}

function syncStudioBatchPanelLocation() {
  const mobile = window.matchMedia('(max-width: 900px)').matches;
  const shell = $('#app-shell');
  const organizing = $('#btn-mode-organize')?.classList.contains('active');
  const drawerOpen = shell?.classList.contains('studio-pages-open');
  const batchPanel = $('#organizer-batch-bar');
  placeStudioControl('#organizer-batch-bar', 'studio-mobile-batch-slot', mobile && organizing && drawerOpen && batchPanel && !batchPanel.hidden);
  syncStudioMobilePagesPanelPosition();
}
window.syncStudioBatchPanelLocation = syncStudioBatchPanelLocation;

let studioMobilePagesTop = null;
let studioMobileToolbarMeasureFrame = 0;

function updateStudioMobilePagesTop(toolbar) {
  const pagesPanel = $('#studio-thumbnails-bar');
  if (window.matchMedia('(max-width: 900px) and (max-height: 600px)').matches) {
    if (pagesPanel) pagesPanel.style.setProperty('--studio-mobile-pages-top', 'calc(8px + env(safe-area-inset-top, 0px))');
    return;
  }
  if (!toolbar?.isConnected) return;
  const toolbarRect = toolbar.getBoundingClientRect();
  if (toolbarRect.height <= 0) return;
  studioMobilePagesTop = Math.max(68, Math.ceil(toolbarRect.bottom + 8));
  if (pagesPanel) pagesPanel.style.setProperty('--studio-mobile-pages-top', `${studioMobilePagesTop}px`);
}

function scheduleStudioMobileToolbarMeasure() {
  if (studioMobileToolbarMeasureFrame) return;
  studioMobileToolbarMeasureFrame = requestAnimationFrame(() => {
    studioMobileToolbarMeasureFrame = 0;
    updateStudioMobilePagesTop($('#studio-toolbar'));
  });
}

function updateStudioCanvasAreaWidth(area) {
  if (!area?.isConnected) return;
  state.studio.canvasAreaWidth = area.clientWidth || 0;
}

const studioMobileToolbar = $('#studio-toolbar');
if (studioMobileToolbar && 'ResizeObserver' in window) {
  // ResizeObserver runs after layout. Cache the toolbar edge only when its
  // dimensions change so opening the 69-page drawer doesn't force a layout read.
  const studioMobileToolbarObserver = new ResizeObserver(() => {
    updateStudioMobilePagesTop(studioMobileToolbar);
  });
  studioMobileToolbarObserver.observe(studioMobileToolbar);
}

function syncStudioMobilePagesPanelPosition() {
  if (!window.matchMedia('(max-width: 900px)').matches || state.activeView !== 'studio') return;
  const pagesPanel = $('#studio-thumbnails-bar');
  if (!pagesPanel) return;
  if (window.matchMedia('(max-height: 600px)').matches) {
    // At high browser zoom, preserve a usable page drawer even when the
    // toolbar itself is taller than the remaining viewport.
    pagesPanel.style.setProperty('--studio-mobile-pages-top', 'calc(8px + env(safe-area-inset-top, 0px))');
    return;
  }
  if (studioMobilePagesTop === null) {
    scheduleStudioMobileToolbarMeasure();
    return;
  }
  pagesPanel.style.setProperty('--studio-mobile-pages-top', `${studioMobilePagesTop}px`);
}

function updateStudioMobilePageSummary() {
  const summary = $('#studio-mobile-page-summary');
  if (!summary) return;
  const page = Math.max(1, Number($('#page-jump-input')?.value) || 1);
  const total = Math.max(0, Number($('#page-total-indicator')?.textContent) || 0);
  summary.textContent = `Page ${page} of ${total}`;
}

function syncStudioMobileLayout() {
  const mobile = window.matchMedia('(max-width: 900px)').matches;
  placeStudioControl('.studio-primary-ribbon > .studio-tool-group[title="History"]', 'studio-mobile-history-slot', mobile);
  placeStudioControl('.studio-primary-ribbon > .studio-export-group', 'studio-mobile-export-slot', mobile);
  placeStudioControl('#page-indicator', 'studio-mobile-page-slot', mobile);
  placeStudioControl('.studio-primary-ribbon > .studio-tool-group[title="Zoom Controls"]', 'studio-mobile-zoom-slot', mobile);
  placeStudioControl('.studio-sub-ribbon .editor-style-group', 'studio-mobile-properties-slot', mobile);
  placeStudioControl('.studio-sub-ribbon .studio-tool-group[title="Page Operations"]', 'studio-mobile-page-actions-slot', mobile);

  if (!mobile) {
    $('#studio-mobile-properties-panel')?.setAttribute('hidden', '');
    $('#studio-mobile-pages-btn')?.setAttribute('aria-expanded', 'false');
    $('#studio-mobile-properties-btn')?.setAttribute('aria-expanded', 'false');
    $('#app-shell')?.classList.remove('studio-pages-open');
  }
  syncStudioBatchPanelLocation();
  updateStudioMobilePageSummary();
}

$('#studio-mobile-pages-btn')?.addEventListener('click', () => {
  const shell = $('#app-shell');
  if (!shell) return;
  const open = shell.classList.toggle('studio-pages-open');
  $('#studio-mobile-pages-btn')?.setAttribute('aria-expanded', String(open));
  $('#studio-mobile-properties-panel')?.setAttribute('hidden', '');
  $('#studio-mobile-properties-btn')?.setAttribute('aria-expanded', 'false');
  syncStudioBatchPanelLocation();
});

$('#studio-pages-toggle-btn')?.addEventListener('click', event => {
  const shell = $('#app-shell');
  if (!shell) return;
  const collapsed = shell.classList.toggle('studio-pages-collapsed');
  event.currentTarget.setAttribute('aria-expanded', String(!collapsed));
});

$('#studio-mobile-pages-close')?.addEventListener('click', () => {
  $('#app-shell')?.classList.remove('studio-pages-open');
  $('#studio-mobile-pages-btn')?.setAttribute('aria-expanded', 'false');
  syncStudioBatchPanelLocation();
});

$('#studio-mobile-properties-btn')?.addEventListener('click', () => {
  const panel = $('#studio-mobile-properties-panel');
  if (!panel) return;
  const open = panel.hidden;
  panel.hidden = !open;
  panel.setAttribute('aria-hidden', String(!open));
  $('#studio-mobile-properties-btn')?.setAttribute('aria-expanded', String(open));
  $('#app-shell')?.classList.remove('studio-pages-open');
  $('#studio-mobile-pages-btn')?.setAttribute('aria-expanded', 'false');
  syncStudioBatchPanelLocation();
  updateStudioMobilePageSummary();
});

$('#studio-mobile-properties-close')?.addEventListener('click', () => {
  $('#studio-mobile-properties-panel')?.setAttribute('hidden', '');
  $('#studio-mobile-properties-btn')?.setAttribute('aria-expanded', 'false');
});

let studioLayoutSyncFrame = 0;
let studioResizeRenderTimer = null;
function scheduleStudioLayoutSync() {
  if (studioLayoutSyncFrame) cancelAnimationFrame(studioLayoutSyncFrame);
  studioLayoutSyncFrame = requestAnimationFrame(() => {
    studioLayoutSyncFrame = 0;
    syncStudioMobileLayout();
    // Reparented controls can be measured before flex/grid styles settle during
    // a breakpoint transition. A second frame restores their desktop sizing.
    requestAnimationFrame(() => {
      syncStudioMobileLayout();
      scheduleStudioMobileToolbarMeasure();
    });
    clearTimeout(studioResizeRenderTimer);
    studioResizeRenderTimer = setTimeout(() => {
      if (state.activeView === 'studio' && state.studio.pdfDoc) {
        refreshVisibleStudioPages().catch(error => console.warn('Studio could not refresh pages after resize:', error));
      }
    }, 180);
  });
}
window.addEventListener('resize', scheduleStudioLayoutSync, { passive: true });
window.matchMedia('(max-width: 900px)').addEventListener?.('change', scheduleStudioLayoutSync);
let studioObservedViewportWidth = document.documentElement.clientWidth;
if ('ResizeObserver' in window) {
  const studioViewportObserver = new ResizeObserver(() => {
    const nextWidth = document.documentElement.clientWidth;
    if (nextWidth === studioObservedViewportWidth) return;
    studioObservedViewportWidth = nextWidth;
    scheduleStudioLayoutSync();
  });
  studioViewportObserver.observe(document.documentElement);
}
syncStudioMobileLayout();
const studioPageSummaryObserver = new MutationObserver(updateStudioMobilePageSummary);
['#page-jump-input', '#page-total-indicator', '#studio-page-count'].forEach(selector => {
  const node = $(selector);
  if (node) studioPageSummaryObserver.observe(node, { childList: true, subtree: true, characterData: true, attributes: true });
});
$('#page-jump-input')?.addEventListener('input', updateStudioMobilePageSummary);

const dedicatedWorkspaceViews = new Set(['settings', 'pricing', 'faq', 'feedback', 'history']);
let refreshFooterReveal = () => {};
const workspacePanelHosts = {
  settings: ['#settings-modal', '#settings-page-content'],
  pricing: ['#upgrade-modal', '#pricing-page-content'],
};

function appendPricingLimitsTable(panel) {
  if (!panel || $('#pricing-limits-table')) return;
  const operations = Object.entries(state.operations || {});
  if (!operations.length) return;
  const batchOperations = new Set(['merge', 'jpg_to_pdf', 'scan_pdf']);
  const photoMergeLimit = 12;
  const rows = operations.map(([operation, item]) => {
    const standardBatch = 10;
    const proBatch = 100;
    const maxFiles = operation === 'compare' ? 2 : operation === 'photo_merge' ? `2–${Math.min(photoMergeLimit, Number(state.planLimits.max_batch_files) || standardBatch)}`
      : batchOperations.has(operation) ? `${standardBatch} files (Free / Student & Educator / Exam Pass) · ${proBatch} files (All-In-One Pro & Developer)` : 1;
    const batchLabel = batchOperations.has(operation) ? `${maxFiles} per run` : `${maxFiles} file${maxFiles === 1 ? '' : 's'} per run`;
    const isAi = ['ai_chat', 'ai_extract', 'summarize', 'translate'].includes(operation);
    const quota = `${state.planLimits.free_operations_per_day} accepted server operations/day (Free)`;
    const pageLimit = isAi ? `${state.planLimits.ai_document_page_limit} pages/PDF${operation === 'ai_chat' ? `; question ≤${state.planLimits.ai_chat_question_max_chars} characters` : ''}` : 'Not an AI document tool';
    return `<tr><th scope="row" data-label="Tool">${escapeHtml(item.label || operation)}</th><td data-label="Batch">${batchLabel}</td><td data-label="File size">Guest ${state.planLimits.guest_max_file_size_mb} MB / Free no plan cap (service max ${state.planLimits.free_max_file_size_mb} MB) / Exam Pass ${state.planLimits.exam_pass_max_file_size_mb} MB / paid no plan cap (service max ${state.planLimits.pro_max_file_size_mb} MB)</td><td data-label="Daily allowance">${quota}</td><td data-label="Page limit">${pageLimit}</td></tr>`;
  }).join('');
  const section = document.createElement('section');
  section.id = 'pricing-limits-table';
  section.className = 'pricing-limits-section';
  section.innerHTML = `<h3>Per-tool upload and usage limits</h3>
    <p>Server submissions count as one daily operation per run. Browser-local processing does not use the daily server allowance. AI PDF workflows accept up to ${state.planLimits.ai_document_page_limit} pages per document; AI Chat questions are limited to ${state.planLimits.ai_chat_question_max_chars} characters. Provider, memory, and processing-time constraints may also apply.</p>
    <div class="pricing-limits-scroll" role="region" aria-label="Per-tool limits" tabindex="0"><table><thead><tr><th scope="col">Tool</th><th scope="col">Batch</th><th scope="col">File size</th><th scope="col">Daily allowance</th><th scope="col">Page limit</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  panel.appendChild(section);
}

function mountWorkspacePanel(name, inline) {
  const [selector, host] = workspacePanelHosts[name];
  const panel = $(selector);
  if (!panel) return;
  const target = inline ? $(host) : document.body;
  if (target && panel.parentNode !== target) target.appendChild(panel);
  panel.classList.toggle('workspace-inline-panel', inline);
  panel.classList.toggle('modal-backdrop', !inline);
  panel.hidden = !inline;
  if (name === 'settings') syncClientSideControls();
  if (name === 'pricing' && inline) appendPricingLimitsTable(panel.querySelector('.pricing-modal-card') || panel);
}

function switchWorkspaceView(view, extra = 'privacy', updateHistory = true, preserveOpenCloudModal = false, skipStudioRestore = false) {
  // The root route remains a useful entry point, but the Tool Desk is the
  // single canonical directory for all PDF tools.
  if (view === 'home') view = 'tool-desk';
  if (view !== 'desk') disconnectMobileActionLayoutObserver();
  if (view !== state.activeView) $('.toast-notice')?.remove();
  workspaceNavigationVersion += 1;
  if (!preserveOpenCloudModal && view !== 'cloud' && $('#cloud-modal')) $('#cloud-modal').hidden = true;
  if ($('#sidebar')?.classList.contains('mobile-open')) closeMobileSidebar();
  const mainArea = $('.main-area');
  if (mainArea && mainArea.scrollTop > 0) mainArea.scrollTo({ top: 0, behavior: 'auto' });
  if ((window.scrollY || document.documentElement.scrollTop) > 0) window.scrollTo({ top: 0, behavior: 'auto' });
  document.documentElement.classList.remove('footer-revealed');
  try { sessionStorage.setItem('paperplane-active-view', view); } catch { /* storage may be disabled */ }
  state.activeView = view;
  const workspaceTitles = {
    'tool-desk': 'PDF Tools',
    desk: state.operations[state.operation]?.label || 'PDF Tool',
    studio: 'PDF Studio',
    ai: 'AI Document Intelligence',
    download: updateHistory || window.location.pathname === '/download' ? 'Downloads' : 'Native Apps',
    pricing: 'Pricing',
    settings: 'Settings',
    faq: 'FAQ',
    feedback: 'Feedback',
    history: 'History',
    'api-docs': 'Developer API'
  };
  if (workspaceTitles[view]) document.title = `${workspaceTitles[view]} | Paperplane`;
  if (view === 'download') {
    const showWebDownloads = updateHistory || window.location.pathname === '/download';
    const appContent = $('#apps-waitlist-content');
    const webContent = $('#web-download-content');
    if (appContent) appContent.hidden = showWebDownloads;
    if (webContent) webContent.hidden = !showWebDownloads;
    const heading = $('#download-view-heading');
    if (heading) heading.textContent = showWebDownloads ? 'Downloads' : 'Native Apps Early Access';
    const badge = $('.download-badge-fast');
    if (badge) badge.textContent = showWebDownloads ? 'Web app available' : 'Native app waitlist';
    const crumbTool = $('#crumb-tool');
    if (crumbTool) crumbTool.textContent = showWebDownloads ? 'Downloads' : 'Native Apps Waitlist';
  }
  document.dispatchEvent(new CustomEvent('paperplane:workspace-view-changed', { detail: { view } }));
  const mobileViewLabels = { 'tool-desk': ['Tool Desk', 'Tool Desk workspace'], desk: ['PDF Tool', 'PDF Tool workspace'], studio: ['Studio', 'Studio workspace'], ai: ['AI', 'AI Intelligence workspace'], download: ['Apps', window.location.pathname === '/download' ? 'Downloads workspace' : 'Native Apps workspace'], pricing: ['Pricing', 'Pricing workspace'], settings: ['Settings', 'Settings workspace'], faq: ['FAQ', 'FAQ workspace'], feedback: ['Feedback', 'Feedback workspace'], history: ['History', 'History workspace'] };
  const mobileViewPill = $('#mobile-view-pill');
  if (mobileViewPill) {
    const [label, accessibleName] = mobileViewLabels[view] || ['Paperplane', 'Paperplane workspace'];
    mobileViewPill.textContent = label;
    mobileViewPill.title = accessibleName;
    const mobileViewPillStatus = $('#mobile-view-pill-sr');
    if (mobileViewPillStatus) mobileViewPillStatus.textContent = accessibleName;
  }
  $('#tab-tool-desk-view')?.classList.toggle('active', view === 'tool-desk');
  $('#tab-desk-view')?.classList.toggle('active', view === 'desk');
  $('#tab-studio-view')?.classList.toggle('active', view === 'studio');
  $('#tab-ai-view')?.classList.toggle('active', view === 'ai');
  $('#tab-download-view')?.classList.toggle('active', view === 'download');

  if ($('#view-home')) $('#view-home').hidden = view !== 'home';
  if ($('#view-tool-desk-directory')) $('#view-tool-desk-directory').hidden = view !== 'tool-desk';
  if ($('#view-tool-desk')) $('#view-tool-desk').hidden = view !== 'desk';
  if ($('#view-pdf-studio')) $('#view-pdf-studio').hidden = view !== 'studio';
  if ($('#view-ai-studio')) $('#view-ai-studio').hidden = view !== 'ai';
  if ($('#view-legal')) $('#view-legal').hidden = view !== 'legal';
  if ($('#view-api-docs')) $('#view-api-docs').hidden = view !== 'api-docs';
  if ($('#view-download')) $('#view-download').hidden = view !== 'download';
  for (const dedicatedView of dedicatedWorkspaceViews) {
    const section = document.getElementById('view-' + dedicatedView);
    if (section) section.hidden = dedicatedView !== view;
  }
  for (const name of Object.keys(workspacePanelHosts)) {
    const panel = $(workspacePanelHosts[name][0]);
    if (view === name || panel?.classList.contains('workspace-inline-panel')) {
      mountWorkspacePanel(name, view === name);
    }
  }
  $('.main-area')?.classList.toggle('studio-active', view === 'studio');
  $('#app-shell')?.classList.toggle('studio-active', view === 'studio');
  $('#app-shell')?.classList.toggle('ai-active', view === 'ai');
  $('#app-shell')?.classList.remove('public-info-active');
  document.documentElement.classList.toggle('studio-active', view === 'studio');
  document.body.classList.toggle('studio-active', view === 'studio');
  if (view === 'studio' && !state.studio.pdfDoc && !skipStudioRestore) {
    if (!document.body.classList.contains('auth-pending')) restoreStudioWorkspace();
    else showStudioLoading('Checking for saved PDF...');
  } else if (view === 'studio' && state.studio.pdfDoc) {
    if (window.PaperplaneSecurityForms) window.PaperplaneSecurityForms.currentFile = state.studio.srcFile;
    if (window.PaperplaneOptimization) window.PaperplaneOptimization.currentFile = state.studio.srcFile;
    requestAnimationFrame(() => {
      window.PaperplaneEditor?.canvas?.syncSize?.();
      window.PaperplaneEditor?.canvas?.redraw?.();
    });
  }
  if (!document.body.classList.contains('auth-pending')) {
    if (view === 'ai' && !aiWorkspaceRestored) restoreAiWorkspace();
  }
  if (view === 'ai' && state.filesOrigin === 'desk' && state.files.length) {
    saveToolSession(state.operation);
    state.files = [];
    state.filesOrigin = null;
  } else if (view === 'desk' && state.filesOrigin === 'ai') {
    const deskSession = toolSessionCache.get(state.operation);
    state.files = deskSession?.files ? [...deskSession.files] : [];
    state.filesOrigin = 'desk';
    if (typeof renderFiles === 'function') renderFiles();
    if (typeof updateButton === 'function') updateButton();
  }
  if (view === 'studio') syncStudioMobileLayout();
  else {
    $('#app-shell')?.classList.remove('studio-pages-open');
    $('#studio-mobile-properties-panel')?.setAttribute('hidden', '');
  }

  // SEO help belongs to the active tool route, never to the independent AI view.
  const seoSection = $('.seo-content');
  if (seoSection) {
    if (view === 'tool-desk' && seoSection.dataset.operation) {
      delete seoSection.dataset.operation;
      seoSection.replaceChildren();
      seoSection.style.display = 'none';
    } else {
      seoSection.style.display = (view === 'tool-desk' || view === 'desk') ? '' : 'none';
    }
  }

  // Dynamic Topbar Breadcrumb updates
  const crumbCat = $('#crumb-category');
  const crumbTool = $('#crumb-tool');
  if (view === 'home') {
    $('#app-shell')?.classList.add('sidebar-collapsed');
    if (crumbCat) crumbCat.textContent = 'All Tools';
    if (crumbTool) crumbTool.textContent = 'Directory';
    if (updateHistory && window.history.pushState && window.location.pathname !== '/') {
      window.history.pushState({ view: 'home' }, '', '/');
    }
  } else if (view === 'tool-desk') {
    if (crumbCat) crumbCat.textContent = 'Workspace';
    if (crumbTool) crumbTool.textContent = 'Tool Desk';
    renderToolDeskDirectory();
    if (updateHistory && window.history.pushState && window.location.pathname !== '/tool-desk') {
      window.history.pushState({ view: 'tool-desk' }, '', '/tool-desk');
    }
  } else if (dedicatedWorkspaceViews.has(view)) {
    if (crumbCat) crumbCat.textContent = 'Workspace';
    const title = document.getElementById('view-' + view)?.querySelector('h1, h2.workspace-fallback-heading')?.textContent || 'Paperplane';
    if (crumbTool) crumbTool.textContent = title;
    document.title = title + ' | Paperplane';
    if (view === 'settings') switchSettingsTab('account');
    if (updateHistory && window.location.pathname !== '/' + view) {
      window.history.pushState({ view }, '', '/' + view);
    }
  } else if (view === 'legal') {
    if (crumbCat) crumbCat.textContent = 'Compliance';
    const legalSlug = normalizeLegalTabSlug(extra);
    const meta = LEGAL_TABS_META[legalSlug];
    if (crumbTool) crumbTool.textContent = meta.crumb;
    document.title = meta.pageTitle;
    switchFullLegalTab(legalSlug, false);
    if (updateHistory && window.history.pushState) {
      if (window.location.pathname !== meta.path) {
        window.history.pushState({ view: 'legal', extra: legalSlug }, '', meta.path);
      }
    }
  } else if (view === 'api-docs') {
    if (crumbCat) crumbCat.textContent = 'Developers';
    if (crumbTool) crumbTool.textContent = 'REST API v1 reference';
    if (updateHistory && window.history.pushState) {
      if (window.location.pathname !== '/developers') {
        window.history.pushState({ view: 'api-docs' }, '', '/developers');
      }
    }
  } else if (view === 'download') {
    if (crumbCat) crumbCat.textContent = 'Apps';
    if (crumbTool) crumbTool.textContent = (updateHistory || window.location.pathname === '/download') ? 'Downloads' : 'Native Apps Waitlist';
    if (updateHistory && window.history.pushState) {
      if (window.location.pathname !== '/download') {
        window.history.pushState({ view: 'download' }, '', '/download');
      }
    }
  } else if (view === 'desk') {
    if (crumbCat) crumbCat.textContent = state.operations[state.operation]?.category || 'Organize PDF';
    if (crumbTool) crumbTool.textContent = state.operations[state.operation]?.label || 'Merge PDF';
    if (updateHistory && window.history.pushState) {
      const targetPath = operationPath(state.operation);
      if (window.location.pathname !== targetPath) {
        window.history.pushState({ view: 'desk', op: state.operation }, '', targetPath);
      }
    }
  } else if (view === 'studio') {
    if (crumbCat) crumbCat.textContent = 'Workspace';
    if (crumbTool) crumbTool.textContent = 'Advanced PDF Studio';
    if (updateHistory && window.history.pushState && window.location.pathname !== '/studio') {
      window.history.pushState({ view: 'studio' }, '', '/studio');
    }
  } else if (view === 'ai') {
    if (crumbCat) crumbCat.textContent = 'Workspace';
    if (crumbTool) crumbTool.textContent = 'AI Document Intelligence';
    if (typeof updateAiDocBar === 'function') updateAiDocBar();
    if (updateHistory && window.location.pathname !== '/ai-intelligence') {
      window.history.pushState({ view: 'ai' }, '', '/ai-intelligence');
    }
  }

  if (view === 'studio' && !state.studio.pdfDoc && !state.studio.isLoading) showStudioEmptyState();

  // Update mobile bottom navigation bar active button
  const mobMap = {
    'tool-desk': '#mob-nav-desk',
    studio: '#mob-nav-studio',
    ai: '#mob-nav-ai',
    download: '#mob-nav-download'
  };
  $$('.mobile-nav-btn').forEach(b => b.classList.remove('active'));
  if (mobMap[view]) {
    $(mobMap[view])?.classList.add('active');
  }
  if (typeof syncVisiblePageHeading === 'function') syncVisiblePageHeading();
  refreshFooterReveal();
}

function showStudioEmptyState() {
  const area = $('#studio-canvas-area');
  if (area && !state.studio.pdfDoc && !area.querySelector('.studio-empty-state')) {
    const empty = document.createElement('div');
    empty.className = 'studio-empty-state';
    empty.innerHTML = '<h2>No document open</h2><p>Open PDF, Import, or start a New Page.</p><div><button type="button" class="studio-empty-open">Open PDF</button><button type="button" class="studio-empty-new">New Page</button></div>';
    area.appendChild(empty);
    empty.querySelector('.studio-empty-open')?.addEventListener('click', () => $('#studio-upload-btn')?.click());
    empty.querySelector('.studio-empty-new')?.addEventListener('click', async () => {
      if (!await confirmReplacingStudioDocument()) return;
      loadDocumentIntoStudio(new File([generateBlankA4PdfBytes()], 'blank-page.pdf', { type: 'application/pdf' }));
    });
  }
}

// Navigation event bindings
$('#tab-tool-desk-view')?.addEventListener('click', () => switchWorkspaceView('tool-desk'));
$('#tab-studio-view')?.addEventListener('click', () => switchWorkspaceView('studio'));
$('#tab-ai-view')?.addEventListener('click', () => switchWorkspaceView('ai'));
$('#tab-download-view')?.addEventListener('click', () => switchWorkspaceView('download'));
$('#download-back-btn')?.addEventListener('click', () => switchWorkspaceView('home'));
$('#open-studio-btn')?.addEventListener('click', () => switchWorkspaceView('studio'));
$('#btn-back-to-home')?.addEventListener('click', () => {
  $$('#sidebar-tools-container .nav-tool.active').forEach(el => el.classList.remove('active'));
  switchWorkspaceView('home');
});
$('#result-home-btn')?.addEventListener('click', () => switchWorkspaceView('home'));
$('#result-restart-btn')?.addEventListener('click', resetJobWorkflow);
$$('.brand').forEach(b => b.addEventListener('click', (e) => { e.preventDefault(); switchWorkspaceView('home'); }));

function clearResultPanel() {
  releaseTranslationResultObjectUrl();
  const resEl = $('#result');
  if (resEl) {
    resEl.hidden = true;
    resEl.className = 'result-card';
  }
  const resContent = $('#result-content');
  if (resContent) resContent.replaceChildren();
  const resMeta = $('#result-meta');
  if (resMeta) resMeta.textContent = '';
  const dlLink = $('#result-download-link');
  if (dlLink) {
    const cached = [...toolSessionCache.values()].some(session => session.result?.downloadUrl === dlLink.href);
    if (dlLink.href && dlLink.href.startsWith('blob:') && !cached) {
      try { URL.revokeObjectURL(dlLink.href); } catch (e) { /* ignore */ }
    }
    dlLink.href = '#';
    dlLink.removeAttribute('download');
    dlLink.onclick = null;
  }
  const studioBtn = $('#result-view-studio-btn');
  if (studioBtn) {
    studioBtn.hidden = true;
    studioBtn.onclick = null;
  }
  if ($('#dropzone')) $('#dropzone').hidden = state.operation === 'html_to_pdf';
  state.activeToolResult = null;
}

function clearResultAndStudio() {
  clearResultPanel();

  // Reset Studio Document State across operations
  if (state.studio) {
    if (state.studio.pageObserver) state.studio.pageObserver.disconnect();
    state.studio.pageRenderTasks.forEach(task => { try { task.cancel(); } catch { /* ignore completed tasks */ } });
    state.studio.pageRenderTasks.clear();
    state.studio.pageRenderQueues.clear();
    state.studio.renderedPages.clear();
    const previousDoc = state.studio.pdfDoc;
    state.studio.pdfDoc = null;
    if (previousDoc && typeof previousDoc.destroy === 'function') {
      try { previousDoc.destroy(); } catch (e) { /* ignore */ }
    }
    state.studio.totalCount = 0;
    state.studio.currentPage = 1;
    state.studio.srcFile = null;
    updateStudioAiHandoffButton();
  }
  if (window.PaperplaneEditor && typeof window.PaperplaneEditor.loadDocument === 'function') {
    try { window.PaperplaneEditor.loadDocument(null, 'document.pdf', 0); } catch (e) { /* ignore */ }
  }
  if (window.PaperplanePageOrganizer && typeof window.PaperplanePageOrganizer.loadDocument === 'function') {
    try { window.PaperplanePageOrganizer.loadDocument(null, null, '', 0); } catch (e) { /* ignore */ }
  }
  const studioThumbs = $('#studio-thumbnails-container');
  if (studioThumbs) studioThumbs.replaceChildren();
  const studioPageStack = $('#studio-page-stack');
  const drawCanvas = $('#pdf-draw-canvas');
  if (studioPageStack) {
    studioPageStack.innerHTML = '<section class="page-render-wrapper studio-page-sheet" id="page-render-wrapper" data-page="1" aria-label="Page 1"><div class="studio-page-loading">No document open</div><canvas id="pdf-canvas" class="pdf-page-canvas"></canvas></section>';
    if (drawCanvas) studioPageStack.firstElementChild.appendChild(drawCanvas);
  }
  const studioCount = $('#studio-page-count');
  if (studioCount) studioCount.textContent = '0';
  const pageIndicator = $('#page-indicator');
  if (pageIndicator) {
    const jump = $('#page-jump-input');
    const total = $('#page-total-indicator');
    if (jump) { jump.value = '0'; jump.disabled = true; }
    if (total) total.textContent = '0';
  }
  clearLocalWorkMarkerIfEmpty();
}

function resetJobWorkflow() {
  const selectedTranslationLanguage = state.operation === 'translate' ? $('#target_language')?.value : null;
  state.files = [];
  state.splitPageCount = null;
  toolSessionCache.delete(state.operation);
  const form = $('#job-form');
  if (form) form.reset();
  renderFiles();
  renderOptions();
  if (selectedTranslationLanguage && $('#target_language')) $('#target_language').value = selectedTranslationLanguage;
  updateButton();
  if ($('#progress-card')) $('#progress-card').hidden = true;
  clearResultPanel();
  clearLocalWorkMarkerIfEmpty();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

// Category Navigation Switcher in Sidebar
$$('.nav-category-tab').forEach(button => {
  button.onclick = () => {
    $$('.nav-category-tab').forEach(b => b.classList.remove('active'));
    button.classList.add('active');
    state.category = button.dataset.category;
    renderSidebarTools();
    if (state.category === 'Photo') {
      switchWorkspaceView('tool-desk');
      $('#tool-desk-directory-filters [data-desk-category="photo"]')?.click();
    } else if (state.category === 'All') {
      const allPill = $('#tool-desk-directory-filters [data-desk-category="all"]');
      $$('#tool-desk-directory-filters .filter-pill').forEach(item => item.classList.toggle('active', item === allPill));
      if (typeof renderToolDeskDirectory === 'function') renderToolDeskDirectory('all');
    }
  };
});

function renderSidebarTools() {
  const container = $('#sidebar-tools-container');
  if (!container) return;
  const cat = state.category;
  let toolKeys = [];

  // Keep the suite badges sourced from the same operation lists as the
  // sidebar, so totals cannot drift from the live server catalog.
  $$('.nav-category-tab').forEach(button => {
    const category = button.dataset.category;
    const keys = category === 'All' ? Object.keys(state.operations) : (CATEGORY_MAP[category] || []);
    const count = keys.filter(key => Boolean(state.operations[key])).length;
    const badge = button.querySelector('.nav-cat-badge');
    if (badge) badge.textContent = String(count);
  });

  if (cat === 'All') {
    toolKeys = Object.keys(state.operations).filter(key => !AI_WORKSPACE_FEATURE_OPERATIONS.has(key));
  } else {
    toolKeys = (CATEGORY_MAP[cat] || []).filter(key => !AI_WORKSPACE_FEATURE_OPERATIONS.has(key));
  }

  let extraAiLink = '';
  if (cat === 'AI') {
    extraAiLink = `<button type="button" class="sidebar-tool-item" data-workspace-view="ai" style="border-style:dashed;">Open AI Intelligence (Chat, Smart Metadata, Brief)</button>`;
  }

  container.innerHTML = extraAiLink + toolKeys.map(key => {
    const item = state.operations[key] || { label: key };
    const isActive = key === state.operation;
    return `
      <button type="button" class="sidebar-tool-item ${isActive ? 'active' : ''}" data-select-operation="${escapeHtml(key)}">
        ${escapeHtml(item.label || key)}
      </button>
    `;
  }).join('');
}

// ----------------------------------------------------------------------
// Tool Desk catalog and category navigation.
// ----------------------------------------------------------------------

const HOME_CATEGORIES = [
  {
    id: 'organize',
    title: 'Organize PDF',
    badge: '7 Tools',
    iconColor: '#ff4b26',
    ops: ['merge', 'split', 'remove', 'rotate', 'organize', 'scan_pdf', 'grayscale']
  },
  {
    id: 'optimize',
    title: 'Optimize PDF',
    badge: '3 Tools',
    iconColor: '#10b981',
    ops: ['compress', 'repair', 'ocr']
  },
  {
    id: 'convert',
    title: 'Convert PDF',
    badge: '12 Tools',
    iconColor: '#3b82f6',
    ops: [
      'pdf_to_word', 'word_to_pdf', 'pdf_to_excel', 'excel_to_pdf',
      'pdf_to_powerpoint', 'powerpoint_to_pdf', 'pdf_to_jpg', 'jpg_to_pdf',
      'html_to_pdf', 'pdf_to_pdfa', 'pdf_to_text', 'pdf_to_markdown'
    ]
  },
  {
    id: 'edit',
    title: 'Edit PDF',
    badge: '8 Tools',
    iconColor: '#f59e0b',
    ops: ['page_numbers', 'watermark', 'crop', 'compare', 'edit', 'annotate', 'flatten', 'metadata']
  },
  {
    id: 'security',
    title: 'Sign & Protect',
    badge: '6 Tools',
    iconColor: '#8b5cf6',
    ops: ['protect', 'unlock', 'sign', 'forms', 'redact', 'mask_aadhaar']
  },
  {
    id: 'ai',
    title: 'PDF Intelligence',
    badge: '4 Tools',
    iconColor: '#ec4899',
    ops: ['ai_chat', 'summarize', 'ai_extract', 'translate']
  },
  {
    id: 'photo',
    title: 'Photo & Exam Tools',
    badge: '4 Tools',
    iconColor: '#06b6d4',
    ops: ['photo_resizer', 'photo_compress', 'photo_resize', 'photo_merge']
  }
];

// Chat, Smart Metadata, and Executive Brief share the AI Intelligence workspace.
// Keep legacy tool routes alive, but list these workflows only in that workspace.
const AI_WORKSPACE_FEATURE_OPERATIONS = new Set(['ai_chat', 'ai_extract', 'summarize']);

function getToolIconSvg(opId) {
  const icons = {
    merge: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="2" width="12" height="15" rx="2"></rect><rect x="8" y="7" width="12" height="15" rx="2"></rect><path d="M12 11h4"></path><path d="M14 9v4"></path></svg>`,
    split: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3v18"></path><path d="M18 3v18"></path><path d="m14 9-4 6"></path><circle cx="6" cy="6" r="3"></circle><circle cx="18" cy="18" r="3"></circle></svg>`,
    remove: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16"></path><path d="M10 11v6"></path><path d="M14 11v6"></path><path d="M5 7l1 12a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2l1-12"></path><path d="M9 7V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v3"></path></svg>`,
    rotate: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.85.83 6.72 2.24L21 8"></path><path d="M21 3v5h-5"></path></svg>`,
    organize: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7"></rect><rect x="14" y="3" width="7" height="7"></rect><rect x="14" y="14" width="7" height="7"></rect><rect x="3" y="14" width="7" height="7"></rect></svg>`,
    scan_pdf: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7V5a2 2 0 0 1 2-2h2"></path><path d="M17 3h2a2 2 0 0 1 2 2v2"></path><path d="M21 17v2a2 2 0 0 1-2 2h-2"></path><path d="M7 21H5a2 2 0 0 1-2-2v-2"></path><line x1="7" y1="12" x2="17" y2="12"></line></svg>`,
    compress: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 14 10 14 10 20"></polyline><polyline points="20 10 14 10 14 4"></polyline><line x1="14" y1="10" x2="21" y2="3"></line><line x1="3" y1="21" x2="10" y2="14"></line></svg>`,
    repair: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m14.7 6.3 3 3-9.4 9.4H5.3v-3l9.4-9.4Z"></path><path d="M18 3a3 3 0 0 1 3 3c0 .8-.3 1.5-.8 2L18 6l-2-2 2-2c.5-.5 1.2-.8 2-.8Z"></path></svg>`,
    ocr: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"></path><circle cx="12" cy="12" r="3"></circle></svg>`,
    pdf_to_word: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="9" y1="15" x2="15" y2="15"></line></svg>`,
    word_to_pdf: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><path d="M9 13h6"></path></svg>`,
    protect: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>`,
    unlock: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 9.9-1"></path></svg>`,
    sign: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m19 21-7-4-7 4V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v16z"></path><line x1="12" y1="11" x2="12" y2="17"></line></svg>`,
    watermark: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><path d="m4.93 4.93 14.14 14.14"></path></svg>`,
    ai_chat: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path></svg>`,
    summarize: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="6" x2="21" y2="6"></line><line x1="8" y1="12" x2="21" y2="12"></line><line x1="8" y1="18" x2="21" y2="18"></line><line x1="3" y1="6" x2="3.01" y2="6"></line><line x1="3" y1="12" x2="3.01" y2="12"></line><line x1="3" y1="18" x2="3.01" y2="18"></line></svg>`,
    translate: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m5 8 6 6"></path><path d="m4 14 6-6 2-3"></path><path d="M2 5h12"></path><path d="M7 2h1"></path><path d="m22 22-5-10-5 10"></path><path d="M14 18h6"></path></svg>`,
    photo_resizer: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect><circle cx="8.5" cy="8.5" r="1.5"></circle><polyline points="21 15 16 10 5 21"></polyline></svg>`,
    photo_compress: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 14.899A7 7 0 1 1 15.71 8h1.79a4.5 4.5 0 0 1 2.5 8.242"></path><path d="M12 12v9"></path><path d="m8 17 4 4 4-4"></path></svg>`,
    photo_resize: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"></polyline><polyline points="9 21 3 21 3 15"></polyline><line x1="21" y1="3" x2="14" y2="10"></line><line x1="3" y1="21" x2="10" y2="14"></line></svg>`,
    photo_merge: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="9" height="18" rx="2"></rect><rect x="13" y="3" width="9" height="18" rx="2"></rect><path d="M11 12h2"></path></svg>`,
    mask_aadhaar: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path></svg>`,
    grayscale: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><path d="M12 2a10 10 0 0 1 0 20z" fill="currentColor"></path></svg>`,
    flatten: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"></rect><line x1="9" y1="9" x2="15" y2="15"></line><line x1="15" y1="9" x2="9" y2="15"></line></svg>`,
    metadata: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><circle cx="12" cy="13" r="2"></circle><path d="M12 9v1"></path><path d="M12 16v1"></path></svg>`
  };
  return icons[opId] || `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline></svg>`;
}

function renderHomeToolsGrid(filterCategory = 'all', searchQuery = '') {
  const catalogEl = $('#home-tools-catalog');
  if (!catalogEl) return;

  const normalizedQuery = searchQuery.trim().toLowerCase();
  let totalVisible = 0;
  let html = '';

  HOME_CATEGORIES.forEach(cat => {
    if (filterCategory !== 'all' && cat.id !== filterCategory) return;

    const visibleOps = cat.ops.filter(opId => {
      const op = state.operations[opId];
      if (!op || AI_WORKSPACE_FEATURE_OPERATIONS.has(opId)) return false;
      if (!normalizedQuery) return true;
      return op.label.toLowerCase().includes(normalizedQuery) ||
             (op.description && op.description.toLowerCase().includes(normalizedQuery)) ||
             opId.toLowerCase().includes(normalizedQuery);
    });

    if (!visibleOps.length) return;
    totalVisible += visibleOps.length;

    html += `
      <section class="home-cat-section" data-cat="${cat.id}">
        <div class="home-cat-header">
          <div class="home-cat-title-group">
            <h2 class="home-cat-title" style="--cat-accent: ${cat.iconColor}">${cat.title}</h2>
            <span class="home-cat-count">${visibleOps.length} ${visibleOps.length === 1 ? 'tool' : 'tools'}</span>
          </div>
        </div>
        <div class="home-cat-grid">
          ${visibleOps.map(opId => {
            const op = state.operations[opId];
            const isAvailable = op.available !== false && op.status !== 'DEPENDENCY_MISSING';
            const badgeText = isAvailable ? 'Ready' : (op.prerequisite || 'Engine Required');
            const badgeClass = isAvailable ? 'ready' : 'prereq';
            return `
              <a class="home-tool-card" href="${escapeHtml(operationPath(opId))}" data-select-operation="${escapeHtml(opId)}">
                <div class="home-tool-icon" style="background: ${cat.iconColor}1a; color: ${cat.iconColor};">
                  ${getToolIconSvg(opId)}
                </div>
                <div class="home-tool-body">
        <h3 class="home-tool-title">${escapeHtml(op.label || opId)}</h3>
        <p class="home-tool-desc">${escapeHtml(op.description || 'Fast, sovereign document processing.')}</p>
                  <div class="home-tool-footer">
            <span class="home-status-badge ${badgeClass}">${escapeHtml(badgeText)}</span>
                    <span class="home-tool-arrow">→</span>
                  </div>
                </div>
              </a>
            `;
          }).join('')}
        </div>
      </section>
    `;
  });

  if (totalVisible === 0) {
    html = `
      <div class="home-no-results">
        <div class="no-results-icon">Search</div>
        <h3>No tools matched “${escapeHtml(searchQuery)}”</h3>
        <p>Try searching for "merge", "split", "word", "compress", or "sign".</p>
        <button type="button" class="btn-primary-action" data-reset-home-search>Clear Search</button>
      </div>
    `;
  }

  catalogEl.innerHTML = html;

  const searchMeta = $('#home-search-meta');
  if (searchMeta) {
    if (normalizedQuery) {
      searchMeta.hidden = false;
      $('#home-search-count').textContent = totalVisible;
      $('#home-search-query').textContent = searchQuery;
    } else {
      searchMeta.hidden = true;
    }
  }
}

function renderToolDeskDirectory(category = null, searchQuery = null) {
  const catalog = $('#tool-desk-tools-catalog');
  if (!catalog) return;
  const activeFilter = category || $('#tool-desk-directory-filters .filter-pill.active')?.dataset.deskCategory || 'all';
  const query = (searchQuery ?? $('#tool-desk-search')?.value ?? '').trim().toLowerCase();
  let totalVisible = 0;
  const sections = HOME_CATEGORIES.map(cat => {
    if (activeFilter !== 'all' && cat.id !== activeFilter) return '';
    const matchingOps = cat.ops.filter(id => {
      const op = state.operations[id];
      if (!op) return false;
      return !query || `${op.label} ${op.description || ''} ${id}`.toLowerCase().includes(query);
    });
    const workspaceOps = matchingOps.filter(id => AI_WORKSPACE_FEATURE_OPERATIONS.has(id));
    const ops = matchingOps.filter(id => !AI_WORKSPACE_FEATURE_OPERATIONS.has(id));
    const categoryCountLabel = workspaceOps.length
      ? `${ops.length} ${ops.length === 1 ? 'tool' : 'tools'} + ${workspaceOps.length} in AI Intelligence`
      : `${ops.length} ${ops.length === 1 ? 'tool' : 'tools'}`;
    if (!matchingOps.length) return '';
    totalVisible += matchingOps.length;
    const workspaceNote = cat.id === 'ai' && workspaceOps.length
      ? `<aside class="tool-desk-ai-workspace-note"><strong>AI Intelligence</strong><span>Chat with a PDF, extract Smart Metadata, and create an Executive Brief in one workspace.</span><a href="/ai-intelligence">Open AI Intelligence</a></aside>`
      : '';
    return `<section class="home-cat-section" data-cat="${cat.id}">
      <div class="home-cat-header"><div class="home-cat-title-group"><h2 class="home-cat-title" style="--cat-accent:${cat.iconColor}">${escapeHtml(cat.title)}</h2><span class="home-cat-count">${escapeHtml(categoryCountLabel)}</span></div></div>
      ${workspaceNote}<div class="home-cat-grid">${ops.map(id => {
        const op = state.operations[id];
        const available = op.available !== false && !['DEPENDENCY_MISSING', 'SERVICE_UNAVAILABLE'].includes(op.status);
        const badge = available ? 'Ready' : (op.prerequisite || 'Temporarily unavailable');
        return `<a class="home-tool-card" href="${escapeHtml(operationPath(id))}" data-select-operation="${escapeHtml(id)}">
          <span class="home-tool-icon" style="background:${cat.iconColor}1a;color:${cat.iconColor}">${getToolIconSvg(id)}</span>
          <span class="home-tool-body"><span class="home-tool-title">${escapeHtml(op.label)}</span><span class="home-tool-desc">${escapeHtml(op.description || 'Fast, private PDF processing.')}</span>
          <span class="home-tool-footer"><span class="home-status-badge ${available ? 'ready' : 'prereq'}">${escapeHtml(badge)}</span><span class="home-tool-arrow" aria-hidden="true">→</span></span></span></a>`;
      }).join('')}</div></section>`;
  }).join('');
  catalog.innerHTML = totalVisible ? sections : `<div class="home-no-results"><h2>No matching tools</h2><p>Try “merge”, “compress”, “sign”, or choose another category.</p><button type="button" class="btn-primary-action" id="tool-desk-reset-search">Clear search</button></div>`;
  const meta = $('#tool-desk-search-meta');
  if (meta) meta.textContent = `${totalVisible} ${totalVisible === 1 ? 'tool' : 'tools'}${query ? ` found for “${$('#tool-desk-search')?.value.trim()}”` : ' available'}`;
  const totalDistinctTools = Object.keys(state.operations).length;
  const countBadge = $('#view-tool-desk-directory .tool-category-badge');
  if (countBadge) countBadge.textContent = `${totalDistinctTools} PDF TOOLS`;
  const allFilter = $('#tool-desk-directory-filters [data-desk-category="all"]');
  if (allFilter) allFilter.textContent = `All ${totalDistinctTools} Tools`;
  $('#tool-desk-reset-search')?.addEventListener('click', () => {
    const input = $('#tool-desk-search');
    if (input) input.value = '';
    const all = $('#tool-desk-directory-filters [data-desk-category="all"]');
    $$('#tool-desk-directory-filters .filter-pill').forEach(item => item.classList.toggle('active', item === all));
    renderToolDeskDirectory('all', '');
  });
}

function initToolDeskDirectory() {
  $('#tool-desk-search')?.addEventListener('input', () => renderToolDeskDirectory());
  $$('#tool-desk-directory-filters [data-desk-category]').forEach(button => button.addEventListener('click', () => {
    $$('#tool-desk-directory-filters .filter-pill').forEach(item => item.classList.toggle('active', item === button));
    renderToolDeskDirectory(button.dataset.deskCategory);
  }));
}

function initHomeSearchAndFilter() {
  const searchInput = $('#home-search-input');
  const clearBtn = $('#home-search-clear');
  const resetBtn = $('#home-reset-search-btn');

  if (searchInput) {
    searchInput.addEventListener('input', () => {
      const q = searchInput.value;
      if (clearBtn) clearBtn.hidden = !q;
      const activePill = $('.home-filter-pills .filter-pill.active');
      const cat = activePill ? activePill.dataset.category : 'all';
      renderHomeToolsGrid(cat, q);
    });
  }

  if (clearBtn) {
    clearBtn.addEventListener('click', resetHomeSearch);
  }
  if (resetBtn) {
    resetBtn.addEventListener('click', resetHomeSearch);
  }

  $$('.home-filter-pills .filter-pill').forEach(pill => {
    pill.addEventListener('click', () => {
      $$('.home-filter-pills .filter-pill').forEach(p => p.classList.remove('active'));
      pill.classList.add('active');
      const cat = pill.dataset.category;
      const q = searchInput ? searchInput.value : '';
      renderHomeToolsGrid(cat, q);
    });
  });
}

function resetHomeSearch() {
  const searchInput = $('#home-search-input');
  if (searchInput) searchInput.value = '';
  const clearBtn = $('#home-search-clear');
  if (clearBtn) clearBtn.hidden = true;
  const activePill = $('.home-filter-pills .filter-pill.active');
  const cat = activePill ? activePill.dataset.category : 'all';
  renderHomeToolsGrid(cat, '');
}

function activateHomeCategoryFilter(category) {
  const normalized = String(category || 'all').toLowerCase();
  $$('.home-filter-pills .filter-pill').forEach(pill => {
    const active = pill.dataset.category === normalized;
    pill.classList.toggle('active', active);
    pill.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  renderHomeToolsGrid(normalized);
}

async function syncSeoContent(operation) {
  const section = $('.seo-content');
  if (!section || !operation || section.dataset.operation === operation) return;
  delete section.dataset.operation;

  const requestVersion = ++seoContentRequestVersion;
  const operationLabel = state.operations[operation]?.label || operation;
  const isCurrentRequest = () => (
    requestVersion === seoContentRequestVersion && state.operation === operation
  );
  document.title = `${operationLabel} | Paperplane`;
  section.setAttribute('aria-busy', 'true');
  // Do not leave the previously selected tool's SEO heading visible while
  // the current route content loads or when its request fails.
  section.replaceChildren();

  try {
    const context = await safeFetch(`/api/seo/${encodeURIComponent(operation)}`);
    if (!isCurrentRequest()) return;
    const related = (context.related || []).map(relatedId => {
      const related = state.operations[relatedId] || { label: relatedId };
      const slug = TOOL_SLUGS[relatedId] || relatedId;
      return `<a class="seo-related-link" href="/${slug}">${escapeHtml(related.label)}</a>`;
    }).join(' ');
    const faqs = (context.faqs || []).map(([question, answer]) => (
      `<details class="seo-faq-item"><summary>${escapeHtml(question)}</summary><p>${escapeHtml(answer)}</p></details>`
    )).join('');
    const stepGuidance = [
      'Use the inputs above to choose your source file or provide the content this tool needs.',
      'Review the controls shown on this page and complete any required settings. Some choices appear after a file is selected.',
      'Run the tool, check the result details, and download the output from the result panel.'
    ];
    const steps = (context.how_to || []).map((step, index) => (
      `<article class="seo-howto-step"><span>${String(index + 1).padStart(2, '0')}</span><h3>${escapeHtml(step)}</h3><p>${escapeHtml(stepGuidance[index] || stepGuidance[1])}</p></article>`
    )).join('');

    section.innerHTML = `
      <div class="seo-content-inner">
        <div class="seo-eyebrow">${escapeHtml(context.category)} · privacy-first workflow</div>
        <h2 id="seo-page-heading">${escapeHtml(context.heading)}</h2>
        <p class="seo-lede">${escapeHtml(context.intro)}</p>
        <div class="seo-howto-grid">${steps}</div>
        <div class="seo-faq"><h3>Frequently asked questions</h3>${faqs}</div>
        <nav class="seo-related" aria-label="Related PDF tools"><strong>Related tools</strong>${related}</nav>
      </div>`;
    section.dataset.operation = operation;
    section.removeAttribute('aria-busy');
    if (context.title) document.title = context.title;
    if (typeof syncVisiblePageHeading === 'function') syncVisiblePageHeading();
  } catch (error) {
    if (!isCurrentRequest()) return;
    section.removeAttribute('aria-busy');
    console.warn('Could not refresh SEO content for operation:', operation, error);
  }
}

function addEndpointTableMobileLabels() {
  document.querySelectorAll('.endpoints-table').forEach(table => {
    const headers = [...table.querySelectorAll('thead th')].map(cell => cell.textContent.trim());
    table.querySelectorAll('tbody tr').forEach(row => {
      [...row.cells].forEach((cell, index) => cell.setAttribute('data-label', headers[index] || 'Details'));
    });
  });
}

// Select an operation and update view
function getOperationBatchGuidance(operation) {
  const maximum = Number(state.planLimits.max_batch_files) || 10;
  if (operation === 'merge') return `Select 2–${maximum} PDFs to merge`;
  if (['jpg_to_pdf', 'scan_pdf'].includes(operation)) return `${state.operations[operation]?.label || 'This tool'} supports up to ${maximum} images per run`;
  if (operation === 'compare') return 'Compare supports up to 2 PDF files per run';
  if (operation === 'photo_merge') return 'Merge 2–' + Math.min(MAX_PHOTO_BATCH, maximum) + ' photos per run';
  return 'This tool processes 1 file per run';
}

let mobileActionLayoutObserver = null;
let mobileActionViewportFrame = 0;
function disconnectMobileActionLayoutObserver() {
  if (mobileActionLayoutObserver) {
    mobileActionLayoutObserver.disconnect();
  }
}
function watchMobileActionLayoutForDock() {
  disconnectMobileActionLayoutObserver();
  if (window.innerWidth > 900 || state.activeView !== 'desk' || typeof ResizeObserver !== 'function') return;
  const targets = ['#view-tool-desk', '#job-form', '#options', '#run-button']
    .map(selector => $(selector)).filter(Boolean);
  if (!targets.length) return;
  if (!mobileActionLayoutObserver) {
    let scheduled = false;
    mobileActionLayoutObserver = new ResizeObserver(() => {
      if (scheduled || state.activeView !== 'desk') return;
      scheduled = true;
      requestAnimationFrame(() => {
        scheduled = false;
        if (state.activeView === 'desk') clearMobileNavigationFromToolAction();
      });
    });
  }
  targets.forEach(target => mobileActionLayoutObserver.observe(target));
}

window.addEventListener('resize', () => {
  if (window.innerWidth > 900 || state.activeView !== 'desk') return;
  if (mobileActionViewportFrame) cancelAnimationFrame(mobileActionViewportFrame);
  mobileActionViewportFrame = requestAnimationFrame(() => {
    mobileActionViewportFrame = 0;
    watchMobileActionLayoutForDock();
    clearMobileNavigationFromToolAction();
  });
}, { passive: true });

function clearMobileNavigationFromToolAction() {
  if (window.innerWidth > 900) return;
  const navigation = $('.mobile-workspace-bar');
  if (!navigation || navigation.hidden) return;
  const navigationRect = navigation.getBoundingClientRect();
  if (!navigationRect.width || !navigationRect.height) return;
  const candidates = state.activeView === 'desk'
    ? [$('#run-button'), $('#result .result-actions')]
    : [];
  for (const el of candidates) {
    if (!el || el.hidden) continue;
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height) continue;
    const intersects = rect.left < navigationRect.right
      && rect.right > navigationRect.left
      && rect.top < navigationRect.bottom
      && rect.bottom > navigationRect.top;
    if (intersects) {
      const scrollBy = Math.ceil(rect.bottom - navigationRect.top + 14);
      window.scrollTo(window.scrollX, window.scrollY + scrollBy);
      break;
    }
  }
}

function selectOperation(op, switchToDesk = true, preserveOpenCloudModal = false) {
  const previousOperation = state.operation;
  const opChanged = (previousOperation !== op);
  if (opChanged) {
    deskWorkflowEpoch += 1;
    activeLocalRequest = null;
    // An approved fallback belongs only to the original operation. A job may
    // still be finishing when the user opens a different tool.
    state.serverFallbackForCurrentRun = false;
    activeDeskAiController?.abort();
    if ($('#job-cancel-btn')) $('#job-cancel-btn').hidden = true;
    $('#progress-card')?.classList.remove('ai-workflow-progress');
    $('.toast-notice')?.remove();
  }
  if (opChanged) saveToolSession(previousOperation);
  const needsDeskReset = opChanged || state.filesOrigin === 'ai';
  const cachedSession = needsDeskReset ? toolSessionCache.get(op) || null : null;
  state.operation = op;
  if (needsDeskReset) {
    state.files = cachedSession?.files ? [...cachedSession.files] : [];
    state.filesOrigin = 'desk';
    state.splitPageCount = cachedSession?.splitPageCount ?? null;
    if (opChanged) {
      const form = $('#job-form');
      if (form) form.reset();
      if ($('#progress-card')) $('#progress-card').hidden = true;
      clearResultPanel();
    }
  }
  const item = state.operations[op] || { label: op, accept: 'pdf', category: 'Organize PDF' };
  const matchingCategory = Object.keys(CATEGORY_MAP).find(cat => cat !== 'All' && CATEGORY_MAP[cat].includes(op));
  if (matchingCategory) {
    state.category = matchingCategory;
    $$('.nav-category-tab').forEach(btn => btn.classList.toggle('active', btn.dataset.category === matchingCategory));
  }
  syncToolAvailability();

  if ($('#crumb-tool')) $('#crumb-tool').textContent = item.label;
  if ($('#crumb-category')) $('#crumb-category').textContent = item.category;
  if ($('#tool-title')) $('#tool-title').textContent = item.label;
  if ($('#tool-hero-cat')) $('#tool-hero-cat').textContent = item.category;
  if ($('#tool-description')) $('#tool-description').textContent = item.description || 'Enterprise document workflow.';
  if ($('#desk-breadcrumb-label')) $('#desk-breadcrumb-label').textContent = `${item.category} / ${item.label}`;

  updateToolTierBadge();

  // Update input constraints
  const fileInput = $('#file-input');
  if (fileInput) {
    if (item.accept === 'image') {
      fileInput.accept = CLIENT_SIDE_IMAGE_OPERATIONS.has(op) ? 'image/jpeg,image/png,image/webp' : '.jpg,.jpeg,.png,.tiff,.webp';
    } else if (item.accept === 'pdf_or_image') {
      fileInput.accept = 'application/pdf,image/jpeg,image/png,image/webp';
    } else if (item.accept === 'office') {
      fileInput.accept = '.doc,.docx,.xls,.xlsx,.ppt,.pptx';
    } else if (item.accept === 'url') {
      fileInput.accept = '';
    } else {
      fileInput.accept = '.pdf';
    }
    fileInput.multiple = ['merge', 'jpg_to_pdf', 'compare', 'scan_pdf', 'photo_merge'].includes(op);
  }
  const cameraControl = $('#scan-camera-control');
  if (cameraControl) cameraControl.hidden = op !== 'scan_pdf';
  const uploadDropzone = $('#dropzone');
  if (uploadDropzone) uploadDropzone.hidden = op === 'html_to_pdf';

  const hint = $('#file-hint');
  if (hint) {
    if (item.accept === 'url') {
      hint.textContent = 'Public HTTP or HTTPS website URL · No file upload required';
    } else {
      const fileType = ({ image: 'Images', office: 'Office documents', pdf_or_image: 'PDFs and images' })[item.accept] || 'PDF files';
      hint.textContent = `Guests up to ${state.planLimits.guest_max_file_size_mb} MB/file · signed-in Free and one-time paid plans have no plan-specific per-file cap (service max ${state.planLimits.platform_max_file_size_mb} MB) · Exam Pass up to ${state.planLimits.exam_pass_max_file_size_mb} MB/file · ${getOperationBatchGuidance(op)}`;
    }
  }

  renderOptions();
  if (opChanged) {
    restoreToolFormValues(cachedSession?.formValues || {});
    renderFiles();
    if (cachedSession?.result) {
      showDownloadResult(cachedSession.result.job, cachedSession.result.downloadUrl, {
        silent: true,
        blob: cachedSession.result.blob || null,
      });
    }
  }
  renderSidebarTools();
  updateButton();
  if (op === 'ai_chat' && switchToDesk && state.activeView === 'home') {
    switchWorkspaceView('ai', null, true, preserveOpenCloudModal);
    return;
  }
  if (switchToDesk) {
    switchWorkspaceView('desk', null, true, preserveOpenCloudModal);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  if (switchToDesk || state.activeView === 'desk') {
    syncSeoContent(op);
  }

  // Some long forms place Run underneath the fixed mobile navigation at the
  // initial scroll position. Let the selected tool finish rendering, then
  // expose the action without requiring a blind scroll or hiding navigation.
  if (window.innerWidth <= 900 && switchToDesk) {
    // Server/account hydration can still change the tool form height after
    // the initial clearance timeout. Observe the form and its content wrapper
    // so late layout shifts cannot place Run beneath the fixed mobile dock.
    watchMobileActionLayoutForDock();
    window.setTimeout(clearMobileNavigationFromToolAction, 260);
  }

  // Close mobile sidebar drawer if open
  if (window.innerWidth <= 900) {
    closeMobileSidebar();
  }
}

// ----------------------------------------------------------------------
// Sticky Bottom-Left Profile & Auth Management
// ----------------------------------------------------------------------

function syncToolAvailability() {
  const item = state.operations[state.operation] || {};
  const operationUnavailable = item.available === false || item.status === 'DEPENDENCY_MISSING' || item.status === 'SERVICE_UNAVAILABLE';
  const availabilityNotice = $('#tool-availability-notice');
  if (availabilityNotice) {
    availabilityNotice.hidden = !operationUnavailable;
    availabilityNotice.textContent = operationUnavailable
      ? `${item.label} is currently unavailable. ${item.prerequisite || 'The required service is not enabled.'}`
      : '';
  }
  ['#file-input', '#browse', '#cloud-drop-btn'].forEach(selector => {
    const control = $(selector);
    if (control) control.disabled = operationUnavailable;
  });

  updateButton();
}

function updateToolTierBadge() {
  const tierBadge = $('#tool-tier-badge');
  if (tierBadge) {
    if (document.body.classList.contains('auth-pending')) return;
    if (state.user) {
      const accountTier = String(state.user.tier || '').toLowerCase();
      const paidAccount = Boolean(state.user.is_pro || state.user.is_dev || ['developer', 'student_pro', 'cyber_cafe', 'exam_pass'].includes(accountTier));
      if (paidAccount) {
        const paidLabel = state.user.tier_label || 'Paid plan';
        const uploadMax = accountTier === 'exam_pass' ? state.planLimits.exam_pass_max_file_size_mb : state.planLimits.pro_max_file_size_mb;
        tierBadge.textContent = `${paidLabel} · no daily operation cap · ${accountTier === 'exam_pass' ? `up to ${uploadMax} MB/file` : `no plan-specific file cap (service max ${uploadMax} MB)`}`;
        tierBadge.style.color = '#f59e0b';
        tierBadge.style.borderColor = 'rgba(245,158,11,0.3)';
        tierBadge.style.background = 'rgba(245,158,11,0.1)';
      } else {
        tierBadge.textContent = `✨ Free Account · ${state.planLimits.free_operations_per_day} server operations/day · no plan-specific file cap (service max ${state.planLimits.free_max_file_size_mb} MB)`;
        tierBadge.style.color = '#38bdf8';
        tierBadge.style.borderColor = 'rgba(56,189,248,0.3)';
        tierBadge.style.background = 'rgba(56,189,248,0.1)';
      }
    } else if (typeof HEAVY_TOOLS !== 'undefined' && HEAVY_TOOLS.has(state.operation)) {
      tierBadge.textContent = '🔒 Free Account Required · Sign up in 10s';
      tierBadge.style.color = '#f59e0b';
      tierBadge.style.borderColor = 'rgba(245,158,11,0.3)';
      tierBadge.style.background = 'rgba(245,158,11,0.1)';
    } else {
      tierBadge.textContent = `⚡ Free Guest Tool · No Account Required (${state.planLimits.free_operations_per_day} server operations/day · up to ${state.planLimits.guest_max_file_size_mb} MB/file)`;
      tierBadge.style.color = '#10b981';
      tierBadge.style.borderColor = 'rgba(16,185,129,0.3)';
      tierBadge.style.background = 'rgba(16,185,129,0.1)';
    }
  }

}

function updateDeveloperApiKeyAccess(data = state.user) {
  const tier = String(data?.tier || 'free').toLowerCase();
  const canManageApiKeys = ['developer', 'cyber_cafe'].includes(tier);
  const form = $('#settings-create-key-form');
  const hint = $('#settings-api-key-upgrade-hint');
  if (form) form.hidden = !canManageApiKeys;
  if (hint) hint.hidden = canManageApiKeys;
}

function updateBillingUI(data) {
  updateDeveloperApiKeyAccess(data);
  if (data?.plan_limits) state.planLimits = { ...state.planLimits, ...data.plan_limits };
  const tier = (data && data.tier ? data.tier : 'free').toLowerCase();
  const isPaid = Boolean(data && (data.is_pro || data.is_dev || ['pro', 'developer', 'student_pro', 'cyber_cafe', 'exam_pass'].includes(tier)));
  document.body.classList.toggle('is-paid-plan', isPaid);
  document.querySelectorAll('.adsense-banner-container, #ad-banner-upgrade-link, [data-house-ad]').forEach(node => {
    node.hidden = isPaid;
  });
  const fallbackUsage = Number.isFinite(Number(state.billing?.usage_today))
    ? Number(state.billing.usage_today)
    : Number.isFinite(Number(state.dailyUsage))
      ? Number(state.dailyUsage)
      : 0;
  const usage = data && Number.isFinite(Number(data.usage_today)) ? Number(data.usage_today) : fallbackUsage;
  const limit = data?.daily_limit ?? state.planLimits.free_operations_per_day;
  const freeFileMb = state.planLimits.free_max_file_size_mb;
  const proFileMb = state.planLimits.pro_max_file_size_mb;
  const maxBatchFiles = state.planLimits.max_batch_files;
  state.dailyLimit = limit;
  state.dailyUsage = usage;

  const accountExpiryEl = $('#settings-account-plan-expiry');
  const billingExpiryRow = $('#settings-billing-expiry-row');
  const billingExpiryEl = $('#settings-billing-expiry');
  const formattedExpiry = formatPlanExpiryDate(data?.subscription_expires_at);
  const validityLabel = formattedExpiry || data?.subscription_validity_label || (tier === 'pro' ? 'Active (Legacy Pro · no fixed expiry)' : 'Active');
  if (accountExpiryEl) {
    if (isPaid) {
      accountExpiryEl.textContent = formattedExpiry ? `Active plan valid until ${formattedExpiry}` : validityLabel;
      accountExpiryEl.hidden = false;
    } else {
      accountExpiryEl.textContent = '';
      accountExpiryEl.hidden = true;
    }
  }
  if (billingExpiryRow && billingExpiryEl) {
    if (isPaid) {
      billingExpiryEl.textContent = validityLabel;
      billingExpiryRow.hidden = false;
    } else {
      billingExpiryEl.textContent = '—';
      billingExpiryRow.hidden = true;
    }
  }

  const currentPlanTier = String(data?.tier || 'free').toLowerCase();
  document.querySelectorAll('.pricing-tier-card[data-plan-tier]').forEach(card => {
    const isCurrent = card.dataset.planTier === currentPlanTier;
    const marker = card.querySelector('.tier-current-plan');
    if (marker) marker.hidden = !isCurrent;
    card.classList.toggle('is-current-plan', isCurrent);
  });

  const batchLimits = `Your plan: up to ${maxBatchFiles} files for Merge, JPG/PNG to PDF, and Scan to PDF. Free, Student & Educator, and Exam Pass are capped at 10; All-In-One Pro & Developer plans allow 100. Compare takes two PDFs. Photo Merge takes 2–${Math.min(MAX_PHOTO_BATCH, Number(maxBatchFiles) || 10)} images.`;
  const quotaDescription = $('#settings-quota-description');
  if (quotaDescription) quotaDescription.textContent = `Guests upload up to ${state.planLimits.guest_max_file_size_mb} MB per file; signed-in Free accounts have no plan-specific file cap within the ${freeFileMb} MB service maximum. Exam Pass uploads are limited to ${state.planLimits.exam_pass_max_file_size_mb} MB. One-time paid plans have no plan-specific file cap within the ${proFileMb} MB service maximum. Free and guest accounts: up to ${state.planLimits.free_operations_per_day} accepted server operations per day. AI Chat questions are limited to ${state.planLimits.ai_chat_question_max_chars} characters; AI PDF workflows accept documents up to ${state.planLimits.ai_document_page_limit} pages. One multi-file batch counts once. Browser-local processing and requests rejected before acceptance do not count. A queued PDF/photo job still counts if processing later fails; failed AI or Studio requests refund their reservation when the failure is reported. Paid web tools: no daily operation cap. ${batchLimits}`;
  const fileHint = $('#file-hint');
  if (fileHint) {
    const fileType = ({ image: 'Images', office: 'Office documents', pdf_or_image: 'PDFs and images' })[state.operations[state.operation]?.accept] || 'PDF files';
    fileHint.textContent = state.operations[state.operation]?.accept === 'url'
      ? 'Public HTTP or HTTPS website URL · No file upload required'
      : `Guests up to ${state.planLimits.guest_max_file_size_mb} MB/file · signed-in Free and one-time paid plans have no plan-specific file cap (service max ${state.planLimits.platform_max_file_size_mb} MB) · Exam Pass up to ${state.planLimits.exam_pass_max_file_size_mb} MB/file · ${getOperationBatchGuidance(state.operation)}`;
  }

  const quotaText = $('#quota-text');
  const quotaFill = $('#quota-fill');
  const sidebarUpgradeBtn = $('#sidebar-upgrade-btn');
  const topbarUpgradeBtn = $('#topbar-upgrade-btn');
  const roleBadge = $('#user-role-badge');
  
  const settingsQuotaText = $('#settings-quota-text');
  const settingsQuotaFill = $('#settings-quota-fill');
  const settingsTierName = $('#settings-tier-name');
  const settingsTierBadge = $('#settings-tier-badge');
  const settingsDailyLimit = $('#settings-daily-limit');
  const settingsUpgradePlanButton = $('#settings-upgrade-plan-btn');
  quotaText?.removeAttribute('aria-label');
  if (settingsDailyLimit) settingsDailyLimit.textContent = isPaid ? '(No daily operation cap)' : `(${limit} operations / day)`;

  if (isPaid) {
    let tierName = 'Legacy Pro';
    let badgeText = 'LEGACY PRO';
    let badgeColor = '#10b981';
    let shortLabel = 'Legacy Pro';

    if (tier === 'developer') {
      tierName = 'Developer';
      badgeText = 'ACTIVE DEVELOPER PASS';
      badgeColor = '#3b82f6';
      shortLabel = 'Developer';
    } else if (tier === 'student_pro') {
      tierName = 'Student & Educator';
      badgeText = 'STUDENT & EDUCATOR';
      badgeColor = '#10b981';
      shortLabel = 'Student & Educator';
    } else if (tier === 'cyber_cafe') {
      tierName = 'All-In-One Pro & Developer';
      badgeText = 'ALL-IN-ONE PRO & DEVELOPER';
      badgeColor = '#8b5cf6';
      shortLabel = 'All-In-One Pro & Developer';
    } else if (tier === 'exam_pass') {
      tierName = 'Exam Pass';
      badgeText = 'EXAM';
      badgeColor = '#3b82f6';
      shortLabel = 'Exam Pass';
    }

    if (quotaText) quotaText.textContent = 'No daily operation cap';
    if (quotaFill) {
      quotaFill.style.width = '0%';
      quotaFill.className = 'quota-progress-fill pro';
    }
    if (sidebarUpgradeBtn) sidebarUpgradeBtn.style.display = 'none';
    if (topbarUpgradeBtn) topbarUpgradeBtn.style.display = 'none';
    if (settingsUpgradePlanButton) settingsUpgradePlanButton.style.display = 'none';
    if (roleBadge) {
      roleBadge.textContent = shortLabel;
      roleBadge.style.color = badgeColor;
      roleBadge.style.fontWeight = '700';
    }
    if (settingsTierName) settingsTierName.textContent = tierName;
    if (settingsTierBadge) {
      settingsTierBadge.textContent = badgeText;
      settingsTierBadge.style.background = `${badgeColor}26`;
      settingsTierBadge.style.color = badgeColor;
    }
    if (settingsQuotaText) settingsQuotaText.textContent = 'No daily operation cap';
    if (settingsQuotaFill) {
      settingsQuotaFill.style.width = '0%';
      settingsQuotaFill.className = 'quota-progress-fill pro';
    }
  } else {
    if (quotaText) quotaText.textContent = `${usage} / ${limit}`;
    const pct = Math.min(100, Math.round((usage / limit) * 100));
    if (quotaFill) {
      quotaFill.style.width = `${pct}%`;
      quotaFill.className = 'quota-progress-fill' + (usage >= limit ? ' full' : usage >= limit - 5 ? ' warn' : '');
    }
    if (sidebarUpgradeBtn) sidebarUpgradeBtn.style.display = 'flex';
    if (topbarUpgradeBtn) topbarUpgradeBtn.style.display = 'inline-flex';
    if (settingsUpgradePlanButton) settingsUpgradePlanButton.style.display = 'block';
    if (roleBadge) {
      roleBadge.textContent = 'Free';
      roleBadge.style.color = '';
      roleBadge.style.fontWeight = '';
    }
    if (settingsTierName) settingsTierName.textContent = 'Free';
    if (settingsTierBadge) {
      settingsTierBadge.textContent = 'FREE';
      settingsTierBadge.style.background = '';
      settingsTierBadge.style.color = '';
    }
    if (settingsQuotaText) settingsQuotaText.textContent = `${usage} / ${limit}`;
    if (settingsQuotaFill) {
      settingsQuotaFill.style.width = `${pct}%`;
      settingsQuotaFill.className = 'quota-progress-fill' + (usage >= limit ? ' full' : usage >= limit - 5 ? ' warn' : '');
    }
  }
}

function isPaidTierData(source) {
  if (!source || typeof source !== 'object') return false;
  const tier = String(source.tier || 'free').toLowerCase();
  return Boolean(source.is_pro || source.is_dev || ['pro', 'developer', 'student_pro', 'cyber_cafe', 'exam_pass'].includes(tier));
}

function applyQuotaCount(count) {
  const numericCount = Number(count);
  if (!Number.isFinite(numericCount)) return;
  state.dailyUsage = numericCount;
  if (state.billing && typeof state.billing === 'object') {
    state.billing.usage_today = numericCount;
  }
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return;
  const limit = Number(state.billing?.daily_limit ?? state.planLimits.free_operations_per_day);
  const pct = Math.min(100, Math.round((numericCount / limit) * 100));
  const quotaText = $('#quota-text');
  const quotaFill = $('#quota-fill');
  const settingsQuotaText = $('#settings-quota-text');
  const settingsQuotaFill = $('#settings-quota-fill');
  if (quotaText) quotaText.textContent = `${numericCount} / ${limit}`;
  if (settingsQuotaText) settingsQuotaText.textContent = `${numericCount} / ${limit}`;
  if (quotaFill) { quotaFill.style.width = `${pct}%`; quotaFill.className = `quota-progress-fill${numericCount >= limit ? ' full' : numericCount >= limit - 5 ? ' warn' : ''}`; }
  if (settingsQuotaFill) { settingsQuotaFill.style.width = `${pct}%`; settingsQuotaFill.className = `quota-progress-fill${numericCount >= limit ? ' full' : numericCount >= limit - 5 ? ' warn' : ''}`; }
}

const paperplaneNativeFetch = window.fetch.bind(window);
window.fetch = async (...args) => {
  const response = await paperplaneNativeFetch(...args);
  const count = response.headers.get('X-Paperplane-Operations-Today');
  if (count !== null && count !== '') broadcastQuotaOperationsToday(count);
  return response;
};

async function refreshQuotaUsage() {
  try {
    const response = await paperplaneNativeFetch('/api/auth/me', { credentials: 'same-origin', cache: 'no-store' });
    if (response.status === 401) {
      await checkAuthStatus();
      return;
    }
    if (!response.ok) {
      setQuotaUnavailable();
      return;
    }
    let data = await response.json();
    if (!data || !data.authenticated) {
      try {
        const billing = await paperplaneNativeFetch('/api/billing/status', {
          credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(2500)
        });
        if (billing.ok) {
          const billingData = await billing.json();
          data = data ? { ...data, ...billingData } : billingData;
        }
      } catch { /* fallback below */ }
      if (!Number.isFinite(Number(data?.usage_today))) {
        try {
          const quotaResp = await paperplaneNativeFetch('/api/quota/check', {
            credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(2500)
          });
          if (quotaResp.ok) {
            const quotaData = await quotaResp.json();
            data = data ? { ...data, ...quotaData } : quotaData;
          }
        } catch { /* retain current profile response */ }
      }
    }
    await setAuthenticatedWorkspaceUser(data);
    updateBillingUI(data);
  } catch (error) {
    setQuotaUnavailable();
    console.warn('Paperplane could not refresh the operation count:', error);
  }
}

function formatPlanExpiryDate(epochSeconds) {
  const num = Number(epochSeconds);
  if (!Number.isFinite(num) || num <= 0) return '';
  try {
    return new Date(num * 1000).toLocaleString('en-IN', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  } catch {
    return '';
  }
}

function setListStatusMessage(container, message) {
  if (!container) return;
  const p = document.createElement('p');
  p.style.cssText = 'font-size: 12.5px; color: var(--text-muted); margin: 0;';
  p.textContent = message;
  container.replaceChildren(p);
}

async function loadOrderHistory() {
  const section = $('#settings-order-history-section');
  const listEl = $('#settings-order-history-list');
  if (!section || !listEl) return;
  if (!state.user?.authenticated) {
    section.hidden = true;
    return;
  }
  section.hidden = false;
  setListStatusMessage(listEl, 'Loading order history…');
  try {
    const res = await safeFetch('/api/billing/orders', { cache: 'no-store' });
    const orders = Array.isArray(res?.orders) ? res.orders : [];
    if (!orders.length) {
      setListStatusMessage(listEl, 'No payment orders recorded for this account yet.');
      return;
    }
    listEl.replaceChildren();
    orders.forEach(ord => {
      const card = document.createElement('div');
      card.className = 'order-history-item';
      const top = document.createElement('div');
      top.className = 'order-history-top';
      const title = document.createElement('strong');
      const amtText = ord.amount != null ? ` · ₹${Number(ord.amount).toLocaleString('en-IN')}` : '';
      title.textContent = `${ord.tier_label || 'Paperplane Plan'}${amtText}`;
      const badge = document.createElement('span');
      const ordStatus = String(ord.status || 'pending').toLowerCase();
      const badgeTone = ordStatus === 'paid' ? 'is-paid' : ordStatus === 'refunded' ? 'is-refunded' : 'is-open';
      badge.className = `support-status-pill ${badgeTone}`;
      badge.textContent = ordStatus.toUpperCase();
      top.append(title, badge);
      const meta = document.createElement('div');
      meta.className = 'order-history-meta';
      const left = document.createElement('span');
      const envTag = ord.gateway_environment && ord.gateway_environment !== 'PRODUCTION' ? ` (${ord.gateway_environment})` : '';
      left.textContent = `Order ${ord.order_id}${envTag}`;
      const right = document.createElement('span');
      const ts = ord.verified_at || ord.created_at;
      right.textContent = formatPlanExpiryDate(ts) || 'Recent';
      meta.append(left, right);
      card.append(top, meta);
      listEl.appendChild(card);
    });
  } catch (err) {
    setListStatusMessage(listEl, `Could not load order history (${err.message}).`);
  }
}

function setQuotaUnavailable() {
  const unavailable = 'Usage unavailable';
  for (const id of ['#quota-text', '#settings-quota-text']) {
    const element = $(id);
    if (element?.textContent.trim() === 'Checking usage…') element.textContent = unavailable;
  }
}

function renderAuthShell(data) {
  const authenticated = Boolean(data?.authenticated);
  const name = authenticated ? data.email : 'Guest Explorer';
  const initial = (name[0] || 'G').toUpperCase();
  const settingsGuestActions = $('#settings-guest-actions');
  if (settingsGuestActions) {
    if (authenticated) settingsGuestActions.replaceChildren();
    else if (!settingsGuestActions.childElementCount) settingsGuestActions.innerHTML = SETTINGS_GUEST_ACTIONS_HTML;
  }
  for (const id of ['#user-name', '#topbar-username', '#settings-user-email']) {
    if ($(id)) $(id).textContent = name;
  }
  for (const id of ['#user-avatar', '#topbar-avatar', '#settings-user-avatar']) {
    if ($(id)) $(id).textContent = initial;
  }
  if ($('#settings-user-badge')) $('#settings-user-badge').textContent = authenticated ? (data.tier_label || 'Free') : 'Guest';
  for (const id of ['#topbar-auth-guest', '#settings-guest-actions']) {
    if ($(id)) $(id).hidden = authenticated;
  }
  for (const id of ['#topbar-auth-user', '#settings-user-actions']) {
    const el = $(id);
    if (el) {
      el.hidden = !authenticated;
      if (id === '#topbar-auth-user') el.setAttribute('aria-hidden', String(!authenticated));
    }
  }
  document.body.classList.remove('auth-pending', 'auth-restoring');
  state.billing = data || null;
  updateBillingUI(data);
  const supportEmailInput = $('#support-email');
  if (supportEmailInput && authenticated && data?.email && !supportEmailInput.value) {
    supportEmailInput.value = data.email;
  }
  const supportHistorySec = $('#settings-support-tickets-section');
  if (supportHistorySec && !authenticated) supportHistorySec.hidden = true;
  if (!authenticated && $('#settings-order-history-section')) $('#settings-order-history-section').hidden = true;
  if (state.activeView === 'desk' && $('#tool-title')) updateToolTierBadge();
}

const SETTINGS_GUEST_ACTIONS_HTML = $('#settings-guest-actions')?.innerHTML || '';

async function checkAuthStatus({ explicitAuthTransition = false, fromOtherTab = false } = {}) {
  const requestVersion = ++authRequestVersion;
  let data = null;
  let hadError = false;
  let explicitUnauthenticated = false;
  let authSettled = false;
  const coldBootQuotaWatchdog = window.setTimeout(() => {
    if (authSettled || requestVersion !== authRequestVersion || state.user?.authenticated) return;
    if ($('#quota-text')?.textContent.trim() === 'Checking usage…') {
      renderAuthShell({ authenticated: false, usage_today: state.dailyUsage || 0 });
    }
    document.body.classList.remove('auth-pending', 'auth-restoring');
  }, 1500);
  try {
    let meResult;
    let billingResult;
    const fetchAuthState = () => Promise.allSettled([
      paperplaneNativeFetch('/api/auth/me', {
        credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(3500)
      }),
      paperplaneNativeFetch('/api/billing/status', {
        credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(3500)
      })
    ]);
    [meResult, billingResult] = await fetchAuthState();
    const shouldRetryMe = meResult.status === 'rejected'
      || (meResult.status === 'fulfilled' && [502, 503, 504].includes(Number(meResult.value?.status)));
    if (shouldRetryMe && requestVersion === authRequestVersion) {
      await new Promise(resolve => setTimeout(resolve, 300));
      [meResult, billingResult] = await fetchAuthState();
    }
    if (meResult.status === 'fulfilled' && meResult.value.ok) {
      data = await meResult.value.json();
      if (data && data.authenticated === false) explicitUnauthenticated = true;
    } else if (meResult.status === 'fulfilled' && meResult.value.status === 401) {
      explicitUnauthenticated = true;
    } else {
      hadError = true;
    }
    if (requestVersion !== authRequestVersion) return;
    // Never overwrite the active session or paint a misleading Free 0/10 shell
    // when /api/auth/me only failed due to transient load/503 (ID 443, ID 452).
    if (hadError && !explicitUnauthenticated) {
      if (!state.user?.authenticated && !hasInitializedTabAuth) {
        renderAuthShell(data || { authenticated: false });
        if (!data) setQuotaUnavailable();
      }
      return;
    }
    clearAuthShellEmail();
    if ((!data || !data.authenticated) && billingResult.status === 'fulfilled' && billingResult.value.ok) {
      try {
        const billingData = await billingResult.value.json();
        data = data ? { ...data, ...billingData } : billingData;
      } catch { hadError = true; }
    } else if ((!data || !data.authenticated) && !Number.isFinite(Number(data?.usage_today))) {
      try {
        const quotaResp = await paperplaneNativeFetch('/api/quota/check', {
          credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(2500)
        });
        if (quotaResp.ok) {
          const quotaData = await quotaResp.json();
          data = data ? { ...data, ...quotaData } : quotaData;
        }
      } catch { /* preserve last known count in updateBillingUI */ }
    }
    if (requestVersion !== authRequestVersion) return;
    renderAuthShell(data);
    await Promise.race([
      setAuthenticatedWorkspaceUser(data, { explicitAuthTransition, fromOtherTab }),
      new Promise(resolve => setTimeout(resolve, 1500)),
    ]);
    if (requestVersion === authRequestVersion && state.user?.email !== (data?.authenticated ? data.email : null)) {
      renderAuthShell(data);
    }
  } catch (err) {
    hadError = true;
    console.warn('Paperplane auth status sync failed:', err);
    if (requestVersion === authRequestVersion && !state.user?.authenticated && !hasInitializedTabAuth) {
      renderAuthShell(data);
    }
  } finally {
    authSettled = true;
    window.clearTimeout(coldBootQuotaWatchdog);
    if (requestVersion === authRequestVersion) {
      if (hadError && !data && !state.user?.authenticated) setQuotaUnavailable();
      document.body.classList.remove('auth-pending', 'auth-restoring');
    }
  }
}

// ----------------------------------------------------------------------
// Settings Modal Controller (Tabbed Architecture)
// ----------------------------------------------------------------------

let settingsModalOpener = null;
let commandModalOpener = null;

function dialogFocusableElements(modal) {
  if (!modal) return [];
  return [...modal.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])')]
    .filter(el => !el.hidden && el.getClientRects().length > 0);
}

function handleDialogFocusTrap(modal, event, closeFn) {
  if (!modal || modal.hidden) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    closeFn?.();
    return;
  }
  if (event.key !== 'Tab') return;
  const focusable = dialogFocusableElements(modal);
  if (!focusable.length) {
    event.preventDefault();
    modal.querySelector('.modal-card, .command-card')?.focus?.();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && (document.activeElement === first || !modal.contains(document.activeElement))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (document.activeElement === last || !modal.contains(document.activeElement))) {
    event.preventDefault();
    first.focus();
  }
}

function dismissTransientToasts() {
  document.querySelectorAll('.toast-notice').forEach(el => el.remove());
}

function closeSettingsModal() {
  const modal = $('#settings-modal');
  if (modal && !modal.classList.contains('workspace-inline-panel')) {
    if (modal.hidden) return;
    modal.hidden = true;
    const opener = settingsModalOpener;
    settingsModalOpener = null;
    if (opener?.isConnected && !opener.closest('[hidden]')) opener.focus();
  }
}

function openSettingsModal(defaultTab = 'account') {
  const modal = $('#settings-modal');
  if (!modal) return;
  dismissTransientToasts();
  if (!modal.classList.contains('workspace-inline-panel') && modal.hidden && document.activeElement instanceof HTMLElement && document.activeElement !== document.body) {
    settingsModalOpener = document.activeElement;
  }
  modal.hidden = false;
  syncClientSideControls();
  switchSettingsTab(defaultTab);
  if (!modal.classList.contains('workspace-inline-panel')) {
    const focusSettingsDialog = () => {
      const target = modal.querySelector('.settings-tab-btn.active') || $('#close-settings-modal') || dialogFocusableElements(modal)[0];
      target?.focus?.();
    };
    focusSettingsDialog();
    requestAnimationFrame(() => {
      if (!modal.hidden && !modal.contains(document.activeElement)) {
        focusSettingsDialog();
      }
    });
  }
}
$('#settings-modal')?.addEventListener('keydown', event => handleDialogFocusTrap($('#settings-modal'), event, closeSettingsModal));
document.addEventListener('keydown', event => {
  for (const [modal, closeFn] of [
    [$('#settings-modal'), closeSettingsModal],
    [$('#command-modal'), closeCommandPalette],
  ]) {
    if (!modal || modal.hidden || modal.classList.contains('workspace-inline-panel')) continue;
    if (!modal.contains(document.activeElement)) {
      handleDialogFocusTrap(modal, event, closeFn);
    }
    break;
  }
});

function switchSettingsTab(tabName) {
  const buttons = $$('.settings-tab-btn');
  buttons.forEach(btn => {
    const selected = btn.dataset.tab === tabName;
    btn.classList.toggle('active', selected);
    btn.setAttribute('aria-selected', String(selected));
  });
  const activeTab = Array.from(buttons).find(btn => btn.dataset.tab === tabName);
  const tabStrip = activeTab?.closest('.settings-tabs');
  if (activeTab && tabStrip && ['auto', 'scroll'].includes(getComputedStyle(tabStrip).overflowX)) {
    const tabRect = activeTab.getBoundingClientRect();
    const stripRect = tabStrip.getBoundingClientRect();
    if (tabRect.left < stripRect.left) tabStrip.scrollLeft -= stripRect.left - tabRect.left;
    else if (tabRect.right > stripRect.right) tabStrip.scrollLeft += tabRect.right - stripRect.right;
  }
  $$('.settings-pane').forEach(pane => {
    pane.hidden = pane.id !== `pane-${tabName}`;
  });

  if (tabName === 'api') {
    loadSettingsApiKeys();
  } else if (tabName === 'billing') {
    void loadOrderHistory();
  } else if (tabName === 'support') {
    void loadSupportTickets();
  }
}

// Wire Settings Tabs
$$('.settings-tab-btn').forEach(btn => {
  btn.onclick = () => switchSettingsTab(btn.dataset.tab);
});

// Wire Sidebar Profile Card and Settings Gear Icon
if ($('#sidebar-settings-gear-btn')) {
  $('#sidebar-settings-gear-btn').onclick = () => openSettingsModal('account');
}
if ($('#sidebar-profile-card')) {
  $('#sidebar-profile-card').onclick = () => openSettingsModal('account');
}
if ($('#close-settings-modal')) {
  $('#close-settings-modal').onclick = () => closeSettingsModal();
}

// Delegate guest actions so the account panel can remove signed-out copy while authenticated.
if ($('#settings-guest-actions')) {
  $('#settings-guest-actions').onclick = event => {
    if (event.target.closest('#settings-signin-btn')) {
    closeSettingsModal();
    openAuthModal();
    if ($('#tab-login')) $('#tab-login').click();
    } else if (event.target.closest('#settings-register-btn')) {
    closeSettingsModal();
    openAuthModal();
    if ($('#tab-register')) $('#tab-register').click();
    }
  };
}

// Appearance Theme Controls in Settings
function applyTheme(themeName) {
  document.body.classList.remove('dark-mode', 'light-mode');
  if (themeName === 'light') {
    document.body.classList.add('light-mode');
    $('#theme-light-btn')?.classList.add('active');
    $('#theme-dark-btn')?.classList.remove('active');
  } else {
    document.body.classList.add('dark-mode');
    $('#theme-dark-btn')?.classList.add('active');
    $('#theme-light-btn')?.classList.remove('active');
  }
  const metaColorScheme = document.querySelector('meta[name="color-scheme"]');
  if (metaColorScheme) {
    metaColorScheme.content = themeName === 'light' ? 'light' : 'dark';
  }
  document.documentElement.dataset.paperplaneTheme = themeName;
  try { localStorage.setItem('paperplane_theme', themeName); } catch { /* Storage may be disabled. */ }
}

if ($('#theme-dark-btn')) $('#theme-dark-btn').onclick = () => applyTheme('dark');
if ($('#theme-light-btn')) $('#theme-light-btn').onclick = () => applyTheme('light');
if ($('#contrast-toggle-input')) {
  $('#contrast-toggle-input').onchange = e => {
    document.body.classList.toggle('sharp-contrast', e.target.checked);
  };
}

// Initialize Theme from localStorage
const savedTheme = document.documentElement.dataset.paperplaneTheme || 'light';
applyTheme(savedTheme);

// Billing actions in Settings
if ($('#settings-upgrade-plan-btn')) {
  $('#settings-upgrade-plan-btn').onclick = () => {
    closeSettingsModal();
    openUpgradeModal();
  };
}

// Settings API Keys Loader & Creator
async function loadSettingsApiKeys() {
  const list = $('#settings-api-keys-list');
  if (!list) return;
  if (!state.user) {
    list.innerHTML = '<div style="color: var(--text-muted); font-size: 12.5px; padding: 10px;">Sign in with an All-In-One Pro &amp; Developer account to view or generate REST API keys.</div>';
    return;
  }
  list.innerHTML = '<div style="color: var(--text-muted); font-size: 12.5px; padding: 10px;">Loading active API keys…</div>';

  try {
    const data = await safeFetch('/api/developer/keys');
    if (!data.keys || !data.keys.length) {
      list.innerHTML = '<div style="color: var(--text-muted); font-size: 12.5px; padding: 10px;">No active API keys found. Generate a dedicated key below.</div>';
      return;
    }
    list.innerHTML = data.keys.map(k => `
      <div class="file-row-card">
        <div>
          <strong>${escapeHtml(k.name)}</strong> · <code style="font-family: var(--font-mono); font-size: 11px;">${escapeHtml(k.key_prefix)}</code>
          <small style="display: block; color: var(--text-muted);">Created: ${new Date(k.created_at * 1000).toLocaleDateString()}</small>
        </div>
        <button type="button" class="delete-file-btn" data-revoke-key="${escapeHtml(k.id)}" title="Revoke API Key"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<div class="result-card error">${escapeHtml(err.message)}</div>`;
  }
}

if ($('#settings-create-key-form')) {
  $('#settings-create-key-form').onsubmit = async e => {
    e.preventDefault();
    const name = $('#settings-key-name').value.trim();
    const form = new FormData();
    form.append('name', name);
    try {
      const data = await safeFetch('/api/developer/keys', { method: 'POST', body: form });
      const alertEl = $('#settings-new-key-alert');
      alertEl.innerHTML = `
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px;">
          <strong>API Key Generated:</strong>
          <button type="button" class="btn-primary-action" style="padding: 4px 10px; font-size: 11px;" data-copy-value="${escapeHtml(data.api_key)}"> Copy Key</button>
        </div>
        <code style="display: block; background: #fff; color: #111; padding: 8px 12px; margin: 8px 0; border: 1px solid var(--border-light); border-radius: 6px; font-weight: bold; word-break: break-all; font-family: var(--font-mono); cursor: pointer;" data-copy-value="${escapeHtml(data.api_key)}" title="Click to copy">${escapeHtml(data.api_key)}</code>
        <small style="color: var(--text-muted);">Store this secret key securely. It cannot be shown again.</small>
      `;
      alertEl.hidden = false;
      $('#settings-key-name').value = '';
      loadSettingsApiKeys();
      showToast('Dedicated REST API key generated!', 'success');
    } catch (err) {
      showToast(err.message, 'error');
    }
  };
}

function syncClientSideControls() {
  const canSwitch = CLIENT_SIDE_SUPPORTED_OPERATIONS.has(state.operation);
  const localOnly = CLIENT_SIDE_IMAGE_OPERATIONS.has(state.operation);
  const isTextFirstWordExport = state.operation === 'pdf_to_word';
  let localWordOptIn = false;
  try { localWordOptIn = sessionStorage.getItem(LOCAL_WORD_OPTIN_KEY) === '1'; } catch { /* ignore */ }
  const effectiveLocal = isTextFirstWordExport ? localWordOptIn : preferLocalProcessing;
  state.clientSideMode = !state.serverFallbackForCurrentRun && (localOnly || (canSwitch && effectiveLocal));
  const label = state.operations[state.operation]?.label || 'this tool';
  const help = state.clientSideMode
    ? label + ' runs in your browser; files stay on this device and are not uploaded.'
    : label + ' uploads files for temporary server processing.';
  const privacyModeLabel = $('#privacy-mode-label');
  if (privacyModeLabel) {
    privacyModeLabel.textContent = isTextFirstWordExport
      ? 'Use browser processing (Private, text only)'
      : 'Use browser processing';
  }
  const sidebarToggle = $('#client-privacy-toggle');
  if (sidebarToggle) {
    sidebarToggle.checked = state.clientSideMode;
    sidebarToggle.disabled = !canSwitch;
    sidebarToggle.setAttribute('aria-label', isTextFirstWordExport
      ? (state.clientSideMode
        ? 'Use Private (text only) DOCX export for PDF to Word; files stay on this device.'
        : 'Use server DOCX reconstruction for PDF to Word; files are uploaded for temporary processing.')
      : (state.clientSideMode ? 'Browser processing is on for ' : 'Browser processing is off for ') + label + '; ' + (state.clientSideMode ? 'files stay on this device.' : 'files use temporary server processing.'));
    const describedBy = ['privacy-mode-support', isTextFirstWordExport ? 'pdf-to-word-capability-copy' : null]
      .filter(id => id && document.getElementById(id)).join(' ');
    if (describedBy) sidebarToggle.setAttribute('aria-describedby', describedBy);
    sidebarToggle.title = help;
  }
  const settingsToggle = $('#settings-client-privacy-toggle');
  if (settingsToggle) {
    settingsToggle.checked = preferLocalProcessing;
    settingsToggle.setAttribute('aria-label', 'Use browser processing for supported tools');
  }
  if ($('#privacy-mode-support')) $('#privacy-mode-support').textContent = help;
  const wordCapabilityCopy = $('#pdf-to-word-capability-copy');
  if (wordCapabilityCopy && state.operation === 'pdf_to_word') {
    wordCapabilityCopy.textContent = state.clientSideMode
      ? 'Private (text only) mode creates an editable DOCX on this device and keeps page boundaries, but omits images, exact layout, and tables. Uncheck for full Server DOCX reconstruction.'
      : 'Server DOCX reconstruction is active by default and rebuilds editable text, detected tables, and embedded images. Scanned pages are inserted as images; run OCR first if you need editable text.';
  }
  if ($('#settings-client-privacy-support')) {
    $('#settings-client-privacy-support').textContent = preferLocalProcessing
    ? 'Browser processing is preferred for Merge, Split, Remove, Rotate, Page Organizer, Scan to PDF, JPG/PNG to PDF, PDF-to-JPG, Grayscale PDF, Crop PDF, Add Text & Stamps, Sign PDF, Fill Forms, Flatten Forms, Metadata, PDF-to-Text, Compare PDF text, PDF-to-Markdown (basic), Page Numbers, text or image watermarks, and basic Annotate PDF text markup. PDF-to-Word defaults to Server DOCX reconstruction with optional Private (text only) browser mode; Photo tools always run in your browser.'
    : 'Temporary server processing is preferred. Browser processing remains available for Merge, Split, Remove, Rotate, Page Organizer, Scan to PDF, JPG/PNG to PDF, PDF-to-JPG, Grayscale PDF, Crop PDF, Add Text & Stamps, Sign PDF, Fill Forms, Flatten Forms, Metadata, PDF-to-Text, Compare PDF text, PDF-to-Markdown (basic), PDF-to-Word (Private text only), Page Numbers, text or image watermarks, and basic Annotate PDF text markup; photo tools always run in your browser.';
  }
  $('#engine-status-pill')?.classList.toggle('local', state.clientSideMode);
  if ($('#engine-status-text')) $('#engine-status-text').textContent = state.clientSideMode ? 'Browser processing' : 'Temporary server processing';
  const steps = $('#job-progress-steps');
  if (steps) steps.hidden = state.clientSideMode;
}

function setClientSideMode(enabled, { source = 'sidebar' } = {}) {
  if (source === 'sidebar' && state.operation === 'pdf_to_word') {
    try { sessionStorage.setItem(LOCAL_WORD_OPTIN_KEY, enabled ? '1' : '0'); } catch { /* ignore */ }
    updateButton();
    return;
  }
  preferLocalProcessing = Boolean(enabled);
  try { localStorage.setItem(PROCESSING_MODE_KEY, enabled ? 'local' : 'server'); } catch { /* Storage may be disabled. */ }
  updateButton();
}
$('#client-privacy-toggle').onchange = e => setClientSideMode(e.target.checked, { source: 'sidebar' });
$('#settings-client-privacy-toggle').onchange = e => setClientSideMode(e.target.checked, { source: 'settings' });

if ($('#theme-toggle')) {
  $('#theme-toggle').onclick = () => {
    document.body.classList.toggle('high-contrast');
  };
}

// ----------------------------------------------------------------------
// Command Palette & Global Search (Ctrl+K)
// ----------------------------------------------------------------------

function closeCommandPalette() {
  const modal = $('#command-modal');
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  const opener = commandModalOpener;
  commandModalOpener = null;
  if (opener?.isConnected && !opener.closest('[hidden]')) opener.focus();
}

function openCommandPalette() {
  const modal = $('#command-modal');
  if (!modal) return;
  dismissTransientToasts();
  if (modal.hidden && document.activeElement instanceof HTMLElement && document.activeElement !== document.body) {
    commandModalOpener = document.activeElement;
  }
  modal.hidden = false;
  $('#command-input').value = '';
  $('#command-input').focus();
  renderCommandResults('');
}

function closeAllModals() {
  closeCommandPalette();
  closeSettingsModal();
  if ($('#auth-modal')) $('#auth-modal').hidden = true;
  closeCloudModal();
  if ($('#upgrade-modal')) $('#upgrade-modal').hidden = true;
  if ($('#error-modal')) $('#error-modal').hidden = true;
}

if ($('#sidebar-search-trigger')) $('#sidebar-search-trigger').onclick = openCommandPalette;
if ($('#topbar-search-btn')) $('#topbar-search-btn').onclick = openCommandPalette;
if ($('#close-command-btn')) $('#close-command-btn').onclick = closeCommandPalette;
$('#command-modal')?.addEventListener('keydown', event => handleDialogFocusTrap($('#command-modal'), event, closeCommandPalette));

window.onkeydown = e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    openCommandPalette();
  } else if (e.key === 'Escape') {
    closeAllModals();
  }
};

const setActiveCommandIndex = (nextIndex) => {
  const items = Array.from($$('#command-results .command-item'));
  if (!items.length) return -1;
  const bounded = ((nextIndex % items.length) + items.length) % items.length;
  items.forEach((el, idx) => {
    const isFocused = idx === bounded;
    el.classList.toggle('focused', isFocused);
    el.setAttribute('aria-selected', isFocused ? 'true' : 'false');
    if (isFocused) el.scrollIntoView({ block: 'nearest' });
  });
  return bounded;
};

$('#command-input').oninput = e => renderCommandResults(e.target.value.trim());
$('#command-input').onkeydown = e => {
  if (e.isComposing || e.keyCode === 229) return;
  const items = Array.from($$('#command-results .command-item'));
  if (!items.length) return;
  const currentIdx = items.findIndex(el => el.classList.contains('focused'));
  if (e.key === 'ArrowDown') {
    e.preventDefault();
    setActiveCommandIndex(currentIdx < 0 ? 0 : currentIdx + 1);
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    setActiveCommandIndex(currentIdx < 0 ? items.length - 1 : currentIdx - 1);
  } else if (e.key === 'Enter') {
    e.preventDefault();
    const targetItem = items[currentIdx >= 0 ? currentIdx : 0];
    const opKey = targetItem?.getAttribute('data-command-operation');
    if (opKey) window.selectOperationFromCommand(opKey);
  }
};

function renderCommandResults(query) {
  const container = $('#command-results');
  const q = query.toLowerCase();
  const matches = Object.entries(state.operations).filter(([key, item]) => {
    return key.toLowerCase().includes(q) || item.label.toLowerCase().includes(q) || (item.description || '').toLowerCase().includes(q);
  });

  if (!matches.length) {
    container.innerHTML = '<div style="padding: 24px; text-align: center; color: var(--text-muted); font-size: 13px;">No matching tools found.</div>';
    return;
  }

  container.innerHTML = matches.map(([key, item], index) => `
    <div class="command-item${index === 0 ? ' focused' : ''}" data-command-operation="${escapeHtml(key)}" tabindex="0" role="button" aria-selected="${index === 0 ? 'true' : 'false'}">
      <div class="command-item-left">
        <div>
          <strong>${escapeHtml(item.label || key)}</strong>
          <small style="display: block;">${escapeHtml(item.description || 'Production workflow')}</small>
        </div>
      </div>
      <span class="command-item-badge">${escapeHtml(item.category || '')}</span>
    </div>
  `).join('');
}

window.selectOperationFromCommand = key => {
  selectOperation(key);
  $('#command-modal').hidden = true;
};

// ----------------------------------------------------------------------
// In-App PDF Studio (Viewer & Editor via PDF.js)
// ----------------------------------------------------------------------

function generateBlankA4PdfBytes() {
  const blankPdfStr = `%PDF-1.4\n1 0 obj <</Type /Catalog /Pages 2 0 R>> endobj\n2 0 obj <</Type /Pages /Kids [3 0 R] /Count 1>> endobj\n3 0 obj <</Type /Page /Parent 2 0 R /MediaBox [0 0 595.28 841.89] /Resources <<>>>> endobj\nxref\n0 4\n0000000000 65535 f \n0000000010 00000 n \n0000000060 00000 n \n0000000117 00000 n \ntrailer <</Size 4 /Root 1 0 R>>\nstartxref\n214\n%%EOF`;
  const buf = new Uint8Array(blankPdfStr.length);
  for (let i = 0; i < blankPdfStr.length; i++) buf[i] = blankPdfStr.charCodeAt(i);
  return buf.buffer;
}

function syncStudioZoomSelect(scale) {
  const sel = $('#zoom-select');
  if (!sel) return;
  if (scale === 'fit-width') {
    sel.value = 'fit-width';
    return;
  }
  const num = Number(scale) || 1.0;
  let found = false;
  for (const opt of sel.options) {
    if (opt.value === 'fit-width') continue;
    if (Math.abs(Number(opt.value) - num) < 0.05) {
      sel.value = opt.value;
      found = true;
      break;
    }
  }
  if (!found) {
    let customOpt = sel.querySelector('option[data-custom="true"]');
    if (!customOpt) {
      customOpt = document.createElement('option');
      customOpt.setAttribute('data-custom', 'true');
      sel.appendChild(customOpt);
    }
    customOpt.value = num.toString();
    customOpt.textContent = `${Math.round(num * 100)}%`;
    sel.value = customOpt.value;
  }
}

function showStudioLoading(text = 'Loading document…') {
  const overlay = $('#studio-loading-overlay');
  const textEl = $('#studio-loading-text');
  if (textEl) textEl.textContent = text;
  if (overlay) overlay.hidden = false;
  const container = $('#studio-thumbnails-container');
  if (container) container.innerHTML = `<div style="color: #94a3b8; font-size: 12px; text-align: center; padding: 24px;"><div class="studio-spinner" style="margin: 0 auto 10px; width: 24px; height: 24px; border-width: 2px;"></div>${escapeHtml(text)}</div>`;
}

function hideStudioLoading() {
  const overlay = $('#studio-loading-overlay');
  if (overlay) overlay.hidden = true;
}

function promptStudioPdfPassword(message) {
  return new Promise(resolve => {
    const existing = document.getElementById('studio-password-dialog');
    if (existing) existing.remove();
    const dialog = document.createElement('dialog');
    dialog.id = 'studio-password-dialog';
    dialog.className = 'app-confirm-dialog';

    const title = document.createElement('h2');
    title.textContent = 'PDF Password Required';
    const copy = document.createElement('p');
    copy.textContent = message || 'This PDF is password-protected. Enter its password to open it in Studio.';

    const inputWrap = document.createElement('div');
    inputWrap.style.marginTop = '12px';
    const input = document.createElement('input');
    input.id = 'studio-password-input';
    input.type = 'password';
    input.autocomplete = 'current-password';
    input.placeholder = 'Enter PDF password';
    input.className = 'editor-input';
    input.style.width = '100%';
    inputWrap.appendChild(input);

    const actions = document.createElement('div');
    actions.className = 'app-confirm-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.textContent = 'Cancel';
    const submitBtn = document.createElement('button');
    submitBtn.type = 'button';
    submitBtn.className = 'app-confirm-accept';
    submitBtn.textContent = 'Unlock PDF';
    actions.append(cancelBtn, submitBtn);

    dialog.append(title, copy, inputWrap, actions);
    document.body.appendChild(dialog);

    let settled = false;
    const finish = value => {
      if (settled) return;
      settled = true;
      try { if (dialog.open) dialog.close(); } catch { /* ignore close error */ }
      dialog.remove();
      resolve(value);
    };

    cancelBtn.addEventListener('click', () => finish(null));
    submitBtn.addEventListener('click', () => finish(input.value));
    input.addEventListener('keydown', (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Enter') {
        e.preventDefault();
        finish(input.value);
      }
    });
    dialog.addEventListener('cancel', e => {
      e.preventDefault();
      finish(null);
    });
    if (typeof dialog.showModal === 'function') {
      dialog.showModal();
    } else {
      dialog.setAttribute('open', '');
    }
    requestAnimationFrame(() => input.focus());
  });
}

async function loadDocumentIntoStudio(file, { initialPage = 1, persist = true, restoreEpoch = null, pdfPassword = undefined } = {}) {
  if (file === null && state.studio.isLoading) {
    return false;
  }
  if (restoreEpoch === null) pendingStudioRestore = null;
  const loadEpoch = restoreEpoch === null ? ++studioWorkspaceEpoch : restoreEpoch;
  if (loadEpoch !== studioWorkspaceEpoch) return false;
  state.studio.isLoading = true;
  showStudioLoading('Loading document…');

  // Clear per-document stale banners and security/sanitize reports immediately (IDs 471, 472).
  const prevFeedback = $('#studio-download-feedback');
  if (prevFeedback) { prevFeedback.hidden = true; prevFeedback.replaceChildren(); }
  const prevSanitize = $('#sec-sanitize-report');
  if (prevSanitize) { prevSanitize.hidden = true; prevSanitize.style.display = 'none'; prevSanitize.replaceChildren(); }
  const prevAudit = $('#sec-audit-report');
  if (prevAudit) prevAudit.replaceChildren();
  const prevVerify = $('#verify-report-container');
  if (prevVerify) prevVerify.replaceChildren();
  const prevRepairBox = $('#repair-report-box');
  if (prevRepairBox) prevRepairBox.style.display = 'none';

  const container = $('#studio-thumbnails-container');
  if (container) container.innerHTML = '<div style="color: #94a3b8; font-size: 12px; text-align: center; padding: 20px;"><div class="studio-spinner" style="margin: 0 auto 10px; width: 20px; height: 20px; border-width: 2px;"></div>Rendering previews…</div>';

  // Immediately clear prior rendered document visuals and queues so stale pages can never masquerade as a new load (ID 517).
  if (state.studio.pageObserver) state.studio.pageObserver.disconnect();
  state.studio.pageRenderTasks.forEach(task => { try { task.cancel(); } catch { /* task may already be complete */ } });
  state.studio.pageRenderTasks.clear();
  state.studio.pageRenderQueues.clear();
  state.studio.renderedPages.clear();
  state.studio.totalCount = 0;
  $('#studio-page-stack')?.replaceChildren();
  if ($('#studio-page-count')) $('#studio-page-count').textContent = '0';
  if ($('#page-total-indicator')) $('#page-total-indicator').textContent = '0';
  if (window.PaperplaneSecurityForms) window.PaperplaneSecurityForms.activeFormFields = [];

  try {
    await window.PaperplanePdfRuntime.ensurePdfJs();
    try {
      if (file) rememberLocalWork(typeof file === 'string' ? 'processed PDF' : (file.name || 'PDF document'), 'studio');
      else clearLocalWorkMarkerIfEmpty();
    } catch { /* storage may be disabled */ }
    $('#studio-canvas-area')?.querySelector('.studio-empty-state')?.remove();
    let arrayBuffer;
    if (typeof file === 'string' && file !== '/assets/demo.pdf') {
      const resp = await fetch(file);
      arrayBuffer = await resp.arrayBuffer();
    } else if (file && (file instanceof Blob || file instanceof File)) {
      arrayBuffer = await file.arrayBuffer();
    } else {
      // Create a clean, single blank white A4 PDF page dynamically when no document is uploaded
      arrayBuffer = generateBlankA4PdfBytes();
    }
    if (loadEpoch !== studioWorkspaceEpoch) return false;
    if (state.studio.pageObserver) state.studio.pageObserver.disconnect();
    state.studio.pageRenderTasks.forEach(task => { try { task.cancel(); } catch { /* task may already be complete */ } });
    state.studio.pageRenderTasks.clear();
    state.studio.renderedPages.clear();
    state.studio.renderSession?.close();
    state.studio.renderSession = null;
    state.studio.renderWorkerDisabled = false;
    state.studio.renderWorkerFailure = '';
    if (state.studio.pdfDoc && state.studio.pdfDoc !== file && typeof state.studio.pdfDoc.destroy === 'function') {
      try { await state.studio.pdfDoc.destroy(); } catch { /* a previous document may already be destroyed */ }
    }
    if (loadEpoch !== studioWorkspaceEpoch) return false;
    const renderWorkerBytes = arrayBuffer.byteLength <= 64 * 1024 * 1024 ? arrayBuffer.slice(0) : null;
    // PDF.js may transfer and detach the ArrayBuffer supplied as `data`.
    // Keep an independent source File for generated/fetched documents before
    // parsing; uploaded File objects already own their independent byte store.
    const srcFile = file instanceof Blob || file instanceof File
      ? file
      : new File([arrayBuffer.slice(0)], (file && file.name) || 'document.pdf', { type: 'application/pdf' });
    const masterBuffer = arrayBuffer.slice(0);
    let resolvedPassword = typeof pdfPassword === 'string' && pdfPassword ? pdfPassword : '';
    let loadedDoc = null;
    for (let attempt = 0; ; attempt += 1) {
      if (loadEpoch !== studioWorkspaceEpoch) return false;
      const loadOptions = { data: arrayBuffer, isEvalSupported: false };
      if (attempt > 0) loadOptions.data = masterBuffer.slice(0);
      if (resolvedPassword) loadOptions.password = resolvedPassword;
      try {
        loadedDoc = await pdfjsLib.getDocument(loadOptions).promise;
        break;
      } catch (docErr) {
        const isPasswordErr = docErr?.name === 'PasswordException' || /password/i.test(docErr?.message || '');
        if (!isPasswordErr) throw docErr;
        const wrongAttempt = docErr?.code === 2 || Boolean(resolvedPassword);
        hideStudioLoading();
        const entered = await promptStudioPdfPassword(
          wrongAttempt
            ? 'Incorrect password. Enter the open password for this protected PDF to open it in Studio.'
            : 'This PDF is password-protected. Enter its open password to view or edit it in Studio.'
        );
        if (loadEpoch !== studioWorkspaceEpoch) return false;
        if (entered === null) {
          const cancelErr = new Error('Password entry was cancelled. Enter the password to open this protected PDF.');
          cancelErr.userCancelled = true;
          throw cancelErr;
        }
        resolvedPassword = entered;
        showStudioLoading('Unlocking PDF…');
      }
    }
    if (loadEpoch !== studioWorkspaceEpoch) {
      try { await loadedDoc.destroy(); } catch { /* stale load was already released */ }
      return false;
    }
    state.studio.pdfDoc = loadedDoc;
    state.studio.currentPassword = resolvedPassword || '';
    if (renderWorkerBytes) {
      try {
        state.studio.renderSession = await window.PaperplanePdfRuntime.createStudioRenderSession(
          renderWorkerBytes, resolvedPassword,
        );
      } catch (error) {
        state.studio.renderWorkerDisabled = true;
        state.studio.renderWorkerFailure = String(error?.message || error || 'worker initialization failed');
        console.warn('Paperplane Studio will use the main-thread PDF renderer:', error);
      }
    }
    if (loadEpoch !== studioWorkspaceEpoch) {
      state.studio.renderSession?.close();
      state.studio.renderSession = null;
      try { await loadedDoc.destroy(); } catch { /* stale document was already released */ }
      return false;
    }
    state.studio.totalCount = state.studio.pdfDoc.numPages;
    state.studio.currentPage = Math.max(1, Math.min(state.studio.totalCount, Number(initialPage) || 1));
    state.studio.srcFile = file;
    // Load into Phase 2 PaperplaneEditor
    state.studio.srcFile = srcFile;
    if (window.PaperplaneSecurityForms) {
      window.PaperplaneSecurityForms.currentFile = srcFile;
      if (window.PaperplaneSecurityForms.protectedHandoffFile && window.PaperplaneSecurityForms.protectedHandoffFile !== srcFile) {
        window.PaperplaneSecurityForms.protectedHandoffFile = null;
      }
    }
    if (window.PaperplaneOptimization) {
      window.PaperplaneOptimization.currentFile = srcFile;
    }
    updateStudioAiHandoffButton();
    if (persist) {
      mirrorStudioEditsRecordToSession(null);
      try { sessionStorage.setItem(studioUnsavedSessionKey(), '1'); } catch { /* storage may be disabled */ }
      try {
        await Promise.all([
          writeLocalWork('studio-pdf', localPdfRecord(srcFile)),
          writeLocalWork('studio-position', { page: state.studio.currentPage }),
          writeLocalWork('studio-edits', {
            version: 1,
            source: studioSourceIdentity(srcFile),
            objects: [],
          }),
        ]);
        if (loadEpoch !== studioWorkspaceEpoch) {
          try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* ignore */ }
          return false;
        }
        try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* storage may be disabled */ }
        try { sessionStorage.setItem(studioPositionSessionKey(), JSON.stringify({ page: state.studio.currentPage })); } catch { /* IndexedDB is the durable store. */ }
      } catch (error) {
        try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* ignore */ }
        console.warn('Paperplane could not save the Studio PDF locally:', error);
        if (!isQuotaStorageError(error)) {
          showToast('This browser could not save the PDF locally. Export your document before closing this tab.', 'warning', 7000);
        }
      }
    } else {
      try { sessionStorage.removeItem(studioUnsavedSessionKey()); } catch { /* ignore */ }
    }
    // Do not advertise a completed page mutation before its saved copy has
    // finished writing: users may reload as soon as the page count changes.
    $('#studio-page-count').textContent = state.studio.totalCount;
    const pageJump = $('#page-jump-input');
    const pageTotal = $('#page-total-indicator');
    if (pageJump) { pageJump.min = '1'; pageJump.max = String(state.studio.totalCount); pageJump.value = String(state.studio.currentPage); pageJump.disabled = false; }
    if (pageTotal) pageTotal.textContent = String(state.studio.totalCount);
    if (window.PaperplaneEditor) {
      window.PaperplaneEditor.loadDocument(srcFile, srcFile.name, state.studio.totalCount);
    }

    // Build stable page slots first so the viewer has a real continuous scroll
    // range before thumbnails or off-screen pages are painted.
    if (!await prepareStudioPageStack(state.studio.totalCount, loadEpoch) || loadEpoch !== studioWorkspaceEpoch) return false;
    syncStudioZoomSelect(state.studio.scale);
    setupStudioPageObserver();
    setActiveStudioPage(state.studio.currentPage, { scrollThumbnail: false });
    const firstPage = state.studio.currentPage;
    const renderDeadline = Date.now() + 10000;
    let firstPageRendered = false;
    let renderAttempt = 0;
    let firstCanvas = null;
    while (Date.now() < renderDeadline) {
      firstCanvas = studioPageSlot(firstPage)?.querySelector('.pdf-page-canvas');
      if (firstCanvas?.dataset.rendered === 'true' && firstCanvas.width > 1 && firstCanvas.height > 1) {
        firstPageRendered = true;
        break;
      }
      firstPageRendered = await renderStudioPage(firstPage, { priority: true, force: renderAttempt > 0 });
      if (loadEpoch !== studioWorkspaceEpoch) return false;
      renderAttempt += 1;
      firstCanvas = studioPageSlot(firstPage)?.querySelector('.pdf-page-canvas');
      if (firstPageRendered && firstCanvas?.dataset.rendered === 'true' && firstCanvas.width > 1 && firstCanvas.height > 1) break;
      await new Promise(resolve => setTimeout(resolve, 120));
    }
    if (!firstPageRendered || !firstCanvas || firstCanvas.dataset.rendered !== 'true' || firstCanvas.width < 1 || firstCanvas.height < 1) {
      throw new Error(`Page ${state.studio.currentPage} did not produce a visible canvas. Please retry or reopen the PDF.`);
    }
    if (loadEpoch !== studioWorkspaceEpoch) return false;

    // Load into Phase 3 Professional Page Organizer
    if (window.PaperplanePageOrganizer) {
      window.PaperplanePageOrganizer.loadDocument(state.studio.pdfDoc, srcFile, srcFile.name, state.studio.totalCount);
    } else {
      renderStudioThumbnails();
    }
    if (state.studio.currentPage > 1) {
      await jumpToStudioPage(state.studio.currentPage);
    }
    if (loadEpoch !== studioWorkspaceEpoch) return false;
    hideStudioLoading();
    // The empty Studio shell can reveal the footer before a document exists.
    // Re-evaluate after page slots establish the loaded document's scroll range.
    refreshFooterReveal();
    return true;
  } catch (err) {
    if (loadEpoch !== studioWorkspaceEpoch) return false;
    state.studio.isLoading = false;
    const reason = err instanceof Error ? err.message : String(err);
    if (!err?.userCancelled) {
      console.error('Failed to load PDF in Studio:', err);
    }
    hideStudioLoading();
    showToast(err?.userCancelled ? reason : `Failed to load PDF in Studio: ${reason}`, err?.userCancelled ? 'info' : 'error', 6000);
    if (container) container.innerHTML = `<div style="color: #ff6b6b; font-size: 11px; padding: 12px;">Failed to load PDF in Studio: ${escapeHtml(reason)}</div>`;
    if (!state.studio.pdfDoc) {
      showStudioEmptyState();
      const empty = $('#studio-canvas-area')?.querySelector('.studio-empty-state');
      if (empty) {
        empty.querySelector('h2').textContent = 'Could not open document';
        empty.querySelector('p').textContent = reason;
      }
    }
    return false;
  } finally {
    if (loadEpoch === studioWorkspaceEpoch) state.studio.isLoading = false;
  }
}

function createStudioPageSlot(pageNum, initialWidth, parent = $('#studio-page-stack')) {
  if (!Number.isFinite(initialWidth)) {
    const areaWidth = $('#studio-canvas-area')?.clientWidth || window.innerWidth;
    const horizontalPadding = window.innerWidth <= 900 ? 28 : 64;
    initialWidth = Math.min(595, Math.max(180, areaWidth - horizontalPadding));
  }
  const slot = document.createElement('section');
  slot.className = 'page-render-wrapper studio-page-sheet';
  slot.dataset.page = String(pageNum);
  slot.setAttribute('aria-label', `Page ${pageNum}`);
  slot.style.setProperty('--studio-page-ratio', '595 / 842');
  slot.style.width = `${initialWidth}px`;
  slot.style.height = `${Math.ceil(initialWidth * 842 / 595)}px`;
  const loading = document.createElement('div');
  loading.className = 'studio-page-loading';
  loading.setAttribute('role', 'status');
  loading.textContent = `Page ${pageNum} is loading…`;
  const canvas = document.createElement('canvas');
  canvas.className = 'pdf-page-canvas';
  canvas.setAttribute('aria-label', `PDF page ${pageNum}`);
  if (pageNum === 1) canvas.id = 'pdf-canvas';
  slot.append(loading, canvas);
  parent?.appendChild(slot);
  return slot;
}

function ensureStudioDrawCanvas(parent = null) {
  let drawCanvas = $('#pdf-draw-canvas');
  if (!drawCanvas) {
    drawCanvas = document.createElement('canvas');
    drawCanvas.id = 'pdf-draw-canvas';
    drawCanvas.className = 'pdf-draw-canvas';
  }
  const targetParent = parent
    || studioPageSlot(state.studio.currentPage)
    || $('#page-render-wrapper')
    || $('#studio-page-stack .studio-page-sheet');
  if (targetParent && drawCanvas.parentElement !== targetParent) {
    targetParent.appendChild(drawCanvas);
  }
  return drawCanvas;
}

async function prepareStudioPageStack(pageCount, loadEpoch = studioWorkspaceEpoch) {
  const stack = $('#studio-page-stack');
  if (!stack) return false;
  const existingDrawCanvas = ensureStudioDrawCanvas();
  const areaWidth = $('#studio-canvas-area')?.clientWidth || window.innerWidth;
  const horizontalPadding = window.innerWidth <= 900 ? 28 : 64;
  const initialWidth = Math.min(595, Math.max(180, areaWidth - horizontalPadding));
  const slots = document.createDocumentFragment();
  const batchSize = 16;
  for (let pageNum = 1; pageNum <= pageCount; pageNum++) {
    createStudioPageSlot(pageNum, initialWidth, slots);
    if (pageNum < pageCount && pageNum % batchSize === 0) {
      await new Promise(resolve => setTimeout(resolve, 0));
      if (loadEpoch !== studioWorkspaceEpoch) return false;
    }
  }
  if (loadEpoch !== studioWorkspaceEpoch) return false;
  stack.replaceChildren(slots);
  const first = stack.querySelector('.studio-page-sheet[data-page="1"]');
  if (first) {
    first.id = 'page-render-wrapper';
    if (existingDrawCanvas) first.appendChild(existingDrawCanvas);
  }
  return true;
}

function studioPageSlot(pageNum) {
  return document.querySelector(`#studio-page-stack .studio-page-sheet[data-page="${Number(pageNum)}"]`);
}

function setupStudioPageObserver() {
  const area = $('#studio-canvas-area');
  if (!area || !('IntersectionObserver' in window)) return;
  if (state.studio.pageObserver) state.studio.pageObserver.disconnect();
  const isMobileViewport = window.matchMedia('(max-width: 900px)').matches;
  state.studio.pageObserver = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      const pageNum = Number(entry.target.dataset.page);
      renderStudioPage(pageNum).catch(err => console.error(`Studio page ${pageNum} render failed:`, err));
    });
  }, { root: isMobileViewport ? null : area, rootMargin: isMobileViewport ? '0px 0px' : '120% 0px', threshold: 0.01 });
  document.querySelectorAll('#studio-page-stack .studio-page-sheet').forEach(slot => state.studio.pageObserver.observe(slot));
}

function getStudioPageScale(baseViewport) {
  const area = $('#studio-canvas-area');
  const horizontalPadding = window.innerWidth <= 900 ? 28 : 64;
  const measuredWidth = state.studio.canvasAreaWidth || area?.clientWidth || window.innerWidth;
  const availableWidth = Math.max(180, measuredWidth - horizontalPadding);
  const requested = state.studio.scale === 'fit-width' ? Number.POSITIVE_INFINITY : (Number(state.studio.scale) || 1);
  return Math.max(0.3, Math.min(requested, availableWidth / baseViewport.width));
}

function updateStudioPageSlotSize(slot, viewport) {
  slot.style.setProperty('--studio-page-ratio', `${viewport.width} / ${viewport.height}`);
  slot.style.width = `min(100%, ${Math.ceil(viewport.width)}px)`;
  slot.style.height = 'auto';
  slot.style.aspectRatio = `${viewport.width} / ${viewport.height}`;
  slot.dataset.pageWidth = String(viewport.width);
  slot.dataset.pageHeight = String(viewport.height);
}

function scrollStudioThumbnailIntoView(pageNum) {
  const panel = $('#studio-thumbnails-container');
  const card = panel?.querySelector(`.organizer-thumb-card[data-page="${Number(pageNum)}"]`);
  if (!panel || !card) return;

  const grid = panel.querySelector('.organizer-grid');
  const horizontalPhoneStrip = window.matchMedia('(max-width: 900px)').matches
    && grid?.classList.contains('strip-mode')
    && getComputedStyle(grid).display === 'flex';
  const scrollport = horizontalPhoneStrip ? grid : panel;

  // Native scrollIntoView can scroll the entire document when a deep thumbnail
  // becomes active, hiding the Studio toolbar and canvas. Move only the
  // thumbnail panel on its active axis instead.
  const panelRect = scrollport.getBoundingClientRect();
  const cardRect = card.getBoundingClientRect();
  if (horizontalPhoneStrip) {
    if (cardRect.left < panelRect.left) scrollport.scrollLeft += cardRect.left - panelRect.left;
    else if (cardRect.right > panelRect.right) scrollport.scrollLeft += cardRect.right - panelRect.right;
  } else {
    if (cardRect.top < panelRect.top) scrollport.scrollTop += cardRect.top - panelRect.top;
    else if (cardRect.bottom > panelRect.bottom) scrollport.scrollTop += cardRect.bottom - panelRect.bottom;
  }
}

function setActiveStudioPage(pageNum, { scrollThumbnail = true, attachEditor = true } = {}) {
  if (!state.studio.pdfDoc) return;
  const previousPage = state.studio.currentPage;
  const target = Math.max(1, Math.min(state.studio.totalCount, Number(pageNum) || 1));
  state.studio.currentPage = target;
  const pageJump = $('#page-jump-input');
  const pageTotal = $('#page-total-indicator');
  if (pageJump) pageJump.value = String(target);
  if (pageTotal) pageTotal.textContent = String(state.studio.totalCount);

  const activeSlot = studioPageSlot(target);
  if (activeSlot) {
    const previousSlot = studioPageSlot(previousPage);
    if (previousSlot && previousSlot !== activeSlot) {
      previousSlot.classList.remove('is-current');
      previousSlot.removeAttribute('id');
      previousSlot.querySelector('.pdf-page-canvas')?.removeAttribute('id');
    }
    activeSlot.classList.add('is-current');
    activeSlot.id = 'page-render-wrapper';
    activeSlot.querySelector('.pdf-page-canvas')?.setAttribute('id', 'pdf-canvas');
    ensureStudioDrawCanvas(activeSlot);
  }

  const pageOrganizer = window.PaperplanePageOrganizer;
  if (pageOrganizer?.state) {
    const organizerPageChanged = pageOrganizer.state.activePage !== target;
    pageOrganizer.state.activePage = target;
    if (organizerPageChanged) pageOrganizer._updateCardStates();
    if (scrollThumbnail) scrollStudioThumbnailIntoView(target);
  }
  const activeCanvas = activeSlot?.querySelector('.pdf-page-canvas');
  const editorCanvas = window.PaperplaneEditor?.canvas;
  const needsEditorAttachment = !editorCanvas || editorCanvas._pdfCanvas !== activeCanvas
    || editorCanvas._currentPage !== target;
  if (attachEditor && activeCanvas?.dataset.rendered === 'true' && window.PaperplaneEditor && needsEditorAttachment) {
    const baseWidth = Number(activeSlot.dataset.baseWidth || 595);
    const baseHeight = Number(activeSlot.dataset.baseHeight || 842);
    const scale = Number(activeSlot.dataset.effectiveScale || 1);
    window.PaperplaneEditor.onPageRendered(activeCanvas, ensureStudioDrawCanvas(activeSlot), activeSlot, scale, target, baseWidth, baseHeight);
  }
  saveStudioPagePosition();
}

function renderStudioPage(pageNum, options = {}) {
  const queued = state.studio.pageRenderQueues;
  const existing = queued.get(pageNum);
  // IntersectionObserver can report the active slot while the load path has
  // already queued its priority render. Reuse that in-flight work instead of
  // enqueueing a second raster pass for the same page.
  if (existing && !options.force) return existing;
  const previous = existing || Promise.resolve();
  const job = previous.catch(() => {}).then(() => renderStudioPageNow(pageNum, options));
  queued.set(pageNum, job);
  return job.finally(() => {
    if (queued.get(pageNum) === job) queued.delete(pageNum);
  });
}

function isStudioPdfDocAlive(doc) {
  return Boolean(
    doc
    && state.studio.pdfDoc === doc
    && !doc._transport?.destroyed
    && doc._transport?.messageHandler !== null
  );
}

async function renderStudioPageNow(pageNum, { priority = false, force = false } = {}) {
  const studioDoc = state.studio.pdfDoc;
  if (!isStudioPdfDocAlive(studioDoc)) return false;
  const target = Math.max(1, Math.min(state.studio.totalCount, Number(pageNum) || 1));
  const slot = studioPageSlot(target) || createStudioPageSlot(target);
  let canvas = slot.querySelector('.pdf-page-canvas');
  const loading = slot.querySelector('.studio-page-loading');
  let basePage;
  try {
    basePage = await studioDoc.getPage(target);
  } catch (err) {
    if (!isStudioPdfDocAlive(studioDoc) || /sendWithPromise|destroyed|Worker was terminated/i.test(String(err?.message || ''))) {
      return false;
    }
    throw err;
  }
  if (!isStudioPdfDocAlive(studioDoc)) return false;
  const baseViewport = basePage.getViewport({ scale: 1 });
  const pageWidthPt = Math.round(baseViewport.width * 100) / 100;
  const pageHeightPt = Math.round(baseViewport.height * 100) / 100;
  slot.dataset.pdfPageWidthPt = String(pageWidthPt);
  slot.dataset.pdfPageHeightPt = String(pageHeightPt);
  const pageSizeLabel = `${pageWidthPt} × ${pageHeightPt} pt`;
  slot.setAttribute('aria-label', `Page ${target}, ${pageSizeLabel}`);
  slot.title = pageSizeLabel;
  const scale = getStudioPageScale(baseViewport);
  const viewport = basePage.getViewport({ scale });
  updateStudioPageSlotSize(slot, viewport);
  slot.dataset.baseWidth = String(baseViewport.width);
  slot.dataset.baseHeight = String(baseViewport.height);
  slot.dataset.effectiveScale = String(scale);
  if (!force && canvas.dataset.rendered === 'true' && Number(canvas.dataset.renderedScale) === scale) {
    if (target === state.studio.currentPage) setActiveStudioPage(target, { scrollThumbnail: false });
    return true;
  }

  const oldTask = state.studio.pageRenderTasks.get(target);
  if (oldTask && target === state.studio.currentPage) {
    try { await oldTask.promise; } catch { /* the active page may be re-queued below */ }
    if (state.studio.pdfDoc !== studioDoc) return false;
    if (canvas.dataset.rendered === 'true' && Number(canvas.dataset.renderedScale) === scale) return true;
    if (state.studio.pageRenderTasks.get(target) === oldTask) state.studio.pageRenderTasks.delete(target);
  } else if (oldTask) {
    try { oldTask.cancel(); } catch { /* already completed */ }
  }
  const renderId = String((Number(slot.dataset.renderId) || 0) + 1);
  slot.dataset.renderId = renderId;
  if (loading) { loading.hidden = false; loading.textContent = `Loading page ${target}…`; }
  if (priority) {
    const overlay = $('#studio-loading-overlay');
    if (overlay) overlay.hidden = false;
    const text = $('#studio-loading-text');
    if (text) text.textContent = `Rendering page ${target}…`;
  }

  // Keep mobile PDF canvases below two backing pixels per CSS pixel. High-DPI
  // phones otherwise spend excess memory and main-thread time rasterizing the
  // editor preview; desktop retains the sharper 2× cap.
  const outputScale = window.innerWidth <= 900
    ? Math.min(1.5, window.devicePixelRatio || 1)
    : Math.min(2, window.devicePixelRatio || 1);
  canvas.width = Math.ceil(viewport.width * outputScale);
  canvas.height = Math.ceil(viewport.height * outputScale);
  canvas.style.width = '100%';
  canvas.style.height = 'auto';
  let context = null;
  const ensureStudio2dContext = () => {
    context = canvas.getContext('2d', { alpha: false });
    if (context) return context;
    // A prior successful worker frame may have selected bitmaprenderer on this
    // canvas. Replace it before either explicit worker-error or disabled-worker
    // fallback asks PDF.js for a 2D context.
    const replacement = canvas.cloneNode(false);
    replacement.removeAttribute('id');
    replacement.width = canvas.width;
    replacement.height = canvas.height;
    replacement.style.cssText = canvas.style.cssText;
    context = replacement.getContext('2d', { alpha: false });
    if (!context) throw new Error('Studio could not create a 2D canvas for PDF fallback rendering.');
    slot.replaceChild(replacement, canvas);
    canvas = replacement;
    return context;
  };
  const transform = outputScale !== 1 ? [outputScale, 0, 0, outputScale, 0, 0] : null;
  let renderTask;
  let renderTimeout;
  let workerBitmap = null;
  const awaitRender = task => Promise.race([
    task.promise,
    new Promise((_, reject) => {
      renderTimeout = setTimeout(() => {
        try { task.cancel(); } catch { /* render may already be done */ }
        reject(new Error(`Page ${target} took too long to render.`));
      }, 15000);
    })
  ]);
  try {
    if (state.studio.renderSession && !state.studio.renderWorkerDisabled) {
      // Keep the OffscreenCanvas worker's viewport in the same intrinsic
      // orientation used above for the page slot and editor hit testing.
      renderTask = state.studio.renderSession.renderPage(target, scale, outputScale, basePage.rotate, 15000, priority);
      state.studio.pageRenderTasks.set(target, renderTask);
      try {
        const rendered = await awaitRender(renderTask);
        workerBitmap = rendered.bitmap;
        // Draw worker frames onto a persistent 2D canvas rather than using
        // bitmaprenderer transferFromImageBitmap, whose GPU-bound buffer can
        // evict to blank white in Chromium when modal backdrops repaint.
        ensureStudio2dContext();
        context.drawImage(workerBitmap, 0, 0);
        workerBitmap.close?.();
        workerBitmap = null;
      } catch (error) {
        if (error?.name === 'RenderingCancelledException') throw error;
        state.studio.renderWorkerFailure ||= String(error?.message || error || 'worker render failed');
        // Several page renders can fail in the same turn. The first failure
        // disables and closes the shared worker session; later failures must
        // still be able to fall back without dereferencing that cleared slot.
        state.studio.renderSession?.close();
        state.studio.renderSession = null;
        state.studio.renderWorkerDisabled = true;
        clearTimeout(renderTimeout);
        // Canvas elements keep their first selected context type. Replace a
        // bitmaprenderer canvas before switching to PDF.js 2D fallback.
        if (!context) ensureStudio2dContext();
        renderTask = basePage.render({ canvasContext: context, transform, viewport });
        state.studio.pageRenderTasks.set(target, renderTask);
        await awaitRender(renderTask);
      }
    } else {
      ensureStudio2dContext();
      renderTask = basePage.render({ canvasContext: context, transform, viewport });
      state.studio.pageRenderTasks.set(target, renderTask);
      await awaitRender(renderTask);
    }
  } catch (err) {
    if (slot.dataset.renderId !== renderId || !isStudioPdfDocAlive(studioDoc)) return false;
    if (err?.name === 'RenderingCancelledException') {
      if (target === state.studio.currentPage) {
        requestAnimationFrame(() => {
          if (isStudioPdfDocAlive(studioDoc)) renderStudioPage(target, { priority: true, force: true }).catch(() => {});
        });
      }
      return false;
    }
    if (loading) {
      loading.hidden = false;
      loading.innerHTML = `Page ${target} could not render. <button type="button" class="studio-page-retry" data-page="${target}">Retry</button>`;
    }
    console.error(`Studio render failed for page ${target}:`, err);
    return false;
  } finally {
    workerBitmap?.close?.();
    clearTimeout(renderTimeout);
    if (state.studio.pageRenderTasks.get(target) === renderTask) state.studio.pageRenderTasks.delete(target);
  }
  if (slot.dataset.renderId !== renderId) return false;
  canvas.dataset.rendered = 'true';
  canvas.dataset.renderedScale = String(scale);
  state.studio.renderedPages.add(target);
  if (loading) loading.hidden = true;
  const overlay = $('#studio-loading-overlay');
  if (overlay) overlay.hidden = true;
  if (target === state.studio.currentPage) {
    setActiveStudioPage(target, { scrollThumbnail: false, attachEditor: false });
    if (window.PaperplaneEditor) {
      window.PaperplaneEditor.onPageRendered(canvas, ensureStudioDrawCanvas(slot), slot, scale, target, baseViewport.width, baseViewport.height);
    } else initStudioDrawingLayer();
  }
  pruneStudioPageCanvases(target);
  return true;
}

function pruneStudioPageCanvases(centerPage) {
  for (const pageNum of state.studio.renderedPages) {
    // A render started for an older scroll position can finish after the user
    // has navigated elsewhere. Keep the active page (and its immediate neighbors)
    // pinned so that an outdated render cannot blank the page the user is viewing.
    if (pageNum === state.studio.currentPage || Math.abs(pageNum - centerPage) <= 2 || Math.abs(pageNum - state.studio.currentPage) <= 2 || state.studio.pageRenderTasks.has(pageNum)) continue;
    const slot = studioPageSlot(pageNum);
    if (!slot) { state.studio.renderedPages.delete(pageNum); continue; }
    const canvas = slot.querySelector('.pdf-page-canvas');
    if (canvas?.dataset.rendered === 'true') {
      canvas.width = 0;
      canvas.height = 0;
      canvas.dataset.rendered = 'false';
      const loading = slot.querySelector('.studio-page-loading');
      if (loading) { loading.hidden = false; loading.textContent = `Page ${pageNum} preview is paused to keep Studio responsive. Select it to load the page.`; }
      state.studio.renderedPages.delete(pageNum);
    } else state.studio.renderedPages.delete(pageNum);
  }
}

function alignStudioPageInViewport(slot, behavior = 'auto') {
  const area = $('#studio-canvas-area');
  if (area) {
    const areaTop = area.getBoundingClientRect().top;
    const pageTop = slot.getBoundingClientRect().top - areaTop + area.scrollTop;
    area.scrollTo({ top: Math.max(0, pageTop - 10), behavior });
  }
}

async function jumpToStudioPage(pageNum, behavior = 'auto') {
  if (!state.studio.pdfDoc) return false;
  const target = Math.max(1, Math.min(state.studio.totalCount, Number(pageNum) || 1));
  const slot = studioPageSlot(target) || createStudioPageSlot(target);
  const canvas = slot.querySelector('.pdf-page-canvas');
  const loading = slot.querySelector('.studio-page-loading');
  setActiveStudioPage(target);
  if (canvas?.dataset.rendered !== 'true' && loading) {
    loading.hidden = false;
    loading.textContent = `Loading page ${target}…`;
  }
  // Move the requested page into view before awaiting PDF.js. This keeps the
  // prior page or its lazy-render placeholder from appearing as the jump result.
  studioPageJumpLockUntil = performance.now() + 1200;
  alignStudioPageInViewport(slot, behavior);

  let rendered = await renderStudioPage(target, { priority: true });
  const requestedCanvasIsPainted = () =>
    studioPageSlot(target)?.querySelector('.pdf-page-canvas')?.dataset.rendered === 'true';
  // A deduplicated render may complete successfully for a slot that was
  // replaced while it was in flight. Confirm the live slot itself is painted,
  // not merely that an older queued render returned true.
  if (!rendered || !requestedCanvasIsPainted()) {
    rendered = await renderStudioPage(target, { priority: true, force: true });
  }
  setActiveStudioPage(target, { scrollThumbnail: false });
  // Page sizes can differ, so align again after the target's true dimensions are known.
  alignStudioPageInViewport(slot, 'auto');
  studioPageJumpLockUntil = performance.now() + 900;
  return Boolean(rendered && requestedCanvasIsPainted());
}

const studioPageStack = $('#studio-page-stack');
const studioCanvasArea = $('#studio-canvas-area');
if (studioCanvasArea) {
  if ('ResizeObserver' in window) {
    const studioCanvasAreaObserver = new ResizeObserver(() => updateStudioCanvasAreaWidth(studioCanvasArea));
    studioCanvasAreaObserver.observe(studioCanvasArea);
  }
  updateStudioCanvasAreaWidth(studioCanvasArea);
}
if (studioPageStack) {
  studioPageStack.addEventListener('pointerdown', event => {
    const slot = event.target.closest('.studio-page-sheet[data-page]');
    const slotPage = Number(slot?.dataset.page);
    if (slotPage && slotPage !== state.studio.currentPage && state.studio.activeTool !== 'pan') {
      setActiveStudioPage(slotPage, { scrollThumbnail: false });
    }
  }, true);
  studioPageStack.addEventListener('click', event => {
    const retry = event.target.closest('.studio-page-retry');
    if (retry) renderStudioPage(Number(retry.dataset.page), { priority: true, force: true });
  });
}
if (studioCanvasArea) {
  let activeSyncScheduled = false;
  const syncActivePageToViewport = () => {
    if (activeSyncScheduled) return;
    activeSyncScheduled = true;
    requestAnimationFrame(() => {
      activeSyncScheduled = false;
      if (!state.studio.pdfDoc) return;
      if (state.studio.isLoading) return;
      if (performance.now() < studioPageJumpLockUntil) return;
      const mobilePageFlow = window.matchMedia('(max-width: 900px)').matches;
      const areaRect = mobilePageFlow
        ? { top: $('.topbar')?.getBoundingClientRect().bottom || 0, bottom: window.innerHeight }
        : studioCanvasArea.getBoundingClientRect();
      const centerY = mobilePageFlow
        ? areaRect.top + Math.min((areaRect.bottom - areaRect.top) * 0.34, 260)
        : areaRect.top + Math.min(areaRect.height * 0.38, 280);
      let closest = state.studio.currentPage;
      let distance = Number.POSITIVE_INFINITY;
      const slots = studioPageStack?.children;
      if (!slots?.length) return;
      const anchorFor = slot => {
        const rect = slot.getBoundingClientRect();
        return { rect, anchor: rect.top + Math.min(rect.height * 0.25, 180) };
      };
      let low = 0;
      let high = slots.length;
      while (low < high) {
        const middle = (low + high) >> 1;
        if (anchorFor(slots[middle]).anchor < centerY) low = middle + 1;
        else high = middle;
      }
      for (const index of [low - 1, low]) {
        if (index < 0 || index >= slots.length) continue;
        const { rect, anchor } = anchorFor(slots[index]);
        if (rect.bottom < areaRect.top || rect.top > areaRect.bottom) continue;
        const candidateDistance = Math.abs(anchor - centerY);
        if (candidateDistance < distance) {
          distance = candidateDistance;
          closest = Number(slots[index].dataset.page);
        }
      }
      if (closest !== state.studio.currentPage) setActiveStudioPage(closest);
    });
  };
  studioCanvasArea.addEventListener('scroll', syncActivePageToViewport, { passive: true });
  window.addEventListener('scroll', syncActivePageToViewport, { passive: true });
}

window.jumpToStudioPage = jumpToStudioPage;

async function renderStudioThumbnails() {
  const container = $('#studio-thumbnails-container');
  if (!container) return;
  container.replaceChildren();
  let draggedFromPage = null;

  const commitSidebarReorder = async (fromPage, targetPage, insertAfter) => {
    const total = Number(state.studio.totalCount) || 0;
    if (!Number.isInteger(fromPage) || !Number.isInteger(targetPage) || fromPage === targetPage || fromPage < 1 || targetPage < 1 || fromPage > total || targetPage > total) {
      return;
    }
    const organizer = window.PaperplanePageOrganizer;
    if (!organizer || typeof organizer.reorderPages !== 'function') {
      showToast('Page organizer is still loading. Please retry in a moment.', 'warning');
      return;
    }
    const fromIdx = fromPage - 1;
    let toIdx = insertAfter ? targetPage : targetPage - 1;
    if (fromIdx < toIdx) toIdx -= 1;
    toIdx = Math.max(0, Math.min(total - 1, toIdx));
    if (fromIdx === toIdx) return;
    const order = Array.from({ length: total }, (_, idx) => idx + 1);
    const [movedPage] = order.splice(fromIdx, 1);
    order.splice(toIdx, 0, movedPage);
    await organizer.reorderPages(order);
  };

  container.ondragover = e => {
    if (!draggedFromPage) return;
    e.preventDefault();
  };
  container.ondrop = async e => {
    if (!draggedFromPage) return;
    e.preventDefault();
    const cards = Array.from(container.querySelectorAll('.thumb-card'));
    cards.forEach(c => c.classList.remove('drag-over-top', 'drag-over-bottom'));
    const directCard = e.target?.closest?.('#studio-thumbnails-container .thumb-card');
    let targetCard = directCard;
    if (!targetCard && cards.length) {
      let bestDist = Infinity;
      for (const candidate of cards) {
        const rect = candidate.getBoundingClientRect();
        const mid = rect.top + rect.height / 2;
        const dist = Math.abs(e.clientY - mid);
        if (dist < bestDist) {
          bestDist = dist;
          targetCard = candidate;
        }
      }
    }
    const from = draggedFromPage;
    draggedFromPage = null;
    if (!targetCard) return;
    const targetPage = parseInt(targetCard.dataset.page || '0', 10);
    const rect = targetCard.getBoundingClientRect();
    const after = e.clientY > rect.top + rect.height / 2;
    await commitSidebarReorder(from, targetPage, after);
  };

  for (let i = 1; i <= state.studio.totalCount; i++) {
    const page = await state.studio.pdfDoc.getPage(i);
    const viewport = page.getViewport({ scale: 0.25 });

    const card = document.createElement('div');
    card.className = `thumb-card ${i === state.studio.currentPage ? 'active' : ''}`;
    card.dataset.page = String(i);
    card.draggable = false;

    const thumbCanvas = document.createElement('canvas');
    thumbCanvas.width = viewport.width;
    thumbCanvas.height = viewport.height;
    const thumbCtx = thumbCanvas.getContext('2d');

    await page.render({ canvasContext: thumbCtx, viewport: viewport }).promise;

    card.innerHTML = `
      <div class="thumb-card-footer">
        <button type="button" class="thumb-grip" title="Drag to reorder page ${i}" aria-label="Drag page ${i} to reorder" draggable="false">⠿</button>
        <span>Page ${i}</span>
        <div class="thumb-actions">
          <button type="button" class="thumb-action-btn" title="Rotate 90°">⟳</button>
        </div>
      </div>
    `;
    card.insertBefore(thumbCanvas, card.firstChild);

    let suppressNextClick = false;
    let ptrDrag = null;
    const findHitThumbCard = (clientX, clientY) => {
      const direct = document.elementFromPoint(clientX, clientY)?.closest('#studio-thumbnails-container .thumb-card');
      if (direct) return direct;
      const cards = Array.from(container.querySelectorAll('.thumb-card'));
      let best = null;
      let bestDist = Infinity;
      for (const candidate of cards) {
        const rect = candidate.getBoundingClientRect();
        const mid = rect.top + rect.height / 2;
        const d = Math.abs(clientY - mid);
        if (d < bestDist) {
          bestDist = d;
          best = candidate;
        }
      }
      return best;
    };

    card.addEventListener('pointerdown', e => {
      if (e.button !== undefined && e.button !== 0) return;
      if (e.target.closest('.thumb-action-btn')) return;
      if (e.target.closest('.thumb-grip')) e.preventDefault();
      e.stopPropagation();
      ptrDrag = { pointerId: e.pointerId, fromPage: i, startY: e.clientY, startX: e.clientX, moved: false };
      try { card.setPointerCapture(e.pointerId); } catch { /* ignore */ }
    });
    card.addEventListener('pointermove', e => {
      if (!ptrDrag || e.pointerId !== ptrDrag.pointerId) return;
      if (!ptrDrag.moved && Math.hypot(e.clientX - ptrDrag.startX, e.clientY - ptrDrag.startY) >= 5) {
        ptrDrag.moved = true;
        card.classList.add('dragging');
      }
      if (!ptrDrag.moved) return;
      const hitCard = findHitThumbCard(e.clientX, e.clientY);
      container.querySelectorAll('.thumb-card').forEach(c => {
        if (c !== hitCard) c.classList.remove('drag-over-top', 'drag-over-bottom');
      });
      if (hitCard && Number(hitCard.dataset.page) !== i) {
        const rect = hitCard.getBoundingClientRect();
        const after = e.clientY > rect.top + rect.height / 2;
        hitCard.classList.toggle('drag-over-bottom', after);
        hitCard.classList.toggle('drag-over-top', !after);
      }
    });
    const finishCardDrag = async (e, cancelled = false) => {
      if (!ptrDrag || e.pointerId !== ptrDrag.pointerId) return;
      const activeDrag = ptrDrag;
      ptrDrag = null;
      card.classList.remove('dragging');
      container.querySelectorAll('.thumb-card').forEach(c => c.classList.remove('drag-over-top', 'drag-over-bottom'));
      if (card.hasPointerCapture?.(e.pointerId)) {
        try { card.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
      }
      if (cancelled || !activeDrag.moved) return;
      suppressNextClick = true;
      setTimeout(() => { suppressNextClick = false; }, 120);
      const hitCard = findHitThumbCard(e.clientX, e.clientY);
      if (!hitCard) return;
      const targetPage = parseInt(hitCard.dataset.page || '0', 10);
      const rect = hitCard.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      await commitSidebarReorder(activeDrag.fromPage, targetPage, after);
    };
    card.addEventListener('pointerup', e => finishCardDrag(e, false));
    card.addEventListener('pointercancel', e => finishCardDrag(e, true));

    const rotateBtn = card.querySelector('.thumb-action-btn');
    if (rotateBtn) {
      rotateBtn.addEventListener('click', e => {
        e.preventDefault();
        e.stopPropagation();
        window.PaperplanePageOrganizer?.rotatePages?.([i], 90);
      });
    }

    card.onclick = (e) => {
      if (suppressNextClick || e.target.closest('button')) return;
      $$('.thumb-card').forEach(c => c.classList.remove('active'));
      card.classList.add('active');
      jumpToStudioPage(i);
    };

    container.appendChild(card);
  }
}

async function confirmReplacingStudioDocument() {
  const dirtyCount = window.PaperplaneEditor?.editorState?.serialize?.()?.length || 0;
  const hasUnsaved = Boolean(
    dirtyCount > 0 && (window.PaperplaneEditor?.hasUnsaved?.() || window.PaperplaneEditor?.editorState?.dirty)
  );
  if (!hasUnsaved || typeof window.confirmAction !== 'function') return true;
  return window.confirmAction(
    'You have unsaved annotations on the open PDF. Loading another document will discard them unless you cancel and click Save / Export PDF first.',
    { confirmLabel: 'Replace Document', danger: true }
  );
}

// Studio Document Open Button
const studioUploadBtn = $('#studio-upload-btn');
const studioFileInput = $('#studio-file-input');
if (studioUploadBtn && studioFileInput) {
  studioUploadBtn.onclick = () => {
    studioFileInput.click();
  };
  studioFileInput.onchange = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      if (!await confirmReplacingStudioDocument()) return;
      const loaded = await loadDocumentIntoStudio(file);
      const renderedOk = Boolean(
        loaded
        && state.studio.pdfDoc
        && state.studio.srcFile?.name === file.name
        && Number($('#studio-page-count')?.textContent) === state.studio.totalCount
        && state.studio.totalCount > 0
      );
      if (renderedOk) showToast(`Loaded ${file.name} into Studio!`);
      else showToast('Could not load this PDF in Studio. Check that the file is a valid, readable PDF.', 'error', 5500);
    } finally {
      e.target.value = '';
    }
  };
}

$('#studio-open-ai-btn')?.addEventListener('click', () => openStudioDocumentInAiDocs());

const studioCloseDocBtn = $('#studio-close-doc-btn');
if (studioCloseDocBtn) {
  studioCloseDocBtn.onclick = async () => {
    if (state.studio.srcFile) {
      const confirmed = await window.confirmAction('Close the current PDF and start a blank page? Your open PDF will be removed from this Studio tab.', { confirmLabel: 'Close PDF', danger: true });
      if (!confirmed) return;
    }
    const loaded = await loadDocumentIntoStudio(null, { persist: false });
    if (!loaded) {
      showToast('Could not create a blank Studio document.', 'error', 5500);
      return;
    }
    try {
      await removeLocalWork('studio-pdf', 'studio-position');
      sessionStorage.removeItem(studioPositionSessionKey());
    } catch (error) {
      console.warn('Could not clear the saved Studio PDF after starting a blank page:', error);
      showToast('The blank page is open, but the previous saved PDF could not be cleared.', 'error', 6500);
      return;
    }
    clearLocalWorkMarkerIfEmpty();
    showToast('Started a new blank page. It will not replace your saved PDF until you open another file.', 'info');
  };
}

$('#studio-clear-pdf-btn')?.addEventListener('click', async () => {
  if (!state.studio.srcFile && !state.studio.pdfDoc) {
    showToast('There is no PDF open in Studio.', 'info');
    return;
  }
  const confirmed = await window.confirmAction('Clear the open PDF from Studio and remove its saved browser copy?', { confirmLabel: 'Clear Studio PDF', danger: true });
  if (!confirmed) return;
  if (await clearStudioPdf()) showToast('Studio PDF cleared from this browser.', 'success');
});

// Studio Navigation & Zoom Controls
$('#prev-page-btn').onclick = () => jumpToStudioPage(state.studio.currentPage - 1);

$('#next-page-btn').onclick = () => jumpToStudioPage(state.studio.currentPage + 1);

const pageJumpInput = $('#page-jump-input');
if (pageJumpInput) {
  let lastJumpTarget = null;
  let lastJumpAt = 0;
  const jumpToEnteredPage = () => {
    const target = Math.max(1, Math.min(state.studio.totalCount, Number(pageJumpInput.value) || 1));
    pageJumpInput.value = String(target);
    const now = performance.now();
    if (target === lastJumpTarget && now - lastJumpAt < 500) return;
    lastJumpTarget = target;
    lastJumpAt = now;
    jumpToStudioPage(target);
  };
  pageJumpInput.addEventListener('change', jumpToEnteredPage);
  pageJumpInput.addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      jumpToEnteredPage();
      pageJumpInput.blur();
    }
  });
}

async function refreshVisibleStudioPages() {
  if (!state.studio.pdfDoc) return;
  const area = $('#studio-canvas-area');
  const areaRect = area?.getBoundingClientRect();
  const visible = [...document.querySelectorAll('#studio-page-stack .studio-page-sheet')].filter(slot => {
    if (!areaRect) return Number(slot.dataset.page) === state.studio.currentPage;
    const rect = slot.getBoundingClientRect();
    return rect.bottom >= areaRect.top - areaRect.height && rect.top <= areaRect.bottom + areaRect.height;
  });
  document.querySelectorAll('#studio-page-stack .studio-page-sheet').forEach(slot => {
    const canvas = slot.querySelector('.pdf-page-canvas');
    const page = Number(slot.dataset.page);
    const baseWidth = Number(slot.dataset.baseWidth || 595);
    const baseHeight = Number(slot.dataset.baseHeight || 842);
    const effectiveScale = getStudioPageScale({ width: baseWidth });
    const width = baseWidth * effectiveScale;
    const height = baseHeight * effectiveScale;
    updateStudioPageSlotSize(slot, { width, height });
    slot.dataset.effectiveScale = String(effectiveScale);
    if (canvas) {
      canvas.dataset.rendered = 'false';
      canvas.width = 0;
      canvas.height = 0;
      const status = slot.querySelector('.studio-page-loading');
      if (status) { status.hidden = false; status.textContent = `Loading page ${page}…`; }
    }
  });
  state.studio.renderedPages.clear();
  state.studio.pageRenderTasks.forEach(task => { try { task.cancel(); } catch { /* already complete */ } });
  state.studio.pageRenderTasks.clear();
  const pages = new Set([state.studio.currentPage, ...visible.map(slot => Number(slot.dataset.page))]);
  await Promise.all([...pages].map(page => renderStudioPage(page, { priority: page === state.studio.currentPage, force: true })));
}

function setStudioZoom(value) {
  state.studio.scale = value;
  syncStudioZoomSelect(value);
  refreshVisibleStudioPages();
}

$('#zoom-in-btn').onclick = () => {
  const current = Number(state.studio.scale) || 1.0;
  setStudioZoom(Math.min(3, +(current + 0.25).toFixed(2)));
};

$('#zoom-out-btn').onclick = () => {
  const current = Number(state.studio.scale) || 1.0;
  setStudioZoom(Math.max(0.3, +(current - 0.25).toFixed(2)));
};

$('#zoom-select').onchange = e => setStudioZoom(e.target.value);

// Studio scroll is continuous. Ordinary wheel/touch gestures scroll all pages;
// Ctrl/Cmd+wheel adjusts zoom without interrupting page navigation.
if (studioCanvasArea) studioCanvasArea.addEventListener('wheel', e => {
  if (!e.ctrlKey || !state.studio.pdfDoc) return;
  e.preventDefault();
  const current = Number(state.studio.scale) || 1.0;
  const delta = e.deltaY < 0 ? 0.1 : -0.1;
  setStudioZoom(Math.max(0.3, Math.min(3, +(current + delta).toFixed(2))));
}, { passive: false });

let studioResizeTimer;
window.addEventListener('resize', () => {
  clearTimeout(studioResizeTimer);
  studioResizeTimer = setTimeout(() => {
    if (state.studio.pdfDoc) setupStudioPageObserver();
    refreshVisibleStudioPages();
  }, 180);
});

const drawCanvasEl = $('#pdf-draw-canvas');
if (drawCanvasEl) {
  drawCanvasEl.addEventListener('wheel', e => {
    if (e.ctrlKey) {
      e.preventDefault();
      const current = Number(state.studio.scale) || 1.0;
      const delta = e.deltaY < 0 ? 0.15 : -0.15;
      const newScale = Math.max(0.5, Math.min(3.0, +(current + delta).toFixed(2)));
      setStudioZoom(newScale);
    }
  }, { passive: false });
}

// Phase 2: Professional PDF Editor Suite Integration
const studioTools = [
  'select', 'pan', 'text', 'image', 'rect', 'ellipse',
  'arrow', 'draw', 'sig', 'stamp', 'highlight', 'redact'
];

const toolMapping = {
  'select': 'select',
  'pan': 'pan',
  'text': 'text',
  'image': 'image',
  'rect': 'rectangle',
  'ellipse': 'ellipse',
  'arrow': 'arrow',
  'draw': 'drawing',
  'sig': 'signature',
  'stamp': 'stamp',
  'highlight': 'highlight',
  'redact': 'redact'
};

studioTools.forEach(t => {
  const btn = $(`#tool-${t}-btn`);
  if (btn) {
    btn.onclick = () => {
      studioTools.forEach(x => $(`#tool-${x}-btn`)?.classList.remove('active'));
      btn.classList.add('active');
      const mapped = toolMapping[t] || t;
      state.studio.activeTool = mapped;
      if (window.PaperplaneEditor) {
        window.PaperplaneEditor.setTool(mapped);
      }
      const drawCanvas = $('#pdf-draw-canvas');
      if (drawCanvas) {
        drawCanvas.style.pointerEvents = t === 'pan' ? 'none' : 'auto';
        drawCanvas.style.cursor = t === 'pan' ? 'default' : t === 'select' ? 'default' : 'crosshair';
      }
      if (t === 'stamp' && state.studio.pdfDoc) {
        showToast('Stamp mode active — click on any PDF page to choose and place a stamp.', 'info', 3500);
      }
    };
  }
});

// Ensure interactive canvas tools (especially Stamp/Text/Note/Signature) also trigger
// when the user clicks on another page slot whose overlay hasn't been attached yet (ID 445).
$('#studio-page-stack')?.addEventListener('click', async event => {
  if (!state.studio.pdfDoc) return;
  const activeTool = state.studio.activeTool || 'pan';
  if (!['stamp', 'text', 'note', 'signature'].includes(activeTool)) return;
  if (event.target.closest('#pdf-draw-canvas')) return;
  const slot = event.target.closest('.studio-page-sheet');
  if (!slot) return;
  const clickedPage = Number(slot.dataset.page || state.studio.currentPage || 1);
  if (clickedPage >= 1 && clickedPage !== state.studio.currentPage) {
    setActiveStudioPage(clickedPage, { scrollThumbnail: false });
  }
  await renderStudioPage(clickedPage, { priority: true });
  const editorCanvas = window.PaperplaneEditor?.canvas;
  if (editorCanvas && editorCanvas._mapper) {
    const targetEl = editorCanvas._ensureEditCanvas() || slot;
    const docPt = editorCanvas._mapper.screenToDoc(event.clientX, event.clientY, targetEl);
    if (activeTool === 'stamp') editorCanvas._showStampPicker(docPt);
    else if (activeTool === 'text') editorCanvas._showTextDialog(docPt);
    else if (activeTool === 'note') editorCanvas._showNoteDialog(docPt);
    else if (activeTool === 'signature') editorCanvas._showSignatureDialog(docPt);
  }
});

// Color and stroke controls
$('#editor-color-picker')?.addEventListener('input', e => {
  if (window.PaperplaneEditor) window.PaperplaneEditor.setColor(e.target.value);
});

$('#editor-stroke-width')?.addEventListener('change', e => {
  if (window.PaperplaneEditor) window.PaperplaneEditor.setStrokeWidth(Number(e.target.value));
});

// Object actions
$('#editor-delete-obj-btn')?.addEventListener('click', () => {
  if (window.PaperplaneEditor?.canvas) window.PaperplaneEditor.canvas.deleteSelected();
});

// Undo & Redo buttons
$('#editor-undo-btn')?.addEventListener('click', () => {
  if (window.PaperplaneEditor) window.PaperplaneEditor.undo();
});

$('#editor-redo-btn')?.addEventListener('click', () => {
  if (window.PaperplaneEditor) window.PaperplaneEditor.redo();
});

// Clear canvas button
$('#clear-canvas-btn')?.addEventListener('click', async () => {
  if (window.PaperplaneEditor) {
    const confirmed = window.confirmAction
      ? await window.confirmAction('Clear all annotations on this page?', { confirmLabel: 'Clear page', danger: true })
      : confirm('Clear all annotations on this page?');
    if (confirmed) {
      window.PaperplaneEditor.clearPage(state.studio.currentPage);
    }
  }
});

// Page insertion, duplication, and deletion are owned by the Phase 3 page
// organizer controller. Avoid a second legacy handler here: it ran a parallel
// mutation and called the removed initStudioViewer() entry point.
$('#editor-extract-page-btn')?.addEventListener('click', () => {
  if (!window.PaperplanePageOrganizer || !state.studio.pdfDoc) return;
  window.PaperplanePageOrganizer.extractSelected();
});

// Export / Save PDF Button
$('#save-studio-btn')?.addEventListener('click', async () => {
  if (window.PaperplaneEditor && window.PaperplaneEditor.editorState.sourceFile) {
    await window.PaperplaneEditor.exportPDF();
  } else {
    showToast('No PDF loaded in editor.', 'error');
  }
});

// Wire Phase 2 Text Floating Panel
const textPanel = $('#editor-text-panel');
if (textPanel) {
  $('#editor-cancel-text-btn')?.addEventListener('click', () => {
    textPanel.hidden = true;
  });

  let textBold = false;
  let textItalic = false;

  $('#editor-text-bold')?.addEventListener('click', e => {
    textBold = !textBold;
    e.currentTarget.classList.toggle('active', textBold);
  });

  $('#editor-text-italic')?.addEventListener('click', e => {
    textItalic = !textItalic;
    e.currentTarget.classList.toggle('active', textItalic);
  });

  $('#editor-place-text-btn')?.addEventListener('click', () => {
    const input = $('#editor-text-input');
    const text = input ? input.value.trim() : '';
    if (!text) {
      showToast('Please type text to place.', 'error');
      return;
    }
    const fontSize = Number($('#editor-font-size')?.value) || 16;
    const color = $('#editor-text-color')?.value || '#142023';

    if (window.PaperplaneEditor?.canvas) {
      window.PaperplaneEditor.canvas.placeTextObject(text, {
        fontSize,
        color,
        bold: textBold,
        italic: textItalic
      });
    }
    textPanel.hidden = true;
    if (input) input.value = '';
  });
}

// Wire Phase 2 Signature Modal
const sigModal = $('#editor-signature-modal');
if (sigModal) {
  let sigPad = null;
  let sigMode = 'draw';

  function ensureSigPad() {
    if (!sigPad) {
      const sigCanvas = $('#editor-sig-canvas');
      if (sigCanvas && window.EditorClasses?.SignaturePad) {
        sigPad = new window.EditorClasses.SignaturePad(sigCanvas);
      }
    }
    return sigPad;
  }

  sigModal.addEventListener('paperplane:signature-open', () => {
    const pad = ensureSigPad();
    if (pad) pad.setMode(sigMode);
  });

  $('#sig-tab-draw')?.addEventListener('click', () => {
    sigMode = 'draw';
    $('#sig-tab-draw').classList.add('active');
    $('#sig-tab-type').classList.remove('active');
    $('#sig-draw-pane').hidden = false;
    $('#sig-type-pane').hidden = true;
    const pad = ensureSigPad();
    if (pad) pad.setMode('draw');
  });

  $('#sig-tab-type')?.addEventListener('click', () => {
    sigMode = 'type';
    $('#sig-tab-type').classList.add('active');
    $('#sig-tab-draw').classList.remove('active');
    $('#sig-type-pane').hidden = false;
    $('#sig-draw-pane').hidden = true;
    const pad = ensureSigPad();
    if (pad) pad.setMode('type');
  });

  $('#editor-sig-type-input')?.addEventListener('input', e => {
    const val = e.target.value;
    const preview = $('#sig-type-preview');
    if (preview) preview.textContent = val || 'Your Signature';
    const pad = ensureSigPad();
    if (pad) pad.setTypedText(val);
  });

  $('#editor-sig-clear-btn')?.addEventListener('click', () => {
    const pad = ensureSigPad();
    if (pad) pad.clear();
    const typeInp = $('#editor-sig-type-input');
    if (typeInp) typeInp.value = '';
    const preview = $('#sig-type-preview');
    if (preview) preview.textContent = 'Your Signature';
  });

  $('#editor-sig-close-btn')?.addEventListener('click', () => { sigModal.hidden = true; });
  $('#editor-sig-cancel-btn')?.addEventListener('click', () => { sigModal.hidden = true; });

  $('#editor-sig-place-btn')?.addEventListener('click', () => {
    const pad = ensureSigPad();
    let dataURL = null;
    let typedText = null;

    if (sigMode === 'draw') {
      if (pad && !pad.isEmpty()) {
        dataURL = pad.toDataURL();
      } else {
        showToast('Please draw your signature before placing.', 'error');
        return;
      }
    } else {
      const typeInp = $('#editor-sig-type-input');
      typedText = typeInp ? typeInp.value.trim() : '';
      if (!typedText) {
        showToast('Please type your name for signature.', 'error');
        return;
      }
    }

    const docRaw = sigModal.dataset.pendingDoc;
    const doc = docRaw ? JSON.parse(docRaw) : { x: 72, y: 500 };

    if (window.PaperplaneEditor?.canvas) {
      window.PaperplaneEditor.canvas.placeSignature(dataURL, typedText, doc);
    }
    sigModal.hidden = true;
    if (pad) pad.clear();
  });
}

// Wire Phase 2 Document Stamp Picker
const stampModal = $('#editor-stamp-picker');
if (stampModal) {
  let stampBackdropMouseDown = false;
  stampModal.addEventListener('mousedown', (e) => {
    stampBackdropMouseDown = (e.target === stampModal);
  });
  stampModal.addEventListener('click', (e) => {
    if (e.target === stampModal && stampBackdropMouseDown) {
      stampModal.hidden = true;
    }
    stampBackdropMouseDown = false;
  });
  $('#editor-stamp-close-btn')?.addEventListener('click', () => { stampModal.hidden = true; });

  $$('.stamp-preset-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const label = btn.dataset.label || 'APPROVED';
      const color = btn.dataset.color || '#10b981';
      if (window.PaperplaneEditor?.canvas) {
        window.PaperplaneEditor.canvas.placeStamp(label, color);
      }
      stampModal.hidden = true;
    });
  });

  $('#editor-custom-stamp-btn')?.addEventListener('click', () => {
    const input = $('#editor-custom-stamp-text');
    const label = input ? input.value.trim().toUpperCase() : '';
    if (!label) {
      showToast('Enter a custom stamp label.', 'error');
      return;
    }
    if (window.PaperplaneEditor?.canvas) {
      window.PaperplaneEditor.canvas.placeStamp(label, '#ef4444');
    }
    stampModal.hidden = true;
    if (input) input.value = '';
  });
}

// Wire 2-Tier Studio Ribbon: Annotate vs Organize Mode Switcher
const btnModeAnnotate = $('#btn-mode-annotate');
const btnModeOrganize = $('#btn-mode-organize');
const annotateRibbon = $('#studio-annotate-ribbon');
const batchBar = $('#organizer-batch-bar');

if (btnModeAnnotate && btnModeOrganize) {
  btnModeAnnotate.onclick = () => {
    btnModeAnnotate.classList.add('active');
    btnModeOrganize.classList.remove('active');
    if (window.matchMedia('(max-width: 900px)').matches) {
      $('#app-shell')?.classList.remove('studio-pages-open');
      $('#studio-mobile-pages-btn')?.setAttribute('aria-expanded', 'false');
    }
    if (annotateRibbon) annotateRibbon.hidden = false;
    if (batchBar) batchBar.hidden = true;
    if (window.PaperplanePageOrganizer) {
      window.PaperplanePageOrganizer._updateBatchToolbar({ syncLayout: false });
    }
    syncStudioBatchPanelLocation();
  };

  btnModeOrganize.onclick = () => {
    btnModeOrganize.classList.add('active');
    btnModeAnnotate.classList.remove('active');
    if (window.matchMedia('(max-width: 900px)').matches) {
      // Page selection only exists in the mobile pages drawer. Open it as part
      // of entering Organize mode so the selected mode always exposes its work.
      $('#app-shell')?.classList.add('studio-pages-open');
      $('#studio-mobile-pages-btn')?.setAttribute('aria-expanded', 'true');
      $('#studio-mobile-properties-panel')?.setAttribute('hidden', '');
      $('#studio-mobile-properties-btn')?.setAttribute('aria-expanded', 'false');
    }
    if (annotateRibbon) annotateRibbon.hidden = true;
    if (window.PaperplanePageOrganizer) {
      if (window.PaperplanePageOrganizer.state.selectedPages.size === 0 && window.PaperplanePageOrganizer.state.totalCount > 0) {
        const active = Math.max(1, Number(window.PaperplanePageOrganizer.state.activePage) || Number(state.studio.currentPage) || 1);
        window.PaperplanePageOrganizer.state.select(active, false, false);
        window.PaperplanePageOrganizer._updateCardStates();
      }
      window.PaperplanePageOrganizer._updateBatchToolbar({ syncLayout: false });
    } else if (batchBar) {
      batchBar.hidden = true;
    }
    syncStudioBatchPanelLocation();
  };
}

// Wire Studio "More Tools" Dropdown Menu
const moreToolsTrigger = $('#btn-more-tools-trigger');
const moreToolsMenu = $('#studio-more-dropdown');

if (moreToolsTrigger && moreToolsMenu) {
  const moreToolsOriginalParent = moreToolsMenu.parentElement;
  const moreToolsOriginalNext = moreToolsMenu.nextSibling;
  const closeMoreToolsMenu = ({ restoreFocus = false } = {}) => {
    moreToolsMenu.hidden = true;
    moreToolsTrigger.setAttribute('aria-expanded', 'false');
    moreToolsMenu.style.removeProperty('position');
    moreToolsMenu.style.removeProperty('inset');
    moreToolsMenu.style.removeProperty('left');
    moreToolsMenu.style.removeProperty('top');
    moreToolsMenu.style.removeProperty('width');
    moreToolsMenu.style.removeProperty('max-height');
    moreToolsMenu.style.removeProperty('overflow-y');
    if (moreToolsMenu.parentElement === document.body && moreToolsOriginalParent) {
      moreToolsOriginalParent.insertBefore(moreToolsMenu, moreToolsOriginalNext);
    }
    if (restoreFocus) moreToolsTrigger.focus();
  };

  const openMoreToolsMenu = () => {
    // Move the popover out of the horizontally scrolling ribbon before measuring
    // it. This keeps all seven actions visible instead of clipping to one row.
    document.body.appendChild(moreToolsMenu);
    moreToolsMenu.hidden = false;
    moreToolsTrigger.setAttribute('aria-expanded', 'true');
    const triggerRect = moreToolsTrigger.getBoundingClientRect();
    const margin = 8;
    const maxHeight = Math.min(480, Math.floor(window.innerHeight * 0.7));
    moreToolsMenu.style.position = 'fixed';
    moreToolsMenu.style.inset = 'auto';
    moreToolsMenu.style.width = `min(280px, calc(100vw - ${margin * 2}px))`;
    moreToolsMenu.style.maxHeight = `${maxHeight}px`;
    moreToolsMenu.style.overflowY = 'auto';
    const menuRect = moreToolsMenu.getBoundingClientRect();
    const left = Math.max(margin, Math.min(triggerRect.left, window.innerWidth - menuRect.width - margin));
    const below = window.innerHeight - triggerRect.bottom - margin;
    const above = triggerRect.top - margin;
    const placeBelow = below >= Math.min(menuRect.height, maxHeight) || below >= above;
    const availableHeight = Math.max(120, Math.min(maxHeight, placeBelow ? below : above));
    moreToolsMenu.style.maxHeight = `${availableHeight}px`;
    moreToolsMenu.style.left = `${left}px`;
    moreToolsMenu.style.top = placeBelow ? `${triggerRect.bottom + margin}px` : `${Math.max(margin, triggerRect.top - Math.min(menuRect.height, availableHeight) - margin)}px`;
    moreToolsMenu.querySelector('.studio-dropdown-item')?.focus();
  };

  moreToolsTrigger.onclick = (e) => {
    e.stopPropagation();
    if (moreToolsMenu.hidden) openMoreToolsMenu();
    else closeMoreToolsMenu();
  };

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !moreToolsMenu.hidden) {
      closeMoreToolsMenu({ restoreFocus: true });
    }
  });

  document.addEventListener('click', (e) => {
    if (!moreToolsMenu.hidden && !moreToolsMenu.contains(e.target) && !moreToolsTrigger.contains(e.target)) {
      closeMoreToolsMenu();
    }
  });

  $$('.studio-dropdown-item', moreToolsMenu).forEach(item => {
    item.addEventListener('click', () => {
      closeMoreToolsMenu();
    });
  });

  window.addEventListener('resize', () => {
    if (!moreToolsMenu.hidden) closeMoreToolsMenu();
  }, { passive: true });
}

function initStudioDrawingLayer() {
  // Retained as fallback when PaperplaneEditor is not loaded
  const canvas = $('#pdf-draw-canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  state.studio.drawContext = ctx;
}

// ----------------------------------------------------------------------
// Dynamic Options Panel Generator
// ----------------------------------------------------------------------

function initSignToolCanvas() {
  const canvas = $('#sign-draw-canvas');
  const clearButton = $('#sign-clear-canvas');
  const output = $('#signature_data');
  const status = $('#sign-draw-status');
  if (!canvas || !clearButton || !output) return;
  const context = canvas.getContext('2d');
  if (!context) return;
  context.lineCap = 'round';
  context.lineJoin = 'round';
  context.strokeStyle = $('#signature_color')?.value || '#243b53';
  $('#signature_color')?.addEventListener('input', event => { context.strokeStyle = event.target.value; });
  context.lineWidth = 5;
  let drawing = false;
  let hasInk = false;
  const point = event => {
    const bounds = canvas.getBoundingClientRect();
    return {
      x: (event.clientX - bounds.left) * canvas.width / bounds.width,
      y: (event.clientY - bounds.top) * canvas.height / bounds.height
    };
  };
  const finish = () => {
    if (!drawing) return;
    drawing = false;
    output.value = hasInk ? canvas.toDataURL('image/png') : '';
    if (status) status.textContent = hasInk ? 'Drawn signature ready to place.' : 'Draw a signature or enter a printed signer name.';
  };
  canvas.addEventListener('pointerdown', event => {
    event.preventDefault();
    drawing = true;
    hasInk = true;
    canvas.setPointerCapture(event.pointerId);
    const p = point(event);
    context.beginPath();
    context.moveTo(p.x, p.y);
    context.lineTo(p.x + 0.1, p.y + 0.1);
    context.stroke();
  });
  canvas.addEventListener('pointermove', event => {
    if (!drawing) return;
    const p = point(event);
    context.lineTo(p.x, p.y);
    context.stroke();
  });
  canvas.addEventListener('pointerup', finish);
  canvas.addEventListener('pointercancel', finish);
  clearButton.addEventListener('click', () => {
    context.clearRect(0, 0, canvas.width, canvas.height);
    drawing = false;
    hasInk = false;
    output.value = '';
    if (status) status.textContent = 'Signature cleared. You can draw again or use the printed name below.';
    updateButton();
  });
}

let refreshActiveMarkPreviewPageCount = null;
let markPreviewPageCountRequest = 0;

function renderOptions() {
  refreshActiveMarkPreviewPageCount = null;
  const o = $('#options');
  if (!o) return;
  let fields = '';

  if (state.operation === 'merge') {
    fields += field('password', 'File Password (optional, if any file is encrypted)', 'password', 'Password for protected files');
  } else if (state.operation === 'scan_pdf') {
    fields += selectField('page_size', 'PDF page size', [
      { value: 'a4', label: 'A4 paper (recommended)' },
      { value: 'letter', label: 'US Letter paper' },
      { value: 'original', label: 'Original photo size at 200 DPI' }
    ]);
    fields += '<small class="option-help option-field-wide">Photos are fitted without stretching. Original size uses 200 DPI; pixel dimensions are not treated as PDF points. Browser mode keeps images on this device but skips automatic contrast and sharpness enhancement; switch browser processing off to use enhanced server processing.</small>';
  } else if (['split', 'remove'].includes(state.operation)) {
    if (state.operation === 'split') {
      const pageCount = state.splitPageCount;
      if (pageCount === 1) {
        fields += '<div class="option-field option-field-wide" style="background: rgba(239,68,68,0.1); border: 1px solid rgba(239,68,68,0.3); border-radius: 8px; padding: 12px;"><strong style="color: #ef4444;">⚠️ Only 1 page found and can\'t be split</strong><p style="margin: 4px 0 0; font-size: 12px; color: var(--text-muted);">This document only contains 1 page. Splitting requires a multi-page document.</p></div>';
      } else if (pageCount && pageCount > 1) {
        const rangeExample = pageCount >= 10
          ? '1-3, 5, 8-10'
          : pageCount >= 5
            ? '1-3, 5'
            : `1-${pageCount}`;
        fields += `<div class="option-field option-field-wide" style="background: rgba(16,185,129,0.1); border: 1px solid rgba(16,185,129,0.3); border-radius: 8px; padding: 10px 14px; margin-bottom: 8px;"><strong style="color: #10b981;">📄 Document Analyzed: Total ${pageCount} pages found</strong></div>`;
        fields += selectField('split_mode', 'Split Mode', [
          { value: 'all_pages', label: `All ${pageCount} pages as PDFs (ZIP)` },
          { value: 'range', label: 'Extract custom page ranges' }
        ]);
        fields += `<div class="option-field option-field-wide" id="split-range-container"><label for="pages">Pages or ranges to extract</label><input id="pages" type="text" placeholder="e.g. ${rangeExample}" value="1-${pageCount}"></div>`;
        fields += '<p class="option-help option-field-wide" id="split-mode-help" role="status" aria-live="polite"></p>';
      } else {
        fields += field('pages', 'Pages or ranges to extract (e.g. 1-3, 5, 8-12)', 'text', '1-3, 5, 8-12');
      }
    } else {
      fields += field('pages', 'Pages to remove (e.g. 2, 4-6)', 'text', '2, 4-6');
    }
  } else if (state.operation === 'rotate') {
    fields += selectField('degrees', 'Rotation Angle', [90, 180, 270]);
  } else if (state.operation === 'compare') {
    fields += '<div class="option-field option-field-wide"><small class="option-help">Browser processing compares selectable text on this device when possible; scans need OCR, and comparisons exceeding browser limits automatically switch to Server Processing (counts toward daily quota on free plans).</small></div>';
  } else if (state.operation === 'pdf_to_word') {
    fields += '<div class="option-field option-field-wide"><small class="option-help" id="pdf-to-word-capability-copy"></small></div>';
  } else if (state.operation === 'pdf_to_markdown') {
    fields += '<div class="option-field option-field-wide"><small class="option-help">Browser mode extracts selectable text and basic heading/list formatting on this device. Unmapped custom-font glyphs are flagged clearly so browser export finishes reliably without requiring sign-in; tables, math layout, and scanned text are not reconstructed.</small></div>';
  } else if (state.operation === 'organize') {
    fields += '<div class="option-field option-field-wide"><label>Visual page order</label><p class="option-help">Drag page tiles to reorder. On touch screens, use the arrow buttons. The exported PDF follows this order.</p><div id="organizer-order-status" class="organizer-order-status" role="status">Add a PDF to preview its pages.</div><div id="organizer-order-grid" class="organizer-order-grid" aria-label="Visual PDF page order"></div></div>';
    fields += '<div class="option-field option-field-wide"><label for="pages">Advanced: comma-separated page order</label><input id="pages" type="text" placeholder="For example: 3,1,2" autocomplete="off"><small class="option-help">Include every page number exactly once. This list stays synchronized with the visual order.</small></div>';
  } else if (state.operation === 'compress') {
    fields += selectField('preset', 'Target Compression Preset', [
      { value: '100kb', label: '🎯 Under 100 KB (Govt / SSC Exam Form)' },
      { value: '200kb', label: '🎯 Under 200 KB (UPSC / NTA / NEET)' },
      { value: '500kb', label: '🎯 Under 500 KB (State PSC & College)' },
      { value: 'balanced', label: 'Balanced (Standard 75% Quality)' },
      { value: 'high', label: 'High Compression (60% Quality)' },
      { value: 'extreme', label: 'Extreme Compression (Smallest Size)' },
      { value: 'custom', label: 'Custom Quality & DPI' }
    ]);
    fields += field('target_size_kb', 'Or Specify Custom Target Size (KB)', 'number', '', '10', '50000', '5');
    fields += selectField('quality', 'Image Quality (for Custom mode)', [
      { value: '65', label: '65 (High Compression)' },
      { value: '75', label: '75 (Balanced)' },
      { value: '85', label: '85 (Low Loss)' }
    ]);
    fields += selectField('dpi', 'Max Image Resolution (for Custom mode)', [
      { value: '150', label: '150 DPI (Screen)' },
      { value: '72', label: '72 DPI (Web)' },
      { value: '300', label: '300 DPI (Print)' }
    ]);
  } else if (state.operation === 'photo_resizer') {
    fields += selectField('preset', 'Exam Preset', [
      { value: 'ssc_photo', label: 'SSC Photo 20-50KB' },
      { value: 'ssc_sign', label: 'SSC Signature 10-20KB' },
      { value: 'upsc_photo', label: 'UPSC Photo 20-300KB' },
      { value: 'upsc_sign', label: 'UPSC Sign 20-300KB' },
      { value: 'ibps_photo', label: 'IBPS Photo 20-50KB' },
      { value: 'ibps_sign', label: 'IBPS Sign 10-20KB' }
    ]);
    fields += '<small class="option-help option-field-wide">Pixel dimensions — SSC photo 350 × 450, signature 400 × 200; UPSC photo/signature 350 × 350; IBPS photo 200 × 230, signature 140 × 60. To avoid KB/KiB ambiguity, outputs clear the minimum KiB threshold and stay below the decimal KB maximum (50 KB = 50,000 bytes). Check your exam portal’s current rules.</small>';
    fields += selectField('format', 'Output Format', [
      { value: 'jpg', label: 'JPG Image (Standard for portals)' },
      { value: 'pdf', label: 'PDF Document (Single-page)' }
    ]);
  } else if (state.operation === 'photo_compress') {
    fields += field('target_kb', 'Target File Size (KB)', 'number', '100', '10', '10000', '5', '100');
    fields += selectField('quality', 'Image Quality', [
      { value: '75', label: '75% (Balanced - Recommended)' },
      { value: '60', label: '60% (High Compression)' },
      { value: '85', label: '85% (Low Compression, High Detail)' },
      { value: '95', label: '95% (Maximum Quality)' }
    ]);
  } else if (state.operation === 'photo_resize') {
    fields += selectField('preset', 'Preset Dimensions', [
      { value: 'custom', label: 'Custom Width & Height' },
      { value: 'passport', label: '📸 Passport Size (3.5 × 4.5 cm / 350 × 450 px)' },
      { value: 'signature', label: '✍️ Signature Box (4.0 × 2.0 cm / 400 × 200 px)' },
      { value: 'fhd', label: '🖥️ Full HD (1920 × 1080 px)' },
      { value: 'square', label: '📱 Square (1080 × 1080 px)' }
    ]);
    fields += field('width', 'Width (px)', 'number', '', '1', '10000', '1');
    fields += field('height', 'Height (px)', 'number', '', '1', '10000', '1');
    fields += field('scale_percent', 'Or Scale Percentage (%)', 'number', '', '1', '500', '1');
    fields += '<small class="option-help option-field-wide">When both dimensions are set, the image is fitted without stretching and centered on a white canvas.</small>';
  } else if (state.operation === 'photo_merge') {
    fields += selectField('layout', 'Merge Layout', [
      { value: 'vertical', label: '↕️ Stack Vertically (Top to Bottom)' },
      { value: 'horizontal', label: '↔️ Side by Side (Horizontal)' },
      { value: 'grid', label: '🔲 Grid (automatic columns)' }
    ]);
  } else if (state.operation === 'mask_aadhaar') {
    fields += '<div class="option-field option-field-wide" style="background: rgba(16,185,129,0.08); border: 1px solid rgba(16,185,129,0.3); border-radius: 8px; padding: 12px;"><strong style="color: #10b981;">🛡️ UIDAI Compliant 1-Click Masking</strong><p style="margin: 4px 0 0; font-size: 12px; color: var(--text-muted);">Paperplane automatically searches for 12-digit Aadhaar numbers and permanently black-boxes or redacts the first 8 digits (XXXX-XXXX-1234) in memory.</p></div>';
  } else if (state.operation === 'grayscale') {
    fields += '<div class="option-field option-field-wide" style="background: rgba(59,130,246,0.08); border: 1px solid rgba(59,130,246,0.3); border-radius: 8px; padding: 12px;"><strong style="color: #3b82f6;">🖤 Grayscale for monochrome printing</strong><p style="margin: 4px 0 0; font-size: 12px; color: var(--text-muted);">Already-grayscale PDFs are preserved. Colored pages are rendered as images, so the output can be larger and their text may lose searchability. To add a searchable text layer afterward, <a href="/ocr-pdf">run OCR PDF</a>. Use Compress PDF when reducing file size is your goal.</p></div>';
  } else if (state.operation === 'flatten') {
    fields += '<div class="option-field option-field-wide" style="background: rgba(245,158,11,0.08); border: 1px solid rgba(245,158,11,0.3); border-radius: 8px; padding: 12px;"><strong style="color: #f59e0b;">📑 Permanent Form Flattening</strong><p style="margin: 4px 0 0; font-size: 12px; color: var(--text-muted);">Permanently bakes interactive AcroForm field values directly into the page content, preventing further modification in final submissions.</p></div>';
  } else if (state.operation === 'watermark') {
    fields += field('text', 'Watermark text (or choose an image below)', 'text', 'Type watermark text');
    fields += field('opacity', 'Opacity (0.05 to 0.8)', 'number', '0.2', '0.05', '0.8', '0.01');
    fields += '<div class="option-field"><label for="mark_color">Mark colour</label><input id="mark_color" type="color" value="#243b53"></div>';
    fields += selectField('mark_background', 'Page background behind mark', [{value:'unknown',label:'Unknown / mixed'}, {value:'light',label:'Mostly light'}, {value:'dark',label:'Mostly dark'}]);
    fields += '<div class="option-field option-field-wide"><div id="mark_preview" class="mark-contrast-preview" data-operation="watermark"><div class="mark-preview-page" aria-hidden="true"><canvas class="mark-preview-canvas" hidden></canvas><span class="mark-preview-mark"></span></div><p class="mark-preview-caption"></p></div></div>';
    fields += '<div class="option-field option-field-wide"><small class="option-help">Text and PNG/JPEG image watermarks can run locally in your browser. Unsupported image formats need temporary server processing and an upload confirmation.</small></div>';
    fields += '<div class="option-field"><label for="watermark_image_file">Or Select Watermark Image</label><input id="watermark_image_file" type="file" accept="image/*"></div>';
  } else if (state.operation === 'page_numbers') {
    fields += selectField('position', 'Position', ['Footer center', 'Footer left', 'Footer right', 'Header center', 'Header left', 'Header right']);
    fields += selectField('format', 'Numbering Format', ['Page {n} of {total}', 'Page {n}', '{n}']);
    fields += field('start_number', 'Starting Number', 'number', '1', '1', '9999', '1');
    fields += field('start_page', 'First Page to Number', 'number', '1', '1', '9999', '1');
    fields += '<div class="option-field"><label for="mark_color">Number colour</label><input id="mark_color" type="color" value="#243b53"></div>';
    fields += selectField('mark_background', 'Page background behind number', [{value:'unknown',label:'Unknown / mixed'}, {value:'light',label:'Mostly light'}, {value:'dark',label:'Mostly dark'}]);
    fields += '<div class="option-field option-field-wide"><div id="mark_preview" class="mark-contrast-preview" data-operation="page_numbers"><div class="mark-preview-page" aria-hidden="true"><canvas class="mark-preview-canvas" hidden></canvas><span class="mark-preview-mark"></span></div><p class="mark-preview-caption"></p></div></div>';
  } else if (['protect', 'unlock'].includes(state.operation)) {
    fields += field('password', 'PDF Password', 'password', 'Enter password');
    fields += '<div class="option-field option-field-wide"><button type="button" class="btn-secondary-action" id="open-security-audit-tool-btn">Open Security Audit &amp; Sanitize</button><small class="option-help">Upload a PDF above, then inspect or sanitize that file here.</small></div>';
  } else if (state.operation === 'redact') {
    fields += field('terms', 'Keywords to permanently sanitize', 'text', 'SSN, account number, secret');
  } else if (state.operation === 'crop') {
    fields += ['left', 'top', 'right', 'bottom'].map(side => field(side, `${side} margin (pt)`, 'number', '0', '0', '1000', '1')).join('');
  } else if (state.operation === 'edit') {
    fields += field('text', 'Text to stamp', 'text', 'APPROVED');
    fields += field('page', 'Page number', 'number', '1', '1', '999', '1');
    fields += field('x', 'X coordinate (pt)', 'number', '72', '0', '9999', '1');
    fields += field('y', 'Y coordinate (pt)', 'number', '72', '0', '9999', '1');
  } else if (state.operation === 'translate') {
    fields += selectField('target_language', 'Target Language', ['es (Spanish)', 'fr (French)', 'de (German)', 'hi (Hindi)', 'ja (Japanese)', 'zh (Chinese)', 'ar (Arabic)', 'pt (Portuguese)', 'it (Italian)', 'ru (Russian)']);
  } else if (state.operation === 'ai_chat') {
    fields += '<div class="option-field option-field-wide"><label for="question">Ask this document</label><input id="question" type="text" placeholder="Ask any question about this document (e.g. key terms, dates, summary)..." autocomplete="off"></div>';
  } else if (state.operation === 'ocr') {
    fields += selectField('language', 'OCR Language', ['eng (English)', 'spa (Spanish)', 'deu (German)', 'fra (French)', 'hin (Hindi)']);
  } else if (state.operation === 'repair') {
    fields += selectField('mode', 'Repair Mode', [
      { value: 'automatic', label: 'Automatic recovery' },
      { value: 'validate_only', label: 'Validate structure only' }
    ]);
  } else if (['word_to_pdf', 'excel_to_pdf', 'powerpoint_to_pdf'].includes(state.operation)) {
    fields += '<div class="option-field option-field-wide option-engine-badge"><span class="engine-badge-dot"></span><div><strong>Paperplane High-Fidelity Engine</strong><small>Enterprise headless conversion with ISO-standard fidelity.</small></div></div>';
  } else if (state.operation === 'pdf_to_jpg') {
    fields += '<div class="option-field option-field-wide"><label for="pages">Pages to export (optional)</label><input id="pages" type="text" inputmode="numeric" placeholder="All pages, or e.g. 1, 3-5" aria-describedby="pdf-to-jpg-pages-help"><small class="option-help" id="pdf-to-jpg-pages-help">Leave blank for all pages. Enter page numbers or ranges from the PDF, separated by commas.</small></div>';
    fields += selectField('dpi', 'Export Resolution', [
      { value: '150', label: '150 DPI (Balanced)' },
      { value: '300', label: '300 DPI (Print)' },
      { value: '72', label: '72 DPI (Web)' },
    ]);
  } else if (state.operation === 'pdf_to_pdfa') {
    fields += selectField('conformance', 'PDF/A Conformance', [
      { value: '1b', label: 'PDF/A-1b (Archival standard)' },
      { value: '2b', label: 'PDF/A-2b (Modern vector)' },
    ]);
  } else if (state.operation === 'annotate') {
    fields += selectField('annot_type', 'Annotation Type', ['highlight', 'underline', 'strikeout', 'note', 'rect']);
    fields += field('page', 'Target Page Number', 'number', '1', '1', '999', '1');
    fields += field('text', 'Text to find & annotate', 'text', 'Enter exact text from the selected page');
    fields += field('content', 'Comment / Sticky Note Text', 'text', 'Enter your note');
    fields += '<p class="option-help option-field-wide">Browser mode adds searchable PDF highlight, underline, or strikeout annotations when the exact phrase matches a single text block. Multi-block text, sticky notes, and rectangles use Server Processing after you confirm upload.</p>';
  } else if (state.operation === 'summarize') {
    fields += '<div class="option-field" style="grid-column: span 2;"><label>Executive Document Summary</label><p style="color: var(--text-muted); font-size: 13px;">Generates executive briefing and key bullet points using deep NLP summarization.</p></div>';
  } else if (state.operation === 'sign') {
    fields += '<div class="option-field"><label for="signature_color">Signature colour</label><input id="signature_color" type="color" value="#243b53"></div>';
    fields += selectField('mark_background', 'Page background behind signature', [{value:'unknown',label:'Unknown / mixed'}, {value:'light',label:'Mostly light'}, {value:'dark',label:'Mostly dark'}]);
    fields += '<div class="option-field option-field-wide"><div id="mark_preview" class="mark-contrast-preview" data-operation="sign"><div class="mark-preview-page" aria-hidden="true"><canvas class="mark-preview-canvas" hidden></canvas><span class="mark-preview-mark"></span></div><p class="mark-preview-caption"></p></div></div>';
    fields += '<div class="option-field option-field-wide sign-draw-field"><label for="sign-draw-canvas">Draw your signature</label><p class="option-help" id="sign-draw-instructions">Use a mouse, stylus, or finger to draw. A transparent signature image is placed in the PDF with a contrasting edge. If drawing is unavailable, enter a printed name below.</p><canvas id="sign-draw-canvas" width="700" height="180" role="img" aria-label="Signature drawing area" aria-describedby="sign-draw-instructions"></canvas><div class="sign-draw-actions"><button type="button" class="btn-secondary" id="sign-clear-canvas">Clear drawing</button><span id="sign-draw-status" role="status" aria-live="polite">Draw a signature or enter a printed signer name.</span></div><input type="hidden" id="signature_data" value=""></div>';
    fields += field('signature', 'Printed signer name (optional)', 'text', 'For example, Alex Morgan');
    fields += '<p class="option-help option-field-wide">The drawn signature or printed name is a visual mark and does not verify the signer’s identity. Use Studio → Digital Signatures for cryptographic signing.</p>';
  } else if (state.operation === 'html_to_pdf') {
    fields += field('url', 'Public URL to convert', 'url', 'https://example.com');
    fields += '<small class="option-help option-field-wide">Enter a public webpage URL. This tool does not accept PDF or document uploads.</small>';
  } else if (state.operation === 'metadata') {
    fields += field('title', 'Document Title', 'text', '') + field('author', 'Author', 'text', '') + field('subject', 'Subject', 'text', '');
  } else if (state.operation === 'forms') {
    fields += `<div class="option-field option-field-wide">
      <div id="forms-detected-panel" class="forms-detected-panel" hidden>
        <div class="forms-detected-header">
          <span id="forms-detected-status" class="option-help">Inspecting PDF form fields…</span>
          <button type="button" class="btn-secondary-inline" id="forms-use-template-btn" hidden>Use field template</button>
        </div>
        <div id="forms-detected-fields" class="forms-detected-fields"></div>
      </div>
      <label for="fields">Form JSON Map</label>
      <textarea id="fields" rows="3" wrap="soft" placeholder='{"Name":"Alex", "Email":"alex@example.com", "City":"Pune"}'></textarea>
    </div>`;
  } else if (state.operation === 'ai_extract') {
    fields += selectField('doc_type', 'Document Type', ['auto', 'general', 'invoice', 'resume']);
  }

  o.innerHTML = fields;
  o.hidden = !fields;
  o.style.display = fields ? '' : 'none';
  if (state.operation === 'photo_resizer') $('#preset')?.classList.add('exam-preset-select');

  if (state.operation === 'metadata') {
    ['title', 'author', 'subject'].forEach(id => {
      $(`#${id}`)?.addEventListener('input', event => { event.currentTarget.dataset.userEdited = 'true'; });
    });
    if (state.files[0]?.name.toLowerCase().endsWith('.pdf')) {
      void prefillMetadataFields(state.files[0]);
    }
  }

  if (state.operation === 'forms') {
    $('#fields')?.addEventListener('input', event => { event.currentTarget.dataset.userEdited = 'true'; });
    if (state.files[0]?.name.toLowerCase().endsWith('.pdf')) {
      void prefillFormFieldsPanel(state.files[0]);
    }
  }

  if (state.operation === 'split' && $('#split_mode') && $('#pages')) {
    const mode = $('#split_mode');
    const rangeContainer = $('#split-range-container');
    const rangeInput = $('#pages');
    const help = $('#split-mode-help');
    const updateSplitMode = () => {
      const allPages = mode.value === 'all_pages';
      if (rangeContainer) rangeContainer.hidden = allPages;
      rangeInput.disabled = allPages;
      if (help) {
        help.hidden = false;
        help.textContent = allPages
          ? 'All pages will be split into separate PDFs. Custom page ranges are disabled for this mode.'
          : 'Only the pages or ranges entered above will be included in the output.';
      }
    };
    mode.addEventListener('change', () => {
      updateSplitMode();
      updateButton();
    });
    updateSplitMode();
  }

  if (state.operation === 'compress' && $('#preset')) {
    const preset = $('#preset');
    const qualityField = $('#quality')?.closest('.option-field');
    const dpiField = $('#dpi')?.closest('.option-field');
    const syncCompressCustomFields = () => {
      const isCustom = preset.value === 'custom';
      if (qualityField) qualityField.hidden = !isCustom;
      if (dpiField) dpiField.hidden = !isCustom;
      if ($('#quality')) $('#quality').disabled = !isCustom;
      if ($('#dpi')) $('#dpi').disabled = !isCustom;
    };
    preset.addEventListener('change', syncCompressCustomFields);
    syncCompressCustomFields();
  }

  if (state.operation === 'organize') {
    $('#pages')?.addEventListener('input', () => syncOrganizerOrderFromInput());
  }

  if (state.operation === 'sign') initSignToolCanvas();

  if (state.operation === 'photo_resize') {
    const preset = $('#preset');
    const width = $('#width');
    const height = $('#height');
    const scale = $('#scale_percent');
    const dimensions = {
      passport: [350, 450],
      signature: [400, 200],
      fhd: [1920, 1080],
      square: [1080, 1080]
    };
    preset?.addEventListener('change', () => {
      const [targetWidth, targetHeight] = dimensions[preset.value] || ['', ''];
      if (width) width.value = targetWidth;
      if (height) height.value = targetHeight;
      if (scale) scale.value = '';
      updateButton();
    });
  }

  $('#open-security-audit-tool-btn')?.addEventListener('click', () => {
    const file = state.files.find(item => item instanceof File && item.name.toLowerCase().endsWith('.pdf'));
    if (!file) {
      showToast('Upload a PDF first to open its security audit.', 'info');
      return;
    }
    const controller = window.PaperplaneSecurityForms;
    if (!controller) {
      showToast('The PDF security tools are still loading. Try again in a moment.', 'warning');
      return;
    }
    controller.openSecurityModal(file);
    controller._switchSecurityTab('audit');
  });

  if (state.operation === 'forms') {
    const formMap = $('#fields');
    if (formMap) {
      const resizeFormMap = () => {
        formMap.style.height = 'auto';
        const maxHeight = Math.max(240, Math.min(720, Math.round(window.innerHeight * 0.85)));
        formMap.style.height = `${Math.min(formMap.scrollHeight, maxHeight)}px`;
        formMap.style.overflowY = formMap.scrollHeight > maxHeight ? 'auto' : 'hidden';
      };
      formMap.addEventListener('input', resizeFormMap);
      resizeFormMap();
    }
  }

  if (state.operation === 'html_to_pdf') {
    const urlEl = $('#url');
    if (urlEl) {
      urlEl.addEventListener('input', () => updateButton());
    }
  }

  if (['protect', 'unlock'].includes(state.operation) || (state.operation || '').includes('protect') || (state.operation || '').includes('unlock')) {
    const pwdEl = $('#password');
    if (pwdEl) {
      pwdEl.addEventListener('input', () => updateButton());
    }
  }

  o.querySelectorAll('input, select, textarea').forEach(input => {
    input.addEventListener('input', updateButton);
    input.addEventListener('change', updateButton);
  });
  const updateMarkPreview = () => {
    const preview = $('#mark_preview');
    if (!preview) return;
    const page = preview.querySelector('.mark-preview-page');
    const mark = preview.querySelector('.mark-preview-mark');
    const caption = preview.querySelector('.mark-preview-caption');
    if (!page || !mark || !caption) return;
    const color = $('#mark_color')?.value || $('#signature_color')?.value || '#243b53';
    const background = $('#mark_background')?.value || 'unknown';
    preview.style.setProperty('--mark-color', color);
    preview.dataset.pageBackground = background;
    const operation = preview.dataset.operation;
    const pageCount = preview.dataset.pdfPageCount;
    const selectedPosition = $('#position')?.value || 'Footer center';
    const format = $('#format')?.value || 'Page {n} of {total}';
    const total = pageCount || 'selected PDF';
    const numberLabel = format.replace('{n}', String($('#start_number')?.value || '1')).replace('{total}', String(total));
    const label = operation === 'watermark'
      ? ($('#text')?.value.trim() || 'Watermark')
      : operation === 'sign' ? ($('#signature')?.value.trim() || 'Signature') : numberLabel;
    mark.textContent = label;
    mark.className = `mark-preview-mark ${operation === 'watermark' ? 'is-watermark' : operation === 'sign' ? 'is-signature' : 'is-page-number'} ${selectedPosition.toLowerCase().replaceAll(' ', '-')}`;
    caption.textContent = `${operation === 'watermark' ? 'Centered diagonal watermark' : operation === 'sign' ? 'Signature area at the lower right of page 1' : `${selectedPosition} · ${numberLabel}`} · ${background === 'unknown' ? 'Unknown or mixed backgrounds: choose the dominant background and inspect every page.' : `Preview on a mostly ${background} background; inspect each page before sharing.`}`;
  };
  if (['page_numbers', 'watermark', 'sign'].includes(state.operation)) {
    const activePreviewOp = state.operation;
    refreshActiveMarkPreviewPageCount = async () => {
      const previewFile = state.files.find(file => file instanceof File && file.name.toLowerCase().endsWith('.pdf'));
      const requestId = ++markPreviewPageCountRequest;
      const currentPreview = $('#mark_preview');
      const canvas = currentPreview?.querySelector('.mark-preview-canvas');
      const previewPage = currentPreview?.querySelector('.mark-preview-page');
      if (!previewFile) {
        if (currentPreview?.isConnected) {
          delete currentPreview.dataset.pdfPageCount;
          if (canvas) canvas.hidden = true;
          previewPage?.classList.remove('has-pdf-preview');
          if (previewPage) previewPage.style.aspectRatio = '';
          updateMarkPreview();
        }
        return;
      }
      let pdf;
      try {
        const data = await previewFile.arrayBuffer();
        const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
        pdf = await pdfjsLib.getDocument({ data, isEvalSupported: false }).promise;
        if (requestId !== markPreviewPageCountRequest || state.operation !== activePreviewOp || !state.files.includes(previewFile)) {
          return;
        }
        const livePreview = $('#mark_preview');
        const liveCanvas = livePreview?.querySelector('.mark-preview-canvas');
        const livePage = livePreview?.querySelector('.mark-preview-page');
        if (livePreview?.isConnected) {
          const currentPreview = livePreview;
          currentPreview.dataset.pdfPageCount = String(pdf.numPages);
          if (liveCanvas && livePage) {
            try {
              const firstPage = await pdf.getPage(1);
              const baseVp = firstPage.getViewport({ scale: 1 });
              const targetWidth = Math.max(180, Math.min(280, Math.round(livePage.clientWidth || 220)));
              const scale = targetWidth / Math.max(1, baseVp.width);
              const vp = firstPage.getViewport({ scale });
              liveCanvas.width = Math.max(1, Math.round(vp.width));
              liveCanvas.height = Math.max(1, Math.round(vp.height));
              const ctx = liveCanvas.getContext('2d');
              if (ctx) {
                ctx.fillStyle = '#ffffff';
                ctx.fillRect(0, 0, liveCanvas.width, liveCanvas.height);
                await firstPage.render({ canvasContext: ctx, viewport: vp }).promise;
                if (requestId === markPreviewPageCountRequest && liveCanvas.isConnected) {
                  liveCanvas.hidden = false;
                  livePage.classList.add('has-pdf-preview');
                  livePage.style.aspectRatio = `${vp.width} / ${vp.height}`;
                }
              }
            } catch {
              /* Fall back to styled placeholder page if PDF page render fails */
            }
          }
          updateMarkPreview();
        }
      } catch (error) {
        /* Keep the accurate generic preview when this PDF cannot be inspected. */
      } finally {
        await pdf?.destroy();
      }
    };
    void refreshActiveMarkPreviewPageCount();
  }
  $('#text')?.addEventListener('input', updateMarkPreview);
  $('#mark_color')?.addEventListener('input', updateMarkPreview);
  $('#signature_color')?.addEventListener('input', updateMarkPreview);
  $('#mark_background')?.addEventListener('change', updateMarkPreview);
  $('#position')?.addEventListener('change', updateMarkPreview);
  $('#format')?.addEventListener('change', updateMarkPreview);
  $('#start_number')?.addEventListener('input', updateMarkPreview);
  $('#signature')?.addEventListener('input', updateMarkPreview);
  updateMarkPreview();
  syncRequiredFieldFeedback();
}

function field(id, label, type, placeholder, min = '', max = '', step = '', initialValue = '') {
  return `<div class="option-field"><label for="${id}">${label}</label><input id="${id}" type="${type}" placeholder="${placeholder}" ${initialValue ? `value="${initialValue}"` : ''} ${min ? `min="${min}" max="${max}" step="${step}"` : ''}></div>`;
}

function selectField(id, label, values) {
  return `<div class="option-field"><label for="${id}">${label}</label><select id="${id}">${values.map(v => {
    if (typeof v === 'object' && v !== null) {
      return `<option value="${v.value}">${v.label}</option>`;
    }
    return `<option value="${v}">${v}</option>`;
  }).join('')}</select></div>`;
}

// ----------------------------------------------------------------------
// File Upload & Dropzone Management
// ----------------------------------------------------------------------

let organizerOrderEpoch = 0;
let organizerOrderDoc = null;
let organizerOrderObserver = null;

function parseOrganizerOrder(value, pageCount) {
  const entries = String(value || '').split(',').map(part => Number(part.trim()));
  if (entries.length !== pageCount || entries.some(page => !Number.isInteger(page) || page < 1 || page > pageCount)) return null;
  if (new Set(entries).size !== pageCount) return null;
  return entries;
}

function updateOrganizerOrderStatus(message, invalid = false) {
  const status = $('#organizer-order-status');
  if (status) status.textContent = message;
  const input = $('#pages');
  if (input) {
    if (invalid) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }
}

function reorderOrganizerOrder(order, { writeInput = true, message = 'Page order updated.' } = {}) {
  const grid = $('#organizer-order-grid');
  const input = $('#pages');
  if (!grid || !input) return;
  const cards = new Map([...grid.querySelectorAll('.organizer-order-card')].map(card => [Number(card.dataset.page), card]));
  order.forEach(page => {
    const card = cards.get(page);
    if (card) grid.appendChild(card);
  });
  grid.querySelectorAll('.organizer-order-card').forEach((card, index, all) => {
    const page = Number(card.dataset.page);
    card.querySelector('[data-order-move="up"]').disabled = index === 0;
    card.querySelector('[data-order-move="down"]').disabled = index === all.length - 1;
    card.setAttribute('aria-posinset', String(index + 1));
    card.setAttribute('aria-setsize', String(all.length));
    card.setAttribute('aria-label', `Page ${page}, position ${index + 1} of ${all.length}`);
  });
  if (writeInput) input.value = order.join(',');
  updateOrganizerOrderStatus(message, false);
  updateButton();
}

function syncOrganizerOrderFromInput() {
  const input = $('#pages');
  const grid = $('#organizer-order-grid');
  const pageCount = grid?.querySelectorAll('.organizer-order-card').length || 0;
  if (!input || !pageCount) return false;
  const order = parseOrganizerOrder(input.value, pageCount);
  if (!order) {
    updateOrganizerOrderStatus(`Enter each page number from 1 to ${pageCount} exactly once.`, true);
    updateButton();
    return false;
  }
  reorderOrganizerOrder(order, { writeInput: false, message: 'Visual order updated from the advanced list.' });
  return true;
}

function moveOrganizerOrderPage(page, delta) {
  const grid = $('#organizer-order-grid');
  if (!grid) return;
  const order = [...grid.querySelectorAll('.organizer-order-card')].map(card => Number(card.dataset.page));
  const current = order.indexOf(page);
  const target = current + delta;
  if (current < 0 || target < 0 || target >= order.length) return;
  [order[current], order[target]] = [order[target], order[current]];
  reorderOrganizerOrder(order, { message: `Page ${page} moved ${delta < 0 ? 'earlier' : 'later'}.` });
}

async function renderOrganizerOrderGrid() {
  if (state.operation !== 'organize') {
    organizerOrderEpoch += 1;
    organizerOrderObserver?.disconnect();
    organizerOrderObserver = null;
    try { await organizerOrderDoc?.destroy?.(); } catch { /* Prior preview is already closed. */ }
    organizerOrderDoc = null;
    return;
  }
  const grid = $('#organizer-order-grid');
  if (!grid) return;
  const epoch = ++organizerOrderEpoch;
  organizerOrderObserver?.disconnect();
  organizerOrderObserver = null;
  try { await organizerOrderDoc?.destroy?.(); } catch { /* Prior preview is already closed. */ }
  organizerOrderDoc = null;
  grid.replaceChildren();

  const file = state.files.find(item => item instanceof File && item.name.toLowerCase().endsWith('.pdf'));
  if (!file) {
    updateOrganizerOrderStatus('Add a PDF to preview its pages.');
    return;
  }
  try {
    const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
    if (epoch !== organizerOrderEpoch) return;
    const task = pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false });
    const doc = await task.promise;
    if (epoch !== organizerOrderEpoch) { await doc.destroy(); return; }
    organizerOrderDoc = doc;
    const count = doc.numPages;
    const input = $('#pages');
    let order = parseOrganizerOrder(input?.value, count);
    if (!order) {
      order = Array.from({ length: count }, (_, index) => index + 1);
      if (input) input.value = order.join(',');
    }

    const renderThumbnail = async canvas => {
      if (canvas.dataset.rendered === 'true' || canvas.dataset.rendering === 'true') return;
      canvas.dataset.rendering = 'true';
      try {
        const page = await doc.getPage(Number(canvas.dataset.page));
        if (epoch !== organizerOrderEpoch) return;
        const viewport = page.getViewport({ scale: 0.18 });
        canvas.width = Math.max(1, Math.round(viewport.width));
        canvas.height = Math.max(1, Math.round(viewport.height));
        const context = canvas.getContext('2d', { alpha: false });
        await page.render({ canvasContext: context, viewport }).promise;
        canvas.dataset.rendered = 'true';
      } catch {
        if (epoch === organizerOrderEpoch) updateOrganizerOrderStatus('A page preview could not render. Page numbers and arrow controls remain available.');
      } finally {
        delete canvas.dataset.rendering;
      }
    };

    for (let page = 1; page <= count; page += 1) {
      const card = document.createElement('article');
      card.className = 'organizer-order-card';
      card.dataset.page = String(page);
      card.draggable = true;
      card.tabIndex = 0;
      const canvas = document.createElement('canvas');
      canvas.className = 'organizer-order-thumbnail';
      canvas.dataset.page = String(page);
      canvas.setAttribute('aria-label', `Preview of page ${page}`);
      const caption = document.createElement('strong');
      caption.textContent = `Page ${page}`;
      const controls = document.createElement('div');
      controls.className = 'organizer-order-move-controls';
      const earlier = document.createElement('button');
      earlier.type = 'button';
      earlier.dataset.orderMove = 'up';
      earlier.setAttribute('aria-label', `Move page ${page} earlier`);
      earlier.textContent = '↑';
      earlier.addEventListener('click', () => moveOrganizerOrderPage(page, -1));
      const later = document.createElement('button');
      later.type = 'button';
      later.dataset.orderMove = 'down';
      later.setAttribute('aria-label', `Move page ${page} later`);
      later.textContent = '↓';
      later.addEventListener('click', () => moveOrganizerOrderPage(page, 1));
      controls.append(earlier, later);
      card.append(canvas, caption, controls);
      card.addEventListener('dragstart', event => {
        event.dataTransfer?.setData('text/plain', String(page));
        if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
        card.classList.add('dragging');
      });
      card.addEventListener('dragend', () => card.classList.remove('dragging'));
      card.addEventListener('dragover', event => { event.preventDefault(); card.classList.add('drop-target'); });
      card.addEventListener('dragleave', () => card.classList.remove('drop-target'));
      card.addEventListener('drop', event => {
        event.preventDefault();
        card.classList.remove('drop-target');
        const from = Number(event.dataTransfer?.getData('text/plain'));
        if (!from || from === page) return;
        const nextOrder = [...grid.querySelectorAll('.organizer-order-card')].map(node => Number(node.dataset.page));
        const fromIndex = nextOrder.indexOf(from);
        const targetIndex = nextOrder.indexOf(page);
        if (fromIndex < 0 || targetIndex < 0) return;
        const rect = card.getBoundingClientRect();
        const after = event.clientX > rect.left + rect.width / 2;
        nextOrder.splice(fromIndex, 1);
        let insertion = targetIndex + (after ? 1 : 0);
        if (fromIndex < targetIndex) insertion -= 1;
        nextOrder.splice(Math.max(0, Math.min(nextOrder.length, insertion)), 0, from);
        reorderOrganizerOrder(nextOrder, { message: `Page ${from} moved in the visual order.` });
      });
      grid.appendChild(card);
    }

    reorderOrganizerOrder(order, { message: `${count} page${count === 1 ? '' : 's'} ready to reorder.` });
    if ('IntersectionObserver' in window) {
      organizerOrderObserver = new IntersectionObserver(entries => {
        entries.filter(entry => entry.isIntersecting).forEach(entry => {
          organizerOrderObserver?.unobserve(entry.target);
          renderThumbnail(entry.target);
        });
      }, { root: grid, rootMargin: '120px' });
      grid.querySelectorAll('.organizer-order-thumbnail').forEach(canvas => organizerOrderObserver.observe(canvas));
    } else {
      grid.querySelectorAll('.organizer-order-thumbnail').forEach(canvas => renderThumbnail(canvas));
    }
  } catch (error) {
    if (epoch === organizerOrderEpoch) updateOrganizerOrderStatus(`Page previews could not be loaded: ${error.message || 'PDF could not be opened.'}`);
  }
}

function renderFiles() {
  if (typeof updateAiDocBar === 'function') updateAiDocBar();
  const list = $('#file-list');
  list.innerHTML = state.files.map((file, idx) => `
    <div class="file-row-card">
      <div class="file-row-left">
        <span class="file-row-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg></span>
        <div>
          <span class="file-row-name">${escapeHtml(file.name)}</span>
          <span class="file-row-size">· ${formatBytes(file.size)}</span>
        </div>
      </div>
      <div class="file-row-actions">
        <button class="delete-file-btn" data-remove-file="${idx}" title="Remove file"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
      </div>
    </div>
  `).join('');
  renderOrganizerOrderGrid();
}

function invalidateDeskFileWorkflow() {
  deskWorkflowEpoch += 1;
  activeLocalRequest = null;
  const previousController = activeDeskAiController;
  if (previousController) {
    previousController.abort();
    activeDeskAiController = null;
    showToast('Stopped waiting for the previous file. If it was uploaded, the server may still process it.', 'info', 6000);
  }
  state.serverFallbackForCurrentRun = false;
  if ($('#progress-card')) $('#progress-card').hidden = true;
  $('#progress-card')?.classList.remove('ai-workflow-progress');
  if ($('#job-cancel-btn')) $('#job-cancel-btn').hidden = true;
}

window.removeFile = idx => {
  invalidateDeskFileWorkflow();
  state.files.splice(idx, 1);
  void refreshActiveMarkPreviewPageCount?.();
  clearResultPanel();
  saveToolSession(state.operation);
  renderFiles();
  updateButton();
  clearLocalWorkMarkerIfEmpty();
};

function addFiles(newFiles) {
  if (state.operation === 'html_to_pdf' && newFiles.length) {
    showToast('HTML to PDF uses a public URL. This tool does not accept uploaded .html files; enter the page URL instead.', 'warning', 6000);
    const input = $('#file-input');
    if (input) input.value = '';
    return;
  }
  // Validate file types for specific tools
  if (state.operation === 'png_to_pdf') {
    const nonPng = newFiles.filter(f => !f.name.toLowerCase().endsWith('.png'));
    if (nonPng.length > 0) {
      showToast('Only PNG images (.png) are accepted for PNG to PDF. JPEG/JPG is not allowed.', 'warning', 4500);
      newFiles = newFiles.filter(f => f.name.toLowerCase().endsWith('.png'));
      if (!newFiles.length) return;
    }
  }

  const input = $('#file-input');
  const canBatch = Boolean(input?.multiple);
  const maxFiles = state.operation === 'photo_merge' ? Math.min(MAX_PHOTO_BATCH, Number(state.planLimits.max_batch_files) || 10) : state.operation === 'compare' ? 2 : state.planLimits.max_batch_files;
  if (canBatch && state.files.length + newFiles.length > maxFiles) {
    showToast('This tool accepts up to ' + maxFiles + ' files.', 'warning');
    return;
  }
  if (!newFiles.length) return;
  invalidateDeskFileWorkflow();
  clearResultPanel();
  state.files = canBatch ? [...state.files, ...newFiles] : newFiles.slice(0, 1);
  state.filesOrigin = 'desk';
  if (state.files.length) rememberLocalWork(state.files[0].name || 'PDF document');
  renderFiles();
  updateButton();
  void refreshActiveMarkPreviewPageCount?.();

async function prefillMetadataFields(targetFile) {
  if (!targetFile || !targetFile.name.toLowerCase().endsWith('.pdf')) return;
  ['title', 'author', 'subject'].forEach(id => {
    const input = $(`#${id}`);
    if (input) input.dataset.userEdited = '';
  });
  try {
    const buffer = await targetFile.arrayBuffer();
    let resolvedValues = null;
    try {
      const PDFLib = await window.PaperplanePdfRuntime.ensurePdfLib();
      const doc = await PDFLib.PDFDocument.load(buffer, { ignoreEncryption: true });
      if (!doc?.context?.trailerInfo?.Info) {
        try {
          const { PDFName, PDFDict } = PDFLib;
          const infoKeys = ['Producer', 'Creator', 'CreationDate', 'ModDate', 'Title', 'Author', 'Subject', 'Keywords'].map(k => PDFName.of(k));
          for (const [ref, obj] of doc.context.enumerateIndirectObjects()) {
            if (obj instanceof PDFDict && !obj.has(PDFName.of('Type')) && infoKeys.some(k => obj.has(k))) {
              doc.context.trailerInfo.Info = ref;
              break;
            }
          }
        } catch { /* ignore orphan lookup */ }
      }
      const values = { title: doc.getTitle(), author: doc.getAuthor(), subject: doc.getSubject() };
      resolvedValues = values;
    } catch {
      resolvedValues = null;
    }
    if (!resolvedValues || (!resolvedValues.title && !resolvedValues.author && !resolvedValues.subject)) {
      try {
        const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
        const task = pdfjsLib.getDocument({ data: buffer.slice(0), isEvalSupported: false });
        const pdfDoc = await task.promise;
        try {
          const meta = await pdfDoc.getMetadata();
          const info = meta?.info || {};
          resolvedValues = {
            title: resolvedValues?.title || info.Title || '',
            author: resolvedValues?.author || info.Author || '',
            subject: resolvedValues?.subject || info.Subject || '',
          };
        } finally {
          await task.destroy();
        }
      } catch { /* keep partial pdf-lib values */ }
    }
    if (state.operation !== 'metadata' || state.files[0] !== targetFile) return;
    if (!resolvedValues) return;
    Object.entries(resolvedValues).forEach(([id, value]) => {
      const input = $(`#${id}`);
      if (input && input.dataset.userEdited !== 'true') input.value = value || '';
    });
  } catch { /* Keep the editable fields available when metadata cannot be read. */ }
}

let formFieldDetectRequestSeq = 0;
async function prefillFormFieldsPanel(targetFile) {
  const panel = $('#forms-detected-panel');
  const statusEl = $('#forms-detected-status');
  const listEl = $('#forms-detected-fields');
  const templateBtn = $('#forms-use-template-btn');
  const textarea = $('#fields');
  if (!panel || !statusEl || !listEl || !targetFile?.name?.toLowerCase().endsWith('.pdf')) {
    if (panel) panel.hidden = true;
    return;
  }
  const reqSeq = ++formFieldDetectRequestSeq;
  panel.hidden = false;
  statusEl.textContent = 'Inspecting PDF form fields…';
  listEl.replaceChildren();
  if (templateBtn) templateBtn.hidden = true;
  if (textarea && !textarea.value.trim()) textarea.dataset.userEdited = '';
  try {
    const buffer = await targetFile.arrayBuffer();
    if (reqSeq !== formFieldDetectRequestSeq || state.operation !== 'forms' || state.files[0] !== targetFile) return;
    const fields = [];
    const seenNames = new Set();
    const recordField = (name, typeLabel, sampleVal) => {
      const cleanName = String(name || '').trim();
      if (!cleanName || seenNames.has(cleanName)) return;
      seenNames.add(cleanName);
      fields.push({ name: cleanName, type: typeLabel || 'Text', sample: sampleVal });
    };
    try {
      const PDFLib = await window.PaperplanePdfRuntime.ensurePdfLib();
      const doc = await PDFLib.PDFDocument.load(buffer, { ignoreEncryption: true });
      const form = doc.getForm();
      for (const field of form.getFields()) {
        const name = field.getName?.() || '';
        const ctor = field.constructor?.name || '';
        const lookupInheritable = (keyName) => {
          try {
            let dict = field.acroField?.dict;
            const visited = new Set();
            while (dict && !visited.has(dict)) {
              visited.add(dict);
              const val = dict.get?.(PDFLib.PDFName.of(keyName)) || dict.lookup?.(PDFLib.PDFName.of(keyName));
              if (val !== undefined && val !== null) return val;
              const parentRef = dict.get?.(PDFLib.PDFName.of('Parent'));
              dict = parentRef ? (doc.context?.lookup?.(parentRef) || dict.lookup?.(PDFLib.PDFName.of('Parent'))) : null;
            }
          } catch { /* ignore dictionary lookup error */ }
          return null;
        };
        const ftObj = lookupInheritable('FT');
        const ftName = String(ftObj?.asString?.() || ftObj?.toString?.() || '').toUpperCase();
        const ffObj = lookupInheritable('Ff');
        const ffVal = Number(ffObj?.asNumber?.() ?? ffObj?.numberValue ?? 0) || 0;
        const isPushButton = (ftName === '/BTN' || /Button/i.test(ctor)) && Boolean(ffVal & 65536);
        if (isPushButton) continue;
        const hasRadioFlag = ftName === '/BTN' && Boolean(ffVal & 32768);
        const hasComboFlag = ftName === '/CH' && Boolean(ffVal & 131072);
        const isCheck = Boolean(
          (PDFLib.PDFCheckBox && field instanceof PDFLib.PDFCheckBox)
          || typeof field.isChecked === 'function'
          || /CheckBox/i.test(ctor)
          || (ftName === '/BTN' && !hasRadioFlag && typeof field.getOptions !== 'function')
        );
        const isRadio = !isCheck && Boolean(
          (PDFLib.PDFRadioGroup && field instanceof PDFLib.PDFRadioGroup)
          || /RadioGroup/i.test(ctor)
          || hasRadioFlag
          || (ftName === '/BTN' && typeof field.getOptions === 'function' && typeof field.getSelected === 'function')
        );
        const isDropdown = !isCheck && !isRadio && Boolean(
          (PDFLib.PDFDropdown && field instanceof PDFLib.PDFDropdown)
          || /Dropdown/i.test(ctor)
          || (ftName === '/CH' && hasComboFlag)
          || (ftName === '/CH' && !/OptionList/i.test(ctor))
        );
        const isOptionList = !isCheck && !isRadio && !isDropdown && Boolean(
          (PDFLib.PDFOptionList && field instanceof PDFLib.PDFOptionList)
          || /OptionList/i.test(ctor)
          || (ftName === '/CH' && !hasComboFlag)
        );
        let typeLabel = 'TEXT';
        let sample = '';
        if (isCheck) {
          typeLabel = 'CHECKBOX';
          try { sample = typeof field.isChecked === 'function' ? Boolean(field.isChecked()) : false; } catch { sample = false; }
        } else if (isDropdown) {
          typeLabel = 'DROPDOWN';
          try {
            const sel = field.getSelected?.();
            const opts = field.getOptions?.();
            sample = (Array.isArray(sel) && sel[0]) || (Array.isArray(opts) && opts[0]) || '';
          } catch { sample = ''; }
        } else if (isRadio) {
          typeLabel = 'RADIO';
          try {
            const sel = field.getSelected?.();
            const opts = field.getOptions?.();
            sample = (Array.isArray(sel) ? sel[0] : sel) || (Array.isArray(opts) && opts[0]) || '';
          } catch { sample = ''; }
        } else if (isOptionList) {
          typeLabel = 'LIST';
          try {
            const sel = field.getSelected?.();
            const opts = field.getOptions?.();
            sample = (Array.isArray(sel) && sel[0]) || (Array.isArray(opts) && opts[0]) || '';
          } catch { sample = ''; }
        } else {
          try { sample = field.getText?.() || ''; } catch { sample = ''; }
        }
        recordField(name, typeLabel, sample);
      }
    } catch { /* Fall through to pdf.js widget inspection */ }

    if (!fields.length && window.PaperplanePdfRuntime?.ensurePdfJs) {
      try {
        const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
        const task = pdfjsLib.getDocument({ data: buffer.slice(0), isEvalSupported: false });
        const pdfDoc = await task.promise;
        try {
          const pagesToScan = Math.min(pdfDoc.numPages || 0, 20);
          for (let pageNo = 1; pageNo <= pagesToScan; pageNo += 1) {
            const page = await pdfDoc.getPage(pageNo);
            const annots = await page.getAnnotations();
            for (const annot of annots || []) {
              if (annot?.subtype !== 'Widget' || !annot.fieldName) continue;
              const ft = String(annot.fieldType || 'Tx');
              const typeLabel = ft === 'Btn' ? (annot.radioButton ? 'RADIO' : 'CHECKBOX') : ft === 'Ch' ? 'DROPDOWN' : 'TEXT';
              const sample = typeLabel === 'CHECKBOX' ? Boolean(annot.checkBox && annot.fieldValue && annot.fieldValue !== 'Off') : (annot.fieldValue || '');
              recordField(annot.fieldName, typeLabel, sample);
            }
          }
        } finally {
          await task.destroy();
        }
      } catch { /* ignore fallback errors */ }
    }

    if (reqSeq !== formFieldDetectRequestSeq || state.operation !== 'forms' || state.files[0] !== targetFile) return;
    if (!fields.length) {
      statusEl.textContent = 'No interactive AcroForm fields detected in this PDF.';
      return;
    }
    statusEl.textContent = `Detected ${fields.length} fillable field${fields.length === 1 ? '' : 's'} — click any field to insert or edit below:`;
    const templateObj = {};
    fields.forEach(item => {
      templateObj[item.name] = item.sample;
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'forms-field-chip';
      chip.dataset.fieldName = item.name;
      chip.dataset.fieldType = item.type;
      const nameSpan = document.createElement('span');
      nameSpan.className = 'forms-field-chip__name';
      nameSpan.textContent = item.name;
      const typeSpan = document.createElement('span');
      typeSpan.className = 'forms-field-chip__type';
      typeSpan.textContent = item.type;
      chip.append(nameSpan, typeSpan);
      chip.onclick = () => {
        if (!textarea) return;
        let current = {};
        try {
          const parsed = JSON.parse(textarea.value || '{}');
          if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) current = parsed;
        } catch { /* start clean object if malformed */ }
        if (!(item.name in current)) current[item.name] = item.sample;
        textarea.value = JSON.stringify(current, null, 2);
        textarea.dataset.userEdited = 'true';
        textarea.focus();
        updateButton?.();
      };
      listEl.appendChild(chip);
    });
    const templateJson = JSON.stringify(templateObj, null, 2);
    if (templateBtn) {
      templateBtn.hidden = false;
      templateBtn.onclick = () => {
        if (!textarea) return;
        textarea.value = templateJson;
        textarea.dataset.userEdited = 'true';
        textarea.focus();
        updateButton?.();
      };
    }
    if (textarea) {
      textarea.placeholder = templateJson;
      if (textarea.dataset.userEdited !== 'true' && (!textarea.value.trim() || textarea.dataset.prefillAuto === 'true')) {
        textarea.value = templateJson;
        textarea.dataset.prefillAuto = 'true';
        textarea.setAttribute('aria-invalid', 'false');
        textarea.style.height = 'auto';
        textarea.style.height = `${Math.min(320, Math.max(96, textarea.scrollHeight + 4))}px`;
        updateButton?.();
      }
    }
  } catch {
    if (reqSeq !== formFieldDetectRequestSeq) return;
    statusEl.textContent = 'Could not read PDF form schema locally; enter a Form JSON Map below.';
  }
}

  if (state.operation === 'metadata' && state.files[0]?.name.toLowerCase().endsWith('.pdf')) {
    void prefillMetadataFields(state.files[0]);
  }
  if (state.operation === 'forms' && state.files[0]?.name.toLowerCase().endsWith('.pdf')) {
    void prefillFormFieldsPanel(state.files[0]);
  }

  // If on Split tool, analyze page count dynamically
  if (state.operation === 'split' && state.files.length && state.files[0].name.toLowerCase().endsWith('.pdf')) {
    const targetFile = state.files[0];
    void (async () => {
      try {
        let count = null;
        try {
          const PDFLib = await window.PaperplanePdfRuntime.ensurePdfLib();
          const doc = await PDFLib.PDFDocument.load(await targetFile.arrayBuffer());
          count = doc.getPageCount();
        } catch {
          const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
          const task = pdfjsLib.getDocument({ data: await targetFile.arrayBuffer(), isEvalSupported: false });
          const pdfDoc = await task.promise;
          try { count = pdfDoc.numPages; } finally { await task.destroy(); }
        }
        if (state.operation !== 'split' || state.files[0] !== targetFile || !Number.isInteger(count)) return;
        state.splitPageCount = count;
        const values = captureToolFormValues();
        renderOptions();
        restoreToolFormValues(values);
        updateButton();
      } catch { /* The selected processing mode handles unreadable PDFs on run. */ }
    })();
  }
}

function updateButton() {
  const btn = $('#run-button');
  if (!btn) return;
  syncClientSideControls();
  const currentOperation = state.operations[state.operation];
  const toolLabel = currentOperation?.label || 'Run Tool';
  if (currentOperation && (currentOperation.available === false || currentOperation.status === 'DEPENDENCY_MISSING' || currentOperation.status === 'SERVICE_UNAVAILABLE')) {
    btn.disabled = true;
    btn.innerHTML = `${escapeHtml(toolLabel)} unavailable <span>✕</span>`;
    return;
  }
  const isHtml = state.operation === 'html_to_pdf';

  if (isHtml) {
    const urlInput = $('#url');
    const urlVal = urlInput ? urlInput.value.trim() : '';
    const isValidUrl = /^https?:\/\/.+/i.test(urlVal);
    btn.disabled = !isValidUrl;
    btn.innerHTML = isValidUrl
      ? 'Convert URL to PDF <span>→</span>'
      : 'Enter valid URL to continue <span>→</span>';
    return;
  }

  const hasFiles = state.files.length > 0;
  const activeToolLabel = currentOperation?.label || 'Run Tool';
  const requiredField = getToolRequiredFieldState();
  syncRequiredFieldFeedback(requiredField);

  const isSecurity = ['protect', 'unlock'].includes(state.operation) || (state.operation || '').includes('protect') || (state.operation || '').includes('unlock');
  if (isSecurity) {
    if (!hasFiles) {
      btn.disabled = true;
      btn.innerHTML = 'Select files to continue <span>→</span>';
      return;
    }
    const pwdInput = $('#password');
    const pwdVal = pwdInput ? pwdInput.value.trim() : '';
    if (!pwdVal) {
      btn.disabled = true;
      btn.innerHTML = ((state.operation || '').includes('protect')
        ? 'Enter encryption password to continue'
        : 'Enter unlock password to continue') + ' <span>→</span>';
      return;
    }
    btn.disabled = false;
    btn.innerHTML = `${escapeHtml(activeToolLabel)} Now <span>→</span>`;
    return;
  }

  if (state.operation === 'photo_merge' && state.files.length < 2) {
    btn.disabled = true;
    btn.textContent = 'Select at least two photos';
    return;
  }

  if (state.operation === 'merge' && state.files.length < 2) {
    btn.disabled = true;
    btn.textContent = 'Select at least two PDFs to merge';
    return;
  }

  if (state.operation === 'split' && state.splitPageCount === 1) {
    btn.disabled = true;
    btn.innerHTML = 'Only 1 page found (Cannot be split) <span>✕</span>';
    return;
  }

  if (requiredField && !requiredField.valid) {
    btn.disabled = true;
    btn.innerHTML = `${escapeHtml(requiredField.runLabel || 'Complete the required field')} <span>→</span>`;
    return;
  }

  btn.disabled = !hasFiles;
  btn.innerHTML = hasFiles
    ? `${escapeHtml(activeToolLabel)} Now <span>→</span>`
    : 'Select files to continue <span>→</span>';
}

function getToolRequiredFieldState() {
  if (state.operation === 'photo_resize' && ($('#preset')?.value || 'custom') === 'custom') {
    const fields = ['#width', '#height', '#scale_percent'].map(selector => $(selector)).filter(Boolean);
    return {
      input: fields[0],
      valid: fields.some(field => Number(field.value) > 0) && fields.every(field => field.validity.valid),
      message: 'Enter a width, height, or scale percentage.',
      runLabel: 'Enter a size or scale',
    };
  }
  const requirement = {
    remove: { selector: '#pages', message: 'Enter one or more pages to remove, for example 2, 4-6.', runLabel: 'Enter pages to remove' },
    organize: { selector: '#pages', message: 'Enter the complete page order, for example 3,1,2.', runLabel: 'Enter the page order' },
    edit: { selector: '#text', message: 'Enter text to add to the PDF.', runLabel: 'Enter text to add' },
    forms: { selector: '#fields', message: 'Provide form fields as a valid JSON object, for example {"Name":"Alex"}.', runLabel: 'Enter valid form JSON', validate: value => {
      try {
        const parsed = JSON.parse(value);
        return Boolean(parsed && typeof parsed === 'object' && !Array.isArray(parsed) && Object.keys(parsed).length);
      } catch {
        return false;
      }
    } },
    redact: { selector: '#terms', message: 'Enter a word or phrase to redact.', runLabel: 'Enter text to redact' },
    ai_chat: { selector: '#question', message: 'Enter a question about this PDF.', runLabel: 'Enter a question' },
    watermark: { selector: '#text', message: 'Enter watermark text or choose a watermark image.', runLabel: 'Enter watermark text or choose an image' },
    annotate: { selector: null, message: 'Enter the text to mark, or the sticky note comment.', runLabel: 'Enter annotation content' }
  }[state.operation];
  if (!requirement) return null;

  let input = requirement.selector ? $(requirement.selector) : null;
  let valid = false;
  if (state.operation === 'watermark') {
    valid = Boolean(input?.value.trim() || $('#watermark_image_file')?.files?.length);
  } else if (state.operation === 'annotate') {
    const type = ($('#annot_type')?.value || 'highlight').toLowerCase();
    input = type === 'note' ? $('#content') : $('#text');
    valid = Boolean(input?.value.trim());
    requirement.message = type === 'note' ? 'Enter the sticky note comment.' : 'Enter exact text from the page to mark.';
  } else {
    const value = input?.value.trim() || '';
    valid = requirement.validate ? requirement.validate(value) : Boolean(value);
  }
  return { ...requirement, input, valid };
}

function validateSplitPageRanges(value, pageCount) {
  const text = String(value || '').trim();
  if (!text) return { valid: false, message: 'Enter one or more pages or ranges to extract.' };
  if (!Number.isInteger(pageCount) || pageCount < 1) {
    return { valid: false, message: 'The PDF page count is still being checked. Try again in a moment.' };
  }
  const selected = new Set();
  for (const part of text.split(',')) {
    const match = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(part.trim());
    if (!match) return { valid: false, message: 'Enter valid page numbers or ranges, such as 2, 4-6.' };
    const first = Number(match[1]);
    const last = Number(match[2] || match[1]);
    if (first < 1 || last < first || last > pageCount) {
      return { valid: false, message: `Enter page numbers from 1 to ${pageCount}. This PDF has ${pageCount} pages.` };
    }
    for (let page = first; page <= last; page++) {
      if (selected.has(page)) return { valid: false, message: `Page ${page} is listed more than once. Remove duplicate pages or ranges.` };
      selected.add(page);
    }
  }
  return { valid: selected.size > 0, message: selected.size ? '' : 'Choose at least one page.' };
}

function syncRequiredFieldFeedback(requirement = getToolRequiredFieldState()) {
  document.querySelectorAll('#options .option-required-hint').forEach(node => node.remove());
  document.querySelectorAll('#options [aria-describedby="required-field-hint"]').forEach(node => {
    node.removeAttribute('aria-invalid');
    node.removeAttribute('aria-describedby');
  });
  if (!requirement || !requirement.input) return;
  if (requirement.valid) {
    requirement.input.removeAttribute('aria-invalid');
    if (requirement.input.getAttribute('aria-describedby') === 'required-field-hint') requirement.input.removeAttribute('aria-describedby');
    return;
  }
  const hint = document.createElement('small');
  hint.className = 'option-required-hint';
  hint.id = 'required-field-hint';
  hint.textContent = requirement.message;
  requirement.input.setAttribute('aria-invalid', 'true');
  requirement.input.setAttribute('aria-describedby', hint.id);
  requirement.input.closest('.option-field')?.appendChild(hint);
}

const HEAVY_TOOLS = new Set([
  'ai_chat'
]);

function checkAccessRequirement(operation, files = []) {
  const operationInfo = state.operations[operation];
  if (operationInfo && (operationInfo.available === false || operationInfo.status === 'DEPENDENCY_MISSING' || operationInfo.status === 'SERVICE_UNAVAILABLE')) {
    showToast(operationInfo.prerequisite || `${operationInfo.label || 'This tool'} is currently unavailable.`, 'warning', 5000);
    return false;
  }
  const accountTier = String(state.user?.tier || '').toLowerCase();
  const paidAccount = Boolean(state.user && (state.user.is_pro || state.user.is_dev || ['developer', 'student_pro', 'cyber_cafe', 'exam_pass'].includes(accountTier)));
  if (!state.user && HEAVY_TOOLS.has(operation)) {
    showToast('This advanced AI / conversion tool requires a free account. Please sign in or register.', 'info');
    openAuthModal('', 'login');
    return false;
  }
  const maxMb = !state.user ? state.planLimits.guest_max_file_size_mb
    : accountTier === 'exam_pass' ? state.planLimits.exam_pass_max_file_size_mb
      : paidAccount ? state.planLimits.pro_max_file_size_mb : state.planLimits.free_max_file_size_mb;
  const largeFile = files.find(f => f.size > maxMb * 1024 * 1024);
  if (largeFile) {
    showToast(`"${largeFile.name}" is over the ${maxMb} MB ${!state.user ? 'guest' : accountTier === 'exam_pass' ? 'Exam Pass' : 'service'} upload limit. Choose a smaller file.`, 'warning');
    if (!state.user) openAuthModal('', 'login');
    return false;
  }
  return true;
}

function willOperationRunLocally(operation = state.operation) {
  if (!operation || state.serverFallbackForCurrentRun) return false;
  if (CLIENT_SIDE_IMAGE_OPERATIONS.has(operation)) return true;
  if (!CLIENT_SIDE_SUPPORTED_OPERATIONS.has(operation)) return false;
  if (operation === 'pdf_to_word') {
    let localWordOptIn = false;
    try { localWordOptIn = sessionStorage.getItem(LOCAL_WORD_OPTIN_KEY) === '1'; } catch { /* ignore */ }
    return Boolean(localWordOptIn && state.clientSideMode);
  }
  return Boolean(preferLocalProcessing && state.clientSideMode);
}

function getExhaustedQuotaMessage() {
  const limit = Number(state.billing?.daily_limit ?? state.dailyLimit ?? state.planLimits.free_operations_per_day ?? 10);
  if (state.user?.authenticated) {
    return `Daily limit reached (${limit}/${limit} operations on Free Tier). Paid plans have no daily operation cap; upload and batch limits still apply.`;
  }
  return `Daily guest limit reached (${limit}/${limit} operations). Create a free account or choose a paid plan with no daily operation cap; upload and batch limits still apply.`;
}

function showQuotaExhaustedGate(message) {
  const msg = message || getExhaustedQuotaMessage();
  openUpgradeModal(msg);
  showResult(msg, true);
  showToast(msg, 'warning', 4500);
}

function isKnownQuotaExhaustedForServerTool(operation = state.operation) {
  if (!operation || willOperationRunLocally(operation)) return false;
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return false;
  const limit = Number(state.billing?.daily_limit ?? state.dailyLimit ?? state.planLimits.free_operations_per_day);
  const usage = Number(state.billing?.usage_today ?? state.dailyUsage);
  return Number.isFinite(usage) && Number.isFinite(limit) && limit >= 0 && usage >= limit;
}

async function checkServerQuotaForUpload(operation) {
  if (!operation || willOperationRunLocally(operation)) return true;
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return true;
  const quota = await checkDailyQuotaBeforeUpload();
  if (quota && quota.allowed === false) {
    showQuotaExhaustedGate(quota.message);
    return false;
  }
  if (isKnownQuotaExhaustedForServerTool(operation)) {
    showQuotaExhaustedGate();
    return false;
  }
  return true;
}

async function waitForInitialAuth() {
  if (!document.body.classList.contains('auth-pending')) return true;
  await new Promise(resolve => {
    const observer = new MutationObserver(() => {
      if (!document.body.classList.contains('auth-pending')) finish();
    });
    const finish = () => { observer.disconnect(); clearTimeout(timer); resolve(); };
    const timer = setTimeout(finish, 8500);
    observer.observe(document.body, { attributes: true, attributeFilter: ['class'] });
    if (!document.body.classList.contains('auth-pending')) finish();
  });
  if (document.body.classList.contains('auth-pending')) {
    showToast('Still checking your account. Please try again in a moment.', 'info');
    return false;
  }
  return true;
}

function guardPrePickerToolAccess() {
  if (HEAVY_TOOLS.has(state.operation) && !state.user) {
    if (!document.body.classList.contains('auth-pending')) {
      showToast('This advanced AI / conversion tool requires a free account. Please sign in or register.', 'info');
      openAuthModal('', 'login');
      return false;
    }
  }
  if (isKnownQuotaExhaustedForServerTool(state.operation)) {
    showQuotaExhaustedGate();
    return false;
  }
  return true;
}

$('#browse').onclick = async event => {
  event.stopPropagation();
  // Open the native picker immediately when permitted. Checking cached exhausted
  // quota synchronously preserves transient user activation for the file picker,
  // while authoritative quota & auth checks run again as soon as files arrive.
  if (!guardPrePickerToolAccess()) return;
  $('#file-input').click();
};

const dropzoneEl = $('#dropzone');
if (dropzoneEl) {
  dropzoneEl.onclick = async (e) => {
    if (e.target.closest('#browse') || e.target.closest('#cloud-drop-btn') || e.target.closest('#scan-camera-btn') || e.target.closest('.cloud-import-btn')) return;
    if (!guardPrePickerToolAccess()) return;
    $('#file-input').click();
  };
}

$('#scan-camera-btn')?.addEventListener('click', event => {
  event.stopPropagation();
  if (state.operation !== 'scan_pdf') return;
  $('#scan-camera-input')?.click();
});

$('#scan-camera-input')?.addEventListener('change', async event => {
  const selected = [...event.target.files];
  const operation = state.operation;
  try {
    if (!selected.length) return;
    if (!await waitForInitialAuth() || operation !== state.operation || !checkAccessRequirement(operation, selected)) return;
    if (!await checkServerQuotaForUpload(operation) || operation !== state.operation) return;
    addFiles(selected);
  } catch (error) {
    const message = error instanceof Error ? error.message : 'The camera photo could not be opened.';
    showResult(message, true);
    showToast(message, 'error', 6000);
  } finally {
    event.target.value = '';
  }
});

$('#file-input').onchange = async e => {
  const selected = [...e.target.files];
  const operation = state.operation;
  try {
    if (!selected.length) return;
    if (!await waitForInitialAuth() || operation !== state.operation || !checkAccessRequirement(operation, selected)) {
      return;
    }
    if (!await checkServerQuotaForUpload(operation) || operation !== state.operation) return;
    addFiles(selected);
  } catch (error) {
    const message = error instanceof Error ? error.message : 'The selected file could not be opened.';
    showResult(message, true);
    showToast(message, 'error', 6000);
  } finally {
    e.target.value = '';
  }
};

let deferredInstallPrompt = null;
const installAppButton = $('#install-app-btn');
const installAppStatus = $('#install-app-status');
window.addEventListener('beforeinstallprompt', event => {
  event.preventDefault();
  deferredInstallPrompt = event;
  if (installAppButton) installAppButton.hidden = false;
  window.syncPaperplaneTopbarHeight?.();
});
window.addEventListener('appinstalled', () => {
  deferredInstallPrompt = null;
  if (installAppButton) installAppButton.hidden = true;
  if (installAppStatus) installAppStatus.textContent = 'Paperplane was installed.';
  window.syncPaperplaneTopbarHeight?.();
});
installAppButton?.addEventListener('click', async () => {
  const promptEvent = deferredInstallPrompt;
  if (!promptEvent || installAppButton.getAttribute('aria-disabled') === 'true') return;
  deferredInstallPrompt = null;
  installAppButton.setAttribute('aria-disabled', 'true');
  try {
    await promptEvent.prompt();
    const choice = await promptEvent.userChoice;
    if (installAppStatus) installAppStatus.textContent = choice.outcome === 'accepted' ? 'Paperplane was installed.' : 'Installation was canceled.';
    if (installAppButton) installAppButton.hidden = !deferredInstallPrompt;
  } catch (error) {
    if (installAppStatus) installAppStatus.textContent = error?.name === 'AbortError' ? 'Installation was canceled or could not complete.' : 'Installation could not start.';
    if (installAppButton) installAppButton.hidden = !deferredInstallPrompt;
    if (error?.name !== 'AbortError') console.error('Paperplane install prompt failed:', error);
  } finally {
    installAppButton.removeAttribute('aria-disabled');
  }
});
if ('serviceWorker' in navigator && window.isSecureContext) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/service-worker.js', { scope: '/' })
      .catch(error => console.warn('Paperplane could not register its app shell worker:', error));
  }, { once: true });
}

['dragenter', 'dragover'].forEach(event => {
  $('#dropzone').addEventListener(event, e => {
    e.preventDefault();
    $('#dropzone').classList.add('over');
  });
});

['dragleave', 'drop'].forEach(event => {
  $('#dropzone').addEventListener(event, e => {
    e.preventDefault();
    $('#dropzone').classList.remove('over');
  });
});

$('#dropzone').ondrop = async e => {
  const dropped = [...e.dataTransfer.files];
  const operation = state.operation;
  if (!await waitForInitialAuth() || operation !== state.operation || !checkAccessRequirement(operation, dropped)) return;
  if (!await checkServerQuotaForUpload(operation) || operation !== state.operation) return;
  addFiles(dropped);
};

// ----------------------------------------------------------------------
// Cloud Import Modal & Handler
// ----------------------------------------------------------------------

function dataUrlToFile(dataUrl, filename) {
  const arr = dataUrl.split(',');
  const mime = arr[0].match(/:(.*?);/)[1];
  const bstr = atob(arr[1]);
  let n = bstr.length;
  const u8arr = new Uint8Array(n);
  while (n--) {
    u8arr[n] = bstr.charCodeAt(n);
  }
  return new File([u8arr], filename, { type: mime });
}

$('#cloud-form').onsubmit = async e => {
  e.preventDefault();
  const fileUrl = $('#cloud-url').value.trim();
  const btn = $('#cloud-submit-btn');
  const errorBox = $('#cloud-error');
  if (errorBox) { errorBox.hidden = true; errorBox.textContent = ''; }
  btn.disabled = true;
  btn.textContent = 'Importing Document…';

  try {
    const formData = new FormData();
    formData.append('file_url', fileUrl);
    const res = await safeFetch('/api/cloud/sync', { method: 'POST', body: formData });
    let file = null;
    if (res.download_url) {
      const artifactResp = await paperplaneNativeFetch(res.download_url, { credentials: 'include' });
      if (!artifactResp.ok) throw new Error('Imported PDF download expired. Retry fetching from the URL.');
      const artifactBlob = await artifactResp.blob();
      file = new File([artifactBlob], res.filename || 'cloud_imported.pdf', { type: 'application/pdf' });
    } else if (res.data_url) {
      file = dataUrlToFile(res.data_url, res.filename);
    }
    if (file) {
      const signature = await file.slice(0, 5).text();
      if (file.type !== 'application/pdf' || signature !== '%PDF-') {
        throw new Error('This tool currently imports PDF files only. Choose a direct PDF link; images and Office files must use their matching converter.');
      }
      let pageCount = 0;
      try {
        const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
        const parsed = await pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false }).promise;
        pageCount = parsed.numPages;
        await parsed.destroy();
      } catch {
        throw new Error('The link returned a PDF file, but this browser could not open it. Check that the PDF is not damaged or password-protected.');
      }
      if (state.activeView === 'ai') {
        state.files = [file];
        state.filesOrigin = 'ai';
        await writeLocalWork('ai-pdf', localPdfRecord(file));
        rememberLocalWork(file.name);
        updateAiDocBar();
      } else if (state.activeView === 'studio') {
        if (!await confirmReplacingStudioDocument()) return;
        const loaded = await loadDocumentIntoStudio(file);
        if (!loaded) throw new Error('The PDF could not be opened in Studio. Your current document is still available.');
      } else {
        if (!await checkServerQuotaForUpload(state.operation)) return;
        addFiles([file]);
      }
      closeCloudModal();
      showToast(`Imported ${file.name} · ${(file.size / (1024 * 1024)).toFixed(2)} MB · ${pageCount} ${pageCount === 1 ? 'page' : 'pages'}`, 'success', 6000);
    } else throw new Error('The link did not return a downloadable PDF. Check sharing access and try again.');
  } catch (err) {
    if (errorBox) { errorBox.textContent = err.message; errorBox.hidden = false; }
  } finally {
    btn.disabled = false;
    btn.innerHTML = 'Fetch & Import Document <span>→</span>';
  }
};

// ----------------------------------------------------------------------
// Progress Animation & Job Execution
// ----------------------------------------------------------------------

function revealDeskProgressCard() {
  const card = $('#progress-card');
  if (!card) return null;
  const wasHidden = card.hidden;
  $('#progress-card').hidden = false;
  if (wasHidden) {
    requestAnimationFrame(() => {
      card.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
    });
  }
  return card;
}

function updateProgress(step, percent, title) {
  revealDeskProgressCard();
  const stepLabels = state.clientSideMode
    ? ['Read files locally', 'Process in browser', 'Prepare output', 'Ready']
    : ['Upload files', 'Process on server', 'Prepare download', 'Ready'];
  const progress = $('#progress-bar-fill');
  if (percent === null || percent === undefined) {
    progress.removeAttribute('value');
    $('#progress-percent').textContent = 'Working';
  } else {
    const measuredPercent = Math.max(0, Math.min(100, Math.round(percent)));
    progress.value = measuredPercent;
    $('#progress-percent').textContent = `${measuredPercent}%`;
  }
  if (title) $('#progress-status-title').textContent = title;

  [1, 2, 3, 4].forEach(s => {
    const el = $(`#step-${s}`);
    if (el) {
      el.textContent = `${s}. ${stepLabels[s - 1]}`;
      el.className = s < step ? 'progress-step done' : s === step ? 'progress-step active' : 'progress-step';
    }
  });
}

let activeDeskAiController = null;
let deskAiRequestTimedOut = false;
let deskWorkflowEpoch = 0;

function updateAiWorkflowProgress(message, percent = null) {
  const card = revealDeskProgressCard();
  if (!card) return;
  card.classList.add('ai-workflow-progress');
  $('#progress-status-title').textContent = message;
  const numericPercent = Number(percent);
  const hasPercent = Number.isFinite(numericPercent) && numericPercent > 0;
  $('#progress-percent').textContent = hasPercent ? `${Math.round(Math.min(100, Math.max(0, numericPercent)))}%` : 'Waiting';
  const fill = $('#progress-bar-fill');
  if (fill) {
    if (hasPercent) fill.setAttribute('value', String(Math.round(Math.min(100, Math.max(0, numericPercent)))));
    else fill.removeAttribute('value');
  }
}

$('#job-cancel-btn')?.addEventListener('click', () => activeDeskAiController?.abort());

$('#job-form').onsubmit = async e => {
  e.preventDefault();
  const isHtml = state.operation === 'html_to_pdf';
  if (!state.files.length && !isHtml) {
    state.serverFallbackForCurrentRun = false;
    updateButton();
    return;
  }

  if ((state.operation === 'merge' || state.operation === 'photo_merge') && state.files.length < 2) {
    const msg = state.operation === 'photo_merge'
      ? 'Select at least 2 images to combine into a photo collage.'
      : 'Select at least two PDFs to merge.';
    state.serverFallbackForCurrentRun = false;
    showResult(msg, true);
    showToast(msg, 'warning', 4500);
    updateButton();
    return;
  }

  const requiredField = getToolRequiredFieldState();
  if (requiredField && !requiredField.valid) {
    syncRequiredFieldFeedback(requiredField);
    requiredField.input?.focus();
    showToast(requiredField.message, 'info', 4500);
    state.serverFallbackForCurrentRun = false;
    updateButton();
    return;
  }

  if (state.operation === 'split' && $('#split_mode')?.value === 'range') {
    const rangeInput = $('#pages');
    if ((!Number.isInteger(state.splitPageCount) || state.splitPageCount < 1) && state.files[0]) {
      try {
        const buffer = await state.files[0].arrayBuffer();
        const { PDFDocument } = await window.PaperplanePdfRuntime.ensurePdfLib();
        const parsed = await PDFDocument.load(buffer, { ignoreEncryption: true });
        state.splitPageCount = parsed.getPageCount();
      } catch { /* fallback to validateSplitPageRanges handling */ }
    }
    const validation = validateSplitPageRanges(rangeInput?.value, state.splitPageCount);
    const rangeHelp = $('#split-mode-help');
    if (!validation.valid) {
      rangeInput?.setAttribute('aria-invalid', 'true');
      if (rangeHelp) rangeHelp.textContent = validation.message;
      rangeInput?.focus();
      state.serverFallbackForCurrentRun = false;
      showResult(validation.message, true);
      showToast(validation.message, 'warning', 4500);
      return;
    }
    rangeInput?.removeAttribute('aria-invalid');
    if (rangeHelp) rangeHelp.textContent = 'Only the pages or ranges entered above will be included in the output.';
  }

  if (state.operation === 'photo_resize') {
    const hasResizeTarget = ['#width', '#height', '#scale_percent']
      .some(selector => Number($(selector)?.value) > 0);
    if (!hasResizeTarget) {
      const message = 'Enter a width, height, or scale percentage.';
      state.serverFallbackForCurrentRun = false;
      showResult(message, true);
      showToast(message, 'warning', 4500);
      $('#width')?.focus();
      updateButton();
      return;
    }
  }

  const btn = $('#run-button');

  if (isHtml) {
    const urlVal = ($('#url')?.value || '').trim();
    if (!urlVal || !/^https?:\/\/.+/i.test(urlVal)) {
      showResult('Please enter a valid public URL starting with http:// or https://', true);
      showToast('Please enter a valid public URL starting with http:// or https://', 'warning', 4000);
      $('#url')?.focus();
      return;
    }
  }

  const isSecurity = ['protect', 'unlock'].includes(state.operation) || (state.operation || '').includes('protect') || (state.operation || '').includes('unlock');
  if (isSecurity) {
    const pwd = ($('#password')?.value || '').trim();
    if (!pwd) {
      const msg = (state.operation || '').includes('protect')
        ? 'Please enter a password to encrypt this PDF.'
        : 'Please enter the password to unlock this PDF.';
      showResult(msg, true);
      showToast(msg, 'warning', 4000);
      $('#password')?.focus();
      return;
    }
  }

  btn.disabled = true;
  $('#result').hidden = true;

  const totalUploadBytes = state.files.reduce((sum, item) => sum + Number(item?.size || 0), 0);
  if (!state.clientSideMode) {
    const abortOnExhaustedQuota = () => {
      const msg = 'Daily operation limit reached on Free Tier.';
      $('#progress-card').hidden = true;
      openUpgradeModal(msg);
      showResult(msg, true);
      btn.disabled = false;
      state.serverFallbackForCurrentRun = false;
      updateButton();
    };
    if (!isPaidTierData(state.user) && !isPaidTierData(state.billing)) {
      if (state.billing?.tier === 'free') {
        const cachedUsage = Number(state.billing.usage_today);
        const cachedLimit = Number(state.billing.daily_limit ?? 10);
        if (Number.isFinite(cachedUsage) && cachedLimit >= 0 && cachedUsage >= cachedLimit) {
          abortOnExhaustedQuota();
          return;
        }
      }
      const checkScope = totalUploadBytes >= 256 * 1024 ? 'large-upload' : 'standard-upload';
      if (checkScope || !state.billing) {
        try {
          const quotaResp = await paperplaneNativeFetch('/api/quota/check', { credentials: 'same-origin', cache: 'no-store' });
          if (quotaResp.ok) {
            const liveQuota = await quotaResp.json();
            if (liveQuota && liveQuota.tier) {
              updateBillingUI({ ...(state.billing || {}), ...liveQuota });
            }
            if (liveQuota?.allowed === false) {
              if (liveQuota.message) showResult(liveQuota.message, true);
              abortOnExhaustedQuota();
              return;
            }
          }
        } catch { /* Proceed cleanly if quota check itself is temporarily unreachable. */ }
      }
    }
  }

  updateProgress(1, null, 'Preparing document streams…');

  if (state.clientSideMode) {
    let retryWithServer = false;
    const localEpoch = deskWorkflowEpoch;
    const localOperation = state.operation;
    const localFiles = [...state.files];
    const requestToken = {};
    activeLocalRequest = requestToken;
    localProgressDisplayToken = requestToken;
    const sameLocalRequest = () => activeLocalRequest === requestToken && localEpoch === deskWorkflowEpoch && state.operation === localOperation
      && localFiles.length === state.files.length && localFiles.every((file, index) => file === state.files[index]);
    try {
      updateProgress(2, null, 'Processing in your browser…');
      await processClientSide(sameLocalRequest);
      if (sameLocalRequest()) updateProgress(4, 100, 'Finished!');
    } catch (error) {
      if (sameLocalRequest()) {
        const message = error?.message || 'Browser processing could not complete.';
        const isValidationError = !/choose server processing/i.test(message)
          && /(?:enter valid page|outside this pdf|at most once|at least one page|enter text to add|form field|crop margins|opacity must be|must contain at least one page|between 1 and|not found as a|was not found|this pdf has \d+ pages|document has only \d+ pages|out of range|cannot contain duplicate)/i.test(message);
        if (isValidationError) {
          showResult(message, true);
          showToast(message, 'warning', 4500);
        } else {
          let ownerOnlyRestricted = false;
          if (/encrypted|password/i.test(message) && localFiles[0] && window.pdfjsLib?.getDocument) {
            try {
              const probeDoc = await window.pdfjsLib.getDocument({ data: await localFiles[0].arrayBuffer(), isEvalSupported: false }).promise;
              ownerOnlyRestricted = Boolean(probeDoc);
              await probeDoc?.destroy?.();
            } catch {
              ownerOnlyRestricted = false;
            }
          }
          const autoRouteCompare = localOperation === 'compare'
            && /choose server processing|too large for the browser|timed out after/i.test(message);
          if (autoRouteCompare && isKnownQuotaExhaustedForServerTool('compare') && sameLocalRequest()) {
            showQuotaExhaustedGate(
              `This large comparison exceeds browser-local limits and requires Server Processing. ${getExhaustedQuotaMessage()}`
            );
            return;
          }
          if ((ownerOnlyRestricted || autoRouteCompare) && sameLocalRequest()) {
            state.serverFallbackForCurrentRun = true;
            retryWithServer = true;
            syncClientSideControls();
            if (autoRouteCompare) {
              showToast('Large comparison detected — routing automatically to Server Processing…', 'info', 4500);
            }
          } else {
            const confirmed = await window.confirmAction(`${message} To retry, upload the selected files for temporary server processing? This uses your daily server allowance.`, { confirmLabel: 'Upload and retry' });
            if (confirmed && sameLocalRequest()) {
              state.serverFallbackForCurrentRun = true;
              retryWithServer = true;
              syncClientSideControls();
            } else if (sameLocalRequest()) {
              showResult(`Browser processing failed: ${message} No files were uploaded.`, true);
            }
          }
        }
      }
    } finally {
      if (sameLocalRequest()) {
        const completionVisible = localProgressDisplayToken === requestToken
          && $('#progress-status-title')?.textContent === 'Finished!'
          && !$('#result').hidden;
        if (completionVisible) {
          // Keep the 100% completion state visible beside the result briefly,
          // so browser-only Scan/JPG-to-PDF runs do not jump straight to a
          // result card with no finished/progress feedback.
          window.setTimeout(() => {
            if (localProgressDisplayToken !== requestToken) return;
            if (localEpoch === deskWorkflowEpoch && state.operation === localOperation && !$('#result').hidden) {
              $('#progress-card').hidden = true;
            }
            localProgressDisplayToken = null;
          }, 900);
        } else {
          $('#progress-card').hidden = true;
          if (localProgressDisplayToken === requestToken) localProgressDisplayToken = null;
        }
        btn.disabled = false;
        updateButton();
        if (!retryWithServer) activeLocalRequest = null;
      }
    }
    if (retryWithServer) window.setTimeout(() => {
      if (sameLocalRequest()) { activeLocalRequest = null; $('#job-form')?.requestSubmit(); }
      else {
        state.serverFallbackForCurrentRun = false;
        syncClientSideControls();
      }
    }, 0);
    return;
  }

  // Server Workflow Execution
  const options = {};
  $$('#options input, #options select, #options textarea').forEach(input => {
    if (input.disabled) return;
    if (input.value) {
      options[input.id] = input.type === 'number' ? Number(input.value) : input.value;
    } else if (state.operation === 'metadata' && input.dataset.userEdited === 'true') {
      options[input.id] = '';
    }
  });

  if (options.target_language && typeof options.target_language === 'string' && options.target_language.includes(' ')) {
    options.target_language = options.target_language.split(' ')[0];
  }
  if (options.language && typeof options.language === 'string' && options.language.includes(' ')) {
    options.language = options.language.split(' ')[0];
  }
  if (options.mode && typeof options.mode === 'string' && options.mode.includes(' ')) {
    options.mode = options.mode.split(' ')[0];
  }
  if (options.dpi && typeof options.dpi === 'string' && options.dpi.includes(' ')) {
    options.dpi = options.dpi.split(' ')[0];
  }

  const submittedOperation = state.operation;
  const workflowEpoch = deskWorkflowEpoch;
  const isCurrentWorkflow = () => workflowEpoch === deskWorkflowEpoch && state.operation === submittedOperation;

  if (['ai_chat', 'summarize', 'translate', 'ai_extract'].includes(state.operation)) {
    const controller = new AbortController();
    activeDeskAiController = controller;
    deskAiRequestTimedOut = false;
    const timeoutMs = state.operation === 'translate' || state.operation === 'summarize' ? 900000 : 120000;
    const timeout = window.setTimeout(() => {
      deskAiRequestTimedOut = true;
      controller.abort();
    }, timeoutMs);
    const cancelButton = $('#job-cancel-btn');
    if (cancelButton) cancelButton.hidden = false;
    try {
      updateAiWorkflowProgress(state.operation === 'translate'
        ? 'Translating PDF with AI · preparing job…'
        : state.operation === 'summarize'
          ? 'Preparing the executive brief · preparing job…'
          : 'AI request running · waiting for the provider response…');
      await runDeskAiWorkflow(options, controller.signal, isCurrentWorkflow);
      if (!isCurrentWorkflow()) return;
      updateProgress(4, 100, 'AI workflow complete');
      $('#progress-card').hidden = true;
      await checkAuthStatus();
    } catch (error) {
      if (!isCurrentWorkflow()) return;
      void syncCrossTabQuota({ force: true });
      const message = controller.signal.aborted
        ? deskAiRequestTimedOut
          ? 'The AI provider did not return a result before the time limit. No output was created; retry later.'
          : 'AI request cancelled. No output was created.'
        : error.message;
      showResult(message, true, {
        retryable: state.files.length > 0,
        onRetry: () => $('#job-form')?.requestSubmit?.(),
      });
    } finally {
      window.clearTimeout(timeout);
      if (activeDeskAiController === controller) activeDeskAiController = null;
      if (!isCurrentWorkflow()) return;
      if (cancelButton) cancelButton.hidden = true;
      $('#progress-card')?.classList.remove('ai-workflow-progress');
      $('#progress-card').hidden = true;
      btn.disabled = false;
      updateButton();
    }
    return;
  }

  const form = new FormData();
  form.append('operation', state.operation);
  form.append('options', JSON.stringify(options));
  state.files.forEach(f => form.append('files', f));

  const controller = new AbortController();
  activeDeskAiController = controller;
  let timedOut = false;
  // Keep this below the reverse proxy's 900s read limit. Large image-heavy
  // merges can spend minutes copying page resources before status advances.
  const timeout = window.setTimeout(() => { timedOut = true; controller.abort(); }, 840000);
  const cancelButton = $('#job-cancel-btn');
  if (cancelButton) cancelButton.hidden = false;
  try {
    updateProgress(2, null, 'Uploading files…');
    const data = await submitJobWithUploadProgress(
      form, state.operation, options, state.files, controller.signal,
      (loaded, total) => { if (isCurrentWorkflow()) updateProgress(2, loaded / total * 100, 'Uploading files…'); }
    );
    if (!isCurrentWorkflow()) return;

    updateProgress(3, null, 'Upload complete. Processing your document…');
    const job = await waitForJob(data.status_url, controller.signal);
    if (!isCurrentWorkflow()) return;
    
    updateProgress(4, 100, 'Finished!');
    setTimeout(() => { if (isCurrentWorkflow()) $('#progress-card').hidden = true; }, 800);
    showDownloadResult(job, data.download_url);
    await checkAuthStatus();
  } catch (error) {
    if (!isCurrentWorkflow()) return;
    $('#progress-card').hidden = true;
    if (controller.signal.aborted) {
      const message = timedOut
        ? 'The operation took too long. The server may still be processing it; check History before retrying.'
        : 'Stopped waiting. If the upload completed, the server may still process the job.';
      showResult(message, true);
      showToast(message, timedOut ? 'error' : 'info', 6000);
      return;
    }
    if (state.operation === 'mask_aadhaar' && /no 12-digit aadhaar number pattern was detected/i.test(error.message || '')) {
      showNeutralResult('No Aadhaar number was found, so nothing was changed.');
      showToast('No Aadhaar number was found, so nothing was changed.', 'info', 5000);
      btn.disabled = false;
      updateButton();
      return;
    }
    const isSecurityOp = ['protect', 'unlock'].includes(state.operation) || (state.operation || '').includes('protect') || (state.operation || '').includes('unlock');
    const isRequiredErr = /^(?:please\s+)?(?:enter|provide|select|choose|complete|supply)\b/i.test(error.message.trim()) || error.message.toLowerCase().includes('required');
    if (error.message.includes('TIER_LIMIT') || error.message.includes('limit reached')) {
      // Upgrade modal already opened by safeFetch
    } else if (!isSecurityOp && !isRequiredErr && error.message.toLowerCase().includes('password')) {
      showUserErrorModal(
        'Protected PDF Detected',
        'This document is password protected or the provided password is invalid. Please unlock it using Paperplane Unlock.',
        {
          icon: '',
          actionText: 'Open Unlock Tool',
          onAction: () => selectOperation('unlock')
        }
      );
    } else {
      showResult(error.message, true, {
        retryable: state.files.length > 0,
        onRetry: () => $('#job-form')?.requestSubmit?.(),
      });
      showToast(error.message, 'error', 4500);
    }
  } finally {
    window.clearTimeout(timeout);
    if (activeDeskAiController === controller) activeDeskAiController = null;
    if (!isCurrentWorkflow()) return;
    if (cancelButton) cancelButton.hidden = true;
    btn.disabled = false;
    state.serverFallbackForCurrentRun = false;
    updateButton();
  }
};

async function waitForJob(url, signal, onProgress = null, { notFoundMessage = null } = {}) {
  let transientFailures = 0;
  while (!signal?.aborted) {
    let job;
    try {
      job = await safeFetch(url, { signal });
      transientFailures = 0;
    } catch (error) {
      if (Number(error?.status) === 404) {
        const expiredErr = new Error(
          notFoundMessage
          || 'This job expired or was cleared during a server restart. Your file is still loaded — click Retry to run it again.'
        );
        expiredErr.status = 404;
        expiredErr.retryable = true;
        throw expiredErr;
      }
      const retryable = error?.networkFailure || [502, 503, 504].includes(Number(error?.status));
      if (!retryable || transientFailures >= 8) throw error;
      transientFailures += 1;
      const delayMs = error.retryAfterMs || Math.min(5000, 500 * (2 ** (transientFailures - 1)));
      const title = $('#progress-status-title');
      if (title) title.textContent = `Connection interrupted. Retrying status check (${transientFailures}/8)…`;
      await new Promise((resolve, reject) => {
        const finish = callback => value => {
          window.clearTimeout(timer);
          signal?.removeEventListener('abort', abort);
          callback(value);
        };
        const done = finish(resolve);
        const fail = finish(reject);
        const timer = window.setTimeout(done, delayMs);
        const abort = () => {
          fail(new DOMException('Stopped waiting.', 'AbortError'));
        };
        if (signal?.aborted) abort();
        else signal?.addEventListener('abort', abort, { once: true });
      });
      continue;
    }
    if (typeof onProgress === 'function') onProgress(job);
    if (job.status === 'completed') return job;
    if (job.status === 'failed') throw new Error(job.error || 'The job failed during processing.');
    await new Promise(resolve => setTimeout(resolve, 600));
  }
  throw new DOMException('Stopped waiting.', 'AbortError');
}

async function submitAsyncAiJob(operation, rawFile, options, signal, onProgress = null) {
  let highestPct = 0;
  const emitProgress = update => {
    if (!update || typeof update !== 'object') return;
    const next = { ...update };
    if (Number.isFinite(Number(next.progress))) {
      highestPct = Math.max(highestPct, Math.min(100, Number(next.progress)));
      next.progress = highestPct;
    }
    onProgress?.(next);
  };
  const quota = await checkDailyQuotaBeforeUpload(signal);
  if (signal?.aborted) throw new DOMException('The operation was aborted.', 'AbortError');
  if (quota && quota.allowed === false) {
    throw new Error(quota.message || 'Daily operation limit reached.');
  }
  const form = new FormData();
  form.append('operation', operation);
  form.append('options', JSON.stringify(options || {}));
  form.append('files', rawFile);
  const submitted = await submitJobWithUploadProgress(
    form,
    operation,
    options || {},
    [rawFile],
    signal,
    (loaded, total) => emitProgress({
      status: 'uploading',
      progress: Math.round((loaded / Math.max(1, total)) * 15),
      progress_message: 'Uploading PDF for AI processing…',
    }),
  );
  emitProgress({ status: 'queued', progress: 15, progress_message: 'Queued for AI processing…' });
  const job = await waitForJob(submitted.status_url, signal, emitProgress, {
    notFoundMessage: operation === 'translate' ? 'Translation failed — please retry' : null,
  });
  if (!job.download_url && submitted.download_url) job.download_url = submitted.download_url;
  return job;
}

function renderUpdatedPdfMetadataJson({ metadata, fileName }) {
  const content = $('#result-content');
  if (!content) return;

  const panel = document.createElement('section');
  panel.className = 'metadata-json-result';
  panel.id = 'metadata-json-result';
  const header = document.createElement('div');
  header.className = 'metadata-json-result__header';
  const title = document.createElement('h3');
  title.textContent = 'Updated PDF metadata';
  const exportButton = document.createElement('button');
  exportButton.type = 'button';
  exportButton.className = 'btn-demo-upgrade';
  exportButton.id = 'metadata-json-export-btn';
  exportButton.textContent = 'Download JSON';
  exportButton.disabled = true;
  header.append(title, exportButton);

  const status = document.createElement('p');
  status.className = 'metadata-json-result__status';
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  status.textContent = 'Reading metadata from the updated PDF…';
  const output = document.createElement('pre');
  output.className = 'metadata-json-result__output';
  output.id = 'metadata-json-output';
  output.setAttribute('aria-label', 'Updated PDF metadata in JSON format');
  panel.append(header, status, output);
  content.replaceChildren(panel);
  content.hidden = false;

  if (!metadata || typeof metadata !== 'object') {
    status.textContent = 'The PDF is ready, but its metadata was not available for JSON export. You can still download the PDF above.';
    return;
  }
  const json = JSON.stringify({ file_name: fileName, ...metadata }, null, 2);
  output.textContent = json;
  status.textContent = 'These values were read from the updated PDF.';
  exportButton.disabled = false;
  exportButton.addEventListener('click', () => {
    const jsonBlob = new Blob([json], { type: 'application/json;charset=utf-8' });
    const objectUrl = URL.createObjectURL(jsonBlob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = `${fileName.replace(/\.pdf$/i, '') || 'document'}.metadata.json`;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    showToast('Downloaded updated PDF metadata as JSON.', 'success');
  }, { once: true });
}

async function getToolResultBlob(downloadUrl, fallbackBlob = null) {
  const activeResult = state.activeToolResult?.downloadUrl === downloadUrl ? state.activeToolResult : null;
  if (fallbackBlob instanceof Blob) {
    if (activeResult) activeResult.blob = fallbackBlob;
    return fallbackBlob;
  }
  if (activeResult?.blob instanceof Blob) return activeResult.blob;
  if (activeResult?.blobPromise) return activeResult.blobPromise;

  const request = (async () => {
    const response = await fetch(downloadUrl, { credentials: 'same-origin' });
    if (!response.ok) throw new Error(`Could not fetch the processed file (HTTP ${response.status}).`);
    const resultBlob = await response.blob();
    if (activeResult && state.activeToolResult === activeResult) activeResult.blob = resultBlob;
    return resultBlob;
  })();
  if (activeResult) activeResult.blobPromise = request;
  try {
    return await request;
  } finally {
    if (activeResult?.blobPromise === request) activeResult.blobPromise = null;
  }
}

async function countPdfPagesInBlob(blob) {
  const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
  const document = await pdfjsLib.getDocument({ data: await blob.arrayBuffer(), isEvalSupported: false }).promise;
  try { return document.numPages; }
  finally { await document.destroy(); }
}

const sessionOutputFilenameCounts = new Map();
function dedupeSessionOutputName(rawName) {
  const clean = String(rawName || 'document.pdf').replace(/^.*[\\/]/, '') || 'document.pdf';
  const seen = sessionOutputFilenameCounts.get(clean) || 0;
  sessionOutputFilenameCounts.set(clean, seen + 1);
  if (seen === 0) return clean;
  const dotIdx = clean.lastIndexOf('.');
  if (dotIdx > 0) return `${clean.slice(0, dotIdx)} (${seen})${clean.slice(dotIdx)}`;
  return `${clean} (${seen})`;
}

function showDownloadResult(job, downloadUrl, { silent = false, blob = null } = {}) {
  const previous = toolSessionCache.get(state.operation)?.result?.downloadUrl;
  if (previous?.startsWith('blob:') && previous !== downloadUrl) URL.revokeObjectURL(previous);
  const rawOutName = job?.output_name || 'document.pdf';
  const outName = silent ? rawOutName : dedupeSessionOutputName(rawOutName);
  const storedJob = { ...job, output_name: outName };
  state.activeToolResult = { job: storedJob, downloadUrl, blob };
  toolSessionCache.set(state.operation, {
    files: [...state.files],
    splitPageCount: state.splitPageCount ?? null,
    formValues: captureToolFormValues(),
    result: state.activeToolResult
  });
  rememberLocalWork(outName || 'processed PDF');
  const result = $('#result');
  result.className = 'result-card';
  const content = $('#result-content');
  if (content) {
    content.hidden = true;
    content.replaceChildren();
  }
  $('#result-title').textContent = 'Your document is ready!';
  const isPdf = outName.toLowerCase().endsWith('.pdf');
  const baseResultMeta = `${outName} · ${job.output_size_label || formatBytes(job.output_size)}`;
  const serverPageCount = Number.isInteger(Number(job.page_count)) && Number(job.page_count) > 0
    ? Number(job.page_count) : null;
  const pageCountLabel = count => `${count} ${count === 1 ? 'page' : 'pages'}`;
  const dimensions = job.dimensions ? ' · ' + job.dimensions.join(' × ') + ' px' : '';
  const fieldsFilledRaw = job?.fields_filled ?? job?.output_metadata?.fields_filled;
  const fieldsFilled = Number(fieldsFilledRaw);
  const formsSummary = state.operation === 'forms' && Number.isFinite(fieldsFilled) && fieldsFilled >= 0
    ? ` · ${fieldsFilled} ${fieldsFilled === 1 ? 'field' : 'fields'} filled`
    : '';
  const compressionReduction = state.operation === 'compress' && state.files[0]?.size > 0
    ? 1 - (Number(job.output_size || 0) / state.files[0].size)
    : 0;
  const extremeCompression = compressionReduction > 0.95;
  const qualityWarning = extremeCompression
    ? 'Quality warning: this file is over 95% smaller. Review every page before use; choose Balanced for image-heavy PDFs.'
    : '';
  let targetMissWarning = '';
  if (state.operation === 'compress' && !job.warning && Number(job.output_size) > 0) {
    const customKb = Number($('#target_size_kb')?.value || 0);
    const presetVal = $('#preset')?.value || '';
    const presetKb = presetVal === '100kb' ? 100 : presetVal === '200kb' ? 200 : presetVal === '500kb' ? 500 : 0;
    const requestedKb = customKb > 0 ? customKb : presetKb;
    if (requestedKb > 0 && Number(job.output_size) > requestedKb * 1024) {
      targetMissWarning = `Compressed output is ${(Number(job.output_size) / 1024).toFixed(0)} KB, which exceeds the ${requestedKb} KB target while preserving legibility.`;
    }
  }
  const wordExportDisclosure = state.operation === 'pdf_to_word' && !job.local_processing
    ? 'PDF-to-Word server reconstruction: editable text, detected tables, and embedded images are included where extractable; columns, spacing, and pagination may differ from the PDF. Review the DOCX before relying on its layout.'
    : '';
  const warning = [job.warning, targetMissWarning, qualityWarning, wordExportDisclosure].filter(Boolean).map(message => ` · ${message}`).join('');
  const resultMeta = $('#result-meta');
  delete resultMeta.dataset.pageCountState;
  resultMeta.textContent = `${baseResultMeta}${isPdf && serverPageCount ? ` · ${pageCountLabel(serverPageCount)}` : ''}${formsSummary}${dimensions}${warning}`;
  if (isPdf && !serverPageCount && blob) {
    const displayedResult = state.activeToolResult;
    resultMeta.dataset.pageCountState = 'loading';
    resultMeta.textContent = `${baseResultMeta} · Reading page count…${formsSummary}${dimensions}${warning}`;
    countPdfPagesInBlob(blob).then(count => {
      if (!count || state.activeToolResult !== displayedResult || !resultMeta.isConnected) return;
      resultMeta.dataset.pageCountState = 'ready';
      resultMeta.textContent = `${baseResultMeta} · ${pageCountLabel(count)}${formsSummary}${dimensions}${warning}`;
    }).catch(error => {
      if (state.activeToolResult !== displayedResult || !resultMeta.isConnected) return;
      resultMeta.dataset.pageCountState = 'unavailable';
      console.warn('Could not read the output PDF page count:', error);
      resultMeta.textContent = `${baseResultMeta} · Page count unavailable${formsSummary}${dimensions}${warning}`;
    });
  }
  const dlLink = $('#result-download-link');
  dlLink.href = downloadUrl;
  dlLink.setAttribute('download', outName);
  dlLink.hidden = false;

  // Direct fetch fallback onclick with reassuring immediate UI feedback
  dlLink.onclick = async (e) => {
    if (extremeCompression && !window.confirm(qualityWarning + '\n\nDownload this compressed PDF anyway?')) {
      e.preventDefault();
      return;
    }
    if (downloadUrl.startsWith('blob:')) return;
    e.preventDefault();
    const originalContent = dlLink.innerHTML;
    try {
      dlLink.style.pointerEvents = 'none';
      dlLink.innerHTML = `<span class="studio-spinner" style="width: 14px; height: 14px; border-width: 2px; display: inline-block; vertical-align: middle; margin-right: 6px;"></span> Preparing download…`;
      showToast('Preparing your file download…', 'info', 2000);
      const resultBlob = await getToolResultBlob(downloadUrl, blob);
      const blobUrl = URL.createObjectURL(resultBlob);
      const tempA = document.createElement('a');
      tempA.href = blobUrl;
      tempA.download = outName;
      document.body.appendChild(tempA);
      tempA.click();
      setTimeout(() => {
        tempA.remove();
        URL.revokeObjectURL(blobUrl);
      }, 1000);
      showToast('Download complete!', 'success', 2500);
    } catch (err) {
      console.warn('Blob download fallback:', err);
      // Let the browser handle the attachment directly if a blob fetch failed
      // (for example a transient fetch/streaming failure). The endpoint already
      // returns Content-Disposition and remains scoped to this user's job.
      try {
        const direct = document.createElement('a');
        direct.href = downloadUrl;
        direct.download = outName;
        direct.hidden = true;
        document.body.appendChild(direct);
        direct.click();
        direct.remove();
        showToast('The direct download was started after the preview download failed.', 'warning', 4000);
      } catch (fallbackError) {
        showToast(`Download failed: ${err.message || fallbackError.message}`, 'error', 5000);
      }
    } finally {
      dlLink.innerHTML = originalContent;
      dlLink.style.pointerEvents = '';
    }
  };

  if (state.operation === 'metadata') {
    const sourceFile = state.files.find(file => file instanceof Blob) || null;
    const originalName = sourceFile?.name || outName;
    renderUpdatedPdfMetadataJson({ metadata: job.output_metadata, fileName: originalName });
  }

  const studioBtn = $('#result-view-studio-btn');
  if (studioBtn) {
    studioBtn.hidden = !isPdf;
    if (isPdf) {
      studioBtn.onclick = async (e) => {
        if (e) { e.preventDefault(); e.stopPropagation(); }
        const originalText = studioBtn.textContent;
        studioBtn.disabled = true;
        studioBtn.textContent = 'Opening Studio…';
        try {
          const pdfBlob = await getToolResultBlob(downloadUrl, blob);
          if (!pdfBlob || pdfBlob.size === 0) {
            throw new Error('The processed PDF could not be retrieved.');
          }
          const studioFile = new File([pdfBlob], outName, { type: pdfBlob.type || 'application/pdf' });
          state.studio.isLoading = true;
          switchWorkspaceView('studio', 'privacy', true, false, true);
          showStudioLoading('Loading document…');
          showToast('Opening processed document in Studio…', 'info');
          const loaded = await loadDocumentIntoStudio(studioFile);
          if (!loaded) throw new Error('The processed file could not be rendered as a PDF.');
        } catch (err) {
          console.warn('Could not load output into Studio directly:', err);
          showToast(`Could not open the processed PDF in Studio: ${err instanceof Error ? err.message : String(err)}`, 'error', 6500);
          if (!state.studio.pdfDoc && state.activeView === 'studio') {
            switchWorkspaceView('desk');
          }
        } finally {
          state.studio.isLoading = false;
          hideStudioLoading();
          if (studioBtn.isConnected) {
            studioBtn.disabled = false;
            studioBtn.textContent = originalText;
          }
        }
      };
    }
  }

  result.hidden = false;
  // Keep the primary download action in view after processing on both mobile
  // and desktop; scroll-margin-bottom clears fixed mobile bars cleanly.
  const mobileResultViewport = window.matchMedia('(max-width: 900px)').matches;
  requestAnimationFrame(() => result.scrollIntoView({ block: mobileResultViewport ? 'end' : 'center', behavior: 'smooth' }));
  if (!silent) {
    if (!job?.local_processing) checkAuthStatus();
    showToast('Processing complete! Document ready for download.');
  }
}

function showResult(message, isError = false, options = {}) {
  const needsInput = isError && /^(?:please\s+)?(?:enter|provide|select|choose|complete|supply)\b/i.test(String(message || '').trim());
  if (isError) {
    state.activeToolResult = null;
    const session = toolSessionCache.get(state.operation);
    if (session) { session.result = null; toolSessionCache.set(state.operation, session); }
  }
  const result = $('#result');
  result.className = needsInput ? 'result-card result-neutral' : isError ? 'result-card error' : 'result-card';
  $('#result-title').textContent = needsInput ? 'Need a little more information' : isError ? 'Processing failed' : 'Notice';
  $('#result-meta').textContent = message;
  const resultContent = $('#result-content');
  if (resultContent) {
    resultContent.replaceChildren();
    if (isError && !needsInput && options?.retryable && typeof options?.onRetry === 'function') {
      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.id = 'result-retry-btn';
      retryBtn.className = 'btn-secondary-action';
      retryBtn.textContent = 'Retry';
      retryBtn.addEventListener('click', () => options.onRetry(), { once: true });
      resultContent.appendChild(retryBtn);
      resultContent.hidden = false;
    } else {
      resultContent.hidden = true;
    }
  }
  if ($('#result-download-link')) $('#result-download-link').hidden = true;
  if ($('#result-view-studio-btn')) $('#result-view-studio-btn').hidden = true;
  result.hidden = false;
}

function showNeutralResult(message) {
  state.activeToolResult = null;
  const result = $('#result');
  if (!result) return;
  result.className = 'result-card result-neutral';
  $('#result-title').textContent = 'No change made';
  $('#result-meta').textContent = message;
  if ($('#result-content')) {
    $('#result-content').hidden = true;
    $('#result-content').replaceChildren();
  }
  if ($('#result-download-link')) $('#result-download-link').hidden = true;
  if ($('#result-view-studio-btn')) $('#result-view-studio-btn').hidden = true;
  result.hidden = false;
}

function renderMarkdown(markdown) {
  const lines = String(markdown || '').replace(/\r/g, '').split('\n');
  const renderedCitationPages = new Set();
  const citationBody = String.raw`\d+(?:\s*[-–]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–]\s*\d+)?)*`;
  const citationToken = String.raw`\[\[?(?:Pages?)\s+${citationBody}\]\]?`;
  const citationPatternWithPages = new RegExp(String.raw`\[\[?(?:Pages?)\s+(${citationBody})\]\]?`, 'gi');
  const renderCitationPages = pages => {
    const unseen = [...new Set(pages.filter(page => Number.isInteger(page) && page > 0))]
      .sort((a, b) => a - b)
      .filter(page => !renderedCitationPages.has(page));
    unseen.forEach(page => renderedCitationPages.add(page));
    const ranges = [];
    unseen.forEach(page => {
      const last = ranges[ranges.length - 1];
      if (last && page === last[1] + 1) last[1] = page;
      else ranges.push([page, page]);
    });
    return ranges.map(([start, end]) => aiPageCitationRangeTag(start, end)).join(' ');
  };
  const expandCitation = raw => raw.split(/\s*,\s*/).flatMap(part => {
    const range = part.match(/^(\d+)\s*[-–]\s*(\d+)$/);
    if (!range) return /^\d+$/.test(part) ? [Number(part)] : [];
    const start = Number(range[1]);
    const end = Number(range[2]);
    return end >= start && end - start <= 100
      ? Array.from({ length: end - start + 1 }, (_value, index) => start + index)
      : [];
  });
  const formatInline = text => {
    let formatted = escapeHtml(text);
    const citationRun = new RegExp(`${citationToken}(?:\\s+${citationToken})+`, 'gi');
    formatted = formatted.replace(citationRun, run => {
      const pages = [...run.matchAll(new RegExp(citationPatternWithPages.source, 'gi'))]
        .flatMap(match => expandCitation(match[1]));
      return renderCitationPages(pages);
    });
    formatted = formatted.replace(citationPatternWithPages, (_match, pages) =>
      renderCitationPages(expandCitation(pages)));
    return formatted
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s.,;:!?)]|$)/g, '$1<em>$2</em>')
      .replace(/`(.+?)`/g, '<code>$1</code>');
  };
  let html = '';
  let inList = false;
  const closeList = () => {
    if (inList) { html += '</ul>'; inList = false; }
  };
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) { closeList(); continue; }
    const heading = /^(#{1,6})\s+(.+)$/.exec(trimmed);
    if (heading) {
      closeList();
      const level = Math.min(heading[1].length + 1, 6);
      html += '<h' + level + '>' + formatInline(heading[2]) + '</h' + level + '>';
    } else if (/^[-*]\s+/.test(trimmed)) {
      if (!inList) { html += '<ul>'; inList = true; }
      html += '<li>' + formatInline(trimmed.replace(/^[-*]\s+/, '')) + '</li>';
    } else {
      closeList();
      html += '<p>' + formatInline(trimmed) + '</p>';
    }
  }
  closeList();
  return html || '<p>No response was generated.</p>';
}

function aiPageCitationTag(page) {
  const pageNumber = Math.max(1, Math.trunc(Number(page) || 1));
  return `<span class="ai-citation-tag" role="button" tabindex="0" data-ai-page="${pageNumber}" title="Open page ${pageNumber} in Studio">Page ${pageNumber}</span>`;
}

function aiPageCitationRangeTag(start, end) {
  const firstPage = Math.max(1, Math.trunc(Number(start) || 1));
  const lastPage = Math.max(firstPage, Math.trunc(Number(end) || firstPage));
  if (lastPage === firstPage) return aiPageCitationTag(firstPage);
  return `<span class="ai-citation-tag" role="button" tabindex="0" data-ai-page="${firstPage}" title="Open cited pages ${firstPage}–${lastPage} in Studio">Pages ${firstPage}–${lastPage}</span>`;
}

function uniqueAiCitationPages(pages) {
  if (!Array.isArray(pages)) return [];
  const seen = new Set();
  return pages.filter(page => {
    const number = Number(page);
    if (!Number.isInteger(number) || number < 1 || seen.has(number)) return false;
    seen.add(number);
    return true;
  });
}

$('#chat-messages')?.addEventListener('click', event => {
  const citation = event.target.closest('[data-ai-page]');
  if (!citation) return;
  state.aiContextPage = Math.max(1, Number(citation.dataset.aiPage) || 1);
  updateAiDocBar();
});

$('#chat-messages')?.addEventListener('keydown', event => {
  if (event.key !== 'Enter' && event.key !== ' ') return;
  const citation = event.target.closest('[data-ai-page]');
  if (!citation) return;
  event.preventDefault();
  state.aiContextPage = Math.max(1, Number(citation.dataset.aiPage) || 1);
  updateAiDocBar();
});

function plainMarkdown(markdown) {
  return String(markdown || '')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/\*\*(.+?)\*\*/g, '$1')
    .replace(/`(.+?)`/g, '$1');
}

let currentSummaryText = '';
let currentTranslationResultObjectUrl = null;

function releaseTranslationResultObjectUrl() {
  if (!currentTranslationResultObjectUrl) return;
  try { URL.revokeObjectURL(currentTranslationResultObjectUrl); } catch { /* URL may already be released. */ }
  currentTranslationResultObjectUrl = null;
}

function formatTranslationWarningCount(value) {
  const count = Math.max(0, Number.parseInt(String(value), 10) || 0);
  return `${count} ${count === 1 ? 'warning' : 'warnings'}`;
}

function formatTranslationCoveragePercent(fraction) {
  const value = Number(fraction);
  if (!Number.isFinite(value) || value < 0 || value > 1) return null;
  if (value === 1) return '100';
  // Round down to one decimal so an incomplete result can never be presented
  // as 100% merely because ordinary rounding hid a small preserved fraction.
  const percent = Math.floor(value * 1000 + 1e-10) / 10;
  return Number.isInteger(percent) ? String(percent) : percent.toFixed(1);
}

function renderTranslationResult(blob, name, targetLanguage, translatedPercent, blockPercent, warningCount, mode) {
  releaseTranslationResultObjectUrl();
  const url = URL.createObjectURL(blob);
  currentTranslationResultObjectUrl = url;
  const coverageOk = (translatedPercent === null || Number(translatedPercent) >= 95)
    && (blockPercent === null || Number(blockPercent) >= 95);
  const isPartial = mode === 'partial' || !coverageOk;
  const warningCountValue = Math.max(0, Number.parseInt(String(warningCount), 10) || 0);
  const warningLabel = warningCountValue === 1 ? 'warning' : 'warnings';
  const warningCountSummary = formatTranslationWarningCount(warningCountValue);
  const resultTitle = isPartial ? 'Partial translation ready' : 'Translation ready';
  const coverageSummary = translatedPercent === null ? 'some source text was preserved' : `${translatedPercent}% character coverage, ${blockPercent ?? 'unknown'}% text block coverage`;
  const resultSummary = `${targetLanguage} · ${coverageSummary} · ${warningCountSummary}`;
  const resultMessage = isPartial
    ? `${translatedPercent ?? 'Unknown'}% character coverage and ${blockPercent ?? 'unknown'}% text block coverage. Some source text remains unchanged. Review the PDF before sharing it.`
    : 'Translated text was rendered into the original page layout.';
  const warningNotice = warningCountValue > 0
    ? `<p class="translation-review-note" role="status">The translation reported ${warningCountValue} ${warningLabel}. Review the translated PDF before sharing it.</p>`
    : '';
  const downloadLabel = isPartial ? 'Download partial translation' : 'Download translated PDF';
  const retryButtonHtml = isPartial ? '<button type="button" class="btn-secondary-action" id="translation-retry-btn">Retry translation</button>' : '';
  showRichAiResult(resultTitle, resultSummary, `<p>${resultMessage}</p>${warningNotice}<div class="ai-result-actions"><a class="btn-download" href="${url}" download="${escapeHtml(name)}">${downloadLabel}</a><button type="button" class="btn-secondary-action" id="translation-view-studio-btn">View in Studio</button>${retryButtonHtml}</div>`, { keepTranslationUrl: true });
  $('#translation-retry-btn')?.addEventListener('click', () => {
    $('#job-form')?.requestSubmit?.();
  }, { once: true });
  $('#translation-view-studio-btn')?.addEventListener('click', async event => {
    event.currentTarget.disabled = true;
    event.currentTarget.textContent = 'Opening in Studio…';
    switchWorkspaceView('studio', 'privacy', true, false, true);
    const translatedFile = new File([blob], name, { type: 'application/pdf' });
    try {
      const loaded = await loadDocumentIntoStudio(translatedFile);
      if (!loaded) throw new Error('The translated PDF could not be opened in Studio.');
      showToast('Translated PDF opened in Studio.', 'success');
    } catch (error) {
      event.currentTarget.disabled = false;
      event.currentTarget.textContent = 'View in Studio';
      showToast(error?.message || 'Could not open the translated PDF in Studio.', 'error');
    }
  });
  showToast(isPartial ? 'Partial translation ready; some source text remains.' : 'Translation completed.', isPartial ? 'warning' : 'success');
}

function showRichAiResult(title, meta, contentHtml, actions = {}) {
  if (actions.keepTranslationUrl !== true) releaseTranslationResultObjectUrl();
  const result = $('#result');
  const content = $('#result-content');
  if (!result || !content) return;
  result.className = 'result-card ai-result-card';
  $('#result-title').textContent = title;
  $('#result-meta').textContent = meta;
  content.innerHTML = contentHtml;
  content.hidden = false;
  $('#result-download-link').hidden = true;
  // Rich AI results render their own context-specific actions. The generic
  // tool-result button can retain an old PDF handoff handler and duplicate it.
  const genericStudioButton = $('#result-view-studio-btn');
  if (genericStudioButton) {
    genericStudioButton.hidden = true;
    genericStudioButton.onclick = null;
  }
  result.hidden = false;
  // AI chat/summary/translation use this rich-result path rather than
  // showDownloadResult; bring the newly-rendered result into view as well.
  const mobileResultViewport = window.matchMedia('(max-width: 900px)').matches;
  requestAnimationFrame(() => result.scrollIntoView({ block: mobileResultViewport ? 'end' : 'center', behavior: 'smooth' }));
}

function downloadTextFile(text, filename) {
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // Give the browser time to consume the object URL after click(). Synchronous
  // revocation cancels downloads in Chromium and some WebKit builds.
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function sanitizePdfWinAnsi(input) {
  return String(input || '')
    .replace(/\u20B9/g, 'INR ')
    .replace(/[\u2013\u2014]/g, '-')
    .replace(/[\u2018\u2019]/g, "'")
    .replace(/[\u201C\u201D]/g, '"')
    .replace(/\u2022/g, '*')
    .replace(/\u2026/g, '...')
    .replace(/\uFB01/g, 'fi')
    .replace(/\uFB02/g, 'fl')
    .replace(/[^\x20-\x7E\u00A0-\u00FF\r\n]/g, '?');
}

async function downloadSummaryPdf(text, filename) {
  const safeFilename = String(filename || 'executive_brief.pdf').replace(/\.txt$/i, '.pdf');
  const title = safeFilename.replace(/_executive_brief\.pdf$/i, '').replace(/\.pdf$/i, '').replace(/[_-]+/g, ' ').trim() || 'Executive Brief';
  try {
    const { blob } = await fetchBinary('/api/ai/summarize/pdf', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ summary: text, filename: safeFilename, title }),
    });
    if (blob && blob.size > 0) {
      downloadBlob(blob, safeFilename, 'application/pdf');
      showToast('Downloaded executive brief as PDF', 'success');
      return;
    }
  } catch { /* Fall back to client-side WinAnsi PDF generation if offline. */ }

  try {
    const PDFLib = await window.PaperplanePdfRuntime.ensurePdfLib();
    const { PDFDocument, StandardFonts, rgb } = PDFLib;
    const pdf = await PDFDocument.create();
    const font = await pdf.embedFont(StandardFonts.Helvetica);
    const fontSize = 10;
    const lineHeight = 15;
    const maxChars = 100;
    const lines = [];
    sanitizePdfWinAnsi(plainMarkdown(text)).split('\n').forEach(line => {
      if (!line.trim()) { lines.push(''); return; }
      for (let i = 0; i < line.length; i += maxChars) lines.push(line.slice(i, i + maxChars));
    });
    let page = pdf.addPage([612, 792]);
    let y = 750;
    lines.forEach(line => {
      if (y < 48) { page = pdf.addPage([612, 792]); y = 750; }
      page.drawText(line, { x: 48, y, size: fontSize, font, color: rgb(0.08, 0.12, 0.14) });
      y -= lineHeight;
    });
    const bytes = await pdf.save();
    downloadBlob(bytes, safeFilename, 'application/pdf');
    showToast('Downloaded executive brief as PDF', 'success');
  } catch {
    showToast('Could not generate the PDF export right now. Use Download TXT if offline.', 'error');
  }
}

function showAiChatDeskResult(data) {
  const uniqueCitations = uniqueAiCitationPages(data.citations);
  const citations = uniqueCitations.length
    ? uniqueCitations.map(aiPageCitationTag).join('')
    : '<span class="ai-citation-tag muted">No page citation returned</span>';
  showRichAiResult(
    'Grounded AI answer',
    uniqueCitations.length ? 'Document-grounded answer' : 'Direct answer',
    `<div class="ai-result-answer">${renderMarkdown(data.answer)}</div><div class="ai-result-citations"><strong>Verified sources</strong>${citations}</div><button type="button" class="btn-primary-action ai-open-studio-result-btn">Open in Full AI Interactive Studio →</button>`,
  );
  $('.ai-open-studio-result-btn')?.addEventListener('click', () => switchWorkspaceView('ai'));
}

function summaryCitationHtml(citations = []) {
  const pages = [...new Set((Array.isArray(citations) ? citations : []).map(Number).filter(Number.isInteger))].sort((a, b) => a - b);
  if (!pages.length) return '<div class="ai-result-citations"><strong>Sources</strong><span class="ai-citation-tag muted">No verified page citations returned</span></div>';
  const ranges = [];
  pages.forEach(page => {
    const last = ranges[ranges.length - 1];
    if (last && page === last[1] + 1) last[1] = page;
    else ranges.push([page, page]);
  });
  const labels = ranges.map(([start, end]) => start === end ? `Page ${start}` : `Pages ${start}-${end}`);
  const visible = labels.slice(0, 8);
  if (labels.length > visible.length) visible.push(`+${labels.length - visible.length} more ranges`);
  return `<div class="ai-result-citations"><strong>Verified pages</strong>${visible.map(label => `<span class="ai-citation-tag">${label}</span>`).join('')}</div>`;
}

function getSummaryModeLabel(summary, summaryMode) {
  if (summaryMode === 'offline_extractive' || /Executive Summary \(Offline Analysis\)/i.test(String(summary || ''))) {
    return { label: 'Offline Analysis', detail: 'offline extractive notes' };
  }
  if (summaryMode === 'provider_synthesized') {
    return { label: 'AI Synthesis', detail: 'AI synthesized' };
  }
  return { label: 'Mode Unreported', detail: 'summary mode not reported' };
}

function showSummaryDeskResult(summary, citations = [], summaryMode = null) {
  currentSummaryText = summary || '';
  const fileName = (state.files[0]?.name || 'document').replace(/\.[^/.]+$/, '');
  const mode = getSummaryModeLabel(currentSummaryText, summaryMode);
  const offlineBanner = mode.label === 'Offline Analysis'
    ? '<p class="ai-summary-offline-note" role="status">Showing offline extractive highlights because live AI synthesis was unavailable or timed out. Retry later for full AI synthesis.</p>'
    : '';
  showRichAiResult(
    'Executive briefing ready',
    `${fileName} · formatted Markdown · ${mode.detail}`,
    `${offlineBanner}<article class="ai-result-markdown">${renderMarkdown(currentSummaryText)}</article>${summaryCitationHtml(citations)}<div class="ai-result-actions"><button type="button" class="btn-demo-upgrade" id="desk-copy-summary-btn">Copy Summary</button><button type="button" class="btn-demo-upgrade" id="desk-download-summary-txt-btn">Download TXT</button><button type="button" class="btn-demo-upgrade" id="desk-download-summary-pdf-btn">Download PDF</button></div>`,
  );
  $('#desk-copy-summary-btn')?.addEventListener('click', async () => {
    await navigator.clipboard.writeText(currentSummaryText);
    showToast('Summary copied to clipboard.', 'success');
  });
  $('#desk-download-summary-txt-btn')?.addEventListener('click', () => downloadTextFile(currentSummaryText, `${fileName}_executive_brief.txt`));
  $('#desk-download-summary-pdf-btn')?.addEventListener('click', () => downloadSummaryPdf(currentSummaryText, `${fileName}_executive_brief.pdf`));
}

async function fetchBinary(url, options = {}) {
  const headers = options.headers || {};
  const response = await fetch(url, { ...options, credentials: 'same-origin', headers });
  if (!response.ok) {
    const fallback = `Request failed with status ${response.status}`;
    let data = null;
    try { data = await response.json(); } catch { /* non-JSON error */ }
    const detail = data?.detail;
    const errorMessage = data?.error?.message || (typeof data?.error === 'string' ? data.error : '');
    const message = (typeof detail === 'string' ? detail : detail?.message)
      || data?.message || errorMessage || fallback;
    const requestError = new Error(String(message));
    requestError.status = response.status;
    const retryAfterSeconds = Number(response.headers.get('retry-after'));
    if (Number.isFinite(retryAfterSeconds) && retryAfterSeconds > 0) {
      requestError.retryAfterMs = Math.min(5000, retryAfterSeconds * 1000);
    }
    throw requestError;
  }
  return { blob: await response.blob(), response };
}

async function safeFetchWithTransientRetry(url, options = {}, progressMessage = 'Connection interrupted. Retrying once…') {
  let retries = 0;
  while (true) {
    try {
      return await safeFetch(url, options);
    } catch (error) {
      const transient = error?.networkFailure || [502, 503, 504].includes(Number(error?.status));
      if (!transient || retries >= 1 || options.signal?.aborted) throw error;
      retries += 1;
      const title = $('#progress-status-title');
      if (title) title.textContent = progressMessage;
      const delay = error.retryAfterMs || 400;
      await new Promise((resolve, reject) => {
        const timer = window.setTimeout(() => {
          options.signal?.removeEventListener('abort', onAbort);
          resolve();
        }, delay);
        const onAbort = () => {
          window.clearTimeout(timer);
          options.signal?.removeEventListener('abort', onAbort);
          reject(new DOMException('The operation was aborted.', 'AbortError'));
        };
        if (options.signal?.aborted) onAbort();
        else options.signal?.addEventListener('abort', onAbort, { once: true });
      });
    }
  }
}

async function runDeskAiWorkflow(options, signal, isCurrent = () => true) {
  const operation = state.operation;
  if (operation === 'ai_chat') {
    const form = new FormData();
    form.append('file', await toSafeUploadFile(state.files[0]));
    form.append('question', options.question || 'Summarize the key contents of this document.');
    const result = await safeFetch('/api/ai/chat', { method: 'POST', body: form, signal });
    if (!isCurrent()) return;
    showAiChatDeskResult(result);
    showToast('AI answer rendered with verified page citations.', 'success');
    return;
  }
  if (operation === 'summarize') {
    const data = await submitAsyncAiJob('summarize', state.files[0], {}, signal, job => {
      if (isCurrent()) updateAiWorkflowProgress(job.progress_message || 'Preparing the executive brief · synthesizing document…', job.progress);
    });
    if (!isCurrent()) return;
    showSummaryDeskResult(data.summary, data.citations, data.summary_mode);
    const summaryMode = getSummaryModeLabel(data.summary, data.summary_mode);
    if (summaryMode.label === 'Offline Analysis') {
      showToast('Showing offline extractive highlights because live AI synthesis did not finish in time.', 'warning', 6000);
    } else {
      showToast('Executive briefing rendered on-screen.', 'success');
    }
    return;
  }
  if (operation === 'ai_extract') {
    const form = new FormData();
    form.append('file', await toSafeUploadFile(state.files[0]));
    form.append('doc_type', options.doc_type || 'auto');
    const data = await safeFetchWithTransientRetry(
      '/api/ai/extract', { method: 'POST', body: form, signal },
      'Smart Metadata connection interrupted. Retrying once…'
    );
    if (!isCurrent()) return;
    renderExtractionResultsModal(data.data);
    showRichAiResult('Structured extraction ready', `${data.data.document_type || 'general'} · interactive viewer opened`, '<p>Review the structured fields, source pages, warnings, and export controls in the extraction viewer.</p>');
    $('#extraction-results-modal').hidden = false;
    showToast('Structured entities rendered in the interactive viewer.', 'success');
    return;
  }
  if (operation === 'translate') {
    const targetLanguage = options.target_language || 'es';
    const job = await submitAsyncAiJob('translate', state.files[0], { target_language: targetLanguage }, signal, update => {
      if (isCurrent()) updateAiWorkflowProgress(update.progress_message || `Translating document (${targetLanguage})…`, update.progress);
    });
    if (!isCurrent()) return;
    const warningCount = String(job.warnings_count ?? 0);
    const mode = job.translation_status || 'translated';
    const fractionHeader = Number(job.translated_fraction);
    const translatedPercent = Number.isFinite(fractionHeader) ? formatTranslationCoveragePercent(fractionHeader) : (mode === 'translated' ? '100' : null);
    const blockFractionHeader = Number(job.translated_block_fraction);
    const translatedBlockPercent = Number.isFinite(blockFractionHeader) ? formatTranslationCoveragePercent(blockFractionHeader) : (mode === 'translated' ? '100' : null);
    const name = `${(state.files[0]?.name || 'document').replace(/\.[^/.]+$/, '')}_translated.pdf`;
    if (mode === 'failed' || mode === 'source_preserved') {
      showRichAiResult('Translation failed', `${targetLanguage} · no translated text produced · ${formatTranslationWarningCount(warningCount)}`, '<p>No translated PDF is available. The source document was not changed. Check the provider connection and retry.</p>');
      showToast('Translation failed. No translated download was created.', 'error');
      return;
    }
    const { blob } = await fetchBinary(job.download_url || `/api/jobs/${encodeURIComponent(job.job_id)}/download`, { signal });
    if (!isCurrent()) return;

    renderTranslationResult(blob, name, targetLanguage, translatedPercent, translatedBlockPercent, warningCount, mode);
  }
}

// ----------------------------------------------------------------------
// Client-Side WASM / Canvas / JS Processing
// ----------------------------------------------------------------------

function loadImageFromFile(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      URL.revokeObjectURL(url);
      resolve(img);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('Failed to load image file.'));
    };
    img.src = url;
  });
}

const MAX_CANVAS_PIXELS = 32_000_000;

function photoCanvas(width, height) {
  if (width < 1 || height < 1 || width > 8192 || height > 8192 || width * height > MAX_CANVAS_PIXELS) {
    throw new Error('The image is too large to process in this browser. Choose smaller dimensions.');
  }
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext('2d');
  context.fillStyle = '#fff';
  context.fillRect(0, 0, width, height);
  return canvas;
}

function drawPhoto(image, width, height) {
  const canvas = photoCanvas(width, height);
  canvas.getContext('2d').drawImage(image, 0, 0, width, height);
  return canvas;
}

function fitPhoto(image, width, height) {
  const canvas = photoCanvas(width, height);
  const scale = Math.min(width / image.width, height / image.height);
  const fittedWidth = Math.max(1, Math.round(image.width * scale));
  const fittedHeight = Math.max(1, Math.round(image.height * scale));
  const left = Math.floor((width - fittedWidth) / 2);
  const top = Math.floor((height - fittedHeight) / 2);
  canvas.getContext('2d').drawImage(image, left, top, fittedWidth, fittedHeight);
  return canvas;
}

function photoOutputFormat(file) {
  const name = String(file?.name || '');
  const dotIdx = name.lastIndexOf('.');
  const rawExt = dotIdx > 0 ? name.slice(dotIdx).toLowerCase() : '.jpg';
  const stem = (dotIdx > 0 ? name.slice(0, dotIdx) : name)
    .replace(/[^A-Za-z0-9._-]+/g, '_')
    .replace(/^[._-]+|[._-]+$/g, '') || 'photo';
  if (rawExt === '.png') return { stem, ext: '.png', mimeType: 'image/png' };
  if (rawExt === '.webp') return { stem, ext: '.webp', mimeType: 'image/webp' };
  if (rawExt === '.jpeg') return { stem, ext: '.jpeg', mimeType: 'image/jpeg' };
  return { stem, ext: '.jpg', mimeType: 'image/jpeg' };
}

async function encodePhoto(canvas, targetBytes, maxQuality = 0.95, mimeType = 'image/jpeg') {
  const encode = quality => new Promise((resolve, reject) => canvas.toBlob(
    blob => blob ? resolve(blob) : reject(new Error('The browser could not encode this image.')),
    mimeType, mimeType === 'image/png' ? undefined : quality
  ));
  const highest = await encode(maxQuality);
  if (!targetBytes || highest.size <= targetBytes) return highest;
  if (mimeType === 'image/png') {
    const srcCtx = canvas.getContext('2d', { willReadFrequently: true });
    if (!srcCtx) return highest;
    const origImg = srcCtx.getImageData(0, 0, canvas.width, canvas.height);
    const workCanvas = photoCanvas(canvas.width, canvas.height);
    const workCtx = workCanvas.getContext('2d');
    if (!workCtx) return highest;
    let smallestPng = highest;
    for (const levels of [32, 16, 8, 4]) {
      const buf = new Uint8ClampedArray(origImg.data);
      const step = 255 / Math.max(1, levels - 1);
      for (let i = 0; i < buf.length; i += 4) {
        buf[i] = Math.round(Math.round(buf[i] / step) * step);
        buf[i + 1] = Math.round(Math.round(buf[i + 1] / step) * step);
        buf[i + 2] = Math.round(Math.round(buf[i + 2] / step) * step);
        if (buf[i + 3] < 255) buf[i + 3] = Math.round(Math.round(buf[i + 3] / step) * step);
      }
      workCtx.putImageData(new ImageData(buf, canvas.width, canvas.height), 0, 0);
      const qBlob = await new Promise((resolve, reject) => workCanvas.toBlob(
        b => (b ? resolve(b) : reject(new Error('The browser could not encode this image.'))),
        'image/png',
      ));
      if (qBlob.size < smallestPng.size) smallestPng = qBlob;
      if (qBlob.size <= targetBytes) {
        workCanvas.width = workCanvas.height = 1;
        return qBlob;
      }
    }
    workCanvas.width = workCanvas.height = 1;
    return smallestPng;
  }
  let low = 0.08;
  let high = maxQuality;
  let best = await encode(low);
  if (best.size > targetBytes) return best;
  for (let step = 0; step < 7; step++) {
    const quality = (low + high) / 2;
    const candidate = await encode(quality);
    if (candidate.size <= targetBytes) {
      best = candidate;
      low = quality;
    } else {
      high = quality;
    }
  }
  return best;
}

async function padJpeg(blob, minimum) {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const segmentSize = Math.max(4, minimum - bytes.length);
  const segment = new Uint8Array(segmentSize);
  segment.set([0xff, 0xfe, (segmentSize - 2) >>> 8, (segmentSize - 2) & 0xff]);
  return new Blob([bytes.slice(0, 2), segment, bytes.slice(2)], { type: 'image/jpeg' });
}

function showPhotoResult(blob, filename, canvas, warning = '', sizeLabel = '') {
  showDownloadResult({
    output_name: filename,
    output_size: blob.size,
    ...(sizeLabel ? { output_size_label: sizeLabel } : {}),
    dimensions: [canvas.width, canvas.height],
    warning,
    status: 'completed',
    local_processing: true,
  }, URL.createObjectURL(blob), { blob });
  canvas.width = canvas.height = 1;
}

function diffPdfTextLines(before, after, workLimit = 250_000) {
  let prefixLen = 0;
  const minLen = Math.min(before.length, after.length);
  while (prefixLen < minLen && before[prefixLen] === after[prefixLen]) prefixLen++;
  let suffixLen = 0;
  while (
    suffixLen < (minLen - prefixLen)
    && before[before.length - 1 - suffixLen] === after[after.length - 1 - suffixLen]
  ) {
    suffixLen++;
  }
  const midBefore = before.slice(prefixLen, before.length - suffixLen);
  const midAfter = after.slice(prefixLen, after.length - suffixLen);
  const prefixEdits = before.slice(0, prefixLen).map(text => ({ type: ' ', text }));
  const suffixEdits = suffixLen ? before.slice(before.length - suffixLen).map(text => ({ type: ' ', text })) : [];
  if (!midBefore.length && !midAfter.length) {
    return [...prefixEdits, ...suffixEdits];
  }
  before = midBefore;
  after = midAfter;
  const n = before.length;
  const m = after.length;
  const max = n + m;
  const frontier = new Map([[1, 0]]);
  const trace = [];
  let work = 0;
  let complete = false;

  for (let distance = 0; distance <= max && !complete; distance++) {
    trace.push(new Map(frontier));
    for (let diagonal = -distance; diagonal <= distance; diagonal += 2) {
      if (++work > workLimit) {
        throw new Error('This text comparison is too large for the browser. Choose Server Processing to compare these files.');
      }
      let x;
      if (diagonal === -distance || (diagonal !== distance
        && (frontier.get(diagonal - 1) ?? -1) < (frontier.get(diagonal + 1) ?? -1))) {
        x = frontier.get(diagonal + 1) ?? 0;
      } else {
        x = (frontier.get(diagonal - 1) ?? 0) + 1;
      }
      let y = x - diagonal;
      while (x < n && y < m && before[x] === after[y]) {
        if (++work > workLimit) {
          throw new Error('This text comparison is too large for the browser. Choose Server Processing to compare these files.');
        }
        x++; y++;
      }
      frontier.set(diagonal, x);
      if (x >= n && y >= m) { complete = true; break; }
    }
  }
  if (!complete) throw new Error('The browser could not complete this text comparison. Choose Server Processing to compare these files.');

  const edits = [];
  let x = n;
  let y = m;
  for (let distance = trace.length - 1; distance >= 0; distance--) {
    const previous = trace[distance];
    const diagonal = x - y;
    const previousDiagonal = diagonal === -distance || (diagonal !== distance
      && (previous.get(diagonal - 1) ?? -1) < (previous.get(diagonal + 1) ?? -1))
      ? diagonal + 1 : diagonal - 1;
    const previousX = previous.get(previousDiagonal) ?? 0;
    const previousY = previousX - previousDiagonal;
    while (x > previousX && y > previousY) {
      edits.push({ type: ' ', text: before[x - 1] });
      x--; y--;
    }
    if (distance === 0) break;
    if (x === previousX) {
      edits.push({ type: '+', text: after[y - 1] });
      y--;
    } else {
      edits.push({ type: '-', text: before[x - 1] });
      x--;
    }
  }
  return [...prefixEdits, ...edits.reverse(), ...suffixEdits];
}

async function extractSelectablePdfLines(file, isCurrent, localProgress, fileIndex) {
  const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
  const loadingTask = pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false });
  try {
    const pdf = await loadingTask.promise;
    const lines = [];
    let characters = 0;
    if (pdf.numPages > 500) throw new Error('Browser comparison supports PDFs up to 500 pages per file. Choose Server Processing for larger files.');
    for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber++) {
      if (!isCurrent()) return null;
      const page = await pdf.getPage(pageNumber);
      const content = await page.getTextContent();
      const text = content.items.filter(item => typeof item.str === 'string')
        .map(item => item.str + (item.hasEOL ? '\n' : ' ')).join('')
        .replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
      characters += text.length;
      if (characters > 2_000_000) throw new Error('Browser comparison supports up to 2 million extracted characters per file. Choose Server Processing for larger files.');
      lines.push(...text.split(/\r?\n/));
      localProgress(2, Math.round(((fileIndex + pageNumber / pdf.numPages) / 2) * 45),
        `Reading selectable text from file ${fileIndex + 1}, page ${pageNumber} of ${pdf.numPages}…`);
    }
    return lines;
  } finally {
    await loadingTask.destroy();
  }
}

async function extractPdfMarkdown(file, isCurrent, localProgress) {
  const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
  const loadingTask = pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false });
  try {
    const pdf = await loadingTask.promise;
    if (pdf.numPages > 500) throw new Error('Browser text export supports PDFs up to 500 pages. Choose Server Processing for larger files.');
    const metadata = await pdf.getMetadata().catch(() => ({ info: {} }));
    let title = String(metadata.info?.Title || '').trim();
    const isInternalTitle = value => /^(?:[a-f0-9]{20,}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})(?:[_-]|$)/i.test(value);
    if (!title || title.toLowerCase() === 'untitled' || isInternalTitle(title)) {
      const fileTitle = file.name.replace(/\.pdf$/i, '').trim();
      title = (!fileTitle || fileTitle.toLowerCase() === 'untitled' || isInternalTitle(fileTitle)) ? '' : fileTitle;
    }
    title = title.replace(/[\r\n]+/g, ' ').slice(0, 200);
    const sections = [];
    let totalCharacters = 0;
    let totalLines = 0;
    let unsupportedGlyphCount = 0;

    for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber++) {
      if (!isCurrent()) return null;
      const page = await pdf.getPage(pageNumber);
      const content = await page.getTextContent();
      const styles = content.styles || {};
      const lines = [];
      let lineText = '';
      let lineSize = 0;
      let lineBold = false;
      let lineY = null;
      let previousRight = null;

      const flushLine = () => {
        const normalized = lineText.replace(/[ \t]+/g, ' ').trim();
        if (normalized) lines.push({ text: normalized, size: lineSize, bold: lineBold });
        lineText = '';
        lineSize = 0;
        lineBold = false;
        lineY = null;
        previousRight = null;
      };

      for (const item of content.items) {
        if (typeof item.str !== 'string' || !item.str) continue;
        const sourceText = item.str;
        totalCharacters += sourceText.length;
        if (totalCharacters > 2_000_000) {
          throw new Error('Browser text export supports up to 2 million extracted characters. Choose Server Processing for larger files.');
        }
        const text = sourceText.replace(/[\u0000-\u0008\u000b-\u001f\ue000-\uf8ff\ufffd]/gu, () => {
          unsupportedGlyphCount += 1;
          return '[math/custom glyph]';
        });
        const style = styles[item.fontName] || {};
        const size = Math.abs(Number(item.transform?.[0])) || Number(item.height) || 10;
        const y = Number(item.transform?.[5]);
        const x = Number(item.transform?.[4]);
        const family = `${item.fontName || ''} ${style.fontFamily || ''}`;
        const bold = /bold|black|heavy|demi/i.test(family);

        if (lineText && Number.isFinite(y) && Number.isFinite(lineY)
          && Math.abs(y - lineY) > Math.max(2, size * 0.55)) flushLine();
        if (lineText && Number.isFinite(x) && Number.isFinite(previousRight)
          && x - previousRight > Math.max(0.5, size * 0.08)
          && !lineText.endsWith(' ') && !lineText.endsWith('-') && !lineText.endsWith('\u2010')) lineText += ' ';
        lineText += text;
        lineSize = Math.max(lineSize, size);
        lineBold = lineBold || bold;
        if (Number.isFinite(y)) lineY = y;
        previousRight = Number.isFinite(x) ? x + (Number(item.width) || text.length * size * 0.5) : null;
        if (item.hasEOL) flushLine();
      }
      flushLine();
      if (lines.length) {
        totalLines += lines.length;
        if (totalLines > 20_000) throw new Error('Browser text export supports up to 20,000 extracted lines. Choose Server Processing for larger files.');
        const markdownLines = lines.map(line => {
          let text = line.text.replace(/^(?:[-*•]\s*){2,}/, '- ');
          if (line.size >= 18) return `# ${text.replace(/^#+\s*/, '')}`;
          if (line.size >= 14 || (line.size >= 12 && line.bold)) return `## ${text.replace(/^#+\s*/, '')}`;
          if (/^[-*•]\s+/.test(text)) return `- ${text.replace(/^[-*•]\s+/, '')}`;
          return text;
        });
        sections.push(`## Page ${pageNumber}\n\n${markdownLines.join('\n')}`);
      } else {
        sections.push(`## Page ${pageNumber}\n\n`);
      }
      localProgress(2, Math.round((pageNumber / pdf.numPages) * 90),
        `Formatting Markdown from page ${pageNumber} of ${pdf.numPages}…`);
    }
    if (!totalCharacters || !totalLines) {
      throw new Error('No selectable text was found. Run OCR first, or choose Server Processing for a text export.');
    }
    return {
      markdown: `${title ? `# ${title}\n\n` : ''}${sections.join('\n\n---\n\n')}\n`,
      unsupportedGlyphCount,
    };
  } finally {
    await loadingTask.destroy();
  }
}

function escapeDocxXml(value) {
  let text = '';
  for (const character of String(value)) {
    const point = character.codePointAt(0);
    if (point === 0x9 || point === 0xa || point === 0xd
      || (point >= 0x20 && point <= 0xd7ff)
      || (point >= 0xe000 && point <= 0xfffd)
      || (point >= 0x10000 && point <= 0x10ffff)) text += character;
  }
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function createStoredZipBlob(files, type) {
  const encoder = new TextEncoder();
  const crcTable = new Uint32Array(256);
  for (let index = 0; index < crcTable.length; index++) {
    let value = index;
    for (let bit = 0; bit < 8; bit++) value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    crcTable[index] = value >>> 0;
  }
  const crc32 = bytes => {
    let crc = 0xffffffff;
    for (const byte of bytes) crc = crcTable[(crc ^ byte) & 0xff] ^ (crc >>> 8);
    return (crc ^ 0xffffffff) >>> 0;
  };
  const u16 = (view, offset, value) => view.setUint16(offset, value, true);
  const u32 = (view, offset, value) => view.setUint32(offset, value, true);
  const localParts = [];
  const centralParts = [];
  let localOffset = 0;

  for (const [name, content] of files) {
    const filename = encoder.encode(name);
    const bytes = content instanceof Uint8Array ? content : encoder.encode(content);
    const checksum = crc32(bytes);
    const localHeader = new Uint8Array(30);
    const localView = new DataView(localHeader.buffer);
    u32(localView, 0, 0x04034b50); u16(localView, 4, 20); u16(localView, 6, 0x0800);
    u16(localView, 8, 0); u16(localView, 10, 0); u16(localView, 12, 0x21);
    u32(localView, 14, checksum); u32(localView, 18, bytes.length); u32(localView, 22, bytes.length);
    u16(localView, 26, filename.length); u16(localView, 28, 0);
    localParts.push(localHeader, filename, bytes);

    const centralHeader = new Uint8Array(46);
    const centralView = new DataView(centralHeader.buffer);
    u32(centralView, 0, 0x02014b50); u16(centralView, 4, 20); u16(centralView, 6, 20);
    u16(centralView, 8, 0x0800); u16(centralView, 10, 0); u16(centralView, 12, 0);
    u16(centralView, 14, 0x21); u32(centralView, 16, checksum);
    u32(centralView, 20, bytes.length); u32(centralView, 24, bytes.length);
    u16(centralView, 28, filename.length); u16(centralView, 30, 0); u16(centralView, 32, 0);
    u16(centralView, 34, 0); u16(centralView, 36, 0); u32(centralView, 38, 0);
    u32(centralView, 42, localOffset);
    centralParts.push(centralHeader, filename);
    localOffset += localHeader.length + filename.length + bytes.length;
    if (localOffset > 0xffffffff) throw new Error('This Word document is too large for browser export. Choose Server Processing.');
  }

  const centralSize = centralParts.reduce((total, part) => total + part.length, 0);
  const end = new Uint8Array(22);
  const endView = new DataView(end.buffer);
  u32(endView, 0, 0x06054b50); u16(endView, 4, 0); u16(endView, 6, 0);
  u16(endView, 8, files.length); u16(endView, 10, files.length);
  u32(endView, 12, centralSize); u32(endView, 16, localOffset); u16(endView, 20, 0);
  return new Blob([...localParts, ...centralParts, end], { type });
}

function buildTextOnlyDocx(markdown) {
  const paragraphs = [];
  let currentPage = 0;
  for (const rawLine of markdown.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line === '---') continue;
    const pageHeading = /^## Page (\d+)$/.exec(line);
    if (pageHeading) {
      currentPage = Number(pageHeading[1]);
      paragraphs.push({ text: `Page ${currentPage}`, style: 'Heading2', pageBreakBefore: currentPage > 1 });
      continue;
    }
    const heading = /^(#{1,2})\s+(.+)$/.exec(line);
    if (heading) {
      paragraphs.push({ text: heading[2], style: heading[1].length === 1 ? 'Heading1' : 'Heading2' });
      continue;
    }
    paragraphs.push({ text: /^[-*•]\s+/.test(line) ? `• ${line.replace(/^[-*•]\s+/, '')}` : line });
  }
  const documentBody = paragraphs.map(paragraph => {
    const properties = [
      paragraph.style ? `<w:pStyle w:val="${paragraph.style}"/>` : '',
      paragraph.pageBreakBefore ? '<w:pageBreakBefore/>' : '',
    ].filter(Boolean).join('');
    return `<w:p>${properties ? `<w:pPr>${properties}</w:pPr>` : ''}<w:r><w:t xml:space="preserve">${escapeDocxXml(paragraph.text)}</w:t></w:r></w:p>`;
  }).join('');
  const documentXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>${documentBody}<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr></w:body></w:document>`;
  const contentTypes = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>';
  const rootRels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>';
  const documentRels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>';
  const styles = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style><w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:qFormat/></w:style><w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:qFormat/></w:style></w:styles>';
  return createStoredZipBlob([
    ['[Content_Types].xml', contentTypes], ['_rels/.rels', rootRels],
    ['word/_rels/document.xml.rels', documentRels], ['word/document.xml', documentXml],
    ['word/styles.xml', styles],
  ], 'application/vnd.openxmlformats-officedocument.wordprocessingml.document');
}

function parsePdfPageSelection(specification, pageCount) {
  const raw = String(specification || '').trim();
  if (!raw) return Array.from({ length: pageCount }, (_, index) => index + 1);
  if (!/^\d+(?:\s*-\s*\d+)?(?:\s*,\s*\d+(?:\s*-\s*\d+)?)*$/.test(raw)) {
    throw new Error('Enter page numbers or ranges such as 1, 3-5, or leave blank for all pages.');
  }
  const selected = [];
  for (const part of raw.split(',')) {
    const [startValue, endValue = startValue] = part.split('-').map(value => Number(value.trim()));
    if (startValue < 1 || endValue < startValue || endValue > pageCount) {
      throw new Error(`Choose pages from 1 to ${pageCount}.`);
    }
    for (let page = startValue; page <= endValue; page += 1) selected.push(page);
  }
  if (new Set(selected).size !== selected.length) throw new Error('Choose each page at most once.');
  return selected;
}

async function processClientSide(isCurrent = () => true) {
  const selectedFiles = [...state.files];
  const showLocalResult = (job, url, options) => {
    if (!isCurrent()) { if (url?.startsWith('blob:')) URL.revokeObjectURL(url); return; }
    showDownloadResult(job, url, options);
  };
  const showLocalPhotoResult = (blob, filename, canvas, warning, sizeLabel = '') => {
    if (!isCurrent()) { canvas.width = canvas.height = 1; return; }
    showPhotoResult(blob, filename, canvas, warning, sizeLabel);
  };
  const localProgress = (...args) => { if (isCurrent()) updateProgress(...args); };
  if (!CLIENT_SIDE_SUPPORTED_OPERATIONS.has(state.operation)) {
    if (!CLIENT_SIDE_IMAGE_OPERATIONS.has(state.operation)) {
      throw new Error('This tool requires browser processing. Turn browser processing on and retry.');
    }
  }

  if (state.operation === 'photo_resizer') {
    const presets = {
      ssc_photo: [350, 450, 20, 50], ssc_sign: [400, 200, 10, 20],
      upsc_photo: [350, 350, 20, 300], upsc_sign: [350, 350, 20, 300],
      ibps_photo: [200, 230, 20, 50], ibps_sign: [140, 60, 10, 20],
    };
    const file = selectedFiles[0];
    const [width, height, minKb, maxKb] = presets[$('#preset')?.value] || presets.ssc_photo;
    const canvas = drawPhoto(await loadImageFromFile(file), width, height);
    const asPdf = $('#format')?.value === 'pdf';
    // Exam portals publish decimal KB limits; keep the JPEG below 50,000 bytes
    // for a 50 KB maximum instead of allowing 50 KiB (51,200 bytes).
    const maxJpegBytes = maxKb * 1000 - (asPdf ? 2048 : 0);
    let blob = await encodePhoto(canvas, maxJpegBytes);
    if (blob.size > maxJpegBytes) {
      throw new Error('The photo could not fit the selected file-size range at the required dimensions. Try cropping or simplifying the background.');
    }
    if (blob.size < minKb * 1024) blob = await padJpeg(blob, minKb * 1024);
    if (asPdf) {
      const { PDFDocument } = await window.PaperplanePdfRuntime.ensurePdfLib();
      const pdf = await PDFDocument.create();
      const page = pdf.addPage([width, height]);
      const embedded = await pdf.embedJpg(await blob.arrayBuffer());
      page.drawImage(embedded, { x: 0, y: 0, width, height });
      blob = new Blob([await pdf.save()], { type: 'application/pdf' });
    }
    if (blob.size < minKb * 1000 || blob.size > maxKb * 1000) {
      throw new Error('The output did not fit the selected file-size range. Try the JPEG format or a different image.');
    }
    const examStem = String(file?.name || 'exam_photo').replace(/\.[^/.]+$/, '').replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^[._-]+|[._-]+$/g, '') || 'exam_photo';
    showLocalPhotoResult(blob, `${examStem}_exam_photo.${asPdf ? 'pdf' : 'jpg'}`, canvas, '', `${blob.size.toLocaleString()} bytes`);
    return;
  }

  if (state.operation === 'scan_pdf') {
    if (!selectedFiles.length) throw new Error('Select at least one image to create a PDF.');
    const pageSize = $('#page_size')?.value || 'a4';
    const layouts = {
      a4: [595.28, 841.89, 1654, 2339],
      letter: [612, 792, 1700, 2200],
    };
    const layout = layouts[pageSize];
    const { PDFDocument } = await window.PaperplanePdfRuntime.ensurePdfLib();
    const pdf = await PDFDocument.create();
    let totalSourcePixels = 0;
    for (let index = 0; index < selectedFiles.length; index++) {
      if (!isCurrent()) return;
      const file = selectedFiles[index];
      const image = await loadImageFromFile(file);
      const sourcePixels = image.naturalWidth * image.naturalHeight;
      totalSourcePixels += sourcePixels;
      if (!image.naturalWidth || !image.naturalHeight || image.naturalWidth > 16384
          || image.naturalHeight > 16384 || totalSourcePixels > 100_000_000) {
        throw new Error('These photos exceed the browser scan size limit. Scan fewer images per run or switch to Server Processing.');
      }

      let width = image.naturalWidth;
      let height = image.naturalHeight;
      let pageWidth;
      let pageHeight;
      if (layout) {
        const landscape = width > height;
        pageWidth = layout[landscape ? 1 : 0];
        pageHeight = layout[landscape ? 0 : 1];
        const scale = Math.min(layout[landscape ? 3 : 2] / width, layout[landscape ? 2 : 3] / height, 1);
        width = Math.max(1, Math.round(width * scale));
        height = Math.max(1, Math.round(height * scale));
      } else {
        // Preserve the source's 200 DPI physical size even if raster pixels need downsampling.
        pageWidth = image.naturalWidth * 72 / 200;
        pageHeight = image.naturalHeight * 72 / 200;
        const scale = Math.min(8192 / width, 8192 / height, Math.sqrt(MAX_CANVAS_PIXELS / sourcePixels), 1);
        width = Math.max(1, Math.floor(width * scale));
        height = Math.max(1, Math.floor(height * scale));
      }

      const canvas = drawPhoto(image, width, height);
      const jpeg = await encodePhoto(canvas, 0, 0.92);
      const embedded = await pdf.embedJpg(await jpeg.arrayBuffer());
      const page = pdf.addPage([pageWidth, pageHeight]);
      const fit = Math.min(pageWidth / width, pageHeight / height);
      const drawWidth = width * fit;
      const drawHeight = height * fit;
      page.drawImage(embedded, { x: (pageWidth - drawWidth) / 2, y: (pageHeight - drawHeight) / 2, width: drawWidth, height: drawHeight });
      canvas.width = canvas.height = 1;
      localProgress(2, Math.round(((index + 1) / selectedFiles.length) * 90), `Preparing scan page ${index + 1} of ${selectedFiles.length}…`);
    }
    const blob = new Blob([await pdf.save()], { type: 'application/pdf' });
    showLocalResult({
      output_name: `${(selectedFiles[0]?.name || 'document').replace(/\.[^/.]+$/, '')}_scanned.pdf`, output_size: blob.size,
      status: 'completed', local_processing: true,
      warning: 'Created locally without automatic contrast or sharpness enhancement.',
    }, URL.createObjectURL(blob), { blob });
    if (isCurrent()) showToast('Scanned PDF created on this device. Automatic image enhancement was skipped.', 'success');
    return;
  }

  if (state.operation === 'jpg_to_pdf') {
    if (!selectedFiles.length) throw new Error('Select at least one image to convert to PDF.');
    const pageSize = [595.28, 841.89];
    const { PDFDocument } = await window.PaperplanePdfRuntime.ensurePdfLib();
    const pdf = await PDFDocument.create();
    let totalSourcePixels = 0;
    for (let index = 0; index < selectedFiles.length; index++) {
      if (!isCurrent()) return;
      const image = await loadImageFromFile(selectedFiles[index]);
      const sourcePixels = image.naturalWidth * image.naturalHeight;
      totalSourcePixels += sourcePixels;
      if (!image.naturalWidth || !image.naturalHeight || image.naturalWidth > 16384
          || image.naturalHeight > 16384 || totalSourcePixels > 100_000_000) {
        throw new Error('These images exceed the browser conversion limit. Convert fewer images per run or switch to Server Processing.');
      }
      const landscape = image.naturalWidth > image.naturalHeight;
      const width = landscape ? pageSize[1] : pageSize[0];
      const height = landscape ? pageSize[0] : pageSize[1];
      const fitScale = Math.min(width / image.naturalWidth, height / image.naturalHeight);
      const drawWidth = image.naturalWidth * fitScale;
      const drawHeight = image.naturalHeight * fitScale;
      const canvasScale = Math.min(8192 / image.naturalWidth, 8192 / image.naturalHeight,
        Math.sqrt(MAX_CANVAS_PIXELS / sourcePixels), 1);
      const renderWidth = Math.max(1, Math.floor(image.naturalWidth * canvasScale));
      const renderHeight = Math.max(1, Math.floor(image.naturalHeight * canvasScale));
      const canvas = drawPhoto(image, renderWidth, renderHeight);
      const jpeg = await encodePhoto(canvas, 0, 0.95);
      const embedded = await pdf.embedJpg(await jpeg.arrayBuffer());
      const page = pdf.addPage([width, height]);
      page.drawImage(embedded, {
        x: (width - drawWidth) / 2, y: (height - drawHeight) / 2,
        width: drawWidth, height: drawHeight,
      });
      canvas.width = canvas.height = 1;
      localProgress(2, Math.round(((index + 1) / selectedFiles.length) * 90), `Converting image ${index + 1} of ${selectedFiles.length}…`);
    }
    const blob = new Blob([await pdf.save()], { type: 'application/pdf' });
    showLocalResult({
      output_name: `${(selectedFiles[0]?.name || 'images').replace(/\.[^/.]+$/, '')}_images_to_pdf.pdf`, output_size: blob.size,
      status: 'completed', local_processing: true,
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'photo_compress') {
    const file = selectedFiles[0];
    const fmt = photoOutputFormat(file);
    const target = Number($('#target_kb')?.value || 0) * 1024;
    const maxQuality = Number($('#quality')?.value || 75) / 100;
    const image = await loadImageFromFile(file);
    let scale = Math.min(1, 8192 / Math.max(image.width, image.height),
      Math.sqrt(MAX_CANVAS_PIXELS / (image.width * image.height)));
    let canvas;
    let blob;
    for (let step = 0; step < 16; step++) {
      canvas = drawPhoto(image, Math.max(1, Math.floor(image.width * scale)),
        Math.max(1, Math.floor(image.height * scale)));
      blob = await encodePhoto(canvas, target, maxQuality, fmt.mimeType);
      if (!target || blob.size <= target || Math.min(canvas.width, canvas.height) <= 24 || step === 15) break;
      canvas.width = canvas.height = 1;
      const ratioScale = Math.sqrt(target / Math.max(blob.size, 1)) * 0.92;
      scale *= Math.min(0.82, Math.max(0.42, ratioScale));
    }
    const warning = target && blob.size > target
      ? 'Could only reach ' + (blob.size / 1024).toFixed(1) + ' KB at minimum quality.'
      : '';
    showLocalPhotoResult(blob, `${fmt.stem}_compress${fmt.ext}`, canvas, warning);
    return;
  }

  if (state.operation === 'photo_resize') {
    if (!selectedFiles.length) throw new Error('Please select an image to resize.');
    const file = selectedFiles[0];
    const fmt = photoOutputFormat(file);
    const preset = $('#preset')?.value || 'custom';
    let targetW = Number($('#width')?.value || 0);
    let targetH = Number($('#height')?.value || 0);
    const scalePct = Number($('#scale_percent')?.value || 100);
    const img = await loadImageFromFile(file);

    if (preset === 'passport') {
      targetW = 350; targetH = 450;
    } else if (preset === 'signature') {
      targetW = 400; targetH = 200;
    } else if (preset === 'fhd') {
      targetW = 1920; targetH = 1080;
    } else if (preset === 'square') {
      targetW = 1080; targetH = 1080;
    }

    let finalW = img.width, finalH = img.height;
    if (targetW && targetH) {
      finalW = targetW; finalH = targetH;
    } else if (targetW) {
      finalW = targetW; finalH = Math.max(1, Math.round(img.height * (targetW / img.width)));
    } else if (targetH) {
      finalH = targetH; finalW = Math.max(1, Math.round(img.width * (targetH / img.height)));
    } else if (scalePct && scalePct !== 100) {
      finalW = Math.max(1, Math.round(img.width * (scalePct / 100)));
      finalH = Math.max(1, Math.round(img.height * (scalePct / 100)));
    }

    if (preset === 'custom' && !targetW && !targetH && !Number($('#scale_percent')?.value)) {
      throw new Error('Enter a width, height, or scale percentage.');
    }
    const canvas = targetW && targetH ? fitPhoto(img, finalW, finalH) : drawPhoto(img, finalW, finalH);
    showLocalPhotoResult(await encodePhoto(canvas, 0, 0.92, fmt.mimeType),
      `${fmt.stem}_resize${fmt.ext}`, canvas);
    return;
  }

  if (state.operation === 'photo_merge') {
    if (selectedFiles.length < 2) throw new Error('Select at least two photos to merge.');
    const images = [];
    let decodedPixels = 0;
    for (const file of selectedFiles) {
      if (!isCurrent()) return;
      const image = await loadImageFromFile(file);
      decodedPixels += image.width * image.height;
      if (decodedPixels > MAX_CANVAS_PIXELS) {
        throw new Error('The photos are too large to merge in your browser. Resize them first.');
      }
      images.push(image);
    }
    const layout = $('#layout')?.value || 'vertical';
    const columns = layout === 'grid' ? Math.ceil(Math.sqrt(images.length)) : layout === 'horizontal' ? images.length : 1;
    const widths = Array(columns).fill(0);
    const heights = Array(Math.ceil(images.length / columns)).fill(0);
    images.forEach((image, index) => {
      const column = index % columns;
      const row = Math.floor(index / columns);
      widths[column] = Math.max(widths[column], image.width);
      heights[row] = Math.max(heights[row], image.height);
    });
    const sum = sizes => sizes.reduce((total, size) => total + size, 0);
    const canvas = photoCanvas(sum(widths), sum(heights));
    const ctx = canvas.getContext('2d');
    images.forEach((image, index) => {
      ctx.drawImage(image, sum(widths.slice(0, index % columns)),
        sum(heights.slice(0, Math.floor(index / columns))));
    });
    const firstStem = (selectedFiles[0]?.name || 'photos').replace(/\.[^.]+$/, '').replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^[._-]+|[._-]+$/g, '') || 'photos';
    showLocalPhotoResult(await encodePhoto(canvas, 0, 0.9), `${firstStem}_merged.jpg`, canvas);
    return;
  }

  if (state.operation === 'pdf_to_jpg') {
    const file = selectedFiles[0];
    const dpi = Number($('#dpi')?.value || 150);
    if (![72, 150, 300].includes(dpi)) throw new Error('Choose a supported export resolution.');
    const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
    const loadingTask = pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false });
    const images = [];
    const pageNumbers = [];
    let totalBytes = 0;
    try {
      const pdf = await loadingTask.promise;
      const selectedPages = parsePdfPageSelection($('#pages')?.value, pdf.numPages);
      if (selectedPages.length > 200) throw new Error('Convert 1–200 selected pages in the browser, or choose Server Processing.');
      for (const pageNumber of selectedPages) {
        if (!isCurrent()) return;
        const page = await pdf.getPage(pageNumber);
        const viewport = page.getViewport({ scale: dpi / 72 });
        let canvas;
        try {
          canvas = photoCanvas(Math.ceil(viewport.width), Math.ceil(viewport.height));
          await page.render({ canvasContext: canvas.getContext('2d'), viewport }).promise;
          if (!isCurrent()) return;
          const jpeg = await encodePhoto(canvas, 0, 0.85);
          images.push(jpeg);
          pageNumbers.push(pageNumber);
          totalBytes += jpeg.size;
          if (totalBytes > 256 * 1024 * 1024) {
            throw new Error('The rendered JPGs exceed the browser ZIP limit. Choose Server Processing.');
          }
        } finally {
          if (canvas) canvas.width = canvas.height = 1;
          page.cleanup();
        }
        localProgress(2, Math.round((images.length / selectedPages.length) * 90),
          `Rendering JPG page ${pageNumber} (${images.length} of ${selectedPages.length})…`);
      }
    } finally {
      await loadingTask.destroy();
    }
    if (!isCurrent()) return;
    const { output } = await window.PaperplanePdfRuntime.transformLocalPdf('zip_jpg', images, {
      pageNumbers,
      originalFilename: file.name,
    });
    if (!isCurrent()) return;
    const blob = output instanceof Blob ? output : new Blob([output], { type: 'application/zip' });
    showLocalResult({
      output_name: `${file.name.replace(/\.pdf$/i, '')}_jpg.zip`, output_size: blob.size,
      status: 'completed', local_processing: true,
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'grayscale') {
    const file = selectedFiles[0];
    if (!file) throw new Error('Select a PDF to convert to grayscale.');
    if (file.size > 100 * 1024 * 1024) {
      throw new Error('This PDF is too large for browser grayscale processing. Choose Server Processing to continue.');
    }
    const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
    const loadingTask = pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false });
    let pdf;
    try {
      pdf = await loadingTask.promise;
      if (!pdf.numPages) throw new Error('Cannot convert an empty PDF document.');
      if (pdf.numPages > 100) throw new Error('Browser grayscale supports up to 100 pages. Choose Server Processing for larger PDFs.');
      let analysisPixels = 0;
      let isAlreadyGrayscale = true;
      for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber++) {
        if (!isCurrent()) return;
        const page = await pdf.getPage(pageNumber);
        const viewport = page.getViewport({ scale: 1 });
        const width = Math.ceil(viewport.width), height = Math.ceil(viewport.height);
        const pixels = width * height;
        if (width > 8192 || height > 8192 || pixels > MAX_CANVAS_PIXELS || analysisPixels + pixels > 32_000_000) {
          page.cleanup();
          throw new Error('This PDF exceeds the browser grayscale analysis limit. Choose Server Processing to continue.');
        }
        analysisPixels += pixels;
        let canvas;
        try {
          canvas = photoCanvas(width, height);
          await page.render({ canvasContext: canvas.getContext('2d', { willReadFrequently: true }), viewport }).promise;
          if (!isCurrent()) return;
          const pixelsData = canvas.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, width, height).data;
          for (let offset = 0; offset < pixelsData.length; offset += 4) {
            if (pixelsData[offset] !== pixelsData[offset + 1] || pixelsData[offset] !== pixelsData[offset + 2]) {
              isAlreadyGrayscale = false;
              break;
            }
          }
        } finally {
          if (canvas) canvas.width = canvas.height = 1;
          page.cleanup();
        }
        localProgress(2, Math.round((pageNumber / pdf.numPages) * (isAlreadyGrayscale ? 45 : 15)),
          `Checking page ${pageNumber} of ${pdf.numPages} for color…`);
        if (!isAlreadyGrayscale) break;
      }

      if (isAlreadyGrayscale) {
        const blob = new Blob([await file.arrayBuffer()], { type: 'application/pdf' });
        showLocalResult({
          output_name: `${file.name.replace(/\.pdf$/i, '')}_grayscale.pdf`,
          output_size: blob.size, status: 'completed', local_processing: true,
          warning: 'This PDF was already grayscale; the original was preserved, including its searchable text.',
        }, URL.createObjectURL(blob), { blob });
        return;
      }

      const pageSizes = [];
      const pageImages = [];
      let rasterPixels = 0;
      let rasterBytes = 0;
      const scale = 150 / 72;
      for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber++) {
        if (!isCurrent()) return;
        const page = await pdf.getPage(pageNumber);
        const viewport = page.getViewport({ scale });
        const width = Math.ceil(viewport.width), height = Math.ceil(viewport.height);
        const pixels = width * height;
        let canvas;
        try {
          if (width > 8192 || height > 8192 || pixels > MAX_CANVAS_PIXELS || rasterPixels + pixels > 32_000_000) {
            throw new Error('This PDF exceeds the browser grayscale render limit. Choose Server Processing to continue.');
          }
          const context = (canvas = photoCanvas(width, height)).getContext('2d', { willReadFrequently: true });
          if (!context?.getImageData || !context?.putImageData) {
            throw new Error('This browser cannot safely process grayscale pages locally. Choose Server Processing.');
          }
          await page.render({ canvasContext: context, viewport, background: 'rgb(255, 255, 255)' }).promise;
          if (!isCurrent()) return;
          const imageData = context.getImageData(0, 0, width, height);
          const data = imageData.data;
          const rowsPerChunk = 128;
          for (let firstRow = 0; firstRow < height; firstRow += rowsPerChunk) {
            if (!isCurrent()) return;
            const end = Math.min(height, firstRow + rowsPerChunk);
            for (let offset = firstRow * width * 4; offset < end * width * 4; offset += 4) {
              const gray = Math.round(data[offset] * 0.299 + data[offset + 1] * 0.587 + data[offset + 2] * 0.114);
              data[offset] = gray;
              data[offset + 1] = gray;
              data[offset + 2] = gray;
            }
            if (end < height) {
              if (window.scheduler?.yield) await window.scheduler.yield();
              else await new Promise(resolve => window.setTimeout(resolve, 0));
            }
          }
          context.putImageData(imageData, 0, 0);
          const png = await new Promise((resolve, reject) => canvas.toBlob(blob =>
            blob ? resolve(blob) : reject(new Error('The browser could not encode a grayscale page.')), 'image/png'));
          rasterBytes += png.size;
          if (rasterBytes > 64 * 1024 * 1024) throw new Error('The grayscale result is too large for browser memory. Choose Server Processing.');
          rasterPixels += pixels;
          pageSizes.push([viewport.width / scale, viewport.height / scale]);
          pageImages.push(png);
        } finally {
          if (canvas) canvas.width = canvas.height = 1;
          page.cleanup();
        }
        localProgress(2, 15 + Math.round((pageNumber / pdf.numPages) * 70),
          `Converting page ${pageNumber} of ${pdf.numPages} to grayscale…`);
      }
      if (!isCurrent()) return;
      const { output } = await window.PaperplanePdfRuntime.transformLocalPdf('grayscale_pages', pageImages, { pageSizes });
      if (!isCurrent()) return;
      const blob = output instanceof Blob ? output : new Blob([output], { type: 'application/pdf' });
      showLocalResult({
        output_name: `${file.name.replace(/\.pdf$/i, '')}_grayscale.pdf`,
        output_size: blob.size, status: 'completed', local_processing: true,
        warning: 'Colored pages were rasterized at 150 DPI to remove color; searchable text and vector details are not retained. Run OCR PDF to add searchable text.',
      }, URL.createObjectURL(blob), { blob });
    } catch (error) {
      if (error?.name === 'PasswordException' || /password[- ]protected|no password/i.test(error?.message || '')) {
        throw new Error('This PDF is password-protected. Unlock it before converting to grayscale.');
      }
      throw error;
    } finally {
      await loadingTask.destroy();
    }
    return;
  }

  if (state.operation === 'sign') {
    const source = selectedFiles[0];
    const signatureData = $('#signature_data')?.value || '';
    const signerName = ($('#signature')?.value || '').trim() || 'Signed';
    const background = $('#mark_background')?.value || 'unknown';
    const signatureFiles = [source];
    if (signatureData) {
      if (!signatureData.startsWith('data:image/png;base64,')) throw new Error('Draw the signature again before signing.');
      const inkImage = await loadImageFromFile(await (await fetch(signatureData)).blob());
      const canvas = document.createElement('canvas');
      canvas.width = inkImage.naturalWidth;
      canvas.height = inkImage.naturalHeight;
      const context = canvas.getContext('2d');
      const silhouette = document.createElement('canvas');
      silhouette.width = canvas.width;
      silhouette.height = canvas.height;
      const mask = silhouette.getContext('2d');
      mask.drawImage(inkImage, 0, 0);
      mask.globalCompositeOperation = 'source-in';
      mask.fillStyle = background === 'dark' ? '#ffffff' : '#000000';
      mask.fillRect(0, 0, silhouette.width, silhouette.height);
      mask.globalCompositeOperation = 'source-over';
      for (const radius of [2, 4, 6, 8, 10]) {
        for (const [dx, dy] of [[-1, 0], [1, 0], [0, -1], [0, 1], [-1, -1], [1, -1], [-1, 1], [1, 1]]) {
          context.drawImage(silhouette, dx * radius, dy * radius);
        }
      }
      context.drawImage(inkImage, 0, 0);
      const outlined = await new Promise((resolve, reject) => canvas.toBlob(
        blob => blob ? resolve(blob) : reject(new Error('The browser could not encode the signature.')), 'image/png'));
      signatureFiles.push(outlined);
      canvas.width = canvas.height = 1;
      silhouette.width = silhouette.height = 1;
    }
    if (!isCurrent()) return;
    const { output } = await window.PaperplanePdfRuntime.transformLocalPdf('sign', signatureFiles, {
      signerName, signatureColor: $('#signature_color')?.value || '#243b53',
      markBackground: background,
    });
    if (!isCurrent()) return;
    const blob = output instanceof Blob ? output : new Blob([output], { type: 'application/pdf' });
    showLocalResult({
      output_name: `${source.name.replace(/\.pdf$/i, '')}_signed.pdf`, output_size: blob.size,
      status: 'completed', local_processing: true,
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'annotate') {
    const file = selectedFiles[0];
    if (!file) throw new Error('Select a PDF to annotate.');
    const annotType = ($('#annot_type')?.value || 'highlight').toLowerCase();
    if (!['highlight', 'underline', 'strikeout'].includes(annotType)) {
      throw new Error('Browser mode currently supports text highlight, underline, and strikeout. Sticky notes and rectangles require Server Processing.');
    }
    if (file.size > 50 * 1024 * 1024) {
      throw new Error('This PDF is too large for browser annotation. Choose Server Processing to continue.');
    }
    const pageNumber = Number($('#page')?.value || 1);
    const searchText = ($('#text')?.value || '').trim();
    if (!searchText) throw new Error('Enter exact text from the selected page to annotate.');
    const runAnnotateBrowser = async () => {
      const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
      const loadingTask = pdfjsLib.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false });
      let pdf;
      try {
        pdf = await loadingTask.promise;
        if (!Number.isInteger(pageNumber) || pageNumber < 1 || pageNumber > pdf.numPages) {
          throw new Error(`Page ${pageNumber || 1} is outside this ${pdf.numPages}-page PDF.`);
        }
        const page = await pdf.getPage(pageNumber);
        try {
          const textContent = await page.getTextContent();
          if (textContent.items.length > 50000) throw new Error('This page has too much text for browser annotation. Choose Server Processing.');
          const textItems = textContent.items.filter(item => typeof item.str === 'string' && item.str.trim());
          const pushItemBox = (item, outList) => {
            const x = Number(item.transform?.[4]);
            const baseline = Number(item.transform?.[5]);
            const width = Number(item.width);
            const height = Number(item.height) || Math.abs(Number(item.transform?.[3])) || 10;
            if (![x, baseline, width, height].every(Number.isFinite) || width <= 0 || height <= 0) {
              throw new Error('The PDF text position cannot be read accurately in browser mode. Choose Server Processing.');
            }
            const rect = [x, baseline - height * 0.28, x + width, baseline + height * 0.78];
            outList.push({ type: annotType, page: pageNumber - 1, rect, text: searchText });
          };
          const matches = textItems.filter(item => item.str.trim() === searchText);
          const annotations = [];
          let matchCount = 0;
          if (matches.length) {
            if (matches.length > 500) throw new Error('This page contains too many matching text blocks for browser annotation. Choose Server Processing.');
            for (const item of matches) pushItemBox(item, annotations);
            matchCount = matches.length;
          } else {
            // Support multi-run and cross-line phrases across consecutive PDF text blocks.
            const normTarget = searchText.replace(/\s+/g, ' ').trim();
            const spans = [];
            let buf = '';
            for (const item of textItems) {
              const seg = item.str.replace(/\s+/g, ' ').trim();
              if (!seg) continue;
              const start = buf ? buf.length + 1 : 0;
              if (buf) buf += ' ';
              buf += seg;
              spans.push({ item, start, end: buf.length });
            }
            let cursor = 0;
            while (normTarget && cursor < buf.length) {
              const hitIdx = buf.indexOf(normTarget, cursor);
              if (hitIdx < 0) break;
              const hitEnd = hitIdx + normTarget.length;
              const covered = spans.filter(s => s.end > hitIdx && s.start < hitEnd).map(s => s.item);
              if (covered.length) {
                matchCount += 1;
                for (const item of covered) pushItemBox(item, annotations);
                if (matchCount > 500) throw new Error('This page contains too many matching text blocks for browser annotation. Choose Server Processing.');
              }
              cursor = hitEnd;
            }
            if (!annotations.length) {
              const hasPartialMatch = textItems.some(item => item.str.includes(searchText));
              throw new Error(hasPartialMatch
                ? 'Browser mode needs the full text block exactly as it appears. This phrase spans only part of a block; choose Server Processing to annotate it precisely.'
                : `The text “${searchText.slice(0, 80)}” was not found on page ${pageNumber}. No changes were made.`);
            }
          }
          if (!isCurrent()) return null;
          const { output } = await window.PaperplanePdfRuntime.transformLocalPdf('annotate', [file], { annotations });
          if (!isCurrent()) return null;
          return { output, matchCount };
        } finally {
          page.cleanup();
        }
      } finally {
        await Promise.race([
          Promise.resolve(loadingTask.destroy()).catch(() => {}),
          new Promise(resolve => setTimeout(resolve, 600)),
        ]);
      }
    };
    const annotated = await withBrowserTimeout(
      runAnnotateBrowser(),
      15000,
      'Browser annotation timed out after 15 seconds. Choose Server Processing to annotate this PDF.'
    );
    if (!annotated || !isCurrent()) return;
    const blob = annotated.output instanceof Blob ? annotated.output : new Blob([annotated.output], { type: 'application/pdf' });
    showLocalResult({
      output_name: `${file.name.replace(/\.pdf$/i, '')}_annotated.pdf`, output_size: blob.size,
      status: 'completed', local_processing: true,
      warning: `Added ${annotated.matchCount} searchable ${annotType} annotation${annotated.matchCount === 1 ? '' : 's'} on this device. Highlighted text is preserved and remains searchable.`
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'compare') {
    if (selectedFiles.length !== 2) throw new Error('Compare requires exactly two PDF files.');
    const runCompareBrowser = async () => {
      const left = await extractSelectablePdfLines(selectedFiles[0], isCurrent, localProgress, 0);
      if (!left || !isCurrent()) return null;
      const right = await extractSelectablePdfLines(selectedFiles[1], isCurrent, localProgress, 1);
      if (!right || !isCurrent()) return null;
      if ((!left.join('').trim() && !right.join('').trim())) {
        throw new Error('No selectable text was found in either PDF. Run OCR first or choose Server Processing.');
      }
      if (left.length + right.length > 20_000) {
        throw new Error('Browser comparison supports up to 20,000 combined text lines. Choose Server Processing for larger files.');
      }
      const edits = diffPdfTextLines(left, right);
      const differences = edits.filter(edit => edit.type !== ' ');
      const verdict = differences.length === 0
        ? 'Verdict: Files are identical in selectable text — no differences found.'
        : `Verdict: ${differences.length} selectable-text differences found.`;
      const safeName = name => name.replace(/\.pdf$/i, '').replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_');
      const output = [
        verdict,
        '',
        'Selectable text comparison',
        `File A: ${selectedFiles[0].name}`,
        `File B: ${selectedFiles[1].name}`,
        'Scope: selectable PDF text only; page layout, images, and scanned text are not compared.',
        '',
        ...(differences.length ? differences.map(edit => `${edit.type}${edit.text}`) : ['No text differences found.']),
        '',
      ].join('\n');
      return { output, safeName };
    };
    const compared = await withBrowserTimeout(
      runCompareBrowser(),
      15000,
      'Browser PDF comparison timed out after 15 seconds. Choose Server Processing to compare these files.'
    );
    if (!compared || !isCurrent()) return;
    const blob = new Blob([compared.output], { type: 'text/plain;charset=utf-8' });
    showLocalResult({
      output_name: `${compared.safeName(selectedFiles[0].name)}_vs_${compared.safeName(selectedFiles[1].name)}_compare.txt`,
      output_size: blob.size,
      status: 'completed',
      local_processing: true,
      warning: 'Compared selectable text locally. Page layout, images, and scanned text were not compared.',
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'pdf_to_markdown') {
    const file = selectedFiles[0];
    if (!file) throw new Error('Select a PDF to convert to Markdown.');
    const extracted = await extractPdfMarkdown(file, isCurrent, localProgress);
    if (extracted === null || !isCurrent()) return;
    const { markdown, unsupportedGlyphCount } = extracted;
    const blob = new Blob([markdown], { type: 'text/markdown;charset=utf-8' });
    showLocalResult({
      output_name: (file.name.replace(/\.pdf$/i, '') || 'document') + '_markdown.md',
      output_size: blob.size,
      status: 'completed',
      local_processing: true,
      warning: `${unsupportedGlyphCount ? `${unsupportedGlyphCount} math/custom-font glyphs were replaced with “[math/custom glyph]” because their original character could not be decoded. ` : ''}Basic browser Markdown preserves selectable text and basic headings/lists; tables, math layout, and scanned text are not reconstructed.`,
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'pdf_to_word') {
    const file = selectedFiles[0];
    if (!file) throw new Error('Select a PDF to convert to Word.');
    const extracted = await extractPdfMarkdown(file, isCurrent, localProgress);
    if (extracted === null || !isCurrent()) return;
    const { markdown, unsupportedGlyphCount } = extracted;
    const blob = buildTextOnlyDocx(markdown);
    showLocalResult({
      output_name: (file.name.replace(/\.pdf$/i, '') || 'document') + '_word.docx',
      output_size: blob.size,
      status: 'completed',
      local_processing: true,
      warning: `${unsupportedGlyphCount ? `${unsupportedGlyphCount} math/custom-font glyphs were replaced with “[math/custom glyph]” because their original character could not be decoded. ` : ''}Created a text-first editable DOCX locally. Page boundaries are retained; images, exact layout, and table structure are not. Use Server Processing for supported table/layout reconstruction.`,
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  if (state.operation === 'pdf_to_text') {
    const file = selectedFiles[0];
    const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
    const loadingTask = pdfjsLib.getDocument({
      data: await file.arrayBuffer(),
      isEvalSupported: false,
    });
    let extractedText;
    try {
      const pdf = await loadingTask.promise;
      const pages = [];
      for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber++) {
        if (!isCurrent()) return;
        const page = await pdf.getPage(pageNumber);
        const content = await page.getTextContent();
        const pageText = content.items
          .filter(item => typeof item.str === 'string')
          .map(item => item.str + (item.hasEOL ? '\n' : ' '))
          .join('')
          .replace(/[ \t]+\n/g, '\n')
          .replace(/\n{3,}/g, '\n\n')
          .trim();
        if (pageText) pages.push(`Page ${pageNumber}\n${pageText}`);
        localProgress(2, Math.round((pageNumber / pdf.numPages) * 90),
          `Extracting text from page ${pageNumber} of ${pdf.numPages}…`);
      }
      if (!pages.length) {
        throw new Error('No selectable text was found. Run OCR first, then extract text.');
      }
      extractedText = pages.join('\n\n');
    } finally {
      await loadingTask.destroy();
    }
    const blob = new Blob([extractedText], { type: 'text/plain;charset=utf-8' });
    const outputName = file.name.replace(/\.pdf$/i, '') + '_text.txt';
    showLocalResult({
      output_name: outputName,
      output_size: blob.size,
      status: 'completed',
      local_processing: true,
    }, URL.createObjectURL(blob), { blob });
    return;
  }

  const operation = state.operation;
  const options = {
    pages: $('#pages')?.value.trim() || '',
    splitMode: $('#split_mode')?.value,
    degrees: Number($('#degrees')?.value || 90),
    fields: operation === 'forms' ? ($('#fields')?.value || '').trim() : undefined,
  };
  if (operation === 'watermark') {
    const watermarkImage = $('#watermark_image_file')?.files?.[0] || null;
    options.text = $('#text')?.value || '';
    options.opacity = Number($('#opacity')?.value || 0.2);
    options.markColor = $('#mark_color')?.value || '#243b53';
    options.markBackground = $('#mark_background')?.value || 'unknown';
    if (watermarkImage) {
      const supported = ['image/png', 'image/jpeg'].includes(watermarkImage.type)
        || /\.(png|jpe?g)$/i.test(watermarkImage.name);
      if (!supported) throw new Error('Browser image watermarks support PNG and JPEG. Choose Server Processing for this image format.');
      options.watermarkImageSelected = true;
      options.watermarkImageType = watermarkImage.type || (/\.png$/i.test(watermarkImage.name) ? 'image/png' : 'image/jpeg');
    }
  }
  if (operation === 'page_numbers') {
    options.position = $('#position')?.value || 'Footer center';
    options.format = $('#format')?.value || 'Page {n} of {total}';
    options.startNumber = Number($('#start_number')?.value || 1);
    options.startPage = Number($('#start_page')?.value || 1);
    options.markColor = $('#mark_color')?.value || '#243b53';
    options.markBackground = $('#mark_background')?.value || 'unknown';
  }
  if (operation === 'crop') {
    for (const side of ['left', 'top', 'right', 'bottom']) options[side] = Number($(`#${side}`)?.value || 0);
  }
  if (operation === 'edit') {
    options.text = $('#text')?.value || '';
    options.page = Number($('#page')?.value || 1);
    options.x = Number($('#x')?.value || 72);
    options.y = Number($('#y')?.value || 72);
  }
  if (operation === 'metadata') {
    for (const key of ['title', 'author', 'subject']) {
      const input = $(`#${key}`);
      if (!input) continue;
      const value = input.value || '';
      if (value || input.dataset.userEdited === 'true') options[key] = value;
    }
  }
  const workerFiles = operation === 'watermark' && $('#watermark_image_file')?.files?.length
    ? [selectedFiles[0], $('#watermark_image_file').files[0]] : selectedFiles;
  options.originalFilename = selectedFiles[0]?.name || '';
  const { filename, output, output_metadata } = await window.PaperplanePdfRuntime.transformLocalPdf(operation, workerFiles, options);
  if (!isCurrent()) return;
  const blob = output instanceof Blob ? output : new Blob([output], { type: 'application/pdf' });
  showLocalResult({
    output_name: filename,
    output_size: blob.size,
    status: 'completed',
    local_processing: true,
    output_metadata,
  }, URL.createObjectURL(blob), { blob });
}

function downloadBlob(bytes, filename, mimeType) {
  const blob = new Blob([bytes], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  // The browser may begin the download after click() returns.
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  showToast(`Downloaded ${filename} processed locally!`);
}

// ----------------------------------------------------------------------
// AI Document Intelligence Studio & Structured Extraction Controller
// ----------------------------------------------------------------------

let currentExtractionData = null;
let executiveBriefAvailable = null;
let summaryRequestController = null;
let summaryRequestTimedOut = false;
let extractionRequestController = null;
let extractionRequestTimedOut = false;

function setExecutiveBriefAvailability(available) {
  executiveBriefAvailable = typeof available === 'boolean' ? available : null;
  const button = $('#trigger-summary-btn');
  const summaryBox = $('#summary-display');
  if (button) button.disabled = executiveBriefAvailable === false;
  if (!summaryBox) return;

  if (executiveBriefAvailable === false) {
    summaryBox.textContent = 'Executive Brief is unavailable because AI analysis is not configured for this workspace. Ask the site administrator to configure AI, then reload this page.';
  } else if (summaryBox.textContent.includes('AI analysis is not configured for this workspace')) {
    summaryBox.textContent = 'Summary will appear here after generation...';
  }
}

async function checkExecutiveBriefAvailability() {
  try {
    const capability = await safeFetch('/api/ai/capabilities');
    const disabledByKillSwitch = capability.executive_brief_available === false && capability.reason === 'ai_service_disabled';
    setExecutiveBriefAvailability(disabledByKillSwitch ? false : null);
  } catch {
    // Keep the action available if the capability check itself is temporarily unavailable;
    // the operation endpoint will return the specific actionable service error.
    setExecutiveBriefAvailability(null);
  }
}

function getAiChatPlaceholder() {
  const file = state.files.find(item => item?.name?.toLowerCase().endsWith('.pdf'));
  if (window.matchMedia('(max-width: 480px)').matches) {
    return file ? 'Ask about this PDF…' : 'Ask anything…';
  }
  return file ? `Ask a question about ${file.name}...` : 'Ask a general question or about your PDF...';
}

function captureAiWorkspaceScroll() {
  return {
    windowTop: window.scrollY || document.documentElement.scrollTop || 0,
    mainTop: document.querySelector('.main-area')?.scrollTop || 0
  };
}

function restoreAiWorkspaceScroll(position) {
  if (!position) return;
  const restore = () => {
    const main = document.querySelector('.main-area');
    if (main && main.scrollTop !== position.mainTop) main.scrollTo({ top: position.mainTop, behavior: 'auto' });
    const windowTop = window.scrollY || document.documentElement.scrollTop || 0;
    if (windowTop !== position.windowTop) window.scrollTo({ top: position.windowTop, behavior: 'auto' });
  };
  requestAnimationFrame(() => requestAnimationFrame(restore));
  // Native file pickers and async PDF metadata can trigger scroll anchoring
  // after the first layout frame. Reapply once the browser has settled.
  window.setTimeout(restore, 120);
}

window.addEventListener('resize', () => {
  const input = $('#chat-input');
  if (input) input.placeholder = getAiChatPlaceholder();
}, { passive: true });

function updateAiDocBar() {
  const uploadZone = $('#ai-upload-zone');
  const activeBar = $('#ai-active-doc-bar');
  const emptyState = $('#ai-empty-state');
  const inlineUploadButton = $('#ai-upload-inline-btn');
  const docName = $('#ai-doc-name');
  const docMeta = $('#ai-doc-meta');
  const pageContext = $('#ai-doc-page-context');
  const chatInput = $('#chat-input');
  const chatBtn = $('#chat-send-btn');
  const extractBtn = $('#trigger-extract-btn');
  const summaryBtn = $('#trigger-summary-btn');

  if (state.files.length && state.files[0].name.toLowerCase().endsWith('.pdf')) {
    const file = state.files[0];
    if (uploadZone) uploadZone.hidden = true;
    if (activeBar) activeBar.hidden = false;
    if (emptyState) emptyState.hidden = true;
    if (inlineUploadButton) inlineUploadButton.hidden = true;
    if ($('#ai-restored-resume-btn')) $('#ai-restored-resume-btn').hidden = true;
    if (docName) docName.textContent = file.name;
    if (docMeta) docMeta.textContent = `${formatBytes(file.size)} • PDF Document`;
    if (pageContext) {
      pageContext.textContent = `Page context: ${Math.max(1, Number(state.aiContextPage) || 1)}`;
      pageContext.hidden = false;
    }
    if (docMeta) {
      window.PaperplanePdfRuntime.ensurePdfJs()
        .then(pdfjsLib => file.arrayBuffer().then(buffer => pdfjsLib.getDocument({ data: buffer, isEvalSupported: false }).promise))
        .then(async pdf => {
          try {
            if (state.files[0] === file) {
              const studioFile = state.studio.srcFile;
              const studioPages = studioFile && studioFile.name === file.name
                ? Number(state.studio.totalCount)
                : 0;
              const studioHasDifferentPageCount = Number.isInteger(studioPages)
                && studioPages > 0
                && studioPages !== pdf.numPages;
              docMeta.textContent = studioHasDifferentPageCount
                ? `${formatBytes(file.size)} • AI copy: ${pdf.numPages} pages · Studio copy: ${studioPages} pages`
                : `${formatBytes(file.size)} • ${pdf.numPages} pages`;
            }
          } finally {
            await pdf.destroy();
          }
        })
        .catch(() => { /* The chat upload still reports a readable user-facing status. */ });
    }
    if (chatInput) {
      chatInput.disabled = false;
      chatInput.placeholder = getAiChatPlaceholder();
    }
    if (chatBtn) chatBtn.disabled = false;
    if (extractBtn) extractBtn.disabled = false;
    if (summaryBtn) summaryBtn.disabled = executiveBriefAvailable === false;
    ensureAiDocumentGreeting(file);
  } else {
    const hadStaleGreeting = state.aiConversation.some(message => message.kind === 'document-greeting');
    if (hadStaleGreeting) {
      state.aiConversation = state.aiConversation.filter(message => message.kind !== 'document-greeting');
      persistAiConversation();
    }
    if (uploadZone) uploadZone.hidden = false;
    if (activeBar) activeBar.hidden = true;
    if (pageContext) pageContext.hidden = true;
    if (emptyState) emptyState.hidden = state.aiConversation.length > 0;
    if (inlineUploadButton) inlineUploadButton.hidden = false;
    if (chatInput) {
      chatInput.disabled = false;
      chatInput.placeholder = getAiChatPlaceholder();
    }
    if (chatBtn) chatBtn.disabled = false;
    if (extractBtn) extractBtn.disabled = false;
    if (summaryBtn) summaryBtn.disabled = executiveBriefAvailable === false;
  }
}

function ensureAiDocumentGreeting(file) {
  if (!file) return;
  const fileKey = `${file.name || 'document.pdf'}:${file.size || 0}:${file.lastModified || 0}`;
  if (state.aiConversation.some(message => message.kind === 'document-greeting' && message.file_key === fileKey)) return;
  state.aiConversation = state.aiConversation.filter(message => message.kind !== 'document-greeting');
  state.aiConversation.push({
    role: 'assistant',
    kind: 'document-greeting',
    file_key: fileKey,
    text: 'Your PDF is ready. Ask about its content and I’ll include page citations.',
    suggestions: [
      'What is this document about?',
      'What are the key dates and amounts?',
      'What word is written on page two?'
    ]
  });
  persistAiConversation();
  renderAiConversation(state.aiConversation);
}

function updateStudioAiHandoffButton() {
  const button = $('#studio-open-ai-btn');
  if (button) button.disabled = !(state.studio.srcFile && state.studio.pdfDoc);
}

function samePdfFile(first, second) {
  return first === second || Boolean(
    first && second && first.name === second.name && first.size === second.size && first.lastModified === second.lastModified
  );
}

function persistAiPdfLocally(file, warningMessage = 'This browser could not save the PDF locally. Download any results you want to keep.') {
  if (!file || !('indexedDB' in window)) return Promise.resolve(false);
  return writeLocalWork('ai-pdf', localPdfRecord(file)).catch(async error => {
    if (isQuotaStorageError(error)) {
      console.info('Skipped oversized/closed AI PDF local cache:', error?.name || error?.message);
      return false;
    }
    const existing = await readLocalWork('ai-pdf').catch(() => null);
    if (existing && existing.name === file.name) {
      return true;
    }
    console.warn('Paperplane could not save the AI PDF locally:', error);
    showToast(warningMessage, 'warning', 7000);
    return false;
  });
}

async function openStudioDocumentInAiDocs() {
  const file = state.studio.srcFile;
  if (!file || !state.studio.pdfDoc) {
    showToast('Open a PDF in Studio before sending it to AI Docs.', 'info');
    return;
  }
  await restoreAiWorkspace();
  const prevAiFile = state.files.find(item => item instanceof Blob);
  if (!samePdfFile(prevAiFile, file)) {
    resetAiSessionStateForDocument({ clearPdf: false });
    await removeLocalWork('ai-conversation').catch(() => {});
  }
  state.files = [file];
  state.filesOrigin = 'ai';
  state.aiContextPage = Math.max(1, Number(state.studio.currentPage) || 1);
  persistAiPdfLocally(file, 'The PDF is open in AI Docs, but this browser could not save its local copy.');
  rememberLocalWork(file.name, 'ai');
  renderAiConversation(state.aiConversation);
  updateAiDocBar();
  switchWorkspaceView('ai');
  showToast(`Opened ${file.name} in AI Docs at page ${state.aiContextPage}.`, 'success');
}

async function openAiDocumentInStudio() {
  const file = state.files.find(item => item instanceof File && item.name.toLowerCase().endsWith('.pdf'));
  if (!file) {
    showToast('Choose a PDF in AI Docs before opening Studio.', 'info');
    return;
  }

  const studioHasDoc = Boolean(state.studio.pdfDoc && state.studio.srcFile);
  const isSameDocument = samePdfFile(file, state.studio.srcFile)
    || (studioHasDoc && state.studio.srcFile?.name === file.name && Number(state.studio.srcFile?.size) === Number(file.size) && state.studio.totalCount > 0);
  let targetPage = Math.max(1, Number(state.aiContextPage) || 1);

  if (!isSameDocument) {
    if (!await confirmReplacingStudioDocument()) return;
    switchWorkspaceView('studio', 'privacy', true, false, true);
    const loaded = await loadDocumentIntoStudio(file, { initialPage: targetPage });
    if (!loaded) return;
  } else {
    switchWorkspaceView('studio');
  }

  targetPage = Math.min(targetPage, Math.max(1, Number(state.studio.totalCount) || targetPage));
  await jumpToStudioPage(targetPage);
  requestAnimationFrame(() => {
    window.PaperplaneEditor?.canvas?.syncSize?.();
    window.PaperplaneEditor?.canvas?.redraw?.();
  });
}

$('#ai-open-studio-btn')?.addEventListener('click', () => openAiDocumentInStudio());

// AI Studio File Input & Dropzone Wiring
const aiFileInput = $('#ai-file-input');
const aiUploadBtn = $('#ai-upload-btn');
const aiInlineUploadBtn = $('#ai-upload-inline-btn');
const aiBrowseTrigger = $('#ai-browse-trigger');
const aiUploadZone = $('#ai-upload-zone');
const aiChangeDocBtn = $('#ai-change-doc-btn');
const aiClearDocBtn = $('#ai-clear-doc-btn');

const openAiDocumentPicker = () => {
  const input = $('#ai-file-input');
  if (!input) return;
  input.value = '';
  input.click();
};
if (aiUploadBtn) aiUploadBtn.onclick = (e) => { e.stopPropagation(); openAiDocumentPicker(); };
if (aiInlineUploadBtn) aiInlineUploadBtn.onclick = openAiDocumentPicker;
if (aiBrowseTrigger) aiBrowseTrigger.onclick = openAiDocumentPicker;
if (aiChangeDocBtn) aiChangeDocBtn.onclick = openAiDocumentPicker;

function resetAiSessionStateForDocument({ clearPdf = false } = {}) {
  activeAIChatController?.abort();
  summaryRequestController?.abort();
  extractionRequestController?.abort();
  state.aiContextPage = 1;
  state.aiConversation = [];
  currentSummaryText = '';
  const summaryDisplay = $('#summary-display');
  if (summaryDisplay) summaryDisplay.textContent = 'Summary will appear here after generation...';
  const summaryModeBadge = $('#summary-mode-badge');
  if (summaryModeBadge) summaryModeBadge.textContent = 'Summary';
  const sumActions = $('#summary-actions-bar');
  if (sumActions) sumActions.hidden = true;
  const restoredBanner = $('#ai-restored-banner');
  if (restoredBanner) restoredBanner.hidden = true;
  if (clearPdf) state.files = [];
  fetch('/api/ai/session-kb/clear', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
}

if (aiClearDocBtn) {
  aiClearDocBtn.onclick = async () => {
    aiWorkspaceEpoch += 1;
    aiWorkspaceRestored = true;
    const scrollPosition = captureAiWorkspaceScroll();
    resetAiSessionStateForDocument({ clearPdf: true });
    await removeLocalWork('ai-pdf', 'ai-conversation').catch(error => console.warn('Could not clear AI work locally:', error));
    clearLocalWorkMarkerIfEmpty();
    updateAiDocBar();
    renderAiConversation([]);
    restoreAiWorkspaceScroll(scrollPosition);
    showToast('Document cleared from AI workspace', 'info');
  };
}

$('#ai-restored-clear-btn')?.addEventListener('click', () => {
  aiClearDocBtn?.click();
});

if (aiFileInput) {
  aiFileInput.onchange = async (e) => {
    if (e.target.files?.length) {
      const scrollPosition = captureAiWorkspaceScroll();
      const file = e.target.files[0];
      if (!await waitForInitialAuth()) return;
      aiWorkspaceEpoch += 1;
      aiWorkspaceRestored = true;
      if (!file.name.toLowerCase().endsWith('.pdf')) {
        showToast('Please select a valid PDF file.', 'warning');
        return;
      }
      resetAiSessionStateForDocument({ clearPdf: false });
      state.files = [file];
      state.filesOrigin = 'ai';
      await removeLocalWork('ai-conversation').catch(error => console.warn('Could not clear prior AI chat locally:', error));
      persistAiPdfLocally(file);
      rememberLocalWork(file.name, 'ai');
      renderAiConversation([]);
      updateAiDocBar();
      restoreAiWorkspaceScroll(scrollPosition);
      aiFileInput.value = '';
    }
  };
}

if (aiUploadZone) {
  aiUploadZone.ondragover = (e) => {
    e.preventDefault();
    aiUploadZone.style.borderColor = 'var(--accent)';
  };
  aiUploadZone.ondragleave = () => {
    aiUploadZone.style.borderColor = '';
  };
  aiUploadZone.ondrop = async (e) => {
    e.preventDefault();
    aiUploadZone.style.borderColor = '';
    if (e.dataTransfer?.files?.length) {
      const scrollPosition = captureAiWorkspaceScroll();
      const file = e.dataTransfer.files[0];
      if (!await waitForInitialAuth()) return;
      aiWorkspaceEpoch += 1;
      aiWorkspaceRestored = true;
      if (!file.name.toLowerCase().endsWith('.pdf')) {
        showToast('Please drop a valid PDF file.', 'warning');
        return;
      }
      resetAiSessionStateForDocument({ clearPdf: false });
      state.files = [file];
      state.filesOrigin = 'ai';
      await removeLocalWork('ai-conversation').catch(error => console.warn('Could not clear prior AI chat locally:', error));
      persistAiPdfLocally(file);
      rememberLocalWork(file.name, 'ai');
      renderAiConversation([]);
      updateAiDocBar();
      restoreAiWorkspaceScroll(scrollPosition);
    }
  };
}

// AI Test Connection
const testConnBtn = $('#ai-test-connection-btn');
if (testConnBtn) testConnBtn.hidden = new URLSearchParams(window.location.search).get('debug') !== '1';
if (testConnBtn) {
  testConnBtn.onclick = async () => {
    const statusEl = $('#ai-connection-status');
    testConnBtn.disabled = true;
    testConnBtn.textContent = 'Testing...';
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.className = 'ai-connection-status pending';
      statusEl.textContent = 'Checking AI service…';
    }
    try {
      const res = await safeFetch('/api/ai/test-connection');
      if (res.status === 'connected' || res.status === 'inference_succeeded') {
        const message = res.message || 'Short AI connection check passed. Full PDF workflows can still fail or time out.';
        if (statusEl) { statusEl.className = 'ai-connection-status'; statusEl.textContent = message; }
        showToast(message, 'success', 7000);
      } else if (res.status === 'configuration_missing') {
        if (statusEl) { statusEl.className = 'ai-connection-status error'; statusEl.textContent = 'AI provider is not configured'; }
        showToast('AI provider is not configured', 'warning', 6000);
      } else {
        const message = res.message || 'AI request failed, please try again';
        if (statusEl) { statusEl.className = 'ai-connection-status error'; statusEl.textContent = message; }
        showToast(message, 'error', 6000);
      }
    } catch (err) {
      const message = err.message || 'AI request failed, please try again';
      if (statusEl) { statusEl.className = 'ai-connection-status error'; statusEl.textContent = message; }
      showToast(message, 'error', 6000);
    } finally {
      testConnBtn.disabled = false;
      testConnBtn.textContent = 'Test AI Connection';
    }
  };
}

// AI Chat Clear
const chatClearBtn = $('#ai-chat-clear-btn');
if (chatClearBtn) {
  chatClearBtn.onclick = async () => {
    activeAIChatController?.abort();
    state.aiConversation = [];
    renderAiConversation([]);
    updateAiDocBar();
    await removeLocalWork('ai-conversation').catch(error => console.warn('Could not clear AI chat locally:', error));
    fetch('/api/ai/session-kb/clear', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
    clearLocalWorkMarkerIfEmpty();
    showToast('Conversation cleared', 'info');
  };
}

$('#ai-clear-work-btn')?.addEventListener('click', async () => {
  aiWorkspaceEpoch += 1;
  aiWorkspaceRestored = true;
  resetAiSessionStateForDocument({ clearPdf: true });
  await removeLocalWork('ai-pdf', 'ai-conversation').catch(error => console.warn('Could not clear AI work locally:', error));
  renderAiConversation([]);
  updateAiDocBar();
  clearLocalWorkMarkerIfEmpty();
  showToast('Saved PDF and chat history cleared from this browser', 'success');
});

// AI chat streams real provider deltas and server-reported work stages.
let activeAIChatController = null;
const chatStopBtn = $('#chat-stop-btn');
chatStopBtn?.addEventListener('click', () => activeAIChatController?.abort());

function safeAiErrorMessage(error) {
  const raw = String(error?.message || 'AI request failed. Please try again.').trim();
  if (/\b(?:HTTP\s*(?:429|500|502|503)|rate[- ]?limit|too many requests|busy|service returned http)\b/i.test(raw)) {
    return 'The AI is busy, try again in a minute.';
  }
  if (/api[_ -]?key|authorization|bearer\s|https?:\/\/|bluesminds|gemini|openai|anthropic|nvidia|gpt[-_]/i.test(raw)) {
    return 'Paperplane AI could not complete this request. Please try again or contact support.';
  }
  return raw.slice(0, 240);
}

function questionRequiresPdf(question) {
  const asksAboutSource = /\b(?:this|that|my|your|uploaded|attached|older|current)\s+(?:pdf|document|file|paper|notes?|invoice|resume|report|contract)\b|\b(?:from|in|inside|on)\s+(?:the\s+)?(?:pdf|document|file|upload|attachment)\b|\baccording\s+to\s+(?:the|this|my)\b|\bpage\s+\d+\b/i.test(question);
  const asksForSourceAnalysis = /\b(?:summari[sz]e|summary|extract|find|identify|quote|cite|search|look\s+for|keywords?)\b.*\b(?:pdf|document|file|paper|notes?|uploaded|attached)\b|\b(?:pdf|document|file|paper|notes?)\b.*\b(?:keyword|summari[sz]e|summary|extract|page|citation|quote)\b|\b(?:keyword|summari[sz]e|summary|extract|find|identify|quote|cite)\b.*\b(?:from|in|inside|of|within)\b.*\b(?:pdf|document|file|paper|notes?)\b/i.test(question);
  return asksAboutSource || asksForSourceAnalysis;
}

$('#chat-form').onsubmit = async e => {
  e.preventDefault();
  const input = $('#chat-input');
  const question = input.value.trim();
  if (!question) return;

  const msgs = $('#chat-messages');
  const emptyState = $('#ai-empty-state');
  if (emptyState) emptyState.hidden = true;
  const userBubble = document.createElement('div');
  userBubble.className = 'chat-bubble user';
  userBubble.innerHTML = `<strong>You:</strong> ${escapeHtml(question)}`;
  msgs.appendChild(userBubble);
  input.value = '';
  if (!state.files.length && questionRequiresPdf(question)) {
    const guidance = document.createElement('div');
    guidance.className = 'chat-bubble ai ai-document-required';
    guidance.innerHTML = '<strong>Paperplane AI:</strong><p>Upload PDF to chat and ask questions about a document. General questions work without a PDF.</p>';
    msgs.appendChild(guidance);
    state.aiConversation.push({ role: 'user', text: question });
    state.aiConversation.push({ role: 'assistant', kind: 'document-required', text: 'Upload PDF to chat and ask questions about a document. General questions work without a PDF.' });
    persistAiConversation();
    updateAiDocBar();
    msgs.scrollTop = msgs.scrollHeight;
    return;
  }
  const answerBubble = document.createElement('div');
  answerBubble.className = 'chat-bubble ai ai-stream-bubble';
  answerBubble.innerHTML = '<strong>Paperplane AI:</strong><div class="ai-stage-line" aria-live="polite"><span class="ai-stage-dots">•••</span><span>Thinking…</span></div><ol class="ai-stage-timeline" aria-label="AI work stages"><li data-ai-stage="thinking">Thinking</li><li data-ai-stage="extracting">Extracting</li><li data-ai-stage="analysing">Analysing</li><li data-ai-stage="searching">Searching</li><li data-ai-stage="generating">Generating</li></ol><div class="chat-markdown ai-stream-text"></div><div class="ai-response-mode" hidden></div><div class="chat-citation-tags"></div>';
  msgs.appendChild(answerBubble);
  const stageNode = answerBubble.querySelector('.ai-stage-line span:last-child');
  const stageDots = answerBubble.querySelector('.ai-stage-dots');
  const stageItems = [...answerBubble.querySelectorAll('[data-ai-stage]')];
  const stageKeys = { 'Thinking…': 'thinking', 'Extracting…': 'extracting', 'Analysing…': 'analysing', 'Searching…': 'searching', 'Generating…': 'generating' };
  const completedStages = new Set();
  const updateStage = value => {
    stageNode.textContent = value;
    const active = stageKeys[value];
    if (active) completedStages.add(active);
    stageItems.forEach(item => {
      const key = item.dataset.aiStage;
      const isActive = key === active;
      item.classList.toggle('is-active', isActive);
      item.classList.toggle('is-complete', completedStages.has(key) && !isActive);
      if (isActive) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    });
  };
  const textNode = answerBubble.querySelector('.ai-stream-text');
  const responseModeNode = answerBubble.querySelector('.ai-response-mode');
  const citationsNode = answerBubble.querySelector('.chat-citation-tags');
  let answerText = '';
  let responseCitations = [];
  let streamFailed = false;
  msgs.scrollTop = msgs.scrollHeight;

  const form = new FormData();
  const activeFile = state.files[0];
  if (activeFile) {
    form.append('file', activeFile);
    form.append('doc_key', `${activeFile.name || 'document.pdf'}:${activeFile.size || 0}`);
    if (state.files[0]?.name?.toLowerCase().endsWith('.pdf')) {
      writeLocalWork('ai-pdf', localPdfRecord(state.files[0])).catch(error => {
        if (!isQuotaStorageError(error)) console.warn('Could not save AI PDF locally:', error);
      });
    }
  }
  const recentHistory = (state.aiConversation || [])
    .filter(m => (m.role === 'user' || m.role === 'assistant') && m.text && !m.kind)
    .slice(-6)
    .map(m => ({ role: m.role, text: String(m.text).slice(0, 800) }));
  if (recentHistory.length) {
    form.append('history', JSON.stringify(recentHistory));
  }
  form.append('question', question);
  rememberLocalWork(activeFile?.name || 'AI chat');

  const btn = $('#chat-send-btn');
  activeAIChatController = new AbortController();
  btn.disabled = true;
  btn.textContent = 'Ask';
  input.disabled = true;
  if (chatStopBtn) chatStopBtn.hidden = false;

  try {
    const response = await fetch('/api/ai/chat/stream', { method: 'POST', headers: withExpectedUserHeaders('/api/ai/chat/stream', {}), body: form, signal: activeAIChatController.signal, credentials: 'same-origin' });
    if (!response.ok || !response.body) {
      let message = 'AI request failed, please try again';
      try {
        const body = await response.json();
        const detailObj = body && typeof body.detail === 'object' ? body.detail : null;
        const detailText = typeof body?.detail === 'string' ? body.detail : (detailObj?.message || '');
        if (response.status === 402 || detailObj?.code === 'TIER_LIMIT_REACHED') {
          message = detailText || 'Daily operation limit reached (10/10 on Free tier). Sign in or upgrade for more daily capacity.';
          if (typeof openUpgradeModal === 'function') openUpgradeModal(message);
        } else if (/not configured/i.test(detailText)) {
          message = 'AI provider is not configured';
        } else if (detailText) {
          message = detailText;
        }
      } catch { /* retain plain fallback */ }
      throw new Error(message);
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = '';
    let completed = false;
    while (!completed) {
      const { value, done } = await reader.read();
      pending += decoder.decode(value || new Uint8Array(), { stream: !done });
      const frames = pending.split(/\r?\n\r?\n/);
      pending = frames.pop() || '';
      for (const frame of frames) {
        const eventName = frame.match(/^event:\s*(.+)$/m)?.[1]?.trim();
        const dataLine = frame.match(/^data:\s*(.+)$/m)?.[1];
        if (!dataLine) continue;
        let payload;
        try { payload = JSON.parse(dataLine); } catch { continue; }
        if (eventName === 'stage') updateStage(payload.stage);
        if (eventName === 'token') {
          answerText += payload.text || '';
          textNode.textContent = answerText;
        }
        if (eventName === 'replace') {
          answerText = payload.text || '';
          textNode.textContent = answerText;
        }
        if (eventName === 'done') {
          responseCitations = uniqueAiCitationPages(payload.citations);
          if (payload.mode === 'local_extraction' && responseModeNode) {
            responseModeNode.hidden = false;
            responseModeNode.textContent = 'Local document extract · AI provider is disabled';
          }
          updateStage('Complete');
          stageItems.forEach(item => {
            if (completedStages.has(item.dataset.aiStage)) item.classList.add('is-complete');
            item.classList.remove('is-active');
            item.removeAttribute('aria-current');
          });
          textNode.innerHTML = renderMarkdown(answerText);
          const inlineCitationPages = new Set([...textNode.querySelectorAll('[data-ai-page]')]
            .map(citation => Number(citation.dataset.aiPage))
            .filter(page => Number.isInteger(page) && page > 0));
          citationsNode.innerHTML = responseCitations
            .filter(page => !inlineCitationPages.has(page))
            .map(aiPageCitationTag)
            .join('');
          completed = true;
        }
        if (eventName === 'error') throw new Error(/not configured/i.test(payload.message || '') ? 'AI provider is not configured' : (payload.message || 'AI request failed, please try again'));
      }
      if (done) completed = true;
      msgs.scrollTop = msgs.scrollHeight;
    }
  } catch (err) {
    const errMsg = safeAiErrorMessage(err);
    if (err.name === 'AbortError') {
      stageNode.textContent = 'Stopped';
      stageDots?.remove();
    } else {
      activeAIChatController?.abort();
      streamFailed = true;
      stageNode.textContent = 'Connection interrupted';
      stageDots?.remove();
      const failure = document.createElement('div');
      failure.className = 'ai-chat-error';
      failure.innerHTML = `${escapeHtml(errMsg)} <button type="button" class="ai-chat-retry">Retry</button>`;
      failure.querySelector('.ai-chat-retry').onclick = () => {
        userBubble.remove();
        failure.remove();
        answerBubble.remove();
        input.value = question;
        $('#chat-form').requestSubmit();
      };
      answerBubble.appendChild(failure);
    }
  } finally {
    activeAIChatController = null;
    btn.disabled = false;
    btn.textContent = 'Ask';
    input.disabled = false;
    if (chatStopBtn) chatStopBtn.hidden = true;
    if (!streamFailed && stageNode.textContent === 'Complete') stageDots?.remove();
    if (!streamFailed && stageNode.textContent === 'Complete') {
      addAiConversationTurn(question, answerText, responseCitations);
      await refreshQuotaUsage();
    } else if (streamFailed) {
      void syncCrossTabQuota({ force: true });
    }
    msgs.scrollTop = msgs.scrollHeight;
  }
};

// Executive Summarizer
async function generateExecutiveBrief() {
  if (summaryRequestController) return;
  if (executiveBriefAvailable === false) {
    setExecutiveBriefAvailability(false);
    return;
  }
  if (!state.files.length) {
    showToast('Please upload or select a PDF document first.', 'warning');
    aiFileInput?.click();
    return;
  }
  const btn = $('#trigger-summary-btn');
  const summaryBox = $('#summary-display');
  const actionsBar = $('#summary-actions-bar');
  const progress = $('#summary-progress');
  const progressText = $('#summary-progress-text');
  const cancelButton = $('#summary-cancel-btn');
  const requestFile = state.files[0];
  const controller = new AbortController();
  summaryRequestController = controller;
  summaryRequestTimedOut = false;
  const timeout = window.setTimeout(() => {
    summaryRequestTimedOut = true;
    controller.abort();
    }, 900000);
  currentSummaryText = '';
  const summaryModeBadge = $('#summary-mode-badge');
  if (summaryModeBadge) summaryModeBadge.textContent = 'Generating';
  btn.disabled = true;
  btn.textContent = 'Generating brief…';
  if (cancelButton) cancelButton.hidden = false;
  summaryBox.textContent = 'The executive brief will appear here when processing finishes.';
  if (progressText) progressText.textContent = 'Uploading PDF for executive brief synthesis…';
  if (progress) progress.hidden = false;
  if (actionsBar) actionsBar.hidden = true;

  try {
    const res = await submitAsyncAiJob('summarize', requestFile, {}, controller.signal, job => {
      if (progressText) {
        const pct = Number.isFinite(Number(job.progress)) && Number(job.progress) > 0 ? ` (${Math.round(Number(job.progress))}%)` : '';
        progressText.textContent = `${job.progress_message || 'Generating executive brief from this PDF…'}${pct}`;
      }
    });
    currentSummaryText = res.summary || '';
    if (!currentSummaryText.trim()) throw new Error('Paperplane AI returned an empty executive brief. Please retry.');
    const summaryMode = getSummaryModeLabel(currentSummaryText, res.summary_mode);
    if (summaryModeBadge) summaryModeBadge.textContent = summaryMode.label;
    const offlineBanner = summaryMode.label === 'Offline Analysis'
      ? '<p class="ai-summary-offline-note" role="status">Showing offline extractive highlights because live AI synthesis did not finish in time. Click Generate Executive Brief to retry live synthesis.</p>'
      : '';
    summaryBox.innerHTML = `${offlineBanner}${renderMarkdown(currentSummaryText)}${summaryCitationHtml(res.citations)}`;
    if (actionsBar) actionsBar.hidden = false;
    await checkAuthStatus();
    if (summaryMode.label === 'Offline Analysis') {
      showToast('Showing offline extractive highlights because live AI synthesis did not finish in time. Click Generate Executive Brief to retry.', 'warning', 6000);
    } else {
      showToast('Executive brief generated successfully!', 'success');
    }
  } catch (err) {
    if (controller.signal.aborted && state.files[0] !== requestFile) return;
    void syncCrossTabQuota({ force: true });
    const errMsg = controller.signal.aborted
      ? summaryRequestTimedOut
        ? 'The AI provider timed out. No executive brief was created; retry later.'
        : 'Executive brief cancelled. No output was created.'
      : safeAiErrorMessage(err);
    if (summaryModeBadge) summaryModeBadge.textContent = 'Mode Unreported';
    summaryBox.innerHTML = `<div class="ai-summary-error" role="alert">${escapeHtml(errMsg)} <button type="button" id="summary-retry-btn" class="btn-secondary-action">Retry</button></div>`;
    $('#summary-retry-btn')?.addEventListener('click', generateExecutiveBrief, { once: true });
    if (actionsBar) actionsBar.hidden = true;
    if (controller.signal.aborted && !summaryRequestTimedOut) showToast(errMsg, 'info', 5000);
  } finally {
    window.clearTimeout(timeout);
    if (summaryRequestController === controller) summaryRequestController = null;
    if (progress) progress.hidden = true;
    if (cancelButton) cancelButton.hidden = true;
    btn.disabled = false;
    btn.textContent = 'Generate Executive Brief';
  }
}

$('#trigger-summary-btn').onclick = generateExecutiveBrief;
$('#summary-cancel-btn')?.addEventListener('click', () => summaryRequestController?.abort());

const copySummaryBtn = $('#copy-summary-btn');
if (copySummaryBtn) {
  copySummaryBtn.onclick = async () => {
    const text = currentSummaryText || $('#summary-display').textContent;
    if (text) {
      await navigator.clipboard.writeText(text);
      showToast('Executive brief copied to clipboard!', 'success');
    }
  };
}

const downloadSummaryTxtBtn = $('#download-summary-txt-btn');
if (downloadSummaryTxtBtn) {
  downloadSummaryTxtBtn.onclick = () => {
    const text = currentSummaryText || $('#summary-display').textContent;
    if (!text) return;
    const docName = (state.files[0]?.name || 'document').replace(/\.[^/.]+$/, '');
    downloadTextFile(text, `${docName}_executive_brief.txt`);
    showToast('Downloaded executive brief as TXT', 'success');
  };
}

const downloadSummaryPdfBtn = $('#download-summary-pdf-btn');
if (downloadSummaryPdfBtn) {
  downloadSummaryPdfBtn.onclick = async () => {
    const text = currentSummaryText || $('#summary-display').textContent;
    if (!text) return;
    const docName = (state.files[0]?.name || 'document').replace(/\.[^/.]+$/, '');
    await downloadSummaryPdf(text, `${docName}_executive_brief.pdf`);
  };
}

// ----------------------------------------------------------------------
// Smart Metadata Extraction Results Experience
// ----------------------------------------------------------------------

function renderExtractionResultsModal(data) {
  currentExtractionData = data;
  const modal = $('#extraction-results-modal');
  if (!modal) return;

  const docType = (data.document_type || 'general').toLowerCase();
  const fileName = state.files[0]?.name || 'document.pdf';

  // Header badges & titles
  const badgeEl = $('#extraction-doc-type-badge');
  if (badgeEl) badgeEl.textContent = docType.toUpperCase();
  const titleEl = $('#extraction-modal-title');
  if (titleEl) {
    titleEl.textContent = docType === 'invoice'
      ? 'Invoice Extraction Results'
      : (docType === 'resume' ? 'Resume Extraction Results' : 'Document Metadata Results');
  }
  const subEl = $('#extraction-modal-subtitle');
  if (subEl) {
    subEl.textContent = `File: ${fileName} • ${data.total_pages} Page${data.total_pages === 1 ? '' : 's'} • Structured extraction`;
  }

  // Reset tab selection to Structured View
  $('#ext-tab-structured')?.classList.add('active');
  $('#ext-tab-json')?.classList.remove('active');
  const structView = $('#ext-view-structured');
  const jsonView = $('#ext-view-json');
  if (structView) structView.hidden = false;
  if (jsonView) jsonView.hidden = true;

  // Warnings alert box
  const warnBox = $('#extraction-warnings-box');
  const warnList = $('#extraction-warnings-list');
  if (data.warnings && data.warnings.length > 0) {
    if (warnBox) warnBox.hidden = false;
    if (warnList) warnList.innerHTML = data.warnings.map(w => `<div>• ${escapeHtml(w)}</div>`).join('');
  } else {
    if (warnBox) warnBox.hidden = true;
    if (warnList) warnList.replaceChildren();
  }

  // Key Fields Grid
  const grid = $('#extraction-fields-grid');
  if (grid) {
    grid.replaceChildren();

    if (docType === 'invoice') {
      const inv = data.invoice_data || {};
      const currencyCode = typeof inv.currency === 'string' ? inv.currency.trim() : '';
      const cur = currencyCode ? ` (${currencyCode})` : ' (currency not identified)';
      const formatExtractedAmount = value => {
        if (value == null || value === '') return null;
        return currencyCode ? `${currencyCode} ${value}` : String(value);
      };
      const fields = [
        { label: `Total Amount${cur}`, val: formatExtractedAmount(inv.total_amount), highlight: true },
        { label: 'Invoice #', val: inv.invoice_number },
        { label: 'Invoice Date', val: inv.invoice_date },
        { label: 'Due Date', val: inv.due_date },
        { label: `Subtotal${currencyCode ? ` (${currencyCode})` : ''}`, val: formatExtractedAmount(inv.subtotal) },
        { label: `Tax Amount${currencyCode ? ` (${currencyCode})` : ''}`, val: formatExtractedAmount(inv.tax_amount) },
        { label: 'Vendor / Issuer', val: inv.vendor },
        { label: 'Customer / Bill To', val: inv.customer },
        { label: 'Payment Terms', val: inv.payment_terms }
      ];

      fields.forEach(f => {
        const card = document.createElement('div');
        card.className = 'extraction-field-card';
        const isNull = !f.val;
        const displayVal = isNull ? '—' : escapeHtml(String(f.val));
        const valClass = `extraction-field-value ${isNull ? 'null-val' : ''} ${f.highlight && !isNull ? 'highlight-val' : ''}`;
        card.innerHTML = `
          <span class="extraction-field-label">${escapeHtml(f.label)}</span>
          <span class="${valClass}">${displayVal}</span>
        `;
        grid.appendChild(card);
      });

      // Line Items Section
      const lineItemsSection = $('#extraction-line-items-section');
      if (lineItemsSection) lineItemsSection.hidden = false;
      const items = inv.line_items || [];
      const countBadge = $('#extraction-items-count');
      const tbody = $('#extraction-items-tbody');
      const tableWrap = $('#extraction-items-table');
      const emptyState = $('#extraction-items-empty');

      if (countBadge) countBadge.textContent = `${items.length} item${items.length === 1 ? '' : 's'}`;
      if (tbody) tbody.replaceChildren();

      if (items.length > 0) {
        if (tableWrap) tableWrap.hidden = false;
        if (emptyState) emptyState.hidden = true;
        items.forEach((item, idx) => {
          const tr = document.createElement('tr');
          tr.innerHTML = `
            <td style="color: var(--text-muted); font-size: 11px;">${idx + 1}</td>
            <td><strong>${escapeHtml(item.description || 'Item')}</strong></td>
            <td style="text-align: right;">${escapeHtml(item.quantity != null ? String(item.quantity) : '1')}</td>
            <td style="text-align: right;">${item.unit_price != null ? escapeHtml(formatExtractedAmount(item.unit_price) || '-') : '-'}</td>
            <td style="text-align: right; font-weight: 700;">${item.amount != null ? escapeHtml(formatExtractedAmount(item.amount) || '-') : '-'}</td>
          `;
          tbody?.appendChild(tr);
        });
      } else {
        if (tableWrap) tableWrap.hidden = true;
        if (emptyState) emptyState.hidden = false;
      }

    } else if (docType === 'resume') {
      const res_data = data.resume_data || {};
      const fields = [
        { label: 'Candidate Name', val: res_data.candidate_name, highlight: true },
        { label: 'Headline / Role', val: res_data.headline_or_title },
        { label: 'Matched Skills Count', val: res_data.skills?.length ? `${res_data.skills.length} skills matched` : null },
        { label: 'Summary', val: res_data.summary }
      ];

      fields.forEach(f => {
        const card = document.createElement('div');
        card.className = 'extraction-field-card';
        const isNull = !f.val;
        const displayVal = isNull ? '—' : escapeHtml(String(f.val));
        const valClass = `extraction-field-value ${isNull ? 'null-val' : ''} ${f.highlight && !isNull ? 'highlight-val' : ''}`;
        card.innerHTML = `
          <span class="extraction-field-label">${escapeHtml(f.label)}</span>
          <span class="${valClass}">${displayVal}</span>
        `;
        grid.appendChild(card);
      });

      const lineItemsSection = $('#extraction-line-items-section');
      if (lineItemsSection) lineItemsSection.hidden = true;

    } else {
      // General Document
      const gen = data.general_data || {};
      const fields = [
        { label: 'Document Title', val: gen.title, highlight: true },
        ...(gen.document_date ? [{ label: 'Document Date', val: gen.document_date }] : []),
        { label: 'Detected Topics Count', val: gen.detected_topics?.length ? `${gen.detected_topics.length} topic${gen.detected_topics.length === 1 ? '' : 's'}` : null }
      ];

      fields.forEach(f => {
        const card = document.createElement('div');
        card.className = 'extraction-field-card';
        const isNull = !f.val;
        const displayVal = isNull ? '—' : escapeHtml(String(f.val));
        const valClass = `extraction-field-value ${isNull ? 'null-val' : ''} ${f.highlight && !isNull ? 'highlight-val' : ''}`;
        card.innerHTML = `
          <span class="extraction-field-label">${escapeHtml(f.label)}</span>
          <span class="${valClass}">${displayVal}</span>
        `;
        grid.appendChild(card);
      });

      const lineItemsSection = $('#extraction-line-items-section');
      if (lineItemsSection) lineItemsSection.hidden = true;
    }
  }

  // Contacts
  const contactsContainer = $('#extraction-contacts-container');
  if (contactsContainer) {
    contactsContainer.replaceChildren();
    const emails = data.contact?.emails || [];
    const phones = data.contact?.phones || [];
    if (emails.length === 0 && phones.length === 0) {
      contactsContainer.innerHTML = '<span style="color: var(--text-muted); font-style: italic;">No contact details found</span>';
    } else {
      emails.forEach(em => {
        contactsContainer.innerHTML += `<span class="extraction-pill">${escapeHtml(em)}</span>`;
      });
      phones.forEach(ph => {
        contactsContainer.innerHTML += `<span class="extraction-pill">${escapeHtml(ph)}</span>`;
      });
    }
  }

  // Source pages
  const sourcePagesContainer = $('#extraction-source-pages');
  if (sourcePagesContainer) {
    const sp = data.source_pages || [1];
    sourcePagesContainer.innerHTML = sp.map(p => `<span class="extraction-pill">Page ${escapeHtml(String(p))}</span>`).join('');
  }

  // Developer JSON view
  const jsonCodeEl = $('#extraction-json-code');
  if (jsonCodeEl) {
    jsonCodeEl.textContent = JSON.stringify(data, null, 2);
  }

  modal.hidden = false;
}

$('#trigger-extract-btn').onclick = async () => {
  if (!state.files.length) {
    showToast('Please upload or select a PDF document first.', 'warning');
    aiFileInput?.click();
    return;
  }
  if (extractionRequestController) return;
  const btn = $('#trigger-extract-btn');
  const status = $('#extract-runtime-status');
  const cancelButton = $('#extract-cancel-btn');
  const requestFile = state.files[0];
  const controller = new AbortController();
  extractionRequestController = controller;
  extractionRequestTimedOut = false;
  const timeout = window.setTimeout(() => {
    extractionRequestTimedOut = true;
    controller.abort();
  }, 115000);
  btn.disabled = true;
  btn.textContent = 'Extracting…';
  if (status) {
    status.hidden = false;
    status.textContent = 'Extracting fields from this PDF · waiting for the AI service response. Live percentage is not available.';
  }
  if (cancelButton) cancelButton.hidden = false;

  const form = new FormData();
  form.append('file', state.files[0]);
  const docTypeVal = $('#ai-extract-type-select')?.value || 'auto';
  form.append('doc_type', docTypeVal);

  try {
    const res = await safeFetch('/api/ai/extract', { method: 'POST', body: form, signal: controller.signal });
    if (state.files[0] !== requestFile) return;
    renderExtractionResultsModal(res.data);
    if (status) status.textContent = 'Extraction complete. Review the fields, source pages, and JSON view in the results window.';
    showToast('Structured extraction completed successfully!', 'success');
  } catch (err) {
    if (controller.signal.aborted && state.files[0] !== requestFile) return;
    const message = controller.signal.aborted
      ? extractionRequestTimedOut
        ? 'Extraction timed out. No result was created; try a shorter PDF or retry later.'
        : 'Extraction cancelled. No result was created.'
      : safeAiErrorMessage(err);
    if (status) {
      status.hidden = false;
      status.textContent = message;
    }
    showToast(message, controller.signal.aborted && !extractionRequestTimedOut ? 'info' : 'error');
  } finally {
    window.clearTimeout(timeout);
    if (extractionRequestController === controller) extractionRequestController = null;
    if (cancelButton) cancelButton.hidden = true;
    btn.disabled = false;
    btn.textContent = 'Extract Structured Entities';
  }
};

$('#extract-cancel-btn')?.addEventListener('click', () => extractionRequestController?.abort());

// Extraction Modal Controls & Tab Switching
const extModal = $('#extraction-results-modal');
const extCloseBtn = $('#extraction-modal-close-btn');
const extDoneBtn = $('#extraction-modal-done-btn');
if (extCloseBtn) extCloseBtn.onclick = () => { if (extModal) extModal.hidden = true; };
if (extDoneBtn) extDoneBtn.onclick = () => { if (extModal) extModal.hidden = true; };

const extTabStructured = $('#ext-tab-structured');
const extTabJson = $('#ext-tab-json');
const extViewStructured = $('#ext-view-structured');
const extViewJson = $('#ext-view-json');

if (extTabStructured) {
  extTabStructured.onclick = () => {
    extTabStructured.classList.add('active');
    extTabJson?.classList.remove('active');
    if (extViewStructured) extViewStructured.hidden = false;
    if (extViewJson) extViewJson.hidden = true;
  };
}

if (extTabJson) {
  extTabJson.onclick = () => {
    extTabJson.classList.add('active');
    extTabStructured?.classList.remove('active');
    if (extViewJson) extViewJson.hidden = false;
    if (extViewStructured) extViewStructured.hidden = true;
  };
}

function copyExtractionJson() {
  if (!currentExtractionData) return;
  const jsonStr = JSON.stringify(currentExtractionData, null, 2);
  navigator.clipboard.writeText(jsonStr);
  showToast('Canonical JSON copied to clipboard!', 'success');
}

const copyJsonBtn = $('#extraction-copy-json-btn');
const copyJsonTabBtn = $('#extraction-copy-json-tab-btn');
if (copyJsonBtn) copyJsonBtn.onclick = copyExtractionJson;
if (copyJsonTabBtn) copyJsonTabBtn.onclick = copyExtractionJson;

const exportJsonBtn = $('#extraction-export-json-btn');
if (exportJsonBtn) {
  exportJsonBtn.onclick = () => {
    if (!currentExtractionData) return;
    const jsonStr = JSON.stringify(currentExtractionData, null, 2);
    const blob = new Blob([jsonStr], { type: 'application/json;charset=utf-8' });
    const docName = (state.files[0]?.name || 'document').replace(/\.[^/.]+$/, '');
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${docName}_extracted.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast('Exported structured JSON file', 'success');
  };
}

const exportCsvBtn = $('#extraction-export-csv-btn');
if (exportCsvBtn) {
  exportCsvBtn.onclick = () => {
    if (!currentExtractionData) return;
    const csvStr = currentExtractionData.csv_export || '';
    if (!csvStr) {
      showToast('No tabular data available for CSV export', 'warning');
      return;
    }
    const blob = new Blob([csvStr], { type: 'text/csv;charset=utf-8' });
    const docName = (state.files[0]?.name || 'document').replace(/\.[^/.]+$/, '');
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${docName}_extracted.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast('Exported CSV file', 'success');
  };
}

// ----------------------------------------------------------------------
// Developer API Keys Modal Controller
// ----------------------------------------------------------------------

async function loadApiKeys() {
  const list = $('#api-keys-list');
  if (!list) return;
  list.innerHTML = 'Loading keys…';
  try {
    const data = await safeFetch('/api/developer/keys');
    if (!data.keys || !data.keys.length) {
      list.innerHTML = '<div style="color: var(--text-muted); font-size: 13px; padding: 10px;">No active API keys found. Generate one below.</div>';
      return;
    }
    list.innerHTML = data.keys.map(k => `
      <div class="file-row-card">
        <div>
          <strong>${escapeHtml(k.name)}</strong> · <code style="font-family: var(--font-mono); font-size: 11px;">${escapeHtml(k.key_prefix)}</code>
          <small style="display: block; color: var(--text-muted);">Created: ${new Date(k.created_at * 1000).toLocaleDateString()}</small>
        </div>
        <button class="delete-file-btn" data-revoke-key="${escapeHtml(k.id)}" title="Revoke API Key"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<div class="result-card error">${escapeHtml(err.message)}</div>`;
  }
}

window.revokeKey = async keyId => {
  if (!confirm('Are you sure you want to revoke this API key?')) return;
  try {
    await safeFetch(`/api/developer/keys/${keyId}`, { method: 'DELETE' });
    loadSettingsApiKeys();
    if ($('#api-keys-list')) loadApiKeys();
    showToast('API key revoked.', 'info');
  } catch (err) {
    showToast(err.message, 'error');
  }
};

if ($('#create-key-form')) {
  $('#create-key-form').onsubmit = async e => {
  e.preventDefault();
  const name = $('#new-key-name').value.trim();
  const form = new FormData();
  form.append('name', name);
  try {
    const data = await safeFetch('/api/developer/keys', { method: 'POST', body: form });
    $('#new-key-alert').innerHTML = `
      <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px;">
        <strong>API Key Generated:</strong>
        <button type="button" class="btn-primary-action" style="padding: 4px 10px; font-size: 11px;" data-copy-value="${escapeHtml(data.api_key)}"> Copy Key</button>
      </div>
      <code style="display: block; background: #fff; padding: 8px 12px; margin: 8px 0; border: 1px solid var(--border-light); border-radius: 6px; font-weight: bold; word-break: break-all; font-family: var(--font-mono); cursor: pointer;" data-copy-value="${escapeHtml(data.api_key)}" title="Click to copy">${escapeHtml(data.api_key)}</code>
      <small style="color: var(--text-muted);">Click key to copy. It cannot be shown again.</small>
    `;
    $('#new-key-alert').hidden = false;
    $('#new-key-name').value = '';
    loadApiKeys();
    showToast('New API key generated!', 'success');
  } catch (err) {
    showToast(err.message, 'error');
  }
  };
}

window.copyToClipboard = text => {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text);
  } else {
    const input = document.createElement('textarea');
    input.value = text;
    document.body.appendChild(input);
    input.select();
    document.execCommand('copy');
    input.remove();
  }
  showToast('API key copied to clipboard! ');
};

// ----------------------------------------------------------------------
// Cloud Import Modal Controller
// ----------------------------------------------------------------------

let cloudModalOpener = null;
function cloudModalFocusableElements() {
  return [...$('#cloud-modal').querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])')]
    .filter(element => !element.hidden && element.getClientRects().length > 0);
}

function closeCloudModal() {
  const modal = $('#cloud-modal');
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  const opener = cloudModalOpener;
  cloudModalOpener = null;
  if (opener?.isConnected && !opener.closest('[hidden]')) opener.focus();
}

function openCloudModal(event) {
  if (event && !event.isTrusted) return;
  cloudModalOpener = event?.currentTarget || document.activeElement;
  const modal = $('#cloud-modal');
  modal.hidden = false;
  $('#cloud-url').value = '';
  $('#cloud-url').focus();
  $('#cloud-error').hidden = true;
}

if ($('#topbar-cloud-btn')) $('#topbar-cloud-btn').onclick = openCloudModal;
if ($('#cloud-drop-btn')) $('#cloud-drop-btn').onclick = event => {
  event.stopPropagation();
  openCloudModal(event);
};
if ($('#close-cloud-modal')) $('#close-cloud-modal').onclick = closeCloudModal;

// Close modals when clicking backdrop
$$('.modal-backdrop').forEach(modal => {
  modal.onclick = e => {
    if (e.target === modal) {
      if (modal.id === 'cloud-modal') closeCloudModal();
      else if (modal.id === 'settings-modal') closeSettingsModal();
      else if (modal.id === 'command-modal') closeCommandPalette();
      else if (modal.id === 'upgrade-modal' && typeof closeUpgradeModal === 'function') closeUpgradeModal();
      else modal.hidden = true;
    }
  };
});
$('#cloud-modal')?.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    event.preventDefault();
    closeCloudModal();
    return;
  }
  if (event.key !== 'Tab') return;
  const focusable = cloudModalFocusableElements();
  if (!focusable.length) {
    event.preventDefault();
    $('#cloud-modal .modal-card').focus();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && (document.activeElement === first || !$('#cloud-modal').contains(document.activeElement))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (document.activeElement === last || !$('#cloud-modal').contains(document.activeElement))) {
    event.preventDefault();
    first.focus();
  }
});
if ($('#command-modal')) {
  $('#command-modal').onclick = e => {
    if (e.target === $('#command-modal')) $('#command-modal').hidden = true;
  };
}

// ----------------------------------------------------------------------
// Auth Modal Controller & Social Auth
// ----------------------------------------------------------------------

let authMode = 'login';
function openAuthModal(msgOrMode = '', requestedMode = null) {
  pendingAuth = null;
  let msg = '';
  if (msgOrMode === 'login' || msgOrMode === 'register') {
    authMode = msgOrMode;
  } else {
    msg = msgOrMode || '';
    if (requestedMode === 'login' || requestedMode === 'register') {
      authMode = requestedMode;
    }
  }

  dismissTransientToasts();
  const modal = $('#auth-modal');
  if (modal) modal.hidden = false;

  const otpPane = $('#auth-otp-pane');
  if (otpPane) otpPane.hidden = true;
  const otpStatus = $('#auth-otp-status');
  if (otpStatus) { otpStatus.hidden = true; otpStatus.textContent = ''; }
  const forgotPane = $('#auth-forgot-pane');
  if (forgotPane) forgotPane.hidden = true;
  const authForm = $('#auth-form');
  if (authForm) {
    authForm.hidden = false;
    authForm.noValidate = true;
  }
  const submitBtn = $('#auth-submit-btn');
  if (submitBtn) submitBtn.disabled = false;
  const authTabs = $('#auth-tabs');
  if (authTabs) authTabs.hidden = false;
  const authDivider = $('#auth-divider');
  if (authDivider) authDivider.hidden = false;
  const googleBtn = $('#google-auth-btn');
  if (googleBtn) {
    googleBtn.hidden = false;
    googleBtn.style.display = 'flex';
  }
  const gisContainer = $('#google-gis-container');
  if (gisContainer) gisContainer.hidden = false;

  if (authMode === 'register') {
    $('#tab-register')?.classList.add('active');
    $('#tab-login')?.classList.remove('active');
    $('#auth-modal-title').textContent = 'Create an Account';
    $('#auth-submit-btn').innerHTML = 'Create Account <span>→</span>';
    if ($('#auth-confirm-password-row')) $('#auth-confirm-password-row').hidden = false;
    if ($('#auth-forgot-row')) $('#auth-forgot-row').hidden = true;
  } else {
    $('#tab-login')?.classList.add('active');
    $('#tab-register')?.classList.remove('active');
    $('#auth-modal-title').textContent = 'Sign In to Paperplane';
    $('#auth-submit-btn').innerHTML = 'Sign In <span>→</span>';
    if ($('#auth-confirm-password-row')) $('#auth-confirm-password-row').hidden = true;
    if ($('#auth-forgot-row')) $('#auth-forgot-row').hidden = false;
  }

  const errEl = $('#auth-error');
  if (errEl) {
    if (msg) {
      errEl.textContent = msg;
      errEl.hidden = false;
    } else {
      errEl.textContent = '';
      errEl.hidden = true;
    }
  }
  void initGoogleAuth({ loadSdk: true }).catch(() => {});
}

function setAuthMode(mode) {
  if (mode === 'register') $('#tab-register')?.click();
  else $('#tab-login')?.click();
}

$('#close-auth-modal').onclick = () => {
  $('#auth-modal').hidden = true;
  const otpPane = $('#auth-otp-pane');
  if (otpPane) otpPane.hidden = true;
  const authForm = $('#auth-form');
  if (authForm) authForm.hidden = false;
  const errEl = $('#auth-error');
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = '';
  }
};

$('#tab-login').onclick = () => {
  authMode = 'login';
  $('#tab-login').classList.add('active');
  $('#tab-register').classList.remove('active');
  $('#auth-modal-title').textContent = 'Sign In to Paperplane';
  $('#auth-submit-btn').innerHTML = 'Sign In <span>→</span>';
  if ($('#auth-confirm-password-row')) $('#auth-confirm-password-row').hidden = true;
  if ($('#auth-forgot-row')) $('#auth-forgot-row').hidden = false;
  const otpPane = $('#auth-otp-pane');
  if (otpPane) otpPane.hidden = true;
  const authForm = $('#auth-form');
  if (authForm) authForm.hidden = false;
  const errEl = $('#auth-error');
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = '';
  }
};

$('#tab-register').onclick = () => {
  authMode = 'register';
  $('#tab-register').classList.add('active');
  $('#tab-login').classList.remove('active');
  $('#auth-modal-title').textContent = 'Create an Account';
  $('#auth-submit-btn').innerHTML = 'Create Account <span>→</span>';
  if ($('#auth-confirm-password-row')) $('#auth-confirm-password-row').hidden = false;
  if ($('#auth-forgot-row')) $('#auth-forgot-row').hidden = true;
  const otpPane = $('#auth-otp-pane');
  if (otpPane) otpPane.hidden = true;
  const authForm = $('#auth-form');
  if (authForm) authForm.hidden = false;
  const errEl = $('#auth-error');
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = '';
  }
};

if ($('#topbar-signin-btn')) {
  $('#topbar-signin-btn').onclick = () => {
    openAuthModal('', 'login');
    setAuthMode('login');
  };
}
if ($('#topbar-register-btn')) {
  $('#topbar-register-btn').onclick = () => {
    openAuthModal('', 'register');
    setAuthMode('register');
  };
}
if ($('#topbar-user-profile-btn')) {
  $('#topbar-user-profile-btn').onclick = () => openSettingsModal('account');
}

// Password Show / Hide Eye Toggle
const pwToggleBtn = $('#password-toggle-btn');
const pwInput = $('#auth-password');
if (pwToggleBtn && pwInput) {
  pwToggleBtn.onclick = () => {
    const isPassword = pwInput.type === 'password';
    pwInput.type = isPassword ? 'text' : 'password';
    pwToggleBtn.title = isPassword ? 'Hide password' : 'Show password';
  };
}

const confirmToggleBtn = $('#confirm-password-toggle-btn');
const confirmInput = $('#auth-confirm-password');
if (confirmToggleBtn && confirmInput) {
  confirmToggleBtn.onclick = () => {
    const isPassword = confirmInput.type === 'password';
    confirmInput.type = isPassword ? 'text' : 'password';
    confirmToggleBtn.title = isPassword ? 'Hide password' : 'Show password';
  };
}

// ----------------------------------------------------------------------
// Two-Factor & Confirmation OTP State
// ----------------------------------------------------------------------
let pendingAuth = null;
let otpTimerInterval = null;

function startOtpCountdown(seconds = 60, { syncErrorCountdown = false } = {}) {
  if (otpTimerInterval) clearInterval(otpTimerInterval);
  let remaining = Math.max(0, Math.ceil(Number(seconds) || 0));
  const countdownEl = $('#otp-countdown');
  const timerTextEl = $('#otp-timer-text');
  const resendBtn = $('#btn-resend-otp');
  const otpErrorEl = $('#auth-otp-error');

  const syncCountdownUi = () => {
    if (countdownEl) countdownEl.textContent = remaining;
    if (timerTextEl) timerTextEl.style.display = remaining > 0 ? '' : 'none';
    if (resendBtn) resendBtn.style.display = remaining > 0 ? 'none' : '';
    if (syncErrorCountdown && otpErrorEl && !otpErrorEl.hidden) {
      if (remaining > 0) {
        otpErrorEl.textContent = `Please wait ${remaining} second${remaining === 1 ? '' : 's'} before requesting a new code.`;
      } else {
        otpErrorEl.hidden = true;
        otpErrorEl.textContent = '';
      }
    }
  };
  syncCountdownUi();
  if (remaining <= 0) return;

  otpTimerInterval = setInterval(() => {
    remaining -= 1;
    syncCountdownUi();
    if (remaining <= 0) {
      clearInterval(otpTimerInterval);
      otpTimerInterval = null;
    }
  }, 1000);
}

function showOtpView(email, purpose, cooldownSeconds = 60) {
  pendingAuth = { email, purpose };
  $('#auth-form').hidden = true;
  $('#auth-tabs').hidden = true;
  $('#auth-divider').hidden = true;
  const googleBtn = $('#google-auth-btn');
  if (googleBtn) googleBtn.hidden = true;
  $('#google-gis-container').hidden = true;

  $('#auth-otp-pane').hidden = false;
  $('#auth-modal-title').textContent = purpose === 'signup' ? 'Confirm Your Account' : 'Two-Factor Verification';
  $('#auth-otp-email-display').textContent = email;
  $('#auth-otp-code').value = '';
  $('#auth-otp-error').hidden = true;
  const otpStatus = $('#auth-otp-status');
  if (otpStatus) { otpStatus.hidden = true; otpStatus.textContent = ''; }
  $('#auth-otp-submit-btn').innerHTML = purpose === 'signup' ? 'Verify & Activate Account <span>→</span>' : 'Verify & Sign In <span>→</span>';
  startOtpCountdown(Number(cooldownSeconds) || 60);
  setTimeout(() => $('#auth-otp-code')?.focus(), 50);
}

const otpInputEl = $('#auth-otp-code');
if (otpInputEl) {
  otpInputEl.addEventListener('input', () => {
    const cleaned = String(otpInputEl.value || '').replace(/\D+/g, '').slice(0, 6);
    if (otpInputEl.value !== cleaned) otpInputEl.value = cleaned;
  });
}

// Official Google Identity Services (GIS) & Social Authentication
let googleAuthConfig = null;
let googleAuthConfigPromise = null;
let googleAuthInitPromise = null;
let googleAuthInitialized = false;
let googleCodeClient = null;
const GOOGLE_IDENTITY_SDK_URL = 'https://accounts.google.com/gsi/client';

async function getGoogleAuthConfig() {
  if (googleAuthConfig) return googleAuthConfig;
  if (!googleAuthConfigPromise) {
    googleAuthConfigPromise = safeFetch('/api/auth/config').then(config => {
      googleAuthConfig = config;
      return config;
    }).finally(() => { googleAuthConfigPromise = null; });
  }
  return googleAuthConfigPromise;
}

function renderGoogleFallbackButton() {
  const gisContainer = $('#google-gis-container');
  if (!gisContainer || !window.google?.accounts?.id?.renderButton) return false;
  gisContainer.hidden = false;
  gisContainer.style.display = 'flex';
  gisContainer.style.justifyContent = 'center';
  gisContainer.style.marginBottom = '10px';
  if (!gisContainer.hasChildNodes()) {
    window.google.accounts.id.renderButton(gisContainer, {
      theme: document.body.classList.contains('dark-mode') ? 'filled_black' : 'outline',
      size: 'large',
      width: Math.min(340, Math.max(220, gisContainer.parentElement?.clientWidth ? gisContainer.parentElement.clientWidth - 48 : 300)),
      text: 'continue_with',
    });
  }
  return true;
}

async function completeGoogleAuthPayload(payload) {
  const errEl = $('#auth-error');
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = '';
  }
  const btn = $('#google-auth-btn');
  if (btn) btn.disabled = true;
  try {
    const data = await safeFetch('/api/auth/google', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (data.status === 'success' || data.user_id) {
      $('#auth-modal').hidden = true;
      await checkAuthStatus({ explicitAuthTransition: true });
      broadcastAuthChange();
      showToast('Signed in with Google successfully!');
    }
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message || 'Google token verification failed.';
      errEl.hidden = false;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

function setGoogleButtonBusy(busy) {
  const btn = $('#google-auth-btn');
  const label = $('#google-btn-text');
  if (btn) btn.disabled = Boolean(busy);
  if (label) label.textContent = busy ? 'Connecting to Google…' : 'Continue with Google';
}

function handleGoogleButtonClick() {
  const errEl = $('#auth-error');
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = '';
  }
  if (googleCodeClient) {
    renderGoogleFallbackButton();
    invokeGoogleCodeClientWithPopupFallback(errEl);
    return;
  }
  void startGoogleSignIn();
}

function invokeGoogleCodeClientWithPopupFallback(errEl) {
  let popupSettled = false;
  let fallbackTimer = null;
  let blurStartedAt = 0;
  setGoogleButtonBusy(true);
  const cancelFallback = () => {
    popupSettled = true;
    if (fallbackTimer) {
      clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
    window.removeEventListener('blur', onWindowBlur);
    window.removeEventListener('pagehide', onWindowBlur);
    document.removeEventListener('visibilitychange', onVisibilityChange);
  };
  const showBlockedUi = message => {
    setGoogleButtonBusy(false);
    renderGoogleFallbackButton();
    if (errEl) {
      errEl.textContent = message;
      errEl.hidden = false;
    }
    showToast(message, 'warning', 5500);
  };
  const onWindowBlur = () => {
    blurStartedAt = Date.now();
    window.setTimeout(() => {
      if (blurStartedAt && (!document.hasFocus() || document.visibilityState === 'hidden')) {
        cancelFallback();
        setGoogleButtonBusy(false);
      }
    }, 450);
  };
  const onVisibilityChange = () => {
    if (document.hidden || document.visibilityState === 'hidden') {
      cancelFallback();
      setGoogleButtonBusy(false);
    }
  };
  window.__paperplaneGooglePopupSettled = () => {
    cancelFallback();
    setGoogleButtonBusy(false);
  };
  window.addEventListener('blur', onWindowBlur);
  window.addEventListener('pagehide', onWindowBlur, { once: true });
  document.addEventListener('visibilitychange', onVisibilityChange);
  try {
    googleCodeClient.requestCode();
    fallbackTimer = window.setTimeout(() => {
      window.removeEventListener('blur', onWindowBlur);
      window.removeEventListener('pagehide', onWindowBlur);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      setGoogleButtonBusy(false);
      const modal = $('#auth-modal');
      if (popupSettled || !modal || modal.hidden || document.visibilityState === 'hidden') return;
      showBlockedUi('Google Sign-In popup was blocked or suppressed by this browser. Use the Google button below or sign in with email.');
    }, 1500);
  } catch (error) {
    cancelFallback();
    console.warn('Google popup launch threw:', error);
    showBlockedUi('Google Sign-In popup could not open. Use the Google button below or sign in with email.');
  }
}

async function startGoogleSignIn() {
  const errEl = $('#auth-error');
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = '';
  }
  setGoogleButtonBusy(true);
  try {
    const config = await getGoogleAuthConfig();
    if (!config?.google_enabled || !config.google_client_id) {
      showToast('Google Sign-In is not configured. Please sign in with email/password.', 'info', 6000);
      return;
    }
    await initGoogleAuth({ loadSdk: true });
    if (googleCodeClient) {
      renderGoogleFallbackButton();
      invokeGoogleCodeClientWithPopupFallback(errEl);
      return;
    }
    if (window.google?.accounts?.id) {
      renderGoogleFallbackButton();
      let promptAnswered = false;
      const showPromptBlockedFallback = () => {
        if (promptAnswered) return;
        promptAnswered = true;
        renderGoogleFallbackButton();
        const modal = $('#auth-modal');
        if (modal && !modal.hidden && errEl) {
          errEl.textContent = 'Google One Tap was suppressed by this browser. Use the Google button below or sign in with email.';
          errEl.hidden = false;
        }
        showToast('Google prompt suppressed by browser. Use email or the button inside the sign-in dialog.', 'warning', 5000);
      };
      const promptFallbackTimer = window.setTimeout(showPromptBlockedFallback, 1500);
      window.google.accounts.id.prompt(notification => {
        if (notification?.isNotDisplayed?.() || notification?.isSkippedMoment?.()) {
          window.clearTimeout(promptFallbackTimer);
          showPromptBlockedFallback();
        } else if (notification?.isDismissedMoment?.()) {
          window.clearTimeout(promptFallbackTimer);
          promptAnswered = true;
        }
      });
      return;
    }
    throw new Error('Google Sign-In script loaded without account APIs.');
  } catch (error) {
    console.warn('Google Sign-In could not start:', error);
    if (errEl) {
      errEl.textContent = 'Could not load Google Sign-In (check network or third-party script blockers). You can sign in with email/password below.';
      errEl.hidden = false;
    }
    showToast('Google Sign-In is unavailable right now. Please use email/password and try again later.', 'warning', 6000);
  } finally {
    setGoogleButtonBusy(false);
  }
}

async function initGoogleAuth({ loadSdk = false } = {}) {
  const manualBtn = $('#google-auth-btn');
  if (manualBtn && !manualBtn.hasAttribute('data-bound')) {
    manualBtn.setAttribute('data-bound', 'true');
    manualBtn.onclick = handleGoogleButtonClick;
  }
  if (googleAuthInitialized) return;

  const config = await getGoogleAuthConfig();
  if (!config?.google_enabled || !config.google_client_id) {
    googleAuthInitialized = true;
    return;
  }
  if (!loadSdk) return;
  if (googleAuthInitPromise) return googleAuthInitPromise;

  googleAuthInitPromise = (async () => {
    await loadExternalSdk(GOOGLE_IDENTITY_SDK_URL, () => Boolean(window.google?.accounts?.id || window.google?.accounts?.oauth2), 8000);
    if (window.google?.accounts?.id) {
      window.google.accounts.id.initialize({
        client_id: config.google_client_id,
        callback: handleGoogleAuthCallback,
        auto_select: false,
        cancel_on_tap_outside: true,
      });
    }
    if (config.google_code_flow_enabled && window.google?.accounts?.oauth2?.initCodeClient) {
      googleCodeClient = window.google.accounts.oauth2.initCodeClient({
        client_id: config.google_client_id,
        scope: 'openid email profile',
        ux_mode: 'popup',
        callback: handleGoogleCodeCallback,
        error_callback: err => {
          window.__paperplaneGooglePopupSettled?.();
          setGoogleButtonBusy(false);
          renderGoogleFallbackButton();
          const msg = err?.type === 'popup_closed'
            ? 'Google Sign-In window was closed before completing login.'
            : 'Google Sign-In popup could not open. Use the Google button below or email sign-in.';
          const errEl = $('#auth-error');
          if (errEl) {
            errEl.textContent = msg;
            errEl.hidden = false;
          }
          showToast(msg, 'warning', 5000);
        },
      });
    }
    googleAuthInitialized = true;
  })();
  try {
    await googleAuthInitPromise;
  } catch (error) {
    console.warn('Could not initialize Google auth:', error);
    throw error;
  } finally {
    googleAuthInitPromise = null;
  }
}

async function handleGoogleAuthCallback(response) {
  window.__paperplaneGooglePopupSettled?.();
  try {
    if (!response || !response.credential) {
      $('#auth-error').textContent = 'Google authentication did not return a valid credential token.';
      $('#auth-error').hidden = false;
      return;
    }
    await completeGoogleAuthPayload({ credential: response.credential });
  } finally {
    setGoogleButtonBusy(false);
  }
}

async function handleGoogleCodeCallback(response) {
  window.__paperplaneGooglePopupSettled?.();
  try {
    if (!response || response.error || !response.code) {
      const msg = response?.error_description || response?.error || 'Google authentication was cancelled.';
      $('#auth-error').textContent = msg;
      $('#auth-error').hidden = false;
      renderGoogleFallbackButton();
      showToast(msg, 'warning', 4500);
      return;
    }
    await completeGoogleAuthPayload({ code: response.code });
  } finally {
    setGoogleButtonBusy(false);
  }
}

// Self-Service Account Deletion Handler
const deleteAccountSendOtpBtn = $('#settings-delete-send-otp-btn');
if (deleteAccountSendOtpBtn) {
  deleteAccountSendOtpBtn.onclick = async () => {
    if (!state.user?.authenticated) {
      showToast('Sign in to request an account deletion code.', 'warning');
      return;
    }
    const msgEl = $('#settings-delete-account-msg');
    if (msgEl) { msgEl.hidden = true; msgEl.textContent = ''; }
    deleteAccountSendOtpBtn.disabled = true;
    const origText = deleteAccountSendOtpBtn.textContent;
    deleteAccountSendOtpBtn.textContent = 'Sending OTP…';
    try {
      const resp = await paperplaneNativeFetch('/api/auth/request-delete-otp', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { ...withExpectedUserHeaders('/api/auth/request-delete-otp') },
      });
      const payload = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(payload.detail || 'Could not send deletion code.');
      if (msgEl) {
        msgEl.className = 'result-card success';
        msgEl.textContent = payload.message || 'Verification code sent to your email.';
        msgEl.hidden = false;
      }
      showToast(payload.message || 'Deletion verification code sent.', 'success');
    } catch (err) {
      if (msgEl) {
        msgEl.className = 'result-card error';
        msgEl.textContent = err.message || 'Could not send deletion code.';
        msgEl.hidden = false;
      }
      showToast(err.message || 'Could not send deletion code.', 'error');
    } finally {
      deleteAccountSendOtpBtn.disabled = false;
      deleteAccountSendOtpBtn.textContent = origText;
    }
  };
}

const deleteAccountBtn = $('#settings-delete-account-btn');
if (deleteAccountBtn) {
  deleteAccountBtn.onclick = async () => {
    if (!state.user?.authenticated) {
      showToast('Sign in to delete your account.', 'warning');
      return;
    }
    const confirmInput = $('#settings-delete-confirm-email');
    const passwordInput = $('#settings-delete-confirm-password');
    const otpInput = $('#settings-delete-confirm-otp');
    const msgEl = $('#settings-delete-account-msg');
    if (msgEl) { msgEl.hidden = true; msgEl.textContent = ''; }
    const typedEmail = String(confirmInput?.value || '').trim().toLowerCase();
    const typedPassword = String(passwordInput?.value || '');
    const typedOtp = String(otpInput?.value || '').replace(/\D+/g, '').slice(0, 6);
    const expectedEmail = String(state.user.email || '').trim().toLowerCase();
    if (!typedEmail || typedEmail !== expectedEmail) {
      if (msgEl) {
        msgEl.className = 'result-card error';
        msgEl.textContent = `Enter your signed-in email (${state.user.email}) to confirm permanent deletion.`;
        msgEl.hidden = false;
      }
      confirmInput?.focus();
      return;
    }
    if (!typedPassword && typedOtp.length !== 6) {
      if (msgEl) {
        msgEl.className = 'result-card error';
        msgEl.textContent = 'Enter your current password or a 6-digit email deletion code to confirm removal.';
        msgEl.hidden = false;
      }
      (passwordInput || otpInput)?.focus();
      return;
    }
    const confirmed = window.confirmAction
      ? await window.confirmAction('Permanently delete your Paperplane account, API keys, active sessions, and temporary job directories? This cannot be undone.', { confirmLabel: 'Delete Account Permanently', danger: true })
      : confirm('Permanently delete your Paperplane account? This cannot be undone.');
    if (!confirmed) return;

    deleteAccountBtn.disabled = true;
    const origText = deleteAccountBtn.textContent;
    deleteAccountBtn.textContent = 'Deleting Account…';
    try {
      const resp = await paperplaneNativeFetch('/api/auth/account', {
        method: 'DELETE',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', ...withExpectedUserHeaders('/api/auth/account') },
        body: JSON.stringify({ confirm_email: typedEmail, password: typedPassword, otp: typedOtp }),
      });
      const payload = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(payload.detail || 'Could not delete account.');
      authRequestVersion += 1;
      await clearStudioWorkspace().catch(() => {});
      clearAuthShellEmail();
      state.billing = null;
      state.dailyUsage = 0;
      if (confirmInput) confirmInput.value = '';
      if (passwordInput) passwordInput.value = '';
      if (otpInput) otpInput.value = '';
      try { localStorage.removeItem('paperplane_token'); } catch { /* ignore */ }
      await setAuthenticatedWorkspaceUser(null);
      renderAuthShell(null);
      closeSettingsModal();
      broadcastAuthChange();
      switchWorkspaceView('home');
      await checkAuthStatus({ explicitAuthTransition: true });
      showToast('Your account and temporary job files have been deleted.', 'success', 6000);
    } catch (err) {
      if (msgEl) {
        msgEl.className = 'result-card error';
        msgEl.textContent = err.message || 'Could not delete account.';
        msgEl.hidden = false;
      }
      showToast(err.message || 'Could not delete account.', 'error');
    } finally {
      deleteAccountBtn.disabled = false;
      deleteAccountBtn.textContent = origText;
    }
  };
}

// Secure Logout Handler
const signoutBtn = $('#settings-signout-btn');
if (signoutBtn) {
  signoutBtn.onclick = async () => {
    try {
      const response = await paperplaneNativeFetch('/api/auth/logout', {
        method: 'POST', credentials: 'same-origin', signal: AbortSignal.timeout(5000)
      });
      if (!response.ok && response.status !== 401) throw new Error('Logout rejected');
    } catch {
      showToast('Could not sign out. Check your connection and try again.', 'error');
      return;
    }
    authRequestVersion += 1;
    const clearedStudio = await clearStudioPdf({ silent: true });
    if (!clearedStudio) await unloadStudioPdf();
    clearAuthShellEmail();
    state.billing = null;
    state.dailyUsage = 0;
    try { localStorage.removeItem('paperplane_token'); } catch { /* Storage may be disabled. */ }
    $('#settings-change-password-form')?.reset();
    if ($('#settings-password-msg')) $('#settings-password-msg').hidden = true;
    await setAuthenticatedWorkspaceUser(null);
    renderAuthShell(null);
    closeSettingsModal();
    if (['settings', 'dashboard'].includes(state.activeView)) {
      switchWorkspaceView('desk');
    }
    broadcastAuthChange();
    await checkAuthStatus({ explicitAuthTransition: true });
    showToast('Signed out of Paperplane.');
  };
}

if ($('#auth-form')) {
  $('#auth-form').noValidate = true;
}
$('#auth-form').onsubmit = async e => {
  e.preventDefault();
  const email = $('#auth-email').value.trim();
  const password = $('#auth-password').value;
  const confirmPassword = $('#auth-confirm-password')?.value;
  $('#auth-error').hidden = true;
  $('#auth-error').textContent = '';

  if (!email || !email.includes('@')) {
    $('#auth-error').textContent = 'Enter a valid email address.';
    $('#auth-error').hidden = false;
    return;
  }
  if (!password) {
    $('#auth-error').textContent = 'Enter your password.';
    $('#auth-error').hidden = false;
    return;
  }

  if (authMode === 'register') {
    if (password !== confirmPassword) {
      $('#auth-error').textContent = 'Passwords do not match. Please re-enter.';
      $('#auth-error').hidden = false;
      return;
    }
    if (password.length < 8) {
      $('#auth-error').textContent = 'Password must be at least 8 characters.';
      $('#auth-error').hidden = false;
      return;
    }
  }

  const btn = $('#auth-submit-btn');
  btn.disabled = true;

  try {
    const formData = new FormData();
    formData.append('email', email);
    formData.append('password', password);
    formData.append('require_otp', '1');
    if (authMode === 'register' && confirmPassword) {
      formData.append('confirm_password', confirmPassword);
    }

    const endpoint = authMode === 'login' ? '/api/auth/login' : '/api/auth/register';
    const data = await safeFetch(endpoint, { method: 'POST', body: formData });

    if (data.status === 'otp_required') {
      showOtpView(data.email, data.purpose, data.resend_cooldown || 60);
      showToast(data.message || 'Verification code sent to your email.');
    } else if (data.status === 'success' || data.user_id) {
      $('#auth-modal').hidden = true;
      await checkAuthStatus({ explicitAuthTransition: true });
      broadcastAuthChange();
      showToast('Signed in successfully!');
    }
  } catch (err) {
    $('#auth-error').textContent = err.message;
    $('#auth-error').hidden = false;
  } finally {
    btn.disabled = false;
  }
};

const authOtpForm = $('#auth-otp-form');
let otpSubmitInFlight = false;
if (authOtpForm) {
  authOtpForm.onsubmit = async e => {
    e.preventDefault();
    if (!pendingAuth || otpSubmitInFlight) return;

    const code = String($('#auth-otp-code').value || '').replace(/\D+/g, '').slice(0, 6);
    if ($('#auth-otp-code')) $('#auth-otp-code').value = code;
    if (!code || code.length !== 6) {
      $('#auth-otp-error').textContent = 'Please enter the 6-digit code sent to your email.';
      $('#auth-otp-error').hidden = false;
      return;
    }

    const btn = $('#auth-otp-submit-btn');
    otpSubmitInFlight = true;
    btn.disabled = true;
    $('#auth-otp-error').hidden = true;

    try {
      const endpoint = pendingAuth.purpose === 'signup' ? '/api/auth/verify-signup-otp' : '/api/auth/verify-login-otp';
      const res = await safeFetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: pendingAuth.email, otp: code })
      });

      if (res.status === 'success' || res.user_id) {
        if (otpTimerInterval) clearInterval(otpTimerInterval);
        const wasSignup = pendingAuth.purpose === 'signup';
        pendingAuth = null;
        if ($('#auth-otp-code')) $('#auth-otp-code').value = '';
        $('#auth-modal').hidden = true;
        await checkAuthStatus({ explicitAuthTransition: true });
        broadcastAuthChange();
        showToast(wasSignup ? 'Account verified and activated!' : 'Signed in successfully!', 'success');
      }
    } catch (err) {
      const message = err.message || 'Invalid or expired verification code.';
      $('#auth-otp-error').textContent = message;
      $('#auth-otp-error').hidden = false;
    } finally {
      otpSubmitInFlight = false;
      btn.disabled = false;
    }
  };
}

const resendOtpBtn = $('#btn-resend-otp');
if (resendOtpBtn) {
  resendOtpBtn.onclick = async () => {
    if (!pendingAuth) return;
    const otpStatusEl = $('#auth-otp-status');
    const otpErrorEl = $('#auth-otp-error');
    if (otpStatusEl) { otpStatusEl.hidden = true; otpStatusEl.textContent = ''; }
    if (otpErrorEl) { otpErrorEl.hidden = true; otpErrorEl.textContent = ''; }
    resendOtpBtn.disabled = true;
    resendOtpBtn.textContent = 'Sending…';
    try {
      const res = await safeFetch('/api/auth/resend-otp', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: pendingAuth.email, purpose: pendingAuth.purpose })
      });
      const sentMsg = res.message || 'Verification code sent — check your inbox (and spam folder).';
      if (otpStatusEl) {
        otpStatusEl.textContent = sentMsg;
        otpStatusEl.hidden = false;
      }
      showToast(sentMsg, 'success');
      if ($('#auth-otp-code')) {
        $('#auth-otp-code').value = '';
        $('#auth-otp-code').focus();
      }
      startOtpCountdown(Number(res?.resend_cooldown) || 60);
    } catch (err) {
      const rawMessage = String(err.message || 'Could not resend code. Please try again later.');
      if (otpErrorEl) {
        otpErrorEl.textContent = rawMessage;
        otpErrorEl.hidden = false;
      }
      showToast(rawMessage, 'warning', 4500);
      const waitMatch = /\b(?:wait|try again in)\s+(\d+)\s+seconds?\b/i.exec(rawMessage);
      if (waitMatch) {
        startOtpCountdown(Number(waitMatch[1]), { syncErrorCountdown: true });
      }
    } finally {
      resendOtpBtn.disabled = false;
      resendOtpBtn.textContent = 'Resend Code';
    }
  };
}

const backOtpBtn = $('#auth-otp-back-btn');
if (backOtpBtn) {
  backOtpBtn.onclick = () => {
    if (otpTimerInterval) clearInterval(otpTimerInterval);
    $('#auth-otp-pane').hidden = true;
    $('#auth-form').hidden = false;
    $('#auth-tabs').hidden = false;
    $('#auth-divider').hidden = false;
    const googleBtn = $('#google-auth-btn');
    if (googleBtn) {
      googleBtn.hidden = false;
      googleBtn.style.display = 'flex';
    }
    $('#google-gis-container').hidden = false;
    $('#auth-modal-title').textContent = authMode === 'login' ? 'Sign In to Paperplane' : 'Create an Account';
  };
}

// ----------------------------------------------------------------------
// Password Reset & Recovery Controller
// ----------------------------------------------------------------------

const linkForgotPw = $('#link-forgot-password');
if (linkForgotPw) {
  linkForgotPw.onclick = () => {
    $('#auth-form').hidden = true;
    $('#auth-tabs').hidden = true;
    $('#auth-divider').hidden = true;
    const googleBtn = $('#google-auth-btn');
    if (googleBtn) googleBtn.hidden = true;
    $('#google-gis-container').hidden = true;
    $('#auth-forgot-pane').hidden = false;
    $('#auth-modal-title').textContent = 'Reset Account Password';
    const msg = $('#forgot-message');
    if (msg) msg.hidden = true;
  };
}

const backForgotBtn = $('#forgot-back-btn');
if (backForgotBtn) {
  backForgotBtn.onclick = () => {
    $('#auth-forgot-pane').hidden = true;
    $('#auth-form').hidden = false;
    $('#auth-tabs').hidden = false;
    $('#auth-divider').hidden = false;
    const googleBtn = $('#google-auth-btn');
    if (googleBtn) {
      googleBtn.hidden = false;
      googleBtn.style.display = 'flex';
    }
    $('#google-gis-container').hidden = false;
    $('#auth-modal-title').textContent = authMode === 'login' ? 'Sign In to Paperplane' : 'Create an Account';
  };
}

const forgotPwForm = $('#forgot-password-form');
if (forgotPwForm) {
  forgotPwForm.onsubmit = async e => {
    e.preventDefault();
    const email = $('#forgot-email').value.trim();
    const btn = $('#forgot-submit-btn');
    const msg = $('#forgot-message');
    if (btn.disabled) return;
    btn.disabled = true;
    msg.hidden = true;
    msg.style.display = '';

    try {
      const res = await safeFetch('/api/auth/forgot-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email })
      });
      msg.className = 'result-card success';
      msg.replaceChildren();
      const message = document.createElement('p');
      message.style.cssText = 'margin: 0; color: inherit; font-weight: 500;';
      message.textContent = typeof res.message === 'string' && res.message
        ? res.message : 'If an account exists, a password reset link has been dispatched.';
      msg.appendChild(message);
      if (res.dev_reset_url) {
        try {
          const resetUrl = new URL(String(res.dev_reset_url), window.location.href);
          const hasResetToken = resetUrl.searchParams.has('reset_token');
          if (resetUrl.origin === window.location.origin && resetUrl.pathname === '/' && hasResetToken) {
            const linkWrap = document.createElement('div');
            linkWrap.style.cssText = 'margin-top: 8px; padding-top: 8px; border-top: 1px solid rgba(255,255,255,0.1);';
            const link = document.createElement('a');
            link.href = resetUrl.href;
            link.style.cssText = 'color: var(--accent); text-decoration: underline; font-weight: 600;';
            link.textContent = '[Dev Mode] Click here to open reset password link';
            linkWrap.appendChild(link);
            msg.appendChild(linkWrap);
          }
        } catch {
          // Invalid reset-link values are omitted; the generic recovery status remains visible.
        }
      }
      msg.style.display = 'block';
      msg.hidden = false;
      msg.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      showToast(message.textContent, 'success', 6000);
    } catch (err) {
      msg.className = 'result-card error';
      msg.textContent = err.message;
      msg.style.display = 'block';
      msg.hidden = false;
    } finally {
      btn.disabled = false;
    }
  };
}

// Password Reset Modal Handlers
const closeResetModalBtn = $('#close-reset-modal');
if (closeResetModalBtn) {
  closeResetModalBtn.onclick = () => {
    $('#reset-password-modal').hidden = true;
    if (window.location.pathname.includes('/reset-password')) switchWorkspaceView('tool-desk');
  };
}

const resetPwToggle1 = $('#reset-toggle-btn-1');
const resetPwInput1 = $('#reset-new-password');
if (resetPwToggle1 && resetPwInput1) {
  resetPwToggle1.onclick = () => {
    const isPw = resetPwInput1.type === 'password';
    resetPwInput1.type = isPw ? 'text' : 'password';
  };
}

const resetPwToggle2 = $('#reset-toggle-btn-2');
const resetPwInput2 = $('#reset-confirm-password');
if (resetPwToggle2 && resetPwInput2) {
  resetPwToggle2.onclick = () => {
    const isPw = resetPwInput2.type === 'password';
    resetPwInput2.type = isPw ? 'text' : 'password';
  };
}

const resetPwForm = $('#reset-password-form');
if (resetPwForm) {
  resetPwForm.onsubmit = async e => {
    e.preventDefault();
    const token = $('#reset-token').value.trim();
    const newPassword = $('#reset-new-password').value;
    const confirmPassword = $('#reset-confirm-password').value;
    const errBox = $('#reset-error');
    errBox.hidden = true;

    if (newPassword !== confirmPassword) {
      errBox.textContent = 'Passwords do not match.';
      errBox.hidden = false;
      return;
    }
    if (newPassword.length < 8) {
      errBox.textContent = 'Password must be at least 8 characters.';
      errBox.hidden = false;
      return;
    }

    const btn = $('#reset-submit-btn');
    btn.disabled = true;

    try {
      const res = await safeFetch('/api/auth/reset-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token, new_password: newPassword })
      });
      $('#reset-password-modal').hidden = true;
      showToast(res.message || 'Password updated successfully! Please sign in.', 'success');
      openAuthModal();
    } catch (err) {
      errBox.textContent = err.message;
      errBox.hidden = false;
    } finally {
      btn.disabled = false;
    }
  };
}

function checkPasswordResetUrl() {
  const params = new URLSearchParams(window.location.search);
  const token = (params.get('token') || params.get('reset_token') || '').trim();
  const isResetRoute = window.location.pathname.includes('/reset-password') || params.has('reset');
  if (!token && !isResetRoute) return;
  const resetModal = $('#reset-password-modal');
  const tokenInput = $('#reset-token');
  const resetForm = $('#reset-password-form');
  const missingNotice = $('#reset-password-missing-token');
  const subtitle = $('#reset-password-subtitle');
  if (!resetModal) return;
  if (token) {
    if (tokenInput) tokenInput.value = token;
    if (resetForm) resetForm.hidden = false;
    if (missingNotice) missingNotice.hidden = true;
    if (subtitle) subtitle.hidden = false;
  } else {
    if (tokenInput) tokenInput.value = '';
    if (resetForm) resetForm.hidden = true;
    if (missingNotice) missingNotice.hidden = false;
    if (subtitle) subtitle.hidden = true;
  }
  resetModal.hidden = false;
}

if ($('#reset-request-link-btn')) {
  $('#reset-request-link-btn').onclick = () => {
    $('#reset-password-modal').hidden = true;
    if (window.location.pathname.includes('/reset-password')) switchWorkspaceView('tool-desk');
    openAuthModal('login');
    if ($('#auth-form')) $('#auth-form').hidden = true;
    if ($('#auth-forgot-row')) $('#auth-forgot-row').hidden = true;
    if ($('#auth-forgot-pane')) $('#auth-forgot-pane').hidden = false;
    $('#forgot-email')?.focus();
  };
}

if ($('#reset-back-signin-btn')) {
  $('#reset-back-signin-btn').onclick = () => {
    $('#reset-password-modal').hidden = true;
    if (window.location.pathname.includes('/reset-password')) switchWorkspaceView('tool-desk');
    openAuthModal('login');
  };
}

// Settings Modal: Change Password Handler
const changePwForm = $('#settings-change-password-form');
if (changePwForm) {
  changePwForm.onsubmit = async e => {
    e.preventDefault();
    const oldPassword = $('#settings-old-password').value;
    const newPassword = $('#settings-new-password').value;
    const confirmPassword = $('#settings-confirm-password').value;
    const msgBox = $('#settings-password-msg');
    msgBox.hidden = true;

    if (newPassword !== confirmPassword) {
      msgBox.className = 'result-card error';
      msgBox.textContent = 'New passwords do not match.';
      msgBox.hidden = false;
      return;
    }
    if (newPassword.length < 8) {
      msgBox.className = 'result-card error';
      msgBox.textContent = 'Password must be at least 8 characters.';
      msgBox.hidden = false;
      return;
    }

    const submitBtn = $('#settings-password-submit-btn');
    submitBtn.disabled = true;

    try {
      const res = await safeFetch('/api/user/change-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ old_password: oldPassword, new_password: newPassword })
      });
      msgBox.className = 'result-card success';
      msgBox.textContent = res.message || 'Password successfully updated.';
      msgBox.hidden = false;
      changePwForm.reset();
      showToast('Password updated successfully!');
    } catch (err) {
      msgBox.className = 'result-card error';
      msgBox.textContent = err.message;
      msgBox.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  };
}

// ----------------------------------------------------------------------
// Mobile Navigation Drawer
// ----------------------------------------------------------------------

let restoreCollapsedSidebarAfterMobileClose = false;

function openMobileSidebar() {
  const sidebar = $('#sidebar');
  const backdrop = $('#mobile-backdrop');
  const shell = $('#app-shell');
  restoreCollapsedSidebarAfterMobileClose = Boolean(shell?.classList.contains('sidebar-collapsed'));
  shell?.classList.remove('sidebar-collapsed');
  if (sidebar) sidebar.classList.add('mobile-open');
  syncMobileSidebarAccessibility();
  if (backdrop) backdrop.hidden = false;
  $('#mobile-menu-btn')?.setAttribute('aria-expanded', 'true');
}

function closeMobileSidebar() {
  const sidebar = $('#sidebar');
  const backdrop = $('#mobile-backdrop');
  const shell = $('#app-shell');
  const restoreFocus = Boolean(sidebar?.classList.contains('mobile-open') && window.matchMedia('(max-width: 900px)').matches);
  if (sidebar) sidebar.classList.remove('mobile-open');
  syncMobileSidebarAccessibility();
  if (backdrop) backdrop.hidden = true;
  if (restoreCollapsedSidebarAfterMobileClose) shell?.classList.add('sidebar-collapsed');
  restoreCollapsedSidebarAfterMobileClose = false;
  $('#mobile-menu-btn')?.setAttribute('aria-expanded', 'false');
  if (restoreFocus) $('#mobile-menu-btn')?.focus({ preventScroll: true });
}

function syncMobileSidebarAccessibility() {
  const sidebar = $('#sidebar');
  if (!sidebar) return;
  const isMobile = window.matchMedia('(max-width: 900px)').matches;
  const isOpen = sidebar.classList.contains('mobile-open');
  sidebar.inert = isMobile && !isOpen;
  if (isMobile) sidebar.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
  else sidebar.removeAttribute('aria-hidden');
}

function initMobileNav() {
  const menuBtn = $('#mobile-menu-btn');
  const backdrop = $('#mobile-backdrop');
  const sidebar = $('#sidebar');
  if (menuBtn) menuBtn.onclick = () => sidebar?.classList.contains('mobile-open')
    ? closeMobileSidebar() : openMobileSidebar();
  if (backdrop) backdrop.onclick = closeMobileSidebar;
  syncMobileSidebarAccessibility();
  window.addEventListener('resize', syncMobileSidebarAccessibility, { passive: true });

  // Swipe the drawer left to dismiss it on touch devices.  The gesture is
  // intentionally bounded to horizontal movement so scrolling the tool list
  // remains natural.
  let touchStartX = 0;
  let touchStartY = 0;
  sidebar?.addEventListener('touchstart', event => {
    const touch = event.changedTouches[0];
    touchStartX = touch.clientX;
    touchStartY = touch.clientY;
  }, { passive: true });
  sidebar?.addEventListener('touchend', event => {
    const touch = event.changedTouches[0];
    const deltaX = touch.clientX - touchStartX;
    const deltaY = touch.clientY - touchStartY;
    if (Math.abs(deltaX) > 56 && Math.abs(deltaX) > Math.abs(deltaY) * 1.25 && deltaX < 0) {
      closeMobileSidebar();
    }
  }, { passive: true });
}

function syncOpenOverlayStack() {
  return [...document.querySelectorAll('.modal-backdrop:not([hidden]), .command-backdrop:not([hidden]), dialog[open], #sidebar.mobile-open, .studio-mobile-properties-panel:not([hidden])')]
    .filter(overlay => {
      const style = getComputedStyle(overlay);
      return style.display !== 'none' && style.visibility !== 'hidden';
    });
}

function closeTopmostOverlay(overlay) {
  if (!overlay) return false;
  if (overlay.tagName === 'DIALOG') {
    const cancelButton = overlay.querySelector('button[type="button"], button');
    if (cancelButton) cancelButton.click();
    else overlay.close();
    return true;
  }
  if (overlay.id === 'sidebar') {
    closeMobileSidebar();
    return true;
  }
  if (overlay.matches('.studio-mobile-properties-panel')) {
    $('#studio-mobile-properties-close')?.click();
    return true;
  }
  const closeButton = [...overlay.querySelectorAll('button, [role="button"]')].find(button => {
    const label = `${button.id} ${button.getAttribute('aria-label') || ''} ${button.title || ''} ${button.textContent || ''}`;
    return /close|cancel|back/i.test(label);
  });
  if (closeButton) closeButton.click();
  else overlay.hidden = true;
  return true;
}

function installOverlayEscapeStack() {
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const visible = syncOpenOverlayStack();
    const ordered = visible.map((overlay, domOrder) => {
      const zIndex = Number.parseInt(getComputedStyle(overlay).zIndex, 10);
      return {
        overlay,
        domOrder,
        zIndex: Number.isFinite(zIndex) ? zIndex : 0,
        isDialog: overlay.tagName === 'DIALOG',
        containsFocus: overlay.contains(document.activeElement),
      };
    }).sort((a, b) => Number(a.isDialog) - Number(b.isDialog)
      || Number(a.containsFocus) - Number(b.containsFocus)
      || a.zIndex - b.zIndex
      || a.domOrder - b.domOrder);
    const top = ordered.at(-1)?.overlay;
    if (!top) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    closeTopmostOverlay(top);
    syncOpenOverlayStack();
  }, true);
}

function initFooterReveal() {
  const refresh = () => {
    const mainArea = document.querySelector('.main-area');
    const mainScroll = mainArea?.scrollTop || 0;
    const pageScroll = window.scrollY || document.documentElement.scrollTop || 0;
    const footer = document.querySelector('.app-global-footer');
    const footerRect = footer?.getBoundingClientRect();
    const footerInViewport = Boolean(footerRect && footerRect.top < window.innerHeight && footerRect.bottom > 0);
    const hasScrollRange = Boolean(
      (mainArea && mainArea.scrollHeight > mainArea.clientHeight + 12)
      || document.documentElement.scrollHeight > document.documentElement.clientHeight + 12
    );
    const hasScrolled = Math.max(mainScroll, pageScroll) > 12;
    document.documentElement.classList.toggle('footer-revealed', hasScrolled || (!hasScrollRange && footerInViewport));
  };
  refreshFooterReveal = refresh;
  window.addEventListener('scroll', refresh, { passive: true, capture: true });
  window.addEventListener('resize', refresh, { passive: true });
  document.querySelector('.main-area')?.addEventListener('scroll', refresh, { passive: true });
  refresh();
}

// ----------------------------------------------------------------------
// Multi-Tier Subscription & Cashfree Checkout Handlers
// ----------------------------------------------------------------------

function initBillingHandlers() {
  if ($('#topbar-upgrade-btn')) $('#topbar-upgrade-btn').onclick = () => openUpgradeModal();
  if ($('#sidebar-upgrade-btn')) $('#sidebar-upgrade-btn').onclick = () => openUpgradeModal();
  if ($('#close-upgrade-modal')) $('#close-upgrade-modal').onclick = closeUpgradeModal;
  if ($('#ad-banner-upgrade-link')) $('#ad-banner-upgrade-link').onclick = (e) => {
    e.preventDefault();
    openUpgradeModal();
  };

  const examBtn = $('#exam-cashfree-checkout-btn');
  if (examBtn) examBtn.onclick = () => initiateCheckout('exam_pass', examBtn);

  const studentBtn = $('#student-cashfree-checkout-btn');
  if (studentBtn) studentBtn.onclick = () => initiateCheckout('student_pro', studentBtn);

  const cyberBtn = $('#cybercafe-cashfree-checkout-btn');
  if (cyberBtn) cyberBtn.onclick = () => initiateCheckout('cyber_cafe', cyberBtn);

  const phoneInput = $('#checkout-customer-phone');
  if (phoneInput) {
    if (state.checkoutCustomerPhone && !phoneInput.value) {
      phoneInput.value = state.checkoutCustomerPhone;
    }
    phoneInput.addEventListener('input', () => {
      state.checkoutCustomerPhone = phoneInput.value;
      const phoneError = $('#checkout-phone-error');
      if (phoneError) {
        phoneError.textContent = '';
        phoneError.hidden = true;
      }
    });
  }
}

async function initiateCheckout(tier, btnEl) {
  if (!state.user) {
    closeUpgradeModal();
    openAuthModal('Please sign in or create an account to subscribe.', 'register');
    showToast('Please sign in or create an account to subscribe.', 'info', 4000);
    return;
  }

  const phoneInput = $('#checkout-customer-phone');
  const phoneError = $('#checkout-phone-error');
  const rawPhone = String(phoneInput?.value || state.checkoutCustomerPhone || '').trim();
  const phoneDigits = rawPhone.replace(/\D+/g, '');
  const gatewayActive = state.billing?.billing_gateway_active ?? bootstrap?.billingGatewayActive ?? false;
  if (gatewayActive && (!phoneDigits || phoneDigits === '9999999999' || phoneDigits.length < 10 || phoneDigits.length > 15)) {
    const msg = 'Enter a valid 10–15 digit mobile number (e.g. +91 9876543210) so Cashfree can open checkout.';
    if (phoneError) {
      phoneError.textContent = msg;
      phoneError.hidden = false;
    }
    phoneInput?.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
    phoneInput?.focus?.();
    showToast(msg, 'warning', 4500);
    return;
  }
  if (phoneError) {
    phoneError.textContent = '';
    phoneError.hidden = true;
  }
  if (rawPhone) state.checkoutCustomerPhone = rawPhone;

  const originalText = btnEl.innerHTML;
  btnEl.disabled = true;
  btnEl.innerHTML = 'Connecting to Cashfree…';

  try {
    const res = await safeFetch('/api/billing/checkout-session', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        tier: tier,
        currency: 'INR',
        mode: 'subscription',
        ...(phoneDigits ? { customer_phone: phoneDigits } : {})
      })
    });

    if (res.mode === 'demo_activated') {
      showToast((bootstrap.pricing?.[tier]?.label || 'Test plan') + ' activated.', 'success', 5000);
      closeUpgradeModal();
      await checkAuthStatus({ explicitAuthTransition: true });
      broadcastAuthChange();
    } else if (res.payment_session_id) {
      await loadExternalSdk('https://sdk.cashfree.com/js/v3/cashfree.js', () => typeof window.Cashfree === 'function');
      const cashfree = window.Cashfree({
        mode: res.environment === 'PROD' ? 'production' : 'sandbox'
      });
      await cashfree.checkout({
        paymentSessionId: res.payment_session_id,
        redirectTarget: '_self'
      });
    } else {
      showToast('Checkout session created.', 'info');
    }
  } catch (err) {
    showUserErrorModal('Checkout Error', `Could not initiate Cashfree checkout: ${err.message}`);
  } finally {
    btnEl.disabled = false;
    btnEl.innerHTML = originalText;
  }
}

// ----------------------------------------------------------------------
// Initialization
// ----------------------------------------------------------------------

async function loadSupportTickets() {
  const sec = $('#settings-support-tickets-section');
  const listEl = $('#settings-support-tickets-list');
  if (!sec || !listEl) return;
  if (!state.user?.authenticated) {
    sec.hidden = true;
    return;
  }
  sec.hidden = false;
  setListStatusMessage(listEl, 'Loading your tickets…');
  try {
    const res = await safeFetch('/api/support/tickets', { cache: 'no-store' });
    const tickets = Array.isArray(res?.tickets) ? res.tickets : [];
    if (!tickets.length) {
      setListStatusMessage(listEl, 'You have not submitted any support tickets yet.');
      return;
    }
    listEl.replaceChildren();
    tickets.forEach(t => {
      const card = document.createElement('div');
      card.className = 'order-history-item';
      const top = document.createElement('div');
      top.className = 'order-history-top';
      const subj = document.createElement('strong');
      subj.textContent = `${t.ticket_ref} · ${t.subject}`;
      const pill = document.createElement('span');
      const isRes = String(t.status || 'open').toLowerCase() === 'resolved';
      pill.className = `support-status-pill ${isRes ? 'is-resolved' : 'is-open'}`;
      pill.textContent = isRes ? 'RESOLVED' : 'OPEN';
      top.append(subj, pill);
      const meta = document.createElement('div');
      meta.className = 'order-history-meta';
      const cat = document.createElement('span');
      cat.textContent = t.category + (t.order_id ? ` · Order ${t.order_id}` : '');
      const dt = document.createElement('span');
      dt.textContent = formatPlanExpiryDate(t.created_at) || 'Recent';
      meta.append(cat, dt);
      card.append(top, meta);
      listEl.appendChild(card);
    });
  } catch {
    setListStatusMessage(listEl, 'Could not load ticket history right now.');
  }
}

function initSupportCenter() {
  $$('.support-faq-toggle').forEach(btn => {
    btn.onclick = () => {
      const item = btn.closest('.support-faq-item');
      const body = item?.querySelector('.support-faq-body');
      if (!body) return;
      const expanded = btn.getAttribute('aria-expanded') === 'true';
      btn.setAttribute('aria-expanded', expanded ? 'false' : 'true');
      body.hidden = expanded;
      const chev = btn.querySelector('.support-faq-chevron');
      if (chev) chev.textContent = expanded ? '+' : '−';
    };
  });
  const openBillingBtn = $('#support-open-billing-btn');
  if (openBillingBtn) {
    openBillingBtn.onclick = () => switchSettingsTab('billing');
  }
  const bannerCheckBtn = $('#billing-return-check-btn');
  if (bannerCheckBtn) {
    bannerCheckBtn.onclick = () => openSettingsModal('billing');
  }
  const bannerDismissBtn = $('#billing-return-dismiss-btn');
  if (bannerDismissBtn) {
    bannerDismissBtn.onclick = () => {
      const b = $('#billing-return-banner');
      if (b) b.hidden = true;
    };
  }
  const supportForm = $('#settings-support-form');
  if (!supportForm) return;
  supportForm.onsubmit = async e => {
    e.preventDefault();
    const errEl = $('#support-ticket-error');
    const resEl = $('#support-ticket-result');
    const submitBtn = $('#support-submit-btn');
    if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
    if (resEl) { resEl.hidden = true; resEl.textContent = ''; }

    const includeCtx = Boolean($('#support-include-context')?.checked);
    const pageContext = includeCtx ? {
      view: state.activeView || '',
      operation: state.operation || '',
      tier: state.billing?.tier || state.user?.tier || 'free',
      viewport: `${window.innerWidth}x${window.innerHeight}`,
    } : null;

    if (submitBtn) submitBtn.disabled = true;
    try {
      const resp = await safeFetch('/api/support', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          category: $('#support-category')?.value || 'general',
          email: $('#support-email')?.value?.trim() || '',
          order_id: $('#support-order-id')?.value?.trim() || '',
          subject: $('#support-subject')?.value?.trim() || '',
          message: $('#support-message')?.value?.trim() || '',
          page_context: pageContext,
        }),
      });
      if (resEl) {
        resEl.textContent = resp.message || `Ticket ${resp.ticket_ref} logged. Replies typically arrive within 24–48 hours by email.`;
        resEl.hidden = false;
      }
      if ($('#support-subject')) $('#support-subject').value = '';
      if ($('#support-message')) $('#support-message').value = '';
      showToast(`Support ticket ${resp.ticket_ref || ''} submitted!`, 'success');
      if (state.user?.authenticated) void loadSupportTickets();
    } catch (err) {
      if (errEl) {
        errEl.textContent = err.message || 'Could not submit support ticket.';
        errEl.hidden = false;
      }
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };
}

async function init() {
  clearAuthShellEmail();
  const initialSearch = new URLSearchParams(window.location.search);
  const initialBillingParam = initialSearch.get('billing');
  const initialOrderParam = initialSearch.get('order_id');
  if (['return', 'success'].includes(initialBillingParam) && initialOrderParam) {
    isVerifyingBillingReturn = true;
    const banner = $('#billing-return-banner');
    const titleEl = $('#billing-return-title');
    const detailEl = $('#billing-return-detail');
    if (banner) {
      banner.classList.remove('is-success', 'is-warning');
      if (titleEl) titleEl.textContent = 'Verifying payment…';
      if (detailEl) detailEl.textContent = `Confirming Cashfree order ${initialOrderParam} for your account…`;
      banner.hidden = false;
    }
  }
  initSupportCenter();
  // Snapshot reload-only session markers before asynchronous setup. Reading
  // them after the network awaits can consume fresh work created by a fast user.
  let previousView = null;
  let previousDoc = null;
  try {
    previousView = sessionStorage.getItem('paperplane-active-view');
    previousDoc = sessionStorage.getItem(localWorkSessionKey('paperplane-last-local-document'));
  } catch { /* session storage may be disabled */ }

  initBillingHandlers();
  initMobileNav();
  void initGoogleAuth({ loadSdk: false }).catch(() => {});
  installOverlayEscapeStack();
  initFooterReveal();
  addEndpointTableMobileLabels();
  initHomeSearchAndFilter();
  initToolDeskDirectory();
  renderSidebarTools();
  handleInitialRouting();
  const routedVersion = workspaceNavigationVersion;
  const availability = safeFetch('/api/operations', { signal: AbortSignal.timeout(6000) })
    .then(data => {
      state.operations = data;
      renderSidebarTools();
      if (state.activeView === 'home') renderHomeToolsGrid();
      if (state.activeView === 'tool-desk') renderToolDeskDirectory();
      if (state.activeView === 'desk') {
        const activeInfo = data?.[state.operation];
        if (activeInfo) {
          if ($('#tool-title')) $('#tool-title').textContent = activeInfo.label;
          if ($('#tool-hero-cat')) $('#tool-hero-cat').textContent = activeInfo.category;
          if ($('#tool-description') && activeInfo.description) $('#tool-description').textContent = activeInfo.description;
          if ($('#desk-breadcrumb-label')) $('#desk-breadcrumb-label').textContent = `${activeInfo.category} / ${activeInfo.label}`;
          if ($('#crumb-category')) $('#crumb-category').textContent = activeInfo.category;
          if ($('#crumb-tool')) $('#crumb-tool').textContent = activeInfo.label;
        }
        syncToolAvailability();
      }
    })
    .catch(() => { /* The embedded catalog remains available. */ });
  void checkExecutiveBriefAvailability();

  try {
    if (isVerifyingBillingReturn) {
      await handleCashfreeReturn();
    } else {
      await checkAuthStatus();
    }
    const userNavigatedDuringStartup = workspaceNavigationVersion !== routedVersion;
    void availability;
    try {
      // The URL is authoritative on reload. A root URL opens the Tool Desk;
      // restore a document only when the user explicitly opens Studio or AI.
      let restoredWork = false;
      const restoreAttempted = state.activeView === 'ai' || state.activeView === 'studio';
      if (state.activeView === 'ai') restoredWork = await restoreAiWorkspace();
      if (state.activeView === 'studio') {
        await restoreStudioWorkspace();
        restoredWork = Boolean(state.studio.pdfDoc);
      }
      let parsedPreviousDoc = null;
      if (previousDoc) {
        try {
          const parsed = JSON.parse(previousDoc);
          if (parsed && typeof parsed === 'object') parsedPreviousDoc = parsed;
        } catch {
          parsedPreviousDoc = { name: String(previousDoc), area: previousView || '' };
        }
      }
      if (restoreAttempted && parsedPreviousDoc && (!parsedPreviousDoc.area || parsedPreviousDoc.area === state.activeView)) {
        try { sessionStorage.removeItem(localWorkSessionKey('paperplane-last-local-document')); } catch { /* Storage may be disabled. */ }
      }
      const hasAiBanner = Boolean(state.activeView === 'ai' && $('#ai-restored-banner') && !$('#ai-restored-banner').hidden);
      if (restoreAttempted && parsedPreviousDoc && previousView === state.activeView && parsedPreviousDoc.area === state.activeView && !restoredWork && !hasAiBanner) {
        const safeName = String(parsedPreviousDoc.name || 'document.pdf').replace(/[<>]/g, '').slice(0, 120);
        showToast(`${safeName} was temporary and could not be restored. Select it again to continue.`, 'info', 7000);
      }
    } catch { /* session storage may be disabled */ }
  } catch (err) {
    console.error('Failed to load operations catalog:', err);
    showToast('Tool catalog is temporarily unavailable. The server-rendered page remains available.', 'warning', 6000);
  }
}

async function handleCashfreeReturn() {
  const params = new URLSearchParams(window.location.search);
  const orderId = params.get('order_id');
  const billingReturn = params.get('billing');
  if (!['return', 'success'].includes(billingReturn) || !orderId) {
    isVerifyingBillingReturn = false;
    return;
  }
  const banner = $('#billing-return-banner');
  const titleEl = $('#billing-return-title');
  const detailEl = $('#billing-return-detail');
  isVerifyingBillingReturn = true;
  if (banner) {
    banner.classList.remove('is-success', 'is-warning');
    if (titleEl) titleEl.textContent = 'Verifying payment…';
    if (detailEl) detailEl.textContent = `Confirming Cashfree order ${orderId}…`;
    banner.hidden = false;
  }
  try {
    let result = null;
    for (let attempt = 0; attempt < 4; attempt += 1) {
      result = await safeFetch(`/api/billing/verify-order/${encodeURIComponent(orderId)}`);
      if (result.status === 'paid') break;
      if (!['pending', 'active'].includes(String(result.status || '').toLowerCase()) || attempt === 3) break;
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
    if (result?.status === 'paid') {
      await checkAuthStatus({ explicitAuthTransition: true });
      broadcastAuthChange();
      triggerConfetti();
      const planNames = {
        exam_pass: 'Exam Pass',
        student_pro: 'Student & Educator',
        pro: 'Legacy Pro',
        cyber_cafe: 'All-In-One Pro & Developer',
        developer: 'Developer'
      };
      const planLabel = result.tier_label || planNames[result.tier] || 'paid';
      const validUntil = formatPlanExpiryDate(result.subscription_expires_at);
      const validCopy = validUntil ? ` Active until ${validUntil}.` : '';
      if (banner) {
        banner.classList.add('is-success');
        if (titleEl) titleEl.textContent = `Payment verified — ${planLabel} active!`;
        if (detailEl) detailEl.textContent = `Order ${orderId} confirmed.${validCopy}`;
        banner.hidden = false;
      }
      showToast(`Cashfree payment verified. ${planLabel} is active!`, 'success', 5500);
      showUserErrorModal(
        'Payment Succeeded!',
        `Welcome to the ${planLabel} plan. Your Cashfree payment is verified and your account is active.${validCopy}`,
        { icon: 'Success' }
      );
      if (state.user?.authenticated) void loadOrderHistory();
    } else {
      await checkAuthStatus({ explicitAuthTransition: true });
      if (banner) {
        banner.classList.add('is-warning');
        if (titleEl) titleEl.textContent = 'Payment not completed';
        if (detailEl) detailEl.textContent = `Order ${orderId} returned status "${result?.status || 'cancelled'}". No plan change was made.`;
        banner.hidden = false;
      }
      showToast('Checkout cancelled or payment not completed. No plan change was made.', 'info', 6000);
    }
  } catch (err) {
    await checkAuthStatus();
    if (banner) {
      banner.classList.add('is-warning');
      if (titleEl) titleEl.textContent = 'Payment verification needs attention';
      if (detailEl) detailEl.textContent = `${err.message} (Order ${orderId})`;
      banner.hidden = false;
    }
    showToast(`Payment was not verified. No plan change was made: ${err.message}`, 'warning', 6000);
  } finally {
    isVerifyingBillingReturn = false;
    window.history.replaceState({}, document.title, window.location.pathname);
  }
}

// --------------------------------------------------------------------------
// Full-Screen Legal Center Controller (Compliance & Policy Pages)
// --------------------------------------------------------------------------
const LEGAL_TABS_META = {
  privacy: {
    pageTitle: 'Privacy Policy | Paperplane',
    heading: 'Paperplane Privacy Policy & Data Protection',
    crumb: 'Privacy Policy',
    path: '/privacy',
  },
  terms: {
    pageTitle: 'Terms of Service | Paperplane',
    heading: 'Terms of Service',
    crumb: 'Terms of Service',
    path: '/terms',
  },
  cookies: {
    pageTitle: 'Cookie Policy | Paperplane',
    heading: 'Cookie Policy & Browser Storage Disclosure',
    crumb: 'Cookie Policy',
    path: '/cookies',
  },
  'data-deletion': {
    pageTitle: 'Data Deletion & Account Removal | Paperplane',
    heading: 'Data Deletion & Account Removal',
    crumb: 'Data Deletion',
    path: '/data-deletion',
  },
  dmca: {
    pageTitle: 'DMCA & Copyright Policy | Paperplane',
    heading: 'DMCA & Copyright Policy',
    crumb: 'DMCA Policy',
    path: '/dmca',
  },
  accessibility: {
    pageTitle: 'Accessibility Statement | Paperplane',
    heading: 'Accessibility Statement',
    crumb: 'Accessibility',
    path: '/accessibility',
  },
  grievance: {
    pageTitle: 'Grievance Officer & Nodal Contact | Paperplane',
    heading: 'Grievance Officer & Nodal Contact',
    crumb: 'Grievance Officer',
    path: '/grievance',
  },
};

function normalizeLegalTabSlug(tab = 'privacy') {
  const clean = String(tab || 'privacy').toLowerCase().trim();
  return Object.prototype.hasOwnProperty.call(LEGAL_TABS_META, clean) ? clean : 'privacy';
}

function switchFullLegalTab(tab = 'privacy', updateUrl = false) {
  const slug = normalizeLegalTabSlug(tab);
  const meta = LEGAL_TABS_META[slug];
  if (state.activeView === 'legal') document.title = meta.pageTitle;
  const legalTitle = $('#legal-page-title');
  if (legalTitle) legalTitle.textContent = meta.heading;
  Object.keys(LEGAL_TABS_META).forEach(key => {
    $(`#full-legal-tab-${key}`)?.classList.toggle('active', key === slug);
    const pane = $(`#full-${key}-pane`);
    if (pane) pane.hidden = key !== slug;
  });
  const crumbTool = $('#crumb-tool');
  if (crumbTool && state.activeView === 'legal') {
    crumbTool.textContent = meta.crumb;
  }
  if (updateUrl && state.activeView === 'legal' && window.history.pushState && window.location.pathname !== meta.path) {
    window.history.pushState({ view: 'legal', extra: slug }, '', meta.path);
  }
}

// Back to workspace buttons
if ($('#legal-back-btn')) $('#legal-back-btn').onclick = () => switchWorkspaceView('home');
if ($('#api-docs-back-btn')) $('#api-docs-back-btn').onclick = () => switchWorkspaceView('home');

// Legal view tabs
Object.keys(LEGAL_TABS_META).forEach(key => {
  const btn = $(`#full-legal-tab-${key}`);
  if (btn) btn.onclick = () => switchFullLegalTab(key, true);
});
document.querySelectorAll('[data-legal-nav]').forEach(link => {
  link.addEventListener('click', e => {
    e.preventDefault();
    switchWorkspaceView('legal', link.dataset.legalNav || 'privacy');
  });
});
if ($('#legal-delete-account-btn')) {
  $('#legal-delete-account-btn').onclick = () => {
    if (state.user?.authenticated) {
      openSettingsModal('account');
      setTimeout(() => $('#settings-delete-account-card')?.scrollIntoView?.({ behavior: 'smooth', block: 'center' }), 80);
    } else {
      showToast('Sign in first to access Settings -> Delete My Account.', 'info', 4500);
      openAuthModal('login');
    }
  };
}

// Dismissible Cookie Notice Banner
const COOKIE_NOTICE_KEY = 'paperplane-cookie-notice-v1';
const cookieBanner = $('#cookie-consent-banner');
if (cookieBanner) {
  let cookieAccepted = false;
  try { cookieAccepted = localStorage.getItem(COOKIE_NOTICE_KEY) === 'accepted'; } catch { /* ignore */ }
  cookieBanner.hidden = cookieAccepted;
  $('#cookie-banner-accept-btn')?.addEventListener('click', () => {
    try { localStorage.setItem(COOKIE_NOTICE_KEY, 'accepted'); } catch { /* ignore */ }
    cookieBanner.hidden = true;
  });
  cookieBanner.querySelector('.cookie-banner-link')?.addEventListener('click', e => {
    e.preventDefault();
    switchWorkspaceView('legal', 'cookies');
  });
}

// Global footer links
if ($('#footer-link-developers')) $('#footer-link-developers').onclick = () => switchWorkspaceView('api-docs');
if ($('#footer-link-privacy')) $('#footer-link-privacy').onclick = () => switchWorkspaceView('legal', 'privacy');
if ($('#footer-link-terms')) $('#footer-link-terms').onclick = () => switchWorkspaceView('legal', 'terms');
if ($('#footer-link-api-docs')) $('#footer-link-api-docs').onclick = () => switchWorkspaceView('api-docs');

// Auth modal legal links open in a new tab directly via <a target="_blank"> so
// checking Privacy or Terms never dismisses an active login or OTP dialog.

document.querySelectorAll('a[href="/dashboard"]').forEach(link => {
  link.addEventListener('click', event => {
    event.preventDefault();
    if (state.user) {
      openSettingsModal('account');
    } else {
      showToast('Sign in to manage your account in Settings, or use Tool Desk directly as a guest.', 'info', 5500);
      openAuthModal('login');
    }
  });
});

if (document.cookie.includes('paperplane_dashboard_notice=1')) {
  document.cookie = 'paperplane_dashboard_notice=; Path=/; Max-Age=0; SameSite=Lax';
  const showDashboardRedirectNotice = () => {
    const notice = $('#dashboard-redirect-notice');
    const detail = $('#dashboard-redirect-detail');
    const settingsBtn = $('#dashboard-notice-settings-btn');
    const dismissBtn = $('#dashboard-notice-dismiss-btn');
    if (detail) {
      if (state.user) {
        const tierKey = String(state.billing?.tier || state.user.tier || 'free').toLowerCase();
        const tierMap = {
          free: 'Free',
          pro: 'Pro Plan',
          developer: 'Developer API',
          student_pro: 'Student Pro',
          exam_pass: 'Exam Pass',
          cyber_cafe: 'All-In-One',
        };
        const tierLabel = state.billing?.tier_label || state.user.tier_label || tierMap[tierKey] || 'Free';
        const validity = (typeof formatPlanExpiryDate === 'function' ? formatPlanExpiryDate(state.billing?.subscription_expires_at) : null)
          || state.billing?.subscription_validity_label
          || 'Active';
        const isUnlimited = Boolean(
          isPaidTierData(state.billing)
          || isPaidTierData(state.user)
          || state.billing?.is_unlimited
          || state.billing?.daily_limit === null
        );
        const used = state.billing?.usage_today ?? 0;
        const limit = state.billing?.daily_limit ?? state.planLimits?.free_daily_limit ?? 10;
        const quotaLabel = isUnlimited ? `${used} ops today · No daily cap` : `${used}/${limit} daily ops used`;
        detail.textContent = `Account overview for ${state.user.email} · Plan: ${tierLabel} (${validity}) · ${quotaLabel}. Full controls and API keys are inside Account & Billing Settings.`;
      } else {
        detail.textContent = 'You were redirected from /dashboard to Tool Desk. All browser tools work right here, or open Account & Billing to sign in, manage plans, and view usage.';
      }
    }
    if (settingsBtn) {
      settingsBtn.textContent = 'Open Account & Billing';
      settingsBtn.onclick = () => openSettingsModal('account');
    }
    if (dismissBtn) dismissBtn.onclick = () => { if (notice) notice.hidden = true; };
    if (notice) notice.hidden = false;
  };
  showDashboardRedirectNotice();
  setTimeout(showDashboardRedirectNotice, 350);
  document.addEventListener('paperplane:auth-changed', showDashboardRedirectNotice);
  window.addEventListener('paperplane:auth-changed', showDashboardRedirectNotice);
  document.addEventListener('paperplane:operations-today', showDashboardRedirectNotice);
  window.addEventListener('paperplane:operations-today', showDashboardRedirectNotice);
}

window.syncAuthRouteFromLocation = function syncAuthRouteFromLocation({ isPopstate = false } = {}) {
  const routeSlug = window.location.pathname.replace(/\/+$/, '').toLowerCase();
  if (['/login', '/signin', '/signup', '/register'].includes(routeSlug)) {
    const authModeTarget = (routeSlug === '/signup' || routeSlug === '/register') ? 'register' : 'login';
    if (!document.body.classList.contains('auth-pending')) {
      if (!state.user && ($('#auth-modal')?.hidden || isPopstate)) openAuthModal(authModeTarget);
      return;
    }
    waitForInitialAuth().then(ready => {
      if (ready && !state.user) {
        if ($('#auth-modal')?.hidden || isPopstate) openAuthModal(authModeTarget);
      }
    });
  } else if (isPopstate && !$('#auth-modal')?.hidden) {
    $('#auth-modal').hidden = true;
  }
};
const initialRouteSlug = window.location.pathname.replace(/\/+$/, '').toLowerCase();
if (['/login', '/signin', '/signup', '/register'].includes(initialRouteSlug)) {
  const authModeTarget = (initialRouteSlug === '/signup' || initialRouteSlug === '/register') ? 'register' : 'login';
  waitForInitialAuth().then(ready => {
    if (ready && !state.user && $('#auth-modal')?.hidden) openAuthModal(authModeTarget);
  });
}
if (typeof syncVisiblePageHeading === 'function') {
  setTimeout(syncVisiblePageHeading, 0);
  window.addEventListener('popstate', () => setTimeout(syncVisiblePageHeading, 0));
  document.addEventListener('click', () => setTimeout(syncVisiblePageHeading, 0), true);
}

// Settings modal -> Dedicated REST API Docs View
if ($('#open-api-docs-btn')) $('#open-api-docs-btn').onclick = () => {
  closeSettingsModal();
  switchWorkspaceView('api-docs');
};

// Full API View -> Manage API Keys button in hero box
if ($('#full-api-generate-key-btn')) $('#full-api-generate-key-btn').onclick = () => {
  switchSettingsTab('api');
  openSettingsModal();
};

// Interactive Code Tabs in Full API View
$$('.full-api-tab').forEach(tab => {
  tab.onclick = () => {
    $$('.full-api-tab').forEach(t => t.classList.remove('active'));
    tab.classList.add('active');
    const lang = tab.dataset.lang;
    ['curl', 'python', 'node', 'js'].forEach(l => {
      const block = $(`#full-api-code-${l}`);
      if (block) block.hidden = l !== lang;
    });
  };
});

// Copy button in Full API View
if ($('#btn-copy-full-api-code')) {
  $('#btn-copy-full-api-code').onclick = async () => {
    const activeBlock = Array.from($$('.api-code-block')).find(b => !b.hidden && b.id.startsWith('full-api-code'));
    if (activeBlock) {
      try {
        await navigator.clipboard.writeText(activeBlock.textContent.trim());
        const originalText = $('#btn-copy-full-api-code').innerHTML;
        $('#btn-copy-full-api-code').innerHTML = 'Copied!';
        setTimeout(() => { $('#btn-copy-full-api-code').innerHTML = originalText; }, 2000);
        showToast('Code snippet copied to clipboard!');
      } catch (err) {
        showToast('Press Ctrl+C to copy snippet');
      }
    }
  };
}

// Global Window Exports
window.state = state;
window.selectOperation = selectOperation;
window.switchWorkspaceView = switchWorkspaceView;
window.switchFullLegalTab = switchFullLegalTab;
window.loadDocumentIntoStudio = loadDocumentIntoStudio;
window.getPaperplaneStudioPassword = () => state.studio?.currentPassword || '';
window.openCommandPalette = openCommandPalette;
window.openCloudModal = openCloudModal;
window.openAuthModal = openAuthModal;
window.openSettingsModal = openSettingsModal;
window.switchSettingsTab = switchSettingsTab;
window.applyTheme = applyTheme;
window.openUpgradeModal = openUpgradeModal;
window.closeUpgradeModal = closeUpgradeModal;
window.showUserErrorModal = showUserErrorModal;
window.openMobileSidebar = openMobileSidebar;
window.closeMobileSidebar = closeMobileSidebar;
window.resetHomeSearch = resetHomeSearch;
window.resetJobWorkflow = resetJobWorkflow;

// Keep interaction handlers in this script instead of executable HTML attributes.
document.addEventListener('click', event => {
  const target = event.target.closest('[data-workspace-view], [data-platform], [data-select-operation], [data-command-operation], [data-reset-home-search], [data-remove-file], [data-revoke-key], [data-copy-value]');
  if (!target) return;
  if (target.dataset.workspaceView) switchWorkspaceView(target.dataset.workspaceView);
  else if (target.dataset.platform) {
    const platform = target.dataset.platform;
    const platformInput = $('#waitlist-platform');
    if (platformInput) platformInput.value = platform;
    $$('.platform-card').forEach(card => card.classList.toggle('is-selected', card.contains(target)));
    const wForm = $('#waitlist-form');
    const wSuccess = $('#waitlist-success');
    const wErr = $('#waitlist-error');
    if (wForm) {
      wForm.hidden = false;
      wForm.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    if (wSuccess) wSuccess.hidden = true;
    if (wErr) wErr.hidden = true;
    $('#waitlist-email')?.focus({ preventScroll: true });
    const selectedLabel = platformInput?.options?.[platformInput.selectedIndex]?.text || platform;
    showToast(`Selected ${selectedLabel} — enter your email above to join the waitlist.`, 'info', 4000);
  } else if (target.dataset.selectOperation) selectOperation(target.dataset.selectOperation);
  else if (target.dataset.commandOperation) selectOperationFromCommand(target.dataset.commandOperation);
  else if (target.hasAttribute('data-reset-home-search')) resetHomeSearch();
  else if (target.hasAttribute('data-remove-file')) removeFile(Number(target.dataset.removeFile));
  else if (target.dataset.revokeKey) revokeKey(target.dataset.revokeKey);
  else if (target.hasAttribute('data-copy-value')) copyToClipboard(target.dataset.copyValue);
});

document.addEventListener('keydown', event => {
  const target = event.target.closest('[data-select-operation], [data-command-operation]');
  if (!target || !['Enter', ' '].includes(event.key)) return;
  if (target.classList.contains('home-tool-card')) event.preventDefault();
  if (target.dataset.selectOperation) selectOperation(target.dataset.selectOperation);
  else if (target.dataset.commandOperation) selectOperationFromCommand(target.dataset.commandOperation);
});

// Native Desktop & Mobile Apps Waitlist Form Handler
const waitlistForm = $('#waitlist-form');
if (waitlistForm) {
  waitlistForm.onsubmit = async (e) => {
    e.preventDefault();
    const email = $('#waitlist-email')?.value?.trim();
    const platform = $('#waitlist-platform')?.value || 'all';
    const btn = $('#waitlist-submit-btn');
    const errBox = $('#waitlist-error');
    const successBox = $('#waitlist-success');

    if (!email) return;
    if (errBox) errBox.hidden = true;
    if (btn) btn.disabled = true;

    try {
      const res = await fetch('/api/waitlist', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, platform })
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Failed to join waitlist');

      waitlistForm.hidden = true;
      if (successBox) {
        successBox.hidden = false;
        const posBadge = $('#waitlist-position-badge');
        if (posBadge) {
          posBadge.textContent = data.waitlist_number
            ? `You're on the apps waitlist! (Position #${data.waitlist_number})`
            : "You're on the apps waitlist!";
        }
      }
      showToast('Successfully joined the native apps waitlist!', 'success');
    } catch (err) {
      if (errBox) {
        errBox.textContent = err.message;
        errBox.hidden = false;
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  };
}

// URL Path & Query Parameter Routing Engine
function syncHeadingTag(element, targetTag) {
  if (!element || element.tagName.toLowerCase() === targetTag) return element;
  const replacement = document.createElement(targetTag);
  for (const attr of element.attributes) replacement.setAttribute(attr.name, attr.value);
  replacement.innerHTML = element.innerHTML;
  element.replaceWith(replacement);
  return replacement;
}

function promoteSeoContentHeading() {
  document.querySelectorAll('#view-tool-desk-directory h1').forEach(node => {
    node.dataset.demotedH1 = '1';
    syncHeadingTag(node, 'h2');
  });
  const seoHeading = $('#seo-page-heading');
  if (seoHeading) {
    seoHeading.dataset.promotedSeoH1 = '1';
    syncHeadingTag(seoHeading, 'h1');
  }
}

function restoreSeoContentHeading() {
  document.querySelectorAll('#view-tool-desk-directory [data-demoted-h1="1"]').forEach(node => {
    delete node.dataset.demotedH1;
    syncHeadingTag(node, 'h1');
  });
  const promoted = $('[data-promoted-seo-h1="1"]');
  if (promoted) {
    delete promoted.dataset.promotedSeoH1;
    syncHeadingTag(promoted, 'h2');
  }
}

function syncVisiblePageHeading() {
  const seoContent = $('.seo-content');
  const seoVisible = Boolean(seoContent && seoContent.style.display !== 'none');
  const anyPrimaryWorkspaceOpen = [
    '#view-tool-desk-directory', '#view-tool-desk', '#view-pdf-studio', '#view-ai-studio',
    '#view-download', '#view-pricing', '#view-settings', '#view-faq', '#view-feedback',
    '#view-history', '#view-legal', '#view-api-docs', '#reset-password-modal'
  ].some(selector => {
    const node = $(selector);
    return node && !node.hidden;
  });
  const isPublicInfoView = !anyPrimaryWorkspaceOpen && seoVisible;
  $('#app-shell')?.classList.toggle('public-info-active', isPublicInfoView);
  if (isPublicInfoView) promoteSeoContentHeading();
  else restoreSeoContentHeading();

  // Keep exactly the active primary workspace heading promoted to <h1> so SSR
  // heading demotion never leaves deep links or SPA routes without a primary <h1>.
  const activeHeadings = [
    { container: '#view-tool-desk-directory', heading: '#view-tool-desk-directory .tool-desk-directory-hero > h1, #view-tool-desk-directory .tool-desk-directory-hero > h2' },
    { container: '#view-tool-desk', heading: '#tool-title' },
    { container: '#view-pdf-studio', heading: '#studio-page-heading' },
    { container: '#view-ai-studio', heading: '#ai-page-heading, #view-ai-studio > h1, #view-ai-studio > h2.workspace-fallback-heading' },
    { container: '#view-legal', heading: '#legal-page-title, #view-legal .view-header-title h1, #view-legal .view-header-title h2' },
    { container: '#view-api-docs', heading: '#view-api-docs .view-header-title h1, #view-api-docs .view-header-title h2' },
    { container: '#view-pricing', heading: '#view-pricing > h1, #view-pricing > h2.workspace-fallback-heading' },
    { container: '#view-settings', heading: '#view-settings > h1, #view-settings > h2.workspace-fallback-heading' },
    { container: '#view-faq', heading: '#view-faq > h1, #view-faq > h2.workspace-fallback-heading' },
    { container: '#view-feedback', heading: '#view-feedback > h1, #view-feedback > h2.workspace-fallback-heading' },
    { container: '#view-history', heading: '#view-history > h1, #view-history > h2.workspace-fallback-heading' },
  ];
  for (const entry of activeHeadings) {
    const box = $(entry.container);
    const heading = $(entry.heading);
    if (!heading || heading.dataset.demotedH1 === '1') continue;
    const isActive = Boolean(box && !box.hidden);
    if (isActive) {
      if (entry.container === '#view-legal' && !heading.id) heading.id = 'legal-page-title';
      syncHeadingTag(heading, 'h1');
    } else if (heading.tagName.toLowerCase() === 'h1') {
      heading.classList.add('workspace-fallback-heading');
      syncHeadingTag(heading, 'h2');
    }
  }

  const downloadView = $('#view-download');
  const appsHeading = $('#apps-waitlist-content .download-hero-text h1, #apps-waitlist-content .download-hero-text h3');
  const webHeading = $('#web-download-content .download-hero-text h1, #web-download-content .download-hero-text h2');
  if (downloadView && !downloadView.hidden) {
    const showWeb = !$('#web-download-content')?.hidden;
    if (showWeb) {
      if (appsHeading) syncHeadingTag(appsHeading, 'h3');
      if (webHeading) syncHeadingTag(webHeading, 'h1');
    } else {
      if (webHeading) syncHeadingTag(webHeading, 'h2');
      if (appsHeading) syncHeadingTag(appsHeading, 'h1');
    }
  } else {
    if (appsHeading && appsHeading.tagName.toLowerCase() === 'h1') syncHeadingTag(appsHeading, 'h3');
    if (webHeading && webHeading.tagName.toLowerCase() === 'h1') syncHeadingTag(webHeading, 'h2');
  }
}

function showPublicInfoLanding() {
  switchWorkspaceView('home', null, false, true);
  if ($('#view-tool-desk-directory')) $('#view-tool-desk-directory').hidden = true;
  if ($('#view-tool-desk')) $('#view-tool-desk').hidden = true;
  const seoContent = $('.seo-content');
  if (seoContent) seoContent.style.display = '';
  $('#app-shell')?.classList.add('public-info-active');
  promoteSeoContentHeading();
  const routeHeading = seoContent?.querySelector('#seo-page-heading, h1, h2')?.textContent?.trim();
  const crumbCategory = $('#crumb-category');
  const crumbTool = $('#crumb-tool');
  if (crumbCategory) crumbCategory.textContent = 'Information';
  if (crumbTool) crumbTool.textContent = routeHeading || 'Information';
  const routeTitle = document.querySelector('meta[property="og:title"]')?.content;
  if (routeTitle) document.title = routeTitle;
  const statusDetailEl = document.getElementById('service-status-live-detail');
  if (statusDetailEl) {
    statusDetailEl.textContent = 'Checking live service health…';
    paperplaneNativeFetch('/api/health', { cache: 'no-store' })
      .then(resp => (resp.ok ? resp.json() : Promise.reject(new Error(`HTTP ${resp.status}`))))
      .then(health => {
        if (!statusDetailEl.isConnected) return;
        const ok = health?.status === 'ok';
        const env = health?.environment ? ` · Env: ${health.environment}` : '';
        const ver = health?.version ? ` · Build: ${health.version}` : '';
        statusDetailEl.textContent = `${ok ? 'API & database responding normally (HTTP 200)' : `Service reported: ${health?.status || 'degraded'}`}${env}${ver}.`;
      })
      .catch(() => {
        if (statusDetailEl.isConnected) {
          statusDetailEl.textContent = 'Live /api/health probe did not respond from this browser.';
        }
      });
  }
}

function handleInitialRouting() {
  const path = window.location.pathname.toLowerCase();
  const pathSlug = path.replace(/^\/+|\/+$/g, '');
  const urlParams = new URLSearchParams(window.location.search);
  // Initial route resolution may finish after the user has opened Cloud Import.
  // Preserve that explicit action instead of silently dismissing the modal.
  const setInitialView = (view, extra = null) => switchWorkspaceView(view, extra, false, true);

  if (typeof checkPasswordResetUrl === 'function') {
    checkPasswordResetUrl();
  }

  if (Object.prototype.hasOwnProperty.call(LEGAL_TABS_META, pathSlug)) {
    setInitialView('legal', pathSlug);
  } else if (urlParams.get('legal') && Object.prototype.hasOwnProperty.call(LEGAL_TABS_META, urlParams.get('legal'))) {
    setInitialView('legal', urlParams.get('legal'));
  } else if (path.includes('terms') || urlParams.get('tab') === 'terms') {
    setInitialView('legal', 'terms');
  } else if (path.includes('privacy') || urlParams.get('view') === 'legal') {
    setInitialView('legal', 'privacy');
  } else if (path.includes('reset-password')) {
    checkPasswordResetUrl();
    setInitialView('home');
    // The reset URL is a focused account task; keep the generic workspace
    // heading out of the visible page while its modal form is open.
    if ($('#view-home')) $('#view-home').hidden = true;
    if ($('#view-tool-desk-directory')) $('#view-tool-desk-directory').hidden = true;
    syncVisiblePageHeading();
  } else if (['login', 'signin', 'signup', 'register'].includes(pathSlug)) {
    setInitialView('tool-desk');
    openAuthModal(pathSlug === 'signup' || pathSlug === 'register' ? 'register' : 'login');
  } else if (['contact', 'refund', 'status'].includes(pathSlug) || ['about', 'security'].includes(pathSlug)) {
    showPublicInfoLanding();
  } else if (path.includes('developers') || path.includes('api-docs') || path.includes('/docs/api') || urlParams.get('view') === 'api-docs') {
    setInitialView('api-docs');
  } else if (path.includes('download') || path.includes('apps') || urlParams.get('view') === 'download') {
    setInitialView('download');
  } else if (dedicatedWorkspaceViews.has(pathSlug)) {
    setInitialView(pathSlug);
  } else if (pathSlug === 'ai-intelligence') {
    setInitialView('ai');
  } else if (pathSlug === 'tool-desk') {
    setInitialView('tool-desk');
  } else if (pathSlug === 'compress-pdf-to-100kb' || pathSlug === 'compress-pdf-to-200kb') {
    const is100 = pathSlug.includes('100kb');
    selectOperation('compress', false, true);
    setInitialView('desk');
    const presetSelect = $('#preset');
    if (presetSelect) {
      presetSelect.value = is100 ? '100kb' : '200kb';
      presetSelect.dispatchEvent(new Event('change', { bubbles: false }));
    }
    const targetKbInput = $('#target_size_kb');
    if (targetKbInput && !targetKbInput.value) targetKbInput.placeholder = is100 ? '100' : '200';
    const toolTitle = $('#tool-title');
    if (toolTitle) {
      toolTitle.textContent = is100
        ? 'Compress PDF to under 100 KB for Government Applications'
        : 'Compress PDF to under 200 KB Online';
    }
    syncSeoContent('compress');
    syncVisiblePageHeading();
  } else if (pathSlug === 'studio' || urlParams.get('view') === 'studio') {
    setInitialView('studio');
  } else if (OPERATION_BY_SLUG[pathSlug]) {
    selectOperation(OPERATION_BY_SLUG[pathSlug], true, true);
  } else if (pathSlug === 'convert-pdf') {
    renderToolDeskDirectory('convert');
    setInitialView('tool-desk');
  } else if (pathSlug === 'pdf-security') {
    renderToolDeskDirectory('security');
    setInitialView('tool-desk');
  } else if (urlParams.get('tool') && state.operations && state.operations[urlParams.get('tool')]) {
    // Backward compatibility for links created before clean URL routing.
    selectOperation(urlParams.get('tool'), true, true);
  } else {
    selectOperation('merge', false);
    setInitialView('home');
  }
}

init();


// Shared URL Route Resolver (Initial load & Browser Back/Forward without pushing history on popstate)
function applyRouteFromLocation({ isPopstate = false } = {}) {
  const path = window.location.pathname.toLowerCase();
  const pathSlug = path.replace(/^\/+|\/+$/g, '');
  const urlParams = new URLSearchParams(window.location.search);
  const activateView = (viewName, extra = null) => {
    if (isPopstate) switchWorkspaceView(viewName, extra, false);
    else setInitialView(viewName, extra);
  };
  if (Object.prototype.hasOwnProperty.call(LEGAL_TABS_META, pathSlug)) {
    activateView('legal', pathSlug);
  } else if (path.includes('terms')) {
    activateView('legal', 'terms');
  } else if (path.includes('privacy')) {
    activateView('legal', 'privacy');
  } else if (path.includes('developers') || path.includes('api-docs') || path.includes('/docs/api')) {
    activateView('api-docs');
  } else if (path.includes('download') || path.includes('apps')) {
    activateView('download');
  } else if (['login', 'signin', 'signup', 'register'].includes(pathSlug)) {
    activateView('tool-desk');
    if (isPopstate) window.syncAuthRouteFromLocation?.({ isPopstate: true });
  } else if (['contact', 'refund', 'status', 'about', 'security'].includes(pathSlug)) {
    showPublicInfoLanding();
  } else if (dedicatedWorkspaceViews.has(pathSlug)) {
    activateView(pathSlug);
  } else if (pathSlug === 'ai-intelligence') {
    activateView('ai');
  } else if (pathSlug === 'tool-desk') {
    activateView('tool-desk');
  } else if (pathSlug === 'compress-pdf-to-100kb' || pathSlug === 'compress-pdf-to-200kb') {
    const is100 = pathSlug.includes('100kb');
    selectOperation('compress', false, true);
    activateView('desk');
    const presetSelect = $('#preset');
    if (presetSelect) {
      presetSelect.value = is100 ? '100kb' : '200kb';
      presetSelect.dispatchEvent(new Event('change', { bubbles: false }));
    }
    const toolTitle = $('#tool-title');
    if (toolTitle) {
      toolTitle.textContent = is100
        ? 'Compress PDF to under 100 KB for Government Applications'
        : 'Compress PDF to under 200 KB Online';
    }
    syncSeoContent('compress');
    syncVisiblePageHeading();
  } else if (pathSlug === 'studio' || (!isPopstate && urlParams.get('view') === 'studio')) {
    activateView('studio');
  } else if (OPERATION_BY_SLUG[pathSlug]) {
    selectOperation(OPERATION_BY_SLUG[pathSlug], false, true);
  } else if (pathSlug === 'convert-pdf') {
    renderToolDeskDirectory('convert');
    activateView('tool-desk');
  } else if (pathSlug === 'pdf-security') {
    renderToolDeskDirectory('security');
    activateView('tool-desk');
  } else if (urlParams.get('tool') && (!isPopstate || state.operations?.[urlParams.get('tool')])) {
    selectOperation(urlParams.get('tool'), false, true);
  } else {
    if (!isPopstate) selectOperation('merge', false);
    activateView('home');
  }
  if (isPopstate && !['login', 'signin', 'signup', 'register'].includes(pathSlug)) {
    window.syncAuthRouteFromLocation?.({ isPopstate: true });
  }
}

window.addEventListener('popstate', () => applyRouteFromLocation({ isPopstate: true }));

window.formatStudioErrorMessage = function formatStudioErrorMessage(payload, fallback = 'Operation failed.', status = 0) {
  const stringifyObject = (obj) => {
    if (!obj || typeof obj !== 'object') return '';
    if (Array.isArray(obj)) {
      const joined = obj.map((item) => stringifyObject(item) || (typeof item === 'string' ? item : '')).filter(Boolean).join('; ');
      return joined;
    }
    const preferred = [obj.message, obj.error, obj.reason, obj.title, obj.detail]
      .map((val) => {
        if (typeof val === 'string') return val.trim();
        if (val && typeof val === 'object') return stringifyObject(val);
        return '';
      })
      .find(Boolean);
    return preferred || '';
  };

  let resolved = '';
  if (typeof payload === 'string') {
    resolved = payload.trim();
  } else if (payload && typeof payload === 'object') {
    if (typeof payload.detail === 'string') {
      resolved = payload.detail.trim();
    } else if (payload.detail && typeof payload.detail === 'object') {
      resolved = stringifyObject(payload.detail);
    }
    if (!resolved) {
      resolved = stringifyObject(payload);
    }
  }
  if (!resolved || /^\[object\s+[^\]]+\]$/i.test(resolved)) {
    resolved = String(fallback || 'Operation failed.');
  }
  if (Number(status) === 402 && /quota|limit|upgrade|daily/i.test(resolved) === false) {
    return `${resolved} (Free daily limit reached. Upgrade to continue.)`;
  }
  return resolved;
};

(function initTopbarHeightSync() {
  let lastHeight = 0;
  const update = () => {
    const topbar = document.querySelector('.topbar');
    if (!topbar) return;
    const height = Math.ceil(topbar.getBoundingClientRect().height || 76);
    if (height > 0 && height !== lastHeight) {
      lastHeight = height;
      document.documentElement.style.setProperty('--topbar-height', `${height}px`);
    }
  };
  window.syncPaperplaneTopbarHeight = update;
  const topbar = document.querySelector('.topbar');
  if (typeof ResizeObserver === 'function' && topbar) {
    new ResizeObserver(update).observe(topbar);
  }
  if (typeof MutationObserver === 'function' && topbar) {
    new MutationObserver(() => requestAnimationFrame(update)).observe(topbar, {
      attributes: true,
      attributeFilter: ['hidden', 'class'],
      childList: true,
      subtree: true,
      characterData: true,
    });
  }
  window.addEventListener('resize', update, { passive: true });
  update();
})();

window.addEventListener('paperplane:operations-today', (event) => {
  const count = Number(event?.detail?.usageToday);
  if (!Number.isFinite(count) || count < 0) return;
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return;
  if (state.billing && typeof state.billing === 'object') {
    state.billing.usage_today = count;
    if (typeof updateBillingUI === 'function') updateBillingUI(state.billing);
    return;
  }
  const activeTier = String(state.user?.tier || 'free').toLowerCase();
  state.billing = {
    authenticated: Boolean(state.user?.authenticated),
    tier: activeTier,
    tier_label: state.user?.tier_label || 'Free',
    is_pro: isPaidTierData(state.user),
    is_dev: Boolean(state.user?.is_dev),
    usage_today: count,
    daily_limit: isPaidTierData(state.user) ? null : Number(state.planLimits.free_operations_per_day || 10),
    ai_ops_today: 0,
    ai_daily_limit: null,
  };
  if (typeof updateBillingUI === 'function') updateBillingUI(state.billing);
});

let lastCrossTabQuotaSyncAt = 0;
async function syncCrossTabQuota({ force = false } = {}) {
  if (isPaidTierData(state.user) || isPaidTierData(state.billing)) return;
  const now = Date.now();
  if (!force && now - lastCrossTabQuotaSyncAt < 2000) return;
  lastCrossTabQuotaSyncAt = now;
  try {
    const info = await checkDailyQuotaBeforeUpload();
    if (info && Number.isFinite(Number(info.usage_today))) {
      broadcastQuotaOperationsToday(info.usage_today, { emitStorage: false });
    }
  } catch { /* non-fatal cross-tab refresh */ }
}

function applyCrossTabQuotaPayload(payload) {
  const scopeNow = typeof localWorkScope === 'function' ? localWorkScope() : 'guest';
  if (payload?.scope && payload.scope !== scopeNow) return;
  if (Number.isFinite(Number(payload?.usage_today))) {
    broadcastQuotaOperationsToday(payload.usage_today, { emitStorage: false });
  }
}

if (quotaSyncChannel) {
  quotaSyncChannel.onmessage = (event) => {
    if (event?.data) applyCrossTabQuotaPayload(event.data);
  };
}

window.addEventListener('storage', (event) => {
  if (event.key !== QUOTA_SYNC_STORAGE_KEY || !event.newValue) return;
  try {
    applyCrossTabQuotaPayload(JSON.parse(event.newValue));
  } catch { /* ignore malformed storage payload */ }
});

window.addEventListener('focus', () => {
  void syncCrossTabQuota();
});

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') void syncCrossTabQuota();
});


