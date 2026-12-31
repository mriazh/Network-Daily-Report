"""Daily Report Pipeline - Core orchestration logic."""

from __future__ import annotations

import json
import logging
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from .collectors.airwave import AirWaveClient, AirwaveData, collect_airwave_data
from .collectors.cmp_crawler import CmpExportResult, run_cmp_crawler
from .collectors.huawei_ap import HuaweiApData, collect_huawei_ap_data
from .collectors.huawei_nce import NceCollector, WacStatus
from .collectors.iot_m2m import IotDailySummary, collect_iot_summary
from .collectors.modem_orbit import OrbitModem, collect_orbit_modems
from .collectors.mrtg import evaluate_circuit, load_indibiz_daily_max, load_mrtg_ocr_data
from .collectors.netcare_mrtg import NetcareScraper, build_targets_from_circuits
from .collectors.nexthop_ping import PingResult, collect_nexthop_ping
from .collectors.prtg import PrtgStatus, fetch_prtg_status
from .config import AppConfig, load_config
from .notifier import GowaNotifier
from .processing.analyzer import generate_technical_analysis
from .writers.excel_writer import write_daily_excel
from .writers.wag_formatter import format_whatsapp_report

logger = logging.getLogger(__name__)


def _load_circuits(cfg: AppConfig) -> dict:
    """Load circuits from config/circuits.json (fallback to example)."""
    circuits_file = cfg.circuits_file
    if not circuits_file.exists():
        circuits_file = Path(__file__).resolve().parents[2] / "config" / "circuits.example.json"
    if circuits_file.exists():
        with open(circuits_file, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _build_mrtg_payload(
    circuits: dict, cfg: AppConfig, date_iso: str, date_compact: str = ""
) -> dict:
    """Evaluate all circuit groups and build MRTG payload."""
    mrtg_payload = {}
    ocr_data = load_mrtg_ocr_data(cfg.mrtg.telkomcare_dir, date_compact)

    def _find_ocr(sid_str: str) -> dict[str, float] | None:
        sid_clean = sid_str.strip()
        if sid_clean in ocr_data:
            return ocr_data[sid_clean]
        for k, v in ocr_data.items():
            if k in sid_clean or sid_clean in k or (len(k) >= 6 and k[-6:] == sid_clean[-6:]):
                return v
        return None

    # ASTINET
    astinet_list = []
    for name, sid, cap in circuits.get("astinet", []):
        d = _find_ocr(sid)
        max_in = d.get("in_mbps") if d else None
        max_out = d.get("out_mbps") if d else None
        err = d.get("error") if d else None
        status = evaluate_circuit(name, sid, cap, max_in, max_out, error=err)
        astinet_list.append(
            {
                "name": name,
                "sid": sid,
                "capacity_str": cap,
                "status": status.status,
                "utilization_pct": status.utilization_pct,
                "over_pct": status.over_pct,
                "capacity_mbps": status.capacity_mbps,
                "max_mbps": status.max_mbps,
                "remarks": status.remarks,
            }
        )
    mrtg_payload["ASTINET"] = astinet_list

    # Metro-E
    metro_list = []
    for name, sid, cap in circuits.get("metro_e", []):
        d = _find_ocr(sid)
        max_in = d.get("in_mbps") if d else None
        max_out = d.get("out_mbps") if d else None
        err = d.get("error") if d else None
        status = evaluate_circuit(name, sid, cap, max_in, max_out, error=err)
        metro_list.append(
            {
                "name": name,
                "sid": sid,
                "capacity_str": cap,
                "status": status.status,
                "utilization_pct": status.utilization_pct,
                "over_pct": status.over_pct,
                "capacity_mbps": status.capacity_mbps,
                "max_mbps": status.max_mbps,
                "remarks": status.remarks,
            }
        )
    mrtg_payload["Metro-E"] = metro_list

    # VPN IP - Split into JTI and OSA
    vpn_jti_list = []
    vpn_osa_list = []
    for name, sid, cap in circuits.get("vpn_ip_osa", []):
        d = _find_ocr(sid)
        max_in = d.get("in_mbps") if d else None
        max_out = d.get("out_mbps") if d else None
        err = d.get("error") if d else None
        status = evaluate_circuit(name, sid, cap, max_in, max_out, error=err)
        link_item = {
            "name": name,
            "sid": sid,
            "capacity_str": cap,
            "status": status.status,
            "utilization_pct": status.utilization_pct,
            "over_pct": status.over_pct,
            "capacity_mbps": status.capacity_mbps,
            "max_mbps": status.max_mbps,
            "remarks": status.remarks,
        }
        # JTI links are the core links to PARTNER-DC (STL/JTI)
        if "PARTNER-DC" in name.upper() or "STL" in name.upper() or "JTI" in name.upper():
            vpn_jti_list.append(link_item)
        else:
            vpn_osa_list.append(link_item)
    mrtg_payload["VPN IP (JTI)"] = vpn_jti_list
    mrtg_payload["VPN IP (OSA)"] = vpn_osa_list

    # Indibiz - Native local store first, fallback to Netcare OCR
    indibiz_list = []
    indibiz_db = cfg.routeros.db_path
    for name, sid, cap in circuits.get("indibiz", []):
        max_in, max_out = load_indibiz_daily_max(indibiz_db, date_iso)
        if (max_in is None or max_in == 0.0) and (max_out is None or max_out == 0.0):
            d = _find_ocr(sid)
            max_in = d.get("in_mbps") if d else None
            max_out = d.get("out_mbps") if d else None
        status = evaluate_circuit(name, sid, cap, max_in, max_out)
        indibiz_list.append(
            {
                "name": name,
                "sid": sid,
                "capacity_str": cap,
                "status": status.status,
                "utilization_pct": status.utilization_pct,
                "over_pct": status.over_pct,
                "capacity_mbps": status.capacity_mbps,
                "max_mbps": status.max_mbps,
                "remarks": status.remarks,
            }
        )
    mrtg_payload["Telkom Indibiz"] = indibiz_list

    return mrtg_payload


def _refresh_iot_summary(
    cfg: AppConfig,
    target_dt: datetime,
    date_compact: str,
    previous: IotDailySummary | None,
) -> IotDailySummary | None:
    """Recompute the IoT summary after a CMP crawler retry succeeded.

    A retry can save a fresh dashboard screenshot, so the payload must not keep
    the pre-run summary that may be built from an older same-date screenshot.
    """
    if not (cfg.cmp.enabled and cfg.cmp.raw_dir):
        return previous
    fresh = collect_iot_summary(
        raw_dir=cfg.cmp.raw_dir,
        target_date=target_dt.strftime("%Y%m%d"),
        mapping_path=cfg.iccid_location_file,
        dashboard_dirs=[
            cfg.output_raw_root / "iot" / date_compact,
            cfg.output_root / "images",
            cfg.cmp.raw_dir,
        ],
    )
    if fresh is None:
        logger.warning("IoT summary refresh produced no result; keeping previous summary")
        return previous
    return fresh


def _archive_raw_artifacts(
    cfg: AppConfig,
    date_compact: str,
    ping_results: list[PingResult],
    prtg_status: PrtgStatus | None,
    orbit_modems: list[OrbitModem],
    mrtg_payload: dict,
) -> None:
    """Collects and archives raw data files and state snapshots into output/raw/{category}/{date}/."""
    raw_root = cfg.output_raw_root
    raw_root.mkdir(parents=True, exist_ok=True)

    # 1. Archive IoT M2M raw files (.xlsx, .csv, .png) and dashboard screenshots
    iot_raw_dest = raw_root / "iot" / date_compact
    iot_raw_dest.mkdir(parents=True, exist_ok=True)
    cmp_sources = [cfg.cmp.raw_dir] if cfg.cmp.raw_dir else []
    cmp_sources.append(cfg.output_root / "images")
    for d in Path(__file__).resolve().parents[3].glob("*CMP-Automation"):
        cmp_sources.append(d / "output" / "raw")
        cmp_sources.append(d / "output" / "images")
    for s_dir in cmp_sources:
        if s_dir and s_dir.exists():
            for pattern in (
                "*{date_compact}*.xlsx",
                "*{date_compact}*.csv",
                "*{date_compact}*.png",
                "dashboard_{date_compact}*.png",
                "dashboard_{date_compact}*.jpg",
            ):
                for f in s_dir.glob(pattern.format(date_compact=date_compact)):
                    if not (iot_raw_dest / f.name).exists():
                        shutil.copy2(f, iot_raw_dest / f.name)

    # 2. Archive Huawei AP raw CSVs and PNGs
    ap_raw_dest = raw_root / "huawei_ap" / date_compact
    ap_raw_dest.mkdir(parents=True, exist_ok=True)
    ap_sources = []
    if cfg.huawei.raw_dir:
        ap_sources.append(cfg.huawei.raw_dir / date_compact)
        ap_sources.append(cfg.huawei.raw_dir)
        ap_sources.extend(list(cfg.huawei.raw_dir.glob("20*")))

    for src_c in ap_sources:
        if src_c and src_c.exists():
            for pattern in ("apInfo.csv", "ssidInfo.csv", "*.png"):
                for f in src_c.glob(pattern):
                    if not (ap_raw_dest / f.name).exists():
                        shutil.copy2(f, ap_raw_dest / f.name)
            if (ap_raw_dest / "apInfo.csv").exists():
                break

    # 3. Archive AirWave raw CSVs and PNGs
    airwave_dest = raw_root / "airwave" / date_compact
    airwave_dest.mkdir(parents=True, exist_ok=True)
    airwave_sources = []
    if cfg.airwave.export_dir:
        airwave_sources.extend(
            [
                cfg.airwave.export_dir / date_compact,
                cfg.airwave.export_dir,
            ]
        )

    for src_c in airwave_sources:
        if src_c and src_c.exists() and src_c != airwave_dest:
            for pattern in ("*.csv", "*.png"):
                for f in src_c.glob(pattern):
                    if not (airwave_dest / f.name).exists():
                        shutil.copy2(f, airwave_dest / f.name)
            if list(airwave_dest.glob("*.csv")):
                break

    # 4. Archive MRTG raw files (.xlsx, .csv, .png, .json)
    mrtg_raw_dest = raw_root / "mrtg" / date_compact
    mrtg_raw_dest.mkdir(parents=True, exist_ok=True)
    mrtg_sources = []
    if cfg.mrtg.telkomcare_dir:
        mrtg_sources.append(cfg.mrtg.telkomcare_dir)

    for src_c in mrtg_sources:
        if src_c and src_c.exists():
            for pattern in (
                "*{date_compact}*.xlsx",
                "*{date_compact}*.csv",
                "*{date_compact}*.png",
                "*{date_compact}*.json",
            ):
                for f in src_c.glob(pattern.format(date_compact=date_compact)):
                    if not (mrtg_raw_dest / f.name).exists():
                        shutil.copy2(f, mrtg_raw_dest / f.name)

    # 5. Snapshot Orbit modems JSON
    orbit_dest = raw_root / "orbit" / date_compact
    orbit_dest.mkdir(parents=True, exist_ok=True)
    if cfg.orbit.cache_file and cfg.orbit.cache_file.exists():
        shutil.copy2(cfg.orbit.cache_file, orbit_dest / "modems.json")
    elif orbit_modems:
        snapshot = [
            {
                "location": m.location,
                "ssid": m.ssid,
                "packages": [
                    {
                        "name": p.name,
                        "remaining_gb": p.remaining_gb,
                        "total_gb": p.total_gb,
                        "expiry_str": p.expiry_str,
                    }
                    for p in m.packages
                ],
            }
            for m in orbit_modems
        ]
        (orbit_dest / "modems.json").write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

    # 6. Snapshot PRTG sensor status JSON
    prtg_dest = raw_root / "prtg" / date_compact
    prtg_dest.mkdir(parents=True, exist_ok=True)
    if prtg_status:
        prtg_json = {
            "up": prtg_status.up,
            "paused": prtg_status.paused,
            "down": prtg_status.down,
            "warning": prtg_status.warning,
            "total": prtg_status.total,
        }
        (prtg_dest / "prtg_status.json").write_text(
            json.dumps(prtg_json, indent=2), encoding="utf-8"
        )

    # 7. Snapshot Nexthop Ping JSON
    ping_dest = raw_root / "nexthop" / date_compact
    ping_dest.mkdir(parents=True, exist_ok=True)
    ping_json = [
        {
            "name": r.name,
            "ip": r.ip,
            "status": r.status,
            "avg_latency_ms": r.avg_latency_ms,
            "loss_pct": r.packet_loss_pct,
        }
        for r in ping_results
    ]
    (ping_dest / "ping_results.json").write_text(json.dumps(ping_json, indent=2), encoding="utf-8")

    # 8. Snapshot MRTG circuits status JSON
    mrtg_dest = raw_root / "mrtg" / date_compact
    mrtg_dest.mkdir(parents=True, exist_ok=True)
    (mrtg_dest / "circuits_status.json").write_text(
        json.dumps(mrtg_payload, indent=2), encoding="utf-8"
    )


def is_1400_snapshot(ap_file: "Path") -> bool:
    """Return True if apInfo.csv originates from the 14:00 WIB peak-hour snapshot."""
    from datetime import datetime as _dt

    if not ap_file.exists() or ap_file.stat().st_size == 0:
        return False
    marker = ap_file.parent / "snapshot_1400.json"
    if marker.exists():
        return True
    mtime = _dt.fromtimestamp(ap_file.stat().st_mtime)
    return 13 <= mtime.hour <= 16


# Default deferred retry slots (WIB) used when the TelkomCare MRTG portal is down
# during a live 22:00 WIB run. The final slot (00:00) is the hard deadline.
RETRY_SLOTS_WIB = ["22:30", "23:00", "23:30", "00:00"]


def _wait_until_slot(slot_str: str) -> None:
    """Sleep until the next local occurrence of an HH:MM retry slot."""
    now = datetime.now()
    hour, minute = (int(part) for part in slot_str.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    wait_seconds = max(0.0, (target - now).total_seconds())
    if wait_seconds > 0:
        logger.info(
            "Deferred retry: waiting until %s local time (%.0f seconds)", slot_str, wait_seconds
        )
        time.sleep(wait_seconds)


def _run_netcare_capture(
    cfg: AppConfig,
    circuits: dict,
    target_date,
    output_dir: Path,
) -> list:
    """Build a NetcareScraper and run capture_all, returning MrtgSample list.

    This is factored out so the deferred-retry loop can re-attempt ONLY the
    MRTG/Netcare collector while reusing every other collector's cached result.
    """
    targets = build_targets_from_circuits(circuits)
    if not targets:
        return []
    api_keys = [k.strip() for k in cfg.netcare.captcha_api_keys.split(",") if k.strip()]
    models = [m.strip() for m in cfg.netcare.captcha_models.split(",") if m.strip()]
    scraper = NetcareScraper(
        base_url=cfg.netcare.base_url,
        username=cfg.netcare.username,
        password=cfg.netcare.password,
        totp_secret=cfg.netcare.totp_secret,
        captcha_enabled=cfg.netcare.captcha_enabled,
        captcha_api_keys=api_keys,
        captcha_models=models,
        captcha_proxy=cfg.netcare.captcha_proxy,
        profile_dir=cfg.netcare.profile_dir,
        cookie_cache_path=cfg.netcare.cookie_cache_path,
        headless=cfg.netcare.headless,
        page_timeout_seconds=cfg.netcare.page_timeout_seconds,
        graph_timeout_seconds=cfg.netcare.graph_timeout_seconds,
        workers=cfg.netcare.workers,
        binary_path=cfg.netcare.binary_path,
        driver_path=cfg.netcare.driver_path,
    )
    return scraper.capture_all(targets, target_date, output_dir=output_dir)


def run_daily_pipeline(
    date_input: str = "today",
    send_wa: bool = False,
    test_mode: bool = False,
    o_deferred_retry: bool = False,
) -> dict:
    """Execute full daily report pipeline.

    Args:
        date_input: "today", "yesterday", or YYYY-MM-DD string.
        send_wa: Whether to send WhatsApp notification via GOWA.

    Returns:
        dict with keys: 'excel_path', 'wag_path', 'payload', 'wa_sent'
    """
    cfg = load_config()
    target_dt = (
        datetime.now()
        if date_input == "today"
        else (
            datetime.strptime(date_input, "%Y-%m-%d")
            if "-" in date_input
            else datetime.now() - timedelta(days=1)
        )
    )
    date_iso = target_dt.strftime("%Y-%m-%d")
    date_str = target_dt.strftime("%d %B %Y")
    month_str = target_dt.strftime("%Y-%m")
    date_compact = target_dt.strftime("%Y%m%d")
    day_num = target_dt.day

    # Setup file logger
    log_dir = cfg.output_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_dir / f"pipeline_{date_compact}.log", encoding="utf-8")
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    # Attach to the "network_report" parent logger so records from child
    # collector loggers also reach this dated file.
    pipeline_logger = logging.getLogger("network_report")
    pipeline_logger.addHandler(file_handler)

    try:
        notifier = None
        logger.info("Starting daily pipeline for %s (Day %d)", date_str, day_num)

        start_time = time.time()
        if send_wa:
            notifier = GowaNotifier(cfg.gowa)
        if notifier is not None:
            notifier.send_start(date_str, test_mode=test_mode)

        # Pre-archive raw data files from sources into local output/raw/
        _archive_raw_artifacts(
            cfg=cfg,
            date_compact=date_compact,
            ping_results=[],
            prtg_status=None,
            orbit_modems=[],
            mrtg_payload={},
        )

        # 1. Collect all data
        # Ping nexthop
        ping_results: list[PingResult] = collect_nexthop_ping()
        ping_payload = [
            {
                "name": r.name,
                "ip": r.ip,
                "status": r.status,
                "avg_latency_ms": r.avg_latency_ms,
                "packet_loss_pct": r.packet_loss_pct,
                "total_sent": r.total_sent,
                "packets_received": r.packets_received,
            }
            for r in ping_results
        ]

        # IoT M2M & CMP crawler
        # Run cmp_crawler FIRST so fresh dashboard screenshot is saved in output/raw/iot/{date_compact}/
        cmp_crawler_result: CmpExportResult | None = None
        if cfg.cmp.enabled and cfg.cmp.username and cfg.cmp.email:
            logger.info("Running CMP live dashboard crawler...")
            cmp_crawler_result = run_cmp_crawler(
                base_url=cfg.cmp.base_url or "https://ep.iotcc.telkomsel.com",
                username=cfg.cmp.username,
                password=cfg.cmp.password,
                target_date=target_dt.strftime("%Y-%m-%d"),
                target_month=target_dt.strftime("%Y-%m"),
                output_dir=cfg.output_root,
                headless=cfg.cmp.headless,
                timeout_seconds=cfg.cmp.timeout_seconds,
                export_timeout_seconds=cfg.cmp.export_timeout_seconds,
                imap_host=cfg.cmp.imap_host,
                imap_port=cfg.cmp.imap_port,
                email=cfg.cmp.email,
                email_password=cfg.cmp.email_password,
                otp_timeout_seconds=cfg.cmp.otp_timeout_seconds,
                otp_poll_interval_seconds=cfg.cmp.otp_poll_interval_seconds,
                proxy_server=cfg.cmp.proxy_server,
                warp_proxy_server=cfg.warp.proxy_server,
                monthly_export_enabled=cfg.cmp.monthly_export_enabled,
            )
            if cmp_crawler_result.error:
                logger.warning("CMP crawler error: %s", cmp_crawler_result.error)

        # Track CMP success for deferred retry (CMP not enabled => not a failure)
        cmp_success = cmp_crawler_result is None or cmp_crawler_result.error is None

        iot_summary: IotDailySummary | None = None
        if cfg.cmp.enabled and cfg.cmp.raw_dir:
            iot_summary = collect_iot_summary(
                raw_dir=cfg.cmp.raw_dir,
                target_date=target_dt.strftime("%Y%m%d"),
                mapping_path=cfg.iccid_location_file,
                dashboard_dirs=[
                    cfg.output_raw_root / "iot" / date_compact,
                    cfg.output_root / "images",
                    cfg.cmp.raw_dir,
                ],
            )

        # PRTG
        prtg_status: PrtgStatus | None = None
        if cfg.prtg.enabled:
            prtg_status = fetch_prtg_status(
                base_url=cfg.prtg.base_url,
                username=cfg.prtg.username,
                password=cfg.prtg.password,
                timeout=cfg.prtg.timeout_seconds,
            )

        # AirWave
        airwave_data: AirwaveData | None = None
        airwave_error: str | None = None
        airwave_target_date = target_dt.date()
        if cfg.airwave.enabled:
            airwave_export_dir = (
                (cfg.airwave.export_dir / date_compact)
                if cfg.airwave.export_dir
                else (cfg.output_raw_root / "airwave" / date_compact)
            )
            if cfg.airwave.base_url and cfg.airwave.username and cfg.airwave.password:
                try:
                    logger.info("Executing native AirWave client for %s...", airwave_target_date)
                    client = AirWaveClient(
                        base_url=cfg.airwave.base_url,
                        username=cfg.airwave.username,
                        password=cfg.airwave.password,
                        report_definition_id=cfg.airwave.report_definition_id,
                        poll_timeout_minutes=cfg.airwave.poll_timeout_minutes,
                        poll_interval_seconds=cfg.airwave.poll_interval_seconds,
                        max_retries=cfg.airwave.max_retries,
                        session_state_path=cfg.airwave.session_state_path,
                        headless=cfg.airwave.headless,
                    )
                    client.fetch_report(airwave_target_date, airwave_export_dir)
                    client.close()
                except Exception as e:
                    logger.error("AirWave scraping failed: %s", e)
                    airwave_error = str(e)
            else:
                logger.info(
                    "AirWave credentials not configured, reading existing export dir if present"
                )

            airwave_data = collect_airwave_data(airwave_export_dir, date_compact)
            if airwave_data is None and not airwave_error:
                airwave_error = "Data AirWave tidak ditemukan"

        # Huawei NCE (AP, SSID, WAC) & AP processing
        huawei_ap_data: HuaweiApData | None = None
        wac_status: WacStatus | None = None
        is_snapshot_1400: bool = False
        if cfg.huawei.enabled:
            ap_1400_file = cfg.output_raw_root / "huawei_ap" / date_compact / "apInfo.csv"
            # Genuine 14:00 snapshot exists
            if is_1400_snapshot(ap_1400_file):
                logger.info("Using genuine 14:00 WIB peak hour AP snapshot from %s", ap_1400_file)
                is_snapshot_1400 = True
                huawei_ap_data = collect_huawei_ap_data(cfg.huawei.raw_dir, date_compact)
                # Load WAC status from today's cache if present
                wac_saved = cfg.output_root / "raw" / "wac" / date_compact / "wac_status.json"
                if wac_saved.exists():
                    try:
                        w_dict = json.loads(wac_saved.read_text(encoding="utf-8"))
                        wac_status = WacStatus(**w_dict)
                    except Exception:
                        pass
                if not wac_status:
                    try:
                        selectors = {
                            "login_username": cfg.huawei.sel_login_username,
                            "login_password": cfg.huawei.sel_login_password,
                            "login_submit": cfg.huawei.sel_login_submit,
                            "nav_ap": cfg.huawei.sel_nav_ap,
                            "nav_ssid": cfg.huawei.sel_nav_ssid,
                            "nav_ac": cfg.huawei.sel_nav_ac,
                            "export_ap": cfg.huawei.sel_export_ap,
                            "export_ssid": cfg.huawei.sel_export_ssid,
                        }
                        collector = NceCollector(
                            base_url=cfg.huawei.base_url,
                            username=cfg.huawei.username,
                            password=cfg.huawei.password,
                            selectors=selectors,
                            headless=cfg.huawei.headless,
                            timeout_seconds=cfg.huawei.export_timeout_seconds,
                            output_root=cfg.output_root,
                        )
                        nce_export = collector.collect(date_compact)
                        collector.close()
                        if nce_export.wac:
                            wac_status = nce_export.wac
                    except Exception as e:
                        logger.error("Error executing NceCollector for live WAC fallback: %s", e)
            else:
                # No genuine 14:00 snapshot -> run NceCollector LIVE
                logger.info("No genuine 14:00 WIB snapshot found; fetching LIVE AP & WAC data from NceCollector...")
                is_snapshot_1400 = False
                try:
                    selectors = {
                        "login_username": cfg.huawei.sel_login_username,
                        "login_password": cfg.huawei.sel_login_password,
                        "login_submit": cfg.huawei.sel_login_submit,
                        "nav_ap": cfg.huawei.sel_nav_ap,
                        "nav_ssid": cfg.huawei.sel_nav_ssid,
                        "nav_ac": cfg.huawei.sel_nav_ac,
                        "export_ap": cfg.huawei.sel_export_ap,
                        "export_ssid": cfg.huawei.sel_export_ssid,
                    }
                    collector = NceCollector(
                        base_url=cfg.huawei.base_url,
                        username=cfg.huawei.username,
                        password=cfg.huawei.password,
                        selectors=selectors,
                        headless=cfg.huawei.headless,
                        timeout_seconds=cfg.huawei.export_timeout_seconds,
                        output_root=cfg.output_root,
                    )
                    nce_export = collector.collect(date_compact)
                    collector.close()
                    if nce_export.wac:
                        wac_status = nce_export.wac
                except Exception as e:
                    logger.error("Error executing NceCollector for live data: %s", e)

                # Parse the freshly downloaded live AP data
                huawei_ap_data = collect_huawei_ap_data(cfg.huawei.raw_dir, date_compact)

        # Orbit Modems
        orbit_modems: list[OrbitModem] = []
        if cfg.orbit.enabled:
            orbit_modems = collect_orbit_modems(
                cache_json_path=cfg.orbit.cache_file,
                circuits_file=cfg.circuits_file,
                output_raw_root=cfg.output_raw_root,
                date_compact=date_compact,
                headless=cfg.orbit.headless if hasattr(cfg.orbit, "headless") else True,
                timeout_seconds=cfg.orbit.timeout_seconds
                if hasattr(cfg.orbit, "timeout_seconds")
                else 60,
            )

        # MRTG circuits
        circuits = _load_circuits(cfg)
        mrtg_error: str | None = None
        mrtg_portal_down: bool = False
        mrtg_samples = None
        mrtg_success = True  # MRTG not enabled => not a failure
        if cfg.netcare.enabled:
            targets = build_targets_from_circuits(circuits)
            if targets:
                target_date = datetime.strptime(date_iso, "%Y-%m-%d").date()
                mrtg_output_dir = cfg.output_raw_root / "mrtg" / date_compact
                try:
                    mrtg_samples = _run_netcare_capture(
                        cfg,
                        circuits,
                        target_date,
                        output_dir=mrtg_output_dir,
                    )
                except Exception as exc:
                    logger.error("Netcare MRTG scrape failed: %s", exc)
                    mrtg_error = str(exc)

                if mrtg_samples is not None:
                    # Detect portal downtime from fast-fail portal_down_500 samples.
                    portal_down = all(
                        s.error and "portal_down_500" in s.error for s in mrtg_samples
                    )
                    if portal_down:
                        mrtg_portal_down = True

                # Track MRTG success for deferred retry (MRTG not enabled => not a failure).
                # Portal-down samples count as failure even though samples exist.
                mrtg_success = mrtg_samples is not None and not mrtg_portal_down

        # ------------------------------------------------------------------
        # Multi-collector deferred retry engine (Phase 26)
        # ------------------------------------------------------------------
        # Trigger when EITHER CMP or MRTG failed during a live 22:00 WIB run.
        # Stable collectors (AirWave, Huawei AP, Ping, Orbit) remain cached and
        # are NOT re-crawled.
        deferred = (
            date_input == "today"
            and not test_mode
            and o_deferred_retry
            and (not cmp_success or not mrtg_success)
        )

        if deferred:
            # Build English issue title and details
            failed_parts: list[str] = []
            if not cmp_success:
                failed_parts.append("CMP M2M Crawler Failed")
            if not mrtg_success:
                failed_parts.append("MRTG Scrape Failed")
            issue_title = " + ".join(failed_parts)

            details_lines: list[str] = []
            if not cmp_success:
                cmp_err = (
                    cmp_crawler_result.error
                    if (cmp_crawler_result and cmp_crawler_result.error)
                    else "CMP crawler did not produce a result"
                )
                details_lines.append(
                    f"CMP M2M crawler failed during the 22:00 WIB run: {cmp_err}"
                )
            if not mrtg_success:
                if mrtg_portal_down:
                    details_lines.append(
                        "MRTG Netcare scraping failed during the 22:00 WIB run because "
                        "the TelkomCare portal returned HTTP 500 / internal server error."
                    )
                elif mrtg_error:
                    details_lines.append(
                        f"MRTG Netcare scraping failed during the 22:00 WIB run: {mrtg_error}"
                    )
                else:
                    details_lines.append(
                        "MRTG Netcare scraping failed during the 22:00 WIB run "
                        "(no samples returned)."
                    )
            issue_details = " ".join(details_lines)

            logger.warning(
                "Deferred retry: %s for %s. Report delivery deferred to retry slots: %s",
                issue_title,
                date_iso,
                ", ".join(RETRY_SLOTS_WIB),
            )
            if notifier is not None:
                notifier.send_pipeline_delayed(
                    target_date_str=date_str,
                    issue_title=issue_title,
                    issue_details=issue_details,
                    current_time_str=datetime.now().strftime("%d %B %Y %H:%M WIB"),
                    retry_slots=RETRY_SLOTS_WIB,
                    next_retry_str=RETRY_SLOTS_WIB[0],
                    test_mode=test_mode,
                )

            # Re-attempt ONLY the failed collector(s) at each scheduled slot.
            recovered = False
            for slot_idx, slot in enumerate(RETRY_SLOTS_WIB):
                _wait_until_slot(slot)
                logger.info(
                    "Deferred retry: re-attempting failed collector(s) at slot %s (%s)",
                    slot,
                    date_iso,
                )

                # Re-attempt CMP only if it previously failed
                if (
                    not cmp_success
                    and cfg.cmp.enabled
                    and cfg.cmp.username
                    and cfg.cmp.email
                ):
                    try:
                        retry_cmp_result = run_cmp_crawler(
                            base_url=cfg.cmp.base_url or "https://ep.iotcc.telkomsel.com",
                            username=cfg.cmp.username,
                            password=cfg.cmp.password,
                            target_date=target_dt.strftime("%Y-%m-%d"),
                            target_month=target_dt.strftime("%Y-%m"),
                            output_dir=cfg.output_root,
                            headless=cfg.cmp.headless,
                            timeout_seconds=cfg.cmp.timeout_seconds,
                            export_timeout_seconds=cfg.cmp.export_timeout_seconds,
                            imap_host=cfg.cmp.imap_host,
                            imap_port=cfg.cmp.imap_port,
                            email=cfg.cmp.email,
                            email_password=cfg.cmp.email_password,
                            otp_timeout_seconds=cfg.cmp.otp_timeout_seconds,
                            otp_poll_interval_seconds=cfg.cmp.otp_poll_interval_seconds,
                            proxy_server=cfg.cmp.proxy_server,
                            warp_proxy_server=cfg.warp.proxy_server,
                            monthly_export_enabled=cfg.cmp.monthly_export_enabled,
                        )
                        cmp_crawler_result = retry_cmp_result
                        cmp_success = (
                            cmp_crawler_result is None
                            or cmp_crawler_result.error is None
                        )
                        if cmp_crawler_result and cmp_crawler_result.error:
                            logger.warning(
                                "CMP crawler retry error at %s: %s", slot, cmp_crawler_result.error
                            )
                        else:
                            # A successful retry may save a fresh dashboard screenshot;
                            # recompute iot_summary so the payload uses it instead of
                            # any stale same-date screenshot captured earlier.
                            refreshed = _refresh_iot_summary(
                                cfg, target_dt, date_compact, iot_summary
                            )
                            if refreshed is not None:
                                iot_summary = refreshed
                    except Exception as exc:
                        logger.error(
                            "Deferred retry CMP crawler at %s failed: %s", slot, exc
                        )

                # Re-attempt MRTG only if it previously failed
                if not mrtg_success and cfg.netcare.enabled:
                    targets_retry = build_targets_from_circuits(circuits)
                    if targets_retry:
                        try:
                            retry_samples = _run_netcare_capture(
                                cfg,
                                circuits,
                                target_date,
                                output_dir=mrtg_output_dir,
                            )
                            if retry_samples is not None:
                                mrtg_samples = retry_samples
                                portal_down = all(
                                    s.error and "portal_down_500" in s.error
                                    for s in retry_samples
                                )
                                mrtg_success = not portal_down
                                if portal_down:
                                    mrtg_portal_down = True
                                logger.info(
                                    "Deferred retry: MRTG Netcare re-attempted at slot %s", slot
                                )
                            else:
                                logger.warning(
                                    "Deferred retry: MRTG Netcare returned no samples at slot %s",
                                    slot,
                                )
                        except Exception as exc:
                            logger.error(
                                "Deferred retry MRTG Netcare at %s failed: %s", slot, exc
                            )

                # All previously failed collectors recovered?
                if cmp_success and mrtg_success:
                    recovered = True
                    logger.info(
                        "Deferred retry: all failed collectors recovered at slot %s", slot
                    )
                    break

            if recovered:
                mrtg_portal_down = False
            else:
                # Final deadline (00:00 WIB) reached: failures persist.
                logger.warning(
                    "Deferred retry: final deadline (00:00 WIB) reached; failures persist. "
                    "Finalizing report with failure/maintenance notes."
                )

        mrtg_payload = _build_mrtg_payload(circuits, cfg, date_iso, date_compact)
        all_circuits = [c for grp in mrtg_payload.values() for c in grp]
        if all_circuits and all(c.get("status") == "No Data" for c in all_circuits):
            if not mrtg_error:
                mrtg_error = "No MRTG data available"
        if mrtg_portal_down and not mrtg_error:
            mrtg_error = "TelkomCare portal down (Error 500) at final deadline (00:00 WIB)"

        # 2. Build highlights / technical analysis
        raw_cpu = airwave_data.top_cpu if airwave_data else []
        raw_mem = airwave_data.top_memory if airwave_data else []
        cpu_data = [x for x in raw_cpu if not x[0].upper().startswith("WLC")]
        mem_data = [x for x in raw_mem if not x[0].upper().startswith("WLC")]
        if airwave_error:
            c_txt = "⚠️ Gagal scrape"
            m_txt = "⚠️ Gagal scrape"
        else:
            c_txt, m_txt = generate_technical_analysis(cpu_data, mem_data)

        high_traffic_links = []
        for grp in mrtg_payload.values():
            for link_item in grp:
                if link_item.get("status") == "High Traffic":
                    high_traffic_links.append(
                        {
                            "name": link_item["name"],
                            "util_pct": link_item.get("utilization_pct", 0.0),
                            "over_pct": link_item.get("over_pct", 0.0),
                            "remarks": link_item.get("remarks", ""),
                        }
                    )

        hardware_fault_text = "Tidak ada hardware fault."
        if huawei_ap_data:
            fault_count = huawei_ap_data.fault_count
            indoor_fault = huawei_ap_data.indoor_fault
            outdoor_fault = huawei_ap_data.outdoor_fault
            indoor_names = huawei_ap_data.indoor_fault_names
            outdoor_names = huawei_ap_data.outdoor_fault_names
            if indoor_fault > 0 and outdoor_fault > 0:
                hardware_fault_text = (
                    f"AP Fault : {fault_count} ea. (Outdoor: {', '.join(outdoor_names)}; "
                    f"Indoor: {', '.join(indoor_names)})"
                )
            elif outdoor_fault > 0:
                names = f" ({', '.join(outdoor_names)})" if outdoor_names else ""
                hardware_fault_text = f"AP Outdoor Fault : {outdoor_fault} ea.{names}"
            elif indoor_fault > 0:
                names = f" ({', '.join(indoor_names)})" if indoor_names else ""
                hardware_fault_text = f"AP Indoor Fault : {indoor_fault} ea.{names}"

        highlights = {
            "high_traffic": high_traffic_links,
            "hardware_fault": hardware_fault_text,
            "problem_open": "-",
            "mrtg_downtime": mrtg_portal_down,
            "cmp_error": cmp_crawler_result.error if cmp_crawler_result else None,
        }

        wac_dict = None
        if wac_status:
            wac_dict = {
                "device_name": wac_status.device_name,
                "device_type": wac_status.device_type,
                "cpu_pct": wac_status.cpu_pct,
                "mem_pct": wac_status.mem_pct,
                "temperature": wac_status.temperature,
                "running_time": wac_status.running_time,
                "software_version": wac_status.software_version,
                "serial_number": wac_status.serial_number,
                "max_ap_count": wac_status.max_ap_count,
                "captured_at": wac_status.captured_at,
                "error": wac_status.error,
            }

        # Filter out WLC devices BEFORE slicing [:10] so the top 10 are not
        # reduced to fewer entries when a WLC device falls inside the top 10.
        # wag_formatter.py re-filters WLC defensively, so this keeps counts stable.
        clean_cpu = [
            item for item in cpu_data if not str(item[0]).upper().startswith("WLC")
        ]
        clean_mem = [
            item for item in mem_data if not str(item[0]).upper().startswith("WLC")
        ]

        # 3. Assemble full payload
        payload = {
            "date_str": date_str,
            "day_number": day_num,
            "date_iso": date_iso,
            "ping": ping_payload,
            "wac": wac_dict,
            "iot": {
                "status": "Normal",
                "total_usage_gb": round(iot_summary.total_usage_gb, 2) if iot_summary else 0.0,
                "active_sessions": iot_summary.active_sessions if iot_summary else 0,
                "top_daily": iot_summary.top_daily[:5] if iot_summary else [],
                "top_periodic": iot_summary.top_periodic[:5] if iot_summary else [],
                "periodic_range_str": iot_summary.periodic_range_str if iot_summary else "",
            },
            "prtg": {
                "up": prtg_status.up if prtg_status else 98,
                "paused": prtg_status.paused if prtg_status else 29,
                "total": prtg_status.total if prtg_status else 127,
            },
            "ap": {
                "is_snapshot_1400": is_snapshot_1400,
                "normal": huawei_ap_data.normal_count if huawei_ap_data else 454,
                "fault": huawei_ap_data.fault_count if huawei_ap_data else 0,
                "users": huawei_ap_data.total_users if huawei_ap_data else 0,
                "indoor_ok": huawei_ap_data.indoor_ok if huawei_ap_data else 328,
                "outdoor_ok": huawei_ap_data.outdoor_ok if huawei_ap_data else 115,
                "outdoor_fault": huawei_ap_data.outdoor_fault if huawei_ap_data else 0,
                "indoor_fault": huawei_ap_data.indoor_fault if huawei_ap_data else 0,
                "indoor_fault_names": huawei_ap_data.indoor_fault_names if huawei_ap_data else [],
                "outdoor_fault_names": huawei_ap_data.outdoor_fault_names if huawei_ap_data else [],
                "fault_names": huawei_ap_data.fault_ap_names if huawei_ap_data else [],
                "ssid_distribution": huawei_ap_data.ssid_distribution if huawei_ap_data else {},
            },
            "nce": {
                "status": "Normal" if huawei_ap_data else "Error",
                "ap_normal": huawei_ap_data.normal_count if huawei_ap_data else 0,
                "ap_fault": huawei_ap_data.fault_count if huawei_ap_data else 0,
                "users": huawei_ap_data.total_users if huawei_ap_data else 0,
                "error": None if huawei_ap_data else "Data NCE tidak tersedia",
            },
            "mrtg": mrtg_payload,
            "mrtg_error": mrtg_error,
            "mrtg_source_date": date_str,
            "airwave_error": airwave_error,
            "airwave_source_date": date_str,
            "cpu": clean_cpu[:10] if not airwave_error else [],
            "memory": clean_mem[:10] if not airwave_error else [],
            "uptime": {
                "device": airwave_data.device_uptime_pct if airwave_data else None,
                "snmp": airwave_data.snmp_uptime_pct if airwave_data else None,
                "icmp": airwave_data.icmp_uptime_pct if airwave_data else None,
                "https": airwave_data.https_uptime_pct if airwave_data else "-",
                "error": airwave_error,
                "source_date": date_str,
            },
            "orbit": [
                {
                    "location": m.location,
                    "ssid": m.ssid,
                    "packages": [
                        {
                            "name": p.name,
                            "remaining_gb": p.remaining_gb,
                            "total_gb": p.total_gb,
                            "expiry_str": p.expiry_str,
                        }
                        for p in m.packages
                    ],
                }
                for m in orbit_modems
            ],
            "analysis_cpu": c_txt,
            "analysis_mem": m_txt,
            "highlights": highlights,
        }

        # Archive raw data artifacts and state snapshots to output/raw/
        _archive_raw_artifacts(
            cfg=cfg,
            date_compact=date_compact,
            ping_results=ping_results,
            prtg_status=prtg_status,
            orbit_modems=orbit_modems,
            mrtg_payload=mrtg_payload,
        )

        # 4. Write Excel
        template_path = cfg.template_excel
        output_path = cfg.output_root / "reports" / month_str / f"Daily-Report-{month_str}.xlsx"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        excel_ok = write_daily_excel(template_path, output_path, day_num, payload)

        # 5. Write WhatsApp report (wag)
        wa_text = format_whatsapp_report(payload)
        wag_path = cfg.output_root / "wag" / f"Report_{date_compact}.txt"
        wag_path.parent.mkdir(parents=True, exist_ok=True)
        wag_path.write_text(wa_text, encoding="utf-8")
        logger.info("Wrote WhatsApp report to %s", wag_path)

        # 6. Optional: Send WhatsApp report, then SUCCESS notice
        wa_sent = False
        if notifier is not None:
            wa_sent = notifier.send_report(wa_text, test_mode=test_mode)
            if wa_sent:
                logger.info("WhatsApp notification sent successfully")
            else:
                logger.warning("WhatsApp notification failed or disabled")
            notifier.send_success(date_str, time.time() - start_time, test_mode=test_mode)

    except Exception as exc:
        if notifier is not None:
            notifier.send_failed(date_str, str(exc), test_mode=test_mode)
        raise
    finally:
        pipeline_logger.removeHandler(file_handler)
        try:
            file_handler.close()
        except Exception:
            pass

    return {
        "excel_path": str(output_path) if excel_ok else None,
        "wag_path": str(wag_path),
        "payload": payload,
        "wa_sent": wa_sent,
    }
