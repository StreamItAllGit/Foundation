# Offline `OOSC` Asset Compiler & Low-End Mobile `>500 FPS` Performance Playbook

- **Target SDK / Future Consideration:** `Foundation` (`v0.5.6+`)
- **Reference Tooling:** [`compile_oosc_assets.py`](file:///D:/Projects/OddlotSoftware/OddlotKit/Dev/scripts/compile_oosc_assets.py) · Benchmark Harness (`bench_renderer.mjs`)
- **Authors:** `Rowan` (Performance Budget & Hardware Tuning) & `Devv` (Compiler Manifest & Packaging Hygiene)
- **Date:** `2026-11-28`

---

## 1. Manifest-Driven Asset Compilation Workflow (`OOSC1` / `OOSC2`)

Instead of hand-coding crop heuristics per sprite in application builds, every project declares artwork compilation declaratively via JSON manifests passed to `--manifest <path>`:

```json
{
  "sourceDir": "../../art_masters",
  "outDir": "../src/assets/compiled",
  "typesImport": "@oddlot/kit/render-2d",
  "assets": [
    {
      "kind": "oosc1-sprite",
      "id": "porch-beam",
      "exportName": "PORCH_BEAM_ASSET",
      "outFile": "porch_beam.asset.ts",
      "source": "cottage_porch_overlay.png",
      "width": 128,
      "height": 104,
      "stripPaperBorder": true,
      "material": 4,
      "salt": 74300
    },
    {
      "kind": "oosc2-atlas",
      "id": "actors-atlas",
      "exportName": "ACTORS_ATLAS",
      "outFile": "actors.asset.ts",
      "width": 192,
      "height": 104,
      "salt": 85400,
      "frames": {
        "hero_idle": { "source": "hero.png", "x": 0, "y": 0, "w": 32, "h": 40, "pivotX": 16, "pivotY": 36 }
      }
    }
  ]
}
```

### Compiler Best Practices
1. **Tight Bounding Rectangles:** Slice dynamic props (`porch_beam_slice` at `128×104` instead of full `640×360`) and pack animations into power-friendly `OOSC2` sheets (`192×104`).
2. **Flood-Fill Connected Border Cleanup (`stripPaperBorder`):** When cutting watercolor illustrations off paper backgrounds, run border-seeded flood fill + largest connected-component retention so stray paper flecks around corners disappear (`cornerPaperPurity = 1.000`).
3. **255-Color Perceptual Palette Quantization (`MEDIANCUT`):** Quantize ONLY visible pixels (`alpha > 2`) while snapping transparent fill background consistently so edges don't fringe dark or bright during texture filtering or LOD downsampling.
4. **Code-Split Chunk Discipline (`vite.config.ts`):** Route heavy background `OOSC1` scene plates into dedicated lazy/manual chunks (`< 350 kB` raw / `< 265 kB` gzip) and group lightweight `OOSC2` gameplay atlases into a tiny shared chunk (`~20 kB`) so production builds emit **zero** bundler chunk-size warnings.
5. **CI Anti-Leak Gate:** Assert inside automated tests (`graphics.test.ts` / `render2d.test.ts`) that:
   - Zero `.png`, `.jpg`, `.jpeg`, `.webp`, `.bmp`, `.gif`, or `.svg` files exist anywhere in `src/`, `public/`, or `dist/`.
   - Every compiled chunk starts cleanly with `format: 'OOSC1'` or `format: 'OOSC2'` and contains zero `iVBOR` or `data:image` strings.
   - Studio/editor UI exposes config JSON export only—never raster download buttons.

---

## 2. Measured Performance Results & Low-End Mobile (`>500 FPS`) Budget

All CPU measurements below were captured on `1,000` animated gameplay frames (following `100` warmup frames) with walkable Hero + translucent palette-remapped slimes + pond reflections + 2 dynamic 2D point lights + diagonal `depthLine` porch beam compositing:

| Backend / Target | Resolution | Avg Frame Time | p95 Frame Time | Pure Render FPS / Headroom | Heap Delta (1,000 Frames) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`FastCpuRenderer` (Node V8 Cached Memcpy)** | `640×360` | **`0.270 ms`** | `0.394 ms` | **`~3,710 FPS`** | `< 1.3 MB` total scratch reuse (`~0` live alloc/frame) |
| **`FastCpuRenderer` (Node V8 Cached Memcpy)** | `480×270` | **`0.277 ms`** | `0.345 ms` | **`~3,615 FPS`** | `<= 0` net heap growth after GC |
| **`WebGL2Renderer` (Samsung Galaxy A16–A18 `Mali-G57 MC2`, `1.8 GPix/s`, `2–3` Draws)** | `640×360` | **`~1.19 ms`** *(est.)* | — | **`~843 FPS` headroom** | Constant VRAM (`FBO` + `R8` Paper LUT + `RGBA8` Atlases) |
| **`WebGL2Renderer` (Samsung Galaxy A16–A18 `Mali-G57 MC2`, `2–3` Draws)** | `480×270` | **`~0.80 ms`** *(est.)* | — | **`~1,243 FPS` headroom** | Constant VRAM |

---

## 3. Seven Rules That Unlock `>500 FPS` on Budget Mobile Phones

1. **Static Backdrop Caching Is Mandatory:** Never recompute multi-octave paper noise, watercolor halos, or seasonal recoloring for static terrain/architecture each frame. Cache `Uint32Array` (CPU) or `RGBA8` VRAM texture (GPU) once per style/season/clock change.
2. **Avoid Duplicate Full-Screen Post Passes on Cached Frames:** Because the static backdrop already carries pre-baked cotton paper grain, disable per-frame CPU paper grain loops when compositing over `staticBackdrop` (`paperStrength: 0`), reserving runtime paper grain strictly for the single-instruction `R8` hardware texture lookup in `WebGL2Renderer`.
3. **Render Low, Scale Integer (`GL_NEAREST` FBO):** Render gameplay inside a `480×270` (`4×` exact fit on 1080p) or `640×360` (`3×` exact fit on 1080p, `2×` on 720p) offscreen FBO, then perform ONE crisp `GL_NEAREST` fullscreen blit. On mid/low-end phones (`1080×2400`), shading directly at screen resolution wastes `16×–20×` fragment bandwidth for zero visual gain on pixel/storybook art.
4. **Cache Uniform Locations & Pre-Allocate Instance Arrays:** Calling `gl.getUniformLocation(...)` inside a frame loop triggers string hashing in the GL driver. Cache locations at shader link time and reuse a fixed `Float32Array(128 * 12)` updated with `gl.bufferSubData` before `gl.drawArraysInstanced`.
5. **Contiguous Texture Batching (`OOSC2`):** Packing characters, slimes, and patches into a single `OOSC2` atlas allows `100+` animated sprites to flush in **1 instanced draw call**.
6. **Pre-Bake Textures into Power-of-Two LUTs:** Replace runtime FBM noise (`O(octaves)` per pixel) with a `64×64` toroidal `DEFAULT_PAPER_LUT`, and replace HSV/Oklab per-pixel loops for slimes/props with `256`-entry `Uint32Array` palette remap LUTs.
7. **Bound Point Lights in CPU & Cap Light Count in Fragment Shaders:** Iterate CPU lights strictly inside `[cx ± radius, cy ± radius]` and clamp GPU loops to `8` uniform lights (`powerPreference: 'low-power'`, `antialias: false`, `depth: false`) to minimize thermal throttling during long sessions on `Mali-G57 MC2` SoCs.
