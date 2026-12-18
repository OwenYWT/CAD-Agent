import type { DesignBrief } from "../types";

interface DesignBriefPanelProps {
  brief?: DesignBrief | null;
}

function Section({ title, items }: { title: string; items?: string[] }) {
  if (!items?.length) return null;
  return (
    <div>
      <h4 className="type-section-heading  text-[var(--ink)] mb-1">{title}</h4>
      <ul className="space-y-1">
        {items.map((item, index) => (
          <li key={`${title}-${index}`} className="type-body text-[var(--muted)] flex gap-2">
            <span className="text-[var(--faint)]">-</span>
            <span>{item}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export type DesignPartReferences = DesignBrief["part_references"];

export function PartReferences({items}: {items?: DesignPartReferences}) {
  if (!items?.length) return null;
  return <section>
    <h4 className="type-section-heading mb-1">零件设计参考</h4>
    <ul>{items.map(ref => <li key={ref.designation} className="type-body">
      {[ref.manufacturer || ref.source, ref.designation, ref.drawing].filter(Boolean).join(" · ")}
      {ref.datasheet?.startsWith("https://") && <> · <a href={ref.datasheet} target="_blank" rel="noreferrer">规格图</a></>}
      {ref.model_download_page?.startsWith("https://") && <> · <a href={ref.model_download_page} target="_blank" rel="noreferrer">厂商模型页面</a></>}
      {ref.mount_face_max_mm && <div><span>安装面外形上限</span> <span>{ref.mount_face_max_mm.join(" × ")} mm</span></div>}
      {ref.mount_pitch_mm && <div><span>标称安装孔距</span> <span>{ref.mount_pitch_mm.join(" × ")} mm</span></div>}
      {ref.mount_threads && <div><span>安装螺纹</span> <span>{ref.mount_threads}</span></div>}
    </li>)}</ul>
  </section>;
}

export default function DesignBriefPanel({ brief }: DesignBriefPanelProps) {
  if (!brief) return null;
  const state = brief.design_state;
  const unverified = Object.values(state?.obligations ?? {})
    .filter(item => item.evidence === "unverified").map(item => item.condition);

  return (
    <div className="bg-[var(--surface)] rounded-xl border border-[var(--line)] shadow-sm overflow-hidden">
      <div className="px-4 py-3 border-b border-[var(--line)]">
        <div className="flex items-center justify-between gap-3">
          <h3 className="type-section-heading  text-[var(--ink)]">{"\u5de5\u7a0b\u8bbe\u8ba1\u7b80\u62a5"}</h3>
          <span className="type-caption uppercase tracking-wide rounded-full border border-[var(--agent-border)] bg-[var(--agent-soft)] text-[var(--agent)] px-2 py-0.5">
            {brief.manufacturing_posture || "\u9762\u5411 3D \u6253\u5370"}
          </span>
        </div>
        <p className="type-body text-[var(--muted)] mt-1">
          {"\u5728\u751f\u6210 CAD \u524d\u5c55\u793a\u8bbe\u8ba1\u5047\u8bbe\u548c\u9a8c\u6536\u53e3\u5f84\uff1b\u8fd9\u4e0d\u662f\u5236\u9020\u8ba4\u8bc1\u3002"}
        </p>
      </div>

      <div className="p-4 space-y-4">
        <div>
          <h4 className="type-section-heading  text-[var(--ink)] mb-1">{"\u9700\u6c42\u6458\u8981"}</h4>
          <p className="type-body text-[var(--muted)]">{brief.intent_summary}</p>
          <p className="type-caption text-[var(--faint)] mt-1">{"\u5236\u4ef6\u7c7b\u578b\uff1a"}{brief.artifact_type}</p>
        </div>

        {state && (
          <section className="space-y-2" aria-label="当前设计要求">
            <h4 className="type-section-heading text-[var(--ink)]">当前设计要求</h4>
            <ul className="divide-y divide-[var(--line)]">
              {state.active.map(item => (
                <li key={item.id} className="py-1.5 type-body" data-i18n-skip>
                  <p>{item.condition}</p>
                  <details className="type-caption text-[var(--muted)]">
                    <summary>查看原话</summary>
                    <blockquote className="whitespace-pre-wrap break-words">{item.quote}</blockquote>
                  </details>
                </li>
              ))}
            </ul>
            <Section title="待人工核验" items={unverified} />
            {state.retired.length > 0 && (
              <details className="type-caption text-[var(--muted)]">
                <summary>已替换或撤销的要求（{state.retired.length}）</summary>
                <ul>{state.retired.map((item, i) =>
                  <li key={item.id + "-" + i} data-i18n-skip>{item.condition}</li>)}</ul>
              </details>
            )}
          </section>
        )}

        {brief.critical_dimensions?.length ? (
          <div>
            <h4 className="type-section-heading  text-[var(--ink)] mb-1">{"\u5173\u952e\u5c3a\u5bf8"}</h4>
            <div className="overflow-x-auto">
              <table className="w-full type-body">
                <thead className="text-[var(--faint)]">
                  <tr>
                    <th className="text-left  py-1">{"\u540d\u79f0"}</th>
                    <th className="text-left  py-1">{"\u6570\u503c"}</th>
                    <th className="text-left  py-1">{"\u539f\u56e0"}</th>
                  </tr>
                </thead>
                <tbody>
                  {brief.critical_dimensions.map((dimension, index) => (
                    <tr key={`${dimension.name}-${index}`} className="border-t border-[var(--line)]">
                      <td className="py-1 pr-2 text-[var(--ink)]">{dimension.name}</td>
                      <td className="py-1 pr-2 text-[var(--muted)] tabular-nums">
                        {dimension.value ?? "?"} {dimension.unit || "mm"}
                      </td>
                      <td className="py-1 text-[var(--muted)]">{dimension.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}

        <Section title={"\u8bbe\u8ba1\u5047\u8bbe"} items={brief.assumptions} />
        <PartReferences items={brief.part_references} />
        <Section title={"\u529f\u80fd\u9700\u6c42"} items={brief.functional_requirements} />
        <Section title={"\u53ef\u6253\u5370\u6027\u76ee\u6807"} items={brief.printability_targets} />
        <Section title={"\u9a8c\u6536\u6807\u51c6"} items={brief.acceptance_criteria} />
        <Section title={"\u5f85\u786e\u8ba4\u95ee\u9898"} items={brief.open_questions} />
      </div>
    </div>
  );
}
