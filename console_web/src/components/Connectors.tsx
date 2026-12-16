import type { Architecture } from "../types";

type Rect = { x: number; y: number; w: number; h: number };
export type Placed = { rects: Record<string, Rect>; width: number; height: number };

// 架构图的连线：画在各组之间的一层 SVG，按连线的“路径”画直线或绕行线
export function Connectors({ a, placed, stacked }: { a: Architecture; placed: Placed; stacked: boolean }) {
  const R = placed.rects;
  const out: JSX.Element[] = [];
  a.links.forEach((l, i) => {
    const s = R[l.from];
    const t = R[l.to];
    if (!s || !t) return;
    const key = `${l.from}-${l.to}-${i}`;
    const ends = { markerEnd: "url(#arr)", markerStart: l.both ? "url(#arr)" : undefined };
    if (l.path === "顶部") {
      const x = s.x + s.w / 2;
      out.push(<path key={key} d={`M${x},${s.y + s.h} V${t.y}`} {...ends} />);
      return;
    }
    if (l.path === "向下") {
      const x = t.x + t.w / 2;
      const y1 = s.y + s.h;
      const y2 = t.y;
      if (y2 - y1 < 8) return;
      out.push(<path key={key} d={`M${x},${y1} V${y2}`} {...ends} />);
      if (l.label) out.push(<text key={key + "t"} x={x + 10} y={(y1 + y2) / 2 + 4} className="cn-label">{l.label}</text>);
      return;
    }
    if (stacked) return;
    if (l.path === "左绕") {
      const gx = Math.min(s.x, t.x) - 20;
      const y1 = s.y + s.h * 0.7;
      const y2 = t.y + 28;
      out.push(<path key={key} d={`M${s.x},${y1} H${gx} V${y2} H${t.x}`} {...ends} />);
      if (l.label) out.push(<VLabel key={key + "t"} x={gx - 6} y={(y1 + y2) / 2} text={l.label} />);
      return;
    }
    if (l.path === "右绕") {
      const gx = Math.max(s.x + s.w, t.x + t.w) + 20;
      const y1 = s.y + s.h / 2;
      const y2 = t.y + t.h / 2;
      out.push(<path key={key} d={`M${s.x + s.w},${y1} H${gx} V${y2} H${t.x + t.w}`} {...ends} />);
      if (l.label) out.push(<VLabel key={key + "t"} x={gx + 14} y={(y1 + y2) / 2} text={l.label} />);
      return;
    }
    // 水平：左右两块之间；纵向有重叠就画一条横线，否则折一下
    const [L, Rr, flip] = s.x < t.x ? [s, t, false] : [t, s, true];
    const top = Math.max(L.y, Rr.y);
    const bottom = Math.min(L.y + L.h, Rr.y + Rr.h);
    const x1 = L.x + L.w;
    const x2 = Rr.x;
    const path = bottom - top > 16
      ? `M${x1},${(top + Math.min(bottom, top + 60)) / 2} H${x2}`
      : `M${x1},${L.y + Math.min(30, L.h / 2)} H${(x1 + x2) / 2} V${Rr.y + Math.min(30, Rr.h / 2)} H${x2}`;
    const props = flip ? { markerStart: "url(#arr)", markerEnd: l.both ? "url(#arr)" : undefined } : ends;
    out.push(<path key={key} d={path} {...props} />);
  });
  return (
    <svg className="arch-lines" width={placed.width} height={placed.height} aria-hidden="true">
      <defs>
        <marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M0,1 L9,5 L0,9 z" />
        </marker>
      </defs>
      {out}
    </svg>
  );
}

function VLabel({ x, y, text }: { x: number; y: number; text: string }) {
  return (
    <text x={x} y={y} className="cn-label" textAnchor="middle" transform={`rotate(-90 ${x} ${y})`}>
      {text}
    </text>
  );
}
