// 読み込みの状態機械: idle → loading → ready | error
// 確定済みスナップショットは成功時にだけ入れ替え、最新の要求の結果だけを採用する。
import { ApiError } from "./api.js";

/**
 * fetchFn({asOf, bench}, {signal, isCurrent}) -> {bundle, version, committedAt}
 * prepare(bundle) -> 表示用データ
 * onChange(state, event) event: start | commit | fail | cancel
 */
export function createLoader({ fetchFn, prepare = (b) => b, onChange = () => {} }) {
  let seq = 0;
  let ctl = null;
  let state = Object.freeze({ status: "idle", snapshot: null, pending: null, failed: null, error: null });

  const set = (patch, event) => {
    state = Object.freeze({ ...state, ...patch });
    onChange(state, event);
  };

  /** @returns {Promise<"committed"|"failed"|"superseded">} */
  async function load({ asOf, bench }) {
    const mine = ++seq;
    if (ctl) ctl.abort();
    ctl = new AbortController();
    const target = Object.freeze({ asOf, bench });
    const isCurrent = () => mine === seq;
    set({ status: "loading", pending: target, failed: null, error: null }, "start");
    let snapshot;
    try {
      const got = await fetchFn(target, { signal: ctl.signal, isCurrent });
      if (!isCurrent()) return "superseded";
      if (!got.bundle || got.bundle.as_of !== asOf || got.bundle.benchmark !== bench) {
        throw new ApiError("temporary", { reason: "snapshot_mismatch" });
      }
      snapshot = Object.freeze({
        asOf, bench, version: got.version, committedAt: got.committedAt || null, data: prepare(got.bundle),
      });
    } catch (error) {
      if (!isCurrent()) return "superseded";
      ctl = null;
      set({ status: "error", pending: null, failed: target, error }, "fail");
      return "failed";
    }
    ctl = null;
    set({ status: "ready", snapshot, pending: null }, "commit");
    return "committed";
  }

  return {
    load,
    retry: () => (state.failed ? load(state.failed) : Promise.resolve("superseded")),
    cancel() {
      seq++;
      if (ctl) ctl.abort();
      ctl = null;
      if (state.status === "loading") set({ status: state.snapshot ? "ready" : "idle", pending: null }, "cancel");
    },
    get state() { return state; },
  };
}
