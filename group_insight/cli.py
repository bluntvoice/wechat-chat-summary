"""日报脚本的命令行入口与主编排流程。"""

from __future__ import annotations

import argparse
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from .alerts import maybe_send_alert
from .chunking import build_analysis_chunks, chunk_payload, estimate_reduce_call_count
from .common import ensure_dir, normalize_text, slugify, write_json
from .fetching import fetch_structured_messages, require_resolved_report_member_names
from .llm import (
    DeepSeekClient,
    GeminiClient,
    LLMClientProtocol,
    OpenAICompatibleClient,
    format_balance_delta,
    format_balance_snapshot,
    normalize_gemini_model,
    normalize_gemini_thinking_level,
    normalize_provider_api_url,
)
from .pipeline import run_final_stage, run_map_stage, run_reduce_stage
from .progress import ProgressReporter
from .report_paths import allocate_report_paths, build_report_date_label
from .rendering import invalidate_cached_outputs_if_needed, render_html_report
from .report_schema import build_report_document
from .resources import build_resource_catalog, compact_resources_for_prompt, extract_resources
from .history_store import HistoryStore
from .settings import (
    DEFAULT_ANALYZE_CHAT,
    DEFAULT_ANALYZE_END,
    DEFAULT_ANALYZE_START,
    DEFAULT_API_URL,
    DEFAULT_AUTO_TIME,
    DEFAULT_AUTO_TIME_CUTOFF,
    DEFAULT_CHUNK_MAX_CHARS,
    DEFAULT_CHUNK_MAX_MESSAGES,
    DEFAULT_CHUNK_MAX_MINUTES,
    DEFAULT_DEEPSEEK_MODEL,
    DEFAULT_DEEPSEEK_REASONING_EFFORT,
    DEFAULT_DEEPSEEK_THINKING,
    DEFAULT_GEMINI_API_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_THINKING_LEVEL,
    DEFAULT_PROVIDER,
    DEFAULT_HARD_GAP_MINUTES,
    DEFAULT_MAP_MAX_WORKERS,
    DEFAULT_OUTPUT_ROOT,
    DEFAULT_REDUCE_FAN_IN,
    DEFAULT_REPORT_IMAGE_DPI,
    DEFAULT_REPORT_IMAGE_TIMEOUT_MS,
    DEFAULT_REPORT_IMAGE_WIDTH,
    DEFAULT_SEND_AFTER_RUN,
    DEFAULT_SEND_MESSAGE,
    DEFAULT_SEND_TARGET_CHATS,
    DEFAULT_SOFT_GAP_MINUTES,
    DEFAULT_TOPIC_MIN_CHUNK_MESSAGES,
    DEFAULT_TOPIC_SIM_THRESHOLD,
    WECHAT_DATA_ACCOUNT,
    WECHAT_DATA_API_URL,
    WECHAT_DATA_LOCAL_SOURCE_DIR,
    WECHAT_DATA_LOCAL_SOURCE_PORT,
    WECHAT_DATA_SOURCE,
)
from .stats import build_chat_daily_stats, build_local_stats
from .transport import (
    compute_auto_time_range,
    export_report_image,
    has_cli_option,
    send_report_png_to_chat,
    send_report_png_to_chats,
    split_send_targets,
)


def parse_optional_env_bool(value: str | None, *, default: bool, env_name: str) -> bool:
    """解析环境变量中的布尔开关。"""
    normalized = (value or "").strip().lower()
    if not normalized:
        return default
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    raise SystemExit(f"{env_name} 只能是 true/false、1/0、on/off、enabled/disabled。")


def normalize_reasoning_effort(value: str | None) -> str:
    """校验 DeepSeek reasoning_effort 配置。"""
    normalized = (value or "").strip().lower()
    if not normalized:
        return DEFAULT_DEEPSEEK_REASONING_EFFORT
    if normalized not in {"high", "max"}:
        raise SystemExit("THINKING_LEVEL / --reasoning-effort 只能是 high 或 max。")
    return normalized


def resolve_llm_runtime_config(args: argparse.Namespace) -> tuple[str, str, bool, str]:
    """根据 Provider、参数与环境变量解析运行时配置。"""

    provider = str(args.provider or DEFAULT_PROVIDER)
    if provider == "gemini":
        api_key = (args.api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
        model = normalize_gemini_model(args.model or os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL)
        return api_key, model, False, ""
    if provider == "deepseek":
        api_key = (args.api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
        model = (args.model or os.environ.get("DEEPSEEK_MODEL", "") or DEFAULT_DEEPSEEK_MODEL).strip()
    else:
        api_key = (
            args.api_key
            or os.environ.get("OPENAI_COMPATIBLE_API_KEY", "")
            or os.environ.get("AI_API_KEY", "")
        ).strip()
        model = (args.model or os.environ.get("OPENAI_COMPATIBLE_MODEL", "")).strip()
        if not model:
            if args.dry_run:
                model = "openai-compatible-dry-run"
            else:
                raise SystemExit("OpenAI Compatible 模式必须配置 --model 或 OPENAI_COMPATIBLE_MODEL。")
        return api_key, model, False, ""
    thinking_enabled = (
        bool(args.thinking)
        if args.thinking is not None
        else parse_optional_env_bool(
            os.environ.get("THINKING"),
            default=DEFAULT_DEEPSEEK_THINKING,
            env_name="THINKING",
        )
    )
    reasoning_effort = normalize_reasoning_effort(
        args.reasoning_effort if args.reasoning_effort is not None else os.environ.get("THINKING_LEVEL")
    )
    return api_key, model, thinking_enabled, reasoning_effort


def create_llm_client(
    api_key: str,
    model: str,
    api_url: str,
    allow_json_repair: bool,
    thinking_enabled: bool,
    reasoning_effort: str,
    provider: str = "deepseek",
    gemini_thinking_level: str = DEFAULT_GEMINI_THINKING_LEVEL,
) -> LLMClientProtocol:
    """按 Provider 创建互不串字段的 LLM 客户端。"""

    if provider == "deepseek":
        return DeepSeekClient(
            api_key=api_key,
            model=model,
            api_url=api_url,
            allow_json_repair=allow_json_repair,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
        )
    if provider == "gemini":
        return GeminiClient(
            api_key=api_key,
            model=model,
            api_url=api_url,
            allow_json_repair=allow_json_repair,
            thinking_level=gemini_thinking_level,
        )
    if provider == "openai-compatible":
        return OpenAICompatibleClient(
            api_key=api_key,
            model=model,
            api_url=api_url,
            allow_json_repair=allow_json_repair,
        )
    raise ValueError(f"不支持的 AI Provider: {provider}")


def capture_balance_snapshot(client: LLMClientProtocol | None, stage: str) -> dict[str, Any] | None:
    """在任务前后抓取一次 DeepSeek 余额快照。"""
    getter = getattr(client, "get_user_balance", None)
    if client is None or getattr(client, "provider", "") != "deepseek" or not callable(getter):
        return None
    try:
        snapshot = getter()
    except Exception as exc:
        print(f"[BalanceCheckFailed] {stage}: {exc}", flush=True)
        return None
    print(f"[BalanceSnapshot] {stage}: {format_balance_snapshot(snapshot)}", flush=True)
    return snapshot


def parse_args() -> argparse.Namespace:
    """解析日报脚本的命令行参数。"""

    parser = argparse.ArgumentParser(description="Generate a structured WeChat group insight report.")
    parser.add_argument("--chat", default=DEFAULT_ANALYZE_CHAT, help="群聊名称、wxid 或 @chatroom ID。未传时读取脚本顶部 DEFAULT_ANALYZE_CHAT。")
    parser.add_argument("--auto-time", action=argparse.BooleanOptionalAction, default=DEFAULT_AUTO_TIME, help=f"自动使用昨日 {DEFAULT_AUTO_TIME_CUTOFF} 到今日 {DEFAULT_AUTO_TIME_CUTOFF} 的分析时间窗；具体日切点读取 DEFAULT_AUTO_TIME_CUTOFF。")
    parser.add_argument("--start", default=DEFAULT_ANALYZE_START, help="开始时间，支持 YYYY-MM-DD / YYYY-MM-DD HH:MM[:SS]。DEFAULT_AUTO_TIME=False 时读取脚本顶部 DEFAULT_ANALYZE_START。")
    parser.add_argument("--end", default=DEFAULT_ANALYZE_END, help="结束时间，支持 YYYY-MM-DD / YYYY-MM-DD HH:MM[:SS]。DEFAULT_AUTO_TIME=False 时读取脚本顶部 DEFAULT_ANALYZE_END。")
    parser.add_argument("--wechat-api-url", default=WECHAT_DATA_API_URL, help=f"WeChatDataAnalysis 本地 API 地址，默认 {WECHAT_DATA_API_URL}。")
    parser.add_argument("--wechat-account", default=WECHAT_DATA_ACCOUNT, help="可选微信账号标识；留空时使用 WeChatDataAnalysis 当前默认账号。")
    parser.add_argument("--wechat-source", default=WECHAT_DATA_SOURCE, help="可选数据源标识；留空时由 WeChatDataAnalysis 自动选择。")
    parser.add_argument("--wechat-local-source-dir", default=WECHAT_DATA_LOCAL_SOURCE_DIR, help="检测到成员昵称异常时用于复读的 WeChatDataAnalysis 本地源码目录。")
    parser.add_argument("--wechat-local-source-port", type=int, default=WECHAT_DATA_LOCAL_SOURCE_PORT, help="临时源码后端的仅本机端口，默认 10393。")
    parser.add_argument("--api-key", default="", help="AI API Key；建议通过对应 Provider 的环境变量传入。")
    parser.add_argument("--provider", choices=["deepseek", "gemini", "openai-compatible"], default=DEFAULT_PROVIDER, help="AI 提供方类型。")
    parser.add_argument("--api-url", default="", help="AI Base URL 或 Chat Completions URL。")
    parser.add_argument("--model", default="", help=f"模型名；DeepSeek 默认 {DEFAULT_DEEPSEEK_MODEL}。")
    parser.add_argument(
        "--gemini-thinking-level", choices=["default", "minimal", "low", "medium", "high", "xhigh"],
        default=None, help="Gemini 思考深度，默认读取 GEMINI_THINKING_LEVEL，default 表示跟随模型。",
    )
    parser.add_argument("--thinking", action=argparse.BooleanOptionalAction, default=None, help="是否启用 DeepSeek 思考模式；默认读取环境变量 THINKING，未设置时关闭。")
    parser.add_argument("--reasoning-effort", choices=["high", "max"], default=None, help=f"DeepSeek 思考强度；默认读取环境变量 THINKING_LEVEL，未设置时为 {DEFAULT_DEEPSEEK_REASONING_EFFORT}。")
    parser.add_argument("--max-workers", type=int, default=DEFAULT_MAP_MAX_WORKERS, help="map 阶段并行请求数；适当提高可加快速度，但也会增加瞬时并发。")
    parser.add_argument("--reduce-fan-in", type=int, default=DEFAULT_REDUCE_FAN_IN, help="每轮 reduce 合并的 shard/bundle 数；越大轮数越少，但单次上下文越长。")
    parser.add_argument("--chunk-max-messages", type=int, default=DEFAULT_CHUNK_MAX_MESSAGES, help="每个 shard 允许的最大消息条数。")
    parser.add_argument("--chunk-max-chars", type=int, default=DEFAULT_CHUNK_MAX_CHARS, help="每个 shard 允许的最大字符预算，用来控制 prompt 体积。")
    parser.add_argument("--chunk-max-minutes", type=int, default=DEFAULT_CHUNK_MAX_MINUTES, help="每个 shard 允许覆盖的最大时间跨度，单位分钟。")
    parser.add_argument("--hard-gap-minutes", type=int, default=DEFAULT_HARD_GAP_MINUTES, help="相邻消息超过该分钟数时强制切 shard。")
    parser.add_argument("--soft-gap-minutes", type=int, default=DEFAULT_SOFT_GAP_MINUTES, help="主题连续性判断用的软间隔分钟数。")
    parser.add_argument("--topic-sim-threshold", type=float, default=DEFAULT_TOPIC_SIM_THRESHOLD, help="主题相似度阈值，越低越不容易因话题切换而拆 shard。")
    parser.add_argument("--topic-min-chunk-messages", type=int, default=DEFAULT_TOPIC_MIN_CHUNK_MESSAGES, help="至少达到该消息数后才允许按主题连续性进一步切 shard。")
    parser.add_argument("--allow-json-repair", action="store_true", help="允许模型返回损坏 JSON 时自动发起一次修复请求。默认关闭，避免掩盖模型输出问题。")
    parser.add_argument("--output-dir", default="", help="输出目录；不传则自动生成。")
    parser.add_argument("--output-root", default="", help="报告导出根目录；按群聊、导出图和报告数据自动归档。")
    parser.add_argument("--progress-file", default="", help="可选的跨进程进度 JSON 文件路径，供桌面端轮询。")
    parser.add_argument("--result-file", default="", help="可选的结构化生成结果 JSON 文件路径，供桌面端读取。")
    parser.add_argument("--dry-run", action="store_true", help="不调用 AI，只验证导出、切片、reduce 和 HTML 渲染。")
    parser.add_argument("--no-image", action="store_true", help="跳过浏览器渲染 PNG 导出。")
    parser.add_argument("--image-width", type=int, default=DEFAULT_REPORT_IMAGE_WIDTH, help="导出 PNG 时的浏览器视口宽度。")
    parser.add_argument("--image-dpi", type=int, default=DEFAULT_REPORT_IMAGE_DPI, help="写入 PNG 的打印分辨率元数据，默认 300 DPI。")
    parser.add_argument("--image-timeout-ms", type=int, default=DEFAULT_REPORT_IMAGE_TIMEOUT_MS, help="导出 PNG 时的浏览器等待超时。")
    parser.add_argument("--send-after-run", action=argparse.BooleanOptionalAction, default=DEFAULT_SEND_AFTER_RUN, help="执行完成后发送 PNG 到指定会话。默认读取脚本顶部 DEFAULT_SEND_AFTER_RUN。")
    parser.add_argument("--send-target", action="append", default=None, help="发送目标会话名称；可重复传入，也可用逗号/分号分隔。未传时读取脚本顶部 DEFAULT_SEND_TARGET_CHATS。")
    parser.add_argument("--send-message", default=DEFAULT_SEND_MESSAGE, help="发送 PNG 时附带的文本说明；不传则使用默认摘要。未传时读取脚本顶部 DEFAULT_SEND_MESSAGE。")
    parser.add_argument("--send-interval", type=float, default=1.5, help="多目标发送时，相邻会话之间的间隔秒数，默认 1.5。")
    parser.add_argument("--send-delay", type=float, default=0.5, help="单个目标内每次操作（点击/输入）之间的延迟秒数，默认 0.5。")
    return parser.parse_args()


def resolve_send_delivery(args: argparse.Namespace) -> tuple[bool, list[str], str]:
    """归一化发送开关、目标会话和附带文本。"""

    send_requested = bool(args.send_after_run)
    send_targets = split_send_targets(args.send_target)
    if not send_targets and args.send_after_run:
        send_targets = split_send_targets(DEFAULT_SEND_TARGET_CHATS)
    send_text = normalize_text(args.send_message)
    return send_requested, send_targets, send_text


def main() -> None:
    """执行日报报表的完整生成、渲染与可选发送流程。"""

    args = parse_args()
    progress = ProgressReporter(args.progress_file)
    progress.update("preparing", 2, "正在检查生成参数…")
    # 自动时间窗只负责补默认值，不覆盖用户显式传入的 --start / --end。
    if args.auto_time:
        auto_start, auto_end = compute_auto_time_range()
        if not has_cli_option("--start"):
            args.start = auto_start
        if not has_cli_option("--end"):
            args.end = auto_end
    if not normalize_text(args.chat):
        raise SystemExit("未提供群聊名称。请传 --chat 或编辑脚本顶部 DEFAULT_ANALYZE_CHAT。")
    if not normalize_text(args.start):
        raise SystemExit("未提供开始时间。请传 --start 或编辑脚本顶部 DEFAULT_ANALYZE_START。")
    if not normalize_text(args.end):
        raise SystemExit("未提供结束时间。请传 --end 或编辑脚本顶部 DEFAULT_ANALYZE_END。")
    provider = args.provider
    gemini_thinking_level = DEFAULT_GEMINI_THINKING_LEVEL
    try:
        api_key, model, thinking_enabled, reasoning_effort = resolve_llm_runtime_config(args)
        if not args.dry_run and not api_key:
            raise SystemExit("未提供 AI API Key。请配置当前 Provider 的本机环境变量。")
        if provider == "gemini":
            gemini_thinking_level = normalize_gemini_thinking_level(
                args.gemini_thinking_level if args.gemini_thinking_level is not None
                else os.environ.get("GEMINI_THINKING_LEVEL")
            )
            api_url = args.api_url or os.environ.get("GEMINI_API_URL") or DEFAULT_GEMINI_API_URL
        elif provider == "deepseek":
            api_url = args.api_url or os.environ.get("DEEPSEEK_API_URL", DEFAULT_API_URL)
        else:
            api_url = args.api_url or os.environ.get("OPENAI_COMPATIBLE_API_URL", "")
        if not args.dry_run:
            api_url = normalize_provider_api_url(api_url, provider)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    progress.update("fetching", 7, "正在从 WeChatDataAnalysis 读取群聊消息…")
    ctx, messages = fetch_structured_messages(
        args.chat,
        args.start,
        args.end,
        api_url=args.wechat_api_url,
        account=args.wechat_account,
        source=args.wechat_source,
        local_source_dir=args.wechat_local_source_dir,
        local_source_port=args.wechat_local_source_port,
    )
    try:
        require_resolved_report_member_names(ctx)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not messages:
        raise SystemExit("指定时间范围内没有消息。")

    # 先做分片与本地统计，再进入 LLM 阶段，便于保存快照和复用中间产物。
    progress.update("analyzing", 15, "正在整理消息、资源与本地统计…")
    chunks, chunk_plan = build_analysis_chunks(
        messages,
        max_messages=args.chunk_max_messages,
        max_chars=args.chunk_max_chars,
        max_minutes=args.chunk_max_minutes,
        hard_gap_minutes=args.hard_gap_minutes,
        soft_gap_minutes=args.soft_gap_minutes,
        low_similarity_threshold=args.topic_sim_threshold,
        min_chunk_messages=args.topic_min_chunk_messages,
    )
    from .anonymization import first_seen_members
    ctx["member_first_seen_order"] = first_seen_members(messages)
    stats = build_local_stats(messages)
    daily_stats = build_chat_daily_stats(messages)
    extracted_resources = extract_resources(messages)
    stats["resource_breakdown"] = {
        "link": sum(1 for item in extracted_resources if item.get("type") == "link"),
        "file": sum(1 for item in extracted_resources if item.get("type") == "file"),
    }

    chat_slug = slugify(ctx["display_name"])
    date_label = build_report_date_label(args.start, args.end)
    if args.output_dir and args.output_root:
        raise SystemExit("--output-dir 与 --output-root 不能同时使用。")
    if args.output_dir:
        output_dir = ensure_dir(Path(args.output_dir))
        output_stem = f"{chat_slug}_{date_label}_群聊总结"
        image_output_path = output_dir / f"{output_stem}.png"
        image_dir = output_dir
        chat_report_dir = output_dir
        report_version = 1
    else:
        output_root = Path(args.output_root).expanduser() if args.output_root else DEFAULT_OUTPUT_ROOT
        if output_root is None:
            raise SystemExit("未配置报告导出目录。请传 --output-root 或设置 GROUP_INSIGHT_OUTPUT_ROOT。")
        with HistoryStore() as history:
            highest = history.connection.execute("SELECT coalesce(max(version), 0) FROM reports WHERE chat_id=? AND period_start=? AND period_end=? AND report_variant='normal'", (ctx["username"], args.start, args.end)).fetchone()[0]
        report_paths = allocate_report_paths(
            output_root,
            ctx["display_name"],
            args.start,
            args.end,
            min_version=highest + 1,
        )
        output_dir = report_paths.data_dir
        output_stem = report_paths.data_stem
        image_output_path = report_paths.image_path
        image_dir = report_paths.image_dir
        chat_report_dir = report_paths.chat_dir
        report_version = report_paths.version

    try:
        snapshot_dir = ensure_dir(output_dir / "snapshot")

        def build_run_signature() -> dict[str, Any]:
            """构造本次运行的缓存签名。"""

            return {
                "llm_provider": provider,
                "llm_model": model,
                **({"llm_gemini_thinking_level": gemini_thinking_level} if provider == "gemini" else {}),
                "dry_run": bool(args.dry_run),
                "llm_thinking_enabled": thinking_enabled,
                "llm_reasoning_effort": reasoning_effort,
                "max_workers": max(1, args.max_workers),
                "reduce_fan_in": max(2, args.reduce_fan_in),
                "start_time": args.start,
                "end_time": args.end,
                "message_count": len(messages),
                "first_message_time": messages[0].time if messages else "",
                "last_message_time": messages[-1].time if messages else "",
                "chunk_plan": chunk_plan,
                "chunk_ids": [chunk.id for chunk in chunks],
                "chunk_ranges": [
                    {
                        "id": chunk.id,
                        "start": chunk.start_time,
                        "end": chunk.end_time,
                        "message_count": chunk.message_count,
                    }
                    for chunk in chunks
                ],
            }

        run_signature = build_run_signature()
        invalidate_cached_outputs_if_needed(output_dir, run_signature)

        def write_snapshot_files() -> None:
            """写出本次运行的调试与回溯快照。"""

            write_json(snapshot_dir / "chunk_plan.json", chunk_plan)
            write_json(snapshot_dir / "stats.json", stats)
            write_json(snapshot_dir / "run_signature.json", run_signature)

        write_snapshot_files()

        client = None if args.dry_run else create_llm_client(
            api_key=api_key,
            model=model,
            api_url=api_url,
            allow_json_repair=bool(args.allow_json_repair),
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
            provider=provider,
            gemini_thinking_level=gemini_thinking_level,
        )
        balance_before = None if args.dry_run else capture_balance_snapshot(client, "before")

        effective_max_workers = max(1, args.max_workers)
        if client is not None:
            reduce_call_count = estimate_reduce_call_count(len(chunks), max(2, args.reduce_fan_in))
            map_call_count = len(chunks)
            thinking_label = ""
            if provider == "gemini":
                thinking_label = f"thinking_level={gemini_thinking_level or 'default'} "
            elif provider == "deepseek":
                thinking_label = f"thinking={'enabled' if thinking_enabled else 'disabled'} "
                if thinking_enabled:
                    thinking_label += f"effort={reasoning_effort} "
            print(
                "[LLMPlan] "
                f"provider={client.provider}/{client.model} "
                f"{thinking_label}"
                f"mode={chunk_plan.get('mode')} "
                f"map_calls={map_call_count} reduce_calls={reduce_call_count} final_calls=1 "
                f"estimated_tokens={chunk_plan.get('estimated_tokens', 0)} "
                f"fan_in={max(2, args.reduce_fan_in)}",
                flush=True,
            )

        # 固定流程按 map -> reduce -> final 逐级汇总。
        progress.update("map", 20, "正在分片分析群聊内容…", completed=0, total=len(chunks))
        map_results = run_map_stage(
            chunks,
            output_dir=output_dir,
            dry_run=args.dry_run,
            client=client,
            max_workers=effective_max_workers,
            progress_callback=lambda completed, total: progress.update(
                "map", 20 + round(40 * completed / max(1, total)),
                f"正在分析第 {completed}/{total} 个内容片段…", completed=completed, total=total,
            ),
        )
        progress.update("reduce", 63, "正在合并各时段主题…")
        reduced_bundles = run_reduce_stage(
            map_results,
            output_dir=output_dir,
            dry_run=args.dry_run,
            client=client,
            fan_in=max(2, args.reduce_fan_in),
            progress_callback=lambda completed, total: progress.update(
                "reduce", 63 + round(12 * completed / max(1, total)),
                f"正在合并主题（{completed}/{total}）…", completed=completed, total=total,
            ),
        )
        progress.update("final", 78, "正在生成结构化日报与资源主题…")
        final_report = run_final_stage(
            chat_name=ctx["display_name"],
            start_time=args.start,
            end_time=args.end,
            stats=stats,
            bundles=reduced_bundles,
            output_dir=output_dir,
            dry_run=args.dry_run,
            client=client,
            resources=compact_resources_for_prompt(extracted_resources),
        )
        balance_after = None if args.dry_run else capture_balance_snapshot(client, "after")

        resource_catalog = build_resource_catalog(
            extracted_resources,
            final_report.get("resource_groups", []),
            final_report.get("sections", []) or final_report.get("theme_cards", []),
        )
        json_output_path = output_dir / f"{output_stem}.json"
        html_output_path = output_dir / f"{output_stem}.html"
        exports = {
            "json": str(json_output_path.resolve()),
            "html": str(html_output_path.resolve()),
            "png": "" if args.no_image else str(image_output_path.resolve()),
        }
        progress.update("rendering", 84, "正在生成统一报告数据…")
        payload = build_report_document(
            ctx=ctx,
            start_time=args.start,
            end_time=args.end,
            version=report_version,
            stats=stats,
            report=final_report,
            resources=resource_catalog,
            exports=exports,
            chunk_count=len(chunks),
            chunk_plan=chunk_plan,
            dry_run=args.dry_run,
            provider=provider,
            model=model,
        )
        payload["metadata"]["generation_source"] = os.environ.get("GROUP_INSIGHT_GENERATION_SOURCE", "normal")
        if os.environ.get("GROUP_INSIGHT_REGENERATED_FROM"):
            payload["metadata"]["regenerated_from_report_id"] = os.environ["GROUP_INSIGHT_REGENERATED_FROM"]
        from .report_schema import validate_report_schema_2_2
        validate_report_schema_2_2(payload)
        write_json(json_output_path, payload)

        # 生成 HTML 和 PNG，最后按需发送到微信会话。
        progress.update("rendering", 88, "正在排版 HTML 报告…")
        html_text = render_html_report(payload)
        html_output_path.write_text(html_text, encoding="utf-8")
        image_error = ""
        send_requested, send_targets, send_text = resolve_send_delivery(args)
        send_results: list[tuple[str, str, str]] = []
        if not args.no_image:
            progress.update("image", 92, "正在导出日报长图…")
            image_error = export_report_image(
                html_output_path,
                image_output_path,
                viewport_width=max(480, args.image_width),
                timeout_ms=max(5000, args.image_timeout_ms),
                dpi=max(1, args.image_dpi),
            )
        if not args.no_image and (image_error or not image_output_path.is_file()):
            json_output_path.unlink(missing_ok=True)
            html_output_path.unlink(missing_ok=True)
            image_output_path.unlink(missing_ok=True)
            raise RuntimeError(f"PNG 生成失败: {image_error or '未生成图片'}")
        progress.update("history", 97, "正在保存历史索引…")
        with HistoryStore() as history:
            history.upsert_report(payload, daily_stats=daily_stats)
    except BaseException:
        if not args.output_dir:
            import shutil
            cleanup_dir = output_dir.resolve()
            expected_root = (chat_report_dir / "报告数据").resolve()
            if cleanup_dir.parent == expected_root and cleanup_dir.name.startswith(date_label + "报告数据"):
                image_output_path.unlink(missing_ok=True)
                shutil.rmtree(cleanup_dir)
        raise
    if send_requested:
        if args.no_image:
            send_results = [(target, "failed", "已指定 --no-image，无法发送 PNG。") for target in send_targets]
        elif not image_output_path.exists():
            send_results = [(target, "failed", f"PNG 未生成成功: {image_error or 'unknown error'}") for target in send_targets]
        elif not send_targets:
            send_results = [("", "failed", "未指定发送目标会话。")]
        else:
            default_send_message = "\n".join(
                [
                    "群聊洞察报表",
                    f"群聊：{ctx['display_name']}",
                    f"区间：{args.start} -> {args.end}",
                    f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                ]
            )
            if len(send_targets) == 1:
                send_target = send_targets[0]
                try:
                    send_report_png_to_chat(
                        image_output_path,
                        message_lines=[send_text] if send_text else [default_send_message],
                        friend_name=send_target,
                        send_delay=args.send_delay,
                    )
                    send_results.append((send_target, "sent", ""))
                except Exception as exc:
                    detail = str(exc)
                    send_results.append((send_target, "failed", detail))
                    maybe_send_alert(
                        subject=f"[group_insight] 微信发送失败: {send_target}",
                        body=(
                            f"群聊：{ctx['display_name']}\n"
                            f"区间：{args.start} -> {args.end}\n"
                            f"发送目标：{send_target}\n"
                            f"异常类型：{type(exc).__name__}\n"
                            f"异常详情：{detail}\n"
                            f"输出目录：{output_dir}\n"
                            f"请检查 PC 微信是否运行、窗口是否被最小化或锁屏。"
                        ),
                    )
            else:
                multi_results = send_report_png_to_chats(
                    image_output_path,
                    message_lines=[send_text] if send_text else [default_send_message],
                    friend_names=send_targets,
                    send_delay=args.send_delay,
                    send_interval=args.send_interval,
                )
                for friend_name, status, detail in multi_results:
                    send_results.append((friend_name, status, detail))
                    if status == "failed":
                        maybe_send_alert(
                            subject=f"[group_insight] 微信发送失败: {friend_name}",
                            body=(
                                f"群聊：{ctx['display_name']}\n"
                                f"区间：{args.start} -> {args.end}\n"
                                f"发送目标：{friend_name}\n"
                                f"异常详情：{detail}\n"
                                f"输出目录：{output_dir}\n"
                                f"请检查 PC 微信是否运行、窗口是否被最小化或锁屏。"
                            ),
                        )

    print("=" * 72)
    print("群洞察报表生成完成")
    print("=" * 72)
    print(f"群聊: {ctx['display_name']} ({ctx['username']})")
    print(f"区间: {args.start} -> {args.end}")
    print(f"消息数: {len(messages)} | 分片数: {len(chunks)} | dry_run: {args.dry_run}")
    print(
        "分析策略: "
        f"{chunk_plan.get('strategy', 'unknown')} | "
        f"模式 {chunk_plan.get('mode', 'unknown')} | "
        f"估算 tokens {chunk_plan.get('estimated_tokens', 0)}"
    )
    print(f"模型: {provider} / {model}")
    print(f"map 并发: {effective_max_workers}")
    print(f"reduce fan-in: {max(2, args.reduce_fan_in)}")
    if balance_before and balance_after:
        print(f"余额变化: {format_balance_delta(balance_before, balance_after)}")
    print(f"报告数据目录: {output_dir}")
    print(f"PNG目录: {image_dir}")
    print(f"群聊报告目录: {chat_report_dir}")
    print(f"JSON: {json_output_path}")
    print(f"HTML: {html_output_path}")
    if args.no_image:
        print("PNG: skipped (--no-image)")
    elif image_output_path.exists():
        print(f"PNG: {image_output_path}")
    else:
        print(f"PNG: failed ({image_error or 'unknown error'})")
    if send_requested:
        for target, status, detail in send_results:
            if status == "sent":
                print(f"发送: sent -> {target}")
            else:
                print(f"发送: failed -> {target or '(none)'} ({detail})")
    progress.update(
        "completed", 100, "报告生成完成",
        json_path=str(json_output_path), html_path=str(html_output_path),
        png_path=str(image_output_path) if image_output_path.exists() else "",
    )
    if args.result_file:
        result_path = Path(args.result_file).expanduser()
        ensure_dir(result_path.parent)
        write_json(
            result_path,
            {
                "completed": True,
                "protocol_version": 1,
                "report_id": payload["metadata"]["report_id"],
                "version": report_version,
                "chat_dir": str(chat_report_dir.resolve()),
                "data_dir": str(output_dir.resolve()),
                "image_dir": str(image_dir.resolve()),
                "json_path": str(json_output_path.resolve()),
                "html_path": str(html_output_path.resolve()),
                "png_path": str(image_output_path.resolve()) if image_output_path.exists() else "",
                "png_error": image_error,
            },
        )
