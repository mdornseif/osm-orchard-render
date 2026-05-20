#!/usr/bin/env python3
"""Render a PNG map of an OSM area (e.g. an orchard) with all trees inside it labeled.

Usage:
    python render_orchard.py <way_id> [--output map.png] [--width 2400] [--height 2400]
                                       [--padding 0.08] [--tile-zoom auto]

The area is identified by an OSM way id (closed way / area). Tree labels prefer the
most specific taxonomic tag available (taxon > species > genus); if a `loc_name` tag
is set, it is appended as `#loc_name`.
"""

from __future__ import annotations

import argparse
import io
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import requests
from PIL import Image, ImageDraw, ImageFont

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
USER_AGENT = "osm-orchard-render/0.1 (https://github.com/; contact: local script)"
TILE_SIZE = 256

# Basemap providers. "xyz" basemaps are stitched from /z/x/y tiles; "wms" basemaps
# fetch one GetMap image for the whole bbox at the requested pixel resolution.
BASEMAPS: dict[str, dict] = {
    "osm": {
        "type": "xyz",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "ext": "png",
        "max_zoom": 19,
        "attribution": "© OpenStreetMap contributors",
    },
    "nrw-dop": {
        # Digitale Orthophotos NRW via WMS (max 5000x5000 per GetMap).
        "type": "wms",
        "url": "https://www.wms.nrw.de/geobasis/wms_nw_dop",
        "layers": "nw_dop_rgb",
        "format": "image/jpeg",
        "ext": "jpg",
        "max_zoom": 22,
        "max_pixels": 5000,
        "attribution": "Luftbild: © Geobasis NRW (dl-de/by-2-0)",
    },
    "nrw-vdop": {
        # Vorläufige Orthophotos NRW (newest available imagery).
        "type": "wms",
        "url": "https://www.wms.nrw.de/geobasis/wms_nw_vdop",
        "layers": "nw_vdop_rgb",
        "format": "image/jpeg",
        "ext": "jpg",
        "max_zoom": 22,
        "max_pixels": 5000,
        "attribution": "Luftbild (vDOP): © Geobasis NRW (dl-de/by-2-0)",
    },
}


# ---------------------------------------------------------------------------
# Overpass
# ---------------------------------------------------------------------------

def overpass_post(query: str, retries: int = 4) -> dict:
    """POST to Overpass with exponential-backoff retry on transient errors."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            r = requests.post(OVERPASS_URL, data={"data": query},
                              headers={"User-Agent": USER_AGENT}, timeout=180)
            if r.status_code in (429, 502, 503, 504):
                raise requests.HTTPError(f"{r.status_code} from Overpass")
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            wait = 4 * (2 ** attempt)
            print(f"  Overpass attempt {attempt + 1} failed ({exc}); "
                  f"retrying in {wait}s…", file=sys.stderr)
            time.sleep(wait)
    raise SystemExit(f"Overpass failed after {retries} attempts: {last_exc}")


def fetch_way(way_id: int) -> list[tuple[float, float]]:
    query = f"""
    [out:json][timeout:60];
    way({way_id});
    out geom;
    """
    data = overpass_post(query)
    for el in data.get("elements", []):
        if el["type"] == "way" and el["id"] == way_id:
            return [(p["lat"], p["lon"]) for p in el.get("geometry", [])]
    raise SystemExit(f"Way {way_id} returned no geometry from Overpass.")


def fetch_trees_in_bbox(min_lat: float, min_lon: float,
                        max_lat: float, max_lon: float) -> list[dict]:
    query = f"""
    [out:json][timeout:60];
    node[natural=tree]({min_lat},{min_lon},{max_lat},{max_lon});
    out body;
    """
    data = overpass_post(query)
    return [el for el in data.get("elements", []) if el["type"] == "node"]


def point_in_polygon(lat: float, lon: float,
                     polygon: list[tuple[float, float]]) -> bool:
    """Standard ray-casting test. Polygon is [(lat, lon), ...]."""
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        lat_i, lon_i = polygon[i]
        lat_j, lon_j = polygon[j]
        if ((lat_i > lat) != (lat_j > lat)):
            x_intersect = (lon_j - lon_i) * (lat - lat_i) / (lat_j - lat_i + 1e-18) + lon_i
            if lon < x_intersect:
                inside = not inside
        j = i
    return inside


def tree_label(tags: dict) -> str | None:
    """Render only the loc_name (the tree's number within the orchard)."""
    loc_name = tags.get("loc_name")
    return loc_name if loc_name else None


# ---------------------------------------------------------------------------
# Web Mercator tile math
# ---------------------------------------------------------------------------

def lonlat_to_pixel(lon: float, lat: float, zoom: int) -> tuple[float, float]:
    """Convert lon/lat to global pixel coordinates at the given zoom."""
    n = TILE_SIZE * (2 ** zoom)
    x = (lon + 180.0) / 360.0 * n
    sinlat = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + sinlat) / (1 - sinlat)) / (4 * math.pi)) * n
    return x, y


def choose_zoom(min_lat: float, max_lat: float, min_lon: float, max_lon: float,
                width: int, height: int, max_zoom: int = 19) -> int:
    """Pick the highest zoom level where the bbox still fits in width x height."""
    for z in range(max_zoom, 0, -1):
        x0, y0 = lonlat_to_pixel(min_lon, max_lat, z)
        x1, y1 = lonlat_to_pixel(max_lon, min_lat, z)
        if (x1 - x0) <= width and (y1 - y0) <= height:
            return z
    return 1


# ---------------------------------------------------------------------------
# Tile fetching
# ---------------------------------------------------------------------------

def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    """EPSG:4326 → EPSG:3857 (meters)."""
    R = 6378137.0
    x = math.radians(lon) * R
    y = math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * R
    return x, y


def fetch_wms(basemap: dict, min_lat: float, min_lon: float,
              max_lat: float, max_lon: float, width: int, height: int,
              cache_dir: Path) -> Image.Image:
    """Single WMS GetMap request returning an RGBA image of (width, height)."""
    cache_key = f"wms_{min_lat:.6f}_{min_lon:.6f}_{max_lat:.6f}_{max_lon:.6f}_{width}x{height}.{basemap['ext']}"
    cache = cache_dir / cache_key
    if cache.exists():
        return Image.open(cache).convert("RGBA")
    minx, miny = lonlat_to_mercator(min_lon, min_lat)
    maxx, maxy = lonlat_to_mercator(max_lon, max_lat)
    params = {
        "service": "WMS",
        "request": "GetMap",
        "version": "1.3.0",
        "layers": basemap["layers"],
        "styles": "",
        "format": basemap["format"],
        "transparent": "false",
        "crs": "EPSG:3857",
        # WMS 1.3.0 projected-CRS axis order is X,Y.
        "bbox": f"{minx},{miny},{maxx},{maxy}",
        "width": str(width),
        "height": str(height),
    }
    for attempt in range(3):
        resp = requests.get(basemap["url"], params=params,
                            headers={"User-Agent": USER_AGENT}, timeout=120)
        if resp.status_code == 200 and resp.headers.get("Content-Type", "").startswith("image/"):
            cache.write_bytes(resp.content)
            return Image.open(io.BytesIO(resp.content)).convert("RGBA")
        time.sleep(2 + attempt * 2)
    raise SystemExit(
        f"WMS GetMap failed: status={resp.status_code} "
        f"content-type={resp.headers.get('Content-Type')} body={resp.text[:300]}"
    )


def fetch_tile(session: requests.Session, basemap: dict, z: int, x: int, y: int,
               cache_dir: Path) -> Image.Image:
    ext = basemap["ext"]
    cache = cache_dir / f"{z}_{x}_{y}.{ext}"
    if cache.exists():
        return Image.open(cache).convert("RGBA")
    url = basemap["url"].format(z=z, x=x, y=y)
    for attempt in range(3):
        resp = session.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
        if resp.status_code == 200:
            cache.write_bytes(resp.content)
            return Image.open(io.BytesIO(resp.content)).convert("RGBA")
        time.sleep(1 + attempt)
    resp.raise_for_status()
    raise RuntimeError(f"tile fetch failed {z}/{x}/{y}")


def build_base_map(center_px: tuple[float, float], zoom: int,
                   tile_w: int, tile_h: int, scale: int,
                   basemap: dict, cache_dir: Path) -> Image.Image:
    """Stitch OSM tiles into an image sized (tile_w*scale, tile_h*scale).

    `center_px`, `tile_w`, `tile_h` are in *tile-pixel* coordinates at `zoom`.
    The output canvas is `scale`x larger; each tile is resampled up to
    `TILE_SIZE * scale` so the overall scene matches lat/lon at higher DPI.
    """
    cx, cy = center_px
    left = cx - tile_w / 2
    top = cy - tile_h / 2
    tile_x0 = int(math.floor(left / TILE_SIZE))
    tile_y0 = int(math.floor(top / TILE_SIZE))
    tile_x1 = int(math.floor((left + tile_w) / TILE_SIZE))
    tile_y1 = int(math.floor((top + tile_h) / TILE_SIZE))

    out_w = tile_w * scale
    out_h = tile_h * scale
    canvas = Image.new("RGBA", (out_w, out_h), (255, 255, 255, 255))
    session = requests.Session()
    n_max = 2 ** zoom
    eff_tile = TILE_SIZE * scale
    for tx in range(tile_x0, tile_x1 + 1):
        for ty in range(tile_y0, tile_y1 + 1):
            if ty < 0 or ty >= n_max:
                continue
            txn = tx % n_max
            try:
                tile = fetch_tile(session, basemap, zoom, txn, ty, cache_dir)
            except Exception as e:
                print(f"warn: tile {zoom}/{txn}/{ty} failed: {e}", file=sys.stderr)
                continue
            if scale != 1:
                tile = tile.resize((eff_tile, eff_tile), Image.LANCZOS)
            px = int((tx * TILE_SIZE - left) * scale)
            py = int((ty * TILE_SIZE - top) * scale)
            canvas.paste(tile, (px, py), tile)
    return canvas


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

@dataclass
class Projector:
    """Project (lat, lon) to canvas pixel coords (with scale factor)."""
    zoom: int
    canvas_left_px: float
    canvas_top_px: float
    scale: int = 1

    def project(self, lat: float, lon: float) -> tuple[float, float]:
        gx, gy = lonlat_to_pixel(lon, lat, self.zoom)
        return (gx - self.canvas_left_px) * self.scale, (gy - self.canvas_top_px) * self.scale


def load_font(size: int) -> ImageFont.FreeTypeFont:
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in candidates:
        if Path(c).exists():
            try:
                return ImageFont.truetype(c, size)
            except OSError:
                continue
    return ImageFont.load_default()


def draw_polygon(draw: ImageDraw.ImageDraw, polygon: list[tuple[float, float]],
                 proj: Projector) -> None:
    if len(polygon) < 2:
        return
    pts = [proj.project(lat, lon) for lat, lon in polygon]
    # Soft fill + crisp outline.
    fill = Image.new("RGBA", draw.im.size, (0, 0, 0, 0))
    ImageDraw.Draw(fill).polygon(pts, fill=(255, 220, 120, 55))
    draw._image.alpha_composite(fill) if hasattr(draw, "_image") else None
    draw.line(pts + [pts[0]], fill=(180, 110, 0, 255), width=4)


def rect_overlaps(a: tuple[int, int, int, int],
                  placed: list[tuple[int, int, int, int]]) -> bool:
    ax0, ay0, ax1, ay1 = a
    for bx0, by0, bx1, by1 in placed:
        if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
            return True
    return False


def render(way_id: int, output: Path, max_width: int, max_height: int,
           padding_frac: float, force_zoom: int | None,
           cache_dir: Path, scale: int, basemap_key: str) -> None:
    if basemap_key not in BASEMAPS:
        raise SystemExit(f"unknown basemap '{basemap_key}'; choose from "
                         f"{', '.join(BASEMAPS)}")
    basemap = BASEMAPS[basemap_key]
    is_aerial = basemap_key != "osm"
    print(f"Fetching way {way_id} from Overpass…", file=sys.stderr)
    polygon = fetch_way(way_id)
    print(f"  polygon: {len(polygon)} vertices", file=sys.stderr)

    # Fit canvas to the orchard polygon's padded bbox.
    lats = [p[0] for p in polygon]
    lons = [p[1] for p in polygon]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)

    dlat = (max_lat - min_lat) or 1e-5
    dlon = (max_lon - min_lon) or 1e-5
    min_lat -= dlat * padding_frac
    max_lat += dlat * padding_frac
    min_lon -= dlon * padding_frac
    max_lon += dlon * padding_frac

    print(f"Fetching trees in bbox…", file=sys.stderr)
    all_trees = fetch_trees_in_bbox(min_lat, min_lon, max_lat, max_lon)
    for t in all_trees:
        t["_inside"] = point_in_polygon(t["lat"], t["lon"], polygon)
    n_inside = sum(1 for t in all_trees if t["_inside"])
    n_outside = len(all_trees) - n_inside
    print(f"  trees: {n_inside} inside, {n_outside} outside", file=sys.stderr)
    trees = all_trees

    # Choose zoom against the *tile-pixel* budget (max canvas / scale).
    budget_w = max(64, max_width // scale)
    budget_h = max(64, max_height // scale)
    max_z = basemap["max_zoom"]
    zoom = force_zoom if force_zoom is not None else choose_zoom(
        min_lat, max_lat, min_lon, max_lon, budget_w, budget_h, max_zoom=max_z)
    print(f"  basemap: {basemap_key}, zoom: {zoom}, scale: {scale}x",
          file=sys.stderr)

    # Tile-pixel bbox at chosen zoom.
    x0, y0 = lonlat_to_pixel(min_lon, max_lat, zoom)
    x1, y1 = lonlat_to_pixel(max_lon, min_lat, zoom)
    tile_w = max(64, int(math.ceil(x1 - x0)))
    tile_h = max(64, int(math.ceil(y1 - y0)))
    tile_w = min(tile_w, budget_w)
    tile_h = min(tile_h, budget_h)
    width = tile_w * scale
    height = tile_h * scale
    print(f"  canvas: {width}x{height} (tile-px {tile_w}x{tile_h})", file=sys.stderr)

    center_px = ((x0 + x1) / 2, (y0 + y1) / 2)
    canvas_left = center_px[0] - tile_w / 2
    canvas_top = center_px[1] - tile_h / 2

    # Per-basemap cache subdirectory so OSM and aerial tiles don't collide.
    bm_cache = cache_dir / basemap_key
    bm_cache.mkdir(parents=True, exist_ok=True)
    if basemap.get("type") == "wms":
        # Recompute bbox in lat/lon from the canvas extent (so the WMS extent
        # matches the projection used for overlays).
        bx0_lon = (canvas_left) / (TILE_SIZE * (2 ** zoom)) * 360.0 - 180.0
        bx1_lon = (canvas_left + tile_w) / (TILE_SIZE * (2 ** zoom)) * 360.0 - 180.0
        def _y_to_lat(py: float) -> float:
            n = TILE_SIZE * (2 ** zoom)
            t = math.pi - 2 * math.pi * py / n
            return math.degrees(math.atan(math.sinh(t)))
        by0_lat = _y_to_lat(canvas_top)         # top (max lat)
        by1_lat = _y_to_lat(canvas_top + tile_h) # bottom (min lat)
        wms_w = width
        wms_h = height
        max_px = basemap.get("max_pixels", 5000)
        if wms_w > max_px or wms_h > max_px:
            print(f"  WMS cap: clamping {wms_w}x{wms_h} → {min(wms_w, max_px)}x{min(wms_h, max_px)}",
                  file=sys.stderr)
            wms_w = min(wms_w, max_px)
            wms_h = min(wms_h, max_px)
        print(f"Fetching {basemap_key} via WMS ({wms_w}x{wms_h})…", file=sys.stderr)
        base = fetch_wms(basemap, by1_lat, bx0_lon, by0_lat, bx1_lon,
                        wms_w, wms_h, bm_cache)
        if base.size != (width, height):
            base = base.resize((width, height), Image.LANCZOS)
    else:
        print(f"Fetching {basemap_key} tiles…", file=sys.stderr)
        base = build_base_map(center_px, zoom, tile_w, tile_h, scale, basemap, bm_cache)
    proj = Projector(zoom=zoom, canvas_left_px=canvas_left,
                     canvas_top_px=canvas_top, scale=scale)

    draw = ImageDraw.Draw(base, "RGBA")

    # Orchard polygon: skip translucent fill on aerial (would muddy the image);
    # use a bright outline that contrasts with both OSM and aerial.
    if len(polygon) >= 2:
        pts = [proj.project(lat, lon) for lat, lon in polygon]
        if not is_aerial:
            overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
            ImageDraw.Draw(overlay).polygon(pts, fill=(255, 215, 120, 60))
            base.alpha_composite(overlay)
            draw = ImageDraw.Draw(base, "RGBA")
        outline = (255, 110, 0, 255) if is_aerial else (180, 110, 0, 255)
        draw.line(pts + [pts[0]], fill=outline, width=4 * scale)

    # Trees + labels. Sizes scale with the supersample factor.
    font = load_font(18 * scale)
    ref_font = load_font(12 * scale)
    marker_r = 6 * scale
    halo_alpha = 230 if is_aerial else 200
    placed_rects: list[tuple[int, int, int, int]] = []
    skipped = 0
    labeled = 0

    # Sort so labels closer to bbox center get priority (gives a calmer result).
    cx_lat = (min_lat + max_lat) / 2
    cx_lon = (min_lon + max_lon) / 2
    trees_sorted = sorted(trees, key=lambda t: (t["lat"] - cx_lat) ** 2 + (t["lon"] - cx_lon) ** 2)

    def place_text(text: str, x: float, y: float, font_, prefer_right: bool,
                   color: tuple[int, int, int, int]) -> bool:
        """Try to place `text` next to the marker at (x, y). Returns True if placed."""
        nonlocal draw
        bbox = draw.textbbox((0, 0), text, font=font_)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        gap = 4 * scale
        right_first = [
            (marker_r + gap, -th // 2),
            (-(marker_r + gap) - tw, -th // 2),
            (-(tw // 2), marker_r + gap),
            (-(tw // 2), -(marker_r + gap) - th),
        ]
        left_first = [right_first[1], right_first[0], right_first[2], right_first[3]]
        offsets = right_first if prefer_right else left_first
        for ox, oy in offsets:
            tx = int(x + ox)
            ty = int(y + oy)
            rect = (tx - 2, ty - 2, tx + tw + 2, ty + th + 2)
            if rect[0] < 0 or rect[1] < 0 or rect[2] > base.size[0] or rect[3] > base.size[1]:
                continue
            if rect_overlaps(rect, placed_rects):
                continue
            halo = Image.new("RGBA", base.size, (0, 0, 0, 0))
            ImageDraw.Draw(halo).rectangle(rect, fill=(255, 255, 255, halo_alpha))
            base.alpha_composite(halo)
            draw = ImageDraw.Draw(base, "RGBA")
            draw.text((tx, ty), text, fill=color, font=font_)
            placed_rects.append(rect)
            return True
        return False

    for tree in trees_sorted:
        x, y = proj.project(tree["lat"], tree["lon"])
        inside = tree.get("_inside", True)
        if is_aerial:
            fill = (255, 230, 0, 240) if inside else (200, 200, 200, 220)
        else:
            fill = (40, 120, 40, 230) if inside else (110, 150, 110, 220)
        draw.ellipse(
            (x - marker_r, y - marker_r, x + marker_r, y + marker_r),
            fill=fill,
            outline=(255, 255, 255, 255),
            width=2 * scale,
        )
        tags = tree.get("tags") or {}
        label = tree_label(tags)
        ref = tags.get("ref")
        if label:
            if place_text(label, x, y, font, prefer_right=True,
                          color=(20, 20, 20, 255)):
                labeled += 1
                # Try to put the ref on the opposite (left) side, smaller font.
                if ref:
                    place_text(ref, x, y, ref_font, prefer_right=False,
                               color=(80, 80, 80, 255))
            else:
                skipped += 1
        elif ref:
            # No loc_name but ref exists — show ref alone.
            if place_text(ref, x, y, ref_font, prefer_right=True,
                          color=(80, 80, 80, 255)):
                labeled += 1
            else:
                skipped += 1

    # Title / attribution strip (also scale-aware).
    title_font = load_font(22 * scale)
    attrib_font = load_font(14 * scale)
    title = (f"OSM way {way_id} — {n_inside} trees inside, {n_outside} outside "
             f"({labeled} labeled, {skipped} unplaced)")
    tb = draw.textbbox((0, 0), title, font=title_font)
    pad = 8 * scale
    margin = 10 * scale
    strip = Image.new("RGBA", (tb[2] - tb[0] + pad * 2, tb[3] - tb[1] + pad * 2),
                      (255, 255, 255, 220))
    base.alpha_composite(strip, (margin, margin))
    draw = ImageDraw.Draw(base, "RGBA")
    draw.text((margin + pad, margin + pad), title,
              fill=(20, 20, 20, 255), font=title_font)

    attrib = basemap["attribution"]
    if is_aerial:
        attrib += "  ·  Daten: © OpenStreetMap contributors"
    ab = draw.textbbox((0, 0), attrib, font=attrib_font)
    aw = ab[2] - ab[0]
    ah = ab[3] - ab[1]
    a_strip = Image.new("RGBA", (aw + 12 * scale, ah + 8 * scale), (255, 255, 255, 220))
    base.alpha_composite(a_strip,
                         (base.size[0] - aw - 22 * scale, base.size[1] - ah - 18 * scale))
    draw = ImageDraw.Draw(base, "RGBA")
    draw.text((base.size[0] - aw - 16 * scale, base.size[1] - ah - 14 * scale),
              attrib, fill=(20, 20, 20, 255), font=attrib_font)

    base.convert("RGB").save(output, "PNG", optimize=True)
    print(f"Wrote {output} ({labeled} labels placed, {skipped} skipped due to overlap)",
          file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("way_id", type=int, help="OSM way id of the area (e.g. 1373324442)")
    p.add_argument("--output", "-o", type=Path, default=Path("map.png"))
    p.add_argument("--width", type=int, default=4000,
                   help="max canvas width in pixels (canvas auto-fits the bbox)")
    p.add_argument("--height", type=int, default=4000,
                   help="max canvas height in pixels (canvas auto-fits the bbox)")
    p.add_argument("--padding", type=float, default=0.04,
                   help="bbox padding as fraction of bbox size (default 0.04)")
    p.add_argument("--zoom", type=int, default=None,
                   help="force tile zoom; default auto-fits the bbox")
    p.add_argument("--cache-dir", type=Path, default=Path(".tile_cache"))
    p.add_argument("--scale", type=int, default=2,
                   help="supersample factor for crisper labels/markers "
                        "(default 2; tiles are upscaled, vector overlays stay sharp)")
    p.add_argument("--basemap", choices=list(BASEMAPS), default="osm",
                   help="basemap source (default osm). "
                        "nrw-dop/nrw-vdop = NRW aerial imagery (NRW areas only)")
    args = p.parse_args(argv)
    if args.scale < 1:
        p.error("--scale must be >= 1")
    render(args.way_id, args.output, args.width, args.height,
           args.padding, args.zoom, args.cache_dir, args.scale, args.basemap)
    return 0


if __name__ == "__main__":
    sys.exit(main())
