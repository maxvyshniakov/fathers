"""Usage reporting over the incremental daily rollup."""
from __future__ import annotations

import datetime
from typing import Any

from .attribution import COORDINATOR_LANE_ID, LaneIndex
from .pricing import PricingTable
from .schema import RequestRecord, parse_timestamp
from .usage import UsageSum, merge_for_pricing


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * pct
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def _pct(part: float, total: float) -> float:
    return round((part / total) * 100.0, 2) if total > 0 else 0.0


def _iso_week(day_str: str) -> str:
    try:
        d = datetime.date.fromisoformat(day_str)
    except ValueError:
        return day_str
    iso = d.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _is_synthetic_row(rec: RequestRecord) -> bool:
    """Return True for zero-token `<synthetic>` rows the harness wrote itself (no model was called)."""
    return (
        rec.model == "<synthetic>"
        and rec.input_tokens == 0
        and rec.output_tokens == 0
        and rec.cache_read_tokens == 0
        and rec.cache_write_tokens == 0
        and rec.reasoning_tokens == 0
    )


def _is_synthetic_quota_row(rec: RequestRecord) -> bool:
    """Return True for `<synthetic>` rows recording a real rate-limit/quota refusal, not auth, billing or no-op rows."""
    return rec.quota_limited and _is_synthetic_row(rec)


def build_report(
    records: list[RequestRecord],
    pricing: PricingTable,
    *,
    lane_index: LaneIndex | None = None,
    since: str | None = None,
    until: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Compute the full tokenfather report dictionary from normalized RequestRecords."""
    total_requests = len(records)
    total_input = 0
    total_output = 0
    total_cread = 0
    total_cwrite = 0
    w_input = 0.0
    w_output = 0.0
    w_cread = 0.0
    w_cwrite = 0.0
    w_total = 0.0
    contexts: list[int] = []

    by_provider: dict[str, dict[str, Any]] = {}
    by_model_effort: dict[str, dict[str, Any]] = {}
    by_role: dict[str, dict[str, Any]] = {}
    role_contexts: dict[str, list[int]] = {}
    role_sessions: dict[str, set[tuple[str, str, str]]] = {}
    by_day: dict[str, dict[str, Any]] = {}
    by_week: dict[str, dict[str, Any]] = {}
    by_lane: dict[tuple[str, str], dict[str, Any]] = {}
    by_session: dict[tuple[str, str, str], dict[str, Any]] = {}
    session_agents: dict[tuple[str, str], set[str]] = {}

    miss_count = 0
    miss_weighted = 0.0
    miss_by_reason: dict[str, int] = {}
    miss_by_role: dict[str, int] = {}
    unknown_miss_wu = 0.0

    unattributed_requests = 0
    unattributed_wu = 0.0
    default_priced_models: set[str] = set()
    default_priced_requests = 0
    default_priced_wu = 0.0
    quota_limit_hits = 0

    wait_turns = 0
    wait_by_tool: dict[str, int] = {}
    small_read_turns = 0
    truncation_spill_reads = 0
    same_path_rewrites = 0
    same_path_rewrite_output_tokens = 0
    consecutive_failed_commands = 0
    headless_update_steps = 0

    for rec in records:
        comp = pricing.weighted_components(rec)
        ctx = rec.context_tokens
        contexts.append(ctx)

        total_input += rec.input_tokens
        total_output += rec.output_tokens
        total_cread += rec.cache_read_tokens
        total_cwrite += rec.cache_write_tokens
        w_input += comp["input"]
        w_output += comp["output"]
        w_cread += comp["cache_read"]
        w_cwrite += comp["cache_write"]
        w_total += comp["total"]

        # By provider
        prov = by_provider.setdefault(rec.provider, {
            "requests": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "weighted_units": 0.0,
        })
        prov["requests"] += 1
        prov["input_tokens"] += rec.input_tokens
        prov["output_tokens"] += rec.output_tokens
        prov["cache_read_tokens"] += rec.cache_read_tokens
        prov["cache_write_tokens"] += rec.cache_write_tokens
        prov["weighted_units"] += comp["total"]

        # By model + effort
        me_key = f"{rec.model or 'unknown'}:{rec.effort or 'default'}"
        me = by_model_effort.setdefault(me_key, {
            "provider": rec.provider, "model": rec.model or "unknown", "effort": rec.effort or "default",
            "requests": 0, "weighted_units": 0.0, "output_tokens": 0,
        })
        me["requests"] += 1
        me["weighted_units"] += comp["total"]
        me["output_tokens"] += rec.output_tokens

        # By role (parsed Role: header when present, else main vs subagent)
        effective_role = rec.task_role or rec.agent_role
        role_bucket = by_role.setdefault(effective_role, {
            "requests": 0,
            "weighted_units": 0.0,
            "output_tokens": 0,
            "by_model_effort": {},
        })
        role_bucket["requests"] += 1
        role_bucket["weighted_units"] += comp["total"]
        role_bucket["output_tokens"] += rec.output_tokens
        role_me: dict[str, dict[str, Any]] = role_bucket["by_model_effort"]
        role_me_row = role_me.setdefault(me_key, {
            "requests": 0,
            "weighted_units": 0.0,
            "output_tokens": 0,
        })
        role_me_row["requests"] += 1
        role_me_row["weighted_units"] += comp["total"]
        role_me_row["output_tokens"] += rec.output_tokens
        role_contexts.setdefault(effective_role, []).append(ctx)
        if rec.session_id or rec.agent_id:
            run_key = (rec.provider, rec.session_id, rec.agent_id)
            role_sessions.setdefault(effective_role, set()).add(run_key)
            if rec.session_id and rec.agent_id:
                session_agents.setdefault((rec.provider, rec.session_id), set()).add(rec.agent_id)

            # By session (for top_sessions summary)
            sess_row = by_session.setdefault(run_key, {
                "session_id": rec.session_id,
                "agent_id": rec.agent_id,
                "provider": rec.provider,
                "role": effective_role,
                "has_task_role": bool(rec.task_role),
                "turns": 0,
                "output_tokens": 0,
                "weighted_units": 0.0,
                "me_wu": {},
                "lane_counts": {},
            })
            sess_row["turns"] += 1
            sess_row["output_tokens"] += rec.output_tokens
            sess_row["weighted_units"] += comp["total"]
            if rec.task_role and not sess_row["has_task_role"]:
                sess_row["role"] = rec.task_role
                sess_row["has_task_role"] = True
            me_wu: dict[str, float] = sess_row["me_wu"]
            me_wu[me_key] = me_wu.get(me_key, 0.0) + comp["total"]
            if rec.lane_id:
                lc: dict[str, int] = sess_row["lane_counts"]
                lc[rec.lane_id] = lc.get(rec.lane_id, 0) + 1

        # By day and week
        day_bucket = by_day.setdefault(rec.day, {"requests": 0, "weighted_units": 0.0, "lanes": set()})
        day_bucket["requests"] += 1
        day_bucket["weighted_units"] += comp["total"]
        if rec.lane_id and rec.lane_id != COORDINATOR_LANE_ID:
            day_bucket["lanes"].add((rec.lane_project, rec.lane_id))

        week = _iso_week(rec.day)
        week_bucket = by_week.setdefault(week, {"requests": 0, "weighted_units": 0.0, "lanes": set()})
        week_bucket["requests"] += 1
        week_bucket["weighted_units"] += comp["total"]
        if rec.lane_id and rec.lane_id != COORDINATOR_LANE_ID:
            week_bucket["lanes"].add((rec.lane_project, rec.lane_id))

        # By lane (disambiguated by (project, lane_id) across projects)
        if rec.lane_id:
            lane_meta = lane_index.get_lane(rec.lane_id, rec.lane_project) if lane_index else None
            lane_proj = rec.lane_project or (lane_meta.project if lane_meta else "")
            lane_status = (
                "coordinator"
                if rec.lane_id == COORDINATOR_LANE_ID
                else (lane_meta.status if lane_meta else "unknown")
            )
            lane_key = (lane_proj, rec.lane_id)
            lane_row = by_lane.setdefault(lane_key, {
                "lane_id": rec.lane_id,
                "project": lane_proj,
                "status": lane_status,
                "requests": 0,
                "weighted_units": 0.0,
                "turns_by_role": {},
                "providers": set(),
            })
            lane_row["requests"] += 1
            lane_row["weighted_units"] += comp["total"]
            tbr: dict[str, int] = lane_row["turns_by_role"]
            tbr[effective_role] = tbr.get(effective_role, 0) + 1
            lane_row["providers"].add(rec.provider)
        else:
            unattributed_requests += 1
            unattributed_wu += comp["total"]

        if _is_synthetic_quota_row(rec):
            quota_limit_hits += 1
        elif not _is_synthetic_row(rec) and pricing.uses_default(rec.model):
            default_priced_models.add(rec.model or "unknown")
            default_priced_requests += 1
            default_priced_wu += comp["total"]

        # Cache misses
        if rec.cache_miss:
            miss_count += 1
            miss_weighted += comp["total"]
            reason = rec.cache_miss_reason or "unknown"
            miss_by_reason[reason] = miss_by_reason.get(reason, 0) + 1
            miss_by_role[effective_role] = miss_by_role.get(effective_role, 0) + 1
            if reason == "unknown":
                unknown_miss_wu += comp["total"]

        # Turn patterns
        if rec.is_wait_turn:
            wait_turns += 1
            for tool in rec.tools:
                wait_by_tool[tool] = wait_by_tool.get(tool, 0) + 1
        elif rec.is_small_read_turn:
            small_read_turns += 1
        truncation_spill_reads += rec.truncation_spill_reads
        if rec.same_path_rewrites > 0:
            same_path_rewrites += rec.same_path_rewrites
            same_path_rewrite_output_tokens += rec.output_tokens
        consecutive_failed_commands += rec.failed_command_streaks
        headless_update_steps += rec.headless_ui_calls

    # Finalize shares, percentiles, and JSON-serializable sets.
    for prov in by_provider.values():
        prov["share_pct"] = _pct(prov["weighted_units"], w_total)
        prov["weighted_units"] = round(prov["weighted_units"], 2)

    for me in by_model_effort.values():
        me["share_pct"] = _pct(me["weighted_units"], w_total)
        me["weighted_units"] = round(me["weighted_units"], 2)

    for role_name, rb in by_role.items():
        ctxs = role_contexts.get(role_name, [])
        rb["share_pct"] = _pct(rb["weighted_units"], w_total)
        rb["weighted_units"] = round(rb["weighted_units"], 2)
        rb["sessions"] = len(role_sessions.get(role_name, set()))
        rb["median_context"] = _percentile(ctxs, 0.5)
        rb["p90_context"] = _percentile(ctxs, 0.9)
        role_me_out: dict[str, dict[str, Any]] = {}
        for me_name, me_vals in sorted(rb["by_model_effort"].items()):
            role_me_out[me_name] = {
                "requests": me_vals["requests"],
                "weighted_units": round(me_vals["weighted_units"], 2),
                "output_tokens": me_vals["output_tokens"],
            }
        rb["by_model_effort"] = role_me_out

    def _display_session_id(row: dict[str, Any]) -> str:
        sid = str(row["session_id"])
        aid = str(row["agent_id"])
        if not sid:
            return aid
        agents = session_agents.get((str(row["provider"]), sid), set())
        if len(agents) > 1 and aid and aid != sid:
            return f"{sid}/{aid}"
        return sid

    top_sessions: list[dict[str, Any]] = []
    for row in sorted(
        by_session.values(),
        key=lambda item: (-item["weighted_units"], -item["output_tokens"], _display_session_id(item)),
    )[:5]:
        me_wu_map: dict[str, float] = row["me_wu"]
        primary_me = max(me_wu_map.items(), key=lambda kv: (kv[1], kv[0]))[0] if me_wu_map else "unknown:default"
        lc_map: dict[str, int] = row["lane_counts"]
        primary_lane = max(lc_map.items(), key=lambda kv: (kv[1], kv[0]))[0] if lc_map else ""
        top_sessions.append({
            "session_id": _display_session_id(row),
            "provider": row["provider"],
            "role": row["role"],
            "model_effort": primary_me,
            "turns": row["turns"],
            "output_tokens": row["output_tokens"],
            "weighted_units": round(row["weighted_units"], 2),
            "lane_id": primary_lane,
        })

    days_out: dict[str, dict[str, Any]] = {}
    for day in sorted(by_day):
        d = by_day[day]
        days_out[day] = {
            "requests": d["requests"],
            "weighted_units": round(d["weighted_units"], 2),
            "lanes": len(d["lanes"]),
        }

    weeks_out: dict[str, dict[str, Any]] = {}
    for week in sorted(by_week):
        w = by_week[week]
        weeks_out[week] = {
            "requests": w["requests"],
            "weighted_units": round(w["weighted_units"], 2),
            "lanes": len(w["lanes"]),
        }

    lanes_out: dict[str, dict[str, Any]] = {}
    landed_weights: list[float] = []
    landed_turns: list[int] = []
    lane_id_counts: dict[str, int] = {}
    for _proj, lid in by_lane:
        lane_id_counts[lid] = lane_id_counts.get(lid, 0) + 1
    for (lane_proj, lane_id), row in sorted(by_lane.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        out_key = f"{lane_proj}:{lane_id}" if lane_id_counts[lane_id] > 1 and lane_proj else lane_id
        row_out = {
            "lane_id": row["lane_id"],
            "project": row["project"],
            "status": row["status"],
            "requests": row["requests"],
            "weighted_units": round(row["weighted_units"], 2),
            "turns_by_role": dict(sorted(row["turns_by_role"].items())),
            "providers": sorted(row["providers"]),
        }
        lanes_out[out_key] = row_out
        if row["status"] in ("landed", "released", "done"):
            landed_weights.append(row["weighted_units"])
            landed_turns.append(row["requests"])

    # Validate timestamp ordering for time bounds metadata.
    times = [t for r in records if (t := parse_timestamp(r.time)) is not None]
    unknown_misses = miss_by_reason.get("unknown", 0)
    unattributed_wu_pct = _pct(unattributed_wu, w_total)
    unknown_miss_pct = _pct(unknown_misses, miss_count)
    default_models_sorted = sorted(default_priced_models)
    health_warnings: list[str] = []
    if pricing.source == "built-in" and total_requests > 0:
        health_warnings.append(
            "pricing_source is built-in (models.toml missing or unreadable); all models used default weights"
        )
    elif default_models_sorted:
        health_warnings.append(
            f"{len(default_models_sorted)} model(s) fell back to [pricing.default]: {', '.join(default_models_sorted)}"
        )
    if w_total > 0 and unattributed_wu_pct >= 50.0:
        health_warnings.append(
            f"{unattributed_wu_pct}% of weighted usage "
            f"({unattributed_requests}/{total_requests} requests) has no lane attribution"
        )
    if miss_count > 0 and unknown_miss_pct >= 50.0:
        health_warnings.append(
            f"{unknown_miss_pct}% of cache misses ({unknown_misses}/{miss_count}) have reason 'unknown'"
        )

    return {
        "v": 1,
        "filters": {"since": since, "until": until, "project": project},
        "pricing_source": pricing.source,
        "window": {
            "first": min(times).strftime("%Y-%m-%dT%H:%M:%SZ") if times else None,
            "last": max(times).strftime("%Y-%m-%dT%H:%M:%SZ") if times else None,
        },
        "totals": {
            "requests": total_requests,
            "input_tokens": total_input,
            "output_tokens": total_output,
            "cache_read_tokens": total_cread,
            "cache_write_tokens": total_cwrite,
            "weighted_units": round(w_total, 2),
            "weighted_breakdown": {
                "input_pct": _pct(w_input, w_total),
                "output_pct": _pct(w_output, w_total),
                "cache_read_pct": _pct(w_cread, w_total),
                "cache_write_pct": _pct(w_cwrite, w_total),
            },
            "median_context": _percentile(contexts, 0.5),
            "p90_context": _percentile(contexts, 0.9),
        },
        "by_provider": dict(sorted(by_provider.items())),
        "by_model_effort": dict(sorted(by_model_effort.items())),
        "by_role": dict(sorted(by_role.items())),
        "by_day": days_out,
        "by_week": weeks_out,
        "by_lane": lanes_out,
        "per_landed_lane": {
            "count": len(landed_weights),
            "avg_weighted_units": round(sum(landed_weights) / len(landed_weights), 2) if landed_weights else 0.0,
            "avg_turns": round(sum(landed_turns) / len(landed_turns), 2) if landed_turns else 0.0,
        },
        "cache_misses": {
            "count": miss_count,
            "weighted_units": round(miss_weighted, 2),
            "share_pct": _pct(miss_weighted, w_total),
            "by_reason": dict(sorted(miss_by_reason.items())),
            "by_role": dict(sorted(miss_by_role.items())),
        },
        "turn_patterns": {
            "waiting_turns": wait_turns,
            "waiting_pct": _pct(wait_turns, total_requests),
            "waiting_by_tool": dict(sorted(wait_by_tool.items())),
            "small_read_turns": small_read_turns,
            "small_read_pct": _pct(small_read_turns, total_requests),
            "truncation_spill_reads": truncation_spill_reads,
            "same_path_rewrites": same_path_rewrites,
            "same_path_rewrite_output_tokens": same_path_rewrite_output_tokens,
            "consecutive_failed_commands": consecutive_failed_commands,
            "headless_update_steps": headless_update_steps,
        },
        "top_sessions": top_sessions,
        "health": {
            "ok": not health_warnings,
            "unattributed_requests": unattributed_requests,
            "unattributed_weighted_units": round(unattributed_wu, 2),
            "unattributed_wu_pct": unattributed_wu_pct,
            "unknown_cache_misses": unknown_misses,
            "unknown_cache_miss_pct": unknown_miss_pct,
            "unknown_cache_miss_wu_pct": _pct(unknown_miss_wu, w_total),
            "default_priced_models": default_models_sorted,
            "default_priced_requests": default_priced_requests,
            "default_priced_wu_pct": _pct(default_priced_wu, w_total),
            "quota_limit_hits": quota_limit_hits,
            "warnings": health_warnings,
        },
    }


def format_report(report: dict[str, Any]) -> str:
    """Render a concise human-readable report."""
    totals = report["totals"]
    wb = totals["weighted_breakdown"]
    lines = [
        f"Requests: {totals['requests']}  Weighted: {totals['weighted_units']:,.1f} "
        f"(cache_read {wb['cache_read_pct']}%, cache_write {wb['cache_write_pct']}%, "
        f"output {wb['output_pct']}%, input {wb['input_pct']}%)",
        f"Context: median {totals['median_context']:,}  p90 {totals['p90_context']:,}  "
        f"(pricing: {report['pricing_source']})",
    ]
    if report["by_provider"]:
        lines.append("Providers:")
        for name, row in report["by_provider"].items():
            lines.append(f"  {name}: {row['requests']} reqs, {row['weighted_units']:,.1f} ({row['share_pct']}%)")
    if report["by_role"]:
        lines.append("Roles:")
        for role, row in report["by_role"].items():
            lines.append(
                f"  {role}: {row['requests']} reqs, {row['sessions']} sess, "
                f"{row['weighted_units']:,.1f} WU ({row['share_pct']}%), "
                f"out {row['output_tokens']:,}, "
                f"median {row['median_context']:,} / p90 {row['p90_context']:,}"
            )
    misses = report["cache_misses"]
    lines.append(
        f"Cache misses: {misses['count']} ({misses['share_pct']}% of usage) "
        f"reasons={misses['by_reason'] or '{}'}"
    )
    tp = report["turn_patterns"]
    lines.append(
        f"Turn patterns: waiting {tp['waiting_turns']} ({tp['waiting_pct']}%), "
        f"small_read {tp['small_read_turns']} ({tp['small_read_pct']}%), "
        f"spills {tp['truncation_spill_reads']}, "
        f"rewrites {tp['same_path_rewrites']} ({tp['same_path_rewrite_output_tokens']:,} out), "
        f"fail_streaks {tp['consecutive_failed_commands']}, "
        f"headless_steps {tp['headless_update_steps']}"
    )
    top_sessions: list[dict[str, Any]] = report.get("top_sessions") or []
    if top_sessions:
        lines.append("Top sessions:")
        for sess in top_sessions:
            lines.append(
                f"  {sess['session_id']}: {sess['role']}, {sess['model_effort']}, "
                f"{sess['turns']} turns, {sess['output_tokens']:,} out, {sess['weighted_units']:,.1f} WU"
            )
    landed = report["per_landed_lane"]
    if landed["count"]:
        lines.append(
            f"Per landed lane ({landed['count']}): avg {landed['avg_weighted_units']:,.1f} units, "
            f"avg {landed['avg_turns']} turns"
        )
    if "health" in report:
        health = report["health"]
        default_models = ", ".join(health["default_priced_models"]) if health["default_priced_models"] else "none"
        quota_hits = health.get("quota_limit_hits", 0)
        quota_suffix = f", quota limit hits: {quota_hits}" if quota_hits else ""
        lines.append(
            f"Health: unattributed {health['unattributed_wu_pct']}% WU "
            f"({health['unattributed_requests']}/{totals['requests']} reqs), "
            f"unknown cache misses {health['unknown_cache_misses']}/{misses['count']} "
            f"({health['unknown_cache_miss_pct']}%), "
            f"default-priced models: {default_models}{quota_suffix}"
        )
        for warning in health["warnings"]:
            lines.append(f"  warning: {warning}")
    return "\n".join(lines)


def build_status(
    usage: list[UsageSum],
    pricing: PricingTable,
    *,
    lane_index: LaneIndex | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """Compute the read-only tokenfather status snapshot (v: 1) from summed usage."""
    today_day = today if today is not None else datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")

    today_requests = 0
    today_input = 0
    today_output = 0
    today_w_cread = 0.0
    today_w_total = 0.0
    today_misses = 0

    by_lane: dict[tuple[str, str], dict[str, Any]] = {}

    keyed: list[tuple[tuple[Any, ...], UsageSum]] = []
    for item in usage:
        rec = item.record
        lane_key: tuple[str, str] | None = None
        if rec.lane_id:
            lane_meta = lane_index.get_lane(rec.lane_id, rec.lane_project) if lane_index else None
            lane_key = (rec.lane_project or (lane_meta.project if lane_meta else ""), rec.lane_id)
        keyed.append(((rec.day == today_day, lane_key), item))

    for (is_today, lane_key), item in merge_for_pricing(keyed):
        rec = item.record
        comp = pricing.weighted_components(rec)
        if is_today:
            today_requests += item.requests
            today_input += rec.input_tokens
            today_output += rec.output_tokens
            today_w_cread += comp["cache_read"]
            today_w_total += comp["total"]
            today_misses += item.cache_misses

        if lane_key is not None:
            lane_row = by_lane.setdefault(lane_key, {
                "project": lane_key[0],
                "lane_id": lane_key[1],
                "requests": 0,
                "weighted_units": 0.0,
                "output_tokens": 0,
                "cache_misses": 0,
            })
            lane_row["requests"] += item.requests
            lane_row["weighted_units"] += comp["total"]
            lane_row["output_tokens"] += rec.output_tokens
            lane_row["cache_misses"] += item.cache_misses

    lanes_out: list[dict[str, Any]] = [
        {
            "project": row["project"],
            "lane_id": row["lane_id"],
            "requests": row["requests"],
            "weighted_units": round(row["weighted_units"], 2),
            "output_tokens": row["output_tokens"],
            "cache_misses": row["cache_misses"],
        }
        for _key, row in sorted(by_lane.items(), key=lambda kv: kv[0])
    ]

    return {
        "v": 1,
        "today": {
            "day": today_day,
            "requests": today_requests,
            "weighted_units": round(today_w_total, 2),
            "input_tokens": today_input,
            "output_tokens": today_output,
            "cache_read_pct": _pct(today_w_cread, today_w_total),
            "cache_misses": today_misses,
        },
        "lanes": lanes_out,
    }


def format_status(snapshot: dict[str, Any]) -> str:
    """Render a concise one-screen human-readable status summary."""
    today = snapshot["today"]
    lines = [
        f"Today ({today['day']}): {today['requests']} reqs, "
        f"{today['weighted_units']:,.1f} WU, "
        f"in {today['input_tokens']:,} / out {today['output_tokens']:,}, "
        f"cache_read {today['cache_read_pct']}%, misses {today['cache_misses']}",
    ]
    lanes: list[dict[str, Any]] = snapshot["lanes"]
    if lanes:
        lines.append("Lanes:")
        for row in lanes:
            label = f"{row['project']}:{row['lane_id']}" if row["project"] else row["lane_id"]
            lines.append(
                f"  {label}: {row['requests']} reqs, {row['weighted_units']:,.1f} WU, "
                f"out {row['output_tokens']:,}, misses {row['cache_misses']}"
            )
    else:
        lines.append("Lanes: none")
    return "\n".join(lines)
