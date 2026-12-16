"""Bind pre-signal implementation corrections and restore registered Python sources."""
from hashlib import sha256
import importlib
import importlib.abc
import importlib.util
import json
from pathlib import Path
import sys
from uuid import uuid4

from .forward_campaign import opening
from .forward_finance_inputs import finance_root
from .lab_data import save_json
from .lab_implementation import capture_source, confirm_source
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .prediction_archive import actual_now, aware
from .infra.publication import PublicationReader


def release(settings, reader, registration, plan):
    path=finance_root(settings)/'execution_revision.json'
    if not path.exists():
        return None, plan['execution_policy'], plan['implementation']
    ref=file_reference(settings,path)
    revision=reader.json(ref)
    if (revision['registration']!=registration or not aware(plan['registered_at'])<=aware(revision['recorded_at'])
            <opening(plan['sessions'][0]['signal']) or revision['original_policy']!=plan['execution_policy']
            or {k:v for k,v in revision['policy'].items() if k!='source_hashes'}
            !={k:v for k,v in plan['execution_policy'].items() if k!='source_hashes'}):
        raise ValueError('invalid_shadow_execution_revision')
    return ref,revision['policy'],revision['implementation']


def certify(settings):
    """One pre-signal correction to the supplier's verified zero delisting-date convention."""
    from .forward_shadow import execution_policy, publish
    base=finance_root(settings)
    path=base/'execution_revision.json'
    reader=PublicationReader(settings)
    with exclusive_file_lock(base/'accounts'/'write.lock'):
        registration=file_reference(settings,base/'registration.json')
        plan=reader.json(registration)
        ref,old,_=release(settings,reader,registration,plan)
        if ref:
            return ref
        if old==execution_policy():
            return registration
        deadline=opening(plan['sessions'][0]['signal'])
        if aware(actual_now())>=deadline or any((base/'accounts').glob('????-??-??/*.json')):
            raise ValueError('shadow_correction_requires_unobserved_first_signal')
        folder=base/'src'/uuid4().hex[:12]
        folder.mkdir(parents=True,exist_ok=False)
        source=capture_source(folder)
        policy=execution_policy()
        confirm_source(source)
        stamp_changes={k for k in policy if k!='source_hashes' and policy[k]!=old.get(k)}
        if stamp_changes or set(policy)!=set(old):
            raise ValueError('execution_revision_would_change_account_policy')
        event=dict(kind='pre_signal_execution_correction_v1',registration=registration,
                   original_policy=old,policy=policy,implementation=save_json(settings,folder,'source',source),
                   reason='verified_supplier_zero_delisting_date_and_registered_source_replay')
        publish(path,event,deadline)
        return release(settings,reader,registration,plan)[0]


class _Snapshot(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Imports only verified Python bytes from the registered source inventory."""
    def __init__(self,reader,ref):
        self.reader=reader
        source=reader.json(ref)
        self.base=reader.file(ref).parent/source['snapshot']
        self.files=source['files_sha256']
        if sha256(json.dumps(self.files,sort_keys=True).encode()).hexdigest()!=source['source_bundle_sha256']:
            raise ValueError('registered_source_inventory_invalid')
        self.name='_quant_forward_'+ref['sha256']

    def find_spec(self,fullname,path=None,target=None):
        if fullname!=self.name and not fullname.startswith(self.name+'.'):
            return None
        suffix=fullname[len(self.name):].replace('.','/').lstrip('/')
        base = 'src/quant_core' + ('/' + suffix if suffix else '')
        package = base + '/__init__.py'
        rel = package if package in self.files else base + '.py'
        if rel not in self.files:
            raise ModuleNotFoundError(fullname)
        spec=importlib.util.spec_from_loader(fullname,self,is_package=rel == package)
        spec.loader_state=rel
        return spec

    def exec_module(self,module):
        rel=module.__spec__.loader_state
        path=self.base/rel
        ref=dict(path=path.relative_to(self.reader.settings.warehouse).as_posix(),sha256=self.files[rel])
        data=self.reader.file(ref).read_bytes()
        if sha256(data).hexdigest()!=ref['sha256']:
            raise ValueError('registered_source_changed_during_read')
        module.__file__=str(path)
        exec(compile(data,str(path),'exec'),module.__dict__)


def frozen_function(reader,ref,module,name):
    loader=_Snapshot(reader,ref)
    if not any(getattr(v,'name',None)==loader.name for v in sys.meta_path):
        sys.meta_path.insert(0,loader)
    return getattr(importlib.import_module(loader.name+'.'+module),name)
