import math
from unittest.mock import patch

import pytest

from core.sdk.signal_snapshot import RouteSignalSelector
from tests.signals.test_signal_coverage import actual_path


def _scene(tmp_path, case):
    path, plan = actual_path(tmp_path, case)
    passage = plan["passages"][0]
    start = path.points[0]
    approach = [start.x + 80*math.sin(start.heading), start.y,
                start.z + 80*math.cos(start.heading)]
    points = [approach] + [[point.x, point.y, point.z] for point in path.points]
    for candidate in plan["passages"]:
        candidate["entry_progress_m"] += 80.
    # Exact, deliberately supplied map and producer records for independent
    # placed PPD topologies. The historical Jan 1 head is replayed separately.
    head = dict(id=passage["semaphore_id"], x=start.x, y=start.y, z=start.z,
                yaw=passage["controlled_heading_rad"], color="green", state=8,
                time_left=60., scope_schema=1, ownership_valid=False,
                owner_prefab_uid=0, owner_node_uids=[], owner_origin_index=0,
                id_basis="prefab_segment_instance_id")
    owner = dict(prefab_uid=123, native_node_uids=[11, 12], origin_node_index=0)
    passage.update(owner)
    authored = dict(owner, group=head["id"], pose=[head[k] for k in ("x", "y", "z", "yaw")])
    plan["authored_heads"] = [authored]
    return plan, points, dict(x=approach[0], y=approach[1], z=approach[2],
                              rotation=start.heading, speed=4.), head, authored


def _select(plan, points, truck, *heads, fresh=True):
    data = dict(valid=fresh, reason="" if fresh else "stale", lifecycle=99,
                generation=1, frame_us=100, observed_at=1000., lights=heads)
    with patch("core.sdk.signal_snapshot.time.monotonic", return_value=1000.04):
        return RouteSignalSelector().select(data, points, "route", ("authority",),
                                            truck, 0., plan)


@pytest.mark.parametrize("case", [0, 1, 2])
def test_map_head_and_directed_group_match_across_prefab_placements(tmp_path, case):
    plan, points, truck, head, _ = _scene(tmp_path, case)
    result = _select(plan, points, truck, head)
    control = result["candidate"]
    assert result["valid"] and not result["coverage"]["requires_takeover"]
    assert control["binding_basis"] == "map_authored_head_and_directed_group"
    assert not control["stop_required"] and not control["stop_line_verified"]


@pytest.mark.parametrize("kind", ["adjacent", "opposite", "crossing", "turn_arrow"])
def test_other_group_cannot_release_our_red(tmp_path, kind):
    plan, points, truck, head, authored = _scene(tmp_path, 0)
    yaw_shift = {"adjacent": 0., "opposite": math.pi, "crossing": math.pi/2.,
                 "turn_arrow": 0.}[kind]
    other = dict(head, id=head["id"]+10, x=head["x"]+4.5, yaw=head["yaw"]+yaw_shift)
    plan["authored_heads"].append(dict(authored, group=other["id"],
                                     pose=[other[k] for k in ("x", "y", "z", "yaw")]))
    result = _select(plan, points, truck, dict(head, color="red", state=2), other)
    assert result["candidate"]["id"] == head["id"]
    assert result["candidate"]["stop_required"]
    assert not result["coverage"]["requires_takeover"]
    other_only = _select(plan, points, truck, other)
    assert other_only["candidate"] is None


@pytest.mark.parametrize("fault", ["missing", "stale", "two_owners", "partial_owner"])
def test_missing_or_ambiguous_evidence_cannot_authorize_green(tmp_path, fault):
    plan, points, truck, head, authored = _scene(tmp_path, 0)
    if fault == "missing":
        plan.pop("authored_heads")
    if fault == "two_owners":
        plan["authored_heads"].append(dict(authored, prefab_uid=321))
    if fault == "partial_owner":
        head["owner_prefab_uid"] = 123
    result = _select(plan, points, truck, head, fresh=fault != "stale")
    assert not result["valid"] and result["candidate"] is None


def test_confirmed_entry_without_unique_group_keeps_bounded_approach(tmp_path):
    plan, points, truck, head, _ = _scene(tmp_path, 0)
    passage = plan["passages"][0]
    plan["passages"].append(dict(passage, passage_key="second-control",
                                 semaphore_id=head["id"]+1))
    far = _select(plan, points, truck, head)
    assert far["candidate"] is None
    assert far["coverage"]["status"] == "UNASSIGNED_APPROACH_PENDING"
    assert far["coverage"]["requires_approach"]
    assert not far["coverage"]["approach_target"]["stop_line_verified"]
    assert not far["coverage"]["clearance_confirmed"]
    fast = _select(plan, points, dict(truck, speed=16.), head)
    assert fast["coverage"]["requires_takeover"]
