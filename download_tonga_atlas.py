import json
import logging
import re
import shutil
import time
import warnings
import zipfile
from pathlib import Path
from urllib.parse import unquote

import requests
import shapefile  # pip install pyshp

try:
    from pyproj import CRS, Transformer
    HAS_PYPROJ = True
except ImportError:
    HAS_PYPROJ = False

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

# Directories
OUT_DIR = Path("tonga_marine_atlas_data")
WFS_DIR = OUT_DIR / "wfs_geojson"
PORTAL_DIR = OUT_DIR / "portal_downloads"
OPENSPACE_DIR = OUT_DIR / "openspace_ready_geojson"

# Tonga EEZ bounding box (min_lon, min_lat, max_lon, max_lat)
MIN_LON, MIN_LAT, MAX_LON, MAX_LAT = -179.5, -26.5, -171.0, -14.0
TONGA_BBOX_100 = f"{MIN_LON},{MIN_LAT},{MAX_LON},{MAX_LAT}"
MAX_DOWNLOAD_MB = 450

# All 61 layer names extracted from app.js
APP_JS_LAYERS = [
    "proclamation_1887_boundary", "density", "coldwater", "basins", "salinity",
    "seamount", "canyons", "abyssal", "escarpments", "guyots", "seamounts",
    "rift_valleys", "troughs", "ridges", "spreading_ridges", "trenches",
    "plateaus", "shelf", "slope", "volcanoes", "earthquakes", "hydrothermal",
    "reefs", "mangroves", "pelagic", "benthic", "ebsaregions_20150521",
    "kbas_new", "sumain_1", "sumaoff_1", "deepwater_1", "reefbio",
    "tonga_decade_of_tuna", "hotels", "fad_tonga", "divesites_tonga",
    "passengervessel", "airport", "anchorages", "marinas_and_wharfs",
    "live_aboard_and_whale_watching", "cables_360", "deepseaminingtenements2015",
    "ports", "imo_1", "cyclones", "deepwatercatch", "sst", "chl", "parf",
    "oceandepth", "phosphate", "nitrate", "calcite", "ph", "tongavessel",
    "grid_1km", "populated_places", "currents", "ports_of_call", "hill"
]

SEARCH_KEYWORDS = [
    "tonga", "tongatapu", "vavau", "haapai", "eua", "niua",
    "suma", "bioregion", "ebsa", "reef", "mangrove", "seamount",
    "canyon", "trench", "volcano", "earthquake", "hydrothermal", "cable",
    "port", "aiport", "airport", "cyclone", "tuna", "fad", "eez",
    "marpol", "mining", "vessel", "whale", "bathymetry", "boundary"
]

OTHER_COUNTRY_PREFIXES = (
    "as_", "ck_", "fj_", "fm_", "gu_", "ki_", "mh_", "mp_", "nc_",
    "nr_", "nu_", "pf_", "pg_", "pw_", "sb_", "tk_", "tl_", "tv_",
    "vu_", "wf_", "ws_"
)

TONGA_TOKENS = ("tonga", "tongatapu", "vavau", "haapai", "eua", "niua")


def new_stats() -> dict:
    return {
        "wfs_downloaded_ok": 0,
        "wfs_skipped_exists": 0,
        "wfs_skipped_empty": 0,
        "errors_403": 0,
        "errors_other": 0,
        "forbidden_urls": [],
        "geojson_copied": 0,
        "shp_converted_ok": 0,
        "shp_skipped_exists": 0,
        "shp_skipped_empty": 0,
        "shp_ring_warnings": 0,
        "shp_conversion_errors": 0,
        "failed_shapefiles": [],
    }


def safe_filename(name: str) -> str:
    decoded = unquote(unquote(name))
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", decoded).strip("_")


def bbox_intersects_tonga(bbox) -> bool:
    if not bbox or len(bbox) < 4:
        return True
    xmin, ymin, xmax, ymax = bbox[0], bbox[1], bbox[2], bbox[3]
    return not (xmax < MIN_LON or xmin > MAX_LON or ymax < MIN_LAT or ymin > MAX_LAT)


def coords_in_tonga_bbox(coords) -> bool:
    if not coords:
        return False
    if isinstance(coords[0], (int, float)):
        lon, lat = coords[0], coords[1]
        return (MIN_LON <= lon <= MAX_LON) and (MIN_LAT <= lat <= MAX_LAT)
    return any(coords_in_tonga_bbox(c) for c in coords)


def is_tonga_specific_layer(short_name: str) -> bool:
    low = short_name.lower()
    return low.startswith("to_") or any(tok in low for tok in TONGA_TOKENS)


def is_candidate_wfs_layer(lyr_name: str) -> bool:
    if ":" not in lyr_name:
        return False
    short = lyr_name.split(":", 1)[1].lower()
    if short.startswith(OTHER_COUNTRY_PREFIXES):
        return False
    if is_tonga_specific_layer(short):
        return True
    if any(t in short for t in APP_JS_LAYERS):
        return True
    if any(kw in short for kw in SEARCH_KEYWORDS):
        return True
    return False


def wait_for_cloudflare_clear(page, url: str, max_wait_sec: int = 45) -> bool:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:
        print(f"  [WARN] Navigation issue for {url}: {exc}")
        return False

    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        try:
            title = page.title().lower()
            body_start = page.evaluate(
                "() => (document.body ? document.body.innerText.slice(0, 300) : '')"
            ).lower()
            if (
                "just a moment" not in title
                and "checking your browser" not in body_start
                and "attention required" not in title
            ):
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
        page.wait_for_timeout(1200)
    return False


def browser_same_origin_fetch(page, url: str) -> tuple[int, str]:
    """Execute fetch() inside the authenticated browser page so Cloudflare TLS + cookies match."""
    try:
        res = page.evaluate(
            """async (targetUrl) => {
                try {
                    const resp = await fetch(targetUrl, { credentials: 'include' });
                    const text = await resp.text();
                    return { status: resp.status, text: text };
                } catch (e) {
                    return { status: 0, text: String(e) };
                }
            }""",
            url,
        )
        return res.get("status", 0), res.get("text", "")
    except Exception as exc:
        return 0, str(exc)


def harvest_geonode_wfs_via_browser(stats: dict):
    """Harvest Tonga & matching marine vector layers from geonode.pacificdata.org via in-browser WFS."""
    if not HAS_PLAYWRIGHT:
        print("  [WARN] Playwright not installed; skipping geonode.pacificdata.org WFS harvest.")
        return

    print("\n=== 1. Harvesting Pacific Data Hub GeoServer (In-Browser WFS + API v2) ===")
    print("    (Click the Cloudflare checkbox if it appears in the Chromium window.)")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = browser.new_context()
        page = context.new_page()

        try:
            if not wait_for_cloudflare_clear(page, "https://geonode.pacificdata.org/", max_wait_sec=45):
                print("  [WARN] Timed out waiting for Cloudflare on geonode.pacificdata.org")
                return

            ows_endpoint = "https://geonode.pacificdata.org/geoserver/ows"
            caps_url = f"{ows_endpoint}?service=WFS&version=1.0.0&request=GetCapabilities"

            candidate_layers = set()

            # 1A. Collect candidate layer names from WFS 1.0.0 GetCapabilities
            status, caps_xml = browser_same_origin_fetch(page, caps_url)
            if status == 403:
                stats["errors_403"] += 1
                stats["forbidden_urls"].append(caps_url)
                print("  [HTTP 403] GeoServer WFS GetCapabilities blocked.")
            elif status == 200 and "FeatureType" in caps_xml:
                raw_names = re.findall(r"<(?:wfs:)?Name>([^<]+)</(?:wfs:)?Name>", caps_xml)
                all_wfs = sorted({n.strip() for n in raw_names if ":" in n})
                print(f"  Found {len(all_wfs)} total WFS layers on geonode.pacificdata.org")
                for lyr in all_wfs:
                    if is_candidate_wfs_layer(lyr):
                        candidate_layers.add(lyr)
            else:
                print(f"  [HTTP {status}] Unexpected GetCapabilities response ({len(caps_xml)} chars).")

            # 1B. Also query GeoNode API v2 JSON for all Tonga vector datasets (85 records)
            api_urls = [
                "https://geonode.pacificdata.org/api/v2/datasets/?filter{title.icontains}=tonga&page_size=100&format=json",
                "https://geonode.pacificdata.org/api/v2/datasets/?filter{title.icontains}=marine&page_size=100&format=json",
            ]
            for api_url in api_urls:
                st, body = browser_same_origin_fetch(page, api_url)
                if st == 200 and body.strip().startswith("{"):
                    try:
                        data = json.loads(body)
                        datasets = data.get("datasets") or data.get("objects") or []
                        for ds in datasets:
                            alt = (ds.get("alternate") or "").strip()
                            subtype = (ds.get("subtype") or "").lower()
                            if alt and ":" in alt and subtype != "raster":
                                short = alt.split(":", 1)[1].lower()
                                if not short.startswith(OTHER_COUNTRY_PREFIXES):
                                    candidate_layers.add(alt)
                    except Exception:
                        pass

            sorted_targets = sorted(candidate_layers)
            print(f"  Matched {len(sorted_targets)} Tonga/marine vector layers to export as GeoJSON...")

            WFS_DIR.mkdir(parents=True, exist_ok=True)
            for lyr in sorted_targets:
                out_file = WFS_DIR / f"{safe_filename(lyr)}.geojson"
                if out_file.exists() and out_file.stat().st_size > 0:
                    stats["wfs_skipped_exists"] += 1
                    continue

                short_name = lyr.split(":", 1)[1]
                # Download Tonga-specific layers in full; clip regional/global layers to Tonga's bbox
                bbox_param = "" if is_tonga_specific_layer(short_name) else f"&bbox={TONGA_BBOX_100}"
                wfs_url = (
                    f"{ows_endpoint}?service=WFS&version=1.0.0&request=GetFeature"
                    f"&typeName={lyr}&outputFormat=application/json{bbox_param}"
                )
                st, body_text = browser_same_origin_fetch(page, wfs_url)
                if st == 403:
                    stats["errors_403"] += 1
                    stats["forbidden_urls"].append(wfs_url)
                elif st == 200 and body_text.strip().startswith("{"):
                    try:
                        gj = json.loads(body_text)
                        feats = gj.get("features", [])
                        if feats:
                            out_file.write_text(body_text, encoding="utf-8")
                            print(f"  [OK] WFS saved {out_file.name} ({len(feats)} features)")
                            stats["wfs_downloaded_ok"] += 1
                        else:
                            stats["wfs_skipped_empty"] += 1
                    except Exception:
                        stats["errors_other"] += 1
                else:
                    stats["errors_other"] += 1
                time.sleep(0.2)
        finally:
            browser.close()


def _transform_coords(coords, transformer):
    if not coords:
        return coords
    if isinstance(coords[0], (int, float)):
        lon, lat = transformer.transform(coords[0], coords[1])
        return [lon, lat] + list(coords[2:])
    return [_transform_coords(c, transformer) for c in coords]


def read_shapefile_with_encoding_fallback(shp_path: Path):
    """Open a shapefile trying UTF-8 strict, Windows-1252 strict, then permissive 'replace'."""
    attempts = [
        ("utf-8", "strict"),
        ("cp1252", "strict"),
        ("utf-8", "replace"),
        ("cp1252", "replace"),
    ]
    last_err = None
    for enc, err_mode in attempts:
        reader = None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                try:
                    reader = shapefile.Reader(str(shp_path), encoding=enc, encodingErrors=err_mode)
                except TypeError:
                    reader = shapefile.Reader(str(shp_path), encoding=enc)
                _ = reader.records()
            return reader
        except Exception as exc:
            last_err = exc
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass
            continue
    raise last_err


class _ShapefileLogCounter(logging.Handler):
    def __init__(self):
        super().__init__()
        self.count = 0

    def emit(self, record):
        if record.levelno >= logging.WARNING:
            self.count += 1


def sync_and_convert_for_openspace(stats: dict):
    """Copy all WFS/extracted GeoJSONs and convert any remaining shapefiles into openspace_ready_geojson."""
    print("\n=== 2. Syncing GeoJSONs & Checking Shapefiles for OpenSpace ===")
    OPENSPACE_DIR.mkdir(parents=True, exist_ok=True)
    extract_root = OUT_DIR / "_extracted_shp"

    shp_logger = logging.getLogger("shapefile")
    orig_level = shp_logger.level
    orig_propagate = shp_logger.propagate
    log_counter = _ShapefileLogCounter()
    shp_logger.addHandler(log_counter)
    shp_logger.setLevel(logging.WARNING)
    shp_logger.propagate = False

    try:
        for zpath in list(PORTAL_DIR.rglob("*.zip")):
            if any(tok in safe_filename(zpath.name).lower() for tok in ["add_a_", "create_a_", "jpgs-", "png_transparent", "svg_vector"]):
                continue
            target_dir = extract_root / safe_filename(zpath.stem)
            if not target_dir.exists():
                try:
                    with zipfile.ZipFile(zpath, "r") as zf:
                        zf.extractall(target_dir)
                except zipfile.BadZipFile:
                    continue

        for gj in OUT_DIR.rglob("*.geojson"):
            if gj.parent != OPENSPACE_DIR and gj.stat().st_size > 0:
                dest_gj = OPENSPACE_DIR / safe_filename(gj.name)
                if not dest_gj.exists():
                    shutil.copy2(gj, dest_gj)
                    stats["geojson_copied"] += 1

        shp_files = sorted(extract_root.rglob("*.shp"))
        for shp in shp_files:
            out_gj = OPENSPACE_DIR / f"{safe_filename(shp.stem)}.geojson"
            if out_gj.exists() and out_gj.stat().st_size > 0:
                stats["shp_skipped_exists"] += 1
                continue

            try:
                reader = read_shapefile_with_encoding_fallback(shp)
                file_ring_warnings = 0
                with reader:
                    prj_file = shp.with_suffix(".prj")
                    transformer = None
                    if prj_file.exists() and HAS_PYPROJ:
                        prj_wkt = prj_file.read_text(encoding="utf-8", errors="ignore").strip()
                        if prj_wkt.startswith("PROJCS"):
                            src_crs = CRS.from_wkt(prj_wkt)
                            transformer = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True)

                    field_names = [f[0] for f in reader.fields[1:]]
                    features = []
                    for shape_rec in reader.iterShapeRecords():
                        shp_obj = shape_rec.shape
                        if shp_obj.shapeType == shapefile.NULL:
                            continue

                        if transformer is None and hasattr(shp_obj, "bbox"):
                            if not bbox_intersects_tonga(shp_obj.bbox):
                                continue

                        with warnings.catch_warnings(record=True) as caught:
                            warnings.simplefilter("always")
                            geom = shp_obj.__geo_interface__
                            file_ring_warnings += len(caught)

                        if transformer is not None and geom.get("coordinates"):
                            geom["coordinates"] = _transform_coords(geom["coordinates"], transformer)
                            if not coords_in_tonga_bbox(geom["coordinates"]):
                                continue

                        props = dict(zip(field_names, shape_rec.record))
                        features.append({
                            "type": "Feature",
                            "properties": props,
                            "geometry": geom,
                        })

                stats["shp_ring_warnings"] += file_ring_warnings

                if not features:
                    stats["shp_skipped_empty"] += 1
                    continue

                fc = {"type": "FeatureCollection", "features": features}
                out_gj.write_text(json.dumps(fc, default=str), encoding="utf-8")
                stats["shp_converted_ok"] += 1
                print(f"  [CONVERTED] {shp.name} -> {out_gj.name} ({len(features)} features)")
            except Exception as exc:
                stats["shp_conversion_errors"] += 1
                stats["failed_shapefiles"].append(f"{shp.name}: {exc}")
    finally:
        stats["shp_ring_warnings"] += log_counter.count
        shp_logger.removeHandler(log_counter)
        shp_logger.setLevel(orig_level)
        shp_logger.propagate = orig_propagate


def print_summary(stats: dict):
    ready_files = sorted(OPENSPACE_DIR.glob("*.geojson"))
    print("\n" + "=" * 64)
    print("  TONGA MARINE ATLAS DOWNLOAD & CONVERSION SUMMARY")
    print("=" * 64)
    print("  [GeoNode WFS Downloads]")
    print(f"    Newly downloaded WFS layers  : {stats['wfs_downloaded_ok']}")
    print(f"    Skipped (already on disk)    : {stats['wfs_skipped_exists']}")
    print(f"    Skipped (0 features in bbox) : {stats['wfs_skipped_empty']}")
    print(f"    HTTP 403 Forbidden errors    : {stats['errors_403']}")
    print(f"    Other network/HTTP errors    : {stats['errors_other']}")
    print("  [OpenSpace GeoJSON Sync & Shapefile Conversion]")
    print(f"    New GeoJSONs copied to ready : {stats['geojson_copied']}")
    print(f"    Shapefiles converted OK      : {stats['shp_converted_ok']}")
    print(f"    Shapefiles skipped (exists)  : {stats['shp_skipped_exists']}")
    print(f"    Shapefiles skipped (empty)   : {stats['shp_skipped_empty']}")
    print(f"    Shapefile conversion errors  : {stats['shp_conversion_errors']}")
    print("-" * 64)
    print(f"  TOTAL GEOJSON LAYERS READY FOR OPENSPACE: {len(ready_files)}")
    print(f"  Output folder: {OPENSPACE_DIR.resolve()}")
    print("=" * 64)

    if stats["forbidden_urls"]:
        print("\n  URLs returning HTTP 403 Forbidden:")
        for u in stats["forbidden_urls"]:
            print(f"    - {u}")

    if stats["failed_shapefiles"]:
        print("\n  Shapefiles that failed conversion:")
        for item in stats["failed_shapefiles"]:
            print(f"    - {item}")


if __name__ == "__main__":
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    run_stats = new_stats()
    harvest_geonode_wfs_via_browser(run_stats)
    sync_and_convert_for_openspace(run_stats)
    print_summary(run_stats)