import math

import pytest

from core.longitudinal import curve_constraint_speed
from core.navigation.route import Route
from plugins.map.main import Plugin as Map
from plugins.acc.main import Plugin as ACC
from sdk.plugin_sdk import PluginSDK


def _turn(radius):
    points = [(0.0, float(z)) for z in range(0, 81, 2)]
    x, z = points[-1]
    heading = 0.0
    for scale, steps in ((1.0, 10), (0.25, 12), (0.0, 18)):
        for _ in range(steps):
            heading += 2.0 * scale / radius
            x += 2.0 * math.sin(heading)
            z += 2.0 * math.cos(heading)
            points.append((x, z))
    return Route(points)


def _replay(route, radius, retained):
    state = {"acc_target_speed": 70.0, "road_speed_cap": 70.0}
    acc = ACC(PluginSDK(state, "acc"))
    acc.on_start()
    start, end = 80.0, 124.0
    snapshot = {"turn_events": [{"kind": "prefab", "start_s_m": start, "end_s_m": end}]}
    rows = []
    for index in range(32, 75):
        progress = route._cumulative_m[index]
        x, z = route.points[index]
        ax, az = route.points[index + 1]
        heading = math.atan2(x - ax, z - az)
        speed = 16.0 if progress < start else math.sqrt(1.8 * radius)
        preview = route.curve_profile_ahead((x, z), heading, 100.0, speed)
        profile = (Map._active_turn_speed_profile(route, snapshot, preview, progress, speed)
                   if retained else preview)
        ceiling = curve_constraint_speed(profile, speed)
        state["telemetry"] = {"truck": {"speed": speed, "speedLimit": 70.0 / 3.6}}
        state["planned_speed_ms"] = ceiling
        acc.on_tick(0.1)
        rows.append((progress, speed, ceiling, state["acc_throttle"], state["acc_brake"]))
    return rows


@pytest.mark.parametrize("radius", [27.0, 65.0])
def test_curve_speed_ceiling_release_at_exit(radius):
    route = _turn(radius)
    before = _replay(route, radius, False)
    after = _replay(route, radius, True)
    assert [row for row in before if row[0] < 80.0] == [
        row for row in after if row[0] < 80.0]
    inside = [(old, new) for old, new in zip(before, after) if 107 < new[0] < 124]
    assert any(old[2] > new[2] + 1.0 for old, new in inside)
    assert max(new[3] for _, new in inside) < max(old[3] for old, _ in inside)
    assert after[-1][2] == pytest.approx(before[-1][2])
    assert after[-1][3] > 0
