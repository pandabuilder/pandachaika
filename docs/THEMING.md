# Custom Themes & Visual Styling

All Django-rendered pages in PandaGallery / Chaika read their colors, fonts, borders, shadows, and radii from a single CSS custom property layer in [`viewer/static/css/theme-tokens.css`](../viewer/static/css/theme-tokens.css).

Because `theme-tokens.css` is loaded globally by `templates/viewer/base.html` (bundled inside its `{% compress css %}` block) and also bridges Bootstrap 5's `--bs-*` variables (`--bs-body-bg`, `--bs-body-color`, `--bs-body-font-family`, `--bs-card-*`, `--bs-dropdown-*`, `--bs-modal-*`, etc.), you can switch or create themes without touching any templates.

---

## 1. Built-in Themes & Navbar Switcher

Every visitor (anonymous or authenticated) can switch themes from the palette icon next to the search bar in the top navbar.

The selection is stored purely in the browser via `localStorage['pg-theme']` (no server-side session or per-visitor database state) and applied by a small synchronous inline `<script>` in `<head>` of `base.html` before CSS paints — giving **zero flash of default colors** and **zero extra HTTP requests**.

| Theme | `<html data-theme="...">` | Description |
| :--- | :--- | :--- |
| **Deep Navy** *(default)* | *(omitted)* | Classic Chaika Deep Navy dark theme (`:root`). |
| **Charcoal** | `data-theme="charcoal"` | Neutral charcoal dark theme with violet accents (`:root[data-theme='charcoal']`). |
| **Light** | `data-theme="light"` | High-contrast light theme (`:root[data-theme='light']`). |
| **Auto (System)** | `data-theme="auto"` | Follows the browser/OS `@media (prefers-color-scheme: light)` setting (Deep Navy in dark mode, Light in light mode). |

---

## 2. Prototyping Custom Themes Client-Side

Before adding a theme permanently to `theme-tokens.css`, you can prototype custom palettes locally by overriding `--pg-*` custom properties. Always use **`:root:root`** (specificity `0,2,0`) so your overrides beat `:root` (`0,1,0`) in `theme-tokens.css` regardless of stylesheet order.

### Option A: Firefox `userContent.css` (zero flash on fast local/LAN servers)

On fast localhost/LAN instances, browser extensions (both Stylus and Violentmonkey/Tampermonkey) can lose the race against Firefox's cached `<link rel="stylesheet">` over extension IPC and briefly flash the default colors for a fraction of a second.

To avoid any flash when testing client-side in Firefox:
1. Open `about:config` and set `toolkit.legacyUserProfileCustomizations.stylesheets = true`.
2. Add your overrides to `<firefox-profile>/chrome/userContent.css` wrapped in `@-moz-document` and restart Firefox:

```css
@-moz-document domain("your-instance.example") {
  :root:root {
    color-scheme: dark;
    --pg-font-sans: 'Inter', system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif;
    --pg-font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace;

    --pg-bg-darkest: #111318;
    --pg-bg-card: #1a1d24;
    --pg-bg-card-header: #222630;
    --pg-bg-inset: #1f232c;
    --pg-bg-inset-hover: #272c38;
    --pg-bg-input-focus: #161920;
    --pg-bg-hover: #2a303d;
    --pg-bg-row-hover: #20242e;
    --pg-bg-item-hover: #232834;
    --pg-bg-btn-hover: #2f3645;
    --pg-bg-selected: #2d2647;
    --pg-bg-active: #6d4aff;
    --pg-bg-actionbar: rgba(26, 29, 36, 0.96);

    --pg-border: #343b4a;
    --pg-border-subtle: #262b36;

    --pg-text-primary: #e8eaef;
    --pg-text-secondary: #9aa3b2;
    --pg-text-dim: #667085;

    --pg-accent-blue: #a78bfa;
    --pg-accent-blue-hover: #c4b5fd;
    --pg-accent-subtitle: #c4b5fd;
    --pg-accent-code: #d8b4fe;
    --pg-focus-ring: rgba(167, 139, 250, 0.25);
    --pg-focus-ring-strong: rgba(167, 139, 250, 0.35);
  }
}
```

### Option B: Stylus or Userscript (quick live editing)

- **Stylus:** Create a style targeting **"URLs on the domain"** (avoid regex rules, which prevent Firefox's faster `contentScripts.register` path) and paste the `:root:root { ... }` block above.
- **Userscript (Tampermonkey / Violentmonkey):** Use `@run-at document-start` with `GM_addStyle` (in Tampermonkey, enabling **Settings → Experimental → Inject Mode → Instant** helps reduce flash):

```javascript
// ==UserScript==
// @name         PandaGallery Custom Theme
// @match        https://your-instance.example/*
// @run-at       document-start
// @grant        GM_addStyle
// ==/UserScript==

GM_addStyle(`
  :root:root {
    --pg-bg-darkest: #111318;
    --pg-bg-card: #1a1d24;
    --pg-bg-card-header: #222630;
    --pg-bg-inset: #1f232c;
    --pg-border: #343b4a;
    --pg-border-subtle: #262b36;
    --pg-text-primary: #e8eaef;
    --pg-text-secondary: #9aa3b2;
    --pg-accent-blue: #a78bfa;
  }
`);
```

> **Note:** Once you're happy with a palette, adding it to `theme-tokens.css` as a built-in theme (Section 4) is the cleanest zero-flash solution for all browsers and devices.

---

## 3. Token Reference (`viewer/static/css/theme-tokens.css`)

You only need to override the tokens you want to change; everything else falls back to the default `:root` values.

### Typography
- `--pg-font-sans` — primary UI font stack (also wired to `--bs-body-font-family` and `--bs-font-sans-serif`).
- `--pg-font-mono` — monospace font stack for paths, hashes, YAML keys, and tabular metrics (wired to `--bs-font-monospace`).

### Surfaces
- `--pg-bg-darkest` — page canvas, form inputs, `<code>`, progress tracks, cover backdrops.
- `--pg-bg-card` — primary cards, tables, dropdowns, modals.
- `--pg-bg-card-header` — card/modal/table headers and the global top navbar (`.pg-navbar`).
- `--pg-bg-inset` — recessed panels, KPI stat tiles, chips, extended metadata blocks, tool buttons.
- `--pg-bg-inset-hover`, `--pg-bg-input-focus`, `--pg-bg-hover`, `--pg-bg-row-hover`, `--pg-bg-item-hover`, `--pg-bg-btn-hover` — interactive hover/focus surface states.
- `--pg-bg-selected` — selected table rows / active current item.
- `--pg-bg-active` — checked toggle pills, active pagination button, primary checked checkboxes.
- `--pg-bg-actionbar`, `--pg-bg-overlay`, `--pg-bg-drop-overlay`, `--pg-bg-backdrop`, `--pg-bg-code-dark` — translucent overlays and dark code blocks.

### Borders & Text
- `--pg-border` — primary structural border (cards, inputs, page header rules, modals, navbar).
- `--pg-border-subtle` — hairline inner dividers (table cells, `.dm-kv` rows, inset panels).
- `--pg-border-custom-tag`, `--pg-border-danger` — accent borders for custom tags and destructive actions.
- `--pg-text-primary`, `--pg-text-secondary`, `--pg-text-dim` — text hierarchy.
- `--pg-text-on-active`, `--pg-text-on-accent` — foreground text on solid active/accent buttons.

### Accents, Semantics & Translucent Badges
- `--pg-accent-blue`, `--pg-accent-blue-hover`, `--pg-accent-subtitle`, `--pg-accent-code`, `--pg-accent-green`
- `--pg-semantic-success`, `--pg-semantic-warning`, `--pg-semantic-danger`, `--pg-semantic-danger-strong`, `--pg-semantic-danger-bg`, `--pg-semantic-danger-checked`, `--pg-semantic-warning-checked`
- `--pg-focus-ring`, `--pg-focus-ring-strong`, `--pg-flash-bg`
- `--pg-badge-{info,purple,teal,success,warning,danger,muted}-{bg,color,border}` — translucent semantic badges across archive groups, crawler queues, and delete dialogs.

### Elevation & Geometry
- `--pg-shadow-card`, `--pg-shadow-card-hover`, `--pg-shadow-bar`, `--pg-shadow-fab`
- `--pg-radius-card`, `--pg-radius-panel`, `--pg-radius-sm`

### Customizing Light Themes & Bootstrap Utilities
- For a custom **light** theme, set `color-scheme: light;` inside `:root:root` and reset inverted modal close buttons with `.dm-modal .btn-close-white { filter: none; }`.
- Bootstrap utility classes like `text-info`, `btn-info`, and `btn-primary` read Bootstrap's `--bs-info` / `--bs-info-rgb` / `--bs-primary` variables; override those in the same `:root:root` block if you also want Bootstrap accent utilities to follow a non-blue hue.

---

## 4. Adding a Built-in Theme

To add a permanent named theme to the navbar switcher:

1. Append a `:root[data-theme='<name>'] { ... }` block to [`viewer/static/css/theme-tokens.css`](../viewer/static/css/theme-tokens.css).
2. Add a `<button data-pg-theme="<name>">` entry to `#pg-theme-menu` in [`templates/viewer/base.html`](../templates/viewer/base.html).
3. Run `uv run python manage.py collectstatic --noinput` and `uv run python manage.py compress` when deploying with `DEBUG=False`.

---

## 5. Known Exceptions

- **YAML Editor (`/settings/`):** Ace Editor uses its own JS syntax theme independently of `--pg-*` variables.
- **Embedded React/Vite apps (`viewer/assets/`):** `archive-groups` and `explorer` read a subset of `--pg-*` tokens, and `image-viewer` and `compare-archives(-lite)` read all of their colors from them (so they follow the navbar theme switcher), while `archive-manager`, `admin-widgets`, and `dal_alight` currently bundle hardcoded colors from `chaika-apps` and will only follow theme tokens once updated upstream.
- **Constellation (`viewer/assets/constellation/`):** reads its surfaces, text and borders from `--pg-*` tokens, but the colors of its star kinds (artist, circle, parody) are its own, with a value per light and dark theme: the `--pg-badge-*-color` pastels can't tell categories apart for color-blind readers (info and purple look the same with deuteranopia). Each kind also has its own shape, so color is never the only cue.
