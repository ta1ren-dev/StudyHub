"""Event-driven Study Monitor orchestrator with lock, first-run bootstrap, and 2-layer triage."""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

import httpx
from pydantic import BaseModel, Field

from studyhub.config import SettingsBundle
from studyhub.llm import BaseLLMAdapter, build_llm_adapter
from studyhub.monitor.state import (
    CONTENT_HASH_TTL_SECONDS,
    MonitorLock,
    MonitorLockError,
    MonitorState,
    RecentFileChange,
    compute_item_content_hash,
    load_monitor_state,
    save_monitor_state,
)
from studyhub.monitor.triage import (
    MAX_LLM_BATCH_SIZE,
    check_layer1_keywords,
    run_layer2_batch_triage,
)
from studyhub.moodle import (
    MoodleAPIError,
    MoodleClient,
    MoodleIncomingItem,
    sync_course,
)
from studyhub.notifiers import BaseNotifier, NotificationMessage, build_notifiers
from studyhub.schedule import (
    AgentSchedule,
    BaseScheduleSource,
    PEError,
    ScheduleFetchError,
    VKWallClient,
    load_pe_tracker,
    sync_pe_from_source,
    sync_schedule,
)
from studyhub.updater import UpdateError, check_github_update
from studyhub.utils import get_launcher_name

logger = logging.getLogger("studyhub.monitor.runner")


class MonitorTickResult(BaseModel):
    """Structured summary of a single `studyhub monitor run` tick."""

    bootstrapped: bool = False
    skipped_due_to_lock: bool = False
    skipped_due_to_pause: bool = False
    auto_vacation_active: bool = False
    new_messages_count: int = 0
    deduped_content_count: int = 0
    layer1_alerts_sent: int = 0
    layer2_alerts_sent: int = 0
    llm_invoked: bool = False
    circuit_breaker_tripped: bool = False
    pe_trap_alerts_sent: int = 0
    schedule_diffs_sent: int = 0
    pe_synced: bool = False
    pe_alerts_sent: int = 0
    update_checked: bool = False
    update_alert_sent: bool = False
    files_scanned: bool = False
    file_changes_detected: int = 0
    errors: list[str] = Field(default_factory=list)


def _send_to_all(
    notifiers: list[BaseNotifier],
    msg: NotificationMessage,
    *,
    dry_run: bool,
) -> int:
    delivered = 0
    for notifier in notifiers:
        if notifier.send(msg, dry_run=dry_run):
            delivered += 1
    return delivered


def _schedule_to_snapshot(schedule: AgentSchedule) -> dict[str, dict[str, str]]:
    return {
        ev.id: {
            "start_iso": ev.start_iso,
            "end_iso": ev.end_iso,
            "subject": ev.subject,
            "room": ev.room,
            "teacher": ev.teacher,
        }
        for ev in schedule.events
        if ev.source != "vk_pe_xlsx"
    }


def _diff_schedule_snapshots(
    prev: dict[str, dict[str, str]],
    curr: dict[str, dict[str, str]],
    *,
    now_iso: str,
) -> list[tuple[str, str]]:
    """Return list of (dedup_key, human_description) for meaningful upcoming schedule changes."""
    if not prev:
        return []
    prev_max_date = max(
        (info.get("start_iso", "")[:10] for info in prev.values()),
        default="",
    )
    diffs: list[tuple[str, str]] = []
    # Only report changes for classes starting at or after now (ignore past events rolling off).
    for ev_id, new_info in curr.items():
        if new_info["start_iso"] < now_iso:
            continue
        old_info = prev.get(ev_id)
        if old_info is None:
            # Do not fire false "added class" alerts when the sliding T+14 horizon
            # reveals a brand-new day beyond the previous snapshot's upper bound.
            if prev_max_date and new_info["start_iso"][:10] > prev_max_date:
                continue
            desc = (
                f"Добавлена пара: {new_info['start_iso'][:16]} — "
                f"{new_info['subject']} ({new_info['room'] or 'ауд. не указана'})"
            )
            diffs.append((f"sched_add:{ev_id}:{new_info['start_iso']}", desc))
        else:
            changes: list[str] = []
            if old_info["start_iso"] != new_info["start_iso"]:
                old_t = old_info["start_iso"][:16]
                new_t = new_info["start_iso"][:16]
                changes.append(f"время {old_t} -> {new_t}")
            if old_info["room"] != new_info["room"]:
                changes.append(f"аудитория {old_info['room'] or '—'} -> {new_info['room'] or '—'}")
            if old_info["subject"] != new_info["subject"]:
                changes.append(f"предмет «{old_info['subject']}» -> «{new_info['subject']}»")
            if changes:
                desc = (
                    f"Изменение в расписании ({new_info['start_iso'][:16]} "
                    f"{new_info['subject']}): " + "; ".join(changes)
                )
                key = f"sched_chg:{ev_id}:{new_info['start_iso']}:{new_info['room']}"
                diffs.append((key, desc))

    for ev_id, old_info in prev.items():
        if old_info["start_iso"] < now_iso:
            continue
        if ev_id not in curr:
            desc = (
                f"Убрана пара из расписания: {old_info['start_iso'][:16]} — "
                f"{old_info['subject']} ({old_info['room'] or '—'})"
            )
            diffs.append((f"sched_del:{ev_id}:{old_info['start_iso']}", desc))

    return diffs


def _should_poll_files(
    state: MonitorState,
    *,
    now: datetime,
    interval_minutes: int,
    force_files: bool,
    is_bootstrap: bool,
) -> bool:
    if force_files or is_bootstrap or not state.last_file_poll_iso:
        return True
    try:
        last_dt = datetime.fromisoformat(state.last_file_poll_iso)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=now.tzinfo)
        return (now - last_dt) >= timedelta(minutes=interval_minutes)
    except ValueError:
        return True


def _should_poll_pe(
    state: MonitorState,
    *,
    now: datetime,
    interval_hours: int,
    force_pe: bool,
    is_bootstrap: bool,
) -> bool:
    if force_pe or is_bootstrap or not state.last_pe_poll_iso:
        return True
    try:
        last_dt = datetime.fromisoformat(state.last_pe_poll_iso)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=now.tzinfo)
        return (now - last_dt) >= timedelta(hours=interval_hours)
    except ValueError:
        return True


def _should_check_updates(
    state: MonitorState,
    *,
    now: datetime,
    interval_hours: int,
    is_bootstrap: bool,
) -> bool:
    if is_bootstrap or not state.last_update_check_iso:
        return True
    try:
        last_dt = datetime.fromisoformat(state.last_update_check_iso)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=now.tzinfo)
        return (now - last_dt) >= timedelta(hours=interval_hours)
    except ValueError:
        return True


def _should_check_vacation(
    state: MonitorState,
    *,
    now: datetime,
    interval_hours: int = 24,
) -> bool:
    if not state.last_vacation_check_iso:
        return True
    try:
        last_dt = datetime.fromisoformat(state.last_vacation_check_iso)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=now.tzinfo)
        return (now - last_dt) >= timedelta(hours=interval_hours)
    except ValueError:
        return True


def _has_active_class_within_days(
    schedule: AgentSchedule,
    *,
    start_date: date,
    days: int,
) -> bool:
    cutoff = start_date + timedelta(days=days - 1)
    for ev in schedule.events:
        if ev.source == "vk_pe_xlsx" or ev.status == "skip":
            continue
        ev_d = datetime.fromisoformat(ev.start_iso).date()
        if start_date <= ev_d <= cutoff:
            return True
    return False


def _filter_unseen_items(
    items: list[MoodleIncomingItem],
    state: MonitorState,
) -> list[MoodleIncomingItem]:
    seen_ids = set(state.seen_message_ids)
    seen_refs = set(state.seen_canonical_refs)
    unseen: list[MoodleIncomingItem] = []

    for it in items:
        if it.id in seen_ids:
            # For forum discussions, also detect edits/new replies via timemodified watermark.
            if it.discussion_id is not None:
                prev_mod = state.seen_forum_mod_map.get(str(it.discussion_id), 0)
                if it.timestamp > prev_mod:
                    unseen.append(it)
            continue
        if it.canonical_ref and it.canonical_ref in seen_refs:
            continue
        unseen.append(it)
    return unseen


def _record_items_seen(
    items: list[MoodleIncomingItem],
    state: MonitorState,
    *,
    now_ts: int,
) -> None:
    seen_ids = set(state.seen_message_ids)
    seen_refs = set(state.seen_canonical_refs)
    for it in items:
        if it.id not in seen_ids:
            state.seen_message_ids.append(it.id)
            seen_ids.add(it.id)
        if it.canonical_ref and it.canonical_ref not in seen_refs:
            state.seen_canonical_refs.append(it.canonical_ref)
            seen_refs.add(it.canonical_ref)
        if it.discussion_id is not None:
            prev_mod = state.seen_forum_mod_map.get(str(it.discussion_id), 0)
            if it.timestamp > prev_mod:
                state.seen_forum_mod_map[str(it.discussion_id)] = it.timestamp
        content_hash = compute_item_content_hash(it)
        state.seen_content_hashes.setdefault(content_hash, now_ts)


def _deduplicate_by_content_hash(
    items: list[MoodleIncomingItem],
    state: MonitorState,
    *,
    now_ts: int,
) -> tuple[list[MoodleIncomingItem], int]:
    """Filter out duplicate announcements across IDs/courses using 72h TTL content hashes."""
    state.prune_expired_content_hashes(now_ts=now_ts, ttl_seconds=CONTENT_HASH_TTL_SECONDS)
    unique: list[MoodleIncomingItem] = []
    skipped = 0
    seen_this_tick: set[str] = set()

    for it in items:
        chash = compute_item_content_hash(it)
        if chash in state.seen_content_hashes or chash in seen_this_tick:
            skipped += 1
            logger.info(
                "Skipping content-hash duplicate [%s] (%s, course=%s): %s",
                chash[:10],
                it.id,
                it.course_id,
                it.subject[:80],
            )
            continue
        seen_this_tick.add(chash)
        unique.append(it)
    return unique, skipped


def run_monitor_tick(
    bundle: SettingsBundle,
    *,
    bootstrap: bool = False,
    no_llm: bool = False,
    dry_run: bool = False,
    force_files: bool = False,
    force_pe: bool = False,
    schedule_source: BaseScheduleSource | None = None,
    moodle_client: MoodleClient | None = None,
    notifiers: list[BaseNotifier] | None = None,
    llm_adapter: BaseLLMAdapter | None = None,
    pe_vk_client: VKWallClient | None = None,
    pe_http_client: httpx.Client | None = None,
    update_http_client: httpx.Client | None = None,
) -> MonitorTickResult:
    """Execute one event-driven StudyHub monitor tick (0 tokens when idle or bootstrapping)."""
    if bundle.config.monitor.paused and not bootstrap:
        logger.info("StudyHub monitor is paused (monitor.paused=true); skipping tick.")
        return MonitorTickResult(skipped_due_to_pause=True)

    lock_path = bundle.paths.state_dir / "monitor.lock"
    lock: MonitorLock | None = None
    if not dry_run:
        lock = MonitorLock(lock_path)
        try:
            lock.acquire()
        except MonitorLockError as exc:
            logger.info("%s — skipping overlapping tick.", exc)
            return MonitorTickResult(skipped_due_to_lock=True)

    try:
        return _execute_tick(
            bundle,
            bootstrap=bootstrap,
            no_llm=no_llm,
            dry_run=dry_run,
            force_files=force_files,
            force_pe=force_pe,
            schedule_source=schedule_source,
            moodle_client=moodle_client,
            notifiers=notifiers,
            llm_adapter=llm_adapter,
            pe_vk_client=pe_vk_client,
            pe_http_client=pe_http_client,
            update_http_client=update_http_client,
        )
    finally:
        if lock is not None:
            lock.release()


def _execute_tick(
    bundle: SettingsBundle,
    *,
    bootstrap: bool,
    no_llm: bool,
    dry_run: bool,
    force_files: bool,
    force_pe: bool,
    schedule_source: BaseScheduleSource | None,
    moodle_client: MoodleClient | None,
    notifiers: list[BaseNotifier] | None,
    llm_adapter: BaseLLMAdapter | None,
    pe_vk_client: VKWallClient | None,
    pe_http_client: httpx.Client | None,
    update_http_client: httpx.Client | None,
) -> MonitorTickResult:
    tz = bundle.config.tzinfo
    now = datetime.now(tz)
    now_iso = now.isoformat()
    today_iso = now.date().isoformat()

    state, state_existed = load_monitor_state(bundle.paths.monitor_state_file)
    is_bootstrap = bootstrap or (not state_existed)
    result = MonitorTickResult(bootstrapped=is_bootstrap)
    active_notifiers = notifiers if notifiers is not None else build_notifiers(bundle, now=now)
    sent_keys = set(state.sent_alert_keys)

    # ------------------------------------------------------------------
    # Auto-vacation check (14-day lookahead; wakes 7 days before classes)
    # ------------------------------------------------------------------
    mon_cfg = bundle.config.monitor
    if (
        not is_bootstrap
        and mon_cfg.auto_vacation
        and not mon_cfg.paused_by_user
        and state.auto_vacation_active
    ):
        if _should_check_vacation(state, now=now, interval_hours=24):
            try:
                probe = sync_schedule(
                    bundle,
                    days=14,
                    start_date=now.date(),
                    dry_run=True,
                    source=schedule_source,
                )
                if not dry_run:
                    state.last_vacation_check_iso = now_iso
                if not probe.agent_schedule.is_stale and _has_active_class_within_days(
                    probe.agent_schedule, start_date=now.date(), days=7
                ):
                    logger.info(
                        "Classes detected within 7 days — automatically exiting vacation mode."
                    )
                    state.auto_vacation_active = False
                else:
                    if not dry_run:
                        save_monitor_state(bundle.paths.monitor_state_file, state)
                    return MonitorTickResult(
                        skipped_due_to_pause=True,
                        auto_vacation_active=True,
                    )
            except ScheduleFetchError:
                return MonitorTickResult(
                    skipped_due_to_pause=True,
                    auto_vacation_active=True,
                )
        else:
            return MonitorTickResult(
                skipped_due_to_pause=True,
                auto_vacation_active=True,
            )

    boot_t0 = time.monotonic()
    if is_bootstrap:
        logger.info(
            "Running silent monitor bootstrap (0 alerts, 0 LLM calls) to initialize watermarks."
        )
        state.bootstrapped_at_iso = now_iso

    # ------------------------------------------------------------------
    # 0. PE schedule sync (VK / shared feed, throttled to poll_interval_hours; 0 tokens)
    # ------------------------------------------------------------------
    pe_cfg = bundle.config.pe
    if pe_cfg.enabled and _should_poll_pe(
        state,
        now=now,
        interval_hours=pe_cfg.poll_interval_hours,
        force_pe=force_pe,
        is_bootstrap=is_bootstrap,
    ):
        pe_t0 = time.monotonic()
        vk_token = (
            bundle.secrets.vk_access_token.get_secret_value()
            if bundle.secrets.vk_access_token is not None
            else None
        )
        pe_llm = (
            None
            if (is_bootstrap or no_llm or not bundle.config.llm.enabled)
            else (llm_adapter or build_llm_adapter(bundle.config.llm, no_llm=no_llm))
        )
        try:
            pe_report = sync_pe_from_source(
                pe_cfg=pe_cfg,
                tracker_path=bundle.paths.pe_tracker_file,
                tz=tz,
                vk_token=vk_token,
                dry_run=dry_run,
                vk_client=pe_vk_client,
                http_client=pe_http_client,
                llm_adapter=pe_llm,
            )
            result.pe_synced = True
            if not dry_run:
                state.last_pe_poll_iso = now_iso

            if is_bootstrap:
                logger.info(
                    "Bootstrap [1/5] PE synced via %s (regular=%d, extra=%d) in %.2fs",
                    pe_report.source_used,
                    pe_report.regular_slots_total,
                    pe_report.extra_slots_total,
                    time.monotonic() - pe_t0,
                )
                for post in pe_report.relevant_text_posts:
                    pkey = f"vk_pe_post:{post.post_id}"
                    if pkey not in sent_keys:
                        state.sent_alert_keys.append(pkey)
                        sent_keys.add(pkey)
            else:
                if pe_report.regular_updated or pe_report.extra_updated:
                    parts: list[str] = []
                    if pe_report.regular_updated:
                        parts.append(
                            f"Основное расписание обновлено "
                            f"(подходящих слотов: {pe_report.matching_regular_slots})."
                        )
                    if pe_report.extra_updated:
                        parts.append(
                            f"Расписание допзанятий обновлено "
                            f"(подходящих слотов: {pe_report.matching_extra_slots})."
                        )
                        tracker_now = load_pe_tracker(bundle.paths.pe_tracker_file)
                        if tracker_now.feed and tracker_now.feed.extra_announcement:
                            parts.append(f"\n{tracker_now.feed.extra_announcement[:400]}")
                    msg = NotificationMessage(
                        title=f"Физкультура ({pe_cfg.department or 'ТГУ'}): обновлено расписание",
                        body="\n".join(parts),
                        severity="action",
                        source="vk_pe_update",
                    )
                    _send_to_all(active_notifiers, msg, dry_run=dry_run)
                    result.pe_alerts_sent += 1

                if pe_report.llm_fallback_used:
                    msg = NotificationMessage(
                        title="⚠️ PE-парсер: сработал LLM-fallback",
                        body="\n".join(pe_report.warnings)
                        or "Структура .xlsx физкультуры изменилась — проверь слоты вручную.",
                        severity="action",
                        source="vk_pe_llm_fallback",
                    )
                    _send_to_all(active_notifiers, msg, dry_run=dry_run)
                    result.pe_alerts_sent += 1

                for post in pe_report.relevant_text_posts:
                    pkey = f"vk_pe_post:{post.post_id}"
                    if pkey in sent_keys:
                        continue
                    msg = NotificationMessage(
                        title=f"Физкультура (ВК · {pe_cfg.department or 'ТГУ'}): новое объявление",
                        body=post.text[:800],
                        severity="action",
                        source="vk_pe_post",
                        url=post.url,
                    )
                    _send_to_all(active_notifiers, msg, dry_run=dry_run)
                    result.pe_alerts_sent += 1
                    state.sent_alert_keys.append(pkey)
                    sent_keys.add(pkey)
        except PEError as exc:
            logger.warning("Monitor PE sync failed: %s", exc)
            result.errors.append(f"pe: {exc}")
    elif is_bootstrap:
        logger.info("Bootstrap [1/5] PE skipped (disabled)")

    # ------------------------------------------------------------------
    # 1. Schedule sync, PE Trap alerts, and upstream schedule diffing
    # ------------------------------------------------------------------
    sched_t0 = time.monotonic()
    try:
        built = sync_schedule(bundle, dry_run=dry_run, source=schedule_source)
        new_snapshot = _schedule_to_snapshot(built.agent_schedule)

        if is_bootstrap:
            logger.info(
                "Bootstrap [2/5] Schedule synced (%d events, stale=%s) in %.2fs",
                len(built.agent_schedule.events),
                built.agent_schedule.is_stale,
                time.monotonic() - sched_t0,
            )
            for trap in built.trap_alerts:
                if trap.dedup_key not in sent_keys:
                    state.sent_alert_keys.append(trap.dedup_key)
                    sent_keys.add(trap.dedup_key)
        else:
            # High-priority PE Trap alerts (deduplicated by rule_id + date + actual_subject)
            for trap in built.trap_alerts:
                if trap.dedup_key in sent_keys:
                    continue
                msg = NotificationMessage(
                    title=f"PE Trap: правило '{trap.rule_id}' заблокировано",
                    body=trap.message,
                    severity="critical",
                    source="schedule_pe_trap",
                )
                _send_to_all(active_notifiers, msg, dry_run=dry_run)
                result.pe_trap_alerts_sent += 1
                state.sent_alert_keys.append(trap.dedup_key)
                sent_keys.add(trap.dedup_key)

            # Upstream schedule diffs (only when data is live, not stale cache)
            if not built.agent_schedule.is_stale and state.last_schedule_snapshot:
                diffs = _diff_schedule_snapshots(
                    state.last_schedule_snapshot, new_snapshot, now_iso=now_iso
                )
                fresh_diffs = [(k, d) for k, d in diffs if k not in sent_keys]
                if fresh_diffs:
                    body = "\n".join(f"• {desc}" for _, desc in fresh_diffs[:15])
                    msg = NotificationMessage(
                        title=f"Изменения в расписании ({len(fresh_diffs)})",
                        body=body,
                        severity="action",
                        source="schedule_diff",
                    )
                    _send_to_all(active_notifiers, msg, dry_run=dry_run)
                    result.schedule_diffs_sent += len(fresh_diffs)
                    for key, _ in fresh_diffs:
                        state.sent_alert_keys.append(key)
                        sent_keys.add(key)

        if not built.agent_schedule.is_stale or not state.last_schedule_snapshot:
            state.last_schedule_snapshot = new_snapshot

        # Automatically enter vacation mode when live 14-day schedule has 0 active classes
        # (only when auto_vacation=True and user did not manually toggle paused_by_user)
        if (
            not is_bootstrap
            and mon_cfg.auto_vacation
            and not mon_cfg.paused_by_user
            and not built.agent_schedule.is_stale
            and built.agent_schedule.horizon_days >= 14
            and not _has_active_class_within_days(
                built.agent_schedule, start_date=now.date(), days=14
            )
        ):
            logger.info(
                "No active classes in next 14 days — enabling automatic vacation mode "
                "(will wake 7 days before classes resume)."
            )
            if not state.auto_vacation_active:
                vac_msg = NotificationMessage(
                    title="Включён режим каникул",
                    body=(
                        "В InTime нет пар ближайшие 14 дней — включил режим каникул "
                        "(проснусь сам за 7 дней до начала занятий).\n"
                        "Если сейчас сессия или практика, отключи тумблер «Режим каникул» в GUI."
                    ),
                    severity="info",
                    source="auto_vacation",
                )
                _send_to_all(active_notifiers, vac_msg, dry_run=dry_run)
            state.auto_vacation_active = True
            state.last_vacation_check_iso = now_iso
            result.auto_vacation_active = True
    except ScheduleFetchError as exc:
        logger.warning("Monitor schedule sync failed: %s", exc)
        result.errors.append(f"schedule: {exc}")

    # ------------------------------------------------------------------
    # 2. Moodle messages / forums / notifications + optional file scan
    # ------------------------------------------------------------------
    owns_moodle = False
    active_moodle = moodle_client
    if active_moodle is None and bundle.secrets.moodle_token is not None:
        active_moodle = MoodleClient(
            base_url=str(bundle.config.moodle.base_url),
            token=bundle.secrets.moodle_token.get_secret_value(),
            timeout_seconds=bundle.config.moodle.request_timeout_seconds,
        )
        owns_moodle = True

    if active_moodle is not None:
        mcfg = bundle.config.moodle
        moodle_msg_t0 = time.monotonic()
        try:
            courses = active_moodle.get_courses(
                active_only=mcfg.active_only,
                tracked_courses=mcfg.tracked_courses,
                ignored_courses=mcfg.ignored_courses,
                course_aliases=mcfg.course_aliases,
            )

            # 2a. Incoming messages/forums/notifications (every tick; 0 tokens if none new)
            incoming = active_moodle.fetch_incoming_items(courses)
            unseen_raw = _filter_unseen_items(incoming, state)
            now_ts = int(now.timestamp())

            if is_bootstrap:
                result.new_messages_count = len(unseen_raw)
                _record_items_seen(incoming, state, now_ts=now_ts)
                logger.info(
                    "Bootstrap [3/5] Moodle courses & messages indexed "
                    "(courses=%d, incoming=%d) in %.2fs",
                    len(courses),
                    len(incoming),
                    time.monotonic() - moodle_msg_t0,
                )
            elif unseen_raw:
                # Content-hash deduplication BEFORE Layer 1 and Layer 2 (72h TTL)
                unseen, deduped_cnt = _deduplicate_by_content_hash(
                    unseen_raw, state, now_ts=now_ts
                )
                result.deduped_content_count = deduped_cnt
                result.new_messages_count = len(unseen)

                if unseen:
                    # 1) Layer 1 (instant, 0 tokens) — fires IMMEDIATELY BEFORE calling LLM!
                    layer1_hits = check_layer1_keywords(
                        unseen, bundle.config.monitor.urgent_keywords
                    )
                    items_by_id = {it.id: it for it in unseen}
                    layer1_ids: set[str] = set()

                    for hit in layer1_hits:
                        layer1_ids.add(hit.item.id)
                        kw_str = ", ".join(hit.matched_keywords)
                        body_lines = [
                            f"Триггер (Слой 1): {kw_str}",
                            f"Источник: {hit.item.course_name or hit.item.source_kind}",
                        ]
                        if hit.item.author:
                            body_lines.append(f"Автор: {hit.item.author}")
                        body_lines.extend(["", hit.item.text[:800]])
                        msg = NotificationMessage(
                            title=f"Срочно: {hit.item.subject or 'Новое сообщение Moodle'}",
                            body="\n".join(body_lines),
                            severity="critical",
                            source="moodle_layer1",
                            url=hit.item.url,
                        )
                        _send_to_all(active_notifiers, msg, dry_run=dry_run)
                        result.layer1_alerts_sent += 1

                    # 2) Layer 2 (1 batched LLM call + circuit breaker > 15 items)
                    active_adapter = (
                        None
                        if (no_llm or not bundle.config.llm.enabled)
                        else (llm_adapter or build_llm_adapter(bundle.config.llm, no_llm=no_llm))
                    )
                    l2_results, llm_invoked, llm_error, tripped = run_layer2_batch_triage(
                        unseen,
                        today_iso=today_iso,
                        llm_adapter=active_adapter,
                        max_batch_size=MAX_LLM_BATCH_SIZE,
                    )
                    result.llm_invoked = llm_invoked
                    result.circuit_breaker_tripped = tripped

                    if tripped:
                        summary_lines = [
                            f"Получено {len(unseen)} новых сообщений "
                            f"(> лимита {MAX_LLM_BATCH_SIZE}). "
                            "Слой 2 LLM пропущен для защиты квоты.",
                            "",
                        ]
                        for it in unseen[:10]:
                            summary_lines.append(f"• [{it.source_kind}] {it.subject[:80]}")
                        msg = NotificationMessage(
                            title=f"Всплеск уведомлений Moodle ({len(unseen)})",
                            body="\n".join(summary_lines),
                            severity="action",
                            source="moodle_circuit_breaker",
                        )
                        _send_to_all(active_notifiers, msg, dry_run=dry_run)
                        result.layer2_alerts_sent += 1
                    elif active_adapter is None:
                        # No-LLM mode: deliver one compact grouped summary for non-Layer-1 messages
                        # so classmates without an AI CLI never lose ordinary announcements/DMs.
                        remaining = [it for it in unseen if it.id not in layer1_ids]
                        if remaining:
                            lines: list[str] = []
                            for it in remaining[:10]:
                                course_tag = f"[{it.course_name[:35]}] " if it.course_name else ""
                                subj = (it.subject or "Сообщение").strip()[:80]
                                snippet = " ".join(it.text.split())[:120]
                                line = f"• {course_tag}{subj}"
                                if snippet and snippet.lower() != subj.lower():
                                    line += f": {snippet}"
                                lines.append(line)
                            if len(remaining) > 10:
                                lines.append(f"… и ещё {len(remaining) - 10}")
                            msg = NotificationMessage(
                                title=f"Новые сообщения Moodle ({len(remaining)})",
                                body="\n".join(lines),
                                severity="info",
                                source="moodle_no_llm_summary",
                                url=remaining[0].url if len(remaining) == 1 else None,
                            )
                            _send_to_all(active_notifiers, msg, dry_run=dry_run)
                            result.layer2_alerts_sent += 1
                    elif llm_error is not None:
                        # Graceful degradation: send compact raw summary for non-Layer-1 items
                        remaining = [it for it in unseen if it.id not in layer1_ids]
                        if remaining:
                            lines = [
                                "⚠️ LLM-триаж недоступен — отправлена сырая сводка:",
                                "",
                                *(
                                    f"• {it.subject[:80]}: {it.text[:160]}"
                                    for it in remaining[:8]
                                ),
                            ]
                            msg = NotificationMessage(
                                title=f"Новые сообщения Moodle ({len(remaining)})",
                                body="\n".join(lines),
                                severity="action",
                                source="moodle_fallback",
                            )
                            _send_to_all(active_notifiers, msg, dry_run=dry_run)
                            result.layer2_alerts_sent += 1
                    elif l2_results:
                        for verdict in l2_results:
                            if verdict.priority == "NOISE":
                                continue
                            orig = items_by_id.get(verdict.id)
                            if verdict.id in layer1_ids and not verdict.suggested_override_yaml:
                                continue
                            body_parts = [verdict.summary]
                            if orig and orig.course_name:
                                body_parts.insert(0, f"Курс: {orig.course_name}")
                            if verdict.suggested_override_yaml:
                                body_parts.append(
                                    "\nЧерновик правки расписания:\n"
                                    f"{verdict.suggested_override_yaml}"
                                )
                            msg = NotificationMessage(
                                title=(
                                    f"[{verdict.priority}] "
                                    f"{orig.subject if orig else verdict.id}"
                                ),
                                body="\n".join(body_parts),
                                severity=(
                                    "critical" if verdict.priority == "CRITICAL" else "action"
                                ),
                                source="moodle_layer2",
                                url=orig.url if orig else None,
                            )
                            _send_to_all(active_notifiers, msg, dry_run=dry_run)
                            result.layer2_alerts_sent += 1

                # Record both accepted and content-deduped item IDs + content hashes
                _record_items_seen(incoming, state, now_ts=now_ts)

            # 2b. Separate file scan interval (default 60 min; 0 tokens)
            if _should_poll_files(
                state,
                now=now,
                interval_minutes=mcfg.file_poll_interval_minutes,
                force_files=force_files,
                is_bootstrap=is_bootstrap,
            ):
                files_t0 = time.monotonic()
                indexed_files_total = 0
                downloaded_files_total = 0
                result.files_scanned = True
                for course in courses:
                    try:
                        sync_res = sync_course(
                            active_moodle,
                            course,
                            courses_dir=bundle.paths.courses_dir,
                            hashes_path=bundle.paths.moodle_hashes_file,
                            state_dir=bundle.paths.state_dir,
                            tz=tz,
                            preview_lines=bundle.config.bundler.manifest_preview_lines,
                            dry_run=dry_run,
                            metadata_only=is_bootstrap,
                            ensure_local_files=False,
                        )
                    except MoodleAPIError as exc:
                        logger.warning("Monitor file sync failed for course %s: %s", course.id, exc)
                        result.errors.append(f"course {course.id}: {exc}")
                        continue

                    indexed_files_total += len(sync_res.files)
                    downloaded_files_total += sync_res.downloaded_count
                    changed_files = [
                        ev for ev in sync_res.files if ev.change_type in ("new", "updated")
                    ]
                    result.file_changes_detected += len(changed_files)
                    if is_bootstrap or not changed_files:
                        continue

                    for ev in changed_files:
                        state.recent_file_changes.append(
                            RecentFileChange(
                                course_id=course.id,
                                course_name=course.fullname,
                                filename=ev.filename,
                                change_type=ev.change_type,  # type: ignore[arg-type]
                                detected_at_iso=now_iso,
                                diff_preview=(ev.diff_summary[:400] if ev.diff_summary else None),
                            )
                        )
                        if ev.change_type == "updated":
                            diff_snippet = (ev.diff_summary or "")[:1200]
                            msg = NotificationMessage(
                                title=f"Тихая правка файла: {ev.filename}",
                                body=(
                                    f"Курс: {course.fullname}\n"
                                    f"Файл перезалит под тем же именем.\n\n{diff_snippet}"
                                ),
                                severity="action",
                                source="moodle_file_diff",
                            )
                            _send_to_all(active_notifiers, msg, dry_run=dry_run)

                if is_bootstrap:
                    logger.info(
                        "Bootstrap [4/5] Moodle files metadata indexed "
                        "(courses=%d, files=%d, downloads=%d) in %.2fs",
                        len(courses),
                        indexed_files_total,
                        downloaded_files_total,
                        time.monotonic() - files_t0,
                    )

                if not dry_run:
                    state.last_file_poll_iso = now_iso

        except MoodleAPIError as exc:
            logger.warning("Monitor Moodle poll failed: %s", exc)
            result.errors.append(f"moodle: {exc}")
        finally:
            if owns_moodle:
                active_moodle.close()
    elif is_bootstrap:
        logger.info("Bootstrap [3-4/5] Moodle skipped (MOODLE_TOKEN not configured)")

    # ------------------------------------------------------------------
    # 3. Periodic GitHub update check (0 tokens, every check_interval_hours)
    # ------------------------------------------------------------------
    ucfg = bundle.config.updates
    if (
        ucfg.enabled
        and ucfg.repo
        and _should_check_updates(
            state,
            now=now,
            interval_hours=ucfg.check_interval_hours,
            is_bootstrap=is_bootstrap,
        )
    ):
        upd_t0 = time.monotonic()
        try:
            chk = check_github_update(
                bundle.paths.root,
                repo=ucfg.repo,
                branch=ucfg.branch,
                client=update_http_client,
            )
            result.update_checked = True
            if not dry_run:
                state.last_update_check_iso = now_iso
            if is_bootstrap:
                logger.info(
                    "Bootstrap [5/5] GitHub update baseline checked (%s) in %.2fs",
                    (chk.remote_sha or "none")[:7],
                    time.monotonic() - upd_t0,
                )
                if chk.remote_sha:
                    state.notified_update_sha = chk.remote_sha
                    if chk.install_mode == "zip" and chk.local_sha is None and not dry_run:
                        from studyhub.utils import atomic_write_text

                        atomic_write_text(
                            bundle.paths.state_dir / "installed_commit.txt",
                            chk.remote_sha + "\n",
                        )
            elif (
                chk.install_mode == "zip"
                and chk.local_sha is None
                and chk.remote_sha
            ):
                # Fresh ZIP install without installed_commit.txt: baseline silently, no false alert
                if not dry_run:
                    from studyhub.utils import atomic_write_text

                    atomic_write_text(
                        bundle.paths.state_dir / "installed_commit.txt",
                        chk.remote_sha + "\n",
                    )
                    state.notified_update_sha = chk.remote_sha
            elif (
                chk.update_available
                and chk.remote_sha
                and chk.remote_sha != state.notified_update_sha
            ):
                short_sha = chk.remote_sha[:7]
                detail = f"\nИзменение: {chk.remote_message}" if chk.remote_message else ""
                launcher = get_launcher_name()
                msg = NotificationMessage(
                    title="Вышло обновление StudyHub",
                    body=(
                        f"Доступна новая версия ({short_sha} в {ucfg.repo}).{detail}\n"
                        f"Открой GUI (`{launcher}`) и нажми «Проверить / Обновить StudyHub» "
                        "или выполни `studyhub update`."
                    ),
                    severity="info",
                    source="studyhub_update",
                    url=chk.html_url,
                )
                _send_to_all(active_notifiers, msg, dry_run=dry_run)
                result.update_alert_sent = True
                if not dry_run:
                    state.notified_update_sha = chk.remote_sha
        except UpdateError as exc:
            logger.debug("Periodic GitHub update check skipped: %s", exc)

    state.last_poll_iso = now_iso
    if not dry_run:
        save_monitor_state(bundle.paths.monitor_state_file, state)

    if is_bootstrap:
        logger.info(
            "Bootstrap completed in %.2fs (errors=%d).",
            time.monotonic() - boot_t0,
            len(result.errors),
        )

    return result
