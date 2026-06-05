#!/usr/bin/env python3
r"""
Batch .xyz -> GeoTIFF using QGIS's OWN native TIN interpolation engine.

Unlike the pure-Python version, this script does NOT reimplement the
interpolation. It boots a headless QGIS, loads each .xyz exactly as the
Data Source Manager does, and runs the native processing algorithm
`qgis:tininterpolation` (Method = Linear). The result is therefore identical,
cell for cell, to doing it by hand in QGIS -- just automated for 120+ files.

It reproduces this GUI workflow:
    Add Delimited Text Layer
        - whitespace delimited (tab AND space), no header row
        - X = column 1, Y = column 2, interpolation value = column 3 (field_3)
        - CRS = EPSG:32748
    TIN Interpolation (Processing Toolbox)
        - Interpolation attribute = field_3
        - Method = Linear
        - Extent = Calculate from Layer
        - Pixel size X = Pixel size Y = 1
    Output: dsm_<name>.tif  (+ sidecar .prj)

------------------------------------------------------------------------------
HOW TO RUN  (must use the QGIS Python, NOT plain `python`)
------------------------------------------------------------------------------
This imports the `qgis` module, which only exists in the QGIS Python
environment. On Windows, use the QGIS-aware launcher that ships with QGIS:

    python-qgis.bat  dsm_xyz_to_tif_qgis.py  -i "...\dsm_olah"  -o "...\dsm_hasil"

(`python-qgis.bat` / `python-qgis-ltr.bat` live in your QGIS `bin` folder, e.g.
 C:\Program Files\QGIS 3.xx\bin\. You can also open the "OSGeo4W Shell" and run
 it there; if plain `python` in that shell already imports qgis, that works too.)

Quick check that you're in the right Python:
    python-qgis.bat -c "import qgis.core, processing; print('qgis OK')"
------------------------------------------------------------------------------
"""

import argparse
import glob
import os
import sys
import time
import traceback


# --------------------------------------------------------------------------- #
#  QGIS bootstrap (headless)                                                   #
# --------------------------------------------------------------------------- #
def bootstrap_qgis():
    """Initialise a headless QGIS application + the Processing framework.

    Returns (qgs_app, processing_module). Call qgs_app.exitQgis() when done.
    """
    # Run without a display. Harmless on Windows; required on a headless box.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from qgis.core import QgsApplication

    prefix = os.environ.get("QGIS_PREFIX_PATH")
    if prefix:
        QgsApplication.setPrefixPath(prefix, True)

    qgs = QgsApplication([], False)  # False = no GUI
    qgs.initQgis()

    # The bundled "processing" plugin is not on sys.path by default. Its folder
    # is <prefix>/python/plugins. prefixPath() can be empty depending on launch
    # timing, so gather candidates from several sources and use the first that
    # actually exists: the live prefix, the QGIS_PREFIX_PATH env var the launcher
    # sets, and the standard OSGeo4W qgis / qgis-ltr locations.
    candidates = []

    def _add(base):
        if base:
            candidates.append(os.path.join(base, "python", "plugins"))

    _add(QgsApplication.prefixPath())
    _add(os.environ.get("QGIS_PREFIX_PATH"))
    o4w = os.environ.get("OSGEO4W_ROOT")
    if o4w:
        _add(os.path.join(o4w, "apps", "qgis-ltr"))
        _add(os.path.join(o4w, "apps", "qgis"))

    plugins_path = next((p for p in candidates if os.path.isdir(p)), None)
    if plugins_path is None:
        raise RuntimeError(
            "Could not locate the QGIS 'processing' plugin folder. Tried:\n  "
            + "\n  ".join(candidates)
            + "\nRun this with python-qgis-ltr.bat from the OSGeo4W Shell."
        )
    if plugins_path not in sys.path:
        sys.path.append(plugins_path)

    from processing.core.Processing import Processing
    import processing

    Processing.initialize()
    return qgs, processing


# --------------------------------------------------------------------------- #
#  Build the delimited-text layer URI (matches the GUI settings)              #
# --------------------------------------------------------------------------- #
def candidate_uris(path, epsg):
    """Return a list of (label, uri) delimited-text URIs to try, in order.

    The first is the exact format QGIS itself generates for this data (verified
    from the Layer Properties > Source of a hand-loaded layer): headerless,
    space+tab delimited, columns auto-named field_1/2/3, X=field_1, Y=field_2.
    """
    from qgis.PyQt.QtCore import QUrl, QUrlQuery

    def make(extra_items):
        url = QUrl.fromLocalFile(os.path.abspath(path))
        q = QUrlQuery()
        for k, v in extra_items:
            q.addQueryItem(k, v)
        url.setQuery(q)
        return bytes(url.toEncoded()).decode("ascii")

    # Verbatim QGIS-generated format. NOTE the specifics that matter:
    #   - delimiter is the literal characters space + tab ("\t "), type=csv
    #   - useHeader=No  (capital N)
    #   - xField/yField/zField are NAMES (field_1..3), not column numbers
    common = [
        ("type", "csv"),
        ("delimiter", " \\t"),      # space + literal "\t" (QGIS tab notation) -> %20%5Ct
        ("useHeader", "No"),
        ("maxFields", "10000"),
        ("detectTypes", "yes"),
        ("xField", "field_1"),
        ("yField", "field_2"),
        ("zField", "field_3"),
        ("crs", f"EPSG:{epsg}"),
        ("spatialIndex", "no"),
        ("subsetIndex", "no"),
        ("watchFile", "no"),
    ]

    return [
        ("qgis-native", make(common)),
        # fallback: same but without zField, in case the geometry-Z assignment
        # is ever rejected (field_3 still stays available as an attribute).
        ("no-zfield", make([kv for kv in common if kv[0] != "zField"])),
    ]


# --------------------------------------------------------------------------- #
#  Sidecar .prj                                                               #
# --------------------------------------------------------------------------- #
def write_prj(out_tif, epsg):
    """Write an ESRI-WKT .prj next to the GeoTIFF (QGIS embeds CRS in the .tif
    but does not emit a sidecar .prj; this adds one as requested)."""
    from osgeo import osr

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.MorphToESRI()
    prj_path = os.path.splitext(out_tif)[0] + ".prj"
    with open(prj_path, "w") as fh:
        fh.write(srs.ExportToWkt())


# --------------------------------------------------------------------------- #
#  Process a single file with the native QGIS algorithm                       #
# --------------------------------------------------------------------------- #
def load_points_layer(path, epsg):
    """Try each candidate URI; return (layer, label) for the first valid
    3-column layer. Raises RuntimeError with diagnostics if none load."""
    from qgis.core import QgsVectorLayer

    attempts = []
    for label, uri in candidate_uris(path, epsg):
        layer = QgsVectorLayer(uri, "pts", "delimitedtext")
        valid = layer.isValid()
        nfields = layer.fields().count() if valid else 0
        if valid and nfields >= 3:
            return layer, label
        try:
            err = layer.dataProvider().error().message() if layer.dataProvider() else ""
        except Exception:
            err = ""
        attempts.append(f"  [{label}] valid={valid} fields={nfields} {err}\n    uri={uri}")

    raise RuntimeError(
        "delimited-text layer failed to load with all URI styles. Tried:\n"
        + "\n".join(attempts)
    )


def process_one(processing, in_path, out_tif, epsg, pixel_size):
    """Load the xyz and run qgis:tininterpolation (Linear). Returns a status str."""
    from qgis.core import QgsProject

    layer, _used = load_points_layer(in_path, epsg)

    n = layer.featureCount()
    if n is not None and 0 <= n < 3:
        raise RuntimeError(f"only {n} points loaded (need >= 3)")

    # Interpolation attribute = field_3 (third column). Look up by name, with a
    # positional fallback to the third field (index 2).
    attr_idx = layer.fields().lookupField("field_3")
    if attr_idx < 0:
        if layer.fields().count() < 3:
            raise RuntimeError(f"expected >=3 columns, found {layer.fields().count()}")
        attr_idx = 2

    # Register so the algorithm can resolve the layer by id, then build the
    # INTERPOLATION_DATA string: source ::~:: valueSource ::~:: attr ::~:: type
    #   valueSource 0 = use attribute (not Z/M);  sourceType 0 = points
    QgsProject.instance().addMapLayer(layer)
    try:
        interpolation_data = f"{layer.id()}::~::0::~::{attr_idx}::~::0"

        ext = layer.extent()  # "Calculate from layer"
        extent_str = (
            f"{ext.xMinimum():.6f},{ext.xMaximum():.6f},"
            f"{ext.yMinimum():.6f},{ext.yMaximum():.6f} [EPSG:{epsg}]"
        )

        params = {
            "INTERPOLATION_DATA": interpolation_data,
            "METHOD": 0,                 # 0 = Linear, 1 = Clough-Toucher (cubic)
            "EXTENT": extent_str,
            "PIXEL_SIZE": float(pixel_size),
            "OUTPUT": out_tif,
        }
        processing.run("qgis:tininterpolation", params)
    finally:
        QgsProject.instance().removeMapLayer(layer.id())  # free RAM between files

    write_prj(out_tif, epsg)
    return f"{n:,} pts [{_used}] -> {os.path.basename(out_tif)}"


# --------------------------------------------------------------------------- #
#  CLI / batch loop                                                           #
# --------------------------------------------------------------------------- #
def find_inputs(inp, pattern):
    if os.path.isdir(inp):
        return sorted(glob.glob(os.path.join(inp, pattern)))
    return sorted(glob.glob(inp))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Batch .xyz -> GeoTIFF via QGIS's native TIN interpolation "
                    "(identical to the QGIS GUI). Run with the QGIS Python.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("-i", "--input", required=True,
                    help="Input folder OR a glob (e.g. 'dsm_olah' or 'dsm_olah/*.xyz').")
    ap.add_argument("-o", "--output", required=True, help="Output folder for .tif/.prj.")
    ap.add_argument("--pattern", default="*.xyz", help="Glob when --input is a folder.")
    ap.add_argument("--pixel-size", type=float, default=1.0, help="Cell size (CRS units).")
    ap.add_argument("--epsg", type=int, default=32748, help="EPSG code of the data.")
    ap.add_argument("--prefix", default="dsm_", help="Output filename prefix.")
    ap.add_argument("--skip-existing", action="store_true", help="Resume: skip done files.")
    ap.add_argument("--overwrite", action="store_true", help="Reprocess existing outputs.")
    args = ap.parse_args(argv)

    files = find_inputs(args.input, args.pattern)
    if not files:
        print(f"No inputs for '{args.input}' (pattern '{args.pattern}').", file=sys.stderr)
        return 1
    os.makedirs(args.output, exist_ok=True)

    print(f"Booting QGIS... (this takes a few seconds)")
    qgs, processing = bootstrap_qgis()
    print(f"Found {len(files)} file(s). Output -> {os.path.abspath(args.output)}")
    print(f"Engine: QGIS native qgis:tininterpolation (Linear) | "
          f"EPSG:{args.epsg} | pixel {args.pixel_size}\n")

    counts = {"ok": 0, "skipped": 0, "error": 0}
    t_start = time.time()
    try:
        for idx, f in enumerate(files, 1):
            stem = os.path.splitext(os.path.basename(f))[0]
            out_tif = os.path.join(args.output, f"{args.prefix}{stem}.tif")

            if os.path.exists(out_tif) and args.skip_existing and not args.overwrite:
                counts["skipped"] += 1
                print(f"[{idx:>4}/{len(files)}] SKIP {os.path.basename(f):<28} exists")
                continue

            t0 = time.time()
            try:
                msg = process_one(processing, f, out_tif, args.epsg, args.pixel_size)
                counts["ok"] += 1
                print(f"[{idx:>4}/{len(files)}] OK   {os.path.basename(f):<28} "
                      f"{msg} ({time.time()-t0:.1f}s)")
            except Exception as exc:
                counts["error"] += 1
                print(f"[{idx:>4}/{len(files)}] FAIL {os.path.basename(f):<28} "
                      f"{exc.__class__.__name__}: {exc}")
                traceback.print_exc()
    finally:
        qgs.exitQgis()

    print(f"\nDone in {time.time()-t_start:.1f}s | "
          f"ok={counts['ok']} skipped={counts['skipped']} error={counts['error']}")
    return 0 if counts["error"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())