# ONX Manager Frontend Design System

Welcome to the living design system reference for the **ONX Manager** frontend. It documents the token-driven, multi-skin design system that underpins the ONX Minecraft Server Manager web application: reusable primitives, semantic tokens, accessibility rules, and page templates.

---

## 1. Executive Summary & Goals

The design system addresses these interface and maintainability goals:
1. **Unification & Consistency**: Shared, accessible UI primitives and standardized page templates.
2. **Design Tokens & Skin Architecture**: Semantic CSS variables with dark and light modes for all six built-in skins.
3. **Component Composition**: Focused, single-responsibility components for workflows such as server versioning and creation.
4. **Information Architecture**: A density-aware Fleet Status Bar and a File Browser with search and directory pagination.
5. **Brand & Visual Identity**: Established an original brand identity featuring a geometric vortex logo, abstract isometric voxel banners, and custom domain icons—strictly adhering to non-Mojang IP guardrails.
6. **Accessibility & Contrast**: Automated checks for WCAG AA text and UI boundary contrast, reduced motion, and accessible dialog semantics.
7. **Production Performance**: Route-level code-splitting with React `lazy` and `Suspense`.

---

## 2. Architecture & File Structure

```
frontend/
├── src/
│   ├── components/
│   │   ├── brand/               # Brand identity (BrandLogo, VoxelBanner, SplashScreen)
│   │   ├── guards/              # Route protection (AuthGuard, SystemStatusGuard)
│   │   ├── layout/              # Shared navigation (TopBar, Sidebar)
│   │   └── ui/                  # Shared design primitives (Modal, Button, etc.)
│   ├── layouts/                 # Application shells (AppShell, ServerShell)
│   ├── operations/              # Global long-running background task drawer & stepper
│   ├── server_manager/
│   │   ├── components/          # Domain-specific components
│   │   │   ├── versioning/      # Decomposed Git-like versioning sub-components
│   │   │   └── wizard/          # Decomposed server creation wizard steps
│   │   ├── hooks/               # Domain custom hooks (useServerMetrics, etc.)
│   │   ├── pages/               # Top-level route pages
│   │   └── utils/               # Domain utilities (capabilities, forge, motd, etc.)
│   ├── services/                # API client and backend service wrappers
│   ├── stores/                  # Zustand state stores (uiStore, authStore)
│   ├── tokens/                  # Token contracts, WCAG contrast tests, palette ratchet
│   ├── websocket/               # Real-time WebSocket event client and subscription hub
│   ├── App.tsx                  # Main router with code-splitting
│   ├── index.css                # Semantic CSS custom property definitions & @theme
│   └── main.tsx                 # Pre-paint DOM theme initialization & React entry
docs/design/frontend-overhaul/
├── README.md                    # This document (system overview)
├── TOKENS.md                    # Token taxonomy, surfaces, text, borders, motion
├── SKINS.md                     # Skin system guide & custom skin JSON validator contract
├── TEMPLATES.md                 # 7 Standard page templates & layout guidelines
├── PRIMITIVES.md                # Shared UI primitives API & accessibility
├── BRAND.md                     # Logo lockup, typography, voxel art, legal disclaimers
└── MINECRAFT-FLAVOR-GUARDRAILS.md# IP boundaries & abstract voxel guidelines
```

---

## 3. Core Design Principles

### Principle 1: Semantic Token First
Raw Tailwind colors (`bg-gray-800`, `text-blue-500`, `#1a202c`) are forbidden in application code. All styling uses semantic tokens (`bg-surface-card`, `bg-surface-page`, `text-text-primary`, `border-border-default`, `text-accent-primary`). This enables dynamic runtime skinning, automated contrast verification, and zero regression during theme updates.

### Principle 2: Respect Developer & Operator Focus
ONX Manager is an administrative tool for server operators. The interface prioritizes density, clarity, and rapid status assessment over flashy animations. High-throughput views (Fleet, Files, Activity) default to **compact density**, while forms and wizards use **comfortable density**.

### Principle 3: Zero Mojang IP Infringement
All game-related imagery uses original geometric voxel artwork and custom SVG domain icons. No copyrighted textures, logos, mob faces, or tool assets are ever included.

### Principle 4: Rigorous Automated Verification
Every aspect of the design system is guarded by tests:
- WCAG AA contrast ratio computation across all skin/mode pairs (`contrast.test.ts`).
- Palette ratchet test forbidding raw colors outside the token engine (`paletteRatchet.test.ts`).
- Motion and accessibility tests enforcing reduced-motion overrides and ARIA contracts (`accessibilityMotion.test.tsx`).
- Schema validation for custom skins (`skinValidator.test.ts`).

---

## 4. How to Navigate the Documentation

- To understand or modify CSS variables and theme values: See [TOKENS.md](./TOKENS.md).
- To create a new skin or validate third-party theme JSON: See [SKINS.md](./SKINS.md).
- To build a new page or understand page structures: See [TEMPLATES.md](./TEMPLATES.md).
- To use or extend shared components: See [PRIMITIVES.md](./PRIMITIVES.md).
- To review brand rules and legal requirements: See [BRAND.md](./BRAND.md) and [MINECRAFT-FLAVOR-GUARDRAILS.md](./MINECRAFT-FLAVOR-GUARDRAILS.md).
