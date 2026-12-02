"""Resumable collection of dedicated iFinD auction volumes for a frozen review roster."""
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import datetime
import json
import sqlite3
import threading
import time

import duckdb

from .auction_free_review import BASIC, DS, HF, capture, folder, freeze, verified_pilot
from .ifind_auction_job import BATCH, CHINA, Client, ServiceError, window_start
from .lake import utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer
from .published_experiments import PublicationReader


def enqueue(db, phase, channel, day, codes):
    db.execute("""insert or ignore into packets(phase,channel,day,codes,n)
                  values(?,?,?,?,?)""", (phase,channel,day,",".join(codes),len(codes)))


def initialize_ledger(db, ref):
    db.executescript("""
        pragma journal_mode=WAL;
        create table if not exists boundary(plan text primary key);
        create table if not exists packets(id integer primary key,phase integer,channel text,day text,codes text,
            n integer,state text default 'todo',tries integer default 0,ref text,billed integer,counts text,
            last_error text,unique(phase,channel,day,codes));
        create index if not exists queue on packets(phase,state,id);
        create table if not exists gaps(day text,code text,channel text,phase integer,kind text,
            primary key(day,code,channel));
    """)
    previous = db.execute("select plan from boundary").fetchone()
    if previous:
        if previous[0] != ref["sha256"]:
            raise ValueError("free_review_ledger_plan_changed")
        return False
    return True


def prepare(db, settings, ref, plan, pilot):
    if not initialize_ledger(db, ref):
        return
    codes_by_day = defaultdict(list)
    seeded = {(p["day"],c) for p in pilot["batches"] for c in p["codes"]}
    file = PublicationReader(settings).file(plan["data"])
    with duckdb.connect() as con:
        for day, code in con.execute("select day,code from read_parquet(?) order by day,code",[str(file)]).fetchall():
            if (day,code) not in seeded:
                codes_by_day[day].append(code)
    assigned = Counter()
    with db:
        for batch in pilot["batches"]:
            enqueue(db,0,batch["channel"],batch["day"],batch["codes"])
            assigned[batch["channel"]] += len(batch["codes"])
        for day,codes in codes_by_day.items():
            for i in range(0,len(codes),BATCH):
                ch = DS if assigned[DS] <= assigned[BASIC] else BASIC
                group = codes[i:i+BATCH]
                enqueue(db,0,ch,day,group)
                assigned[ch] += len(group)
        if sum(assigned.values())!=plan["target"] or any(n>pilot["limits"][ch] for ch,n in assigned.items()):
            raise ValueError("free_review_plan_exceeds_quota_or_roster")
        db.execute("insert into boundary values(?)",(ref["sha256"],))


def stock_outcomes(db):
    counts = Counter()
    for phase,encoded in db.execute("select phase,counts from packets where state='ok'"):
        replies = json.loads(encoded)
        if phase == 0:
            counts.update(replies)
        else:
            counts.update({k:n for k,n in replies.items() if k in ("zero","positive")})
    selected = db.execute("select coalesce(sum(n),0) from packets where phase=0 and state='ok'").fetchone()[0]
    return dict(checked=selected,zero=counts["zero"],positive=counts["positive"],
                unresolved=selected-counts["zero"]-counts["positive"])


def add_rechecks(db,phase):
    """Only an original blank/missing/invalid gets another allowed, dated source."""
    if phase == 1:
        sql="select day,code,channel from gaps where phase=0 order by day,channel,code"
    else:
        sql="select day,code,channel from gaps where phase=1 and day>=? order by day,code"
    since = datetime.now(CHINA).date()
    try:
        one_year = since.replace(year=since.year-1)
    except ValueError:
        one_year = since.replace(year=since.year-1,day=28)
    groups=defaultdict(list)
    for day,code,ch in db.execute(sql,() if phase==1 else (one_year.isoformat(),)):
        dest = HF if phase == 2 else (BASIC if ch==DS else DS)
        groups[day,dest].append(code)
    with db:
        for (day,ch), codes in groups.items():
            size = 160 if ch==HF else BATCH
            for i in range(0,len(codes),size):
                enqueue(db,phase,ch,day,codes[i:i+size])


def collect(settings, workers=4):
    if not 1<=workers<=4:
        raise ValueError("free_review_workers_out_of_range")
    root=folder(settings)
    with exclusive_file_lock(root/"capture.lock"):
        ref,plan=freeze(settings)
        pilot=verified_pilot(settings,ref,plan)
        with closing(sqlite3.connect(root/"capture.sqlite")) as db:
            prepare(db,settings,ref,plan,pilot)
            # The exact request stays in the ledger throughout. capture() recovers an already saved response.
            with db:
                db.execute("update packets set state='todo' where state='running'")
            return run_queue(settings,db,ref,plan,pilot,workers)


def run_queue(settings, db, ref, plan, pilot, workers, *, root=None, phases=(0,1,2)):
    root=root or folder(settings)
    local=threading.local()
    pace=threading.Lock()
    last_start=0.0
    clients=[]
    def fetch(ch,day,codes):
        nonlocal last_start
        with pace:
            if not hasattr(local,"client"):
                local.client=Client()
                local.client.http.trust_env=False
                clients.append(local.client)
            time.sleep(max(0.0,0.21-(time.monotonic()-last_start)))
            last_start=time.monotonic()
        return capture(settings,local.client,ch,day,codes)

    def progress(state):
        billed=dict(db.execute("select channel,sum(billed) from packets where state='ok' group by channel"))
        result=dict(plan=ref,phase=state,updated=utc_now(),target=plan["target"],billed=billed,**stock_outcomes(db))
        update_pointer(root/"progress.json",result)
        return result

    request_count=0
    try:
        with ThreadPoolExecutor(workers) as pool:
            for phase in phases:
                if phase:
                    add_rechecks(db,phase)
                # Separate endpoint limits, with a charge reservation for each in-flight packet.
                spent=Counter(dict(db.execute("select channel,sum(billed) from packets where state='ok' group by channel")))
                inflight={}
                while True:
                    while len(inflight)<workers:
                        req=db.execute("""select id,channel,day,codes,n,tries from packets
                            where phase=? and state='todo' order by id limit 1""",(phase,)).fetchone()
                        if req is None:
                            break
                        packet,ch,day,text,n,tries=req
                        if day<window_start(datetime.now(CHINA).date()).isoformat():
                            raise ValueError("target_no_longer_within_account_history")
                        if spent[ch]+n > pilot["limits"][ch]:
                            if phase==0:
                                raise ValueError("primary_quota_exceeded")
                            with db:
                                db.execute("update packets set state='quota' where id=?",(packet,))
                            continue
                        with db:
                            db.execute("update packets set state='running',tries=tries+1 where id=?",(packet,))
                        group=text.split(",")
                        inflight[pool.submit(fetch,ch,day,group)]=req
                        spent[ch]+=n
                    if not inflight:
                        break
                    done,_=wait(inflight,return_when=FIRST_COMPLETED)
                    for future in done:
                        packet,ch,day,_,n,tries=inflight.pop(future)
                        try:
                            raw,rows,billed=future.result()
                        except ServiceError as err:
                            with db:
                                db.execute("update packets set state='todo',last_error=? where id=?",
                                           (f"{err.category} {err.code}",packet))
                            if err.category in ("network","rate_limit") and tries<2:
                                time.sleep(5 if err.category=="network" else 12)
                                # A missing transport receipt might have consumed up to n cells.
                                if err.category=="rate_limit":
                                    spent[ch]-=n
                                continue
                            raise
                        counts=Counter(k for k,v in rows.values())
                        if len(rows)!=n or not 0<=billed<=n:
                            raise ValueError("unexpected_old_account_cell_count")
                        with db:
                            db.execute("update packets set state='ok',ref=?,billed=?,counts=? where id=?",
                                       (json.dumps(raw),billed,json.dumps(counts),packet))
                            db.executemany("insert into gaps values(?,?,?,?,?)",
                                           [(day,c,ch,phase,k) for c,(k,v) in rows.items() if v is None])
                        spent[ch]+=billed-n
                        request_count+=1
                        if request_count%50==0 or request_count==1:
                            stats=progress("capturing")
                            print(day,stats["checked"],"/",stats["target"],"raw shares",stats["zero"]+stats["positive"],flush=True)
        result=progress("captured")
        if result["checked"]!=plan["target"] or result["unresolved"]<0:
            raise ValueError("incomplete_free_review_capture")
        return result
    except BaseException:
        progress("interrupted")
        raise
    finally:
        for client in clients:
            client.http.close()
