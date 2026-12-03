# watchdog-led

Process watchdog LED for the Pine A64(+) Pi-2 GPIO header.

Watches a fixed list of process names (WATCHED_PROCESSES below) and drives
the RGB LED as a status light:

    green  = every watched process is running
    red    = at least one watched process is missing

Note: a solid colour for >5 s means the watchdog loop is stuck)
Process matching works like pgrep -f: each watched name is searched as a
substring of the full command line of every running process, so entries
like "myapp.py" or "/opt/myapp/server" both work. Matching is AND-ed:
all names must be found for the LED to be green.

Wiring (common-cathode LED, resistors between GPIO pin and LED anode):
    Pi-2 pin 35 (PC9)  -- 220-330 ohm -- RED anode
    Pi-2 pin 36 (PC6)  -- 220-330 ohm -- GREEN anode
    Pi-2 pin 38 (PC10) -- 220-330 ohm -- BLUE anode
    Pi-2 pin 39 (GND)  -- common cathode (longest leg)

For a common-ANODE LED, wire the common leg to Pi-2 pin 1 (3.3V) instead
of GND and set ACTIVE_LOW = True below.

Requires:  sudo apt install python3-libgpiod
Permissions: run with sudo, or add yourself to the gpio group:
    sudo usermod -aG gpio $USER   (log out/in afterwards)

Usage:
    python3 process_watchdog_led.py
(Ctrl-C to stop)
