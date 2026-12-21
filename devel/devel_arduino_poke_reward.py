"""
Test the poke-port wiring on an Arduino Due running StandardFirmata.

When a port is poked (PokeN in config.DIGITAL_INPUT_PINS), its LED (LEDN)
turns on and its valve (ValveN) opens; both turn off when the poke ends.
Every poke and withdrawal is printed, so you can check that each physical
port drives the LED and valve you expect.

Ports and outputs are paired by the number at the end of their names. The
input pins' internal pull-up resistors are always enabled. A poke reads HIGH,
or LOW if config.ARDUINO_INPUTS_INVERTED is True.

Usage:
    python devel/devel_arduino_poke_reward.py              # LED and valve while poked
    python devel/devel_arduino_poke_reward.py --no-valve   # LEDs only, no water
Press Ctrl+C to stop.
"""

import argparse
import re
import threading
import time
from pyfirmata2 import ArduinoDue  # Plain `Arduino` only knows Uno pins 0-13
from phonotaxis import config

parser = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('--no-valve', action='store_true',
                    help='Only turn on the LEDs; keep the valves closed')
args = parser.parse_args()

INVERTED = config.ARDUINO_INPUTS_INVERTED

# Pair each PokeN with LEDN and ValveN
ports = {}  # poke name -> (number, input pin, LED name or None, valve name or None)
for poke_name, pin_number in config.DIGITAL_INPUT_PINS.items():
    match = re.search(r'(\d+)$', poke_name)
    if not match:
        print(f'Skipping {poke_name}: no number at the end of its name')
        continue
    num = match.group(1)
    led = f'LED{num}' if f'LED{num}' in config.OUTPUT_PINS else None
    valve = f'Valve{num}' if f'Valve{num}' in config.OUTPUT_PINS else None
    if not (led and valve):
        print(f'Warning: {poke_name} has no ' +
              ' or '.join(n for n, v in ((f'LED{num}', led), (f'Valve{num}', valve)) if not v) +
              ' in config.OUTPUT_PINS')
    ports[poke_name] = (num, pin_number, led, valve)

print(f'Connecting to Arduino Due on port {config.ARDUINO_PORT} ...')
board = ArduinoDue(config.ARDUINO_PORT)

# Callbacks run on pyfirmata2's sampling thread and the cleanup on the main
# thread, so serialize writes to the board.
write_lock = threading.Lock()
outputs = {}
poked = {}  # poke name -> last known state (None until the first report)


def set_output(name, value):
    with write_lock:
        outputs[name].write(1 if value else 0)


def make_callback(poke_name):
    num, pin_number, led, valve = ports[poke_name]
    if args.no_valve:
        valve = None
    targets = [name for name in (led, valve) if name]
    targets_str = ' + '.join(targets) or 'no outputs'

    def callback(value):
        # pyfirmata2 calls this whenever any pin on the same 8-pin port
        # changes, so act only when this pin's own state changes.
        is_poked = (not value) if INVERTED else bool(value)
        previous = poked[poke_name]
        poked[poke_name] = is_poked
        if previous is None:
            if is_poked:
                print(f'{poke_name} (D{pin_number}) is already poked/blocked at startup')
            return
        if is_poked == previous:
            return

        stamp = time.strftime('%H:%M:%S')
        action = 'POKE  ->' if is_poked else 'out   ->'
        state = 'on/open' if is_poked else 'off/closed'
        print(f'[{stamp}] {poke_name} (D{pin_number}) {action} {targets_str} {state}')
        for name in targets:
            set_output(name, is_poked)

    return callback


try:
    # Set up outputs first, all off
    for name in sorted({n for _, _, led, valve in ports.values() for n in (led, valve) if n}):
        outputs[name] = board.get_pin(f'd:{config.OUTPUT_PINS[name]}:o')
        set_output(name, False)

    # Set up inputs
    mode = 'u'#if INVERTED else 'i'  # 'u' = input with internal pull-up
    board.samplingOn(config.ARDUINO_SAMPLING_INTERVAL)
    for poke_name, (num, pin_number, led, valve) in ports.items():
        poked[poke_name] = None
        pin = board.get_pin(f'd:{pin_number}:{mode}')
        pin.register_callback(make_callback(poke_name))
        pin.enable_reporting()
        print(f'{poke_name} (D{pin_number}) -> {led} (D{config.OUTPUT_PINS.get(led)}), '
              f'{valve} (D{config.OUTPUT_PINS.get(valve)})')

    print('\nValves disabled' if args.no_valve else '\nValves open while a port is poked')
    print('Poke the ports to test them. Press Ctrl+C to stop.\n')
    while True:
        time.sleep(0.1)
except KeyboardInterrupt:
    print('\nStopping...')
finally:
    for name in outputs:
        try:
            set_output(name, False)
        except Exception as e:
            print(f'Could not turn off {name}: {e}')
    print('All outputs off.')
    board.exit()
