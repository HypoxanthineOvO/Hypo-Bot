import type { ReactNode } from "react";

export function Notice({ text, action, onAction, tone }: { text: ReactNode; action?: string; onAction?: () => void; tone?: "bad" }) {
  return (
    <div className={`notice${tone === "bad" ? " bad" : ""}`} role={tone === "bad" ? "alert" : undefined}>
      <p>{text}</p>
      {action && onAction && (
        <button className="btn" onClick={onAction}>{action}</button>
      )}
    </div>
  );
}

export function Skeleton({ rows }: { rows: number }) {
  return (
    <div className="skeleton" aria-busy="true" aria-label="正在加载">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="sk-row">
          <span className="sk sk-a" />
          <span className="sk sk-b" />
          <span className="sk sk-c" />
        </div>
      ))}
    </div>
  );
}

export function Section({ title, children, extra }: { title: string; children: ReactNode; extra?: ReactNode }) {
  return (
    <section className="sec">
      <h3 className="sec-title">
        {title}
        {extra && <span className="sec-extra">{extra}</span>}
      </h3>
      {children}
    </section>
  );
}

export function Quote({ children }: { children: ReactNode }) {
  return <blockquote className="quote">{children}</blockquote>;
}
