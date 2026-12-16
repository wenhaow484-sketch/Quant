"""独立追加式预测留档；真实前瞻需要已验收增量输入，禁止回填生成时间。"""
import argparse
import json
from pathlib import Path
import socket
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.infra.artifacts import file_reference
from quant_core.prediction_archive import create_replay_snapshot, capture_prediction, append_evaluation, verify_archive


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config')
    sub=p.add_subparsers(dest='action',required=True)
    replay=sub.add_parser('replay')
    replay.add_argument('--experiment',required=True,type=Path)
    replay.add_argument('--experiment-sha',required=True)
    replay.add_argument('--cell',required=True)
    replay.add_argument('--signal-date',required=True)
    replay.add_argument('--mode',choices=['historical_replay','late_generated'],required=True)
    capture=sub.add_parser('capture');capture.add_argument('--request',required=True,type=Path)
    evaluate=sub.add_parser('evaluate')
    evaluate.add_argument('--prediction-event',required=True,type=Path);evaluate.add_argument('--prediction-sha',required=True)
    evaluate.add_argument('--labels',required=True,type=Path);evaluate.add_argument('--labels-sha',required=True)
    sub.add_parser('inspect')
    args=parse_command(p, read_only=('inspect',));settings=load_settings(args.config)
    def reference(path,digest):
        ref=file_reference(settings,path)
        if ref['sha256']!=digest:raise ValueError('指定SHA-256与文件不符')
        return ref
    with patch.object(socket.socket,'connect',side_effect=AssertionError('留档入口禁止联网')), \
         patch.object(socket.socket,'connect_ex',side_effect=AssertionError('留档入口禁止联网')):
        if args.action=='replay':
            snapshot=create_replay_snapshot(settings,reference(args.experiment,args.experiment_sha),args.cell,args.signal_date)
            result=dict(snapshot=snapshot,prediction_event=capture_prediction(settings,dict(schema_version=1,snapshot=snapshot,mode=args.mode)))
        elif args.action=='capture':
            result=dict(prediction_event=capture_prediction(settings,json.loads(args.request.read_text(encoding='utf-8'))))
        elif args.action=='evaluate':
            result=dict(evaluation_event=append_evaluation(settings,reference(args.prediction_event,args.prediction_sha),reference(args.labels,args.labels_sha)))
        else:
            entries=verify_archive(settings)
            result=dict(events=len(entries),records=[dict(event=e['reference'],kind=e['record']['kind'],
                generated_at=e['record']['generated_at_local'],mode=e['record'].get('record_mode'),
                evaluation_status=e['record'].get('evaluation_status')) for e in entries])
        print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
