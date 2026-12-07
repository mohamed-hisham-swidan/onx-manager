# Skin Architecture & Custom Skin Contract

ONX Manager features an extensible, multi-skin theme engine powered entirely by CSS custom properties and HTML data attributes.

---

## 1. How Skins Work

Theme state is tracked in `frontend/src/stores/uiStore.ts` and synchronized to the root `<html>` element as DOM attributes:
- `data-skin="graphite | azure | emerald | amethyst | amber | crimson"`
- `data-mode="dark | light"`
- `data-corners="rounded | sharp"`
- `data-accent="theme | blue | emerald | violet | amber | rose | cyan"`

CSS selectors in `src/index.css` target these attributes to redefine semantic tokens:
```css
/* Graphite Skin (Default) — unattributed :root is a separate light fallback */
[data-skin="graphite"] {
  /* Graphite dark tokens */
}
[data-skin="graphite"][data-mode="light"] {
  /* Graphite light tokens */
}

/* Azure Skin */
[data-skin="azure"] {
  /* Azure dark tokens */
}
[data-skin="azure"][data-mode="light"] {
  /* Azure light tokens */
}
```

### Pre-Paint Initialization (Flicker Prevention)
The inline script in `frontend/index.html` runs first: it applies mode, skin and corners, adds `.dark` for dark mode, and writes `onx_theme=dark` if the stored mode is absent or invalid. `frontend/src/main.tsx` then calls `initPrePaintAttributes()` before mounting React; that helper validates all four preferences, including accent, and synchronizes `.dark`. Although the helper has an OS-preference fallback, the ordinary first visit uses the dark preference written by the inline script. Include the initializer in any panel CSP design.

---

## 2. Shipped Skins

All six skins ship in dark and light (12 base palettes) with `--bg-canvas` and `--bg-surface` aliases. `contrast.test.ts` checks specific base text, border and primary-action pairs, not end-to-end contrast.

**D09 target, not shipped:** test elevation, selection, focus, disabled and pending states, action hover/press, and overlay scrims in both modes of every skin and with accent overrides. Light cards and elevated surfaces currently share white; several overlays use literal black scrims. Establish the semantic hierarchy and test effective component contrast and reflow at 320 CSS px and browser zoom before decorative tuning.

1. **`Obsidian Graphite` (`graphite`, Default)**:
   - Deep carbon canvas, navy-carbon surfaces, and cobalt accents.
2. **`Midnight Nord` (`azure`)**:
   - Deep arctic slate surfaces with ice cyan accents.
3. **`Tokyo Night` (`amethyst`)**:
   - Deep atmospheric indigo with soft periwinkle accents.
4. **`Cyber Matrix` (`emerald`)**:
   - Muted pine surfaces with mint teal accents.
5. **`Titanium Monolith` (`amber`)**:
   - Warm gunmetal surfaces with platinum-silver accents.
6. **`Deep Rosé / Wine` (`crimson`)**:
   - Muted dark plum surfaces with soft coral-rosé accents.

### Border Contrast Policy
All structural borders (`--border-default`, `--border-strong`, `--border-focus`) must maintain a minimum contrast ratio of **3.0:1** (WCAG AA non-text contrast) against all standard structural surfaces across both dark and light modes for all shipped skins:
- `--surface-page`
- `--surface-card`
- `--surface-elevated`
- `--surface-muted`

See `frontend/src/index.css` for the current token values and `contrast.test.ts` for the enforced contrast pairs.

**Explicit Exclusions:**
- `--border-subtle`: Decorative low-contrast divider (table rows, card headers) where 3.0:1 contrast would create excessive visual noise.
- `--surface-hover` and `--surface-active`: Transient interactive states where hover brightness shift or active depress styling provides feedback rather than boundary contrast.

---

## 3. How to Add a Built-In Skin

### Step 1: Define CSS Token Values in `src/index.css`

Define dark and light selectors for a new skin ID in `frontend/src/index.css`. Follow the patterns used by the existing skins:

```css
[data-skin="new-skin"] {
  /* Dark semantic tokens */
}

[data-skin="new-skin"][data-mode="light"] {
  /* Light semantic tokens */
}
```

### Step 2: Register the Skin Identifier

Add the ID to the `Skin` union and the `THEME_SKINS` metadata in
`frontend/src/tokens/storageKeys.ts`. The Appearance settings use `THEME_SKINS`
to render the skin picker. Update stored preference validation in `initPrePaintAttributes()` and `uiStore.ts`, and add the new selectors to contrast coverage in `contrast.test.ts`.

### Step 3: Run the Contrast Verifier
From the repository root, run the frontend contrast suite:
```bash
npm --prefix frontend test -- contrast.test.ts
```

---

## 4. Custom Skin JSON Contract & Validator

The frontend provides a standalone JSON validator (`src/tokens/skinValidator.ts`) for custom skin data. Validation does not install skins or add them to the Appearance picker.

### 4.1 Schema Definition
A custom skin JSON payload must conform to the following schema:
```json
{
  "id": "obsidian",
  "name": "Obsidian Dark",
  "description": "Deep obsidian theme for night administration",
  "tokens": {
    "surface-page": "#0d0d0d",
    "surface-card": "#141414",
    "surface-elevated": "#222222",
    "surface-muted": "#181818",
    "surface-hover": "#1a1a1a",
    "surface-active": "#2b2b2b",
    "text-primary": "#f5f5f5",
    "text-secondary": "#cccccc",
    "text-muted": "#888888",
    "text-inverse": "#000000",
    "border-subtle": "#222222",
    "border-default": "#444444",
    "border-strong": "#666666",
    "border-focus": "#7c3aed",
    "accent-primary": "#7c3aed",
    "accent-hover": "#6d28d9",
    "accent-active": "#5b21b6",
    "accent-contrast-text": "#ffffff"
  }
}
```

### 4.2 Security & Grammar Rules
The validator (`validateSkinJson`) strictly rejects:
1. **Size Limit**: Payloads exceeding 32 KB (enforced for both string and object input via serialization) are rejected.
2. **Prototype Pollution Protection**: Rejects `__proto__`, `constructor`, and `prototype` keys at root and token levels via strict own-property checks.
3. **Root Key Allowlist**: Rejects unknown root keys; allows only `id`, `name`, `description`, and `tokens`.
4. **Forbidden Syntax**: Token values containing syntax such as `url(`, `;`, `{`, `}`, `<`, `>`, `javascript:`, or `expression(` are rejected.
5. **Token Allowlist**: Only explicitly approved, unprefixed semantic names (`surface-page`, `text-primary`, etc.) are allowed.
6. **Color Value Grammar**: Values must match `#RGB`, `#RGBA`, `#RRGGBB`, `#RRGGBBAA`, or the validator's comma-separated `rgb()`, `rgba()`, `hsl()`, or `hsla()` grammar.
7. **Duplicate Keys**: Per ECMAScript specification for `JSON.parse()`, duplicate property keys within a JSON payload resolve with last-wins semantics. The validator operates on the resulting parsed JavaScript object.

### 4.3 Validation API
```typescript
import { validateSkinJson } from "@/tokens/skinValidator";

const result = validateSkinJson(rawJsonString);
if (result.valid) {
  console.log("Skin is safe:", result.skin);
} else {
  console.error("Invalid skin:", result.errors);
}
```
All validation rules are tested in `src/tokens/skinValidator.test.ts`.
