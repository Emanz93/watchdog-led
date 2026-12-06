# watchdog-led

Watchdog status LED for the Pine A64(+) Pi-2 GPIO header: it watches a list
of processes **and** probes the local DNS resolver, and drives an RGB LED so
you can see at a glance (and from across the room) whether the box is healthy.

## LED states

| Colour | Meaning |
|---|---|
| yellow (short, at startup) | booting, first check not done yet |
| **green, with a short dark dip every 5 s** | all watched processes running **and** DNS resolving |
| red | a watched process is missing **or** the DNS probe fails |
| solid green for > 5 s (no dips) | the watchdog loop itself is stuck |

The dark dip every 5 s is a liveness pulse emitted by the main loop itself.
If the loop ever wedges (a hung `/proc` read, a blocked sleep), the dips
simply stop — a green LED that has gone quiet for more than one blink period
means the watchdog is dead, not that everything is fine. Red stays solid, so
a real failure is always unmistakable.

## How it checks

- **Processes**: scans `/proc/*/cmdline` every 2 s and matches watched names
  as substrings of the full command line (`pgrep -f` style, AND-ed: all names
  must be present). The script's own process is skipped.
- **DNS**: every 5 s it resolves `google.com` through the resolver at
  `127.0.0.1` (the Pi-hole) using dnspython. Any DNS failure (timeout,
  SERVFAIL, NXDOMAIN, refused) counts; **3 consecutive** failures turn the
  LED red, so a single lost UDP packet doesn't flap the status.
- **Heartbeat blink**: emitted by the main loop, so it doubles as a
  watchdog-for-the-watchdog (see LED states above).

## Configuration

All knobs are constants at the top of `watchdog-led.py`:

| Constant | Default | Purpose |
|---|---|---|
| `WATCHED_PROCESSES` | `["sshd", "pihole-FTL"]` | names to watch; ALL must run for green |
| `CHECK_INTERVAL_S` | `2.0` | seconds between process scans |
| `LED_BRIGHTNESS` | `10.0` | global brightness, 0–100 % |
| `HEARTBEAT_PERIOD_S` | `5.0` | one dark dip every N seconds while green |
| `HEARTBEAT_DIP_S` | `0.1` | length of the dark dip |
| `DNS_SERVER` | `127.0.0.1` | resolver to probe |
| `DNS_TEST_NAME` | `google.com` | name resolved through `DNS_SERVER` |
| `DNS_PROBE_INTERVAL_S` | `5.0` | seconds between DNS probes |
| `DNS_FAILS_FOR_RED` | `3` | consecutive failed probes before red (1 = instant) |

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
    missing: pihole-FTL; DNS probe failed (x3) - LED red