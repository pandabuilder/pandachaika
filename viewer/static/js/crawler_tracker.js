/* Live task & split-batch tracker + AJAX queue helper for Web Crawler, User Crawler, and Folder Crawler. */
(function (window) {
  'use strict';

  function esc(val) {
    if (window.DM && typeof window.DM.escapeHtml === 'function') {
      return window.DM.escapeHtml(val);
    }
    return String(val == null ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function getCsrfToken(form) {
    const input = (form && form.querySelector('input[name="csrfmiddlewaretoken"]')) ||
      document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) return input.value;
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function statusBadgeHtml(statusKey, label) {
    const clsMap = {
      pending: 'cw-badge-info',
      delayed: 'cw-badge-warning',
      processing: 'cw-badge-warning',
      completed: 'cw-badge-success',
      failed: 'cw-badge-danger',
      cancelled: 'cw-badge-muted',
      partial: 'cw-badge-warning',
    };
    const iconMap = {
      pending: 'fa-clock',
      delayed: 'fa-hourglass-half',
      processing: 'fa-spinner fa-spin',
      completed: 'fa-check-circle',
      failed: 'fa-times-circle',
      cancelled: 'fa-ban',
      partial: 'fa-exclamation-triangle',
    };
    const cls = clsMap[statusKey] || 'cw-badge-muted';
    const icon = iconMap[statusKey] || 'fa-circle';
    return '<span class="badge ' + cls + '"><i class="fas ' + icon + ' me-1"></i>' + esc(label || statusKey) + '</span>';
  }

  function formatShortTime(isoStr) {
    if (!isoStr) return '-';
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return '-';
    const pad = (n) => String(n).padStart(2, '0');
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' +
      pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }

  function reltimeHtml(isoStr) {
    if (!isoStr) return '<span class="dm-dim">-</span>';
    return '<span data-dm-reltime="' + esc(isoStr) + '" title="' + esc(formatShortTime(isoStr)) + '">' +
      esc(formatShortTime(isoStr)) + '</span>';
  }

  function renderProviderStats(totals, providers) {
    if (!totals) return '';
    const tiles = [
      { lbl: 'DB Checked', val: totals.db_total || 0, cls: 'text-info', sub: (totals.db_new || 0) + ' new · ' + (totals.db_existing || 0) + ' existing' },
      { lbl: 'Metadata Eval', val: totals.meta_evaluated || 0, cls: 'text-light', sub: (totals.meta_accepted || 0) + ' accepted' },
      { lbl: 'To Download', val: totals.to_download || 0, cls: 'text-success', sub: (totals.dispatched_galleries || 0) + ' dispatched' },
      { lbl: 'Skipped / Err', val: (totals.db_discarded || 0) + (totals.meta_banned || 0) + (totals.meta_errors || 0), cls: (totals.meta_errors ? 'text-danger' : 'text-warning'), sub: (totals.meta_banned || 0) + ' banned · ' + (totals.meta_errors || 0) + ' err' },
    ];
    let html = '<div class="row g-2 mb-3">';
    tiles.forEach(function (t) {
      html += '<div class="col-6 col-sm-3"><div class="cw-mini-stat">' +
        '<div class="dm-lbl">' + esc(t.lbl) + '</div>' +
        '<div class="dm-val ' + t.cls + '">' + esc(t.val) + '</div>' +
        '<div class="dm-stat-sub" style="font-size: 0.72rem;">' + esc(t.sub) + '</div>' +
        '</div></div>';
    });
    html += '</div>';

    const provNames = providers ? Object.keys(providers) : [];
    if (provNames.length > 0) {
      html += '<div class="table-responsive mb-3"><table class="table table-dm table-sm mb-0"><thead><tr>' +
        '<th>Provider</th><th class="text-end">Checked</th><th class="text-end">New</th>' +
        '<th class="text-end">Existing</th><th class="text-end">Accepted</th>' +
        '<th class="text-end">Downloads</th><th class="text-end">Errors</th></tr></thead><tbody>';
      provNames.forEach(function (name) {
        const p = providers[name] || {};
        html += '<tr>' +
          '<td><span class="badge dm-badge-outline text-info">' + esc(name) + '</span></td>' +
          '<td class="text-end cw-num">' + esc(p.db_total || 0) + '</td>' +
          '<td class="text-end cw-num text-success">' + esc(p.db_new || 0) + '</td>' +
          '<td class="text-end cw-num dm-muted">' + esc(p.db_existing || 0) + '</td>' +
          '<td class="text-end cw-num">' + esc(p.meta_accepted || 0) + '</td>' +
          '<td class="text-end cw-num text-info">' + esc(p.to_download || 0) + '</td>' +
          '<td class="text-end cw-num ' + ((p.meta_errors || 0) > 0 ? 'text-danger' : 'dm-dim') + '">' + esc(p.meta_errors || 0) + '</td>' +
          '</tr>';
      });
      html += '</tbody></table></div>';
    }
    return html;
  }

  function renderSelectedDetail(sel, cfg) {
    if (!sel) {
      return '<div class="p-4 text-center dm-muted">' +
        '<i class="fas fa-satellite-dish fa-2x mb-2 d-block opacity-50"></i>' +
        '<div>No ' + esc(cfg.noun || 'crawler') + ' tasks queued yet.</div>' +
        '<div class="small dm-dim mt-1">Submit URLs on the left to track live progress here.</div>' +
        '</div>';
    }

    const isBatch = sel.kind === 'batch';
    let html = '<div class="p-3">';

    // Metadata strip
    html += '<div class="small mb-3 d-flex flex-wrap gap-x-3 gap-y-1 align-items-center justify-content-between">';
    html += '<div class="d-flex flex-wrap align-items-center gap-2">';
    if (isBatch) {
      html += '<span class="fw-semibold text-light"><i class="fas fa-layer-group text-info me-1"></i>Split Batch <code class="dm-code">' + esc(sel.batch_id) + '</code></span>';
      html += '<span class="badge bg-secondary">' + esc(sel.total_blocks) + ' blocks · ' + esc(sel.total_links) + ' links</span>';
    } else {
      html += '<span class="fw-semibold text-light"><i class="fas fa-tasks text-info me-1"></i>Task <code class="dm-code">#' + esc(sel.task_id) + '</code></span>';
      html += '<span class="badge bg-secondary">' + esc(sel.total_links) + ' ' + (sel.total_links === 1 ? 'item' : 'items') + '</span>';
    }
    if (cfg.isStaff) {
      html += '<span class="badge dm-badge-outline text-info" title="Queue priority (1 highest – 10 lowest)">P' + esc(sel.priority) + '</span>';
      if (sel.worker_pid) {
        html += '<span class="badge dm-badge-outline text-secondary">PID ' + esc(sel.worker_pid) + '</span>';
      }
    }
    if (sel.user && cfg.isStaff) {
      html += '<span class="dm-muted"><i class="fas fa-user me-1"></i>' + esc(sel.user) + '</span>';
    }
    html += '</div>';
    html += '<div class="dm-muted cw-num">' +
      'Created ' + reltimeHtml(sel.created_at) +
      ' · <span class="text-light">' + esc(sel.elapsed_formatted || '-') + '</span>' +
      '</div>';
    html += '</div>';

    if (sel.reason) {
      html += '<div class="small mb-2"><span class="dm-lbl me-1">Reason:</span><span class="text-break">' + esc(sel.reason) + '</span></div>';
    }

    // Progress bar
    let barWidth = 0;
    let barText = '';
    let barCls = 'progress-bar';
    if (isBatch) {
      barWidth = Math.max(0, Math.min(100, Number(sel.done_percent || 0)));
      barText = sel.done_blocks + ' / ' + sel.total_blocks + ' blocks (' + barWidth.toFixed(0) + '%)';
      if (sel.is_active) {
        barCls += ' progress-bar-striped progress-bar-animated bg-info';
        if (barWidth < 8) barWidth = 8;
      } else if (sel.status === 'completed') {
        barCls += ' bg-success';
      } else if (sel.status === 'failed') {
        barCls += ' bg-danger';
      } else if (sel.status === 'partial') {
        barCls += ' bg-warning text-dark';
      } else {
        barCls += ' bg-secondary';
      }
    } else {
      if (sel.status === 'pending') {
        barWidth = 100;
        barCls += ' progress-bar-striped bg-secondary';
        barText = sel.is_delayed ? 'Delayed (rate limit / not_before)' :
          (sel.ahead != null && sel.ahead > 0 ? 'Queued (' + sel.ahead + ' ahead)' : 'Queued — waiting for worker…');
      } else if (sel.status === 'processing') {
        barWidth = 100;
        barCls += ' progress-bar-striped progress-bar-animated bg-info';
        barText = 'Processing…';
      } else if (sel.status === 'completed') {
        barWidth = 100;
        barCls += ' bg-success';
        barText = 'Completed';
      } else if (sel.status === 'failed') {
        barWidth = 100;
        barCls += ' bg-danger';
        barText = 'Failed';
      } else {
        barWidth = 100;
        barCls += ' bg-secondary';
        barText = sel.status_display || 'Cancelled';
      }
    }

    html += '<div class="progress cw-progress mb-2">' +
      '<div class="' + barCls + '" role="progressbar" style="width: ' + barWidth + '%;" aria-valuenow="' + barWidth + '" aria-valuemin="0" aria-valuemax="100">' +
      esc(barText) + '</div></div>';

    if (isBatch) {
      html += '<div class="d-flex flex-wrap gap-2 small mb-3 cw-num">' +
        '<span class="text-success"><i class="fas fa-check me-1"></i>' + esc(sel.completed_blocks) + ' done</span>' +
        '<span class="text-warning"><i class="fas fa-spinner me-1"></i>' + esc(sel.processing_blocks) + ' running</span>' +
        '<span class="text-info"><i class="fas fa-clock me-1"></i>' + esc(sel.pending_blocks) + ' queued</span>' +
        (sel.failed_blocks ? '<span class="text-danger"><i class="fas fa-times me-1"></i>' + esc(sel.failed_blocks) + ' failed</span>' : '') +
        (sel.cancelled_blocks ? '<span class="dm-muted"><i class="fas fa-ban me-1"></i>' + esc(sel.cancelled_blocks) + ' cancelled</span>' : '') +
        '</div>';
    } else if (sel.is_delayed && sel.not_before) {
      html += '<div class="small text-warning mb-2"><i class="fas fa-hourglass-half me-1"></i>Delayed until ' + esc(formatShortTime(sel.not_before)) + '</div>';
    }

    // Live provider stats (for both split batches and single web_crawler tasks!)
    html += renderProviderStats(sel.totals, sel.providers);

    // Error alert + traceback
    if (sel.error_message) {
      html += '<div class="alert alert-danger py-2 px-3 small mb-3">' +
        '<strong><i class="fas fa-exclamation-triangle me-1"></i>Error:</strong> ' + esc(sel.error_message) + '</div>';
    }
    if (sel.traceback && cfg.isStaff) {
      html += '<details class="mb-3"><summary class="small text-danger" style="cursor:pointer;">Show traceback</summary>' +
        '<pre class="cw-trace-box mt-1 mb-0">' + esc(sel.traceback) + '</pre></details>';
    }

    // Batch blocks breakdown
    if (isBatch && sel.blocks && sel.blocks.length) {
      html += '<details class="mb-3"' + (sel.failed_blocks > 0 ? ' open' : '') + '>' +
        '<summary class="small dm-muted mb-1" style="cursor:pointer;"><i class="fas fa-th-list me-1 text-info"></i>Blocks (' + sel.blocks.length + ')</summary>' +
        '<div class="table-responsive mt-1" style="max-height: 14rem; overflow-y: auto;">' +
        '<table class="table table-dm table-sm mb-0"><thead><tr>' +
        '<th>Block</th><th>Task</th><th>Status</th><th class="text-end">Links</th><th class="text-end">Elapsed</th>' +
        '</tr></thead><tbody>';
      sel.blocks.forEach(function (blk) {
        const stKey = blk.is_delayed ? 'delayed' : blk.status;
        html += '<tr>' +
          '<td class="cw-num">' + esc(blk.index) + ' / ' + esc(blk.total) + '</td>' +
          '<td><code class="dm-code">#' + esc(blk.id) + '</code></td>' +
          '<td>' + statusBadgeHtml(stKey, blk.status_display) +
            (blk.error_message ? '<div class="small text-danger text-break mt-1">' + esc(blk.error_message) + '</div>' : '') +
          '</td>' +
          '<td class="text-end cw-num">' + esc(blk.links_count) + '</td>' +
          '<td class="text-end cw-num dm-muted">' + esc(blk.elapsed_formatted) + '</td>' +
          '</tr>';
      });
      html += '</tbody></table></div></details>';
    }

    // Queued URLs / commands preview
    if (sel.args_preview && sel.args_preview.length) {
      const moreCount = Math.max(0, (sel.total_links || 0) - sel.args_preview.length);
      html += '<details class="mb-3">' +
        '<summary class="small dm-muted" style="cursor:pointer;"><i class="fas fa-list me-1 text-info"></i>Queued items (' + esc(sel.total_links) + ')' +
        (sel.flags && sel.flags.length ? ' <span class="ms-1">' + sel.flags.map(function (f) { return '<code class="dm-code">' + esc(f) + '</code>'; }).join(' ') + '</span>' : '') +
        '</summary>' +
        '<div class="cw-args-box mt-1">' +
        sel.args_preview.map(esc).join('\n') +
        (moreCount > 0 ? '\n… +' + moreCount + ' more' : '') +
        '</div></details>';
    }

    // Actions row
    html += '<div class="d-flex flex-wrap align-items-center gap-2 pt-2 border-top" style="border-color: var(--pg-border-subtle) !important;">';
    if (sel.can_cancel && cfg.actionUrl) {
      html += '<button type="button" class="btn btn-sm btn-outline-danger" data-cw-action="' + (isBatch ? 'cancel_batch' : 'cancel_task') + '"' +
        ' data-cw-id="' + esc(isBatch ? sel.batch_id : sel.task_id) + '">' +
        '<i class="fas fa-stop me-1"></i>' + (isBatch ? 'Cancel Remaining' : 'Cancel Task') + '</button>';
    }
    if (sel.can_reprioritize && cfg.actionUrl && cfg.isStaff) {
      html += '<div class="input-group input-group-sm" style="width: auto;">' +
        '<span class="input-group-text bg-transparent dm-muted" style="border-color: var(--pg-border);">Priority</span>' +
        '<select class="form-select form-select-sm" style="width: 4.5rem;" data-cw-priority-select>';
      for (let p = 1; p <= 10; p++) {
        html += '<option value="' + p + '"' + (p === sel.priority ? ' selected' : '') + '>' + p + '</option>';
      }
      html += '</select>' +
        '<button type="button" class="btn btn-outline-info" data-cw-action="' + (isBatch ? 'reprioritize_batch' : 'reprioritize_task') + '"' +
        ' data-cw-id="' + esc(isBatch ? sel.batch_id : sel.task_id) + '">Set</button></div>';
    }
    if (sel.args_preview && sel.args_preview.length && cfg.textarea) {
      html += '<button type="button" class="btn btn-sm btn-outline-secondary ms-auto" data-cw-reload-args>' +
        '<i class="fas fa-redo me-1"></i>Load into form</button>';
    }
    html += '</div></div>';
    return html;
  }

  function renderRecentTable(items, selectedKey, cfg) {
    const colCount = cfg.isStaff ? 8 : 6;
    if (!items || !items.length) {
      return '<tr><td colspan="' + colCount + '" class="dm-empty"><i class="fas fa-inbox"></i>No ' + esc(cfg.noun || 'crawler') + ' tasks found.</td></tr>';
    }
    return items.map(function (item) {
      const isBatch = item.kind === 'batch';
      const isSelected = selectedKey && item.key === selectedKey;
      const idCell = isBatch
        ? '<span class="badge cw-badge-info me-1"><i class="fas fa-layer-group"></i></span><code class="dm-code">' + esc(item.batch_id) + '</code>'
        : '<code class="dm-code">#' + esc(item.task_id) + '</code>';
      const progressCell = isBatch
        ? '<span class="cw-num">' + esc(item.completed_blocks) + '/' + esc(item.total_blocks) + ' blk</span> <span class="dm-muted small">(' + esc(item.total_links) + ' links)</span>'
        : '<span class="cw-num">' + esc(item.total_links) + ' ' + (item.total_links === 1 ? 'item' : 'items') + '</span>';
      const previewText = item.reason || (item.args_preview && item.args_preview[0]) || '-';
      const statsHint = item.totals && item.totals.db_total
        ? '<div class="small dm-muted cw-num">' + esc(item.totals.db_total) + ' checked · ' + esc(item.totals.to_download || 0) + ' dl</div>'
        : '';

      let row = '<tr class="' + (isSelected ? 'cw-selected-row' : '') + '" style="cursor:pointer;" ' +
        'data-cw-select-kind="' + esc(item.kind) + '" data-cw-select-id="' + esc(isBatch ? item.batch_id : item.task_id) + '">';
      row += '<td class="text-nowrap">' + idCell + '</td>';
      row += '<td class="text-nowrap">' + statusBadgeHtml(item.status_key || item.status, item.status_display) + '</td>';
      row += '<td class="text-nowrap">' + progressCell + statsHint + '</td>';
      row += '<td class="dm-wrap small" style="max-width: 24rem;"><span class="dm-truncate" title="' + esc(previewText) + '">' + esc(previewText) + '</span></td>';
      if (cfg.isStaff) {
        row += '<td class="text-center cw-num"><span class="badge dm-badge-outline text-secondary">P' + esc(item.priority) + '</span></td>';
        row += '<td class="small">' + esc(item.user || 'System') + '</td>';
      }
      row += '<td class="small text-nowrap dm-muted">' + reltimeHtml(item.created_at) + '</td>';
      row += '<td class="text-end small cw-num dm-muted text-nowrap">' + esc(item.elapsed_formatted || '-') + '</td>';
      row += '</tr>';
      return row;
    }).join('');
  }

  function renderUserUrlResults(urlResults, rejected) {
    let html = '';
    if (rejected && rejected.length) {
      html += '<div class="alert alert-warning py-2 small mb-2">' +
        '<i class="fas fa-exclamation-triangle me-1"></i>Ignored non-link entries: <code class="dm-code">' +
        esc(rejected.join(', ')) + '</code></div>';
    }
    if (!urlResults || !urlResults.length) return html;
    html += '<div class="cw-url-feedback-list"><ul class="list-unstyled mb-0 small">';
    urlResults.forEach(function (r) {
      let badge = '<span class="badge cw-badge-info">Queued</span>';
      if (r.status === 'new') badge = '<span class="badge cw-badge-success">New</span>';
      else if (r.status === 'new_deleted') badge = '<span class="badge cw-badge-warning">New (deleted)</span>';
      else if (r.status === 'present') badge = '<span class="badge cw-badge-muted">Present</span>';
      else if (r.status === 'extra') badge = '<span class="badge cw-badge-info">Extra URL</span>';

      html += '<li class="py-1 border-bottom d-flex flex-wrap align-items-center gap-2" style="border-color: var(--pg-border-subtle) !important;">';
      html += badge;
      if (r.provider) html += '<span class="badge bg-secondary">' + esc(r.provider) + '</span>';
      html += '<span class="text-break">' + esc(r.url) + '</span>';
      if (r.gallery_url) {
        html += '<a href="' + esc(r.gallery_url) + '" target="_blank" rel="noopener" class="text-info text-decoration-none fw-semibold">' +
          '<i class="fas fa-external-link-alt me-1"></i>' + esc(r.gallery_title || 'Gallery') + '</a>';
      }
      if (r.states && r.states.length) {
        html += '<span class="dm-muted">[' + esc(r.states.join(', ')) + ']</span>';
      }
      html += '</li>';
    });
    html += '</ul></div>';
    return html;
  }

  function wireTextareaHelpers(textarea, dropzone, countEl, pasteBtn, clearBtn) {
    if (!textarea) return;
    function updateCount() {
      if (!countEl) return;
      const lines = textarea.value.split(/\r?\n/).map(function (l) { return l.trim(); }).filter(Boolean);
      countEl.textContent = String(lines.length);
      countEl.classList.toggle('d-none', lines.length === 0);
      if (clearBtn) clearBtn.classList.toggle('d-none', lines.length === 0);
    }
    textarea.addEventListener('input', updateCount);
    updateCount();

    if (pasteBtn && navigator.clipboard && navigator.clipboard.readText) {
      pasteBtn.classList.remove('d-none');
      pasteBtn.addEventListener('click', function () {
        navigator.clipboard.readText().then(function (txt) {
          if (!txt) return;
          textarea.value = textarea.value.trim() ? (textarea.value.replace(/\s+$/, '') + '\n' + txt.trim()) : txt.trim();
          textarea.dispatchEvent(new Event('input', { bubbles: true }));
          textarea.focus();
        }).catch(function () {});
      });
    }
    if (clearBtn) {
      clearBtn.addEventListener('click', function () {
        textarea.value = '';
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        textarea.focus();
      });
    }
    if (dropzone) {
      ['dragenter', 'dragover'].forEach(function (evName) {
        dropzone.addEventListener(evName, function (ev) {
          ev.preventDefault();
          dropzone.classList.add('cw-drag-over');
        });
      });
      ['dragleave', 'drop'].forEach(function (evName) {
        dropzone.addEventListener(evName, function (ev) {
          ev.preventDefault();
          dropzone.classList.remove('cw-drag-over');
        });
      });
      dropzone.addEventListener('drop', function (ev) {
        const dt = ev.dataTransfer;
        if (!dt) return;
        if (dt.files && dt.files.length) {
          Array.from(dt.files).forEach(function (file) {
            const reader = new FileReader();
            reader.onload = function (e) {
              const content = String(e.target && e.target.result || '').trim();
              if (!content) return;
              textarea.value = textarea.value.trim() ? (textarea.value.replace(/\s+$/, '') + '\n' + content) : content;
              textarea.dispatchEvent(new Event('input', { bubbles: true }));
            };
            reader.readAsText(file);
          });
        } else {
          const text = dt.getData('text/plain');
          if (text && text.trim()) {
            textarea.value = textarea.value.trim() ? (textarea.value.replace(/\s+$/, '') + '\n' + text.trim()) : text.trim();
            textarea.dispatchEvent(new Event('input', { bubbles: true }));
          }
        }
      });
    }
  }

  function init(cfg) {
    const state = {
      selectedKind: cfg.initialBatchId ? 'batch' : (cfg.initialTaskId ? 'task' : null),
      selectedId: cfg.initialBatchId || (cfg.initialTaskId ? String(cfg.initialTaskId) : null),
      scope: cfg.initialScope || 'all',
      lastData: null,
      timer: null,
      polling: false,
      live: true,
    };

    const panelBody = document.getElementById(cfg.panelBodyId || 'cw-tracker-body');
    const panelBadge = document.getElementById(cfg.panelBadgeId || 'cw-tracker-badge');
    const recentBody = document.getElementById(cfg.recentBodyId || 'cw-recent-tbody');
    const feedbackEl = document.getElementById(cfg.feedbackId || 'cw-ajax-feedback');
    const workerWarning = document.getElementById(cfg.workerWarningId || 'worker-warning');
    const liveContainer = document.getElementById(cfg.liveContainerId || 'cw-live-indicator');
    const liveUpdated = document.getElementById(cfg.liveUpdatedId || 'cw-live-updated');
    const refreshBtn = document.getElementById(cfg.refreshBtnId || 'cw-refresh-btn');

    wireTextareaHelpers(cfg.textarea, cfg.dropzone, cfg.lineCountEl, cfg.pasteBtn, cfg.clearBtn);

    function showFeedback(kind, message, extraHtml) {
      if (!feedbackEl) return;
      const alertCls = kind === 'error' ? 'alert-danger' : (kind === 'warning' ? 'alert-warning' : 'alert-success');
      feedbackEl.innerHTML = '<div class="alert ' + alertCls + ' alert-dismissible fade show py-2 mb-3" role="alert">' +
        '<div>' + esc(message) + '</div>' +
        (extraHtml || '') +
        '<button type="button" class="btn-close" data-bs-dismiss="alert" aria-label="Close"></button>' +
        '</div>';
    }

    function updateUrlSelection() {
      if (!window.history || !window.history.replaceState) return;
      const url = new URL(window.location.href);
      url.searchParams.delete('task');
      url.searchParams.delete('batch');
      if (state.selectedKind === 'batch' && state.selectedId) {
        url.searchParams.set('batch', state.selectedId);
      } else if (state.selectedKind === 'task' && state.selectedId) {
        url.searchParams.set('task', state.selectedId);
      }
      if (cfg.isStaff && state.scope && state.scope !== 'all') {
        url.searchParams.set('scope', state.scope);
      } else {
        url.searchParams.delete('scope');
      }
      window.history.replaceState({}, '', url.toString());
    }

    function setKpi(id, val) {
      const el = document.getElementById(id);
      if (el) el.textContent = String(val == null ? 0 : val);
    }

    function renderSnapshot(data) {
      state.lastData = data;
      const summary = data.summary || {};
      setKpi('cw-kpi-active', summary.active_tasks || 0);
      setKpi('cw-kpi-processing', summary.processing_tasks || 0);
      setKpi('cw-kpi-pending', summary.pending_tasks || 0);
      setKpi('cw-kpi-batches', summary.active_batches || 0);
      setKpi('cw-kpi-completed', summary.completed_24h || 0);
      setKpi('cw-kpi-failed', summary.failed_24h || 0);

      if (workerWarning) {
        workerWarning.classList.toggle('d-none', Boolean(data.worker_running));
      }

      const sel = data.selected || null;
      if (sel && !state.selectedId) {
        state.selectedKind = sel.kind;
        state.selectedId = sel.kind === 'batch' ? sel.batch_id : String(sel.task_id);
      }

      if (panelBadge) {
        panelBadge.innerHTML = sel ? statusBadgeHtml(sel.status_key || sel.status, sel.status_display) : '';
      }
      if (panelBody) {
        panelBody.innerHTML = renderSelectedDetail(sel, cfg);
        bindPanelActions(sel);
      }
      if (recentBody) {
        recentBody.innerHTML = renderRecentTable(data.items || [], sel ? sel.key : null, cfg);
      }
      if (window.DM && typeof window.DM.relativeTimes === 'function') {
        window.DM.relativeTimes();
      }
      if (liveUpdated) {
        const now = new Date();
        liveUpdated.textContent = 'Updated ' + now.toTimeString().slice(0, 8);
      }
      const anyActive = Boolean((summary.active_tasks || 0) > 0 || (sel && sel.is_active));
      if (liveContainer) {
        liveContainer.classList.toggle('is-live', state.live && anyActive);
      }
      scheduleNextPoll(anyActive ? 2000 : 8000);
    }

    function bindPanelActions(sel) {
      if (!panelBody || !sel) return;
      const reloadBtn = panelBody.querySelector('[data-cw-reload-args]');
      if (reloadBtn && cfg.textarea && sel.args_preview) {
        reloadBtn.addEventListener('click', function () {
          cfg.textarea.value = sel.args_preview.join('\n');
          cfg.textarea.dispatchEvent(new Event('input', { bubbles: true }));
          cfg.textarea.focus();
          cfg.textarea.scrollIntoView({ behavior: 'smooth', block: 'center' });
        });
      }
      panelBody.querySelectorAll('[data-cw-action]').forEach(function (btn) {
        btn.addEventListener('click', async function () {
          const action = btn.getAttribute('data-cw-action');
          const id = btn.getAttribute('data-cw-id');
          const body = { action: action };
          if (action === 'cancel_task') {
            if (!(await PG.confirm('Cancel task #' + id + '?'))) return;
            body.task_id = Number(id);
          } else if (action === 'cancel_batch') {
            if (!(await PG.confirm('Cancel all remaining blocks in batch ' + id + '?'))) return;
            body.batch_id = id;
          } else if (action === 'reprioritize_task') {
            const select = panelBody.querySelector('[data-cw-priority-select]');
            body.task_id = Number(id);
            body.priority = select ? Number(select.value) : 10;
          } else if (action === 'reprioritize_batch') {
            const select = panelBody.querySelector('[data-cw-priority-select]');
            body.batch_id = id;
            body.priority = select ? Number(select.value) : 10;
          }
          btn.disabled = true;
          fetch(cfg.actionUrl, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRFToken': getCsrfToken(cfg.form),
              'X-Requested-With': 'XMLHttpRequest',
            },
            body: JSON.stringify(body),
          })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
            .then(function (res) {
              if (!res.ok || res.data.success === false) {
                showFeedback('error', res.data.error || 'Action failed.');
              } else {
                showFeedback('success', res.data.message || 'Action applied.');
              }
              poll();
            })
            .catch(function (err) {
              showFeedback('error', 'Action failed: ' + err.message);
            })
            .finally(function () {
              btn.disabled = false;
            });
        });
      });
    }

    function scheduleNextPoll(delayMs) {
      if (state.timer) {
        clearTimeout(state.timer);
        state.timer = null;
      }
      if (!state.live || document.hidden) return;
      state.timer = setTimeout(poll, delayMs);
    }

    function buildStatusUrl() {
      const url = new URL(cfg.statusUrl, window.location.origin);
      if (cfg.taskType) url.searchParams.set('type', cfg.taskType);
      if (state.selectedKind === 'batch' && state.selectedId) {
        url.searchParams.set('batch', state.selectedId);
      } else if (state.selectedKind === 'task' && state.selectedId) {
        url.searchParams.set('task', state.selectedId);
      }
      if (cfg.isStaff && state.scope) {
        url.searchParams.set('scope', state.scope);
      }
      return url.toString();
    }

    function poll() {
      if (state.polling) return;
      state.polling = true;
      fetch(buildStatusUrl(), {
        headers: { 'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
      })
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (data) {
          renderSnapshot(data);
        })
        .catch(function (err) {
          console.warn('Crawler status poll failed:', err);
          scheduleNextPoll(8000);
        })
        .finally(function () {
          state.polling = false;
        });
    }

    // Recent table row click
    if (recentBody) {
      recentBody.addEventListener('click', function (ev) {
        const row = ev.target.closest('tr[data-cw-select-kind]');
        if (!row) return;
        state.selectedKind = row.getAttribute('data-cw-select-kind');
        state.selectedId = row.getAttribute('data-cw-select-id');
        updateUrlSelection();
        poll();
      });
    }

    // Scope filter buttons (staff)
    document.querySelectorAll('[data-cw-scope]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.scope = btn.getAttribute('data-cw-scope') || 'all';
        document.querySelectorAll('[data-cw-scope]').forEach(function (b) {
          b.classList.toggle('active', b === btn);
        });
        updateUrlSelection();
        poll();
      });
    });

    if (refreshBtn) {
      refreshBtn.addEventListener('click', function () { poll(); });
    }

    document.addEventListener('visibilitychange', function () {
      if (!document.hidden && state.live) {
        poll();
      } else if (state.timer) {
        clearTimeout(state.timer);
        state.timer = null;
      }
    });

    // Dynamic AJAX form submission
    if (cfg.form) {
      cfg.form.addEventListener('submit', function (ev) {
        ev.preventDefault();
        const submitBtn = cfg.submitBtn || cfg.form.querySelector('button[type="submit"], button:not([type])');
        const originalHtml = submitBtn ? submitBtn.innerHTML : '';
        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>Queueing…';
        }
        const formData = new FormData(cfg.form);
        fetch(cfg.form.getAttribute('action') || window.location.pathname, {
          method: 'POST',
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'X-CSRFToken': getCsrfToken(cfg.form),
          },
          body: formData,
        })
          .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
          .then(function (res) {
            if (!res.ok || !res.data.success) {
              const extra = res.data.rejected && res.data.rejected.length
                ? '<div class="small mt-1">Ignored: <code class="dm-code">' + esc(res.data.rejected.join(', ')) + '</code></div>'
                : '';
              showFeedback('error', res.data.error || 'Could not queue task.', extra);
              return;
            }
            let extraHtml = '';
            if (res.data.settings_note) {
              extraHtml += '<div class="small mt-1"><i class="fas fa-info-circle me-1"></i>' + esc(res.data.settings_note) + '</div>';
            }
            if (res.data.url_results || res.data.rejected) {
              extraHtml += renderUserUrlResults(res.data.url_results, res.data.rejected);
            }
            showFeedback('success', res.data.message || 'Task queued.', extraHtml);

            if (cfg.textarea) {
              cfg.textarea.value = '';
              cfg.textarea.dispatchEvent(new Event('input', { bubbles: true }));
            }
            if (cfg.fileInput) {
              cfg.fileInput.value = '';
            }
            if (res.data.batch_id) {
              state.selectedKind = 'batch';
              state.selectedId = String(res.data.batch_id);
              updateUrlSelection();
            } else if (res.data.task_id) {
              state.selectedKind = 'task';
              state.selectedId = String(res.data.task_id);
              updateUrlSelection();
            }
            poll();
          })
          .catch(function (err) {
            showFeedback('error', 'Request failed: ' + err.message);
          })
          .finally(function () {
            if (submitBtn) {
              submitBtn.disabled = false;
              submitBtn.innerHTML = originalHtml;
            }
          });
      });
    }

    // Initial render
    const initialEl = document.getElementById(cfg.initialDataId || 'crawler-initial-snapshot');
    if (initialEl && initialEl.textContent) {
      try {
        renderSnapshot(JSON.parse(initialEl.textContent));
      } catch (e) {
        poll();
      }
    } else {
      poll();
    }

    return { poll: poll };
  }

  window.CrawlerTracker = { init: init };
})(window);
