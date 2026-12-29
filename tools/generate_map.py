#!/usr/bin/env python3
"""Generate the terrain map drawn behind the radar.

Reads the receiver coordinates from secrets.h, downloads elevation and water data for the
surrounding area, and writes map_data.h next to secrets.h. That file reveals your location,
so keep it outside the repository.

Only the Python standard library is needed. Run it on your computer:

    python3 tools/generate_map.py
"""

import argparse
import json
import math
import re
import struct
import sys
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "MiniRadar-ESP32"
TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
HEADERS = {"User-Agent": "MiniRadar-map-generator"}

# These values must match RADIUS_KM and RADAR_RADIUS in src/main.cpp
RADIUS_KM = 25
RADIUS_PX = 100
SIZE = 240

ZOOM = 10
TILE = 256
KM_PER_DEGREE = 111.195
MIN_RELIEF_M = 60  # Flatter areas are drawn with a single land color

WATER, LOW, HIGH = 0, 1, 2


def read_coordinates(path):
    text = path.read_text(encoding="utf-8")
    values = []
    for name in ("SECRET_MY_LAT", "SECRET_MY_LON"):
        match = re.search(rf"^\s*#define\s+{name}\s+\(?\s*([-+]?\d*\.?\d+)", text, re.M)
        if not match:
            sys.exit(f"{name} not found in {path}")
        values.append(float(match.group(1)))
    return values


def download(url, data=None, timeout=60):
    request = urllib.request.Request(url, data=data, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def decode_png(data):
    """Decode an 8-bit, non-interlaced RGB or RGBA PNG. Returns (width, channels, rows)."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG file")
    pos, packed, header = 8, b"", None
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            packed += body
        pos += length + 12
    width, height, depth, color, _, _, interlace = header
    if depth != 8 or color not in (2, 6) or interlace:
        raise ValueError("unsupported PNG format")

    channels = 3 if color == 2 else 4
    stride = width * channels
    raw = zlib.decompress(packed)
    rows, previous = [], bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        row = bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            left = row[i - channels] if i >= channels else 0
            up = previous[i]
            if kind == 1:
                row[i] = (row[i] + left) & 255
            elif kind == 2:
                row[i] = (row[i] + up) & 255
            elif kind == 3:
                row[i] = (row[i] + (left + up) // 2) & 255
            elif kind == 4:
                corner = previous[i - channels] if i >= channels else 0
                p = left + up - corner
                a, b, c = abs(p - left), abs(p - up), abs(p - corner)
                best = left if a <= b and a <= c else (up if b <= c else corner)
                row[i] = (row[i] + best) & 255
        rows.append(row)
        previous = row
    return width, channels, rows


class Projection:
    """Converts between coordinates and map pixels, with the same scale as the radar."""

    def __init__(self, lat, lon):
        self.lat, self.lon = lat, lon
        self.px_per_lat = KM_PER_DEGREE * RADIUS_PX / RADIUS_KM
        self.px_per_lon = self.px_per_lat * math.cos(math.radians(lat))

    def to_geo(self, x, y):
        return (self.lat - (y - SIZE / 2) / self.px_per_lat,
                self.lon + (x - SIZE / 2) / self.px_per_lon)

    def to_pixel(self, lat, lon):
        return (SIZE / 2 + (lon - self.lon) * self.px_per_lon,
                SIZE / 2 - (lat - self.lat) * self.px_per_lat)


def load_elevation(projection):
    scale = TILE * 2 ** ZOOM
    points = []
    for y in range(SIZE):
        for x in range(SIZE):
            lat, lon = projection.to_geo(x, y)
            merc = math.asinh(math.tan(math.radians(lat)))
            points.append((int((lon + 180) / 360 * scale) % scale,
                           int((1 - merc / math.pi) / 2 * scale)))

    keys = sorted({(px // TILE, py // TILE) for px, py in points})
    print(f"Downloading {len(keys)} elevation tiles...")

    def fetch(key):
        return key, decode_png(download(TILE_URL.format(z=ZOOM, x=key[0], y=key[1])))

    with ThreadPoolExecutor(4) as pool:
        tiles = dict(pool.map(fetch, keys))

    heights = []
    for px, py in points:
        _, channels, rows = tiles[(px // TILE, py // TILE)]
        i = (px % TILE) * channels
        r, g, b = rows[py % TILE][i:i + 3]
        heights.append(r * 256 + g + b / 256 - 32768)
    return heights


def load_water(projection):
    """Return (areas, rivers): lists of polylines in pixels grouped by map feature."""
    north, west = projection.to_geo(0, 0)
    south, east = projection.to_geo(SIZE, SIZE)
    query = (f"[out:json][timeout:50][bbox:{south:.4f},{west:.4f},{north:.4f},{east:.4f}];"
             '(way[natural=water];relation[natural=water];way[waterway=river];);out geom;')
    print("Downloading rivers and lakes...")
    data = json.loads(download(OVERPASS_URL, urllib.parse.urlencode({"data": query}).encode()))

    areas, rivers = [], []
    for item in data.get("elements", []):
        parts = item.get("members", []) if item["type"] == "relation" else [item]
        lines = [[projection.to_pixel(p["lat"], p["lon"]) for p in part["geometry"] if p]
                 for part in parts if part.get("geometry")]
        is_river = item.get("tags", {}).get("waterway") == "river"
        (rivers if is_river else areas).append(lines)
    return areas, rivers


def fill_area(grid, lines):
    """Fill with the even-odd rule, so islands (inner members) stay as land."""
    edges = [(a, b) for line in lines for a, b in zip(line, line[1:]) if a[1] != b[1]]
    if not edges:
        return
    top = max(0, math.floor(min(min(a[1], b[1]) for a, b in edges)))
    bottom = min(SIZE - 1, math.ceil(max(max(a[1], b[1]) for a, b in edges)))
    for y in range(top, bottom + 1):
        center = y + 0.5
        cuts = sorted(a[0] + (center - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
                      for a, b in edges if (a[1] <= center) != (b[1] <= center))
        for start, end in zip(cuts[::2], cuts[1::2]):
            for x in range(max(0, round(start)), min(SIZE, round(end))):
                grid[y * SIZE + x] = WATER


def draw_river(grid, lines):
    for line in lines:
        for (x0, y0), (x1, y1) in zip(line, line[1:]):
            if max(x0, x1) < 0 or min(x0, x1) > SIZE or max(y0, y1) < 0 or min(y0, y1) > SIZE:
                continue
            steps = max(1, math.ceil(max(abs(x1 - x0), abs(y1 - y0)) * 2))
            for i in range(steps + 1):
                x = int(x0 + (x1 - x0) * i / steps)
                y = int(y0 + (y1 - y0) * i / steps)
                for dx, dy in ((0, 0), (1, 0), (0, 1)):
                    if 0 <= x + dx < SIZE and 0 <= y + dy < SIZE:
                        grid[(y + dy) * SIZE + x + dx] = WATER


def classify(heights):
    land = sorted(h for h in heights if h > 0)
    if not land:
        return [WATER] * len(heights)
    threshold = land[int(len(land) * 0.6)]
    if land[int(len(land) * 0.95)] - land[int(len(land) * 0.05)] < MIN_RELIEF_M:
        threshold = math.inf
    return [WATER if h <= 0 else (HIGH if h > threshold else LOW) for h in heights]


def write_header(grid, path):
    packed = bytes(grid[i] << 6 | grid[i + 1] << 4 | grid[i + 2] << 2 | grid[i + 3]
                   for i in range(0, len(grid), 4))
    lines = [", ".join(f"0x{b:02X}" for b in packed[i:i + 20]) for i in range(0, len(packed), 20)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "// Generated by tools/generate_map.py. It reveals your location: do not publish it.\n"
        "#pragma once\n#include <Arduino.h>\n\n"
        f"constexpr int MAP_SIZE = {SIZE};\n"
        f"constexpr int MAP_RADIUS_PX = {RADIUS_PX};\n"
        f"constexpr int MAP_RADIUS_KM = {RADIUS_KM};\n\n"
        "// 2 bits per pixel, row by row: 0 = water, 1 = low land, 2 = high land\n"
        "const uint8_t MAP_DATA[] PROGMEM = {\n  " + ",\n  ".join(lines) + "\n};\n",
        encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Generate the radar terrain map.")
    parser.add_argument("--secrets", type=Path, default=CONFIG_DIR / "secrets.h")
    parser.add_argument("--out", type=Path, default=CONFIG_DIR / "map_data.h")
    parser.add_argument("--lat", type=float, help="use this latitude instead of secrets.h")
    parser.add_argument("--lon", type=float, help="use this longitude instead of secrets.h")
    parser.add_argument("--no-water", action="store_true", help="skip rivers and lakes")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()

    if (args.lat is None) != (args.lon is None):
        parser.error("--lat and --lon must be used together")
    if args.lat is not None:
        lat, lon = args.lat, args.lon
    elif args.secrets.is_file():
        lat, lon = read_coordinates(args.secrets)
    else:
        sys.exit(f"{args.secrets} does not exist. Use --secrets, or --lat and --lon.")
    if not (-80 <= lat <= 80 and -180 <= lon <= 180):
        sys.exit("Coordinates out of range.")

    if not args.yes:
        print("This downloads map data for your area, so these services will see your approximate")
        print("location: Amazon S3 (elevation)" +
              ("." if args.no_water else " and overpass-api.de (OpenStreetMap water)."))
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("Cancelled.")

    projection = Projection(lat, lon)
    try:
        grid = classify(load_elevation(projection))
    except (OSError, ValueError) as error:
        sys.exit(f"Could not load elevation data: {error}")

    if not args.no_water:
        try:
            areas, rivers = load_water(projection)
            for lines in areas:
                fill_area(grid, lines)
            for lines in rivers:
                draw_river(grid, lines)
        except (OSError, ValueError, KeyError) as error:
            print(f"Warning: rivers and lakes not available, using elevation only ({error})")

    write_header(grid, args.out)
    water = 100 * grid.count(WATER) // len(grid)
    print(f"Map written to {args.out} ({water}% water). Build the firmware again to use it.")


if __name__ == "__main__":
    main()
