# ONX Manager — Brand Identity & Visual Guidelines

## 1. Brand Mark & Wordmark

### The X-and-Ring Mark
The shipped ONX Manager mark is authoritative: two diagonal strokes and a central ring in a rounded square. `BrandLogo` renders the SVG with `--brand-mark-1` and `--brand-mark-2`; the source SVG, static favicon and desktop asset share the geometry. Static assets use a fixed palette, and the web component has no monochrome prop.

### The Wordmark
- **ONX** uses bold uppercase lettering with wider tracking; **Manager** is smaller and lower-opacity. Both use `--brand-ink`.

### Permitted Lockups
1. **Full Lockup (`variant="full"`)**: Mark and wordmark; used in the TopBar, authentication and splash.
2. **Mark Only (`variant="mark"`)**: X-and-ring without text.
3. **Wordmark Only (`variant="wordmark"`)**: Pure typographical wordmark for dense inline text contexts.

**D09 target, not shipped:** use one visual identity across Login, Register, Setup, Invite and the Electron launcher. Lead with the mark, keep optional original voxel art subordinate, and keep the launcher’s connection and startup states legible in the shared visual language. Today the launcher uses its own fixed-dark palette; public Login/Register do not yet render the required disclaimer.

---

## 2. Abstract Voxel Artwork & Minecraft Flavor Guardrails

### Core Philosophy
ONX Manager is built for the Minecraft server ecosystem, but **must never infringe upon or copy Mojang/Microsoft intellectual property**. We invoke the blocky, voxel-based architectural spirit through **original abstract geometric pixel/voxel art**.

### Strict Negative Constraints (NON-NEGOTIABLE)
- **NO Creeper faces or silhouettes**
- **NO Grass block or dirt block pixel textures**
- **NO Swords, pickaxes, axes, or tools from Minecraft**
- **NO Mob art (zombies, skeletons, endermen, pigs, etc.)**
- **NO Minecraft logo look-alike lettering or stone-block fonts**
- **NO Redstone wire, TNT, or potion graphics**

### Permitted Abstract Voxel Design Rules
1. **Grid-Aligned Forms**: Prefer crisp rectangles and isometric rhombi for voxel geometry; supporting SVG lines or shadows may complete the composition.
2. **Abstract Topography & Strata**: Geometric ridges, floating island silhouettes, and tiered data spires.
3. **Token Palette Shading**: Use foreground and accent tokens for theme-aware artwork. The shipped `VoxelBanner` variants are used in authentication, not as a general workspace background.

---

## 3. Domain Icon Set

The following 9 core domain concepts have dedicated, themed icons integrated into the unified `@/components/ui/Icon`:

| Domain Concept | Icon Name | Metaphor |
|---|---|---|
| Server Node | `server` | Tiered rack blade server with status LED indicators |
| World Materialization | `world` | Geometric global grid sphere with orbital latitude/longitude lines |
| Plugin Extension | `plugin` | Interlocking plug prongs / dynamic socket bridge |
| Mod Modification | `mod` | Isometric 3D voxel block cube with faceted faces |
| Server Backup | `backup` | Tiered cylindrical database disks with snapshot retention curve |
| Live Terminal | `console` | Command-line chevron prompt (`>`) with active cursor line |
| File Explorer | `files` | Overlapping document leaves with folded corner geometry |
| Network & Exposure | `network` | Distributed 3-node topology connected by bidirectional data links |
| Git & Versioning | `version-branch` | Source commit timeline forking into an active feature branch |

---

## 4. Legal Attribution & Suggested README Wording

The application sidebar displays the following disclaimer:

> **"Unofficial. Not affiliated with or endorsed by Mojang or Microsoft."**

### Suggested README Placement
When updating documentation or public distribution packages, include the following block in the repository README:

```markdown
### Legal Disclaimer
ONX Manager is an open-source, independent server management platform.
Minecraft is a trademark of Mojang Synergies AB / Microsoft Corporation.
ONX Manager is unofficial software and is NOT affiliated with, endorsed by, or sponsored by Mojang, Microsoft, or any Minecraft brand partners.
```
