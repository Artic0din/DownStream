import { RiEyeLine, RiEyeOffLine } from '@remixicon/react';
import { useEffect, useId, useRef, useState } from 'react';
import { useAppRuntime } from '../../app/index';
import { HttpError } from '../../api/index';
import { say } from '../announcer';
import './board.css';

interface MonitorProps {
  url: string;
  id: number | undefined;
  monitored: boolean | undefined;
  refresh: () => void;
}

export function MonitorButton({ url, id, monitored, refresh }: MonitorProps) {
  const runtime = useAppRuntime();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const tooltip = useId();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  if (!id || typeof monitored !== 'boolean') return null;
  const label = monitored ? 'Monitored' : 'Unmonitored';
  const Eye = monitored ? RiEyeLine : RiEyeOffLine;
  const change = async () => {
    if (pending) return;
    setPending(true);
    setError('');
    try {
      const saved = await runtime.http.request<{ monitored: boolean }>(url, {
        method: 'PUT',
        body: { id, expected: monitored, monitored: !monitored },
      });
      if (!mounted.current) return;
      if (saved.monitored !== !monitored) throw new Error('Monitoring change was not confirmed.');
      say(saved.monitored ? 'Monitored' : 'Unmonitored');
      refresh();
    } catch (cause) {
      if (!mounted.current) return;
      setError(cause instanceof Error ? cause.message : 'Could not change monitoring.');
      if (cause instanceof HttpError && cause.status === 409) refresh();
    } finally {
      if (mounted.current) setPending(false);
    }
  };
  return (
    <div className="board-eye">
      <button
        type="button"
        aria-label={label}
        aria-describedby={tooltip}
        aria-pressed={monitored}
        aria-busy={pending}
        disabled={pending}
        onClick={() => {
          void change();
        }}
      >
        <Eye size={21} aria-hidden />
      </button>
      <span id={tooltip} role="tooltip">
        {label}
      </span>
      {error && <span role="alert">{error}</span>}
    </div>
  );
}
