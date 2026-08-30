# DFF to STL

Convert GTA San Andreas RenderWare `.dff` models, or open.mp ModelExport JSON
files, to STL or OBJ meshes.

> **Warning:** Many exported models are **not print-ready**. Game assets may
> have open edges, zero-thickness surfaces, overlapping parts, internal faces,
> inverted normals, or details too small for a real printer. Always inspect and
> repair the STL in a mesh editor or slicer before printing. These tools preserve
> the game geometry and do not automatically make every model watertight.

The parser has no required dependencies. NumPy is only needed for optional
voxel mode.

## Local use

Convert a local DFF:

```bash
python3 dff2print.py --dff path/to/model.dff --output model.stl
```

Convert a DFF from a direct download URL:

```bash
python3 dff2print.py --dff-url "$DFF_URL" --scale 1:64 --ground \
  --output model.stl
```

The URL must point directly to the DFF file, not to a web page containing it.

For a model in a local GTA installation, provide the installation path:

```bash
python3 dff2print.py --model infernus --game-dir /path/to/GTA San Andreas \
  --scale 1:64 --ground --output infernus.stl
```

Use `--format obj` for OBJ output. Run `python3 dff2print.py --help` to see
all options.

## Batch exports

The vehicle batch writes one non-voxel STL per open.mp catalogue model at 1:64:

```bash
GTA_DIR="/path/to/GTA San Andreas"
python3 batch_export.py \
  --catalog /tmp/openmp-models/data/source/catalogs/vehicles.json \
  --game-dir "$GTA_DIR" --archive "$GTA_DIR/models/gta3.img" \
  --scale 1:64 --output-dir output/vehicles
```

The object batch scans the main, interior, cutscene, and SAMP IMG archives:

```bash
GTA_DIR="/path/to/GTA San Andreas"
python3 batch_objects.py \
  --catalog /tmp/openmp-models/data/source/catalogs/objects.json \
  --game-dir "$GTA_DIR" \
  --scale 1:64 --output-dir output/objects
```

Both output folders include `manifest.csv` and `manifest.json`. The exporters
preserve the extracted geometry, filter DFF-internal low-detail/damaged-only
frames, and do not voxel-remesh the models. Very small props may be below a
practical printer's nozzle size at 1:64, and raw game surfaces can still have
open edges.
