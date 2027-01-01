"""桌面端与 Python 分析核心之间的 JSONL 桥接进程。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import re
import copy
import shutil
import tempfile
from .anonymization import anonymize_report, first_seen_members
from .report_lock import report_lock
from pathlib import Path
from typing import Any

from .desktop_config import (
    PROVIDER_KEY_NAMES,
    ensure_desktop_data_dir,
    provider_switch_defaults,
    load_desktop_api_key,
    load_desktop_settings,
    remember_desktop_model,
    save_desktop_settings,
)
from .fetching import fetch_structured_messages
from .heatmap import build_heatmap_data, ensure_chat_daily_stats
from .history_store import HistoryStore
from .progress import read_progress
from .llm import (
    DeepSeekClient,
    GeminiClient,
    OpenAICompatibleClient,
    normalize_chat_completions_url,  # 兼容旧桥接导入
    normalize_gemini_thinking_level,
    normalize_provider_api_url,
)
from .redaction import delete_report_content, list_redaction_targets, redact_report_document
from .rendering import render_html_report
from .report_paths import allocate_report_paths, build_report_date_label
from .report_schema import upgrade_legacy_report, validate_report_schema_2_2
from .settings import DEFAULT_REPORT_IMAGE_TIMEOUT_MS, DEFAULT_REPORT_IMAGE_WIDTH
from .transport import export_report_image
from .wechat_data_api import WeChatDataAPIClient, WeChatDataAPIError


def _force_utf8_stdio() -> None:
    """避免 Windows 管道在包含 emoji 的群名上回退到 GBK。"""

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _client(settings: dict[str, Any], *, timeout: float = 15.0) -> WeChatDataAPIClient:
    return WeChatDataAPIClient(
        str(settings.get("wechat_api_url", "")),
        timeout=timeout,
    )


def _list_chats(settings: dict[str, Any]) -> dict[str, Any]:
    payload = _client(settings).list_sessions(limit=1000)
    with HistoryStore() as history:
        summarized = set(history.summarized_chat_ids())
    seen: set[str] = set()
    chats: list[dict[str, Any]] = []
    for item in payload.get("sessions", []):
        if not isinstance(item, dict) or not bool(item.get("isGroup")):
            continue
        username = str(item.get("username") or "").strip()
        name = str(item.get("name") or username).strip()
        if not username or username in seen:
            continue
        seen.add(username)
        chats.append({"id": username, "name": name, "summarized": username in summarized})
    chats.sort(key=lambda item: (not bool(item["summarized"]), item["name"].casefold(), item["id"]))
    return {
        "status": "connected",
        "connected": True,
        "account": str(payload.get("account") or ""),
        "source": str(payload.get("source") or ""),
        "chats": chats,
    }


def _test_wechat(settings: dict[str, Any]) -> dict[str, Any]:
    """探测当前 API 状态；不根据连接失败推断软件是否安装。"""

    try:
        result = _list_chats(settings)
    except WeChatDataAPIError as exc:
        detail = str(exc)
        if "无效 JSON" in detail or "响应不是 JSON 对象" in detail:
            status = "invalid_response"
        elif "请求失败" in detail or "返回 HTTP" in detail:
            status = "service_error"
        else:
            status = "unreachable"
        return {
            "status": status,
            "connected": False,
            "group_count": 0,
            "detail": detail,
        }
    return {key: value for key, value in result.items() if key != "chats"} | {
        "group_count": len(result["chats"])
    }


def _test_ai(settings: dict[str, Any]) -> dict[str, Any]:
    api_key = str(settings.get("api_key") or "").strip()
    if not api_key:
        raise ValueError("请先填写 AI API Key。")
    provider = str(settings.get("provider") or "deepseek")
    api_url = normalize_provider_api_url(str(settings.get("api_url") or ""), provider)
    common = {
        "api_key": api_key,
        "model": str(settings.get("model") or "").strip(),
        "api_url": api_url,
        "timeout": 45,
        "max_retries": 1,
    }
    if provider == "deepseek":
        client = DeepSeekClient(
            **common,
            thinking_enabled=bool(settings.get("thinking", False)),
            reasoning_effort=str(settings.get("reasoning_effort") or "high"),
        )
    elif provider == "gemini":
        client = GeminiClient(**common, thinking_level=settings.get("gemini_thinking_level", ""))
    elif provider == "openai-compatible":
        client = OpenAICompatibleClient(**common)
    else:
        raise ValueError("不支持的 AI Provider。")
    result = client.chat_json(
        "你是连接测试助手，只输出 JSON。",
        '只返回 {"ok": true}。',
        max_tokens=1024 if provider == "gemini" else 32,
        temperature=0,
    )
    response_model = str(getattr(client, "last_response_model", "") or "").strip()
    model_verified = bool(response_model) and (
        response_model.casefold() == client.model.casefold()
        or (provider == "gemini" and response_model.casefold().startswith(f"{client.model.casefold()}-"))
    )
    if provider == "gemini" and not response_model:
        raise RuntimeError("Gemini 未返回 modelVersion，无法核验实际响应模型。")
    if response_model and not model_verified:
        raise RuntimeError(
            f"API 实际响应模型为 {response_model}，与已选择的 {client.model} 不一致。".replace(api_key, "[REDACTED]")
        )
    return {
        "connected": True,
        "provider": provider,
        "model": client.model,
        "response_model": response_model,
        "model_verified": model_verified,
        "response": result,
    }


def build_report_entrypoint(*, frozen: bool | None = None) -> list[str]:
    """返回开发环境或安装版分析引擎的报告子进程入口。"""

    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if is_frozen:
        return [sys.executable, "--run-report"]
    return [sys.executable, "-m", "group_insight"]


def _generate(settings: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    required = ["chat", "start", "end", "export_root"]
    missing = [key for key in required if not str(payload.get(key) or settings.get(key) or "").strip()]
    if missing:
        raise ValueError(f"缺少生成参数: {', '.join(missing)}")
    provider = str(settings.get("provider") or "deepseek")
    api_key = str(settings.get("api_key") or "").strip()
    if not api_key:
        raise ValueError("未配置 AI API Key。")
    if provider not in PROVIDER_KEY_NAMES:
        raise ValueError("不支持的 AI Provider。")
    api_url = normalize_provider_api_url(str(settings.get("api_url") or ""), provider)
    export_root = Path(str(payload.get("export_root") or settings.get("export_root"))).expanduser()
    export_root.mkdir(parents=True, exist_ok=True)
    job_id = re.sub(r"[^A-Za-z0-9_-]", "", str(payload.get("job_id") or "current"))[:80] or "current"
    generation_source = "regenerate" if payload.get("regenerated_from_report_id") else str(
        payload.get("generation_source") or "manual"
    ).strip().lower()
    if generation_source not in {"manual", "scheduled", "regenerate"}:
        raise ValueError("生成来源必须是 manual、scheduled 或 regenerate。")
    jobs_dir = ensure_desktop_data_dir() / "jobs"
    progress_path = jobs_dir / f"{job_id}.json"
    result_path = jobs_dir / f"{job_id}.result.json"
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    for stale_path in (progress_path, result_path):
        if stale_path.exists():
            stale_path.unlink()

    command = [
        *build_report_entrypoint(),
        "--chat",
        str(payload["chat"]),
        "--start",
        str(payload["start"]),
        "--end",
        str(payload["end"]),
        "--output-root",
        str(export_root),
        "--wechat-api-url",
        str(settings.get("wechat_api_url") or ""),
        "--wechat-local-source-dir",
        str(settings.get("wechat_local_source_dir") or ""),
        "--wechat-local-source-port",
        str(int(settings.get("wechat_local_source_port") or 10393)),
        "--provider",
        provider,
        "--api-url",
        api_url,
        "--model",
        str(settings.get("model") or ""),
        "--image-dpi",
        str(int(settings.get("image_dpi") or 300)),
        "--no-send-after-run",
        "--progress-file",
        str(progress_path),
        "--result-file",
        str(result_path),
    ]
    if provider == "deepseek":
        command.append("--thinking" if bool(settings.get("thinking", False)) else "--no-thinking")
        if bool(settings.get("thinking", False)):
            command.extend(["--reasoning-effort", str(settings.get("reasoning_effort") or "high")])

    environment = os.environ.copy()
    for name in (*PROVIDER_KEY_NAMES.values(), "AI_API_KEY"):
        environment.pop(name, None)
    if provider == "gemini":
        level = normalize_gemini_thinking_level(settings.get("gemini_thinking_level"))
        # 桌面端选择跟随模型时也要覆盖外部环境与 CLI .env 的配置。
        environment["GEMINI_THINKING_LEVEL"] = level or "default"
        if level:
            command.extend(["--gemini-thinking-level", level])
    environment.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            PROVIDER_KEY_NAMES[provider]: api_key,
            "GROUP_INSIGHT_NO_VENV_REDIRECT": "1",
            "GROUP_INSIGHT_GENERATION_SOURCE": generation_source,
            "GROUP_INSIGHT_REGENERATED_FROM": str(payload.get("regenerated_from_report_id") or ""),
        }
    )
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    completed = subprocess.run(
        command,
        cwd=str(Path(__file__).resolve().parent.parent),
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    output = "\n".join(part for part in [completed.stdout, completed.stderr] if part).strip()
    if completed.returncode != 0:
        tail = "\n".join(output.splitlines()[-20:])
        raise RuntimeError(tail or f"分析进程退出码: {completed.returncode}")

    if not result_path.is_file():
        raise RuntimeError("分析进程未返回结构化结果文件。")
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"结构化生成结果无法读取: {exc}") from exc
    if (
        not isinstance(result, dict)
        or result.get("protocol_version") != 1
        or result.get("completed") is not True
    ):
        raise RuntimeError("结构化生成结果协议版本无效。")
    result["log"] = "\n".join(output.splitlines()[-30:])
    required_outputs = ["json_path", "html_path", "png_path"]
    missing_outputs = [
        key
        for key in required_outputs
        if not result.get(key) or not Path(str(result[key])).exists()
    ]
    if missing_outputs:
        detail = str(result.get("png_error") or ", ".join(missing_outputs))
        raise RuntimeError(f"报告导出不完整: {detail}")
    save_desktop_settings({
        "last_chat_id": str(payload.get("chat") or ""),
        "last_chat_name": str(payload.get("chat_name") or ""),
        "range_mode": str(payload.get("range_mode") or "single"),
    })
    with HistoryStore() as history:
        result["summarized_chat_ids"] = history.summarized_chat_ids()
    return result


def _refresh_history_state(
    settings: dict[str, Any] | None = None,
    *,
    import_reports: bool = True,
) -> dict[str, Any]:
    settings = dict(settings or load_desktop_settings(include_secret=False))
    with HistoryStore() as history:
        export_root = str(settings.get("export_root") or "").strip()
        import_result = (
            history.import_export_root(Path(export_root))
            if export_root and import_reports
            else {"scanned": 0, "imported": 0, "skipped": 0, "failed": 0}
        )
        summarized_chat_ids = history.summarized_chat_ids()
        settings["summarized_chat_ids"] = summarized_chat_ids
        settings["history_import"] = import_result
        if not str(settings.get("last_chat_id") or "") and summarized_chat_ids:
            last_chat_id = summarized_chat_ids[0]
            row = history.connection.execute(
                "SELECT display_name FROM chats WHERE chat_id=?", (last_chat_id,)
            ).fetchone()
            settings["last_chat_id"] = last_chat_id
            settings["last_chat_name"] = str(row["display_name"] if row else "")
        settings["history_chats"] = history.list_history_chats()
    return settings


def _state_with_history() -> dict[str, Any]:
    return _refresh_history_state()


def _get_heatmap_data(payload: dict[str, Any]) -> dict[str, Any]:
    chat_id = str(payload.get("chat_id") or "").strip()
    if not chat_id:
        raise ValueError("请先选择群聊。")
    with HistoryStore() as history:
        result = build_heatmap_data(
            history,
            chat_id=chat_id,
            start_date=str(payload.get("start_date") or ""),
            end_date=str(payload.get("end_date") or ""),
        )
        row = history.connection.execute(
            "SELECT display_name FROM chats WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
        result["chat_name"] = str(row["display_name"] if row else payload.get("chat_name") or chat_id)
        return result


def _ensure_daily_stats(settings: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """按需读取微信消息并仅持久化聚合统计；此路径不创建 AI 客户端。"""

    chat_id = str(payload.get("chat_id") or "").strip()
    if not chat_id:
        raise ValueError("请先选择群聊。")
    api_url = str(settings.get("wechat_api_url") or "").strip()
    chat = _client(settings, timeout=30).resolve_chat(chat_id)

    def fetch_range(start_date: str, end_date: str):
        return fetch_structured_messages(
            chat.username,
            start_date,
            end_date,
            api_url=api_url,
            account=chat.account,
            source=chat.source,
        )

    with HistoryStore() as history:
        result = ensure_chat_daily_stats(
            history,
            chat_id=chat.username,
            chat_name=chat.display_name,
            start_date=str(payload.get("start_date") or ""),
            end_date=str(payload.get("end_date") or ""),
            fetch_range=fetch_range,
        )
    result["chat_name"] = chat.display_name
    result["ai_called"] = False
    return result


def _load_report_document(payload: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    source_path = Path(str(payload.get("json_path") or "")).expanduser()
    if not source_path.is_file():
        raise ValueError("找不到需要编辑的报告 JSON。")
    try:
        raw = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"报告 JSON 无法读取: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("报告 JSON 顶层必须是对象。")
    return source_path, upgrade_legacy_report(raw, source_path)


def _render_report_files(document: dict[str, Any], html_path: Path, png_path: Path,
                         dpi: int, render_info: dict[str, Any] | None = None) -> None:
    """Share local JSON-to-HTML-to-validated-PNG rendering across variants."""
    html_path.write_text(render_html_report(document), encoding="utf-8")
    error = export_report_image(
        html_path, png_path, viewport_width=DEFAULT_REPORT_IMAGE_WIDTH,
        timeout_ms=DEFAULT_REPORT_IMAGE_TIMEOUT_MS, dpi=dpi, render_info=render_info,
    )
    if error or not png_path.is_file():
        raise RuntimeError(f"PNG 生成失败: {error or '未生成图片'}")


def _get_redaction_targets(payload: dict[str, Any]) -> dict[str, Any]:
    _source_path, document = _load_report_document(payload)
    return {
        "version": int(document.get("metadata", {}).get("version") or 1),
        "targets": list_redaction_targets(document),
    }


def _redact_report(settings: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """仅在本机重渲染报告；不读取聊天，也不调用 AI。"""

    _source_path, document = _load_report_document(payload)
    target_ids = payload.get("target_ids", [])
    text_redactions = payload.get("text_redactions", [])
    if not isinstance(target_ids, list) or not isinstance(text_redactions, list) or not (target_ids or text_redactions):
        raise ValueError("请至少选择一项需要屏蔽的报告内容。")
    metadata = document.get("metadata", {})
    chat = metadata.get("chat", {})
    period = metadata.get("period", {})
    configured_output_root = str(settings.get("export_root") or "").strip()
    if not configured_output_root:
        raise ValueError("请先选择独立的报告根目录。")
    output_root = Path(configured_output_root).expanduser()
    paths = allocate_report_paths(
        output_root,
        str(chat.get("name") or "群聊"),
        str(period.get("start") or ""),
        str(period.get("end") or ""),
    )
    json_path = paths.data_dir / f"{paths.data_stem}.json"
    html_path = paths.data_dir / f"{paths.data_stem}.html"
    exports = {
        "json": str(json_path.resolve()),
        "html": str(html_path.resolve()),
        "png": str(paths.image_path.resolve()),
    }
    redacted = redact_report_document(
        document,
        [str(value) for value in target_ids],
        version=paths.version,
        exports=exports,
        text_redactions=text_redactions,
    )
    with HistoryStore() as history:
        redacted["metadata"].update(history.redaction_version_fields(redacted))
    json_path.write_text(json.dumps(redacted, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _render_report_files(redacted, html_path, paths.image_path, max(1, int(settings.get("image_dpi") or 300)))
    except RuntimeError as exc:
        raise RuntimeError(f"屏蔽版 {exc}") from exc
    with HistoryStore() as history:
        history.upsert_report(redacted)
        version_label = history.get_report_detail(redacted["metadata"]["report_id"])["version_label"]
        summarized_chat_ids = history.summarized_chat_ids()
    return {
        "completed": True,
        "report_id": str(redacted.get("metadata", {}).get("report_id") or ""),
        "version": paths.version,
        "redaction_count": len(redacted.get("redactions", []) or []),
        "version_label": version_label,
        "chat_dir": str(paths.chat_dir),
        "data_dir": str(paths.data_dir),
        "image_dir": str(paths.image_dir),
        "json_path": str(json_path),
        "html_path": str(html_path),
        "png_path": str(paths.image_path),
        "summarized_chat_ids": summarized_chat_ids,
    }


def _delete_report_content(settings: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """删除所选报告条目并在本机生成新版本；不读取聊天，也不调用 AI。"""

    _source_path, document = _load_report_document(payload)
    target_ids = payload.get("target_ids", [])
    if not isinstance(target_ids, list) or not target_ids:
        raise ValueError("请至少选择一项需要删除的报告内容。")
    metadata = document.get("metadata", {})
    chat = metadata.get("chat", {})
    period = metadata.get("period", {})
    configured_output_root = str(settings.get("export_root") or "").strip()
    if not configured_output_root:
        raise ValueError("请先选择独立的报告根目录。")
    output_root = Path(configured_output_root).expanduser()
    paths = allocate_report_paths(
        output_root,
        str(chat.get("name") or "群聊"),
        str(period.get("start") or ""),
        str(period.get("end") or ""),
    )
    json_path = paths.data_dir / f"{paths.data_stem}.json"
    html_path = paths.data_dir / f"{paths.data_stem}.html"
    exports = {
        "json": str(json_path.resolve()),
        "html": str(html_path.resolve()),
        "png": str(paths.image_path.resolve()),
    }
    edited = delete_report_content(
        document,
        [str(value) for value in target_ids],
        version=paths.version,
        exports=exports,
    )
    with HistoryStore() as history:
        edited["metadata"].update(history.redaction_version_fields(edited))
    json_path.write_text(json.dumps(edited, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _render_report_files(edited, html_path, paths.image_path, max(1, int(settings.get("image_dpi") or 300)))
    except RuntimeError as exc:
        raise RuntimeError(f"内容删除版 {exc}") from exc
    with HistoryStore() as history:
        history.upsert_report(edited)
        summarized_chat_ids = history.summarized_chat_ids()
    return {
        "completed": True,
        "report_id": str(edited.get("metadata", {}).get("report_id") or ""),
        "version": paths.version,
        "deletion_count": int(edited.get("metadata", {}).get("deletion_count") or 0),
        "chat_dir": str(paths.chat_dir),
        "data_dir": str(paths.data_dir),
        "image_dir": str(paths.image_dir),
        "json_path": str(json_path),
        "html_path": str(html_path),
        "png_path": str(paths.image_path),
        "summarized_chat_ids": summarized_chat_ids,
    }


def _history_document(report_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    with HistoryStore() as history:
        detail = history.get_report_detail(report_id)
    _path, document = _load_report_document({"json_path": detail["exports"]["json"]["path"]})
    if document["metadata"]["report_id"] != report_id:
        raise ValueError("报告文件与历史记录不一致。")
    return detail, document


def _regenerate(settings: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    with HistoryStore() as history:
        detail = history.get_report_detail(str(payload.get("report_id") or ""))
    if detail.get("report_variant", "normal") != "normal" or detail["period_start"][:10] != detail["period_end"][:10]:
        raise ValueError("仅支持正常版单日报告重新生成。")
    arguments = {
        "chat": detail["chat_id"], "chat_name": detail["display_name"],
        "start": detail["period_start"], "end": detail["period_end"],
        "range_mode": "single", "job_id": payload.get("job_id"),
        "regenerated_from_report_id": detail["report_id"],
    }
    try:
        with report_lock(f"generate:{detail['chat_id']}:{detail['period_start'][:10]}:{detail['period_end'][:10]}"):
            return _generate(settings, arguments)
    except RuntimeError as exc:
        if "指定时间范围内没有消息" in str(exc):
            raise RuntimeError("未能读取该报告对应日期的聊天数据，无法重新生成。原历史报告不会受到影响。") from exc
        if "WeChatDataAnalysis" in str(exc) or "连接" in str(exc):
            raise RuntimeError("当前无法读取该日期的微信聊天数据，请先检查 WeChatDataAnalysis 后重试。原历史报告不会受到影响。") from exc
        raise


def _history_png_path(detail: dict[str, Any]) -> Path:
    """Use the indexed export path, or reconstruct a missing legacy path in the known layout."""
    recorded = str(detail["exports"]["png"]["path"] or "").strip()
    if recorded:
        return Path(recorded)
    json_path = Path(detail["exports"]["json"]["path"])
    if json_path.parent.parent.name != "报告数据":
        raise ValueError("历史记录未保存 PNG 路径，且无法从报告目录安全确定导出位置。")
    label = build_report_date_label(detail["period_start"], detail["period_end"])
    suffix = "" if int(detail["version"]) == 1 else f"_v{detail['version']}"
    variant = "-匿名版" if detail.get("report_variant") == "anonymous" else ""
    date = detail["period_start"][:10]
    return json_path.parent.parent.parent / "导出图" / date[:4] / date[5:7] / f"{label}报告{suffix}{variant}.png"


def _index_history_png_path(report_id: str, png_path: Path) -> None:
    with HistoryStore() as history, history.connection:
        history.connection.execute(
            "UPDATE reports SET png_path=? WHERE report_id=?", (str(png_path), report_id),
        )


def _regenerate_report_image(payload: dict[str, Any]) -> dict[str, Any]:
    """Re-render one indexed report from JSON without touching AI, chat data or revisions."""
    report_id = str(payload.get("report_id") or "").strip()
    if not report_id:
        raise ValueError("请先选择一份历史报告。")
    with HistoryStore() as history:
        initial = history.get_report_detail(report_id)
    lock_id = str(initial.get("source_report_id") or report_id)
    with report_lock("derive:" + lock_id):
        with HistoryStore() as history:
            detail = history.get_report_detail(report_id)
        json_path = Path(str(detail["exports"]["json"]["path"] or ""))
        if not json_path.is_file():
            raise ValueError("报告 JSON 已移动或不存在，无法重新生成导出图。")
        _source_path, document = _load_report_document({"json_path": str(json_path)})
        metadata = document.get("metadata")
        if (not isinstance(metadata, dict) or not isinstance(metadata.get("chat"), dict)
                or not isinstance(metadata.get("period"), dict)
                or not isinstance(document.get("content"), dict) or not isinstance(document.get("stats"), dict)
                or not document["content"].get("headline")):
            raise ValueError("报告 JSON 结构不完整，无法重新生成导出图。")
        if metadata.get("report_id") != report_id or int(metadata.get("version") or 0) != int(detail["version"]):
            raise ValueError("报告 JSON 与历史记录的 ID 或版本不一致。")
        png_path = _history_png_path(detail)
        png_path.parent.mkdir(parents=True, exist_ok=True)
        render_info: dict[str, Any] = {}
        with tempfile.TemporaryDirectory(prefix="regenerate-image-", dir=png_path.parent) as temporary:
            staging = Path(temporary)
            staged_html = staging / "report.html"
            staged_png = staging / "report.png"
            settings = load_desktop_settings(include_secret=False)
            try:
                _render_report_files(document, staged_html, staged_png,
                    max(1, int(settings.get("image_dpi") or 300)), render_info)
            except Exception as exc:
                raise RuntimeError(f"重新生成导出图失败：{exc}。原导出图未被修改。") from exc
            unindexed = not detail["exports"]["png"]["path"]
            backup = staging / "previous.png"
            if unindexed and png_path.is_file():
                shutil.copy2(png_path, backup)
            installed = False
            try:
                os.replace(staged_png, png_path)
                installed = True
                if unindexed:
                    _index_history_png_path(report_id, png_path)
            except Exception as exc:
                if installed:
                    try:
                        if backup.is_file():
                            os.replace(backup, png_path)
                        else:
                            png_path.unlink(missing_ok=True)
                    except Exception as restore_exc:
                        raise RuntimeError(f"重新生成导出图失败，且无法自动恢复原导出图：{restore_exc}") from exc
                raise RuntimeError(f"重新生成导出图失败：{exc}。原导出图未被修改。") from exc
        return {
            "completed": True, "ai_called": False, "report_id": report_id,
            "version": int(detail["version"]), "png_path": str(png_path),
            "render_info": render_info,
        }


def _delete_report(payload: dict[str, Any]) -> dict[str, Any]:
    from uuid import uuid4
    report_id = str(payload.get("report_id") or "")
    with HistoryStore() as history:
        initial = history.get_report_detail(report_id)
    # An anonymous image regeneration locks its source so source deletion and
    # derived-file deletion cannot race with the replacement.
    lock_id = str(initial.get("source_report_id") or report_id)
    with report_lock("derive:" + lock_id), HistoryStore() as history:
        detail = history.get_report_detail(report_id)
        rows = history.connection.execute("SELECT json_path, html_path, png_path FROM reports WHERE report_id=? OR source_report_id=?", (report_id, report_id)).fetchall()
        moved = []
        try:
            for row in rows:
                for value in row:
                    if not value:
                        continue
                    path = Path(value).resolve()
                    if path.is_file():
                        backup = path.with_name(path.name + ".deleting-" + uuid4().hex)
                        path.replace(backup)
                        moved.append((path, backup))
            history.delete_report(report_id)
        except Exception:
            for path, backup in reversed(moved):
                backup.replace(path)
            raise
        for _path, backup in moved:
            backup.unlink(missing_ok=True)
        return {"completed": True, "report_id": detail.get("source_report_id") or ""}


def _anonymous_report(settings: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    report_id = str(payload.get("report_id") or "")
    with report_lock("derive:" + report_id):
        detail, document = _history_document(report_id)
        metadata = document["metadata"]
        if metadata.get("report_variant", "normal") != "normal":
            raise ValueError("请从正常报告生成匿名版。")
        order = metadata.get("member_first_seen_order")
        if not order:
            try:
                _ctx, messages = fetch_structured_messages(
                    detail["chat_id"], detail["period_start"], detail["period_end"],
                    api_url=str(settings.get("wechat_api_url") or ""),
                    local_source_dir=str(settings.get("wechat_local_source_dir") or ""),
                    local_source_port=int(settings.get("wechat_local_source_port") or 10393),
                )
                order = first_seen_members(messages)
            except Exception as exc:
                raise ValueError("生成匿名版需要读取该日期范围内的成员发言顺序，请先启动 WeChatDataAnalysis 后重试。") from exc
        derived = anonymize_report(document, order)
        validate_report_schema_2_2(derived)
        exports = {}
        for kind in ("json", "html", "png"):
            source = Path(detail["exports"][kind]["path"])
            if not source.is_file():
                raise ValueError("原报告导出文件已移动或不存在，请先恢复文件。")
            exports[kind] = source.with_name(source.stem + "-匿名版" + source.suffix)
        # 临时目录中的完整三件套通过验证后才替换；失败恢复旧派生文件。
        with tempfile.TemporaryDirectory(prefix="anonymous-", dir=exports["json"].parent) as temporary:
            staging = Path(temporary)
            staged = {kind: staging / path.name for kind, path in exports.items()}
            staged["json"].write_text(json.dumps(derived, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                _render_report_files(derived, staged["html"], staged["png"], max(1, int(settings.get("image_dpi") or 300)))
            except RuntimeError as exc:
                raise RuntimeError(f"匿名版 {exc}") from exc
            backups = {}
            installed = []
            try:
                for kind, target in exports.items():
                    if target.exists():
                        backup = staging / (kind + ".backup")
                        target.replace(backup)
                        backups[kind] = backup
                    staged[kind].replace(target)
                    installed.append(kind)
                indexed = copy.deepcopy(derived)
                indexed["metadata"]["exports"] = {kind: str(path) for kind, path in exports.items()}
                with HistoryStore() as history:
                    history.upsert_report(indexed)
            except Exception:
                for kind in installed:
                    exports[kind].unlink(missing_ok=True)
                for kind, backup in backups.items():
                    backup.replace(exports[kind])
                raise
        return {"completed": True, "ai_called": False, "report_id": derived["metadata"]["report_id"],
                "version": derived["metadata"]["version"], **{kind + "_path": str(path) for kind, path in exports.items()}}


def handle(command: str, payload: dict[str, Any]) -> dict[str, Any]:
    if command == "delete_report":
        return _delete_report(payload)
    if command == "get_state":
        return _state_with_history()
    if command == "save_settings":
        values = payload.get("settings", payload)
        if not isinstance(values, dict):
            raise ValueError("设置必须是 JSON 对象。")
        return save_desktop_settings(values)
    if command == "refresh_history_state":
        settings = load_desktop_settings(include_secret=False)
        overrides = payload.get("settings", {})
        if isinstance(overrides, dict):
            settings.update(overrides)
        return _refresh_history_state(
            settings,
            import_reports=bool(payload.get("import_reports", True)),
        )
    if command == "list_history_chats":
        with HistoryStore() as history:
            return {
                "items": history.list_history_chats(
                    keyword=str(payload.get("keyword") or ""),
                    limit=int(payload.get("limit") or 500),
                )
            }
    if command == "list_history_reports":
        with HistoryStore() as history:
            return history.list_reports(
                chat_id=str(payload.get("chat_id") or ""),
                start_date=str(payload.get("start_date") or ""),
                end_date=str(payload.get("end_date") or ""),
                module_filter=str(payload.get("module_filter") or "all"),
                keyword=str(payload.get("keyword") or ""),
                version_strategy=str(payload.get("version_strategy") or "latest"),
                limit=int(payload.get("limit") or 50),
                offset=int(payload.get("offset") or 0),
            )
    if command == "get_history_report":
        with HistoryStore() as history:
            return history.get_report_detail(str(payload.get("report_id") or ""))
    if command == "search_history":
        with HistoryStore() as history:
            return history.search_history(
                str(payload.get("keyword") or payload.get("query") or ""),
                chat_id=str(payload.get("chat_id") or ""),
                start_date=str(payload.get("start_date") or ""),
                end_date=str(payload.get("end_date") or ""),
                module_filter=str(payload.get("module_filter") or "all"),
                version_strategy=str(payload.get("version_strategy") or "latest"),
                limit=int(payload.get("limit") or 50),
                offset=int(payload.get("offset") or 0),
            )
    if command == "get_report_versions":
        with HistoryStore() as history:
            return {"items": history.list_report_versions(str(payload.get("report_id") or ""))}
    if command == "list_history_resources":
        with HistoryStore() as history:
            return history.list_resources(
                report_id=str(payload.get("report_id") or ""),
                chat_id=str(payload.get("chat_id") or ""),
                keyword=str(payload.get("keyword") or ""),
                limit=int(payload.get("limit") or 200),
                offset=int(payload.get("offset") or 0),
            )
    if command == "regenerate_report_image":
        return _regenerate_report_image(payload)
    if command == "get_heatmap_data":
        return _get_heatmap_data(payload)
    if command == "ensure_daily_stats":
        settings = load_desktop_settings(include_secret=False)
        overrides = payload.get("settings", {})
        if isinstance(overrides, dict):
            settings.update(overrides)
        return _ensure_daily_stats(settings, payload)

    settings = load_desktop_settings(include_secret=False)
    overrides = payload.get("settings", {})
    if isinstance(overrides, dict):
        settings.update(provider_switch_defaults(settings, overrides))
        settings.update(overrides)
    provider = str(settings.get("provider") or "deepseek")
    settings["api_key"] = (
        str(overrides.get("api_key") or "").strip()
        if isinstance(overrides, dict) and "api_key" in overrides
        else load_desktop_api_key(provider)
    )
    if command == "test_wechat":
        return _test_wechat(settings)
    if command == "list_chats":
        return _list_chats(settings)
    if command == "test_ai":
        result = _test_ai(settings)
        saved = remember_desktop_model(
            str(result.get("provider") or settings.get("provider") or ""),
            str(result.get("model") or ""),
        )
        return {**result, "remembered_models": saved["remembered_models"]}
    if command == "generate":
        with report_lock(f"generate:{payload.get('chat')}:{str(payload.get('start'))[:10]}:{str(payload.get('end'))[:10]}"):
            return _generate(settings, payload)
    if command == "regenerate_report":
        return _regenerate(settings, payload)
    if command == "anonymous_report":
        return _anonymous_report(settings, payload)
    if command == "get_progress":
        job_id = re.sub(r"[^A-Za-z0-9_-]", "", str(payload.get("job_id") or "current"))[:80] or "current"
        return read_progress(ensure_desktop_data_dir() / "jobs" / f"{job_id}.json")
    if command == "get_redaction_targets":
        return _get_redaction_targets(payload)
    if command == "redact_report":
        return _redact_report(settings, payload)
    if command == "delete_report_content":
        return _delete_report_content(settings, payload)
    raise ValueError(f"未知命令: {command}")


def main() -> None:
    _force_utf8_stdio()
    if len(sys.argv) > 1 and sys.argv[1] == "--run-mcp-server":
        from .mcp_server import main as run_mcp_server

        sys.argv = [sys.argv[0], *sys.argv[2:]]
        run_mcp_server()
        return
    if bool(getattr(sys, "frozen", False)) and len(sys.argv) > 1 and sys.argv[1] == "--run-report":
        from .cli import main as run_report

        sys.argv = [sys.argv[0], *sys.argv[2:]]
        run_report()
        return
    for raw_line in sys.stdin:
        request_id = ""
        try:
            request = json.loads(raw_line)
            request_id = str(request.get("id") or "")
            command = str(request.get("command") or "")
            payload = request.get("payload") or {}
            if not isinstance(payload, dict):
                raise ValueError("payload 必须是 JSON 对象。")
            response = {"id": request_id, "ok": True, "result": handle(command, payload)}
        except Exception as exc:
            response = {
                "id": request_id,
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
            }
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
