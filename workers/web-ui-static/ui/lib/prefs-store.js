// 設定ストア: unloaded → loading → ready | error
// 表示は「確定済みの内容 + 送信中 + 未送信」。送信は 1 件ずつで、再送は同じ op_batch_id を使う。
import { LIMITS, applyOps, isObject, isValidOp, normalizeBag } from "../../../shared/prefs-ops.js";
import { ApiError, errorKind } from "./api.js";

export const RETRY_DELAYS_MS = [1000, 3000, 10000, 30000];

function overlay(bag, ops) {
  let out = bag;
  for (let i = 0; i < ops.length; i += LIMITS.opsPerBatch) out = applyOps(out, ops.slice(i, i + LIMITS.opsPerBatch)).bag;
  return out;
}

function checked(r) {
  if (!r || !Number.isSafeInteger(r.revision) || !isObject(r.bag)) throw new ApiError("temporary", { reason: "bad_response" });
  return r;
}

/**
 * onChange(view, source): source は "remote"（他の変更や破棄を反映したとき）
 * onStatus({ saving, unsaved, error })
 */
export function createPrefsStore({
  api, onChange = () => {}, onStatus = () => {}, onDropped = () => {}, onNotice = () => {}, onFatal = () => {},
  debounceMs = 400, newId = () => crypto.randomUUID(),
  setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (t) => clearTimeout(t),
}) {
  let status = "unloaded";
  let confirmed = null;
  let revision = 0;
  let view = null;
  let queue = [];
  let inflight = null;
  let sending = null;
  let timer = null;
  let failures = 0;
  let error = null;
  let notice = null;
  let stopped = false;

  const pendingOps = () => [...(inflight ? inflight.ops : []), ...queue];
  const emitStatus = () => onStatus({ saving: !!sending, unsaved: pendingOps().length > 0, error });

  function rebase() {
    const next = overlay(confirmed, pendingOps());
    const changed = JSON.stringify(next) !== JSON.stringify(view);
    view = next;
    if (changed) onChange(view, "remote");
  }

  function adopt(r) {
    if (r.revision >= revision) {
      revision = r.revision;
      confirmed = normalizeBag(r.bag);
    }
  }

  function setNotice(n) {
    const next = n && n.id ? n : null;
    if ((next && next.id) === (notice && notice.id)) return;
    notice = next;
    onNotice(notice);
  }

  function schedule(ms) {
    if (stopped) return;
    if (timer) clearTimer(timer);
    timer = setTimer(() => { timer = null; flush(); }, ms);
  }

  async function sendOne() {
    if (!inflight) {
      if (!queue.length) return true;
      inflight = { op_batch_id: newId(), base_revision: revision, ops: queue.splice(0, LIMITS.opsPerBatch) };
    }
    try {
      let r = checked(await api.postOps(inflight));
      const dropped = r.dropped || [];
      // 再送の応答は当時の結果なので、最新を取り直す。
      if (r.replayed) r = checked(await api.getPrefs());
      if (stopped) return false;
      inflight = null;
      failures = 0;
      error = null;
      adopt(r);
      rebase();
      if (dropped.length) onDropped(dropped);
      return true;
    } catch (err) {
      if (stopped) return false;
      const kind = errorKind(err);
      if (kind === "rejected") {
        // 再送しても通らない操作は破棄して知らせる。
        const ops = inflight.ops;
        inflight = null;
        failures = 0;
        error = null;
        rebase();
        onDropped(ops.map((o, index) => ({ index, op: o.op, reason: err.reason || "rejected" })));
        return true;
      }
      error = err;
      if (kind === "temporary") {
        schedule(RETRY_DELAYS_MS[Math.min(failures, RETRY_DELAYS_MS.length - 1)]);
        failures++;
      } else {
        onFatal(err);
      }
      return false;
    }
  }

  function flush() {
    if (status !== "ready" || stopped) return Promise.resolve(false);
    if (sending) return sending;
    if (timer) { clearTimer(timer); timer = null; }
    sending = (async () => {
      await null;
      let ok = true;
      while (ok && !stopped && (inflight || queue.length)) ok = await sendOne();
      sending = null;
      if (!stopped) emitStatus();
      return ok;
    })();
    emitStatus();
    return sending;
  }

  return {
    async load() {
      status = "loading";
      try {
        const r = checked(await api.getPrefs());
        confirmed = normalizeBag(r.bag);
        revision = r.revision;
        view = confirmed;
        status = "ready";
        setNotice(r.legacy_notice);
        return view;
      } catch (err) {
        status = "error";
        throw err;
      }
    },
    /** 操作を受け付ける。ready 以外では false。 */
    dispatch(...ops) {
      if (status !== "ready" || stopped) return false;
      const valid = ops.filter(isValidOp);
      if (valid.length < ops.length) onDropped([{ index: 0, op: "invalid", reason: "op_invalid" }]);
      if (!valid.length) return false;
      const copy = JSON.parse(JSON.stringify(valid));
      for (const op of copy) {
        // 未送信の同じキーへの set はまとめる。
        if (op.op === "set") queue = queue.filter((q) => !(q.op === "set" && q.key === op.key));
        queue.push(op);
      }
      view = overlay(confirmed, pendingOps());
      if (!sending && !error) schedule(debounceMs);
      return true;
    },
    flush,
    /** タブ復帰時などに版を確かめる。 */
    async refresh() {
      if (status !== "ready" || stopped) return;
      if (error && errorKind(error) === "temporary") await flush();
      try {
        const r = checked(await api.getPrefs());
        if (stopped) return;
        setNotice(r.legacy_notice);
        if (r.revision > revision) {
          adopt(r);
          rebase();
        }
      } catch (err) {
        if (!stopped && errorKind(err) !== "temporary") onFatal(err);
      }
    },
    async ackNotice() {
      if (!notice) return;
      const id = notice.id;
      await api.ackNotice(id);
      if (notice && notice.id === id) setNotice(null);
    },
    stop() {
      stopped = true;
      if (timer) clearTimer(timer);
      timer = null;
    },
    get status() { return status; },
    get view() { return view; },
    get revision() { return revision; },
    get unsaved() { return pendingOps().length > 0; },
  };
}
