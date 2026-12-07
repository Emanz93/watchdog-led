# watchdog-led

Watchdog status LED for the Pine A64(+) Pi-2 GPIO header: it watches a list
of processes **and** probes the local DNS resolver, and drives an RGB LED
whose colour tells you *what* broke and whose rhythm tells you *how bad*
it is — readable from across the room, no screen needed.

## LED states

Evaluated in this priority order on every tick:

| Colour / pattern | Meaning |
|---|---|
| cyan, steady (startup only) | booting, first check not done yet |
| **green, steady + dark dip every 5 s** | all watched processes running and DNS resolving |
| yellow, steady + dark dip every 5 s | a **minor** watched process is missing (e.g. `sshd`) |
| blue, slow pulse (5 s breathing) | all processes up, but the DNS probe is failing |
| red, fast blink (3 Hz) | a **critical** process is down (e.g. `pihole-FTL`) — its DNS failure is implied, not shown separately |
| white, fast blink (3 Hz) | a minor process is missing **and** DNS is down |

Critical vs. minor is decided by `CRITICAL_PROCESSES`: any name in
`WATCHED_PROCESSES` that is not listed there is minor.

## Reading the rhythm

- The **dark dip every 5 s** on the steady states (green, yellow) is the
  liveness pulse: it is emitted by the main loop itself, so if the loop ever
  wedges (a hung `/proc` read, a blocked sleep), the dip stops.
- The blink and pulse states produce their own rhythm from the same loop, so
  they need no extra dip.
- Therefore: **a solid colour of any kind for more than one pattern period
  means the watchdog loop itself is stuck** — the light never sits still
  while the watchdog is alive.
- The LED says the *class* of failure; the journal line (one per state
  change) says the *details*: which processes are missing and how many
  consecutive DNS probes have failed.

## How it checks

- **Processes**: scans `/proc/*/cmdline` every 2 s and matches watched names
  as substrings of the full command line (`pgrep -f` style). The script's
  own process is skipped. Names in `CRITICAL_PROCESSES` escalate the state
  (see LED states).
- **DNS**: every 5 s it resolves `google.com` through the resolver at
  `127.0.0.1` (the Pi-hole) using dnspython. Any DNS failure (timeout,
  SERVFAIL, NXDOMAIN, refused) counts; **3 consecutive** failures mark DNS
  as down, so a single lost UDP packet doesn't flap the status.
- **Patterns**: all rhythms are derived from `time.monotonic()` in the main
  tick loop — drift-free, and frozen patterns expose a wedged watchdog.

## Configuration

All knobs are constants at the top of `watchdog-led.py`:

| Constant | Default | Purpose |
|---|---|---|
| `WATCHED_PROCESSES` | `["sshd", "pihole-FTL"]` | names to watch; all must run for green |
| `CRITICAL_PROCESSES` | `["pihole-FTL"]` | subset whose absence means RED fast blink; the rest are minor |
| `CHECK_INTERVAL_S` | `2.0` | seconds between process scans |
| `LED_BRIGHTNESS` | `10.0` | nominal brightness, 0–100 % (green, startup) |
| `ALARM_BRIGHTNESS` | `40.0` | brightness of the non-nominal states (yellow/blue/red/white) |
| `HEARTBEAT_PERIOD_S` | `5.0` | liveness dark dip every N seconds (steady states only) |
| `HEARTBEAT_DIP_S` | `0.1` | length of the dark dip |
| `DNS_SERVER` | `127.0.0.1` | resolver to probe |
| `DNS_TEST_NAME` | `google.com` | name resolved through `DNS_SERVER` |
| `DNS_PROBE_INTERVAL_S` | `5.0` | seconds between DNS probes |
| `MAX_DNS_FAILS` | `3` | consecutive failed probes before DNS counts as down |
| `BLINK_HZ` | `3.0` | fast blink frequency, 50 % duty |
| `PULSE_PERIOD_S` | `5.0` | period of the blue breathing pulse |

Set `DNS_TEST_NAME = "pi.hole"` to test only that the Pi-hole itself answers,
instead of the full resolution chain (Pi-hole + upstream).

## Wiring

Common-cathode LED, resistors between GPIO pin and LED anode:

    Pi-2 pin 35 (PC9)  -- 220-330 ohm -- RED anode
    Pi-2 pin 36 (PC6)  -- 220-330 ohm -- GREEN anode
    Pi-2 pin 38 (PC10) -- 220-330 ohm -- BLUE anode
    Pi-2 pin 39 (GND)  -- common cathode (longest leg)

For a common-**anode** LED, wire the common leg to Pi-2 pin 1 (3.3 V)
instead of GND and set `ACTIVE_LOW = True` in the script.

## Requirements

    sudo apt install python3-libgpiod python3-dnspython

Permissions: run with sudo, or add yourself to the gpio group:

    sudo usermod -aG gpio $USER   (log out/in afterwards)

## Usage

    python3 watchdog-led.py

(Ctrl-C to stop; the LED is switched off and the GPIO lines released.)

Each state change prints one line to stdout, so it stays useful when the
output is redirected to a file or the journal:

    all watched processes present, DNS resolves - LED green
    minor missing: sshd - LED yellow
    DNS probe failed (x3) - LED blue
    CRITICAL missing: pihole-FTL - LED red
    minor missing: sshd; DNS probe failed (x3) - LED white
