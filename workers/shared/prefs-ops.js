// 利用者設定の操作を適用する純粋関数。画面と BFF が同じ実装を使う。
// 上限は supabase/migrations/045_user_preferences_cas.sql と一致させる。

export const LIMITS = Object.freeze({
  lists: 12,
  name: 20,
  codesPerList: 500,
  memberships: 1500,
  bagBytes: 65536,
  opsPerBatch: 100,
  history: 200,
});

export const DEFAULT_LIST_ID = "lst_default";
export const FILTER_NONE = "__none__";
const HUES = 6;
const FILTER_OPS = new Set(["contains", "isnull", "notnull", "eq", "gt", "gte", "lt", "lte", "between"]);

export class InvalidOpError extends Error {
  constructor(reason, index = null) {
    super(reason);
    this.name = "InvalidOpError";
    this.reason = reason;
    this.index = index;
  }
}

export function isObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function clone(v) {
  return v === undefined ? undefined : JSON.parse(JSON.stringify(v));
}

export function isListId(v) {
  return typeof v === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(v) && v !== FILTER_NONE;
}

export function isCode(v) {
  return typeof v === "string" && /^[0-9A-Za-z]{4,16}$/.test(v) && v !== "0000";
}

// DB の char_length と同じくコードポイントで数える。
function chars(s) {
  return Array.from(s);
}

export function cleanName(v) {
  if (typeof v !== "string") return "";
  // NUL と対にならないサロゲートは jsonb に入らない。
  const safe = v.replace(/\u0000/g, "").replace(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g, "");
  return chars(safe.trim()).slice(0, LIMITS.name).join("").trim();
}

function validName(v) {
  return typeof v === "string" && v.trim() !== "" && chars(v).length <= LIMITS.name && cleanName(v) !== "" &&
    !v.includes("\u0000");
}

function legacyCode(v) {
  if (typeof v !== "string" && typeof v !== "number") return null;
  const code = String(v).padStart(4, "0");
  return isCode(code) ? code : null;
}

function legacyCodes(arr, budget) {
  const out = [];
  const seen = new Set();
  for (const item of Array.isArray(arr) ? arr : []) {
    const code = legacyCode(item);
    if (!code || seen.has(code)) continue;
    if (out.length >= LIMITS.codesPerList || out.length >= budget) break;
    seen.add(code);
    out.push(code);
  }
  return out;
}

export function unionCodes(lists) {
  const all = new Set();
  for (const l of lists) for (const c of l.codes) all.add(c);
  return [...all].sort();
}

function memberships(lists) {
  return lists.reduce((n, l) => n + l.codes.length, 0);
}

/** 保存済みの内容を不変条件を満たす形にそろえる。未知のキーは残す。 */
export function normalizeBag(bag) {
  const out = isObject(bag) ? clone(bag) : {};
  const fav = isObject(out.favorites) ? out.favorites : {};
  const lists = [];
  const seen = new Set();
  let budget = LIMITS.memberships;
  (Array.isArray(fav.lists) ? fav.lists : []).forEach((raw, index) => {
    if (!isObject(raw) || lists.length >= LIMITS.lists) return;
    let id = typeof raw.id === "string" ? raw.id.trim() : "";
    if (!isListId(id) || seen.has(id)) {
      let n = index + 1;
      do id = "lst_" + String(n++).padStart(2, "0"); while (seen.has(id));
    }
    seen.add(id);
    const hue = Number(raw.hue);
    const codes = legacyCodes(raw.codes, budget);
    budget -= codes.length;
    lists.push({
      ...raw,
      id,
      name: cleanName(raw.name == null ? "" : String(raw.name)) || "リスト" + (lists.length + 1),
      hue: Number.isInteger(hue) && hue >= 0 && hue < HUES ? hue : lists.length % HUES,
      codes,
    });
  });
  if (!lists.length) {
    lists.push({ id: DEFAULT_LIST_ID, name: "お気入り", hue: 0, codes: legacyCodes(fav.codes, budget) });
  }
  out.favorites = { ...fav, lists, codes: unionCodes(lists) };
  if (out.display !== undefined && !isObject(out.display)) out.display = {};
  return out;
}

function isKey(v) {
  return typeof v === "string" && /^[A-Za-z0-9_.-]{1,80}$/.test(v) && v !== "__proto__";
}

function isKeyList(v) {
  return Array.isArray(v) && v.length <= 300 && v.every(isKey);
}

function onlyKeys(v, keys) {
  return isObject(v) && Object.keys(v).every((k) => keys.includes(k)) && keys.every((k) => k in v);
}

const isNum = (v) => v === null || v === undefined || (typeof v === "number" && Number.isFinite(v));

function validColFilters(v) {
  if (!isObject(v) || Object.keys(v).length > 100) return false;
  return Object.entries(v).every(([k, f]) =>
    isKey(k) && isObject(f) && FILTER_OPS.has(f.op) &&
    Object.keys(f).every((x) => ["op", "a", "b", "q"].includes(x)) &&
    isNum(f.a) && isNum(f.b) &&
    (f.q === undefined || (typeof f.q === "string" && f.q.length <= 200 && !f.q.includes("\u0000"))));
}

const SETTERS = {
  bench: {
    ok: (v) => v === "topix" || v === "nikkei",
    apply: (bag, v) => { bag.display.bench = v; },
  },
  excludeAllRsNeg: {
    ok: (v) => typeof v === "boolean",
    apply: (bag, v) => { bag.display.excludeAllRsNeg = v; },
  },
  sort: {
    ok: (v) => onlyKeys(v, ["sortKey", "sortDir"]) && (v.sortKey === null || isKey(v.sortKey)) &&
      (v.sortDir === "asc" || v.sortDir === "desc"),
    apply: (bag, v) => { bag.display.sortKey = v.sortKey; bag.display.sortDir = v.sortDir; },
  },
  columns: {
    ok: (v) => onlyKeys(v, ["visibleKeys", "defaultKeysSnapshot"]) && isKeyList(v.visibleKeys) &&
      isKeyList(v.defaultKeysSnapshot),
    apply: (bag, v) => {
      bag.display.visibleKeys = [...v.visibleKeys];
      bag.display.defaultKeysSnapshot = [...v.defaultKeysSnapshot];
    },
  },
  favFilter: {
    ok: (v) => onlyKeys(v, ["filter_ids", "include_blank", "favOnly"]) &&
      Array.isArray(v.filter_ids) && v.filter_ids.length <= LIMITS.lists &&
      v.filter_ids.every((id) => id === FILTER_NONE || isListId(id)) &&
      typeof v.include_blank === "boolean" && typeof v.favOnly === "boolean",
    apply: (bag, v) => {
      const known = new Set(bag.favorites.lists.map((l) => l.id));
      bag.favorites.filter_ids = v.filter_ids.filter((id) => id === FILTER_NONE || known.has(id));
      bag.favorites.include_blank = v.include_blank;
      bag.display.favOnly = v.favOnly;
    },
  },
  colFilters: {
    ok: validColFilters,
    apply: (bag, v) => { bag.display.colFilters = clone(v); },
  },
  tabSettings: {
    ok: (v) => isObject(v) && Object.keys(v).length <= 30 &&
      Object.entries(v).every(([k, b]) => isKey(k) && typeof b === "boolean"),
    apply: (bag, v) => {
      bag.display.tabSettings = { ...(isObject(bag.display.tabSettings) ? bag.display.tabSettings : {}), ...v };
    },
  },
};

export const SET_KEYS = Object.freeze(Object.keys(SETTERS));

const VALIDATORS = {
  "fav.add": (o) => isListId(o.list_id) && isCode(o.code),
  "fav.remove": (o) => isListId(o.list_id) && isCode(o.code),
  "list.create": (o) => isListId(o.list_id) && validName(o.name) &&
    Number.isInteger(o.hue) && o.hue >= 0 && o.hue < HUES &&
    (o.codes === undefined || (Array.isArray(o.codes) && o.codes.length <= LIMITS.codesPerList && o.codes.every(isCode))),
  "list.rename": (o) => isListId(o.list_id) && validName(o.name),
  "list.delete": (o) => isListId(o.list_id),
  "list.reorder": (o) => Array.isArray(o.ids) && o.ids.length <= LIMITS.lists && o.ids.every(isListId) &&
    new Set(o.ids).size === o.ids.length,
  set: (o) => typeof o.key === "string" && Object.hasOwn(SETTERS, o.key) && SETTERS[o.key].ok(o.value),
};

export function isValidOp(op) {
  return isObject(op) && typeof op.op === "string" && Object.hasOwn(VALIDATORS, op.op) && VALIDATORS[op.op](op);
}

export function validateOps(ops) {
  if (!Array.isArray(ops) || ops.length === 0 || ops.length > LIMITS.opsPerBatch) {
    throw new InvalidOpError("ops_invalid");
  }
  ops.forEach((op, i) => {
    if (!isValidOp(op)) throw new InvalidOpError("op_invalid", i);
  });
}

// 適用できなければ破棄理由を返す。
function applyOne(bag, op) {
  const fav = bag.favorites;
  const lists = fav.lists;
  const list = lists.find((l) => l.id === op.list_id);
  switch (op.op) {
    case "fav.add":
      if (!list) return "list_missing";
      if (list.codes.includes(op.code)) return null;
      if (list.codes.length >= LIMITS.codesPerList) return "too_many_codes";
      if (memberships(lists) >= LIMITS.memberships) return "too_many_memberships";
      list.codes.push(op.code);
      list.codes.sort();
      return null;
    case "fav.remove":
      if (!list) return "list_missing";
      list.codes = list.codes.filter((c) => c !== op.code);
      return null;
    case "list.create": {
      if (list) return null;
      if (lists.length >= LIMITS.lists) return "too_many_lists";
      const codes = [...new Set(op.codes || [])].sort();
      if (memberships(lists) + codes.length > LIMITS.memberships) return "too_many_memberships";
      lists.push({ id: op.list_id, name: cleanName(op.name), hue: op.hue, codes });
      return null;
    }
    case "list.rename":
      if (!list) return "list_missing";
      list.name = cleanName(op.name);
      return null;
    case "list.delete":
      if (!list) return null;
      if (lists.length <= 1) return "last_list";
      fav.lists = lists.filter((l) => l.id !== op.list_id);
      if (Array.isArray(fav.filter_ids)) fav.filter_ids = fav.filter_ids.filter((id) => id !== op.list_id);
      return null;
    case "list.reorder": {
      // 他のタブで増えたリストは元の順のまま末尾に置く。
      const head = op.ids.map((id) => lists.find((l) => l.id === id)).filter(Boolean);
      fav.lists = [...head, ...lists.filter((l) => !op.ids.includes(l.id))];
      return null;
    }
    case "set":
      if (!isObject(bag.display)) bag.display = {};
      SETTERS[op.key].apply(bag, op.value);
      return null;
    default:
      throw new InvalidOpError("op_invalid");
  }
}

/**
 * 操作列を適用する。入力は変更しない。
 * 形式不正は InvalidOpError。状態の都合で適用できない操作は dropped に入れる。
 * @returns {{bag: object, dropped: {index: number, op: string, reason: string}[]}}
 */
export function applyOps(bag, ops) {
  validateOps(ops);
  const next = normalizeBag(bag);
  const dropped = [];
  ops.forEach((op, index) => {
    const reason = applyOne(next, op);
    if (reason) dropped.push({ index, op: op.op, reason });
  });
  next.favorites.codes = unionCodes(next.favorites.lists);
  return { bag: next, dropped };
}

/** 旧 PATCH の名前空間単位の併合。 */
export function mergeLegacyPatch(current, patch) {
  const merged = isObject(current) ? clone(current) : {};
  for (const [ns, value] of Object.entries(patch)) {
    if (ns === "__proto__" || ns === "constructor" || ns === "prototype") continue;
    merged[ns] = isObject(value) && isObject(merged[ns]) ? { ...merged[ns], ...clone(value) } : clone(value);
  }
  return normalizeBag(merged);
}

export function bagBytes(bag) {
  return new TextEncoder().encode(JSON.stringify(bag)).length;
}
