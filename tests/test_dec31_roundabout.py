import math
from unittest.mock import patch

import pytest

from tests.test_dec29_roundabout import network
from core.navigation.lane_trajectory import build_lane_trajectory, validate_lane_trajectory

CASES = [((-13943.26749420166, 52.074981689453125, -6789.749969482422),
  1.4934621234806311,
  (5629747373913642180,
   5629747371657106613,
   5629747372051371170,
   5629747373368382615,
   5629747371652912264,
   5629747374152717439,
   5629747375142573150,
   5629747374228214530,
   5629747372407886551,
   5629747371061514966,
   5629747371602580543,
   5629747372495967303,
   5629747372449829963,
   5629747371053126732,
   5629747374270157929,
   5629747373947196530,
   5629747372550492985),
  360),
 ((-13943.267478942871, 52.07505416870117, -6789.749969482422),
  1.4934684901001116,
  (5629747373913642180,
   5629747371657106613,
   5629747372051371170,
   5629747373368382615,
   5629747371652912264),
  138)]

@pytest.mark.parametrize("position,heading,gps,count", CASES)
def test_rolling_window_starts_at_roundabout_exit(network, position, heading, gps, count):
    path, match = network.build_lane_path(gps, position[::2], heading, altitude=position[1])
    assert path.valid, path.failure_reason
    assert match.lane_id.connector_path == (9, 39, 12, 10, 35, 34)
    first, following = path.segments[:2]
    assert first.start_uid == first.end_uid == following.start_uid == gps[0]
    assert following.end_uid == gps[1]
    assert first.lane_id.lane_index == following.lane_id.lane_index == 1
    trajectory = build_lane_trajectory(path)
    assert validate_lane_trajectory(trajectory).valid
    assert len(trajectory.points) == count


@pytest.mark.parametrize("failure", ["opposing", "deck", "missing", "ambiguous"])
def test_shared_roundabout_curve_does_not_bypass_gates(network, failure):
    position, heading, gps, _ = CASES[0]
    x, y, z = position
    if failure in ("opposing", "deck"):
        if failure == "opposing":
            heading += math.pi
        else:
            y += 9
        path, _ = network.build_lane_path(gps, (x, z), heading, altitude=y)
        assert not path.valid
        return

    approach = (5629747373557126537, *gps)
    instance, = network.resolve_gps_corridor(approach).edges[0].prefab_instance
    curves = network._prefab_lane_data[instance[0]]["curves"]
    if failure == "missing":
        with patch.dict(curves[12], next_lines=(11,)):
            path, _ = network.build_lane_path(gps, (x, z), heading, altitude=y)
            assert not path.valid
    else:
        # Model a second reciprocal path from the same current curve to the
        # other output lane of the GPS port. Earlier histories alone still
        # suggest exit 34, but a second future from curve 12 is possible.
        with patch.dict(curves[12], next_lines=(10, 11, 48)), patch.dict(
                curves[48], prev_lines=tuple(curves[48]["prev_lines"]) + (12,)):
            path, _ = network.build_lane_path(gps, (x, z), heading, altitude=y)
            assert not path.valid
