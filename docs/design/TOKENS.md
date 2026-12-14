# Design Tokens Architecture & Taxonomy

This document describes the design token architecture implemented in `frontend/src/index.css` and exposed via Tailwind CSS v4 `@theme`.

The `@theme inline` color map in [index.css](../../frontend/src/index.css) defines **63** distinct `--color-*` names. The base palette supplies **61/61** names outside the solid danger pair, plus `--status-danger-solid` and `--status-danger-solid-hover`. The solid danger utility mixes those two colors. This counts utility color names, not motion variables or per-skin overrides. The [token class check](../../frontend/src/tokens/tokenClassExistence.test.ts) checks usage against CSS definitions, not a fixed release count.

---

## 1. Token Taxonomy

Tokens are organized into functional tiers:
1. **Surfaces**: Page base, cards, elevated modals/flyouts, muted wells, overlays, and hover/active states.
2. **Text**: Primary, secondary, muted, inverse, and accent links.
3. **Borders**: Subtle dividers, default component borders, strong boundaries, and active focus rings.
4. **Accents**: Brand primary, hover, active, contrast text, and subtle tinted backgrounds.
5. **Status**: Triplets (text, background, border) for Success, Warning, Danger, and Info states.
6. **Density**: Compact and comfortable are composition guidelines, not runtime density tokens.
7. **Motion**: Durations, standard easing cubic-bezier curves, and reduced-motion zeroing.

---

## 2. Surface Hierarchy (The Elevation Ladder)

Surfaces describe roles, not a guaranteed luminance step: the shipped light palettes use the same white for cards and elevated surfaces. Establish hierarchy with composition and controlled boundaries as well as color.

| Surface Token | Purpose |
|---|---|
| `--surface-page` | Main viewport background / base backdrop |
| `--surface-card` | Content cards, table bodies, navigation shells |
| `--surface-muted` | Muted containers, code blocks, secondary wells |
| `--surface-hover` | Interactive row or button hover overlay |
| `--surface-elevated` | Modals, dropdown popovers, slide-overs |
| `--surface-active` | Selected list items or pressed state |
| `--surface-overlay` | Modal backdrop scrim |

---

## 3. Typography & Text Hierarchy

Normal text targets 4.5:1 against its intended surface. Base palette checks cover selected pairs, not all component states or accent overrides:

| Text Token | Purpose |
|---|---|
| `--text-primary` | Main titles, table headers, high-emphasis content |
| `--text-secondary` | Body text, descriptions, regular navigation items |
| `--text-muted` | Metadata, timestamps, helper hints, placeholders |
| `--text-inverse` | Text for high-contrast surfaces |
| `--text-accent` | Inline text links, highlighted terms |

---

## 4. Border & Focus System

Structural boundaries target 3:1 non-text contrast. The base palette test compares default, strong and focus borders against page, card, elevated and muted surfaces; it does not prove the effective contrast of all controls and states:

| Border Token | Purpose | Token Value / Visual Role |
|---|---|---|
| `--border-subtle` | Fine divider lines between table rows or card headers | 1px low-contrast separator |
| `--border-default` | Input fields, standard card outlines, buttons | 1px balanced component border (>= 3.0:1 against structural surfaces) |
| `--border-strong` | Active state outlines, modal boundaries | 1px high-visibility boundary (>= 3.0:1 against structural surfaces) |
| `--border-focus` | Keyboard `:focus-visible` ring | 2px solid primary accent with outline offset (>= 3.0:1 against structural surfaces) |

### Contrast Test Coverage
- `--border-subtle` is decorative and excluded from structural-border contrast checks. Do not use it as the only boundary needed to identify a control or state.
- The base test excludes `--surface-hover` and `--surface-active` from structural-border comparisons. This is a test limitation, not an exception for interactive states. Across [shipped skins](SKINS.md#2-shipped-skins), verify effective component contrast across skins, modes and supported accent overrides, including hover, press, selection and focus.

---

## 5. Status Triplets

Each status severity (Success, Warning, Danger, Info) consists of a semantic triplet:
- `text`: Foreground label or icon color (minimum 4.5:1 contrast against surface).
- `bg`: Low-opacity or tinted container background.
- `border`: High-visibility border defining the pill, badge, or banner container (minimum 3:1 contrast).

```css
/* Success (Online, Passed, Healthy) */
--status-success: #22c55e;
--status-success-bg: rgba(34, 197, 94, 0.12);
--status-success-border: rgba(34, 197, 94, 0.35);

/* Warning (Starting, Stopping, Updating, Degraded) */
--status-warning: #f59e0b;
--status-warning-bg: rgba(245, 158, 11, 0.12);
--status-warning-border: rgba(245, 158, 11, 0.35);

/* Danger (Crashed, Failed, Error, Offline) */
--status-danger: #ef4444;
--status-danger-bg: rgba(239, 68, 68, 0.12);
--status-danger-border: rgba(239, 68, 68, 0.35);

/* Info (Idle, Creating, Notice) */
--status-info: #38bdf8;
--status-info-bg: rgba(56, 189, 248, 0.12);
--status-info-border: rgba(56, 189, 248, 0.35);
```

---

## 6. Layout Density

Compact and comfortable are layout guidelines, not global skin settings. Choose spacing, text sizes, and control sizes appropriate to the view; see [page templates](TEMPLATES.md).

---

## 7. Motion & Animation Tokens

Animations are kept restrained and respectful of system accessibility preferences:
- `--motion-duration-fast`: `150ms`
- `--motion-duration-normal`: `250ms`
- `--motion-duration-slow`: `350ms`
- `--motion-ease-default`: `cubic-bezier(0.16, 1, 0.3, 1)`

### Reduced Motion Override
When `prefers-reduced-motion: reduce` is active, the duration tokens become `0ms`. The global override also limits animations and transitions to `0.01ms` and disables smooth scrolling.

---

## 8. Tailwind CSS v4 `@theme inline` Integration

All 63 semantic color aliases are registered in `@theme inline` at the top of `src/index.css` (and 8 radius variables in `@theme`):
```css
@theme inline {
  /* Surfaces (7) */
  --color-surface-page: var(--surface-page);
  --color-surface-card: var(--surface-card);
  --color-surface-hover: var(--surface-hover);
  --color-surface-active: var(--surface-active);
  --color-surface-elevated: var(--surface-elevated);
  --color-surface-overlay: var(--surface-overlay);
  --color-surface-muted: var(--surface-muted);

  /* Text (5), Borders (5), Accents (4), Brand (3) */
  --color-text-primary: var(--text-primary);
  --color-border-hover: var(--border-hover);
  --color-border-default: var(--border-default);
  --color-accent-primary: var(--accent-primary);
  --color-brand-mark-1: var(--brand-mark-1);

  /* Status (15, including --color-status-danger-solid & hover) */
  --color-status-success: var(--status-success);
  --color-status-danger-solid: color-mix(in srgb, var(--status-danger-solid) 70%, var(--status-danger-solid-hover));

  /* Terminal (14) & Code Editor (10) — see frontend/src/index.css for the full 63-alias list */
  --color-terminal-bg: var(--terminal-bg);
  --color-editor-bg: var(--editor-bg);
}
```
This enables full Tailwind utility classes throughout the app: `bg-surface-card`, `bg-surface-page`, `text-text-primary`, `border-border-default`, `ring-border-focus`.
