"""Recheck the four dated, non-screener-only exceptions on the December five-year roster."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from threading import Lock, local
from time import monotonic, sleep

from .auction_free_review import FIRST, LAST, folder as free_folder
from .auction_history_sources import load_pointer
from .auction_named_review import review_folder
from .bulk_month import fingerprint
from .identity_alias import ALIAS, EFFECTIVE, OLD
from .ifind_auction_job import BATCH, CHINA, Client, ServiceError, window_start
from .lake import utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .opening_auction import FIELDS, KIND, base_catalog, releases, request_body, unpack
from .published_experiments import PublicationReader


REQUESTED = {"screen_amount_unverified": 2432, "screen_volume_conflict": 440,
             "preview_precision_unverified": 46, "historical_code_auction_unconfirmed": 1}


def folder(settings):
    return free_folder(settings).parent / "exact_pair_review_20261201"


def active_after_gap_review(settings, parent):
    """Follow a published child without rerunning or rolling back an earlier review."""
    pointer = folder(settings) / "acceptance_latest.json"
    if not pointer.is_file():
        return parent
    reader = PublicationReader(settings)
    result = reader.json(load_pointer(pointer))
    from .auction_screen_review import active_child
    selected = active_child(settings, result["acceptance"])
    if (result["parent"] != parent or load_pointer(review_folder(settings).parent / "published_latest.json")["ref"]
            != selected):
        raise ValueError("targeted_review_and_selected_release_disagree")
    return selected


def freeze(settings, reader):
    root = folder(settings)
    root.mkdir(parents=True, exist_ok=True)
    pointer = root / "plan.json"
    if pointer.is_file():
        ref = load_pointer(pointer)
        return ref, reader.json(ref)
    parent = reader.json(load_pointer(free_folder(settings) / "acceptance_latest.json"))["acceptance"]
    if parent != load_pointer(review_folder(settings).parent / "published_latest.json")["ref"]:
        raise ValueError("targeted_review_requires_current_five_year_parent")
    previous = reader.json(parent)["manifests"]
    with base_catalog(settings) as db:
        db.execute("set threads=3")
        rows = db.execute("""select trade_date::varchar,stock_code,status,auction_volume_shares,auction_amount_cny
            from auction_base_daily where trade_date between ? and ? and trade_date<>date '2024-04-18'
            and status in (select unnest(?)) order by trade_date,stock_code""",
                          [FIRST, LAST, list(REQUESTED)]).fetchall()
    by_day = defaultdict(dict)
    counts = Counter()
    for day, code, status, volume, amount in rows:
        if code in by_day[day] or volume is not None or amount is not None:
            raise ValueError("unexpected_targeted_review_member")
        by_day[day][code] = status
        counts[status] += 1
    current = releases(settings)
    if counts != REQUESTED or any(current[d]["ref"] != previous[d] for d in by_day):
        raise ValueError("targeted_review_roster_or_previous_release_changed")
    plan = dict(parent=parent, first=FIRST, last=LAST, excluded_day="2024-04-18",
                target=len(rows), counts=dict(counts), days=dict(by_day))
    ref = write_object(settings, root / "plans", plan)
    update_pointer(pointer, ref)
    return ref, plan


def primary_requests(plan):
    for day, members in sorted(plan["days"].items()):
        codes = []
        for code, status in sorted(members.items()):
            if status == "historical_code_auction_unconfirmed":
                if code != OLD:
                    raise ValueError("unexpected_historical_code")
                yield day, [code]
            else:
                codes.append(code)
        for i in range(0, len(codes), BATCH):
            yield day, codes[i:i + BATCH]


def request_index(settings, method, body):
    return folder(settings) / "request_index" / (fingerprint([method, body]) + ".json")


def alias_queries(day):
    # iFinD can return empty cells for the former trading code. Compare the same
    # issuer's dated auction and its unadjusted day bar to the frozen old-code bar.
    yield "date_sequence", dict(codes=OLD + "," + ALIAS, startdate=day, enddate=day,
                                indipara=[dict(indicator=k, indiparams=[]) for k in FIELDS],
                                functionpara=dict(Interval="D", Days="Tradedays", Fill="Blank"))
    yield "basic_data_service", request_body(day, [ALIAS])
    yield "history_data", {"reqBody": dict(codes=ALIAS, indicators="open,high,low,close,volume,amount",
                                           startdate=day, enddate=day,
                                           functionpara=dict(Interval="D", Fill="Blank"))}


def collect_alias(settings):
    root = folder(settings)
    reader = PublicationReader(settings)
    plan_ref, plan = freeze(settings, reader)
    day, = [d for d, group in plan["days"].items() if group.get(OLD) == "historical_code_auction_unconfirmed"]
    if day >= EFFECTIVE or ALIAS in plan["days"][day]:
        raise ValueError("unexpected_targeted_historical_identity")
    refs = {}
    client = Client()
    client.http.trust_env = False
    try:
        for method, body in alias_queries(day):
            ref, _ = fetch(settings, client, method, day, body)
            refs[method] = ref
    finally:
        client.http.close()
    summary = dict(plan=plan_ref, day=day, original=OLD, alias=ALIAS, receipts=refs)
    update_pointer(root / "alias.json", write_object(settings, root / "identity", summary))
    return dict(day=day, methods=list(refs))


def fetch(settings, client, method, day, body):
    """Persist each exact request and original reply separately from ordinary day collection."""
    pointer = request_index(settings, method, body)
    reader = PublicationReader(settings)
    if pointer.is_file():
        ref = load_pointer(pointer)
        raw = reader.json(ref)
    else:
        reply = client.request(method, body)
        raw = dict(provider="ifind_data_api", endpoint=method, day=day, query=body,
                   received_at=utc_now(), response=reply)
        path = settings.raw / "ifind_auction_gap_review" / KIND / method / day
        ref = write_object(settings, path, raw)
        pointer.parent.mkdir(parents=True, exist_ok=True)
        update_pointer(pointer, ref)
    if (raw["provider"] != "ifind_data_api" or raw["endpoint"] != method or raw["day"] != day
            or raw["query"] != body or raw["response"].get("errorcode") != 0):
        raise ValueError("wrong_targeted_review_receipt")
    return ref, raw


def collect(settings, workers=3):
    if not 1 <= workers <= 4:
        raise ValueError("use_one_to_four_collection_workers")
    root = folder(settings)
    root.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(root / "capture.lock"):
        reader = PublicationReader(settings)
        plan_ref, plan = freeze(settings, reader)
        requests = list(primary_requests(plan))
        method = "basic_data_service"
        missing = [(d, codes) for d, codes in requests
                   if not request_index(settings, method, request_body(d, codes)).is_file()]
        if missing and date.fromisoformat(min(d for d, _ in missing)) < window_start(datetime.now(CHINA).date()):
            raise ValueError("targeted_request_outside_old_account_window")
        main_client = Client()
        main_client.http.trust_env = False
        clients = [main_client]
        pace = Lock()
        thread = local()
        last_start = 0.0

        def run_one(job):
            nonlocal last_start
            day, codes = job
            body = request_body(day, codes)
            if request_index(settings, method, body).is_file():
                return fetch(settings, main_client, method, day, body)[0]
            for attempt in range(2):
                with pace:
                    if not hasattr(thread, "client"):
                        thread.client = Client()
                        thread.client.http.trust_env = False
                        thread.client.token = main_client.token
                        clients.append(thread.client)
                    sleep(max(0.0, 0.24 - (monotonic() - last_start)))
                    last_start = monotonic()
                try:
                    return fetch(settings, thread.client, method, day, body)[0]
                except ServiceError as error:
                    if attempt or error.category not in {"network", "rate_limit"}:
                        raise
                    sleep(6)

        try:
            if missing:
                available = main_client.basic_remaining()
                if available < sum(2 * len(codes) for _, codes in missing):
                    raise ValueError("insufficient_remaining_ifind_cells_for_target")
                # One real stock-day tests the query. Its receipt is also a completed plan packet.
                pilot = next((job for job in missing if len(job[1]) == 1 and job[1] != [OLD]), missing[0])
                ref = run_one(pilot)
                raw = reader.json(ref)
                if not unpack(raw["response"], pilot[1]):
                    raise ValueError("no_stock_in_targeted_review_pilot")
            batches = defaultdict(list)
            cells = 0
            with ThreadPoolExecutor(workers) as pool:
                for i, ((day, codes), ref) in enumerate(zip(requests, pool.map(run_one, requests), strict=True), 1):
                    raw = reader.json(ref)
                    charge = raw["response"]["dataVol"]
                    if type(charge) is not int or not 0 <= charge <= 2 * len(codes):
                        raise ValueError("unexpected_dedicated_pair_billing")
                    batches[day].append(dict(codes=codes, ref=ref))
                    cells += charge
                    if i % 100 == 0:
                        print("received", i, "/", len(requests), flush=True)
            result = dict(plan=plan_ref, target=plan["target"], requests=len(requests), billed=cells, days=dict(batches))
            capture_ref = write_object(settings, root / "captures", result)
            update_pointer(root / "capture.json", capture_ref)
            return {k: v for k, v in result.items() if k != "days"}
        finally:
            for client in clients:
                client.http.close()
