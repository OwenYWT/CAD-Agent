import type { SelectionContext } from "../../types/document";

export default function SelectionGrant({ selection }: { selection?: SelectionContext | null }) {
  if (!selection) return null;
  const target = selection.topology_selector;
  return <section className="my-2 break-words rounded-lg bg-[var(--subtle)] p-3" aria-label="本次授权">
    <p><strong>本次授权</strong> · <span>修订</span> <code>{selection.revision_id.slice(0,8)} · #{selection.state_version}</code></p>
    {target && <p data-i18n-skip>{target.object_name} · {target.subelement_kind} · {target.schema_version === "topology-selector.v2" ? target.reference_id.slice(0, 10) : `${target.axis}/${target.extreme}`}</p>}
    {selection.upstream_parameter_id
      ? <><p><span>允许修改的上游参数</span> <code data-i18n-skip>{selection.upstream_parameter_id}</code></p>
        <p>修改共享参数会影响引用它的其他特征。</p></>
      : <p>仅限选区</p>}
  </section>;
}
