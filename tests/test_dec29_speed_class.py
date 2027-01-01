from types import SimpleNamespace as NS
import pytest
from plugins.map.main import Plugin
from core.navigation.lane_model import LaneLocator

@pytest.fixture
def junction(monkeypatch):
    net=NS(road_looks={'through':dict(type='expressway',lanes=4),'side':dict(type='dirt',lanes=1)},
           _lane_boundary_is_continuous=lambda a,b:True)
    lane=lambda uid,token: NS(lane_id=NS(uid=uid,prefab_token=token),road_look_token='through',connector_curve_indices=(1,5,7))
    seg=[lane(1,None),lane(2,'junction'),lane(3,None)]
    plugin=Plugin.__new__(Plugin)
    plugin.road_net=net
    plugin._lane_path=NS(segments=seg,valid=True)
    plugin._lane_localization_current=True
    plugin._lane_match=NS(lane_id=seg[1].lane_id)
    plugin._lane_authority_identity=('nav','nav','build',1,'map','source')
    plugin._lane_revision=11
    monkeypatch.setattr(LaneLocator,'_project',staticmethod(lambda pt,lane:(0.,NS(y=5.,heading=0.))))
    def read(rev=11,y=5.,heading=0.,build='build'):
        return plugin._confirmed_road_class((0.,2.),dict(tractor_position=(0.,y,2.),tractor_heading=heading),
                    (7,1,'map','source','nav',rev,build,None))
    return plugin,seg,read

def test_class_uses_route_and_preserves_lower_limit(junction):
    pl,seg,read=junction
    assert pl._road_class_cap(read())==80
    seg[2].road_look_token='side'
    assert pl._road_class_cap(read())==35
    pl._lane_match.lane_id=seg[2].lane_id
    assert pl._road_class_cap(read())==35

def test_no_stale_or_ambiguous_authority(junction):
    pl,seg,read=junction
    assert read(rev=12) is None and read(build='next') is None
    assert read(y=50.) is None and read(heading=3.14) is None
    seg.append(seg[1])
    assert read() is None
    seg.pop()
    pl.road_net._lane_boundary_is_continuous=lambda a,b:False
    assert read() is None
