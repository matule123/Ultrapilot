"""Dec 29 ch_2y012. Only WORLD20/WORLD41 are recorded poses."""
from dataclasses import replace
import math
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.ipc.shared_state import SharedState
from core.navigation.lane_model import (
    GpsCorridor, GpsCorridorEdge, LaneId, LaneLocator, LanePoint, LaneSegment,
)
from core.navigation.lane_trajectory import build_lane_trajectory, validate_lane_trajectory
from core.navigation.road_network import RoadNetwork
from tests.test_shared_prefab_start import GPS, WORLD, HEADING

# a19f7c3a6ece49c498a9403bd6675e71. Exact equality with this subsequence
# was checked against the second log record, including the final UID.
GPS20 = (GPS[0], *GPS[22:])
WORLD20 = (-13936.909614562988, 52.07660675048828, -6786.1800537109375)
H20 = .3656772292729644


@pytest.fixture(scope="module")
def network():
    cache = Path(os.environ.get("PROMODS_285_CACHE", Path.home() /
                 "AppData/Local/Programs/UltraPilot-Controlled-16242/map-cache/promods-2.85"))
    if not cache.is_dir():
        pytest.skip("ProMods 2.85 replay cache unavailable")
    net = RoadNetwork()
    assert net._try_load_cache(str(cache))
    return net


def model_point(net, index):
    instance, = net.resolve_gps_corridor(GPS20).edges[0].prefab_instance
    line = net._prefab_curve_chain_3d(instance, (index,))
    return line[len(line)//2]


def test_wrong_side_of_gps_anchor(network):
    net = network
    assert len(GPS20) == 20
    corridor = net.resolve_gps_corridor(GPS20)
    assert corridor.valid
    edge = corridor.edges[0]
    instance, = edge.prefab_instance
    paths = net._prefab_parallel_lane_options(instance, *GPS20[:2])
    assert len(paths) == 3 and {p[0] for p in paths} == {4}
    assert not net._prefab_lane_data[instance[0]]['curves'][40]['next_lines']
    loc = LaneLocator(net)
    match = loc.locate(WORLD20, H20, GPS20)
    assert match and match.lane_id.connector_path == (38, 58, 40)
    assert abs(match.lateral_error_m) == pytest.approx(1.41988673)
    lane = net._lane_id_index[match.lane_id]
    assert lane.start_uid == lane.end_uid == GPS20[0]
    assert min(loc._project(WORLD20, s)[0] for s in
               net._parallel_segments_for_edge(edge, lane)) == pytest.approx(2.6968, abs=.0001)
    details = {}
    lanes, reason = net.select_lane_sequence(corridor, match, failure_details=details)
    assert not lanes and 'no directed topological path from output 40 to entries [4]' in reason
    assert details["geometry"]["gap_m"] == pytest.approx(4.5)
    assert details["geometry"]["heading_jump_deg"] == pytest.approx(176.41103)


def test_confirmed_approach_and_other_exit(network):
    net = network
    path, _ = net.build_lane_path(GPS, WORLD[::2], HEADING, altitude=WORLD[1])
    assert path.valid and len(build_lane_trajectory(path).points) == 1061
    approach = next(s for s in path.segments if s.gps_pair_index == 20)
    p = approach.centerline[len(approach.centerline)//2]
    first, _ = net.build_lane_path(GPS[20:], (p.x,p.z), p.heading, altitude=p.y)
    assert first.valid and first.segments[1].lane_id.connector_path == (5,41,9,39,12,10,35,34)
    for curve in (10, 35):
        p = model_point(net, curve)
        current, match = net.build_lane_path(GPS20, (p.x,p.z), p.heading, altitude=p.y)
        assert current.valid, current.failure_reason
        assert match.lane_id.connector_path == (10, 35, 34)
        assert current.segments[0].end_uid == current.segments[1].start_uid == GPS20[1]
        assert validate_lane_trajectory(build_lane_trajectory(current)).valid


def test_unproven_gps_choices(network):
    net = network
    edge = net.resolve_gps_corridor(GPS20).edges[0]
    # Before the split, paths ending at 32 and 34 are equally close.
    p = model_point(net, 4)
    assert net._gps_prefab_start(edge, (p.x,p.y,p.z)) is None
    assert not net.build_lane_path(GPS20, (p.x,p.z), p.heading, altitude=p.y)[0].valid
    p = model_point(net, 10)
    for h, y in ((p.heading+math.pi,p.y), (p.heading,p.y+9.)):
        assert not net.build_lane_path(GPS20, (p.x,p.z), h, altitude=y)[0].valid
    original = net._prefab_curve_chain_3d
    with patch.object(net, "_prefab_curve_chain_3d",
                      lambda ins, ids: () if tuple(ids) == (10,35,34) else original(ins, ids)):
        assert net._gps_prefab_start(edge, (p.x,p.y,p.z)) is None


@pytest.mark.parametrize('which', ['new', 'old', 'after_merge', 'blocked'])
def test_publication_and_hud(network, which, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    from core import hud
    from plugins.map.main import Plugin
    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtCore import QRectF
    app = hud.QApplication.instance() or hud.QApplication([])
    gps, (x,y,z), h = (GPS, WORLD, HEADING) if which == 'old' else (GPS20, WORLD20, H20)
    if which == 'after_merge':
        p = model_point(network, 10)
        x,y,z,h = p.x,p.y,p.z,p.heading
    intent = ('645b6df6904c4d21a8b2be5544862d43' if which == 'old'
              else '4718234629404af380bab1c95d2dbd7b')
    state = SharedState(dict(
        game_route_node_uids=list(gps), truck_world_pos=(x,z), truck_heading=h,
        truck_altitude=y, lane_trajectory_revision=5, game_session_id=1,
        active_map_key='promods-2.85', active_dataset_fingerprint='7deaf1a5b0d6fc2d68039274',
        truck_speed_ms=4.524780888459645e-05 if which == 'old' else 4.021444692625664e-05,
        navigation_intent_id=intent, nav_recalc_request=intent))
    plugin = Plugin(SimpleNamespace(shared_state=state, get=state.get, set=state.set))
    plugin.on_start()
    monkeypatch.setattr(network, '_runtime_lane_locator', None, raising=False)
    if which == 'blocked':
        monkeypatch.setitem(network.fwd, GPS20[0], [])
    plugin.road_net = network
    plugin._net_attempted = True
    plugin._update_lane_trajectory((x,z), h, y)
    snap = state.get('lane_trajectory')
    valid = which != 'blocked'
    assert snap['valid'] == valid
    assert snap['navigation_intent_id'] == snap['request_id'] == intent
    assert snap['revision'] == state.get('lane_trajectory_revision')
    if not valid:
        assert 'no directed topological path' in snap['failure_reason']
        assert not snap.get('points')
    else:
        assert len(snap['points']) == (394 if which == 'after_merge' else 1061)
        assert tuple(snap['source_gps_uids']) == gps
    state.set('map_road_segments', network.hud_segments_3d_near(
        (x,z), radius=230., limit=600, altitude=y,
        anchor_lane_id=plugin._lane_match.lane_id if valid else None))
    widget = hud.UltraPilotHUD(state)
    state.set('lane_trajectory_heartbeat', time.monotonic())
    data = widget._read()
    assert data['nav_path'] == (snap.get('display_points') or [])
    assert data['lane_revision'] == (snap['revision'] if valid else -1)
    assert data['active_lane_id'] == snap.get('active_lane_id')
    image = QImage(980,600,QImage.Format.Format_ARGB32)
    painter = QPainter(image)
    try:
        with patch.object(hud, '_draw_hud_route_curve', wraps=hud._draw_hud_route_curve) as draw:
            widget._draw_driving_view(painter, QRectF(0,0,980,600), data)
            assert draw.called == valid
    finally:
        painter.end()
        widget.close()
    if valid:
        if which == 'new':
            with patch.object(network, 'build_lane_path', wraps=network.build_lane_path) as build:
                for _ in range(12):
                    plugin._update_lane_trajectory((x,z), h, y)
                    assert state.get('lane_trajectory')['route_build_id'] == snap['route_build_id']
                build.assert_not_called()
        state.set('game_route_node_uids', list(gps[1:]))
        plugin._update_lane_trajectory((x,z), h, y)
        rolled = state.get('lane_trajectory')
        assert rolled['valid'] and state.get('lane_match')['valid']
        assert tuple(rolled['source_gps_uids']) == gps[1:]
        assert rolled['lane_path_fingerprint'] == snap['lane_path_fingerprint']
        for point in plugin._lane_path.segments[0].centerline[1:-1]:
            plugin._update_lane_trajectory((point.x, point.z), point.heading, point.y)
            assert state.get('lane_match')['valid']
            assert state.get('lane_trajectory')['lane_path_fingerprint'] == snap['lane_path_fingerprint']
        state.set('navigation_intent_id', 'other')
        assert not widget._read()['nav_path']
        if which == 'new':
            # Model a new user request for a different endpoint.
            state.set('nav_recalc_request', 'other')
            state.set('game_route_node_uids', list(GPS[:5]))
            state.set('navigation_buffer_classification', 'TRUE_REROUTE')
            plugin._update_lane_trajectory((x,z), h, y)
            changed = state.get('lane_trajectory')
            assert changed['valid'] and changed['navigation_intent_id'] == 'other'
            assert changed['route_build_id'] != snap['route_build_id']
            assert tuple(changed['source_gps_uids']) == GPS[:5]
            assert plugin._lane_path.segments[-1].end_uid == GPS[4]
            assert changed['lane_path_fingerprint'] != snap['lane_path_fingerprint']


def test_rejoin_preserves_every_original_pair(network):
    path, match = network.build_lane_path(GPS20, WORLD20[::2], H20, altitude=WORLD20[1])
    assert path.valid, path.failure_reason
    assert match.lane_id.connector_path == (38, 58, 40)
    assert tuple(path.source_gps_uids) == GPS20
    # Compare against the independently logged route only after graph search.
    assert tuple(s.end_uid for s in path.segments) == GPS
    assert [s.gps_pair_index for s in path.segments] == [-1] + [0]*22 + list(range(1,19))
    assert path.segments[22].lane_id.connector_path == (5,41,9,39,12,10,35,34)
    for prev, lane in zip(path.segments, path.segments[1:]):
        assert network._lane_boundary_is_continuous(prev, lane)
        assert lane.end_uid in (set(network.fwd.get(lane.start_uid, ())) |
                                set(network.bwd.get(lane.start_uid, ())))
    trajectory = build_lane_trajectory(path)
    assert validate_lane_trajectory(trajectory).valid and len(trajectory.points) == 1061


@pytest.mark.parametrize('fault', ['wrong_direction', 'two_exits', 'height', 'broken'])
def test_unproven_detour_rejected(network, monkeypatch, fault):
    net = network
    edge = net.resolve_gps_corridor(GPS).edges[0]
    original = net._build_lane_segments
    lanes = list(original(edge.segment_index))
    first = next(l for l in lanes if l.start_uid == GPS[0])
    if fault == 'wrong_direction':
        monkeypatch.setitem(net.fwd, GPS[0], [])
        monkeypatch.setitem(net.bwd, GPS[0], [GPS[1]])
    if fault == 'two_exits':
        lanes.append(replace(first, lane_id=replace(first.lane_id, lane_index=42),
                             lane_index=42))
    if fault == 'height':
        lanes = [replace(first, centerline=tuple(replace(p, y=p.y+6.)
                                                for p in first.centerline))]
    if fault == 'broken':
        monkeypatch.setitem(net.fwd, GPS[1], [])
    monkeypatch.setattr(net, '_build_lane_segments',
                        lambda idx: lanes if idx == edge.segment_index else original(idx))
    path, match = net.build_lane_path(GPS20, WORLD20[::2], H20, altitude=WORLD20[1])
    assert match and not path.valid and not path.points
    reason = {'two_exits': 'ambiguous road exit', 'broken': 'no continuous directed rejoin'}
    assert reason.get(fault, 'no continuous directed road exit') in path.failure_reason

    if fault == 'broken':
        assert f"dead end at UID {GPS[1]}" in path.failure_reason


def test_equal_rejoins_are_not_broken_by_node_id(monkeypatch):
    net = RoadNetwork()
    gps = GpsCorridor((1, 5, 6), (GpsCorridorEdge(1, 5, 'prefab', 0),), True)
    def lane(start, end):
        line = (LanePoint(0., 0., 0., 0., 0.), LanePoint(0., 0., -5., 5., 0.))
        return LaneSegment(LaneId(start * 10 + end, 1, 0), start, end, 1, 0,
                           1, 4.5, 'derived', 0, None, 'road', line)

    def neighbours(current, pair, first):
        uid = current.end_uid
        for other in links.get(uid, ()):
            yield GpsCorridorEdge(uid, other, 'road', pair), lane(uid, other)

    monkeypatch.setattr(net, '_rejoin_neighbours', neighbours)
    for targets in ((3, 4), (4, 3)):
        links = {1: [2], 2: targets, 3: [5], 4: [5]}
        steps, failure = net._rejoin_first_pair(gps, lane(1, 1))
        assert not steps and 'ambiguous directed routes' in failure
    # Visiting a future SDK anchor before its predecessor is not a shortcut.
    links = {1: [2], 2: [6], 6: [5]}
    assert not net._rejoin_first_pair(gps, lane(1, 1))[0]
    links = {1: [2], 2: [3], 3: [5]}
    steps, failure = net._rejoin_first_pair(gps, lane(1, 1))
    assert not failure and [edge.end_uid for edge, _ in steps] == [2, 3, 5]
