const codecs: readonly [id: string, label: string, pattern: RegExp][] = [
  ['AVC', 'H.264', /\b(?:AVC|H264)\b/gi],
  ['HEVC', 'H.265', /\b(?:HEVC|H265)\b/gi],
  ['VVC', 'H.266', /\b(?:VVC|H266)\b/gi],
  ['VC1', 'VC-1', /\bVC1\b/gi],
  ['EC3', 'Dolby Digital+', /\b(?:E-?AC-?3|EC-?3|DDP|Dolby Digital Plus)\b|\bDD\+/gi],
  ['AC3', 'Dolby Digital', /\b(?:AC-?3|DD)\b/gi],
  ['ATMOS', 'Atmos', /\batmos\b/gi],
  ['OTHER', 'Other', /\bOTHER\b/gi],
];

export function codecName(text: string | null | undefined): string {
  let result = text ?? '';
  for (const [, label, pattern] of codecs) {
    result = result.replace(pattern, label);
  }
  return result;
}

export function codecRuleName(name: string): string {
  return codecs.find(([, , pattern]) => name.match(pattern)?.[0] === name)?.[1] ?? name;
}

export function codecId(value: string): string {
  const label = value.trim().toLowerCase();
  return codecs.find(([, name]) => name.toLowerCase() === label)?.[0] ?? value.trim();
}
