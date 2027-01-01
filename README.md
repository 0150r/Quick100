# Quick 100

A small control window for the Icom IC-9700, using CI-V over the network. Useful for quickly setting up to do data modes on QO-100.

## Setup

Needs Python 3.8+ with Tk

- macOS: `brew install python-tk@3.13` (Apple's own `/usr/bin/python3` may crash with Tk)
- Windows: the python.org installer includes Tk
- Debian/Ubuntu: `sudo apt install python3-tk`

On the radio, under SET > Network: turn Network Control on, leave the control
port at 50001, and set a Network User ID and password. Restart the radio if you
changed the network settings.

## Run

    python3 quick100.py

## Notes

- Quick Data sets Main to 144.040 MHz and Sub to 432.540 MHz, both USB-D FIL1
  with Noise Reduction off, and DATA MOD to MIC,USB. The values are at the top of `icom9700.py`.
- Reading or tuning the band that is not selected briefly selects it, because
  the radio's direct-access commands only cover Main.
- Once a second the app reads the selected band only. Use Refresh if the other
  one changed on the radio, for example while tracking in satellite mode.
- Settings, including the frequency step, are kept in `.quick100.json` next to
  the Python files. The password is stored there, as plain text, only if you
  tick the save box.

## Test

    python3 -m unittest

This uses a simulated radio, so no hardware is needed.
