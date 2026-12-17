import { say } from './announcer';

const SAFE_IMAGE_URL_RE = /^(?:https?:\/\/|\/(?![/\\]))/i;
const SAFE_EXTERNAL_URL_RE = /^https?:\/\//i;
const LANGUAGES = new Intl.DisplayNames(['en'], { type: 'language' });

function yearOf(at: string | number | Date): string {
  return new Date(at).toLocaleDateString('en-AU', { year: 'numeric' });
}

export function day(
  at: string | number | Date,
  options?: Intl.DateTimeFormatOptions,
): string {
  const resolvedOptions: Intl.DateTimeFormatOptions = options ?? {
    day: 'numeric',
    month: 'short',
    ...(yearOf(at) === yearOf(Date.now()) ? {} : { year: 'numeric' }),
  };
  return new Date(at).toLocaleDateString('en-AU', resolvedOptions);
}

export function time(at: string | number | Date): string {
  return new Date(at).toLocaleTimeString('en-AU', {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  });
}

export function when(at: string | number | Date): string {
  return day(at) === day(Date.now()) ? time(at) : day(at);
}

export function language(code: string): string {
  if (code === 'orig') {
    return 'Original';
  }
  try {
    return LANGUAGES.of(code) ?? code;
  } catch {
    return code;
  }
}

export function size(bytes: number): string {
  if (bytes < 1e6) {
    return `${String(Math.ceil(bytes / 1e3))} KB`;
  }
  return `${(bytes / 1e6).toFixed(1)} MB`;
}

export function epLine(
  sxxeyy: string | null | undefined,
  title: string | null | undefined,
): string {
  const parts: string[] = [];
  if (sxxeyy) {
    parts.push(sxxeyy);
  }
  if (title && title !== 'TBA') {
    parts.push(title);
  }
  return parts.join(' · ');
}

export interface ActivationDetails {
  text: string;
  url: string | undefined;
  code: string | undefined;
}

export function activation(msg: string): ActivationDetails {
  const text = msg.replace(/\n(?:Open: https?:\/\/\S+|Code: \S+)$/gm, '');
  const urlMatch = /^Open: (https?:\/\/\S+)$/m.exec(msg);
  const codeMatch = /^Code: (\S+)$/m.exec(msg);
  return {
    text,
    url: urlMatch?.[1],
    code: codeMatch?.[1],
  };
}

export function needing(name: string, n: number): string {
  return `${name}, ${String(n)} need${n === 1 ? 's' : ''} you`;
}

export function posterHue(id: string | number | null | undefined): number {
  return Math.abs((Number(id) || 0) * 47) % 18;
}

export function safeImageUrl(src: string | null | undefined): string | null {
  if (!src) {
    return null;
  }
  return SAFE_IMAGE_URL_RE.test(src) ? src : null;
}

export function safeExternalUrl(url: string | null | undefined): string | null {
  if (!url) {
    return null;
  }
  const trimmed = url.trim();
  return SAFE_EXTERNAL_URL_RE.test(trimmed) ? trimmed : null;
}

export function plural(count: number, singular: string, pluralForm = `${singular}s`): string {
  return `${String(count)} ${count === 1 ? singular : pluralForm}`;
}

export function connectedSummary(info: {
  version?: string | null;
  services?: number;
}): string {
  if (info.version) {
    return `Connected · ${info.version.split('.').slice(0, 3).join('.')}`;
  }
  const count = info.services ?? 0;
  return `Connected · ${String(count)} service${count === 1 ? '' : 's'}`;
}

export async function copyToClipboard(text: string): Promise<void> {
  await navigator.clipboard.writeText(text);
  say('Copied');
}

export interface ChosenFile {
  name: string;
  size: number;
  text: string;
}

export async function readChosenFile(
  file: File | null | undefined,
): Promise<ChosenFile | null> {
  if (!file) {
    return null;
  }
  try {
    return {
      name: file.name,
      size: file.size,
      text: await file.text(),
    };
  } catch {
    throw new Error('This file can’t be read');
  }
}
