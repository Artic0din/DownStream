export class PayloadValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'PayloadValidationError';
  }
}

export interface SessionApiKeyInfo {
  set: boolean;
  created?: string | number | null;
}

export interface SessionSetupInfo {
  country: string;
  timezone: string;
  downloader_mode: string;
  zone_countries?: Record<string, string>;
}

export interface SessionPayload {
  configured: boolean;
  logged_in: boolean;
  config_error?: true;
  proxy_user?: string;
  expires?: string | number | null;
  password_changed?: string | number | null;
  api_key?: SessionApiKeyInfo;
  setup?: SessionSetupInfo;
}

export interface ApprovalItem {
  service: string;
  message: string;
  run?: string;
  [key: string]: unknown;
}

export interface CountsPayload {
  running: number;
  queued: number;
  approvals: ApprovalItem[];
  audio_questions: number;
  unread?: number;
}

export interface LiveRunPrompt {
  id: string;
  service: string;
  text: string;
  run?: string;
  [key: string]: unknown;
}

export interface LiveRunCard {
  id: string;
  prompt?: LiveRunPrompt;
  [key: string]: unknown;
}

export interface SyncLogPayload {
  running: boolean;
  updated?: string | null;
  [key: string]: unknown;
}

export interface BusyPayload {
  running: number;
  queued: number;
  approvals: ApprovalItem[];
  audio_questions?: number;
  authentication?: unknown[];
  authentication_setups?: unknown[];
  [key: string]: unknown;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function isTimestampOrNull(value: unknown): value is string | number | null {
  return value === null || typeof value === 'string' || isFiniteNumber(value);
}

function parseApprovalItem(raw: unknown, context: string): ApprovalItem {
  if (!isRecord(raw)) {
    throw new PayloadValidationError(`${context}: approval item must be an object`);
  }
  const service = raw['service'];
  const message = raw['message'];
  const run = raw['run'];
  if (typeof service !== 'string') {
    throw new PayloadValidationError(`${context}: approval.service must be a string`);
  }
  if (typeof message !== 'string') {
    throw new PayloadValidationError(`${context}: approval.message must be a string`);
  }
  if (run !== undefined && typeof run !== 'string') {
    throw new PayloadValidationError(`${context}: approval.run must be a string when present`);
  }
  const item: ApprovalItem = { ...raw, service, message };
  if (run !== undefined) {
    item.run = run;
  }
  return item;
}

function parseApprovalsArray(raw: unknown, context: string): ApprovalItem[] {
  if (!Array.isArray(raw)) {
    throw new PayloadValidationError(`${context}: approvals must be an array`);
  }
  return raw.map((item) => parseApprovalItem(item, context));
}

function parseSessionApiKey(raw: unknown): SessionApiKeyInfo {
  if (!isRecord(raw)) {
    throw new PayloadValidationError('session.api_key must be an object');
  }
  const set = raw['set'];
  if (typeof set !== 'boolean') {
    throw new PayloadValidationError('session.api_key.set must be a boolean');
  }
  const created = raw['created'];
  if (created !== undefined && !isTimestampOrNull(created)) {
    throw new PayloadValidationError('session.api_key.created must be a string, number, or null');
  }
  const info: SessionApiKeyInfo = { set };
  if (created !== undefined) {
    info.created = created;
  }
  return info;
}

function parseSessionSetup(raw: unknown): SessionSetupInfo {
  if (!isRecord(raw)) {
    throw new PayloadValidationError('session.setup must be an object');
  }
  const country = raw['country'];
  const timezone = raw['timezone'];
  const downloaderMode = raw['downloader_mode'];
  if (typeof country !== 'string') {
    throw new PayloadValidationError('session.setup.country must be a string');
  }
  if (typeof timezone !== 'string') {
    throw new PayloadValidationError('session.setup.timezone must be a string');
  }
  if (typeof downloaderMode !== 'string') {
    throw new PayloadValidationError('session.setup.downloader_mode must be a string');
  }
  const info: SessionSetupInfo = {
    country,
    timezone,
    downloader_mode: downloaderMode,
  };
  const zoneCountries = raw['zone_countries'];
  if (zoneCountries !== undefined) {
    if (!isRecord(zoneCountries)) {
      throw new PayloadValidationError('session.setup.zone_countries must be an object');
    }
    const validated: Record<string, string> = {};
    for (const [zone, code] of Object.entries(zoneCountries)) {
      if (typeof code !== 'string') {
        throw new PayloadValidationError(`session.setup.zone_countries["${zone}"] must be a string`);
      }
      validated[zone] = code;
    }
    info.zone_countries = validated;
  }
  return info;
}

export function parseSessionPayload(raw: unknown): SessionPayload {
  if (!isRecord(raw)) {
    throw new PayloadValidationError('session payload must be an object');
  }
  const configured = raw['configured'];
  const loggedIn = raw['logged_in'];
  if (typeof configured !== 'boolean') {
    throw new PayloadValidationError('session.configured must be a boolean');
  }
  if (typeof loggedIn !== 'boolean') {
    throw new PayloadValidationError('session.logged_in must be a boolean');
  }

  const payload: SessionPayload = {
    configured,
    logged_in: loggedIn,
  };

  const configError = raw['config_error'];
  if (configError !== undefined) {
    if (typeof configError !== 'boolean') {
      throw new PayloadValidationError('session.config_error must be a boolean');
    }
    if (configError) {
      payload.config_error = true;
    }
  }

  const proxyUser = raw['proxy_user'];
  if (proxyUser !== undefined) {
    if (typeof proxyUser !== 'string') {
      throw new PayloadValidationError('session.proxy_user must be a string');
    }
    payload.proxy_user = proxyUser;
  }

  const expires = raw['expires'];
  if (expires !== undefined) {
    if (!isTimestampOrNull(expires)) {
      throw new PayloadValidationError('session.expires must be a string, number, or null');
    }
    payload.expires = expires;
  }

  const passwordChanged = raw['password_changed'];
  if (passwordChanged !== undefined) {
    if (!isTimestampOrNull(passwordChanged)) {
      throw new PayloadValidationError('session.password_changed must be a string, number, or null');
    }
    payload.password_changed = passwordChanged;
  }

  const apiKey = raw['api_key'];
  if (apiKey !== undefined) {
    payload.api_key = parseSessionApiKey(apiKey);
  }

  const setup = raw['setup'];
  if (setup !== undefined) {
    payload.setup = parseSessionSetup(setup);
  }

  return payload;
}

export function parseCountsPayload(raw: unknown): CountsPayload {
  if (!isRecord(raw)) {
    throw new PayloadValidationError('counts payload must be an object');
  }
  const running = raw['running'];
  const queued = raw['queued'];
  const audioQuestions = raw['audio_questions'];
  const unread = raw['unread'];

  if (!isFiniteNumber(running)) {
    throw new PayloadValidationError('counts.running must be a finite number');
  }
  if (!isFiniteNumber(queued)) {
    throw new PayloadValidationError('counts.queued must be a finite number');
  }
  const approvals = parseApprovalsArray(raw['approvals'], 'counts');
  if (!isFiniteNumber(audioQuestions)) {
    throw new PayloadValidationError('counts.audio_questions must be a finite number');
  }

  const payload: CountsPayload = {
    running,
    queued,
    approvals,
    audio_questions: audioQuestions,
  };
  if (unread !== undefined) {
    if (!isFiniteNumber(unread)) {
      throw new PayloadValidationError('counts.unread must be a finite number');
    }
    payload.unread = unread;
  }
  return payload;
}

export function parseLiveRunsFrame(raw: string): LiveRunCard[] | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!Array.isArray(parsed)) {
    return null;
  }
  const cards: LiveRunCard[] = [];
  for (const item of parsed) {
    if (!isRecord(item) || typeof item['id'] !== 'string') {
      return null;
    }
    const prompt = item['prompt'];
    if (prompt !== undefined && prompt !== null) {
      if (
        !isRecord(prompt) ||
        typeof prompt['id'] !== 'string' ||
        typeof prompt['service'] !== 'string' ||
        typeof prompt['text'] !== 'string'
      ) {
        return null;
      }
    }
    cards.push(item as LiveRunCard);
  }
  return cards;
}

export function parseSyncLogPayload(raw: unknown): SyncLogPayload {
  if (!isRecord(raw)) {
    throw new PayloadValidationError('sync log payload must be an object');
  }
  const running = raw['running'];
  if (typeof running !== 'boolean') {
    throw new PayloadValidationError('sync log running must be a boolean');
  }
  const updated = raw['updated'];
  if (updated !== undefined && updated !== null && typeof updated !== 'string') {
    throw new PayloadValidationError('sync log updated must be a string or null');
  }
  const payload: SyncLogPayload = { ...raw, running };
  if (updated !== undefined) {
    payload.updated = updated;
  }
  return payload;
}

export function parseBusyPayload(raw: unknown): BusyPayload {
  if (!isRecord(raw)) {
    throw new PayloadValidationError('busy payload must be an object');
  }
  const running = raw['running'];
  const queued = raw['queued'];
  if (!isFiniteNumber(running)) {
    throw new PayloadValidationError('busy.running must be a finite number');
  }
  if (!isFiniteNumber(queued)) {
    throw new PayloadValidationError('busy.queued must be a finite number');
  }
  const approvals = parseApprovalsArray(raw['approvals'], 'busy');
  const payload: BusyPayload = {
    ...raw,
    running,
    queued,
    approvals,
  };
  const audioQuestions = raw['audio_questions'];
  if (audioQuestions !== undefined) {
    if (!isFiniteNumber(audioQuestions)) {
      throw new PayloadValidationError('busy.audio_questions must be a finite number');
    }
    payload.audio_questions = audioQuestions;
  }
  const authentication = raw['authentication'];
  if (authentication !== undefined) {
    if (!Array.isArray(authentication)) {
      throw new PayloadValidationError('busy.authentication must be an array');
    }
    payload.authentication = authentication;
  }
  const authenticationSetups = raw['authentication_setups'];
  if (authenticationSetups !== undefined) {
    if (!Array.isArray(authenticationSetups)) {
      throw new PayloadValidationError('busy.authentication_setups must be an array');
    }
    payload.authentication_setups = authenticationSetups;
  }
  return payload;
}
