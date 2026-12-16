"""Run the offline factor consumer independently of the download worker."""
import json
import os
import subprocess
import sys
import time

from .config import PROJECT_ROOT
from .early_warmup import warmup_path, warmup_seam_path
from .infra.artifacts import utc_now
from .locking import exclusive_file_lock
from .market_factor_store import KIND, current_market
from .infra.publication import update_pointer
from .market_factor_sources import seam_index_path


def command(action):
    return [sys.executable,'-X','utf8','-B',str(PROJECT_ROOT/'scripts/market_factor_history.py'),action,'--write']


def environment(settings):
    return {**os.environ,'QUANT_DATA_ROOT':str(settings.data_root),'QUANT_CONFIG':str(settings.config_path)}


def start_follow(settings):
    root = settings.reports/KIND
    root.mkdir(parents=True,exist_ok=True)
    with exclusive_file_lock(root/'launcher.lock',timeout=5):
        # Check the OS lock, which automatically releases after a crash.
        try:
            with exclusive_file_lock(root/'follow.lock'):
                pass
        except RuntimeError as exc:
            if str(exc)!='另一个写入进程持有此锁':
                raise
            return {'state':'running'}
        logs = root/'runs'
        logs.mkdir(exist_ok=True)
        log = logs/(utc_now().replace(':','-')+'.log')
        with log.open('xb') as output:
            process = subprocess.Popen(command('follow'),cwd=PROJECT_ROOT,env=environment(settings),
                stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return {'state':'started','pid':process.pid,'log':str(log)}


def follow(settings, *, standby=False):
    root = settings.reports/KIND
    # A Task Scheduler worker can take ownership when the original local
    # follower exits. Its wait never holds the market writer's lock.
    from contextlib import ExitStack
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(exclusive_file_lock(root/'follow.lock',timeout=5 if standby else 0))
                break
            except RuntimeError as exc:
                if not standby or str(exc)!='另一个写入进程持有此锁':
                    raise
                time.sleep(5)
        previous = None
        while True:
            try:
                # An upgraded checkout executes fresh calculation code for every new
                # checkpoint. Holding this separate lock never delays the history writer.
                from .early_history_live import live_path
                from .infra.publication import PublicationReader
                reader = PublicationReader(settings)
                pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
                pointer = live_path(settings,reader.json(pins['plan']))
                # A completed bridge may arrive without a new month or label.
                pointers = (pointer,seam_index_path(settings),warmup_path(settings),warmup_seam_path(settings))
                signature = tuple(p.read_bytes() if p.is_file() else b'' for p in pointers)
                if signature!=previous:
                    result = subprocess.run(command('sync') + ['--source-updates-only'],cwd=PROJECT_ROOT,env=environment(settings),check=False)
                    if result.returncode:
                        raise RuntimeError('market_sync_exit_'+str(result.returncode))
                    ref,market = current_market(settings)
                    previous = signature
                    update_pointer(root/'follower_status.json',dict(at=utc_now(),pid=os.getpid(),state='waiting',release=ref))
                    if (set(market['months'])==set(market['periods']) and market['sources']['labels'] and
                            reader.json(market['sources']['labels'])['complete']):
                        update_pointer(root/'follower_status.json',dict(at=utc_now(),pid=os.getpid(),state='complete',release=ref))
                        return
            except (RuntimeError,OSError,ValueError) as exc:
                # Retain the last immutable release and retry the same request.
                previous = None
                update_pointer(root/'follower_status.json',dict(at=utc_now(),pid=os.getpid(),state='retry',
                                                               error=str(exc)[:300]))
            time.sleep(60)
