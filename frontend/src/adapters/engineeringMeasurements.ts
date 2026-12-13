/** Project recorded engineering evidence; never infer a pass or a missing value. */
type RecordValue = Record<string, unknown>;
function record(value: unknown): RecordValue {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as RecordValue : {};
}

export function engineeringVerificationNotices(report: RecordValue) {
  const contract = record(report.acceptance_contract);
  const notices = contract.verification_notices;
  const limits = Array.isArray(contract.verification_limits) ? contract.verification_limits : [];
  const messages = (Array.isArray(notices) ? notices : []).map(record)
    .filter(n => n.schema_version === 'verification-notice.v1' && n.status === 'unverified' && typeof n.message === 'string')
    .map(n => ({message: String(n.message), references: (Array.isArray(n.source_refs) ? n.source_refs : [])
      .map(record).filter(r => typeof r.source_quote === 'string').map(r => String(r.source_quote))}));
  for (const message of limits) {
    if (typeof message === "string" && !messages.some(item => item.message === message)) {
      messages.push({ message, references: [] });
    }
  }
  return messages;
}

export function engineeringSourceContext(report: RecordValue) {
  const context = record(record(report.acceptance_contract).source_context);
  if (context.schema_version !== 'source-context.v1' || context.execution_scope !== 'concept_geometry') return null;
  const references = (Array.isArray(context.external_references) ? context.external_references : [])
    .map(record).filter(r => r.property === 'plate_thickness' && typeof r.source_quote === 'string')
    .map(r => String(r.source_quote));
  if (!references.length) return null;
  const labels: Record<string,string> = {physical_fit:'实物适配',clamping_force:'夹持力'};
  const unverified = (Array.isArray(context.unverified_aspects) ? context.unverified_aspects : [])
    .filter((v): v is string => typeof v === 'string').map(v => labels[v] || v);
  return {scope:'概念几何',references,unverified};
}

export function engineeringMeasurements(report: RecordValue) {
  const acceptance = record(report.acceptance);
  const contract = record(report.acceptance_contract);
  const checks = Array.isArray(contract.checks) ? contract.checks.map(record) : [];
  return (Array.isArray(acceptance.evidence) ? acceptance.evidence : []).map(record).map(item => {
    const check = checks.find(c => c.check_id === item.check_id);
    const kind = check?.kind;
    const comparison = record(check?.comparison);
    const v2 = contract.schema_version === 'engineering-acceptance.v2';
    const count = v2 ? comparison.unit === 'count'
      : ['solid_count', 'hole_count', 'hole_through', 'void_connected', 'assembly_count', 'assembly_predicate'].includes(String(kind));
    const volume = v2 ? comparison.unit === 'mm3' : kind === 'volume';
    const unit = volume ? 'mm³' : count || !kind ? '' : 'mm';
    const scope = record(check?.scope);
    const expected = kind === 'hole_position' ? scope.centers_mm : check?.nominal;
    const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
    let expectedText = expected === undefined || expected === null ? '未记录' : `${JSON.stringify(expected)} ${unit}`.trim();
    if (v2 && kind !== 'hole_position') {
      if (comparison.op === 'eq' && finite(comparison.value)) expectedText = `${comparison.value} ${unit}`.trim();
      else if (comparison.op === 'ge' && finite(comparison.lower)) expectedText = `≥ ${comparison.lower} ${unit}`.trim();
      else if (comparison.op === 'le' && finite(comparison.upper)) expectedText = `≤ ${comparison.upper} ${unit}`.trim();
      else if (comparison.op === 'range' && finite(comparison.lower) && finite(comparison.upper)) expectedText = `[${comparison.lower}, ${comparison.upper}] ${unit}`.trim();
    }
    let measured = Array.isArray(item.measured) ? item.measured.filter(finite) : [];
    let measuredLabel = kind === 'hole_position' ? '孔轴位置偏差' : '实测';
    const group = record(check?.hole_group);
    if (typeof group.group_id === 'string') {
      const evaluation = record(record(item.details).population_evaluation);
      const assignment = record(evaluation.assignment);
      const indices = assignment[group.group_id];
      const all = Object.values(assignment).flat();
      const count = evaluation.feature_count;
      const complete = Number.isInteger(count) && Number(count) >= 0 && all.length === count
        && new Set(all).size === count && all.every(i => Number.isInteger(i) && Number(i) >= 0 && Number(i) < Number(count));
      if (item.outcome === 'passed' && evaluation.outcome === 'passed' && complete && Array.isArray(indices)
          && (kind === 'hole_count' ? measured.length === 1 && measured[0] === count : measured.length === count)) {
        measured = kind === 'hole_count' ? [indices.length] : indices.map(i => measured[Number(i)]);
        measuredLabel = `本组实测（全范围 ${count} 孔）`;
      } else {
        measuredLabel = '全范围实测（孔组未满足）';
      }
    }
    if (v2 && kind === 'hole_through' && comparison.op === 'eq' && comparison.value === 1) expectedText = '贯通';
    const predicate = ['feature_pattern', 'assembly_predicate', 'cube_shape', 'sphere_shape', 'cylinder_shape', 'square_mouth', 'sealed_cavity'].includes(String(kind));
    if (v2 && predicate && comparison.op === 'eq' && comparison.value === 1) expectedText = '满足';
    if (v2 && kind === 'feature_pattern') {
      const p = record(check?.pattern);
      const names: Record<string, string> = { bore: '孔', projection: '凸起', pocket: '凹腔', blend: '圆角', outer_cylinder: '外圆' };
      const label = p.through === true ? '通孔' : p.through === false ? '盲孔' : names[String(p.feature)];
      const target = [label || '特征'];
      if (finite(p.count)) target.push(`${p.count} 个`);
      if (finite(p.diameter)) target.push(`直径 ${p.diameter} mm`);
      if (finite(p.depth)) target.push(`${p.feature === 'projection' ? '高' : '深'} ${p.depth} mm`);
      if (finite(p.width)) target.push(`宽 ${p.width} mm`);
      if (finite(p.radius)) target.push(`R${p.radius} mm`);
      if (Array.isArray(p.size) && p.size.length === 2 && p.size.every(finite)) target.push(`${p.size.join(' × ')} mm`);
      if (finite(p.pitch_diameter)) target.push(`分度圆直径 ${p.pitch_diameter} mm`);
      if (p.centered) target.push('相对零件居中');
      if (p.on_projection) target.push('与凸台顶面中心同轴');
      if (p.full_span) target.push('延伸至两端');
      if (p.entrance) target.push(p.entrance === '+z' ? '从上方开入' : '从下方开入');
      if (finite(p.total_bores)) target.push(`全件共 ${p.total_bores} 孔`);
      if (finite(p.base_thickness)) target.push(`底厚 ${p.base_thickness} mm`);
      if (p.layout === 'corners') target.push('四角分布');
      if (p.layout === 'x' || p.layout === 'y') target.push(`沿 ${p.layout.toUpperCase()} 排列`);
      if (finite(p.sweep_degrees)) target.push(`${p.sweep_degrees < 0 ? '顺' : '逆'}时针 ${Math.abs(p.sweep_degrees)}°`);
      if (finite(p.spacing)) target.push(`间距 ${p.spacing} mm`);
      if (p.equally_spaced) target.push('均布');
      if (Array.isArray(p.centers) && p.centers.length) target.push('指定中心位置');
      expectedText = target.join('，');
      measuredLabel = '特征核对';
    }
    const measuredText = kind === 'hole_through'
      ? measured.map(v => v === 1 ? '贯通' : v === 0 ? '未贯通' : '未知').join('、')
      : predicate ? measured.map(v => v === 1 ? '满足' : v === 0 ? '未满足' : '未知').join('、')
      : `${measured.join('、')} ${unit}`.trim();
    return {
      id: String(item.check_id ?? ''),
      description: typeof check?.description === 'string' ? check.description : String(item.check_id ?? '未命名检查'),
      expected: expectedText,
      measured: measured.length ? measuredText : '无量测值',
      measuredLabel,
      tolerance: predicate || (v2 ? count : ['hole_through', 'assembly_count'].includes(String(kind))) ? undefined : v2 ? comparison.op === 'eq' && finite(comparison.tolerance_minus) && finite(comparison.tolerance_plus)
        ? `−${comparison.tolerance_minus} / +${comparison.tolerance_plus}` : undefined
        : kind === 'volume' ? check?.tolerance_mm3 : check?.tolerance_mm,
      method: typeof item.method === 'string' ? item.method : '未记录',
      outcome: item.outcome === 'passed' ? '通过' : item.outcome === 'failed' ? '未通过' : '未验证',
    };
  });
}
