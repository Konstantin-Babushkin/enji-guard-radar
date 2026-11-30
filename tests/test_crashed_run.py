"""A run that raises is counted as a failed poll (OPS-02): same health record, same alert.

Fake clock, fake Telegram transport, a real state directory under tmp_path. No network.
"""

import io
import json
import logging
import shutil
import signal
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from telegram_fakes import FAKE_TOKEN, FakeTime, FakeTransport, ok_response

from enji_guard_radar import cli, pipeline
from enji_guard_radar.config import RadarConfig
from enji_guard_radar.fixture_source import FixtureGuardTools
from enji_guard_radar.health import Outage, ops_message
from enji_guard_radar.ledger import PollHealth, State, StateLoad, deserialize_state
from enji_guard_radar.model import OutboundMessage
from enji_guard_radar.pipeline import Deps, RunReport, run_once
from enji_guard_radar.ports import (
    Delivered,
    DeliveryError,
    GuardFailure,
    NotDelivered,
    SendOutcome,
)
from enji_guard_radar.state_store import FileStateStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "guard"
OPS_CHAT_ID = "-1009990001"
ENVIRON = {
    "TELEGRAM_BOT_TOKEN": FAKE_TOKEN,
    "TELEGRAM_CHAT_ID": "-1001234567890",
    "TELEGRAM_OPS_CHAT_ID": OPS_CHAT_ID,
}
START = datetime(2026, 11, 23, 2, 0, tzinfo=UTC)
K = RadarConfig().ops.failures_before_alert
GROUP_CHAT_SILENT = "the group chat must not hear about a crashed run"
DISK_FULL = "disk full"
RENDER_BUG = "render bug"
CRASH_HEADLINE = "Guard radar is failing:"
CRASH_REASON = "the radar crashed while polling; check the radar log"


@pytest.fixture(autouse=True)
def restore_root_logging() -> Iterator[None]:
    """cli.main installs a redacting handler on the root logger; undo it after each test."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


class OpsChat:
    def __init__(self, outcome: SendOutcome | None = None) -> None:
        self.outcome: SendOutcome = outcome if outcome is not None else Delivered()
        self.sent: list[OutboundMessage] = []

    def send(self, message: OutboundMessage) -> SendOutcome:
        self.sent.append(message)
        return self.outcome


class NoMessagesExpected:
    def send(self, message: OutboundMessage) -> SendOutcome:
        raise AssertionError(GROUP_CHAT_SILENT)


def deps_for(state_dir: Path, ops: OpsChat | None) -> Deps:
    return Deps(
        guard=FixtureGuardTools(FIXTURES),
        notifier=NoMessagesExpected(),
        config=RadarConfig(),
        clock=lambda: START,
        store=FileStateStore(state_dir),
        ops_notifier=ops,
    )


def health_in(state_dir: Path) -> PollHealth:
    return deserialize_state((state_dir / "state.json").read_bytes()).health


def crash_after_the_state_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard answers fine and the good poll is saved; then rendering raises."""

    def broken_render(*args: object, **kwargs: object) -> list[OutboundMessage]:
        raise RuntimeError(RENDER_BUG)

    monkeypatch.setattr(pipeline, "render_messages", broken_render)


def crashing_runs(deps: Deps, count: int) -> None:
    for _ in range(count):
        with pytest.raises(RuntimeError, match=RENDER_BUG):
            run_once(deps)


def test_k_crashes_after_the_good_poll_was_saved_send_one_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_after_the_state_save(monkeypatch)
    ops = OpsChat()
    deps = deps_for(tmp_path, ops)

    crashing_runs(deps, K - 1)
    assert ops.sent == []
    assert health_in(tmp_path).consecutive_failures == K - 1

    crashing_runs(deps, 1)
    assert len(ops.sent) == 1
    text = ops.sent[0].text
    assert CRASH_HEADLINE in text
    assert CRASH_REASON in text
    assert "cannot read Guard" not in text
    assert f"{K} failed polls in a row" in text
    health = health_in(tmp_path)
    assert health.last_failure_cause == "crash"
    assert health.outage_reported_at == START

    crashing_runs(deps, 1)
    assert len(ops.sent) == 1
    assert health_in(tmp_path).consecutive_failures == K + 1


def test_russian_crash_outage_does_not_claim_a_guard_read_failure() -> None:
    message = ops_message(
        Outage(cause=GuardFailure.CRASH, auth_kind=None, since=START, failures=3), language="ru"
    )
    assert "не может прочитать данные Guard" not in message.text
    assert "радар упал" in message.text


def test_unacknowledged_outage_is_sent_again_on_the_next_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_after_the_state_save(monkeypatch)
    refusing = OpsChat(NotDelivered(error=DeliveryError.TRANSIENT, detail="x", stop_sending=False))
    deps = deps_for(tmp_path, refusing)
    crashing_runs(deps, K)
    assert len(refusing.sent) == 1
    assert health_in(tmp_path).outage_reported_at is None

    refusing.outcome = Delivered()
    crashing_runs(deps, 1)
    assert len(refusing.sent) == 2
    assert health_in(tmp_path).outage_reported_at == START


def test_crash_without_an_ops_chat_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    crash_after_the_state_save(monkeypatch)
    crashing_runs(deps_for(tmp_path, None), K)
    assert "ops chat not configured" in caplog.text
    health = health_in(tmp_path)
    assert health.consecutive_failures == K
    assert health.outage_reported_at is None


def test_a_run_that_already_counted_a_failed_poll_is_not_counted_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken"
    shutil.copytree(FIXTURES, broken)
    manifest = json.loads((broken / "calls.json").read_text())
    for call in manifest["calls"]:
        if call["tool"] == "list_projects":
            del call["response"]
            call["error"] = "simulated Guard outage"
    (broken / "calls.json").write_text(json.dumps(manifest))
    deps = replace(deps_for(tmp_path / "state", OpsChat()), guard=FixtureGuardTools(broken))
    monkeypatch.setattr(pipeline, "_send_ops_action", _raising_ops_send)

    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError, match=RENDER_BUG):
        run_once(deps)

    health = health_in(tmp_path / "state")
    assert health.consecutive_failures == 1
    assert health.last_failure_cause == "unavailable"
    assert "crashed run not counted again: the run already counted a failed poll" in caplog.text


def _raising_ops_send(*args: object, **kwargs: object) -> tuple[State, int]:
    raise RuntimeError(RENDER_BUG)


def test_a_crash_leaves_a_corrupt_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(pipeline, "_run_locked", _raising_run)
    (tmp_path / "state.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(RuntimeError, match=RENDER_BUG):
        run_once(deps_for(tmp_path, OpsChat()))

    assert "crashed run not counted: state is corrupt" in caplog.text
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == "{not json"


def _raising_run(*args: object, **kwargs: object) -> RunReport:
    raise RuntimeError(RENDER_BUG)


def test_recording_never_hides_the_crash_when_the_store_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    crash_after_the_state_save(monkeypatch)
    deps = deps_for(tmp_path, OpsChat())
    original_save = FileStateStore.save
    saves: list[int] = []

    def save_once_then_fail(self: FileStateStore, state: State) -> None:
        saves.append(1)
        if len(saves) > 1:
            raise OSError(DISK_FULL)
        original_save(self, state)

    monkeypatch.setattr(FileStateStore, "save", save_once_then_fail)

    with pytest.raises(RuntimeError, match=RENDER_BUG):
        run_once(deps)

    assert "recording the failure raised" in caplog.text


def test_a_good_run_after_a_reported_crash_outage_sends_one_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    ops = OpsChat()
    with monkeypatch.context() as broken:
        crash_after_the_state_save(broken)
        crashing_runs(deps_for(state_dir, ops), K)
    assert len(ops.sent) == 1

    transport = FakeTransport([ok_response()])
    code = cli.main(
        [
            "run",
            "--fixtures",
            str(FIXTURES),
            "--config",
            str(FIXTURES / "radar.yaml"),
            "--state-dir",
            str(state_dir),
            "--env-file",
            str(tmp_path / "none.env"),
            "--now",
            "2026-11-23T05:00:00Z",
        ],
        environ=ENVIRON,
        transport=transport,
        sleep=FakeTime().sleep,
        stdout=io.StringIO(),
    )

    assert code == 0
    assert len(transport.requests) == 1
    assert transport.requests[0][1]["chat_id"] == int(OPS_CHAT_ID)
    assert str(transport.requests[0][1]["text"]).startswith("Guard radar recovered")
    health = health_in(state_dir)
    assert health.consecutive_failures == 0
    assert health.outage_reported_at is None


class ServeHarness:
    """`serve` through cli.main where every run raises; SIGTERM after `stop_after` crashes."""

    def __init__(self, tmp_path: Path, stop_after: int, language: str = "en") -> None:
        self.tmp_path = tmp_path
        self.state_dir = tmp_path / "state"
        self.ready_file = tmp_path / "ready"
        self.config = tmp_path / "radar.yaml"
        self.config.write_text(
            f"schedule:\n  every_minutes: 180\nmessages:\n  language: {language}\n",
            encoding="utf-8",
        )
        self.now = START
        self.crashes = 0
        self.stop_after = stop_after
        self.transport = FakeTransport([ok_response()])
        self.sent_after_each_slot: list[int] = []

    def clock(self) -> datetime:
        return self.now

    def wait(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        if len(self.sent_after_each_slot) < self.crashes:
            self.sent_after_each_slot.append(len(self.transport.requests))
        if self.crashes >= self.stop_after:
            signal.raise_signal(signal.SIGTERM)

    def crashing_render(self, *args: object, **kwargs: object) -> list[OutboundMessage]:
        self.crashes += 1
        raise RuntimeError(RENDER_BUG)

    def main(self) -> int:
        return cli.main(
            [
                "serve",
                "--config",
                str(self.config),
                "--state-dir",
                str(self.state_dir),
                "--env-file",
                str(self.tmp_path / "none.env"),
                "--fixtures",
                str(FIXTURES),
                "--ready-file",
                str(self.ready_file),
            ],
            environ=ENVIRON,
            transport=self.transport,
            sleep=FakeTime().sleep,
            stdout=io.StringIO(),
            serve_clock=self.clock,
            serve_wait=self.wait,
        )


@pytest.mark.parametrize(
    ("language", "crash_reason"),
    [("en", CRASH_REASON), ("ru", "радар упал во время опроса")],
)
def test_serve_where_every_run_raises_alerts_the_ops_chat_after_k_slots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    language: str,
    crash_reason: str,
) -> None:
    caplog.set_level(logging.INFO)
    harness = ServeHarness(tmp_path, stop_after=K, language=language)
    monkeypatch.setattr(pipeline, "render_messages", harness.crashing_render)

    assert harness.main() == 0

    assert harness.crashes == K
    assert caplog.messages.count("unexpected error; the run stopped") == K
    assert not harness.ready_file.exists()
    assert harness.sent_after_each_slot == [0] * (K - 1) + [1]
    assert len(harness.transport.requests) == 1
    chat_id, text = (
        harness.transport.requests[0][1]["chat_id"],
        str(harness.transport.requests[0][1]["text"]),
    )
    assert chat_id == int(OPS_CHAT_ID)
    assert crash_reason in text
    health = health_in(harness.state_dir)
    assert health.consecutive_failures == K
    assert health.last_failure_cause == "crash"
    assert health.outage_reported_at is not None


def test_a_crash_while_reading_the_state_is_logged_and_leaves_the_streak_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    crash_after_the_state_save(monkeypatch)
    deps = deps_for(tmp_path, OpsChat())
    crashing_runs(deps, 1)
    streak = health_in(tmp_path)

    def broken_load(self: FileStateStore) -> StateLoad:
        raise OSError(DISK_FULL)

    monkeypatch.setattr(FileStateStore, "load", broken_load)
    with pytest.raises(OSError, match=DISK_FULL):
        run_once(deps)

    assert "the state could not be read at the start of the run" in caplog.text
    monkeypatch.undo()
    assert health_in(tmp_path) == streak


def test_a_run_that_finds_the_state_lock_held_records_no_crash_and_logs_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    crash_after_the_state_save(monkeypatch)
    ops = OpsChat()
    deps = deps_for(tmp_path, ops)
    crashing_runs(deps, 1)
    streak = health_in(tmp_path)
    caplog.clear()

    with caplog.at_level(logging.INFO), FileStateStore(tmp_path).lock() as other_run_holds_it:
        assert other_run_holds_it
        report = run_once(deps)

    assert report.outcome is pipeline.RunOutcome.LOCKED
    assert health_in(tmp_path) == streak
    assert ops.sent == []
    assert "another radar run holds the state lock; exiting without doing anything" in caplog.text
    assert "poll failed" not in caplog.text
    assert "crashed run not counted" not in caplog.text


def test_a_crash_is_recorded_while_the_run_still_holds_the_state_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    crash_after_the_state_save(monkeypatch)
    deps = deps_for(tmp_path, OpsChat())
    original_save = FileStateStore.save
    saves: list[int] = []
    lock_free_during_recording: list[bool] = []

    def save_and_probe_the_lock(self: FileStateStore, state: State) -> None:
        saves.append(1)
        if len(saves) > 1:
            with FileStateStore(tmp_path).lock() as free:
                lock_free_during_recording.append(free)
        original_save(self, state)

    monkeypatch.setattr(FileStateStore, "save", save_and_probe_the_lock)
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError, match=RENDER_BUG):
        run_once(deps)

    assert lock_free_during_recording == [False]
    assert "poll failed (crash): 1 in a row" in caplog.text
    with FileStateStore(tmp_path).lock() as free_after_the_run:
        assert free_after_the_run
