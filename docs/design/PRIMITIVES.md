# Shared UI Primitives Catalog & API Reference

All shared UI components reside in `frontend/src/components/ui/`. They are strictly token-driven, density-aware, and tested for accessibility and keyboard navigation.

---

## Catalog Overview

| Primitive | File | Key Role & Accessibility |
|---|---|---|
| `Button` | `Button.tsx` | Standard interactive button with primary, secondary, danger, and ghost variants. Native button semantics, focus rings. |
| `IconButton` | `Button.tsx` | Compact icon-only button. Requires explicit `aria-label` for screen reader accessibility. |
| `Chip` | `Chip.tsx` | Metadata label with optional click or removal behavior; not a link. |
| `StatusBadge` | `StatusBadge.tsx` | Server status text with an optional colored dot. |
| `LoaderBadge` | `LoaderBadge.tsx` | Software / engine pill (Paper, Purpur, Fabric, Forge, NeoForge, Spigot, Vanilla). |
| `PageHeader` | `PageHeader.tsx` | Consistent layout header with title, subtitle, breadcrumbs, and right-aligned actions. |
| `Pagination` | `Pagination.tsx` | Accessible page switcher with Prev/Next buttons, active page indicators, and ellipses. |
| `Banner` | `Banner.tsx` | Contextual notification bar with success, warning, danger, and info variants. |
| `Modal` | `Modal.tsx` | Accessible dialog with `role="dialog"`, `aria-modal="true"`, focus trap, and Escape key dismissal. |
| `ConfirmDialog` | `ConfirmDialog.tsx` | Specialized confirmation modal with danger/warning/info variants and default cancel focus. |
| `LoadingBar` | `LoadingBar.tsx` | Indeterminate or progress-driven top loading indicator during asynchronous operations. |
| `Toaster` | `Toaster.tsx` | Global toast notification container with auto-dismiss and stack management. |
| `EmptyState` | `States.tsx` | Empty container placeholder with voxel/domain icon, title, description, and action button. |
| `ErrorState` | `States.tsx` | Error container with retry button and error details. |
| `Skeleton` | `States.tsx` | Content placeholder skeleton with subtle pulse animation for loading states. |
| `ForbiddenState` | `States.tsx` | 403 Forbidden screen informing users of insufficient permissions. |
| `Icon` | `Icon.tsx` | Centralized SVG icon component with 40+ curated icons, including custom domain voxel icons. |
| `HashBadge` | `HashBadge.tsx` | Monospace short-hash badge with optional click-to-copy of the full value. |
| `RouteFallback` | `RouteFallback.tsx` | Lazy-route suspense fallback with a polite `role="status"` loading indicator. |
| `SearchInput` | `SearchInput.tsx` | Search field with loading state, clear button, and default/terminal variants. |
| `SidePanel` | `SidePanel.tsx` | Complementary right-hand panel with Escape dismissal, optional backdrop and desktop content shift; no focus trap or scroll lock. |
| `ViewModeToggle` | `ViewModeToggle.tsx` | Grid/list view switch with optional `localStorage` persistence. |
| `InlineConfirmButton` | `InlineConfirmButton.tsx` | Two-stage inline confirmation for scoped actions. |
| `FullAreaDropOverlay` | `FullAreaDropOverlay.tsx` | Host-area drop target and feedback for file uploads; not a modal. |

`Chip` accepts `label`, `icon`, `variant`, `size` (`xs`, `sm`, `md`), `onRemove`, `onClick`, `selected` and `className`.

---

## Detailed Primitives Reference

### 1. `Button` & `IconButton`
```tsx
import { Button, IconButton } from "@/components/ui/Button";

// Primary action
<Button variant="primary" size="md" onClick={handleSave}>Save Changes</Button>

// Destructive action
<Button variant="danger" size="sm" onClick={handleDelete}>Delete Server</Button>

// Accessible icon-only button
<IconButton icon="settings" aria-label="Open server settings" onClick={openSettings} />
```
- **Variants**: `primary`, `secondary`, `outline`, `danger`, `ghost`.
- **Sizes**: `xs`, `sm`, `md`, `lg`.
- **Accessibility**: Includes `:focus-visible` ring with `var(--border-focus)`. `IconButton` mandates `aria-label`.

---

### 2. `Modal` & `ConfirmDialog`
```tsx
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";

// Standard dialog
<Modal open={isOpen} onClose={() => setIsOpen(false)} title="Edit Configuration" size="lg">
  <p>Modal body content</p>
</Modal>

// Destructive confirmation
<ConfirmDialog
  open={isConfirmOpen}
  title="Delete Server"
  description="This will permanently delete 'Survival SMP' and its world files. This action cannot be undone."
  variant="danger"
  confirmLabel="Delete Permanently"
  onConfirm={handleConfirmedDelete}
  onCancel={() => setIsConfirmOpen(false)}
/>
```
- **Modal Props**:
  | Prop | Type | Default | Description |
  |---|---|---|---|
  | `open` | `boolean` | **Required** | Controls dialog visibility and mounts/unmounts the modal container. |
  | `onClose` | `() => void` | **Required** | Callback triggered on Escape, close button click, or backdrop click. |
  | `title` | `ReactNode` | `undefined` | Heading text or element. A string also provides the dialog's accessible name; for non-string titles, supply `ariaLabel` to avoid the fallback name `"Dialog"`. |
  | `description` | `ReactNode` | `undefined` | Optional subtitle shown below the heading. |
  | `children` | `ReactNode` | **Required** | Dialog content and body controls. |
  | `footer` | `ReactNode` | `undefined` | Dialog footer containing primary/secondary actions. |
  | `size` | `"sm" \| "md" \| "lg" \| "xl" \| "2xl" \| "full"` | `"md"` | Max width constraint from `max-w-sm` through `max-w-4xl`. |
  | `closeOnBackdrop` | `boolean` | `true` | When `true`, clicking the backdrop invokes `onClose`. Set to `false` for multi-field forms or destructive flows where an accidental backdrop click would discard uncommitted user inputs. |
  | `closeOnEscape` | `boolean` | `true` | When `true`, pressing Escape key triggers `onClose`. Set to `false` (e.g. `closeOnEscape={!isPending}`) during active async mutations to guard against dismissal while an operation is in flight. |
  | `closeButtonAriaLabel`| `string` | `"Close dialog"` | Accessible name for the header close icon button (`aria-label`). |
- **Accessibility**: Rendered with `role="dialog"`, `aria-modal="true"`. Traps keyboard focus inside the dialog while open. Closes automatically on `Escape`. Restores focus to the triggering element upon close.
  - **Shared Body Scroll Lock (`useBodyScrollLock`)**: `Modal` and the mobile sidebar use a ref-counted body scroll lock; `ConfirmDialog` does not acquire it independently.
  - **ConfirmDialog Focus Safety**: For `variant="danger"`, initial focus is placed on the Cancel button to protect against accidental confirmation via Enter/Space. Non-danger variants (`warning`, `info`) keep initial focus on the Confirm button.

**D09 target, not shipped:** coordinate overlays so only the topmost blocking layer handles Escape and Tab/Shift+Tab, and restore focus to the correct trigger or a safe fallback. The dialogs currently attach independent window listeners. Preserve dirty drafts and bind confirmations to the original scope before polishing overlays; ensure the editor's Tab behavior also provides a keyboard exit.

#### Pending-Guard Protocol
When a mutation or asynchronous action is in-flight within a modal:
1. **Escape Guard**: Set `closeOnEscape={!isPending}` (or `!isSubmitting`). Pressing Escape while a mutation is running must be ignored.
2. **Backdrop Guard**: Set `closeOnBackdrop={!isPending}`. Clicking the backdrop while a mutation is running must not dismiss the modal.
3. **Action Button Guard**: Disable cancel, close, and submit buttons (`disabled={isPending}`).
4. **Header Close Button**: Set `showCloseButton={!isPending}`. Escape and backdrop guards do not disable the header button.

#### Overlay Migration Protocol
To migrate an ad-hoc overlay onto the `Modal` primitive:
1. Replace manual `fixed inset-0` backdrop markup with `<Modal open={isOpen} onClose={handleClose} ...>`.
2. Remove manual `document.addEventListener("keydown")` Escape listeners and manual focus-trap loops (handled natively by `Modal`).
3. Wire pending guards to async mutation state.
4. Unit tests MUST verify:
   - Dismissal via backdrop and Escape while idle.
   - Rejection of backdrop and Escape while pending mutation is active.
   - Keyboard Tab and Shift+Tab cycling within dialog boundaries.
   - Focus restoration to triggering opener element on close.

#### Overlay Ratchet Enforcement
`frontend/src/tokens/overlayRatchet.test.ts` checks literal full-viewport fixed class combinations in non-test TSX. It permits exactly four matching files:
  1. `components/ui/Modal.tsx` (primitive)
  2. `components/ui/ConfirmDialog.tsx` (primitive)
  3. `components/layout/Sidebar.tsx` (mobile sidebar drawer backdrop)
  4. `components/brand/SplashScreen.tsx` (full-page boot splash)
- This is a file-level text check, not an inventory of partial backdrops or proof of keyboard-safe stacking.

---

### 3. `StatusBadge`
```tsx
import { StatusBadge } from "@/components/ui/StatusBadge";

<StatusBadge status="running" />
<StatusBadge status="crashed" dot={false} />
```
`StatusBadge` accepts `status`, `dot` (defaults to `true`) and `className`. Known statuses use `STATUS_MAP`; unrecognized status strings are shown as text, with `Unknown` for an empty string.

---

### 4. `Pagination`
```tsx
import { Pagination } from "@/components/ui/Pagination";

<Pagination
  currentPage={currentPage}
  totalPages={totalPages}
  onPageChange={(page) => setCurrentPage(page)}
  pageSize={20}
  totalItems={totalCount}
/>
```
- **Accessibility**: Wraps in `<nav aria-label="Pagination">`. Uses `aria-current="page"` on the active page button. Disables Prev/Next buttons on boundary pages.

---

### 5. `States` (`EmptyState`, `ErrorState`, `Skeleton`, `ForbiddenState`)
```tsx
import { EmptyState, ErrorState, Skeleton, ForbiddenState } from "@/components/ui/States";

// Empty listing
<EmptyState
  icon="server"
  title="No servers found"
  description="You haven't created any Minecraft servers yet. Get started in minutes."
  action={<Button variant="primary" onClick={handleCreate}>Create Server</Button>}
/>

// Fetch error
<ErrorState
  message="Failed to load server files from disk."
  onRetry={fetchFiles}
/>

// Loading skeleton
<Skeleton className="h-10 w-full" count={5} />

// Permission error
<ForbiddenState description="You do not have administrative privileges to manage API keys." />
```

---

### 6. `Icon` & Domain Icons
```tsx
import { Icon } from "@/components/ui/Icon";

<Icon name="server" size={20} />
<Icon name="console" size={18} className="text-accent-primary" />
```
- Custom domain icons:
  - `server`: Voxel server rack node.
  - `world`: Isometric wireframe globe grid.
  - `plugin`: Interlocking modular puzzle unit.
  - `mod`: Hexagonal expansion module.
  - `backup`: Hardened archive shield.
  - `console`: Terminal shell prompt (`>_`).
  - `files`: Tabbed directory folder.
  - `network`: Multi-node port topology.
  - `version-branch`: Dual-node Git branch fork.
