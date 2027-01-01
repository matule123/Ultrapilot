"""Verify live head identities against exported PPD light objects."""
import math
from collections import defaultdict


# Round-trip allowance for the producer's tile offset and float rotation.
# These gates compare two representations of one head, not lane proximity.
POSITION_MATCH_M = 0.05
YAW_MATCH_RAD = math.radians(0.1)
CELL_M = 100.0
MAX_NEIGHBOURS = 1024
MAX_ROUTE_HEADS = 1024


def _cell(x, z):
    return math.floor(x / CELL_M), math.floor(z / CELL_M)


def close_pose(first, second):
    return (math.dist(first[:3], second[:3]) <= POSITION_MATCH_M
            and abs(math.remainder(first[3] - second[3], 2.0 * math.pi)) <= YAW_MATCH_RAD)


def read_templates(descriptors):
    """Keep distinct physical poses. Exported visual variants can repeat."""
    templates = {}
    for desc in descriptors:
        heads = set()
        try:
            for head in desc.get("semaphores", ()):
                if head.get("type") not in ("TrafficLightMajor", "TrafficLightMinor"):
                    continue
                group = head["semaphoreId"]
                if type(group) is not int or group < 0:
                    raise ValueError("invalid signal group")
                x, z, y = (float(head[k]) for k in ("x", "y", "z"))
                w, qx, qy, qz = map(float, head["rotationQuat"])
                norm = math.hypot(w, qx, qy, qz)
                if not 0.99 <= norm <= 1.01 or not all(map(math.isfinite, (x, y, z))):
                    raise ValueError("invalid head pose")
                w, qx, qy, qz = (v / norm for v in (w, qx, qy, qz))
                dx = -2.0 * (qx*qz + w*qy)
                dz = 2.0 * (qx*qx + qy*qy) - 1.0
                if math.hypot(dx, dz) < 0.99:
                    raise ValueError("head forward is not horizontal")
                heads.add((group, x, y, z, math.atan2(-dx, -dz)))
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
        if heads:
            templates[desc["token"]] = tuple(sorted(heads))
    return templates


class PlacedSignalHeads:
    """Spatial index of instance anchors, with on-demand world head poses."""

    def __init__(self, network, templates):
        self.network = network
        self.templates = templates
        self.grid = defaultdict(list)
        self.max_offset = 0.0
        for token, heads in templates.items():
            desc = network._prefab_desc.get(token)
            if desc:
                self.max_offset = max(self.max_offset, max(
                    (math.hypot(x - ox, z - oz)
                     for _, x, _, z, _ in heads for ox, oz, _ in desc[0]),
                    default=0.0))
        for instance, owner in network._prefab_ownership.items():
            token, nodes, origin, descriptor_order = instance
            if token not in templates or not descriptor_order or not owner["prefab_uid"]:
                continue
            anchor = network.nodes.get(nodes[origin])
            if anchor is not None:
                self.grid[_cell(*anchor)].append(instance)

    def _world_heads(self, instance):
        token, nodes, origin, descriptor_order = instance
        if not descriptor_order:
            return ()
        net = self.network
        heads = self.templates.get(token, ())
        if not heads:
            return ()
        uid = nodes[origin]
        height = net.node_alt.get(uid)
        rotation = net.node_rot.get(uid)
        if height is None or rotation is None:
            return ()
        local_y = net._prefab_lane_data[token]["nodes"][origin]["y"]
        world_yaw = rotation - net._prefab_desc[token][0][origin][2]
        world = net._transform_prefab_points(instance, [(x, z) for _, x, _, z, _ in heads])
        return tuple((group, px, height + y - local_y, pz,
                      math.remainder(yaw - world_yaw, 2.0 * math.pi))
                     for (group, _, y, _, yaw), (px, pz) in zip(heads, world))

    def for_route(self, instances):
        """Publish only unique authored poses for instances on this route."""
        poses = {}
        records = []
        radius = self.max_offset + 2.0 * POSITION_MATCH_M
        for instance in instances:
            for group, x, y, z, yaw in self._world_heads(instance):
                first = _cell(x-radius, z-radius)
                last = _cell(x+radius, z+radius)
                if (last[0]-first[0]+1)*(last[1]-first[1]+1) > MAX_NEIGHBOURS:
                    return []
                nearby = [other for cx in range(first[0], last[0]+1)
                          for cz in range(first[1], last[1]+1)
                          for other in self.grid.get((cx, cz), ())]
                if len(nearby) > MAX_NEIGHBOURS:
                    return []
                ambiguous = False
                for other in nearby:
                    if other not in poses:
                        poses[other] = self._world_heads(other)
                    for other_group, *pose in poses[other]:
                        # Two candidate windows can overlap even when their
                        # centre poses differ by more than one allowance.
                        if ((other != instance or other_group != group)
                                and math.dist((x, y, z), pose[:3]) <= 2.0 * POSITION_MATCH_M
                                and abs(math.remainder(yaw - pose[3], 2.0 * math.pi))
                                <= 2.0 * YAW_MATCH_RAD):
                            ambiguous = True
                            break
                    if ambiguous:
                        break
                if not ambiguous:
                    records.append(dict(group=group, pose=(x, y, z, yaw),
                                        **self.network._prefab_ownership[instance]))
                if len(records) > MAX_ROUTE_HEADS:
                    return []
        return records
