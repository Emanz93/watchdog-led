#!/usr/bin/env python3
"""
Process watchdog LED for the Pine A64(+) Pi-2 GPIO header.

"""

import os
import sys
import threading
import time

import gpiod
from gpiod.line import Direction, Value

# --------------------------------------------------------------- settings ---

WATCHED_PROCESSES = [
    "sshd",
    "pihole-FTL",
    # add or remove names here; ALL of them must be running for green
]
CHECK_INTERVAL_S = 2.0      # seconds between process checks
LED_BRIGHTNESS = 10.0       # global brightness, 0-100 %

HEARTBEAT_PERIOD_S = 5.0    # one dark blink evey N seconds
HEARTBEAT_DIP_S = 0.1       # dark blink duration

CHIP = "/dev/gpiochip0"     # A64 main GPIO controller (PA-PG banks)
LINE_RED = 73               # PC9  = Pi-2 pin 35
LINE_GREEN = 70             # PC6  = Pi-2 pin 36
LINE_BLUE = 74              # PC10 = Pi-2 pin 38
ACTIVE_LOW = False          # True for a common-anode LED

PWM_HZ = 100                # software PWM frequency
PWM_STEPS = 50              # duty-cycle resolution (steps per period); if the
                            # LED flickers under load on the A64, drop this
                            # (e.g. to 25) for a more relaxed loop

LINES = (LINE_RED, LINE_GREEN, LINE_BLUE)

COLOR_GREEN = (0, 255, 0)
COLOR_RED = (255, 0, 0)
COLOR_YELLOW = (255, 255, 0)


class Led:
    """Drives the three color lines via a single libgpiod 2.x request.

    Color/brightness changes only update the target duty cycles; a
    background thread renders them as software PWM on the GPIO lines.
    """

    def __init__(self, brightness=100.0, default=(0,0,0)):
        """Requests the three GPIO lines as outputs and starts the PWM thread.

        Parameters:
            brightness - global brightness, 0-100 % (default: 100)

        Returns: nothing. After this call the LED is off but the background
                 PWM thread is running and set()/close() are usable.
        """
        # One request for all three lines; libgpiod refuses to open the same
        # line twice, so every LED access must go through this object.
        self.request = gpiod.request_lines(
            CHIP,
            consumer="watchdog-led",
            config={
                line: gpiod.LineSettings(direction=Direction.OUTPUT)
                for line in LINES
            },
        )
        self._lock = threading.Lock()   # guards _duty and _brightness
        self._duty = [0.0, 0.0, 0.0]    # per-channel duty cycles, 0.0-1.0
        self._stop = threading.Event()  # set by close() to end the PWM thread
        self.set_brightness(brightness)
        self._thread = threading.Thread(target=self._pwm_loop, daemon=True)
        self._thread.start()
        self.set(*default)

    def set(self, r, g, b):
        """Sets the LED color.

        Parameters:
            r - red level,   0-255 (255 = full on)
            g - green level, 0-255
            b - blue level,  0-255

        Returns: nothing. The change takes effect on the next PWM cycle.
        """
        with self._lock:
            # Clamp to 0-255 and scale to a 0.0-1.0 duty cycle per channel.
            self._duty = [max(0, min(255, int(v))) / 255.0 for v in (r, g, b)]

    def set_brightness(self, percent):
        """Sets the global brightness applied to all three channels.

        Parameters:
            percent - brightness, 0-100 %; values outside are clamped

        Returns: nothing.
        """
        percent = max(0.0, min(100.0, float(percent)))
        with self._lock:
            self._brightness = percent / 100.0

    def _pwm_loop(self):
        """Renders the target duty cycles as software PWM on the GPIO lines.

        Parameters: none (runs as the background PWM thread).

        Returns: nothing. Loops until close() sets the stop event; the A64
                 has no hardware PWM through libgpiod, hence this thread.
        """
        # Duration of one PWM sub-step: a full period (1/PWM_HZ) divided
        # into PWM_STEPS pieces, each either on or off.
        step_s = (1.0 / PWM_HZ) / PWM_STEPS
        counter = 0
        last = None
        next_t = time.monotonic()
        while not self._stop.is_set():
            # Snapshot the shared state under the lock so set()/set_brightness()
            # from the main thread never give us a half-updated color.
            with self._lock:
                duty = self._duty[:]
                brightness = self._brightness
            values = {}
            for line, d in zip(LINES, duty):
                effective = min(d * brightness, 1.0)
                # Sub-step is "on" while the counter is inside the duty window.
                on = counter < round(effective * PWM_STEPS)
                values[line] = self._level(on)
            # Write to the chip only when something changed; this keeps the
            # load on syscalls (and flicker risk) low.
            if values != last:
                self.request.set_values(values)
                last = values
            counter = (counter + 1) % PWM_STEPS
            # Sleep until the next sub-step; if we fell behind (system busy),
            # resync to now instead of accumulating delay.
            next_t += step_s
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.monotonic()

    @staticmethod
    def _level(on):
        """Maps a logical on/off state to the physical line level.

        Parameters:
            on - wanted state of a channel (True = color on)

        Returns: Value.ACTIVE or Value.INACTIVE, honoring ACTIVE_LOW for
                 common-anode wiring.
        """
        return Value.ACTIVE if (on != ACTIVE_LOW) else Value.INACTIVE

    def close(self):
        """Stops the PWM thread and releases the GPIO lines.

        Parameters: none.

        Returns: nothing. All lines are switched off first, so the LED goes
                 dark even though the chip consumes the request afterwards.
        """
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.request.set_values({line: self._level(False) for line in LINES})
        self.request.release()


def read_process_cmdlines():
    """Collects the command line of every running process from /proc.

    Parameters: none.

    Returns: a list of command-line strings, one entry per running process
             that has a non-empty /proc/<pid>/cmdline. The script's own
             process is skipped so its name can never match itself.
    """
    cmdlines = []
    try:
        pids = os.listdir("/proc")
    except OSError:
        # /proc not mounted or unreadable: report "nothing running", which
        # turns the LED red - the safe state for a watchdog.
        return cmdlines
    own_pid = os.getpid()
    for entry in pids:
        # /proc also contains non-PID entries (cpuinfo, meminfo, ...).
        if not entry.isdigit():
            continue
        if int(entry) == own_pid:
            continue
        try:
            with open("/proc/" + entry + "/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            # Process vanished between listdir() and open(); ignore it.
            continue
        if not raw:
            # Kernel threads have an empty cmdline; nothing to match.
            continue
        # cmdline is NUL-separated; reassemble it as one spaced string so a
        # watched name can also match a path or argument (pgrep -f style).
        parts = []
        for arg in raw.split(b"\0"):
            if arg:
                parts.append(arg.decode("utf-8", "replace"))
        if parts:
            cmdlines.append(" ".join(parts))
    return cmdlines


def find_missing_processes(cmdlines):
    """Checks which of the watched process names are currently not running.

    Parameters:
        cmdlines - list of command-line strings of the running processes,
                   as returned by read_process_cmdlines()

    Returns: a list of watched names that appear in none of those command
             lines (empty list = all watched processes are present).
    """
    missing = []
    for name in WATCHED_PROCESSES:
        found = False
        for cmdline in cmdlines:
            if name in cmdline:
                found = True
                break   # one hit is enough for this name
        if not found:
            missing.append(name)
    return missing


def main():
    """Runs the watchdog loop: green LED while all watched processes exist.

    Parameters: none (the script takes no command line arguments).

    Returns: nothing. Checks WATCHED_PROCESSES every CHECK_INTERVAL_S
             seconds, keeps the LED green while all are present, turns it
             red instantly when any is missing, and prints a line only on
             state changes. Ctrl-C stops it; the LED is switched off and the
             GPIO lines released before exit.
    """
    led = Led(LED_BRIGHTNESS, COLOR_YELLOW)
    # None = no check done yet, so the first pass always reports a state.
    previous_ok = None
    ok = False
    next_check = time.monotonic() # time of the next check of the processes
    next_blink = time.monotonic() + HEARTBEAT_PERIOD_S # time of the next dark blink
    try:
        while True:
            now = time.monotonic()
            if now >= next_check:
                missing = find_missing_processes(read_process_cmdlines())
                ok = not missing
                # Only act (and print) on a state change, so the log stays quiet.
                if ok != previous_ok:
                    if ok:
                        print("all watched processes present - LED green")
                    else:
                        print("missing: " + ", ".join(missing) + " - LED red")
                    sys.stdout.flush()  # stay useful when output is redirected
                    led.set(*(COLOR_GREEN if ok else COLOR_RED))
                    if ok:
                        next_blink = now + HEARTBEAT_PERIOD_S
                    previous_ok = ok
                next_check = now + CHECK_INTERVAL_S
            if ok and now >= next_blink:
                # Liveness pulse: emitted by THIS loop, so if the loop ever
                # wedges (time.sleep, /proc hang), the dips simply stop and
                # the LED goes solid green - the "stuck" signal.
                led.set(0, 0, 0)
                time.sleep(HEARTBEAT_DIP_S)
                led.set(*COLOR_GREEN)
                next_blink = time.monotonic() + HEARTBEAT_PERIOD_S
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        led.close()


if __name__ == "__main__":
    main()
