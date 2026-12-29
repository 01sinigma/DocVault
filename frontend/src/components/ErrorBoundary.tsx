import React from 'react';
import { AlertTriangle, RefreshCw } from 'lucide-react';
import { useI18n } from '../i18n';
import { isChunkLoadError, shouldAutoReloadForChunk } from '../utils/chunkRecovery';

interface InnerProps {
  resetKey?: string | number;
  title: string;
  description: string;
  retryLabel: string;
  reloadLabel: string;
  children: React.ReactNode;
}

interface InnerState {
  hasError: boolean;
  errorMessage: string;
}

class ErrorBoundaryInner extends React.Component<InnerProps, InnerState> {
  state: InnerState = {
    hasError: false,
    errorMessage: '',
  };

  static getDerivedStateFromError(error: Error): InnerState {
    return {
      hasError: true,
      errorMessage: error?.message || String(error || 'Unexpected error'),
    };
  }

  componentDidCatch(error: Error): void {
    if (isChunkLoadError(error) && shouldAutoReloadForChunk()) {
      window.location.reload();
    }
  }

  componentDidUpdate(prevProps: InnerProps): void {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false, errorMessage: '' });
    }
  }

  private handleRetry = (): void => {
    this.setState({ hasError: false, errorMessage: '' });
  };

  private handleReload = (): void => {
    window.location.reload();
  };

  render(): React.ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }

    return (
      <div
        role="alert"
        className="mx-auto my-6 max-w-lg rounded-xl border p-6 text-center shadow-sm"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
      >
        <div
          className="mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-xl"
          style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
        >
          <AlertTriangle className="h-5 w-5" />
        </div>
        <h2 className="text-sm font-semibold">{this.props.title}</h2>
        <p className="mt-1.5 text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
          {this.props.description}
        </p>
        {this.state.errorMessage && (
          <code
            className="mt-3 block max-h-24 overflow-auto rounded-lg border px-2.5 py-1.5 text-left text-[11px]"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--danger)' }}
          >
            {this.state.errorMessage}
          </code>
        )}
        <div className="mt-4 flex flex-wrap justify-center gap-2 text-xs">
          <button
            type="button"
            onClick={this.handleRetry}
            className="rounded-lg border px-3.5 py-1.5 font-medium dv-hover"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
          >
            {this.props.retryLabel}
          </button>
          <button
            type="button"
            onClick={this.handleReload}
            className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 font-medium text-white"
            style={{ background: 'var(--accent-solid)' }}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {this.props.reloadLabel}
          </button>
        </div>
      </div>
    );
  }
}

export function ViewErrorBoundary({
  resetKey,
  children,
}: {
  resetKey?: string | number;
  children: React.ReactNode;
}): React.JSX.Element {
  const { t } = useI18n();
  return (
    <ErrorBoundaryInner
      resetKey={resetKey}
      title={t('errorBoundaryTitle')}
      description={t('errorBoundaryDesc')}
      retryLabel={t('errorBoundaryRetry')}
      reloadLabel={t('errorBoundaryReload')}
    >
      {children}
    </ErrorBoundaryInner>
  );
}
