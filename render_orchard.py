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
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "osm-orchard-render/0.1 (https://github.com/; contact: local script)"
TILE_SIZE = 256


# ---------------------------------------------------------------------------
# Overpass
# ---------------------------------------------------------------------------

def fetch_way(way_id: int) -> list[tuple[float, float]]:
    query = f"""
    [out:json][timeout:60];
    way({way_id});
    out geom;
    """
    r = requests.post(OVERPASS_URL, data={"data": query},
                      headers={"User-Agent": USER_AGENT}, timeout=120)
    r.raise_for_status()
    for el in r.json().get("elements", []):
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
    r = requests.post(OVERPASS_URL, data={"data": query},
                      headers={"User-Agent": USER_AGENT}, timeout=120)
    r.raise_for_status()
    return [el for el in r.json().get("elements", []) if el["type"] == "node"]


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

def fetch_tile(session: requests.Session, z: int, x: int, y: int,
               cache_dir: Path) -> Image.Image:
    cache = cache_dir / f"{z}_{x}_{y}.png"
    if cache.exists():
        return Image.open(cache).convert("RGBA")
    url = TILE_URL.format(z=z, x=x, y=y)
    for attempt in range(3):
        resp = session.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
        if resp.status_code == 200:
            cache.write_bytes(resp.content)
            return Image.open(io.BytesIO(resp.content)).convert("RGBA")
        time.sleep(1 + attempt)
    resp.raise_for_status()
    raise RuntimeError(f"tile fetch failed {z}/{x}/{y}")


def build_base_map(center_px: tuple[float, float], zoom: int,
                   width: int, height: int, cache_dir: Path) -> Image.Image:
    """Stitch OSM tiles into an image of `width` x `height` centered on `center_px`."""
    cx, cy = center_px
    # Top-left pixel of canvas in global pixel coords.
    left = cx - width / 2
    top = cy - height / 2
    tile_x0 = int(math.floor(left / TILE_SIZE))
    tile_y0 = int(math.floor(top / TILE_SIZE))
    tile_x1 = int(math.floor((left + width) / TILE_SIZE))
    tile_y1 = int(math.floor((top + height) / TILE_SIZE))

    canvas = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    session = requests.Session()
    n_max = 2 ** zoom
    for tx in range(tile_x0, tile_x1 + 1):
        for ty in range(tile_y0, tile_y1 + 1):
            if ty < 0 or ty >= n_max:
                continue
            txn = tx % n_max
            try:
                tile = fetch_tile(session, zoom, txn, ty, cache_dir)
            except Exception as e:
                print(f"warn: tile {zoom}/{txn}/{ty} failed: {e}", file=sys.stderr)
                continue
            px = int(tx * TILE_SIZE - left)
            py = int(ty * TILE_SIZE - top)
            canvas.paste(tile, (px, py), tile)
    return canvas


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

@dataclass
class Projector:
    """Project (lat, lon) to canvas pixel coords."""
    zoom: int
    canvas_left_px: float
    canvas_top_px: float

    def project(self, lat: float, lon: float) -> tuple[float, float]:
        gx, gy = lonlat_to_pixel(lon, lat, self.zoom)
        return gx - self.canvas_left_px, gy - self.canvas_top_px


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
           cache_dir: Path) -> None:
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

    zoom = force_zoom if force_zoom is not None else choose_zoom(
        min_lat, max_lat, min_lon, max_lon, max_width, max_height)
    print(f"  zoom: {zoom}", file=sys.stderr)

    # Compute canvas size that just fits the (padded) bbox at this zoom.
    x0, y0 = lonlat_to_pixel(min_lon, max_lat, zoom)
    x1, y1 = lonlat_to_pixel(max_lon, min_lat, zoom)
    width = min(max_width, max(64, int(math.ceil(x1 - x0))))
    height = min(max_height, max(64, int(math.ceil(y1 - y0))))
    print(f"  canvas: {width}x{height}", file=sys.stderr)

    center_px = ((x0 + x1) / 2, (y0 + y1) / 2)
    canvas_left = center_px[0] - width / 2
    canvas_top = center_px[1] - height / 2

    cache_dir.mkdir(parents=True, exist_ok=True)
    print("Fetching OSM tiles…", file=sys.stderr)
    base = build_base_map(center_px, zoom, width, height, cache_dir)
    proj = Projector(zoom=zoom, canvas_left_px=canvas_left, canvas_top_px=canvas_top)

    draw = ImageDraw.Draw(base, "RGBA")

    # Orchard polygon: fill on a transparent layer then alpha-composite.
    if len(polygon) >= 2:
        pts = [proj.project(lat, lon) for lat, lon in polygon]
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).polygon(pts, fill=(255, 215, 120, 60))
        base.alpha_composite(overlay)
        draw = ImageDraw.Draw(base, "RGBA")
        draw.line(pts + [pts[0]], fill=(180, 110, 0, 255), width=4)

    # Trees + labels.
    font = load_font(18)
    marker_r = 6
    placed_rects: list[tuple[int, int, int, int]] = []
    skipped = 0
    labeled = 0

    # Sort so labels closer to bbox center get priority (gives a calmer result).
    cx_lat = (min_lat + max_lat) / 2
    cx_lon = (min_lon + max_lon) / 2
    trees_sorted = sorted(trees, key=lambda t: (t["lat"] - cx_lat) ** 2 + (t["lon"] - cx_lon) ** 2)

    for tree in trees_sorted:
        x, y = proj.project(tree["lat"], tree["lon"])
        inside = tree.get("_inside", True)
        fill = (40, 120, 40, 230) if inside else (110, 150, 110, 220)
        draw.ellipse(
            (x - marker_r, y - marker_r, x + marker_r, y + marker_r),
            fill=fill,
            outline=(255, 255, 255, 255),
            width=2,
        )
        label = tree_label(tree.get("tags") or {})
        if not label:
            continue
        # Measure text.
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        # Try several offsets; pick the first that doesn't collide and is on-canvas.
        offsets = [
            (marker_r + 4, -th // 2),
            (-(marker_r + 4) - tw, -th // 2),
            (-(tw // 2), marker_r + 4),
            (-(tw // 2), -(marker_r + 4) - th),
        ]
        placed = False
        for ox, oy in offsets:
            tx = int(x + ox)
            ty = int(y + oy)
            rect = (tx - 2, ty - 2, tx + tw + 2, ty + th + 2)
            if rect[0] < 0 or rect[1] < 0 or rect[2] > base.size[0] or rect[3] > base.size[1]:
                continue
            if rect_overlaps(rect, placed_rects):
                continue
            # White halo box for legibility.
            halo = Image.new("RGBA", base.size, (0, 0, 0, 0))
            ImageDraw.Draw(halo).rectangle(rect, fill=(255, 255, 255, 200))
            base.alpha_composite(halo)
            draw = ImageDraw.Draw(base, "RGBA")
            draw.text((tx, ty), label, fill=(20, 20, 20, 255), font=font)
            placed_rects.append(rect)
            placed = True
            labeled += 1
            break
        if not placed:
            skipped += 1

    # Title / attribution strip.
    title_font = load_font(22)
    attrib_font = load_font(14)
    title = (f"OSM way {way_id} — {n_inside} trees inside, {n_outside} outside "
             f"({labeled} labeled, {skipped} unplaced)")
    tb = draw.textbbox((0, 0), title, font=title_font)
    pad = 8
    strip = Image.new("RGBA", (tb[2] - tb[0] + pad * 2, tb[3] - tb[1] + pad * 2),
                      (255, 255, 255, 220))
    base.alpha_composite(strip, (10, 10))
    draw = ImageDraw.Draw(base, "RGBA")
    draw.text((10 + pad, 10 + pad), title, fill=(20, 20, 20, 255), font=title_font)

    attrib = "© OpenStreetMap contributors"
    ab = draw.textbbox((0, 0), attrib, font=attrib_font)
    aw = ab[2] - ab[0]
    ah = ab[3] - ab[1]
    a_strip = Image.new("RGBA", (aw + 12, ah + 8), (255, 255, 255, 220))
    base.alpha_composite(a_strip, (base.size[0] - aw - 22, base.size[1] - ah - 18))
    draw = ImageDraw.Draw(base, "RGBA")
    draw.text((base.size[0] - aw - 16, base.size[1] - ah - 14),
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
    args = p.parse_args(argv)
    render(args.way_id, args.output, args.width, args.height,
           args.padding, args.zoom, args.cache_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
