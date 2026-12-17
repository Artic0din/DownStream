import { afterEach, describe, expect, it } from 'vitest';
import {
  THEME_STORAGE_KEY,
  applyTheme,
  getThemePreference,
  setThemePreference,
} from './theme';

describe('display theme preference', () => {
  afterEach(() => {
    localStorage.removeItem(THEME_STORAGE_KEY);
    delete document.documentElement.dataset['theme'];
  });

  it('defaults to system and applies data-theme to documentElement', () => {
    expect(getThemePreference()).toBe('system');
    expect(applyTheme()).toBe('system');
    expect(document.documentElement.dataset['theme']).toBe('system');
  });

  it('persists light and dark choices under ds:theme and ignores invalid values', () => {
    setThemePreference('dark');
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe('dark');
    expect(getThemePreference()).toBe('dark');
    expect(document.documentElement.dataset['theme']).toBe('dark');

    setThemePreference('light');
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe('light');
    expect(getThemePreference()).toBe('light');
    expect(document.documentElement.dataset['theme']).toBe('light');

    localStorage.setItem(THEME_STORAGE_KEY, 'invalid-mode');
    expect(getThemePreference()).toBe('system');
  });
});
