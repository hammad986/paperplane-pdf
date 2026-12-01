/**
 * Paperplane PDF  -  Phase 3 Professional Page Management Engine
 * =============================================================
 * Architecture:
 * - PageOrganizerState: Track page order, multi-selection, rotation, geometry
 * - PageOrganizerView: Virtualized / lazy thumbnail renderer via IntersectionObserver
 * - DragDropReorderManager: HTML5 & pointer reordering with live insertion indicators
 * - PageOperationController: Reorder, Rotate, Crop, Resize, Duplicate, Insert,
 *   Delete, Extract, Split, Cross-Document Import, and Merge
 * - History Transaction Bridge: Links page mutations to HistoryManager
 * - Local / WASM vs Server Provider: interchangeable execution paths
 */

'use strict';

(function () {
  // Utility: Unique ID generator
  function uid(prefix = 'pg') {
    return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
  }

  class PageOrganizerState {
    constructor() {
      this.pages = []; // Array of { id, pageNum, rotation, width, height, label }
      this.selectedPages = new Set(); // Set of 1-based page numbers
      this.lastSelectedPage = null; // For Shift+Click range selection
      this.activePage = 1;
      this.layoutMode = 'strip'; // 'strip' or 'grid'
      this.thumbnailCache = new Map(); // pageKey -> object URL for a JPEG Blob
      this.totalCount = 0;
    }

    setPages(totalPages, metadata = null) {
      this.totalCount = totalPages;
      this.pages = [];
      const metaPages = (metadata && metadata.pages) || [];

      for (let i = 1; i <= totalPages; i++) {
        const meta = metaPages.find(p => p.page === i) || {};
        this.pages.push({
          id: uid('page'),
          pageNum: i,
          rotation: Number.isFinite(meta.rotation) ? meta.rotation : null,
          // Unknown dimensions stay unknown until PDF.js reads the real page
          // view. Showing A4 here mislabels Letter and cropped pages.
          width: Number.isFinite(meta.width) && meta.width > 0 ? meta.width : null,
          height: Number.isFinite(meta.height) && meta.height > 0 ? meta.height : null,
          label: meta.label || String(i),
          orientation: meta.orientation || ((meta.height || 842) >= (meta.width || 595) ? 'portrait' : 'landscape')
        });
      }
      this.selectedPages.clear();
      this.lastSelectedPage = null;
    }

    getPage(pageNum) {
      return this.pages.find(p => p.pageNum === pageNum) || null;
    }

    isSelected(pageNum) {
      return this.selectedPages.has(pageNum);
    }

    select(pageNum, multi = false, range = false) {
      if (range && this.lastSelectedPage !== null) {
        const start = Math.min(this.lastSelectedPage, pageNum);
        const end = Math.max(this.lastSelectedPage, pageNum);
        for (let p = start; p <= end; p++) {
          this.selectedPages.add(p);
        }
      } else if (multi) {
        if (this.selectedPages.has(pageNum)) {
          this.selectedPages.delete(pageNum);
        } else {
          this.selectedPages.add(pageNum);
        }
        this.lastSelectedPage = pageNum;
      } else {
        this.selectedPages.clear();
        this.selectedPages.add(pageNum);
        this.lastSelectedPage = pageNum;
      }
      this.activePage = pageNum;
    }

    selectAll() {
      this.selectedPages.clear();
      for (let i = 1; i <= this.totalCount; i++) {
        this.selectedPages.add(i);
      }
    }

    deselectAll() {
      this.selectedPages.clear();
      this.lastSelectedPage = null;
    }

    invertSelection() {
      const next = new Set();
      for (let i = 1; i <= this.totalCount; i++) {
        if (!this.selectedPages.has(i)) next.add(i);
      }
      this.selectedPages = next;
    }

    getSelectedSorted() {
      return Array.from(this.selectedPages).sort((a, b) => a - b);
    }

    getSelectedArray() {
      return this.getSelectedSorted();
    }
  }

  class PaperplanePageOrganizerController {
    constructor() {
      this.state = new PageOrganizerState();
      this.pdfDoc = null;
      this.sourceFile = null;
      this.sourceName = 'document.pdf';
      this.observer = null;
      this.thumbnailRenderEpoch = 0;
      this.draggedPage = null;
      this.pointerDrag = null;
      this.isCropping = false;
      this.cropBox = { x: 72, y: 72, width: 400, height: 500 };
      this.cropActiveHandle = null;
      this.cropDragStart = null;

      // Bind methods
      this.init = this.init.bind(this);
      this.loadDocument = this.loadDocument.bind(this);
      this.renderThumbnails = this.renderThumbnails.bind(this);
    }

    init() {
      this._bindDOMEvents();
      this._bindModalEvents();
      this._initIntersectionObserver();
    }

    _bindModalEvents() {
      // Split trigger button in header
      const splitTrigger = document.getElementById('organizer-split-trigger-btn');
      if (splitTrigger) splitTrigger.onclick = () => this.openSplitModal();

      // Import trigger button in header
      const importTrigger = document.getElementById('organizer-import-trigger-btn');
      if (importTrigger) importTrigger.onclick = () => this.openCrossDocImportModal();

      // 1. Resize Modal Handlers
      const resizeModal = document.getElementById('page-resize-modal');
      const closeResize = document.getElementById('modal-close-resize');
      const cancelResize = document.getElementById('btn-cancel-resize');
      const applyResize = document.getElementById('btn-apply-resize');
      const presetSelect = document.getElementById('resize-preset-select');
      const customDimRow = document.getElementById('custom-dimensions-row');
      const portBtn = document.getElementById('resize-orient-portrait');
      const landBtn = document.getElementById('resize-orient-landscape');

      if (closeResize) closeResize.onclick = () => { resizeModal.hidden = true; };
      if (cancelResize) cancelResize.onclick = () => { resizeModal.hidden = true; };

      if (presetSelect && customDimRow) {
        presetSelect.onchange = () => {
          customDimRow.style.display = (presetSelect.value === 'custom') ? 'block' : 'none';
        };
      }

      let resizeOrientation = 'portrait';
      if (portBtn && landBtn) {
        portBtn.onclick = () => {
          resizeOrientation = 'portrait';
          portBtn.classList.add('active');
          landBtn.classList.remove('active');
        };
        landBtn.onclick = () => {
          resizeOrientation = 'landscape';
          landBtn.classList.add('active');
          portBtn.classList.remove('active');
        };
      }

      if (applyResize) {
        applyResize.onclick = async () => {
          const preset = presetSelect ? presetSelect.value : 'A4';
          const mode = document.getElementById('resize-mode-select')?.value || 'scale';
          const scope = document.querySelector('input[name="resize-scope"]:checked')?.value || 'current';

          const PRESETS = {
            'A4': { w: 595.28, h: 841.89 },
            'Letter': { w: 612.0, h: 792.0 },
            'A3': { w: 841.89, h: 1190.55 },
            'A5': { w: 419.53, h: 595.28 },
            'Legal': { w: 612.0, h: 1008.0 },
          };

          let targetW = 595.28, targetH = 841.89;
          if (preset === 'custom') {
            targetW = parseFloat(document.getElementById('resize-custom-w')?.value || '595');
            targetH = parseFloat(document.getElementById('resize-custom-h')?.value || '842');
          } else if (PRESETS[preset]) {
            targetW = PRESETS[preset].w;
            targetH = PRESETS[preset].h;
          }

          if (resizeOrientation === 'landscape' && targetW < targetH) {
            [targetW, targetH] = [targetH, targetW];
          } else if (resizeOrientation === 'portrait' && targetW > targetH) {
            [targetW, targetH] = [targetH, targetW];
          }

          let pagesParam = 'all';
          if (scope === 'current') {
            pagesParam = JSON.stringify([this.state.activePage]);
          } else if (scope === 'selected' && this.state.selectedPages.size > 0) {
            pagesParam = JSON.stringify(this.state.getSelectedSorted());
          }

          resizeModal.hidden = true;
          window.showToast('Resizing pages…', 'info');

          const newFile = await this._sendPageMutation('/api/studio/pages/resize', {
            pages: pagesParam,
            target_w: targetW,
            target_h: targetH,
            mode: mode
          });

          if (newFile) {
            await this._reloadPdfAfterMutation(newFile, this.state.activePage);
            window.showToast('Pages resized successfully.', 'success');
          }
        };
      }

      // 2. Split Modal Handlers
      const splitModal = document.getElementById('page-split-modal');
      const closeSplit = document.getElementById('modal-close-split');
      const cancelSplit = document.getElementById('btn-cancel-split');
      const applySplit = document.getElementById('btn-apply-split');

      if (closeSplit) closeSplit.onclick = () => { splitModal.hidden = true; };
      if (cancelSplit) cancelSplit.onclick = () => { splitModal.hidden = true; };

      const splitCardRanges = document.getElementById('split-card-ranges');
      const splitCardEvery = document.getElementById('split-card-every');
      if (splitCardRanges && splitCardEvery) {
        splitCardRanges.onclick = () => {
          splitCardRanges.classList.add('active');
          splitCardEvery.classList.remove('active');
          splitCardRanges.querySelector('input').checked = true;
        };
        splitCardEvery.onclick = () => {
          splitCardEvery.classList.add('active');
          splitCardRanges.classList.remove('active');
          splitCardEvery.querySelector('input').checked = true;
        };
      }

      if (applySplit) {
        applySplit.onclick = async () => {
          const mode = document.querySelector('input[name="split-mode"]:checked')?.value || 'ranges';
          let param = '';
          if (mode === 'ranges') {
            param = document.getElementById('split-param-ranges')?.value.trim() || `1-${this.state.totalCount}`;
          } else {
            param = document.getElementById('split-param-every')?.value.trim() || '2';
          }

          splitModal.hidden = true;
          window.showToast('Splitting document…', 'info');

          const form = new FormData();
          form.append('file', this.sourceFile, this.sourceName);
          form.append('mode', mode);
          form.append('param', param);
          const studioPw = window.getPaperplaneStudioPassword?.();
          if (studioPw) form.append('password', studioPw);

          try {
            const resp = await fetch('/api/studio/documents/split', { method: 'POST', body: form });
            if (!resp.ok) {
              const msg = window.readStudioResponseError
                ? await window.readStudioResponseError(resp, `Split failed (${resp.status}).`)
                : `Split failed (${resp.status}).`;
              if (msg) window.showToast(msg, 'error');
              return;
            }

            const isZip = (resp.headers.get('content-type') || '').includes('zip');
            const disposition = resp.headers.get('content-disposition') || '';
            const cdMatch = /filename\*=UTF-8''([^;]+)|filename="?([^";]+)"?/i.exec(disposition);
            const serverFilename = cdMatch ? decodeURIComponent(cdMatch[1] || cdMatch[2] || '').trim() : '';
            const cleanBase = String(this.sourceName || 'document.pdf')
              .replace(/^.*[\\/]/, '')
              .replace(/^(?:\d{1,4}[-_])?(?:[0-9a-fA-F]{16,32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})[_-]+/, '')
              .replace(/\.pdf$/i, '') || 'document';
            const blob = await resp.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = serverFilename || (isZip ? `${cleanBase}_split.zip` : `${cleanBase}_split.pdf`);
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            setTimeout(() => URL.revokeObjectURL(url), 10000);
            window.showToast('Split output downloaded successfully.', 'success');
          } catch (err) {
            window.showToast(`Split error: ${err.message}`, 'error');
          }
        };
      }

      // 3. Insert Blank Page Modal Handlers
      const insertBlankModal = document.getElementById('page-insert-blank-modal');
      const closeInsertBlank = document.getElementById('modal-close-insert-blank');
      const cancelInsertBlank = document.getElementById('btn-cancel-insert-blank');
      const applyInsertBlank = document.getElementById('btn-apply-insert-blank');
      const insPortBtn = document.getElementById('insert-orient-portrait');
      const insLandBtn = document.getElementById('insert-orient-landscape');

      if (closeInsertBlank) closeInsertBlank.onclick = () => { insertBlankModal.hidden = true; };
      if (cancelInsertBlank) cancelInsertBlank.onclick = () => { insertBlankModal.hidden = true; };

      let insertOrientation = 'portrait';
      if (insPortBtn && insLandBtn) {
        insPortBtn.onclick = () => {
          insertOrientation = 'portrait';
          insPortBtn.classList.add('active');
          insLandBtn.classList.remove('active');
        };
        insLandBtn.onclick = () => {
          insertOrientation = 'landscape';
          insLandBtn.classList.add('active');
          insPortBtn.classList.remove('active');
        };
      }

      if (applyInsertBlank) {
        applyInsertBlank.onclick = async () => {
          const placement = document.getElementById('insert-placement-select')?.value || 'after_current';
          const preset = document.getElementById('insert-preset-select')?.value || 'A4';

          const PRESETS = {
            'A4': { w: 595, h: 842 },
            'Letter': { w: 612, h: 792 },
            'A3': { w: 842, h: 1191 },
            'Legal': { w: 612, h: 1008 },
          };
          const size = PRESETS[preset] || { w: 595, h: 842 };

          let afterPage = this.state.activePage;
          if (placement === 'before_current') afterPage = Math.max(0, this.state.activePage - 1);
          else if (placement === 'start') afterPage = 0;
          else if (placement === 'end') afterPage = this.state.totalCount;

          insertBlankModal.hidden = true;
          await this.insertBlankPage(afterPage, size.w, size.h, insertOrientation);
        };
      }

      // 4. Cross-Document Import Modal Handlers
      const importModal = document.getElementById('cross-doc-import-modal');
      const closeImport = document.getElementById('modal-close-import');
      const cancelImport = document.getElementById('btn-cancel-import');
      const applyImport = document.getElementById('btn-apply-import');
      const dropzone = document.getElementById('import-secondary-dropzone');
      const fileInput = document.getElementById('import-secondary-file-input');
      const previewArea = document.getElementById('import-preview-area');
      const thumbGrid = document.getElementById('import-thumbnails-grid');
      const docNameLabel = document.getElementById('import-doc-name');
      const selAllImportBtn = document.getElementById('import-select-all-btn');
      const deselImportBtn = document.getElementById('import-deselect-all-btn');

      let secondaryFile = null;
      let secondaryDoc = null;
      const secondarySelectedPages = new Set();

      if (closeImport) closeImport.onclick = () => { importModal.hidden = true; };
      if (cancelImport) cancelImport.onclick = () => { importModal.hidden = true; };

      if (dropzone && fileInput) {
        dropzone.onclick = () => fileInput.click();
        dropzone.ondragover = (e) => { e.preventDefault(); dropzone.style.borderColor = 'var(--accent)'; };
        dropzone.ondragleave = () => { dropzone.style.borderColor = 'var(--studio-border)'; };
        dropzone.ondrop = (e) => {
          e.preventDefault();
          dropzone.style.borderColor = 'var(--studio-border)';
          if (e.dataTransfer.files && e.dataTransfer.files[0]) {
            handleSecondaryFile(e.dataTransfer.files[0]);
          }
        };

        fileInput.onchange = (e) => {
          if (e.target.files && e.target.files[0]) {
            handleSecondaryFile(e.target.files[0]);
          }
        };
      }

      const handleSecondaryFile = async (f) => {
        secondaryFile = f;
        if (docNameLabel) docNameLabel.textContent = `${f.name} (Loading…)`;
        try {
          const pdfjsLib = await window.PaperplanePdfRuntime.ensurePdfJs();
          const ab = await f.arrayBuffer();
          secondaryDoc = await pdfjsLib.getDocument({ data: ab, isEvalSupported: false }).promise;
          const numPages = secondaryDoc.numPages;
          if (docNameLabel) docNameLabel.textContent = `${f.name} (${numPages} pages)`;
          if (previewArea) previewArea.style.display = 'block';

          // Render secondary thumbnails
          if (thumbGrid) {
            thumbGrid.replaceChildren();
            secondarySelectedPages.clear();
            for (let i = 1; i <= numPages; i++) {
              secondarySelectedPages.add(i); // default: all checked
              const card = document.createElement('div');
              card.className = 'import-thumb-item selected';
              card.dataset.page = i;

              const cb = document.createElement('input');
              cb.type = 'checkbox';
              cb.checked = true;

              const label = document.createElement('span');
              label.textContent = `P.${i}`;

              const canvas = document.createElement('canvas');
              card.appendChild(cb);
              card.appendChild(canvas);
              card.appendChild(label);

              // Render small thumbnail
              secondaryDoc.getPage(i).then(page => {
                const vp = page.getViewport({ scale: 0.18 });
                canvas.width = vp.width;
                canvas.height = vp.height;
                page.render({ canvasContext: canvas.getContext('2d'), viewport: vp });
              });

              card.onclick = (e) => {
                if (e.target !== cb) cb.checked = !cb.checked;
                if (cb.checked) {
                  secondarySelectedPages.add(i);
                  card.classList.add('selected');
                } else {
                  secondarySelectedPages.delete(i);
                  card.classList.remove('selected');
                }
                if (applyImport) applyImport.disabled = (secondarySelectedPages.size === 0);
              };

              thumbGrid.appendChild(card);
            }
          }

          if (applyImport) applyImport.disabled = false;
        } catch (err) {
          window.showToast(`Could not load secondary PDF: ${err.message}`, 'error');
        }
      };

      if (selAllImportBtn && thumbGrid) {
        selAllImportBtn.onclick = () => {
          if (!secondaryDoc) return;
          secondarySelectedPages.clear();
          for (let i = 1; i <= secondaryDoc.numPages; i++) secondarySelectedPages.add(i);
          thumbGrid.querySelectorAll('.import-thumb-item').forEach(c => {
            c.classList.add('selected');
            c.querySelector('input').checked = true;
          });
          if (applyImport) applyImport.disabled = false;
        };
      }

      if (deselImportBtn && thumbGrid) {
        deselImportBtn.onclick = () => {
          secondarySelectedPages.clear();
          thumbGrid.querySelectorAll('.import-thumb-item').forEach(c => {
            c.classList.remove('selected');
            c.querySelector('input').checked = false;
          });
          if (applyImport) applyImport.disabled = true;
        };
      }

      if (applyImport) {
        applyImport.onclick = async () => {
          if (!secondaryFile || secondarySelectedPages.size === 0) {
            window.showToast('Please select at least one page to import.', 'error');
            return;
          }

          const target = document.getElementById('import-target-select')?.value || 'after_current';
          let insertAfter = parseInt(importModal.dataset.insertAfter || String(this.state.activePage), 10);
          if (target === 'beginning') insertAfter = 0;
          else if (target === 'end') insertAfter = this.state.totalCount;

          const chosenPages = Array.from(secondarySelectedPages).sort((a, b) => a - b);
          importModal.hidden = true;
          window.showToast(`Importing ${chosenPages.length} page(s)…`, 'info');

          const form = new FormData();
          form.append('base_file', this.sourceFile, this.sourceName);
          form.append('import_file', secondaryFile, secondaryFile.name);
          form.append('pages', JSON.stringify(chosenPages));
          form.append('insert_after_page', insertAfter);
          const studioPw = window.getPaperplaneStudioPassword?.();
          if (studioPw) form.append('password', studioPw);

          try {
            const resp = await fetch('/api/studio/pages/import', { method: 'POST', body: form });
            if (!resp.ok) {
              const msg = window.readStudioResponseError
                ? await window.readStudioResponseError(resp, `Import failed (${resp.status}).`)
                : `Import failed (${resp.status}).`;
              if (msg) window.showToast(msg, 'error');
              return;
            }

            const blob = await resp.blob();
            const newFile = new File([blob], this.sourceName, { type: 'application/pdf' });
            await this._reloadPdfAfterMutation(newFile, insertAfter + 1);
            window.showToast(`Imported ${chosenPages.length} page(s) successfully.`, 'success');
          } catch (err) {
            window.showToast(`Import error: ${err.message}`, 'error');
          }
        };
      }
    }

    _initIntersectionObserver() {
      if (this.observer) this.observer.disconnect();

      this.observer = new IntersectionObserver((entries, obs) => {
        entries.forEach(entry => {
          if (entry.isIntersecting) {
            const card = entry.target;
            const pageNum = parseInt(card.dataset.page, 10);
            this._renderCardCanvas(card, pageNum);
            obs.unobserve(card);
          }
        });
      }, {
        root: document.getElementById('studio-thumbnails-container'),
        rootMargin: '0px 0px',
        threshold: 0.01
      });
    }

    _clearThumbnailCache() {
      for (const url of this.state.thumbnailCache.values()) {
        if (typeof url === 'string' && url.startsWith('blob:')) {
          try { URL.revokeObjectURL(url); } catch { /* already released */ }
        }
      }
      this.state.thumbnailCache.clear();
    }

    loadDocument(pdfDoc, file, name, totalPages, metadata = null) {
      this.pdfDoc = pdfDoc;
      this.sourceFile = file;
      this.sourceName = name || (file && file.name) || 'document.pdf';
      if (this.observer) this.observer.disconnect();
      this._clearThumbnailCache();
      this.state.setPages(totalPages, metadata);

      const countBadge = document.getElementById('studio-page-count');
      if (countBadge) countBadge.textContent = totalPages;

      this._renderPromise = this.renderThumbnails();
      this._updateBatchToolbar();
    }

    async renderThumbnails() {
      const container = document.getElementById('studio-thumbnails-container');
      if (!container) return;
      const renderEpoch = ++this.thumbnailRenderEpoch;
      container.replaceChildren();

      if (this.state.totalCount === 0) {
        container.innerHTML = '<div class="organizer-empty-msg">No pages loaded</div>';
        return;
      }

      // Container toolbar for view toggle & select all
      const topBar = document.createElement('div');
      topBar.className = 'organizer-subnav';
      topBar.innerHTML = `
        <div class="organizer-subnav-left">
          <button type="button" class="org-sub-btn" id="org-select-all-btn" title="Select All (Ctrl+A)">Select All</button>
          <button type="button" class="org-sub-btn" id="org-invert-btn" title="Invert Selection">Invert</button>
        </div>
        <div class="organizer-subnav-right">
          <button type="button" class="org-layout-btn ${this.state.layoutMode === 'strip' ? 'active' : ''}" id="org-strip-view-btn" title="Vertical Strip View"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1.5"/><circle cx="4" cy="12" r="1.5"/><circle cx="4" cy="18" r="1.5"/></svg></button>
          <button type="button" class="org-layout-btn ${this.state.layoutMode === 'grid' ? 'active' : ''}" id="org-grid-view-btn" title="2-Column Grid View"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg></button>
        </div>
      `;
      container.appendChild(topBar);

      // Cards list container
      const grid = document.createElement('div');
      grid.className = `organizer-grid ${this.state.layoutMode === 'grid' ? 'grid-mode' : 'strip-mode'}`;
      grid.id = 'organizer-grid';

      // Insertion indicator bar (drag-and-drop target line)
      const dropIndicator = document.createElement('div');
      dropIndicator.className = 'organizer-drop-indicator';
      dropIndicator.id = 'organizer-drop-indicator';
      dropIndicator.style.display = 'none';
      grid.appendChild(dropIndicator);

      const resolveClosestCardAtPoint = (clientX, clientY) => {
        if (typeof document.elementsFromPoint === 'function') {
          const stack = document.elementsFromPoint(clientX, clientY);
          for (const el of stack) {
            const c = el?.closest?.('.organizer-thumb-card');
            if (c && grid.contains(c) && !c.classList.contains('dragging')) {
              const rect = c.getBoundingClientRect();
              if (rect.width > 0 && rect.height > 0) return { card: c, rect };
            }
          }
        }
        const direct = document.elementFromPoint(clientX, clientY)?.closest?.('.organizer-thumb-card');
        if (direct && grid.contains(direct) && !direct.classList.contains('dragging')) {
          const rect = direct.getBoundingClientRect();
          if (rect.width > 0 && rect.height > 0) return { card: direct, rect };
        }
        const allCards = Array.from(grid.querySelectorAll('.organizer-thumb-card'));
        let best = null;
        let bestDist = Infinity;
        for (const c of allCards) {
          if (c.classList.contains('dragging')) continue;
          const r = c.getBoundingClientRect();
          if (!r || r.width <= 0 || r.height <= 0) continue;
          const cx = r.left + r.width / 2;
          const cy = r.top + r.height / 2;
          const dist = Math.hypot(clientX - cx, clientY - cy);
          if (dist < bestDist) {
            bestDist = dist;
            best = { card: c, rect: r };
          }
        }
        return best;
      };
      this._resolveClosestCardAtPoint = resolveClosestCardAtPoint;

      grid.addEventListener('dragenter', (e) => {
        if (!this.draggedPage) return;
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
      });
      grid.addEventListener('dragover', (e) => {
        if (!this.draggedPage) return;
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
        if (!e.target.closest?.('.organizer-thumb-card')) {
          const hit = resolveClosestCardAtPoint(e.clientX, e.clientY);
          if (hit?.card) this._updateDropIndicator(hit.card, e);
        }
      });
      grid.addEventListener('drop', (e) => {
        if (!this.draggedPage || e.target.closest?.('.organizer-thumb-card')) return;
        e.preventDefault();
        const hit = resolveClosestCardAtPoint(e.clientX, e.clientY);
        if (!hit?.card) return;
        const targetPage = parseInt(hit.card.dataset.page, 10);
        const isAfter = this._computeDropIsAfter(hit.card, e.clientX, e.clientY);
        this._executeDropReorder(targetPage, isAfter);
      });

      container.appendChild(topBar);
      container.appendChild(grid);
      this._bindSubnavEvents();

      let batch = document.createDocumentFragment();
      let batchDeadline = performance.now() + 40;
      for (let index = 0; index < this.state.pages.length; index += 1) {
        const p = this.state.pages[index];
        const pageNum = index + 1;
        const card = document.createElement('div');
        card.className = `organizer-thumb-card ${pageNum === this.state.activePage ? 'active' : ''} ${this.state.isSelected(pageNum) ? 'selected' : ''}`;
        card.dataset.page = pageNum;
        card.draggable = true;
        card.tabIndex = 0;
        card.setAttribute('role', 'option');
        card.setAttribute('aria-selected', this.state.isSelected(pageNum) ? 'true' : 'false');

        // Checkbox & Grip Handle
        const header = document.createElement('div');
        header.className = 'thumb-header';
        const grip = document.createElement('button');
        grip.type = 'button';
        grip.className = 'thumb-grip';
        grip.title = `Drag to reorder page ${pageNum}`;
        grip.setAttribute('aria-label', `Drag page ${pageNum} to reorder`);
        grip.textContent = '⠿';
        const checkboxLabel = document.createElement('label');
        checkboxLabel.className = 'thumb-checkbox-label';
        checkboxLabel.title = 'Select page';
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.className = 'thumb-checkbox';
        checkbox.checked = this.state.isSelected(pageNum);
        const checkboxDecoration = document.createElement('span');
        checkboxDecoration.className = 'thumb-checkbox-custom';
        checkboxLabel.append(checkbox, checkboxDecoration);
        const pageLabel = document.createElement('span');
        pageLabel.className = 'thumb-page-num';
        pageLabel.textContent = String(p.label || pageNum);
        header.append(grip, checkboxLabel, pageLabel);
        card.appendChild(header);

        // Preview Wrapper (Canvas Placeholder)
        const previewWrap = document.createElement('div');
        previewWrap.className = 'thumb-preview-wrap';
        previewWrap.draggable = false;
        previewWrap.innerHTML = `
          <div class="thumb-skeleton" draggable="false">
            <div class="thumb-spinner"></div>
            <span>Page ${pageNum}</span>
          </div>
        `;
        card.appendChild(previewWrap);

        // Footer & Quick Actions
        const footer = document.createElement('div');
        footer.className = 'thumb-footer';
        footer.innerHTML = `
          <div class="thumb-meta-text">${p.width && p.height ? `${Math.round(p.width)}×${Math.round(p.height)}pt` : 'Reading page size…'}</div>
          <div class="thumb-quick-actions">
            <button type="button" class="thumb-mini-btn btn-rotate-quick" title="Rotate 90° Clockwise" aria-label="Rotate 90 degrees clockwise">↷</button>
            <button type="button" class="thumb-mini-btn btn-dup-quick" title="Duplicate Page" aria-label="Duplicate Page">⧉</button>
            <button type="button" class="thumb-mini-btn btn-del-quick" title="Delete Page" aria-label="Delete Page">Delete</button>
          </div>
        `;
        card.appendChild(footer);

        // Bind Card Events
        this._bindCardEvents(card, pageNum);

        batch.appendChild(card);

        // Observe card for lazy loading
        if (this.observer) {
          this.observer.observe(card);
        }
        if (performance.now() >= batchDeadline || index === this.state.pages.length - 1) {
          if (renderEpoch !== this.thumbnailRenderEpoch) return;
          grid.appendChild(batch);
          batch = document.createDocumentFragment();
          if (index < this.state.pages.length - 1) {
            if (typeof window.scheduler?.yield === 'function') await window.scheduler.yield();
            else await new Promise(resolve => setTimeout(resolve, 0));
            if (renderEpoch !== this.thumbnailRenderEpoch) return;
            batchDeadline = performance.now() + 40;
          }
        }
      }
      void this._prefetchPageDimensions(renderEpoch, grid);
    }

    async _prefetchPageDimensions(renderEpoch, grid) {
      if (!this.pdfDoc) return;
      const sourceDoc = this.pdfDoc;
      for (let i = 0; i < this.state.pages.length; i += 1) {
        if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch) return;
        const pageState = this.state.pages[i];
        const pageNum = i + 1;
        if (pageState?.width && pageState?.height) continue;
        try {
          const page = await sourceDoc.getPage(pageNum);
          if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch) return;
          const nativeRotate = Number(page.rotate) || 0;
          const pageRotation = Number.isFinite(pageState?.rotation) ? pageState.rotation : nativeRotate;
          const baseVp = pageRotation !== nativeRotate
            ? page.getViewport({ scale: 1.0, rotation: pageRotation })
            : page.getViewport({ scale: 1.0 });
          if (pageState && Number.isFinite(baseVp.width) && Number.isFinite(baseVp.height) && baseVp.width > 0 && baseVp.height > 0) {
            pageState.width = baseVp.width;
            pageState.height = baseVp.height;
            pageState.orientation = baseVp.height >= baseVp.width ? 'portrait' : 'landscape';
            const card = grid.querySelector(`.organizer-thumb-card[data-page="${pageNum}"]`);
            const sizeLabel = card?.querySelector('.thumb-meta-text');
            if (sizeLabel) sizeLabel.textContent = `${Math.round(baseVp.width)}×${Math.round(baseVp.height)}pt`;
          }
        } catch {
          // Leave fallback label if a single page metadata probe fails.
        }
        if ((i + 1) % 6 === 0) {
          await new Promise(resolve => setTimeout(resolve, 0));
        }
      }
    }

    async _renderCardCanvas(card, pageNum) {
      if (!this.pdfDoc) return;
      const sourceDoc = this.pdfDoc;
      const renderEpoch = this.thumbnailRenderEpoch;
      const previewWrap = card.querySelector('.thumb-preview-wrap');
      if (!previewWrap) return;

      const pageState = this.state.getPage(pageNum);
      if (Number.isFinite(pageState?.rotation)) {
        const knownCacheKey = `p_${pageNum}_rot_${pageState.rotation}`;
        if (this.state.thumbnailCache.has(knownCacheKey)) {
          const cachedImg = document.createElement('img');
          cachedImg.className = 'thumb-rendered-img';
          cachedImg.draggable = false;
          cachedImg.src = this.state.thumbnailCache.get(knownCacheKey);
          previewWrap.replaceChildren(cachedImg);
          return;
        }
      }

      try {
        const page = await sourceDoc.getPage(pageNum);
        if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
        const nativeRotate = Number(page.rotate) || 0;
        const pageRotation = Number.isFinite(pageState?.rotation)
          ? pageState.rotation
          : nativeRotate;
        if (pageState) pageState.rotation = pageRotation;
        const cacheKey = `p_${pageNum}_rot_${pageRotation}`;
        if (this.state.thumbnailCache.has(cacheKey)) {
          const cachedImg = document.createElement('img');
          cachedImg.className = 'thumb-rendered-img';
          cachedImg.draggable = false;
          cachedImg.src = this.state.thumbnailCache.get(cacheKey);
          previewWrap.replaceChildren(cachedImg);
          return;
        }
        const baseVp = pageRotation !== nativeRotate
          ? page.getViewport({ scale: 1.0, rotation: pageRotation })
          : page.getViewport({ scale: 1.0 });
        if (pageState && Number.isFinite(baseVp.width) && Number.isFinite(baseVp.height) && baseVp.width > 0 && baseVp.height > 0) {
          pageState.width = baseVp.width;
          pageState.height = baseVp.height;
          pageState.orientation = baseVp.height >= baseVp.width ? 'portrait' : 'landscape';
          const sizeLabel = card.querySelector('.thumb-meta-text');
          if (sizeLabel) sizeLabel.textContent = `${Math.round(baseVp.width)}×${Math.round(baseVp.height)}pt`;
        }
        // Calculate thumbnail scale to fit ~120px width
        const thumbScale = Math.min(0.28, 120 / baseVp.width);
        const viewport = page.getViewport({ scale: thumbScale, rotation: pageRotation });

        const canvas = document.createElement('canvas');
        canvas.className = 'thumb-rendered-canvas';
        canvas.width = Math.max(1, Math.floor(viewport.width));
        canvas.height = Math.max(1, Math.floor(viewport.height));
        const ctx = canvas.getContext('2d');

        const rotation = pageRotation;
        const renderSession = window.PaperplanePdfRuntime?.getStudioRenderSession?.();
        let renderedBitmap = null;
        if (renderSession) {
          try {
            const rendered = await renderSession.renderPage(pageNum, thumbScale, 1, rotation).promise;
            renderedBitmap = rendered.bitmap;
            if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
            ctx.drawImage(renderedBitmap, 0, 0, canvas.width, canvas.height);
          } catch (error) {
            // A failed thumbnail request must not tear down the shared Studio
            // renderer while a visible page or other thumbnail is in flight.
            // Fall back for this card and let the session serve later work.
            window.__studioRenderWorkerFailure ||= `thumbnail ${pageNum}: ${String(error?.message || error)}`;
            if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
            await page.render({ canvasContext: ctx, viewport }).promise;
          } finally {
            renderedBitmap?.close?.();
          }
        } else await page.render({ canvasContext: ctx, viewport }).promise;
        if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;

        // JPEG encoding via toBlob is asynchronous; data URLs synchronously
        // encode every visible thumbnail on the main thread.
        const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.85));
        if (!blob) throw new Error('Could not encode page thumbnail');
        if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
        const objectUrl = URL.createObjectURL(blob);
        this.state.thumbnailCache.set(cacheKey, objectUrl);

        const img = document.createElement('img');
        img.className = 'thumb-rendered-img';
        img.draggable = false;
        img.src = objectUrl;
        img.alt = `Page ${pageNum}`;
        previewWrap.replaceChildren(img);
      } catch (err) {
        if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected || err?.name === 'RenderingCancelledException') {
          return;
        }
        try {
          const fallbackPage = await sourceDoc.getPage(pageNum);
          if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
          const fallbackRot = Number.isFinite(pageState?.rotation) ? pageState.rotation : (Number(fallbackPage.rotate) || 0);
          const fallbackBase = fallbackPage.getViewport({ scale: 1.0, rotation: fallbackRot });
          const fallbackScale = Math.min(0.28, 120 / fallbackBase.width);
          const fallbackVp = fallbackPage.getViewport({ scale: fallbackScale, rotation: fallbackRot });
          const fallbackCanvas = document.createElement('canvas');
          fallbackCanvas.className = 'thumb-rendered-canvas';
          fallbackCanvas.width = Math.max(1, Math.floor(fallbackVp.width));
          fallbackCanvas.height = Math.max(1, Math.floor(fallbackVp.height));
          await fallbackPage.render({ canvasContext: fallbackCanvas.getContext('2d'), viewport: fallbackVp }).promise;
          if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
          previewWrap.replaceChildren(fallbackCanvas);
        } catch {
          if (sourceDoc !== this.pdfDoc || renderEpoch !== this.thumbnailRenderEpoch || !card.isConnected) return;
          previewWrap.innerHTML = `<div class="thumb-err">Error</div>`;
        }
      }
    }

    _bindCardEvents(card, pageNum) {
      // Click selection
      card.addEventListener('click', (e) => {
        if (this._suppressCardClickUntil && performance.now() < this._suppressCardClickUntil) {
          e.preventDefault();
          e.stopPropagation();
          return;
        }
        if (e.target.closest('.thumb-mini-btn')) return; // Ignore quick action buttons
        if (e.target.closest('.thumb-checkbox-label')) {
          e.stopPropagation();
          this.state.select(pageNum, true, false);
          this._updateCardStates();
          this._updateBatchToolbar();
          return;
        }

        const isCtrl = e.ctrlKey || e.metaKey;
        const isShift = e.shiftKey;

        this.state.select(pageNum, isCtrl, isShift);
        this._updateCardStates();
        this._updateBatchToolbar();

        // Switch viewer canvas to this page
        if (window.jumpToStudioPage) window.jumpToStudioPage(pageNum);
        else if (window.renderStudioPage) window.renderStudioPage(pageNum);
      });

      // Keyboard navigation (Arrow keys, Enter, Alt+Arrow for reorder)
      card.addEventListener('keydown', (e) => {
        if (e.altKey && (e.key === 'ArrowUp' || e.key === 'ArrowLeft')) {
          e.preventDefault();
          this.moveSelected(-1);
        } else if (e.altKey && (e.key === 'ArrowDown' || e.key === 'ArrowRight')) {
          e.preventDefault();
          this.moveSelected(1);
        } else if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          this.state.select(pageNum, e.ctrlKey || e.metaKey, e.shiftKey);
          this._updateCardStates();
          this._updateBatchToolbar();
          if (window.jumpToStudioPage) window.jumpToStudioPage(pageNum);
          else if (window.renderStudioPage) window.renderStudioPage(pageNum);
        }
      });

      // Context menu
      card.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        if (!this.state.isSelected(pageNum)) {
          this.state.select(pageNum, false, false);
          this._updateCardStates();
          this._updateBatchToolbar();
        }
        this._showContextMenu(e.clientX, e.clientY, pageNum);
      });

      // Quick Actions
      const rotBtn = card.querySelector('.btn-rotate-quick');
      if (rotBtn) {
        rotBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.rotatePages([pageNum], 90);
        });
      }

      const dupBtn = card.querySelector('.btn-dup-quick');
      if (dupBtn) {
        dupBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.duplicatePages([pageNum]);
        });
      }

      const delBtn = card.querySelector('.btn-del-quick');
      if (delBtn) {
        delBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.deletePages([pageNum]);
        });
      }

      card.addEventListener('selectstart', e => e.preventDefault());

      // Drag and Drop
      card.addEventListener('dragstart', (e) => {
        if (this.pointerDrag || e.target?.closest?.('.thumb-grip')) {
          e.preventDefault();
          return;
        }
        this.draggedPage = pageNum;
        if (!this.state.isSelected(pageNum)) {
          this.state.select(pageNum, false, false);
          this._updateCardStates();
          this._updateBatchToolbar();
        }
        card.classList.add('dragging');
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/plain', String(pageNum));
      });

      card.addEventListener('dragend', () => {
        card.classList.remove('dragging');
        this._hideDropIndicator();
        const clearedPage = pageNum;
        window.setTimeout(() => {
          if (this.draggedPage === clearedPage) this.draggedPage = null;
        }, 0);
      });

      card.addEventListener('dragenter', (e) => {
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
      });

      card.addEventListener('dragover', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
        this._updateDropIndicator(card, e);
      });

      card.addEventListener('drop', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const rawPage = e.dataTransfer?.getData('text/plain');
        if (!this.draggedPage && rawPage) this.draggedPage = parseInt(rawPage, 10);
        const targetPage = parseInt(card.dataset.page, 10);
        const isAfter = this._computeDropIsAfter(card, e.clientX, e.clientY);
        this._executeDropReorder(targetPage, isAfter);
      });

      // Pointer-driven drag-and-drop works reliably across the entire card AND
      // the grip handle on desktop mouse, touch, pen, and headless Chromium,
      // while native dragstart/drop remains active for synthetic DragEvents.
      const dragHandle = card.querySelector('.thumb-grip');
      if (dragHandle) {
        dragHandle.draggable = false;
        dragHandle.style.touchAction = 'none';
        dragHandle.addEventListener('mousedown', e => {
          e.preventDefault();
        });
        dragHandle.addEventListener('click', e => {
          e.preventDefault();
          e.stopPropagation();
        });
      }
      card.addEventListener('mousedown', e => {
        if (e.button !== 0 || e.target?.closest?.('.thumb-grip, .thumb-mini-btn, .thumb-checkbox-label, input, select')) return;
        e.preventDefault();
      });
      card.addEventListener('pointerdown', e => {
        if (e.button !== undefined && e.button !== 0) return;
        if (e.target?.closest?.('.thumb-mini-btn, .thumb-checkbox-label, input, select')) return;
        const viaGrip = Boolean(e.target?.closest?.('.thumb-grip'));
        if (viaGrip) {
          e.preventDefault();
          e.stopPropagation();
        }
        card.draggable = false;
        this.draggedPage = pageNum;
        const cleanupWindowListeners = () => {
          window.removeEventListener('pointermove', onWindowPointerMove);
          window.removeEventListener('pointerup', onWindowPointerUp);
          window.removeEventListener('pointercancel', onWindowPointerCancel);
        };
        const onWindowPointerMove = moveEvent => {
          const drag = this.pointerDrag;
          if (!drag || moveEvent.pointerId !== drag.pointerId) return;
          if (!drag.moved && Math.hypot(moveEvent.clientX - drag.startX, moveEvent.clientY - drag.startY) >= 5) {
            drag.moved = true;
            if (!this.state.isSelected(pageNum)) {
              this.state.select(pageNum, false, false);
              this._updateCardStates();
              this._updateBatchToolbar();
            }
            card.classList.add('dragging');
            try { card.setPointerCapture(drag.pointerId); } catch { /* capture may be unavailable */ }
          }
          if (!drag.moved) return;
          moveEvent.preventDefault();
          const scrollCandidates = [
            document.getElementById('organizer-grid'),
            document.getElementById('studio-thumbnails-container'),
            document.querySelector('.studio-sidebar-scroll'),
            document.getElementById('organizer-grid')?.parentElement,
          ].filter(Boolean);
          for (const scrollContainer of scrollCandidates) {
            if (scrollContainer.scrollHeight > scrollContainer.clientHeight + 2) {
              const sRect = scrollContainer.getBoundingClientRect();
              if (sRect.height > 0 && moveEvent.clientY < sRect.top + 48) {
                scrollContainer.scrollTop = Math.max(0, scrollContainer.scrollTop - 28);
                break;
              } else if (sRect.height > 0 && moveEvent.clientY > sRect.bottom - 48) {
                scrollContainer.scrollTop = Math.min(scrollContainer.scrollHeight, scrollContainer.scrollTop + 28);
                break;
              }
            }
          }
          const hit = this._resolveClosestCardAtPoint?.(moveEvent.clientX, moveEvent.clientY);
          const rawEl = document.elementFromPoint(moveEvent.clientX, moveEvent.clientY);
          const directCard = rawEl?.closest?.('.organizer-thumb-card');
          const targetCard = hit?.card || (directCard && !directCard.classList.contains('dragging') ? directCard : null);
          if (!targetCard) return;
          drag.targetPage = parseInt(targetCard.dataset.page, 10);
          drag.isAfter = this._computeDropIsAfter(targetCard, moveEvent.clientX, moveEvent.clientY);
          this._updateDropIndicator(targetCard, moveEvent);
        };
        const finishPointerDrag = (endEvent, cancelled = false) => {
          const drag = this.pointerDrag;
          if (!drag || endEvent.pointerId !== drag.pointerId) return;
          cleanupWindowListeners();
          this.pointerDrag = null;
          if (!drag.moved && Math.hypot(endEvent.clientX - drag.startX, endEvent.clientY - drag.startY) >= 5) {
            drag.moved = true;
          }
          if (!cancelled && drag.moved) {
            this._suppressCardClickUntil = performance.now() + 400;
            const hit = this._resolveClosestCardAtPoint?.(endEvent.clientX, endEvent.clientY);
            const finalCard = hit?.card;
            if (finalCard) {
              const parsedPage = parseInt(finalCard.dataset.page, 10);
              if (parsedPage) {
                drag.targetPage = parsedPage;
                drag.isAfter = this._computeDropIsAfter(finalCard, endEvent.clientX, endEvent.clientY);
              }
            }
            if (drag.sourceCard) {
              drag.sourceCard.draggable = true;
              drag.sourceCard.classList.remove('dragging');
            }
            this._hideDropIndicator();
            if (drag.targetPage && drag.targetPage !== drag.sourcePage) {
              this.draggedPage = drag.sourcePage;
              this._executeDropReorder(drag.targetPage, drag.isAfter);
            }
          } else {
            if (drag.sourceCard) {
              drag.sourceCard.draggable = true;
              drag.sourceCard.classList.remove('dragging');
            }
            this._hideDropIndicator();
            if (!cancelled && Math.hypot(endEvent.clientX - drag.startX, endEvent.clientY - drag.startY) >= 4) {
              this._suppressCardClickUntil = performance.now() + 400;
              const hit = this._resolveClosestCardAtPoint?.(endEvent.clientX, endEvent.clientY);
              const parsedPage = hit?.card ? parseInt(hit.card.dataset.page, 10) : 0;
              if (parsedPage && parsedPage !== drag.sourcePage) {
                this.draggedPage = drag.sourcePage;
                this._executeDropReorder(parsedPage, this._computeDropIsAfter(hit.card, endEvent.clientX, endEvent.clientY));
              }
            }
          }
          this.draggedPage = null;
          if (card.hasPointerCapture?.(endEvent.pointerId)) {
            try { card.releasePointerCapture(endEvent.pointerId); } catch { /* capture may already be released */ }
          }
        };
        const onWindowPointerUp = endEvent => finishPointerDrag(endEvent, false);
        const onWindowPointerCancel = endEvent => finishPointerDrag(endEvent, true);
        this.pointerDrag = {
          pointerId: e.pointerId,
          sourcePage: pageNum,
          targetPage: pageNum,
          isAfter: false,
          startX: e.clientX,
          startY: e.clientY,
          moved: false,
          sourceCard: card,
          cleanup: cleanupWindowListeners,
        };
        window.addEventListener('pointermove', onWindowPointerMove, { passive: false });
        window.addEventListener('pointerup', onWindowPointerUp);
        window.addEventListener('pointercancel', onWindowPointerCancel);
      });
    }

    _computeDropIsAfter(targetCard, clientX, clientY) {
      const grid = document.getElementById('organizer-grid');
      const isHorizontal = grid?.classList.contains('strip-mode') && window.matchMedia('(max-width: 900px)').matches;
      const isGrid = grid?.classList.contains('grid-mode');
      const rect = targetCard.getBoundingClientRect();
      if (isHorizontal) return clientX > rect.left + rect.width / 2;
      if (isGrid) return (clientY > rect.bottom - rect.height * 0.25) || (clientX > rect.left + rect.width / 2 && clientY > rect.top + rect.height * 0.25);
      return clientY > rect.top + rect.height / 2;
    }

    _updateDropIndicator(targetCard, e) {
      const indicator = document.getElementById('organizer-drop-indicator');
      if (!indicator) return;

      const rect = targetCard.getBoundingClientRect();
      const grid = document.getElementById('organizer-grid');
      const gridRect = grid.getBoundingClientRect();

      const isAfter = this._computeDropIsAfter(targetCard, e.clientX, e.clientY);

      indicator.style.display = 'block';
      if (this.state.layoutMode === 'grid') {
        indicator.className = 'organizer-drop-indicator vertical-indicator';
        indicator.style.top = `${rect.top - gridRect.top}px`;
        indicator.style.height = `${rect.height}px`;
        indicator.style.left = isAfter
          ? `${rect.right - gridRect.left + 4}px`
          : `${rect.left - gridRect.left - 4}px`;
      } else {
        indicator.className = 'organizer-drop-indicator horizontal-indicator';
        indicator.style.left = '8px';
        indicator.style.width = 'calc(100% - 16px)';
        indicator.style.top = isAfter
          ? `${rect.bottom - gridRect.top + 4}px`
          : `${rect.top - gridRect.top - 4}px`;
      }
    }

    _hideDropIndicator() {
      const indicator = document.getElementById('organizer-drop-indicator');
      if (indicator) indicator.style.display = 'none';
    }

    _executeDropReorder(targetPage, isAfter) {
      this._hideDropIndicator();
      if (this._mutatingPages) return;
      const selected = this.state.getSelectedSorted();
      const draggedList = selected.length > 0 && selected.includes(this.draggedPage)
        ? selected
        : [this.draggedPage];

      if (!draggedList || draggedList.length === 0 || !targetPage) return;

      // Calculate new order array of 1-based page numbers
      const total = this.state.totalCount;
      const currentOrder = Array.from({ length: total }, (_, i) => i + 1);

      // Filter out dragged pages
      const remaining = currentOrder.filter(p => !draggedList.includes(p));

      const applyInsertion = afterFlag => {
        const next = [...remaining];
        let idx = next.indexOf(targetPage);
        if (idx === -1) {
          idx = next.length;
        } else if (afterFlag) {
          idx += 1;
        }
        next.splice(idx, 0, ...draggedList);
        return next;
      };

      let finalOrder = applyInsertion(isAfter);
      let isUnchanged = finalOrder.every((p, idx) => p === currentOrder[idx]);
      if (isUnchanged && !draggedList.includes(targetPage)) {
        // Dropping onto an adjacent page's near half still implies moving past that page.
        finalOrder = applyInsertion(!isAfter);
        isUnchanged = finalOrder.every((p, idx) => p === currentOrder[idx]);
      }
      if (isUnchanged) return;

      // Execute reorder and keep dragged selection active
      this.reorderPages(finalOrder, { selectedOldPages: draggedList });
    }

    _updateCardStates() {
      const cards = document.querySelectorAll('.organizer-thumb-card');
      cards.forEach(card => {
        const p = parseInt(card.dataset.page, 10);
        const isSel = this.state.isSelected(p);
        const isAct = (p === this.state.activePage);

        card.classList.toggle('selected', isSel);
        card.classList.toggle('active', isAct);
        card.setAttribute('aria-selected', isSel ? 'true' : 'false');

        const cb = card.querySelector('.thumb-checkbox');
        if (cb) cb.checked = isSel;
      });
    }

    _updateBatchToolbar({ syncLayout = true } = {}) {
      const bar = document.getElementById('organizer-batch-bar');
      const countLabel = document.getElementById('batch-selection-count');
      if (!bar) return;

      const wasHidden = bar.hidden;
      const selCount = this.state.selectedPages.size;
      const isOrganizeMode = document.getElementById('btn-mode-organize')?.classList.contains('active');

      if (selCount > 0 && isOrganizeMode) {
        bar.hidden = false;
        bar.classList.add('visible');
        if (countLabel) {
          countLabel.textContent = `${selCount} ${selCount === 1 ? 'Page' : 'Pages'} Selected`;
        }
      } else {
        bar.hidden = true;
        bar.classList.remove('visible');
      }
      // Selection-count changes do not move the toolbar or Pages drawer. Only
      // resync layout when the batch bar actually appears/disappears; otherwise
      // every checkbox click forces a synchronous toolbar geometry read.
      if (syncLayout && wasHidden !== bar.hidden) window.syncStudioBatchPanelLocation?.();
    }

    _bindSubnavEvents() {
      const selAllBtn = document.getElementById('org-select-all-btn');
      if (selAllBtn) {
        selAllBtn.onclick = () => {
          this.state.selectAll();
          this._updateCardStates();
          this._updateBatchToolbar();
        };
      }

      const invBtn = document.getElementById('org-invert-btn');
      if (invBtn) {
        invBtn.onclick = () => {
          this.state.invertSelection();
          this._updateCardStates();
          this._updateBatchToolbar();
        };
      }

      const stripBtn = document.getElementById('org-strip-view-btn');
      const gridBtn = document.getElementById('org-grid-view-btn');
      if (stripBtn && gridBtn) {
        stripBtn.onclick = () => {
          this.state.layoutMode = 'strip';
          stripBtn.classList.add('active');
          gridBtn.classList.remove('active');
          const g = document.getElementById('organizer-grid');
          if (g) { g.className = 'organizer-grid strip-mode'; }
        };
        gridBtn.onclick = () => {
          this.state.layoutMode = 'grid';
          gridBtn.classList.add('active');
          stripBtn.classList.remove('active');
          const g = document.getElementById('organizer-grid');
          if (g) { g.className = 'organizer-grid grid-mode'; }
        };
      }
    }

    _bindDOMEvents() {
      // Batch selection toolbar actions
      const selAllBatchBtn = document.getElementById('batch-select-all-btn');
      if (selAllBatchBtn) {
        selAllBatchBtn.onclick = () => {
          this.state.selectAll();
          this._updateCardStates();
          this._updateBatchToolbar();
        };
      }

      const invertBatchBtn = document.getElementById('batch-invert-btn');
      if (invertBatchBtn) {
        invertBatchBtn.onclick = () => {
          this.state.invertSelection();
          this._updateCardStates();
          this._updateBatchToolbar();
        };
      }

      const clearBtn = document.getElementById('batch-clear-btn');
      if (clearBtn) {
        clearBtn.onclick = () => {
          this.state.deselectAll();
          this._updateCardStates();
          this._updateBatchToolbar();
        };
      }

      const ocrBatchBtn = document.getElementById('batch-ocr-btn');
      if (ocrBatchBtn) {
        ocrBatchBtn.onclick = () => {
          const selected = this.state?.getSelectedSorted
            ? this.state.getSelectedSorted()
            : (this.state?.getSelectedArray ? this.state.getSelectedArray() : []);
          if (window.PaperplaneOptimization?.openOcrModal) {
            window.PaperplaneOptimization.openOcrModal(this.sourceFile, selected);
          } else if (window.openOcrModal) {
            window.openOcrModal(this.sourceFile, selected);
          } else {
            document.getElementById('studio-ocr-btn')?.click();
          }
        };
      }

      const rotCwBtn = document.getElementById('batch-rotate-cw-btn');
      if (rotCwBtn) rotCwBtn.onclick = () => this.rotateSelected(90);

      const rotCcwBtn = document.getElementById('batch-rotate-ccw-btn');
      if (rotCcwBtn) rotCcwBtn.onclick = () => this.rotateSelected(-90);

      const dupBtn = document.getElementById('batch-duplicate-btn');
      if (dupBtn) dupBtn.onclick = () => this.duplicateSelected();

      const delBtn = document.getElementById('batch-delete-btn');
      if (delBtn) delBtn.onclick = () => this.deleteSelected();

      const extractBtn = document.getElementById('batch-extract-btn');
      if (extractBtn) extractBtn.onclick = () => this.extractSelected();

      const cropBtn = document.getElementById('batch-crop-btn');
      if (cropBtn) cropBtn.onclick = () => this.startCropMode();

      const resizeBtn = document.getElementById('batch-resize-btn');
      if (resizeBtn) resizeBtn.onclick = () => this.openResizeModal();

      const moveUpBtn = document.getElementById('batch-move-up-btn');
      if (moveUpBtn) moveUpBtn.onclick = () => this.moveSelected(-1);

      const moveDownBtn = document.getElementById('batch-move-down-btn');
      if (moveDownBtn) moveDownBtn.onclick = () => this.moveSelected(1);

      // Context menu action dispatch
      const ctxMenu = document.getElementById('page-context-menu');
      if (ctxMenu) {
        ctxMenu.addEventListener('click', (e) => {
          const item = e.target.closest('.ctx-item');
          if (!item) return;
          const action = item.dataset.action;
          const targetPage = parseInt(ctxMenu.dataset.page, 10);
          this._handleContextMenuAction(action, targetPage);
          ctxMenu.hidden = true;
        });

        // Close context menu on outside click
        document.addEventListener('click', (e) => {
          if (!e.target.closest('#page-context-menu')) {
            ctxMenu.hidden = true;
          }
        });
      }

      // Studio Header Organise Buttons
      const addPageBtn = document.getElementById('editor-insert-page-btn');
      if (addPageBtn) {
        addPageBtn.onclick = () => this.openInsertBlankModal();
      }

      const dupPageBtn = document.getElementById('editor-dup-page-btn');
      if (dupPageBtn) {
        dupPageBtn.onclick = () => {
          const cur = this.state.activePage || 1;
          this.duplicatePages([cur]);
        };
      }

      const delPageBtn = document.getElementById('editor-delete-page-btn');
      if (delPageBtn) {
        delPageBtn.onclick = () => {
          const cur = Math.max(1, Number(document.getElementById('page-jump-input')?.value) || this.state.activePage || 1);
          this.deletePages([cur]);
        };
      }
    }

    _showContextMenu(x, y, pageNum) {
      const menu = document.getElementById('page-context-menu');
      if (!menu) return;
      menu.dataset.page = pageNum;
      menu.hidden = false;

      // Keep within window viewport boundaries
      const menuW = 220;
      const menuH = 340;
      const left = Math.min(x, window.innerWidth - menuW - 10);
      const top = Math.min(y, window.innerHeight - menuH - 10);

      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
    }

    _handleContextMenuAction(action, pageNum) {
      const sel = this.state.getSelectedSorted();
      const targetPages = (sel.length > 0 && sel.includes(pageNum)) ? sel : [pageNum];

      switch (action) {
        case 'rotate-cw':
          this.rotatePages(targetPages, 90);
          break;
        case 'rotate-ccw':
          this.rotatePages(targetPages, -90);
          break;
        case 'duplicate':
          this.duplicatePages(targetPages);
          break;
        case 'extract':
          this.extractPages(targetPages);
          break;
        case 'delete':
          this.deletePages(targetPages);
          break;
        case 'crop':
          this.startCropMode();
          break;
        case 'resize':
          this.openResizeModal();
          break;
        case 'insert-before':
          this.insertBlankPage(pageNum - 1);
          break;
        case 'insert-after':
          this.insertBlankPage(pageNum);
          break;
        case 'import':
          this.openCrossDocImportModal(pageNum);
          break;
      }
    }

    // -----------------------------------------------------------------------
    // Core Engine Operations
    // -----------------------------------------------------------------------

    async _sendPageMutation(endpoint, formFields) {
      const file = this.sourceFile;
      if (!file) {
        window.showToast('No PDF loaded to mutate.', 'error');
        return null;
      }

      const safeFile = window.toSafeUploadFile ? await window.toSafeUploadFile(file, this.sourceName) : file;
      const form = new FormData();
      form.append('file', safeFile, this.sourceName);
      Object.entries(formFields).forEach(([k, v]) => form.append(k, v));
      const studioPw = window.getPaperplaneStudioPassword?.();
      if (studioPw && !form.has('password')) form.append('password', studioPw);

      try {
        const headers = window.withExpectedUserHeaders ? window.withExpectedUserHeaders(endpoint, {}) : {};
        const resp = await fetch(endpoint, {
          method: 'POST',
          credentials: 'same-origin',
          headers,
          body: form
        });
        const opsHeader = resp.headers.get('X-Paperplane-Operations-Today');
        if (opsHeader !== null && opsHeader !== '') {
          window.applyPaperplaneOperationsTodayHeader?.(opsHeader);
        }
        if (!resp.ok) {
          const message = await window.readStudioResponseError(resp, 'Page operation failed');
          if (message) window.showToast(message, 'error');
          return null;
        }

        const blob = await resp.blob();
        const newFile = new File([blob], this.sourceName, { type: 'application/pdf' });
        return newFile;
      } catch (err) {
        window.showToast('Connection interrupted during the page operation. The document was not changed. Try again.', 'error');
        return null;
      }
    }

    async _reloadPdfAfterMutation(newFile, targetPage = 1) {
      if (!newFile) return;
      this.sourceFile = newFile;

      // Update Phase 2 Editor state
      if (window.PaperplaneEditor && window.PaperplaneEditor.editorState) {
        window.PaperplaneEditor.editorState.setSource(
          newFile,
          this.sourceName,
          window.PaperplaneEditor.editorState.totalPages
        );
      }

      // Reload document into viewer & organizer
      if (window.loadDocumentIntoStudio) {
        const loaded = await window.loadDocumentIntoStudio(newFile, {
          initialPage: targetPage,
          pdfPassword: window.getPaperplaneStudioPassword?.() || undefined,
        });
        if (loaded && window.jumpToStudioPage) {
          await window.jumpToStudioPage(targetPage, 'auto');
        }
      }
    }

    _snapshotUnsavedAnnotations() {
      const ed = window.PaperplaneEditor;
      if (!ed?.editorState || typeof ed.editorState.serialize !== 'function') return [];
      try {
        return ed.editorState.serialize().map(item => {
          const clone = { ...item };
          delete clone._imgEl;
          return clone;
        });
      } catch {
        return [];
      }
    }

    _restoreAnnotationsWithPageMap(snapshot, pageMap) {
      if (!Array.isArray(snapshot) || !snapshot.length) return 0;
      const mapped = [];
      for (const item of snapshot) {
        const oldPage = Number(item.page || 1);
        const newPage = pageMap instanceof Map ? pageMap.get(oldPage) : Number(pageMap?.[oldPage] ?? oldPage);
        if (!newPage) continue;
        mapped.push({ ...item, page: newPage });
      }
      if (!mapped.length || !window.PaperplaneEditor?.restoreSerialized) return 0;
      return window.PaperplaneEditor.restoreSerialized(mapped) || 0;
    }

    async reorderPages(newOrderArray, opts = {}) {
      if (this._mutatingPages) {
        window.showToast?.('A page reorder is already in progress. Please wait…', 'info');
        return false;
      }
      const snapshot = this._snapshotUnsavedAnnotations();
      if (snapshot.length > 0 && !opts.skipUnsavedPrompt && typeof window.confirmAction === 'function') {
        const noun = snapshot.length === 1 ? '1 unsaved annotation' : `${snapshot.length} unsaved annotations`;
        const confirmed = await window.confirmAction(
          `This document has ${noun}. Reordering pages will rewrite page numbers and carry matching edits onto the moved pages. Continue?`,
          { confirmLabel: 'Reorder pages' }
        );
        if (!confirmed) return false;
      }

      this._mutatingPages = true;
      try {
        const previousFile = this.sourceFile;
        const previousPage = this.state.activePage || 1;
        window.showToast('Reordering document pages…', 'info');
        const newFile = await this._sendPageMutation('/api/studio/pages/reorder', {
          order: JSON.stringify(newOrderArray)
        });

        if (newFile) {
          const pageMap = new Map();
          newOrderArray.forEach((oldPage, idx) => pageMap.set(Number(oldPage), idx + 1));
          const selectedOldPages = Array.isArray(opts.selectedOldPages) ? opts.selectedOldPages : [];
          const primaryOld = selectedOldPages.length ? Number(selectedOldPages[0]) : Number(previousPage);
          const nextActive = pageMap.get(primaryOld) || pageMap.get(Number(previousPage)) || 1;
          await this._reloadPdfAfterMutation(newFile, nextActive);
          if (this._renderPromise) {
            try { await this._renderPromise; } catch { /* thumbnail refresh already fell back */ }
          }
          const restored = this._restoreAnnotationsWithPageMap(snapshot, pageMap);
          await window.persistPaperplaneStudioEdits?.({ immediate: true });
          const restoredSelected = selectedOldPages.map(p => pageMap.get(Number(p))).filter(Boolean);
          const selectTargets = restoredSelected.length ? restoredSelected : [nextActive];
          if (this.state && selectTargets.length) {
            this.state.selectedPages.clear();
            selectTargets.forEach(p => this.state.selectedPages.add(p));
            this.state.lastSelectedPage = selectTargets[selectTargets.length - 1];
            this.state.activePage = nextActive;
            this._updateCardStates();
            this._updateBatchToolbar();
          }
          requestAnimationFrame(() => {
            window.PaperplaneEditor?.canvas?.syncSize?.();
            window.PaperplaneEditor?.canvas?.redraw?.();
          });
          if (previousFile && window.showStudioUndoMutation) {
            const msg = restored
              ? `Pages reordered (${restored} unsaved annotation${restored === 1 ? '' : 's'} preserved)`
              : 'Pages reordered';
            window.showStudioUndoMutation(previousFile, previousPage, msg, newFile, snapshot);
          }
          window.showToast(
            restored ? `Pages reordered — ${restored} annotation(s) kept on their moved pages.` : 'Pages reordered successfully.',
            'success'
          );
          return true;
        }
        return false;
      } catch (err) {
        window.showToast?.(err?.message || 'Could not reorder pages. Try again.', 'error', 4500);
        return false;
      } finally {
        this._mutatingPages = false;
      }
    }

    moveSelected(delta) {
      if (this._mutatingPages) {
        window.showToast?.('A page change is already in progress. Please wait…', 'info');
        return;
      }
      const total = this.state.totalCount;
      if (total < 2) {
        window.showToast('Add at least two pages to reorder.', 'info');
        return;
      }
      let selected = this.state.getSelectedSorted();
      if (selected.length === 0) {
        const fallback = Math.max(1, Math.min(total, Number(this.state.activePage) || 1));
        this.state.select(fallback, false, false);
        this._updateCardStates();
        this._updateBatchToolbar();
        selected = [fallback];
      }

      const currentOrder = Array.from({ length: total }, (_, i) => i + 1);

      if (delta < 0 && selected[0] === 1) {
        window.showToast('Selected page is already first.', 'info');
        return;
      }
      if (delta > 0 && selected[selected.length - 1] === total) {
        window.showToast('Selected page is already last.', 'info');
        return;
      }

      const newOrder = [...currentOrder];
      if (delta < 0) {
        // Move earlier (left/up)
        for (const p of selected) {
          const idx = newOrder.indexOf(p);
          if (idx > 0 && !selected.includes(newOrder[idx - 1])) {
            [newOrder[idx - 1], newOrder[idx]] = [newOrder[idx], newOrder[idx - 1]];
          }
        }
      } else {
        // Move later (right/down)
        for (let i = selected.length - 1; i >= 0; i--) {
          const p = selected[i];
          const idx = newOrder.indexOf(p);
          if (idx < newOrder.length - 1 && !selected.includes(newOrder[idx + 1])) {
            [newOrder[idx], newOrder[idx + 1]] = [newOrder[idx + 1], newOrder[idx]];
          }
        }
      }

      this.reorderPages(newOrder, { selectedOldPages: selected });
    }

    async rotatePages(pages, degrees) {
      const snapshot = this._snapshotUnsavedAnnotations();
      const previousFile = this.sourceFile;
      const previousPage = this.state.activePage || 1;
      window.showToast(`Rotating ${pages.length} page(s) by ${degrees}°…`, 'info');
      const newFile = await this._sendPageMutation('/api/studio/pages/rotate', {
        pages: JSON.stringify(pages),
        degrees: degrees
      });

      if (newFile) {
        await this._reloadPdfAfterMutation(newFile, this.state.activePage);
        const identityMap = new Map(snapshot.map(s => [Number(s.page || 1), Number(s.page || 1)]));
        const restored = this._restoreAnnotationsWithPageMap(snapshot, identityMap);
        await window.persistPaperplaneStudioEdits?.({ immediate: true });
        if (previousFile && window.showStudioUndoMutation) {
          window.showStudioUndoMutation(previousFile, previousPage, `Rotated ${pages.length} page(s)`, newFile, snapshot);
        }
        window.showToast(`Rotated ${pages.length} page(s).${restored ? ' Unsaved edits preserved.' : ''}`, 'success');
      }
    }

    rotateSelected(degrees) {
      const sel = this.state.getSelectedSorted();
      const targetPages = sel.length > 0 ? sel : [this.state.activePage];
      this.rotatePages(targetPages, degrees);
    }

    async duplicatePages(pages) {
      window.showToast(`Duplicating ${pages.length} page(s)…`, 'info');
      const newFile = await this._sendPageMutation('/api/studio/page/duplicate', {
        pages: JSON.stringify(pages)
      });

      if (newFile) {
        await this._reloadPdfAfterMutation(newFile, pages[0] || 1);
        window.showToast(`Duplicated ${pages.length} page(s).`, 'success');
      }
    }

    duplicateSelected() {
      const sel = this.state.getSelectedSorted();
      const targetPages = sel.length > 0 ? sel : [this.state.activePage];
      this.duplicatePages(targetPages);
    }

    async deletePages(pages) {
      const total = Number(this.pdfDoc?.numPages) || Number(this.state.totalCount) || Number(document.getElementById('studio-page-count')?.textContent) || 0;
      const validPages = [...new Set((pages || []).map(Number).filter(page => Number.isInteger(page) && page >= 1 && page <= total))];
      if (!total || !validPages.length) {
        window.showToast('No valid pages are selected for deletion.', 'error');
        return;
      }
      if (validPages.length >= total) {
        window.showToast('Cannot delete all pages. The document must contain at least one page.', 'error');
        return;
      }
      pages = validPages;

      // Capture before opening the confirmation dialog; focusing the modal can
      // scroll the mobile document and change the visible page counter.
      const oldPage = Math.max(1, Number(document.getElementById('page-jump-input')?.value) || this.state.activePage || 1);
      const snapshot = this._snapshotUnsavedAnnotations();
      const deletedSet = new Set(pages.map(Number));
      const affectedCount = snapshot.filter(item => deletedSet.has(Number(item.page || 1))).length;

      const baseMsg = pages.length === 1
        ? `Delete page ${pages[0]}? You can undo this for 30 seconds after the deletion completes.`
        : `Delete ${pages.length} pages? You can undo this for 30 seconds after the deletion completes.`;
      const msg = affectedCount
        ? `${baseMsg} (${affectedCount} unsaved annotation${affectedCount === 1 ? '' : 's'} on deleted page(s) will also be removed.)`
        : baseMsg;
      const confirmed = await (window.confirmAction ? window.confirmAction(msg, { confirmLabel: 'Delete pages', danger: true }) : Promise.resolve(window.confirm(msg)));
      if (!confirmed) return;

      const previousFile = this.sourceFile;
      window.showToast(`Deleting ${pages.length} page(s)…`, 'info');
      const newFile = await this._sendPageMutation('/api/studio/page/delete', {
        pages: JSON.stringify(pages)
      });

      if (newFile) {
        const pageMap = new Map();
        let nextIdx = 1;
        for (let p = 1; p <= total; p += 1) {
          if (!deletedSet.has(p)) {
            pageMap.set(p, nextIdx);
            nextIdx += 1;
          }
        }
        const deletedBeforeActive = pages.filter(page => page < oldPage).length;
        const nextActive = Math.max(1, Math.min(oldPage - deletedBeforeActive, total - pages.length));
        await this._reloadPdfAfterMutation(newFile, nextActive);
        this._restoreAnnotationsWithPageMap(snapshot, pageMap);
        if (previousFile && window.showStudioUndoMutation) {
          window.showStudioUndoMutation(previousFile, oldPage, `${pages.length} page(s) deleted`, newFile, snapshot);
        }
        window.showToast(`Deleted ${pages.length} page(s).`, 'success');
      }
    }

    deleteSelected() {
      const sel = this.state.getSelectedSorted();
      if (sel.length === 0) {
        this.deletePages([this.state.activePage]);
      } else {
        this.deletePages(sel);
      }
    }

    async insertBlankPage(afterPage, width = 595, height = 842, orientation = 'portrait') {
      window.showToast(`Inserting blank page…`, 'info');
      const newFile = await this._sendPageMutation('/api/studio/page/insert', {
        after_page: afterPage,
        width: width,
        height: height,
        orientation: orientation
      });

      if (newFile) {
        await this._reloadPdfAfterMutation(newFile, afterPage + 1);
        window.showToast(`Blank page inserted after page ${afterPage}.`, 'success');
      }
    }

    async extractPages(pages) {
      if (!pages || pages.length === 0) {
        window.showToast('No pages selected to extract.', 'error');
        return;
      }

      const suggestedName = `extracted_${pages.join('-')}_${this.sourceName.replace(/[^\w.-]+/g, '_')}`;
      window.showToast(`Extracting ${pages.length} page(s)…`, 'info');
      const form = new FormData();
      form.append('file', this.sourceFile, this.sourceName);
      form.append('pages', JSON.stringify(pages));
      const studioPw = window.getPaperplaneStudioPassword?.();
      if (studioPw) form.append('password', studioPw);

      try {
        const resp = await fetch('/api/studio/pages/extract', { method: 'POST', body: form });
        if (!resp.ok) {
          const detail = window.readStudioResponseError
            ? await window.readStudioResponseError(resp, `Extraction failed (${resp.status}).`)
            : `Extraction failed (${resp.status}).`;
          if (detail) window.showToast(detail, 'error', 7000);
          return;
        }

        const blob = await resp.blob();
        const signature = new TextDecoder().decode(await blob.slice(0, 5).arrayBuffer());
        if (blob.type !== 'application/pdf' || signature !== '%PDF-') {
          throw new Error('The server response was not a valid PDF. No download was started. Please retry.');
        }
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = suggestedName;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        const feedback = document.getElementById('studio-download-feedback');
        if (feedback) {
          feedback.replaceChildren();
          const copy = document.createElement('span');
          copy.textContent = 'Extracted PDF ready. If the download did not start, use this link: ';
          const retry = document.createElement('a');
          retry.href = url;
          retry.download = suggestedName;
          retry.textContent = suggestedName;
          feedback.append(copy, retry);
          feedback.hidden = false;
        }
        setTimeout(() => URL.revokeObjectURL(url), 120000);
        window.showToast('Extracted PDF is ready. If it did not download automatically, use the link above the canvas.', 'success', 6000);
      } catch (err) {
        window.showToast(`Extraction error: ${err.message}`, 'error');
      }
    }

    extractSelected() {
      const sel = this.state.getSelectedSorted();
      const targetPages = sel.length > 0 ? sel : [this.state.activePage];
      this.extractPages(targetPages);
    }

    // -----------------------------------------------------------------------
    // Interactive Visual Crop Overlay Workflow
    // -----------------------------------------------------------------------

    startCropMode() {
      this.isCropping = true;
      const canvasArea = document.getElementById('page-render-wrapper');
      if (!canvasArea) return;

      let overlay = document.getElementById('studio-crop-overlay');
      if (!overlay) {
        overlay = document.createElement('div');
        overlay.id = 'studio-crop-overlay';
        overlay.className = 'studio-crop-overlay';
        overlay.innerHTML = `
          <div class="crop-backdrop-dim"></div>
          <div class="crop-box" id="crop-box">
            <div class="crop-handle handle-nw" data-handle="nw"></div>
            <div class="crop-handle handle-n" data-handle="n"></div>
            <div class="crop-handle handle-ne" data-handle="ne"></div>
            <div class="crop-handle handle-e" data-handle="e"></div>
            <div class="crop-handle handle-se" data-handle="se"></div>
            <div class="crop-handle handle-s" data-handle="s"></div>
            <div class="crop-handle handle-sw" data-handle="sw"></div>
            <div class="crop-handle handle-w" data-handle="w"></div>
            <div class="crop-dimension-pill" id="crop-dimension-pill">400 × 500 pt</div>
          </div>
          <div class="crop-floating-toolbar">
            <span class="crop-tool-title">Cut Crop Page Geometry</span>
            <div class="crop-scope-select">
              <label><input type="radio" name="crop-scope" value="current" checked /> Current Page</label>
              <label><input type="radio" name="crop-scope" value="selected" /> Selected (${this.state.selectedPages.size || 1})</label>
            </div>
            <button type="button" class="btn-cancel" id="btn-crop-cancel">Cancel</button>
            <button type="button" class="btn-primary-action" id="btn-crop-apply">Apply Crop →</button>
          </div>
        `;
        canvasArea.appendChild(overlay);
        this._bindCropEvents(overlay);
      }
      overlay.style.display = 'block';

      // Initialize crop box to 80% of canvas dimensions
      const curPage = this.state.getPage(this.state.activePage);
      const origW = (curPage && curPage.width) || 595;
      const origH = (curPage && curPage.height) || 842;
      const scale = (window.state && window.state.studio && Number(window.state.studio.scale)) || 1.0;

      const boxW = Math.round(origW * scale * 0.8);
      const boxH = Math.round(origH * scale * 0.8);
      const boxL = Math.round((origW * scale - boxW) / 2);
      const boxT = Math.round((origH * scale - boxH) / 2);

      const boxEl = document.getElementById('crop-box');
      if (boxEl) {
        boxEl.style.left = `${boxL}px`;
        boxEl.style.top = `${boxT}px`;
        boxEl.style.width = `${boxW}px`;
        boxEl.style.height = `${boxH}px`;
      }
      this._updateCropDimensions(boxW, boxH, scale);
    }

    _updateCropDimensions(cssW, cssH, scale) {
      const docW = Math.round(cssW / scale);
      const docH = Math.round(cssH / scale);
      const mmW = Math.round(docW * 0.352778);
      const mmH = Math.round(docH * 0.352778);
      const pill = document.getElementById('crop-dimension-pill');
      if (pill) pill.textContent = `${docW} × ${docH} pt (${mmW} × ${mmH} mm)`;
    }

    _bindCropEvents(overlay) {
      const box = overlay.querySelector('#crop-box');
      const cancelBtn = overlay.querySelector('#btn-crop-cancel');
      const applyBtn = overlay.querySelector('#btn-crop-apply');

      if (cancelBtn) {
        cancelBtn.onclick = () => {
          overlay.style.display = 'none';
          this.isCropping = false;
        };
      }

      if (applyBtn) {
        applyBtn.onclick = async () => {
          const scale = (window.state && window.state.studio && Number(window.state.studio.scale)) || 1.0;
          const left = parseFloat(box.style.left || '0');
          const top = parseFloat(box.style.top || '0');
          const width = parseFloat(box.style.width || '100');
          const height = parseFloat(box.style.height || '100');

          // Convert screen pixels to canonical 72 DPI PDF document points
          const docX = Math.round(left / scale);
          const docY = Math.round(top / scale);
          const docW = Math.round(width / scale);
          const docH = Math.round(height / scale);

          const scopeRadio = overlay.querySelector('input[name="crop-scope"]:checked');
          const scope = scopeRadio ? scopeRadio.value : 'current';

          const targetPages = (scope === 'selected' && this.state.selectedPages.size > 0)
            ? this.state.getSelectedSorted()
            : [this.state.activePage];

          window.showToast(`Applying crop to ${targetPages.length} page(s)…`, 'info');
          const newFile = await this._sendPageMutation('/api/studio/pages/crop', {
            pages: JSON.stringify(targetPages),
            box: JSON.stringify({ x: docX, y: docY, width: docW, height: docH })
          });

          overlay.style.display = 'none';
          this.isCropping = false;

          if (newFile) {
            await this._reloadPdfAfterMutation(newFile, this.state.activePage);
            window.showToast('Crop applied successfully.', 'success');
          }
        };
      }

      // Handle dragging and resizing the crop box
      let isDraggingBox = false;
      let activeHandle = null;
      let startX = 0, startY = 0;
      let startLeft = 0, startTop = 0, startWidth = 0, startHeight = 0;

      box.addEventListener('mousedown', (e) => {
        const handle = e.target.closest('.crop-handle');
        const scale = (window.state && window.state.studio && Number(window.state.studio.scale)) || 1.0;
        startX = e.clientX;
        startY = e.clientY;
        startLeft = parseFloat(box.style.left || '0');
        startTop = parseFloat(box.style.top || '0');
        startWidth = parseFloat(box.style.width || '100');
        startHeight = parseFloat(box.style.height || '100');

        if (handle) {
          activeHandle = handle.dataset.handle;
        } else {
          isDraggingBox = true;
        }
        e.stopPropagation();
      });

      window.addEventListener('mousemove', (e) => {
        if (!this.isCropping) return;
        const scale = (window.state && window.state.studio && Number(window.state.studio.scale)) || 1.0;
        const dx = e.clientX - startX;
        const dy = e.clientY - startY;

        if (isDraggingBox) {
          box.style.left = `${Math.max(0, startLeft + dx)}px`;
          box.style.top = `${Math.max(0, startTop + dy)}px`;
        } else if (activeHandle) {
          let newL = startLeft, newT = startTop, newW = startWidth, newH = startHeight;
          if (activeHandle.includes('e')) newW = Math.max(40, startWidth + dx);
          if (activeHandle.includes('s')) newH = Math.max(40, startHeight + dy);
          if (activeHandle.includes('w')) {
            const clampDx = Math.min(dx, startWidth - 40);
            newL = startLeft + clampDx;
            newW = startWidth - clampDx;
          }
          if (activeHandle.includes('n')) {
            const clampDy = Math.min(dy, startHeight - 40);
            newT = startTop + clampDy;
            newH = startHeight - clampDy;
          }
          box.style.left = `${newL}px`;
          box.style.top = `${newT}px`;
          box.style.width = `${newW}px`;
          box.style.height = `${newH}px`;
          this._updateCropDimensions(newW, newH, scale);
        }
      });

      window.addEventListener('mouseup', () => {
        isDraggingBox = false;
        activeHandle = null;
      });
    }

    // -----------------------------------------------------------------------
    // Modals: Resize, Split, Insert Blank, Cross-Document Import
    // -----------------------------------------------------------------------

    openResizeModal() {
      const modal = document.getElementById('page-resize-modal');
      if (modal) modal.hidden = false;
    }

    openSplitModal() {
      const modal = document.getElementById('page-split-modal');
      if (modal) modal.hidden = false;
    }

    openInsertBlankModal() {
      const modal = document.getElementById('page-insert-blank-modal');
      if (modal) modal.hidden = false;
    }

    openCrossDocImportModal(insertAfter = null) {
      const modal = document.getElementById('cross-doc-import-modal');
      if (!modal) return;
      if (insertAfter !== null) {
        modal.dataset.insertAfter = insertAfter;
      } else {
        modal.dataset.insertAfter = this.state.activePage;
      }
      modal.hidden = false;
    }
  }

  // Export Singleton to Window
  window.PaperplanePageOrganizer = new PaperplanePageOrganizerController();

  // Initialize once DOM is loaded
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => window.PaperplanePageOrganizer.init());
  } else {
    window.PaperplanePageOrganizer.init();
  }
})();
