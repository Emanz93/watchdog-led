#!/usr/bin/env python3

"""
Watchdog status LED for the Pine A64(+) Pi-2 GPIO header: it watches a list
of processes and probes the local DNS resolver, and drives an RGB LED so
you can see at a glance (and from across the room) whether the box is healthy.
"""

import os
import sys
import threading
import time
import math
import signal

import dns.exception
import dns.resolver

import gpiod
from gpiod.line import Direction, Value

# --------------------------------------------------------------- settings ---

WATCHED_PROCESSES = [
    "sshd",
    "pihole-FTL",
    # add or remove names here; ALL of them must be running for green
]

CRITICAL_PROCESSES = ["pihole-FTL"]
# names in WATCHED_PROCESSES but not here are "minor" (e.g. sshd):
# critical missing -> RED fast blink; minor missing -> YELLOW / WHITE

BLINK_HZ = 3.0               # fast blink frequency, 50 % duty
PULSE_PERIOD_S = 5.0         # blue breathing period

CHECK_INTERVAL_S = 2.0      # seconds between process checks
LED_BRIGHTNESS = 10.0       # nominal brightness, 0-100 % (green, startup)
ALARM_BRIGHTNESS = 40.0     # brightness of the non-nominal states

HEARTBEAT_PERIOD_S = 5.0    # one dark blink every N seconds
HEARTBEAT_DIP_S = 0.1       # dark dip duration (steady states only)

CHIP = "/dev/gpiochip0"     # A64 main GPIO controller (PA-PG banks)
LINE_RED = 73               # PC9  = Pi-2 pin 35
LINE_GREEN = 70             # PC6  = Pi-2 pin 36
LINE_BLUE = 74              # PC10 = Pi-2 pin 38
ACTIVE_LOW = False          # True for a common-anode LED

# Software PWM: PWM_HZ * PWM_STEPS = number of sleeps per seconds.
PWM_HZ = 50                # software PWM frequency, in Hz
PWM_STEPS = 16              # duty-cycle resolution (steps per period); if the
                            # LED flickers under load on the A64, drop this
                            # (e.g. to 25) for a more relaxed loop

LINES = (LINE_RED, LINE_GREEN, LINE_BLUE)

COLOR_GREEN = (0, 255, 0)
COLOR_RED = (255, 0, 0)
COLOR_YELLOW = (255, 255, 0)
COLOR_BLUE = (0, 0, 255)
COLOR_WHITE = (255, 255, 255)
COLOR_CYAN = (0, 255, 255)

# Triage states, evaluated in this priority order each tick.
STATE_STARTUP = "startup"   # cyan steady,  until the first completed check
STATE_GREEN = "green"       # steady + liveness dip,  all healthy
STATE_YELLOW = "yellow"     # steady + liveness dip,  minor process missing
STATE_BLUE = "blue"         # slow pulse,  DNS down only
STATE_RED = "red"           # fast blink,  critical process missing
STATE_WHITE = "white"       # fast blink,  minor process missing AND DNS down

# state -> (colour, pattern, brightness)
STATES = {
    STATE_STARTUP: (COLOR_CYAN, "steady", LED_BRIGHTNESS),
    STATE_GREEN: (COLOR_GREEN, "heartbeat", LED_BRIGHTNESS),
    STATE_YELLOW: (COLOR_YELLOW, "heartbeat", ALARM_BRIGHTNESS),
    STATE_BLUE: (COLOR_BLUE, "pulse", ALARM_BRIGHTNESS),
    STATE_RED: (COLOR_RED, "blink", ALARM_BRIGHTNESS),
    STATE_WHITE: (COLOR_WHITE, "blink", ALARM_BRIGHTNESS),
}

# DNS Probes config
DNS_SERVER = "127.0.0.1"     # resolver to probe
DNS_TEST_NAME = "google.com" # name to resolve through it
DNS_PROBE_INTERVAL_S = 5.0   # seconds between DNS probes
MAX_DNS_FAILS = 3            # consecutive failed probes before red (1 = instant)

_DNS = dns.resolver.Resolver(configure=False)
_DNS.nameservers = [DNS_SERVER]   # the Pi-hole itself
_DNS.timeout = 1.0                # per attempt
_DNS.lifetime = 1.5               # total budget

class Led:
    """Drives the three color lines via a single libgpiod 2.x request.

    Color/brightness changes only update the target duty cycles; a
    background thread renders them as software PWM on the GPIO lines.
    """

    def __init__(self, brightness=100.0, default=(0, 0, 0)):
        """Requests the three GPIO lines as outputs and starts the PWM thread.

        Parameters:
            brightness - global brightness, 0-100 % (default: 100)

        Returns: nothing. After this call the LED shows default and the background PWM thread is running.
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


def check_dns():
    """True only if DNS_SERVER returns a real answer for DNS_TEST_NAME.

    Parameters: none.

    Returns: True if the local resolver answered the A query; False on any
             DNS failure (timeout, SERVFAIL, NXDOMAIN, refused) or socket
             error. One call is capped by _DNS.lifetime, so it can never
             wedge the main loop.
    """
    try:
        _DNS.resolve(DNS_TEST_NAME, "A")
        return True
    except (dns.exception.DNSException, OSError):
        return False


def classify(critical_missing, minor_missing, dns_down, startup):
    """Picks the triage state from the current check results.

    Parameters:
        critical_missing - watched names from CRITICAL_PROCESSES not running
        minor_missing    - remaining watched names not running
        dns_down         - True while the DNS probe is failing
        startup          - True until the first process check has completed

    Returns: one of the STATE_* constants, in priority order: startup,
             critical missing (red), minor missing + DNS down (white),
             DNS down only (blue), minor missing only (yellow), healthy
             (green). A dead critical process already implies DNS failure,
             so blue is never shown on top of red - the journal line
             carries the details.
    """
    if startup:
        return STATE_STARTUP
    if critical_missing:
        return STATE_RED
    if minor_missing and dns_down:
        return STATE_WHITE
    if dns_down:
        return STATE_BLUE
    if minor_missing:
        return STATE_YELLOW
    return STATE_GREEN


def compute_pattern(state, now):
    """ Computesthe RGB and brightess of the give triage state and monotonic time.

    Parameters:
        state - one of the STATE_* constants
        now   - current time.monotonic(); every pattern derives from it,
                so all rhythms are drift-free and a wedged loop freezes
                the pattern (solid colour = stuck watchdog)

    Returns: 
      rgb: tuple. RGB color.
      brightness: float. 
    """
    color, pattern, brightness = STATES[state]
    if pattern == "pulse":
        # Slow sine breathing from 0 to full brightness, phase-locked to now.
        scale = (1.0 - math.cos(2.0 * math.pi * now / PULSE_PERIOD_S)) / 2.0
        rgb = tuple(int(c * scale) for c in color)
    elif pattern == "blink":
        # Fast square wave, 50 % duty; derived from now, so no drift.
        if (now * BLINK_HZ) % 1.0 < 0.5:
            rgb = color
        else:
            rgb = (0, 0, 0)
    elif pattern == "heartbeat":
        # Steady colour plus the liveness dark dip.
        if now % HEARTBEAT_PERIOD_S < HEARTBEAT_DIP_S:
            rgb = (0, 0, 0)
        else:
            rgb = color
    else:  # "steady": constant colour (startup only)
        rgb = color
        
    return rgb, brightness 



    
    
def main():
    """Runs the watchdog loop: green while processes and DNS are healthy.

       Parameters: none (the script takes no command line arguments).
    
       Returns: nothing. Schedules the process check every CHECK_INTERVAL_S
          and the DNS probe every DNS_PROBE_INTERVAL_S, classifies the
          triage state (see classify()) and renders its pattern every
          tick; a line is printed on every state change. Patterns are
          derived from time.monotonic(), so a wedged loop freezes the
          rhythm - a solid colour means the watchdog is stuck. Ctrl-C
          stops it; the LED is switched off and the GPIO lines released
          before exit.
    """
    if not WATCHED_PROCESSES:
        raise SystemExit("WATCHED_PROCESSES is empty - refusing to run: "
                     "the LED would report green with nothing watched")
    led = Led(LED_BRIGHTNESS, COLOR_CYAN)  # startup colour until first check
    previous_signature = None
    checked = False          # True after the first completed process check
    critical_missing = []
    minor_missing = []
    dns_ok = True            # optimistic until the first probe reports
    dns_fails = 0
    next_check = time.monotonic() # time of the next check of the processes
    next_dns = time.monotonic()   # time of the next DNS probe
    last_rgb = None
    last_brightness = None
    
    def handle_sigterm(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, handle_sigterm)
    
    try:
        stop_requested = False # used to stop in case of SIGTERM (kill -TERM <pid>)
        while not stop_requested:
            now = time.monotonic()
            
            # 1) PROCESSES CHECK
            if now >= next_check:
                missing = find_missing_processes(read_process_cmdlines())
                critical_missing = [n for n in missing if n in CRITICAL_PROCESSES]
                minor_missing = [n for n in missing if n not in CRITICAL_PROCESSES]
                checked = True
                next_check = now + CHECK_INTERVAL_S
            
            # 2) DNS CHECK
            if now >= next_dns:
                if check_dns():
                    dns_ok = True
                    dns_fails = 0
                else:
                    dns_fails += 1
                    if dns_fails >= MAX_DNS_FAILS:
                        dns_ok = False
                next_dns = now + DNS_PROBE_INTERVAL_S
            
            # 3) TRIAGE: classify, journal on change, render this tick
            state = classify(critical_missing, minor_missing,
                             not dns_ok, not checked)
            signature = (state, tuple(critical_missing), tuple(minor_missing),
                         dns_ok)
            # Print on a state change or any change in the underlying facts,
            # so the journal keeps the details (e.g. the x3 probe threshold).
            if signature != previous_signature:
                if state == STATE_GREEN:
                    print("all watched processes present, DNS resolves - LED green")
                elif state == STATE_STARTUP:
                    print("waiting for the first check - LED cyan")
                else:
                    reasons = []
                    if critical_missing:
                        reasons.append("CRITICAL missing: " + ", ".join(critical_missing))
                    if minor_missing:
                        reasons.append("minor missing: " + ", ".join(minor_missing))
                    if not dns_ok:
                        reasons.append("DNS probe failed (x" + str(dns_fails) + ")")
                    print("; ".join(reasons) + " - LED " + state)
                sys.stdout.flush()  # stay useful when output is redirected
                previous_signature = signature
            
            target_rgb, target_brightness = compute_pattern(state, now)
            if target_brightness != last_brightness:
                led.set_brightness(target_brightness)
                last_brightness = target_brightness
            if target_rgb != last_rgb:
                led.set(*target_rgb)
                last_rgb = target_rgb
            
            if not stop_requested:
              time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        led.close()


if __name__ == "__main__":
    main()
