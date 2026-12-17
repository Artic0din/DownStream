import { describe, expect, it } from 'vitest';
import {
  PayloadValidationError,
  parseBusyPayload,
  parseCountsPayload,
  parseLiveRunsFrame,
  parseSessionPayload,
  parseSyncLogPayload,
} from './schemas';

describe('API boundary schemas', () => {
  describe('parseSessionPayload', () => {
    it('accepts unconfigured setup payload with zone_countries', () => {
      const parsed = parseSessionPayload({
        configured: false,
        logged_in: false,
        setup: {
          country: 'AU',
          timezone: 'Australia/Melbourne',
          downloader_mode: 'local',
          zone_countries: { 'Australia/Melbourne': 'AU' },
        },
      });
      expect(parsed).toEqual({
        configured: false,
        logged_in: false,
        setup: {
          country: 'AU',
          timezone: 'Australia/Melbourne',
          downloader_mode: 'local',
          zone_countries: { 'Australia/Melbourne': 'AU' },
        },
      });
    });

    it('accepts config_error: true payload from _session_payload', () => {
      const parsed = parseSessionPayload({
        configured: true,
        logged_in: false,
        config_error: true,
      });
      expect(parsed).toEqual({
        configured: true,
        logged_in: false,
        config_error: true,
      });
    });

    it('accepts proxy-authenticated session payload', () => {
      const parsed = parseSessionPayload({
        configured: true,
        logged_in: true,
        proxy_user: 'alice',
        expires: null,
        password_changed: '2026-12-01T00:00:00Z',
        api_key: { set: true, created: '2026-12-01T00:00:00Z' },
      });
      expect(parsed.proxy_user).toBe('alice');
      expect(parsed.expires).toBeNull();
      expect(parsed.api_key).toEqual({ set: true, created: '2026-12-01T00:00:00Z' });
    });

    it('rejects malformed session payloads', () => {
      expect(() => parseSessionPayload(null)).toThrow(PayloadValidationError);
      expect(() => parseSessionPayload({ configured: 'yes', logged_in: false })).toThrow(
        PayloadValidationError,
      );
      expect(() =>
        parseSessionPayload({ configured: true, logged_in: false, config_error: 'yes' }),
      ).toThrow(PayloadValidationError);
      expect(() =>
        parseSessionPayload({ configured: true, logged_in: true, api_key: { set: 'nope' } }),
      ).toThrow(PayloadValidationError);
      expect(() =>
        parseSessionPayload({
          configured: false,
          logged_in: false,
          setup: { country: 'AU', timezone: 'UTC', downloader_mode: 'local', zone_countries: [] },
        }),
      ).toThrow(PayloadValidationError);
    });
  });

  describe('parseCountsPayload', () => {
    it('accepts valid counts with or without unread', () => {
      expect(
        parseCountsPayload({
          running: 2,
          queued: 3,
          approvals: [{ run: 'r1', service: 'ATVP', message: 'Approve' }],
          audio_questions: 1,
          unread: 4,
        }),
      ).toEqual({
        running: 2,
        queued: 3,
        approvals: [{ run: 'r1', service: 'ATVP', message: 'Approve' }],
        audio_questions: 1,
        unread: 4,
      });

      const withoutUnread = parseCountsPayload({
        running: 0,
        queued: 0,
        approvals: [],
        audio_questions: 0,
      });
      expect('unread' in withoutUnread).toBe(false);
    });

    it('rejects invalid counts payloads', () => {
      expect(() => parseCountsPayload([])).toThrow(PayloadValidationError);
      expect(() =>
        parseCountsPayload({
          running: Number.NaN,
          queued: 0,
          approvals: [],
          audio_questions: 0,
        }),
      ).toThrow(PayloadValidationError);
      expect(() =>
        parseCountsPayload({
          running: 0,
          queued: 0,
          approvals: [{ service: 123, message: 'bad' }],
          audio_questions: 0,
        }),
      ).toThrow(PayloadValidationError);
    });
  });

  describe('parseLiveRunsFrame', () => {
    it('returns parsed array for valid run cards and null on bad JSON or non-arrays without throwing', () => {
      const cards = parseLiveRunsFrame(
        JSON.stringify([
          { id: 'r1', prompt: { id: 'p1', service: 'ATVP', text: 'Enter code' } },
          { id: 'r2', live: { progress: 42 } },
        ]),
      );
      expect(cards).toHaveLength(2);
      expect(cards?.[0]?.id).toBe('r1');

      expect(parseLiveRunsFrame('{not-json')).toBeNull();
      expect(parseLiveRunsFrame('{"id":"r1"}')).toBeNull();
      expect(parseLiveRunsFrame('null')).toBeNull();
      expect(parseLiveRunsFrame('[123]')).toBeNull();
      expect(parseLiveRunsFrame('[{"missing_id":true}]')).toBeNull();
      expect(parseLiveRunsFrame('[{"id":"r1","prompt":{"id":1}}]')).toBeNull();
    });
  });

  describe('parseSyncLogPayload', () => {
    it('accepts valid sync logs and rejects invalid ones', () => {
      expect(parseSyncLogPayload({ running: true, updated: null })).toEqual({
        running: true,
        updated: null,
      });
      expect(
        parseSyncLogPayload({ running: false, updated: '2026-12-17T06:00:00Z' }),
      ).toEqual({
        running: false,
        updated: '2026-12-17T06:00:00Z',
      });
      expect(() => parseSyncLogPayload({ running: 'true' })).toThrow(PayloadValidationError);
      expect(() => parseSyncLogPayload({ running: false, updated: 123 })).toThrow(
        PayloadValidationError,
      );
    });
  });

  describe('parseBusyPayload', () => {
    it('accepts valid busy payloads and rejects invalid ones', () => {
      const parsed = parseBusyPayload({
        running: 1,
        queued: 2,
        approvals: [{ service: 'ATVP', message: 'Approve' }],
        audio_questions: 0,
        authentication: [],
        authentication_setups: [],
      });
      expect(parsed.running).toBe(1);
      expect(parsed.queued).toBe(2);
      expect(parsed.approvals).toHaveLength(1);

      expect(() => parseBusyPayload({ running: 1, queued: 0, approvals: 'bad' })).toThrow(
        PayloadValidationError,
      );
      expect(() =>
        parseBusyPayload({ running: 1, queued: 0, approvals: [], authentication: {} }),
      ).toThrow(PayloadValidationError);
    });
  });
});
