// Web バンドルの物理表現の復号。正本は src/stockradar/core/bundle_codec.py。
export const ENCODING = "columnar_v1";

function undelta(values, div) {
  let cur = 0;
  return values.map((v) => {
    if (v === null) return null;
    cur += v;
    return cur / div;
  });
}

export function decodeBundle(obj) {
  if (!obj || obj.encoding === undefined) return obj;
  if (obj.encoding !== ENCODING || obj.dec !== 6) {
    throw new Error(`unsupported bundle encoding: ${obj.encoding}`);
  }
  const div = 10 ** obj.dec;
  const codes = obj.rows.code;
  const derived = new Set(obj.derived);
  const metrics = Object.keys(obj.series);
  const series = {};
  const rows = codes.map((code, i) => {
    const s = {};
    for (const m of metrics) s[m] = undelta(obj.series[m][i], div);
    series[code] = s;
    const row = {};
    for (const k of obj.keys) {
      if (derived.has(k)) row[k] = s[k][s[k].length - 1];
      else if (Object.hasOwn(obj.templates, k)) {
        const col = obj.rows[k];
        const v = Object.hasOwn(col, String(i)) ? col[String(i)] : obj.templates[k];
        row[k] = v === null ? null : v.split("{code}").join(code);
      } else row[k] = obj.rows[k][i];
    }
    return row;
  });
  return { ...obj.head, rows, series };
}
