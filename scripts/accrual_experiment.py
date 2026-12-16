"""Run the registered five-versus-six-factor historical comparison."""
import argparse
import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.accrual_experiment import run
from quant_core.config import load_settings


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parse_command(parser)
    print(run(load_settings(), lambda message: print(message, flush=True)), flush=True)
