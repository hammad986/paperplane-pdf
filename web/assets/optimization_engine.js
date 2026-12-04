/**
 * Paperplane PDF  -  Phase 4 Compression, Repair & OCR Engine Controller
 * ====================================================================
 * Coordinates client-side and backend execution of:
 * - Real Tesseract-backed OCR with searchable text-layer injection
 * - Measurable multi-preset compression & target file size optimization
 * - Structural PDF repair, syntax validation, and surviving page salvage
 */

'use strict';

(function () {
  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
  }

  async function studioRequestError(response, action) {
    const err = await response.json().catch(() => ({}));
    const detail = err?.detail;
    const message = (typeof detail === 'string' ? detail : detail?.message) || err?.message || `${action} failed (${response.status})`;
    const errorObj = new Error(String(message));
    if (response.status === 402 && typeof window.openUpgradeModal === 'function') {
      window.openUpgradeModal(message);
      errorObj.quotaModalOpened = true;
    }
    return errorObj;
  }

  async function preflightStudioQuotaIfNeeded(url) {
    const nonBillable = ['/api/studio/compress/analyze', '/api/studio/ocr/languages'];
    if (nonBillable.includes(url)) return;
    if (window.isPaperplanePaidAccount?.()) return;
    try {
      const statusResp = await fetch('/api/billing/status', {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: typeof AbortSignal !== 'undefined' && AbortSignal.timeout ? AbortSignal.timeout(4000) : undefined,
      });
      if (!statusResp.ok) return;
      const liveBilling = await statusResp.json();
      if (liveBilling?.tier === 'free') {
        const usage = Number(liveBilling.usage_today);
        const limit = Number(liveBilling.daily_limit ?? 10);
        if (Number.isFinite(usage) && limit >= 0 && usage >= limit) {
          const msg = 'Daily operation limit reached on Free Tier.';
          window.openUpgradeModal?.(msg);
          const quotaErr = new Error(msg);
          quotaErr.quotaModalOpened = true;
          throw quotaErr;
        }
      }
    } catch (err) {
      if (err?.quotaModalOpened || (err?.message && /daily operation limit/i.test(err.message))) throw err;
    }
  }

  async function postStudioForm(url, form, action, { timeoutMs = 60000, signal = null } = {}) {
    await preflightStudioQuotaIfNeeded(url);
    if (form instanceof FormData) {
      const studioPw = window.getPaperplaneStudioPassword?.();
      if (studioPw && !form.has('password')) form.append('password', studioPw);
      const rawFile = form.get('file');
      if (rawFile && typeof rawFile.arrayBuffer === 'function' && Number(rawFile.size || 0) <= 25 * 1024 * 1024) {
        try {
          const buf = await rawFile.arrayBuffer();
          form.set('file', new File([buf], rawFile.name || 'document.pdf', {
            type: rawFile.type || 'application/pdf',
            lastModified: rawFile.lastModified || Date.now(),
          }));
        } catch { /* Keep original File handle if cloning is unavailable. */ }
      }
    }
    const headers = {};
    const expectedUserId = String(window.getPaperplaneExpectedUserId?.() || '').trim();
    if (expectedUserId) headers['X-Paperplane-Expected-User'] = expectedUserId;

    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const onExternalAbort = () => controller?.abort(signal?.reason);
    if (signal && controller) {
      if (signal.aborted) controller.abort(signal.reason);
      else signal.addEventListener('abort', onExternalAbort, { once: true });
    }
    const effectiveTimeout = url.includes('/ocr') || url === '/api/studio/compress' ? Math.max(timeoutMs, 180000) : timeoutMs;
    const timer = controller
      ? window.setTimeout(() => controller.abort(new DOMException(`${action} timed out`, 'TimeoutError')), effectiveTimeout)
      : null;

    const doFetch = async () => fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: form,
      signal: controller?.signal,
    });
    let resp;
    try {
      resp = await doFetch();
    } catch (err) {
      if (err?.name === 'AbortError' || err?.name === 'TimeoutError') {
        throw new Error(`${action} timed out after ${Math.round(effectiveTimeout / 1000)}s. Please try again.`, { cause: err });
      }
      // Retry once bounded by the SAME AbortController signal so aborted/timed-out requests never stall silently (ID 376).
      await new Promise(resolve => setTimeout(resolve, 1200));
      if (controller?.signal?.aborted) {
        throw new Error(`${action} timed out after ${Math.round(effectiveTimeout / 1000)}s. Please try again.`, { cause: err });
      }
      resp = await doFetch();
    } finally {
      if (timer !== null) clearTimeout(timer);
      if (signal && onExternalAbort) signal.removeEventListener('abort', onExternalAbort);
    }
    const opsHeader = resp.headers?.get?.('X-Paperplane-Operations-Today');
    if (opsHeader !== null && opsHeader !== undefined && opsHeader !== '') {
      window.applyPaperplaneOperationsTodayHeader?.(opsHeader);
    }
    if (!resp.ok) {
      throw await studioRequestError(resp, action);
    }
    return resp;
  }

  class PaperplaneOptimizationController {
    constructor() {
      this.currentFile = null;
      this.installedLanguages = [];
      this.isProcessing = false;

      this.init = this.init.bind(this);
      this.openCompressModal = this.openCompressModal.bind(this);
      this.openOcrModal = this.openOcrModal.bind(this);
      this.openRepairModal = this.openRepairModal.bind(this);
    }

    init() {
      this._bindHeaderButtons();
      this._bindCompressModal();
      this._bindOcrModal();
      this._bindRepairModal();
      this._fetchInstalledLanguages();
    }

    async _fetchInstalledLanguages() {
      try {
        const resp = await fetch('/api/studio/ocr/languages');
        if (resp.ok) {
          const data = await resp.json();
          if (data && data.languages) {
            this.installedLanguages = data.languages;
            const select = document.getElementById('ocr-language-select');
            if (select) {
              select.replaceChildren();
              data.languages.forEach(l => {
                const opt = document.createElement('option');
                opt.value = l.code;
                opt.textContent = `${l.name} (${l.code})`;
                if (l.code === 'eng') opt.selected = true;
                select.appendChild(opt);
              });
            }
          }
        }
      } catch (err) {
        console.warn('Failed to query installed OCR languages:', err);
      }
    }

    _bindHeaderButtons() {
      const compBtn = document.getElementById('studio-compress-btn');
      if (compBtn) compBtn.onclick = () => this.openCompressModal();

      const ocrBtn = document.getElementById('studio-ocr-btn');
      if (ocrBtn) ocrBtn.onclick = () => this.openOcrModal();

      const repBtn = document.getElementById('studio-repair-btn');
      if (repBtn) repBtn.onclick = () => this.openRepairModal();

      const batchOcrBtn = document.getElementById('batch-ocr-btn');
      if (batchOcrBtn) {
        batchOcrBtn.onclick = () => {
          let selected = [];
          if (window.PaperplanePageOrganizer && window.PaperplanePageOrganizer.state) {
            selected = window.PaperplanePageOrganizer.state.getSelectedSorted();
          }
          this.openOcrModal(null, selected);
        };
      }
    }

    // -------------------------------------------------------------------------
    // 1. COMPRESSION MODAL & ENGINE
    // -------------------------------------------------------------------------

    _activeStudioFile() {
      return (window.PaperplaneEditor && window.PaperplaneEditor.editorState?.sourceFile) || this.currentFile || null;
    }

    _snapshotUnsavedEdits() {
      const ed = window.PaperplaneEditor;
      if (typeof ed?.editorState?.serialize !== 'function') return null;
      const objs = ed.editorState.serialize();
      if (!Array.isArray(objs) || !objs.length) return null;
      return { objects: objs, count: objs.length };
    }

    _restoreUnsavedEdits(newFile, snapshot) {
      const ed = window.PaperplaneEditor;
      if (!snapshot || !snapshot.objects?.length || !ed) return 0;
      if (typeof ed.restoreSerialized === 'function') {
        ed.restoreSerialized(snapshot.objects);
      }
      try {
        window.persistPaperplaneStudioEdits?.(newFile, ed.editorState.serialize());
      } catch { /* ignore local edit persistence failure */ }
      return snapshot.count || snapshot.objects.length;
    }

    async openCompressModal(file = null) {
      const targetFile = file || this._activeStudioFile();
      if (!targetFile) {
        window.showToast('Please open a PDF document in Studio first.', 'warning');
        return;
      }
      this.currentFile = targetFile;

      const modal = document.getElementById('compress-modal');
      if (!modal) return;

      // Reset UI stats
      document.getElementById('compress-stat-size').textContent = formatBytes(targetFile.size);
      document.getElementById('compress-stat-pages').textContent = '...';
      document.getElementById('compress-stat-images').textContent = '...';
      document.getElementById('compress-stat-raster').textContent = '...';
      document.getElementById('compress-stat-opp').textContent = 'Analyzing document structure...';
      document.getElementById('compress-analysis-badge').textContent = 'Scanning...';
      modal.hidden = false;

      // Run structural analysis with bounded timeout
      if (this._analyzeController) {
        try { this._analyzeController.abort(); } catch {}
      }
      const analyzeController = typeof AbortController === 'function' ? new AbortController() : null;
      this._analyzeController = analyzeController;
      try {
        const form = new FormData();
        form.append('file', targetFile);
        const resp = await postStudioForm('/api/studio/compress/analyze', form, 'Compression analysis', {
          timeoutMs: 30000,
          signal: analyzeController?.signal,
        });
        if (this.currentFile !== targetFile) return;
        const data = await resp.json();
        const a = data.analysis;
        document.getElementById('compress-stat-pages').textContent = a.page_count;
        document.getElementById('compress-stat-images').textContent = a.total_images;
        document.getElementById('compress-stat-raster').textContent = `${a.raster_percentage}%`;
        document.getElementById('compress-stat-opp').textContent = `${a.opportunity} (Est. ${a.estimated_reduction})`;
        document.getElementById('compress-analysis-badge').textContent = `${a.raster_percentage > 50 ? 'Raster Heavy' : 'Vector Heavy'}`;
      } catch (err) {
        if (err?.name === 'AbortError' && this.currentFile !== targetFile) return;
        document.getElementById('compress-stat-pages').textContent = '—';
        document.getElementById('compress-stat-images').textContent = '—';
        document.getElementById('compress-stat-raster').textContent = '—';
        document.getElementById('compress-stat-opp').textContent = `Analysis unavailable (${err.message || 'timeout'}). You can still compress directly below.`;
        document.getElementById('compress-analysis-badge').textContent = 'Unavailable';
      }
    }

    _bindCompressModal() {
      const modal = document.getElementById('compress-modal');
      const closeBtn = document.getElementById('modal-close-compress');
      const cancelBtn = document.getElementById('btn-cancel-compress');
      const applyBtn = document.getElementById('btn-apply-compress');
      const errorBox = document.getElementById('compress-error-box');
      const applyLabel = 'Compress PDF →';

      if (closeBtn) closeBtn.onclick = () => { modal.hidden = true; };
      if (cancelBtn) cancelBtn.onclick = () => { modal.hidden = true; };

      // Preset radio selection card toggle
      const cards = modal ? modal.querySelectorAll('.split-mode-card') : [];
      cards.forEach(card => {
        card.addEventListener('click', () => {
          cards.forEach(c => c.classList.remove('active'));
          card.classList.add('active');
          const radio = card.querySelector('input[type="radio"]');
          if (radio) radio.checked = true;
        });
      });

      if (applyBtn) {
        applyBtn.onclick = async () => {
          const activeFile = this._activeStudioFile();
          if (!activeFile || applyBtn.disabled) return;
          this.currentFile = activeFile;
          const chosenRadio = modal.querySelector('input[name="compress-preset"]:checked');
          const preset = chosenRadio ? chosenRadio.value : 'balanced';

          const targetSizeVal = parseFloat(document.getElementById('compress-target-size')?.value || '0');
          const targetUnit = document.getElementById('compress-target-unit')?.value || 'MB';
          let targetKb = null;
          if (targetSizeVal > 0) {
            targetKb = targetUnit === 'MB' ? Math.round(targetSizeVal * 1024) : Math.round(targetSizeVal);
          }

          applyBtn.disabled = true;
          applyBtn.textContent = 'Compressing…';
          if (errorBox) { errorBox.hidden = true; errorBox.textContent = ''; }
          const compProgBox = document.getElementById('compress-progress-box');
          const compProgStatus = document.getElementById('compress-progress-status');
          const compProgPct = document.getElementById('compress-progress-pct');
          const compProgBar = document.getElementById('compress-progress-bar');
          if (compProgBox) {
            compProgBox.style.display = 'block';
            compProgBox.scrollIntoView?.({ behavior: 'auto', block: 'nearest' });
          }
          if (compProgStatus) compProgStatus.textContent = `Compressing PDF with ${preset} preset…`;
          if (compProgPct) compProgPct.textContent = 'Working';
          if (compProgBar) compProgBar.style.width = '45%';
          window.showToast(`Compressing PDF with ${preset} preset…`, 'info');
          const unsavedSnapshot = this._snapshotUnsavedEdits();

          try {
            const form = new FormData();
            form.append('file', activeFile);
            form.append('preset', preset);
            if (targetKb) form.append('target_size_kb', targetKb);

            const resp = await postStudioForm('/api/studio/compress', form, 'Compression');

            if (compProgBar) compProgBar.style.width = '90%';
            if (compProgPct) compProgPct.textContent = '90%';
            if (compProgStatus) compProgStatus.textContent = 'Loading compressed PDF into Studio…';

            const origSize = parseInt(resp.headers.get('X-Original-Size') || '0', 10);
            const outSize = parseInt(resp.headers.get('X-Output-Size') || '0', 10);
            const pct = resp.headers.get('X-Percent-Saved') || '0';
            const targetAchieved = resp.headers.get('X-Target-Achieved') !== 'false';
            const compressionNote = resp.headers.get('X-Compression-Note') || '';
            const savedStr = formatBytes(origSize - outSize);

            const blob = await resp.blob();
            const compressedName = activeFile.name;
            const newFile = new File([blob], compressedName, { type: 'application/pdf' });
            this.currentFile = newFile;

            if (window.loadDocumentIntoStudio) {
              const loaded = await window.loadDocumentIntoStudio(newFile, {
                pdfPassword: window.getPaperplaneStudioPassword?.() || undefined,
              });
              if (!loaded) throw new Error('Compressed PDF could not be opened in Studio.');
            }
            const preservedCount = this._restoreUnsavedEdits(newFile, unsavedSnapshot);
            modal.hidden = true;
            const feedback = document.getElementById('studio-download-feedback');
            if (feedback) {
              const dlUrl = URL.createObjectURL(blob);
              feedback.replaceChildren();
              const msgSpan = document.createElement('span');
              msgSpan.textContent = preservedCount
                ? `Compressed PDF (${formatBytes(blob.size)}) is open in Studio (${preservedCount} unsaved annotation${preservedCount === 1 ? '' : 's'} preserved). `
                : `Compressed PDF (${formatBytes(blob.size)}) is open in Studio. `;
              const link = document.createElement('a');
              link.href = dlUrl;
              link.download = compressedName;
              link.textContent = 'Download compressed PDF';
              feedback.append(msgSpan, link);
              feedback.hidden = false;
            }
            if (!targetAchieved) {
              const actualSize = formatBytes(outSize || blob.size);
              const detail = compressionNote || `The requested target was not reached. The output is ${actualSize}.`;
              window.showToast(`${detail} Output size: ${actualSize}.`, 'warning', 6000);
            } else {
              window.showToast(`Compressed! Saved ${savedStr} (${pct}% reduction). Click Export PDF to save.`, 'success', 5000);
            }
          } catch (err) {
            const cleanErrMsg = String(err?.message || 'Unknown error').replace(/\.+\s*$/, '');
            const compProgBox = document.getElementById('compress-progress-box');
            if (compProgBox) compProgBox.style.display = 'none';
            if (errorBox) {
              errorBox.textContent = `Compression failed: ${cleanErrMsg}. Your original PDF is still open. Retry when ready.`;
              errorBox.hidden = false;
              errorBox.scrollIntoView?.({ behavior: 'auto', block: 'nearest' });
            }
            applyBtn.textContent = 'Retry Compression →';
            if (!err?.quotaModalOpened) {
              window.showToast(`Compression error: ${cleanErrMsg}`, 'error');
            }
          } finally {
            const compProgBox = document.getElementById('compress-progress-box');
            if (compProgBox && modal?.hidden) compProgBox.style.display = 'none';
            applyBtn.disabled = false;
            if (applyBtn.textContent === 'Compressing…') applyBtn.textContent = applyLabel;
          }
        };
      }
    }

    // -------------------------------------------------------------------------
    // 2. OCR MODAL & ENGINE
    // -------------------------------------------------------------------------

    openOcrModal(file = null, selectedPages = null) {
      const targetFile = file || this._activeStudioFile();
      if (!targetFile) {
        window.showToast('Please open a PDF document in Studio first.', 'warning');
        return;
      }
      this.currentFile = targetFile;
      const orgState = window.PaperplanePageOrganizer?.state;
      const orgSelected = orgState?.getSelectedSorted
        ? orgState.getSelectedSorted()
        : (orgState?.getSelectedArray ? orgState.getSelectedArray() : []);
      let resolvedSelected = Array.isArray(selectedPages) && selectedPages.length
        ? [...selectedPages]
        : (Array.isArray(orgSelected) ? [...orgSelected] : []);
      if (!resolvedSelected.length) {
        const domSelected = new Set();
        document.querySelectorAll(
          '#studio-thumbnails-container .organizer-thumb-card.selected, #organizer-grid .organizer-thumb-card.selected, #studio-thumbnails-container .studio-thumb-card.selected, #studio-thumbnails-container .thumb-card.selected'
        ).forEach(el => {
          const p = Number(el.dataset?.page || el.getAttribute?.('data-page'));
          if (Number.isInteger(p) && p > 0) domSelected.add(p);
        });
        document.querySelectorAll(
          '#studio-thumbnails-container .thumb-checkbox:checked, #organizer-grid .thumb-checkbox:checked'
        ).forEach(cb => {
          const card = cb.closest?.('[data-page]');
          const p = Number(cb.dataset?.page || card?.dataset?.page);
          if (Number.isInteger(p) && p > 0) domSelected.add(p);
        });
        if (!domSelected.size) {
          const badgeMatch = document.getElementById('batch-selection-count')?.textContent?.match(/\d+/);
          const badgeCount = badgeMatch ? Number(badgeMatch[0]) : 0;
          const totalPages = Number(orgState?.totalCount || window.state?.studio?.totalCount || 0);
          if (badgeCount > 0 && totalPages > 0 && badgeCount >= totalPages) {
            for (let pageNo = 1; pageNo <= totalPages; pageNo++) domSelected.add(pageNo);
          }
        }
        resolvedSelected = [...domSelected].sort((a, b) => a - b);
      } else {
        resolvedSelected = [...new Set(resolvedSelected.map(n => Number(n)).filter(n => Number.isInteger(n) && n > 0))].sort((a, b) => a - b);
      }
      this.selectedOcrPages = resolvedSelected;

      const modal = document.getElementById('ocr-modal');
      if (!modal) return;

      const scopeSelectedBtn = document.getElementById('ocr-scope-selected');
      if (scopeSelectedBtn) {
        if (this.selectedOcrPages.length > 0) {
          scopeSelectedBtn.textContent = `Selected Pages (${this.selectedOcrPages.length})`;
          scopeSelectedBtn.disabled = false;
        } else {
          scopeSelectedBtn.textContent = `Selected Pages (0)`;
          scopeSelectedBtn.disabled = true;
        }
      }
      this._applyOcrScopeSelection?.(
        this.selectedOcrPages.length > 0 ? 'selected' : 'scanned_only'
      );

      const progressBox = document.getElementById('ocr-progress-box');
      const progressStatus = document.getElementById('ocr-progress-status');
      const progressPct = document.getElementById('ocr-progress-pct');
      const progressBar = document.getElementById('ocr-progress-bar');
      const applyBtn = document.getElementById('btn-apply-ocr');
      if (progressBox) progressBox.style.display = 'none';
      if (progressStatus) progressStatus.textContent = 'Processing OCR...';
      if (progressPct) progressPct.textContent = '0%';
      if (progressBar) progressBar.style.width = '0%';
      if (applyBtn) { applyBtn.disabled = false; applyBtn.textContent = 'Start OCR Processing →'; }

      modal.hidden = false;
    }

    _bindOcrModal() {
      const modal = document.getElementById('ocr-modal');
      const closeBtn = document.getElementById('modal-close-ocr');
      const cancelBtn = document.getElementById('btn-cancel-ocr');
      const applyBtn = document.getElementById('btn-apply-ocr');

      if (closeBtn) closeBtn.onclick = () => { modal.hidden = true; };
      if (cancelBtn) cancelBtn.onclick = () => { modal.hidden = true; };

      const scopeScanned = document.getElementById('ocr-scope-scanned');
      const scopeAll = document.getElementById('ocr-scope-all');
      const scopeSelected = document.getElementById('ocr-scope-selected');
      this._ocrScope = 'scanned_only';

      const setScope = (btn, scopeVal, hint) => {
        [scopeScanned, scopeAll, scopeSelected].forEach(b => b && b.classList.remove('active'));
        if (btn) btn.classList.add('active');
        this._ocrScope = scopeVal;
        const hintEl = document.getElementById('ocr-scope-hint');
        if (hintEl) hintEl.textContent = hint;
      };
      this._applyOcrScopeSelection = scopeVal => {
        if (scopeVal === 'selected' && this.selectedOcrPages?.length) {
          setScope(scopeSelected, 'selected', `Processes only the ${this.selectedOcrPages.length} currently selected page(s).`);
        } else if (scopeVal === 'all') {
          setScope(scopeAll, 'all', 'Forces recognition on every page regardless of existing text.');
        } else {
          setScope(scopeScanned, 'scanned_only', 'Smart hybrid detection: skips pages that already possess clean native text.');
        }
      };

      if (scopeScanned) scopeScanned.onclick = () => this._applyOcrScopeSelection('scanned_only');
      if (scopeAll) scopeAll.onclick = () => this._applyOcrScopeSelection('all');
      if (scopeSelected) scopeSelected.onclick = () => this._applyOcrScopeSelection('selected');

      if (applyBtn) {
        applyBtn.onclick = async () => {
          const activeFile = this._activeStudioFile();
          if (!activeFile || applyBtn.disabled) return;
          this.currentFile = activeFile;

          const lang = document.getElementById('ocr-language-select')?.value || 'eng';
          const dpi = parseInt(document.getElementById('ocr-dpi-select')?.value || '150', 10);

          const progressBox = document.getElementById('ocr-progress-box');
          const progressStatus = document.getElementById('ocr-progress-status');
          const progressPct = document.getElementById('ocr-progress-pct');
          const progressBar = document.getElementById('ocr-progress-bar');

          if (progressBox) progressBox.style.display = 'block';
          applyBtn.textContent = 'Running OCR…';
          if (progressStatus) progressStatus.textContent = `Running OCR engine (${lang.toUpperCase()})...`;
          if (progressPct) progressPct.textContent = '35%';
          if (progressBar) progressBar.style.width = '35%';
          applyBtn.disabled = true;
          const unsavedSnapshot = this._snapshotUnsavedEdits();

          let ocrProgressTimer = null;
          const ocrStartMs = Date.now();
          try {
            const form = new FormData();
            form.append('file', activeFile);
            form.append('language', lang);
            form.append('dpi', dpi);

            const chosenScope = this._ocrScope || 'scanned_only';
            if (chosenScope === 'selected' && this.selectedOcrPages.length > 0) {
              form.append('pages', JSON.stringify(this.selectedOcrPages));
              form.append('mode', 'selected');
            } else {
              form.append('pages', 'all');
              form.append('mode', chosenScope);
            }

            let pctVal = 60;
            if (progressBar) progressBar.style.width = `${pctVal}%`;
            if (progressPct) progressPct.textContent = `${pctVal}%`;
            if (progressStatus) progressStatus.textContent = `Recognizing text with Tesseract (${lang.toUpperCase()})...`;

            ocrProgressTimer = window.setInterval(() => {
              pctVal = Math.min(88, pctVal + 2);
              const secs = Math.max(1, Math.round((Date.now() - ocrStartMs) / 1000));
              if (progressBar) progressBar.style.width = `${pctVal}%`;
              if (progressPct) progressPct.textContent = `${pctVal}%`;
              if (progressStatus) progressStatus.textContent = `Recognizing text with Tesseract (${lang.toUpperCase()})... ${secs}s elapsed`;
            }, 3000);

            const resp = await postStudioForm('/api/studio/ocr', form, 'OCR', { timeoutMs: 600000 });
            if (ocrProgressTimer) {
              window.clearInterval(ocrProgressTimer);
              ocrProgressTimer = null;
            }

            if (progressBar) progressBar.style.width = '90%';
            if (progressPct) progressPct.textContent = '90%';
            if (progressStatus) progressStatus.textContent = 'Loading searchable PDF into Studio…';

            const ocrdCount = resp.headers.get('X-Pages-OCRed') || '0';
            const charsCount = resp.headers.get('X-Extracted-Chars') || '0';
            const elapsed = resp.headers.get('X-Elapsed-Seconds') || '0';

            const blob = await resp.blob();
            const newFile = new File([blob], activeFile.name, { type: 'application/pdf' });
            this.currentFile = newFile;

            if (window.loadDocumentIntoStudio) {
              const loaded = await window.loadDocumentIntoStudio(newFile, {
                pdfPassword: window.getPaperplaneStudioPassword?.() || undefined,
              });
              if (!loaded) throw new Error('OCR completed, but the searchable PDF could not be opened in Studio.');
            }
            const preservedCount = this._restoreUnsavedEdits(newFile, unsavedSnapshot);
            if (progressBar) progressBar.style.width = '100%';
            if (progressPct) progressPct.textContent = '100%';
            modal.hidden = true;
            window.showToast(
              preservedCount
                ? `OCR completed in ${elapsed}s! ${ocrdCount} page(s) recognized (${charsCount} chars) · ${preservedCount} annotation(s) preserved.`
                : `OCR completed in ${elapsed}s! ${ocrdCount} page(s) recognized (${charsCount} characters). Text is now searchable via Ctrl+F.`,
              'success',
            );
          } catch (err) {
            const cleanErrMsg = String(err?.message || 'Unknown error').replace(/\.+\s*$/, '');
            if (progressStatus) progressStatus.textContent = `OCR failed: ${cleanErrMsg}. Your original PDF is unchanged. Retry when ready.`;
            if (progressPct) progressPct.textContent = 'Failed';
            if (progressBar) progressBar.style.width = '0%';
            applyBtn.textContent = 'Retry OCR →';
            if (!err?.quotaModalOpened) {
              window.showToast(`OCR error: ${cleanErrMsg}`, 'error');
            }
          } finally {
            if (ocrProgressTimer) {
              window.clearInterval(ocrProgressTimer);
              ocrProgressTimer = null;
            }
            applyBtn.disabled = false;
            if (applyBtn.textContent === 'Running OCR…') applyBtn.textContent = 'Start OCR Processing →';
          }
        };
      }
    }

    // -------------------------------------------------------------------------
    // 3. REPAIR MODAL & ENGINE
    // -------------------------------------------------------------------------

    openRepairModal(file = null) {
      const targetFile = file || this._activeStudioFile();
      if (!targetFile) {
        window.showToast('Please open a PDF document in Studio first.', 'warning');
        return;
      }
      this.currentFile = targetFile;

      const modal = document.getElementById('repair-modal');
      if (!modal) return;

      const repBox = document.getElementById('repair-report-box');
      if (repBox) repBox.style.display = 'none';

      modal.hidden = false;
    }

    _bindRepairModal() {
      const modal = document.getElementById('repair-modal');
      const closeBtn = document.getElementById('modal-close-repair');
      const cancelBtn = document.getElementById('btn-cancel-repair');
      const applyBtn = document.getElementById('btn-apply-repair');

      if (closeBtn) closeBtn.onclick = () => { modal.hidden = true; };
      if (cancelBtn) cancelBtn.onclick = () => { modal.hidden = true; };

      const cards = modal ? modal.querySelectorAll('.split-mode-card') : [];
      cards.forEach(card => {
        card.addEventListener('click', () => {
          cards.forEach(c => c.classList.remove('active'));
          card.classList.add('active');
          const radio = card.querySelector('input[type="radio"]');
          if (radio) radio.checked = true;
          if (radio && radio.value === 'validate_only') {
            applyBtn.textContent = 'Run Health Check →';
          } else {
            applyBtn.textContent = 'Execute Repair →';
          }
        });
      });

      if (applyBtn) {
        applyBtn.onclick = async () => {
          const activeFile = this._activeStudioFile();
          if (!activeFile) return;
          this.currentFile = activeFile;
          const chosenRadio = modal.querySelector('input[name="repair-mode"]:checked');
          const mode = chosenRadio ? chosenRadio.value : 'automatic';

          applyBtn.disabled = true;
          window.showToast(mode === 'validate_only' ? 'Inspecting PDF syntax...' : 'Executing document repair...', 'info');
          const unsavedSnapshot = mode === 'validate_only' ? null : this._snapshotUnsavedEdits();

          try {
            const form = new FormData();
            form.append('file', activeFile);
            form.append('mode', mode);

            const resp = await postStudioForm('/api/studio/repair', form, 'Repair');

            if (mode === 'validate_only') {
              const res = await resp.json();
              const report = res.report;
              const repBox = document.getElementById('repair-report-box');
              const badge = document.getElementById('repair-report-badge');
              const msg = document.getElementById('repair-report-msg');
              const issues = document.getElementById('repair-issues-list');

              if (repBox) repBox.style.display = 'block';
              if (badge) {
                badge.textContent = report.valid ? 'Healthy' : 'Issues Found';
                badge.style.background = report.valid ? 'rgba(34, 197, 94, 0.2)' : 'rgba(239, 68, 68, 0.2)';
                badge.style.color = report.valid ? '#22c55e' : '#ef4444';
              }
              if (msg) msg.textContent = report.message;
              if (issues) {
                const detectedIssues = Array.isArray(report.detected_issues) ? report.detected_issues : [];
                issues.replaceChildren();
                detectedIssues.forEach((issue, index) => {
                  if (index) issues.appendChild(document.createElement('br'));
                  issues.appendChild(document.createTextNode(`• ${String(issue)}`));
                });
              }
              window.showToast(report.valid ? 'Document structure is healthy!' : 'Structural issues detected.', report.valid ? 'success' : 'warning');
            } else {
              const recovered = resp.headers.get('X-Recovered-Pages') || 'all';
              const blob = await resp.blob();
              const newFile = new File([blob], activeFile.name, { type: 'application/pdf' });
              this.currentFile = newFile;

              if (window.loadDocumentIntoStudio) {
                const loaded = await window.loadDocumentIntoStudio(newFile, {
                  pdfPassword: window.getPaperplaneStudioPassword?.() || undefined,
                });
                if (!loaded) throw new Error('Repaired PDF could not be opened in Studio.');
              }
              this._restoreUnsavedEdits(newFile, unsavedSnapshot);
              modal.hidden = true;
              window.showToast(`Document repaired! ${recovered} page(s) salvaged and restored.`, 'success');
            }
          } catch (err) {
            const cleanErrMsg = String(err?.message || 'Unknown error').replace(/\.+\s*$/, '');
            if (!err?.quotaModalOpened) {
              window.showToast(`Repair error: ${cleanErrMsg}`, 'error');
            }
          } finally {
            applyBtn.disabled = false;
          }
        };
      }
    }
  }

  // Export Singleton
  window.PaperplaneOptimization = new PaperplaneOptimizationController();

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => window.PaperplaneOptimization.init());
  } else {
    window.PaperplaneOptimization.init();
  }
})();
