export interface SkeletonProps {
  rows?: number;
}

export function Skeleton({ rows = 3 }: SkeletonProps) {
  const items = Array.from({ length: Math.max(0, rows) }, (_, index) => index);
  return (
    <div className="group" aria-hidden="true">
      {items.map((index) => (
        <div className="cell" key={index}>
          <div>
            <i className="sk" />
            <i className="sk" />
          </div>
          <i className="sk" />
        </div>
      ))}
    </div>
  );
}
