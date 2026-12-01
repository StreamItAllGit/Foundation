# Pure-2D Obfuscated Layered Rendering Architecture (`OOSC1`/`OOSC2` + Dual GPU/CPU)

- **Target SDK / Future Consideration:** `Foundation` (`v0.5.6+` — C# `.NET 10` + TypeScript `@foundation/ui` / Shared Engines)
- **Reference Implementation:** `@oddlot/kit/render-2d` (`OddlotKit v0.2.0-alpha.3+`) · Verified live inside *Thistles & Till* (`v0.1.0-alpha.1`)
- **Primary Pipeline Architect:** `Rowan` (co-authored with `Devv`)
- **Date:** `2026-11-28`

---

## 1. Executive Summary & Why This Architecture Exists

Traditional procedural vector/canvas drawing either looks sterile and geometric or burns excessive CPU/GPU fill trying to compute hand-painted organic textures every frame. Conversely, shipping loose `.png`/`.jpg` sprite sheets leaks unencrypted raw source art and frequently breaks pixel-perfect scaling or lighting consistency across styles and mobile GPUs.

This architecture resolves both constraints in one **100% pure-2D pipeline** backed by **four non-negotiable invariants**:

1. **Zero Raw Art in Source, Public Folders, or Shipping Bundles:** All plates, slices, washes, and multi-frame sprite atlases compile offline into `OOSC1` (single layer) or `OOSC2` (packed multi-frame atlas) pure-code bytecode verified by FNV-1a checksums and XOR keystream scrambling over a non-Base64 custom 64-symbol alphabet.
2. **Pluggable Art Style & Detail Generality:** One decoded stack renders smoothly across `5` art style profiles (`Concept C Classic Storybook`, `Concept B Watercolor`, `Concept A Crisp HD-2D`, `Retro Pen & Woodcut`, `Clean Modern 2D`) and `5` LOD scaling passes (`35%` -> `100%`).
3. **Extensible Numeric `Z`-Layering + Diagonal `depthLine` Occlusion:** Layers sort numerically across `0..1300` (`DEFAULT_Z_LAYERS`) with `(sortY, depthLine)` tie-breakers—enabling characters to stand in front of walls yet occlude cleanly behind foreground beams/railings, insert custom `Z=750` weather/FX without core edits, and slice cutaway opacity smoothly.
4. **Pixel-Perfect Scaling + `>500 FPS` Mobile Headroom:** Exact integer zoom locking (`1×–8×`) with grid-snapped panning pairs with static backdrop caching + `64×64` Cotton Paper LUT + `256`-entry Palette Remap LUTs + 2–3 draw-call `GL_NEAREST` WebGL2 batching to clear **`>840 FPS` GPU headroom** on low-end mobile GPUs (e.g., Samsung Galaxy A16–A18 `Mali-G57 MC2`) and **`>3,600 FPS`** warm cached compositing on desktop CPU.

---

## 2. End-to-End Architecture Pipeline

```mermaid
flowchart LR
    A["High-Craft Source Art + JSON Manifest"] --> B["Offline Compiler (compile_oosc_assets.py)"]
    B --> C["Semantic Segmentation & 255-Color Quantizer"]
    C --> D["OOSC1 Layer / OOSC2 Atlas (.asset.ts Pure Code)"]
    D --> E["Synchronous In-Memory Decoder (decodeObfuscatedAsset / Atlas)"]
    E --> F["Static World ZLayerStack Cache (Style + Season + Clock)"]
    E --> G["64x64 Paper LUT + 256-Entry Palette Remap LUTs"]
    F --> H{"Active Backend"}
    G --> H
    H -->|"Primary: Mobile & Desktop GPU"| I["WebGL2Renderer (2-3 Instanced GL_NEAREST Draw Calls + 8 Point Lights)"]
    H -->|"Fallback / Headless / Node"| J["FastCpuRenderer (Uint32Array Memcpy + Clamped Lights)"]
    I --> K["Integer-Locked PixelViewport (1x-8x Zoom, Grid-Snapped Pan)"]
    J --> K
```

---

## 3. Binary & Codec Specification (`OOSC1` & `OOSC2`)

Both asset formats share one deterministic binary core so offline Python/C# compilers and runtime TypeScript/C# decoders stay bit-identical:

### 3.1 Uncompressed Raw Stream Layout
Given an asset of dimensions `(W, H)` with pixel count `N = W * H` and palette count `P` (`<= 256`):
1. **Palette RGB (`P * 3` bytes):** Flat `[R0, G0, B0, R1, G1, B1, ...]`.
2. **Color Index Plane (`N` bytes):** `uint8` index `[0..P-1]` per pixel.
3. **Alpha Plane (`N` bytes):** `uint8` opacity `[0..255]`.
4. **Packed Semantic/Emissive Meta (`N` bytes):** `((materialId & 0x0F) << 4) | (emissiveLevel & 0x0F)` where:
   - High nibble (`materialId` `0..7`): `PAPER_MARGIN (0)`, `FOLIAGE_MEADOW (1)`, `WATER_POND (2)`, `EMISSIVE_GLOW (3)`, `WOOD_ARCH (4)`, `SKY_HORIZON (5)`, `CHARACTER_ACCENT (6)`, `HALO_WASH (7)`.
   - Low nibble (`emissiveLevel` `0..15`): Night/dusk glow intensity factor unaffected by ambient darkening.

### 3.2 Compression, Integrity & Obfuscation Passes
1. **Checksum:** `checksum = fnv1a32(rawBytes, salt)` (`seed` offset mixed via FNV prime `0x01000193`).
2. **PackBits RLE:** Literal runs (`0x00..0x7F` for `1..128` bytes) + Repeat runs (`0x80..0xFF` for `2..129` identical bytes)—typically achieving `60–85%` reduction on flat halos, skies, and transparent sprite margins before obfuscation.
3. **Rotating Xorshift32 Scrambler:** Seeded with `(salt ^ checksum) >>> 0 ^ 0x9E3779B9`; each byte XORs with `((s >>> ((i & 3) * 6)) ^ (i * 41)) & 0xFF`.
4. **Custom Shifted 64-Symbol Alphabet (`OBF_ALPHABET`):** Maps 6-bit groups onto `'qW9eRtY7uIoP2aSdF4gHjKlZ6xCvBnM1mNbVcXzL8kJhGfDsA5pOiUyTrEwQ30-_'`—preventing `iVBOR` / `Base64` / `data:image` signatures from ever appearing.
5. **`OOSC2` Extension (`CompiledAtlasChunk`):** Adds `frames: Record<string, { x, y, w, h, pivotX?, pivotY? }>` metadata alongside the single packed atlas stream, allowing hundreds of sprite animations and expression patches inside one GPU texture bind.

---

## 4. Extensible Layering, Depth Lines & Real-World Gameplay Effects

### 4.1 Numeric `Z`-Bands (`DEFAULT_Z_LAYERS`)
| Layer Band | `Z` Value | Purpose |
| :--- | :---: | :--- |
| `PAPER_BASE` | `0` | Cold-press cotton paper rag base |
| `SKY_HORIZON` | `100` | Distant atmospheric gradient & sky wash |
| `BG_BOKEH` | `200` | Soft out-of-focus background canopy / portrait wash |
| `TERRAIN_GROUND` | `300` | Ground path, turf, cobbles, dirt plates |
| `WATER_SURFACE` | `400` | Pond/stream shimmer & shore reflections |
| `SHADOWS_CONTACT` | `500` | Ground contact ovals & tree canopy shadows |
| `WORLD_PROPS_BACK` | `600` | Rear fences, coops, back architectural faces |
| `WORLD_MIDGROUND` | `700` | Actors, slimes, foreground porch slices (`sortY` & `depthLine` sorted) |
| `WORLD_PROPS_FRONT` | `800` | Foreground signage & overhead arches |
| `LIGHTING_EMISSIVE` | `900` | Emissive bloom & lantern warmth |
| `ATMOSPHERE_RAYS` | `1000` | Sunbeams, fireflies, autumn leaves, winter snow |
| `FG_BOKEH` | `1100` | Soft foreground vignette framing |
| `POST_STORYBOOK` | `1200` | ArtStyle clustering, DetailTier LOD, paper tooth |
| `UI_OVERLAY` | `1300` | Portrait dialogue patches & unobtrusive HUD pins |

### 4.2 Gameplay Features Proven Within One Unified Draw Command (`SpriteDrawCmd`)
- **Isometric Diagonal `depthLine` Occlusion:** A building/porch foreground slice specifies `{ ax, ay, bx, by }` in world space instead of a flat horizontal `sortY`. When sorting two items in the same `zLayer`, the engine evaluates `lineY(other.centerX)` across `[ax..bx]`—so walking onto a cottage porch puts the player in front of the cottage back wall (`WORLD_MIDGROUND - 10` or static plate) yet cleanly occluded behind the diagonal timber pillars and railings, stepping in front again once feet cross South of `depthLine`.
- **Masked Pond Reflections (`waterMask` / `reflectInWater`):** Vertically flipped silhouettes draw underneath foot anchors (`y + h`) strictly where `material[p] === WATER_POND`, horizontally jittered by a pre-computed 64-entry sine `RIPPLE_LUT` at fading `0.52` reflection alpha.
- **Translucent Palette-Swapped Creatures (`buildPaletteRemapLut`):** Builds a 256-entry packed `0xAABBGGRR` lookup table in `O(P)` at load time. Luminance `< 68` pixels (sepia ink contours) remain dark while body pixels remap smoothly across variants (`identity`, `dew`, `amber`, `frost`, `hit-flash`), letting grass blades & pebbles show softly underneath `166/255`-alpha slime interiors.
- **Zero-Allocation Cutaway, Wind Sway & Portrait Expression Patches:** Scalar `alpha` handles foreground beam/roof cutaway fading; `windShearPx` tapers horizontal skew smoothly from crown (`row = 0`) to planted root (`row = h - 1`); small `64×64` face overlays (`clover_expr_surprised`) swap eyes/brows/mouth without duplicating entire character portraits.

---

## 5. Dual Rendering Backends (`>500 FPS` Architecture)

### 5.1 `FastCpuRenderer` (Software Packed-Word Renderer)
- **Zero Per-Frame Heap Allocation:** Allocates `staticBackdrop: Uint32Array` and shared-buffer `frameWords: Uint32Array` / `frameBytes: Uint8ClampedArray` once per resize.
- **Cached Copy:** Static terrain/plates rasterize once on style/season/clock change; every animated frame starts with native SIMD `frameWords.set(staticBackdrop)` (`~0.03–0.05 ms`).
- **Pre-Baked LUTs:** Eliminates runtime multi-octave noise (`DEFAULT_PAPER_LUT` `64×64` toroidal `Int8Array`) and color re-tinting (`Uint32Array(256)` LUTs).
- **Bounded 2D Point Lights:** Up to `8` dynamic lights iterate strictly across their clamped bounding square `[cx ± radius, cy ± radius]` with quadratic `(1 - dSq/rSq)^2` falloff.

### 5.2 `WebGL2Renderer` (Pure-2D Instanced Hardware Renderer)
- **Strict Pure-2D Constraint:** Disables `DEPTH_TEST`, uses `0` perspective `mat4` matrices, uploads decoded sprites once to `RGBA8` `GL_NEAREST` VRAM textures, uploads `64×64` `R8` `paperLut`, and caches uniform locations once at shader link time.
- **Two Hardware Passes (`2–3` Draw Calls/Frame):**
  1. **Pass 1 (`GL_NEAREST` Internal FBO at `640×360` or `480×270`):** Draws static backdrop + contiguous instanced sprite batches (`gl.drawArraysInstanced`, `12` floats/instance: dest rect, UV rect, alpha, wind shear, flags), evaluating `u_lights[8]` and `u_paperLut` in one fragment pass.
  2. **Pass 2 (`GL_NEAREST` Upscale Blit):** Fullscreen quad scaling integer-locked FBO pixels cleanly to physical device resolution (`showPixelGrid` crisp `>= 3×` lines optional).

---

## 6. Cross-Language Blueprint for Future `Foundation` Adoption

If `Foundation` adopts this pipeline for `.NET 10` desktop/Android hosts or `@foundation/ui` web/React surfaces:

| Component | `OddlotKit` TS Reference | Recommended `Foundation` `.NET 10` Counterpart | Notes |
| :--- | :--- | :--- | :--- |
| Codec (`OOSC1`/`OOSC2`) | `assetCodec.ts` | `Foundation.Media.OoscCodec` (`ReadOnlySpan<byte>`, `ArrayPool<byte>`) | Binary format is 100% shared; C# & TS consume identical compiled bytes. |
| CPU Fast Blitter | `fastCpuRenderer.ts` | `Span<uint>` / `System.Runtime.Intrinsics` (`Vector128<byte>`) framebuffer | Write directly into Skia/D3D11/Win32 `WriteableBitmap` backbuffer without GC allocations. |
| GPU 2-Pass Pipeline | `webgl2Renderer.ts` | Veldrid / SkiaSharp (`SKSurface`) / ANGLE OpenGL ES 3.0 instanced quad pass | Preserve `NearestNeighbor` FBO -> screen integer upscale (`<= 3` draw calls). |
| Offline Compiler | `compile_oosc_assets.py` | Keep shared Python CLI (`compile_oosc_assets.py --emit cs\|ts`) | Adding `--emit cs` outputs `internal static class` byte literals cleanly for NativeAOT builds. |
| Shared Web UI Controls | `sandboxControls.ts` | `@foundation/ui` optional canvas preview wrapper | Keep strictly opt-in subpath export so non-game Foundation UI apps pay `0 KB` bundle overhead. |

---

## 7. Security & IP Considerations

`OOSC1`/`OOSC2` is **asset obfuscation and tamper-integrity verification (`fnv1a32` + rotating keystream + non-standard symbol encoding)**—NOT cryptographic DRM against memory inspection of decoded runtime buffers. Its purpose is guaranteeing that repositories, `npm`/`Vite` builds, `APK`/installer packages, and DOM inspectors contain **zero plaintext `.png`/`.jpg` assets or raw pixel URLs**, while preventing accidental edits via strict checksum validation (`AssetIntegrityError`).
