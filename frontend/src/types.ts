export type TabId = 'docs' | 'graph' | 'tasks' | 'memory' | 'system';

export type DocInnerTab = 'overview' | 'markdown' | 'tables' | 'tags' | 'links';

export type AnalysisStatus = 'raw' | 'verified_agent' | 'needs_recheck';

export interface NotifyAction {
  label: string;
  onClick: () => void;
}

export type NotifyFn = (msg: string, kind?: 'info' | 'ok' | 'err', action?: NotifyAction) => void;

export interface VaultStatus {
  encrypt_vault: boolean;
  vault_locked: boolean;
  key_source: string;
  has_key_in_memory: boolean;
  enc_db_exists: boolean;
  recovery_key_backed_up?: boolean;
}

export interface LocaleMeta {
  code: string;
  native_name: string;
  english_name: string;
  bcp47: string;
  dir: string;
}

export interface WatchedFolderRule {
  id: string;
  path: string;
  target_topic: string;
  mode: 'copy' | 'move';
  recursive: boolean;
  preserve_subfolders?: boolean;
  enabled: boolean;
  exists?: boolean;
  error?: string;
}

export interface HardwareProfileInfo {
  os_name: string;
  arch: string;
  is_mac: boolean;
  is_apple_silicon: boolean;
  logical_cores: number;
  physical_cores: number;
  total_ram_mb: number;
  available_ram_mb: number;
  ort_providers: string[];
  gpu_detected: boolean;
  gpu_vendor: string;
  gpu_name: string;
  gpu_count: number;
  vram_total_mb: number;
  vram_free_mb: number;
  gpu_runtime_available: boolean;
  gpu_provider: string;
  gpu_detected_without_runtime: boolean;
  vram_tier: string;
}

export interface ComputePlanInfo {
  profile: 'auto' | 'max' | 'balanced' | 'eco' | string;
  requested_device: 'auto' | 'cpu' | 'gpu' | string;
  active_device: 'cpu' | 'gpu' | string;
  vram_tier: string;
  onnx_provider_name: string;
  onnx_threads: number;
  ingest_workers: number;
  ocr_pool_size: number;
  ocr_workers: number;
  embed_batch_size: number;
  rerank_batch_size: number;
  embed_concurrency: number;
  reranker_on_gpu: boolean;
  ner_on_gpu: boolean;
  vram_limit_ratio: number;
  vram_limit_mb: number;
  min_free_ram_mb: number;
  large_file_mb: number;
  large_file_concurrency: number;
  parse_timeout_sec: number;
  gpu_oom_fallback: boolean;
  batch_cooldown_ms: number;
  reserve_cores: number;
  budget_cores: number;
}

export interface GuardStatusInfo {
  total_ram_mb: number;
  available_ram_mb: number;
  gpu_circuit_open: boolean;
  gpu_circuit_reason: string;
  gpu_oom_count: number;
  ram_throttle_count: number;
  parse_timeout_count: number;
  cpu_load_ratio?: number;
  on_battery?: boolean;
  low_power_mode?: boolean;
  vram_free_mb?: number;
  pressure_level?: 'normal' | 'elevated' | 'high' | 'critical' | string;
  dynamic_workers_limit?: number;
  active_ingest_slots?: number;
  aimd_adjustments?: number;
}

export interface HardwareCalibrationCandidate {
  provider: string;
  onnx_threads: number;
  batch_size: number;
  elapsed_sec?: number;
  throughput_texts_per_sec?: number;
  error?: string;
}

export interface HardwareCalibrationInfo {
  ok: boolean;
  skipped?: boolean;
  reason?: string;
  best_provider?: string;
  best_onnx_threads?: number;
  best_embed_batch_size?: number;
  best_embed_concurrency?: number;
  throughput_texts_per_sec?: number;
  calibrated_at?: string;
  candidates?: HardwareCalibrationCandidate[];
}

export interface FolderNode {
  path: string;
  fold_key: string;
  parent_path: string;
  name: string;
  display_name?: string;
  depth: number;
  description: string;
  created_by: string;
  direct_doc_count: number;
  total_doc_count: number;
  needs_review_count: number;
}

export interface HarnessStats {
  documents: number;
  verified_docs: number;
  recheck_docs: number;
  folders: number;
  pages: number;
  chunks: number;
  tables: number;
  entities: number;
  tags: number;
  tag_types: number;
  tags_needs_review: number;
  relations: number;
  proposed_relations: number;
  unique_relations: number;
  memories: number;
  events_planned: number;
  todos_open: number;
  todos_done: number;
  notebooks: number;
  schema_version: number;
  state_version?: string;
  needs_review: number;
  needs_vlm_pages: number;
  superseded_docs: number;
  trashed_docs?: number;
  sqlite_vec_enabled: boolean;
  trigram_enabled: boolean;
}

export interface StatusInfo {
  brand: string;
  ui_language?: string;
  effective_language?: string;
  supported_locales?: LocaleMeta[];
  quality_tier: string;
  quality_warning: string;
  mcp_data_notice: string;
  ocr_backend: string;
  max_pages: number;
  topics: string[];
  topic_labels?: Record<string, string>;
  supported_extensions?: string[];
  quarantine_count: number;
  trash_count?: number;
  http_mcp_enabled?: boolean;
  http_mcp_url?: string;
  apple_vision_available?: boolean;
  inbox_dirs: string[];
  originals_dir: string;
  archive_dir: string;
  pending_inbox_files: number;
  watched_folders_count?: number;
  auto_watch_archive?: boolean;
  fallback_scan_interval_sec?: number;
  hardware?: HardwareProfileInfo;
  compute_plan?: ComputePlanInfo;
  guard_status?: GuardStatusInfo;
  calibration_running?: boolean;
  auto_sort_by_keywords: boolean;
  obsidian_export_dir: string;
  encrypt_vault: boolean;
  vault_locked: boolean;
  key_source?: string;
  reranker_enabled: boolean;
  modules?: ModulesFlags;
  ui_url?: string;
  auto_open_ui?: boolean;
  auto_open_ui_cooldown_sec?: number;
  restart_required?: boolean;
  app_version?: string;
  update_available?: boolean;
  update_remote_version?: string;
  updates_auto_check?: boolean;
  updates_check_interval_hours?: number;
  updates_auto_apply_lightweight?: boolean;
  upgrade_summary?: UpgradePlanInfo;
  desktop_shortcut?: {
    exists: boolean;
    path: string;
    platform: string;
    mode: string;
    icon_path: string;
  };
  stats: HarnessStats;
}

export interface DocItem {
  doc_id: string;
  filename: string;
  original_filename?: string;
  original_path?: string;
  doc_date?: string;
  doc_date_source?: string;
  doc_type?: string;
  sender?: string;
  recipient?: string;
  subject?: string;
  topic: string;
  summary: string;
  page_count: number;
  quality_tier: string;
  quality_warning?: string;
  analysis_status?: AnalysisStatus;
  analysis_updated_at?: string;
  locked_fields?: string[];
  recheck_requested?: boolean;
  recheck_reason?: string;
  llm_profile?: string;
  status: string;
  parent_doc_id?: string;
  superseded_by?: string;
  is_active: number | boolean;
  archive_path: string;
  md_path?: string;
  created_at: string;
  updated_at: string;
  needs_vlm_pages_count?: number;
  needs_vlm_pages?: number[];
  prompt_injection_risk?: string;
  extraction_profile?: string;
  searchable_pdf_applied?: number | boolean;
  folder_context?: string;
  deleted_at?: string;
  original_topic?: string;
  display_title?: string;
  is_standalone?: boolean | number;
}

export interface DocPage {
  page_num: number;
  text: string;
  blocks?: unknown[];
  needs_vlm_ocr: boolean;
  screenshot_path?: string;
  screenshot_url?: string;
  ocr_quality_score?: number;
  ocr_loop_detected?: boolean;
  text_source?: string;
}

export interface DocSection {
  id?: number | string;
  section_id?: number | string;
  page_num?: number;
  start_page?: number;
  end_page?: number;
  level?: number;
  title?: string;
  heading?: string;
  section_path?: string;
  bbox?: number[] | string | null;
}

export interface DocExhibit {
  id?: number | string;
  exhibit_id?: string;
  label?: string;
  title?: string;
  kind?: string;
  page_num?: number;
  bbox?: number[] | string | null;
  caption?: string;
}

export interface CompareOcrResult {
  native_text: string;
  ocr_text: string;
  ocr_quality_score: number;
  ocr_loop_detected: boolean;
  text_source: string;
}

export interface IntakeLogEntry {
  id?: number | string;
  channel?: string;
  status?: string;
  file_ref?: string;
  ext?: string;
  size_bytes?: number;
  doc_id?: string;
  message?: string;
  error?: string;
  created_at?: string;
  timestamp?: string;
}

export interface DossierItem {
  id: number;
  title: string;
  entity_key?: string;
  topic?: string;
  content?: string;
  source_doc_ids?: string[];
  source_doc_ids_json?: string;
  source_hash?: string;
  is_stale?: number | boolean;
  created_at?: string;
  updated_at?: string;
}

export interface ArchiveLintFinding {
  check?: string;
  code?: string;
  severity?: string;
  kind?: string;
  doc_id?: string;
  path?: string;
  message: string;
  ev?: {
    d?: string;
    p?: number;
    q?: string;
    u?: string;
  };
}

export interface ArchiveLintResult {
  ok: boolean;
  checked_at: string;
  summary: Record<string, number>;
  total_findings: number;
  findings: ArchiveLintFinding[];
}

export interface MobileUploadSession {
  token: string;
  url: string;
  lan_ip?: string;
  expires_at: string;
  ttl_sec: number;
  target_topic?: string;
  max_files?: number;
  used_count?: number;
  qr_svg: string;
}

export interface DocTable {
  id: number;
  page_num: number;
  table_idx: number;
  markdown: string;
  csv_text: string;
  row_count: number;
  col_count: number;
}

export interface DocTag {
  id: number;
  doc_id?: string;
  filename?: string;
  topic?: string;
  page_num: number;
  table_idx: number;
  row_idx: number;
  tag_type: string;
  label?: string;
  value: string;
  normalized_value: string;
  status: 'auto' | 'proposed' | 'verified' | 'needs_review' | 'rejected';
  confidence: number;
  source: string;
  verified_by?: string;
  note?: string;
  updated_at?: string;
}

export interface TagDefinition {
  tag_type: string;
  label: string;
  display_label?: string;
  description: string;
  regex_pattern: string;
  table_column_hints: string[];
  link_documents: boolean;
  is_linkable?: boolean;
  is_builtin: boolean;
  usage_count: number;
  unverified_count: number;
}

export interface DocRelation {
  relation_id?: number;
  doc_id: string;
  filename: string;
  topic: string;
  summary?: string;
  is_active?: boolean;
  superseded_by?: string;
  relation_type: string;
  shared_value: string;
  confidence: number;
  status?: 'auto' | 'proposed' | 'verified' | 'rejected';
  source?: string;
  verified_by?: string;
  evidence_note?: string;
}

export interface AnalysisStages {
  parsed: boolean;
  indexed_chunks: number;
  tables_extracted: number;
  entities_extracted: number;
  tags_extracted: number;
  tags_verified: number;
  relations_linked: number;
  agent_reviewed: boolean;
}

export interface ExtractionStats {
  chars_count: number;
  words_count: number;
  chunks_count: number;
  pages_count: number;
  vlm_pages_count: number;
  tables_count: number;
  entities_count: number;
  tags_count: number;
  outline_count: number;
  relations_count: number;
  memories_count: number;
  events_count: number;
  todos_count: number;
  notebooks_count: number;
  archive_file_exists: boolean;
  original_file_exists: boolean;
  file_size_bytes: number;
  ocr_backend: string;
}

export interface AiAnalysisDiff {
  checked_at: string;
  actor: string;
  changed_fields: string[];
  prev_topic: string;
  topic: string;
  prev_filename: string;
  filename: string;
  prev_doc_date: string;
  doc_date: string;
  prev_summary: string;
  summary: string;
  prev_analysis_status: string;
  analysis_status: string;
}

export interface DocDetail extends DocItem {
  outline: Array<{ level: number; title: string; page: number }>;
  entities: Array<{ entity_type: string; value: string; normalized_value: string; page_num: number }>;
  tags: DocTag[];
  tags_needs_review_count: number;
  table_count: number;
  needs_vlm_pages_count: number;
  can_preview_in_browser?: boolean;
  relations: DocRelation[];
  proposed_relations_count?: number;
  memories: MemoryItem[];
  events: EventItem[];
  todos?: TodoItem[];
  notebooks?: NotebookItem[];
  tables: DocTable[];
  pages: DocPage[];
  full_markdown?: string;
  sections?: DocSection[];
  exhibits?: DocExhibit[];
  prompt_injection_risk?: string;
  extraction_profile?: string;
  searchable_pdf_applied?: number | boolean;
  folder_context?: string;
  analysis_stages?: AnalysisStages;
  extraction_stats?: ExtractionStats;
  last_ai_diff?: AiAnalysisDiff | null;
}

export interface MemoryItem {
  id: number;
  topic: string;
  doc_id: string;
  doc_filename?: string;
  fact: string;
  author_agent: string;
  quality_tier: string;
  created_at: string;
}

export interface EventItem {
  id: number;
  title: string;
  event_date: string;
  event_time: string;
  category: string;
  location: string;
  person_or_org: string;
  notes: string;
  doc_id: string;
  doc_filename?: string;
  status: 'planned' | 'done' | 'cancelled';
  reminder_days: number;
}

export interface TodoItem {
  id: number;
  title: string;
  done: number;
  priority: 'low' | 'normal' | 'high';
  due_date: string;
  topic: string;
  notes: string;
  doc_id: string;
  doc_filename?: string;
  notebook_id: number;
  notebook_title?: string;
  created_by: string;
  completed_at?: string;
  created_at: string;
  updated_at: string;
}

export interface NotebookItem {
  id: number;
  title: string;
  topic: string;
  content: string;
  doc_id: string;
  doc_filename?: string;
  pinned: number;
  created_by: string;
  kind?: string;
  entity_key?: string;
  source_doc_ids_json?: string;
  source_hash?: string;
  is_stale?: number | boolean;
  created_at: string;
  updated_at: string;
}

export interface QuarantineItem {
  filename: string;
  size_bytes?: number;
  error?: string;
  quarantined_path?: string;
  error_reason?: string;
  status?: string;
}

export interface GraphNode {
  id: string;
  node_type?: 'document' | 'entity' | 'topic' | 'dossier' | 'event';
  label: string;
  display_title?: string;
  entity_key?: string;
  can_compile_dossier?: boolean;
  is_standalone?: boolean | number;
  filename: string;
  original_filename?: string;
  doc_date?: string;
  doc_type?: string;
  updated_at?: string;
  topic: string;
  summary: string;
  page_count: number;
  quality_tier: string;
  analysis_status?: AnalysisStatus;
  recheck_requested?: boolean;
  is_active: boolean;
  superseded_by: string;
  degree: number;
  memory_count: number;
  event_count: number;
  entity_count: number;
  tag_count: number;
  table_count: number;
  todo_count?: number;
}

export interface GraphEdge {
  relation_id: number;
  source: string;
  target: string;
  source_filename: string;
  target_filename: string;
  relation_type: string;
  relation_label: string;
  category: string;
  shared_value: string;
  directed: boolean;
  confidence: number;
  status: 'auto' | 'proposed' | 'verified' | 'rejected';
  source_kind?: string;
  verified_by?: string;
  evidence_note?: string;
}

export interface GraphData {
  nodes: GraphNode[];
  edges: GraphEdge[];
  relation_types: string[];
  edge_breakdown: Record<string, number>;
  node_count: number;
  doc_node_count?: number;
  entity_node_count?: number;
  topic_node_count?: number;
  dossier_node_count?: number;
  event_node_count?: number;
  preset?: 'documents' | 'entities' | 'meanings' | string;
  edge_count: number;
  raw_relations_total?: number;
  proposed_edge_count?: number;
}

export interface WorkspaceMcpClientInfo {
  path: string;
  rel_path: string;
  exists: boolean;
  registered: boolean;
  paths_current: boolean;
  plugin_manifest_ok?: boolean;
}

export interface ConnectInfo {
  root_dir: string;
  inbox_dir: string;
  parsed_dir: string;
  mcp_configs_dir: string;
  project_mcp_files: string[];
  workspace_clients?: Record<string, WorkspaceMcpClientInfo>;
  workspace_all_ready?: boolean;
  any_global_registered?: boolean;
  encrypt_vault: boolean;
  mcp_data_notice: string;
  registered_clients: Record<string, boolean>;
  agent_prompt: string;
  antigravity_json: string;
  cursor_json: string;
  windsurf_json?: string;
  codex_json?: string;
  claude_desktop_json: string;
  claude_code_command: string;
  client_paths: Record<string, string>;
  http_mcp_enabled?: boolean;
  http_mcp_url?: string;
  apple_vision_available?: boolean;
}

export interface BackupItem {
  name: string;
  path: string;
  size_bytes: number;
  encrypted: boolean;
  kind?: 'db_only' | 'full_bundle';
  modified_at: string;
}

export interface UploadPreflightResult {
  name: string;
  ext?: string;
  supported?: boolean;
  status: 'new' | 'exact_duplicate' | 'name_match' | 'unsupported';
  duplicate_doc_id?: string;
  duplicate_filename?: string;
  duplicate_topic?: string;
}

export interface RejectedUploadFile {
  id: string;
  name: string;
  relativePath: string;
  ext: string;
  size: number;
  reason: string;
}

export interface StagedUploadFile {
  id: string;
  file: File;
  relativePath: string;
  preflight?: UploadPreflightResult;
  uploadStatus: 'pending' | 'uploading' | 'done' | 'duplicate' | 'error';
  message?: string;
}

export interface SystemUpdateInfo {
  ok: boolean;
  mode?: string;
  has_git: boolean;
  has_remote: boolean;
  branch?: string;
  detached_head?: boolean;
  current_version?: string;
  current_commit?: string;
  remote_commit?: string;
  remote_version?: string;
  dirty_tracked?: boolean;
  dirty_files?: string[];
  remote_changed_files?: string[];
  conflicting_files?: string[];
  local_pipeline?: Record<string, number>;
  remote_pipeline?: Record<string, number>;
  pipeline_changes?: string[];
  update_kind?: 'up_to_date' | 'software_only' | 'pipeline_upgrade' | string;
  update_available: boolean;
  can_auto_update?: boolean;
  can_autostash_update?: boolean;
  knowledge_base_protected?: boolean;
  commits_behind: number;
  commits_ahead?: number;
  changelog: string[];
  suggest_reanalyze?: boolean;
  restart_required?: boolean;
  schema_version: number;
  vault_locked?: boolean;
  fetch_error?: string;
  message: string;
  error?: string;
}

export interface SearchHit {
  doc_id: string;
  filename: string;
  topic: string;
  doc_date?: string | null;
  page_num: number;
  snippet: string;
  score?: number;
  rerank_score?: number | null;
  reranked?: boolean;
  status?: string;
  folder_context?: string;
  section_id?: string | number;
  section_path?: string;
  bbox?: number[] | string | null;
  prompt_injection_risk?: string;
}

export interface SearchResponse {
  query: string;
  mode: 'hybrid' | 'exact' | 'date';
  hits: SearchHit[];
  total: number;
}

export interface JobStatus {
  job_id: string;
  kind: string;
  label?: string;
  status: 'queued' | 'running' | 'done' | 'error' | 'cancelled';
  phase?: string;
  current: number;
  total: number;
  detail?: string;
  error?: string | null;
  result?: Record<string, unknown> | null;
  elapsed_sec?: number;
  idle_sec?: number;
  stalled?: boolean;
}

export interface UpgradeCounts {
  stale_parse: number;
  missing_chunks: number;
  stale_tags: number;
  stale_embeddings: number;
  missing_parsed_files: number;
  truncated_docs: number;
  quarantine_retryable: number;
}

export interface UpgradeSampleDoc {
  doc_id: string;
  filename: string;
  topic: string;
  reasons: string[];
}

export interface UpgradePlanInfo {
  ok: boolean;
  needs_upgrade: boolean;
  total_documents: number;
  total_affected_docs: number;
  recommended_mode: 'missing_only' | 'none';
  current_versions?: {
    schema_version: number;
    parse_version: number;
    parse_format_versions?: Record<string, number>;
    chunk_version: number;
    tag_version: number;
    embed_signature: string;
    embedding_model?: string;
    embedding_dim?: number;
  };
  counts: UpgradeCounts;
  stale_parse_by_format?: Record<string, number>;
  affected_doc_ids?: Record<string, string[]>;
  quarantine_retryable_files?: string[];
  quarantine_retryable_by_format?: Record<string, number>;
  sample_docs?: UpgradeSampleDoc[];
  guarantees?: Record<string, boolean>;
}

export interface UpgradeHistoryItem {
  id: number;
  event_type: string;
  actor: string;
  created_at: string;
  details: Record<string, unknown>;
}

export interface ArchiveUpgradeResult {
  ok: boolean;
  scope: 'missing_only' | 'all';
  cancelled?: boolean;
  documents_total: number;
  documents_updated: number;
  reparsed: number;
  embeddings_updated: number;
  chunks_updated: number;
  parsed_cache_rebuilt: number;
  preserved_vlm_pages: number;
  quarantine_retried?: number;
  quarantine_succeeded?: number;
  errors?: Array<Record<string, unknown>>;
  plan_after?: UpgradePlanInfo;
}

export interface LiveEvent {
  type: 'state_changed' | 'job_progress' | 'navigate' | 'vault_locked';
  data: Record<string, unknown>;
}

export interface ModulesFlags {
  smart_titles: boolean;
  orphan_triage: boolean;
  semantic_graph: boolean;
  audio_local: boolean;
  github_update_modal: boolean;
}

export interface ModulesStatusResponse {
  ok: boolean;
  modules: ModulesFlags;
  definitions: Array<{ id: string; title: string; description: string }>;
  audio: {
    backend: string;
    model_size: string;
    language: string;
    compute_type: string;
    max_duration_sec: number;
    extensions: string[];
    runtime: {
      preferred_backend: string;
      whisper_available: boolean;
      mlx_whisper_installed: boolean;
      faster_whisper_installed: boolean;
    };
  };
  ner: {
    enabled: boolean;
    installed: boolean;
    model_name: string;
  };
}

export interface OrphanCandidate {
  doc_id: string;
  filename: string;
  display_title: string;
  topic: string;
  score: number;
  reason: string;
}

export interface OrphanItem {
  doc_id: string;
  filename: string;
  display_title: string;
  topic: string;
  doc_date: string;
  page_count: number;
  chars_count: number;
  analysis_status: string;
  is_standalone: boolean;
  diagnosis: 'empty_or_low_text' | 'has_link_candidates' | 'unreviewed_raw' | 'standalone_candidate' | string;
  candidates: OrphanCandidate[];
}

export interface OrphanTriageResponse {
  ok: boolean;
  total_orphans: number;
  standalone_count: number;
  breakdown: Record<string, number>;
  items: OrphanItem[];
}

export interface VlmPageQueueItem {
  doc_id: string;
  filename: string;
  topic?: string;
  page_num: number;
  ocr_quality_score?: number;
  ocr_loop_detected?: boolean;
}

export interface DailyBriefResponse {
  upcoming_events: EventItem[];
  open_todos: TodoItem[];
  needs_review_docs: DocItem[];
  needs_vlm_pages: VlmPageQueueItem[];
  recent_memories: MemoryItem[];
  stats?: HarnessStats;
}

export interface CompareDocsResponse {
  ok: boolean;
  old_doc_id: string;
  new_doc_id: string;
  old_filename: string;
  new_filename: string;
  old_display_title?: string;
  new_display_title?: string;
  doc_date_diff: { old: string; new: string; changed: boolean };
  table_count_diff: { old: number; new: number; delta: number };
  money_tags_diff: { added: string[]; removed: string[]; unchanged: string[] };
  diff: string;
  diff_truncated: boolean;
}
