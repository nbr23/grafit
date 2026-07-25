"""Route geometry and sensor-stream synthesis for the demo activities.

`synthesize()` walks a route one sample at a time and derives the sensor stream:
speed reacts to grade, heart rate lags behind effort and drifts up with fatigue,
cadence / step length / power follow speed.
"""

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


def _clamp(value, low, high):
    return low if value < low else high if value > high else value


class Route:
    def __init__(self, spec):
        self.name = spec["name"]
        self.sport = spec["sport"]
        self.sub_sport = spec["sub_sport"]
        self.loop = spec["loop"]
        self.points = [tuple(p) for p in spec["waypoints"]]
        if self.loop:
            self.points.append(self.points[0])

        self.cumulative = [0.0]
        for (lat1, lon1, _), (lat2, lon2, _) in zip(self.points, self.points[1:]):
            self.cumulative.append(self.cumulative[-1] + distance_m(lat1, lon1, lat2, lon2))
        self.length = self.cumulative[-1]

    def at(self, distance):
        """Interpolated (lat, lon, elevation) `distance` metres in, repeating a loop or
        folding back on a point-to-point route, so a 4 km loop can carry an 11 km run."""
        span = self.length if self.loop else 2 * self.length
        d = distance % span
        if d > self.length:
            d = span - d

        i = min(bisect_right(self.cumulative, d) - 1, len(self.points) - 2)
        segment = self.cumulative[i + 1] - self.cumulative[i]
        frac = (d - self.cumulative[i]) / segment if segment else 0.0
        (lat1, lon1, ele1), (lat2, lon2, ele2) = self.points[i], self.points[i + 1]
        return (
            lat1 + (lat2 - lat1) * frac,
            lon1 + (lon2 - lon1) * frac,
            ele1 + (ele2 - ele1) * frac,
        )


def _jitter(rng, metres, latitude):
    """GPS wobble, in degrees, for a given north/east offset in metres."""
    dlat = rng.gauss(0, metres) / 111320.0
    dlon = rng.gauss(0, metres) / (111320.0 * math.cos(math.radians(latitude)))
    return dlat, dlon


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
        # the surges and easy stretches of a real outing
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
        dlat, dlon = _jitter(rng, 1.6, lat)

        sample = {
            "elapsed": elapsed,
            "lat": lat + dlat,
            "lon": lon + dlon,
            "elevation": elevation,
            "altitude": elevation + rng.gauss(0.0, 0.6),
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
