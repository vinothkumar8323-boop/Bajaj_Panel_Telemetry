"""
Standalone Bajaj Electricals Ltd (Odisha) CCMS Panel Telemetry & Status Report.

Queries ThingsBoard using the exact Odisha Cluster Dashboard For Bajaj V2
(CCMS Panel View / List of CCMS) asset hierarchy, prints a region-wise summary,
exports an Excel workbook, generates an HTML email preview, and sends the email
report to the configured Bajaj Electricals Ltd recipients by default.
"""

import argparse
import io
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from config import Config
from mail_sender import EmailSender
from report_generator import generate_html_report
from tb_client import ThingsBoardClient

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("Bajaj_Panel_Report")

BASE_DIR = Path(__file__).resolve().parent
PROJECT_NAME = "Bajaj Electricals Ltd"
BAJAJ_CUSTOMER_ID = "60cc3c20-f8c4-11ee-8458-0386ae2081a4"
DEFAULT_RECIPIENTS = [
    "vinoth.joel@schnellenergy.com",
]
THRESHOLD_24H_SEC = 86400

ATTR_KEYS = [
    "installType", "region", "zoneName", "wardName", "location",
    "phase", "state", "latitude", "longitude", "slatitude", "slongitude",
    "lastUpdateTs", "installedOn", "uid", "poleNo",
]

TS_KEYS = [
    "systime", "pkt", "fault", "rly", "roStat", "yoStat", "boStat",
    "rv", "yv", "bv", "ri", "yi", "bi", "rw", "yw", "bw", "tkw", "tkva",
    "rpf", "ypf", "bpf", "freq", "kwh", "kvah",
    "connectedLamps", "connectedWatts", "rssi", "ctemp",
]

FAULT_TYPES = [
    "RVL", "RVH", "YVL", "YVH", "BVL", "BVH",
    "RCL", "RCH", "YCL", "YCH", "BCL", "BCH",
    "RPL", "RPH", "YPL", "YPH", "BPL", "BPH",
    "MTR", "RTC", "RIC", "YIC", "BIC", "ROC",
    "YOC", "BOC", "TPR", "RCF", "YCF", "BCF",
    "MCB", "BPS", "EARL", "CURR", "NEUD", "TEMR",
    "MTRC", "REL", "PWR", "MR", "TOD", "LIV", "OVR", "SERVO",
    "PREV", "res", "res", "res", "res", "res", "MODR",
]

ISSUE_LABELS = {
    "low_voltage": "Low Voltage",
    "high_voltage": "High Voltage",
    "high_current": "High Current / Power Theft",
    "low_current": "Low Current",
    "mcb_trip": "MCB Trip",
    "relay_failure": "Relay Failure",
    "meter_comm_failure": "MeterComm Failure",
    "manual_operation": "Manual Operation",
    "panel_door_open": "Panel Door Open",
}


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def decode_faults(fault_val: Any) -> set:
    if fault_val is None or fault_val == "":
        return set()
    try:
        fault_int = int(float(fault_val))
    except (ValueError, TypeError):
        return set()
    return {name for i, name in enumerate(FAULT_TYPES) if (fault_int >> i) & 1}


def query_entities(
    client: ThingsBoardClient,
    entity_filter: Dict[str, Any],
    attr_keys: Optional[List[str]] = None,
    ts_keys: Optional[List[str]] = None,
    retries: int = 4,
) -> List[Dict[str, Any]]:
    """Executes ThingsBoard /api/entitiesQuery/find with retries."""
    payload = {
        "entityFilter": entity_filter,
        "keyFilters": [],
        "entityFields": [
            {"type": "ENTITY_FIELD", "key": "name"},
            {"type": "ENTITY_FIELD", "key": "label"},
            {"type": "ENTITY_FIELD", "key": "type"},
        ],
        "latestValues": (
            [{"type": "ATTRIBUTE", "key": k} for k in (attr_keys or [])]
            + [{"type": "TIME_SERIES", "key": k} for k in (ts_keys or [])]
        ),
        "pageLink": {
            "pageSize": 5000,
            "page": 0,
            "sortOrder": {"key": {"type": "ENTITY_FIELD", "key": "name"}, "direction": "ASC"},
        },
    }
    url = f"{client.host}/api/entitiesQuery/find"
    for attempt in range(1, retries + 1):
        try:
            res = client.session.post(url, json=payload, timeout=30)
            if res.status_code == 200:
                return res.json().get("data", [])
            logger.warning(f"entitiesQuery attempt {attempt}/{retries} failed: HTTP {res.status_code}")
        except Exception as e:
            logger.warning(f"entitiesQuery attempt {attempt}/{retries} error: {e}")
        time.sleep(0.75 * attempt)
    raise RuntimeError("Failed to query ThingsBoard entitiesQuery/find after retries.")


def fetch_bajaj_ccms_data(install_type_filter: str = "ALL") -> Dict[str, Any]:
    """Fetches CCMS Panel View hierarchy & telemetry for Bajaj Electricals Ltd."""
    client = ThingsBoardClient()
    if not client.login():
        raise ConnectionError("Failed to authenticate with ThingsBoard API.")

    regions = query_entities(
        client,
        {
            "type": "assetSearchQuery",
            "rootEntity": {"entityType": "CUSTOMER", "id": BAJAJ_CUSTOMER_ID},
            "direction": "FROM",
            "maxLevel": 1,
            "fetchLastLevelOnly": False,
            "relationType": "Contains",
            "assetTypes": ["region"],
        },
    )
    logger.info(f"Found {len(regions)} regions under {PROJECT_NAME}.")

    ist = timezone(timedelta(hours=5, minutes=30))
    now_dt = datetime.now(ist)
    today_start_ms = int(datetime(now_dt.year, now_dt.month, now_dt.day, 0, 0, 0, tzinfo=ist).timestamp() * 1000)
    now_sec = time.time()

    filter_mode = install_type_filter.strip().upper()
    records: List[Dict[str, Any]] = []

    for reg in regions:
        reg_id = reg["entityId"]["id"]
        reg_name = reg["latest"]["ENTITY_FIELD"]["name"]["value"]

        ccms_items = query_entities(
            client,
            {
                "type": "assetSearchQuery",
                "rootEntity": {"entityType": "ASSET", "id": reg_id},
                "direction": "FROM",
                "maxLevel": 5,
                "fetchLastLevelOnly": False,
                "relationType": "Contains",
                "assetTypes": ["ccms", "smslc"],
            },
            attr_keys=ATTR_KEYS,
            ts_keys=TS_KEYS,
        )

        for item in ccms_items:
            latest = item.get("latest", {})
            ef = latest.get("ENTITY_FIELD", {})
            attrs = latest.get("ATTRIBUTE", {})
            ts = latest.get("TIME_SERIES", {})

            def a_val(k: str) -> Any:
                return attrs.get(k, {}).get("value")

            def t_val(k: str) -> Any:
                return ts.get(k, {}).get("value")

            def t_ts(k: str) -> int:
                return int(ts.get(k, {}).get("ts") or 0)

            itype = str(a_val("installType") or "").strip().upper() or "NOT_SET"
            if filter_mode in ("RF", "GF") and itype != filter_mode:
                continue

            systime_raw = _safe_float(t_val("systime"))
            systime_ts_ms = t_ts("systime")
            sys_sec = 0.0
            if systime_raw is not None:
                sys_sec = systime_raw / 1000.0 if systime_raw > 100_000_000_000 else systime_raw

            pkt_val = _safe_int(t_val("pkt"))
            pkt_ts_ms = t_ts("pkt")
            fault_val = t_val("fault")
            fault_ts_ms = t_ts("fault")
            rly = _safe_int(t_val("rly"))

            rw_raw = _safe_float(t_val("rw")) or 0.0
            yw_raw = _safe_float(t_val("yw")) or 0.0
            bw_raw = _safe_float(t_val("bw")) or 0.0
            has_kw_overflow = any(x > 500_000 for x in (rw_raw, yw_raw, bw_raw))
            rw_clean = 0.0 if rw_raw > 500_000 else rw_raw
            yw_clean = 0.0 if yw_raw > 500_000 else yw_raw
            bw_clean = 0.0 if bw_raw > 500_000 else bw_raw

            today_start_sec = today_start_ms / 1000.0
            last_ts_sec = max(
                sys_sec,
                systime_ts_ms / 1000.0 if systime_ts_ms else 0.0,
                pkt_ts_ms / 1000.0 if pkt_ts_ms else 0.0,
                fault_ts_ms / 1000.0 if fault_ts_ms else 0.0,
            )

            # Classify status:
            # - Do not count today/current-date (IST) offline or PF panels as Offline; move/add them to Online
            # - Only prior-date pkt == 8 remains Offline (PF) (PF Prior); prior-date stale panels remain Offline
            is_today_telemetry = last_ts_sec >= today_start_sec
            is_within_24h = bool(sys_sec and (now_sec - sys_sec) < THRESHOLD_24H_SEC)
            is_pf_today = (pkt_val == 8 and pkt_ts_ms >= today_start_ms)

            if pkt_val == 8 and not is_pf_today:
                status = "OFFLINE_PF_PRIOR"
                dash_bucket = "Offline (PF)"
                relay_state = "Power Failure"
            elif pkt_val != 8 and not (is_within_24h or is_today_telemetry):
                status = "OFFLINE"
                dash_bucket = "Offline"
                relay_state = "Offline"
            elif rly == 0 or (rly == 2 and rw_clean < 10 and yw_clean < 10 and bw_clean < 10):
                status = "ONLINE"
                dash_bucket = "CCMS OFF"
                relay_state = "OFF"
            else:
                status = "ONLINE"
                dash_bucket = "CCMS ON"
                relay_state = "ON"

            alerts = decode_faults(fault_val)
            dev_issues = {
                "low_voltage": bool(alerts & {"RVL", "YVL", "BVL"}),
                "high_voltage": bool(alerts & {"RVH", "YVH", "BVH"}),
                "power_failure": (status == "OFFLINE_PF_PRIOR"),
                "high_current": bool(alerts & {"RCH", "YCH", "BCH"}),
                "low_current": bool(alerts & {"RCL", "YCL", "BCL"}),
                "mcb_trip": "MCB" in alerts,
                "relay_failure": bool(alerts & {"RCF", "YCF", "BCF"}),
                "meter_comm_failure": "MTR" in alerts,
                "manual_operation": "BPS" in alerts,
                "panel_door_open": ("TPR" in alerts) and (status != "OFFLINE"),
            }

            last_received_ist = (
                datetime.fromtimestamp(last_ts_sec, tz=ist).strftime("%Y-%m-%d %H:%M:%S")
                if last_ts_sec > 0
                else "-"
            )

            days_offline_str = "-"
            is_offline_gt_7 = False
            is_offline_pf_gt_7 = False
            if status != "ONLINE":
                if last_ts_sec > 0:
                    diff_sec = max(0.0, now_sec - last_ts_sec)
                    days_val = diff_sec / 86400.0
                    rounded_days = int(round(days_val))
                    days_offline_str = (
                        f"{max(1, int(diff_sec // 3600))} Hours"
                        if rounded_days == 0
                        else f"{rounded_days} Days"
                    )
                    if days_val > 7.0:
                        if status == "OFFLINE":
                            is_offline_gt_7 = True
                        else:
                            is_offline_pf_gt_7 = True
                else:
                    days_offline_str = "1+ Days" if status == "OFFLINE_PF_PRIOR" else "Today"

            active_issues = [lbl for key, lbl in ISSUE_LABELS.items() if dev_issues.get(key)]
            if is_offline_gt_7:
                active_issues.append("Offline (>7 Days)")
            if is_offline_pf_gt_7:
                active_issues.append("Offline PF (>7 Days)")
            if has_kw_overflow:
                active_issues.append("Meter Power Overflow/Wrap")

            lat = a_val("slatitude") or a_val("latitude")
            lon = a_val("slongitude") or a_val("longitude")
            lat_lon = f"{lat}, {lon}" if (lat not in (None, "") and lon not in (None, "")) else "-"

            rv_v = round((_safe_float(t_val("rv")) or 0.0) / 1000.0, 2) if t_val("rv") not in (None, "") else None
            yv_v = round((_safe_float(t_val("yv")) or 0.0) / 1000.0, 2) if t_val("yv") not in (None, "") else None
            bv_v = round((_safe_float(t_val("bv")) or 0.0) / 1000.0, 2) if t_val("bv") not in (None, "") else None
            ri_a = round((_safe_float(t_val("ri")) or 0.0) / 1000.0, 2) if t_val("ri") not in (None, "") else None
            yi_a = round((_safe_float(t_val("yi")) or 0.0) / 1000.0, 2) if t_val("yi") not in (None, "") else None
            bi_a = round((_safe_float(t_val("bi")) or 0.0) / 1000.0, 2) if t_val("bi") not in (None, "") else None

            rw_kw = None if rw_raw > 500_000 else (round(rw_raw / 1000.0, 3) if t_val("rw") not in (None, "") else None)
            yw_kw = None if yw_raw > 500_000 else (round(yw_raw / 1000.0, 3) if t_val("yw") not in (None, "") else None)
            bw_kw = None if bw_raw > 500_000 else (round(bw_raw / 1000.0, 3) if t_val("bw") not in (None, "") else None)
            total_kw = (
                None
                if has_kw_overflow
                else (
                    round((rw_clean + yw_clean + bw_clean) / 1000.0, 3)
                    if any(t_val(k) not in (None, "") for k in ("rw", "yw", "bw"))
                    else None
                )
            )
            tkva_raw = _safe_float(t_val("tkva"))
            tkva_kva = None if (tkva_raw is None or tkva_raw > 500_000) else round(tkva_raw / 1000.0, 3)
            kwh_val = round((_safe_float(t_val("kwh")) or 0.0) / 1000.0, 2) if t_val("kwh") not in (None, "") else None
            kvah_val = round((_safe_float(t_val("kvah")) or 0.0) / 1000.0, 2) if t_val("kvah") not in (None, "") else None

            records.append({
                "id": item["entityId"]["id"],
                "name": str(ef.get("name", {}).get("value") or ""),
                "label": str(ef.get("label", {}).get("value") or ""),
                "install_type": itype,
                "region": reg_name,
                "zone": str(a_val("zoneName") or "-"),
                "ward": str(a_val("wardName") or "-"),
                "location": str(a_val("location") or "-"),
                "status": status,
                "dash_bucket": dash_bucket,
                "relay_state": relay_state,
                "connected_lamps": _safe_int(t_val("connectedLamps")) or 0,
                "last_received_date": last_received_ist,
                "days_offline": days_offline_str,
                "rv_v": rv_v, "yv_v": yv_v, "bv_v": bv_v,
                "ri_a": ri_a, "yi_a": yi_a, "bi_a": bi_a,
                "rw_kw": rw_kw, "yw_kw": yw_kw, "bw_kw": bw_kw,
                "total_kw": total_kw, "tkva_kva": tkva_kva,
                "rpf": round((_safe_float(t_val("rpf")) or 0.0) / 100.0, 2) if t_val("rpf") not in (None, "") else None,
                "ypf": round((_safe_float(t_val("ypf")) or 0.0) / 100.0, 2) if t_val("ypf") not in (None, "") else None,
                "bpf": round((_safe_float(t_val("bpf")) or 0.0) / 100.0, 2) if t_val("bpf") not in (None, "") else None,
                "freq_hz": _safe_float(t_val("freq")),
                "kwh": kwh_val, "kvah": kvah_val,
                "rssi": _safe_int(t_val("rssi")),
                "ctemp_c": _safe_float(t_val("ctemp")),
                "fault_codes": sorted(alerts),
                "dev_issues": dev_issues,
                "active_issues": active_issues,
                "is_offline_gt_7": is_offline_gt_7,
                "is_offline_pf_gt_7": is_offline_pf_gt_7,
                "lat_lon": lat_lon,
            })

    records.sort(key=lambda r: (r["region"], r["zone"], r["ward"], r["name"]))
    return _build_summary(records, now_dt, filter_mode)


def _new_agg(name: str, parent_region: Optional[str] = None) -> Dict[str, Any]:
    d: Dict[str, Any] = {
        "name": name,
        "total": 0, "rf": 0, "gf": 0,
        "online": 0, "ccms_on": 0, "ccms_off": 0,
        "offline": 0, "offline_pf_today": 0, "offline_pf_prior": 0, "offline_pf": 0,
        "offline_gt_7_days": 0, "offline_pf_gt_7_days": 0,
        "connected_lamps": 0, "online_kw": 0.0, "total_kwh": 0.0,
        "low_voltage": 0, "high_voltage": 0, "power_failure": 0,
        "high_current": 0, "low_current": 0, "mcb_trip": 0,
        "relay_failure": 0, "meter_comm_failure": 0,
        "manual_operation": 0, "panel_door_open": 0,
    }
    if parent_region is not None:
        d["region"] = parent_region
    return d


def _finalize_scores(d: Dict[str, Any]) -> None:
    tot = d["total"]
    if tot > 0:
        d["performance_score"] = round(((d["online"] + d["offline_pf_today"]) / tot) * 100.0, 2)
        pen = (d["offline"] * 1) + (d["high_current"] * 10) + (d["mcb_trip"] * 5) + (d["meter_comm_failure"] * 5)
        d["penalty_points"] = pen
        d["kpi_score"] = max(0.0, round(100.0 - (pen / tot * 100.0), 2))
    else:
        d["performance_score"] = 0.0
        d["penalty_points"] = 0
        d["kpi_score"] = 0.0
    d["online_kw"] = round(d["online_kw"], 2)
    d["total_kwh"] = round(d["total_kwh"], 2)


def _build_summary(records: List[Dict[str, Any]], now_dt: datetime, filter_mode: str) -> Dict[str, Any]:
    regions_agg: Dict[str, Dict[str, Any]] = {}
    zones_agg: Dict[tuple, Dict[str, Any]] = {}
    overall = _new_agg(f"TOTAL ({PROJECT_NAME})")

    for r in records:
        reg = r["region"]
        zkey = (reg, r["zone"])
        if reg not in regions_agg:
            regions_agg[reg] = _new_agg(reg)
        if zkey not in zones_agg:
            zones_agg[zkey] = _new_agg(r["zone"], parent_region=reg)

        for target in (regions_agg[reg], zones_agg[zkey], overall):
            target["total"] += 1
            if r["install_type"] == "RF":
                target["rf"] += 1
            elif r["install_type"] == "GF":
                target["gf"] += 1

            if r["dash_bucket"] == "CCMS ON":
                target["online"] += 1
                target["ccms_on"] += 1
            elif r["dash_bucket"] == "CCMS OFF":
                target["online"] += 1
                target["ccms_off"] += 1
            elif r["dash_bucket"] == "Offline":
                target["offline"] += 1
            else:
                target["offline_pf"] += 1
                if r["status"] == "OFFLINE_PF_TODAY":
                    target["offline_pf_today"] += 1
                else:
                    target["offline_pf_prior"] += 1

            if r["is_offline_gt_7"]:
                target["offline_gt_7_days"] += 1
            if r["is_offline_pf_gt_7"]:
                target["offline_pf_gt_7_days"] += 1

            target["connected_lamps"] += r["connected_lamps"]
            if r["status"] == "ONLINE" and r["total_kw"] is not None:
                target["online_kw"] += r["total_kw"]
            if r["kwh"] is not None:
                target["total_kwh"] += r["kwh"]

            for ik in (
                "low_voltage", "high_voltage", "power_failure",
                "high_current", "low_current", "mcb_trip",
                "relay_failure", "meter_comm_failure",
                "manual_operation", "panel_door_open",
            ):
                if r["dev_issues"].get(ik):
                    target[ik] += 1

    _finalize_scores(overall)
    region_list = sorted(regions_agg.values(), key=lambda x: x["total"], reverse=True)
    for item in region_list:
        _finalize_scores(item)
    zone_list = sorted(zones_agg.values(), key=lambda x: (x["region"], -x["total"], x["name"]))
    for item in zone_list:
        _finalize_scores(item)

    proj_title = f"{PROJECT_NAME} ({filter_mode})" if filter_mode in ("RF", "GF") else PROJECT_NAME

    issues = {
        "low_voltage": overall["low_voltage"],
        "high_voltage": overall["high_voltage"],
        "power_failure": overall["offline_pf"],
        "high_current": overall["high_current"],
        "low_current": overall["low_current"],
        "mcb_trip": overall["mcb_trip"],
        "relay_failure": overall["relay_failure"],
        "meter_comm_failure": overall["meter_comm_failure"],
        "manual_operation": overall["manual_operation"],
        "panel_door_open": overall["panel_door_open"],
        "offline_gt_7_days": overall["offline_gt_7_days"],
        "offline_pf_gt_7_days": overall["offline_pf_gt_7_days"],
    }

    return {
        "generated_at_ist": now_dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "records": records,
        "zones": zone_list,
        "overall": overall,
        "installation_report": {
            "project_name": proj_title,
            "performance_score": overall["performance_score"],
            "kpi_score": overall["kpi_score"],
            "penalty_points": overall["penalty_points"],
            "offline_gt_7_days": overall["offline_gt_7_days"],
            "offline_pf_gt_7_days": overall["offline_pf_gt_7_days"],
            "total_panels": overall["total"],
            "regions": region_list,
            "combined": {
                "online": overall["online"],
                "offline": overall["offline"],
                "offline_pf_today": overall["offline_pf_today"],
                "offline_pf_prior": overall["offline_pf_prior"],
                "offline_pf": overall["offline_pf"],
                "total": overall["total"],
            },
            "issues": issues,
            "affected_panels": [r for r in records if r["active_issues"] or r["status"] != "ONLINE"],
        },
        "historical_offline_data": [],
        "alarms": [],
        "summary": {
            "total_devices": overall["total"],
            "online_devices": overall["online"],
            "offline_devices": overall["offline"],
            "active_alarms": 0,
        },
    }


def export_bajaj_excel(data: Dict[str, Any], output_path: Path) -> Path:
    """Exports Region Wise Status, Zone Wise Status, All Panels Telemetry, and Issues to Excel."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    total_font = Font(name="Calibri", size=10, bold=True, color="000000")
    data_font = Font(name="Calibri", size=10)
    link_font = Font(name="Calibri", size=10, color="0000FF", underline="single")
    thin = Side(style="thin", color="CBD5E0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def write_sheet(title: str, headers: List[str], rows: List[List[Any]], total_row_idx: Optional[int] = None, link_col: Optional[int] = None) -> None:
        ws = wb.create_sheet(title=title)
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
        ws.row_dimensions[1].height = 28

        for r_idx, row in enumerate(rows, start=2):
            ws.append(row)
            is_tot = (total_row_idx is not None and r_idx == total_row_idx)
            for c_idx, cell in enumerate(ws[r_idx], start=1):
                cell.font = total_font if is_tot else data_font
                cell.border = border
                if is_tot:
                    cell.fill = total_fill
                cell.alignment = Alignment(horizontal="left" if c_idx <= 2 else "center", vertical="center")
            if link_col and not is_tot:
                val = ws.cell(row=r_idx, column=link_col).value
                if val and val != "-" and "," in str(val):
                    parts = [p.strip() for p in str(val).split(",")]
                    if len(parts) == 2:
                        try:
                            lat_f, lon_f = float(parts[0]), float(parts[1])
                            c = ws.cell(row=r_idx, column=link_col)
                            c.hyperlink = f"https://www.google.com/maps?q={lat_f},{lon_f}"
                            c.font = link_font
                        except ValueError:
                            pass
            ws.row_dimensions[r_idx].height = 20

        ws.freeze_panes = "A2"
        for col in ws.columns:
            max_len = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[get_column_letter(col[0].column)].width = min(max(max_len + 4, 12), 42)

    agg_headers = [
        "Region", "Total Panels", "RF", "GF", "Online (24h)", "CCMS ON", "CCMS OFF",
        "Offline (24h)", "PF (Today)", "PF (Prior)", "PF Total",
        "Perf Score (%)", "KPI Score (%)", "Offline >7d", "PF >7d",
        "Connected Lamps", "Online Load (kW)", "Cum. Energy (kWh)",
        "MCB Trip", "High Current", "Low Voltage", "High Voltage", "Door Open",
    ]

    def agg_row(d: Dict[str, Any], include_region: bool = False) -> List[Any]:
        prefix = [d["region"], d["name"]] if include_region else [d["name"]]
        return prefix + [
            d["total"], d["rf"], d["gf"], d["online"], d["ccms_on"], d["ccms_off"],
            d["offline"], d["offline_pf_today"], d["offline_pf_prior"], d["offline_pf"],
            d["performance_score"], d["kpi_score"], d["offline_gt_7_days"], d["offline_pf_gt_7_days"],
            d["connected_lamps"], d["online_kw"], d["total_kwh"],
            d["mcb_trip"], d["high_current"], d["low_voltage"], d["high_voltage"], d["panel_door_open"],
        ]

    inst = data["installation_report"]
    reg_rows = [agg_row(r) for r in inst["regions"]] + [agg_row(data["overall"])]
    write_sheet("Region Wise Status", agg_headers, reg_rows, total_row_idx=len(reg_rows) + 1)

    zone_headers = ["Region", "Zone / ULB"] + agg_headers[1:]
    zone_rows = [agg_row(z, include_region=True) for z in data["zones"]]
    write_sheet("Zone Wise Status", zone_headers, zone_rows)

    panel_headers = [
        "Panel Name", "Label", "Install Type", "Region", "Zone / ULB", "Ward",
        "Location", "CCMS View Status", "Relay State", "Connected Lamps",
        "Last Telemetry (IST)", "Days Offline",
        "R Volt (V)", "Y Volt (V)", "B Volt (V)",
        "R Curr (A)", "Y Curr (A)", "B Curr (A)",
        "R Power (kW)", "Y Power (kW)", "B Power (kW)", "Total Power (kW)", "Total kVA",
        "R PF", "Y PF", "B PF", "Freq (Hz)", "Cum. Energy (kWh)", "Cum. kVAh",
        "RSSI", "Temp (C)", "Active Issues", "Fault Codes", "Lat / Lon",
    ]

    def panel_row(p: Dict[str, Any]) -> List[Any]:
        return [
            p["name"], p["label"], p["install_type"], p["region"], p["zone"], p["ward"],
            p["location"], p["dash_bucket"], p["relay_state"], p["connected_lamps"],
            p["last_received_date"], p["days_offline"],
            p["rv_v"], p["yv_v"], p["bv_v"],
            p["ri_a"], p["yi_a"], p["bi_a"],
            p["rw_kw"], p["yw_kw"], p["bw_kw"], p["total_kw"], p["tkva_kva"],
            p["rpf"], p["ypf"], p["bpf"], p["freq_hz"], p["kwh"], p["kvah"],
            p["rssi"], p["ctemp_c"],
            ", ".join(p["active_issues"]) if p["active_issues"] else "-",
            ", ".join(p["fault_codes"]) if p["fault_codes"] else "-",
            p["lat_lon"],
        ]

    all_rows = [panel_row(p) for p in data["records"]]
    write_sheet("All Panels Telemetry", panel_headers, all_rows, link_col=len(panel_headers))

    issue_rows = [panel_row(p) for p in data["records"] if p["active_issues"] or p["status"] != "ONLINE"]
    write_sheet("Issues & Offline Panels", panel_headers, issue_rows, link_col=len(panel_headers))

    wb.save(output_path)
    return output_path


def print_summary(data: Dict[str, Any]) -> None:
    inst = data["installation_report"]
    comb = inst["combined"]
    print("\n" + "=" * 116)
    print(
        f"⚡ {inst['project_name'].upper()} CCMS PANEL VIEW REPORT | "
        f"PERF: {inst['performance_score']}% | KPI (excl. PF): {inst['kpi_score']}%"
    )
    print("=" * 116)
    print(f"{'Region':<18} | {'RF':<5} | {'GF':<5} | {'Online':<7} | {'ON':<6} | {'OFF':<5} | {'Offline':<7} | {'PF(Today)':<9} | {'PF(Prior)':<9} | {'Total':<6} | {'Load (kW)':<10}")
    print("-" * 116)
    for r in inst["regions"]:
        print(
            f"{r['name']:<18} | {r['rf']:<5} | {r['gf']:<5} | {r['online']:<7} | {r['ccms_on']:<6} | {r['ccms_off']:<5} | "
            f"{r['offline']:<7} | {r['offline_pf_today']:<9} | {r['offline_pf_prior']:<9} | {r['total']:<6} | {r['online_kw']:<10}"
        )
    print("-" * 116)
    ov = data["overall"]
    print(
        f"{'TOTAL':<18} | {ov['rf']:<5} | {ov['gf']:<5} | {comb['online']:<7} | {ov['ccms_on']:<6} | {ov['ccms_off']:<5} | "
        f"{comb['offline']:<7} | {comb['offline_pf_today']:<9} | {comb['offline_pf_prior']:<9} | {comb['total']:<6} | {ov['online_kw']:<10}"
    )
    print("=" * 116 + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Standalone Bajaj Electricals Ltd CCMS Telemetry & Email Report")
    parser.add_argument("--install-type", choices=["ALL", "RF", "GF", "all", "rf", "gf"], default="ALL", help="Filter panels by installType (default: ALL)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch data and save Excel/HTML preview without sending email")
    parser.add_argument("--send-now", action="store_true", help="Fetch data and send email immediately")
    parser.add_argument("--to", type=str, default=",".join(DEFAULT_RECIPIENTS), help="Override recipient email(s), comma-separated")
    parser.add_argument("--bcc", type=str, default="", help="Optional BCC email(s) (default: none)")
    parser.add_argument("--excel-out", type=str, default="bajaj_electricals_telemetry_data.xlsx", help="Output Excel filename")
    parser.add_argument("--html-out", type=str, default="bajaj_electricals_report_preview.html", help="Output HTML preview filename")
    args = parser.parse_args()

    tb_missing = Config.validate(check_smtp=False, check_tb=True)
    if tb_missing:
        raise RuntimeError(f"Missing ThingsBoard credentials: {', '.join(tb_missing)}")

    data = fetch_bajaj_ccms_data(install_type_filter=args.install_type)
    print_summary(data)

    excel_path = export_bajaj_excel(data, BASE_DIR / args.excel_out)
    logger.info(f"Saved Excel report: {excel_path}")

    html_report = generate_html_report(data)
    html_path = BASE_DIR / args.html_out
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_report)
    logger.info(f"Saved HTML preview: {html_path}")

    if args.dry_run or not args.send_now:
        logger.info("Dry-run / preview mode: email sending skipped. Pass --send-now to send email.")
        return

    smtp_missing = [k for k in Config.validate(check_smtp=True, check_tb=False) if k != "RECIPIENT_EMAILS"]
    if smtp_missing:
        raise RuntimeError(f"Missing SMTP credentials: {', '.join(smtp_missing)}")

    recipients = [r.strip() for r in args.to.split(",") if r.strip()]
    bcc_recipients = [r.strip() for r in args.bcc.split(",") if r.strip()]

    mailer = EmailSender(enable_threading=False)
    subject = f"[{data['installation_report']['project_name']} Panel Report] Telemetry & Region-Wise Status Report"
    logger.info(f"Sending email ONLY to: {', '.join(recipients)}" + (f" (BCC: {', '.join(bcc_recipients)})" if bcc_recipients else " (BCC: none)"))

    ok = mailer.send_email(
        recipients=recipients,
        subject=subject,
        html_content=html_report,
        attachment_paths=[str(excel_path)],
        bcc_recipients=bcc_recipients,
        enable_threading=False,
    )
    if not ok:
        sys.exit(1)
    logger.info("Bajaj Electricals Ltd report sent successfully!")


if __name__ == "__main__":
    main()
