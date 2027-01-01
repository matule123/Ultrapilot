import logging
import os
import math
import time
import json
import tempfile
import threading
from functools import wraps
from sdk.base_plugin import BasePlugin
from core.navigation.route import Route
from core.steering_calibration import steering_calibration_from_settings
from core.steering_dynamics import STEERING_DYNAMICS_MAX_DT_S
from core.navigation.lane_trajectory import build_lane_trajectory
from core.navigation.drivable_surface import lane_path_fingerprint
from core.navigation.maneuver_reference import (
    ManeuverReferenceMux, active_reference_payload,
)
from core.navigation.evidence_worker import (
    ProductionEvidenceWorker, production_reference_rejection,
)
from core.navigation.route_diagnostics import (
    RouteBuildDiagnostics, classify_failure, dataset_fingerprint,
    export_anonymized_failure, route_failure_display_message,
    lane_change_payload, safe_diagnostic_call,
)
from core.navigation.runtime_preflight import CONFIDENCE_THRESHOLD
from core.steering_replay import bind_steering_calculation
from core.control_timing import CadenceMonitor, FrameGate
from core.navigation.navigation_intent import (
    CONTINUATION_CLASSES, NavigationBufferClass, NavigationBuildGuard,
    classify_navigation_buffer, ordered_common_prefix_overlap,
    ordered_suffix_prefix_overlap,
    snapshot_matches_navigation_intent,
)
from core.paths import app_dir
from core.longitudinal import curve_preview_horizon_m


def _measure_completed_tick(operation):
    """Carry one completed tick into the NEXT existing packet, diagnostic only.

    The published packet is immutable. Post-publication work and the scheduling
    gap belong to a separately sequenced prior tick, never to its SDK timestamp.
    One small record is replaced locally; no extra SDK/IPC reads or writes.
    """
    @wraps(operation)
    def run(self, *args, **kwargs):
        previous = getattr(self, '_previous_map_tick_timing', None)
        started, cpu = time.monotonic(), time.thread_time()
        record = dict(tick_sequence=(previous or {}).get('tick_sequence', 0)+1,
            started_at=started, previous_tick_sequence=(previous or {}).get('tick_sequence'),
            gap_since_previous_tick_s=(started-previous['finished_at'] if previous else None),
            published_packet=None)
        self._map_tick_execution = record
        try:
            return operation(self, *args, **kwargs)
        finally:
            record['finished_at'] = time.monotonic()
            record['thread_cpu_s'] = time.thread_time()-cpu
            publication = record['published_packet']
            record['after_publication_s'] = (record['finished_at']-publication['completed_at']
                                             if publication is not None else None)
            self._previous_map_tick_timing = record
    return run

# routes/ lives next to the app (works both from source and when frozen).
ROUTES_DIR = os.path.join(app_dir(), "routes")
MAP_EXPLORATION_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA") or app_dir(),
    "UltraPilot", "map-exploration.json")

# Controller/HUD/AR need a safe rolling horizon, not 50 000 control samples
# for an entire 100 km trip. The complete native GPS UID tuple remains the
# authoritative target signature; only live forward geometry is bounded.
RUNTIME_ROUTE_HORIZON_M = 8_000.0
RUNTIME_ROUTE_MAX_UIDS = 768
LANE_MATCH_GRACE_SECONDS = 0.30
LANE_MATCH_GRACE_FRAMES = 5
LANE_MATCH_MAX_DISPLACEMENT_M = 35.0


class Plugin(BasePlugin):
    """
    Coordinate-based navigation plugin.

    Replaces the old stub (which checked a never-set ``NAVIGATING`` state and a
    never-set ``truck_pos`` key, so it did nothing).  This version follows a
    polyline of world waypoints recorded straight from telemetry:

      * **Record** — breadcrumb ``truck_world_pos`` into a :class:`Route`.
      * **Replay** — steer along a loaded route via cross-track + heading error,
        publishing ``nav_steering`` / ``nav_active`` for the Autopilot to use.

    Commands arrive through shared state (set by the UI): ``nav_cmd`` (one of
    ``record`` / ``stop_record`` / ``load`` / ``clear`` / ``stop``) with an
    optional ``nav_arg`` (the route name).  The plugin consumes each command and
    clears ``nav_cmd`` back to ``None``.
    """

    NAME = "map"
    VERSION = "1.1.4"

    def on_start(self):
        logging.info("Map (navigation) plugin started.")
        self.enabled = True
        self.recording = None        # Route being recorded, or None
        self.active_route = None     # Route being followed, or None
        self.road_net = None         # RoadNetwork loaded from a downloaded map
        self._net_attempted = False  # tried to load the road network this run?
        self._net_loading = False    # background load in progress (don't re-enter)
        self._map_load_generation = 0
        self._diag_t = 0.0           # throttle for localization diagnostics
        self._roads_t = 0.0          # throttle nearby-road HUD publishing
        self._roads_pos = None
        self._roads_revision = int(self.sdk.get(
            "map_road_segments_revision", 0) or 0)
        # Perspective-HUD geometry is presentation-only.  Its prefab scan can
        # be expensive and must never own the navigation heartbeat tick.
        self._roads_loading = False
        self._roads_job_id = 0
        self._live_map_t = 0.0
        self._live_map_pos = None
        self._live_map_revision = int(self.sdk.get(
            "live_map_scene_revision", 0) or 0)
        # Wide live-map scene queries are presentation-only and can take
        # several seconds while a new region populates its lane caches.  They
        # must never run on the navigation tick that owns the 500 ms safety
        # heartbeat.
        self._live_map_loading = False
        self._live_map_job_id = 0
        self._exploration_fingerprint = None
        self._explored_road_uids = set()
        self._exploration_dirty = False
        self._exploration_save_t = 0.0
        self._exploration_save_running = False
        self._lane_signature = None
        self._rolling_route_refresh_needed = False
        self._lane_path = None
        self._lane_route = None
        self._lane_match = None
        self._lane_localization_current = False
        self._lane_loss_started_at = None
        self._lane_loss_frames = 0
        self._lane_authority_identity = None
        self._lane_revision = int(self.sdk.get(
            "lane_trajectory_revision", 0) or 0)
        self._navigation_log_seq = int(self.sdk.get(
            "navigation_log_seq", 0) or 0)
        # Diagnostic-only sequence. It binds Route inputs, local geometry and
        # output before another map tick can replace shared state.
        self._steering_packet_sequence = 0
        # Phase 5D owns reference selection only.  Route.steering below remains
        # the sole geometric controller and Autopilot retains the sole physical
        # SteeringDynamics/SteeringExecutor.
        self._maneuver_reference_mux = ManeuverReferenceMux()
        self._maneuver_evidence_worker = ProductionEvidenceWorker(
            self.sdk.get("maneuver_evidence_config", {}) or {})
        self._steering_frame_gate = FrameGate()
        self._steering_calculation_cadence = CadenceMonitor(60.0)
        self._last_steering_observation_timestamp = None
        self._last_steering_sdk_frame_us = None
        self._last_steering_frame_identity = None
        self._last_steering_observation_signature = None
        self._last_steering_calculation_at = None
        self._lane_failure_signature = None
        self._last_logged_lane_failure = None
        self._lane_retry_at = 0.0
        self._last_failed_route_diagnostic = None
        self._diagnostic_export_running = False
        self._build_guard = NavigationBuildGuard()
        self._build_tokens = {}
        if not isinstance(self.sdk.get("map_load_progress"), dict):
            self.sdk.set("map_load_progress", {
                "active": False,
                "percent": 0,
                "phase": "Čakám na mapu",
                "message": "Čakám na načítanie mapového datasetu.",
                "map_key": None,
                "generation": self._map_load_generation,
            })
        legacy_gps_evidence = bool(
            self.sdk.get("game_gps_navigation_active", False)
            or self.sdk.get("dest_city")
            or len(self._normalise_gps_uids(
                self.sdk.get("game_route_node_uids", ()) or ())) >= 2)
        if not self.sdk.get("navigation_intent_id") and legacy_gps_evidence:
            # Safe compatibility with an older engine/shared state. The modern
            # engine publishes this before the map worker needs it.
            legacy_intent = (self.sdk.get("nav_recalc_request")
                             or f"legacy-{time.time_ns()}")
            self.sdk.shared_state.update_batch({
                "navigation_intent_id": legacy_intent,
                "nav_recalc_request": legacy_intent,
            })
        # A plugin/process restart is not an explicit replay activation.
        # Manager-backed shared state can outlive this object, so discard only
        # stale recorded-route ownership while leaving a GPS snapshot intact.
        if self.sdk.get("navigation_source") == "recorded_route":
            self.sdk.shared_state.update_batch({
                "navigation_source": "none",
                "recorded_route_active": False,
                "nav_path": [], "nav_active": False,
                "nav_steering": 0.0, "nav_trajectory_revision": -1,
            })
        else:
            self.sdk.set("recorded_route_active", False)
        os.makedirs(ROUTES_DIR, exist_ok=True)
        self._publish_route_list()

    def on_stop(self):
        logging.info("Map (navigation) plugin stopped.")
        mux = getattr(self, "_maneuver_reference_mux", None)
        if mux is not None:
            mux.close()
        worker = getattr(self, "_maneuver_evidence_worker", None)
        if worker is not None:
            worker.close()
        self.sdk.shared_state.update_batch({
            "maneuver_production_evidence": None,
            "maneuver_reference_packet": {}, "maneuver_approach_packet": {},
        })
        self._roads_job_id += 1
        self._roads_loading = False
        self._live_map_job_id += 1
        self._live_map_loading = False
        self._save_map_exploration()
        self._deactivate_recorded_route(clear_outputs=True)

    def _load_map_exploration(self, fingerprint):
        """Load only road UIDs proven traversed under this exact dataset."""
        fingerprint = str(fingerprint or "unavailable")
        if fingerprint == self._exploration_fingerprint:
            return
        explored = set()
        try:
            with open(MAP_EXPLORATION_FILE, "r", encoding="utf-8") as stream:
                payload = json.load(stream)
            values = (payload.get("datasets", {}) or {}).get(fingerprint, ())
            for value in values:
                uid = int(value)
                if uid:
                    explored.add(uid)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            logging.warning("Live-map exploration history is unreadable: %s",
                            error)
        self._exploration_fingerprint = fingerprint
        self._explored_road_uids = explored
        self._exploration_dirty = False
        self.sdk.set("live_map_explored_road_count", len(explored))

    def _save_map_exploration(self):
        """Atomically persist the bounded, dataset-scoped road history."""
        if (not self._exploration_dirty
                or not self._exploration_fingerprint):
            return False
        fingerprint = self._exploration_fingerprint
        explored_snapshot = frozenset(self._explored_road_uids)
        temporary = None
        try:
            payload = {"version": 1, "datasets": {}}
            try:
                with open(MAP_EXPLORATION_FILE, "r",
                          encoding="utf-8") as stream:
                    current = json.load(stream)
                if isinstance(current, dict):
                    payload["datasets"] = dict(
                        current.get("datasets", {}) or {})
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                # Replace malformed presentation history; navigation data is
                # never stored in this file.
                payload["datasets"] = {}
            payload["datasets"][fingerprint] = [
                str(uid) for uid in sorted(explored_snapshot)
            ]
            directory = os.path.dirname(MAP_EXPLORATION_FILE) or "."
            os.makedirs(directory, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=".map-exploration-", suffix=".tmp", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, MAP_EXPLORATION_FILE)
            temporary = None
            # Do not lose a road recorded while the background writer was
            # serialising the previous snapshot.
            if (self._exploration_fingerprint == fingerprint
                    and frozenset(self._explored_road_uids)
                        == explored_snapshot):
                self._exploration_dirty = False
            return True
        except OSError as error:
            logging.warning("Live-map exploration history was not saved: %s",
                            error)
            return False
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _schedule_map_exploration_save(self):
        """Persist presentation history without blocking control publication."""
        if self._exploration_save_running or not self._exploration_dirty:
            return False
        import threading
        self._exploration_save_running = True

        def _worker():
            try:
                self._save_map_exploration()
            finally:
                self._exploration_save_running = False

        threading.Thread(target=_worker, name="MapExplorationSave",
                         daemon=True).start()
        return True

    def _record_explored_road(self):
        """Record the exact currently localized ordinary-road LaneId."""
        match = self._lane_match if self._lane_localization_current else None
        lane_id = getattr(match, "lane_id", None)
        if (lane_id is None or lane_id.prefab_token is not None
                or not int(lane_id.road_uid or 0)):
            return False
        uid = int(lane_id.road_uid)
        if uid in self._explored_road_uids:
            return False
        self._explored_road_uids.add(uid)
        self._exploration_dirty = True
        self.sdk.set("live_map_explored_road_count",
                     len(self._explored_road_uids))
        return True

    @staticmethod
    def _lane_id_payload(lane_id):
        if lane_id is None:
            return None
        return {
            "road_uid": int(lane_id.road_uid),
            "direction": int(lane_id.direction),
            "lane_index": int(lane_id.lane_index),
            "prefab_token": lane_id.prefab_token,
            "connector_index": lane_id.connector_index,
            "connector_path": list(lane_id.connector_path),
        }

    def _lane_runtime_metadata(self, lane_id):
        """Return immutable control metadata for the exact localized lane."""
        index = getattr(self.road_net, "_lane_id_index", {}) or {}
        segment = index.get(lane_id)
        if segment is None:
            return {"lane_width_m": None, "elevation_layer": None}
        try:
            width = float(segment.width_m)
            if not math.isfinite(width) or width <= 0.0:
                width = None
        except (TypeError, ValueError, OverflowError):
            width = None
        return {
            "lane_width_m": width,
            "elevation_layer": int(segment.elevation_layer),
        }

    def _lane_match_payload(self, match, revision):
        metadata = self._lane_runtime_metadata(match.lane_id)
        components = dict(match.score_components)
        # Lateral/heading displacement have explicit, lane-width-aware safety
        # gates in the autopilot. ``off_route`` can also be non-zero solely
        # because the game trimmed the passed UID prefix. Neither is evidence
        # that this same-revision, topology-confirmed LaneId became ambiguous.
        # Preserve the original confidence for ranking/diagnostics and publish
        # a separate identity-quality value for runtime authority.
        identity_penalty = sum(max(0.0, float(components.get(name, 0.0)))
                               for name in ("vertical", "derived_width"))
        authority_confidence = max(
            0.0, min(1.0, 1.0 - identity_penalty / 18.0))
        return {
            "revision": int(revision),
            "valid": True,
            "active_lane_id": self._lane_id_payload(match.lane_id),
            "point": [float(match.point.x), float(match.point.y),
                      float(match.point.z)],
            "lateral_error_m": float(match.lateral_error_m),
            "heading_error_rad": float(match.heading_error_rad),
            "vertical_error_m": float(match.vertical_error_m),
            "score": float(match.score),
            "confidence": float(match.confidence),
            "authority_confidence": float(authority_confidence),
            "score_components": components,
            "switch_reason": match.switch_reason,
            **metadata,
        }

    def _lane_corridor_payload(self, lane_path):
        """Ordered lane authority carried by one validated LanePath."""
        result, seen = [], set()
        for segment in getattr(lane_path, "segments", ()) or ():
            if segment.lane_id in seen:
                continue
            seen.add(segment.lane_id)
            result.append({
                "lane_id": self._lane_id_payload(segment.lane_id),
                "direction": int(segment.direction),
                "lane_index": int(segment.lane_index),
                "lane_type": str(segment.lane_type),
                "successor_kind": (str(segment.successors[0].kind)
                                   if segment.successors else None),
                "elevation_layer": int(segment.elevation_layer),
                "lane_width_m": float(segment.width_m),
                "lane_width_source": str(segment.width_source),
                "start_uid": int(segment.start_uid),
                "end_uid": int(segment.end_uid),
                "lane_change": lane_change_payload(segment.lane_change),
            })
        return result

    @staticmethod
    def _roundabout_speed_profile(snapshot, profile, progress):
        """Only topology-identified roundabouts in this immutable LanePath.

        The extra longitudinal ceiling never changes the curvature geometry.
        Ordinary prefabs are not inferred to be roundabouts from their shape.
        """
        result = dict(profile)
        result.pop('roundabout_entry_distance_m', None)
        distances = []
        for event in snapshot.get('turn_events', ()):
            if event.get('kind') != 'roundabout':
                continue
            try:
                start, end = float(event['start_s_m']), float(event['end_s_m'])
                if not all(math.isfinite(v) for v in (start, end, progress)):
                    continue
                distance = max(0., start - progress)
                if 0 <= start <= end and progress <= end and distance <= profile['horizon_m']:
                    distances.append(distance)
            except (KeyError, TypeError, ValueError):
                continue
        if distances:
            result['roundabout_entry_distance_m'] = min(distances)
        return result

    @staticmethod
    def _active_turn_speed_profile(route, snapshot, profile, progress, speed):
        if progress is None:
            return profile
        for event in snapshot.get("turn_events", ()):
            if event.get("kind") != "prefab":
                continue
            try:
                start = float(event["start_s_m"])
                end = float(event["end_s_m"])
            except (KeyError, TypeError, ValueError):
                continue
            if start <= progress < end:
                profile = route.retain_turn_curve_profile(
                    profile, progress, start, end, speed)
        return profile

    def _turn_events_payload(self, lane_path):
        """Publish one semantic event for each proven route manoeuvre.

        A prefab is commonly represented by several consecutive lane segments.
        Treating every segment as a separate turn made a single junction emit
        left/right/left instructions as the local curve changed sign.  Collapse
        the whole topology-owned run and derive its instruction from the entry
        and exit headings.  Lane-change segments remain separate because their
        immutable proof already names the requested side.

        A proven directed circulation component may cross prefab and road
        boundaries. Its selected exit owns one right-hand instruction with a
        gate after entry/the preceding exit. Neither total arc rotation nor
        steering creates that instruction; no centreline is modified.
        """
        points = tuple(getattr(lane_path, "points", ()) or ())
        segments = tuple(getattr(lane_path, "segments", ()) or ())
        from core.navigation.turn_maneuvers import events as circulation_events
        events, circulation_owned = circulation_events(
            getattr(self, 'road_net', None), lane_path, self._lane_id_payload)

        def owned_points(start_index, end_index):
            return [point for point in points
                    if start_index <= int(point.segment_index) <= end_index]

        def signed_heading_change(owned):
            return sum(
                (second.heading - first.heading + math.pi)
                % (2.0 * math.pi) - math.pi
                for first, second in zip(owned, owned[1:]))

        def lane_identity(lane_id):
            payload = self._lane_id_payload(lane_id)
            return tuple(sorted((payload or {}).items()))

        index = 0
        while index < len(segments):
            if index in circulation_owned:
                index += 1
                continue
            segment = segments[index]
            proof = getattr(segment, "lane_change", None)
            topology_owned = bool(
                segment.lane_type in ("prefab", "roundabout")
                or segment.lane_id.prefab_token not in (None, "graph"))
            if proof is not None:
                end_index = index
                kind = "lane_change"
            elif topology_owned:
                # A two-port authored connector may curve but has no selected
                # junction branch. It is not an automatic turn instruction.
                network = getattr(self, 'road_net', None)
                lane_data = (getattr(network, '_prefab_lane_data', {}).get(
                    segment.lane_id.prefab_token) or {})
                if lane_data and len(lane_data.get('nodes', ())) < 3:
                    index += 1
                    continue
                ports = lane_data.get('nodes', ())
                if (len(ports) == 3 and all(bool(p.get('input_lanes')) !=
                        bool(p.get('output_lanes')) for p in ports)):
                    # An unresolved one-way merge/split is not a turn inferred
                    # from its bend. Only the proven circulation path above
                    # nominates an exit for this special topology.
                    index += 1
                    continue
                end_index = index
                while end_index + 1 < len(segments):
                    following = segments[end_index + 1]
                    if (end_index+1 in circulation_owned or
                            (following.lane_id.prefab_token, following.lane_id.road_uid) !=
                            (segment.lane_id.prefab_token, segment.lane_id.road_uid)):
                        break
                    if getattr(following, "lane_change", None) is not None:
                        break
                    if not (following.lane_type in ("prefab", "roundabout")
                            or following.lane_id.prefab_token
                            not in (None, "graph")):
                        break
                    end_index += 1
                kind = ("roundabout" if any(
                    item.lane_type == "roundabout"
                    for item in segments[index:end_index + 1]) else "prefab")
            else:
                index += 1
                continue

            owned = owned_points(index, end_index)
            if len(owned) < 2:
                index = end_index + 1
                continue
            heading_change = signed_heading_change(owned)
            if proof is not None:
                direction = str(proof.direction)
            elif kind == "roundabout":
                # Typed single-prefab circulation also indicates its selected
                # exit, never entry/arc steering or total accumulated angle.
                direction = "right"
            else:
                # Side describes the selected authored entry/exit, not every
                # bend inside that connector or a wrapped total arc rotation.
                heading_change = ((owned[-1].heading-owned[0].heading+math.pi)
                                  % (2.*math.pi)-math.pi)
                if abs(heading_change) < math.radians(22.0):
                    index = end_index + 1
                    continue
                # ETS heading decreases for a right turn.
                direction = "right" if heading_change < 0.0 else "left"

            first_segment, last_segment = segments[index], segments[end_index]
            start_s, end_s = float(owned[0].s), float(owned[-1].s)
            source_id = (proof.source_lane_id if proof is not None
                         else first_segment.lane_id)
            target_id = (proof.target_lane_id if proof is not None
                         else last_segment.lane_id)
            prefab_token = (proof.prefab_token if proof is not None else
                            first_segment.lane_id.prefab_token)
            identity = (
                kind, direction, str(prefab_token or ""),
                lane_identity(source_id), lane_identity(target_id),
            )
            events.append({
                "event_id": repr(identity),
                "segment_index": int(index),
                "end_segment_index": int(end_index),
                "start_s_m": start_s,
                "end_s_m": end_s,
                # Junction/lane-change indication precedes entry. A roundabout
                # indication precedes only its proven exit.
                "signal_s_m": end_s if kind == "roundabout" else start_s,
                "indication_not_before_s_m": start_s if kind == "roundabout" else None,
                "direction": direction,
                "angle_deg": float(math.degrees(heading_change)),
                "kind": kind,
                "gps_pair_start": int(first_segment.gps_pair_index),
                "gps_pair_end": int(last_segment.gps_pair_index),
                "prefab_token": prefab_token,
                "source_lane_id": self._lane_id_payload(source_id),
                "target_lane_id": self._lane_id_payload(target_id),
            })
            index = end_index + 1
        return events

    def _next_lane_revision(self):
        shared_revision = int(self.sdk.get(
            "lane_trajectory_revision", 0) or 0)
        self._lane_revision = max(self._lane_revision, shared_revision) + 1
        return self._lane_revision

    def _next_route_build_revision(self):
        """Return the next publishable revision without reserving runtime state."""
        shared_revision = int(self.sdk.get(
            "lane_trajectory_revision", 0) or 0)
        return max(self._lane_revision, shared_revision) + 1

    def _route_build_environment(self):
        try:
            route_distance_m = float(
                self.sdk.get("game_route_distance", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            route_distance_m = 0.0
        return {
            "active_map_key": self.sdk.get("active_map_key"),
            "active_map_name": self.sdk.get("active_map_name"),
            "game_version": self.sdk.get("installed_game_version"),
            "dataset_fingerprint": self.sdk.get(
                "active_dataset_fingerprint", "unavailable") or "unavailable",
            "game_session_id": self.sdk.get("game_session_id"),
            "navigation_intent_id": self.sdk.get("navigation_intent_id"),
            "navigation_request_id": self.sdk.get("nav_recalc_request"),
            "navigation_buffer_classification": self.sdk.get(
                "navigation_buffer_classification"),
            "route_distance_m": route_distance_m,
            "truck_speed_mps": float(abs(
                self.sdk.get("truck_speed_ms", 0.0) or 0.0)),
            "road_speed_cap_kmh": float(
                self.sdk.get("road_speed_cap", 0.0) or 0.0),
        }

    def _route_build_input_key(self, build_uids, match):
        lane_key = (match.lane_id.sort_key() if match is not None else None)
        return (
            tuple(build_uids), lane_key,
            self.sdk.get("game_session_id"),
            self.sdk.get("active_map_key"),
            self.sdk.get("active_dataset_fingerprint"),
        )

    def _trimmed_start_requires_refresh(self, match):
        """Rebuild an inactive route whose proven first lane was trimmed ahead.

        This is not global projection reacquisition. Only the uniquely owned
        first lane, same deck and a pose behind its original trim qualify.
        Active/pending control must still reject an unreachable projection.
        """
        if (match is None or self._lane_path is None or self._lane_route is None
                or self.sdk.get("autopilot_active", False)
                or self.sdk.get("auto_drive_pending", False)):
            return False
        segments = self._lane_path.segments
        if (not segments or segments[0].lane_id != match.lane_id
                or sum(s.lane_id == match.lane_id for s in segments) != 1):
            return False
        first = segments[0]
        if (first.lane_change is not None or not first.centerline
                or self._lane_runtime_metadata(match.lane_id)["elevation_layer"]
                    != first.elevation_layer):
            return False
        start = first.centerline[0]
        dx, dz = match.point.x - start.x, match.point.z - start.z
        behind = dx * -math.sin(start.heading) + dz * -math.cos(start.heading)
        if behind >= 0.0:
            return False
        from core.navigation.route import AUTHORITY_PROJECTION_MAX_DISTANCE_M
        return math.hypot(dx, dz) > AUTHORITY_PROJECTION_MAX_DISTANCE_M

    def _new_route_diagnostics(self, uids, pos, altitude, heading,
                               started_monotonic=None, input_key=None):
        diagnostic = RouteBuildDiagnostics(
            self._next_route_build_revision(), uids,
            (float(pos[0]), float(altitude), float(pos[1])), float(heading),
            self._route_build_environment(),
            started_monotonic=started_monotonic)
        if input_key is not None:
            token = self._build_guard.begin(
                self.sdk.get("navigation_intent_id"), input_key,
                diagnostic.build_id)
            if token is None:
                return None
            self._build_tokens[diagnostic.build_id] = token
            logging.info(
                "Navigation buffer: classification=%s intent=%s build=%s "
                "revision=%s old_count=%d new_count=%d overlap=%d "
                "trimmed=%d extended=%d reason=validated route build scheduled",
                self.sdk.get("navigation_buffer_classification", "UNKNOWN"),
                self.sdk.get("navigation_intent_id"), diagnostic.build_id,
                diagnostic.revision,
                len((self.sdk.get("lane_trajectory", {}) or {}).get(
                    "source_gps_uids", ()) or ()), len(tuple(uids)),
                int(self.sdk.get("navigation_buffer_overlap", 0) or 0),
                int(self.sdk.get("navigation_buffer_trimmed", 0) or 0),
                int(self.sdk.get("navigation_buffer_extended", 0) or 0))
        return diagnostic

    def _remember_route_diagnostic(self, diagnostic, status,
                                   complete_input=True):
        record = (safe_diagnostic_call(diagnostic, "finish", status)
                  or getattr(diagnostic, "record", {}) or {})
        try:
            failure = record.get("failure") or {}
            summary = {
                "route_build_id": record.get("route_build_id"),
                "revision": record.get("revision"),
                "status": record.get("status", status),
                "failure_code": failure.get("code"),
                "failure_phase": failure.get("phase"),
                "message": failure.get("friendly_message"),
                "duration_ms": record.get("duration_ms"),
                "phases": [{
                    "name": phase.get("name"),
                    "status": phase.get("status"),
                    "duration_ms": phase.get("duration_ms"),
                } for phase in record.get("phases", ())],
            }
            self.sdk.set("route_diagnostic_last_result", summary)
            if status != "success":
                self._last_failed_route_diagnostic = record
        except Exception:
            # Diagnostic publication is never part of navigation authority.
            pass
        token = self._build_tokens.pop(
            getattr(diagnostic, "build_id", None), None)
        if complete_input:
            self._build_guard.finish(token)
        else:
            # A stale callback did not evaluate the current GPS input and may
            # not suppress its replacement build on the following tick.
            self._build_guard.abandon(token)
        return record

    def _fail_route_build(self, diagnostic, reason, uids, status=None):
        record = getattr(diagnostic, "record", {}) or {}
        failure = record.get("failure") or {}
        if failure.get("code") is None:
            safe_diagnostic_call(diagnostic, "fail_phase", "route_build", reason)
            failure = (getattr(diagnostic, "record", {}) or {}).get(
                "failure") or {}
        failure_code = failure.get("code") or classify_failure(
            "route_build", reason)
        failure_phase = failure.get("phase") or "route_build"
        friendly = (failure.get("friendly_message")
                    or route_failure_display_message(
                        failure_code, failure_phase, reason))
        safe_diagnostic_call(diagnostic, "start_phase", "publish_snapshot", {
            "valid": False, "failure_code": failure_code,
        })
        current = self.sdk.get("lane_trajectory", {}) or {}
        if (self._rolling_route_refresh_needed
                and current.get("valid", False)
                and current.get("navigation_intent_id")
                    == self.sdk.get("navigation_intent_id")):
            # A failed horizon refresh cannot erase the last validated
            # trajectory for the same intent. Control still depends on the
            # live LaneMatch; no stale steering is manufactured here.
            safe_diagnostic_call(diagnostic, "finish_phase", "publish_snapshot",
                                 details={
                "published_revision": current.get("revision"),
                "valid": True, "preserved_previous_snapshot": True,
                "point_count": len(current.get("points", ()) or ()),
            })
            self.sdk.shared_state.update_batch({
                "navigation_recalculating": False,
                "navigation_status": friendly,
                "navigation_failure_reason": str(reason),
            })
            self._publish_preserved_snapshot_liveness(
                current, self._lane_match)
            try:
                logging.error(
                    "Navigation horizon refresh failed: code=%s phase=%s "
                    "build=%s revision=%s technical_reason=%s; "
                    "preserving previous revision %s",
                    failure_code, failure_phase, diagnostic.build_id,
                    diagnostic.revision, reason, current.get("revision"))
            except Exception:
                pass
            self._remember_route_diagnostic(diagnostic, "failed")
            return current
        snapshot = self._publish_invalid_lane_trajectory(
            reason, uids, status or friendly,
            revision=diagnostic.revision,
            route_build_id=diagnostic.build_id,
            failure_code=failure_code,
            failure_phase=failure_phase)
        safe_diagnostic_call(diagnostic, "finish_phase", "publish_snapshot",
                             details={
            "published_revision": snapshot["revision"], "valid": False,
            "point_count": 0,
        })
        self._remember_route_diagnostic(diagnostic, "failed")
        return snapshot

    def _publish_preserved_snapshot_liveness(self, snapshot, match):
        """Refresh a preserved revision only for its proven live LaneId.

        A rolling-horizon rebuild may fail while the already published prefix
        remains valid.  The old code preserved that snapshot but stopped
        updating its heartbeat on duplicate failed inputs, causing a false
        ``map plugin heartbeat is stale`` shutdown.  Liveness is renewed only
        when the current LaneMatch is part of the immutable corridor; a match
        outside it remains fail-closed with an identity-specific reason.
        """
        try:
            revision = int(snapshot.get("revision", -1) or -1)
            current_revision = int(self.sdk.get(
                "lane_trajectory_revision", -2) or -2)
            lane_payload = self._lane_id_payload(
                match.lane_id if match is not None else None)
            in_corridor = any(
                entry.get("lane_id") == lane_payload
                for entry in (snapshot.get("lane_corridor", ()) or ()))
            accepted = bool(
                snapshot.get("valid", False)
                and revision == current_revision
                and snapshot_matches_navigation_intent(
                    self.sdk.shared_state, snapshot)
                and match is not None
                and in_corridor)
        except (TypeError, ValueError, OverflowError):
            accepted = False
            revision = int(self.sdk.get(
                "lane_trajectory_revision", -1) or -1)

        heartbeat = time.monotonic()
        if accepted:
            self._lane_match = match
            self._lane_localization_current = True
            self.sdk.shared_state.update_batch({
                "lane_match": self._lane_match_payload(match, revision),
                "lane_trajectory_heartbeat": heartbeat,
                "navigation_unreliable": False,
            })
            self._reset_lane_loss()
            return True

        reason = "live lane identity is outside the preserved GPS corridor"
        self._lane_localization_current = False
        self.sdk.shared_state.update_batch({
            "lane_match": {
                "revision": revision,
                "valid": False,
                "lateral_error_m": 0.0,
                "heading_error_rad": 0.0,
                "failure_reason": reason,
            },
            # The plugin is alive; authority is rejected by the invalid live
            # match above, not misreported as a dead heartbeat.
            "lane_trajectory_heartbeat": heartbeat,
            "nav_active": False,
            "nav_steering": 0.0,
            "navigation_unreliable": True,
            "navigation_failure_reason": reason,
        })
        return False

    def _finish_stale_route_build(self, diagnostic, reason,
                                  source_revision=None):
        safe_diagnostic_call(diagnostic, "fail_phase", "stale_revision", reason, {
            "source_revision": source_revision,
            "target_revision": diagnostic.revision,
            "current_revision": int(self.sdk.get(
                "lane_trajectory_revision", -1) or -1),
        })
        self._remember_route_diagnostic(
            diagnostic, "stale", complete_input=False)

    def _schedule_diagnostic_export(self):
        """At most one optional disk export; never serialize on the Map tick."""
        if (self._diagnostic_export_running
                or not self.sdk.get("route_diagnostic_export_request")):
            return
        self._diagnostic_export_running = True

        def export():
            try:
                self._handle_diagnostic_export()
            except Exception:
                logging.exception("Optional route diagnostic export failed")
            finally:
                self._diagnostic_export_running = False

        try:
            threading.Thread(target=export, daemon=True,
                             name="route-diagnostic-export").start()
        except Exception:
            self._diagnostic_export_running = False
            raise

    def _handle_diagnostic_export(self):
        request = self.sdk.get("route_diagnostic_export_request")
        if not request:
            return
        record = self._last_failed_route_diagnostic
        requested_id = None if request is True else str(request)
        if record is None or (requested_id and requested_id != str(
                record.get("route_build_id"))):
            result = {
                "ok": False,
                "message": "Požadovaný neúspešný výpočet už nie je dostupný.",
                "route_build_id": requested_id,
                "path": None,
            }
        else:
            try:
                path = export_anonymized_failure(record)
                result = {
                    "ok": True,
                    "message": "Anonymizovaná diagnostika bola uložená.",
                    "route_build_id": record["route_build_id"],
                    "path": path,
                }
                try:
                    logging.info(
                        "route-build diagnostic exported id=%s path=%s",
                        record["route_build_id"], path)
                except Exception:
                    pass
            except Exception as exc:
                try:
                    logging.exception(
                        "route-build diagnostic export failed: %s", exc)
                except Exception:
                    pass
                result = {
                    "ok": False,
                    "message": "Diagnostiku sa nepodarilo uložiť.",
                    "route_build_id": record.get("route_build_id"),
                    "path": None,
                }
        try:
            self.sdk.shared_state.update_batch({
                "route_diagnostic_export_request": None,
                "route_diagnostic_export_result": result,
            })
        except Exception:
            # Export reporting is optional and cannot gate route calculation.
            pass

    @staticmethod
    def _normalise_gps_uids(raw_uids):
        try:
            from core.navigation.road_network import _uid
            return tuple(_uid(uid) for uid in (raw_uids or ()) if _uid(uid))
        except Exception:
            return ()

    def _read_control_lane_snapshot(self):
        """One private, read-only-by-ownership copy per geometry publication.

        Public SDK reads still return independent mutable copies. Map never
        mutates a received snapshot: rebase/build create new dictionaries.
        Re-decoding the full geometry three times per control tick allocated
        thousands of containers solely to read an unchanged reference. Keep
        ONE owned copy, invalidate on every publication (including same-build
        rebases), and retain all later live identity/telemetry validation.
        Legacy publishers without a token cannot use this cache.
        """
        token = self.sdk.get('lane_trajectory_publication_token')
        cached = getattr(self, '_control_lane_snapshot', None)
        if token and cached is not None and cached[0] == token:
            return cached[1]
        snapshot = self.sdk.get('lane_trajectory', {}) or {}
        after = self.sdk.get('lane_trajectory_publication_token')
        self._control_lane_snapshot = (token, snapshot) if token and token == after else None
        return snapshot

    def _rebase_rolling_snapshot(self, snapshot, uids, request_id):
        """Rebind unchanged geometry to any proven continuation window."""
        old_uids = self._normalise_gps_uids(
            snapshot.get("source_gps_uids", ()) or ())
        uids = tuple(uids or ())
        intent_id = self.sdk.get("navigation_intent_id")
        classification, overlap, _trimmed, _extended, _reason = (
            classify_navigation_buffer(
                old_uids, uids, destination_present=True,
                old_destination=intent_id, new_destination=intent_id,
                old_context=(snapshot.get("source_game_session_id"),
                             snapshot.get("source_map_key"),
                             snapshot.get("source_dataset_fingerprint")),
                new_context=(self.sdk.get("game_session_id"),
                             self.sdk.get("active_map_key"),
                             self.sdk.get("active_dataset_fingerprint"))))
        if (not snapshot.get("valid", False)
                or classification not in CONTINUATION_CLASSES
                or classification == NavigationBufferClass.TEMPORARILY_UNAVAILABLE
                or snapshot.get("request_id") != request_id
                or snapshot.get("navigation_intent_id", request_id) != intent_id
                or not snapshot.get("route_build_id")
                or snapshot.get("source_game_session_id")
                    != self.sdk.get("game_session_id")
                or snapshot.get("source_map_key")
                    != self.sdk.get("active_map_key")
                or snapshot.get("source_dataset_fingerprint")
                    != self.sdk.get("active_dataset_fingerprint")):
            return None, False
        covered = self._normalise_gps_uids(
            snapshot.get("covered_gps_uids", ()) or ())
        covered_overlap = ordered_suffix_prefix_overlap(covered, uids)
        prefix_contraction = False
        if covered_overlap < min(2, len(covered), len(uids)):
            common_prefix = ordered_common_prefix_overlap(covered, uids)
            prefix_contraction = bool(
                classification == NavigationBufferClass.OVERLAPPING_CONTINUATION
                and len(uids) < len(covered)
                # Three ordered UIDs prove two directed edges.  A two-node
                # fragment proves only one edge and is too short to retain an
                # older geometry snapshot across a changed horizon.
                and common_prefix >= 3
                and len(uids) - common_prefix <= 1)
            if prefix_contraction:
                covered_overlap = common_prefix
        if covered_overlap < min(2, len(covered), len(uids)):
            # The truck advanced beyond the geometry horizon. Old points no
            # longer prove the current route and must not be retained.
            return None, False
        remaining_covered = (covered[:covered_overlap] if prefix_contraction
                             else covered[-covered_overlap:])
        rebased = dict(snapshot)
        rebased["source_gps_uids"] = [int(uid) for uid in uids]
        rebased["covered_gps_uids"] = [int(uid) for uid in remaining_covered]
        rebased["navigation_intent_id"] = intent_id
        capacity = max(2, int(snapshot.get(
            "covered_gps_uid_capacity", len(covered)) or len(covered)))
        rebased["covered_gps_uid_capacity"] = capacity
        horizon_complete = bool(
            snapshot.get("route_horizon_complete", False)
            and covered_overlap == len(uids))
        rebased["route_horizon_complete"] = horizon_complete
        refresh_needed = bool(
            not horizon_complete
            and len(remaining_covered) <= max(2, capacity // 3))
        return rebased, refresh_needed

    def _horizon_continuity_reason(self, snapshot, previous_path,
                                   new_path, build_uids, match):
        """Empty means a replacement horizon is topologically proven."""
        if not snapshot.get("valid", False):
            return ""
        if snapshot.get("navigation_intent_id") != self.sdk.get(
                "navigation_intent_id"):
            return "navigation intent changed during horizon refresh"
        covered = self._normalise_gps_uids(
            snapshot.get("covered_gps_uids", ()) or ())
        overlap_count = ordered_suffix_prefix_overlap(covered, build_uids)
        if overlap_count < 2:
            return "horizon refresh has no ordered common UID edge"
        shared_sequence = covered[-overlap_count:]
        shared_uid_edges = set(zip(shared_sequence, shared_sequence[1:]))
        old_segments = tuple(getattr(previous_path, "segments", ()) or ())
        new_segments = tuple(getattr(new_path, "segments", ()) or ())
        if not old_segments or not new_segments:
            return "horizon refresh lacks LaneSegment identity"
        old_by_id = {segment.lane_id: segment for segment in old_segments}
        new_by_id = {segment.lane_id: segment for segment in new_segments}
        common = [(old_by_id[segment.lane_id], segment)
                  for segment in new_segments if segment.lane_id in old_by_id]
        if not common:
            # A progressively confirmed adjacent-lane change can legitimately
            # replace every remaining LaneId on a long parallel road. It is
            # proven without a chord only when old and new segments describe
            # the same directed GPS edge, road item and elevation layer.
            new_live = new_by_id.get(
                match.lane_id if match is not None else None)
            lateral_anchor = next((old for old in old_segments
                if (match is not None
                    and match.switch_reason == "lane_change_confirmed"
                    and new_live is not None
                    and old.lane_id.prefab_token is None
                    and new_live.lane_id.prefab_token is None
                    and old.lane_id.road_uid == new_live.lane_id.road_uid
                    and old.direction == new_live.direction
                    and old.elevation_layer == new_live.elevation_layer
                    and abs(old.lane_index - new_live.lane_index) == 1
                    and (old.start_uid, old.end_uid) in shared_uid_edges
                    and (new_live.start_uid, new_live.end_uid)
                        == (old.start_uid, old.end_uid))), None)
            if lateral_anchor is None:
                return "horizon refresh has no common LaneId"
            return ""
        proven_common = [(old, new) for old, new in common
                         if (old.start_uid, old.end_uid) in shared_uid_edges
                         and (new.start_uid, new.end_uid)
                             == (old.start_uid, old.end_uid)]
        if not proven_common:
            return "horizon refresh has no common LaneId on the shared UID edge"
        if match is not None and match.lane_id not in new_by_id:
            return "live LaneId is outside the newly validated horizon"
        for old, new in proven_common:
            if (old.direction != new.direction
                    or old.elevation_layer != new.elevation_layer
                    or old.lane_index != new.lane_index):
                return "common LaneId changed direction, lane or elevation layer"
        return ""

    def _game_gps_navigation_present(self, *, include_snapshot=True):
        """Return whether the game owns navigation, independent of UID health.

        UID count alone is insufficient: the native route buffer can be empty
        or rejected while a destination still exists.  During that interval a
        recorded route must remain disarmed rather than becoming a fallback.
        The redundant compatibility checks also keep fail-closed behaviour
        with older engine state and across inter-process update boundaries.
        """
        if bool(self.sdk.get("game_gps_navigation_active", False)):
            return True
        if bool(self.sdk.get("navigation_arrival_pending", False)):
            return True
        if self.sdk.get("dest_city"):
            return True
        try:
            if float(self.sdk.get("game_route_distance", 0.0) or 0.0) > 0.0:
                return True
        except (TypeError, ValueError, OverflowError):
            return True
        if len(self._normalise_gps_uids(
                self.sdk.get("game_route_node_uids", []) or [])) >= 2:
            return True
        if include_snapshot:
            snapshot = self._read_control_lane_snapshot()
            if len(self._normalise_gps_uids(
                    snapshot.get("source_gps_uids", []) or [])) >= 2:
                return True
        return False

    def _deactivate_recorded_route(self, *, clear_outputs=False, reason=None):
        """Disarm replay so it cannot resume after a GPS ownership interval."""
        was_active = getattr(self, "active_route", None) is not None
        self.active_route = None
        payload = {"recorded_route_active": False}
        if self.sdk.get("navigation_source") == "recorded_route":
            payload["navigation_source"] = "none"
        if clear_outputs:
            payload.update({
                "nav_path": [], "nav_active": False,
                "nav_steering": 0.0, "nav_trajectory_revision": -1,
                "path_curvature_radius": None,
                "path_curve_distance_m": None,
                "path_curve_signed_curvature": 0.0,
            })
        shared_state = getattr(self.sdk, "shared_state", None)
        if shared_state is not None and hasattr(shared_state, "update_batch"):
            shared_state.update_batch(payload)
        else:
            for key, value in payload.items():
                self.sdk.set(key, value)
        if was_active and reason:
            logging.info("Navigation: recorded route disarmed: %s", reason)

    def _runtime_gps_window(self, uids):
        """Return an ordered, bounded prefix for live control geometry.

        Missing nodes are retained so the lane builder reports the precise
        topology error instead of silently skipping an authoritative GPS UID.
        """
        uids = tuple(uids or ())
        if len(uids) <= 2 or self.road_net is None:
            return uids
        selected = [uids[0]]
        distance = 0.0
        for start_uid, end_uid in zip(uids, uids[1:]):
            selected.append(end_uid)
            start = self.road_net.nodes.get(start_uid)
            end = self.road_net.nodes.get(end_uid)
            if start is None or end is None:
                break
            distance += math.hypot(end[0] - start[0], end[1] - start[1])
            if (distance >= RUNTIME_ROUTE_HORIZON_M
                    or len(selected) >= RUNTIME_ROUTE_MAX_UIDS):
                break
        return tuple(selected)

    def _build_is_current(self, uids, revision, request_id=None,
                          diagnostic=None):
        token = (self._build_tokens.get(diagnostic.build_id)
                 if diagnostic is not None else None)
        return bool(
            self._normalise_gps_uids(
                self.sdk.get("game_route_node_uids", []) or []) == tuple(uids)
            and int(self.sdk.get("lane_trajectory_revision", -1) or -1)
                == int(revision)
            and self.sdk.get("nav_recalc_request") == request_id
            and (diagnostic is None or self._build_guard.may_publish(token)))

    def _reset_lane_loss(self):
        self._lane_loss_started_at = None
        self._lane_loss_frames = 0

    def _snapshot_identity_mismatch(self, snapshot, uids, request_id):
        """Return why a valid snapshot no longer belongs to this authority."""
        if not snapshot.get("valid", False):
            return ""
        checks = (
            (snapshot.get("request_id") == request_id,
             "GPS calculation request changed"),
            (snapshot.get("navigation_intent_id", request_id)
                == self.sdk.get("navigation_intent_id"),
             "navigation intent changed"),
            (bool(snapshot.get("route_build_id")),
             "route build identity is missing"),
            (snapshot.get("source_game_session_id")
                == self.sdk.get("game_session_id"),
             "game session changed"),
            (snapshot.get("source_map_key")
                == self.sdk.get("active_map_key"),
             "map dataset changed"),
            (snapshot.get("source_dataset_fingerprint")
                == self.sdk.get("active_dataset_fingerprint"),
             "map dataset fingerprint changed"),
        )
        mismatch = next((reason for valid, reason in checks if not valid), "")
        if mismatch:
            return mismatch
        identity = (
            snapshot.get("navigation_intent_id", snapshot.get("request_id")),
            snapshot.get("request_id"), snapshot.get("route_build_id"),
            snapshot.get("source_game_session_id"),
            snapshot.get("source_map_key"),
            snapshot.get("source_dataset_fingerprint"),
        )
        if (self._lane_authority_identity is not None
                and identity != self._lane_authority_identity):
            return "route snapshot identity changed"
        return ""

    def _lane_match_displacement(self, pos, altitude):
        if self._lane_match is None:
            return float("inf")
        point = self._lane_match.point
        return math.dist(
            (float(pos[0]), float(altitude), float(pos[1])),
            (float(point.x), float(point.y), float(point.z)))

    def _publish_invalid_lane_trajectory(self, reason, uids=(), status=None,
                                         log_failure=True, revision=None,
                                         route_build_id=None,
                                         failure_code=None,
                                         failure_phase=None):
        if route_build_id is None:
            # An external authority/session/teleport invalidation supersedes a
            # previously completed input. A subsequent identical UID window
            # must be allowed one fresh validated build. Failed build results
            # pass their build ID and remain deduplicated by the guard.
            self._build_guard.reset_intent(
                self.sdk.get("navigation_intent_id"))
        revision = (self._next_lane_revision() if revision is None
                    else int(revision))
        self._lane_revision = max(self._lane_revision, revision)
        snapshot = {
            "revision": revision, "valid": False, "confidence": 0.0,
            "active_lane_id": None, "lane_match": None,
            "points": [], "display_points": [], "distance_m": 0.0,
            "failure_reason": str(reason or "Navigačná trajektória nie je platná"),
            "source_gps_uids": [int(uid) for uid in uids],
            "request_id": self.sdk.get("nav_recalc_request"),
            "navigation_intent_id": self.sdk.get("navigation_intent_id"),
            "route_build_id": route_build_id,
            "failure_code": failure_code,
        }
        gps_navigation_present = self._game_gps_navigation_present(
            include_snapshot=False)
        navigation_source = (
            "gps_lane" if gps_navigation_present
            else "recorded_route" if getattr(self, "active_route", None) is not None
            else "none")
        self.sdk.shared_state.update_batch({
            "lane_trajectory_revision": revision,
            "lane_trajectory": snapshot,
            "nav_path": [], "map_path": [],
            "nav_active": False, "nav_steering": 0.0,
            "nav_trajectory_revision": -1,
            "navigation_unreliable": True,
            "navigation_failure_reason": snapshot["failure_reason"],
            "navigation_source": navigation_source,
        })
        display_failure = route_failure_display_message(
            failure_code, failure_phase, reason)
        if status:
            technical = str(status)
            friendly = (display_failure
                        if failure_code else
                        "Trasu sa nepodarilo bezpečne zostaviť"
                        if any(word in technical.lower() for word in
                               ("geometry gap", "lane transition", "laneconnection",
                                "topology", "corridor edge"))
                        else technical)
            self.sdk.set("navigation_status", friendly)
        technical_reason = snapshot["failure_reason"]
        if log_failure:
            failure_signature = (tuple(int(uid) for uid in uids), technical_reason)
            if getattr(self, "_last_logged_lane_failure", None) != failure_signature:
                self._last_logged_lane_failure = failure_signature
                try:
                    logging.error(
                        "Navigation calculation failed: code=%s phase=%s "
                        "build=%s revision=%d gps_uid_count=%d "
                        "technical_reason=%s",
                        failure_code or "UNCLASSIFIED",
                        failure_phase or "unclassified", route_build_id,
                        revision, len(tuple(uids)), technical_reason)
                except Exception:
                    pass
                self._navigation_log_seq += 1
                self.sdk.shared_state.update_batch({
                    "navigation_log_seq": self._navigation_log_seq,
                    "navigation_log_event": {
                        "seq": self._navigation_log_seq,
                        "level": "ERROR",
                        "message": (display_failure
                                    if failure_code else
                                    "Výpočet navigácie zlyhal. Podrobnosti sú v logu."),
                    },
                })
        self._lane_path = None
        self._lane_route = None
        self._lane_authority_identity = None
        return snapshot

    def _update_lane_trajectory(self, pos, heading, observation_altitude=None):
        """Build and atomically publish the sole GPS lane trajectory snapshot."""
        raw_uids = self.sdk.get("game_route_node_uids", []) or []
        uids = self._normalise_gps_uids(raw_uids)
        signature = uids
        rebased_this_tick = False
        if signature != self._lane_signature:
            current_snapshot = self._read_control_lane_snapshot()
            old_window = self._normalise_gps_uids(
                current_snapshot.get("source_gps_uids", ()) or ())
            observed_class, _observed_overlap, _, _, _ = (
                classify_navigation_buffer(
                    old_window, uids, destination_present=True,
                    old_destination=current_snapshot.get(
                        "navigation_intent_id"),
                    new_destination=self.sdk.get("navigation_intent_id"),
                    old_context=(
                        current_snapshot.get("source_game_session_id"),
                        current_snapshot.get("source_map_key"),
                        current_snapshot.get(
                            "source_dataset_fingerprint")),
                    new_context=(self.sdk.get("game_session_id"),
                                 self.sdk.get("active_map_key"),
                                 self.sdk.get(
                                     "active_dataset_fingerprint"))))
            rebased, refresh_needed = self._rebase_rolling_snapshot(
                current_snapshot, uids, self.sdk.get("nav_recalc_request"))
            if rebased is not None:
                self._lane_signature = signature
                self._rolling_route_refresh_needed = bool(refresh_needed)
                self.sdk.shared_state.update_batch({
                    "lane_trajectory": rebased,
                    "nav_path": list(rebased.get("display_points", ()) or ()),
                    "map_path": list(rebased.get("points", ()) or ()),
                    "nav_trajectory_revision": rebased.get("revision", -1),
                })
                self._lane_authority_identity = (
                    rebased.get("navigation_intent_id"),
                    rebased["request_id"], rebased["route_build_id"],
                    rebased["source_game_session_id"],
                    rebased["source_map_key"],
                    rebased["source_dataset_fingerprint"],
                )
                # Do not return here.  A rolling SDK window is compatible
                # only with the immutable LanePath, not proof that the
                # *current* truck pose has been localised for this map tick.
                # Returning before LaneLocator used to leave nav_active false
                # for one to three control ticks at ordinary road/prefab
                # boundaries, despite unchanged intent/revision/build.  Carry
                # the rebased snapshot through the normal live-localisation
                # and command publication path below; no previous steering
                # value is held and no authority check is relaxed.
                rebased_this_tick = True
            else:
                # Only an unrebased input change invalidates live
                # localisation.  A proven rolling prefix is the same route
                # occurrence, so clearing LaneLocator.previous here would
                # throw away the very hysteresis needed at a prefab boundary.
                self._lane_signature = signature
                self._rolling_route_refresh_needed = False
                self._lane_match = None
                self._lane_localization_current = False
                self._reset_lane_loss()
                self._lane_failure_signature = None
                self._lane_retry_at = 0.0
                locator = getattr(self.road_net, "_runtime_lane_locator", None)
                if locator is not None:
                    locator.previous = None
                declared_class = self.sdk.get(
                    "navigation_buffer_classification")
                incompatible_change = bool(
                    observed_class in {
                        NavigationBufferClass.TRUE_REROUTE,
                        NavigationBufferClass.SESSION_OR_DATASET_CHANGED,
                    }
                    or declared_class in {
                        NavigationBufferClass.TRUE_REROUTE.value,
                        NavigationBufferClass.SESSION_OR_DATASET_CHANGED.value,
                        NavigationBufferClass.DESTINATION_REMOVED.value,
                    })
                if (current_snapshot.get("valid", False)
                        and not incompatible_change):
                    # A compatible window must never erase a usable
                    # trajectory. A horizon refresh below can replace it only
                    # after validation.
                    self._rolling_route_refresh_needed = True
                elif current_snapshot.get("valid", False):
                    self._publish_invalid_lane_trajectory(
                        "GPS navigation intent changed", uids,
                        "Načítavam GPS trasu", log_failure=False)
                elif (current_snapshot.get("navigation_intent_id")
                        != self.sdk.get("navigation_intent_id")):
                    self._publish_invalid_lane_trajectory(
                        "Načítavam GPS trasu", uids, "Načítavam GPS trasu",
                        log_failure=False)
                self.sdk.set(
                    "navigation_recalculating", bool(len(uids) >= 2))
        if len(uids) < 2:
            return None
        if self.road_net is None or not self.road_net.loaded:
            self.sdk.set("navigation_status", "Načítavam GPS trasu")
            return None

        build_uids = self._runtime_gps_window(uids)
        altitude = float(observation_altitude if observation_altitude is not None
                         else self.sdk.get("truck_altitude", 0.0) or 0.0)
        current = self._read_control_lane_snapshot()
        previous_lane_path = self._lane_path
        build_revision = int(self.sdk.get(
            "lane_trajectory_revision", -1) or -1)
        build_request = self.sdk.get("nav_recalc_request")
        identity_mismatch = self._snapshot_identity_mismatch(
            current, uids, build_request)
        if identity_mismatch:
            self._lane_match = None
            self._lane_localization_current = False
            self._reset_lane_loss()
            locator = getattr(self.road_net, "_runtime_lane_locator", None)
            if locator is not None:
                locator.previous = None
            self._publish_invalid_lane_trajectory(
                identity_mismatch, uids, identity_mismatch,
                log_failure=False)
            return None
        if (current.get("valid", False) and self._lane_match is not None
                and self._lane_match_displacement(pos, altitude)
                    > LANE_MATCH_MAX_DISPLACEMENT_M):
            # A normal tick, including the longest measured route build, stays
            # below this spatial bound. Crossing it is a teleport/session jump,
            # not hysteresis: remove authority before acquiring a fresh lane.
            self._lane_match = None
            self._lane_localization_current = False
            self._reset_lane_loss()
            locator = getattr(self.road_net, "_runtime_lane_locator", None)
            if locator is not None:
                locator.previous = None
            self._publish_invalid_lane_trajectory(
                "Vehicle position changed discontinuously", uids,
                "GPS route is being recalculated", log_failure=False)
            return None
        # A rebase may announce that a later horizon refresh is due, but its
        # just-published immutable prefix is already valid.  Localise and
        # publish this control tick first; the next tick can perform the
        # expensive replacement build without creating a transient zero
        # steering packet at the UID boundary.
        needs_build = bool(
            (self._rolling_route_refresh_needed and not rebased_this_tick)
            or not current.get("valid", False))
        failure_signature = (uids, str(current.get("failure_reason", "")))
        # Re-localise on the authoritative lane each tick. Moving between the
        # already validated LaneSegments updates only live localisation; it is
        # not a reason to rebuild the same trajectory.
        locator = getattr(self.road_net, "_runtime_lane_locator", None)
        if locator is None:
            from core.navigation.lane_model import LaneLocator
            locator = self.road_net._runtime_lane_locator = LaneLocator(self.road_net)
        locator_started = time.monotonic()
        diagnostic_requested = needs_build
        locator_capture = {} if diagnostic_requested else None
        authoritative_segments = (
            tuple(getattr(previous_lane_path, "segments", ()) or ())
            if current.get("valid", False) else ())
        match = locator.locate((pos[0], altitude, pos[1]), heading, build_uids,
                               self._lane_match, diagnostics=locator_capture,
                               authoritative_segments=authoritative_segments)
        if not self._build_is_current(uids, build_revision, build_request):
            if diagnostic_requested:
                diagnostic = self._new_route_diagnostics(
                    uids, pos, altitude, heading, locator_started)
                safe_diagnostic_call(diagnostic, "start_phase", "LaneLocator")
                safe_diagnostic_call(diagnostic, "observe_locator",
                                     locator_capture, match)
                self._finish_stale_route_build(
                    diagnostic, "GPS revision changed during LaneLocator",
                    build_revision)
            return None
        # A confirmed move to an adjacent lane (or a proven topology
        # transition) changes lane-centre geometry. Create a validated
        # same-intent snapshot instead of steering against the old lane or
        # accepting a live LaneId outside its immutable corridor.
        match_lane_payload = self._lane_id_payload(
            match.lane_id if match is not None else None)
        match_in_corridor = any(
            entry.get("lane_id") == match_lane_payload
            for entry in (current.get("lane_corridor", ()) or ()))
        lane_authority_refresh = bool(
            match is not None and current.get("valid", False)
            and not match_in_corridor
            and match.switch_reason in {
                "lane_change_confirmed", "topology_transition"})
        trimmed_start_refresh = bool(
            current.get("valid", False) and match_in_corridor
            and self._trimmed_start_requires_refresh(match))
        if lane_authority_refresh or trimmed_start_refresh:
            needs_build = True
            self._rolling_route_refresh_needed = True
            if locator_capture is None:
                locator_capture = {}
                locator.locate(
                    (pos[0], altitude, pos[1]), heading, build_uids,
                    self._lane_match, diagnostics=locator_capture,
                    diagnostic_mode=True,
                    authoritative_segments=authoritative_segments)
            diagnostic_requested = True
        diagnostic = None
        if diagnostic_requested:
            input_key = self._route_build_input_key(build_uids, match)
            if lane_authority_refresh:
                # Returning to a lane used earlier in the same intent is a
                # different replacement of the current corridor, not a
                # duplicate callback from that earlier completed build.
                input_key += (
                    "lane-authority-refresh",
                    current.get("route_build_id"),
                )
            if trimmed_start_refresh:
                input_key += ("trimmed-start-refresh", current.get("route_build_id"))
            if self._build_guard.input_completed(
                    self.sdk.get("navigation_intent_id"), input_key):
                if current.get("valid", False):
                    self._publish_preserved_snapshot_liveness(current, match)
                return self._lane_path if current.get("valid", False) else None
            diagnostic = self._new_route_diagnostics(
                uids, pos, altitude, heading, locator_started,
                input_key=input_key)
            if diagnostic is None:
                if current.get("valid", False):
                    self._publish_preserved_snapshot_liveness(current, match)
                return self._lane_path if current.get("valid", False) else None
            safe_diagnostic_call(diagnostic, "start_phase", "LaneLocator")
        if match is None:
            self._lane_localization_current = False
            if not needs_build:
                # The GPS target and its validated geometry are unchanged.
                # A single noisy/off-centre localisation sample must stop
                # steering, but must not erase the route from HUD/AR/map or
                # manufacture a new trajectory revision.  The explicit
                # out-of-gate errors keep every control consumer fail-closed
                # until LaneLocator confirms the lane again.
                now = time.monotonic()
                if self._lane_loss_started_at is None:
                    self._lane_loss_started_at = now
                    self._lane_loss_frames = 0
                self._lane_loss_frames += 1
                # Geometry and destination identity remain valid. Loss of the
                # live LaneMatch removes control authority atomically, but it
                # is not permission to rebuild the same LanePath or invent a
                # new intent. Keep previous-match hysteresis for reacquisition.
                self.sdk.shared_state.update_batch({
                    "lane_match": {
                        "revision": self._lane_revision,
                        "valid": False,
                        "lateral_error_m": 0.0,
                        "heading_error_rad": 0.0,
                        "failure_reason": "live lane localization unavailable",
                    },
                    "lane_trajectory_heartbeat": time.monotonic(),
                    "nav_active": False,
                    "nav_steering": 0.0,
                    "navigation_unreliable": True,
                    "navigation_failure_reason": (
                        "Live lane localization is temporarily unavailable"),
                })
                return self._lane_path
            if self._lane_failure_signature == failure_signature:
                # Same intent/window and same failed input: observe localisation
                # on later ticks, but do not schedule another identical build.
                return None
            if diagnostic is None:
                diagnostic = self._new_route_diagnostics(
                    uids, pos, altitude, heading, locator_started)
                safe_diagnostic_call(diagnostic, "start_phase", "LaneLocator")
                locator_capture = {}
                locator.locate(
                    (pos[0], altitude, pos[1]), heading, build_uids,
                    self._lane_match, diagnostics=locator_capture,
                    diagnostic_mode=True,
                    authoritative_segments=authoritative_segments)
            outcome = locator_capture.get("outcome", "no_match")
            safe_diagnostic_call(diagnostic, "observe_locator",
                                 locator_capture, None)
            technical_reason = (
                "LaneLocator found ambiguous candidate lanes"
                if outcome == "ambiguous" else
                "LaneLocator found no candidate satisfying route, distance, "
                "heading, elevation and topology gates")
            safe_diagnostic_call(
                diagnostic, "fail_phase", "LaneLocator", technical_reason,
                locator_capture,
                duration_ms=(time.monotonic() - locator_started) * 1000.0)
            failure_time = time.monotonic()
            snapshot = self._fail_route_build(
                diagnostic, technical_reason, uids)
            self._lane_failure_signature = (
                uids, str(snapshot.get("failure_reason", "")))
            self._lane_retry_at = failure_time + 1.0
            return None
        if diagnostic is not None:
            safe_diagnostic_call(diagnostic, "observe_locator",
                                 locator_capture, match)
            safe_diagnostic_call(diagnostic, "finish_phase", "LaneLocator",
                                 details={
                "outcome": "matched",
                "lane_id": self._lane_id_payload(match.lane_id),
                "confidence": float(match.confidence),
                "score_components": dict(match.score_components),
            })
        self._lane_match = match
        self._lane_localization_current = True
        if not needs_build and self._lane_path is not None:
            # Keep the geometry snapshot immutable. Runtime localization and
            # liveness are published separately under the same revision.
            self.sdk.set("lane_match", self._lane_match_payload(
                match, self._lane_revision))
            self.sdk.shared_state.update_batch({
                "lane_trajectory_heartbeat": time.monotonic(),
                "navigation_unreliable": False,
                "navigation_failure_reason": "",
            })
            self._reset_lane_loss()
            return self._lane_path

        # A manager-backed valid snapshot can survive a plugin restart while
        # the in-process Route/LanePath objects do not. Rebuilding that missing
        # runtime object is still one real calculation and therefore needs its
        # own build id and target revision.
        if diagnostic is None:
            input_key = self._route_build_input_key(build_uids, match)
            if self._build_guard.input_completed(
                    self.sdk.get("navigation_intent_id"), input_key):
                if current.get("valid", False):
                    self._publish_preserved_snapshot_liveness(current, match)
                return self._lane_path if current.get("valid", False) else None
            diagnostic = self._new_route_diagnostics(
                uids, pos, altitude, heading, locator_started,
                input_key=input_key)
            if diagnostic is None:
                if current.get("valid", False):
                    self._publish_preserved_snapshot_liveness(current, match)
                return self._lane_path if current.get("valid", False) else None
            safe_diagnostic_call(diagnostic, "start_phase", "LaneLocator")
            locator_capture = {}
            locator.locate(
                (pos[0], altitude, pos[1]), heading, build_uids,
                self._lane_match, diagnostics=locator_capture,
                diagnostic_mode=True,
                authoritative_segments=authoritative_segments)
            safe_diagnostic_call(diagnostic, "observe_locator",
                                 locator_capture, match)
            safe_diagnostic_call(
                diagnostic, "finish_phase", "LaneLocator", details={
                "outcome": "matched_runtime_rebuild",
                "lane_id": self._lane_id_payload(match.lane_id),
                "confidence": float(match.confidence),
                "score_components": dict(match.score_components),
            }, duration_ms=(time.monotonic()-locator_started)*1000.0)

        self.sdk.set("navigation_status", "Vyberám jazdné pruhy")
        try:
            design_speed_mps = max(
                abs(float(self.sdk.get("truck_speed_ms", 0.0) or 0.0)),
                float(self.sdk.get("road_speed_cap", 0.0) or 0.0) / 3.6,
            )
            lane_path, _ = self.road_net.build_lane_path(
                build_uids, pos, heading, altitude=altitude, start_match=match,
                diagnostics=diagnostic, speed_mps=design_speed_mps)
        except Exception as exc:
            failure_time = time.monotonic()
            technical_reason = (
                f"{type(exc).__name__} while building LanePath: {exc}")
            try:
                logging.exception("route-build failed unexpectedly: %s",
                                  technical_reason)
            except Exception:
                pass
            safe_diagnostic_call(diagnostic, "fail_phase", "route_build",
                                 technical_reason, {
                "failure_code": "INTERNAL_ERROR",
            })
            snapshot = self._fail_route_build(
                diagnostic, technical_reason, uids)
            self._lane_failure_signature = (
                uids, str(snapshot.get("failure_reason", "")))
            self._lane_retry_at = failure_time + 1.0
            return None
        if not self._build_is_current(
                uids, build_revision, build_request, diagnostic):
            self._finish_stale_route_build(
                diagnostic, "GPS revision changed while building LanePath",
                build_revision)
            return None
        if not lane_path.valid:
            failure_time = time.monotonic()
            snapshot = self._fail_route_build(
                diagnostic, lane_path.failure_reason, uids)
            self._lane_failure_signature = (
                uids, str(snapshot.get("failure_reason", "")))
            self._lane_retry_at = failure_time + 1.0
            return None
        self.sdk.set("navigation_status", "Vytváram trajektóriu")
        try:
            trajectory = build_lane_trajectory(
                lane_path, spacing_m=2.0, diagnostics=diagnostic)
        except Exception as exc:
            failure_time = time.monotonic()
            technical_reason = (
                f"{type(exc).__name__} while building trajectory: {exc}")
            try:
                logging.exception("route-build failed unexpectedly: %s",
                                  technical_reason)
            except Exception:
                pass
            safe_diagnostic_call(
                diagnostic, "fail_phase", "build_lane_trajectory",
                technical_reason, {
                "failure_code": "INTERNAL_ERROR",
            })
            snapshot = self._fail_route_build(
                diagnostic, technical_reason, uids)
            self._lane_failure_signature = (
                uids, str(snapshot.get("failure_reason", "")))
            self._lane_retry_at = failure_time + 1.0
            return None
        if not trajectory.valid:
            failure_time = time.monotonic()
            snapshot = self._fail_route_build(
                diagnostic, trajectory.failure_reason, uids)
            self._lane_failure_signature = (
                uids, str(snapshot.get("failure_reason", "")))
            self._lane_retry_at = failure_time + 1.0
            return None
        continuity_reason = self._horizon_continuity_reason(
            current, previous_lane_path, trajectory, build_uids, match)
        if continuity_reason:
            safe_diagnostic_call(
                diagnostic, "fail_phase", "connect_lane_sequence",
                continuity_reason, {"failure_code": "TOPOLOGY_NO_CONNECTION"})
            snapshot = self._fail_route_build(
                diagnostic, continuity_reason, uids)
            self._lane_failure_signature = (
                uids, str(snapshot.get("failure_reason", "")))
            return previous_lane_path
        if not self._build_is_current(
                uids, build_revision, build_request, diagnostic):
            self._finish_stale_route_build(
                diagnostic, "GPS revision changed after trajectory validation",
                build_revision)
            return None
        revision = diagnostic.revision
        live_match_payload = self._lane_match_payload(match, revision)
        lane_corridor = self._lane_corridor_payload(trajectory)
        turn_events = self._turn_events_payload(trajectory)
        from core.navigation.prefab_signals import prepare_signal_passages
        signal_passages = prepare_signal_passages(self.road_net, trajectory)
        from core.actor_motion import prepare_prefab_motion
        actor_motion = prepare_prefab_motion(self.road_net, trajectory)
        control_points = [[float(p.x), float(p.y), float(p.z)]
                          for p in trajectory.points]
        elevation_by_lane = {
            segment.lane_id: int(segment.elevation_layer)
            for segment in trajectory.segments
        }
        point_authorities = []
        for point in trajectory.points:
            lane_identity = (point.lane_id.sort_key()
                             if point.lane_id is not None else None)
            elevation_layer = None
            if 0 <= int(point.segment_index) < len(trajectory.segments):
                elevation_layer = int(
                    trajectory.segments[point.segment_index].elevation_layer)
            elif point.lane_id in elevation_by_lane:
                elevation_layer = elevation_by_lane[point.lane_id]
            point_authorities.append((lane_identity, elevation_layer))
        # Phase 4 requires controller, HUD and AR to consume geometrically
        # identical authoritative points. A redrawn 4 m chord can deviate from
        # a curved 2 m polyline, so publish the validated control samples to all
        # three consumers. Display resampling remains an offline/API facility,
        # not a second runtime geometry.
        display_points = [list(point) for point in control_points]
        snapshot = {
            "revision": revision, "valid": True,
            # Current map widths describe lane placement. They do not prove
            # a usable lateral corridor for trailer compensation. Candidates
            # from trailer_guidance stay offline until independent lane-edge
            # evidence and the existing 5D live gates are available.
            "trailer_guidance": {
                "status": "nadchádzanie neaktívne",
                "reference_mode": "global_lane",
                "failure_reason": "MISSING_CONFIRMED_USABLE_LANE_CORRIDOR",
                "runtime_authorized": False,
            },
            "confidence": float(min(trajectory.confidence, match.confidence)),
            "confidence_components": {
                "locator": float(match.confidence),
                "trajectory": float(trajectory.confidence),
                "locator_score": float(match.score),
                "locator_score_components": dict(match.score_components),
                "threshold": CONFIDENCE_THRESHOLD,
            },
            "active_lane_id": self._lane_id_payload(match.lane_id),
            "lane_corridor": lane_corridor,
            "turn_events": turn_events,
            "signal_passages": signal_passages,
            "actor_motion": actor_motion,
            "lane_match": dict(live_match_payload),
            "points": control_points, "display_points": display_points,
            "distance_m": float(trajectory.distance_m), "failure_reason": "",
            "source_gps_uids": [int(uid) for uid in uids],
            "covered_gps_uids": [int(uid) for uid in build_uids],
            "covered_gps_uid_capacity": len(build_uids),
            "route_horizon_complete": len(build_uids) == len(uids),
            "request_id": build_request,
            "navigation_intent_id": self.sdk.get("navigation_intent_id"),
            "route_build_id": diagnostic.build_id,
            "source_game_session_id": self.sdk.get("game_session_id"),
            "source_map_key": self.sdk.get("active_map_key"),
            "source_dataset_fingerprint": self.sdk.get(
                "active_dataset_fingerprint"),
            "failure_code": None,
            "lane_path_fingerprint": lane_path_fingerprint(trajectory),
        }
        # One shared-state assignment publishes one coherent geometry revision.
        safe_diagnostic_call(diagnostic, "start_phase", "publish_snapshot", {
            "valid": True, "point_count": len(control_points),
        })
        self.sdk.shared_state.update_batch({
            "lane_trajectory_revision": revision,
            "lane_trajectory": snapshot,
            "nav_path": display_points,
            "map_path": control_points,
            "nav_trajectory_revision": revision,
            "lane_trajectory_heartbeat": time.monotonic(),
            "lane_match": live_match_payload,
            "navigation_source": "gps_lane",
            "recorded_route_active": False,
            # A new revision must never coexist with steering derived from the
            # previous geometry. The control branch publishes the new command
            # only after constructing Route from these exact points.
            "nav_active": False,
            "nav_steering": 0.0,
        })
        self._lane_revision = max(self._lane_revision, revision)
        self._lane_authority_identity = (
            snapshot["navigation_intent_id"], snapshot["request_id"],
            snapshot["route_build_id"], snapshot["source_game_session_id"],
            snapshot["source_map_key"],
            snapshot["source_dataset_fingerprint"],
        )
        self.sdk.set("navigation_unreliable", False)
        self.sdk.set("navigation_failure_reason", "")
        self.sdk.set("navigation_recalculating", False)
        self.sdk.set("navigation_status", "Navigácia pripravená")
        self._navigation_log_seq += 1
        self.sdk.shared_state.update_batch({
            "navigation_log_seq": self._navigation_log_seq,
            "navigation_log_event": {
                "seq": self._navigation_log_seq,
                "level": "INFO",
                "message": (
                    f"Navigácia vypočítaná: {len(control_points)} bodov, "
                    f"{trajectory.distance_m:.1f} m, "
                    f"spoľahlivosť {snapshot['confidence']:.3f}."),
            },
        })
        self._lane_path = trajectory
        self._lane_route = Route(
            control_points, name="gps-lane-trajectory",
            point_authorities=point_authorities)
        self._lane_failure_signature = None
        self._rolling_route_refresh_needed = False
        self._last_logged_lane_failure = None
        self._lane_retry_at = 0.0
        self._reset_lane_loss()
        safe_diagnostic_call(diagnostic, "finish_phase", "publish_snapshot",
                             details={
            "published_revision": revision, "valid": True,
            "point_count": len(control_points),
            "nav_path_point_count": len(display_points),
        })
        self._remember_route_diagnostic(diagnostic, "success")
        return trajectory

    # --- Helpers --------------------------------------------------------------
    def _publish_route_list(self):
        try:
            names = sorted(f[:-5] for f in os.listdir(ROUTES_DIR) if f.endswith(".json"))
        except Exception:
            names = []
        self.sdk.set("nav_routes", names)

    @staticmethod
    def _driving_line(points, offset):
        """Return the visible lane-centre line used by the controller.

        HUD and AR must show the same right-of-centre target that steering
        follows, not the raw road centre through a median.
        """
        points = [tuple(p[:2]) for p in points]
        if len(points) < 2 or abs(offset) < 0.05:
            return points
        shifted = []
        for index, point in enumerate(points):
            a = points[max(0, index - 1)]
            b = points[min(len(points) - 1, index + 1)]
            dx, dz = b[0] - a[0], b[1] - a[1]
            length = math.hypot(dx, dz)
            if length < 0.1:
                shifted.append(point)
            else:
                shifted.append((point[0] - dz / length * offset,
                                point[1] + dx / length * offset))
        return shifted

    @staticmethod
    def _distance_window(points, metres=220.0):
        """Keep a physical look-ahead distance, independent of point density."""
        points = list(points)
        if len(points) < 2:
            return points
        result, travelled = [points[0]], 0.0
        for point in points[1:]:
            travelled += math.dist(tuple(result[-1][:2]), tuple(point[:2]))
            result.append(point)
            if travelled >= metres:
                break
        return result

    def _handle_command(self, pos):
        cmd = self.sdk.get("nav_cmd")
        if not cmd:
            return
        arg = self.sdk.get("nav_arg") or "route"
        self.sdk.set("nav_cmd", None)

        if cmd == "record":
            self.recording = Route(name=arg)
            if pos:
                self.recording.add_point(pos[0], pos[1])
            logging.info("Navigation: started recording '%s'.", arg)

        elif cmd == "stop_record":
            if self.recording and len(self.recording) >= 2:
                path = os.path.join(ROUTES_DIR, f"{self.recording.name}.json")
                self.recording.save(path)
                logging.info("Navigation: saved route '%s' (%d points).",
                             self.recording.name, len(self.recording))
                self._publish_route_list()
            self.recording = None

        elif cmd == "load":
            if self._game_gps_navigation_present():
                self._deactivate_recorded_route(clear_outputs=False)
                message = "Recorded route cannot start while game GPS is active"
                self.sdk.shared_state.update_batch({
                    "navigation_status": message,
                    "nav_command_result": {
                        "command": "load", "route": arg,
                        "ok": False, "message": message,
                    },
                })
                logging.info(
                    "Navigation: ignored recorded route '%s'; game GPS owns navigation.",
                    arg)
                return
            path = os.path.join(ROUTES_DIR, f"{arg}.json")
            try:
                self.active_route = Route.load(path)
                self.sdk.set("nav_command_result", {
                    "command": "load", "route": arg, "ok": True,
                    "message": f"Recorded route '{arg}' loaded.",
                })
                logging.info("Navigation: loaded route '%s' (%d points).",
                             arg, len(self.active_route))
                self.sdk.set("tts_message", f"Route {arg} loaded. Navigation active.")
            except Exception as e:
                logging.error("Navigation: failed to load '%s': %s", arg, e)
                self._deactivate_recorded_route(clear_outputs=True)
                self.sdk.set("nav_command_result", {
                    "command": "load", "route": arg, "ok": False,
                    "message": f"Recorded route '{arg}' could not be loaded.",
                })

        elif cmd in ("clear", "stop"):
            self._deactivate_recorded_route(clear_outputs=True)
            self.sdk.set("nav_command_result", {
                "command": cmd, "ok": True,
                "message": "Recorded navigation stopped.",
            })
            logging.info("Navigation: stopped.")

        elif cmd == "switch_map":
            self._deactivate_recorded_route(clear_outputs=True)
            self._map_load_generation += 1
            self.road_net = None
            self._net_attempted = False
            self._net_loading = False
            self._lane_signature = None
            self._rolling_route_refresh_needed = False
            self._lane_path = None
            self._lane_route = None
            self._lane_match = None
            self._lane_localization_current = False
            self._reset_lane_loss()
            self._lane_failure_signature = None
            self._last_logged_lane_failure = None
            self._lane_retry_at = 0.0
            self._build_guard = NavigationBuildGuard()
            self._build_tokens = {}
            self._roads_pos = None
            self._roads_job_id += 1
            self._roads_loading = False
            self._live_map_pos = None
            self._live_map_job_id += 1
            self._live_map_loading = False
            # Invalidate control geometry before publishing any map metadata;
            # another process must never observe a switched dataset alongside
            # steering from the previous one.
            self._publish_invalid_lane_trajectory(
                "Map dataset is changing", (),
                "Načítavam zvolenú mapu", log_failure=False)
            self._roads_revision += 1
            self.sdk.shared_state.update_batch({
                "navigation_intent_id": None,
                "nav_recalc_request": None,
                "navigation_buffer_classification":
                    NavigationBufferClass.SESSION_OR_DATASET_CHANGED.value,
                "navigation_buffer_available": False,
                "game_gps_navigation_active": False,
                "game_route_node_uids": [],
                "game_route_points": [],
                "game_route_meta": [],
                "active_map_key": None,
                "active_map_name": None,
                "active_dataset_fingerprint": "unavailable",
                "map_path": [],
                "map_road_segments": [],
                "map_road_segments_revision": self._roads_revision,
                "live_map_road_segments": [],
                "live_map_scene_polygons": [],
                "live_map_scene_features": [],
                "live_map_scene_revision": self._live_map_revision + 1,
                "live_map_scene_center": None,
                "live_map_scene_radius_m": 0.0,
                "live_map_scene_counts": {
                    "roads": 0, "areas": 0, "features": 0},
                "lane_match": None,
                "nav_command_result": None,
                "map_load_progress": {
                    "active": True,
                    "percent": 0,
                    "phase": "Pripravujem mapový dataset",
                    "message": "Pripravujem mapový dataset — 0 %",
                    "map_key": arg,
                    "generation": self._map_load_generation,
                },
            })
            self._live_map_revision += 1
            self.sdk.set("map_status", f"Loading map dataset {arg}...")
            logging.info("Navigation: switching map dataset to %s.", arg)

    def _schedule_live_map_scene(self, pos, altitude):
        """Build broad presentation geometry without blocking navigation.

        The worker captures both the network and map generation.  A result
        from an old dataset or a superseded job is discarded instead of being
        published into the current live-map revision.
        """
        if getattr(self, "_live_map_loading", False):
            return False
        net = self.road_net
        if net is None or not getattr(net, "loaded", False):
            return False

        import threading
        request_pos = (float(pos[0]), float(pos[1]))
        request_altitude = float(altitude)
        generation = self._map_load_generation
        self._live_map_job_id = getattr(self, "_live_map_job_id", 0) + 1
        job_id = self._live_map_job_id
        self._live_map_loading = True

        def _worker():
            try:
                # Keep a 2 km cached presentation tile around the truck.
                # MapView can display up to a 1.85 km radius, while the generous
                # margin lets the truck move for several seconds without a
                # rebuild.  This publishes more surrounding roads but avoids
                # the former CPU-heavy scan after every 18 metres.
                roads = net.live_map_segments_3d_near(
                    request_pos, radius=2000.0, limit=16000,
                    altitude=request_altitude)
                road_payload = []
                for (a, b, kind, lanes, divided, dash_on, pillar,
                     rail_post, half_width, suppress_markings, path_key,
                     path_index) in roads:
                    road_uid_getter = getattr(
                        net, "live_map_road_uid", lambda _path_key: None)
                    road_uid = road_uid_getter(path_key)
                    road_payload.append([
                        list(a), list(b), kind, lanes, divided, dash_on,
                        pillar, rail_post, half_width, suppress_markings,
                        path_key, path_index,
                        net.live_map_road_type(
                            path_key, lanes=lanes, divided=divided),
                        bool(road_uid in self._explored_road_uids),
                    ])
                polygon_payload = [
                    [[list(point) for point in points], colour, z_index]
                    for points, colour, z_index in
                    net.live_map_polygons_near(
                        request_pos, radius=2000.0, limit=3000)
                ]
                feature_payload = [list(feature) for feature in
                                   net.map_features_near(
                                       request_pos, radius=2000.0, limit=1800)]

                if (job_id != self._live_map_job_id
                        or generation != self._map_load_generation
                        or self.road_net is not net):
                    return
                self._live_map_revision += 1
                self.sdk.shared_state.update_batch({
                    "live_map_road_segments": road_payload,
                    "live_map_scene_polygons": polygon_payload,
                    "live_map_scene_features": feature_payload,
                    "live_map_scene_revision": self._live_map_revision,
                    "live_map_scene_center": list(request_pos),
                    "live_map_scene_radius_m": 2000.0,
                    "live_map_scene_counts": {
                        "roads": len(road_payload),
                        "areas": len(polygon_payload),
                        "features": len(feature_payload),
                    },
                })
                self._live_map_pos = request_pos
            except Exception as e:
                logging.debug("Live-map scene error: %s", e)
            finally:
                if job_id == self._live_map_job_id:
                    self._live_map_loading = False

        threading.Thread(target=_worker, name="LiveMapScene", daemon=True).start()
        return True

    def _schedule_hud_road_scene(self, pos, altitude, anchor_lane_id=None):
        """Build the perspective road/prefab mesh off the navigation tick."""
        if getattr(self, "_roads_loading", False):
            return False
        net = self.road_net
        if net is None or not getattr(net, "loaded", False):
            return False

        import threading
        request_pos = (float(pos[0]), float(pos[1]))
        request_altitude = float(altitude)
        generation = self._map_load_generation
        self._roads_job_id = getattr(self, "_roads_job_id", 0) + 1
        job_id = self._roads_job_id
        self._roads_loading = True

        def _worker():
            try:
                roads = net.hud_segments_3d_near(
                    # The camera clips at 210 m. A much wider 950-chord scene
                    # made dense roundabout prefabs expensive to repaint and
                    # could starve visible HUD updates as a route appeared.
                    request_pos, radius=230.0, limit=600,
                    altitude=request_altitude,
                    anchor_lane_id=anchor_lane_id)
                payload = [[list(a), list(b), kind, lanes, divided,
                            dash_on, pillar, rail_post, half_width,
                            suppress_markings, path_key, path_index]
                           for a, b, kind, lanes, divided, dash_on,
                           pillar, rail_post, half_width, suppress_markings,
                           path_key, path_index in roads]
                if (job_id != self._roads_job_id
                        or generation != self._map_load_generation
                        or self.road_net is not net):
                    return
                self._roads_revision += 1
                self.sdk.shared_state.update_batch({
                    "map_road_segments": payload,
                    "map_road_segments_revision": self._roads_revision,
                })
                self._roads_pos = request_pos
            except Exception as exc:
                logging.debug("HUD road geometry error: %s", exc)
            finally:
                if job_id == self._roads_job_id:
                    self._roads_loading = False

        threading.Thread(target=_worker, name="HudRoadScene",
                         daemon=True).start()
        return True

    def _load_road_net(self):
        """Load the downloaded road network once, in the background (non-blocking).

        The full ETS2 map is ~1.1 M nodes / 250 k segments and takes ~20 s to
        parse, so we must NOT do it on the engine tick thread (that would freeze
        the whole autopilot).  Instead we kick off a worker thread once; while it
        runs the truck keeps its current safe state. The network resolves the
        node UIDs supplied by the in-game GPS; it never invents a route.
        """
        if self.road_net is not None and self.road_net.loaded:
            return
        if self._net_attempted or self._net_loading:
            return
        self._net_attempted = True
        self._net_loading = True
        try:
            import threading
            generation = self._map_load_generation

            def _worker():
                try:
                    from core.navigation import map_data
                    from core.navigation.road_network import RoadNetwork
                    from core.settings.manager import SettingsManager
                    datasets = map_data.list_datasets()
                    downloaded = [d for d in datasets if d["downloaded"]]
                    if not downloaded:
                        self.sdk.set("map_status", "No map downloaded yet.")
                        return
                    # Choose the map: prefer the user's last selection (settings),
                    # otherwise fall back to the first downloaded dataset.
                    sm = SettingsManager()
                    wanted = (sm.get("selected_map") or "").strip()
                    _game_path, installed_version = map_data.installed_ets2()
                    chosen = map_data.choose_downloaded_for_game(
                        datasets, installed_version, wanted)
                    if chosen is None:
                        reason = (f"Selected map {wanted} is not ready. "
                                  f"Create or download a dataset for ETS2 "
                                  f"{installed_version} first.")
                        self.sdk.set("navigation_unreliable", True)
                        self.sdk.set("map_status", reason)
                        self._publish_invalid_lane_trajectory(
                            reason, (), reason, log_failure=False,
                            failure_code="DATASET_VERSION_MISMATCH")
                        logging.error("Navigation: %s", reason)
                        return
                    if chosen["key"] != wanted:
                        logging.info(
                            "Navigation: ETS2 changed to %s; selected exact "
                            "compatible dataset %s instead of %s.",
                            installed_version, chosen["key"], wanted or "none")
                        sm.set("selected_map", chosen["key"])
                        self.sdk.set("selected_map", chosen["key"])
                    if generation != self._map_load_generation:
                        return
                    compatible, installed_version, reason = \
                        map_data.compatible_with_installed_game(chosen["key"])
                    self.sdk.set("installed_game_version", installed_version)
                    if not compatible:
                        self.sdk.set("navigation_unreliable", True)
                        self.sdk.set("map_status", reason)
                        self._publish_invalid_lane_trajectory(
                            reason, (), reason, log_failure=False,
                            failure_code="DATASET_VERSION_MISMATCH")
                        logging.error("Navigation: %s", reason)
                        return
                    self.sdk.set("active_map_key", chosen["key"])
                    self.sdk.set("active_map_name",
                                 chosen.get("name") or chosen["key"])
                    data_dir = map_data.dataset_dir(chosen["key"])
                    fingerprint = dataset_fingerprint(data_dir)
                    self.sdk.set("active_dataset_fingerprint", fingerprint)
                    self._load_map_exploration(fingerprint)
                    self.sdk.set("map_status",
                                 f"Loading road network ({chosen['key']})…")
                    def _load_progress(fraction, phase):
                        if generation != self._map_load_generation:
                            return
                        percent = max(0, min(100, int(round(
                            float(fraction) * 100.0))))
                        message = f"{phase} — {percent} %"
                        self.sdk.shared_state.update_batch({
                            "map_status": message,
                            "map_load_progress": {
                                "active": percent < 100,
                                "percent": percent,
                                "phase": str(phase),
                                "message": message,
                                "map_key": chosen["key"],
                                "generation": generation,
                            },
                        })

                    _load_progress(0.0, "Pripravujem mapový dataset")
                    net = RoadNetwork()
                    if net.load(data_dir, progress_cb=_load_progress):
                        if generation != self._map_load_generation:
                            logging.info(
                                "Navigation: discarded stale map load for %s.",
                                chosen["key"])
                            return
                        self.road_net = net
                        stats = net.load_statistics()
                        ready = ("Mapa je pripravená ("
                                 f"{stats['nodes']:,} uzlov, "
                                 f"{stats['roads']:,} ciest, "
                                 f"{stats['prefabs']:,} prefabov). "
                                 "Čakám na hernú GPS trasu.").replace(",", " ")
                        self.sdk.shared_state.update_batch({
                            "map_status": ready,
                            "map_load_progress": {
                                "active": False,
                                "percent": 100,
                                "phase": "Mapa je pripravená",
                                "message": ready,
                                "map_key": chosen["key"],
                                "generation": generation,
                            },
                        })
                        logging.info("Navigation: road network loaded engine-side "
                                     "(%d segments, key=%s).", len(net.segments), chosen["key"])
                    else:
                        # Allow a retry on the next run, not this one.
                        self._net_attempted = False
                        self.sdk.set("navigation_unreliable", True)
                        self.sdk.shared_state.update_batch({
                            "map_status": "Mapové dáta sa nedajú načítať.",
                            "map_load_progress": {
                                "active": False, "percent": 0,
                                "phase": "Načítanie zlyhalo",
                                "message": "Mapové dáta sa nedajú načítať.",
                                "map_key": chosen["key"],
                                "generation": generation,
                            },
                        })
                        self._publish_invalid_lane_trajectory(
                            "Map data is unreadable", (),
                            "Map data is unreadable", log_failure=False,
                            failure_code="INTERNAL_ERROR")
                except Exception as e:
                    logging.error("Navigation: engine-side road network load failed: %s", e)
                    self.sdk.set("navigation_unreliable", True)
                    self.sdk.set("map_status", f"Map load error: {e}")
                    self.sdk.set("map_load_progress", {
                        "active": False, "percent": 0,
                        "phase": "Načítanie zlyhalo",
                        "message": f"Chyba načítania mapy: {e}",
                        "generation": generation,
                    })
                    self._publish_invalid_lane_trajectory(
                        f"Map load error: {e}", (),
                        f"Map load error: {e}", log_failure=False,
                        failure_code="INTERNAL_ERROR")
                finally:
                    if generation == self._map_load_generation:
                        self._net_loading = False

            threading.Thread(target=_worker, name="RoadNetLoader", daemon=True).start()
        except Exception as e:
            logging.error("Navigation: could not start road network loader: %s", e)
            self._net_loading = False

    def _lane_offset(self):
        """How far (metres) to drive to the RIGHT of the road centreline.

        ETS2 is right-hand traffic, so the autopilot must hold the right lane —
        driving the bare centreline put it in the oncoming lane („protismer").

        The full lateral strategy — right-lane baseline, lane-change requests,
        AND the adaptive trailer-aware swing-wide nudge — is owned by the
        **drivepolicy** plugin, which publishes ``drive_lane_offset``. We prefer
        that when present (it's the coherent combined plan). Fallbacks, in order:
        a manual ``lane_offset_m`` override, then the 2.7 m right-lane default.
        This keeps the map plugin a geometry follower, not a strategist."""
        drv = self.sdk.get("drive_lane_offset", None)
        if drv is not None:
            try:
                # The map graph is commonly the centre line of the whole road.
                # Keep the truck in the right-hand lane, but never accept a
                # large transient lane-change offset while following GPS.
                return max(-2.2, min(2.2, float(drv)))
            except (TypeError, ValueError):
                pass
        v = self.sdk.get("lane_offset_m", None)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
        # 1.8 m is one half-lane: enough to stay out of the centre/median while
        # remaining safe on narrow roads and exact prefab lane curves.
        return 1.8

    def _publish_road_type(self, pos):
        self._publish_road_constraint(pos, getattr(self, '_road_type_observation', {}) or {})

    def _confirmed_road_class(self, pos, observation, binding):
        """Use only the current route occurrence, never an adjacent arm."""
        path = getattr(self, "_lane_path", None)
        match = getattr(self, "_lane_match", None)
        identity = getattr(self, "_lane_authority_identity", None)
        if (not getattr(self, "_lane_localization_current", False)
                or not match or not getattr(path, "valid", False)
                or not identity or not binding[4] or not binding[6]
                or self._lane_revision != binding[5]
                or identity != (binding[4], binding[4], binding[6], *binding[1:4])):
            return None
        xyz = observation.get("tractor_position")
        if (not isinstance(xyz, (list, tuple)) or len(xyz) != 3
                or tuple(pos) != (xyz[0], xyz[2])):
            return None
        hits = [i for i, lane in enumerate(path.segments)
                if lane.lane_id == match.lane_id]
        if len(hits) != 1:
            return None
        index = hits[0]
        lane = path.segments[index]
        # Preparation may have received a different frame. Confirm the
        # actual publication pose against the same directed 3-D lane.
        from core.navigation.lane_model import LaneLocator, LaneLocatorConfig
        limits = LaneLocatorConfig()
        projection = LaneLocator._project(xyz, lane)
        heading = observation.get("tractor_heading")
        if (projection is None or heading is None
                or not projection[0] <= limits.max_lateral_m
                or not abs(xyz[1] - projection[1].y) <= limits.max_vertical_m
                or not abs((heading - projection[1].heading + math.pi)
                           % (2 * math.pi) - math.pi) <= limits.max_heading_rad):
            return None
        looks = self.road_net.road_looks
        if lane.lane_id.prefab_token is None:
            return looks.get(lane.road_look_token)
        if index == 0 or index + 1 == len(path.segments):
            return None
        before, after = path.segments[index - 1], path.segments[index + 1]
        if (not lane.connector_curve_indices
                or before.lane_id.prefab_token or after.lane_id.prefab_token
                or not self.road_net._lane_boundary_is_continuous(before, lane)
                or not self.road_net._lane_boundary_is_continuous(lane, after)):
            return None
        entry, exit_look = looks.get(before.road_look_token), looks.get(after.road_look_token)
        if not entry or not exit_look:
            return None
        # Retain the lower class cap through any real transition.
        return min((entry, exit_look), key=self._road_class_cap)

    @staticmethod
    def _road_class_cap(look):
        return {"motorway": 90, "expressway": 80,
                "local": 60 if look.get("lanes", 1) >= 2 else 50,
                "dirt": 35}.get(look.get("type", "local"), 70)

    def _publish_road_constraint(self, pos, observation, *, reuse_prepared=False):
        """Classify the road under the truck and publish a speed cap.

        Slows the autopilot on narrow/local/dirt sectors (the „poľné / úzke
        cesty" behaviour) while leaving motorways at full speed. ACC reads
        ``road_speed_cap`` (km/h) and never exceeds it. Cheap no-op when the
        road network isn't loaded yet."""
        net = self.road_net
        if net is None or not getattr(net, "loaded", False) or not pos:
            return
        from core.longitudinal import context, publish
        binding = context(self.sdk.shared_state)
        rt = self._confirmed_road_class(pos, observation, binding)
        if not rt:
            prepared = getattr(self, '_prepared_road_class', None)
            if (reuse_prepared and prepared and prepared[0] is net
                    and prepared[1] == tuple(pos)):
                rt = prepared[2]
            else:
                rt = net.road_type_at(pos)
                self._prepared_road_class = (net, tuple(pos), rt)
        if not rt:
            return
        rtype = rt.get("type", "local")
        lanes = rt.get("lanes", 1)
        cap = self._road_class_cap(rt)
        xyz = observation.get("tractor_position")
        coherent = (isinstance(xyz, (list, tuple)) and len(xyz) == 3
                    and tuple(pos) == (xyz[0], xyz[2]))
        truck = {"sdkFrameTimeUs": observation.get("sdk_frame_us"),
                 "_control_observation": {"schema_version": 1,
                    "sdk_frame_us": observation.get("sdk_frame_us"),
                    "observed_at": observation.get("timestamp"), "valid": coherent}}
        publish(self.sdk.shared_state, truck, "road", binding=binding,
                speed_cap_kmh=float(cap), road_type=rtype)
        prev = self.sdk.get("road_speed_cap", None)
        # Only publish when it changes, to avoid spamming shared state every tick.
        if prev != cap:
            self.sdk.set("road_speed_cap", cap)
            self.sdk.set("road_type", rtype)
            self.sdk.set("road_lanes", lanes)
            logging.info("Road type: %s (%d lanes) -> speed cap %d km/h", rtype, lanes, cap)

    def _reject_steering_observation(self, reason):
        packet = dict(self.sdk.get("nav_steering_debug", {}) or {})
        packet.update({"authority_valid": False, "control_failure": reason})
        self.sdk.shared_state.update_batch({
            "nav_active": False, "nav_steering": 0.0,
            "nav_steering_debug": packet, "navigation_unreliable": True,
            "navigation_failure_reason": reason,
            "steering_observation_failure": reason,
        })

    def _defer_steering_observation(self, snapshot, reason, attempted):
        """No new calculation: preserve only the previous independently valid one.

        A preparation attempt is not a control packet. Do not mutate its
        predecessor's validity, frame or clocks merely because the producer
        has not advanced yet. Consumers still enforce the original deadline,
        live LaneId, identity and telemetry at the physical write boundary.
        """
        packet = self.sdk.get("nav_steering_debug", {}) or {}
        fields = (("authority_revision", "revision"),
                  ("navigation_intent_id", "navigation_intent_id"),
                  ("route_build_id", "route_build_id"),
                  ("source_game_session_id", "source_game_session_id"),
                  ("source_map_key", "source_map_key"),
                  ("source_dataset_fingerprint", "source_dataset_fingerprint"))
        now = time.monotonic()
        try:
            preserve = (self.sdk.get("nav_active", False)
                and packet.get("authority_valid") is True
                and packet.get("sdk_frame_us") == self._last_steering_sdk_frame_us
                and int(attempted['sdk_frame_us']) >= int(packet['sdk_frame_us'])
                and all(packet.get(a) == snapshot.get(b) for a, b in fields)
                and 0 <= now - float(packet["observation_timestamp"]) <= .5
                and 0 <= now - float(packet["computed_at"]) <= .5)
        except (KeyError, TypeError, ValueError, OverflowError):
            preserve = False
        timing = getattr(self, "_map_tick_execution", None)
        if timing is not None:
            timing['deferred_calculation'] = dict(reason=reason, checked_at=now,
                previous_calculation_sequence=packet.get('calculation_sequence'),
                previous_sdk_frame_us=packet.get('sdk_frame_us'),
                original_observation_timestamp=packet.get('observation_timestamp'),
                prior_packet_preserved=bool(preserve),
                attempts=getattr(self, '_reference_phase_times', {}).get('observation_attempts', []))
        if not preserve:
            self._reject_steering_observation(reason)

    def _refresh_steering_observation(self, snapshot, prepared, delta_time, *, _retried=False):
        """Re-read one physical frame after preparation; never renew an old pose.

        Route geometry is immutable. A new observation is localized only on
        its validated LaneSegments; this step cannot build a route or chord.
        """
        def identity_reason():
            if int(self.sdk.get("lane_trajectory_revision", -1) or -1) != int(snapshot.get("revision", -2)):
                return "trajectory revision changed during steering preparation"
            return self._snapshot_identity_mismatch(
                snapshot, snapshot.get("source_gps_uids", ()),
                self.sdk.get("nav_recalc_request"))

        # Fixed-size observational detail in the EXISTING packet/replay. No
        # extra reads, worker or queue; at most the already allowed two attempts.
        phases = getattr(self, '_reference_phase_times', {})
        if not _retried:
            phases['observation_attempts'] = []
        attempt = {'started_at': time.monotonic(), 'retry': bool(_retried)}
        phases.setdefault('observation_attempts', []).append(attempt)
        latest_snapshot = self._read_control_lane_snapshot()
        attempt['route_snapshot_read_finished_at'] = time.monotonic()
        identity_fields = ("navigation_intent_id", "route_build_id", "revision",
            "source_game_session_id", "source_map_key", "source_dataset_fingerprint",
            "lane_path_fingerprint", "request_id")
        reason = identity_reason()
        if not reason and any(latest_snapshot.get(key) != snapshot.get(key)
                              for key in identity_fields):
            reason = "route build changed during steering preparation"
        if reason:
            self._reject_steering_observation(reason)
            return None
        attempt['identity_checked_at'] = time.monotonic()
        generation_before = self.sdk.get("telemetry_generation", 0)
        vehicle_observation = self.sdk.get("vehicle_envelope_snapshot", {}) or {}
        attempt['sdk_snapshot_read_finished_at'] = time.monotonic()
        attempt['sdk_frame_us'] = vehicle_observation.get('sdk_frame_us')
        attempt['observation_timestamp'] = vehicle_observation.get('timestamp')
        # Compatibility for pre-frame offline adapters only. Runtime Engine
        # always supplies a session and an explicit SDK frame/timestamp.
        framed = ("sdk_frame_us" in vehicle_observation
                  or snapshot.get("source_game_session_id") is not None)
        if framed:
            try:
                timestamp = float(vehicle_observation["timestamp"])
                frame = int(vehicle_observation["sdk_frame_us"])
                age = time.monotonic() - timestamp
                xyz = tuple(float(v) for v in vehicle_observation["tractor_position"])
                heading = float(vehicle_observation["tractor_heading"])
                speed = float(vehicle_observation["tractor_speed_ms"])
                if (frame <= 0 or timestamp <= 0.0 or not 0.0 <= age <= .5
                        or len(xyz) != 3
                        or not all(math.isfinite(v) for v in (*xyz, heading, speed))
                        or self.sdk.get("telemetry_valid", True) is False):
                    raise ValueError("invalid fresh observation")
            except (KeyError, TypeError, ValueError, OverflowError):
                self._reject_steering_observation("steering SDK observation is missing or stale")
                return None
            pos = (xyz[0], xyz[2])
            if (vehicle_observation.get("sdk_frame_us") == prepared.get("sdk_frame_us")
                    and any(vehicle_observation.get(key) != prepared.get(key) for key in (
                        "timestamp", "tractor_position", "tractor_heading",
                        "tractor_speed_ms", "tractor_reference_geometry",
                        "road_wheel_angles_rad", "trailer_attached",
                        "trailer_position", "trailer_heading"))):
                self._reject_steering_observation("one SDK frame changed during steering preparation")
                return None
            if (frame == prepared.get("sdk_frame_us")
                    and age > STEERING_DYNAMICS_MAX_DT_S
                    and frame != self._last_steering_sdk_frame_us):
                # A scheduler-sized preparation requires an advancing SDK
                # frame before calculating new work. An already consumed frame
                # is instead deduplicated below: its existing packet retains
                # its original timestamp and the normal 500 ms expiry.
                reason = identity_reason()
                if self.sdk.get("telemetry_generation", 0) != generation_before:
                    reason = "telemetry generation changed during steering preparation"
                if reason:
                    self._reject_steering_observation(reason)
                else:
                    self._defer_steering_observation(snapshot,
                        "SDK frame did not advance after steering preparation", vehicle_observation)
                return None
            if (vehicle_observation.get("sdk_frame_us") != prepared.get("sdk_frame_us")
                    or vehicle_observation.get("tractor_position") != prepared.get("tractor_position")):
                locator = getattr(self.road_net, "_runtime_lane_locator", None)
                if locator is None:
                    self._reject_steering_observation("fresh LaneLocator is unavailable")
                    return None
                attempt['localization_started_at'] = time.monotonic()
                match = locator.locate(
                    xyz, heading, snapshot.get("covered_gps_uids", ())
                    or snapshot.get("source_gps_uids", ()), self._lane_match,
                    authoritative_segments=tuple(self._lane_path.segments))
                attempt['localization_finished_at'] = time.monotonic()
                if not self._publish_preserved_snapshot_liveness(snapshot, match):
                    return None
                attempt['liveness_publish_finished_at'] = time.monotonic()
        else:
            # This branch preserves the existing offline/recorded test API;
            # it is unreachable for a session-bound production observation.
            vehicle_observation = prepared
            xyz = vehicle_observation.get("tractor_position")
            pos = ((xyz[0], xyz[2]) if xyz else self.sdk.get("truck_world_pos"))
            heading = vehicle_observation.get("tractor_heading", self.sdk.get("truck_heading", 0.0))
            speed = vehicle_observation.get("tractor_speed_ms", self.sdk.get("truck_speed_ms", 0.0))
        reason = identity_reason()
        if self.sdk.get("telemetry_generation", 0) != generation_before:
            reason = "telemetry generation changed during steering preparation"
        if reason:
            self._reject_steering_observation(reason)
            return None
        attempt['final_validation_finished_at'] = time.monotonic()
        if (framed and frame != self._last_steering_sdk_frame_us
                and time.monotonic() - timestamp > STEERING_DYNAMICS_MAX_DT_S):
            # Freshness checked before locate() is not freshness after it.
            # A long lookup/GC pause can consume most of the 500 ms lease.
            # Retry once with a genuinely newer SDK pose and its own LaneMatch;
            # never relabel the previous pose, or spin while telemetry is lost.
            if _retried:
                self._defer_steering_observation(snapshot,
                    "steering localization exceeded the fresh observation budget", vehicle_observation)
                return None
            return self._refresh_steering_observation(
                snapshot, vehicle_observation, delta_time, _retried=True)
        return self._accept_steering_frame(
            vehicle_observation, pos, heading, speed, delta_time)

    def _accept_steering_frame(self, vehicle_observation, pos, heading, speed, delta_time):
        reference_geometry = vehicle_observation.get("tractor_reference_geometry") or {}
        # A Route command is calculated exactly once for each authoritative
        # SDK observation.  Repeating a Manager snapshot is not a new physical
        # measurement; calculating again with a different plugin dt produced
        # multiple commands for one truck pose.  Missing frames are never
        # interpolated here.
        steering_frame_identity = (
            self.sdk.get("telemetry_generation", 0),
            self.sdk.get("game_session_id", 0),
            self.sdk.get("active_map_key"),
            self.sdk.get("active_dataset_fingerprint"),
        )
        steering_frame = vehicle_observation.get("sdk_frame_us")
        reference_signature = reference_geometry
        if isinstance(reference_geometry, dict):
            reference_signature = tuple(sorted(
                (str(key), repr(value))
                for key, value in reference_geometry.items()))
        steering_observation_signature = (
            tuple(vehicle_observation.get("tractor_position") or ()),
            vehicle_observation.get("tractor_heading"),
            vehicle_observation.get("tractor_speed_ms"),
            tuple(vehicle_observation.get("road_wheel_angles_rad") or ()),
            reference_signature,
            bool(vehicle_observation.get("trailer_attached", False)),
            tuple(vehicle_observation.get("trailer_position") or ()),
            vehicle_observation.get("trailer_heading"),
        )
        frame_decision = self._steering_frame_gate.observe(
            steering_frame_identity, steering_frame)
        if not frame_decision.accepted:
            self.sdk.shared_state.update_batch({
                "nav_active": False,
                "nav_steering": 0.0,
                "navigation_unreliable": True,
                "navigation_failure_reason": frame_decision.reason,
                "steering_observation_failure": frame_decision.reason,
            })
            return
        if not frame_decision.is_new:
            if (steering_observation_signature
                    != self._last_steering_observation_signature):
                reason = "one SDK frame was reused with different vehicle geometry"
                rejected_debug = dict(
                    self.sdk.get("nav_steering_debug", {}) or {})
                rejected_debug.update({
                    "authority_valid": False,
                    "control_failure": reason,
                })
                self.sdk.shared_state.update_batch({
                    "nav_active": False,
                    "nav_steering": 0.0,
                    "nav_steering_debug": rejected_debug,
                    "navigation_unreliable": True,
                    "navigation_failure_reason": reason,
                    "steering_observation_failure": reason,
                })
            return

        try:
            observation_timestamp = float(
                vehicle_observation.get("timestamp", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            observation_timestamp = 0.0
        try:
            steering_frame_us = int(steering_frame or 0)
        except (TypeError, ValueError, OverflowError):
            steering_frame_us = 0
        observation_dt = None
        if steering_frame_identity == self._last_steering_frame_identity:
            if (steering_frame_us > 0
                    and self._last_steering_sdk_frame_us is not None):
                candidate = ((steering_frame_us
                              - self._last_steering_sdk_frame_us) / 1_000_000.0)
                if 0.0 < candidate <= 0.25:
                    observation_dt = candidate
            if (observation_dt is None and observation_timestamp > 0.0
                    and self._last_steering_observation_timestamp is not None):
                candidate = (observation_timestamp
                             - self._last_steering_observation_timestamp)
                if 0.0 < candidate <= 0.25:
                    observation_dt = candidate
        control_dt_s = float(observation_dt if observation_dt is not None
                             else max(0.001, min(0.10, delta_time)))
        self._last_steering_frame_identity = steering_frame_identity
        self._last_steering_observation_signature = (
            steering_observation_signature)
        self._last_steering_sdk_frame_us = (
            steering_frame_us if steering_frame_us > 0 else None)
        self._last_steering_observation_timestamp = (
            observation_timestamp if observation_timestamp > 0.0 else None)

        return (vehicle_observation, pos, heading, speed, reference_geometry,
                steering_frame_us, observation_dt, control_dt_s, observation_timestamp)

    # --- Tick -----------------------------------------------------------------
    @_measure_completed_tick
    def on_tick(self, delta_time: float):
        if not self.enabled:
            return
        map_tick_started_at = time.monotonic()
        self._reference_phase_times = {}

        pos = self.sdk.get("truck_world_pos")
        heading = self.sdk.get("truck_heading", 0.0) or 0.0
        speed = self.sdk.get("truck_speed_ms", 0.0) or 0.0
        settings = self.sdk.get("settings", {}) or {}
        autopilot_settings = (settings.get("autopilot", {})
                              if isinstance(settings, dict) else {}) or {}
        actuator_calibration = steering_calibration_from_settings(
            autopilot_settings)
        calibration_payload = actuator_calibration.as_dict()
        if calibration_payload != getattr(self, "_published_calibration", None):
            self.sdk.shared_state.set("steering_actuator_calibration", calibration_payload)
            self._published_calibration = calibration_payload
        steering_lock_rad = (
            actuator_calibration.tyre_angle_per_input_rad
            if actuator_calibration.valid else float("nan"))
        curvature_preview_s = (
            actuator_calibration.preview_horizon_s
            if actuator_calibration.valid else float("nan"))
        observation_altitude = None
        # One IPC value is one telemetry observation. Separate scalar reads
        # can straddle an Engine update and pair position n with heading n+1.
        vehicle_observation = self.sdk.get("vehicle_envelope_snapshot", {}) or {}
        reference_geometry = vehicle_observation.get("tractor_reference_geometry") or {}
        if "tractor_speed_ms" in vehicle_observation:
            observed_position = vehicle_observation.get("tractor_position")
            if isinstance(observed_position, (list, tuple)) and len(observed_position) == 3:
                pos = (observed_position[0], observed_position[2])
                heading = vehicle_observation["tractor_heading"]
                speed = vehicle_observation["tractor_speed_ms"]
                observation_altitude = observed_position[1]

        self._handle_command(pos)
        try:
            self._schedule_diagnostic_export()
        except Exception:
            # A diagnostics/export defect cannot suppress this navigation tick.
            pass

        # GPS and replay are mutually exclusive states.  Disarming (rather
        # than merely suspending) is intentional: after a GPS target is
        # removed an old recorded route may restart only after a new explicit
        # UI ``load`` command.
        gps_navigation_present = self._game_gps_navigation_present()
        if (gps_navigation_present
                and (getattr(self, "active_route", None) is not None
                     or self.sdk.get("navigation_source") == "recorded_route")):
            self._deactivate_recorded_route(
                clear_outputs=(
                    self.sdk.get("navigation_source") == "recorded_route"),
                reason="game GPS became authoritative")

        if self.sdk.get("telemetry_valid", True) is False:
            self._deactivate_recorded_route(clear_outputs=True)
            # A failed SDK read is not evidence that the waypoint was removed.
            # Keep the immutable GPS snapshot/UID window, but revoke live
            # control authority atomically. GameWatcher performs the immediate
            # hard invalidation for a real process/session shutdown.
            self.sdk.shared_state.update_batch({
                "lane_trajectory_heartbeat": 0.0,
                "lane_match": {
                    "revision": self.sdk.get(
                        "lane_trajectory_revision", -1),
                    "valid": False,
                    "failure_reason": "telemetry temporarily unavailable",
                },
                "nav_active": False, "nav_steering": 0.0,
                "navigation_unreliable": True,
                "navigation_failure_reason":
                    "Telemetria vozidla nie je dostupná",
                "recorded_route_active": False,
            })
            return

        if not pos:
            return

        # Preparation may use this observation, but it cannot own the later
        # control calculation. Its frame is re-read after all preparation.
        steering_frame_us = int(vehicle_observation.get("sdk_frame_us", 0) or 0)

        # Lazily load the downloaded road network (engine process) the first
        # time we have a position. Cheap no-op once attempted.
        self._load_road_net()
        if observation_altitude is None:
            self._update_lane_trajectory(pos, heading)
        else:
            self._update_lane_trajectory(pos, heading, observation_altitude)
        lane_update_finished_at = time.monotonic()
        self._record_explored_road()
        self._exploration_save_t += delta_time
        exploration_save_due = self._exploration_save_t >= 15.0

        # Display-only local road geometry. It is deliberately separate from
        # nav_path and therefore cannot influence autopilot steering.
        self._roads_t += delta_time
        moved = (self._roads_pos is None or math.hypot(
            float(pos[0]) - self._roads_pos[0],
            float(pos[1]) - self._roads_pos[1]) >= 12.0)
        if (self._roads_t >= 0.75 and moved
                and self.road_net is not None and self.road_net.loaded):
            altitude = float(self.sdk.get("truck_altitude", 0.0) or 0.0)
            if self._schedule_hud_road_scene(
                    pos, altitude,
                    anchor_lane_id=(self._lane_match.lane_id
                                    if self._lane_localization_current
                                    and self._lane_match is not None else None)):
                self._roads_t = 0.0

        # The top-down map needs a much wider scene than the HUD.
        # Building it continuously while its UI page is hidden previously
        # competed with this process's 100 Hz authority tick during the real
        # 21:12 stale-heartbeat stops. It is presentation-only, so request it
        # solely while MapPage has explicitly published visibility.
        live_map_visible = bool(self.sdk.get(
            "live_map_view_active", False))
        if not live_map_visible:
            self._live_map_t = 0.0
        else:
            self._live_map_t += delta_time
            live_map_moved = (self._live_map_pos is None or math.hypot(
                float(pos[0]) - self._live_map_pos[0],
                float(pos[1]) - self._live_map_pos[1]) >= 150.0)
            if (self._live_map_t >= 1.5 and live_map_moved
                    and self.road_net is not None and self.road_net.loaded):
                altitude = float(self.sdk.get(
                    "truck_altitude", 0.0) or 0.0)
                if self._schedule_live_map_scene(pos, altitude):
                    self._live_map_t = 0.0
        presentation_finished_at = time.monotonic()

        # Localization diagnostics: every ~2 s, log where the truck is and where
        # the map thinks the nearest road is. If the distance is huge (hundreds
        # of metres), the chosen map dataset doesn't match the game/mod and the
        # autopilot will chase a road that's nowhere near us.
        self._diag_t += delta_time
        if self._diag_t >= 2.0 and self.road_net is not None and self.road_net.loaded:
            self._diag_t = 0.0
            try:
                seg_idx = self.road_net._nearest_segment_index(pos)
                if seg_idx is not None:
                    (ax, az), (bx, bz) = self.road_net.segments[seg_idx]
                    sdx, sdz = bx - ax, bz - az
                    L2 = sdx * sdx + sdz * sdz
                    if L2 > 1e-9:
                        t = max(0.0, min(1.0, ((pos[0] - ax) * sdx + (pos[1] - az) * sdz) / L2))
                        qx, qz = ax + t * sdx, az + t * sdz
                    else:
                        qx, qz = ax, az
                    dist = math.hypot(pos[0] - qx, pos[1] - qz)
                    logging.debug(
                        "map: truck=(%.0f, %.0f) nearest_seg=(%.0f, %.0f) dist=%.1fm "
                        "heading=%.3f rad (%.0f°)",
                        pos[0], pos[1], qx, qz, dist, heading, math.degrees(heading))
            except Exception as e:
                logging.debug("map diag error: %s", e)

        # Classify the road we're on + publish a speed cap so the autopilot
        # slows down on narrow/local/dirt sectors and keeps full speed on
        # motorways/expressways. Drives the "nech ide pomalšie na poľných /
        # úzkych cestách" behaviour.
        self._road_type_observation = vehicle_observation
        self._publish_road_type(pos)
        road_type_finished_at = time.monotonic()

        # Recording: drop a breadcrumb every ~10 m.
        if self.recording is not None:
            if self.recording.add_point(pos[0], pos[1]):
                self.tags.nav_recording_points = len(self.recording)

        # A live game-GPS route always wins over legacy recorded-route replay.
        # Otherwise replay could overwrite nav_steering/nav_path while HUD and
        # AR still displayed a valid lane snapshot from a different route.
        gps_navigation_present = self._game_gps_navigation_present()
        if (not gps_navigation_present and self.active_route is not None
                and len(self.active_route) >= 2):
            # Keep recorded-route SDK deduplication exactly as before. The
            # refreshed GPS path below uses this same gate after preparation.
            if self._accept_steering_frame(
                    vehicle_observation, pos, heading, speed, delta_time) is None:
                return
            if self.active_route.is_finished(pos):
                self.sdk.set("tts_message", "Destination reached.")
                logging.info("Navigation: destination reached.")
                self._deactivate_recorded_route(clear_outputs=True)
                return

            steer = self.active_route.steering(
                pos, heading, speed, lane_offset_m=self._lane_offset(),
                steering_lock_rad=steering_lock_rad,
                reference_geometry=reference_geometry,
                curvature_preview_s=curvature_preview_s,
                actuator_calibration_failure=(
                    actuator_calibration.failure_reason))
            if not self.active_route.last_steering_debug.get(
                    "authority_valid", True):
                self.sdk.shared_state.update_batch({
                    "nav_active": False, "nav_steering": 0.0,
                    "nav_steering_debug": dict(
                        self.active_route.last_steering_debug),
                    "navigation_unreliable": True,
                    "navigation_failure_reason": self.active_route.
                        last_steering_debug.get(
                            "control_failure", "invalid steering command"),
                })
                self.tags.nav_steering = 0.0
                return
            curve_profile = self.active_route.curve_profile_ahead(pos, heading,
                curve_preview_horizon_m(speed, self.sdk.get("acc_target_speed")), speed)
            idx = self.active_route.closest_index(pos)
            upcoming = self._distance_window(
                self.active_route.points[idx:], 220.0)
            visible = [list(p) for p in self._driving_line(
                upcoming, self._lane_offset())]
            self.sdk.shared_state.update_batch({
                "nav_steering": float(steer),
                "nav_active": True,
                "nav_path": visible,
                "navigation_source": "recorded_route",
                "recorded_route_active": True,
                "nav_trajectory_revision": -1,
                "navigation_unreliable": False,
                "navigation_failure_reason": "",
                "path_curvature_radius": curve_profile["radius_m"],
                "path_curve_distance_m": curve_profile["distance_m"],
                "path_curve_signed_curvature": curve_profile["signed_curvature"],
            })
            self.sdk.set("distance_to_dest", self.active_route.distance_to_end(pos, heading))
            # Publish the upcoming path curvature so the autopilot can brake
            # BEFORE a sharp bend (anticipatory) instead of reacting to its own
            # steering mid-corner. Radius in metres; large = straight.
            self.tags.nav_steering = round(steer, 3)

        else:
            # No recorded route: drive by the downloaded MAP. This is automatic
            # map-based driving — no recording needed.
            snapshot = self._read_control_lane_snapshot()
            route = self._lane_route
            if (route is not None and len(route) >= 2
                    and self._lane_localization_current
                    and bool(snapshot.get("valid", False))
                    and int(snapshot.get("revision", -1)) == self._lane_revision
                    and snapshot_matches_navigation_intent(
                        self.sdk.shared_state, snapshot)):
                # The native planned-route buffer is lane-specific geometry.
                # Applying the generic road-centre offset once more moved the
                # target towards the median (and made HUD and steering disagree
                # with the truck's actual lane).
                # LaneLocator and steering consume the same authoritative lane
                # identity. Its signed error is opposite Route's CTE sign.
                live_match = self.sdk.get("lane_match", {}) or {}
                lane_payload = self._lane_id_payload(
                    self._lane_match.lane_id if self._lane_match else None)
                metadata = self._lane_runtime_metadata(
                    self._lane_match.lane_id if self._lane_match else None)
                corridor_entry = next((entry for entry in
                    (snapshot.get("lane_corridor", ()) or ())
                    if entry.get("lane_id") == lane_payload), None)
                same_lane_authority = bool(
                    self._lane_match is not None
                    and metadata["lane_width_m"] is not None
                    and metadata["elevation_layer"] is not None
                    and live_match.get("valid", False)
                    and int(live_match.get("revision", -1) or -1)
                        == int(snapshot.get("revision", -2) or -2)
                    and live_match.get("active_lane_id") == lane_payload
                    and corridor_entry is not None
                    and live_match.get("elevation_layer")
                        == metadata["elevation_layer"]
                    and corridor_entry.get("elevation_layer")
                        == metadata["elevation_layer"]
                    and live_match.get("lane_width_m")
                        == metadata["lane_width_m"]
                    and corridor_entry.get("lane_width_m")
                        == metadata["lane_width_m"])
                if not same_lane_authority:
                    self.sdk.shared_state.update_batch({
                        "nav_active": False, "nav_steering": 0.0,
                        "path_curvature_radius": None,
                        "path_curve_distance_m": None,
                        "path_curve_signed_curvature": 0.0,
                    })
                    self.tags.nav_steering = 0.0
                    return
                self._reference_phase_times['reference_read_started_at'] = time.monotonic()
                reference_packet = self.sdk.get(
                    "maneuver_reference_packet", {}) or {}
                self._reference_phase_times['reference_read_finished_at'] = time.monotonic()
                evidence_worker = self._maneuver_evidence_worker
                evidence = evidence_worker.harvest(
                    snapshot, steering_frame_us, time.monotonic())
                if evidence is not None:
                    # Diagnostic production results are never authority by
                    # themselves. The 5D publisher must bind an execution plan.
                    self.sdk.shared_state.update_batch({
                        "stage5e_evidence_diagnostic": evidence.diagnostic(),
                        "stage5e_observed_traffic": evidence.legacy_traffic,
                    })
                    self._maneuver_evidence_candidate = evidence
                self._reference_phase_times['evidence_harvest_finished_at'] = time.monotonic()
                self._maneuver_reference_mux.offer(reference_packet, snapshot)
                preparation = self._maneuver_reference_mux.preparation_payload()
                if preparation != getattr(self, "_published_reference_preparation", None):
                    self.sdk.set("maneuver_reference_preparation", preparation)
                    self._published_reference_preparation = preparation
                self._reference_phase_times['preparation_publish_finished_at'] = time.monotonic()
                fresh = self._refresh_steering_observation(
                    snapshot, vehicle_observation, delta_time)
                if fresh is None:
                    return
                (vehicle_observation, pos, heading, speed, reference_geometry,
                 steering_frame_us, observation_dt, control_dt_s,
                 observation_timestamp) = fresh
                live_match = self._lane_match_payload(self._lane_match, snapshot["revision"])
                metadata = self._lane_runtime_metadata(self._lane_match.lane_id)
                evidence_reason = ""
                if (reference_packet.get("state") in ("LOCAL_EXECUTING", "RETURN_TO_GLOBAL")
                        or self.sdk.get("active_navigation_reference", {}).get("mode")
                            == "local_maneuver"):
                    evidence_reason = production_reference_rejection(
                        self.sdk, snapshot, reference_packet, steering_frame_us, time.monotonic())
                if evidence_reason:
                    reference_selection = self._maneuver_reference_mux.reject_production_evidence(evidence_reason)
                else:
                    reference_selection = self._maneuver_reference_mux.select(
                        route, snapshot, reference_packet, pos, heading,
                        time.monotonic(), steering_frame_us,
                        bool(self.sdk.get("autopilot_active", False)))
                reference_finished_at = time.monotonic()
                self._reference_phase_times['selection_finished_at'] = reference_finished_at
                reference_payload = active_reference_payload(
                    reference_selection, snapshot, steering_frame_us)
                if not reference_selection.authority_valid:
                    rejected_debug = {
                        "authority_valid": False,
                        "control_failure": reference_selection.failure_reason,
                        "reference_mode": reference_selection.mode,
                    }
                    self.sdk.shared_state.update_batch({
                        "nav_active": False, "nav_steering": 0.0,
                        "nav_steering_debug": rejected_debug,
                        "active_navigation_reference": reference_payload,
                        "navigation_unreliable": True,
                        "navigation_failure_reason": (
                            reference_selection.failure_reason),
                        "path_curvature_radius": None,
                        "path_curve_distance_m": None,
                        "path_curve_signed_curvature": 0.0,
                    })
                    self.tags.nav_steering = 0.0
                    return
                route = reference_selection.route
                live_cte = (None if reference_selection.mode == "local_maneuver"
                            else -float(live_match["lateral_error_m"]))
                if live_cte is not None and not math.isfinite(live_cte):
                    self.sdk.shared_state.update_batch({
                        "nav_active": False, "nav_steering": 0.0,
                        "path_curvature_radius": None,
                        "path_curve_distance_m": None,
                        "path_curve_signed_curvature": 0.0,
                    })
                    self.tags.nav_steering = 0.0
                    return
                trailer_envelope = None
                vehicle_snapshot = vehicle_observation
                try:
                    vehicle_snapshot_fresh = (
                        float(vehicle_snapshot.get("timestamp", 0.0) or 0.0)
                        > 0.0
                        and time.monotonic() - float(vehicle_snapshot.get(
                            "timestamp", 0.0) or 0.0) <= 0.5)
                except (TypeError, ValueError, OverflowError):
                    vehicle_snapshot_fresh = False
                if (vehicle_snapshot_fresh
                        and vehicle_snapshot.get(
                            "trailer_attached", False)):
                    tractor_position = vehicle_snapshot.get(
                        "tractor_position")
                    trailer_position = vehicle_snapshot.get(
                        "trailer_position")
                    trailer_heading = vehicle_snapshot.get(
                        "trailer_heading")
                    if (isinstance(tractor_position, (list, tuple))
                            and len(tractor_position) >= 3
                            and isinstance(trailer_position, (list, tuple))
                            and len(trailer_position) >= 3
                            and trailer_heading is not None):
                        trailer_envelope = {
                            "attached": True,
                            "position": (
                                trailer_position[0], trailer_position[2]),
                            "heading": trailer_heading,
                            "lane_width_m": metadata["lane_width_m"],
                            "tractor_altitude_m": tractor_position[1],
                            "trailer_altitude_m": trailer_position[1],
                            "elevation_layer": metadata["elevation_layer"],
                            "effective_axle_distance_m": (
                                vehicle_snapshot.get(
                                    "trailer_effective_axle_distance_m")),
                            "wheel_track_m": vehicle_snapshot.get(
                                "trailer_wheel_track_m"),
                        }
                vehicle_curvature = None
                vehicle_curvature_source = "unavailable"
                try:
                    wheel_angles = [float(value) for value in
                        (vehicle_observation.get(
                            "road_wheel_angles_rad", ()) or ())
                        if math.isfinite(float(value))]
                except (TypeError, ValueError, OverflowError):
                    wheel_angles = []
                if wheel_angles:
                    # Direct road-wheel telemetry is the actuator state.  Yaw
                    # also includes tyre slip/body motion and was the noisy,
                    # delayed signal that destabilised the old predictor.
                    tyre_angle=sum(wheel_angles)/len(wheel_angles)
                    from core.vehicle_geometry import validate_reference_geometry
                    if not validate_reference_geometry(reference_geometry):
                        vehicle_curvature=math.tan(tyre_angle)/float(
                            reference_geometry['wheelbase_m'])
                        vehicle_curvature_source="road_wheel_angles_rad"
                calculation_started_at = time.monotonic()
                previous_calculation_at = self._last_steering_calculation_at
                calculation_interval_s = (
                    calculation_started_at - previous_calculation_at
                    if previous_calculation_at is not None else None)
                self._last_steering_calculation_at = calculation_started_at
                self._steering_calculation_cadence.tick(
                    calculation_started_at)
                steer = route.steering(
                    pos, heading, speed, lane_offset_m=0.0,
                    cross_track_error_m=live_cte,
                    vehicle_envelope=trailer_envelope,
                    control_authority={
                        "lane_identity": self._lane_match.lane_id.sort_key(),
                        "elevation_layer": metadata["elevation_layer"],
                        "lane_width_m": metadata["lane_width_m"],
                        "revision": int(snapshot["revision"]),
                    },
                    control_dt_s=control_dt_s,
                    vehicle_curvature_per_m=vehicle_curvature,
                    steering_lock_rad=steering_lock_rad,
                    reference_geometry=reference_geometry,
                    curvature_preview_s=curvature_preview_s,
                    actuator_calibration_failure=(
                        actuator_calibration.failure_reason))
                curve_profile = route.curve_profile_ahead(pos, heading,
                    curve_preview_horizon_m(speed, self.sdk.get("acc_target_speed")), speed)
                progress = ((getattr(route, 'last_steering_debug', {}) or {})
                            .get('tracking_progress_m'))
                curve_profile = self._active_turn_speed_profile(
                    route, snapshot, curve_profile, progress, speed)
                curve_profile = self._roundabout_speed_profile(
                    snapshot, curve_profile, progress)
                # Safety: if the truck is far from the snapped path (wrong map
                # dataset, or we're off-road on a ferry / car park), the CTE is
                # huge and Stanley saturates to full-lock. Detect that and
                # disable nav steering instead of yanking the wheel. The
                # autopilot treats the lost lane authority as a safe stop; it
                # never substitutes vision steering inside GPS navigation.
                idx = route.tracking_index(pos, heading)
                nearest = route.points[min(idx, len(route.points)-1)]
                off_dist = math.hypot(pos[0] - nearest[0], pos[1] - nearest[1])
                steering_debug = dict(getattr(
                    route, "last_steering_debug", {}) or {})
                calculation_finished_at = time.monotonic()
                steering_debug.update({
                    "longitudinal_curve_profile": dict(curve_profile),
                    "computed_at": calculation_finished_at,
                    "observation_timestamp": vehicle_observation.get("timestamp"),
                    # Passive phase markers, in the same monotonic clock as
                    # the SDK observation. They identify where an old input
                    # spent time without refreshing its safety timestamp.
                    "map_tick_started_at": map_tick_started_at,
                    "map_lane_update_finished_at": lane_update_finished_at,
                    "map_presentation_finished_at": presentation_finished_at,
                    "map_road_type_finished_at": road_type_finished_at,
                    "map_reference_finished_at": reference_finished_at,
                    "map_reference_phase_times": dict(self._reference_phase_times),
                    "previous_map_tick_timing": getattr(self, '_previous_map_tick_timing', None),
                    "map_calculation_started_at": calculation_started_at,
                    "sdk_frame_us": vehicle_observation.get("sdk_frame_us"),
                    "observation_interval_s": observation_dt,
                    "control_dt_s": control_dt_s,
                    "calculation_interval_s": calculation_interval_s,
                    "calculation_duration_s": (
                        calculation_finished_at - calculation_started_at),
                    "observation_age_at_calculation_s": (
                        calculation_started_at - observation_timestamp
                        if observation_timestamp > 0.0 else None),
                    "calculation_cadence": (
                        self._steering_calculation_cadence.snapshot(
                            calculation_finished_at)),
                    "observation_xz": pos, "observation_heading_rad": heading,
                    "observation_speed_ms": speed,
                    "vehicle_curvature_source": vehicle_curvature_source,
                    "actuator_calibration": calibration_payload,
                    "navigation_intent_id": snapshot.get("navigation_intent_id"),
                    "route_build_id": snapshot.get("route_build_id"),
                    "lane_path_fingerprint": snapshot.get("lane_path_fingerprint"),
                    "source_game_session_id": snapshot.get(
                        "source_game_session_id"),
                    "source_map_key": snapshot.get("source_map_key"),
                    "source_dataset_fingerprint": snapshot.get(
                        "source_dataset_fingerprint"),
                    "reference_mode": reference_selection.mode,
                    "maneuver_reference_sequence": reference_payload.get(
                        "sequence"),
                    "maneuver_plan_token": reference_payload.get(
                        "plan_token"),
                    "maneuver_reference_binding": reference_payload.get(
                        "binding"),
                    "maneuver_reference_valid_until": reference_payload.get(
                        "valid_until"),
                    "production_evidence_receipt": reference_payload.get(
                        "production_evidence_receipt"),
                })
                identity_failure = self._snapshot_identity_mismatch(
                    snapshot, snapshot.get("source_gps_uids", ()),
                    self.sdk.get("nav_recalc_request"))
                if (identity_failure
                        or int(self.sdk.get("lane_trajectory_revision", -1) or -1) != int(snapshot["revision"])
                        or self.sdk.get("telemetry_generation", 0) != self._last_steering_frame_identity[0]
                        or (observation_timestamp > 0.0
                            and calculation_finished_at - observation_timestamp > .5)
                        or self.sdk.get("telemetry_valid", True) is False):
                    self._reject_steering_observation(identity_failure or
                        "steering observation or revision expired during calculation")
                    return
                self._steering_packet_sequence = int(getattr(
                    self, "_steering_packet_sequence", 0)) + 1
                steering_debug = bind_steering_calculation(
                    steering_debug, live_match, snapshot,
                    sequence=self._steering_packet_sequence)
                if not steering_debug.get("authority_valid", True):
                    steer = 0.0
                    self.sdk.shared_state.update_batch({
                        "nav_active": False, "nav_steering": 0.0,
                        "nav_steering_debug": steering_debug,
                        "active_navigation_reference": reference_payload,
                        "path_curvature_radius": None,
                        "path_curve_distance_m": None,
                        "path_curve_signed_curvature": 0.0,
                    })
                    self.tags.nav_steering = 0.0
                elif off_dist > 50.0:
                    steer = 0.0
                    self.sdk.shared_state.update_batch({
                        "nav_active": False, "nav_steering": 0.0,
                        "active_navigation_reference": reference_payload,
                        "path_curvature_radius": None,
                        "path_curve_distance_m": None,
                        "path_curve_signed_curvature": 0.0,
                    })
                    self.sdk.set("map_status",
                                 f"Truck is {off_dist:.0f}m from the nearest road — "
                                 "map dataset may not match the game. Switch maps on the Map page.")
                    self.tags.nav_steering = 0.0
                else:
                    steering_debug["map_packet_publish_started_at"] = (
                        time.monotonic())
                    self.sdk.shared_state.update_batch({
                        "nav_steering": float(steer), "nav_active": True,
                        "nav_trajectory_revision": int(snapshot["revision"]),
                        "nav_steering_debug": steering_debug,
                        # Liveness belongs to this freshly localized and
                        # identity-validated packet, not to the beginning of
                        # a potentially expensive Map tick. SDK timestamp in
                        # steering_debug remains the original observation.
                        "lane_match": live_match,
                        "lane_trajectory_heartbeat": steering_debug[
                            "map_packet_publish_started_at"],
                        "active_navigation_reference": reference_payload,
                        "path_curvature_radius": curve_profile["radius_m"],
                        "path_curve_distance_m": curve_profile["distance_m"],
                        "path_curve_signed_curvature": (
                            curve_profile["signed_curvature"]),
                    })
                    # Separate receipt is diagnostic only. The bound steering
                    # packet above remains the sole command authority.
                    publish_receipt = {
                        "sequence": steering_debug.get("calculation_sequence"),
                        "sdk_frame_us": steering_debug.get("sdk_frame_us"),
                        "identity": {key: steering_debug.get(key) for key in (
                            "navigation_intent_id", "route_build_id",
                            "authority_revision", "source_game_session_id",
                            "source_map_key", "source_dataset_fingerprint")},
                        "completed_at": time.monotonic(),
                    }
                    self._map_tick_execution['published_packet'] = {
                        **publish_receipt,
                        'observation_timestamp': steering_debug.get('observation_timestamp'),
                        'computed_at': steering_debug.get('computed_at')}
                    self.sdk.shared_state.set("map_steering_publish_receipt", publish_receipt)
                    # Steering used a genuinely refreshed pose after reference
                    # preparation. Longitudinal constraints must use that pose
                    # too, not inherit the nearly spent initial-frame lease.
                    # Publish after steering; this cannot delay its delivery.
                    self._publish_road_constraint(pos, vehicle_observation,
                                                  reuse_prepared=True)
                # Diagnostic profile/traffic serialization is preparation
                # for a later tick, never a prerequisite of this fresh packet.
                # Python evaluates arguments before offer checks its single
                # slot. Fetching two large RPC values for a busy worker merely
                # discarded them and delayed the next fresh control tick.
                if evidence_worker.accepting_offer():
                    evidence_worker.offer(
                        self.road_net, self._lane_path, snapshot,
                        self.sdk.get("vehicle_profile_snapshot"),
                        self.sdk.get("maneuver_traffic_capture"))
                # Curvature radius (m) of the road ahead — lets the autopilot
                # anticipate bends (brake before, not during).
                self.tags.nav_steering = round(steer, 3)
            else:
                self.sdk.shared_state.update_batch({
                    "nav_active": False,
                    "nav_steering": 0.0,
                    "path_curvature_radius": None,
                    "path_curve_distance_m": None,
                    "path_curve_signed_curvature": 0.0,
                })
        # JSON serialization, flush and fsync are presentation persistence.
        # Schedule them only after this tick has published its fresh control
        # packet; the worker must never age a valid packet past the 500 ms
        # fail-closed stale-command limit.
        if exploration_save_due and self._schedule_map_exploration_save():
            self._exploration_save_t = 0.0
