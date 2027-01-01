"""Shared PPD suffix acquisition, including the Dec 27 ProMods 2.85 replay."""
import logging
import math
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.ipc.shared_state import SharedState
from core.navigation.lane_model import (
    GpsCorridorEdge, LaneId, LaneLocator, LanePoint, LaneSegment,
)
from core.navigation.lane_trajectory import build_lane_trajectory, validate_lane_trajectory
from core.navigation.road_network import RoadNetwork


# f3a1d61e52b94225bacdae561b4f2753, 7deaf1a5b0d6fc2d68039274
GPS = (
    5629747373557126537, 5629747374735726006, 5629747373288691245,
    5629747374563759878, 5629747371770353620, 5629747374005917676,
    5901665752638423040, 5901666275089317888, 5901666609610227712,
    5901762283882283008, 5901761263106129920, 5629747374404378054,
    5629747373527768511, 5629747374085610944, 5629747371803909525,
    5629747371246067089, 5629747371132820832, 5629747373905255728,
    5629747371426422065, 5629747373313858860, 5629747375184517203,
    5629747374018499978, 5629747373913642180, 5629747371657106613,
    5629747372051371170, 5629747373368382615, 5629747371652912264,
    5629747374152717439, 5629747375142573150, 5629747374228214530,
    5629747372407886551, 5629747371841655496, 5629747373641011829,
    5629747374697976421, 5629747374626672909, 5629747372110090446,
    5629747373427101878, 5629747375041908912, 5629747375142572201,
    5629747372491772072, 5629747372152033447,
)
WORLD = (-13936.909812927246, 52.07658767700195, -6786.180206298828)
HEADING = 0.36568553864765496


def test_dec27_shared_start_and_rolling_publication():
    default = (Path.home() / 'AppData/Local/Programs/UltraPilot-Controlled-16242'
               / 'map-cache/promods-2.85')
    cache = Path(os.environ.get('PROMODS_285_CACHE', default))
    if not cache.is_dir():
        pytest.skip('ProMods 2.85 replay cache unavailable')
    from plugins.map.main import Plugin

    net = RoadNetwork()
    assert net._try_load_cache(str(cache))
    assert len(GPS) == 41 and net.resolve_gps_corridor(GPS).valid
    x, y, z = WORLD
    path, match = net.build_lane_path(GPS, (x, z), HEADING, altitude=y)
    assert path.valid, path.failure_reason
    first, road = path.segments[:2]
    assert match.lane_id == first.lane_id
    assert match.lane_id.connector_path == (38, 58, 40)
    assert first.start_uid == first.end_uid == road.start_uid == GPS[0]
    assert road.end_uid == GPS[1] and first.gps_pair_index == -1
    assert net._lane_boundary_is_continuous(first, road)
    a, b = first.centerline[-1], road.centerline[0]
    print('GPS join', road.start_uid, road.end_uid,
          'gap_m', math.dist((a.x, a.y, a.z), (b.x, b.y, b.z)),
          'height_m', abs(a.y-b.y), 'heading_deg', math.degrees(abs(a.heading-b.heading)))
    assert first.centerline[0].x == match.point.x
    assert first.centerline[0].z == match.point.z
    assert match.point.s == pytest.approx(7.383009675)
    assert abs(match.lateral_error_m) == pytest.approx(1.419754767)
    assert abs(match.vertical_error_m) == pytest.approx(.01325576)
    print('validated path', len(path.segments), len(path.points), match)
    trajectory = build_lane_trajectory(path)
    assert trajectory.valid, trajectory.failure_reason
    assert validate_lane_trajectory(trajectory).valid
    # In-process transport, exact recorded pose and speed. No gameplay or controls.
    state = SharedState(dict(
        game_route_node_uids=list(GPS), truck_altitude=y, lane_trajectory_revision=0,
        game_session_id=1, active_map_key='promods-2.85',
        active_dataset_fingerprint='7deaf1a5b0d6fc2d68039274',
        truck_speed_ms=4.524780888459645e-05, road_speed_cap=60.,
        navigation_intent_id='645b6df6904c4d21a8b2be5544862d43'))
    plugin = Plugin(SimpleNamespace(shared_state=state, get=state.get, set=state.set))
    plugin.on_start()
    plugin.road_net = net
    plugin._net_attempted = True
    fingerprint = None
    for trim in (0, 0, 1, 1):
        state.set('game_route_node_uids', list(GPS[trim:]))
        plugin._update_lane_trajectory((x, z), HEADING, y)
        snapshot = state.get('lane_trajectory')
        assert snapshot['valid'], snapshot.get('failure_reason')
        assert state.get('lane_trajectory_publication_token')
        assert tuple(snapshot['source_gps_uids']) == GPS[trim:]
        assert snapshot['points'] and state.get('lane_match')['valid']
        assert state.get('lane_match')['active_lane_id']['connector_path'] == [38, 58, 40]
        assert fingerprint is None or snapshot['lane_path_fingerprint'] == fingerprint
        fingerprint = snapshot['lane_path_fingerprint']
        print('published', trim, snapshot['revision'], len(snapshot['points']), fingerprint)

    # Modelled forward positions on the validated path after the window trim.
    for point in first.centerline[1:-1]:
        plugin._update_lane_trajectory((point.x, point.z), point.heading, point.y)
        snapshot = state.get('lane_trajectory')
        assert snapshot['valid'] and state.get('lane_match')['valid']
        assert snapshot['lane_path_fingerprint'] == fingerprint



def synthetic_prefix(case, reverse=False):
    """Two distinct inlets, a shared approach, fork and directed exit."""
    net = RoadNetwork()
    net.loaded = True
    inlets = (2, 1) if reverse else (1, 2)
    instance = ('fixture', (*inlets, 3), 0)
    net.nodes = {i: (0., 0.) for i in range(1, 5)}
    net._prefab_grid = {net._cell(0, 0): [instance]}
    net.lane_segments_near = lambda *args: ()
    net.gps_prefab_lane_segments_near = lambda *args, **kw: ()
    net._classify_corridor_edge = lambda *args: GpsCorridorEdge(3, 4, 'road', 0, 0)
    edges = [((2,), ()), ((2,), ()), ((3, 5), (0, 1)),
             ((4,), (2,)), ((), (3, 6)), ((), (2,)), ((4,), (2,))]
    if case == 'fork':
        edges[3] = ((4, 5), (2,))
        edges[5] = ((), (2, 3))
    if case == 'parallel':
        edges[2] = ((3, 6), (0, 1))
    if case == 'broken_link':
        edges[4] = ((), (6,))
    net._prefab_lane_data = {'fixture': dict(
        nodes=[{}, {}, dict(output_lanes=(4,))],
        curves=[dict(next_lines=n, prev_lines=p) for n, p in edges])}
    paths = {1: (0, 2, 3, 4), 2: (1, 2, 6 if case == 'parallel' else 3, 4)}
    net._prefab_connector_options = lambda _, start, end: [paths[start]]
    net._prefab_parallel_lane_options = lambda *args: ()

    def line(zs, y=0., x=0.):
        return tuple(LanePoint(x, y, z, z-zs[0], math.pi) for z in zs)

    def geometry(_, indices):
        if indices == (4,):
            return line((30., 40.))
        if indices == (3, 4):
            return line((20., 30., 40.))
        x = .02 if case == 'parallel' and indices[0] == 1 else 0.
        y = .2 if case == 'mismatched_xyz' and indices[0] == 1 else 0.
        return line((0., 10., 20., 30., 40.), y=y, x=x)

    net._prefab_curve_chain_3d = geometry
    y = 8. if case == 'bridge' else 0.
    road = LaneSegment(LaneId(42, 1, 0), 3, 4, 1, 0, 1, 4.5, 'derived',
                       0, None, 'road', line((40., 70.), y=y))
    lanes = [road]
    if case == 'two_roads':
        lanes.append(replace(road, lane_id=LaneId(42, 1, 1), lane_index=1,
                             centerline=line((40., 70.), x=.1)))
    net._build_lane_segments = lambda _: lanes
    return net


@pytest.mark.parametrize('reverse', (True, False))
def test_unique_tail_is_independent_of_entry_order(reverse):
    net = synthetic_prefix('valid', reverse)
    match = LaneLocator(net).locate((0., 0., 25.), math.pi, (3, 4))
    assert match.lane_id.connector_path == (3, 4)
    assert net._lane_id_index[match.lane_id].start_uid == 3


@pytest.mark.parametrize('case,z', [
    ('before_merge', 5.), ('before_fork', 15.), ('parallel', 25.),
    ('bridge', 25.), ('fork', 25.), ('two_roads', 25.),
    ('mismatched_xyz', 25.), ('broken_link', 25.),
])
def test_unproven_start_remains_ambiguous(case, z, caplog):
    net = synthetic_prefix(case)
    diag = {}
    with caplog.at_level(logging.INFO):
        match = LaneLocator(net).locate((0., 0., z), math.pi, (3, 4), diagnostics=diag)
    assert match is None
    assert diag['outcome'] == 'ambiguous'
    if case == 'two_roads':
        assert '2 continuous lanes on directed GPS edge 3 -> 4' in caplog.text
