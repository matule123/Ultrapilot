from dataclasses import replace

from tests.test_dec29_roundabout import network
from core.navigation.lane_trajectory import build_lane_trajectory, validate_lane_trajectory

GPS = (5456634180193812480,
 5978092598503735299,
 5454762537125216256,
 5499535820852625408,
 5456618239229755394,
 5978089289843802114,
 6309979072948731904,
 6308447811344138240,
 6312672274176671744,
 5729439715395764224,
 5729439771238727680,
 5158080385507524613,
 5842410338446606339,
 6661415091147243520,
 6661415280662675458,
 5842418172374679555,
 5158079923890814976,
 5727981953423900674,
 5727984807488389122)
XYZ = (38451.785289764404, 9.832002639770508, -87047.97955656052)
HEADING = 3.0828338116253153

def test_resolve_prefab_using_remaining_gps_corridor(network):
    path, match = network.build_lane_path(GPS, XYZ[::2], HEADING, altitude=XYZ[1])
    assert path.valid, path.failure_reason
    assert match.lane_id.road_uid == 5447600849506598913
    split = next(segment for segment in path.segments if segment.gps_pair_index == 4)
    assert split.lane_id.connector_path[-1] == 15
    trajectory = build_lane_trajectory(path)
    assert len(trajectory.points) == 549
    assert validate_lane_trajectory(trajectory).valid


def test_two_continuous_exits_remain_ambiguous(network):
    corridor = network.resolve_gps_corridor(GPS)
    _, match = network.build_lane_path(GPS, XYZ[::2], HEADING, altitude=XYZ[1])
    lanes, why = network.select_lane_sequence(replace(corridor, edges=corridor.edges[:6]), match)
    assert len(lanes) == 4
    assert 'ambiguous prefab lane connector' in why
