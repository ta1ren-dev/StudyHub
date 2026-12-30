"""StudyHub CLI entry point (Typer)."""

from __future__ import annotations

import contextlib
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import typer

from studyhub import __version__
from studyhub.bundler import load_bundle_plan, pack_bundles
from studyhub.config import EnvSecrets, SettingsBundle, load_settings
from studyhub.deadlines import (
    MoodleOverrideStatus,
    add_custom_deadline,
    build_deadlines_snapshot,
    build_plan_context,
    mark_deadline_done,
    parse_due_datetime_iso,
    parse_moodle_id_list,
    set_moodle_deadline_overrides,
)
from studyhub.llm import CLIAdapter, LLMError, TriageResult, build_llm_adapter
from studyhub.logging_setup import redact_text, register_secrets, setup_logging
from studyhub.monitor import generate_morning_digest, run_monitor_tick
from studyhub.moodle import (
    MoodleAPIError,
    MoodleClient,
    resolve_local_course_dir,
    sync_course,
)
from studyhub.notifiers import NotificationMessage, build_notifiers, build_telegram_notifier
from studyhub.schedule import (
    AgentSchedule,
    CustomEvent,
    DateOverride,
    EventStatus,
    EventType,
    PEError,
    RecurringRule,
    ScheduleFetchError,
    Weekday,
    build_pe_feed_from_vk,
    build_pe_schedule_events,
    count_semester_visits,
    count_weekly_visits,
    import_pe_xlsx_into_tracker,
    load_overrides,
    load_pe_tracker,
    log_pe_visit,
    prune_overrides,
    render_schedule_grid_markdown,
    render_schedule_grid_png,
    render_schedule_markdown,
    resolve_week_monday,
    save_overrides,
    set_pe_semester_offset,
    sync_pe_from_source,
    sync_schedule,
)
from studyhub.updater import UpdateError, apply_github_update, check_github_update
from studyhub.utils import atomic_write_json, atomic_write_text


def _configure_stdio_utf8() -> None:
    """Ensure Windows console stdout/stderr handle Cyrillic cleanly."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")


def _load_bundle_or_exit(config: Path | None, env: Path | None) -> SettingsBundle:
    try:
        bundle = load_settings(config_path=config, env_path=env)
    except Exception as exc:
        typer.secho(f"Config error: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    setup_logging(
        bundle.paths.log_file,
        level=logging.INFO,
        secrets=bundle.secrets.secret_values(),
    )
    return bundle


app = typer.Typer(
    name="studyhub",
    help="StudyHub — local, zero-token-first study automation toolkit (Windows, Linux, macOS).",
    no_args_is_help=True,
)
config_app = typer.Typer(help="Validate configuration and local environment.")
llm_app = typer.Typer(help="Inspect and smoke-test the configured LLM adapter.")
schedule_app = typer.Typer(help="Sync, inspect, and override university schedule.")
override_app = typer.Typer(help="Manage state/schedule_overrides.yaml rules and queue.")
monitor_app = typer.Typer(help="Run event-driven study monitor ticks and test notifiers.")
pe_app = typer.Typer(help="Sync, import, and track TSU PE schedule from VK or shared feed.")
deadline_app = typer.Typer(
    help="Manage manual deadlines, Moodle deadline overrides, and suspicious-deadline audit."
)
plan_app = typer.Typer(help="Generate compact 0-token JSON context for AI weekly planning.")

schedule_app.add_typer(override_app, name="override")
app.add_typer(config_app, name="config")
app.add_typer(llm_app, name="llm")
app.add_typer(schedule_app, name="schedule")
app.add_typer(monitor_app, name="monitor")
app.add_typer(pe_app, name="pe")
app.add_typer(deadline_app, name="deadline")
app.add_typer(plan_app, name="plan")


@app.callback()
def main_callback() -> None:
    _configure_stdio_utf8()


@app.command("version")
def version_cmd() -> None:
    """Print StudyHub version."""
    typer.echo(f"studyhub {__version__}")


@config_app.command("check")
def config_check(
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Validate config.yaml, .env key presence (never printing values), and LLM binary."""
    bundle = _load_bundle_or_exit(config, env)
    logging.getLogger("studyhub.cli").info("Configuration validated successfully via CLI.")

    cfg = bundle.config
    typer.secho("config.yaml: OK", fg=typer.colors.GREEN)
    typer.echo(f"  Timezone: {cfg.timezone}")
    typer.echo(
        f"  Moodle: {cfg.moodle.base_url} (service={cfg.moodle.service}, "
        f"active_only={cfg.moodle.active_only}, "
        f"poll={cfg.moodle.poll_interval_minutes}m / "
        f"files={cfg.moodle.file_poll_interval_minutes}m)"
    )
    typer.echo(
        f"  Schedule: {cfg.schedule.source} (horizon={cfg.schedule.horizon_days}d, "
        f"default_subgroup={cfg.schedule.subgroups.default!r}, "
        f"by_subject={len(cfg.schedule.subgroups.by_subject)})"
    )
    typer.echo(
        f"  PE: enabled={cfg.pe.enabled}, source_mode={cfg.pe.source_mode}, "
        f"department={cfg.pe.department!r}, quota={cfg.pe.weekly_quota}/wk "
        f"(target={cfg.pe.semester_target})"
    )
    typer.echo(
        f"  LLM: enabled={cfg.llm.enabled}, provider={cfg.llm.provider}, "
        f"command={cfg.llm.cli_command!r}"
    )

    if cfg.llm.enabled and cfg.llm.provider == "cli":
        adapter = CLIAdapter(command=cfg.llm.cli_command, timeout_seconds=cfg.llm.timeout_seconds)
        resolved = adapter.resolve_executable()
        if resolved is not None:
            typer.secho(f"  LLM executable: FOUND ({resolved})", fg=typer.colors.GREEN)
        else:
            typer.secho(
                f"  LLM executable: NOT FOUND for '{cfg.llm.cli_command}'",
                fg=typer.colors.YELLOW,
            )

    typer.echo(".env secrets (presence only):")
    for key, is_set in bundle.secrets.presence_summary().items():
        status = "SET" if is_set else "MISSING"
        color = typer.colors.GREEN if is_set else typer.colors.YELLOW
        typer.secho(f"  {key}: {status}", fg=color)

    typer.echo(f"Log file: {bundle.paths.log_file}")


@llm_app.command("test")
def llm_test(
    no_llm: bool = typer.Option(False, "--no-llm", help="Use MockLLMAdapter (0 tokens)"),
    prompt: str = typer.Option(
        (
            "Классифицируй учебное сообщение и верни строго JSON по схеме "
            '{"priority":"CRITICAL|ACTION|NOISE","summary":"...","suggested_override_yaml":null}. '
            "Сообщение: «Завтра пара по диффурам переносится в ауд. 302 (2)»."
        ),
        "--prompt",
        help="Prompt to send via UTF-8 stdin.",
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Smoke-test the configured LLM adapter (or mock with --no-llm) using UTF-8 stdin."""
    bundle = _load_bundle_or_exit(config, env)
    logger = logging.getLogger("studyhub.cli")
    adapter = build_llm_adapter(bundle.config.llm, no_llm=no_llm)
    typer.echo(f"Adapter: {type(adapter).__name__}")
    try:
        result = adapter.complete_json(prompt, TriageResult)
    except LLMError as exc:
        logger.error("LLM smoke test failed: %s", exc)
        typer.secho(f"LLM error: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho("LLM JSON response OK:", fg=typer.colors.GREEN)
    typer.echo(result.model_dump_json(indent=2))


@schedule_app.command("sync")
def schedule_sync(
    days: int | None = typer.Option(
        None, "--days", min=1, max=30, help="Horizon length in days (default from config.yaml)"
    ),
    start_date: str | None = typer.Option(
        None, "--start-date", help="Optional start date YYYY-MM-DD (default: today)"
    ),
    offline: bool = typer.Option(False, "--offline", help="Read only from local upstream cache"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Build schedule without writing output/ files"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Fetch InTime schedule, filter subgroups, apply overrides, and export Markdown + JSON."""
    bundle = _load_bundle_or_exit(config, env)
    parsed_start: date | None = None
    if start_date:
        try:
            parsed_start = date.fromisoformat(start_date)
        except ValueError as exc:
            typer.secho(f"Invalid --start-date '{start_date}': expected YYYY-MM-DD", err=True)
            raise typer.Exit(code=1) from exc

    try:
        result = sync_schedule(
            bundle,
            days=days,
            start_date=parsed_start,
            offline=offline,
            dry_run=dry_run,
        )
    except (ScheduleFetchError, ValueError) as exc:
        typer.secho(f"Schedule sync failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    sched = result.agent_schedule
    status_label = "DRY-RUN" if dry_run else "OK"
    typer.secho(
        f"Schedule sync {status_label}: {len(sched.events)} events "
        f"(horizon={sched.horizon_days}d, stale={sched.is_stale})",
        fg=typer.colors.GREEN if not sched.is_stale else typer.colors.YELLOW,
    )
    if sched.stale_warning:
        typer.secho(f"  {sched.stale_warning}", fg=typer.colors.YELLOW)
    for warn in sched.warnings:
        typer.secho(f"  {warn}", fg=typer.colors.YELLOW)
    if not dry_run:
        typer.echo(f"  Human:    {bundle.paths.schedule_human_file}")
        typer.echo(f"  Grid MD:  {bundle.paths.schedule_grid_md_file}")
        typer.echo(f"  Grid PNG: {bundle.paths.schedule_grid_png_file}")
        typer.echo(f"  Agent:    {bundle.paths.schedule_agent_file}")


@schedule_app.command("send")
def schedule_send(
    week: bool = typer.Option(False, "--week", help="Send current Mon–Sat week"),
    next_week: bool = typer.Option(False, "--next-week", help="Send next Mon–Sat week"),
    with_md: bool = typer.Option(
        False, "--with-md", help="Also attach schedule_human.md and schedule_grid.md"
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Build weekly grid strictly from local upstream cache"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render grid PNG/MD without sending to Telegram"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Render weekly schedule_grid.png (and optional .md files) and send to Telegram."""
    bundle = _load_bundle_or_exit(config, env)
    if week and next_week:
        typer.secho("Use either --week or --next-week, not both.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    today = datetime.now(bundle.config.tzinfo).date()
    week_monday = resolve_week_monday(today, this_week=week, next_week=next_week)
    week_end = week_monday + timedelta(days=5)

    try:
        built = sync_schedule(
            bundle,
            days=7,
            start_date=week_monday,
            offline=offline,
            dry_run=True,
        )
    except (ScheduleFetchError, ValueError) as exc:
        typer.secho(f"Schedule send failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    pe_summary: str | None = None
    if bundle.config.pe.enabled:
        tracker = load_pe_tracker(bundle.paths.pe_tracker_file)
        w_done = count_weekly_visits(tracker, week_monday)
        s_done = count_semester_visits(tracker)
        dept = bundle.config.pe.department or "Физра"
        pe_summary = (
            f"Физра ({dept}): {w_done}/{bundle.config.pe.weekly_quota} на неделе "
            f"({s_done}/{bundle.config.pe.semester_target})"
        )

    # Write weekly grid artifacts (and human MD if requested) without clobbering 14d agent JSON
    grid_md = render_schedule_grid_markdown(
        built.agent_schedule,
        week_start=week_monday,
        raw_types_by_id=built.raw_types_by_id,
        pe_summary=pe_summary,
    )
    atomic_write_text(bundle.paths.schedule_grid_md_file, grid_md)
    render_schedule_grid_png(
        built.agent_schedule,
        bundle.paths.schedule_grid_png_file,
        week_start=week_monday,
        raw_types_by_id=built.raw_types_by_id,
        pe_summary=pe_summary,
        today=today,
    )
    if with_md:
        human_md = render_schedule_markdown(
            built.agent_schedule,
            raw_types_by_id=built.raw_types_by_id,
            date_from=week_monday,
            date_to=week_monday + timedelta(days=6),
        )
        atomic_write_text(bundle.paths.schedule_human_file, human_md)

    span_short = f"{week_monday.strftime('%d.%m')} – {week_end.strftime('%d.%m')}"
    span_full = f"{week_monday.strftime('%d.%m')} – {week_end.strftime('%d.%m.%Y')}"
    caption_lines = [f"📅 Расписание на неделю: {span_full}"]
    if pe_summary:
        caption_lines.append(f"🏃 {pe_summary}")
    if built.agent_schedule.is_stale:
        caption_lines.append("⚠️ Использован локальный кэш (сервер вуза недоступен)")
    caption = "\n".join(caption_lines)

    tg = build_telegram_notifier(bundle)
    if tg is None:
        if dry_run:
            typer.secho(
                f"Schedule send DRY-RUN OK (Telegram not configured): "
                f"{bundle.paths.schedule_grid_png_file}",
                fg=typer.colors.YELLOW,
            )
            typer.echo(caption)
            return
        typer.secho(
            "Telegram notifier is disabled or TELEGRAM_BOT_TOKEN/CHAT_ID missing in .env.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    ok_photo = tg.send_photo(
        bundle.paths.schedule_grid_png_file, caption=caption, dry_run=dry_run
    )
    ok_docs = True
    if with_md:
        ok_h = tg.send_document(
            bundle.paths.schedule_human_file,
            caption=f"schedule_human.md ({span_short})",
            dry_run=dry_run,
        )
        ok_g = tg.send_document(
            bundle.paths.schedule_grid_md_file,
            caption=f"schedule_grid.md ({span_short})",
            dry_run=dry_run,
        )
        ok_docs = ok_h and ok_g

    if not (ok_photo and ok_docs):
        typer.secho("Failed to deliver schedule to Telegram.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    label = "DRY-RUN" if dry_run else "OK"
    extra_docs = " + 2 .md files" if with_md else ""
    typer.secho(
        f"Schedule send {label}: {bundle.paths.schedule_grid_png_file.name}{extra_docs}",
        fg=typer.colors.GREEN,
    )
    if dry_run:
        typer.echo(f"  Caption: {caption}")


@schedule_app.command("show")
def schedule_show(
    today_only: bool = typer.Option(False, "--today", help="Show only today's classes"),
    week: bool = typer.Option(False, "--week", help="Show next 7 days"),
    target_date: str | None = typer.Option(None, "--date", help="Show a specific YYYY-MM-DD"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Print the exported local schedule (0 tokens, reads output/schedule_agent.json)."""
    bundle = _load_bundle_or_exit(config, env)
    agent_path = bundle.paths.schedule_agent_file
    if not agent_path.exists():
        typer.secho(
            f"No exported schedule at {agent_path}. Run `studyhub schedule sync` first.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    schedule = AgentSchedule.model_validate(json.loads(agent_path.read_text(encoding="utf-8")))
    today = datetime.now(bundle.config.tzinfo).date()

    date_from: date | None = None
    date_to: date | None = None
    if target_date:
        try:
            d = date.fromisoformat(target_date)
        except ValueError as exc:
            typer.secho(f"Invalid --date '{target_date}': expected YYYY-MM-DD", err=True)
            raise typer.Exit(code=1) from exc
        date_from = d
        date_to = d
    elif today_only:
        date_from = today
        date_to = today
    elif week:
        date_from = today
        date_to = today + timedelta(days=6)

    typer.echo(render_schedule_markdown(schedule, date_from=date_from, date_to=date_to))


@override_app.command("list")
def override_list(
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """List recurring rules, dated queue overrides, and custom events."""
    bundle = _load_bundle_or_exit(config, env)
    overrides = load_overrides(bundle.paths.overrides_file)
    today = datetime.now(bundle.config.tzinfo).date()

    typer.echo(f"Overrides file: {bundle.paths.overrides_file}")
    typer.echo(f"Recurring rules ({len(overrides.recurring_rules)}):")
    for rule in overrides.recurring_rules:
        expired = rule.valid_until is not None and rule.valid_until < today
        flags = []
        if not rule.enabled:
            flags.append("DISABLED")
        if expired:
            flags.append("EXPIRED")
        flag_str = f" [{' '.join(flags)}]" if flags else ""
        slot = f"{rule.weekday} {rule.start_time or '*'}"
        typer.echo(
            f"  - {rule.id}{flag_str}: {slot} | '{rule.match_subject}' -> {rule.status} "
            f"(until={rule.valid_until or '∞'}) {rule.note}"
        )

    typer.echo(f"Dated queue ({len(overrides.queue)}):")
    for item in overrides.queue:
        expired_str = " [EXPIRED]" if item.date < today else ""
        room_str = f" room={item.room_override}" if item.room_override else ""
        typer.echo(
            f"  - {item.date.isoformat()}{expired_str} {item.start_time or '*'} | "
            f"'{item.match_subject}' -> {item.status}{room_str} {item.note}"
        )

    if overrides.custom_events:
        typer.echo(f"Custom events ({len(overrides.custom_events)}):")
        for ce in overrides.custom_events:
            expired_str = " [EXPIRED]" if ce.date < today else ""
            typer.echo(
                f"  - {ce.date.isoformat()}{expired_str} {ce.start_time}-{ce.end_time} | "
                f"{ce.subject} ({ce.room}) [{ce.status}] {ce.note}"
            )


@override_app.command("add-date")
def override_add_date(
    target_date: str = typer.Option(..., "--date", help="Date YYYY-MM-DD"),
    subject: str = typer.Option(..., "--subject", help="Subject substring or regex"),
    status: EventStatus = typer.Option(..., "--status", help="mandatory|normal|optional|skip"),
    start_time: str | None = typer.Option(None, "--time", help="Optional HH:MM filter"),
    match_type: EventType | None = typer.Option(None, "--type", help="lecture|practice|lab|other"),
    room: str | None = typer.Option(None, "--room", help="Optional room override"),
    note: str = typer.Option("", "--note", help="Human note"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Add a date-specific override to state/schedule_overrides.yaml queue."""
    bundle = _load_bundle_or_exit(config, env)
    try:
        item = DateOverride(
            date=date.fromisoformat(target_date),
            match_subject=subject,
            start_time=start_time,
            match_type=match_type,
            status=status,
            room_override=room,
            note=note,
        )
    except Exception as exc:
        typer.secho(f"Invalid override: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    overrides = load_overrides(bundle.paths.overrides_file)
    overrides.queue.append(item)
    save_overrides(bundle.paths.overrides_file, overrides)
    typer.secho(
        f"Added queue override for {item.date.isoformat()} '{item.match_subject}' -> {item.status}",
        fg=typer.colors.GREEN,
    )


@override_app.command("add-rule")
def override_add_rule(
    rule_id: str = typer.Option(..., "--id", help="Unique rule identifier"),
    weekday: Weekday = typer.Option(..., "--weekday", help="monday .. sunday"),
    subject: str = typer.Option(..., "--subject", help="REQUIRED subject anchor (regex/substring)"),
    status: EventStatus = typer.Option(..., "--status", help="mandatory|normal|optional|skip"),
    start_time: str | None = typer.Option(None, "--time", help="Optional HH:MM slot anchor"),
    match_type: EventType | None = typer.Option(None, "--type", help="lecture|practice|lab|other"),
    valid_until: str | None = typer.Option(None, "--until", help="Optional expiry YYYY-MM-DD"),
    note: str = typer.Option("", "--note", help="Human note"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Add or update an anchored recurring rule in state/schedule_overrides.yaml."""
    bundle = _load_bundle_or_exit(config, env)
    try:
        rule = RecurringRule(
            id=rule_id,
            weekday=weekday,
            start_time=start_time,
            match_subject=subject,
            match_type=match_type,
            status=status,
            valid_until=date.fromisoformat(valid_until) if valid_until else None,
            note=note,
        )
    except Exception as exc:
        typer.secho(f"Invalid rule: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    overrides = load_overrides(bundle.paths.overrides_file)
    overrides.recurring_rules = [r for r in overrides.recurring_rules if r.id != rule.id]
    overrides.recurring_rules.append(rule)
    save_overrides(bundle.paths.overrides_file, overrides)
    typer.secho(
        f"Saved recurring rule '{rule.id}' ({rule.weekday} {rule.start_time or '*'} "
        f"'{rule.match_subject}' -> {rule.status})",
        fg=typer.colors.GREEN,
    )


@override_app.command("add-custom")
def override_add_custom(
    target_date: str = typer.Option(..., "--date", help="Date YYYY-MM-DD"),
    start_time: str = typer.Option(..., "--start", help="Start time HH:MM"),
    end_time: str = typer.Option(..., "--end", help="End time HH:MM"),
    subject: str = typer.Option(..., "--subject", help="Subject title"),
    event_type: EventType = typer.Option("other", "--type", help="lecture|practice|lab|other"),
    room: str = typer.Option("", "--room", help="Room / Online"),
    teacher: str = typer.Option("", "--teacher", help="Teacher full name"),
    status: EventStatus = typer.Option("normal", "--status", help="mandatory|normal|optional|skip"),
    note: str = typer.Option("", "--note", help="Human note"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Add an extra or rescheduled class to state/schedule_overrides.yaml."""
    bundle = _load_bundle_or_exit(config, env)
    try:
        custom = CustomEvent(
            date=date.fromisoformat(target_date),
            start_time=start_time,
            end_time=end_time,
            subject=subject,
            type=event_type,
            room=room,
            teacher=teacher,
            status=status,
            note=note,
        )
    except Exception as exc:
        typer.secho(f"Invalid custom event: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    overrides = load_overrides(bundle.paths.overrides_file)
    overrides.custom_events.append(custom)
    save_overrides(bundle.paths.overrides_file, overrides)
    typer.secho(
        f"Added custom event {custom.date.isoformat()} {custom.start_time}-{custom.end_time} "
        f"'{custom.subject}'",
        fg=typer.colors.GREEN,
    )


@override_app.command("prune")
def override_prune(
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Remove expired queue dates, custom events, and expired recurring rules."""
    bundle = _load_bundle_or_exit(config, env)
    overrides = load_overrides(bundle.paths.overrides_file)
    today = datetime.now(bundle.config.tzinfo).date()
    pruned, removed = prune_overrides(overrides, today=today)
    if removed > 0:
        save_overrides(bundle.paths.overrides_file, pruned)
    typer.secho(f"Pruned {removed} expired override(s).", fg=typer.colors.GREEN)


def _build_moodle_client_or_exit(bundle: SettingsBundle) -> MoodleClient:
    token_secret = bundle.secrets.moodle_token
    if token_secret is None:
        typer.secho(
            "MOODLE_TOKEN is not set in .env. Add it before running Moodle commands.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    return MoodleClient(
        base_url=str(bundle.config.moodle.base_url),
        token=token_secret.get_secret_value(),
        timeout_seconds=bundle.config.moodle.request_timeout_seconds,
    )


@app.command("fetch")
def fetch_cmd(
    course: str | None = typer.Option(
        None, "--course", help="Course name, alias, or numeric Moodle ID"
    ),
    list_courses: bool = typer.Option(
        False, "--list-courses", help="List enrolled Moodle courses and exit"
    ),
    all_courses: bool = typer.Option(
        False, "--all-courses", help="Include archived/past courses when listing or resolving"
    ),
    force: bool = typer.Option(
        False, "--force", help="Re-download all files even if timemodified/filesize match"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Inspect course changes without downloading or writing files"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Sync Moodle course files into courses/<safe>/raw/, detect silent edits, write manifest."""
    bundle = _load_bundle_or_exit(config, env)
    if not list_courses and not course:
        typer.secho(
            "Specify either --list-courses or --course '<name|alias|id>'.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    mcfg = bundle.config.moodle
    try:
        with _build_moodle_client_or_exit(bundle) as client:
            if list_courses:
                active_flag = False if all_courses else mcfg.active_only
                courses = client.get_courses(
                    active_only=active_flag,
                    tracked_courses=() if all_courses else mcfg.tracked_courses,
                    ignored_courses=() if all_courses else mcfg.ignored_courses,
                    course_aliases=mcfg.course_aliases,
                )
                typer.secho(
                    f"Moodle courses ({len(courses)}, active_only={active_flag}):",
                    fg=typer.colors.GREEN,
                )
                for c in courses:
                    typer.echo(f"  [{c.id}] {c.fullname}")
                return

            assert course is not None
            resolved = client.resolve_course(
                course,
                course_aliases=mcfg.course_aliases,
                active_only=False if all_courses else mcfg.active_only,
            )
            result = sync_course(
                client,
                resolved,
                courses_dir=bundle.paths.courses_dir,
                hashes_path=bundle.paths.moodle_hashes_file,
                state_dir=bundle.paths.state_dir,
                tz=bundle.config.tzinfo,
                preview_lines=bundle.config.bundler.manifest_preview_lines,
                force=force,
                dry_run=dry_run,
                ensure_local_files=True,
            )
    except MoodleAPIError as exc:
        typer.secho(f"Moodle error: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    label = "DRY-RUN" if dry_run else "OK"
    typer.secho(
        f"Fetch {label}: [{result.course.id}] {result.course.fullname}",
        fg=typer.colors.GREEN if result.error_count == 0 else typer.colors.YELLOW,
    )
    typer.echo(
        f"  new={result.new_count}, updated={result.updated_count}, "
        f"unchanged={result.unchanged_count}, downloaded={result.downloaded_count}, "
        f"errors={result.error_count}, external_urls={len(result.external_urls)}"
    )
    if result.manifest_path is not None:
        typer.echo(f"  Manifest: {result.manifest_path}")
    for ev in result.files:
        if ev.change_type == "updated" and ev.diff_summary:
            typer.secho(f"  [UPDATED] {ev.filename}", fg=typer.colors.YELLOW)
        elif ev.change_type == "error":
            typer.secho(f"  [ERROR] {ev.filename}: {ev.error}", fg=typer.colors.RED)


@app.command("bundle")
def bundle_cmd(
    course: str = typer.Option(..., "--course", help="Synced course name, alias, or numeric ID"),
    plan: Path = typer.Option(..., "--plan", help="Path to JSON bundle plan"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Validate plan and report splits without writing bundles/"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Merge selected course files into NotebookLM Markdown bundles per agent JSON plan."""
    bundle = _load_bundle_or_exit(config, env)
    if not plan.is_file():
        typer.secho(f"Plan file not found: {plan}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    try:
        course_dir = resolve_local_course_dir(
            course,
            courses_dir=bundle.paths.courses_dir,
            course_aliases=bundle.config.moodle.course_aliases,
        )
        bundle_plan = load_bundle_plan(plan)
        reports = pack_bundles(
            course_dir=course_dir,
            plan=bundle_plan,
            max_bundle_chars=bundle.config.bundler.max_bundle_chars,
            dry_run=dry_run,
        )
    except Exception as exc:
        typer.secho(f"Bundle failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    label = "DRY-RUN" if dry_run else "OK"
    typer.secho(f"Bundle {label} for {course_dir.name}:", fg=typer.colors.GREEN)
    for rep in reports:
        parts_str = ", ".join(p.name for p in rep.output_files) or "(none)"
        typer.echo(
            f"  - {rep.name}: {len(rep.included_sources)} file(s), "
            f"{rep.total_chars} chars -> {parts_str}"
        )
        for src, reason in rep.skipped_sources:
            typer.secho(f"      [SKIPPED] {src}: {reason}", fg=typer.colors.YELLOW)


@monitor_app.command("run")
def monitor_run(
    bootstrap: bool = typer.Option(
        False,
        "--bootstrap",
        help="Silently record current IDs/hashes as baseline watermark (0 alerts, 0 LLM calls)",
    ),
    no_llm: bool = typer.Option(False, "--no-llm", help="Disable Layer 2 LLM calls (0 tokens)"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Inspect without sending alerts or mutating state/"
    ),
    force_files: bool = typer.Option(
        False, "--force-files", help="Force Moodle file scan ignoring file_poll_interval_minutes"
    ),
    force_pe: bool = typer.Option(
        False, "--force-pe", help="Force PE VK/feed sync ignoring pe.poll_interval_hours"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Execute one Study Monitor tick (0 tokens when idle or bootstrapping)."""
    bundle = _load_bundle_or_exit(config, env)
    res = run_monitor_tick(
        bundle,
        bootstrap=bootstrap,
        no_llm=no_llm,
        dry_run=dry_run,
        force_files=force_files,
        force_pe=force_pe,
    )
    if res.skipped_due_to_pause:
        typer.secho(
            "Monitor paused (config.yaml -> monitor.paused=true); skipping tick.",
            fg=typer.colors.YELLOW,
        )
        return
    if res.skipped_due_to_lock:
        typer.secho(
            "Monitor skipped: another tick already holds state/monitor.lock.",
            fg=typer.colors.YELLOW,
        )
        return

    mode = "BOOTSTRAP" if res.bootstrapped else ("DRY-RUN" if dry_run else "OK")
    color = typer.colors.GREEN if not res.errors else typer.colors.YELLOW
    typer.secho(f"Monitor {mode}:", fg=color)
    typer.echo(
        f"  messages={res.new_messages_count}, deduped={res.deduped_content_count}, "
        f"layer1_alerts={res.layer1_alerts_sent}, layer2_alerts={res.layer2_alerts_sent}, "
        f"llm_invoked={res.llm_invoked}, circuit_breaker={res.circuit_breaker_tripped}"
    )
    typer.echo(
        f"  pe_traps={res.pe_trap_alerts_sent}, schedule_diffs={res.schedule_diffs_sent}, "
        f"pe_synced={res.pe_synced}, pe_alerts={res.pe_alerts_sent}, "
        f"files_scanned={res.files_scanned}, file_changes={res.file_changes_detected}"
    )
    for err in res.errors:
        typer.secho(f"  [WARN] {redact_text(err)}", fg=typer.colors.YELLOW)


@monitor_app.command("test-notify")
def monitor_test_notify(
    dry_run: bool = typer.Option(False, "--dry-run", help="Render notification without sending"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Send a single test notification to enabled Telegram and OS desktop notifiers."""
    bundle = _load_bundle_or_exit(config, env)
    notifiers = build_notifiers(bundle, ignore_quiet_hours=True)
    if not notifiers:
        typer.secho("No enabled notifiers configured.", fg=typer.colors.YELLOW)
        return
    msg = NotificationMessage(
        title="Тест уведомлений StudyHub",
        body=(
            "Проверка доставки в Telegram (HTML) и системные уведомления ОС. "
            "Всё работает <ok> & без сбоев!"
        ),
        severity="info",
        source="test_notify",
    )
    for notifier in notifiers:
        ok = notifier.send(msg, dry_run=dry_run)
        color = typer.colors.GREEN if ok else typer.colors.RED
        typer.secho(
            f"  {notifier.name}: {'OK (dry-run)' if dry_run else ('OK' if ok else 'FAILED')}",
            fg=color,
        )


@app.command("digest")
def digest_cmd(
    target_date: str | None = typer.Option(
        None, "--date", help="Digest date YYYY-MM-DD (default: today)"
    ),
    force: bool = typer.Option(
        False, "--force", help="Send even if digest was already sent today"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print digest without sending alerts or updating state"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Build and deliver the 0-token Morning Digest (classes + deadlines + 24h file changes)."""
    bundle = _load_bundle_or_exit(config, env)
    parsed_date: date | None = None
    if target_date:
        try:
            parsed_date = date.fromisoformat(target_date)
        except ValueError as exc:
            typer.secho(f"Invalid --date '{target_date}': expected YYYY-MM-DD", err=True)
            raise typer.Exit(code=1) from exc

    res = generate_morning_digest(
        bundle,
        target_date=parsed_date,
        force=force,
        dry_run=dry_run,
    )
    if res.skipped_due_to_pause:
        typer.secho(
            "Morning digest paused (config.yaml -> monitor.paused=true; use --force to override).",
            fg=typer.colors.YELLOW,
        )
        return
    if res.skipped_duplicate:
        typer.secho(
            f"Morning digest for {res.target_date.isoformat()} already sent today "
            "(use --force to resend).",
            fg=typer.colors.YELLOW,
        )
        return

    typer.secho(
        f"Digest {'DRY-RUN' if dry_run else 'OK'} ({res.target_date.isoformat()}): "
        f"classes={res.classes_count}, deadlines={res.deadlines_count}, "
        f"file_changes={res.file_changes_count}, delivered={res.delivered_count}",
        fg=typer.colors.GREEN,
    )
    if dry_run:
        typer.echo("")
        typer.echo(res.title)
        typer.echo("=" * len(res.title))
        typer.echo(res.body)


# ------------------------------------------------------------------------------
# PE (Physical Education) commands
# ------------------------------------------------------------------------------


def _refresh_schedule_offline_if_cached(bundle: SettingsBundle) -> None:
    if bundle.config.pe.enabled and bundle.paths.upstream_schedule_file.is_file():
        with contextlib.suppress(ScheduleFetchError):
            sync_schedule(bundle, offline=True)


@pe_app.command("sync")
def pe_sync_cmd(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Inspect VK/feed without writing state/pe_tracker.json"
    ),
    no_llm: bool = typer.Option(
        False, "--no-llm", help="Disable LLM parser fallback (strictly 0 tokens)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Sync TSU PE schedule via configured source_mode ('auto' | 'vk' | 'feed')."""
    bundle = _load_bundle_or_exit(config, env)
    vk_token = (
        bundle.secrets.vk_access_token.get_secret_value()
        if bundle.secrets.vk_access_token is not None
        else None
    )
    adapter = (
        None
        if (no_llm or not bundle.config.llm.enabled)
        else build_llm_adapter(bundle.config.llm, no_llm=no_llm)
    )
    try:
        report = sync_pe_from_source(
            pe_cfg=bundle.config.pe,
            tracker_path=bundle.paths.pe_tracker_file,
            tz=bundle.config.tzinfo,
            vk_token=vk_token,
            dry_run=dry_run,
            llm_adapter=adapter,
        )
    except PEError as exc:
        typer.secho(f"PE sync failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if not dry_run:
        _refresh_schedule_offline_if_cached(bundle)

    label = "DRY-RUN" if dry_run else "OK"
    typer.secho(
        f"PE sync {label} (source={report.source_used}): "
        f"regular={report.matching_regular_slots}/{report.regular_slots_total} "
        f"(updated={report.regular_updated}), "
        f"extra={report.matching_extra_slots}/{report.extra_slots_total} "
        f"(updated={report.extra_updated})",
        fg=typer.colors.GREEN,
    )
    if report.relevant_text_posts:
        typer.echo(f"  Relevant VK posts ({len(report.relevant_text_posts)}):")
        for post in report.relevant_text_posts[:5]:
            typer.echo(f"    - [{post.post_id}] {post.text[:100]} ({post.url})")
    for warn in report.warnings:
        typer.secho(f"  {warn}", fg=typer.colors.YELLOW)


@pe_app.command("import")
def pe_import_cmd(
    xlsx_path: Path = typer.Argument(..., help="Path to local TSU PE .xlsx schedule file"),
    kind: str = typer.Option(
        "auto", "--kind", help="Workbook kind: auto | regular | extra"
    ),
    no_llm: bool = typer.Option(
        False, "--no-llm", help="Disable LLM parser fallback (strictly 0 tokens)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Import a local regular or extra TSU PE .xlsx file into state/pe_tracker.json."""
    bundle = _load_bundle_or_exit(config, env)
    if kind not in ("auto", "regular", "extra"):
        typer.secho(
            "Invalid --kind: expected auto, regular, or extra", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=1)
    if not xlsx_path.is_file():
        typer.secho(f"File not found: {xlsx_path}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    adapter = (
        None
        if (no_llm or not bundle.config.llm.enabled)
        else build_llm_adapter(bundle.config.llm, no_llm=no_llm)
    )
    try:
        report = import_pe_xlsx_into_tracker(
            xlsx_path,
            tracker_path=bundle.paths.pe_tracker_file,
            pe_cfg=bundle.config.pe,
            tz=bundle.config.tzinfo,
            kind=kind,  # type: ignore[arg-type]
            llm_adapter=adapter,
        )
    except Exception as exc:
        typer.secho(f"PE import failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    _refresh_schedule_offline_if_cached(bundle)
    detected = "extra" if report.extra_updated else "regular"
    typer.secho(
        f"PE import OK ({detected}): "
        f"regular={report.matching_regular_slots}/{report.regular_slots_total}, "
        f"extra={report.matching_extra_slots}/{report.extra_slots_total}",
        fg=typer.colors.GREEN,
    )
    for warn in report.warnings:
        typer.secho(f"  {warn}", fg=typer.colors.YELLOW)


@pe_app.command("log")
def pe_log_cmd(
    visit_date: str | None = typer.Option(
        None, "--date", help="Attendance date YYYY-MM-DD (default: today)"
    ),
    note: str = typer.Option("", "--note", help="Optional note (e.g. teacher or hall)"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Log a completed PE visit and refresh schedule windows if weekly quota is reached."""
    bundle = _load_bundle_or_exit(config, env)
    tz = bundle.config.tzinfo
    target = datetime.now(tz).date()
    if visit_date:
        try:
            target = date.fromisoformat(visit_date)
        except ValueError as exc:
            typer.secho(f"Invalid --date '{visit_date}': expected YYYY-MM-DD", err=True)
            raise typer.Exit(code=1) from exc

    tracker, rec = log_pe_visit(
        bundle.paths.pe_tracker_file,
        visit_date=target,
        note=note,
        tz=tz,
    )
    _refresh_schedule_offline_if_cached(bundle)

    pe_cfg = bundle.config.pe
    w_done = count_weekly_visits(tracker, target)
    s_done = count_semester_visits(tracker)
    typer.secho(
        f"Logged PE visit {rec.date.isoformat()} "
        f"(week={w_done}/{pe_cfg.weekly_quota}, semester={s_done}/{pe_cfg.semester_target})",
        fg=typer.colors.GREEN,
    )
    if w_done >= pe_cfg.weekly_quota:
        typer.echo("  Weekly quota reached — remaining PE windows for this week are now hidden.")


@pe_app.command("set-offset")
def pe_set_offset_cmd(
    count: int | None = typer.Argument(None, help="Initial semester attendance count (>= 0)"),
    initial_count: int | None = typer.Option(
        None, "--initial-count", min=0, help="Initial semester attendance count (>= 0)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Set initial semester PE visit count so past visits don't have to be logged one by one."""
    bundle = _load_bundle_or_exit(config, env)
    value = initial_count if initial_count is not None else count
    if value is None or value < 0:
        typer.secho(
            "Provide a non-negative integer via `pe set-offset <N>` or `--initial-count N`.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    tracker = set_pe_semester_offset(bundle.paths.pe_tracker_file, value)
    _refresh_schedule_offline_if_cached(bundle)
    s_done = count_semester_visits(tracker)
    typer.secho(
        f"PE semester offset set to {value} "
        f"(total={s_done}/{bundle.config.pe.semester_target}, logged={len(tracker.visits)})",
        fg=typer.colors.GREEN,
    )


@pe_app.command("status")
def pe_status_cmd(
    days: int = typer.Option(7, "--days", min=1, max=30, help="Lookahead window in days"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Display PE attendance progress, feed status, and upcoming conflict-free windows."""
    bundle = _load_bundle_or_exit(config, env)
    pe_cfg = bundle.config.pe
    tz = bundle.config.tzinfo
    today = datetime.now(tz).date()
    tracker = load_pe_tracker(bundle.paths.pe_tracker_file)

    w_done = count_weekly_visits(tracker, today)
    s_done = count_semester_visits(tracker)
    typer.secho(
        f"PE Status ({pe_cfg.department or 'all departments'}):",
        fg=typer.colors.GREEN if pe_cfg.enabled else typer.colors.YELLOW,
    )
    typer.echo(
        f"  enabled={pe_cfg.enabled}, source_mode={pe_cfg.source_mode}, "
        f"preferred={pe_cfg.preferred_teachers}, allowed={pe_cfg.allowed_teachers}"
    )
    typer.echo(
        f"  This week: {w_done}/{pe_cfg.weekly_quota} | "
        f"Semester: {s_done}/{pe_cfg.semester_target} "
        f"(offset={tracker.initial_semester_offset} + visits={len(tracker.visits)})"
    )

    if tracker.feed is None:
        typer.secho(
            "  No PE schedule loaded yet. Run `studyhub pe sync` or `studyhub pe import <file>`.",
            fg=typer.colors.YELLOW,
        )
        return

    feed = tracker.feed
    typer.echo(
        f"  Feed updated: {feed.generated_at_iso} | "
        f"regular={feed.regular_source_name or '—'} ({len(feed.regular_slots)} slots) | "
        f"extra={feed.extra_source_name or '—'} ({len(feed.extra_slots)} slots)"
    )
    if feed.extra_date_from and feed.extra_date_to:
        d_from_s = feed.extra_date_from.isoformat()
        d_to_s = feed.extra_date_to.isoformat()
        typer.echo(f"  Extra period: {d_from_s} .. {d_to_s}")
    if feed.extra_announcement:
        typer.echo("  Announcement:")
        for ann_line in feed.extra_announcement.splitlines():
            if ann_line.strip():
                typer.echo(f"    {ann_line.strip()}")

    busy_intervals: list[tuple[datetime, datetime]] = []
    if bundle.paths.schedule_agent_file.is_file():
        sched = AgentSchedule.model_validate(
            json.loads(bundle.paths.schedule_agent_file.read_text(encoding="utf-8"))
        )
        busy_intervals = [
            (datetime.fromisoformat(ev.start_iso), datetime.fromisoformat(ev.end_iso))
            for ev in sched.events
            if ev.blocks_time and ev.source != "vk_pe_xlsx"
        ]

    windows = build_pe_schedule_events(
        feed=feed,
        pe_cfg=pe_cfg.model_copy(update={"enabled": True}),
        tracker=tracker,
        date_from=today,
        date_to=today + timedelta(days=days - 1),
        tz=tz,
        busy_intervals=busy_intervals,
    )
    typer.echo(f"  Available windows (next {days}d): {len(windows)}")
    for ev in windows[:15]:
        st = datetime.fromisoformat(ev.start_iso)
        en = datetime.fromisoformat(ev.end_iso)
        star = "⭐ " if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else ""
        mode = f"[{ev.pe_meta.mode}] " if ev.pe_meta else ""
        typer.echo(
            f"    - {st.strftime('%Y-%m-%d %H:%M')}–{en.strftime('%H:%M')} "
            f"{star}{mode}{ev.room or '—'} · {ev.teacher or 'дежурный'}"
        )


@pe_app.command("build-feed")
def pe_build_feed_cmd(
    output: Path = typer.Option(..., "--output", help="Output path for unfiltered pe_feed.json"),
    domain: str = typer.Option("sportclubtsu", "--domain", help="VK group domain"),
    env: Path | None = typer.Option(
        None, "--env", help="Optional .env path (defaults to env vars)"
    ),
) -> None:
    """Build unfiltered pe_feed.json from VK wall (0 LLM tokens, no config.yaml required)."""
    env_file = env if env is not None else Path(".env")
    secrets = EnvSecrets(_env_file=env_file if env_file.is_file() else None)
    register_secrets(secrets.secret_values())

    if secrets.vk_access_token is None:
        typer.secho(
            "VK_ACCESS_TOKEN is not set in environment or .env.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        feed, reg_upd, ext_upd, _ = build_pe_feed_from_vk(
            vk_token=secrets.vk_access_token.get_secret_value(),
            domain=domain,
            llm_adapter=None,  # Strictly 0 LLM tokens for CI / shared feed builds
        )
    except PEError as exc:
        typer.secho(f"PE build-feed failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    atomic_write_json(output, feed.model_dump(mode="json"))
    typer.secho(
        f"PE feed built OK -> {output} "
        f"(regular={len(feed.regular_slots)} [upd={reg_upd}], "
        f"extra={len(feed.extra_slots)} [upd={ext_upd}], "
        f"text_posts={len(feed.text_posts)})",
        fg=typer.colors.GREEN,
    )


# ------------------------------------------------------------------------------
# Deadlines & Planning Context commands (Milestone 7, strictly 0 LLM tokens)
# ------------------------------------------------------------------------------


@deadline_app.command("list")
def deadline_list_cmd(
    show_all: bool = typer.Option(
        False, "--all", help="Include done, ignored, distant, and undated deadlines"
    ),
    days: int = typer.Option(
        14, "--days", min=1, max=365, help="Lookahead horizon in days (ignored when --all)"
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Read only from local Moodle cache and deadline_overrides.yaml"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output compact JSON"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """List unified active deadlines (Moodle assignments + calendar events + manual entries)."""
    bundle = _load_bundle_or_exit(config, env)
    snap = build_deadlines_snapshot(
        bundle,
        days_ahead=days,
        include_all=show_all,
        offline=offline,
    )

    if as_json:
        typer.echo(snap.model_dump_json(indent=2))
        return

    if snap.is_stale and snap.stale_warning:
        typer.secho(snap.stale_warning, fg=typer.colors.YELLOW)

    label = "all" if show_all else f"next {days}d"
    typer.secho(
        f"Deadlines ({len(snap.deadlines)}, {label}):",
        fg=typer.colors.GREEN,
    )
    if not snap.deadlines:
        typer.echo("  (no deadlines)")
    for dl in snap.deadlines:
        due_str = (
            datetime.fromisoformat(dl.due_iso).strftime("%Y-%m-%d %H:%M")
            if dl.due_iso
            else "no-date"
        )
        flags: list[str] = [dl.source]
        if dl.status in ("done", "ignored"):
            flags.append(dl.status.upper())
        elif dl.overdue:
            flags.append("OVERDUE")
        if dl.is_overridden:
            flags.append("OVERRIDDEN")
        note_str = f" — {dl.note}" if dl.note else ""
        typer.echo(
            f"  - [{dl.id}] {due_str} ({', '.join(flags)}) | "
            f"{dl.course}: {dl.title}{note_str}"
        )

    if snap.suspicious_deadlines:
        typer.secho(
            f"  Suspicious unresolved Moodle assignments: {len(snap.suspicious_deadlines)} "
            "(run `studyhub deadline audit`)",
            fg=typer.colors.YELLOW,
        )


@deadline_app.command("add")
def deadline_add_cmd(
    course: str = typer.Option(..., "--course", help="Course name or short alias"),
    title: str = typer.Option(..., "--title", help="Task or deliverable description"),
    due: str = typer.Option(..., "--due", help="Due date YYYY-MM-DD (or full ISO datetime)"),
    due_time: str | None = typer.Option(
        None, "--time", help="Optional time HH:MM (default 23:59)"
    ),
    note: str = typer.Option("", "--note", help="Optional note"),
    custom_id: str | None = typer.Option(
        None, "--id", help="Optional custom ID (default auto c-01, c-02, ...)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Add a manual deadline to state/deadline_overrides.yaml."""
    bundle = _load_bundle_or_exit(config, env)
    try:
        entry = add_custom_deadline(
            bundle.paths.deadline_overrides_file,
            course=course,
            title=title,
            due_str=due,
            due_time=due_time,
            note=note,
            tz=bundle.config.tzinfo,
            custom_id=custom_id,
        )
    except Exception as exc:
        typer.secho(f"Failed to add deadline: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho(
        f"Added deadline [{entry.id}] {entry.due_iso[:16]} | {entry.course}: {entry.title}",
        fg=typer.colors.GREEN,
    )


@deadline_app.command("set-moodle")
def deadline_set_moodle_cmd(
    single_id: int | None = typer.Option(
        None, "--id", help="Single Moodle assignment/event ID"
    ),
    ids_csv: str | None = typer.Option(
        None, "--ids", help="Comma-separated batch of Moodle IDs (e.g. 101,102,103)"
    ),
    course_id: int | None = typer.Option(
        None, "--course-id", help="Optional course ID (used together with --title)"
    ),
    title: str | None = typer.Option(
        None, "--title", help="Optional assignment title substring (used with --course-id)"
    ),
    due: str | None = typer.Option(
        None, "--due", help="Optional override date YYYY-MM-DD (or ISO datetime)"
    ),
    due_time: str | None = typer.Option(
        None, "--time", help="Optional override time HH:MM (default 23:59 when --due given)"
    ),
    status: MoodleOverrideStatus | None = typer.Option(
        None, "--status", help="active | done | ignored"
    ),
    note: str | None = typer.Option(None, "--note", help="Optional human note"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Create or update Moodle deadline override(s) — supports single --id or batch --ids."""
    bundle = _load_bundle_or_exit(config, env)
    try:
        ids = parse_moodle_id_list(single_id=single_id, ids_csv=ids_csv)
        due_iso = (
            parse_due_datetime_iso(due, due_time=due_time, tz=bundle.config.tzinfo)
            if due
            else None
        )
        updated = set_moodle_deadline_overrides(
            bundle.paths.deadline_overrides_file,
            ids=ids,
            course_id=course_id,
            title=title,
            due_override_iso=due_iso,
            status=status,
            note=note,
        )
    except Exception as exc:
        typer.secho(f"Failed to set Moodle override: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho(
        f"Saved {len(updated)} Moodle deadline override(s) in "
        f"{bundle.paths.deadline_overrides_file.name}:",
        fg=typer.colors.GREEN,
    )
    for ov in updated:
        target = (
            f"id={ov.assignment_id}"
            if ov.assignment_id is not None
            else f"course={ov.course_id} '{ov.title}'"
        )
        due_part = f" due={ov.due_override_iso[:16]}" if ov.due_override_iso else ""
        typer.echo(f"  - {target} -> status={ov.status}{due_part} {ov.note}".rstrip())


@deadline_app.command("done")
def deadline_done_cmd(
    deadline_id: str = typer.Argument(
        ..., help="Custom deadline ID (e.g. c-01) or Moodle ID (e.g. 12345 / assign:12345)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Mark a manual or Moodle deadline as done."""
    bundle = _load_bundle_or_exit(config, env)
    try:
        kind, resolved_id = mark_deadline_done(
            bundle.paths.deadline_overrides_file, deadline_id
        )
    except Exception as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho(f"Marked {kind} deadline '{resolved_id}' as done.", fg=typer.colors.GREEN)


@deadline_app.command("audit")
def deadline_audit_cmd(
    offline: bool = typer.Option(
        False, "--offline", help="Audit cached Moodle assignments without network calls"
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Output strictly compact JSON (recommended for AI workflows)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """List unresolved suspicious Moodle assignments (duedate == 0 or overdue > 30 days)."""
    bundle = _load_bundle_or_exit(config, env)
    snap = build_deadlines_snapshot(
        bundle,
        days_ahead=14,
        include_all=False,
        offline=offline,
    )

    if as_json:
        payload = {
            "generated_at_iso": snap.generated_at_iso,
            "is_stale": snap.is_stale,
            "stale_warning": snap.stale_warning,
            "count": len(snap.suspicious_deadlines),
            "suspicious_deadlines": [
                s.model_dump(mode="json") for s in snap.suspicious_deadlines
            ],
        }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if snap.is_stale and snap.stale_warning:
        typer.secho(snap.stale_warning, fg=typer.colors.YELLOW)

    if not snap.suspicious_deadlines:
        typer.secho("No unresolved suspicious Moodle deadlines.", fg=typer.colors.GREEN)
        return

    typer.secho(
        f"Suspicious Moodle assignments ({len(snap.suspicious_deadlines)}):",
        fg=typer.colors.YELLOW,
    )
    for item in snap.suspicious_deadlines:
        detail = (
            "no due date"
            if item.reason == "no_due_date"
            else f"overdue {item.days_overdue}d ({(item.due_iso or '')[:10]})"
        )
        typer.echo(f"  - [{item.assignment_id}] {item.course} | {item.title} ({detail})")


@plan_app.command("context")
def plan_context_cmd(
    days: int = typer.Option(7, "--days", min=1, max=30, help="Schedule lookahead in days"),
    deadline_days: int = typer.Option(
        14, "--deadline-days", min=1, max=60, help="Deadlines lookahead in days"
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Build context strictly from local state/ caches"
    ),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Emit compact 0-token JSON context for weekly planning (schedule + PE + deadlines + files)."""
    bundle = _load_bundle_or_exit(config, env)
    ctx = build_plan_context(
        bundle,
        days=days,
        deadline_days=deadline_days,
        offline=offline,
    )
    typer.echo(ctx.model_dump_json(indent=2))


# ------------------------------------------------------------------------------
# Self-update & Native Desktop GUI commands (Milestone 9)
# ------------------------------------------------------------------------------


@app.command("update")
def update_cmd(
    check_only: bool = typer.Option(
        False, "--check-only", help="Check GitHub for updates without modifying local files"
    ),
    no_reinstall: bool = typer.Option(
        False, "--no-reinstall", help="Skip `pip install -e .` after pulling code"
    ),
    repo: str | None = typer.Option(
        None, "--repo", help="Override GitHub repo 'owner/repo' from config.yaml"
    ),
    branch: str | None = typer.Option(None, "--branch", help="Override branch (default: main)"),
    config: Path | None = typer.Option(None, "--config", help="Path to config.yaml"),
    env: Path | None = typer.Option(None, "--env", help="Path to .env"),
) -> None:
    """Check for or install StudyHub updates from GitHub (preserves .env/config/state/courses)."""
    bundle = _load_bundle_or_exit(config, env)
    ucfg = bundle.config.updates
    target_repo = (repo or ucfg.repo or "").strip()
    target_branch = (branch or ucfg.branch or "main").strip()
    if not target_repo:
        typer.secho(
            "updates.repo is not configured in config.yaml (pass --repo owner/repo).",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        chk = check_github_update(bundle.paths.root, repo=target_repo, branch=target_branch)
    except UpdateError as exc:
        typer.secho(f"Update check failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    local_s = (chk.local_sha or "unknown")[:7]
    remote_s = (chk.remote_sha or "unknown")[:7]
    typer.echo(
        f"StudyHub update check ({chk.repo}@{chk.branch}, mode={chk.install_mode}): "
        f"local={local_s}, remote={remote_s}"
    )
    if chk.remote_message:
        typer.echo(f"  Latest commit: {chk.remote_message}")

    if not chk.update_available:
        typer.secho("StudyHub is already up to date.", fg=typer.colors.GREEN)
        return

    if check_only:
        typer.secho(
            "Update available! Run `studyhub update` or click 'Обновить' in GUI.",
            fg=typer.colors.YELLOW,
        )
        return

    try:
        applied = apply_github_update(
            bundle.paths.root,
            repo=target_repo,
            branch=target_branch,
            reinstall=not no_reinstall,
            remote_sha=chk.remote_sha,
        )
    except UpdateError as exc:
        typer.secho(f"Update failed: {redact_text(str(exc))}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.secho(
        f"Update OK ({applied.method}, reinstalled={applied.reinstalled}): {applied.message}",
        fg=typer.colors.GREEN,
    )


@app.command("ui")
def ui_cmd(
    root: Path | None = typer.Option(
        None, "--root", help="Optional StudyHub workspace root (default: current directory)"
    ),
) -> None:
    """Launch the cross-platform desktop GUI (customtkinter, dark theme, 0 tokens)."""
    from studyhub.ui.helpers import format_missing_tkinter_message

    try:
        import tkinter as tk
    except (ImportError, ModuleNotFoundError) as exc:
        typer.secho(format_missing_tkinter_message(), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if sys.platform == "darwin" and float(getattr(tk, "TkVersion", 0.0)) < 8.6:
        typer.secho(
            format_missing_tkinter_message("darwin", tk_version=float(tk.TkVersion)),
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        from studyhub.ui.app import launch_ui
    except (ImportError, ModuleNotFoundError) as exc:
        typer.secho(format_missing_tkinter_message(), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    launch_ui(root_dir=root)
