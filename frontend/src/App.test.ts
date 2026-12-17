import { describe, expect, it } from 'vitest';
import { createAppQueryClient, createAppRouter } from './App';

describe('frontend scaffold', () => {
  it('configures session query defaults for instant paint with background revalidation', () => {
    const client = createAppQueryClient();
    const defaults = client.getDefaultOptions().queries;
    expect(defaults?.staleTime).toBe(0);
    expect(defaults?.refetchOnMount).toBe('always');
    expect(defaults?.retry).toBe(false);
  });

  it('creates a hash-based TanStack Router instance', () => {
    const router = createAppRouter();
    expect(router.options.defaultPreload).toBe('intent');
  });
});
