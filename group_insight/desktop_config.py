"""Windows 桌面端的本机配置与私有密钥存储。"""

from __future__ import annotations

import json
import os
import hashlib
import re
import shutil
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .llm import (
    normalize_deepseek_model,
    normalize_gemini_model,
    normalize_gemini_thinking_level,
    normalize_provider_api_url,
)
from .settings import (
    DEFAULT_API_URL,
    DEFAULT_DEEPSEEK_MODEL,
    DEFAULT_DEEPSEEK_REASONING_EFFORT,
    DEFAULT_GEMINI_API_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_THINKING_LEVEL,
    DEFAULT_OUTPUT_ROOT,
    WECHAT_DATA_API_URL,
    WECHAT_DATA_LOCAL_SOURCE_DIR,
    WECHAT_DATA_LOCAL_SOURCE_PORT,
)


APP_IDENTIFIER = "com.bluntvoice.wechat-chat-summary"
# 更名前测试安装包的数据迁移入口；属于兼容路径，不是当前产品显示名称。
LEGACY_DESKTOP_DATA_DIR = Path(r"D:\工具\WeChat Chat Summary\data")
LEGACY_MIGRATION_MARKER = ".legacy-data-migration-v1.json"
MIGRATED_DATA_FILES = ("config.json", "secrets.env", "history.sqlite3")
MCP_DEFAULT_HOST = "127.0.0.1"
MCP_DEFAULT_PORT = 8765
SCHEDULE_CONFIG_VERSION = 2
SCHEDULE_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
SCHEDULE_STATUSES = {"", "pending", "running", "success", "failed"}
AI_PROVIDERS = ("deepseek", "gemini", "openai-compatible")
PROVIDER_KEY_NAMES = {
    "deepseek": "DEEPSEEK_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openai-compatible": "OPENAI_COMPATIBLE_API_KEY",
}


def provider_switch_defaults(current: dict[str, Any], values: dict[str, Any]) -> dict[str, str]:
    """切换时禁止把上一服务的地址与模型作为新服务的缺省值。"""
    provider = str(values.get("provider", current["provider"])).strip().lower()
    if provider == current["provider"]:
        return {}
    if provider == "gemini":
        return {"api_url": DEFAULT_GEMINI_API_URL, "model": DEFAULT_GEMINI_MODEL}
    if provider == "deepseek":
        return {"api_url": DEFAULT_API_URL, "model": DEFAULT_DEEPSEEK_MODEL}
    return {"api_url": "", "model": ""}


def normalize_desktop_model(provider: str, model: str) -> str:
    """规范化桌面端模型；保留非空的服务商自定义模型标识。"""

    normalized_provider = (provider or "deepseek").strip().lower()
    normalized_model = (model or "").strip()
    if normalized_provider == "gemini":
        return normalize_gemini_model(normalized_model)
    if normalized_provider != "deepseek":
        if not normalized_model:
            raise ValueError("模型名称不能为空。")
        return normalized_model
    return normalize_deepseek_model(normalized_model)


def _normalize_remembered_models(value: Any) -> dict[str, list[str]]:
    """规范化通过连接测试的模型记录，并保留服务商模型标识的原始大小写。"""

    if value in (None, ""):
        return {provider: [] for provider in AI_PROVIDERS}
    if not isinstance(value, dict):
        raise ValueError("已验证模型记录必须是 JSON 对象。")
    result: dict[str, list[str]] = {}
    for provider in AI_PROVIDERS:
        raw_models = value.get(provider, [])
        if raw_models in (None, ""):
            raw_models = []
        if not isinstance(raw_models, list):
            raise ValueError("已验证模型记录必须按 AI Provider 保存为数组。")
        models: list[str] = []
        for raw_model in raw_models:
            if not isinstance(raw_model, str):
                raise ValueError("已验证模型标识必须是文本。")
            model = normalize_desktop_model(provider, raw_model)
            if model not in models:
                models.append(model)
        result[provider] = models
    return result


def _fallback_app_local_data_dir() -> Path:
    """为非 Tauri 入口提供与 Windows LocalAppData 一致的兜底路径。"""

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / APP_IDENTIFIER
    return Path.home() / ".local" / "share" / APP_IDENTIFIER


def desktop_data_dir() -> Path:
    """返回软件自身数据目录；桌面正式入口优先使用 Tauri 解析结果。"""

    configured = os.environ.get("WECHAT_CHAT_SUMMARY_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    tauri_resolved = os.environ.get("WECHAT_CHAT_SUMMARY_APP_LOCAL_DATA_DIR", "").strip()
    return Path(tauri_resolved).expanduser() if tauri_resolved else _fallback_app_local_data_dir()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_sqlite(source: Path, destination: Path) -> None:
    source_uri = f"file:{source.resolve().as_posix()}?mode=ro"
    source_connection = sqlite3.connect(source_uri, uri=True)
    destination_connection = sqlite3.connect(destination)
    try:
        source_connection.backup(destination_connection)
        result = destination_connection.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"SQLite 迁移副本完整性检查失败: {result}")
    finally:
        destination_connection.close()
        source_connection.close()


def migrate_legacy_desktop_data(
    target_dir: Path | None = None,
    legacy_dir: Path = LEGACY_DESKTOP_DATA_DIR,
) -> dict[str, Any]:
    """一次性安全复制旧桌面数据；保留旧目录，不覆盖任何新目录文件。"""

    target = (target_dir or desktop_data_dir()).expanduser()
    marker = target / LEGACY_MIGRATION_MARKER
    if marker.exists():
        return {"status": "already-migrated", "copied": []}
    if not legacy_dir.is_dir() or legacy_dir.resolve() == target.resolve():
        target.mkdir(parents=True, exist_ok=True)
        return {"status": "not-needed", "copied": []}

    source_files = [name for name in MIGRATED_DATA_FILES if (legacy_dir / name).is_file()]
    if not source_files:
        target.mkdir(parents=True, exist_ok=True)
        return {"status": "not-needed", "copied": []}

    target.mkdir(parents=True, exist_ok=True)
    existing = [name for name in MIGRATED_DATA_FILES if (target / name).exists()]
    if existing:
        return {"status": "target-in-use", "copied": [], "existing": existing}

    staging = target.parent / f".{target.name}.legacy-migration-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        for name in source_files:
            source = legacy_dir / name
            destination = staging / name
            if name == "history.sqlite3":
                _backup_sqlite(source, destination)
            else:
                shutil.copy2(source, destination)
                if _sha256(source) != _sha256(destination):
                    raise RuntimeError(f"旧数据复制校验失败: {name}")

        if any((target / name).exists() for name in source_files):
            raise RuntimeError("AppData 目标文件在迁移期间发生变化，已停止以避免覆盖。")
        for name in source_files:
            (staging / name).replace(target / name)

        marker_payload = {
            "version": 1,
            "migrated_at": datetime.now().isoformat(timespec="seconds"),
            "source": str(legacy_dir),
            "target": str(target),
            "copied": source_files,
            "source_retained": True,
        }
        marker.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"status": "migrated", "copied": source_files}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def ensure_desktop_data_dir() -> Path:
    """建立标准数据目录；显式测试/开发覆盖路径不触发旧数据迁移。"""

    target = desktop_data_dir()
    if os.environ.get("WECHAT_CHAT_SUMMARY_DATA_DIR", "").strip():
        target.mkdir(parents=True, exist_ok=True)
    else:
        migrate_legacy_desktop_data(target)
    return target


def default_settings() -> dict[str, Any]:
    return {
        "wechat_api_url": WECHAT_DATA_API_URL,
        "wechat_local_source_dir": WECHAT_DATA_LOCAL_SOURCE_DIR,
        "wechat_local_source_port": WECHAT_DATA_LOCAL_SOURCE_PORT,
        "provider": "deepseek",
        "api_url": DEFAULT_API_URL,
        "model": DEFAULT_DEEPSEEK_MODEL,
        "remembered_models": {provider: [] for provider in AI_PROVIDERS},
        "thinking": False,
        "gemini_thinking_level": DEFAULT_GEMINI_THINKING_LEVEL,
        "reasoning_effort": DEFAULT_DEEPSEEK_REASONING_EFFORT,
        "export_root": str(DEFAULT_OUTPUT_ROOT or ""),
        "image_dpi": 300,
        "range_mode": "single",
        "range_output_mode": "daily",
        "last_chat_id": "",
        "last_chat_name": "",
        "schedule_enabled": False,
        "schedule_time": "22:30",
        "schedule_date_mode": "today",
        "schedule_chat_id": "",
        "schedule_chat_name": "",
        "schedule_last_attempt_date": "",
        "schedule_last_run_date": "",
        "schedule_last_status": "",
        "schedule_config_version": SCHEDULE_CONFIG_VERSION,
        "schedule_tasks": [],
        "summarized_chat_ids": [],
        "mcp_enabled": False,
        "mcp_port": MCP_DEFAULT_PORT,
    }


def _config_path() -> Path:
    return ensure_desktop_data_dir() / "config.json"


def _secret_path() -> Path:
    return ensure_desktop_data_dir() / "secrets.env"


def _schedule_task_id(chat_id: str) -> str:
    """为旧单群配置生成稳定 ID，重复迁移不会产生第二条任务。"""

    digest = hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:16]
    return f"schedule-{digest}"


def _normalize_schedule_tasks(value: Any) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError("定时总结任务必须是数组。")
    result: list[dict[str, Any]] = []
    seen_chat_ids: set[str] = set()
    seen_task_ids: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError("定时总结任务格式无效。")
        chat_id = str(raw.get("chat_id") or "").strip()
        if not chat_id:
            raise ValueError("定时总结任务缺少群聊 ID。")
        if chat_id in seen_chat_ids:
            raise ValueError("同一群聊只能设置一个定时总结任务。")
        task_id = re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("task_id") or ""))[:80]
        task_id = task_id or _schedule_task_id(chat_id)
        if task_id in seen_task_ids:
            raise ValueError("定时总结任务 ID 重复。")
        schedule_time = str(raw.get("time") or "22:30").strip()
        if not SCHEDULE_TIME_PATTERN.fullmatch(schedule_time):
            raise ValueError("定时总结时间必须使用 HH:MM 格式。")
        date_mode = str(raw.get("date_mode") or "today").strip().lower()
        if date_mode not in {"today", "yesterday"}:
            raise ValueError("定时报告日期仅支持 today 或 yesterday。")
        last_status = str(raw.get("last_run_status") or "").strip().lower()
        if last_status not in SCHEDULE_STATUSES:
            last_status = ""
        result.append(
            {
                "task_id": task_id,
                "chat_id": chat_id,
                "chat_name": str(raw.get("chat_name") or chat_id).strip() or chat_id,
                "time": schedule_time,
                "date_mode": date_mode,
                "enabled": bool(raw.get("enabled", True)),
                "created_at": str(raw.get("created_at") or ""),
                "last_attempt_date": str(raw.get("last_attempt_date") or ""),
                "last_run_at": str(raw.get("last_run_at") or ""),
                "last_report_date": str(raw.get("last_report_date") or ""),
                "last_run_status": last_status,
            }
        )
        seen_chat_ids.add(chat_id)
        seen_task_ids.add(task_id)
    return result


def _migrate_legacy_schedule(
    settings: dict[str, Any], raw_payload: dict[str, Any]
) -> bool:
    """把旧单群配置幂等迁移为任务数组，并保留旧字段供兼容读取。"""

    if "schedule_tasks" in raw_payload:
        settings["schedule_tasks"] = _normalize_schedule_tasks(raw_payload["schedule_tasks"])
        settings["schedule_config_version"] = SCHEDULE_CONFIG_VERSION
        return False
    chat_id = str(raw_payload.get("schedule_chat_id") or "").strip()
    if not chat_id:
        settings["schedule_tasks"] = []
        settings["schedule_config_version"] = SCHEDULE_CONFIG_VERSION
        return False
    settings["schedule_tasks"] = _normalize_schedule_tasks(
        [
            {
                "task_id": _schedule_task_id(chat_id),
                "chat_id": chat_id,
                "chat_name": raw_payload.get("schedule_chat_name") or chat_id,
                "time": raw_payload.get("schedule_time") or "22:30",
                "date_mode": raw_payload.get("schedule_date_mode") or "today",
                "enabled": bool(raw_payload.get("schedule_enabled", False)),
                "last_attempt_date": raw_payload.get("schedule_last_attempt_date") or "",
                "last_report_date": raw_payload.get("schedule_last_run_date") or "",
                "last_run_status": raw_payload.get("schedule_last_status") or "",
            }
        ]
    )
    settings["schedule_config_version"] = SCHEDULE_CONFIG_VERSION
    return True


def _load_secrets(legacy_provider: str | None = None) -> dict[str, str]:
    result = {provider: "" for provider in AI_PROVIDERS}
    path = _secret_path()
    if not path.exists():
        return result
    legacy = ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if "=" not in raw_line:
            continue
        key, value = raw_line.split("=", 1)
        if key == "AI_API_KEY":
            legacy = value
        for provider, name in PROVIDER_KEY_NAMES.items():
            if key == name:
                result[provider] = value
    if legacy and not any(result.values()):
        if legacy_provider is None:
            config = _config_path()
            saved = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
            legacy_provider = str(saved.get("provider") or "deepseek").strip().lower()
        target = legacy_provider if legacy_provider in result else "deepseek"
        result[target] = legacy
    return result


def _write_secrets(secrets: dict[str, str]) -> None:
    temporary = _secret_path().with_suffix(".env.tmp")
    temporary.write_text(
        "".join(f"{name}={secrets.get(provider, '')}\n" for provider, name in PROVIDER_KEY_NAMES.items()),
        encoding="utf-8",
    )
    temporary.replace(_secret_path())


def load_desktop_api_key(provider: str) -> str:
    """只供本机受信任进程读取指定 Provider 的私有 Key。"""

    normalized = (provider or "").strip().lower()
    if normalized not in AI_PROVIDERS:
        return ""
    return _load_secrets().get(normalized, "")


def load_desktop_settings(*, include_secret: bool = False) -> dict[str, Any]:
    settings = default_settings()
    path = _config_path()
    raw_payload: dict[str, Any] = {}
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            raw_payload = payload
            settings.update(payload)
    settings["remembered_models"] = _normalize_remembered_models(
        settings.get("remembered_models")
    )
    migrated = _migrate_legacy_schedule(settings, raw_payload)
    if migrated:
        persisted = dict(raw_payload)
        persisted["schedule_config_version"] = SCHEDULE_CONFIG_VERSION
        persisted["schedule_tasks"] = settings["schedule_tasks"]
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(persisted, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    provider = str(settings.get("provider") or "deepseek").strip().lower()
    secrets = _load_secrets(provider)
    secret = secrets.get(provider, "")
    settings["api_key_configured"] = bool(secret)
    settings["deepseek_api_key_configured"] = bool(secrets["deepseek"])
    settings["gemini_api_key_configured"] = bool(secrets["gemini"])
    settings["openai_compatible_api_key_configured"] = bool(secrets["openai-compatible"])
    settings["mcp_host"] = MCP_DEFAULT_HOST
    settings["mcp_endpoint"] = f"http://{MCP_DEFAULT_HOST}:{int(settings.get('mcp_port') or MCP_DEFAULT_PORT)}/mcp"
    if include_secret:
        settings["api_key"] = secret
    return settings


def save_desktop_settings(values: dict[str, Any]) -> dict[str, Any]:
    current = load_desktop_settings(include_secret=False)
    secrets = _load_secrets(str(current.get("provider") or "deepseek"))
    current.update(provider_switch_defaults(current, values))
    allowed = {
        "wechat_api_url",
        "wechat_local_source_dir",
        "wechat_local_source_port",
        "provider",
        "api_url",
        "model",
        "remembered_models",
        "thinking",
        "gemini_thinking_level",
        "reasoning_effort",
        "export_root",
        "image_dpi",
        "range_mode",
        "range_output_mode",
        "last_chat_id",
        "last_chat_name",
        "schedule_enabled",
        "schedule_time",
        "schedule_date_mode",
        "schedule_chat_id",
        "schedule_chat_name",
        "schedule_last_attempt_date",
        "schedule_last_run_date",
        "schedule_last_status",
        "schedule_config_version",
        "schedule_tasks",
        "summarized_chat_ids",
        "mcp_enabled",
        "mcp_port",
    }
    for key in allowed:
        if key in values:
            current[key] = values[key]
    current["provider"] = str(current["provider"]).strip().lower()
    if current["provider"] not in AI_PROVIDERS:
        raise ValueError("AI Provider 仅支持 DeepSeek、Google Gemini 或 OpenAI Compatible。")
    current["model"] = normalize_desktop_model(
        current["provider"], str(current.get("model") or "")
    )
    current["remembered_models"] = _normalize_remembered_models(
        current.get("remembered_models")
    )
    current["gemini_thinking_level"] = normalize_gemini_thinking_level(
        current.get("gemini_thinking_level")
    ) if current["provider"] == "gemini" else DEFAULT_GEMINI_THINKING_LEVEL
    current["api_url"] = normalize_provider_api_url(
        str(current.get("api_url") or ""), current["provider"]
    )
    current["thinking"] = bool(current.get("thinking", False)) if current["provider"] == "deepseek" else False
    effort = DEFAULT_DEEPSEEK_REASONING_EFFORT
    if current["provider"] == "deepseek":
        effort = str(current.get("reasoning_effort") or DEFAULT_DEEPSEEK_REASONING_EFFORT).strip().lower()
    if effort not in {"high", "max"}:
        raise ValueError("DeepSeek Reasoning Effort 只能是 high 或 max。")
    current["reasoning_effort"] = effort
    local_source_port = int(current.get("wechat_local_source_port") or WECHAT_DATA_LOCAL_SOURCE_PORT)
    if local_source_port < 1024 or local_source_port > 65535:
        raise ValueError("本地上游源码服务端口必须在 1024 到 65535 之间。")
    current["wechat_local_source_port"] = local_source_port
    schedule_date_mode = str(current.get("schedule_date_mode") or "today").strip().lower()
    if schedule_date_mode not in {"today", "yesterday"}:
        raise ValueError("定时报告日期仅支持 today 或 yesterday。")
    current["schedule_date_mode"] = schedule_date_mode
    current["schedule_config_version"] = SCHEDULE_CONFIG_VERSION
    current["schedule_tasks"] = _normalize_schedule_tasks(current.get("schedule_tasks", []))
    range_output_mode = str(current.get("range_output_mode") or "daily").strip().lower()
    if range_output_mode not in {"daily", "combined"}:
        raise ValueError("自定义日期生成方式仅支持 daily 或 combined。")
    current["range_output_mode"] = range_output_mode
    port = int(current.get("mcp_port") or MCP_DEFAULT_PORT)
    if port < 1024 or port > 65535:
        raise ValueError("MCP 端口必须在 1024 到 65535 之间。")
    current["mcp_port"] = port
    if "api_key" in values:
        api_key = str(values.get("api_key") or "").strip()
        if "\n" in api_key or "\r" in api_key:
            raise ValueError("API Key 必须是单行文本。")
        secrets[current["provider"]] = api_key
    public = {key: current[key] for key in allowed if key in current}
    temporary = _config_path().with_suffix(".json.tmp")
    temporary.write_text(json.dumps(public, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(_config_path())
    _write_secrets(secrets)
    return load_desktop_settings(include_secret=False)


def remember_desktop_model(provider: str, model: str) -> dict[str, Any]:
    """把已通过连接测试的模型置于对应 Provider 的最近记录首位。"""

    normalized_provider = (provider or "").strip().lower()
    if normalized_provider not in AI_PROVIDERS:
        raise ValueError("AI Provider 仅支持 DeepSeek、Google Gemini 或 OpenAI Compatible。")
    normalized_model = normalize_desktop_model(normalized_provider, model)
    current = load_desktop_settings(include_secret=False)
    remembered = _normalize_remembered_models(current.get("remembered_models"))
    remembered[normalized_provider] = [
        normalized_model,
        *(item for item in remembered[normalized_provider] if item != normalized_model),
    ]
    return save_desktop_settings({"remembered_models": remembered})
