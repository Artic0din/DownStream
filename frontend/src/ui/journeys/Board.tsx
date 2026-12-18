// BoardUI registry components, with the approved variants scoped to download journeys.
import type { ButtonHTMLAttributes, ReactNode } from 'react';
import { ToggleButton, ToggleButtonGroup } from 'react-aria-components';
import pressableStyle from './pressable.css?url';
import './board.css';

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger';
};

export function Button({
  variant = 'primary',
  children,
  className = '',
  type = 'button',
  ...props
}: ButtonProps) {
  return (
    <button type={type} className={`board-button ${className}`} data-variant={variant} {...props}>
      <span>{children}</span>
    </button>
  );
}

export function Card({ children, className = '' }: { children: ReactNode; className?: string }) {
  return <div className={`board-card ${className}`}>{children}</div>;
}

export function SegmentedControl<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: readonly T[];
  value: T;
  onChange: (key: T) => void;
}) {
  return (
    <>
      <link rel="stylesheet" id="react-aria-pressable-style" href={pressableStyle} />
      <ToggleButtonGroup
        aria-label={label}
        selectionMode="single"
        disallowEmptySelection
        className="board-segments"
        selectedKeys={[value]}
        onSelectionChange={(keys) => {
          const selected = options.find((key) => keys.has(key));
          if (selected) onChange(selected);
        }}
      >
        {options.map((key) => (
          <ToggleButton key={key} id={key}>
            {key}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
    </>
  );
}

export function ProgressTrack({ percentage, label }: { percentage: number; label: string }) {
  const value = Math.min(100, Math.max(0, percentage));
  return (
    <progress
      className="board-track"
      aria-label={label}
      max={100}
      value={value}
      aria-valuenow={value}
    />
  );
}
