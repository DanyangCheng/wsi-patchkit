# Changelog

## Unreleased

- Add continuous floating-point heatmap overlays with physical registration,
  explicit upstream RGBA stops, linear/log color scales, transparent coverage,
  and browser value-range controls with reset to upstream defaults.
- Document the versioned upstream heatmap manifest and raster delivery contract.

## 0.3.0 — 2026-10-20

- Reject deprecated implicit numeric conversions in `PatchRequest` integer
  fields and `as_size`, including booleans, fractional values, and
  integer-valued floats. Use `PhysicalPatchRequest` for continuous origins.
- Reject boolean MPP values, including NumPy booleans, in scalar and pair forms.
  Python and NumPy integers and finite positive fractional MPP remain supported.
- Fix task-record card spacing, long filename wrapping, status display, and
  responsive action placement in the personal workspace.
- Align the polygon completion button with the selection control and disable
  it until polygon selection is ready.

## 0.2.0

### 0.2.0 — phase 1 physical sampling plans

- Added strict `PhysicalPatchRequest`, `OutputGrid`, `SamplingLimits`, and
  `SamplingPlan`, including center affines and explicit legacy conversion.
- Added IO-free `plan_physical_read` with per-request level/policy, native
  neighborhood bounds, constant/reflect planning, area footprint budgets,
  overflow checks, and output/read pixel limits before allocation or IO.
- Added shared `round`/`ceil` canvas policies carried from slide specifications
  through grid/random/tissue samplers and aligned read helpers.
- Added `FutureWarning` for implicit legacy integer conversions and bool MPP;
  these inputs will be rejected in 0.3.0. Fractional MPP remains valid.
- Reject invalid explicit helper levels and policies before region IO.
- Preserved legacy pixel snapshots and `Patch(request, image)` construction.
  Exact pixel resampling and physical result streams remain later milestones.

### 0.2.0 — phase 2 exact synchronous reads

- Added `read_physical_patch_result` and `PhysicalPatchResult` with owned
  images, HW physical-center valid masks, output grids, actual native levels,
  and sampling plans; supplied plans are checked against metadata and limits.
- Implemented center-based nearest and float64 bilinear with constant fill,
  native-edge clamp, fixed uint8 rounding, and zero pixel IO for outside reads.
- Added strict reader-array checks, grayscale/RGBA RGB conversion, and exact
  native bool/integer nearest reads, including uint64 labels.
- Verified independent gradient/impulse references, strip-boundary sampling,
  PNG/noninteger TIFF pyramids, and legacy pixel snapshots. Bicubic, area,
  reflect, and physical streams remain phases 3–4.

### 0.2.0 — phase 3 interpolation and padding

- Added separable Keys bicubic (`a=-0.5`) and full native-axis reflect mapping
  for every RGB kernel and native nearest, including one-pixel axes and far origins.
- Added physical-footprint area weights with fractional phase, clamp/reflect
  edges, bulk reflected-cell counting, and stable half-value quantization.
- Applied output/read limits and address-space checks to all supported modes;
  collapsed area footprints fail during planning before IO.
- Sampling plans now include native dimensions for full-axis boundary mapping;
  completely outside native requests require reliable pixel-format metadata.
- Extended independent reference tests with rational area arithmetic, real
  PNG/TIFF modes, extreme coordinates, and all kernel/padding limit combinations.

### Other changes

- Added detection-manifest registration, disk-backed spatial indexing, and
  high-magnification local point rendering with adjustable radius, class
  colors, filled/hollow styles, and opacity.

- Added browser slide upload with validation, immediate listing, persistent
  server-side storage, and a dedicated Docker volume.
- Renamed domain-level sampling APIs to `*PatchRequestSampler` and the PyTorch
  adapter argument to `request_sampler`, distinguishing them from PyTorch
  `DataLoader` samplers.
- Added deterministic, fixed-length tissue-aware random sampling for distributed
  training and lazy random-access request sources for indexed sampling.
- Added `PatchReadResult` and geometric valid masks for aligned patch reads.
- Added optional finer-only pyramid-level selection for training workloads.
- Added per-level reader pixel-format metadata and downstream adapter guidance.
- Fixed aligned reads at non-integral pyramid ratios and added area-averaged RGB
  downsampling.
- Added physically registered, partial indexed-prediction overlays with explicit
  coverage, palettes, manifest validation, transparent IIIF tiles, and viewer
  layer controls.
- Added the `patchkit-web` CLI alias and `--overlay-root` discovery for
  registered slides, including Segment's `{slide_id}` output layout.
- Added sampling and patch-I/O benchmark tooling.

## 0.1.0 - 2026-09-15

- Added TIFF and optional OpenSlide WSI readers.
- Added MPP-aware pyramid selection and aligned patch reads.
- Added grid, deterministic random, and indexed samplers.
- Added low-resolution tissue-mask filtering.
- Added lazy patch streaming and an optional PyTorch iterable dataset.
- Added an optional IIIF tile server and browser viewer with zooming, panning,
  navigation, coordinates, and an MPP-aware scale bar.
- Accounted for whole-pixel pyramid rounding when selecting native viewer levels.
- Added concurrent reader and tile-worker pools while keeping cache bookkeeping
  locks outside WSI decoding, resizing, and image encoding.
