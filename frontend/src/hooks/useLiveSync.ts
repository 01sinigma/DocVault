import { useEffect, useRef, useState } from 'react';
import { apiGet, VaultLockedError } from '../api';
import type { JobStatus, StatusInfo } from '../types';

export interface UseLiveSyncOptions {
  enabled?: boolean;
  vaultLocked?: boolean;
  onStateChanged?: (data: Record<string, unknown>) => void;
  onNavigate?: (docId: string, pageNum: number) => void;
  onVaultLocked?: () => void;
  onJobProgress?: (job: JobStatus) => void;
}

export interface UseLiveSyncResult {
  connected: boolean;
  activeJobs: JobStatus[];
  lastEventAt: number | null;
}

function isJobActive(job: JobStatus): boolean {
  return job.status === 'queued' || job.status === 'running';
}

export function useLiveSync({
  enabled = true,
  vaultLocked = false,
  onStateChanged,
  onNavigate,
  onVaultLocked,
  onJobProgress,
}: UseLiveSyncOptions): UseLiveSyncResult {
  const [connected, setConnected] = useState(false);
  const [activeJobs, setActiveJobs] = useState<JobStatus[]>([]);
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);

  const callbacksRef = useRef({
    onStateChanged,
    onNavigate,
    onVaultLocked,
    onJobProgress,
  });
  callbacksRef.current = {
    onStateChanged,
    onNavigate,
    onVaultLocked,
    onJobProgress,
  };

  const vaultLockedRef = useRef(vaultLocked);
  vaultLockedRef.current = vaultLocked;

  const jobsMapRef = useRef<Map<string, JobStatus>>(new Map());
  const retryAttemptRef = useRef(0);
  const lastStateVersionRef = useRef<string>('');
  const wasPausedRef = useRef(false);

  useEffect(() => {
    if (!enabled) {
      setConnected(false);
      return;
    }

    let disposed = false;
    let es: EventSource | null = null;
    let reconnectTimer: number | null = null;
    let pollTimer: number | null = null;

    const syncJobsList = (jobs: JobStatus[]) => {
      const nextMap = new Map<string, JobStatus>();
      for (const job of jobs) {
        if (job && job.job_id && isJobActive(job)) {
          nextMap.set(job.job_id, job);
        }
      }
      jobsMapRef.current = nextMap;
      setActiveJobs(Array.from(nextMap.values()));
    };

    const hydrateJobs = async () => {
      if (vaultLockedRef.current || disposed) return;
      try {
        const list = await apiGet<JobStatus[]>('/api/jobs?limit=20');
        if (!disposed && Array.isArray(list)) {
          syncJobsList(list);
        }
      } catch (err) {
        if (err instanceof VaultLockedError) {
          jobsMapRef.current.clear();
          if (!disposed) setActiveJobs([]);
        }
      }
    };

    const stopPolling = () => {
      if (pollTimer !== null) {
        globalThis.clearInterval(pollTimer);
        pollTimer = null;
      }
    };

    const runPollTick = async () => {
      if (disposed || document.hidden || (typeof navigator !== 'undefined' && !navigator.onLine)) return;
      try {
        await apiGet<{ ok: boolean }>('/api/health');
        if (!disposed && typeof EventSource === 'undefined') {
          setConnected(true);
        }
        if (!vaultLockedRef.current) {
          const [st, jobs] = await Promise.all([
            apiGet<StatusInfo>('/api/status'),
            apiGet<JobStatus[]>('/api/jobs?limit=20'),
          ]);
          if (disposed) return;
          if (Array.isArray(jobs)) syncJobsList(jobs);
          const sv = st?.stats?.state_version || '';
          if (sv && lastStateVersionRef.current && sv !== lastStateVersionRef.current) {
            setLastEventAt(Date.now());
            callbacksRef.current.onStateChanged?.({ reason: 'poll_diff', state_version: sv });
          }
          if (sv) lastStateVersionRef.current = sv;
        }
      } catch (err) {
        if (err instanceof VaultLockedError) {
          callbacksRef.current.onVaultLocked?.();
        } else if (!disposed && typeof EventSource === 'undefined') {
          setConnected(false);
        }
      }
    };

    const startPollingFallback = () => {
      if (pollTimer !== null || disposed) return;
      void runPollTick();
      pollTimer = globalThis.setInterval(() => {
        void runPollTick();
      }, 10000);
    };

    const closeStream = () => {
      if (reconnectTimer !== null) {
        globalThis.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (es) {
        es.close();
        es = null;
      }
      if (!disposed) {
        setConnected(false);
      }
    };

    const scheduleReconnect = () => {
      if (disposed || document.hidden || (typeof navigator !== 'undefined' && !navigator.onLine)) return;
      if (reconnectTimer !== null) return;
      const attempt = retryAttemptRef.current;
      retryAttemptRef.current = Math.min(attempt + 1, 6);
      const baseMs = Math.min(30000, 1000 * 2 ** attempt);
      const jitterMs = Math.floor(Math.random() * 500);
      if (attempt >= 3) {
        startPollingFallback();
      }
      reconnectTimer = globalThis.setTimeout(() => {
        reconnectTimer = null;
        connect();
      }, baseMs + jitterMs);
    };

    const parseJson = (raw: string): Record<string, unknown> => {
      try {
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
      } catch {
        return {};
      }
    };

    const connect = () => {
      if (disposed) return;
      if (document.hidden || (typeof navigator !== 'undefined' && !navigator.onLine)) {
        wasPausedRef.current = true;
        closeStream();
        stopPolling();
        return;
      }
      if (typeof EventSource === 'undefined') {
        startPollingFallback();
        return;
      }
      closeStream();

      const stream = new EventSource('/api/events/stream', { withCredentials: true });
      es = stream;

      stream.onopen = () => {
        if (disposed) return;
        retryAttemptRef.current = 0;
        stopPolling();
        setConnected(true);
        setLastEventAt(Date.now());
        void hydrateJobs();
      };

      stream.addEventListener('state_changed', (ev: Event) => {
        if (disposed) return;
        setLastEventAt(Date.now());
        const data = parseJson((ev as MessageEvent<string>).data);
        callbacksRef.current.onStateChanged?.(data);
        if (data.kind === 'system_restarting' || data.kind === 'system_shutting_down') {
          closeStream();
          stopPolling();
        }
      });

      stream.addEventListener('job_progress', (ev: Event) => {
        if (disposed) return;
        setLastEventAt(Date.now());
        const job = parseJson((ev as MessageEvent<string>).data) as unknown as JobStatus;
        if (!job || !job.job_id) return;
        if (isJobActive(job)) {
          jobsMapRef.current.set(job.job_id, job);
        } else {
          jobsMapRef.current.delete(job.job_id);
        }
        setActiveJobs(Array.from(jobsMapRef.current.values()));
        callbacksRef.current.onJobProgress?.(job);
      });

      stream.addEventListener('navigate', (ev: Event) => {
        if (disposed) return;
        setLastEventAt(Date.now());
        const data = parseJson((ev as MessageEvent<string>).data);
        const docId = String(data.doc_id || '').trim();
        const pageNum = Math.max(1, Number(data.page_num || 1) || 1);
        if (docId) {
          callbacksRef.current.onNavigate?.(docId, pageNum);
        }
      });

      stream.addEventListener('vault_locked', () => {
        if (disposed) return;
        setLastEventAt(Date.now());
        jobsMapRef.current.clear();
        setActiveJobs([]);
        callbacksRef.current.onVaultLocked?.();
      });

      stream.onerror = () => {
        if (disposed) return;
        if (es === stream) {
          stream.close();
          es = null;
        }
        setConnected(false);
        scheduleReconnect();
      };
    };

    const handleVisibilityOrOnline = () => {
      if (disposed) return;
      const hidden = typeof document !== 'undefined' && document.hidden;
      const offline = typeof navigator !== 'undefined' && !navigator.onLine;
      if (hidden || offline) {
        wasPausedRef.current = true;
        closeStream();
        stopPolling();
        return;
      }
      const resumed = wasPausedRef.current;
      wasPausedRef.current = false;
      retryAttemptRef.current = 0;
      connect();
      if (resumed) {
        callbacksRef.current.onStateChanged?.({ reason: 'visibility_resume' });
      }
    };

    document.addEventListener('visibilitychange', handleVisibilityOrOnline);
    window.addEventListener('online', handleVisibilityOrOnline);
    window.addEventListener('offline', handleVisibilityOrOnline);

    connect();

    return () => {
      disposed = true;
      document.removeEventListener('visibilitychange', handleVisibilityOrOnline);
      window.removeEventListener('online', handleVisibilityOrOnline);
      window.removeEventListener('offline', handleVisibilityOrOnline);
      closeStream();
      stopPolling();
    };
  }, [enabled]);

  return { connected, activeJobs, lastEventAt };
}
