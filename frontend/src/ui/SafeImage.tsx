import type { ImgHTMLAttributes } from 'react';
import { safeImageUrl } from './format';

export interface SafeImageProps
  extends Omit<ImgHTMLAttributes<HTMLImageElement>, 'src' | 'style'> {
  src: string | null | undefined;
  alt?: string;
}

export function SafeImage({ src, alt = '', ...rest }: SafeImageProps) {
  const safeSrc = safeImageUrl(src);
  if (safeSrc === null) {
    return null;
  }
  return <img src={safeSrc} alt={alt} {...rest} />;
}
