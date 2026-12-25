# Visual Regression Goldens

Canonical baseline PNG screenshots stored under this directory are generated strictly inside the pinned Linux Docker image so font rasterization, FreeType hinting, and Xvfb surface characteristics stay identical across runs.

## Regenerating Goldens

Run from the repository root:

```sh
make docker-visual-update-goldens
```

Each profile directory stores `<scene>.png` baseline images alongside a sorted `manifest.json` containing the profile configuration and per-scene metadata (size, DPR, and SHA-256 digest).

## Profiles

| Profile | Theme | `ui_scale` | `QT_SCALE_FACTOR` | Xvfb Geometry |
| --- | --- | --- | --- | --- |
| `dark_1x` | `dark` | `1.0` | `1` | `1600x1000x24` |
| `day_1x` | `day` | `1.0` | `1` | `1600x1000x24` |
| `dark_2x` | `dark` | `1.0` | `2` | `2880x1800x24` |
| `dark_ui_scale_125` | `dark` | `1.25` | `1` | `1600x1000x24` |

## Cross-Platform Behavior

Pixel-level baseline diffs run only inside the pinned Linux Docker environment. On macOS and Windows hosts, the visual suite runs structural render sanity checks (non-uniformity, color diversity, luma separation between dark and day themes, and edge density) instead of comparing native OS rasterization against Linux goldens.
