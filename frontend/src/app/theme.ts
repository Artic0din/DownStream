export type ThemePreference = 'light' | 'dark' | 'system';

export const THEME_STORAGE_KEY = 'ds:theme';

function isThemePreference(value: string | null): value is ThemePreference {
  return value === 'light' || value === 'dark' || value === 'system';
}

export function getThemePreference(): ThemePreference {
  try {
    if (typeof localStorage === 'undefined') {
      return 'system';
    }
    const stored = localStorage.getItem(THEME_STORAGE_KEY);
    return isThemePreference(stored) ? stored : 'system';
  } catch {
    return 'system';
  }
}

export function applyTheme(pref: ThemePreference = getThemePreference()): ThemePreference {
  if (typeof document !== 'undefined') {
    document.documentElement.dataset['theme'] = pref;
  }
  return pref;
}

export function setThemePreference(pref: ThemePreference): ThemePreference {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(THEME_STORAGE_KEY, pref);
    }
  } catch {
    // Ignore storage quota/access errors.
  }
  return applyTheme(pref);
}
