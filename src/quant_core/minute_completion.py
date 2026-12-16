"""One local completion report and Windows notification for the entire frozen range."""

from collections import Counter
import html
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile

from .infra.hashing import fingerprint
from .infra.artifacts import json_new, utc_now
from .infra.publication import update_pointer, write_object
from .infra.artifacts import file_reference
from .minute_catalog import partitions
from .minute_quality import QUALITY_SHA, SUSPENDED, verify_partition
from .minute_release_policy import valid_checkpoint
from .minute_source import METHODS
from .infra.publication import PublicationReader


def render_report(result):
    counts = []
    for adj, title in (("plain", "普通"), ("post", "后复权")):
        stats = result["counts"][adj]
        counts.append(
            f"<tr><th>{title}</th><td>{stats['rows']:,}</td><td>{stats['accepted']:,}</td>"
            f"<td>{stats['suspended']:,}</td><td>{stats['unresolved']:,}</td></tr>"
        )
    title = (
        "全期分钟回补已结束，仍有待核项目"
        if result["phase"] == "finished_with_gaps"
        else "全期分钟回补验收完成"
    )
    detail = "".join(
        f"<li>{html.escape(adj)} · {html.escape(k)} · {n:,} 个证券日</li>"
        for adj, causes in result["reasons"].items()
        for k, n in sorted(causes.items())
    )
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>{title}</title>
    <style>body{{font:16px/1.7 system-ui,sans-serif;max-width:60rem;margin:3rem auto;padding:0 1rem;color:#19262b}}
    table{{border-collapse:collapse}}th,td{{padding:.45rem 1rem;border-bottom:1px solid #ccd4d6;text-align:right}}
    a{{color:#075997}}</style><h1>{title}</h1>
    <p>{result["first"]} 至 {result["last"]}，{result["sessions"]:,} 个交易日均已检查。</p>
    <table><tr><th>价格口径</th><th>可查分钟行</th><th>价格通过证券日</th><th>已确认停牌证券日</th><th>待核证券日</th></tr>
    {"".join(counts)}</table><p>普通成交股数已核 {result["counts"]["plain"]["shares_verified"]:,} 个证券日，
    人民币成交额已核 {result["counts"]["plain"]["cny_verified"]:,} 个证券日。未核过的字段保留为空。后复权量额按原值保存。</p>
    <p>后复权相邻交易日收盘收益共核 {result["adjacent_returns"]["paired_security_days"]:,} 对，分钟与日线收益相差超过
    1 个基点的有 {result["adjacent_returns"]["over_one_basis_point"]:,} 对。1 个基点等于 0.01 个百分点。</p>
    <ul>{detail}</ul><p><a href="result.json">查看逐日版本、收益差异记录和校验统计</a> · <a href="readback.json">查看全期价格与成交单位读回结果</a></p>
    <p>在项目工作台「数据质量 → 分钟行情」选择交易日、口径和证券，即可查看价格及逐股覆盖。</p></html>"""


def windows_toast(report, gaps, recover):
    if os.name != "nt":
        return "local_report_only"
    # The app identity belongs to the installed PowerShell desktop program.
    # A fixed tag replaces the previous item if Windows delivered it just before a crash.
    script = """
    $ErrorActionPreference='Stop'
    [Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] | Out-Null
    $doc=New-Object Windows.Data.Xml.Dom.XmlDocument
    $doc.LoadXml('<toast activationType="protocol"><visual><binding template="ToastGeneric"><text></text><text></text></binding></visual></toast>')
    $doc.DocumentElement.SetAttribute('launch',([Uri]$env:QUANT_MINUTE_REPORT).AbsoluteUri)
    $nodes=$doc.GetElementsByTagName('text')
    $nodes.Item(0).AppendChild($doc.CreateTextNode($env:QUANT_MINUTE_TITLE)) | Out-Null
    $nodes.Item(1).AppendChild($doc.CreateTextNode($env:QUANT_MINUTE_REPORT)) | Out-Null
    $toast=[Windows.UI.Notifications.ToastNotification]::new($doc)
    $toast.Tag='history-complete'
    $toast.Group='QuantMinute'
    $toast.SuppressPopup=($env:QUANT_MINUTE_RECOVER -eq '1')
    $notifier=[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.PowerShell')
    if ($null -ne $notifier.Setting -and $notifier.Setting -ne 'Enabled' -and $notifier.Setting -ne 0) { exit 3 }
    $notifier.Show($toast)
    """
    title = "沪深分钟全期回补结束，仍有待核项目" if gaps else "沪深分钟全期回补验收完成"
    env = os.environ | {
        "QUANT_MINUTE_REPORT": str(report),
        "QUANT_MINUTE_TITLE": title,
        "QUANT_MINUTE_RECOVER": "1" if recover else "0",
    }
    import base64

    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=25,
        check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode == 0:
        return "submitted_to_windows"
    if recover:
        return "local_report_only"
    fallback = """
    $shell=New-Object -ComObject WScript.Shell
    $choice=$shell.Popup(('打开本机完成报告？'+[Environment]::NewLine+$env:QUANT_MINUTE_REPORT),90,$env:QUANT_MINUTE_TITLE,65)
    if ($choice -eq 1) { Start-Process -FilePath $env:QUANT_MINUTE_REPORT }
    """
    encoded = base64.b64encode(fallback.encode("utf-16le")).decode("ascii")
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return "local_desktop_notice_started"


def retire_windows_job():
    """Disable only this exact scheduled action once its full-range report exists."""
    if os.name != "nt" or Path(sys.executable).name.lower() != "pythonw.exe":
        return
    script = """
    $name='Quant-PandaData-Minute-20130101-20261127'
    $task=Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task -and $task.Actions.Count -eq 1 -and $task.Actions.Execute -eq $env:QUANT_MINUTE_PYTHON -and
        $task.Actions.Arguments -eq $env:QUANT_MINUTE_ARGS) { Disable-ScheduledTask -TaskName $name | Out-Null }
    """
    from .config import PROJECT_ROOT

    args = f'-B "{PROJECT_ROOT / "scripts" / "minute_bars.py"}" run --from 2013-01-01 --through 2026-11-27 --batch-size 512 --write --wait'
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            env=os.environ | {"QUANT_MINUTE_PYTHON": sys.executable, "QUANT_MINUTE_ARGS": args},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        # The worker still exits and future invocations reuse the signed report without contacting PandaData.
        return


def finalize(settings, folder, plan_ref, plan, *, notifier=windows_toast):
    selected = {p["day"]: p for p in partitions(settings, plan["from"], plan["through"])}
    if set(selected) != set(plan["days"]):
        raise ValueError("minute_full_range_incomplete")
    refs = {day: p["ref"] for day, p in sorted(selected.items())}
    root = folder / "completion"
    output = root / fingerprint([plan_ref, QUALITY_SHA, refs])
    output.mkdir(parents=True, exist_ok=True)
    result_file = output / "result.json"
    report = output / "report.html"
    reader = PublicationReader(settings)
    if result_file.exists():
        result = json.loads(result_file.read_bytes())
        if result["days"] != refs or result["plan"] != plan_ref:
            raise ValueError("minute_completion_version_mismatch")
    else:
        from .minute_evidence import compare_closes
        from .minute_readback import verify_published

        reasons: dict[str, Counter[str]] = {k: Counter() for k in METHODS}
        totals: dict[str, Counter[str]] = {k: Counter() for k in METHODS}
        comparisons = set()
        ordered = sorted(refs)
        successors = dict(zip(ordered, ordered[1:]))
        paired_count = over_one = 0
        max_return_error = 0.0
        differing_pairs = {}
        for day, ref in refs.items():
            checkpoint_path = folder / "days" / (day + ".json")
            checkpoint = json.loads(checkpoint_path.read_bytes())
            record = reader.json(ref)
            if (
                checkpoint["plan"] != plan_ref
                or checkpoint["publication"] != ref
                or not valid_checkpoint(checkpoint, record)
                or record["inputs"]["source"] != plan["sources"][plan["days"][day]]
            ):
                raise ValueError("minute_completion_checkpoint_mismatch")
            verify_partition(settings, record)
            if day in successors:
                next_ref = refs[successors[day]]
                check = (
                    reader.json(checkpoint["next_session_check"])
                    if checkpoint.get("next_session_check")
                    else {}
                )
                if check.get("left") != ref or check.get("right") != next_ref:
                    check = compare_closes(settings, ref, next_ref)
                    checkpoint["next_session_check"] = write_object(settings, folder / "return_checks", check)
                    update_pointer(checkpoint_path, checkpoint)
                for group in check["comparison"]:
                    if group["both_accepted"]:
                        paired_count += group["securities"]
                        over_one += group["over_one_basis_point"]
                        max_return_error = max(max_return_error, group["max_return_error"])
                        if group["over_one_basis_point"]:
                            differing_pairs[day] = checkpoint["next_session_check"]
            inputs = record["inputs"]
            raw = [r for batches in inputs["raw"].values() for r in batches]
            for r in inputs["daily_post"]:
                if r["sha256"] not in comparisons:
                    raw.append(r)
                    comparisons.add(r["sha256"])
            for r in raw:
                receipt = reader.json(r)
                reader.file(receipt["wire"])
                reader.file(receipt["data"])
            for adj, stats in record["statistics"].items():
                reasons[adj].update(stats["coverage"])
                totals[adj].update(
                    rows=stats["rows"],
                    expected=stats["expected"],
                    accepted=stats["securities"],
                    shares_verified=stats["shares_verified"],
                    cny_verified=stats["cny_verified"],
                )
        gaps = False
        for adj in METHODS:
            vals = totals[adj]
            vals["suspended"] = sum(reasons[adj][s] for s in SUSPENDED)
            vals["unresolved"] = vals["expected"] - vals["accepted"] - vals["suspended"]
            if sum(reasons[adj].values()) != vals["expected"] or vals["rows"] != 240 * vals["accepted"]:
                raise ValueError("minute_completion_count_mismatch")
            gaps |= vals["unresolved"] > 0 or (
                adj == "plain" and min(vals["shares_verified"], vals["cny_verified"]) < vals["accepted"]
            )
        readback_file = output / "readback.json"
        if readback_file.is_file():
            readback = json.loads(readback_file.read_bytes())
        else:
            readback = verify_published(settings, plan["from"], plan["through"])
            json_new(readback_file, readback)
        if (
            readback["status"] != "verified"
            or readback["days"] != refs
            or any(
                readback["counts"][adj]
                != dict(rows=totals[adj]["rows"], security_days=totals[adj]["accepted"])
                for adj in METHODS
            )
        ):
            raise ValueError("minute_completion_readback_mismatch")
        result = dict(
            phase="finished_with_gaps" if gaps else "finished",
            plan=plan_ref,
            days=refs,
            first=min(refs),
            last=max(refs),
            sessions=len(refs),
            checked_at=utc_now(),
            readback=file_reference(settings, readback_file),
            adjacent_returns=dict(
                paired_security_days=paired_count,
                over_one_basis_point=over_one,
                max_error_basis_points=max_return_error * 10000,
                checks_with_differences=differing_pairs,
            ),
            counts={k: dict(v) for k, v in totals.items()},
            reasons={k: dict(v) for k, v in reasons.items()},
        )
        json_new(result_file, result)
    if not report.exists():
        with NamedTemporaryFile(dir=output, delete=False, mode="w", encoding="utf-8") as f:
            f.write(render_report(result))
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, report)
    published = dict(
        phase=result["phase"],
        report=file_reference(settings, report),
        evidence=file_reference(settings, result_file),
    )
    update_pointer(root / "current.json", published)
    notice = root / "notification.json"
    if not notice.exists():
        pending = root / "notification-pending.json"
        recover = pending.exists()
        if not recover:
            json_new(pending, published)
        try:
            outcome = notifier(report, result["phase"] == "finished_with_gaps", recover)
        except (OSError, subprocess.SubprocessError):
            outcome = "local_report_only"
        json_new(notice, dict(at=utc_now(), outcome=outcome, **published))
    return published
