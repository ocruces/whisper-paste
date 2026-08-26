"""Tests for coalescing Windows resume notifications."""

from whisper_paste import power_monitor


class FakeThread:
    def __init__(self, target=None, daemon=None):
        self.target = target

    def start(self):
        pass


class FakeTimer:
    instances = []

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.args = args or ()
        self.kwargs = kwargs or {}
        self.cancelled = False
        self.daemon = False
        self.started = False
        type(self).instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def test_latest_resume_notification_replaces_earlier_timer(monkeypatch):
    FakeTimer.instances.clear()
    monkeypatch.setattr(power_monitor.threading, "Thread", FakeThread)
    monkeypatch.setattr(power_monitor.threading, "Timer", FakeTimer)
    monkeypatch.setattr(power_monitor.win32gui, "DefWindowProc", lambda *args: 0)
    callback_count = 0

    def on_resume():
        nonlocal callback_count
        callback_count += 1

    monitor = power_monitor.PowerMonitor(on_resume, debounce_seconds=25.0)
    monitor._wnd_proc(0, power_monitor.WM_POWERBROADCAST, power_monitor.PBT_APMRESUMEAUTOMATIC, 0)
    first_timer = FakeTimer.instances[-1]
    monitor._wnd_proc(0, power_monitor.WM_POWERBROADCAST, power_monitor.PBT_APMRESUMESUSPEND, 0)
    latest_timer = FakeTimer.instances[-1]

    assert first_timer.cancelled is True
    assert latest_timer is not first_timer

    latest_timer.function(*latest_timer.args, **latest_timer.kwargs)
    first_timer.function(*first_timer.args, **first_timer.kwargs)

    assert callback_count == 1


def test_unrelated_power_message_does_not_schedule_timer(monkeypatch):
    FakeTimer.instances.clear()
    monkeypatch.setattr(power_monitor.threading, "Thread", FakeThread)
    monkeypatch.setattr(power_monitor.threading, "Timer", FakeTimer)
    monkeypatch.setattr(power_monitor.win32gui, "DefWindowProc", lambda *args: 0)

    monitor = power_monitor.PowerMonitor(lambda: None)

    monitor._wnd_proc(0, power_monitor.WM_POWERBROADCAST, 0, 0)

    assert FakeTimer.instances == []
