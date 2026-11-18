"""Run the registered five-versus-six-factor historical comparison."""
import _bootstrap
from quant_core.accrual_experiment import run
from quant_core.config import load_settings


if __name__ == '__main__':
    print(run(load_settings(), lambda message: print(message, flush=True)), flush=True)
