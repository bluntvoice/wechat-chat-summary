export type Settings = {
  wechat_api_url: string;
  wechat_local_source_dir: string;
  wechat_local_source_port: number;
  provider: "deepseek" | "gemini" | "openai-compatible";
  api_url: string;
  model: string;
  remembered_models: Record<"deepseek" | "gemini" | "openai-compatible", string[]>;
  gemini_thinking_level: "" | "minimal" | "low" | "medium" | "high" | "xhigh";
  thinking: boolean;
  reasoning_effort: "high" | "max";
  export_root: string;
  image_dpi: number;
  range_mode: "single" | "custom";
  range_output_mode: "daily" | "combined";
  last_chat_id: string;
  last_chat_name: string;
  schedule_enabled: boolean;
  schedule_time: string;
  schedule_date_mode: "today" | "yesterday";
  schedule_chat_id: string;
  schedule_chat_name: string;
  schedule_last_attempt_date: string;
  schedule_last_run_date: string;
  schedule_last_status: string;
  schedule_config_version: number;
  schedule_tasks: ScheduleTask[];
  mcp_enabled: boolean;
  mcp_port: number;
  mcp_host?: string;
  mcp_endpoint?: string;
  summarized_chat_ids?: string[];
  api_key_configured?: boolean;
  deepseek_api_key_configured?: boolean;
  gemini_api_key_configured?: boolean;
  openai_compatible_api_key_configured?: boolean;
};

export type McpServerStatus = {
  running: boolean;
  pid?: number | null;
  transport: "streamable-http";
  host: "127.0.0.1";
  port: number;
  endpoint: string;
};

export type Chat = { id: string; name: string; summarized?: boolean };

export type ScheduleTask = {
  task_id: string;
  chat_id: string;
  chat_name: string;
  time: string;
  date_mode: "today" | "yesterday";
  enabled: boolean;
  created_at: string;
  last_attempt_date: string;
  last_run_at: string;
  last_report_date: string;
  last_run_status: "" | "pending" | "running" | "success" | "failed";
};

export type HeatmapMetric = "message_count" | "participant_count" | "effective_message_count";

export type HeatmapReportLink = {
  report_id: string;
  report_date: string;
  version: number;
  headline: string;
  one_line_summary: string;
};

export type HeatmapDay = {
  date: string;
  status: "known" | "unknown";
  message_count: number | null;
  effective_message_count: number | null;
  participant_count: number | null;
  effective_char_count: number | null;
  link_count: number | null;
  file_count: number | null;
  calculated_at: string;
  report: HeatmapReportLink | null;
};

export type HeatmapData = {
  version: number;
  chat_id: string;
  chat_name: string;
  start_date: string;
  end_date: string;
  days: HeatmapDay[];
  missing_ranges: Array<{ start: string; end: string }>;
  known_days: number;
  unknown_days: number;
  ai_called?: boolean;
  scan?: {
    cache_hit: boolean;
    scanned_days: number;
    scanned_ranges: Array<{ start: string; end: string }>;
  };
};

export type HistoryNavigationTarget = {
  chatId: string;
  date: string;
  reportId: string;
  requestId: number;
};

export type BridgeResponse<T> = {
  id: string;
  ok: boolean;
  result?: T;
  error?: string;
};

export type GenerationResult = {
  version_label?: string;
  completed: boolean;
  ai_called?: boolean;
  protocol_version?: number;
  report_id?: string;
  version?: number;
  redaction_count?: number;
  chat_dir?: string;
  data_dir?: string;
  image_dir?: string;
  json_path?: string;
  html_path?: string;
  png_path?: string;
  render_info?: {
    css_width: number;
    css_height: number;
    device_scale_factor: number;
    expected_png_width: number;
    expected_png_height: number;
    actual_png_width: number;
    actual_png_height: number;
    segmented: boolean;
    segment_count: number;
  };
  summarized_chat_ids?: string[];
};

export type BatchGenerationItem = {
  date: string;
  status: "success" | "skipped" | "failed";
  result?: GenerationResult;
  message?: string;
};

export type HistoryChat = {
  chat_id: string;
  display_name: string;
  report_count: number;
  latest_report_date: string;
  latest_generated_at: string;
};

export type HistoryReport = {
  version_label?: string;
  source_version_label?: string;
  is_redacted?: boolean;
  report_variant?: "normal" | "anonymous";
  source_report_id?: string;
  report_id: string;
  chat_id: string;
  display_name: string;
  report_date: string;
  period_start: string;
  period_end: string;
  version: number;
  schema_version: string;
  generated_at: string;
  provider: string;
  model: string;
  headline: string;
  one_line_summary: string;
  message_count: number;
  participant_count: number;
  resource_count: number;
  modules: string[];
};

export type HistoryModule = {
  module_key: string;
  module_label: string;
  ordinal: number;
  title: string;
  content: unknown;
  redaction_target_id?: string;
};

export type HistoryExport = { path: string; exists: boolean };

export type HistoryReportDetail = Omit<HistoryReport, "modules"> & {
  content: Record<string, unknown>;
  stats: Record<string, unknown>;
  modules: HistoryModule[];
  resources: Array<Record<string, unknown>>;
  redactions: Array<Record<string, unknown>>;
  exports: { json: HistoryExport; html: HistoryExport; png: HistoryExport };
};

export type HistorySearchHit = {
  version_label?: string;
  source_version_label?: string;
  report_variant?: "normal" | "anonymous";
  source_report_id?: string;
  report_id: string;
  chat_id: string;
  chat_name: string;
  report_date: string;
  period_start: string;
  period_end: string;
  version: number;
  generated_at: string;
  module_key: string;
  module_label: string;
  title: string;
  snippet: string;
};

export type Paginated<T> = {
  items: T[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
};

export type Progress = {
  stage: string;
  percent: number;
  message: string;
  elapsed_seconds: number;
};

export type GenerationSource = "manual" | "scheduled" | "regenerate";
export type GenerationTaskStatus = "queued" | "running" | "success" | "failed" | "cancelled";
export type GenerationTask = {
  task_id: string;
  source: GenerationSource;
  chat_id: string;
  chat_name: string;
  start_date: string;
  end_date: string;
  started_at: string;
  status: GenerationTaskStatus;
  progress: Progress;
};

export type RedactionTarget = {
  id: string;
  module_key: string;
  module_label: string;
  preview: string;
  time_label: string;
  redacted: boolean;
  text?: string;
  atomic_ranges?: Array<{ start: number; end: number }>;
  redact_only?: boolean;
};

export type TextRedaction = { target_id: string; start: number; end: number; text: string };

export const PROVIDER_LABELS: Record<Settings["provider"], string> = {
  deepseek: "DeepSeek",
  gemini: "Google Gemini",
  "openai-compatible": "OpenAI Compatible",
};

export const INITIAL_SETTINGS: Settings = {
  wechat_api_url: "http://127.0.0.1:10392",
  wechat_local_source_dir: "",
  wechat_local_source_port: 10393,
  provider: "deepseek",
  api_url: "https://api.deepseek.com/chat/completions",
  model: "deepseek-v4-flash",
  remembered_models: { deepseek: [], gemini: [], "openai-compatible": [] },
  gemini_thinking_level: "",
  thinking: false,
  reasoning_effort: "high",
  export_root: "",
  image_dpi: 300,
  range_mode: "single",
  range_output_mode: "daily",
  last_chat_id: "",
  last_chat_name: "",
  schedule_enabled: false,
  schedule_time: "22:30",
  schedule_date_mode: "today",
  schedule_chat_id: "",
  schedule_chat_name: "",
  schedule_last_attempt_date: "",
  schedule_last_run_date: "",
  schedule_last_status: "",
  schedule_config_version: 2,
  schedule_tasks: [],
  mcp_enabled: false,
  mcp_port: 8765,
};
