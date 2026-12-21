"""
Turn on an LED (or any digital output) on an Arduino Due running StandardFirmata.

The output name is looked up in config.OUTPUT_PINS and the serial port is
config.ARDUINO_PORT. The output stays on until you press Enter.

Usage:
    python devel/devel_arduino_led.py            # LED6
    python devel/devel_arduino_led.py LED3       # any name in config.OUTPUT_PINS
    python devel/devel_arduino_led.py --blink 5  # blink 5 times instead
"""

import argparse
import time
from pyfirmata2 import ArduinoDue  # Plain `Arduino` only knows Uno pins 0-13
from phonotaxis import config

parser = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('output', nargs='?', default='LED6',
                    help=f"Output name, one of: {', '.join(config.OUTPUT_PINS)}")
parser.add_argument('--blink', type=int, metavar='N',
                    help='Blink N times (0.5 s on, 0.5 s off) instead of staying on')
args = parser.parse_args()

if args.output not in config.OUTPUT_PINS:
    parser.error(f"'{args.output}' is not in config.OUTPUT_PINS: {list(config.OUTPUT_PINS)}")
pin_number = config.OUTPUT_PINS[args.output]

print(f'Connecting to Arduino Due on port {config.ARDUINO_PORT} ...')
board = ArduinoDue(config.ARDUINO_PORT)
try:
    pin = board.get_pin(f'd:{pin_number}:o')
    if args.blink:
        for ind in range(args.blink):
            print(f'{args.output} (D{pin_number}) ON  [{ind + 1}/{args.blink}]')
            pin.write(1)
            time.sleep(0.5)
            pin.write(0)
            time.sleep(0.5)
    else:
        pin.write(1)
        input(f'{args.output} (D{pin_number}) is ON. Press Enter to turn it off and exit.')
finally:
    try:
        pin.write(0)
    except NameError:
        pass  # get_pin failed, nothing was turned on
    print(f'{args.output} (D{pin_number}) OFF')
    board.exit()
