"""Run the registered single-factor screen on the local frozen market release."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.single_gate_study import run


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new directory for research outputs')
    run(load_settings(), parse_command(parser).output)
