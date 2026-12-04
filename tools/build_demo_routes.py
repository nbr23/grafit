#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

# Authoring-time only: the demo generator reads the committed routes.json this writes, so
# generating demo data never touches the network. Route geometry (c) OpenStreetMap contributors, ODbL; elevations from the
# Open-Meteo elevation API (Copernicus DEM GLO-90). Keep that attribution with the data.

import hashlib
import heapq
import json
import math
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from itertools import pairwise
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src/grafit/demo/data/routes.json"
OVERPASS = "https://overpass-api.de/api/interpreter"
ELEVATION = "https://api.open-meteo.com/v1/elevation"
USER_AGENT = "grafit-demo-route-authoring"
CACHE = Path(tempfile.gettempdir()) / "grafit-route-cache"
EARTH_RADIUS_M = 6371008.8

FOOT = "footway|path|cycleway|pedestrian|steps|track|living_street|residential|service|unclassified"
STREET = (
    "footway|pedestrian|living_street|residential|service|unclassified|tertiary|secondary|primary"
)
CYCLE = "cycleway|path|footway|track|residential|service|unclassified"
PARK = "footway|path|pedestrian|steps|track"
ROAD = "footway|pedestrian|living_street|residential|tertiary|secondary"

# Hints only have to be near the intended path: Dijkstra over the OSM ways finds the
# real one, so a route stays on footways and cycleways instead of being sent down roads.
ROUTES = [
    {
        "name": "Silver Lake Reservoir Loop",
        "sport": "running",
        "sub_sport": "street",
        "loop": True,
        "ways": FOOT,
        "hints": [
            (34.0972, -118.2718),
            (34.0938, -118.2695),
            (34.0892, -118.2712),
            (34.0890, -118.2740),
            (34.0955, -118.2735),
        ],
    },
    {
        "name": "Griffith Observatory Climb",
        "sport": "running",
        "sub_sport": "trail",
        "loop": False,
        "ways": FOOT,
        "hints": [(34.1075, -118.3117), (34.1152, -118.3122), (34.1184, -118.3004)],
    },
    {
        "name": "Rose Bowl Loop",
        "sport": "running",
        "sub_sport": "street",
        "loop": True,
        "ways": ROAD,
        "hints": [
            (34.1690, -118.1690),
            (34.1660, -118.1625),
            (34.1580, -118.1660),
            (34.1620, -118.1715),
        ],
    },
    {
        "name": "LA River Path",
        "sport": "running",
        "sub_sport": "street",
        "loop": False,
        "ways": CYCLE,
        "hints": [(34.1300, -118.2640), (34.1120, -118.2580), (34.0930, -118.2410)],
    },
    {
        "name": "Venice Beach Strand",
        "sport": "running",
        "sub_sport": "street",
        "loop": False,
        "ways": CYCLE,
        "hints": [(34.0100, -118.4962), (33.9930, -118.4780), (33.9770, -118.4640)],
    },
    {
        "name": "Ballona Creek Bike Path",
        "sport": "cycling",
        "sub_sport": "road",
        "loop": False,
        "ways": CYCLE,
        "hints": [
            (34.0217, -118.3846),
            (34.0010, -118.4120),
            (33.9780, -118.4410),
            (33.9615, -118.4515),
        ],
    },
    {
        "name": "Runyon Canyon Loop",
        "sport": "hiking",
        "sub_sport": "generic",
        "loop": True,
        "ways": FOOT,
        "hints": [
            (34.1033, -118.3506),
            (34.1082, -118.3538),
            (34.1130, -118.3512),
            (34.1088, -118.3488),
        ],
    },
    {
        "name": "Mount Hollywood Trail",
        "sport": "hiking",
        "sub_sport": "generic",
        "loop": False,
        "ways": FOOT,
        "hints": [(34.1184, -118.3004), (34.1240, -118.2970), (34.1290, -118.2985)],
    },
    {
        "name": "Echo Park Lake Loop",
        "sport": "walking",
        "sub_sport": "casual_walking",
        "loop": True,
        "ways": PARK,
        "hints": [
            (34.0797, -118.2604),
            (34.0790, -118.2588),
            (34.0770, -118.2588),
            (34.0768, -118.2607),
        ],
    },
    {
        "name": "Downtown Bunker Hill Walk",
        "sport": "walking",
        "sub_sport": "casual_walking",
        "loop": True,
        "ways": STREET,
        "hints": [
            (34.0505, -118.2495),
            (34.0520, -118.2530),
            (34.0540, -118.2500),
            (34.0522, -118.2465),
        ],
    },
    {
        "name": "Kenneth Hahn Park Loop",
        "sport": "walking",
        "sub_sport": "casual_walking",
        "loop": True,
        "ways": FOOT,
        "hints": [
            (34.0090, -118.3690),
            (34.0113, -118.3705),
            (34.0130, -118.3690),
            (34.0100, -118.3655),
        ],
    },
]


def distance_m(a, b):
    phi1, phi2 = math.radians(a[0]), math.radians(b[0])
    dphi = phi2 - phi1
    dlambda = math.radians(b[1] - a[1])
    h = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


# Public Overpass instances hand out 429s freely, so back off and cache.
def fetch(url, data=None):
    key = hashlib.sha256((url + (data or b"").decode()).encode()).hexdigest()[:16]
    cached = CACHE / f"{key}.json"
    if cached.exists():
        return json.loads(cached.read_text())

    request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = json.load(response)
            CACHE.mkdir(parents=True, exist_ok=True)
            cached.write_text(json.dumps(payload))
            return payload
        except urllib.error.HTTPError as error:
            if error.code not in (429, 504) or attempt == 4:
                raise
            wait = 20 * (attempt + 1)
            print(f"  HTTP {error.code}, retrying in {wait}s")
            time.sleep(wait)


def ways_around(hints, way_filter, pad=0.004):
    lats = [h[0] for h in hints]
    lons = [h[1] for h in hints]
    bbox = f"{min(lats) - pad},{min(lons) - pad},{max(lats) + pad},{max(lons) + pad}"
    query = f'[out:json][timeout:90];way({bbox})[highway~"^({way_filter})$"];out geom;'
    payload = fetch(OVERPASS, urllib.parse.urlencode({"data": query}).encode())
    return [w for w in payload["elements"] if w.get("geometry")]


def build_graph(ways):
    graph = {}
    for way in ways:
        points = [(round(p["lat"], 7), round(p["lon"], 7)) for p in way["geometry"]]
        for a, b in pairwise(points):
            weight = distance_m(a, b)
            graph.setdefault(a, []).append((b, weight))
            graph.setdefault(b, []).append((a, weight))
    return graph


# Sidewalk fragments and driveways hang off the network unconnected; snapping a hint onto
# one of those leaves the leg unroutable, so only the main component is used.
def largest_component(graph):
    seen = set()
    best = set()
    for start in graph:
        if start in seen:
            continue
        stack, component = [start], set()
        while stack:
            node = stack.pop()
            if node in component:
                continue
            component.add(node)
            stack.extend(n for n, _ in graph[node] if n not in component)
        seen |= component
        if len(component) > len(best):
            best = component
    return {node: graph[node] for node in best}


def nearest(graph, point):
    return min(graph, key=lambda node: distance_m(node, point))


def shortest_path(graph, start, goal):
    queue = [(0.0, start, None)]
    came_from = {}
    while queue:
        cost, node, previous = heapq.heappop(queue)
        if node in came_from:
            continue
        came_from[node] = previous
        if node == goal:
            path = []
            while node:
                path.append(node)
                node = came_from[node]
            return path[::-1]
        for neighbour, weight in graph.get(node, ()):
            if neighbour not in came_from:
                heapq.heappush(queue, (cost + weight, neighbour, node))
    return None


def trace(graph, hints, loop):
    stops = [nearest(graph, h) for h in hints]
    if loop:
        stops.append(stops[0])
    path = []
    for start, goal in pairwise(stops):
        leg = shortest_path(graph, start, goal)
        if leg is None:
            raise SystemExit(f"  no path between {start} and {goal} — adjust hints")
        path.extend(leg if not path else leg[1:])
    return path


# Douglas-Peucker, so the fixture keeps the shape without every OSM node.
def simplify(points, tolerance=4.0):
    if len(points) < 3:
        return points
    start, end = points[0], points[-1]
    index, worst = 0, 0.0
    for i, point in enumerate(points[1:-1], 1):
        deviation = _point_to_segment(point, start, end)
        if deviation > worst:
            index, worst = i, deviation
    if worst <= tolerance:
        return [start, end]
    return simplify(points[: index + 1], tolerance)[:-1] + simplify(points[index:], tolerance)


def _point_to_segment(p, a, b):
    scale = math.cos(math.radians(a[0]))
    bx, by = (b[1] - a[1]) * scale, b[0] - a[0]
    px, py = (p[1] - a[1]) * scale, p[0] - a[0]
    if bx == by == 0:
        return distance_m(p, a)
    t = max(0.0, min(1.0, (px * bx + py * by) / (bx * bx + by * by)))
    nearest_point = (a[0] + t * by, a[1] + t * bx / scale)
    return distance_m(p, nearest_point)


def elevations(points):
    out = []
    for batch in (points[i : i + 100] for i in range(0, len(points), 100)):
        params = urllib.parse.urlencode(
            {
                "latitude": ",".join(f"{p[0]:.6f}" for p in batch),
                "longitude": ",".join(f"{p[1]:.6f}" for p in batch),
            }
        )
        out.extend(fetch(f"{ELEVATION}?{params}")["elevation"])
        time.sleep(0.4)
    return out


def build(spec):
    print(f"{spec['name']}:")
    ways = ways_around(spec["hints"], spec["ways"])
    graph = largest_component(build_graph(ways))
    print(f"  {len(ways)} ways, {len(graph)} connected nodes")
    path = trace(graph, spec["hints"], spec["loop"])
    raw_length = sum(distance_m(a, b) for a, b in pairwise(path))
    points = simplify(path)
    if spec["loop"]:
        points = points[:-1]
    heights = elevations(points)
    waypoints = [
        [round(p[0], 5), round(p[1], 5), round(h)] for p, h in zip(points, heights, strict=True)
    ]
    print(
        f"  {raw_length:.0f} m, {len(path)} nodes -> {len(waypoints)} waypoints, "
        f"{min(heights):.0f}-{max(heights):.0f} m elevation"
    )
    return {
        "name": spec["name"],
        "sport": spec["sport"],
        "sub_sport": spec["sub_sport"],
        "loop": spec["loop"],
        "waypoints": waypoints,
    }


def main():
    wanted = sys.argv[1:]
    existing = {r["name"]: r for r in json.loads(OUT.read_text())["routes"]}
    routes = []
    for spec in ROUTES:
        if wanted and spec["name"] not in wanted:
            routes.append(existing[spec["name"]])
            continue
        routes.append(build(spec))
        time.sleep(6.0)

    OUT.write_text(
        json.dumps(
            {
                "_comment": (
                    "Route geometry from OpenStreetMap (c) OpenStreetMap contributors, ODbL, "
                    "with elevations from the Open-Meteo elevation API (Copernicus DEM GLO-90); "
                    "rebuild with tools/build_demo_routes.py. Waypoints are "
                    "[lat, lon, elevation_m]. 'loop' routes repeat to reach the target distance, "
                    "point-to-point routes fold back."
                ),
                "routes": routes,
            },
            indent=2,
        )
        + "\n"
    )
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
