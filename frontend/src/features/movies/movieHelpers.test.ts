import { describe, expect, it } from 'vitest';
import { searchCoversFile, type MovieItem } from './movieHelpers';

const movie = (status: string, movieFileId: number | null, searched?: number | null) =>
  ({
    status,
    movieFileId,
    search: searched === undefined ? null : { matches: [], failures: [], movie_file_id: searched },
  }) as unknown as MovieItem;

describe('searchCoversFile', () => {
  it('covers only the file the search was made for', () => {
    expect(searchCoversFile(movie('imported', 6, 6))).toBe(true);
    expect(searchCoversFile(movie('imported', 6, 5))).toBe(false);
    expect(searchCoversFile(movie('imported', 6, null))).toBe(false);
  });

  it('covers a movie whose searched file was deleted, so it can be downloaded', () => {
    expect(searchCoversFile(movie('missing', null, 5))).toBe(true);
  });

  it('covers a movie on disk that was never searched, so it shows no reason', () => {
    expect(searchCoversFile(movie('imported', 6))).toBe(true);
  });
});
