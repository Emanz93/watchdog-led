#!/usr/bin/env python3

"""
Watchdog status LED for the Pine A64(+) Pi-2 GPIO header: it watches a list
of processes and probes the local DNS resolver, and drives an RGB LED so
you can see at a glance (and from across the room) whether the box is healthy.
green = processes running and DNS resolving
red = either failing
dark dip every 5 s = watchdog alive
"""

import os
import sys
import threading
import time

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
CHECK_INTERVAL_S = 2.0      # seconds between process checks
LED_BRIGHTNESS = 10.0       # global brightness, 0-100 %

HEARTBEAT_PERIOD_S = 5.0    # one dark blink every N seconds
HEARTBEAT_DIP_S = 0.1        # dark blink duration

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


def dark_blink(led, color):
    """Performs one liveness pulse: a short dark dip, then back to color.

    Parameters:
        led - the Led instance driving the GPIO lines
        color - (r, g, b) tuple the LED should show after the dip; pass
                the colour currently on the LED

    Returns: nothing. The pulse is emitted by the main loop, so if that
             loop ever wedges (time.sleep, /proc hang), the dips stop and
             the LED sits solid - the "stuck" signal, whatever the colour.
    """
    led.set(0, 0, 0)
    time.sleep(HEARTBEAT_DIP_S)
    led.set(*color)


def main():
    """Runs the watchdog loop: green while processes and DNS are healthy.

       Parameters: none (the script takes no command line arguments).
    
       Returns: nothing. Schedules the process check every CHECK_INTERVAL_S
              and the DNS probe every DNS_PROBE_INTERVAL_S; both must pass
              for the LED to be green, either failing turns it red, and a
              line is printed only on state changes. Emits one dark_blink()
              pulse every HEARTBEAT_PERIOD_S in whatever colour is showing,
              so a LED gone solid for more than one blink period means the
              loop itself is stuck. Ctrl-C stops it; the LED is switched
              off and the GPIO lines released before exit.
    """
    led = Led(LED_BRIGHTNESS, COLOR_YELLOW)
    current_color = COLOR_YELLOW   # Led startup colour
    # None = no check done yet, so the first pass always reports a state.
    previous_ok = None
    proc_ok = False
    dns_ok = True
    dns_fails = 0
    missing = []
    next_check = time.monotonic() # time of the next check of the processes
    next_dns = time.monotonic()   # time of the next DNS probe
    next_blink = time.monotonic() + HEARTBEAT_PERIOD_S # time of the next dark blink
    try:
        while True:
            now = time.monotonic()
            
            # 1) PROCESSES CHECK
            if now >= next_check:
                missing = find_missing_processes(read_process_cmdlines())
                proc_ok = not missing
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
            
            ok = proc_ok and dns_ok # ANDing the results of the checks
                
            # Only act (and print) on a state change, so the log stays quiet.
            if ok != previous_ok:
                if ok:
                    print("all watched processes present, DNS resolves - LED green")
                else:
                    reasons = []
                    if not proc_ok:
                        reasons.append("missing: " + ", ".join(missing))
                    if not dns_ok:
                        reasons.append("DNS probe failed (x" + str(dns_fails) + ")")
                    print("; ".join(reasons) + " - LED red")
                    
                sys.stdout.flush()  # stay useful when output is redirected
                if ok:
                    led.set(*COLOR_GREEN)
                    current_color = COLOR_GREEN
                else: 
                    led.set(*COLOR_RED)
                    current_color = COLOR_RED
                previous_ok = ok
            
            # 3) DARK BLINK liveness pulse
            if now >= next_blink:
                dark_blink(led, current_color)
                next_blink = time.monotonic() + HEARTBEAT_PERIOD_S
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        led.close()


if __name__ == "__main__":
    main()
