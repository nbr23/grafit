"""Route geometry and sensor-stream synthesis for the demo activities."""

import math
from bisect import bisect_right

SEMICIRCLES_PER_DEGREE = 2**31 / 180.0
_EARTH_RADIUS_M = 6371008.8


def semicircles(degrees):
    return int(round(degrees * SEMICIRCLES_PER_DEGREE))


def distance_m(lat1, lon1, lat2, lon2):
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(a))


_METRES_PER_DEGREE = 111320.0
_SAMPLE_STEP_M = 5.0

_RETURN_LEG_OFFSET_M = 3.5
_LAP_OFFSET_M = 2.0


def _clamp(value, low, high):
    return low if value < low else high if value > high else value


def _spline(p0, p1, p2, p3, t, tension=0.25):
    """Cardinal spline p1 -> p2. Tighter than Catmull-Rom's 0.5, which bows the curve up
    to 33 m off the intended line; at 0.25 it stays within ~20 m."""
    m1 = tension * (p2 - p0)
    m2 = tension * (p3 - p1)
    t2 = t * t
    t3 = t2 * t
    return (
        (2 * t3 - 3 * t2 + 1) * p1
        + (t3 - 2 * t2 + t) * m1
        + (-2 * t3 + 3 * t2) * p2
        + (t3 - t2) * m2
    )


class Route:
    def __init__(self, spec):
        self.name = spec["name"]
        self.sport = spec["sport"]
        self.sub_sport = spec["sub_sport"]
        self.loop = spec["loop"]
        self.points = [tuple(p) for p in spec["waypoints"]]
        if self.loop:
            self.points.append(self.points[0])

        polyline = [0.0]
        for (lat1, lon1, _), (lat2, lon2, _) in zip(self.points, self.points[1:]):
            polyline.append(polyline[-1] + distance_m(lat1, lon1, lat2, lon2))
        self._trace, self._arc = self._sample_spline(polyline)
        self.length = self._arc[-1]

    def _sample_spline(self, polyline):
        """Keeps the spline's own arc length: indexing by straight-line distance makes
        position lag behind recorded distance."""
        trace = []
        for i in range(len(self.points) - 1):
            steps = max(4, int((polyline[i + 1] - polyline[i]) / _SAMPLE_STEP_M))
            p0, p1, p2, p3 = self._control_points(i)
            for step in range(steps):
                t = step / steps
                trace.append(tuple(_spline(p0[a], p1[a], p2[a], p3[a], t) for a in range(3)))
        trace.append(self.points[-1])

        arc = [0.0]
        for (lat1, lon1, _), (lat2, lon2, _) in zip(trace, trace[1:]):
            arc.append(arc[-1] + distance_m(lat1, lon1, lat2, lon2))
        return trace, arc

    def at(self, distance):
        """(lat, lon, elevation) `distance` metres in, repeating a loop or folding back on
        a point-to-point route, each pass offset sideways so they don't share one line."""
        span = self.length if self.loop else 2 * self.length
        lap = int(distance // span)
        d = distance % span
        returning = d > self.length
        if returning:
            d = span - d

        lat, lon, elevation = self._point(d)
        offset = (_RETURN_LEG_OFFSET_M if returning else 0.0) + _LAP_OFFSET_M * (lap % 3 - 1)
        if offset:
            lat, lon = self._shift(lat, lon, d, offset)
        return lat, lon, elevation

    def _control_points(self, i):
        last = len(self.points) - 1
        if self.loop:
            return [self.points[(i + k) % last] for k in (-1, 0, 1, 2)]
        return [self.points[_clamp(i + k, 0, last)] for k in (-1, 0, 1, 2)]

    def _point(self, d):
        i = min(bisect_right(self._arc, d) - 1, len(self._trace) - 2)
        segment = self._arc[i + 1] - self._arc[i]
        frac = (d - self._arc[i]) / segment if segment else 0.0
        start, end = self._trace[i], self._trace[i + 1]
        return tuple(start[axis] + (end[axis] - start[axis]) * frac for axis in range(3))

    def _shift(self, lat, lon, d, metres):
        ahead_lat, ahead_lon, _ = self._point(min(d + 4.0, self.length))
        north = ahead_lat - lat
        east = (ahead_lon - lon) * math.cos(math.radians(lat))
        norm = math.hypot(north, east)
        if not norm:
            return lat, lon
        lat += metres * (east / norm) / _METRES_PER_DEGREE
        lon += metres * (-north / norm) / (_METRES_PER_DEGREE * math.cos(math.radians(lat)))
        return lat, lon


def _drift(previous, rng, pull=0.94, sigma=0.9):
    """GPS error as a mean-reverting random walk: it wanders instead of buzzing."""
    return previous * pull + rng.gauss(0.0, sigma)


def synthesize(route, target_distance_m, profile, rng, *, interval_s, max_hr, air_temp_c):
    speed_low, speed_high = profile["speed_ms"]
    base_speed = rng.uniform(speed_low, speed_high)
    hr_low, hr_high = profile["hr_fraction"]
    cadence_low, cadence_high = profile["cadence_rpm"]
    power_low, power_high = profile["power_w"]

    expected_duration = target_distance_m / base_speed
    speed = base_speed * 0.75
    heart_rate = max_hr * hr_low * 0.8
    surge = 0.0
    drift_north = drift_east = drift_altitude = 0.0
    dist = 0.0
    elapsed = 0
    previous_elevation = route.at(0.0)[2]
    samples = []

    while dist < target_distance_m:
        lat, lon, elevation = route.at(dist)
        step = max(speed * interval_s, 0.1)
        grade = (elevation - previous_elevation) / step
        previous_elevation = elevation

        fatigue = elapsed / expected_duration if expected_duration else 0.0
        surge = _clamp(surge + rng.gauss(0.0, 0.05) - surge * 0.08, -0.28, 0.32)
        target_speed = base_speed * (1.0 + surge) * (1.0 - 2.0 * _clamp(grade, -0.22, 0.22))
        target_speed *= 1.0 + rng.gauss(0.0, 0.03) - 0.05 * fatigue
        speed += (target_speed - speed) * 0.2
        speed = _clamp(speed, base_speed * 0.4, base_speed * 1.35)

        effort = _clamp(speed / base_speed + 5.0 * _clamp(grade, -0.2, 0.2), 0.55, 1.6)
        hr_target = max_hr * (hr_low + (hr_high - hr_low) * _clamp(effort - 0.45, 0.0, 1.0))
        hr_target += 6.0 * fatigue + rng.gauss(0.0, 2.5)
        heart_rate += (hr_target - heart_rate) * 0.12

        cadence = cadence_low + (cadence_high - cadence_low) * _clamp(
            speed / base_speed - 0.25, 0.0, 1.0
        )
        drift_north = _drift(drift_north, rng)
        drift_east = _drift(drift_east, rng)
        drift_altitude = _drift(drift_altitude, rng, pull=0.97, sigma=0.25)

        sample = {
            "elapsed": elapsed,
            "lat": lat + drift_north / _METRES_PER_DEGREE,
            "lon": lon + drift_east / (_METRES_PER_DEGREE * math.cos(math.radians(lat))),
            "elevation": elevation,
            "altitude": elevation + drift_altitude,
            "distance": dist,
            "speed": speed,
            "heart_rate": int(round(heart_rate)),
            "cadence": cadence,
            "grade": grade * 100.0,
            "temperature": int(round(air_temp_c + 3.0 + rng.gauss(0.0, 0.5))),
        }
        if power_low is not None:
            sample["power"] = int(
                round(
                    power_low
                    + (power_high - power_low) * _clamp(effort - 0.5, 0.0, 1.0)
                    + rng.gauss(0.0, 8.0)
                )
            )
        if route.sport in ("running", "walking"):
            sample["step_length"] = speed / (cadence * 2.0 / 60.0) * 1000.0
        samples.append(sample)

        dist += step
        elapsed += interval_s

    return samples
