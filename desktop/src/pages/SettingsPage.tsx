import { useEffect, useRef, useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";
import { ChevronDown, CircleHelp, Download, RefreshCw } from "lucide-react";

import { bridge, invokeDesktop, openExternalUrl } from "../services/desktopBridge";
import {
  DATA_SOURCE_UNAVAILABLE_MESSAGE,
  WECHAT_DATA_ANALYSIS_RELEASES,
  type DataSourceCheckResult,
} from "../services/wechatDataSource";
import { INITIAL_SETTINGS, PROVIDER_LABELS, type McpServerStatus, type Settings } from "../types/desktop";

const DEEPSEEK_URL = "https://api.deepseek.com/chat/completions";
const GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta";
const MODEL_SUGGESTIONS: Record<Settings["provider"], string[]> = {
  deepseek: ["deepseek-v4-flash", "deepseek-v4-pro"],
  gemini: ["gemini-helium", "gemini-4-neon", "gemini-4-carbon", "gemini-3.5-flash-lite"],
  "openai-compatible": [],
};

function ModelCombobox({
  provider,
  value,
  rememberedModels,
  onChange,
}: {
  provider: Settings["provider"];
  value: string;
  rememberedModels: string[];
  onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const suggestions = MODEL_SUGGESTIONS[provider];
  const options = Array.from(new Set([...suggestions, ...rememberedModels]));
  const listboxId = `model-options-${provider}`;

  useEffect(() => {
    setOpen(false);
    setActiveIndex(0);
  }, [provider]);

  function chooseModel(model: string) {
    onChange(model);
    setOpen(false);
    inputRef.current?.focus();
  }

  return <div
    className="model-combobox"
    ref={rootRef}
    onBlur={(event) => {
      if (!rootRef.current?.contains(event.relatedTarget as Node | null)) setOpen(false);
    }}
  >
    <div className="model-combobox-control">
      <input
        ref={inputRef}
        role="combobox"
        aria-autocomplete="list"
        aria-expanded={open}
        aria-controls={listboxId}
        aria-activedescendant={open && options.length ? `${listboxId}-${activeIndex}` : undefined}
        placeholder={"例如 " + (suggestions[0] ?? "gpt-4.1-mini")}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "ArrowDown") {
            event.preventDefault();
            setOpen(true);
            setActiveIndex((current) => open
              ? Math.min(current + 1, Math.max(0, options.length - 1))
              : Math.max(0, options.indexOf(value)));
          } else if (event.key === "ArrowUp") {
            event.preventDefault();
            setOpen(true);
            setActiveIndex((current) => open
              ? Math.max(0, current - 1)
              : Math.max(0, options.length - 1));
          } else if (event.key === "Enter" && open && options[activeIndex]) {
            event.preventDefault();
            chooseModel(options[activeIndex]);
          } else if (event.key === "Escape") {
            setOpen(false);
          }
        }}
      />
      <button
        type="button"
        className="model-combobox-toggle"
        aria-label={open ? "收起模型选项" : "展开模型选项"}
        aria-expanded={open}
        aria-controls={listboxId}
        onClick={() => {
          setOpen((current) => !current);
          setActiveIndex(Math.max(0, options.indexOf(value)));
        }}
      >
        <ChevronDown size={16} aria-hidden="true" />
      </button>
    </div>
    {open && <div className="model-combobox-options" id={listboxId} role="listbox">
      {options.length ? options.map((model, index) => <button
        type="button"
        id={`${listboxId}-${index}`}
        role="option"
        aria-selected={model === value}
        className={index === activeIndex ? "active" : undefined}
        key={model}
        onMouseEnter={() => setActiveIndex(index)}
        onClick={() => chooseModel(model)}
      >
        <span>{model}</span>
        <small>{suggestions.includes(model) ? "内置建议" : "已通过连接测试"}</small>
      </button>) : <p>暂无已验证模型；测试成功后会自动加入这里。</p>}
    </div>}
  </div>;
}

export default function SettingsPage({
  active,
  onOpenGuide,
  dataSourceRefreshVersion,
}: {
  active: boolean;
  onOpenGuide: () => void;
  dataSourceRefreshVersion: number;
}) {
  const [settings, setSettings] = useState<Settings>(INITIAL_SETTINGS);
  const [apiKey, setApiKey] = useState("");
  const [mcpStatus, setMcpStatus] = useState<McpServerStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("设置仅保存在本机；MCP Server 默认关闭。");
  const [dataSourceState, setDataSourceState] = useState<"idle" | "testing" | "ready" | "error">("idle");
  const [dataSourceDetail, setDataSourceDetail] = useState("");

  useEffect(() => {
    if (!active) return;
    void loadSettings();
  }, [active, dataSourceRefreshVersion]);

  async function loadSettings() {
    try {
      const saved = await bridge<Settings>("get_state");
      const merged = { ...INITIAL_SETTINGS, ...saved };
      setSettings(merged);
      await checkDataSource(merged, false);
      const status = merged.mcp_enabled
        ? await invokeDesktop<McpServerStatus>("mcp_server_start", { port: merged.mcp_port })
        : await invokeDesktop<McpServerStatus>("mcp_server_status", { port: merged.mcp_port });
      setMcpStatus(status);
    } catch (error) {
      setMessage(`读取设置失败：${error instanceof Error ? error.message : String(error)}`);
    }
  }

  async function checkDataSource(targetSettings: Settings, announce: boolean) {
    setDataSourceState("testing");
    setDataSourceDetail("");
    try {
      const result = await bridge<DataSourceCheckResult>("test_wechat", { settings: targetSettings });
      if (result.connected) {
        setDataSourceState("ready");
        if (announce) setMessage(`数据源已连接，当前可读取 ${result.group_count} 个群聊。`);
        return true;
      }
      setDataSourceState("error");
      setDataSourceDetail(result.detail || "本地 API 当前不可用。");
      if (announce) setMessage(DATA_SOURCE_UNAVAILABLE_MESSAGE);
      return false;
    } catch (error) {
      setDataSourceState("error");
      setDataSourceDetail(error instanceof Error ? error.message : String(error));
      if (announce) setMessage(DATA_SOURCE_UNAVAILABLE_MESSAGE);
      return false;
    }
  }

  function changeProvider(provider: Settings["provider"]) {
    setApiKey("");
    setSettings((current) => ({
      ...current,
      provider,
      api_url: provider === "deepseek" ? DEEPSEEK_URL : provider === "gemini" ? GEMINI_URL : "",
      model: MODEL_SUGGESTIONS[provider][0] ?? "",
      gemini_thinking_level: "",
      thinking: provider === "deepseek" ? current.thinking : false,
    }));
  }

  async function saveAll() {
    setBusy(true);
    try {
      const payload: Record<string, unknown> = { ...settings };
      if (apiKey.trim()) payload.api_key = apiKey.trim();
      const saved = await bridge<Settings>("save_settings", { settings: payload });
      setSettings((current) => ({ ...current, ...saved }));
      setApiKey("");
      setMessage(`设置已保存；当前 Provider：${PROVIDER_LABELS[saved.provider]}。`);
    } catch (error) {
      setMessage(`保存失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setBusy(false);
    }
  }

  async function testWeChat() {
    setBusy(true);
    setMessage("正在测试 WeChatDataAnalysis…");
    try {
      await checkDataSource(settings, true);
    } finally {
      setBusy(false);
    }
  }

  async function openWeChatDataAnalysisDownload() {
    try {
      await openExternalUrl(WECHAT_DATA_ANALYSIS_RELEASES);
    } catch (error) {
      setMessage(`无法打开下载页面：${error instanceof Error ? error.message : String(error)}`);
    }
  }

  async function testAi() {
    setBusy(true);
    setMessage("正在发送最小 JSON 连接测试…");
    try {
      const payload = { ...settings, ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}) };
      const result = await bridge<{
        model: string;
        response_model: string;
        remembered_models: Settings["remembered_models"];
      }>("test_ai", { settings: payload });
      setSettings((current) => ({ ...current, remembered_models: result.remembered_models }));
      setMessage(`AI API 连接成功；响应模型：${result.response_model || result.model}。`);
    } catch (error) {
      setMessage(`AI API 连接失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setBusy(false);
    }
  }

  async function chooseExportRoot() {
    const selected = await open({
      directory: true,
      multiple: false,
      defaultPath: settings.export_root || undefined,
      title: "选择群聊报告根目录",
    });
    if (typeof selected === "string") setSettings((current) => ({ ...current, export_root: selected }));
  }

  async function chooseWeChatLocalSource() {
    const selected = await open({
      directory: true,
      multiple: false,
      defaultPath: settings.wechat_local_source_dir || undefined,
      title: "选择 WeChatDataAnalysis 本地源码目录",
    });
    if (typeof selected === "string") {
      setSettings((current) => ({ ...current, wechat_local_source_dir: selected }));
    }
  }

  async function setMcpEnabled(enabled: boolean) {
    setBusy(true);
    try {
      await bridge<Settings>("save_settings", { settings: { mcp_enabled: enabled, mcp_port: settings.mcp_port } });
      const status = await invokeDesktop<McpServerStatus>(enabled ? "mcp_server_start" : "mcp_server_stop", {
        port: settings.mcp_port,
      });
      setSettings((current) => ({ ...current, mcp_enabled: enabled, mcp_endpoint: status.endpoint }));
      setMcpStatus(status);
      setMessage(enabled ? `MCP Server 已启动：${status.endpoint}` : "MCP Server 已停止。关闭状态已保存。");
    } catch (error) {
      await bridge("save_settings", { settings: { mcp_enabled: false } }).catch(() => undefined);
      setSettings((current) => ({ ...current, mcp_enabled: false }));
      setMessage(`MCP Server 操作失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setBusy(false);
    }
  }

  async function copyMcpConfig() {
    try {
      const endpoint = mcpStatus?.endpoint || `http://127.0.0.1:${settings.mcp_port}/mcp`;
      const config = JSON.stringify(
        { mcpServers: { "wechat-chat-summary": { type: "http", url: endpoint } } },
        null,
        2,
      );
      await navigator.clipboard.writeText(config);
      setMessage("MCP Host 配置已复制。不同 Host 的配置文件位置见项目 README。");
    } catch (error) {
      setMessage(`复制失败：${error instanceof Error ? error.message : String(error)}`);
    }
  }

  const keyConfigured = {
    deepseek: settings.deepseek_api_key_configured,
    gemini: settings.gemini_api_key_configured,
    "openai-compatible": settings.openai_compatible_api_key_configured,
  }[settings.provider];
  const endpoint = mcpStatus?.endpoint || `http://127.0.0.1:${settings.mcp_port}/mcp`;

  return <div className="workspace settings-workspace">
    <header className="topbar"><div><h1>设置</h1></div><button className="button primary small" disabled={busy} onClick={saveAll}>{busy ? "处理中…" : "保存设置"}</button></header>
    <section className="notice" aria-live="polite"><strong>{busy ? "处理中" : "当前状态"}</strong><span>{message}</span></section>

    <div className="settings-sections">
      <section className="settings-section">
        <div className="settings-section-head"><div><span>1</span><h2>数据源</h2></div></div>
        <div className={`data-source-status ${dataSourceState}`} aria-live="polite">
          <div className="data-source-status-main"><div><span>WeChatDataAnalysis</span><strong>{dataSourceState === "ready" ? "已连接" : dataSourceState === "testing" ? "正在检测" : dataSourceState === "error" ? "未检测到服务" : "尚未检测"}</strong></div><code>{settings.wechat_api_url}</code></div>
          <p>{dataSourceState === "ready" ? "WeChatDataAnalysis 服务运行正常，可以读取已加载的微信聊天数据。" : dataSourceState === "testing" ? "正在检查本地数据源是否可用。" : "WeChatDataAnalysis 可能尚未安装、尚未启动，或本地 API 当前不可用。"}</p>
          <div className="data-source-actions"><button className="button secondary inline-icon" disabled={busy || dataSourceState === "testing"} onClick={testWeChat}><RefreshCw size={14} className={dataSourceState === "testing" ? "spinning" : ""} aria-hidden="true" />重新检测</button><button className="button secondary inline-icon" onClick={openWeChatDataAnalysisDownload}><Download size={14} aria-hidden="true" />下载 WeChatDataAnalysis</button><button className="button ghost inline-icon" onClick={onOpenGuide}><CircleHelp size={14} aria-hidden="true" />配置指南</button></div>
          {dataSourceState === "error" && dataSourceDetail && <details><summary>连接详情</summary><code>{dataSourceDetail}</code></details>}
        </div>
        <label><span>WeChatDataAnalysis API</span><input value={settings.wechat_api_url} onChange={(event) => setSettings({ ...settings, wechat_api_url: event.target.value })} /></label>
        <div className="field-grid">
          <label className="wide"><span>昵称修复用本地源码（可选）</span><div className="path-control"><input readOnly placeholder="留空时直接按账号读取实时资料" value={settings.wechat_local_source_dir} /><button className="button secondary" onClick={chooseWeChatLocalSource}>选择目录</button></div></label>
          <label><span>临时服务端口</span><input type="number" min="1024" max="65535" value={settings.wechat_local_source_port} onChange={(event) => setSettings({ ...settings, wechat_local_source_port: Number(event.target.value) })} /></label>
        </div>
        <p className="privacy-copy">仅在检测到群成员昵称异常时启动本地源码后端复读；服务只监听 127.0.0.1，读取完成后自动退出。源码复读不可用时按账号读取实时微信名；仍无法确认的成员会阻止报告生成。真实同名成员按账号排序显示为昵称（01）、昵称（02）。</p>
      </section>

      <section className="settings-section">
        <div className="settings-section-head"><div><span>2</span><h2>AI API 模式</h2></div><button className="button secondary" disabled={busy} onClick={testAi}>测试 API</button></div>
        <div className="field-grid ai-provider-grid">
          <label className="ai-provider-field"><span>AI 服务类型</span><select value={settings.provider} onChange={(event) => changeProvider(event.target.value as Settings["provider"])}><option value="deepseek">DeepSeek</option><option value="gemini">Google Gemini</option><option value="openai-compatible">OpenAI Compatible</option></select></label>
          <label className="ai-model-field">
            <span>模型</span>
            <ModelCombobox
              provider={settings.provider}
              value={settings.model}
              rememberedModels={settings.remembered_models[settings.provider] ?? []}
              onChange={(model) => setSettings((current) => ({ ...current, model }))}
            />
          </label>
          <small className="field-hint wide ai-model-hint">可直接输入任意非空模型标识；下拉列表始终可展开，测试成功的模型会保存在本机供后续选择。</small>
          <label className="wide">
            <span>{settings.provider === "gemini" ? "API Base URL" : settings.provider === "deepseek" ? "API URL" : "Base URL / Chat Completions URL"}</span>
            <input
              placeholder={settings.provider === "gemini" ? GEMINI_URL : settings.provider === "deepseek" ? DEEPSEEK_URL : "https://example.com/v1"}
              value={settings.api_url}
              onChange={(event) => setSettings({ ...settings, api_url: event.target.value })}
            />
          </label>
          <label className="wide"><span>API Key {keyConfigured && !apiKey ? <em>本机已保存</em> : null}</span><input type="password" autoComplete="off" placeholder={keyConfigured ? "留空则继续使用当前 Provider 已保存的 Key" : "输入 API Key"} value={apiKey} onChange={(event) => setApiKey(event.target.value)} /></label>
        </div>
        {settings.provider === "deepseek" && <div className="provider-options"><label className="switch-row"><span><strong>思考模式</strong><small>启用 DeepSeek Thinking</small></span><label className="switch"><input type="checkbox" checked={settings.thinking} onChange={(event) => setSettings({ ...settings, thinking: event.target.checked })} /><span /></label></label><label><span>推理强度 (Reasoning Effort)</span><select disabled={!settings.thinking} value={settings.reasoning_effort} onChange={(event) => setSettings({ ...settings, reasoning_effort: event.target.value as Settings["reasoning_effort"] })}><option value="high">High</option><option value="max">Max</option></select></label></div>}
        {settings.provider === "gemini" && <div className="provider-options">
          <label>
            <span>思考深度 (Thinking Level)</span>
            <select
              value={settings.gemini_thinking_level}
              onChange={(event) => setSettings({ ...settings, gemini_thinking_level: event.target.value as Settings["gemini_thinking_level"] })}
            >
              <option value="">跟随模型默认</option>
              <option value="minimal">Minimal</option>
              <option value="low">Low</option>
              <option value="medium">Medium</option>
              <option value="high">High</option>
              <option value="xhigh">XHigh</option>
            </select>
          </label>
          <small className="field-hint">可用档位因模型而异。不确定时请选择“跟随模型默认”。</small>
        </div>}
        <p className="privacy-copy">API 模式下，软件会把完成分析所需的聊天文本发送给你配置的 AI 服务商。API Key 仅保存在本机私有配置，不写入 SQLite、日志或报告。</p>
      </section>

      <section className="settings-section">
        <div className="settings-section-head"><div><span>3</span><h2>报告导出</h2></div></div>
        <div className="field-grid"><label className="wide"><span>独立报告根目录</span><div className="path-control"><input readOnly value={settings.export_root} /><button className="button secondary" onClick={chooseExportRoot}>选择目录</button></div></label><label><span>PNG DPI</span><input type="number" min="72" max="600" value={settings.image_dpi} onChange={(event) => setSettings({ ...settings, image_dpi: Number(event.target.value) })} /></label></div>
      </section>

      <section className="settings-section mcp-settings">
        <div className="settings-section-head"><div><span>4</span><h2>MCP Server</h2></div><label className="switch"><input type="checkbox" checked={settings.mcp_enabled} disabled={busy} onChange={(event) => void setMcpEnabled(event.target.checked)} /><span /></label></div>
        <p className="mcp-explanation">群聊拾遗作为 MCP Server 提供数据与报告能力，实际 AI 分析由连接的软件 / AI 客户端完成。</p>
        <div className="mcp-status-grid"><div><span>状态</span><strong>{mcpStatus?.running ? "运行中" : "已关闭"}</strong></div><div><span>Transport</span><strong>Streamable HTTP</strong></div><div className="wide"><span>本机地址</span><code>{endpoint}</code></div></div>
        <div className="mcp-controls"><label><span>端口</span><input type="number" min="1024" max="65535" disabled={settings.mcp_enabled} value={settings.mcp_port} onChange={(event) => setSettings({ ...settings, mcp_port: Number(event.target.value) })} /></label><div className="heading-actions"><button className="button secondary" disabled={busy || settings.mcp_enabled} onClick={() => void setMcpEnabled(true)}>启动</button><button className="button secondary" disabled={busy || !settings.mcp_enabled} onClick={() => void setMcpEnabled(false)}>停止</button><button className="button secondary" disabled={busy || !settings.mcp_enabled || !mcpStatus?.running} onClick={copyMcpConfig}>复制配置</button></div></div>
        <p className="privacy-copy">仅监听 127.0.0.1，不创建 Windows Service。软件退出时 MCP 子进程随之终止；原始聊天只按明确时间范围临时读取，不写入历史库或报告目录。</p>
      </section>
    </div>
  </div>;
}
