import { SafeImage } from '../../ui/index';

const posterSizes = new Map<string, { width: number; height: number }>();

export function LibraryPoster({ src }: { readonly src: string }) {
  return (
    <SafeImage
      src={src}
      alt=""
      decoding="async"
      loading="lazy"
      {...posterSizes.get(src)}
      onLoad={({ currentTarget }) => {
        posterSizes.set(src, { width: currentTarget.naturalWidth, height: currentTarget.naturalHeight });
      }}
    />
  );
}
