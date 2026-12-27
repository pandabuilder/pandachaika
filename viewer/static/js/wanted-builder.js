/* Interactive Wanted Gallery Builder frontend controller */
(function () {
  'use strict';

  const root = document.getElementById('wb-root');
  if (!root) return;

  const bootstrapEl = document.getElementById('wb-bootstrap');
  const BOOT = bootstrapEl ? JSON.parse(bootstrapEl.textContent) : {};
  const URLS = {
    explore: root.dataset.exploreUrl,
    facet: root.dataset.facetUrl,
    gaps: root.dataset.gapsUrl,
    suggest: root.dataset.suggestUrl,
    seed: root.dataset.seedUrl,
    create: root.dataset.createUrl,
    banUploader: root.dataset.banUploaderUrl,
  };

  function getCookie(name) {
    const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
    return m ? decodeURIComponent(m[1]) : '';
  }

  function esc(val) {
    if (window.DM && typeof window.DM.escapeHtml === 'function') {
      return window.DM.escapeHtml(val);
    }
    if (val === null || val === undefined) return '';
    return String(val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function fmtNum(val) {
    if (val === null || val === undefined || isNaN(Number(val))) return '-';
    return Number(val).toLocaleString();
  }

  function defaultState() {
    return {
      scope: 'archives',
      archive_group_id: '',
      archive_min_rating: '',
      only_favorites: false,
      wanted_tags: [],
      unwanted_tags: [],
      wanted_providers: [],
      unwanted_providers: [],
      wanted_categories: [],
      unwanted_categories: [],
      wanted_uploaders: [],
      unwanted_uploaders: [],
      search_title: '',
      regexp_search_title: false,
      regexp_search_title_icase: false,
      unwanted_title: '',
      regexp_unwanted_title: false,
      regexp_unwanted_title_icase: false,
      wanted_page_count_lower: 0,
      wanted_page_count_upper: 0,
      wait_for_time: '',
      wanted_tags_exclusive_scope: false,
      exclusive_scope_name: '',
      wanted_tags_accept_if_none_scope: '',
      custom_match_expression: '',
      strategy: 'single',
      sample_filter: 'all',
      tag_scope_filter: '',
      facet_search: '',
      hide_watched_artists: false,
      hide_watched_groups: false,
      editing_wanted_id: null,
      title: '',
      title_locked: false,
      title_jpn: '',
      reason: 'taste-builder',
      book_type: '',
      publisher: '',
      backlog_url_query: '',
      release_date: '',
      should_search: true,
      keep_searching: true,
      notify_when_found: true,
      public: false,
      restricted_to_links: false,
      add_to_archive_group_id: '',
      seed_label: '',
      seed_extra_tags: [],
    };
  }

  let state = defaultState();
  let activeTab = 'facets';
  let exploreTimer = null;
  let exploreController = null;
  let suggestTimer = null;
  let gapsLoadedKey = null;
  let lastExploreData = null;
  let facetPages = {
    artists: { offset: 0, limit: 15, has_more: false },
    groups: { offset: 0, limit: 15, has_more: false },
    tags: { offset: 0, limit: 15, has_more: false },
    uploaders: { offset: 0, limit: 15, has_more: false },
  };
  let gapPages = {
    artists: { offset: 0, limit: 18, has_more: false },
    groups: { offset: 0, limit: 18, has_more: false },
  };

  const $ = (id) => document.getElementById(id);

  // Pair mapping for like/avoid lists
  const KIND_FIELDS = {
    tag: { like: 'wanted_tags', avoid: 'unwanted_tags', label: 'tag' },
    provider: { like: 'wanted_providers', avoid: 'unwanted_providers', label: 'prov' },
    category: { like: 'wanted_categories', avoid: 'unwanted_categories', label: 'cat' },
    uploader: { like: 'wanted_uploaders', avoid: 'unwanted_uploaders', label: 'up' },
  };

  function toggleItem(kind, value, polarity) {
    const cfg = KIND_FIELDS[kind];
    if (!cfg || !value) return;
    const clean = String(value).trim();
    if (!clean) return;
    const targetKey = polarity === 'like' ? cfg.like : cfg.avoid;
    const otherKey = polarity === 'like' ? cfg.avoid : cfg.like;

    const inTarget = state[targetKey].includes(clean);
    state[otherKey] = state[otherKey].filter((v) => v !== clean);
    if (inTarget) {
      state[targetKey] = state[targetKey].filter((v) => v !== clean);
    } else {
      state[targetKey] = state[targetKey].concat([clean]);
    }
    maybeAdjustStrategy();
    renderTasteBar();
    scheduleExplore(true);
  }

  function addItem(kind, value, polarity) {
    const cfg = KIND_FIELDS[kind];
    if (!cfg || !value) return;
    const clean = String(value).trim();
    if (!clean) return;
    const targetKey = polarity === 'like' ? cfg.like : cfg.avoid;
    const otherKey = polarity === 'like' ? cfg.avoid : cfg.like;
    state[otherKey] = state[otherKey].filter((v) => v !== clean);
    if (!state[targetKey].includes(clean)) {
      state[targetKey] = state[targetKey].concat([clean]);
    }
    maybeAdjustStrategy();
    renderTasteBar();
    scheduleExplore(true);
  }

  function removeItem(kind, value, polarity) {
    const cfg = KIND_FIELDS[kind];
    if (!cfg) return;
    const targetKey = polarity === 'like' ? cfg.like : cfg.avoid;
    state[targetKey] = state[targetKey].filter((v) => v !== value);
    maybeAdjustStrategy();
    renderTasteBar();
    scheduleExplore(true);
  }

  function flipItem(kind, value, fromPolarity) {
    const toPolarity = fromPolarity === 'like' ? 'avoid' : 'like';
    addItem(kind, value, toPolarity);
  }

  function maybeAdjustStrategy() {
    const artists = state.wanted_tags.filter((t) => t.startsWith('artist:'));
    const groups = state.wanted_tags.filter((t) => t.startsWith('group:'));
    const stratWrap = $('wb-strategy-wrap');
    const showStrat = artists.length >= 2 || groups.length >= 2;
    if (stratWrap) stratWrap.classList.toggle('d-none', !showStrat);

    if (!showStrat) {
      state.strategy = 'single';
    } else {
      if (state.strategy === 'split_by_artist' && artists.length < 2) state.strategy = 'single';
      if (state.strategy === 'split_by_group' && groups.length < 2) state.strategy = 'single';
    }

    const radio = document.querySelector('input[name="wb-strategy"][value="' + state.strategy + '"]');
    if (radio) radio.checked = true;
    const artistRadio = $('wb-strat-artist');
    const groupRadio = $('wb-strat-group');
    if (artistRadio) artistRadio.disabled = artists.length < 2;
    if (groupRadio) groupRadio.disabled = groups.length < 2;
  }

  function syncInputsFromState() {
    const scopeRadio = document.querySelector('input[name="wb-scope"][value="' + state.scope + '"]');
    if (scopeRadio) scopeRadio.checked = true;
    $('wb-archive-scope-controls').classList.toggle('d-none', state.scope !== 'archives');

    $('wb-archive-group-filter').value = state.archive_group_id || '';
    $('wb-min-rating-filter').value = state.archive_min_rating || '';
    $('wb-only-favorites').checked = !!state.only_favorites;
    $('wb-facet-search').value = state.facet_search || '';
    $('wb-hide-watched-artists').checked = !!state.hide_watched_artists;
    $('wb-hide-watched-groups').checked = !!state.hide_watched_groups;

    $('wb-title').value = state.title || '';
    $('wb-search-title').value = state.search_title || '';
    $('wb-regexp-search').checked = !!state.regexp_search_title;
    $('wb-regexp-search-icase').checked = !!state.regexp_search_title_icase;
    $('wb-unwanted-title').value = state.unwanted_title || '';
    $('wb-regexp-unwanted').checked = !!state.regexp_unwanted_title;
    $('wb-regexp-unwanted-icase').checked = !!state.regexp_unwanted_title_icase;
    $('wb-pages-lower').value = state.wanted_page_count_lower || '';
    $('wb-pages-upper').value = state.wanted_page_count_upper || '';
    $('wb-wait-time').value = state.wait_for_time || '';
    updateWaitPresetHighlight();

    $('wb-should-search').checked = !!state.should_search;
    $('wb-keep-searching').checked = !!state.keep_searching;
    $('wb-notify').checked = !!state.notify_when_found;
    $('wb-public').checked = !!state.public;
    $('wb-restricted-links').checked = !!state.restricted_to_links;

    $('wb-exclusive-scope').checked = !!state.wanted_tags_exclusive_scope;
    $('wb-exclusive-scope-name').value = state.exclusive_scope_name || '';
    $('wb-accept-none-scope').value = state.wanted_tags_accept_if_none_scope || '';
    $('wb-add-group').value = state.add_to_archive_group_id || '';
    $('wb-reason').value = state.reason || '';
    $('wb-book-type').value = state.book_type || '';
    $('wb-publisher').value = state.publisher || '';
    $('wb-release-date').value = state.release_date || '';
    $('wb-backlog-query').value = state.backlog_url_query || '';
    $('wb-custom-es').value = state.custom_match_expression || '';

    const sfRadio = document.querySelector('input[name="wb-sample-filter"][value="' + state.sample_filter + '"]');
    if (sfRadio) sfRadio.checked = true;

    maybeAdjustStrategy();
    renderContextBanner();
    renderTasteBar();
  }

  function updateWaitPresetHighlight() {
    document.querySelectorAll('.wb-wait-btn').forEach((btn) => {
      btn.classList.toggle('active', (btn.dataset.wait || '') === (state.wait_for_time || ''));
    });
  }

  function renderContextBanner() {
    const banner = $('wb-context-banner');
    const textEl = $('wb-context-banner-text');
    const extraEl = $('wb-seed-extra-tags');
    const updateBtn = $('wb-update-btn');
    const updateIdEl = $('wb-update-btn-id');

    if (updateBtn && updateIdEl) {
      const isEditing = !!state.editing_wanted_id;
      updateBtn.classList.toggle('d-none', !isEditing);
      updateIdEl.textContent = isEditing ? String(state.editing_wanted_id) : '';
    }

    if (!state.seed_label && !state.editing_wanted_id) {
      banner.classList.add('d-none');
      return;
    }
    banner.classList.remove('d-none');
    if (state.editing_wanted_id) {
      textEl.innerHTML = '<i class="fas fa-edit me-1"></i><strong>Editing existing Wanted Gallery #' +
        esc(state.editing_wanted_id) + '</strong> (' + esc(state.seed_label || state.title) +
        ') — you can update it in place or save as a new copy.';
    } else {
      textEl.innerHTML = '<i class="fas fa-seedling me-1"></i>Seeded from <strong>' + esc(state.seed_label) + '</strong>.';
    }

    if (state.seed_extra_tags && state.seed_extra_tags.length > 0) {
      const chips = state.seed_extra_tags
        .filter((t) => !state.wanted_tags.includes(t) && !state.unwanted_tags.includes(t))
        .slice(0, 18)
        .map((t) =>
          '<span class="wb-sample-tag">' +
            '<span>' + esc(t) + '</span>' +
            '<button type="button" class="wb-st-like" data-wb-act="like" data-wb-kind="tag" data-wb-val="' + esc(t) + '" title="Like tag"><i class="fas fa-plus"></i></button>' +
            '<button type="button" class="wb-st-avoid" data-wb-act="avoid" data-wb-kind="tag" data-wb-val="' + esc(t) + '" title="Avoid tag"><i class="fas fa-minus"></i></button>' +
          '</span>'
        ).join('');
      if (chips) {
        extraEl.innerHTML = '<div class="mb-1 dm-dim">Other tags from this item (click + / &minus; to add):</div><div class="wb-sample-tags">' + chips + '</div>';
        extraEl.classList.remove('d-none');
      } else {
        extraEl.classList.add('d-none');
      }
    } else {
      extraEl.classList.add('d-none');
    }
  }

  function renderTasteBar() {
    const likes = [];
    const avoids = [];

    state.wanted_tags.forEach((v) => likes.push({ kind: 'tag', val: v }));
    state.wanted_providers.forEach((v) => likes.push({ kind: 'provider', val: v }));
    state.wanted_categories.forEach((v) => likes.push({ kind: 'category', val: v }));
    state.wanted_uploaders.forEach((v) => likes.push({ kind: 'uploader', val: v }));

    state.unwanted_tags.forEach((v) => avoids.push({ kind: 'tag', val: v }));
    state.unwanted_providers.forEach((v) => avoids.push({ kind: 'provider', val: v }));
    state.unwanted_categories.forEach((v) => avoids.push({ kind: 'category', val: v }));
    state.unwanted_uploaders.forEach((v) => avoids.push({ kind: 'uploader', val: v }));

    $('wb-like-count').textContent = '(' + likes.length + ')';
    $('wb-avoid-count').textContent = '(' + avoids.length + ')';

    const renderList = (items, polarity, emptyMsg) => {
      if (!items.length) {
        return '<span class="small dm-dim">' + emptyMsg + '</span>';
      }
      const cls = polarity === 'like' ? 'wb-pill-like' : 'wb-pill-avoid';
      return items.map((item) => {
        const showKind = item.kind !== 'tag'
          ? '<span class="wb-pill-kind">' + esc(KIND_FIELDS[item.kind].label) + ':</span>'
          : '';
        return (
          '<span class="wb-pill ' + cls + '">' +
            showKind +
            '<span class="wb-pill-text" title="' + esc(item.val) + '">' + esc(item.val) + '</span>' +
            '<button type="button" class="wb-pill-btn" data-wb-flip="' + polarity + '" data-wb-kind="' + item.kind + '" data-wb-val="' + esc(item.val) + '" title="Move to ' + (polarity === 'like' ? 'Avoid' : 'Like') + '"><i class="fas fa-exchange-alt"></i></button>' +
            '<button type="button" class="wb-pill-btn" data-wb-remove="' + polarity + '" data-wb-kind="' + item.kind + '" data-wb-val="' + esc(item.val) + '" title="Remove"><i class="fas fa-times"></i></button>' +
          '</span>'
        );
      }).join('');
    };

    $('wb-like-pills').innerHTML = renderList(
      likes,
      'like',
      'Pick artists, tags, languages, providers, or categories below to start drilling down.'
    );
    $('wb-avoid-pills').innerHTML = renderList(
      avoids,
      'avoid',
      'Avoid unwanted tags, languages, providers, categories, or uploaders.'
    );

    renderContextBanner();
  }

  function buildPayload() {
    return {
      scope: state.scope,
      archive_group_id: state.archive_group_id || null,
      archive_min_rating: state.archive_min_rating || null,
      only_favorites: !!state.only_favorites,
      wanted_tags: state.wanted_tags,
      unwanted_tags: state.unwanted_tags,
      wanted_providers: state.wanted_providers,
      unwanted_providers: state.unwanted_providers,
      wanted_categories: state.wanted_categories,
      unwanted_categories: state.unwanted_categories,
      wanted_uploaders: state.wanted_uploaders,
      unwanted_uploaders: state.unwanted_uploaders,
      search_title: state.search_title,
      regexp_search_title: state.regexp_search_title,
      regexp_search_title_icase: state.regexp_search_title_icase,
      unwanted_title: state.unwanted_title,
      regexp_unwanted_title: state.regexp_unwanted_title,
      regexp_unwanted_title_icase: state.regexp_unwanted_title_icase,
      wanted_page_count_lower: state.wanted_page_count_lower || 0,
      wanted_page_count_upper: state.wanted_page_count_upper || 0,
      wait_for_time: state.wait_for_time,
      wanted_tags_exclusive_scope: state.wanted_tags_exclusive_scope,
      exclusive_scope_name: state.exclusive_scope_name,
      wanted_tags_accept_if_none_scope: state.wanted_tags_accept_if_none_scope,
      custom_match_expression: state.custom_match_expression,
      strategy: state.strategy,
      sample_filter: state.sample_filter,
      tag_scope_filter: state.tag_scope_filter,
      facet_search: state.facet_search,
      hide_watched_artists: !!state.hide_watched_artists,
      hide_watched_groups: !!state.hide_watched_groups,
      editing_wanted_id: state.editing_wanted_id,
      title: state.title_locked ? state.title : '',
      title_jpn: state.title_jpn,
      reason: state.reason,
      book_type: state.book_type,
      publisher: state.publisher,
      backlog_url_query: state.backlog_url_query,
      release_date: state.release_date,
      should_search: state.should_search,
      keep_searching: state.keep_searching,
      notify_when_found: state.notify_when_found,
      public: state.public,
      restricted_to_links: state.restricted_to_links,
      add_to_archive_group_id: state.add_to_archive_group_id || null,
    };
  }

  function scheduleExplore(immediate) {
    if (exploreTimer) clearTimeout(exploreTimer);
    exploreTimer = setTimeout(runExplore, immediate ? 40 : 180);
  }

  async function runExplore() {
    if (exploreController) {
      try { exploreController.abort(); } catch (e) {}
    }
    exploreController = new AbortController();
    $('wb-loading-indicator').classList.remove('d-none');

    try {
      const resp = await fetch(URLS.explore, {
        method: 'POST',
        credentials: 'same-origin',
        signal: exploreController.signal,
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': getCookie('csrftoken'),
        },
        body: JSON.stringify(buildPayload()),
      });
      const data = await resp.json();
      if (!resp.ok || !data.valid) {
        showError(data.error || 'Could not evaluate current taste profile.');
        return;
      }
      hideError();
      lastExploreData = data;
      renderExploreResponse(data);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      showError('Request failed: ' + String(err));
    } finally {
      $('wb-loading-indicator').classList.add('d-none');
    }
  }

  function showError(msg) {
    const box = $('wb-error-box');
    box.textContent = msg;
    box.classList.remove('d-none');
  }

  function hideError() {
    $('wb-error-box').classList.add('d-none');
  }

  function renderFacetRows(container, items, kind, opts) {
    opts = opts || {};
    if (!items || !items.length) {
      container.innerHTML = '<div class="small dm-dim p-2">No items in this slice.</div>';
      return;
    }
    const offset = opts.offset || 0;
    const maxCnt = Math.max(1, ...items.map((x) => x.count || 0));
    const cfg = KIND_FIELDS[kind];
    const likedSet = new Set(state[cfg.like]);
    const avoidedSet = new Set(state[cfg.avoid]);

    container.innerHTML = items.map((item, idx) => {
      const val = kind === 'tag' ? item.tag : item.value;
      const display = kind === 'tag' ? (opts.stripScope ? item.name : item.tag) : (item.label || item.value);
      const isLiked = likedSet.has(val);
      const isAvoided = avoidedSet.has(val);
      const rowCls = isLiked ? 'is-liked' : (isAvoided ? 'is-avoided' : '');
      const pct = Math.max(3, Math.round(((item.count || 0) / maxCnt) * 100));
      const rankHtml = offset > 0
        ? '<span class="wb-facet-rank">#' + (offset + idx + 1) + '</span>'
        : '';

      const badges = [];
      if (opts.showWatched) {
        if (item.watched_count > 0) {
          badges.push('<span class="wb-badge-watched" title="Watched by ' + item.watched_count + ' active Wanted Gallery rule(s)"><i class="fas fa-eye me-1"></i>' + item.watched_count + '</span>');
        } else {
          badges.push('<span class="wb-badge-unwatched" title="No active Wanted Gallery watches this yet">Unwatched</span>');
        }
        if (item.missing_count > 0) {
          badges.push('<span class="wb-badge-missing" title="' + item.missing_count + ' unarchived gallery(ies) in catalog">+' + item.missing_count + ' new</span>');
        }
      }
      if (item.globally_banned) {
        badges.push('<span class="wb-badge-banned" title="Already in Global Ban Filters">Banned</span>');
      }

      return (
        '<div class="wb-facet-row ' + rowCls + '">' +
          rankHtml +
          '<div class="wb-facet-main">' +
            '<div class="wb-facet-name">' +
              '<span class="wb-facet-label" title="' + esc(val) + '">' + esc(display) + '</span>' +
              badges.join('') +
            '</div>' +
            '<div class="wb-facet-bar-track"><div class="wb-facet-bar-fill" style="width:' + pct + '%"></div></div>' +
          '</div>' +
          '<span class="wb-facet-count" title="Count in current slice">' + fmtNum(item.count) + '</span>' +
          '<div class="wb-act-group">' +
            '<button type="button" class="wb-act-btn wb-like ' + (isLiked ? 'active' : '') + '" data-wb-toggle="like" data-wb-kind="' + kind + '" data-wb-val="' + esc(val) + '" title="Like ' + esc(val) + '"><i class="fas fa-plus"></i></button>' +
            '<button type="button" class="wb-act-btn wb-avoid ' + (isAvoided ? 'active' : '') + '" data-wb-toggle="avoid" data-wb-kind="' + kind + '" data-wb-val="' + esc(val) + '" title="Avoid ' + esc(val) + '"><i class="fas fa-minus"></i></button>' +
          '</div>' +
        '</div>'
      );
    }).join('');
  }

  function renderFacetPager(footEl, targetKey, meta, itemCount, attrPrefix) {
    if (!footEl) return;
    const offset = (meta && meta.offset) || 0;
    const limit = (meta && meta.limit) || 15;
    const hasMore = !!(meta && meta.has_more);
    if (offset === 0 && !hasMore) {
      footEl.classList.add('d-none');
      footEl.innerHTML = '';
      return;
    }
    const startNum = itemCount > 0 ? offset + 1 : 0;
    const endNum = offset + itemCount;
    const rangeTxt = itemCount > 0 ? ('#' + startNum + '–' + endNum) : 'No more items';
    const prevOffset = Math.max(0, offset - limit);
    const nextOffset = offset + limit;

    const topBtn = offset > limit
      ? '<button type="button" class="btn btn-outline-secondary btn-sm" data-' + attrPrefix + '="' + targetKey + '" data-wb-offset="0" title="Back to #1"><i class="fas fa-angle-double-left"></i></button>'
      : '';
    const prevBtn = offset > 0
      ? '<button type="button" class="btn btn-outline-secondary btn-sm" data-' + attrPrefix + '="' + targetKey + '" data-wb-offset="' + prevOffset + '"><i class="fas fa-chevron-left me-1"></i>Prev</button>'
      : '';
    const nextBtn = hasMore
      ? '<button type="button" class="btn btn-outline-info btn-sm" data-' + attrPrefix + '="' + targetKey + '" data-wb-offset="' + nextOffset + '">Get next ' + limit + '<i class="fas fa-chevron-right ms-1"></i></button>'
      : '<span class="small dm-dim">End of list</span>';

    footEl.innerHTML =
      '<span class="font-monospace">' + rangeTxt + '</span>' +
      '<div class="d-flex align-items-center gap-1">' + topBtn + prevBtn + nextBtn + '</div>';
    footEl.classList.remove('d-none');
  }

  const FACET_CONFIG = {
    artists: { bodyId: 'wb-facet-artists', footId: 'wb-facet-foot-artists', kind: 'tag', opts: { showWatched: true, stripScope: true } },
    groups: { bodyId: 'wb-facet-groups', footId: 'wb-facet-foot-groups', kind: 'tag', opts: { showWatched: true, stripScope: true } },
    tags: { bodyId: 'wb-facet-tags', footId: 'wb-facet-foot-tags', kind: 'tag', opts: {} },
    uploaders: { bodyId: 'wb-facet-uploaders', footId: 'wb-facet-foot-uploaders', kind: 'uploader', opts: {} },
  };

  async function loadFacetPage(facetName, newOffset) {
    const cfg = FACET_CONFIG[facetName];
    if (!cfg) return;
    const footEl = $(cfg.footId);
    const bodyEl = $(cfg.bodyId);
    if (footEl) {
      footEl.querySelectorAll('button').forEach((b) => { b.disabled = true; });
    }
    const payload = buildPayload();
    payload.facet = facetName;
    payload.offset = Math.max(0, newOffset || 0);
    payload.limit = (facetPages[facetName] && facetPages[facetName].limit) || 15;

    try {
      const resp = await fetch(URLS.facet, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': getCookie('csrftoken'),
        },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok || !data.valid) {
        showError(data.error || 'Could not load next facet page.');
        return;
      }
      const meta = { offset: data.offset, limit: data.limit, has_more: data.has_more };
      facetPages[facetName] = meta;
      renderFacetRows(bodyEl, data.items, cfg.kind, Object.assign({}, cfg.opts, { offset: data.offset }));
      renderFacetPager(footEl, facetName, meta, (data.items || []).length, 'wb-facet-page');
      if (bodyEl) bodyEl.scrollTop = 0;
    } catch (err) {
      showError('Failed to load next items: ' + String(err));
    }
  }

  function renderProvCatPanel(container, providers, categories) {
    let html = '';
    html += '<div class="px-2 pt-1 pb-1 dm-lbl" style="font-size:0.7rem;">Providers</div>';
    if (providers && providers.length) {
      const tmpP = document.createElement('div');
      renderFacetRows(tmpP, providers, 'provider', {});
      html += tmpP.innerHTML;
    } else {
      html += '<div class="small dm-dim px-2 pb-1">None in slice.</div>';
    }
    html += '<div class="px-2 pt-2 pb-1 dm-lbl border-top" style="font-size:0.7rem; border-color: var(--pg-border-subtle) !important;">Categories</div>';
    if (categories && categories.length) {
      const tmpC = document.createElement('div');
      renderFacetRows(tmpC, categories, 'category', {});
      html += tmpC.innerHTML;
    } else {
      html += '<div class="small dm-dim px-2 pb-1">None in slice.</div>';
    }
    container.innerHTML = html;
  }

  function renderSampleCards(samples) {
    const grid = $('wb-sample-grid');
    if (!samples || !samples.length) {
      grid.innerHTML = '<div class="small dm-dim">No matching galleries for this filter.</div>';
      return;
    }
    grid.innerHTML = samples.map((item) => {
      const thumb = item.thumbnail
        ? '<img src="' + esc(item.thumbnail) + '" alt="" class="wb-sample-thumb" loading="lazy">'
        : '<div class="wb-sample-thumb-empty"><i class="fas fa-image"></i></div>';

      const statusBadge = item.owned
        ? '<a href="' + esc(item.archive_url) + '" target="_blank" rel="noopener" class="badge bg-success text-decoration-none">In Collection (' + item.archive_count + ')</a>'
        : '<span class="badge bg-warning text-dark">Missing</span>';

      const uploaderHtml = item.uploader
        ? '<span class="wb-sample-tag">' +
            '<span><i class="fas fa-user me-1"></i>' + esc(item.uploader) + '</span>' +
            '<button type="button" class="wb-st-like" data-wb-act="like" data-wb-kind="uploader" data-wb-val="' + esc(item.uploader) + '" title="Like uploader"><i class="fas fa-plus"></i></button>' +
            '<button type="button" class="wb-st-avoid" data-wb-act="avoid" data-wb-kind="uploader" data-wb-val="' + esc(item.uploader) + '" title="Avoid uploader"><i class="fas fa-minus"></i></button>' +
          '</span>'
        : '';

      const tagsHtml = (item.tags || []).map((t) =>
        '<span class="wb-sample-tag">' +
          '<span>' + esc(t) + '</span>' +
          '<button type="button" class="wb-st-like" data-wb-act="like" data-wb-kind="tag" data-wb-val="' + esc(t) + '" title="Like ' + esc(t) + '"><i class="fas fa-plus"></i></button>' +
          '<button type="button" class="wb-st-avoid" data-wb-act="avoid" data-wb-kind="tag" data-wb-val="' + esc(t) + '" title="Avoid ' + esc(t) + '"><i class="fas fa-minus"></i></button>' +
        '</span>'
      ).join('');

      return (
        '<div class="wb-sample-card">' +
          '<div class="wb-sample-top">' +
            thumb +
            '<div class="flex-grow-1" style="min-width:0;">' +
              '<a href="' + esc(item.url) + '" target="_blank" rel="noopener" class="wb-sample-title text-decoration-none" title="' + esc(item.title) + '">' + esc(item.title) + '</a>' +
              '<div class="d-flex flex-wrap gap-1 mt-1">' +
                statusBadge +
                (item.provider ? '<span class="badge bg-secondary">' + esc(item.provider) + '</span>' : '') +
                (item.category ? '<span class="badge bg-dark border border-secondary">' + esc(item.category) + '</span>' : '') +
                (item.filecount ? '<span class="badge bg-dark border border-secondary">' + esc(item.filecount) + 'p</span>' : '') +
              '</div>' +
            '</div>' +
          '</div>' +
          '<div class="wb-sample-tags">' + uploaderHtml + tagsHtml + '</div>' +
        '</div>'
      );
    }).join('');
  }

  function renderExploreResponse(data) {
    // Corpus label
    const scopeLabels = {
      archives: 'archives in slice',
      galleries: 'galleries in slice',
      missing: 'unarchived galleries in slice',
    };
    $('wb-corpus-summary').textContent = fmtNum(data.corpus.count) + ' ' + (scopeLabels[data.corpus.scope] || 'items');

    // KPIs
    const imp = data.impact;
    $('wb-kpi-matching').textContent = fmtNum(imp.matching_total);
    $('wb-kpi-matching-sub').textContent = imp.match_percentage + '% of ' + fmtNum(imp.total_eligible) + ' eligible';
    $('wb-kpi-owned').textContent = fmtNum(imp.owned_count);
    const ownedPct = imp.matching_total > 0 ? Math.round((imp.owned_count / imp.matching_total) * 100) : 0;
    $('wb-kpi-owned-sub').textContent = ownedPct + '% of matches owned';
    $('wb-kpi-missing').textContent = fmtNum(imp.missing_count);
    $('wb-kpi-overlap').textContent = fmtNum(imp.overlap_count);
    $('wb-kpi-overlap').className = 'dm-val ' + (imp.overlap_count > 0 ? 'text-warning' : 'text-info');
    $('wb-tab-samples-badge').textContent = fmtNum(imp.matching_total);

    if (imp.page_stats && imp.page_stats.avg) {
      $('wb-page-stats-hint').textContent = 'Pages: ' + imp.page_stats.min + '–' + imp.page_stats.max + ' (avg ' + imp.page_stats.avg + ')';
    } else {
      $('wb-page-stats-hint').textContent = '';
    }

    // Facets + pagers
    const fm = data.facet_meta || {};
    Object.keys(FACET_CONFIG).forEach((facetName) => {
      const cfg = FACET_CONFIG[facetName];
      const meta = fm[facetName] || { offset: 0, limit: 15, has_more: false };
      facetPages[facetName] = meta;
      const items = (data.facets && data.facets[facetName]) || [];
      renderFacetRows($(cfg.bodyId), items, cfg.kind, Object.assign({}, cfg.opts, { offset: meta.offset || 0 }));
      renderFacetPager($(cfg.footId), facetName, meta, items.length, 'wb-facet-page');
    });
    renderFacetRows($('wb-facet-languages'), data.facets.languages, 'tag', { stripScope: true });
    renderProvCatPanel($('wb-facet-prov-cat'), data.facets.providers, data.facets.categories);

    // Samples
    renderSampleCards(data.samples);

    // Warnings
    const warnBox = $('wb-warnings-box');
    if (data.warnings && data.warnings.length) {
      warnBox.innerHTML = data.warnings.map((w) =>
        '<div class="alert alert-warning py-1 px-2 small mb-1"><i class="fas fa-exclamation-triangle me-1"></i>' + esc(w) + '</div>'
      ).join('');
      warnBox.classList.remove('d-none');
    } else {
      warnBox.classList.add('d-none');
    }

    // Global ban overlap
    const banBox = $('wb-ban-overlap-box');
    const banTags = (data.ban_overlap && data.ban_overlap.tags) || [];
    const banUps = (data.ban_overlap && data.ban_overlap.uploaders) || [];
    if (banTags.length || banUps.length) {
      const parts = [];
      if (banTags.length) parts.push('tags: ' + banTags.join(', '));
      if (banUps.length) parts.push('uploaders: ' + banUps.join(', '));
      banBox.innerHTML = '<i class="fas fa-shield-alt text-info me-1"></i>Already covered by Global Ban Filters: <strong>' + esc(parts.join(' · ')) + '</strong>.';
      banBox.classList.remove('d-none');
    } else {
      banBox.classList.add('d-none');
    }

    // Suggestions
    const sugBox = $('wb-suggestions-box');
    if (data.suggestions && data.suggestions.length) {
      sugBox.innerHTML = data.suggestions.map((s, idx) => {
        const btn = s.action && s.action_label
          ? '<button type="button" class="btn btn-outline-info btn-sm py-0 flex-shrink-0" data-wb-sug-idx="' + idx + '">' + esc(s.action_label) + '</button>'
          : '';
        return (
          '<div class="wb-suggestion-item wb-suggestion-' + esc(s.severity || 'tip') + '">' +
            '<span><i class="fas fa-lightbulb text-warning me-1"></i>' + esc(s.message) + '</span>' +
            btn +
          '</div>'
        );
      }).join('');
      sugBox.classList.remove('d-none');
    } else {
      sugBox.classList.add('d-none');
    }

    // Overlaps
    const ovCard = $('wb-overlaps-card');
    const ovList = $('wb-overlaps-list');
    if (data.overlaps && data.overlaps.length) {
      $('wb-overlaps-count').textContent = String(data.overlaps.length);
      ovList.innerHTML = data.overlaps.map((o) => {
        const sevBadge = o.severity === 'exact'
          ? '<span class="badge bg-danger">Duplicate</span>'
          : (o.severity === 'high' ? '<span class="badge bg-warning text-dark">High overlap</span>' : '<span class="badge bg-info text-dark">Partial</span>');
        const statusBadge = o.active
          ? '<span class="badge bg-success">Active</span>'
          : (o.found ? '<span class="badge bg-secondary">Found</span>' : '<span class="badge bg-secondary">Paused</span>');
        const editAction = BOOT.can_change
          ? '<button type="button" class="btn btn-outline-info btn-sm py-0 px-1" data-wb-load-wanted="' + o.id + '" data-wb-load-mode="edit" title="Load into builder to edit"><i class="fas fa-edit"></i></button>'
          : '';
        return (
          '<div class="wb-overlap-item wb-overlap-' + esc(o.severity) + '">' +
            '<div class="d-flex justify-content-between align-items-start gap-2">' +
              '<div style="min-width:0;">' +
                '<a href="' + esc(o.url) + '" target="_blank" rel="noopener" class="fw-semibold text-decoration-none">#' + o.id + ' ' + esc(o.title) + '</a>' +
                '<div class="small dm-muted mt-1">' + esc((o.reasons || []).join(' · ')) + '</div>' +
              '</div>' +
              '<div class="d-flex align-items-center gap-1 flex-shrink-0">' +
                sevBadge + statusBadge + editAction +
              '</div>' +
            '</div>' +
          '</div>'
        );
      }).join('');
      ovCard.classList.remove('d-none');
    } else {
      ovCard.classList.add('d-none');
    }

    // Compiled rule preview
    const comp = data.compiled;
    if (!state.title_locked) {
      $('wb-title').placeholder = comp.auto_title || 'Auto-generated from likes...';
    }
    const isBatch = comp.rule_count > 1;
    $('wb-compiled-count-lbl').textContent = comp.rule_count + (comp.rule_count === 1 ? ' rule' : ' rules');
    const skipWrap = $('wb-skip-watched-wrap');
    if (skipWrap) skipWrap.classList.toggle('d-none', !isBatch);

    const createBtnLabel = $('wb-create-btn-label');
    if (createBtnLabel) {
      createBtnLabel.textContent = isBatch
        ? 'Create ' + comp.rule_count + ' Wanted Galleries'
        : 'Create Wanted Gallery';
    }

    const previewBox = $('wb-compiled-preview');
    if (comp.rules && comp.rules.length) {
      previewBox.innerHTML = comp.rules.map((r) => {
        const watched = r.already_watched
          ? ' <span class="wb-badge-watched">Already watched</span>'
          : '';
        const esLine = r.match_expression
          ? '<div class="mt-1"><span class="dm-dim">match_expression:</span> <span class="wb-code-inline">' + esc(r.match_expression) + '</span></div>'
          : '';
        return (
          '<div class="pb-2 mb-2 border-bottom" style="border-color: var(--pg-border-subtle) !important;">' +
            '<div class="fw-semibold">' + esc(r.title) + watched + '</div>' +
            '<div class="small dm-muted">' + esc(r.summary) + '</div>' +
            esLine +
          '</div>'
        );
      }).join('');
    }

    // Show uploader ban helper if avoided uploaders exist and ES match is off
    const banHelper = $('wb-ban-uploader-helper');
    if (banHelper) {
      banHelper.classList.toggle('d-none', BOOT.es_match_enabled || state.unwanted_uploaders.length === 0);
    }
  }

  async function loadGaps(force, overrides) {
    if (overrides && overrides.artists_offset !== undefined) {
      gapPages.artists.offset = Math.max(0, overrides.artists_offset);
    } else if (force) {
      gapPages.artists.offset = 0;
    }
    if (overrides && overrides.groups_offset !== undefined) {
      gapPages.groups.offset = Math.max(0, overrides.groups_offset);
    } else if (force) {
      gapPages.groups.offset = 0;
    }

    const key = [
      state.archive_group_id,
      state.archive_min_rating,
      state.only_favorites,
      gapPages.artists.offset,
      gapPages.groups.offset,
    ].join('|');
    if (!force && !overrides && gapsLoadedKey === key) return;
    gapsLoadedKey = key;

    const params = new URLSearchParams();
    if (state.archive_group_id) params.set('archive_group_id', state.archive_group_id);
    if (state.archive_min_rating) params.set('min_rating', state.archive_min_rating);
    if (state.only_favorites) params.set('only_favorites', '1');
    if (gapPages.artists.offset) params.set('artists_offset', String(gapPages.artists.offset));
    if (gapPages.groups.offset) params.set('groups_offset', String(gapPages.groups.offset));

    if (!overrides) {
      $('wb-gaps-summary').textContent = 'Analyzing your archives against existing Wanted Galleries...';
    }
    try {
      const resp = await fetch(URLS.gaps + '?' + params.toString(), { credentials: 'same-origin' });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || 'Failed to load gaps');
      renderGaps(data);
    } catch (err) {
      $('wb-gaps-summary').textContent = 'Could not load taste gaps: ' + String(err);
    }
  }

  function renderUnwatchedList(container, items, offset) {
    offset = offset || 0;
    if (!items || !items.length) {
      container.innerHTML = '<div class="small dm-dim p-2">All of your top collected entries here are already watched, or no archives match.</div>';
      return;
    }
    const maxCnt = Math.max(1, ...items.map((x) => x.archive_count || 0));
    container.innerHTML = items.map((item, idx) => {
      const pct = Math.max(4, Math.round((item.archive_count / maxCnt) * 100));
      const rankHtml = offset > 0
        ? '<span class="wb-facet-rank">#' + (offset + idx + 1) + '</span>'
        : '';
      const langHint = item.top_languages && item.top_languages.length
        ? ' <span class="small dm-dim">(' + esc(item.top_languages.map((l) => l.split(':')[1] || l).join(', ')) + ')</span>'
        : '';
      const missingBadge = item.missing_count > 0
        ? '<span class="wb-badge-missing">+' + item.missing_count + ' missing</span>'
        : '';
      const addWithLangBtn = item.top_languages && item.top_languages.length
        ? '<button type="button" class="btn btn-outline-info btn-sm py-0 px-1" style="font-size:0.7rem;" data-wb-gap-add="' + esc(item.tag) + '" data-wb-gap-lang="' + esc(item.top_languages[0]) + '" title="Add artist + top language">+ &amp; lang</button>'
        : '';
      return (
        '<div class="wb-facet-row">' +
          rankHtml +
          '<div class="wb-facet-main">' +
            '<div class="wb-facet-name">' +
              '<span class="wb-facet-label" title="' + esc(item.tag) + '">' + esc(item.name) + langHint + '</span>' +
              missingBadge +
            '</div>' +
            '<div class="wb-facet-bar-track"><div class="wb-facet-bar-fill" style="width:' + pct + '%"></div></div>' +
          '</div>' +
          '<span class="wb-facet-count" title="Archives owned">' + fmtNum(item.archive_count) + ' owned</span>' +
          '<div class="wb-act-group">' +
            addWithLangBtn +
            '<button type="button" class="wb-act-btn wb-like" data-wb-act="like" data-wb-kind="tag" data-wb-val="' + esc(item.tag) + '" title="Add to Likes"><i class="fas fa-plus"></i></button>' +
          '</div>' +
        '</div>'
      );
    }).join('');
  }

  function renderAvoidCandidates(container, items, kind) {
    if (!items || !items.length) {
      container.innerHTML = '<div class="small dm-dim p-2">No strong skip patterns detected yet.</div>';
      return;
    }
    container.innerHTML = items.map((item) => {
      const val = kind === 'tag' ? item.tag : item.uploader;
      const bannedBadge = item.globally_banned ? '<span class="wb-badge-banned">Banned</span>' : '';
      return (
        '<div class="wb-facet-row">' +
          '<div class="wb-facet-main">' +
            '<div class="wb-facet-name">' +
              '<span class="wb-facet-label" title="' + esc(val) + '">' + esc(val) + '</span>' +
              bannedBadge +
            '</div>' +
            '<div class="small dm-dim">' + item.missing_count + ' unarchived vs ' + item.owned_count + ' owned (' + item.skip_rate + '% skipped)</div>' +
          '</div>' +
          '<button type="button" class="wb-act-btn wb-avoid" data-wb-act="avoid" data-wb-kind="' + kind + '" data-wb-val="' + esc(val) + '" title="Add to Avoids"><i class="fas fa-minus"></i></button>' +
        '</div>'
      );
    }).join('');
  }

  function renderGaps(data) {
    const s = data.summary || {};
    $('wb-gaps-summary').innerHTML =
      'Across <strong>' + fmtNum(s.total_archives) + '</strong> archives and <strong>' + fmtNum(s.active_wanted) + '</strong> active wanted rules: ' +
      '<strong>' + fmtNum(s.top_artists_watched) + ' / ' + fmtNum(s.top_artists_total) + '</strong> of your top artists and ' +
      '<strong>' + fmtNum(s.top_groups_watched) + ' / ' + fmtNum(s.top_groups_total) + '</strong> of your top groups are currently watched.';

    const pg = data.pagination || {};
    const aMeta = pg.artists || { offset: 0, limit: 18, has_more: false };
    const gMeta = pg.groups || { offset: 0, limit: 18, has_more: false };
    gapPages.artists = aMeta;
    gapPages.groups = gMeta;

    renderUnwatchedList($('wb-gaps-artists'), data.unwatched_artists, aMeta.offset);
    renderFacetPager($('wb-gaps-foot-artists'), 'artists', aMeta, (data.unwatched_artists || []).length, 'wb-gap-page');
    renderUnwatchedList($('wb-gaps-groups'), data.unwatched_groups, gMeta.offset);
    renderFacetPager($('wb-gaps-foot-groups'), 'groups', gMeta, (data.unwatched_groups || []).length, 'wb-gap-page');
    renderAvoidCandidates($('wb-gaps-avoid-tags'), data.avoid_tags, 'tag');
    renderAvoidCandidates($('wb-gaps-avoid-uploaders'), data.avoid_uploaders, 'uploader');
  }

  // Omnibox autocomplete
  async function runOmniboxSuggest(query) {
    const menu = $('wb-suggest-menu');
    if (!query || query.trim().length < 1) {
      menu.classList.add('d-none');
      return;
    }
    try {
      const resp = await fetch(URLS.suggest + '?kind=all&limit=7&q=' + encodeURIComponent(query.trim()), {
        credentials: 'same-origin',
      });
      const data = await resp.json();
      let html = '';

      const addGroup = (title, rows, kind, labelFn, valFn, metaFn) => {
        if (!rows || !rows.length) return;
        html += '<div class="wb-suggest-group-lbl">' + title + '</div>';
        rows.forEach((r) => {
          const val = valFn(r);
          const meta = metaFn ? '<span class="small dm-dim ms-2">' + metaFn(r) + '</span>' : '';
          html +=
            '<div class="wb-suggest-row">' +
              '<div class="text-truncate">' + esc(labelFn(r)) + meta + '</div>' +
              '<div class="wb-act-group">' +
                '<button type="button" class="wb-act-btn wb-like" data-wb-omni-act="like" data-wb-kind="' + kind + '" data-wb-val="' + esc(val) + '" title="Like"><i class="fas fa-plus"></i></button>' +
                '<button type="button" class="wb-act-btn wb-avoid" data-wb-omni-act="avoid" data-wb-kind="' + kind + '" data-wb-val="' + esc(val) + '" title="Avoid"><i class="fas fa-minus"></i></button>' +
              '</div>' +
            '</div>';
        });
      };

      addGroup('Tags', data.tags, 'tag', (r) => r.tag, (r) => r.tag, (r) => fmtNum(r.count) + ' galleries' + (r.watched_count ? ' · watched' : ''));
      addGroup('Uploaders', data.uploaders, 'uploader', (r) => r.value, (r) => r.value, (r) => fmtNum(r.count) + ' galleries');
      addGroup('Providers', data.providers, 'provider', (r) => r.label + ' (' + r.value + ')', (r) => r.value);
      addGroup('Categories', data.categories, 'category', (r) => r.label, (r) => r.value);

      if (!html) {
        html = '<div class="p-2 small dm-dim">No existing matches — use "Like tag" or "Avoid tag" to add as a new tag.</div>';
      }
      menu.innerHTML = html;
      menu.classList.remove('d-none');
    } catch (e) {
      menu.classList.add('d-none');
    }
  }

  // Seed modal search
  async function runSeedSearch() {
    const kind = $('wb-seed-kind').value;
    const q = $('wb-seed-search').value.trim();
    const container = $('wb-seed-results');
    container.innerHTML = '<div class="p-3 small dm-muted">Searching...</div>';
    try {
      const resp = await fetch(URLS.suggest + '?kind=' + encodeURIComponent(kind) + '&limit=15&q=' + encodeURIComponent(q), {
        credentials: 'same-origin',
      });
      const data = await resp.json();
      const rows = data[kind] || [];
      if (!rows.length) {
        container.innerHTML = '<div class="p-3 small dm-dim">' + (q ? 'No matches found.' : 'Type a title, GID, or ID to search.') + '</div>';
        return;
      }
      const sourceType = kind === 'archives' ? 'archive' : (kind === 'galleries' ? 'gallery' : 'wanted');
      container.innerHTML = rows.map((r) => {
        const actions = sourceType === 'wanted'
          ? (
            (BOOT.can_change ? '<button type="button" class="btn btn-outline-info btn-sm py-0" data-wb-seed-type="wanted" data-wb-seed-id="' + r.id + '" data-wb-seed-mode="edit">Edit</button>' : '') +
            '<button type="button" class="btn btn-outline-light btn-sm py-0" data-wb-seed-type="wanted" data-wb-seed-id="' + r.id + '" data-wb-seed-mode="clone">Clone</button>'
          )
          : '<button type="button" class="btn btn-outline-info btn-sm py-0" data-wb-seed-type="' + sourceType + '" data-wb-seed-id="' + r.id + '" data-wb-seed-mode="clone">Use tastes</button>';
        return (
          '<div class="wb-seed-row">' +
            '<div class="text-truncate" title="' + esc(r.title) + '"><span class="badge bg-secondary me-1">#' + r.id + '</span>' + esc(r.title) + '</div>' +
            '<div class="d-flex gap-1 flex-shrink-0">' + actions + '</div>' +
          '</div>'
        );
      }).join('');
    } catch (err) {
      container.innerHTML = '<div class="p-3 small text-danger">Search failed: ' + esc(err) + '</div>';
    }
  }

  async function applySeed(sourceType, id, mode) {
    try {
      const resp = await fetch(
        URLS.seed + '?type=' + encodeURIComponent(sourceType) + '&id=' + encodeURIComponent(id) + '&mode=' + encodeURIComponent(mode || 'clone'),
        { credentials: 'same-origin' }
      );
      const data = await resp.json();
      if (!resp.ok || !data.valid) {
        showError(data.error || 'Could not load seed.');
        return;
      }
      mergeSeedIntoState(data.seed, data.source_label, data.extra_tags || []);
      const modalEl = $('wb-seed-modal');
      if (modalEl && window.bootstrap) {
        const inst = window.bootstrap.Modal.getInstance(modalEl);
        if (inst) inst.hide();
      }
    } catch (err) {
      showError('Failed to load seed: ' + String(err));
    }
  }

  function mergeSeedIntoState(seed, label, extraTags) {
    const keepScope = state.scope;
    const keepGroup = state.archive_group_id;
    state = Object.assign(defaultState(), seed || {});
    state.scope = keepScope;
    state.archive_group_id = keepGroup;
    state.title_locked = !!(seed && seed.title);
    state.seed_label = label || '';
    state.seed_extra_tags = extraTags || [];
    syncInputsFromState();
    scheduleExplore(true);
  }

  async function saveWanted(mode) {
    const btn = mode === 'update' ? $('wb-update-btn') : $('wb-create-btn');
    const resultBox = $('wb-result-box');
    if (btn) btn.disabled = true;
    resultBox.classList.add('d-none');

    const payload = buildPayload();
    payload.mode = mode;
    payload.skip_already_watched = $('wb-skip-watched') ? $('wb-skip-watched').checked : true;
    payload.run_local_match = $('wb-run-local-match') ? $('wb-run-local-match').checked : false;

    try {
      const resp = await fetch(URLS.create, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': getCookie('csrftoken'),
        },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok || !data.success) {
        resultBox.innerHTML = '<div class="alert alert-danger py-2 px-3 small mb-0"><i class="fas fa-exclamation-circle me-1"></i>' + esc(data.error || 'Failed to save.') + '</div>';
        resultBox.classList.remove('d-none');
        return;
      }

      const links = (data.created || []).map((item) =>
        '<li><a href="' + esc(item.url) + '" target="_blank" rel="noopener" class="fw-semibold">#' + item.id + ' ' + esc(item.title) + '</a> (' + esc(item.action) + ')</li>'
      ).join('');
      const skippedHtml = (data.skipped && data.skipped.length)
        ? '<div class="small mt-1 dm-muted">Skipped ' + data.skipped.length + ' already-watched rule(s): ' + esc(data.skipped.map((s) => s.primary_tag || s.title).join(', ')) + '</div>'
        : '';
      const matchHtml = data.queued_local_match
        ? '<div class="small mt-1 text-info"><i class="fas fa-tasks me-1"></i>Queued local rule match for ' + data.queued_local_match + ' rule(s).</div>'
        : '';

      resultBox.innerHTML =
        '<div class="alert alert-success py-2 px-3 small mb-0">' +
          '<div class="fw-semibold mb-1"><i class="fas fa-check-circle me-1"></i>Saved ' + (data.created || []).length + ' Wanted Gallery rule(s):</div>' +
          '<ul class="mb-0 ps-3">' + links + '</ul>' +
          skippedHtml + matchHtml +
        '</div>';
      resultBox.classList.remove('d-none');

      // Refresh overlap + watched badges + gaps cache
      gapsLoadedKey = null;
      scheduleExplore(true);
    } catch (err) {
      resultBox.innerHTML = '<div class="alert alert-danger py-2 px-3 small mb-0">Request failed: ' + esc(err) + '</div>';
      resultBox.classList.remove('d-none');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function addAvoidedUploadersToBanRules() {
    if (!state.unwanted_uploaders.length) return;
    const btn = $('wb-ban-uploaders-now-btn');
    if (btn) btn.disabled = true;
    try {
      const resp = await fetch(URLS.banUploader, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': getCookie('csrftoken'),
        },
        body: JSON.stringify({ uploaders: state.unwanted_uploaders }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.success) {
        showError(data.error || 'Could not add uploaders to Global Ban Filters.');
        return;
      }
      // Remove from per-rule unwanted_uploaders since they are now globally banned
      state.unwanted_uploaders = [];
      renderTasteBar();
      const resultBox = $('wb-result-box');
      resultBox.innerHTML = '<div class="alert alert-info py-2 px-3 small mb-0"><i class="fas fa-shield-alt me-1"></i>' + esc(data.message) + '</div>';
      resultBox.classList.remove('d-none');
      scheduleExplore(true);
    } catch (err) {
      showError('Request failed: ' + String(err));
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // Event delegation
  root.addEventListener('click', function (ev) {
    const toggleBtn = ev.target.closest('[data-wb-toggle]');
    if (toggleBtn) {
      toggleItem(toggleBtn.dataset.wbKind, toggleBtn.dataset.wbVal, toggleBtn.dataset.wbToggle);
      return;
    }

    const actBtn = ev.target.closest('[data-wb-act]');
    if (actBtn) {
      addItem(actBtn.dataset.wbKind, actBtn.dataset.wbVal, actBtn.dataset.wbAct);
      return;
    }

    const omniAct = ev.target.closest('[data-wb-omni-act]');
    if (omniAct) {
      addItem(omniAct.dataset.wbKind, omniAct.dataset.wbVal, omniAct.dataset.wbOmniAct);
      $('wb-omnibox').value = '';
      $('wb-suggest-menu').classList.add('d-none');
      return;
    }

    const remBtn = ev.target.closest('[data-wb-remove]');
    if (remBtn) {
      removeItem(remBtn.dataset.wbKind, remBtn.dataset.wbVal, remBtn.dataset.wbRemove);
      return;
    }

    const flipBtn = ev.target.closest('[data-wb-flip]');
    if (flipBtn) {
      flipItem(flipBtn.dataset.wbKind, flipBtn.dataset.wbVal, flipBtn.dataset.wbFlip);
      return;
    }

    const tabBtn = ev.target.closest('[data-wb-tab]');
    if (tabBtn) {
      activeTab = tabBtn.dataset.wbTab;
      document.querySelectorAll('[data-wb-tab]').forEach((b) => b.classList.toggle('active', b === tabBtn));
      $('wb-pane-facets').classList.toggle('d-none', activeTab !== 'facets');
      $('wb-pane-gaps').classList.toggle('d-none', activeTab !== 'gaps');
      $('wb-pane-samples').classList.toggle('d-none', activeTab !== 'samples');
      if (activeTab === 'gaps') loadGaps(false);
      return;
    }

    const scopeChip = ev.target.closest('.wb-scope-chip');
    if (scopeChip) {
      state.tag_scope_filter = scopeChip.dataset.scope || '';
      document.querySelectorAll('.wb-scope-chip').forEach((c) => c.classList.toggle('active', c === scopeChip));
      scheduleExplore(true);
      return;
    }

    const waitBtn = ev.target.closest('.wb-wait-btn');
    if (waitBtn) {
      state.wait_for_time = waitBtn.dataset.wait || '';
      $('wb-wait-time').value = state.wait_for_time;
      updateWaitPresetHighlight();
      scheduleExplore(true);
      return;
    }

    const gapAddBtn = ev.target.closest('[data-wb-gap-add]');
    if (gapAddBtn) {
      addItem('tag', gapAddBtn.dataset.wbGapAdd, 'like');
      if (gapAddBtn.dataset.wbGapLang) {
        addItem('tag', gapAddBtn.dataset.wbGapLang, 'like');
      }
      return;
    }

    const facetPageBtn = ev.target.closest('[data-wb-facet-page]');
    if (facetPageBtn) {
      loadFacetPage(facetPageBtn.dataset.wbFacetPage, parseInt(facetPageBtn.dataset.wbOffset || '0', 10) || 0);
      return;
    }

    const gapPageBtn = ev.target.closest('[data-wb-gap-page]');
    if (gapPageBtn) {
      const target = gapPageBtn.dataset.wbGapPage;
      const nextOff = parseInt(gapPageBtn.dataset.wbOffset || '0', 10) || 0;
      const overrides = {};
      if (target === 'artists') overrides.artists_offset = nextOff;
      if (target === 'groups') overrides.groups_offset = nextOff;
      loadGaps(false, overrides);
      const bodyEl = target === 'artists' ? $('wb-gaps-artists') : $('wb-gaps-groups');
      if (bodyEl) bodyEl.scrollTop = 0;
      return;
    }

    const loadWgBtn = ev.target.closest('[data-wb-load-wanted]');
    if (loadWgBtn) {
      applySeed('wanted', loadWgBtn.dataset.wbLoadWanted, loadWgBtn.dataset.wbLoadMode || 'edit');
      return;
    }

    const sugBtn = ev.target.closest('[data-wb-sug-idx]');
    if (sugBtn && lastExploreData && lastExploreData.suggestions) {
      const sug = lastExploreData.suggestions[Number(sugBtn.dataset.wbSugIdx)];
      if (!sug || !sug.action) return;
      const a = sug.action;
      if (a.type === 'set_strategy') {
        state.strategy = a.value;
      } else if (a.type === 'set_field') {
        state[a.field] = a.value;
      } else if (a.type === 'set_exclusive_scope') {
        state.wanted_tags_exclusive_scope = true;
        state.exclusive_scope_name = a.scope || '';
      } else if (a.type === 'set_pages') {
        state.wanted_page_count_lower = a.lower || 0;
        state.wanted_page_count_upper = a.upper || 0;
      }
      syncInputsFromState();
      scheduleExplore(true);
      return;
    }
  });

  // Modal clicks (lives outside #wb-root)
  document.addEventListener('click', function (ev) {
    const seedBtn = ev.target.closest('[data-wb-seed-type]');
    if (seedBtn) {
      applySeed(seedBtn.dataset.wbSeedType, seedBtn.dataset.wbSeedId, seedBtn.dataset.wbSeedMode);
      return;
    }
    if (!ev.target.closest('.wb-omnibox-wrap')) {
      $('wb-suggest-menu').classList.add('d-none');
    }
  });

  // Input bindings
  const omnibox = $('wb-omnibox');
  omnibox.addEventListener('input', function () {
    if (suggestTimer) clearTimeout(suggestTimer);
    suggestTimer = setTimeout(() => runOmniboxSuggest(omnibox.value), 160);
  });
  omnibox.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') {
      $('wb-suggest-menu').classList.add('d-none');
    } else if (ev.key === 'Enter' && omnibox.value.trim()) {
      ev.preventDefault();
      addItem('tag', omnibox.value.trim(), 'like');
      omnibox.value = '';
      $('wb-suggest-menu').classList.add('d-none');
    }
  });

  $('wb-quick-add-like').addEventListener('click', function () {
    if (!omnibox.value.trim()) return;
    addItem('tag', omnibox.value.trim(), 'like');
    omnibox.value = '';
    $('wb-suggest-menu').classList.add('d-none');
  });
  $('wb-quick-add-avoid').addEventListener('click', function () {
    if (!omnibox.value.trim()) return;
    addItem('tag', omnibox.value.trim(), 'avoid');
    omnibox.value = '';
    $('wb-suggest-menu').classList.add('d-none');
  });

  document.querySelectorAll('input[name="wb-scope"]').forEach((el) => {
    el.addEventListener('change', function () {
      state.scope = this.value;
      $('wb-archive-scope-controls').classList.toggle('d-none', state.scope !== 'archives');
      scheduleExplore(true);
    });
  });

  document.querySelectorAll('input[name="wb-sample-filter"]').forEach((el) => {
    el.addEventListener('change', function () {
      state.sample_filter = this.value;
      scheduleExplore(true);
    });
  });

  document.querySelectorAll('input[name="wb-strategy"]').forEach((el) => {
    el.addEventListener('change', function () {
      state.strategy = this.value;
      scheduleExplore(true);
    });
  });

  $('wb-archive-group-filter').addEventListener('change', function () {
    state.archive_group_id = this.value;
    gapsLoadedKey = null;
    scheduleExplore(true);
    if (activeTab === 'gaps') loadGaps(true);
  });
  $('wb-min-rating-filter').addEventListener('change', function () {
    state.archive_min_rating = this.value;
    gapsLoadedKey = null;
    scheduleExplore(true);
    if (activeTab === 'gaps') loadGaps(true);
  });
  $('wb-only-favorites').addEventListener('change', function () {
    state.only_favorites = this.checked;
    gapsLoadedKey = null;
    scheduleExplore(true);
    if (activeTab === 'gaps') loadGaps(true);
  });
  $('wb-facet-search').addEventListener('input', function () {
    state.facet_search = this.value.trim();
    scheduleExplore(false);
  });
  $('wb-hide-watched-artists').addEventListener('change', function () {
    state.hide_watched_artists = this.checked;
    loadFacetPage('artists', 0);
  });
  $('wb-hide-watched-groups').addEventListener('change', function () {
    state.hide_watched_groups = this.checked;
    loadFacetPage('groups', 0);
  });

  $('wb-title').addEventListener('input', function () {
    state.title = this.value;
    state.title_locked = this.value.trim().length > 0;
    scheduleExplore(false);
  });
  $('wb-auto-title-btn').addEventListener('click', function () {
    state.title = '';
    state.title_locked = false;
    $('wb-title').value = '';
    scheduleExplore(true);
  });

  const bindText = (id, key, triggerExplore) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', function () {
      state[key] = this.value;
      if (id === 'wb-wait-time') updateWaitPresetHighlight();
      if (triggerExplore) scheduleExplore(false);
    });
  };
  const bindCheck = (id, key, triggerExplore) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('change', function () {
      state[key] = this.checked;
      if (triggerExplore) scheduleExplore(true);
    });
  };
  const bindNum = (id, key) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', function () {
      state[key] = this.value ? Math.max(0, parseInt(this.value, 10) || 0) : 0;
      scheduleExplore(false);
    });
  };

  bindText('wb-search-title', 'search_title', true);
  bindCheck('wb-regexp-search', 'regexp_search_title', true);
  bindCheck('wb-regexp-search-icase', 'regexp_search_title_icase', true);
  bindText('wb-unwanted-title', 'unwanted_title', true);
  bindCheck('wb-regexp-unwanted', 'regexp_unwanted_title', true);
  bindCheck('wb-regexp-unwanted-icase', 'regexp_unwanted_title_icase', true);
  bindNum('wb-pages-lower', 'wanted_page_count_lower');
  bindNum('wb-pages-upper', 'wanted_page_count_upper');
  bindText('wb-wait-time', 'wait_for_time', true);
  bindCheck('wb-should-search', 'should_search', false);
  bindCheck('wb-keep-searching', 'keep_searching', false);
  bindCheck('wb-notify', 'notify_when_found', false);
  bindCheck('wb-public', 'public', false);
  bindCheck('wb-restricted-links', 'restricted_to_links', false);
  bindCheck('wb-exclusive-scope', 'wanted_tags_exclusive_scope', true);
  bindText('wb-exclusive-scope-name', 'exclusive_scope_name', true);
  bindText('wb-accept-none-scope', 'wanted_tags_accept_if_none_scope', true);
  bindText('wb-reason', 'reason', false);
  bindText('wb-book-type', 'book_type', false);
  bindText('wb-publisher', 'publisher', false);
  bindText('wb-release-date', 'release_date', false);
  bindText('wb-backlog-query', 'backlog_url_query', false);
  bindText('wb-custom-es', 'custom_match_expression', true);

  $('wb-add-group').addEventListener('change', function () {
    state.add_to_archive_group_id = this.value;
  });

  $('wb-reset-btn').addEventListener('click', function () {
    state = defaultState();
    $('wb-result-box').classList.add('d-none');
    syncInputsFromState();
    scheduleExplore(true);
  });

  $('wb-exit-edit-btn').addEventListener('click', function () {
    state.editing_wanted_id = null;
    state.seed_label = '';
    state.seed_extra_tags = [];
    renderContextBanner();
    scheduleExplore(true);
  });

  $('wb-refresh-gaps-btn').addEventListener('click', function () {
    loadGaps(true);
  });

  const createBtn = $('wb-create-btn');
  if (createBtn) createBtn.addEventListener('click', () => saveWanted('create'));
  const updateBtn = $('wb-update-btn');
  if (updateBtn) updateBtn.addEventListener('click', () => saveWanted('update'));
  const banUpBtn = $('wb-ban-uploaders-now-btn');
  if (banUpBtn) banUpBtn.addEventListener('click', addAvoidedUploadersToBanRules);

  // Seed modal wiring
  let seedTimer = null;
  const seedModal = $('wb-seed-modal');
  if (seedModal) {
    seedModal.addEventListener('shown.bs.modal', function () {
      $('wb-seed-search').focus();
      runSeedSearch();
    });
  }
  $('wb-seed-kind').addEventListener('change', runSeedSearch);
  $('wb-seed-search').addEventListener('input', function () {
    if (seedTimer) clearTimeout(seedTimer);
    seedTimer = setTimeout(runSeedSearch, 180);
  });

  // Initial boot
  if (BOOT.initial_seed) {
    mergeSeedIntoState(BOOT.initial_seed, BOOT.initial_seed_label, BOOT.initial_extra_tags || []);
  } else {
    syncInputsFromState();
    scheduleExplore(true);
  }
})();
