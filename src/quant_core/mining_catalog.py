"""Find immutable admission versions inside the configured mining publication namespace."""
from .factor_mining import release
from .infra.artifacts import file_reference


def versions(settings):
    current,_=release(settings)
    pins=[current] if current else []
    for path in sorted((settings.reports/'factor_mining_v1').glob('*/release.json'),key=lambda p:p.stat().st_mtime,reverse=True):
        ref=file_reference(settings,path)
        if ref not in pins:
            pins.append(ref)
    return pins


def containing(settings,factors,preferred=None):
    need=set(factors)
    pin,rec=release(settings,preferred)
    if need<=set(rec.get('admitted',[])):
        return pin,rec
    if not preferred:
        for other in versions(settings):
            if other!=pin:
                _,older=release(settings,other)
                if need<=set(older['admitted']):
                    return other,older
    raise ValueError('所选因子缺少同一版本的双门槛与去重证据')
