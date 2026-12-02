"""不可变 Parquet 与小型 DuckDB catalog；只有显式快照路径可被查询。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .codec import encode_frame, decode_frame
from .normalize import SCHEMAS, KEYS, empty_table

CONTRACT_VERSION = "core-v1"
PARAMS = {
    "get_stock_daily": {"symbol","start_date","end_date","fields","indicator","st"},
    "get_stock_detail": {"symbol","date","fields","status"},
    "get_stock_status_change": {"symbol","start_date","end_date","fields"},
    "get_trade_cal": {"exchange","start_date","end_date","fields","is_trading_day"},
    # 仅接口审计使用；可保存 Raw 不代表可由主 Core 标准化器处理。
    "get_trade_list": {"date","exchange"},
    "get_suspended_list": {"symbol","start_date","end_date","is_suspended"},
    "get_st_list": {"symbol","start_date","end_date","is_st"},
    "get_stock_daily_post": {"symbol","start_date","end_date","fields","indicator","st"},
    "get_adj_factor": {"symbol","start_date","end_date","fields"},
    # 研究参考/能力调查 Raw；准入由独立参考数据质量门决定，不进入旧Core。
    "get_index_detail": {"symbol", "status", "fields", "date"},
    "get_index_daily": {"symbol", "start_date", "end_date", "fields"},
    "get_index_indicator": {"symbol", "start_date", "end_date", "fields"},
    "get_industry_detail": {"level", "fields", "reference", "date"},
    "get_industry_constituents": {"industry_code", "stock_symbol", "level", "fields", "reference", "date"},
    "get_stock_industry": {"stock_symbol", "level", "reference", "date"},
    "get_share_float": {"symbol", "start_date", "end_date", "fields"},
    "get_fina_reports": {"symbol", "start_quarter", "end_quarter", "fields", "date", "is_latest"},
    "get_fina_forecast": {"symbol", "info_date", "end_quarter", "fields"},
    "get_fina_performance": {"symbol", "info_date", "end_quarter", "fields"},
    "get_factor": {"symbol", "start_date", "end_date", "type", "factors", "index_component"},
    "get_stock_cash_dividend": {"symbol", "start_date", "end_date", "market", "fields"},
    "get_stock_disclosure_date": {"symbol", "start_date", "end_date", "fields"},
    "get_margin": {"symbol", "start_date", "end_date", "margin_type", "fields"},
    "get_lhb_list": {"symbol", "start_date", "end_date", "type", "fields"},
    "get_top_holders": {"symbol", "start_date", "end_date", "start_rank", "end_rank", "stock_type", "market", "fields"},
    "get_block_trade": {"symbol", "start_date", "end_date", "fields"},
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for data in iter(lambda:f.read(1024*1024),b""):
            h.update(data)
    return h.hexdigest()


def json_new(path, value, *, before_publish=None):
    path = Path(path)
    if path.exists():
        raise FileExistsError("拒绝覆盖 JSON")
    partial = path.with_name(".partial-" + uuid.uuid4().hex + ".json")
    try:
        with partial.open("x", encoding="utf-8") as f:
            json.dump(value,f,ensure_ascii=False,indent=2,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        # 与Parquet相同：同目录完整写入后排他发布，中断不留下可见的半份清单。
        if before_publish is not None:
            before_publish()
        if os.name == "nt":
            os.rename(partial,path)
        else:
            os.link(partial,path)
    finally:
        partial.unlink(missing_ok=True)


def quote(value):
    return "'" + str(value).replace("'","''") + "'"


def parquet_new(frame, path):
    path = Path(path)
    if path.exists():
        raise FileExistsError("拒绝覆盖 Parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(".partial-" + uuid.uuid4().hex + ".parquet")
    try:
        with duckdb.connect() as con:
            con.register("input_frame",frame)
            con.execute("COPY input_frame TO " + quote(partial) + " (FORMAT PARQUET, COMPRESSION ZSTD)")
        # Windows rename 在目标已存在时失败；其他平台用排他硬链接发布。
        if os.name == "nt":
            os.rename(partial,path)
        else:
            os.link(partial,path)
            partial.unlink()
    finally:
        partial.unlink(missing_ok=True)
    with duckdb.connect() as con:
        rows = con.execute("SELECT count(*) FROM read_parquet(?)",[str(path)]).fetchone()[0]
    if rows != len(frame):
        raise ValueError("Parquet 读回行数不一致")
    return {"rows":rows,"sha256":sha256(path)}


def request_key(method, params):
    if method not in PARAMS or set(params) - PARAMS[method]:
        raise ValueError("接口或业务参数不在白名单；禁止凭据进入请求清单")
    text = json.dumps({"source":"pandadata","method":method,"params":params,"contract":CONTRACT_VERSION},sort_keys=True,separators=(",",":"),allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def verify_raw_payload(stored, metadata):
    """读回后核对原值载荷；文件可读不等于序列化保真。"""
    required = {"__raw_ordinal", "__raw_index", "__raw_payload"}
    if not required.issubset(stored.columns) or len(stored) != metadata["rows"]:
        raise ValueError("Raw 读回行数或保留列不一致")
    ordered = stored.sort_values("__raw_ordinal")
    if ordered["__raw_ordinal"].tolist() != list(range(len(stored))):
        raise ValueError("Raw 行序不连续或重复")
    payloads = ordered["__raw_payload"].tolist()
    if not all(isinstance(value, str) for value in payloads):
        raise ValueError("Raw 原值载荷类型异常")
    digest = hashlib.sha256("\n".join(payloads).encode()).hexdigest()
    if digest != metadata["payload_sha256"]:
        raise ValueError("Raw 原值载荷哈希不一致")


def merge_revisions(name, frames):
    if not frames:
        return empty_table(name)
    # 同批次同键冲突不能被“最后一行”悄悄覆盖。跨批次才允许形成修订。
    key = list(KEYS[name])
    for frame in frames:
        financial = [c for c in frame if c not in {"raw_batch_id","observed_at"}]
        same_batch_key = list(dict.fromkeys(key + ["raw_batch_id"]))
        distinct = frame.drop_duplicates(subset=list(dict.fromkeys(financial + same_batch_key)))
        if distinct.duplicated(same_batch_key).any():
            raise ValueError("同批次业务键冲突")
    combined = pd.concat(frames,ignore_index=True)
    return combined.sort_values(["observed_at","raw_batch_id"],kind="stable").drop_duplicates(key,keep="last").reset_index(drop=True)


class Lake:
    def __init__(self, settings):
        self.settings = settings
        for p in (settings.raw,settings.core,settings.mart,settings.state,settings.reports):
            p.mkdir(parents=True,exist_ok=True)
        self.con = duckdb.connect(str(settings.catalog))
        self.con.execute("CREATE TABLE IF NOT EXISTS raw_batches(batch_id VARCHAR PRIMARY KEY,request_key VARCHAR,method VARCHAR,fetched_at VARCHAR,manifest_path VARCHAR,manifest_sha256 VARCHAR)")
        self.con.execute("CREATE TABLE IF NOT EXISTS snapshots(snapshot_id VARCHAR PRIMARY KEY,fingerprint VARCHAR,created_at VARCHAR,manifest_path VARCHAR,manifest_sha256 VARCHAR,quality_json VARCHAR)")
        self.con.execute("CREATE TABLE IF NOT EXISTS current_snapshot(tag VARCHAR PRIMARY KEY,snapshot_id VARCHAR)")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS candidate")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS research")

    def close(self):
        self.con.close()

    def __enter__(self): return self
    def __exit__(self,*_): self.close()

    @contextmanager
    def writer(self):
        lock = self.settings.state / "writer.lock"
        with lock.open("x",encoding="utf-8") as f:
            f.write(json.dumps({"pid":os.getpid(),"started_at":utc_now()}))
        try:
            yield
        finally:
            # 只删除本次进程创建的临时锁，不清理任何历史或 Raw 文件。
            lock.unlink()

    def relative(self,path):
        return Path(path).resolve().relative_to(self.settings.warehouse.resolve()).as_posix()

    def path(self,relative):
        part=Path(relative)
        root=self.settings.warehouse.resolve()
        if part.is_absolute() or part.drive or ".." in part.parts:
            raise ValueError("清单路径越界")
        path=(root/part).resolve()
        if not path.is_relative_to(root): raise ValueError("清单路径越界")
        return path

    def _record(self,row):
        return dict(zip(("batch_id","request_key","method","fetched_at","manifest_path","manifest_sha256"),row))

    def cached(self,method,params):
        key=request_key(method,params)
        row=self.con.execute("SELECT * FROM raw_batches WHERE request_key=? ORDER BY fetched_at DESC,batch_id DESC LIMIT 1",[key]).fetchone()
        return self._record(row) if row else None

    def latest_batches(self):
        rows=self.con.execute("SELECT * FROM raw_batches QUALIFY row_number() OVER(PARTITION BY request_key ORDER BY fetched_at DESC,batch_id DESC)=1 ORDER BY fetched_at,batch_id").fetchall()
        return [self._record(row) for row in rows]

    def load_meta(self,record):
        path=self.path(record["manifest_path"])
        if sha256(path)!=record["manifest_sha256"]: raise ValueError("Raw manifest 哈希不一致")
        meta=json.loads(path.read_text(encoding="utf-8"))
        if sha256(self.path(meta["parquet_path"]))!=meta["parquet_sha256"]: raise ValueError("Raw Parquet 哈希不一致")
        return meta

    def read_raw(self,record):
        meta=self.load_meta(record)
        with duckdb.connect() as con:
            stored=con.execute("SELECT * FROM read_parquet(?, hive_partitioning=false)",[str(self.path(meta["parquet_path"]))]).fetchdf()
        verify_raw_payload(stored,meta["frame"])
        frame=decode_frame(stored,meta["frame"])
        return frame,meta

    def save_raw(self,method,params,frame,provider_meta,secrets=()):
        key=request_key(method,params)
        fetched=utc_now()
        batch_id=uuid.uuid4().hex
        batch=self.settings.raw/"pandadata"/method/f"year={fetched[:4]}"/f"month={fetched[5:7]}"/batch_id
        batch.mkdir(parents=True,exist_ok=False)
        native,frame_meta=encode_frame(frame,secrets)
        path=batch/"response.parquet"
        layout="native_columns_plus_lossless_payload"
        try:
            stored=parquet_new(native,path)
        except (duckdb.Error,TypeError):
            # 混合对象仍保留完整带类型载荷，不能为迁就 Parquet 而丢弃原字段。
            if path.exists(): raise
            layout="lossless_json_envelope"
            stored=parquet_new(native[["__raw_ordinal","__raw_index","__raw_payload"]],path)
        meta={"batch_id":batch_id,"request_key":key,"source":"pandadata","method":method,"params":params,
              "fetched_at":fetched,"frame":frame_meta,"provider":provider_meta,"storage_layout":layout,
              "parquet_path":self.relative(path),"parquet_sha256":stored["sha256"],"empty_response":len(frame)==0}
        manifest=batch/"manifest.json"
        json_new(manifest,meta)
        row=(batch_id,key,method,fetched,self.relative(manifest),sha256(manifest))
        # 完整文件与哈希都成功后才登记；半成品不会成为可恢复的已完成请求。
        self.con.execute("INSERT INTO raw_batches VALUES (?,?,?,?,?,?)",row)
        return self._record(row)

    def current(self):
        row=self.con.execute("SELECT s.snapshot_id,s.fingerprint,s.manifest_path,s.manifest_sha256 FROM snapshots s JOIN current_snapshot c USING(snapshot_id) WHERE c.tag='candidate'").fetchone()
        return dict(zip(("snapshot_id","fingerprint","manifest_path","manifest_sha256"),row)) if row else None

    def publish(self,tables,quality,fingerprint,input_batches=None):
        if not quality["structural_pass"]: raise ValueError("结构检查未通过，禁止发布候选快照")
        previous=self.current()
        if previous and previous["fingerprint"]==fingerprint:
            manifest=self.path(previous["manifest_path"])
            if sha256(manifest)!=previous["manifest_sha256"]: raise ValueError("Core manifest 哈希不一致")
            value=json.loads(manifest.read_text(encoding="utf-8"))
            self.verify_snapshot(value)
            return value,False
        sid=uuid.uuid4().hex
        directory=self.settings.core/"candidate"/sid
        directory.mkdir(parents=True,exist_ok=False)
        date_cols={"daily_prices":"trade_date","security_observations":"requested_asof_date","status_events":"effective_date","calendar":"calendar_date","universe":"trade_date"}
        files=[]
        for name in SCHEMAS:
            frame=tables.get(name,empty_table(name))
            if frame.empty: continue
            dates=pd.to_datetime(frame[date_cols[name]],errors="coerce")
            if dates.isna().any(): raise ValueError("分区日期不能为空")
            groups=frame.groupby([dates.dt.year,dates.dt.month],sort=True)
            for (year,month),partition in groups:
                path=directory/name/f"year={year:04d}"/f"month={month:02d}"/"part.parquet"
                info=parquet_new(partition.reset_index(drop=True),path)
                files.append({"table":name,"path":self.relative(path),**info})
        inputs=self.latest_batches() if input_batches is None else input_batches
        manifest={"snapshot_id":sid,"created_at":utc_now(),"contract_version":CONTRACT_VERSION,
                  "fingerprint":fingerprint,"quality":quality,"research_ready":False,"files":files,
                  "universe_policy":"observed_sample_grid_v1","inputs":inputs}
        self.verify_snapshot(manifest)
        location=directory/"manifest.json"
        json_new(location,manifest)
        self.con.execute("BEGIN")
        try:
            self.con.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?)",[sid,fingerprint,manifest["created_at"],self.relative(location),sha256(location),json.dumps(quality,ensure_ascii=False)])
            self._views(self.con,manifest)
            self.con.execute("INSERT OR REPLACE INTO current_snapshot VALUES ('candidate',?)",[sid])
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return manifest,True

    def verify_snapshot(self,manifest):
        for row in manifest["files"]:
            if row["table"] not in SCHEMAS: raise ValueError("未知 Core 表")
            path=self.path(row["path"])
            if not path.is_relative_to(self.settings.core.resolve()): raise ValueError("Core 清单指向非 Core 目录")
            if sha256(path)!=row["sha256"]: raise ValueError("Core 文件哈希不一致")

    def _views(self,con,manifest):
        for name,schema in SCHEMAS.items():
            paths=[str(self.path(row["path"])) for row in manifest["files"] if row["table"]==name]
            if paths:
                query="SELECT " + ",".join('CAST("'+column+'" AS '+kind+') AS "'+column+'"' for column,kind in schema.items()) + " FROM read_parquet(["+",".join(quote(p) for p in paths)+"], hive_partitioning=false, union_by_name=true)"
            else:
                query="SELECT "+",".join("CAST(NULL AS "+kind+") AS \""+column+'"' for column,kind in schema.items())+" WHERE FALSE"
            con.execute('CREATE OR REPLACE VIEW candidate."'+name+'" AS '+query)
            # 本阶段没有金融口径的发布权限；正式研究入口始终为空。
            con.execute('CREATE OR REPLACE VIEW research."'+name+'" AS SELECT * FROM candidate."'+name+'" WHERE FALSE')


def query(settings,sql,snapshot_id=None):
    if not settings.catalog.is_file(): raise FileNotFoundError("新 catalog 尚未创建")
    with duckdb.connect(str(settings.catalog),read_only=True) as catalog:
        if snapshot_id:
            row=catalog.execute("SELECT manifest_path,manifest_sha256 FROM snapshots WHERE snapshot_id=?",[snapshot_id]).fetchone()
        else:
            row=catalog.execute("SELECT s.manifest_path,s.manifest_sha256 FROM snapshots s JOIN current_snapshot c USING(snapshot_id) WHERE c.tag='candidate'").fetchone()
        if row is None: raise ValueError("没有所选快照")
        # 在内存中建立同名视图，避免只读查询修改 catalog。
        lake=object.__new__(Lake)
        lake.settings=settings
        path=lake.path(row[0])
        if sha256(path)!=row[1]: raise ValueError("Core manifest 哈希不一致")
        manifest=json.loads(path.read_text(encoding="utf-8"))
        lake.verify_snapshot(manifest)
    with duckdb.connect() as con:
        con.execute("CREATE SCHEMA candidate")
        con.execute("CREATE SCHEMA research")
        lake._views(con,manifest)
        statements=con.extract_statements(sql)
        if len(statements)!=1 or statements[0].type!=duckdb.StatementType.SELECT:
            raise ValueError("查询入口只接受单条 SELECT，不执行写入命令")
        return con.execute(sql).fetchdf()
