import {
  useId,
  type ChangeEventHandler,
  type InputHTMLAttributes,
  type ReactNode,
  type Ref,
  type TextareaHTMLAttributes,
} from 'react';
import { Icon } from './Icon';

export interface FieldProps {
  name: string;
  label: string;
  id?: string;
  type?: string;
  value?: string;
  defaultValue?: string;
  onChange?: ChangeEventHandler<HTMLInputElement | HTMLTextAreaElement>;
  error?: string | undefined;
  note?: string | undefined;
  trail?: ReactNode;
  placeholder?: string;
  autoComplete?: string;
  readOnly?: boolean;
  disabled?: boolean;
  required?: boolean;
  rows?: number;
  min?: string | number;
  max?: string | number;
  step?: string | number;
  inputMode?: InputHTMLAttributes<HTMLInputElement>['inputMode'];
  spellCheck?: boolean;
  className?: string;
  inputRef?: Ref<HTMLInputElement>;
  textareaRef?: Ref<HTMLTextAreaElement>;
  inputProps?: Omit<
    InputHTMLAttributes<HTMLInputElement>,
    'id' | 'name' | 'type' | 'value' | 'defaultValue' | 'onChange' | 'className' | 'style'
  >;
  textareaProps?: Omit<
    TextareaHTMLAttributes<HTMLTextAreaElement>,
    'id' | 'name' | 'value' | 'defaultValue' | 'onChange' | 'className' | 'style'
  >;
}

export function Field({
  name,
  label,
  id,
  type = 'text',
  value,
  defaultValue,
  onChange,
  error,
  note,
  trail,
  placeholder,
  autoComplete,
  readOnly,
  disabled,
  required,
  rows,
  min,
  max,
  step,
  inputMode,
  spellCheck,
  className,
  inputRef,
  textareaRef,
  inputProps,
  textareaProps,
}: FieldProps) {
  const generatedId = useId();
  const fieldId = id ?? generatedId;
  const noteId = `${fieldId}-n`;
  const hasNote = Boolean(error || note);
  const inputClass = className ? `field ${className}` : 'field';

  const control =
    type === 'textarea' ? (
      <textarea
        ref={textareaRef}
        id={fieldId}
        name={name}
        className={inputClass}
        value={value}
        defaultValue={defaultValue}
        onChange={onChange}
        placeholder={placeholder}
        autoComplete={autoComplete}
        readOnly={readOnly}
        disabled={disabled}
        required={required}
        rows={rows}
        spellCheck={spellCheck ?? false}
        aria-invalid={error ? 'true' : undefined}
        aria-describedby={hasNote ? noteId : undefined}
        {...textareaProps}
      />
    ) : (
      <input
        ref={inputRef}
        id={fieldId}
        name={name}
        type={type}
        className={inputClass}
        value={value}
        defaultValue={defaultValue}
        onChange={onChange}
        placeholder={placeholder}
        autoComplete={autoComplete}
        readOnly={readOnly}
        disabled={disabled}
        required={required}
        min={min}
        max={max}
        step={step}
        inputMode={inputMode}
        spellCheck={spellCheck}
        aria-invalid={error ? 'true' : undefined}
        aria-describedby={hasNote ? noteId : undefined}
        {...inputProps}
      />
    );

  return (
    <div className="fcell">
      <label htmlFor={fieldId}>{label}</label>
      {trail ? (
        <div className="frow">
          {control}
          {trail}
        </div>
      ) : (
        control
      )}
      {error ? (
        <p className="fnote bad" id={noteId}>
          <Icon name="alert" />
          {error}
        </p>
      ) : note ? (
        <p className="fnote" id={noteId}>
          {note}
        </p>
      ) : null}
    </div>
  );
}
