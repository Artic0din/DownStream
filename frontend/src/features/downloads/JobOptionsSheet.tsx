import { useState } from 'react';
import { Field, Sheet } from '../../ui/index';
import {
  CLEAR_META,
  eeLabel,
  eeStateFromOptions,
  fmtOpts,
  mergeOpts,
  parseOpts,
  type OptionSpec,
  type ExplicitEmptyEntry,
} from '../options/explicitEmpty';

export interface RetryPayload {
  episodeIds: number[];
  batch?: string;
  sonarr?: string;
}

export interface JobOptionsSheetProps {
  open: boolean;
  batch: string;
  service: string;
  retry: RetryPayload | null;
  initialOptions: Record<string, unknown>;
  initialServiceOptions: Record<string, unknown>;
  eeSpecs: readonly OptionSpec[];
  onClose: () => void;
  onSave: (payload: {
    service: string;
    options: Record<string, unknown>;
    service_options: Record<string, unknown>;
  }) => Promise<void>;
}

function JobOptionsSheetContent({
  service,
  retry,
  initialOptions,
  initialServiceOptions,
  eeSpecs,
  onClose,
  onSave,
}: Omit<JobOptionsSheetProps, 'open' | 'batch'>) {
  const eeSkip = new Set(eeSpecs.map((o) => o.flag));
  const [optionsText, setOptionsText] = useState(() => fmtOpts(initialOptions, eeSkip));
  const [serviceOptionsText, setServiceOptionsText] = useState(() => fmtOpts(initialServiceOptions));
  const [eeMap, setEeMap] = useState<Record<string, ExplicitEmptyEntry>>(() =>
    eeStateFromOptions(initialOptions, eeSpecs),
  );

  const handleModeChange = (flag: string, mode: 'inherit' | 'clear' | 'custom') => {
    setEeMap((prev) => ({
      ...prev,
      [flag]: { mode, val: prev[flag]?.val ?? '' },
    }));
  };

  const handleValChange = (flag: string, val: string) => {
    setEeMap((prev) => ({
      ...prev,
      [flag]: { mode: prev[flag]?.mode ?? 'custom', val },
    }));
  };

  return (
    <Sheet
      open
      title={retry ? 'Retry With Options' : 'Job Options'}
      action={retry ? 'Retry' : 'Save'}
      onClose={onClose}
      onSubmit={async () => {
        const merged = mergeOpts(optionsText, eeMap, eeSpecs);
        const svcOpts = parseOpts(serviceOptionsText);
        await onSave({
          service,
          options: merged,
          service_options: svcOpts,
        });
      }}
    >
      <div className="group">
        <Field
          name="options"
          label="Download Options (--flag value)"
          type="textarea"
          value={optionsText}
          onChange={(e) => {
            setOptionsText(e.target.value);
          }}
        />
        {eeSpecs.map((spec) => {
          const key = spec.flag.slice(2);
          const id = `ee-job-${key}`;
          const label = eeLabel(spec.flag);
          const ph = CLEAR_META[spec.flag]?.[1] ?? '';
          const cur = eeMap[spec.flag] ?? { mode: 'inherit' as const, val: '' };
          const isCustom = cur.mode === 'custom';
          return (
            <div className="fcell" data-ee={spec.flag} key={spec.flag}>
              <label htmlFor={`${id}-m`}>{label}</label>
              <select
                className="field"
                id={`${id}-m`}
                name={`job_m_${key}`}
                data-ee-mode={spec.flag}
                value={cur.mode}
                onChange={(e) => {
                  const nextMode = e.target.value as 'inherit' | 'clear' | 'custom';
                  handleModeChange(spec.flag, nextMode);
                  if (nextMode === 'custom') {
                    const inputEl = e.currentTarget
                      .closest('.fcell')
                      ?.querySelector<HTMLInputElement>('[data-ee-val]');
                    if (inputEl) {
                      queueMicrotask(() => {
                        inputEl.focus();
                      });
                    }
                  }
                }}
              >
                <option value="inherit">Inherit default</option>
                <option value="clear">Clear (empty)</option>
                <option value="custom">Custom</option>
              </select>
              <input
                className="field"
                id={`${id}-v`}
                name={`job_v_${key}`}
                data-ee-val={spec.flag}
                aria-label={`${label} value`}
                value={cur.val}
                placeholder={ph}
                hidden={!isCustom}
                disabled={!isCustom}
                onChange={(e) => {
                  handleValChange(spec.flag, e.target.value);
                }}
              />
            </div>
          );
        })}
        <Field
          name="service_options"
          label="Service Options (--flag value)"
          type="textarea"
          value={serviceOptionsText}
          onChange={(e) => {
            setServiceOptionsText(e.target.value);
          }}
        />
      </div>
    </Sheet>
  );
}

export function JobOptionsSheet({ open, batch, ...rest }: JobOptionsSheetProps) {
  if (!open) {
    return null;
  }
  return <JobOptionsSheetContent key={batch} {...rest} />;
}
