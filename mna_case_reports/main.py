"""CLI for generating M&A case analysis DOCX reports."""

from __future__ import annotations

from mna_weekly_tracker.provider_status import InsufficientBalance

import argparse
import json
import logging
import multiprocessing
import os
import signal
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from queue import Empty
from zoneinfo import ZoneInfo

from .case_selection import (
    CaseBrief,
    briefs_from_latest_weekly_workbook,
    choose_balanced,
    completion_briefs_from_raw_items,
    discover_backfill_cases,
    env_int,
    extended_pool_briefs,
    is_authoritative_source_url,
    is_report_completed_candidate,
    is_report_ready_candidate,
    is_report_source_linked_completed_candidate,
    is_report_source_ready_candidate,
    lightweight_weekly_candidates,
    raw_items_from_latest_weekly_workbook,
    save_manifest,
    seed_briefs,
    summarize_raw_items,
    without_historical_duplicates,
)
from .config import CATEGORY_FOLDER_NAMES, CATEGORIES
from .docx_writer import write_docx
from .report_generation import generate_article, set_progress_queue
from .recovery import restore_accepted

LOGGER = logging.getLogger(__name__)
BEIJING_TZ = ZoneInfo("Asia/Shanghai")


class CandidateTimeoutError(TimeoutError):
    pass


def configure_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(asctime)s %(levelname)s %(name)s - %(message)s")


def action_notice(message: str) -> None:
    safe = str(message).replace("\n", " ")[:1000]
    if os.getenv("GITHUB_ACTIONS") == "true":
        print(f"::notice::{safe}", flush=True)
    else:
        print(safe, flush=True)


def env_flag(name: str, *, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@contextmanager
def candidate_timeout(seconds: int, case_name: str):
    if seconds <= 0 or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _handle_timeout(_signum, _frame):
        raise CandidateTimeoutError(f"Candidate timed out after {seconds}s: {case_name}")

    previous_handler = signal.signal(signal.SIGALRM, _handle_timeout)
    previous_alarm = signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_alarm:
            signal.alarm(previous_alarm)


def ensure_category_dirs(root: Path) -> None:
    for category in CATEGORIES:
        (root / CATEGORY_FOLDER_NAMES[category]).mkdir(parents=True, exist_ok=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate weekly M&A case analysis reports in DOCX format.")
    parser.add_argument("--mode", choices=["weekly", "backfill"], default=os.getenv("REPORT_MODE", "weekly"))
    parser.add_argument("--days", type=int, default=int(os.getenv("REPORT_LOOKBACK_DAYS", "7")))
    parser.add_argument("--count", type=int, default=int(os.getenv("REPORT_COUNT", "4")))
    parser.add_argument("--min-domestic", type=int, default=int(os.getenv("REPORT_MIN_DOMESTIC", "2")))
    parser.add_argument("--output-root", default=os.getenv("REPORT_OUTPUT_ROOT", "case_reports"))
    parser.add_argument("--max-raw-items", type=int, default=int(os.getenv("REPORT_MAX_RAW_ITEMS", "450")))
    parser.add_argument("--offset", type=int, default=int(os.getenv("REPORT_OFFSET", "0")), help="Skip this many selected cases before generation; useful for batched backfills.")
    parser.add_argument("--continue-on-error", action="store_true", default=os.getenv("REPORT_CONTINUE_ON_ERROR", "1") == "1", help="Write partial outputs instead of failing the whole batch on one bad report.")
    parser.add_argument("--weekly-output-dir", default=os.getenv("REPORT_WEEKLY_OUTPUT_DIR", "outputs"), help="Directory containing weekly Excel candidate workbooks.")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def write_progress(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def candidate_pool_count(requested_count: int) -> int:
    extra = int(os.getenv("REPORT_EXTRA_CANDIDATES", "12"))
    multiplier = int(os.getenv("REPORT_CANDIDATE_MULTIPLIER", "4"))
    pool = max(requested_count, requested_count + extra, requested_count * multiplier)
    cap = int(os.getenv("REPORT_CANDIDATE_POOL_MAX", "0"))
    return min(pool, cap) if cap > 0 else pool


def max_generation_attempts(requested_count: int) -> int:
    configured = int(os.getenv("REPORT_MAX_GENERATION_ATTEMPTS", "0"))
    if configured > 0:
        return configured
    return max(requested_count + 6, requested_count * 4)


def candidate_buffer_count(requested_count: int, pool_count: int) -> int:
    configured = int(os.getenv("REPORT_READY_BUFFER_COUNT", "0"))
    if configured > 0:
        return max(requested_count, configured)
    return max(requested_count, min(pool_count, requested_count + max(4, requested_count)))


def per_candidate_timeout_seconds() -> int:
    return int(os.getenv("REPORT_PER_CANDIDATE_TIMEOUT_SECONDS", "720"))


def discovery_lookback_days(requested_days: int) -> int:
    return max(requested_days, env_int("REPORT_DISCOVERY_LOOKBACK_DAYS", 120, minimum=1))


def use_static_smoke_pool(args: argparse.Namespace, pool_count: int) -> bool:
    return (
        args.mode == "weekly"
        and args.count == 1
        and pool_count <= 1
        and env_flag("REPORT_ALLOW_STATIC_WEEKLY_POOL")
        and env_flag("REPORT_STATIC_SMOKE_FIRST", default=True)
    )


def _generate_article_worker(brief: CaseBrief, queue: multiprocessing.Queue) -> None:
    try:
        set_progress_queue(queue)
        article = generate_article(brief)
        queue.put({"type": "result", "ok": True, "article": article})
    except InsufficientBalance:
        queue.put({"type": "result", "ok": False, "balance_exhausted": True})
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        print(f"WORKER_EXCEPTION case={brief.case_name} error={str(exc)[:1000]}", flush=True)
        print(tb, flush=True)
        queue.put({"type": "result", "ok": False, "error": str(exc), "traceback": tb})


def generate_article_with_timeout(brief: CaseBrief, timeout_seconds: int) -> dict[str, object]:
    if timeout_seconds <= 0:
        return generate_article(brief)
    heartbeat_seconds = int(os.getenv("REPORT_WORKER_HEARTBEAT_SECONDS", "30"))
    allow_partial_draft = env_flag("REPORT_ALLOW_DRAFT_ON_VALIDATION_FAILURE")
    ctx = multiprocessing.get_context(os.getenv("REPORT_WORKER_START_METHOD", "fork"))
    result_queue: multiprocessing.Queue = ctx.Queue()
    process = ctx.Process(target=_generate_article_worker, args=(brief, result_queue), daemon=True)
    process.start()
    started = time.monotonic()
    deadline = started + timeout_seconds
    last_heartbeat = 0.0
    result: dict[str, object] | None = None
    partial_article: dict[str, object] | None = None
    partial_stage = ""
    while True:
        now = time.monotonic()
        elapsed = int(now - started)
        if elapsed - last_heartbeat >= heartbeat_seconds:
            last_heartbeat = elapsed
            action_notice(f"candidate_heartbeat case={brief.case_name} elapsed_s={elapsed} timeout_s={timeout_seconds} alive={process.is_alive()}")
        timeout = max(0.2, min(2.0, deadline - now))
        try:
            message = result_queue.get(timeout=timeout)
        except Empty:
            message = None
        if isinstance(message, dict):
            if message.get("type") == "event":
                action_notice(str(message.get("message") or "worker_event"))
            elif message.get("type") == "partial":
                article = message.get("article")
                if isinstance(article, dict):
                    partial_article = article
                    partial_stage = str(message.get("stage") or "partial")
                    action_notice(
                        f"candidate_partial_draft case={brief.case_name} stage={partial_stage} "
                        f"length={message.get('length')} hard={message.get('hard')} quality={message.get('quality')}"
                    )
            elif message.get("type") == "result":
                result = message
                break
        if not process.is_alive():
            break
        if time.monotonic() >= deadline:
            process.terminate()
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join(5)
            if allow_partial_draft and partial_article is not None:
                action_notice(f"candidate_timeout_returning_partial case={brief.case_name} stage={partial_stage}")
                return partial_article
            raise CandidateTimeoutError(f"Candidate worker timed out after {timeout_seconds}s: {brief.case_name}")

    process.join(5)
    while True:
        try:
            message = result_queue.get_nowait()
        except Empty:
            break
        if isinstance(message, dict) and message.get("type") == "event":
            action_notice(str(message.get("message") or "worker_event"))
        elif isinstance(message, dict) and message.get("type") == "partial":
            article = message.get("article")
            if isinstance(article, dict):
                partial_article = article
                partial_stage = str(message.get("stage") or "partial")
                action_notice(
                    f"candidate_partial_draft case={brief.case_name} stage={partial_stage} "
                    f"length={message.get('length')} hard={message.get('hard')} quality={message.get('quality')}"
                )
        elif isinstance(message, dict) and message.get("type") == "result" and result is None:
            result = message
    if result is None:
        if allow_partial_draft and partial_article is not None:
            action_notice(f"candidate_exited_returning_partial case={brief.case_name} stage={partial_stage} exitcode={process.exitcode}")
            return partial_article
        raise RuntimeError(f"Candidate worker exited without returning a result: {brief.case_name} exitcode={process.exitcode}")
    if result.get("balance_exhausted") is True:
        raise InsufficientBalance()
    if result.get("ok"):
        article = result.get("article")
        if not isinstance(article, dict):
            raise RuntimeError(f"Candidate worker returned invalid article payload: {brief.case_name}")
        return article
    error = str(result.get("error") or "unknown worker error")
    tb = str(result.get("traceback") or "")
    action_notice(f"candidate_worker_error case={brief.case_name} error={error[:900]}")
    if tb:
        print(f"WORKER_TRACEBACK case={brief.case_name}", flush=True)
        print(tb, flush=True)
    LOGGER.error("Worker traceback for %s:\n%s", brief.case_name, tb)
    if allow_partial_draft and partial_article is not None:
        action_notice(f"candidate_error_returning_partial case={brief.case_name} stage={partial_stage} error={error[:400]}")
        return partial_article
    raise RuntimeError(error)


def domestic_written(briefs: list[CaseBrief]) -> int:
    return sum(1 for brief in briefs if brief.is_domestic)


def should_try_candidate(brief: CaseBrief, *, written_briefs: list[CaseBrief], requested_count: int, min_domestic: int) -> bool:
    remaining_slots = requested_count - len(written_briefs)
    if remaining_slots <= 0:
        return False
    domestic_needed = max(min(min_domestic, requested_count) - domestic_written(written_briefs), 0)
    if domestic_needed >= remaining_slots and not brief.is_domestic:
        return False
    return True


def candidate_readiness_counts(briefs: list[CaseBrief], *, report_root: Path | None = None) -> dict[str, int]:
    available = briefs
    historical_rejected_count = 0
    if report_root is not None:
        available, historical_rejected = without_historical_duplicates(briefs, report_root)
        historical_rejected_count = len(historical_rejected)
    ready = [brief for brief in available if is_report_ready_candidate(brief)]
    source_ready = [brief for brief in ready if is_report_source_ready_candidate(brief)]
    source_linked_completed = [brief for brief in available if is_report_source_linked_completed_candidate(brief)]
    return {
        "total": len(available),
        "historical_rejected": historical_rejected_count,
        "completed": sum(1 for brief in available if is_report_completed_candidate(brief)),
        "ready": len(ready),
        "source_ready": len(source_ready),
        "source_linked_completed": len(source_linked_completed),
        "weak_source_linked_completed": sum(1 for brief in source_linked_completed if not is_report_ready_candidate(brief)),
        "domestic_ready": sum(1 for brief in ready if brief.is_domestic),
        "domestic_source_ready": sum(1 for brief in source_ready if brief.is_domestic),
    }


def main() -> None:
    args = parse_args()
    configure_logging(args.verbose)
    output_root = Path(args.output_root)
    ensure_category_dirs(output_root)
    resumed_files: list[str] = []
    resumed_briefs: list[CaseBrief] = []
    recovery_root = os.getenv("REPORT_RESUME_ROOT", "").strip()
    if recovery_root:
        resumed_files, resumed_briefs = restore_accepted(Path(recovery_root), output_root, requested_count=args.count)
        action_notice(f"batch_resume_accepted={len(resumed_files)} quality_revalidated=1")
    pool_count = candidate_pool_count(args.count)
    ready_buffer_count = candidate_buffer_count(args.count, pool_count)
    max_attempts = max_generation_attempts(args.count)
    candidate_timeout_seconds = per_candidate_timeout_seconds()
    allow_weak_single_candidate = args.count == 1 and os.getenv("REPORT_ALLOW_WEAK_SINGLE_CANDIDATE", "0") == "1"
    action_notice(
        f"report_run_start mode={args.mode} count={args.count} min_domestic={args.min_domestic} "
        f"pool_count={pool_count} ready_buffer={ready_buffer_count} discovery_days={discovery_lookback_days(args.days)} "
        f"max_attempts={max_attempts} candidate_timeout_s={candidate_timeout_seconds}"
    )

    if args.mode == "backfill":
        LOGGER.info("Discovering backfill cases")
        action_notice("candidate_pool_stage=backfill_discovery_start")
        briefs = discover_backfill_cases(
            max((args.offset + pool_count) * 3, 30),
            include_live=os.getenv("REPORT_BACKFILL_LIVE_SEARCH", "1") == "1",
        )
        action_notice(f"candidate_pool_stage=backfill_discovery_done candidates={len(briefs)}")
    elif use_static_smoke_pool(args, pool_count):
        LOGGER.info("Using static-first weekly smoke-test candidate pool")
        action_notice("candidate_pool_stage=static_smoke_start")
        briefs = extended_pool_briefs()
        briefs.extend(seed_briefs())
        action_notice(f"candidate_pool_stage=static_smoke_done candidates={len(briefs)}")
    else:
        LOGGER.info("Loading weekly report candidates from latest structured Excel")
        action_notice("candidate_pool_stage=excel_structured_start")
        briefs = briefs_from_latest_weekly_workbook(Path(args.weekly_output_dir))
        required_domestic = min(args.min_domestic, args.count)
        counts = candidate_readiness_counts(briefs, report_root=output_root)
        LOGGER.info(
            "Weekly Excel candidate pool after history filter: total=%s historical_rejected=%s completed=%s ready=%s source_ready=%s domestic_ready=%s domestic_source_ready=%s",
            counts["total"],
            counts["historical_rejected"],
            counts["completed"],
            counts["ready"],
            counts["source_ready"],
            counts["domestic_ready"],
            counts["domestic_source_ready"],
        )
        action_notice(
            f"candidate_pool_stage=excel_structured_done total={counts['total']} historical_rejected={counts['historical_rejected']} "
            f"completed={counts['completed']} ready={counts['ready']} "
            f"source_ready={counts['source_ready']} source_linked_completed={counts['source_linked_completed']} "
            f"weak_source_linked_completed={counts['weak_source_linked_completed']} domestic_source_ready={counts['domestic_source_ready']}"
        )
        if counts["ready"] < ready_buffer_count or counts["source_ready"] < ready_buffer_count or counts["domestic_source_ready"] < required_domestic:
            LOGGER.info("Summarizing raw candidates from latest weekly Excel because completed source-ready pool is below the ready buffer")
            action_notice(f"candidate_pool_stage=excel_raw_summary_start max_items={args.max_raw_items}")
            excel_raw_items = raw_items_from_latest_weekly_workbook(Path(args.weekly_output_dir), max_items=args.max_raw_items)
            excel_raw_briefs = completion_briefs_from_raw_items(excel_raw_items, target_count=max(pool_count * 4, ready_buffer_count * 3, 16))
            if len(excel_raw_briefs) < max(pool_count, args.count):
                excel_raw_briefs.extend(summarize_raw_items(excel_raw_items, target_count=max(pool_count * 4, ready_buffer_count * 3, 16)))
            LOGGER.info("Raw weekly Excel candidate pool: raw=%s promoted_or_summarized=%s", len(excel_raw_items), len(excel_raw_briefs))
            action_notice(f"candidate_pool_stage=excel_raw_summary_done raw={len(excel_raw_items)} summarized={len(excel_raw_briefs)}")
            briefs.extend(excel_raw_briefs)
            counts = candidate_readiness_counts(briefs, report_root=output_root)
            action_notice(
                f"candidate_pool_stage=excel_raw_pool_updated total={counts['total']} historical_rejected={counts['historical_rejected']} completed={counts['completed']} "
                f"ready={counts['ready']} source_ready={counts['source_ready']} source_linked_completed={counts['source_linked_completed']} "
                f"weak_source_linked_completed={counts['weak_source_linked_completed']} domestic_source_ready={counts['domestic_source_ready']}"
            )
        live_discovery_needed = (
            env_flag("REPORT_ALWAYS_RUN_LIVE_DISCOVERY")
            or counts["ready"] < ready_buffer_count
            or counts["source_ready"] < ready_buffer_count
            or counts["domestic_source_ready"] < required_domestic
        )
        if live_discovery_needed:
            LOGGER.info("Collecting live weekly report candidates to refresh the completed source-ready pool")
            expanded_days = discovery_lookback_days(args.days)
            action_notice(
                f"candidate_pool_stage=live_weekly_start forced={env_flag('REPORT_ALWAYS_RUN_LIVE_DISCOVERY')} "
                f"days={args.days} discovery_days={expanded_days} max_items={args.max_raw_items}"
            )
            raw_items = lightweight_weekly_candidates(expanded_days, args.max_raw_items)
            live_briefs = completion_briefs_from_raw_items(raw_items, target_count=max(pool_count * 4, ready_buffer_count * 3, 16))
            if len(live_briefs) < max(pool_count, args.count):
                live_briefs.extend(summarize_raw_items(raw_items, target_count=max(pool_count * 4, ready_buffer_count * 3, 16)))
            LOGGER.info("Live weekly candidate pool: raw=%s summarized=%s", len(raw_items), len(live_briefs))
            action_notice(f"candidate_pool_stage=live_weekly_done raw={len(raw_items)} summarized={len(live_briefs)}")
            briefs.extend(live_briefs)
            counts = candidate_readiness_counts(briefs, report_root=output_root)
            action_notice(
                f"candidate_pool_stage=live_weekly_pool_updated total={counts['total']} historical_rejected={counts['historical_rejected']} "
                f"completed={counts['completed']} ready={counts['ready']} source_ready={counts['source_ready']} "
                f"source_linked_completed={counts['source_linked_completed']} weak_source_linked_completed={counts['weak_source_linked_completed']} "
                f"domestic_source_ready={counts['domestic_source_ready']}"
            )
        if counts["ready"] < ready_buffer_count or counts["source_ready"] < ready_buffer_count or counts["domestic_source_ready"] < required_domestic:
            LOGGER.info("Discovering completed fallback report candidates because weekly completed pool is below the ready buffer")
            action_notice("candidate_pool_stage=completed_fallback_start")
            fallback_briefs = discover_backfill_cases(max((args.offset + pool_count) * 3, 30), include_live=False)
            LOGGER.info("Completed fallback candidate pool: candidates=%s", len(fallback_briefs))
            action_notice(f"candidate_pool_stage=completed_fallback_done candidates={len(fallback_briefs)}")
            briefs.extend(fallback_briefs)
            counts = candidate_readiness_counts(briefs, report_root=output_root)
            action_notice(
                f"candidate_pool_stage=completed_fallback_pool_updated total={counts['total']} historical_rejected={counts['historical_rejected']} completed={counts['completed']} "
                f"ready={counts['ready']} source_ready={counts['source_ready']} source_linked_completed={counts['source_linked_completed']} "
                f"weak_source_linked_completed={counts['weak_source_linked_completed']} domestic_source_ready={counts['domestic_source_ready']}"
            )
        if os.getenv("REPORT_ALLOW_STATIC_WEEKLY_POOL", "0") == "1":
            LOGGER.info("Static weekly report pool is explicitly enabled")
            action_notice("candidate_pool_stage=static_append_start")
            briefs.extend(extended_pool_briefs())
            briefs.extend(seed_briefs())
            action_notice(f"candidate_pool_stage=static_append_done total={len(briefs)}")

    selected_all = choose_balanced(
        briefs,
        count=args.offset + pool_count,
        min_domestic=args.min_domestic,
        report_root=output_root,
        readiness_first=args.count <= 1,
    )
    selected = selected_all[args.offset :]
    action_notice("selected_candidates=" + " | ".join(f"{idx+1}.{brief.case_name}" for idx, brief in enumerate(selected[:max_attempts])))
    for idx, brief in enumerate(selected[:max_attempts], start=1):
        action_notice(
            f"selected_candidate_detail index={idx} ready={is_report_ready_candidate(brief)} "
            f"source_ready={is_report_source_ready_candidate(brief)} source_linked_completed={is_report_source_linked_completed_candidate(brief)} "
            f"primary_source={is_authoritative_source_url(brief.source_url)} completed={is_report_completed_candidate(brief)} "
            f"domestic={brief.is_domestic} case={brief.case_name} url={brief.source_url[:160]}"
        )
    effective_min_domestic = min(args.min_domestic, args.count)
    timestamp = datetime.now(BEIJING_TZ).strftime("%Y%m%d_%H%M%S")
    run_label = f"{args.mode}_{timestamp}"
    manifest_path = output_root / "_manifests" / f"{run_label}.json"
    progress_path = output_root / "_manifests" / f"{run_label}_progress.json"

    written: list[str] = list(resumed_files)
    written_briefs: list[CaseBrief] = list(resumed_briefs)
    if written_briefs:
        save_manifest(manifest_path, written_briefs)
    failures: list[dict[str, str]] = []
    attempted = 0
    for index, brief in enumerate(selected, start=1):
        if any(brief.identity_key() == prior.identity_key() for prior in written_briefs):
            continue
        if len(written) >= args.count:
            break
        if attempted >= max_attempts:
            LOGGER.warning("Stopping report generation after %s attempts for requested_count=%s; written=%s", attempted, args.count, len(written))
            break
        if not should_try_candidate(brief, written_briefs=written_briefs, requested_count=args.count, min_domestic=effective_min_domestic):
            LOGGER.info("Skipping candidate because remaining slots are reserved for domestic reports: %s [%s]", brief.case_name, brief.category)
            continue
        attempted += 1
        if not is_report_ready_candidate(brief):
            allow_weak_source_candidate = (
                os.getenv("REPORT_ALLOW_WEAK_SOURCE_CANDIDATES", "0") == "1"
                and is_report_source_linked_completed_candidate(brief)
            )
            if allow_weak_single_candidate:
                LOGGER.info("Proceeding with weak single-report candidate because smoke-test override is enabled: %s [%s]", brief.case_name, brief.category)
                action_notice(f"candidate_weak_override attempt={attempted} case={brief.case_name}")
            elif allow_weak_source_candidate:
                LOGGER.info("Proceeding with weak source-linked completed candidate because ready pool is thin: %s [%s]", brief.case_name, brief.category)
                action_notice(f"candidate_weak_source_attempt attempt={attempted} case={brief.case_name} url={brief.source_url[:160]}")
            else:
                LOGGER.info("Skipping report candidate before research because preflight is weak: %s [%s]", brief.case_name, brief.category)
                action_notice(f"candidate_skip_preflight attempt={attempted} case={brief.case_name}")
                failures.append({"case_name": brief.case_name, "category": brief.category, "error": "preflight rejected weak report candidate"})
                write_progress(progress_path, {
                    "mode": args.mode,
                    "run_label": run_label,
                    "requested_count": args.count,
                    "candidate_count": len(selected),
                    "attempted_count": attempted,
                    "offset": args.offset,
                    "written": written,
                    "failures": failures,
                })
                continue
        if not is_report_completed_candidate(brief):
            message = "formal report candidate is not completed"
            LOGGER.info("Skipping incomplete report candidate after preflight: %s [%s]", brief.case_name, brief.category)
            action_notice(f"candidate_skip_incomplete attempt={attempted} case={brief.case_name}")
            failures.append({"case_name": brief.case_name, "category": brief.category, "error": message})
            continue
        LOGGER.info("Generating report attempt %s from candidate %s/%s: %s [%s]", attempted, index, len(selected), brief.case_name, brief.category)
        action_notice(f"candidate_start attempt={attempted}/{max_attempts} selected_index={index}/{len(selected)} case={brief.case_name} category={brief.category}")
        write_progress(progress_path, {
            "mode": args.mode,
            "run_label": run_label,
            "requested_count": args.count,
            "candidate_count": len(selected),
            "attempted_count": attempted,
            "offset": args.offset,
            "current_case": brief.to_dict(),
            "written": written,
            "failures": failures,
        })
        try:
            article = generate_article_with_timeout(brief, candidate_timeout_seconds)
            path = write_docx(article, category=brief.category, output_root=output_root, run_label=run_label)
            written.append(str(path))
            written_briefs.append(brief)
            save_manifest(manifest_path, written_briefs)
            LOGGER.info("Wrote report: %s", path)
            action_notice(f"candidate_success case={brief.case_name} path={path}")
        except InsufficientBalance:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Report generation failed for %s: %s", brief.case_name, exc)
            action_notice(f"candidate_failed attempt={attempted} case={brief.case_name} error={str(exc)[:700]}")
            LOGGER.debug("Traceback for %s:\n%s", brief.case_name, traceback.format_exc())
            failures.append({"case_name": brief.case_name, "category": brief.category, "error": str(exc)[:2000]})
            if not args.continue_on_error:
                raise
        finally:
            write_progress(progress_path, {
                "mode": args.mode,
                "run_label": run_label,
                "requested_count": args.count,
                "candidate_count": len(selected),
                "attempted_count": attempted,
                "offset": args.offset,
                "written": written,
                "failures": failures,
            })

    result = {
        "mode": args.mode,
        "run_label": run_label,
        "requested_count": args.count,
        "candidate_count": len(selected),
        "attempted_count": attempted,
        "count": len(written),
        "files": written,
        "failures": failures,
    }
    write_progress(progress_path, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))

    if not written:
        raise RuntimeError("All report generations failed; see progress manifest for details.")
    incomplete_written = [brief.case_name for brief in written_briefs if not is_report_completed_candidate(brief)]
    if incomplete_written:
        raise RuntimeError("Generated reports include incomplete transactions: " + "；".join(incomplete_written))
    if domestic_written(written_briefs) < effective_min_domestic:
        raise RuntimeError("Generated reports do not meet the required domestic quota")
    if len(written) < args.count and env_flag("REPORT_REQUIRE_FULL_COUNT", default=True):
        failure_summary = " | ".join(
            f"{item.get('case_name', '-')}: {str(item.get('error', '-'))[:220]}"
            for item in failures[-8:]
        )
        action_notice(
            f"report_batch_failed written={len(written)}/{args.count} attempted={attempted} "
            f"candidate_count={len(selected)} failures={failure_summary}"
        )
        raise RuntimeError(
            f"Generated {len(written)}/{args.count} completed reports; "
            "strict architecture gates rejected the remaining candidates."
        )


if __name__ == "__main__":
    main()
