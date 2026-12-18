import { codecId, codecName } from '../../ui/codecs';

export interface OptionSpec {
  flag: string;
  kind?: string;
  explicit_empty?: boolean;
}

export type ExplicitEmptyMode = 'inherit' | 'clear' | 'custom';

export interface ExplicitEmptyEntry {
  mode: ExplicitEmptyMode;
  val: string;
}

export type ExplicitEmptyMap = Record<string, ExplicitEmptyEntry>;

function isCodecPriority(flag: string): boolean {
  return flag === '--vcodec-priority' || flag === '--acodec-priority';
}

export const CLEAR_META: Record<string, readonly [string, string]> = {
  '--range-priority': ['Range Priority', 'DV,HDR10,SDR'],
  '--vcodec-priority': ['Video Codec Priority', codecName('HEVC, AVC, OTHER')],
  '--acodec-priority': ['Audio Codec Priority', codecName('ATMOS, EC3, AC3, AAC')],
  '--audio-quality-priority': ['Channel Priority', '7.1,5.1,2.0'],
  '--sub-track-name-template': ['Subtitle Track Template', '{name} [{variant}]'],
  '--sub-file-name-template': ['Subtitle File Template', '{base}.{tag}{flag}'],
};

export function eeLabel(flag: string): string {
  const meta = CLEAR_META[flag];
  if (meta) {
    return meta[0];
  }
  return flag
    .slice(2)
    .replace(/-/g, ' ')
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

export function isExplicitEmpty(value: unknown): boolean {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return false;
  }
  const obj = value as Record<string, unknown>;
  return obj['clear'] === true && Object.keys(obj).length === 1;
}

export function explicitEmptySpecs(list: unknown): OptionSpec[] {
  if (!Array.isArray(list)) {
    return [];
  }
  return list.filter(
    (item): item is OptionSpec =>
      typeof item === 'object' &&
      item !== null &&
      typeof (item as Record<string, unknown>)['flag'] === 'string' &&
      Boolean((item as Record<string, unknown>)['explicit_empty']),
  );
}

export function fmtOpts(
  obj: Record<string, unknown> | undefined | null,
  skip: ReadonlySet<string> | null = null,
): string {
  return Object.entries(obj ?? {})
    .filter(
      ([k, v]) =>
        (!skip || !skip.has(k)) &&
        v !== null &&
        v !== undefined &&
        v !== '' &&
        !isExplicitEmpty(v),
    )
    .map(([k, v]) => (v === true ? k : `${k} ${String(v)}`))
    .join('\n');
}

export function parseOpts(text: string): Record<string, unknown> {
  const entries: Array<readonly [string, string | boolean]> = [];
  for (const rawLine of (text || '').split(/\n/)) {
    const line = rawLine.trim();
    if (!line) {
      continue;
    }
    const parts = line.split(/\s+/);
    const key = parts[0] ?? '';
    if (!key.startsWith('-')) {
      continue;
    }
    const val = parts.slice(1).join(' ').trim();
    entries.push([key, val === '' ? true : val]);
  }
  return Object.fromEntries(entries);
}

export function eeStateFromOptions(
  obj: Record<string, unknown> | undefined | null,
  specs: readonly OptionSpec[],
): ExplicitEmptyMap {
  const out: ExplicitEmptyMap = {};
  for (const spec of specs) {
    const raw = obj?.[spec.flag];
    const isList = spec.kind === 'list' || spec.kind === 'int_list';
    if (
      isExplicitEmpty(raw) ||
      (isList &&
        ((Array.isArray(raw) && raw.length === 0) ||
          (typeof raw === 'string' &&
            raw.trim() !== '' &&
            !raw.split(',').some((item) => item.trim().length > 0))))
    ) {
      out[spec.flag] = { mode: 'clear', val: '' };
    } else if (
      Array.isArray(raw)
        ? raw.length > 0
        : typeof raw === 'string'
          ? raw.trim() !== ''
          : raw !== undefined && raw !== null && raw !== false
    ) {
      const value = Array.isArray(raw) ? raw.map(String).join(',') : String(raw);
      out[spec.flag] = {
        mode: 'custom',
        val: isCodecPriority(spec.flag)
          ? value.split(',').map((v) => codecName(v.trim())).join(', ')
          : value,
      };
    } else {
      out[spec.flag] = { mode: 'inherit', val: '' };
    }
  }
  return out;
}

export function mergeOpts(
  text: string,
  eeMap: ExplicitEmptyMap,
  specs: readonly OptionSpec[],
  invalid: (message: string, flag?: string) => void = (message) => {
    throw new Error(message);
  },
): Record<string, unknown> {
  const parsed = parseOpts(text);
  for (const spec of specs) {
    if (Object.hasOwn(parsed, spec.flag)) {
      invalid(`Use the ${eeLabel(spec.flag)} control instead of typing ${spec.flag} here`);
    }
    const st = eeMap[spec.flag];
    if (!st || st.mode === 'inherit') {
      continue;
    }
    if (st.mode === 'clear') {
      parsed[spec.flag] = { clear: true };
    } else {
      const trimmed = st.val.trim();
      const emptyList =
        (spec.kind === 'list' || spec.kind === 'int_list') &&
        !trimmed.split(',').some((item) => item.trim().length > 0);
      if (!trimmed || emptyList) {
        invalid(`${eeLabel(spec.flag)} needs a value, or choose Clear (empty)`, spec.flag);
      } else {
        parsed[spec.flag] = isCodecPriority(spec.flag)
          ? trimmed.split(',').map(codecId).join(',')
          : trimmed;
      }
    }
  }
  return parsed;
}
