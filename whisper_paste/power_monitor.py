"""Detect Windows resume from sleep and trigger a callback."""

import threading
import win32gui

WM_POWERBROADCAST = 0x0218
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_APMRESUMESUSPEND = 0x0007


class PowerMonitor:
    def __init__(self, on_resume, debounce_seconds=25.0):
        self._on_resume = on_resume
        self._debounce = debounce_seconds
        self._timer_lock = threading.Lock()
        self._resume_timer = None
        self._generation = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST and wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
            self._schedule_resume()
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def _schedule_resume(self):
        with self._timer_lock:
            self._generation += 1
            generation = self._generation
            if self._resume_timer is not None:
                self._resume_timer.cancel()
            timer = threading.Timer(
                self._debounce, self._fire_resume, args=(generation,)
            )
            timer.daemon = True
            self._resume_timer = timer
            timer.start()

    def _fire_resume(self, generation):
        with self._timer_lock:
            if generation != self._generation:
                return
            self._resume_timer = None
        self._on_resume()

    def _run(self):
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = self._wnd_proc
        wc.lpszClassName = "WhisperPastePowerMonitor"
        win32gui.RegisterClass(wc)
        win32gui.CreateWindow(wc.lpszClassName, "", 0, 0, 0, 0, 0, 0, 0, 0, None)
        win32gui.PumpMessages()
