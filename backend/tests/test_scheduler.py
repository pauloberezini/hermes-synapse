import pytest
import asyncio
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch, MagicMock
from zoneinfo import ZoneInfo
from backend import scheduler

@pytest.fixture(autouse=True)
def clean_scheduler_state():
    try:
        for job in list(scheduler.scheduler.get_jobs()):
            try:
                job.remove()
            except Exception:
                pass
    except Exception:
        pass
    scheduler._timer_meta.clear()
    scheduler._fire_counts.clear()
    try:
        from backend import database
        database._execute("DELETE FROM session_metadata WHERE session_id LIKE 'task_%'")
    except Exception:
        pass
    yield
    try:
        for job in list(scheduler.scheduler.get_jobs()):
            try:
                job.remove()
            except Exception:
                pass
    except Exception:
        pass
    scheduler._timer_meta.clear()
    scheduler._fire_counts.clear()

@pytest.mark.asyncio
async def test_add_and_get_timers():
    chat_id = "test_chat"
    label = "Test Timer"
    duration = 10
    
    timer_id = scheduler.add_timer(label, duration, chat_id)
    timers = scheduler.get_all_timers()
    
    assert len(timers) == 1
    assert timers[0]["id"] == timer_id
    assert timers[0]["label"] == label
    assert timers[0]["status"] == "running"

@pytest.mark.asyncio
async def test_cancel_timer():
    timer_id = scheduler.add_timer("To Cancel", 60, "123")
    timers = scheduler.get_all_timers()
    assert len(timers) == 1
    assert timers[0]["status"] == "running"
    
    cancelled = scheduler.cancel_timer_or_alarm(timer_id)
    assert cancelled is True
    
    timers_after = scheduler.get_all_timers()
    assert len(timers_after) == 0
    assert scheduler.cancel_timer_or_alarm("invalid_id") is False

@pytest.mark.asyncio
async def test_alarm_parsing():
    chat_id = "123"
    label = "Morning Alarm"
    
    tz = ZoneInfo("Asia/Jerusalem")
    now = datetime.now(tz)
    
    # 1. YYYY-MM-DD HH:MM:SS
    future_time = now + timedelta(hours=2)
    time_str = future_time.strftime("%Y-%m-%d %H:%M:%S")
    alarm_id1 = scheduler.add_alarm(time_str, label, chat_id)
    
    alarms = scheduler.get_all_timers()
    assert len(alarms) == 1
    assert alarms[0]["id"] == alarm_id1
    
    # 2. HH:MM (if in the future today)
    future_time_today = now + timedelta(minutes=30)
    time_str_today = future_time_today.strftime("%H:%M")
    alarm_id2 = scheduler.add_alarm(time_str_today, label, chat_id)
    
    alarms_after = scheduler.get_all_timers()
    assert len(alarms_after) == 2
    
    # 3. Invalid format
    with pytest.raises(ValueError):
        scheduler.add_alarm("invalid-time-format", label, chat_id)

@pytest.mark.asyncio
async def test_alarm_past_rollover():
    tz = ZoneInfo("Asia/Jerusalem")
    now = datetime.now(tz)
    
    past_time = now - timedelta(minutes=30)
    time_str = past_time.strftime("%H:%M")
    
    alarm_id = scheduler.add_alarm(time_str, "Past Alarm", "123")
    alarms = scheduler.get_all_timers()
    assert len(alarms) == 1
    assert alarms[0]["id"] == alarm_id

@pytest.mark.asyncio
async def test_cancel_alarm():
    tz = ZoneInfo("Asia/Jerusalem")
    future_time = datetime.now(tz) + timedelta(hours=1)
    time_str = future_time.strftime("%H:%M")
    
    alarm_id = scheduler.add_alarm(time_str, "To Cancel", "123")
    alarms = scheduler.get_all_timers()
    assert len(alarms) == 1
    
    cancelled = scheduler.cancel_timer_or_alarm(alarm_id)
    assert cancelled is True
    assert len(scheduler.get_all_timers()) == 0

@pytest.mark.asyncio
async def test_recurring_reminder():
    reminder_id = scheduler.add_recurring_reminder("Drink Water", 2.0, "123")
    reminders = scheduler.get_all_reminders()
    
    assert len(reminders) == 1
    assert reminders[0]["id"] == reminder_id
    assert reminders[0]["label"] == "Drink Water"
    
    cancelled = scheduler.cancel_recurring_reminder(reminder_id)
    assert cancelled is True
    assert len(scheduler.get_all_reminders()) == 0
    assert scheduler.cancel_recurring_reminder("invalid_id") is False


@pytest.mark.asyncio
async def test_recurring_and_cron_reuse_existing_label():
    first = scheduler.add_recurring_reminder("Drink Water", 2.0, "123")
    second = scheduler.add_recurring_reminder("Drink Water", 4.0, "123")
    assert first == second
    assert len(scheduler.get_all_reminders()) == 1
    scheduler.cancel_recurring_reminder(first)

    cron_a = scheduler.add_cron_reminder("Morning Scan", "0 9 * * *", "123")
    cron_b = scheduler.add_cron_reminder("Morning Scan", "0 10 * * *", "123")
    assert cron_a == cron_b
    scheduler.cancel_timer_or_alarm(cron_a)

@pytest.mark.asyncio
async def test_error_handling():
    mock_app = MagicMock()
    mock_app.bot.send_message.side_effect = Exception("Bot crashed")
    
    with patch("backend.bot.telegram_app", mock_app), \
         patch("backend.websocket_manager.manager.broadcast", side_effect=Exception("WS crashed")):
         
        await scheduler._send_telegram_alert("123", "Hello")
        await scheduler._broadcast_ws({"msg": "hi"})

@pytest.mark.asyncio
async def test_update_timer_and_trigger_now():
    timer_id = scheduler.add_timer("Initial Timer", 120, "123", prompt="Initial prompt")
    assert scheduler.update_timer(timer_id, "Updated Timer", "one-shot", duration_seconds=300, prompt="Updated prompt") is True
    
    timers = scheduler.get_all_timers()
    assert len(timers) == 1
    assert timers[0]["label"] == "Updated Timer"
    
    with patch("backend.scheduler._trigger_agent_task", new_callable=AsyncMock) as mock_trigger:
        triggered = scheduler.trigger_timer_now(timer_id)
        assert triggered is True
        assert mock_trigger.call_count == 1
        call_kwargs = mock_trigger.call_args.kwargs
        assert call_kwargs["agent_id"] == "jarvis"
        assert call_kwargs["prompt"] == "Updated prompt"
        assert call_kwargs["chat_id"] == "123"
        assert call_kwargs["task_session_id"] == f"task_{timer_id}"

    assert scheduler.update_timer("non_existent_id", "Label", "one-shot", duration_seconds=60) is False
    assert scheduler.trigger_timer_now("non_existent_id") is False


@pytest.mark.asyncio
async def test_pause_and_resume_timer():
    timer_id = scheduler.add_timer("Pausable Timer", 100, "123")
    timers = scheduler.get_all_timers()
    target = next((t for t in timers if t["id"] == timer_id), None)
    assert target is not None and target["status"] == "running"
    
    # Pause
    assert scheduler.pause_timer(timer_id) is True
    timers_paused = scheduler.get_all_timers()
    target_paused = next((t for t in timers_paused if t["id"] == timer_id), None)
    assert target_paused is not None and target_paused["status"] == "paused"
    assert target_paused["time_left"] > 0
    
    # Resume
    assert scheduler.resume_timer(timer_id) is True
    timers_resumed = scheduler.get_all_timers()
    target_resumed = next((t for t in timers_resumed if t["id"] == timer_id), None)
    assert target_resumed is not None and target_resumed["status"] == "running"
    
    assert scheduler.pause_timer("invalid_id") is False
    assert scheduler.resume_timer("invalid_id") is False

@pytest.mark.asyncio
async def test_reload_paused_timer_preserves_paused_status():
    timer_id = scheduler.add_recurring_reminder("Recurring Paused Test", 1.0, "123", "test prompt")
    scheduler.pause_timer(timer_id)
    
    # Simulate page reload / process memory clear for _timer_meta
    scheduler._timer_meta.clear()
    
    timers = scheduler.get_all_timers()
    target = next((t for t in timers if t["id"] == timer_id), None)
    assert target is not None
    assert target["status"] == "paused"
    assert target["time_left"] == 0


@pytest.mark.asyncio
async def test_restart_timer():
    timer_id = scheduler.add_timer("Timer to Restart", 60, "123")
    assert scheduler.pause_timer(timer_id) is True
    
    # Restart should reset schedule and set status back to running
    assert scheduler.restart_timer(timer_id) is True
    timers = scheduler.get_all_timers()
    assert len(timers) == 1
    assert scheduler.restart_timer("invalid_id") is False


@pytest.mark.asyncio
async def test_restore_state_from_db_kwargs():
    timer_id = scheduler.add_timer("Persisted Task", 300, "chat123", agent_id="jarvis", prompt="Run diagnostic")
    # Simulate memory clear (server restart)
    scheduler._timer_meta.clear()
    assert len(scheduler._timer_meta) == 0

    scheduler.restore_state()
    timers = scheduler.get_all_timers()
    assert len(timers) == 1
    assert timers[0]["id"] == timer_id
    assert timers[0]["label"] == "Persisted Task"
    assert timers[0]["agent_id"] == "jarvis"
    assert timers[0]["prompt"] == "Run diagnostic"
    assert timers[0]["type"] == "one-shot"
    assert timers[0]["created_at"] != ""

@pytest.mark.asyncio
async def test_scheduled_session_creation_and_history():
    from backend import database
    timer_id = scheduler.add_timer("Check Weather", 60, "123", agent_id="jarvis", prompt="Check rain forecast")
    session_id = f"task_{timer_id}"
    
    # Verify title in session_metadata
    title = database.get_session_title(session_id)
    assert title is not None
    assert "Check Weather" in title

    # Test execution triggers using task_session_id
    with patch("backend.agent.agent_instance.respond", new_callable=AsyncMock) as mock_respond, \
         patch("backend.websocket_manager.manager.broadcast", new_callable=AsyncMock) as mock_broadcast:
        mock_respond.return_value = "Rain is expected at 14:00."
        await scheduler._trigger_agent_task("jarvis", "Check rain forecast", "123", task_session_id=session_id, job_id=timer_id)
        
        mock_respond.assert_called_once_with("Check rain forecast", session_id=session_id, override_agent_id="jarvis")
        # Verify websocket broadcast sent with correct chat_id
        broadcast_calls = [call.args[0] for call in mock_broadcast.call_args_list]
        user_msgs = [c for c in broadcast_calls if c.get("type") == "chat_message" and c.get("role") == "user"]
        assert len(user_msgs) > 0
        assert user_msgs[0]["chat_id"] == session_id


@pytest.mark.asyncio
async def test_cron_reminder_valid_and_invalid():
    # 1. Valid cron expression (every 15 min)
    cron_id = scheduler.add_cron_reminder("Crypto Report", "*/15 * * * *", "123", agent_id="jarvis", prompt="Fetch crypto prices")
    timers = scheduler.get_all_timers()
    target = next((t for t in timers if t["id"] == cron_id), None)
    assert target is not None
    assert target["type"] == "cron"
    assert target["cron_expr"] == "*/15 * * * *"
    assert target["status"] == "running"

    # 2. Invalid cron expression raises ValueError
    with pytest.raises(ValueError):
        scheduler.add_cron_reminder("Invalid Cron Task", "invalid cron string", "123")


@pytest.mark.asyncio
async def test_cron_reminder_update_and_restore():
    cron_id = scheduler.add_cron_reminder("Morning Scan", "0 9 * * *", "123", agent_id="jarvis", prompt="Scan news")
    
    # Update task to a different cron schedule
    ok = scheduler.update_timer(
        item_id=cron_id,
        label="Updated Scan",
        task_type="cron",
        agent_id="jarvis",
        prompt="Scan news updated",
        cron_expr="0 10 * * 1-5"
    )
    assert ok is True

    timers = scheduler.get_all_timers()
    updated = next((t for t in timers if t["id"] == cron_id), None)
    assert updated is not None
    assert updated["label"] == "Updated Scan"
    assert updated["cron_expr"] == "0 10 * * 1-5"

    # Test restoration after clearing memory
    scheduler._timer_meta.clear()
    scheduler.restore_state()
    timers_restored = scheduler.get_all_timers()
    restored = next((t for t in timers_restored if t["id"] == cron_id), None)
    assert restored is not None
    assert restored["type"] == "cron"
    assert restored["cron_expr"] == "0 10 * * 1-5"


def test_restore_state_rebuilds_jobs_from_session_metadata():
    """MemoryJobStore is empty after restart; restore_state must re-add from session_metadata."""
    from backend.scheduler import scheduler as sched

    cron_id = scheduler.add_cron_reminder(
        "Restore Scan", "0 11 * * *", "123", agent_id="jarvis", prompt="Scan"
    )
    for job in list(sched.get_jobs()):
        job.remove()
    scheduler._timer_meta.clear()
    assert sched.get_job(cron_id) is None
    scheduler.restore_state()
    restored = sched.get_job(cron_id)
    assert restored is not None
    assert restored.name == "Restore Scan"


def test_scheduler_jobstore_wakeup_is_not_sqlalchemy():
    """BUG-2b: wakeup must not talk to Postgres on the asyncio loop."""
    from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
    from backend.scheduler import scheduler as sched

    assert sched is not None
    store = sched._jobstores["default"]
    assert not isinstance(store, SQLAlchemyJobStore)
    t0 = time.monotonic()
    store.get_all_jobs()
    assert time.monotonic() - t0 < 0.25


def test_restore_one_shot_keeps_absolute_run_at():
    """Restart mid-timer must keep the original run_at, not now+duration."""
    from backend.scheduler import scheduler as sched

    timer_id = scheduler.add_timer("Keep RunAt", 30, "123")
    original = sched.get_job(timer_id).trigger.run_date
    assert original is not None

    time.sleep(2)

    for job in list(sched.get_jobs()):
        job.remove()
    scheduler._timer_meta.clear()
    assert sched.get_job(timer_id) is None

    scheduler.restore_state()
    restored = sched.get_job(timer_id)
    assert restored is not None
    delta = (restored.trigger.run_date - original).total_seconds()
    assert abs(delta) < 1.0, f"run_at shifted by {delta:.3f}s (expected unchanged)"


def test_restore_one_shot_duration_only_uses_row_created_at():
    """BASE add_timer extra was {duration} only — no run_at and no JSON created_at."""
    import json
    from datetime import timezone as dt_timezone
    from backend.database import save_scheduled_session_metadata, _execute
    from backend.scheduler import scheduler as sched
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Jerusalem")
    job_id = "duration-only-oneshot"
    duration = 60
    created_utc = datetime.now(dt_timezone.utc) - timedelta(seconds=10)
    save_scheduled_session_metadata(
        session_id=f"task_{job_id}",
        title="⏰ Duration Only",
        agent_id="jarvis",
        job_id=job_id,
        schedule_type="one-shot",
        schedule_info=json.dumps({
            "job_id": job_id,
            "label": "Duration Only",
            "task_type": "one-shot",
            "status": "running",
            "agent_id": "jarvis",
            "duration": duration,
        }),
        is_scheduled=1,
    )
    _execute(
        "UPDATE session_metadata SET created_at = ? WHERE job_id = ?",
        (created_utc.strftime("%Y-%m-%d %H:%M:%S"), job_id),
    )
    scheduler.restore_state()
    restored = sched.get_job(job_id)
    assert restored is not None
    expected = created_utc.astimezone(tz) + timedelta(seconds=duration)
    delta = (restored.trigger.run_date - expected).total_seconds()
    assert abs(delta) < 2.0, f"duration-only run_at off by {delta:.3f}s"


def test_restore_one_shot_old_format_uses_created_at_plus_duration():
    """Rows persisted before run_at was stored still restore the original fire time."""
    import json
    from backend.database import save_scheduled_session_metadata
    from backend.scheduler import scheduler as sched
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Jerusalem")
    job_id = "old-format-oneshot"
    created = datetime.now(tz) - timedelta(seconds=10)
    duration = 60
    expected = created + timedelta(seconds=duration)
    save_scheduled_session_metadata(
        session_id=f"task_{job_id}",
        title="⏰ Old Format",
        agent_id="jarvis",
        job_id=job_id,
        schedule_type="one-shot",
        schedule_info=json.dumps({
            "job_id": job_id,
            "label": "Old Format",
            "task_type": "one-shot",
            "status": "running",
            "agent_id": "jarvis",
            "created_at": created.strftime("%Y-%m-%d %H:%M:%S"),
            "duration": duration,
        }),
        is_scheduled=1,
    )
    scheduler.restore_state()
    restored = sched.get_job(job_id)
    assert restored is not None
    delta = (restored.trigger.run_date - expected).total_seconds()
    assert abs(delta) < 2.0, f"old-format run_at off by {delta:.3f}s"


def test_pause_resume_restore_keeps_shifted_run_at():
    """Resume must persist the new absolute run_at; restore must keep the shift."""
    from backend.scheduler import scheduler as sched

    timer_id = scheduler.add_timer("Shift RunAt", 3600, "123")
    original = sched.get_job(timer_id).trigger.run_date
    assert scheduler.pause_timer(timer_id) is True
    time.sleep(2)
    assert scheduler.resume_timer(timer_id) is True
    shifted = sched.get_job(timer_id).trigger.run_date
    assert (shifted - original).total_seconds() >= 1.0

    for job in list(sched.get_jobs()):
        job.remove()
    scheduler._timer_meta.clear()
    scheduler.restore_state()
    restored = sched.get_job(timer_id)
    assert restored is not None
    delta = (restored.trigger.run_date - shifted).total_seconds()
    assert abs(delta) < 1.0, f"resumed run_at not persisted (shifted {delta:.3f}s)"


def test_paused_one_shot_survives_restore_paused():
    """A paused timer must still be paused after restore_state (process restart)."""
    from backend.scheduler import scheduler as sched

    timer_id = scheduler.add_timer("Stay Paused", 3600, "123")
    assert scheduler.pause_timer(timer_id) is True
    for job in list(sched.get_jobs()):
        job.remove()
    scheduler._timer_meta.clear()
    scheduler.restore_state()
    timers = scheduler.get_all_timers()
    target = next((t for t in timers if t["id"] == timer_id), None)
    assert target is not None
    assert target["status"] == "paused"


def test_restore_one_shot_past_run_at_within_misfire_grace_is_kept():
    """Same policy as SQLAlchemyJobStore: misfire_grace_time=14400, coalesce=True."""
    import json
    from backend.database import save_scheduled_session_metadata
    from backend.scheduler import scheduler as sched
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Jerusalem")
    job_id = "misfire-grace-oneshot"
    run_at = datetime.now(tz) - timedelta(seconds=60)
    save_scheduled_session_metadata(
        session_id=f"task_{job_id}",
        title="⏰ Misfire",
        agent_id="jarvis",
        job_id=job_id,
        schedule_type="one-shot",
        schedule_info=json.dumps({
            "job_id": job_id,
            "label": "Misfire",
            "task_type": "one-shot",
            "status": "running",
            "agent_id": "jarvis",
            "duration": 30,
            "run_at": run_at.isoformat(),
        }),
        is_scheduled=1,
    )
    scheduler.restore_state()
    restored = sched.get_job(job_id)
    assert restored is not None
    delta = (restored.trigger.run_date - run_at).total_seconds()
    assert abs(delta) < 2.0, f"past run_at rewritten instead of kept ({delta:.3f}s)"
    defaults = sched._job_defaults
    assert defaults.get("misfire_grace_time") == 14400
    assert defaults.get("coalesce") is True


async def _wait_fires(fires: dict, n: int, timeout_s: float) -> int:
    deadline = time.monotonic() + timeout_s
    while fires["n"] < n and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    return fires["n"]


async def _with_running_scheduler(body):
    sched = scheduler.scheduler
    if sched.running:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass
    sched.start()
    try:
        await body(sched)
    finally:
        if sched.running:
            try:
                sched.shutdown(wait=False)
            except Exception:
                pass


@pytest.mark.asyncio
async def test_cron_repeats_after_pause_resume():
    """Pause/resume must keep CronTrigger so the job fires more than once."""
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.date import DateTrigger

    async def _body(sched):
        fires = {"n": 0}

        async def _tick(**kwargs):
            fires["n"] += 1

        cron_id = scheduler.add_cron_reminder("Cron Repeat After Resume", "0 0 * * *", "123")
        job = sched.get_job(cron_id)
        job.modify(func=_tick)
        job.reschedule(trigger=CronTrigger(second="*/1", timezone=sched.timezone))
        assert scheduler.pause_timer(cron_id) is True
        fires["n"] = 0
        assert scheduler.resume_timer(cron_id) is True
        job = sched.get_job(cron_id)
        assert job is not None
        assert not isinstance(job.trigger, DateTrigger)
        assert isinstance(job.trigger, CronTrigger)
        assert await _wait_fires(fires, 2, 4.0) >= 2
        assert sched.get_job(cron_id) is not None

    await _with_running_scheduler(_body)


@pytest.mark.asyncio
async def test_interval_repeats_after_pause_resume():
    """Pause/resume must keep IntervalTrigger so the job keeps repeating."""
    from apscheduler.triggers.date import DateTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    async def _body(sched):
        fires = {"n": 0}

        async def _tick(**kwargs):
            fires["n"] += 1

        reminder_id = scheduler.add_recurring_reminder(
            "Interval Repeat After Resume", 1.0, "123"
        )
        job = sched.get_job(reminder_id)
        job.modify(func=_tick)
        job.reschedule(trigger=IntervalTrigger(seconds=1))
        assert scheduler.pause_timer(reminder_id) is True
        fires["n"] = 0
        assert scheduler.resume_timer(reminder_id) is True
        job = sched.get_job(reminder_id)
        assert job is not None
        assert not isinstance(job.trigger, DateTrigger)
        assert isinstance(job.trigger, IntervalTrigger)
        assert await _wait_fires(fires, 2, 4.0) >= 2
        assert sched.get_job(reminder_id) is not None

    await _with_running_scheduler(_body)


@pytest.mark.asyncio
async def test_one_shot_resume_fires_once_with_remaining():
    """One-shot/date jobs still shift by remaining time and fire once."""
    from apscheduler.triggers.date import DateTrigger

    async def _body(sched):
        fires = {"n": 0}

        async def _tick(**kwargs):
            fires["n"] += 1

        timer_id = scheduler.add_timer("One Shot Remaining", 3, "123")
        job = sched.get_job(timer_id)
        job.modify(func=_tick)
        assert scheduler.pause_timer(timer_id) is True
        assert scheduler.resume_timer(timer_id) is True
        job = sched.get_job(timer_id)
        assert job is not None
        assert isinstance(job.trigger, DateTrigger)
        t0 = time.monotonic()
        assert await _wait_fires(fires, 1, 6.0) == 1
        elapsed = time.monotonic() - t0
        assert 1.0 <= elapsed < 5.5
        await asyncio.sleep(1.2)
        assert fires["n"] == 1

    await _with_running_scheduler(_body)

