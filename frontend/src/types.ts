export type TabId = 'docs' | 'graph' | 'tasks' | 'memory' | 'system';

export type DocInnerTab = 'overview' | 'markdown' | 'tables' | 'tags' | 'links';

export type AnalysisStatus = 'raw' | 'verified_agent' | 'needs_recheck';

export interface VaultStatus {
  encrypt_vault: boolean;
  vault_locked: boolean;
  key_source: string;
  has_key_in_memory: boolean;
  enc_db_exists: boolean;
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
  enabled: boolean;
  exists?: boolean;
  error?: string;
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
  inbox_dirs: string[];
  originals_dir: string;
  archive_dir: string;
  pending_inbox_files: number;
  watched_folders_count?: number;
  auto_sort_by_keywords: boolean;
  obsidian_export_dir: string;
  encrypt_vault: boolean;
  vault_locked: boolean;
  key_source?: string;
  reranker_enabled: boolean;
  ui_url?: string;
  auto_open_ui?: boolean;
  auto_open_ui_cooldown_sec?: number;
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
}

export interface DocPage {
  page_num: number;
  text: string;
  blocks?: unknown[];
  needs_vlm_ocr: boolean;
  screenshot_path?: string;
  screenshot_url?: string;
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
  full_markdown: string;
  analysis_stages?: AnalysisStages;
  extraction_stats?: ExtractionStats;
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
  created_at: string;
  updated_at: string;
}

export interface QuarantineItem {
  filename: string;
  quarantined_path: string;
  error_reason: string;
  status: string;
}

export interface GraphNode {
  id: string;
  node_type?: 'document' | 'entity' | 'topic';
  label: string;
  filename: string;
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
  edge_count: number;
  raw_relations_total?: number;
  proposed_edge_count?: number;
}

export interface ConnectInfo {
  root_dir: string;
  inbox_dir: string;
  parsed_dir: string;
  mcp_configs_dir: string;
  project_mcp_files: string[];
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
}

export interface BackupItem {
  name: string;
  path: string;
  size_bytes: number;
  encrypted: boolean;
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
  update_available: boolean;
  can_auto_update?: boolean;
  commits_behind: number;
  commits_ahead?: number;
  changelog: string[];
  suggest_reanalyze?: boolean;
  schema_version: number;
  vault_locked?: boolean;
  fetch_error?: string;
  message: string;
  error?: string;
}
