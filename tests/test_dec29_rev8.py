from tests.test_dec29_roundabout import network, GPS20, LaneLocator, build_lane_trajectory, validate_lane_trajectory
from unittest.mock import patch
import math

XYZ = (-13948.102668762207, 52.0787467956543, -6792.345596313477)
H = 1.3559796571269223
DIRECT = (4, 36, 10, 35, 34)


def test_logged_rev8(network):
    path, match = network.build_lane_path(GPS20, XYZ[::2], H, altitude=XYZ[1])
    assert path.valid, path.failure_reason
    assert match.lane_id.connector_path == DIRECT
    assert path.segments[0].end_uid == GPS20[1] == path.segments[1].start_uid
    trajectory = build_lane_trajectory(path)
    assert validate_lane_trajectory(trajectory).valid and len(trajectory.points) == 399


def test_reject_opposite_and_wrong_deck(network):
    for heading, y in ((H + math.pi, XYZ[1]), (H, XYZ[1]+9)):
        assert not network.build_lane_path(GPS20, XYZ[::2], heading, altitude=y)[0].valid


def test_missing_directed_exit(network):
    edge = network.resolve_gps_corridor(GPS20).edges[0]
    inst, = edge.prefab_instance
    curves = network._prefab_lane_data[inst[0]]['curves']
    with patch.dict(curves[35], next_lines=()):
        assert not network.build_lane_path(GPS20, XYZ[::2], H, altitude=XYZ[1])[0].valid


def test_parallel_branch_cannot_substitute(network):
    net = network
    original = net._prefab_curve_chain_3d
    def missing(inst, ids):
        return () if 36 in ids else original(inst, ids)
    with patch.object(net, '_prefab_curve_chain_3d', missing):
        assert not net.build_lane_path(GPS20, XYZ[::2], H, altitude=XYZ[1])[0].valid

