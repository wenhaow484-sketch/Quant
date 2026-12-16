"""有限请求、可恢复 Raw、候选 Core 快照与质量门；没有正式研究发布入口。"""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import uuid

from .config import PROJECT_ROOT
from .lake import Lake, CONTRACT_VERSION, merge_revisions, request_key
from .infra.artifacts import json_new, utc_now
from .normalize import SCHEMAS, normalize, build_universe
from .provider import PandaDataProvider
from .quality import validate_core


class PipelineError(RuntimeError):
    pass


def sample_plan():
    return json.loads((PROJECT_ROOT / "config/sample_plan.json").read_text(encoding="utf-8"))


def validate_plan(plan):
    if not isinstance(plan,list) or not plan or len(plan)>16:
        raise ValueError("本阶段只允许 1—16 个有界请求")
    symbols=set()
    for item in plan:
        if item['method'] not in {'get_stock_daily', 'get_stock_detail', 'get_stock_status_change', 'get_trade_cal'}:
            raise ValueError('新接口仅限独立审计，尚不支持发布 Core')
        request_key(item["method"],item["params"])
        if item["method"]!="get_trade_cal":
            symbol=item["params"].get("symbol")
            if not isinstance(symbol,str) or not symbol: raise ValueError("必须显式指定股票")
            symbols.update(symbol.split(","))
    if len(symbols)>2:
        raise ValueError("本次仅授权两只股票小样本")


def run_sample(settings,plan=None,provider=None,refresh=False,allow_http=True):
    plan=sample_plan() if plan is None else plan
    validate_plan(plan)
    run_id=uuid.uuid4().hex
    result={"run_id":run_id,"started_at":utc_now(),"downloaded":0,"reused":0,"calls":[],"overall":"ERROR"}
    report=settings.reports/("run_"+run_id+".json")
    try:
        with Lake(settings) as lake, lake.writer(), ExitStack() as stack:
            active=None
            empty_required=[]
            for item in plan:
                method,params=item["method"],item["params"]
                record=None if refresh else lake.cached(method,params)
                if record is None:
                    if active is None:
                        active=stack.enter_context(provider if provider is not None else PandaDataProvider(settings,allow_http=allow_http))
                    frame=active.fetch(method,params)
                    record=lake.save_raw(method,params,frame,active.meta,getattr(active,"sensitive_values",()))
                    result["downloaded"]+=1
                    reused=False
                else:
                    result["reused"]+=1
                    reused=True
                # Core 必须从保存后的 Raw 重新读取，不直接处理网络返回的内存对象。
                frame,meta=lake.read_raw(record)
                if item.get("expected_nonempty",False) and frame.empty:
                    empty_required.append({"method":method,"request_key":record["request_key"]})
                result["calls"].append({"method":method,"request_key":record["request_key"],"raw_batch_id":record["batch_id"],"rows":len(frame),"reused":reused})

            latest=lake.latest_batches()
            grouped={name:[] for name in SCHEMAS if name!="universe"}
            for record in latest:
                frame,meta=lake.read_raw(record)
                name,core=normalize(meta["method"],frame,meta)
                grouped[name].append(core)
            tables={name:merge_revisions(name,frames) for name,frames in grouped.items()}
            quality=validate_core(tables)
            if empty_required:
                quality["structural_pass"]=False
                quality["overall"]="FAIL"
                quality["structural_findings"].append({"check":"expected_nonempty_response","count":len(empty_required),"severity":"FAIL"})
            if not quality["structural_pass"]:
                result["quality"]=quality
                raise PipelineError("Core 结构门失败，旧候选指针不变")
            tables["universe"]=build_universe(tables["daily_prices"])
            quality=validate_core(tables)
            result["quality"]=quality
            if not quality["structural_pass"]:
                raise PipelineError("候选网格结构门失败")
            fingerprint=hashlib.sha256(json.dumps({"contract":CONTRACT_VERSION,"batches":[r["batch_id"] for r in latest]},sort_keys=True).encode()).hexdigest()
            manifest,created=lake.publish(tables,quality,fingerprint,input_batches=latest)
            counts={name:lake.con.execute('SELECT count(*) FROM candidate."'+name+'"').fetchone()[0] for name in SCHEMAS}
            formal={name:lake.con.execute('SELECT count(*) FROM research."'+name+'"').fetchone()[0] for name in SCHEMAS}
            assert counts=={name:len(frame) for name,frame in tables.items()}
            assert not any(formal.values())
            result.update(snapshot_id=manifest["snapshot_id"],created_snapshot=created,row_counts=counts,
                          research_row_counts=formal,overall=quality["overall"],research_ready=False,
                          completed_at=utc_now(),report_path=str(report))
        json_new(report,result)
        return result
    except Exception as exc:
        result.update(error_type=type(exc).__name__,category=getattr(exc,"category","pipeline_error"),completed_at=utc_now(),report_path=str(report))
        report.parent.mkdir(parents=True,exist_ok=True)
        if not report.exists(): json_new(report,result)
        raise PipelineError("采样未完成；安全错误分类和已完成请求见本地报告") from None
