"""One radar run: lock, load state, read Guard, evaluate, reconcile, save, notify, mark.

Pure orchestration: every effect (Guard, notifier, store, clock) is injected through `Deps`.
An alert is marked as sent only after the notifier acknowledged its message, and the state is
saved right after that mark (at-least-once delivery).
"""

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict

from enji_guard_radar.config import RadarConfig
from enji_guard_radar.digest import DigestInput, build_digest, render_digest
from enji_guard_radar.digest_schedule import (
    Deferred,
    DigestDecision,
    NotDue,
    Skipped,
    decide_digest,
)
from enji_guard_radar.guard import (
    ListingOk,
    ListingUnknown,
    ProjectOk,
    ProjectUnknown,
    fetch_project,
    list_projects,
)
from enji_guard_radar.guard_report import AuditReport
from enji_guard_radar.health import (
    NoOpsAction,
    OpsAction,
    Outage,
    PollFailed,
    advance_health,
    classify_poll,
    mark_ops_delivered,
    ops_message,
)
from enji_guard_radar.high_rules import (
    HIGH_LEVEL,
    LowSeries,
    evaluate_high,
    is_high_priority,
    skip_report_for,
)
from enji_guard_radar.ledger import (
    Corrupt,
    DigestRecord,
    EvaluationOutcome,
    Loaded,
    PollHealth,
    ProjectEvaluation,
    Reconciliation,
    ScoreRecord,
    SeriesHistory,
    SeriesKey,
    State,
    StateLoad,
    StateStore,
    ToolingRecord,
    append_resolved,
    apply_delivery,
    reconcile,
)
from enji_guard_radar.messages import escape, render_messages
from enji_guard_radar.model import (
    Alert,
    AlertKey,
    AlertKind,
    Audience,
    OutboundMessage,
    Severity,
)
from enji_guard_radar.ports import (
    Clock,
    Delivered,
    DeliveryError,
    GuardFailure,
    GuardTools,
    NotDelivered,
    Notifier,
    Printed,
    SendOutcome,
    Triager,
)
from enji_guard_radar.reminders import mark_reminded, reminders_due, render_reminders
from enji_guard_radar.score_rules import SCORE_ACTION_KEYS, LowScore, evaluate_scores
from enji_guard_radar.sheet_sync import (
    ConfigSource,
    SheetOutage,
    SheetResolution,
    SheetSettingsSource,
    sheet_ops_message,
)
from enji_guard_radar.stale import StaleResult, alert_for, evaluate_stale
from enji_guard_radar.texts import (
    DEFAULT_LANGUAGE,
    ActionNotice,
    Language,
    render_action,
    text,
)
from enji_guard_radar.tooling_rules import ToolingGap, evaluate_tooling
from enji_guard_radar.triage import (
    ItemTriage,
    TriageCandidate,
    TriageFailed,
    TriageOutcome,
    build_request,
    validate_reply,
)
from enji_guard_radar.triage_cost import TriageCostStore, add_call, call_line, daily_line

logger = logging.getLogger(__name__)

# Named in the log when the ops chat is not configured (the settings module is shell code).
OPS_CHAT_ENV = "TELEGRAM_OPS_CHAT_ID"


@dataclass(frozen=True)
class Deps:
    guard: GuardTools
    notifier: Notifier
    config: RadarConfig
    clock: Clock
    store: StateStore
    ops_notifier: Notifier | None = None
    # Triage (D-03): with `triager` None or `config.triage.enabled` false the run never asks Claude
    # and never touches `cost_store`.
    triager: Triager | None = None
    cost_store: TriageCostStore | None = None
    known_secrets: tuple[str, ...] = ()
    # With a sheet source the run reads the settings sheet under the state lock and uses the
    # merged config; `config` is then the YAML base. None = the sheet is off.
    sheet: SheetSettingsSource | None = None


@dataclass(frozen=True)
class _OperatorAction:
    """What the operator must do: the English text (log, report) and, when the notifier gave
    one, the notice the ops chat renders in its language."""

    text: str
    notice: ActionNotice | None = None


class ProjectStatus(StrEnum):
    EVALUATED = "evaluated"
    UNKNOWN = "unknown"
    PAUSED = "paused"


class ProjectResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: str
    project_name: str
    status: ProjectStatus
    stale: StaleResult | None
    note: str


class DigestStatus(StrEnum):
    NOT_DUE = "not_due"
    SENT = "sent"
    PRINTED = "printed"
    DEFERRED = "deferred"
    SKIPPED = "skipped"
    NOT_DELIVERED = "not_delivered"


class RunOutcome(StrEnum):
    COMPLETED = "completed"
    ATTENTION = "attention"
    GUARD_UNAVAILABLE = "guard_unavailable"
    LOCKED = "locked"
    HALTED = "halted"


EXIT_CODES = {
    RunOutcome.COMPLETED: 0,
    RunOutcome.ATTENTION: 1,
    RunOutcome.GUARD_UNAVAILABLE: 1,
    RunOutcome.LOCKED: 0,
    RunOutcome.HALTED: 2,
}


class RunReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    now: AwareDatetime
    outcome: RunOutcome
    results: tuple[ProjectResult, ...]
    messages: tuple[OutboundMessage, ...]
    delivered: int
    printed: int
    not_delivered: int
    baselined: tuple[Alert, ...] = ()
    resolved: tuple[AlertKey, ...] = ()
    operator_actions: tuple[str, ...] = ()
    halt_reason: str | None = None
    poll_failed: bool = False
    ops_sent: int = 0
    # What this poll found for the digest; nothing here is ever sent as an alert (SC1, SC3).
    low_scores: tuple[LowScore, ...] = ()
    tooling_gaps: tuple[ToolingGap, ...] = ()
    # Reminders for open High series (D-11): kept apart from the alerts in `messages`.
    reminder_messages: tuple[OutboundMessage, ...] = ()
    reminders_delivered: int = 0
    follow_up_not_delivered: int = 0
    # The weekly digest (D-01 to D-03): its fate this run and the messages it produced.
    digest: DigestStatus = DigestStatus.NOT_DUE
    digest_messages: tuple[OutboundMessage, ...] = ()
    # The settings this run used (YAML, or YAML with the sheet over it) and where they came from.
    effective_config: RadarConfig | None = None
    config_source: ConfigSource = ConfigSource.YAML_ONLY

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.outcome]


def _empty_report(
    now: datetime,
    outcome: RunOutcome,
    halt_reason: str | None = None,
    *,
    poll_failed: bool = False,
    ops_sent: int = 0,
    digest: DigestStatus = DigestStatus.NOT_DUE,
) -> RunReport:
    return RunReport(
        now=now,
        outcome=outcome,
        results=(),
        messages=(),
        delivered=0,
        printed=0,
        not_delivered=0,
        halt_reason=halt_reason,
        poll_failed=poll_failed,
        ops_sent=ops_sent,
        digest=digest,
    )


def ops_message_for_halt(
    reason: str, backup_valid: bool, *, language: Language = DEFAULT_LANGUAGE
) -> OutboundMessage:
    backup = text(language, "ops.yes" if backup_valid else "ops.no")
    halted = text(language, "ops.halt", reason=escape(reason), backup=backup)
    return OutboundMessage(text=halted, audience=Audience.OPS)


def ops_message_for_actions(
    actions: tuple[str, ...],
    *,
    language: Language = DEFAULT_LANGUAGE,
    notices: tuple[ActionNotice | None, ...] | None = None,
) -> OutboundMessage:
    """One bullet per action. An action with a notice is shown in `language`; a plain string
    (the English text of an action nobody gave a notice) is passed on unchanged."""
    shown = notices if notices is not None else (None,) * len(actions)
    bullets = [
        f"- {escape(action if notice is None else render_action(notice, language))}"
        for action, notice in zip(actions, shown, strict=True)
    ]
    lines = [text(language, "ops.attention"), *bullets]
    return OutboundMessage(text="\n".join(lines), audience=Audience.OPS)


def run_once(deps: Deps) -> RunReport:
    now = deps.clock()
    with deps.store.lock() as acquired:
        if not acquired:
            logger.info("another radar run holds the state lock; exiting without doing anything")
            return _empty_report(now, RunOutcome.LOCKED)
        health_at_start: PollHealth | None = None
        try:
            load = deps.store.load()
            health_at_start = load.state.health if isinstance(load, Loaded) else PollHealth()
            resolution = deps.sheet.resolve(deps.config, now) if deps.sheet is not None else None
            run_deps = deps if resolution is None else replace(deps, config=resolution.config)
            report = _run_locked(run_deps, now, load)
            if resolution is not None and deps.sheet is not None:
                _send_sheet_ops(run_deps, deps.sheet, resolution, now)
        except Exception:
            _count_crashed_run(deps, health_at_start, now)
            raise
        source = ConfigSource.YAML_ONLY if resolution is None else resolution.source
        return report.model_copy(
            update={"effective_config": run_deps.config, "config_source": source}
        )


def _count_crashed_run(deps: Deps, health_at_start: PollHealth | None, now: datetime) -> None:
    """Count a run that raised as one failed poll, so the outage alert can fire (OPS-02).

    The count builds on the health the run started with, not on what the run saved: a run that
    read Guard fine saves a good poll first, which would reset the streak on every crash.
    A run that already counted its own failed poll is not counted twice.
    Best-effort, on the crash path: it logs and never raises. A corrupt state is left alone
    (the next run halts on it and tells the ops chat itself). Call with the state lock held.
    """
    if health_at_start is None:
        logger.error("crashed run not counted: the state could not be read at the start of the run")
        return
    try:
        load = deps.store.load()
        if isinstance(load, Corrupt):
            logger.error("crashed run not counted: state is corrupt (%s)", load.reason)
            return
        state = load.state if isinstance(load, Loaded) else State.empty()
        if state.health.consecutive_failures > health_at_start.consecutive_failures:
            logger.info("crashed run not counted again: the run already counted a failed poll")
            return
        step = advance_health(
            health_at_start,
            PollFailed(cause=GuardFailure.CRASH),
            now,
            failures_before_alert=deps.config.ops.failures_before_alert,
        )
        state = state.model_copy(update={"health": step.health})
        _log_poll(step.health.consecutive_failures, True, GuardFailure.CRASH.value)
        deps.store.save(state)
        _send_ops_action(deps, state, step.action, now)
    except Exception:
        logger.exception("crashed run not counted: recording the failure raised")


def _run_locked(deps: Deps, now: datetime, load: StateLoad) -> RunReport:
    if isinstance(load, Corrupt):
        return _halt(deps, now, load)
    if isinstance(load, Loaded):
        state = load.state
    else:
        logger.info("no state file yet: first run, current conditions are baselined")
        state = State.empty()

    listing = list_projects(deps.guard)
    k = deps.config.ops.failures_before_alert
    if isinstance(listing, ListingUnknown):
        logger.error("run ended: Guard unavailable (%s)", listing.reason)
        step = advance_health(
            state.health,
            classify_poll(listing, (), 0),
            now,
            failures_before_alert=k,
        )
        state = state.model_copy(update={"health": step.health})
        _log_poll(step.health.consecutive_failures, True, listing.cause.value)
        deps.store.save(state)
        _, sent = _send_ops_action(deps, state, step.action, now)
        return _empty_report(
            now,
            RunOutcome.GUARD_UNAVAILABLE,
            poll_failed=True,
            ops_sent=sent,
            digest=_digest_status_without_poll(deps, state, now),
        )

    polled = _evaluate_projects(deps, listing, now, state)
    results = polled.results
    active = sum(1 for r in results if r.status is not ProjectStatus.PAUSED)
    poll = classify_poll(listing, polled.unknown, active)
    step = advance_health(state.health, poll, now, failures_before_alert=k)
    poll_failed = isinstance(poll, PollFailed)
    _log_poll(
        step.health.consecutive_failures,
        poll_failed,
        poll.cause.value if isinstance(poll, PollFailed) else "",
    )
    state = state.model_copy(
        update={
            "histories": tuple(sorted(polled.histories.values(), key=lambda h: h.key())),
            "scores": tuple(sorted(polled.scores.values(), key=lambda r: r.key())),
            "tooling": tuple(sorted(polled.tooling.values(), key=lambda r: r.key())),
            "health": step.health,
        }
    )
    rec = reconcile(state, polled.evaluations, now)
    rec = _without_reclassified(rec, deps.config.high_types_for)
    # Everything that closed between polls is remembered for the digest, on disk before any send.
    rec = rec.model_copy(update={"state": append_resolved(rec.state, rec.resolved, now)})
    logger.info(
        "planned %d, baselined %d, retried %d, rearmed %d, resolved %d",
        len(rec.to_send),
        len(rec.baselined),
        len(rec.retried),
        len(rec.rearmed),
        len(rec.resolved),
    )
    deps.store.save(rec.state)

    accepted = _triage_step(deps, rec, polled.titles, now)
    messages = render_messages(
        rec.to_send,
        collapse_above=deps.config.alerts.collapse_above,
        language=deps.config.messages.language,
        triage=accepted,
    )
    actions: list[_OperatorAction] = []
    alert_delivery = _deliver(
        deps,
        messages,
        rec.state,
        now,
        actions,
        lambda current, message: apply_delivery(current, message.keys, now),
    )
    state = alert_delivery.state
    delivered = alert_delivery.delivered
    printed = alert_delivery.printed
    not_delivered = alert_delivery.not_delivered
    unauthorized = alert_delivery.unauthorized

    reminder_messages: list[OutboundMessage] = []
    reminders_delivered = follow_up_not_delivered = 0
    if alert_delivery.fatal:
        logger.info("reminders skipped: delivery stopped on a fatal send error")
    else:
        reminder_messages = _due_reminders(deps, polled.evaluations, rec.to_send, state, now)
        follow_up = _deliver(
            deps,
            reminder_messages,
            state,
            now,
            actions,
            lambda current, message: mark_reminded(current, message.keys, now),
        )
        state = follow_up.state
        reminders_delivered = follow_up.delivered
        follow_up_not_delivered = follow_up.not_delivered
        unauthorized = unauthorized or follow_up.unauthorized
        if reminder_messages:
            logger.info(
                "reminders: %d due, %d delivered",
                sum(len(message.keys) for message in reminder_messages),
                reminders_delivered,
            )
        if follow_up_not_delivered:
            logger.warning("reminder not delivered (%s); retried next run", follow_up.last_error)

    digest = _digest_step(
        deps,
        polled,
        state,
        now,
        actions,
        poll_failed=poll_failed,
        delivery_stopped=alert_delivery.fatal,
    )
    state = digest.state
    unauthorized = unauthorized or digest.unauthorized
    follow_up_not_delivered += digest.not_delivered

    _notify_ops_of_actions(deps, actions, unauthorized=unauthorized)
    state, ops_sent = _send_ops_action(deps, state, step.action, now)
    if poll_failed:
        run_outcome = RunOutcome.GUARD_UNAVAILABLE
    elif not_delivered or follow_up_not_delivered or actions:
        run_outcome = RunOutcome.ATTENTION
    else:
        run_outcome = RunOutcome.COMPLETED
    logger.info(
        "run finished: %d projects, %d alerts, %d delivered, %d printed, %d not delivered",
        len(results),
        len(messages),
        delivered,
        printed,
        not_delivered,
    )
    return RunReport(
        now=now,
        outcome=run_outcome,
        results=tuple(results),
        messages=tuple(messages),
        delivered=delivered,
        printed=printed,
        not_delivered=not_delivered,
        baselined=rec.baselined,
        resolved=rec.resolved,
        operator_actions=tuple(a.text for a in actions),
        poll_failed=poll_failed,
        ops_sent=ops_sent,
        low_scores=polled.low_scores,
        tooling_gaps=polled.tooling_gaps,
        reminder_messages=tuple(reminder_messages),
        reminders_delivered=reminders_delivered,
        follow_up_not_delivered=follow_up_not_delivered,
        digest=digest.status,
        digest_messages=digest.messages,
    )


def _without_reclassified(
    rec: Reconciliation, high_types_for: Callable[[str], Collection[str] | None]
) -> Reconciliation:
    """Drop resolved High keys whose type is now low priority: the series is open, not closed."""
    kept = tuple(
        key
        for key in rec.resolved
        if key.level != HIGH_LEVEL
        or is_high_priority(key.action_key, high_types_for(key.project_id))
    )
    skipped = len(rec.resolved) - len(kept)
    if not skipped:
        return rec
    logger.info(
        "%d High condition(s) reclassified to low priority, not listed as resolved", skipped
    )
    return rec.model_copy(update={"resolved": kept})


def _due_reminders(
    deps: Deps,
    evaluations: Sequence[ProjectEvaluation],
    planned: Sequence[Alert],
    state: State,
    now: datetime,
) -> list[OutboundMessage]:
    """The reminder messages for open High series whose last alert or reminder is old enough."""
    open_high = [
        alert
        for evaluation in evaluations
        for alert in evaluation.alerts
        if alert.kind is AlertKind.HIGH_FINDINGS
    ]
    alerted_at = {
        c.key: c.alerted_at
        for c in state.conditions
        if c.key.level == HIGH_LEVEL and c.alerted_at is not None
    }
    reminded_at = {clock.key(): clock.last_reminded_at for clock in state.reminders}
    due = reminders_due(
        open_high,
        alerted_at=alerted_at,
        reminded_at=reminded_at,
        planned={alert.key for alert in planned},
        every_days=deps.config.reminders.every_days,
        every_days_by_project={
            project_id: deps.config.reminder_days_for(project_id)
            for project_id in {alert.key.project_id for alert in open_high}
        },
        now=now,
    )
    return render_reminders(due, language=deps.config.messages.language)


@dataclass(frozen=True)
class _DigestResult:
    state: State
    status: DigestStatus = DigestStatus.NOT_DUE
    messages: tuple[OutboundMessage, ...] = ()
    not_delivered: int = 0
    unauthorized: bool = False


def _digest_decision(deps: Deps, state: State, now: datetime, *, poll_ok: bool) -> DigestDecision:
    cfg = deps.config.digest
    return decide_digest(
        now,
        handled_for=state.digest.planned_for,
        weekday=cfg.weekday_number,
        hour_utc=cfg.hour_utc,
        grace=timedelta(hours=cfg.grace_hours),
        poll_ok=poll_ok,
    )


def _digest_status_without_poll(deps: Deps, state: State, now: datetime) -> DigestStatus:
    """The digest on a run whose project listing failed: a due digest is deferred, never built."""
    decision = _digest_decision(deps, state, now, poll_ok=False)
    if isinstance(decision, Deferred):
        logger.info("digest deferred: Guard poll failed; planned %s", decision.planned_for)
        return DigestStatus.DEFERRED
    return DigestStatus.NOT_DUE


def _clean_project_ids(polled: "PollData") -> tuple[str, ...]:
    """The digest's green list: evaluated projects with no High, stale or never-ran alert.

    Any High alert counts, even with count 0. Only high-priority audit types make one, so a
    low-priority series does not block it; paused and unread projects are not EVALUATED and
    excluded ones never reach `results`.
    """
    flagged = {
        alert.key.project_id
        for evaluation in polled.evaluations
        for alert in evaluation.alerts
        if alert.kind in (AlertKind.HIGH_FINDINGS, AlertKind.STALE, AlertKind.NEVER_RAN)
    }
    return tuple(
        r.project_id
        for r in polled.results
        if r.status is ProjectStatus.EVALUATED and r.project_id not in flagged
    )


def _digest_input(deps: Deps, polled: "PollData", state: State, now: datetime) -> DigestInput:
    alerts = [alert for evaluation in polled.evaluations for alert in evaluation.alerts]
    high = tuple(alert for alert in alerts if alert.kind is AlertKind.HIGH_FINDINGS and alert.count)
    stale = tuple(alert for alert in alerts if alert.kind in (AlertKind.STALE, AlertKind.NEVER_RAN))
    return DigestInput(
        last_poll_at=now,
        max_items=deps.config.digest.max_items,
        high=high,
        low_priority=polled.low_series,
        stale=stale,
        low_scores=polled.low_scores,
        tooling_gaps=polled.tooling_gaps,
        resolved=state.resolved,
        project_names={r.project_id: r.project_name for r in polled.results},
        unread_projects=sum(1 for r in polled.results if r.status is ProjectStatus.UNKNOWN),
        clean_projects=_clean_project_ids(polled),
    )


def _digest_step(
    deps: Deps,
    polled: "PollData",
    state: State,
    now: datetime,
    actions: list[_OperatorAction],
    *,
    poll_failed: bool,
    delivery_stopped: bool,
) -> _DigestResult:
    """Send the weekly digest when due; mark it only after every message was acknowledged."""
    decision = _digest_decision(deps, state, now, poll_ok=not poll_failed)
    if isinstance(decision, NotDue):
        return _DigestResult(state)
    if isinstance(decision, Deferred):
        logger.info("digest deferred: Guard poll failed; planned %s", decision.planned_for)
        return _DigestResult(state, DigestStatus.DEFERRED)
    if isinstance(decision, Skipped):
        logger.warning(
            "digest for the week of %s skipped: not acknowledged within %d hours",
            decision.planned_for.date().isoformat(),
            deps.config.digest.grace_hours,
        )
        record = DigestRecord(
            planned_for=decision.planned_for, outcome="skipped", sent_at=state.digest.sent_at
        )
        state = state.model_copy(update={"digest": record})
        deps.store.save(state)
        return _DigestResult(state, DigestStatus.SKIPPED)
    if delivery_stopped:
        logger.info("digest not attempted: delivery stopped on a fatal send error")
        return _DigestResult(state, DigestStatus.DEFERRED)

    language = deps.config.messages.language
    digest = build_digest(_digest_input(deps, polled, state, now), language=language)
    messages = render_digest(digest)
    logger.info(
        "digest due: planned %s, %d open High in %d project(s), %d resolved, %d message(s)",
        decision.planned_for,
        digest.open_high,
        digest.projects_with_high,
        digest.resolved_high,
        len(messages),
    )
    return _send_digest(deps, state, now, actions, decision.planned_for, messages)


def _send_digest(
    deps: Deps,
    state: State,
    now: datetime,
    actions: list[_OperatorAction],
    planned_for: datetime,
    messages: list[OutboundMessage],
) -> _DigestResult:
    sent = _deliver(deps, messages, state, now, actions, None)
    kept = tuple(messages)
    if sent.not_delivered or (sent.delivered + sent.printed) < len(messages):
        logger.warning(
            "digest not delivered: %s; retried next run while the window is open", sent.last_error
        )
        return _DigestResult(
            state,
            DigestStatus.NOT_DELIVERED,
            kept,
            not_delivered=max(sent.not_delivered, 1),
            unauthorized=sent.unauthorized,
        )
    if sent.printed:
        return _DigestResult(state, DigestStatus.PRINTED, kept)
    # Every message was acknowledged: now the week counts as handled and the resolved log is shown.
    record = DigestRecord(planned_for=planned_for, outcome="sent", sent_at=now)
    state = state.model_copy(update={"digest": record, "resolved": ()})
    deps.store.save(state)
    logger.info("digest sent: %d message(s)", len(messages))
    return _DigestResult(state, DigestStatus.SENT, kept)


def _send_sheet_ops(
    deps: Deps, sheet: SheetSettingsSource, resolution: SheetResolution, now: datetime
) -> None:
    """Tell the ops chat the settings sheet failed or recovered; mark it once acknowledged."""
    action = resolution.action
    if action is None:
        return
    what = "outage" if isinstance(action, SheetOutage) else "recovery"
    if deps.ops_notifier is None:
        logger.error("ops chat not configured (%s): cannot report the sheet %s", OPS_CHAT_ENV, what)
        return
    message = sheet_ops_message(
        action, language=deps.config.messages.language, copy_fetched_at=resolution.copy_fetched_at
    )
    outcome = deps.ops_notifier.send(message)
    if not isinstance(outcome, Delivered):
        logger.warning(
            "ops message about the sheet %s not delivered (%s); retried next run",
            what,
            type(outcome).__name__,
        )
        return
    sheet.acknowledge(resolution, now)
    logger.info("ops chat told: sheet %s", what)


def _log_poll(failures: int, failed: bool, cause: str) -> None:
    if failed:
        logger.warning("poll failed (%s): %d in a row", cause, failures)
    else:
        logger.info("poll ok")


def _send_ops_action(
    deps: Deps, state: State, action: OpsAction, now: datetime
) -> tuple[State, int]:
    """Tell the ops chat about an outage or a recovery; mark it only once it was acknowledged."""
    if isinstance(action, NoOpsAction):
        return state, 0
    what = "outage" if isinstance(action, Outage) else "recovery"
    if deps.ops_notifier is None:
        logger.error("ops chat not configured (%s): cannot report the Guard %s", OPS_CHAT_ENV, what)
        return state, 0
    outcome = deps.ops_notifier.send(ops_message(action, language=deps.config.messages.language))
    if not isinstance(outcome, Delivered):
        logger.warning(
            "ops message about the Guard %s not delivered (%s); retried next run",
            what,
            type(outcome).__name__,
        )
        return state, 0
    state = state.model_copy(update={"health": mark_ops_delivered(state.health, action, now)})
    deps.store.save(state)
    logger.info("ops chat told: Guard %s", what)
    return state, 1


def _halt(deps: Deps, now: datetime, load: Corrupt) -> RunReport:
    logger.error(
        "state file is corrupt: %s (backup valid: %s); the run is halted and nothing is reset",
        load.reason,
        load.backup_valid,
    )
    if deps.ops_notifier is not None:
        message = ops_message_for_halt(
            load.reason, load.backup_valid, language=deps.config.messages.language
        )
        outcome = deps.ops_notifier.send(message)
        logger.info("ops message about the corrupt state: %s", type(outcome).__name__)
    return _empty_report(now, RunOutcome.HALTED, halt_reason=load.reason)


@dataclass(frozen=True)
class _Delivery:
    """What `_deliver` did: the state after the acknowledged marks and the fate of each send."""

    state: State
    delivered: int = 0
    printed: int = 0
    not_delivered: int = 0
    unauthorized: bool = False
    fatal: bool = False
    last_error: str | None = None


def _deliver(
    deps: Deps,
    messages: Sequence[OutboundMessage],
    state: State,
    now: datetime,
    actions: list[_OperatorAction],
    mark: Callable[[State, OutboundMessage], State] | None,
) -> _Delivery:
    """Send each message; after an acknowledgement apply `mark` and save before the next send.

    With `mark=None` an acknowledgement is only counted: the caller marks once, after the last one.
    """
    delivered = printed = not_delivered = 0
    unauthorized = fatal = False
    last_error: str | None = None
    for message in messages:
        outcome = deps.notifier.send(message)
        if isinstance(outcome, Delivered):
            if mark is not None:
                state = mark(state, message)
                deps.store.save(state)
            delivered += 1
        elif isinstance(outcome, Printed):
            printed += 1
        elif isinstance(outcome, NotDelivered):
            not_delivered += 1
            unauthorized = unauthorized or outcome.error is DeliveryError.UNAUTHORIZED
            last_error = outcome.error.name
            logger.warning("message not delivered: %s (%s)", outcome.error, outcome.detail)
        _note_action(outcome, actions)
        if isinstance(outcome, NotDelivered) and outcome.stop_sending:
            logger.warning("stopping delivery after a fatal send error")
            fatal = True
            break
    return _Delivery(state, delivered, printed, not_delivered, unauthorized, fatal, last_error)


def _note_action(outcome: SendOutcome, actions: list[_OperatorAction]) -> None:
    action = None if isinstance(outcome, Printed) else outcome.operator_action
    if action is not None:
        notice = None if isinstance(outcome, Printed) else outcome.action_notice
        actions.append(_OperatorAction(action, notice))
        logger.error("operator action needed: %s", action)


def _notify_ops_of_actions(
    deps: Deps, actions: list[_OperatorAction], *, unauthorized: bool
) -> None:
    # With a rejected bot token the ops chat uses the same token, so a message cannot arrive.
    if not actions or deps.ops_notifier is None or unauthorized:
        return
    message = ops_message_for_actions(
        tuple(a.text for a in actions),
        notices=tuple(a.notice for a in actions),
        language=deps.config.messages.language,
    )
    outcome = deps.ops_notifier.send(message)
    logger.info("ops message about operator actions: %s", type(outcome).__name__)


@dataclass(frozen=True)
class PollData:
    """What one poll read: per-project results, the new stored facts and what to digest."""

    results: tuple[ProjectResult, ...]
    evaluations: tuple[ProjectEvaluation, ...]
    histories: dict[SeriesKey, SeriesHistory]
    scores: dict[SeriesKey, ScoreRecord]
    tooling: dict[SeriesKey, ToolingRecord]
    unknown: tuple[ProjectUnknown, ...]
    low_scores: tuple[LowScore, ...]
    tooling_gaps: tuple[ToolingGap, ...]
    # Raw finding titles of the reports read in this run (D-06): memory only, never in State,
    # never serialised, never logged.
    titles: Mapping[SeriesKey, tuple[tuple[Severity, str], ...]]
    # Open High series of low-priority audit types: for the digest only (never an alert).
    low_series: tuple[LowSeries, ...] = ()


def _collect_titles(
    project_id: str, data: ProjectOk, audit_types: Collection[str] | None
) -> dict[SeriesKey, tuple[tuple[Severity, str], ...]]:
    """High finding titles per series, from the reports read in this run for high-priority types."""
    found: dict[SeriesKey, tuple[tuple[Severity, str], ...]] = {}
    for repo in data.repositories:
        for report in repo.reports:
            if not isinstance(report, AuditReport) or report.layout != "scored":
                continue
            if not is_high_priority(report.action_key, audit_types):
                continue
            pairs = tuple(
                (finding.severity, finding.title)
                for finding in report.findings
                if finding.severity is Severity.HIGH and finding.title
            )
            if pairs:
                found[(project_id, repo.repository.id, report.action_key)] = pairs
    return found


def _fresh_candidates(
    rec: Reconciliation, titles: Mapping[SeriesKey, tuple[tuple[Severity, str], ...]]
) -> list[TriageCandidate]:
    """Fresh High alerts only (D-05): not re-armed, not retried, with titles read in this run."""
    candidates: list[TriageCandidate] = []
    for alert in rec.to_send:
        key = alert.key
        if alert.kind is not AlertKind.HIGH_FINDINGS:
            continue
        if key in rec.rearmed or key in rec.retried:
            continue
        found = titles.get((key.project_id, key.repo_id, key.action_key))
        if not found:
            continue
        candidates.append(
            TriageCandidate(
                key=key,
                action_key=key.action_key,
                high_count=alert.count or 0,
                age_days=alert.age_days or 0,
                titles=found,
            )
        )
    return candidates


def _record_triage_cost(deps: Deps, outcome: TriageOutcome, items: int, now: datetime) -> None:
    """Log the call and today's total; add the call to the cost file when there is a store.

    The store never raises (one WARNING on a bad file), so no cost problem reaches the run.
    """
    logger.info(call_line(items, outcome))
    today = now.astimezone(UTC).date()
    store = deps.cost_store
    days = add_call(store.load() if store is not None else (), outcome, today=today)
    if store is not None:
        store.save(days)
    logger.info(daily_line(next(day for day in days if day.day == today)))


def _triage_step(
    deps: Deps,
    rec: Reconciliation,
    titles: Mapping[SeriesKey, tuple[tuple[Severity, str], ...]],
    now: datetime,
) -> Mapping[AlertKey, ItemTriage]:
    """At most one triage call for the fresh High alerts; {} on every path that gives no lines.

    The triager's contract is never to raise (D-11), so there is no try/except here.
    """
    triager = deps.triager
    if triager is None or not deps.config.triage.enabled:
        return {}
    candidates = _fresh_candidates(rec, titles)
    if not candidates:
        logger.info("triage skipped: no fresh High alerts")
        return {}
    built = build_request(
        candidates,
        language=deps.config.messages.language,
        max_items=deps.config.triage.max_items_per_call,
        known_secrets=deps.known_secrets,
    )
    if not built.request.items:
        logger.info("triage skipped: no usable titles")
        return {}
    outcome = triager.triage(built.request)
    _record_triage_cost(deps, outcome, len(built.request.items), now)
    if isinstance(outcome, TriageFailed):
        return {}
    return dict(validate_reply(built, outcome.text).accepted)


def _evaluate_projects(
    deps: Deps,
    listing: ListingOk,
    now: datetime,
    state: State,
) -> PollData:
    listed_ids = {project.id for project in listing.projects}
    for configured_id in deps.config.projects:
        if configured_id not in listed_ids:
            logger.warning("config names project id %s, which Guard did not list", configured_id)

    results: list[ProjectResult] = []
    evaluations: list[ProjectEvaluation] = []
    histories = {h.key(): h for h in state.histories}
    scores = {r.key(): r for r in state.scores}
    tooling = {r.key(): r for r in state.tooling}
    low_scores: list[LowScore] = []
    tooling_gaps: list[ToolingGap] = []
    low_series: list[LowSeries] = []
    unknown: list[ProjectUnknown] = []
    titles: dict[SeriesKey, tuple[tuple[Severity, str], ...]] = {}
    for project in sorted(listing.projects, key=lambda p: (p.name.casefold(), p.id)):
        mode = deps.config.mode_for(project.id)
        if mode == "excluded":
            logger.debug("project %s excluded in config", project.id)
            continue
        if mode == "paused":
            logger.info("project %s paused in config; not checked", project.id)
            results.append(
                ProjectResult(
                    project_id=project.id,
                    project_name=project.name,
                    status=ProjectStatus.PAUSED,
                    stale=None,
                    note="paused in config",
                )
            )
            evaluations.append(
                ProjectEvaluation(project_id=project.id, outcome=EvaluationOutcome.skipped)
            )
            continue
        high_types = deps.config.high_types_for(project.id)
        skip = skip_report_for(project.id, histories, scores)
        data = fetch_project(deps.guard, project, skip_report=skip)
        threshold = deps.config.thresholds_for(project.id).stale_after_days
        stale = evaluate_stale(data, threshold, now)
        if stale.future_run:
            logger.warning(
                "newest Guard run of project %s is in the future (%s); treated as fresh",
                project.id,
                stale.newest_run_at,
            )
        if isinstance(data, ProjectUnknown):
            status, note = ProjectStatus.UNKNOWN, f"Guard data unavailable ({data.reason})"
            unknown.append(data)
            evaluations.append(
                ProjectEvaluation(project_id=project.id, outcome=EvaluationOutcome.unknown)
            )
        else:
            status, note = ProjectStatus.EVALUATED, ""
            stale_alert = alert_for(stale)
            high = evaluate_high(
                data,
                histories,
                clear_after=deps.config.high.clear_after_clean_runs,
                high_types=high_types,
                aged_after_days=deps.config.thresholds_for(project.id).high_aged_after_days,
                now=now,
            )
            for key in [k for k in histories if k[0] == project.id]:
                del histories[key]
            histories.update({h.key(): h for h in high.histories})
            if high.histories or high.dropped:
                logger.info(
                    "high series of %s: %d observed, %d unknown report(s), %d open",
                    project.id,
                    high.observed,
                    high.unknown_reports,
                    len(high.alerts),
                )
            low_series.extend(high.low)
            if high.low:
                logger.info(
                    "low-priority series of %s: %d open, tracked for the digest",
                    project.id,
                    len(high.low),
                )
            titles.update(_collect_titles(project.id, data, high_types))
            _fold_scores_and_tooling(
                deps, data, now, scores=scores, tooling=tooling, low=low_scores, gaps=tooling_gaps
            )
            evaluations.append(
                ProjectEvaluation(
                    project_id=project.id,
                    outcome=EvaluationOutcome.evaluated,
                    alerts=((stale_alert,) if stale_alert is not None else ()) + high.alerts,
                )
            )
        results.append(
            ProjectResult(
                project_id=project.id,
                project_name=project.name,
                status=status,
                stale=stale,
                note=note,
            )
        )
    return PollData(
        results=tuple(results),
        evaluations=tuple(evaluations),
        histories=histories,
        scores=scores,
        tooling=tooling,
        unknown=tuple(unknown),
        low_scores=tuple(low_scores),
        tooling_gaps=tuple(tooling_gaps),
        titles=titles,
        low_series=tuple(low_series),
    )


def _fold_scores_and_tooling(
    deps: Deps,
    data: ProjectOk,
    now: datetime,
    *,
    scores: dict[SeriesKey, ScoreRecord],
    tooling: dict[SeriesKey, ToolingRecord],
    low: list[LowScore],
    gaps: list[ToolingGap],
) -> None:
    """Replace this project's score and tooling records with the poll's and collect the findings."""
    pid = data.project.id
    thresholds = {
        key: value
        for key in SCORE_ACTION_KEYS
        if (value := deps.config.score_threshold_for(pid, key)) is not None
    }
    scored = evaluate_scores(data, scores, thresholds=thresholds)
    for key in [k for k in scores if k[0] == pid]:
        del scores[key]
    scores.update({record.key(): record for record in scored.records})
    low.extend(scored.low)
    logger.info(
        "scores of %s: %d recorded, %d low, %d unknown report(s)",
        pid,
        len(scored.records),
        len(scored.low),
        scored.unknown_reports,
    )

    tooled = evaluate_tooling(
        data,
        tooling,
        audit_types=deps.config.tooling_gaps.audit_types,
        window_days=deps.config.tooling_window_for(pid),
        now=now,
    )
    for key in [k for k in tooling if k[0] == pid]:
        del tooling[key]
    tooling.update({record.key(): record for record in tooled.records})
    gaps.extend(tooled.gaps)
    logger.info("tooling of %s: %d gap(s), %d undecided", pid, len(tooled.gaps), tooled.undecided)
