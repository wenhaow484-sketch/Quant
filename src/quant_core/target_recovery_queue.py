from .annual_recovery_queue import RELEASE as ANNUAL
from .config import PROJECT_ROOT
from .ml_complete_queue import read
from .profit_pilot import RELEASE as PILOT, baseline

RELEASE = PROJECT_ROOT / 'config/target_recovery_release_v1.json'


def parent_months(reader):
    _, base = baseline(reader)
    pilot, annual = read(PILOT), read(ANNUAL)
    pilot_months = reader.json(reader.json(pilot['panel'])['outputs']['months'])
    annual_months = reader.json(reader.json(annual['panel'])['outputs']['months'])
    quality = reader.json(annual['quality'])
    if quality['dependencies']['panel'] != annual['panel'] or set(base) != set(annual_months) or set(base) != set(pilot_months):
        raise ValueError('Annual recovery parent versions differ')
    return {m: (ref, pilot_months[m], annual_months[m]) for m, ref in base.items()}
