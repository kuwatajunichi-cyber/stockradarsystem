// 列の選択。利用者の選択（choice）を保存し、その日に無い列は表示時に隠すだけにする。

const uniq = (a) => [...new Set(a)];

/** 保存値から選択を作る。未保存なら choice.keys は null（既定に従う）。 */
export function columnChoice(display) {
  const d = display || {};
  const keys = Array.isArray(d.visibleKeys) && d.visibleKeys.length ? d.visibleKeys.slice() : null;
  const known = Array.isArray(d.defaultKeysSnapshot) ? d.defaultKeysSnapshot.slice() : [];
  return { keys, known };
}

/** 選択後に新しく既定になった列を加えた選択。 */
export function effectiveChoice(choice, defaults) {
  if (!choice.keys) return defaults.slice();
  return uniq([...choice.keys, ...defaults.filter((k) => !choice.known.includes(k))]);
}

export function visibleColumns(choice, defaults, available) {
  if (!choice.keys) return defaults.slice();
  return effectiveChoice(choice, defaults).filter(available);
}

export function toggleColumn(choice, defaults, key, on) {
  const cur = effectiveChoice(choice, defaults);
  const keys = on ? uniq([...cur, key]) : cur.filter((k) => k !== key);
  return { keys, known: uniq([...choice.known, ...defaults]) };
}
