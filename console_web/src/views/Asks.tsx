import { useEffect } from "react";
import { api } from "../api";
import { useLive, useLoad, useNav, useReset } from "../hooks";
import { AskCard } from "../components/AskCard";
import { Notice, Skeleton } from "../components/Bits";

export function AsksView({ onChanged }: { onChanged: () => void }) {
  const { route, go } = useNav();
  const showAll = route.params.get("show") === "all";
  const focus = route.params.get("ask");
  const asks = useLoad(() => api.asks(), []);
  useLive(() => asks.reload());
  useReset(() => asks.reload());

  useEffect(() => {
    if (focus && asks.data) document.getElementById(`ask-${focus}`)?.scrollIntoView({ block: "center" });
  }, [focus, asks.data]);

  const all = [...(asks.data?.items ?? [])].sort((a, b) => {
    const rank = (s: string) => (s === "open" ? 0 : 1);
    return rank(a.status) - rank(b.status) || b.code - a.code;
  });
  const open = all.filter((a) => a.status === "open");
  const list = showAll ? all : open;

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">请示</h2>
        <div className="seg" role="tablist" aria-label="范围">
          <button role="tab" aria-selected={!showAll} className={!showAll ? "on" : ""} onClick={() => go("asks")}>
            待答复 {open.length > 0 && <span className="seg-n">{open.length}</span>}
          </button>
          <button role="tab" aria-selected={showAll} className={showAll ? "on" : ""} onClick={() => go("asks", { show: "all" })}>
            全部 {all.length > 0 && <span className="seg-n">{all.length}</span>}
          </button>
        </div>
      </div>
      {asks.error && !asks.data ? (
        <Notice tone="bad" text={asks.error} action="重试" onAction={asks.reload} />
      ) : !asks.data ? (
        <Skeleton rows={3} />
      ) : list.length === 0 ? (
        showAll ? <Notice text="还没有请示" /> : <Notice text="没有等你答复的请示" action={all.length ? "看全部请示" : undefined} onAction={() => go("asks", { show: "all" })} />
      ) : (
        <div className="ask-list">
          {list.map((a) => (
            <AskCard key={a.id} ask={a} focused={focus === String(a.code)} onAnswered={() => { asks.reload(); onChanged(); }} />
          ))}
        </div>
      )}
    </div>
  );
}
