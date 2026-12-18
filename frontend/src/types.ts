export interface StatusResponse {
  brand: string;
  quality_tier: string;
  quality_warning: string;
  ocr_backend: string;
  max_pages: number;
  topics: string[];
  quarantine_count: number;
  inbox_dirs: string[];
  private_inbox_dir: string;
  originals_dir: string;
  archive_dir: string;
  pending_inbox_files: number;
  auto_sort_by_keywords: boolean;
  obsidian_export_dir: string;
  encrypt_vault: boolean;
  enforce_local_only_in_mcp: boolean;
  reranker_enabled: boolean;
  stats: {
    documents: number;
    pages: number;
    chunks: number;
    tables: number;
    entities: number;
    tags: number;
    tag_types: number;
    tags_needs_review: number;
    relations: number;
    unique_relations?: number;
    memories: number;
    events_planned: number;
    todos_open?: number;
    todos_done?: number;
    notebooks?: number;
    schema_version?: number;
    state_version?: string;
    needs_review: number;
    needs_vlm_pages: number;
    superseded_docs: number;
    local_only_docs: number;
    sqlite_vec_enabled: boolean;
    trigram_enabled: boolean;
  };
}

export interface DocumentSummary {
  doc_id: string;
  filename: string;
  original_filename?: string;
  topic: string;
  doc_type: string;
  doc_date?: string;
  summary?: string;
  quality_tier: string;
  privacy_level: 'standard' | 'local_only';
  page_count: number;
  needs_vlm_ocr?: number;
  is_active?: number;
  created_at?: string;
  updated_at?: string;
}

export interface DocPage {
  page_num: number;
  text: string;
  needs_vlm_ocr: number;
  screenshot_path?: string;
  screenshot_url?: string;
}

export interface DocTable {
  table_idx: number;
  page_num: number;
  title?: string;
  markdown: string;
  csv_text: string;
}

export interface DocRelation {
  doc_id: string;
  related_doc_id?: string;
  filename: string;
  topic: string;
  relation_type: string;
  shared_value?: string;
  confidence?: number;
}

export interface MemoryItem {
  id: number;
  topic: string;
  fact: string;
  doc_id?: string;
  doc_filename?: string;
  doc_topic?: string;
  author_agent?: string;
  quality_tier?: string;
  privacy_level: 'standard' | 'local_only';
  created_at: string;
}

export interface EventItem {
  id: number;
  title: string;
  event_date: string;
  event_time?: string;
  category: string;
  status: string;
  location?: string;
  person_or_org?: string;
  notes?: string;
  doc_id?: string;
  doc_filename?: string;
  privacy_level: 'standard' | 'local_only';
}

export interface TodoItem {
  id: number;
  title: string;
  done: number;
  priority: 'low' | 'normal' | 'high';
  due_date?: string;
  topic: string;
  notes?: string;
  doc_id?: string;
  doc_filename?: string;
  notebook_id?: number;
  notebook_title?: string;
  privacy_level: 'standard' | 'local_only';
  created_by?: string;
  completed_at?: string;
  created_at?: string;
  updated_at?: string;
}

export interface NotebookItem {
  id: number;
  title: string;
  topic: string;
  content: string;
  doc_id?: string;
  doc_filename?: string;
  pinned?: number;
  privacy_level: 'standard' | 'local_only';
  created_by?: string;
  created_at?: string;
  updated_at?: string;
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

export interface DocumentDetail extends DocumentSummary {
  archive_path?: string;
  original_path?: string;
  md_path?: string;
  full_markdown: string;
  pages: DocPage[];
  tables: DocTable[];
  relations: DocRelation[];
  memories: MemoryItem[];
  events: EventItem[];
  todos?: TodoItem[];
  notebooks?: NotebookItem[];
  analysis_stages?: AnalysisStages;
  entities?: Array<{ entity_type: string; value: string; normalized_value?: string; page_num?: number }>;
  tags?: Array<{ id: number; tag_type: string; label?: string; value: string; status: string; source?: string; table_idx?: number; page_num?: number }>;
}

export interface GraphData {
  nodes: Array<{
    id: string;
    node_type?: 'document' | 'entity' | 'topic';
    label?: string;
    filename?: string;
    topic: string;
    privacy_level: 'standard' | 'local_only';
    quality_tier: string;
    summary?: string;
    memory_count: number;
    event_count: number;
    entity_count?: number;
    tag_count?: number;
    table_count?: number;
    todo_count?: number;
  }>;
  edges: Array<{
    source: string;
    target: string;
    source_filename?: string;
    target_filename?: string;
    relation_type: string;
    relation_label?: string;
    category?: string;
    shared_value?: string;
    directed?: boolean;
    confidence?: number;
  }>;
  edge_breakdown?: Record<string, number>;
  doc_node_count?: number;
  entity_node_count?: number;
  topic_node_count?: number;
  raw_relations_total?: number;
}

export interface UpdateCheckReport {
  ok: boolean;
  has_git: boolean;
  has_remote: boolean;
  remote_url?: string;
  branch?: string;
  current_commit?: string;
  dirty_tracked?: boolean;
  update_available: boolean;
  commits_behind: number;
  changelog: string[];
  suggest_reanalyze?: boolean;
  schema_version?: number;
  checked_at?: string;
  message?: string;
  error?: string;
}

export interface QuarantineItem {
  filename: string;
  error?: string;
  size_bytes?: number;
}

export interface HistoryItem {
  id: number;
  event_type: string;
  doc_id?: string;
  actor?: string;
  details_json?: string;
  created_at: string;
}
