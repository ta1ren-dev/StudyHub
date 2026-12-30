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
from studyhub.config import SettingsBundle, load_settings
from studyhub.llm import CLIAdapter, LLMError, TriageResult, build_llm_adapter
from studyhub.logging_setup import redact_text, setup_logging
from studyhub.monitor import generate_morning_digest, run_monitor_tick
from studyhub.moodle import (
    MoodleAPIError,
    MoodleClient,
    resolve_local_course_dir,
    sync_course,
)
from studyhub.notifiers import NotificationMessage, build_notifiers
from studyhub.schedule import (
    AgentSchedule,
    CustomEvent,
    DateOverride,
    EventStatus,
    EventType,
    RecurringRule,
    ScheduleFetchError,
    Weekday,
    load_overrides,
    prune_overrides,
    render_schedule_markdown,
    save_overrides,
    sync_schedule,
)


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
    help="StudyHub — local, zero-token-first study automation toolkit for Windows 10.",
    no_args_is_help=True,
)
config_app = typer.Typer(help="Validate configuration and local environment.")
llm_app = typer.Typer(help="Inspect and smoke-test the configured LLM adapter.")
schedule_app = typer.Typer(help="Sync, inspect, and override university schedule.")
override_app = typer.Typer(help="Manage state/schedule_overrides.yaml rules and queue.")
monitor_app = typer.Typer(help="Run event-driven study monitor ticks and test notifiers.")

schedule_app.add_typer(override_app, name="override")
app.add_typer(config_app, name="config")
app.add_typer(llm_app, name="llm")
app.add_typer(schedule_app, name="schedule")
app.add_typer(monitor_app, name="monitor")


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
        f"by_subject={len(cfg.schedule.subgroups.by_subject)}, "
        f"pe_group={cfg.schedule.pe_group!r})"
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
        typer.echo(f"  Human: {bundle.paths.schedule_human_file}")
        typer.echo(f"  Agent: {bundle.paths.schedule_agent_file}")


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
                active_only=False if all_courses else False,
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
    )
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
    """Send a single test notification to enabled Telegram and Windows 10 Toast notifiers."""
    bundle = _load_bundle_or_exit(config, env)
    notifiers = build_notifiers(bundle)
    if not notifiers:
        typer.secho("No enabled notifiers configured.", fg=typer.colors.YELLOW)
        return
    msg = NotificationMessage(
        title="Тест уведомлений StudyHub",
        body=(
            "Проверка доставки в Telegram (HTML) и Windows 10 Toast. "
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
