"""Runs in the device's container: lean-c-iot-client's simulated modem (its tests/system/modem.py), and what happens to it while the
device, started for the second time, waits for its registration's answer. For tests/health.py."""

import sys
import time
from pathlib import Path

sys.path.append("/client")
from modem import Modem  # noqa: E402

with Modem(Path("/tmp/modem")) as modem:
    log = Path("/out/device.log")
    while not log.exists() or "DEMO-0001 ended with 3" not in log.read_text():
        time.sleep(0.1)
    time.sleep(3)                       # it starts again a second after that
    modem.settle()

    def comes(cell=0x0100):
        modem.register(cell)
        modem.open_data()
        modem.settle()

    comes()
    modem.lose(refused=15)              # the network lets it go, and says why it doesn't take it back
    modem.settle()
    comes(0x0200)
    modem.end_data()                    # the operator ends the data connection
    time.sleep(1.2)
    modem.open_data()
    modem.settle()
    modem.restart()                     # it crashes
    comes(0x0200)
    print("modem: done", flush=True)
    while True:
        time.sleep(60)
