"""Target lifecycle tracker, spatio-temporal deduplication and alert dispatch."""
from __future__ import annotations

import logging
import math
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from src.engine.eta import calculate_eta, determine_level
from src.engine.models import (
    ActionType,
    AlertEvent,
    AlertLevel,
    DroneType,
    ParsedMessage,
    RawPost,
    Target,
    TargetStatus,
)
from src.learning.reference import ActiveReferenceCache, ReferenceData
from src.learning.store import OUTCOME_UNKNOWN, LearningStore
from src.learning.text import format_place_title, normalize

logger = logging.getLogger(__name__)

_ROCKET_TYPES = (DroneType.MISSILE, DroneType.BALLISTIC)

# Geographic stage classification of divert destinations (by distance from Ivano-Frankivsk)
_FAR_NORTH_DEST_RE = re.compile(
    r"(?i)\b(рівне\w*|рівненщин\w*|волин\w*|житомир\w*|дубн\w*|шепетівк\w*|"
    r"кременец\w*|шумськ\w*|ланівц\w*|вишнівец\w*|збараж\w*)\b"
)
_EAST_UPSTREAM_DEST_RE = re.compile(
    r"(?i)\b(шаргород\w*|копайгород\w*|віньківц\w*|вовковинц\w*|деражн\w*|"
    r"меджибіж\w*|головчинц\w*|голосків\w*|пилявк\w*|стару\s+синяву|стара\s+синява|"
    r"могилів-подільськ\w*|молдов\w*)\b"
)
_KHMELNYTSKYI_DEST_RE = re.compile(
    r"(?i)\b(хмельницьк\w*|городок\w*|закупн\w*|смотрич\w*|чемерівц\w*|ярмолинц\w*|"
    r"красилів\w*|волочиськ\w*|сатанів\w*|старокостянтинів\w*|чорний\s+острів|"
    r"війтівц\w*|антонін\w*|галузинц\w*|волоськ\w*|полонн\w*|старий\s+остропіль|"
    r"гриців\w*|куч[уаі]\b)\b"
)
_TERNOPIL_LVIV_DEST_RE = re.compile(
    r"(?i)\b(гусятин\w*|копичинц\w*|хоростків\w*|теребовл\w*|микулинц\w*|"
    r"козов\w*|тернопіль\w*|бережан\w*|підгайц\w*|скалат\w*|гримайлів\w*|"
    r"перемишлян\w*|поморян\w*|бібрк\w*|пустомит\w*|жидачів\w*|ходорів\w*|львів\w*|винник\w*|"
    r"миколаїв\w*|новий\s+розділ|радехів\w*|лопатин\w*)\b"
)
_LVIV_BORDER_DEST_RE = re.compile(
    r"(?i)\b(перемишлян\w*|поморян\w*|бібрк\w*|пустомит\w*|львів\w*|винник\w*|стрий\w*|стрийщин\w*|"
    r"дашав\w*|моршин\w*|сколе|закарпатт\w*|"
    r"жидaчів\w*|жидачів\w*|ходарів\w*|ходорів\w*|рогатин\w*|миколаїв\w*|новий\s+розділ|"
    r"радехів\w*|лопатин\w*)\b"
)
_IF_BYPASS_TO_REGIONAL_RE = re.compile(
    r"(?i)\b(облет\w*|обліта\w*|більше\s+не\s+летит\w*|поворот\s+на|відверну\w*)\b"
)
_CARDINAL_DEST_RE = re.compile(
    r"(?i)\b(північ\w*|південь\w*|південн\w*|схід\w*|східн\w*|захід\w*|західн\w*)\b"
)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometers between two WGS84 coordinates."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


class TargetTracker:
    """Manage the active target hypotheses, the deduplication between channels and the creation of alerts."""

    def __init__(
        self,
        ref_cache: ActiveReferenceCache,
        store: LearningStore | None = None,
        dedup_window_minutes: float = 6.0,
        max_corridor_gap_minutes: float = 35.0,
        is_siren_active_fn: Callable[[], bool] | None = None,
    ):
        self._ref_cache = ref_cache
        self._store = store
        self._dedup_window = timedelta(minutes=dedup_window_minutes)
        self._max_gap = timedelta(minutes=max_corridor_gap_minutes)
        self._is_siren_active_fn = is_siren_active_fn or (lambda: False)
        self._active_targets: dict[str, Target] = {}
        # Saved earlier alerts that prevent spam: target_id -> last_level
        self._target_last_alerted_level: dict[str, AlertLevel] = {}
        # Points that already caused an alert: target_id -> set(point_ids)
        self._target_alerted_points: dict[str, set[str]] = {}


    def get_active_targets(self) -> list[Target]:
        return [t for t in self._active_targets.values() if t.status == TargetStatus.ACTIVE]

    def expire_all_active(self) -> int:
        """Silently expire all active targets (e.g. on official all-clear) so stale timeouts are not sent."""
        count = 0
        for target in self._active_targets.values():
            if target.status == TargetStatus.ACTIVE:
                target.status = TargetStatus.EXPIRED
                count += 1
        return count

    def _get_ref(self) -> ReferenceData:
        return self._ref_cache.get()

    @classmethod
    def _is_divert_compatible(
        cls,
        target_dist_km: float | None,
        target_level: AlertLevel,
        is_regional: bool,
        dest: str | None,
        is_contextual: bool = False,
        time_diff_min: float | None = None,
        is_explicit_divert: bool = False,
    ) -> bool:
        """Check if an unanchored divert destination is geographically compatible with the target's corridor position."""
        dest_norm = normalize(dest) if dest else ""

        # If a specific destination is named without a corridor action_point_id,
        # it must be a known corridor divert destination or cardinal direction (never an unknown settlement like "Головне").
        if dest_norm:
            if _FAR_NORTH_DEST_RE.search(dest_norm):
                return False
            is_known_corridor_dest = bool(
                _CARDINAL_DEST_RE.search(dest_norm)
                or _EAST_UPSTREAM_DEST_RE.search(dest_norm)
                or _KHMELNYTSKYI_DEST_RE.search(dest_norm)
                or _TERNOPIL_LVIV_DEST_RE.search(dest_norm)
                or _LVIV_BORDER_DEST_RE.search(dest_norm)
            )
            if not is_known_corridor_dest:
                return False

        if target_dist_km is None:
            return True

        # 1. Targets already inside Ivano-Frankivsk oblast (<= 65 km or Level 3A/3B)
        if target_dist_km <= 65.0 or target_level in (AlertLevel.LEVEL_3A, AlertLevel.LEVEL_3B):
            return bool((is_regional or is_contextual) and dest_norm and _LVIV_BORDER_DEST_RE.search(dest_norm))

        # 2. Targets in Southern Ternopilska oblast (65 < d < 120 km: Skala-Podilska, Borshchiv, Tovste)
        if target_dist_km < 120.0:
            if dest_norm and (_EAST_UPSTREAM_DEST_RE.search(dest_norm) or _KHMELNYTSKYI_DEST_RE.search(dest_norm)):
                return False
            # Far Lviv oblast digests (~140-200 km away) cannot divert a southern Ternopil target within minutes
            return not (
                not is_explicit_divert
                and dest_norm
                and _LVIV_BORDER_DEST_RE.search(dest_norm)
                and time_diff_min is not None
                and time_diff_min < 10.0
            )

        # 3. Targets in Southern Khmelnytskyi / Bukovyna (120 <= d <= 195 km: Kamianets-Podilskyi, Dunaivtsi, Kelmentsi, Stara/Nova Ushytsia)
        if target_dist_km <= 195.0:
            # Upstream Vinnytsia destinations (Shargorod, Kopaihorod, etc.) cannot divert a target already in Khmelnytskyi
            if dest_norm and _EAST_UPSTREAM_DEST_RE.search(dest_norm) and target_dist_km < 180.0:
                return False
            # Standalone Lviv/Ternopil digests (~180-250 km away) cannot divert a Khmelnytskyi/Bukovyna target within minutes
            return not (
                not is_explicit_divert
                and dest_norm
                and (_LVIV_BORDER_DEST_RE.search(dest_norm) or _TERNOPIL_LVIV_DEST_RE.search(dest_norm))
                and time_diff_min is not None
                and time_diff_min < 15.0
            )

        # 4. Far upstream targets in Vinnytsia (> 195 km: Pishchanka, Tomashpil, Vendychany, Murovani Kyrylivtsi)
        if not is_explicit_divert and dest_norm and not (_EAST_UPSTREAM_DEST_RE.search(dest_norm) or _CARDINAL_DEST_RE.search(dest_norm)):
            return bool(_KHMELNYTSKYI_DEST_RE.search(dest_norm) and (time_diff_min is None or time_diff_min >= 10.0))
        return True

    def _find_matching_target(
        self,
        point_id: str,
        posted_at: datetime,
        drone_type: DroneType | None = None,
        target_type: str | None = None,
        is_new_target_marker: bool = False,
        exclude_target_ids: set[str] | None = None,
    ) -> Target | None:
        """Find the active target that the message can belong to."""
        if is_new_target_marker:
            return None

        ref = self._get_ref()
        new_point = ref.points.get(point_id)
        if not new_point:
            return None

        candidate: Target | None = None
        best_score = float("inf")

        for target in self._active_targets.values():
            if target.status != TargetStatus.ACTIVE:
                continue

            if exclude_target_ids and target.id in exclude_target_ids:
                continue

            # Strict isolation by drone speed category / type
            if drone_type is not None and target.drone_type != drone_type:
                continue

            # Prevent merging distinct explicit cruise missile types (e.g. КР Х-101 vs КР Калібр)
            if (
                drone_type == DroneType.MISSILE
                and target_type in ("КР Х-101", "КР Калібр")
                and target.target_type in ("КР Х-101", "КР Калібр")
                and target_type != target.target_type
            ):
                continue

            time_diff = abs(posted_at - target.last_seen_utc)
            if target.drone_type in _ROCKET_TYPES:
                effective_max_gap = min(self._max_gap, timedelta(minutes=12))
            elif target.drone_type == DroneType.JET:
                effective_max_gap = min(self._max_gap, timedelta(minutes=20))
            else:
                effective_max_gap = self._max_gap
            if time_diff > effective_max_gap:
                continue

            last_point = ref.points.get(target.last_point_id)
            if not last_point:
                continue

            time_diff_min = time_diff.total_seconds() / 60.0

            # Geographic (2D) plausibility check when coordinates are available on both points:
            # prevents cross-sector merging (e.g. Lviv NW -> Horodenka SE, or Dolyna SW -> Rohatyn N)
            geo_km: float | None = None
            if (
                last_point.lat is not None
                and last_point.lon is not None
                and new_point.lat is not None
                and new_point.lon is not None
            ):
                geo_km = _haversine_km(last_point.lat, last_point.lon, new_point.lat, new_point.lon)
                if target.drone_type in _ROCKET_TYPES:
                    max_geo_km = 65.0 + time_diff_min * 16.0
                elif target.drone_type == DroneType.JET:
                    max_geo_km = 40.0 + time_diff_min * 9.0
                else:
                    max_geo_km = 25.0 + time_diff_min * 3.8
                if geo_km > max_geo_km:
                    continue

            # Prevent cross-corridor merging between central Khmelnytskyi (Dunaivtsi) and Bukovyna (Kelmentsi/Novodnistrovsk)
            if (
                (target.last_point_id == "dunaivtsi" and point_id in ("kelmentsi", "novodnistrovsk"))
                or (target.last_point_id in ("kelmentsi", "novodnistrovsk") and point_id == "dunaivtsi")
            ):
                continue

            # If target has already reached Level 3 (immediate approach or over city),
            # it cannot match distant upstream points (Level 1 > 60 km or distant Level 2).
            if target.level in (AlertLevel.LEVEL_3A, AlertLevel.LEVEL_3B):
                if new_point.level == 1 and (not new_point.distance_km or new_point.distance_km > 60.0):
                    continue
                if last_point.distance_km and new_point.distance_km and (new_point.distance_km - last_point.distance_km) > 40.0:
                    continue

            # Prevent cross-corridor merging between regional points and distant main corridor points
            max_cross_corridor_km = 95.0 if drone_type in _ROCKET_TYPES else 45.0
            if (
                getattr(last_point, "is_regional", False) != getattr(new_point, "is_regional", False)
                and last_point.distance_km
                and new_point.distance_km
                and abs(last_point.distance_km - new_point.distance_km) > max_cross_corridor_km
            ):
                continue

            # An upstream contextual point (e.g. ternopil_if_course at 68 km) must not merge into
            # a closer REGIONAL target (e.g. burshtyn at 38 km) and escalate it to a loud Level 2 alert.
            if (
                target.level == AlertLevel.REGIONAL
                and getattr(new_point, "is_contextual", False)
                and last_point.distance_km
                and new_point.distance_km
                and new_point.distance_km > last_point.distance_km
            ):
                continue

            # Check if this point matches the target track:
            # 1. Point already visited in this target's sequence (delayed report from another channel)
            dist_back = (new_point.distance_km - last_point.distance_km) if (last_point.distance_km and new_point.distance_km) else 0.0
            is_in_sequence = (
                point_id in target.points_sequence
                and dist_back <= 40.0
                and time_diff <= timedelta(minutes=8)
            )

            # 2. Same point as the current last_point_id inside dedup window
            is_same_point = (point_id == target.last_point_id) and (time_diff <= self._dedup_window)

            # 3. Target advancing forward towards the protected city (bounded by physically plausible jump distance)
            is_forward = False
            if last_point.distance_km and new_point.distance_km:
                forward_jump_km = last_point.distance_km - new_point.distance_km
                max_forward_km = (
                    (75.0 + time_diff_min * 16.0)
                    if drone_type in _ROCKET_TYPES
                    else (50.0 + time_diff_min * 10.0)
                )
                is_forward = (-10.0 <= forward_jump_km <= max_forward_km)
            else:
                is_forward = (new_point.level >= last_point.level)

            # 4. Upstream point reported with latency from a slower channel
            # (e.g. kpszsu reporting an upstream point a few minutes after monitoring reported downstream)
            is_lagged_upstream = False
            if last_point.distance_km and new_point.distance_km:
                dist_diff = new_point.distance_km - last_point.distance_km
                if 0.0 < dist_diff <= 70.0 and time_diff <= timedelta(minutes=8):
                    is_lagged_upstream = True
            elif new_point.level == last_point.level and time_diff <= timedelta(minutes=10):
                is_lagged_upstream = True

            if is_in_sequence or is_same_point or is_forward or is_lagged_upstream:
                if geo_km is not None:
                    dist_gap = geo_km
                elif last_point.distance_km and new_point.distance_km:
                    dist_gap = abs(last_point.distance_km - new_point.distance_km)
                else:
                    dist_gap = 0.0
                score = dist_gap + time_diff_min * 4.0
                if score < best_score:
                    best_score = score
                    candidate = target

        return candidate

    def process_message(
        self,
        post: RawPost,
        parsed: ParsedMessage,
        now: datetime | None = None,
    ) -> list[AlertEvent]:
        """Process a parsed post, update the target state and create alerts."""
        now = now or datetime.now(UTC)
        ref = self._get_ref()
        alerts: list[AlertEvent] = []

        # 1. Write to LearningStore for analytics and retraining
        if self._store and (parsed.is_jet or parsed.drone_type == DroneType.MISSILE or parsed.points):
            self._store.add_post(
                channel=post.channel,
                message_id=post.message_id,
                posted_at=post.posted_at_utc,
                text=post.text,
                is_target_related=True,
            )

        # 2. Process actions (shot down / lost / turned away)
        if parsed.action in (ActionType.DOWNED, ActionType.LOST, ActionType.DIVERTED):
            action_alerts = self._handle_action(post, parsed, now)
            alerts.extend(action_alerts)
            alerts.extend(self.check_timeouts(now))
            return alerts

        # If the post has no point mentions, link reply chains if replying to a tracked target message, then stop
        if not parsed.points:
            if post.reply_to_message_id is not None:
                for t in self.get_active_targets():
                    if (
                        (post.channel, post.reply_to_message_id) in t.message_ids
                        and (post.channel, post.message_id) not in t.message_ids
                    ):
                        t.message_ids.append((post.channel, post.message_id))
            alerts.extend(self.check_timeouts(now))
            return alerts

        # 3. Process the points in the message, grouped by line so multi-drone digests stay separate
        # while multi-point single lines (e.g. "повз Муровані Курилівці в бік Дунаївців") advance a single target.
        groups = parsed.point_groups if parsed.point_groups else [[pid] for pid in parsed.points]
        targets_matched_in_post: set[str] = set()
        pending_alerts_by_target: dict[str, AlertEvent] = {}

        for group in groups:
            line_target: Target | None = None
            for point_id in group:
                point = ref.points.get(point_id)
                if not point:
                    continue

                if line_target is not None:
                    target = line_target
                else:
                    target = self._find_matching_target(
                        point_id,
                        post.posted_at_utc,
                        drone_type=parsed.drone_type,
                        target_type=parsed.target_type,
                        is_new_target_marker=parsed.is_new_target_marker,
                        exclude_target_ids=targets_matched_in_post,
                    )

                is_new_target = False
                is_advance = False

                if target is None:
                    # Create a new target
                    is_new_target = True
                    is_advance = True
                    target_id = f"T-{post.posted_at_utc.strftime('%Y%m%d%H%M')}-{uuid.uuid4().hex[:4]}"
                    target = Target(
                        id=target_id,
                        points_sequence=[point_id],
                        last_point_id=point_id,
                        drone_type=parsed.drone_type,
                        target_type=parsed.target_type,
                        target_count=parsed.count,
                        status=TargetStatus.ACTIVE,
                        first_seen_utc=post.posted_at_utc,
                        last_seen_utc=post.posted_at_utc,
                        level=determine_level(point_id, point.level, is_regional=getattr(point, "is_regional", False)),
                        channels={post.channel},
                        message_ids=[(post.channel, post.message_id)],
                    )
                    self._active_targets[target_id] = target
                else:
                    # Update the existing target
                    if point_id not in target.points_sequence:
                        target.points_sequence.append(point_id)

                    if parsed.target_type:
                        target.target_type = parsed.target_type

                    # If a Level 3A/3B target shifts onto a standalone regional hub that is farther from
                    # the protected city (e.g. Yezupil 18 km -> Burshtyn 38 km, or explicit bypass wording),
                    # transition it to DIVERTED so subscribers immediately know the direct city threat turned away.
                    curr_last_pt = ref.points.get(target.last_point_id)
                    moving_away_to_regional = bool(
                        len(group) == 1
                        and curr_last_pt
                        and curr_last_pt.distance_km
                        and point.distance_km
                        and point.distance_km > curr_last_pt.distance_km
                    )
                    if (
                        bool(getattr(point, "is_regional", False))
                        and target.level in (AlertLevel.LEVEL_3A, AlertLevel.LEVEL_3B)
                        and (_IF_BYPASS_TO_REGIONAL_RE.search(normalize(post.text)) or moving_away_to_regional)
                    ):
                        prev_point_name = format_place_title(target.last_point_id)
                        if target.last_point_id in ref.points and ref.points[target.last_point_id].names:
                            prev_point_name = format_place_title(ref.points[target.last_point_id].names[0])
                        dest_name = format_place_title(point.names[0]) if point.names else format_place_title(point_id)
                        target.status = TargetStatus.DIVERTED
                        target.last_seen_utc = max(target.last_seen_utc, post.posted_at_utc)
                        if (post.channel, post.message_id) not in target.message_ids:
                            target.message_ids.append((post.channel, post.message_id))
                        source_links = [(post.channel, f"https://t.me/{post.channel}/{post.message_id}")] if (post.channel and post.message_id) else []
                        if self._is_siren_active_fn():
                            div_body = (
                                f"↗️ Ціль у районі {prev_point_name} відвернула на {dest_name}. "
                                "Залишайтеся в укриттях до оголошення відбою."
                            )
                        else:
                            div_body = (
                                f"↗️ Ціль у районі {prev_point_name} відвернула на {dest_name}. "
                                "Слідкуйте за офіційними повідомленнями і не ігноруйте сигнали "
                                "повітряної тривоги, якщо її все ж буде оголошено."
                            )
                        pending_alerts_by_target[target.id] = AlertEvent(
                            target_id=target.id,
                            level=AlertLevel.INFO,
                            title="Ціль змінила курс",
                            body=div_body,
                            is_silent=True,
                            source_links=source_links,
                        )
                        line_target = target
                        targets_matched_in_post.add(target.id)
                        continue

                    # Keep target.last_point_id monotonic (closest to protected city);
                    # do not overwrite a main-corridor Level 2/3 target with a regional point
                    curr_last_pt = ref.points.get(target.last_point_id)
                    is_regional_on_main_track = (
                        bool(getattr(point, "is_regional", False))
                        and target.level in (AlertLevel.LEVEL_2, AlertLevel.LEVEL_3A, AlertLevel.LEVEL_3B)
                    )
                    if not is_regional_on_main_track:
                        if curr_last_pt and curr_last_pt.distance_km and point.distance_km:
                            if point.distance_km < curr_last_pt.distance_km:
                                target.last_point_id = point_id
                                is_advance = True
                        else:
                            new_pt_level = determine_level(point_id, point.level, is_regional=getattr(point, "is_regional", False))
                            if self._level_rank(new_pt_level) > self._level_rank(target.level):
                                target.last_point_id = point_id
                                is_advance = True

                    target.last_seen_utc = max(target.last_seen_utc, post.posted_at_utc)

                    # Update the number of targets: if the new post states the number explicitly, use it as the most current
                    if parsed.explicit_count:
                        target.target_count = parsed.count

                    target.channels.add(post.channel)
                    if (post.channel, post.message_id) not in target.message_ids:
                        target.message_ids.append((post.channel, post.message_id))

                    # Escalate the level (never downgrade a LEVEL_2/3A/3B target to REGIONAL)
                    new_level = determine_level(point_id, point.level, is_regional=getattr(point, "is_regional", False))
                    if self._level_rank(new_level) > self._level_rank(target.level) or (
                        target.level == AlertLevel.LEVEL_1 and new_level == AlertLevel.REGIONAL
                    ):
                        target.level = new_level

                line_target = target
                targets_matched_in_post.add(target.id)

                # Record the mention in the learning store
                if self._store:
                    self._store.add_mention(
                        target_id=target.id,
                        point_id=point_id,
                        channel=post.channel,
                        posted_at=post.posted_at_utc,
                        message_id=post.message_id,
                    )

                # Calculate the ETA using the furthest forward point on the track
                calc_point = ref.points.get(target.last_point_id, point)
                rem_min, rem_max, w_start, w_end, w_str = calculate_eta(
                    point=calc_point,
                    ref=ref,
                    post_time_utc=post.posted_at_utc,
                    current_time_utc=now,
                    drone_type=target.drone_type,
                )
                target.eta_min_minutes = rem_min
                target.eta_max_minutes = rem_max
                target.eta_window_start_utc = w_start
                target.eta_window_end_utc = w_end

                # Confidence
                if len(target.channels) >= 2 or "на іф" in normalize(post.text) or "франківськ" in normalize(post.text):
                    target.confidence = "high"
                elif len(target.points_sequence) >= 2:
                    target.confidence = "medium"
                else:
                    target.confidence = "low"

                # 4. Build the alert
                # Only trigger a new alert if the target advanced to a new point, escalated level, is a new regional vector, or is brand new.
                # Lagged/repeated upstream posts are treated as non-alert updates (is_update=True).
                alerted_points = self._target_alerted_points.setdefault(target.id, set())
                is_new_point_for_target = point_id not in alerted_points
                last_alerted = self._target_last_alerted_level.get(target.id)
                should_alert = False
                is_update = False

                level_escalated = (last_alerted is not None and self._level_rank(target.level) > self._level_rank(last_alerted))
                point_advanced = (is_advance and is_new_point_for_target)

                if is_new_target or last_alerted is None or level_escalated or point_advanced:
                    should_alert = True
                    alerted_points.add(point_id)
                else:
                    is_update = True

                # If the post is too stale (e.g. from a Telethon backlog replay after reconnect/restart,
                # or an edit to an old message), do not broadcast a new alert to subscribers.
                post_age_min = max(0.0, (now - post.posted_at_utc).total_seconds() / 60.0)
                if target.drone_type in _ROCKET_TYPES:
                    max_age_min = 5.0
                elif target.drone_type == DroneType.JET:
                    max_age_min = 7.0
                else:
                    max_age_min = 15.0
                is_stale_post = post_age_min > max_age_min or (post.is_edit and post_age_min > 5.0)

                if is_stale_post and should_alert:
                    logger.warning(
                        "Пропуск запізнілого сповіщення: пост %s/%s опубліковано %.1f хв тому (поріг %.1f хв)",
                        post.channel,
                        post.message_id,
                        post_age_min,
                        max_age_min,
                    )
                    should_alert = False
                    is_update = True

                if should_alert or is_update:
                    prev_alert = pending_alerts_by_target.get(target.id)
                    effective_is_update = is_update and (prev_alert is None or prev_alert.is_update)
                    alert = self._build_alert(target, calc_point, w_str, post=post, is_update=effective_is_update)
                    pending_alerts_by_target[target.id] = alert
                    if should_alert:
                        target.alerted = True
                        self._target_last_alerted_level[target.id] = target.level

        alerts.extend(pending_alerts_by_target.values())
        alerts.extend(self.check_timeouts(now))
        return alerts

    def _handle_action(
        self,
        post: RawPost,
        parsed: ParsedMessage,
        now: datetime,
    ) -> list[AlertEvent]:
        """Safe asymmetric handling of shoot-down and turn-away (rule F7)."""
        alerts: list[AlertEvent] = []
        target: Target | None = None
        matched_dest: str | None = parsed.divert_destination
        ref = self._get_ref()

        # 1. If an explicit action_point_id was mentioned (e.g. "повз Дунаївці курсом на Городок", "біля Тлумача збито"),
        # the target MUST be near that point. Never fall back to a distant target if no target is near action_point_id.
        if parsed.action_point_id:
            p_act = ref.points.get(parsed.action_point_id)
            candidates = [t for t in self.get_active_targets() if t.drone_type == parsed.drone_type]
            if not candidates:
                candidates = self.get_active_targets()

            best_dist = float("inf")
            for cand in candidates:
                time_diff = abs(post.posted_at_utc - cand.last_seen_utc)
                if time_diff > self._max_gap:
                    continue
                if cand.last_point_id == parsed.action_point_id or parsed.action_point_id in cand.points_sequence:
                    dist = 0.0
                else:
                    p_cand = ref.points.get(cand.last_point_id)
                    if p_act and p_cand and p_act.distance_km and p_cand.distance_km:
                        dist = abs(p_act.distance_km - p_cand.distance_km)
                    else:
                        dist = 999.0
                if dist <= 50.0 and dist < best_dist:
                    best_dist = dist
                    target = cand

            if target is None:
                return alerts

        # 2. If no action_point_id was mentioned, match against active targets with stage/time/reply validation
        elif self._active_targets:
            # If the action post is a reply to another message in the channel (e.g. "Відвернув на Головне"
            # replying to a Kovel/Volyn post), it can ONLY apply to a target that actually includes
            # the replied-to message ID in its history.
            if post.reply_to_message_id is not None:
                active_all = [
                    t for t in self.get_active_targets()
                    if (post.channel, post.reply_to_message_id) in t.message_ids
                ]
            else:
                active_same_type = [t for t in self.get_active_targets() if t.drone_type == parsed.drone_type]
                active_all = active_same_type if active_same_type else self.get_active_targets()

            active_sorted = sorted(active_all, key=lambda t: t.last_seen_utc, reverse=True)

            if parsed.action == ActionType.DIVERTED:
                dest_candidates = parsed.divert_destinations if parsed.divert_destinations else (
                    [parsed.divert_destination] if parsed.divert_destination else [None]
                )
                for cand in active_sorted:
                    time_diff = abs(post.posted_at_utc - cand.last_seen_utc)
                    if time_diff > self._max_gap:
                        continue
                    p_cand = ref.points.get(cand.last_point_id)
                    cand_dist = p_cand.distance_km if p_cand else None
                    cand_reg = bool(getattr(p_cand, "is_regional", False)) if p_cand else False
                    cand_ctx = bool(getattr(p_cand, "is_contextual", False)) if p_cand else False
                    time_diff_min = time_diff.total_seconds() / 60.0
                    is_explicit_divert = bool(
                        re.search(r"(?i)\b(відверну\w*|відверта\w*|змінил\w*\s+курс)\b", post.text)
                    )
                    for d in dest_candidates:
                        if self._is_divert_compatible(
                            cand_dist,
                            cand.level,
                            cand_reg,
                            d,
                            is_contextual=cand_ctx,
                            time_diff_min=time_diff_min,
                            is_explicit_divert=is_explicit_divert,
                        ):
                            target = cand
                            matched_dest = d
                            break
                    if target is not None:
                        break
            else:
                # For generic DOWNED/LOST without a settlement name, only match a recently updated target (<= 15 min)
                for cand in active_sorted:
                    time_diff = abs(post.posted_at_utc - cand.last_seen_utc)
                    if time_diff <= timedelta(minutes=15):
                        target = cand
                        break

        if target is None:
            return alerts

        if not target.alerted:
            logger.info("Пропуск сповіщення про дію: ціль %s не була анонсована підписникам", target.id)
            if parsed.action in (ActionType.DOWNED, ActionType.LOST):
                if target.target_count > 1:
                    target.target_count -= 1
                else:
                    target.status = TargetStatus.PROBABLY_DOWNED
            elif parsed.action == ActionType.DIVERTED:
                target.status = TargetStatus.DIVERTED
            return alerts

        if (post.channel, post.message_id) not in target.message_ids:
            target.message_ids.append((post.channel, post.message_id))

        point_name = format_place_title(target.last_point_id)
        if target.last_point_id in ref.points and ref.points[target.last_point_id].names:
            point_name = format_place_title(ref.points[target.last_point_id].names[0])


        source_links: list[tuple[str, str]] = []
        if post and post.channel and post.message_id:
            source_links.append((post.channel, f"https://t.me/{post.channel}/{post.message_id}"))

        if parsed.action in (ActionType.DOWNED, ActionType.LOST):
            if target.target_count > 1:
                # Decrease the target counter in the group
                target.target_count -= 1
                if self._is_siren_active_fn():
                    body = (
                        f"⚪️ За повідомленнями каналів, одну з цілей імовірно збито або втрачено. "
                        f"Ще {target.target_count} ціль(і) може бути в повітрі. "
                        f"Залишайтеся в укриттях до офіційного відбою."
                    )
                else:
                    body = (
                        f"⚪️ За повідомленнями каналів, одну з цілей імовірно збито або втрачено. "
                        f"Ще {target.target_count} ціль(і) може бути в повітрі. "
                        f"Слідкуйте за офіційними повідомленнями і не ігноруйте сигнали "
                        f"повітряної тривоги, якщо її буде оголошено."
                    )
                alerts.append(AlertEvent(
                    target_id=target.id,
                    level=AlertLevel.INFO,
                    title="Оновлення: часткове ураження цілі",
                    body=body,
                    is_silent=False,
                    source_links=source_links,
                ))
            else:
                target.status = TargetStatus.PROBABLY_DOWNED
                if self._is_siren_active_fn():
                    body = (
                        "⚪️ За повідомленнями каналів, ціль, яку ми відстежували, імовірно, уражена або втрачена. "
                        "Це не скасування тривоги: залишайтеся в укриттях до офіційного відбою ОВА/ПС."
                    )
                else:
                    body = (
                        "⚪️ За повідомленнями каналів, ціль, яку ми відстежували, імовірно, уражена або втрачена. "
                        "Слідкуйте за офіційними повідомленнями і не ігноруйте сигнали "
                        "повітряної тривоги, якщо її все ж буде оголошено."
                    )
                alerts.append(AlertEvent(
                    target_id=target.id,
                    level=AlertLevel.INFO,
                    title="Ціль імовірно збита / втрачена",
                    body=body,
                    is_silent=True,
                    source_links=source_links,
                ))

        elif parsed.action == ActionType.DIVERTED:
            target.status = TargetStatus.DIVERTED
            dest_str = f" на {matched_dest}" if matched_dest else ""
            if self._is_siren_active_fn():
                body = (
                    f"↗️ Ціль у районі {point_name} відвернула{dest_str}. "
                    f"Залишайтеся в укриттях до оголошення відбою."
                )
            else:
                body = (
                    f"↗️ Ціль у районі {point_name} відвернула{dest_str}. "
                    "Слідкуйте за офіційними повідомленнями і не ігноруйте сигнали "
                    "повітряної тривоги, якщо її все ж буде оголошено."
                )
            alerts.append(AlertEvent(
                target_id=target.id,
                level=AlertLevel.INFO,
                title="Ціль змінила курс",
                body=body,
                is_silent=True,
                source_links=source_links,
            ))

        return alerts

    def _build_alert(
        self,
        target: Target,
        point,
        window_str: str,
        post: RawPost | None = None,
        is_update: bool = False,
    ) -> AlertEvent:
        point_display = format_place_title(point.names[0]) if point.names else format_place_title(target.last_point_id)
        count_prefix = f"{target.target_count}х " if target.target_count > 1 else ""

        # Collect the links to the original sources
        source_links: list[tuple[str, str]] = []
        if post and post.channel and post.message_id:
            source_links.append((post.channel, f"https://t.me/{post.channel}/{post.message_id}"))
        elif target.message_ids:
            for ch, mid in target.message_ids[-2:]:
                source_links.append((ch, f"https://t.me/{ch}/{mid}"))

        if target.drone_type == DroneType.CONVENTIONAL:
            type_suffix = " (Шахед)"
        elif target.drone_type == DroneType.BALLISTIC:
            type_suffix = f" ({target.target_type or 'балістична ракета'})"
        elif target.drone_type == DroneType.MISSILE:
            type_suffix = f" ({target.target_type or 'крилата ракета'})"
        elif target.target_type:
            type_suffix = f" ({target.target_type})"
        else:
            type_suffix = " (реактивний)"

        if target.level == AlertLevel.REGIONAL or getattr(point, "is_regional", False):
            name_gen = getattr(point, "name_gen", "") or point_display
            dist = point.distance_km or 0.0
            if target.drone_type == DroneType.MISSILE:
                missile_detail = (
                    f" ({target.target_type})"
                    if target.target_type and target.target_type != "крилата ракета"
                    else ""
                )
                target_phrase = f"🚀 Зафіксовано рух крилатої ракети{missile_detail}"
            elif target.drone_type == DroneType.BALLISTIC:
                target_phrase = f"🚀 Зафіксовано балістичну загрозу{type_suffix}"
            else:
                target_phrase = f"⚠️ Зафіксовано рух БпЛА{type_suffix}"

            if self._is_siren_active_fn():
                title = f"ℹ️ {count_prefix}Рух у напрямку {name_gen} (~{dist:.0f} км від Франківська). Загроза в області"
                body = (
                    f"{target_phrase} у районі / напрямку н.п. **{point_display}** "
                    f"(~{dist:.0f} км від Івано-Франківська).\n\n"
                    f"🚨 **В області триває повітряна тривога.**\n"
                    f"Прямого курсу на Івано-Франківськ наразі немає, але загроза для області реальна. "
                    f"Залишайтеся в укриттях до офіційного відбою та слідкуйте за офіційними повідомленнями."
                )
            else:
                title = f"ℹ️ {count_prefix}Рух у напрямку {name_gen} (~{dist:.0f} км від Франківська). Ймовірна тривога в області"
                body = (
                    f"{target_phrase} у районі / напрямку н.п. **{point_display}** "
                    f"(~{dist:.0f} км від Івано-Франківська).\n\n"
                    f"🚨 **Найімовірніше, в області буде оголошено тривогу.**\n"
                    f"Прямого курсу на Івано-Франківськ наразі немає, але загроза для області реальна. "
                    f"Слідкуйте за офіційними повідомленнями та будьте готові перейти в укриття."
                )
            is_silent = False if target.drone_type in _ROCKET_TYPES else (dist > 30.0)

        elif target.level in (AlertLevel.LEVEL_1, AlertLevel.LEVEL_2, AlertLevel.LEVEL_3A):
            if target.level == AlertLevel.LEVEL_1:
                title = f"🟡 {count_prefix}Потенційна загроза{type_suffix}: {point_display}"
                body = f"⏱ У разі руху в напрямку міста — орієнтовно: **{window_str}**"
                is_silent = True
            elif target.level == AlertLevel.LEVEL_2:
                title = f"🟠 {count_prefix}Наближення{type_suffix}: {point_display}"
                body = f"⏱ Орієнтовний час підльоту (якщо курс збережеться): **{window_str}**"
                is_silent = False
            else:  # LEVEL_3A
                title = f"🔴 {count_prefix}Небезпека (підліт){type_suffix}: {point_display}"
                body = f"⏱ Орієнтовний час підльоту до міста: **{window_str}**"
                is_silent = False

        else:  # LEVEL_3B
            title = f"🔴 {count_prefix}Небезпека біля / над містом{type_suffix}: {point_display}"
            body = "❗️ Ціль безпосередньо біля або над містом зараз! Перебувайте в безпечних місцях."
            is_silent = False

        return AlertEvent(
            target_id=target.id,
            level=target.level,
            title=title,
            body=body,
            is_silent=is_silent,
            eta_window_str=window_str,
            is_update=is_update,
            source_links=source_links,
        )


    @staticmethod
    def _level_rank(level: AlertLevel) -> int:
        ranks = {
            AlertLevel.LEVEL_1: 1,
            AlertLevel.REGIONAL: 1,
            AlertLevel.LEVEL_2: 2,
            AlertLevel.LEVEL_3A: 3,
            AlertLevel.LEVEL_3B: 4,
            AlertLevel.INFO: 0,
        }
        return ranks.get(level, 0)

    def check_timeouts(self, now: datetime | None = None) -> list[AlertEvent]:
        """Check for expired targets and transition them to lost or expired state."""
        now = now or datetime.now(UTC)
        alerts: list[AlertEvent] = []

        for target in list(self._active_targets.values()):
            if target.status != TargetStatus.ACTIVE:
                continue

            # Case 0: Regional target whose ETA window expired without escalating
            if (
                target.level == AlertLevel.REGIONAL
                and target.eta_window_end_utc
                and now > (target.eta_window_end_utc + timedelta(minutes=10))
            ):
                target.status = TargetStatus.LOST
                if self._store:
                    try:
                        self._store.label_target(
                            target.id,
                            OUTCOME_UNKNOWN,
                            notes="Regional target expired without approaching IF",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Не вдалося автоматично розмітити ціль %s: %s", target.id, exc)
                continue

            # Case 1: Level 1 target whose ETA window expired without reaching Level 2
            if (
                target.level == AlertLevel.LEVEL_1
                and target.eta_window_end_utc
                and now > target.eta_window_end_utc
            ):
                target.status = TargetStatus.LOST
                if self._store:
                    try:
                        self._store.label_target(
                            target.id,
                            OUTCOME_UNKNOWN,
                            notes="ETA expired at Level 1 without reaching Level 2",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Не вдалося автоматично розмітити ціль %s: %s", target.id, exc)

                if not target.alerted:
                    logger.debug("Пропуск сповіщення про таймаут: ціль %s не була анонсована підписникам", target.id)
                    continue

                source_links: list[tuple[str, str]] = []
                if target.message_ids:
                    for ch, mid in target.message_ids[-2:]:
                        source_links.append((ch, f"https://t.me/{ch}/{mid}"))

                body = (
                    "⚪️ Нових повідомлень про рух цілі в напрямку міста немає (час очікування минув). "
                    "Імовірно, змінила курс або втрачена, однак загроза може повторитися. "
                    "Слідкуйте за офіційними повідомленнями."
                )
                alerts.append(AlertEvent(
                    target_id=target.id,
                    level=AlertLevel.INFO,
                    title="Ціль змінила курс / втрачена",
                    body=body,
                    is_silent=True,
                    source_links=source_links,
                ))
                continue

            # Case 2: Level 2 target whose ETA window expired without reaching Level 3
            if (
                target.level == AlertLevel.LEVEL_2
                and target.eta_window_end_utc
                and now > (target.eta_window_end_utc + timedelta(minutes=4))
            ):
                target.status = TargetStatus.LOST
                if self._store:
                    try:
                        self._store.label_target(
                            target.id,
                            OUTCOME_UNKNOWN,
                            notes="ETA expired at Level 2 without reaching Level 3",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Не вдалося автоматично розмітити ціль %s: %s", target.id, exc)

                if not target.alerted:
                    logger.debug("Пропуск сповіщення про таймаут: ціль %s не була анонсована підписникам", target.id)
                    continue

                source_links: list[tuple[str, str]] = []
                if target.message_ids:
                    for ch, mid in target.message_ids[-2:]:
                        source_links.append((ch, f"https://t.me/{ch}/{mid}"))

                body = (
                    "⚪️ Нових повідомлень про рух цілі в напрямку міста немає (час очікування минув). "
                    "Імовірно, змінила курс або втрачена, однак загроза може повторитися. "
                    "Слідкуйте за офіційними повідомленнями."
                )
                alerts.append(AlertEvent(
                    target_id=target.id,
                    level=AlertLevel.INFO,
                    title="Ціль змінила курс / втрачена",
                    body=body,
                    is_silent=True,
                    source_links=source_links,
                ))
                continue

            # Case 3: Level 3A or Level 3B target whose ETA window expired
            if (
                target.level in (AlertLevel.LEVEL_3A, AlertLevel.LEVEL_3B)
                and target.eta_window_end_utc
                and now > (target.eta_window_end_utc + timedelta(minutes=4))
            ):
                target.status = TargetStatus.LOST
                if self._store:
                    try:
                        self._store.label_target(
                            target.id,
                            OUTCOME_UNKNOWN,
                            notes=f"ETA expired at {target.level.value}",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Не вдалося автоматично розмітити ціль %s: %s", target.id, exc)

                if not target.alerted:
                    logger.debug("Пропуск сповіщення про таймаут: ціль %s не була анонсована підписникам", target.id)
                    continue

                source_links: list[tuple[str, str]] = []
                if target.message_ids:
                    for ch, mid in target.message_ids[-2:]:
                        source_links.append((ch, f"https://t.me/{ch}/{mid}"))

                body = (
                    "⚪️ Нових повідомлень про рух цілі в напрямку міста немає (час очікування минув). "
                    "Імовірно, змінила курс або уражена/втрачена, однак загроза може повторитися. "
                    "Слідкуйте за офіційними повідомленнями."
                )
                alerts.append(AlertEvent(
                    target_id=target.id,
                    level=AlertLevel.INFO,
                    title="Ціль змінила курс або втрачена",
                    body=body,
                    is_silent=True,
                    source_links=source_links,
                ))
                continue

            # Case 5: General cleanup for targets older than 45 minutes
            if (now - target.last_seen_utc) > timedelta(minutes=45):
                target.status = TargetStatus.EXPIRED

        return alerts
