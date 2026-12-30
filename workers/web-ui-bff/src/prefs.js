import { InvalidOpError, LIMITS, applyOps, bagBytes, isObject, mergeLegacyPatch, normalizeBag, validateOps } from "../../shared/prefs-ops.js";
import { REASON_UPGRADE, isUuid } from "../../shared/protocol.js";
import { BffError, badRequest, upstreamError } from "./errors.js";

export const MAX_CONFLICT_RETRIES = 3;

function checkState(s, dep) {
  if (!Number.isSafeInteger(s.revision) || s.revision < 0 || !isObject(s.bag)) {
    throw upstreamError(dep, "upstream_invalid", 200);
  }
  return s;
}

export async function readPrefs(sb, uid, batchId = null) {
  const s = checkState(await sb.rpc("prefs_read", "get_user_preferences", { p_user_id: uid, p_op_batch_id: batchId }), "prefs_read");
  if (s.replay) checkState(s.replay, "prefs_read");
  return s;
}

export function publicPrefs(s) {
  return {
    schema_version: s.schema_version || 1,
    revision: s.revision,
    bag: normalizeBag(s.bag),
    legacy_notice: s.legacy_notice || null,
  };
}

function applied(r) {
  checkState(r, "prefs_write");
  return {
    schema_version: r.schema_version || 1,
    revision: r.revision,
    bag: normalizeBag(r.bag),
    dropped: Array.isArray(r.dropped) ? r.dropped : [],
    replayed: r.replayed === true,
  };
}

const tooLarge = () => new BffError(413, "prefs_too_large", { reason: "prefs_too_large" });

/** 読み込み → 適用 → CAS。競合時は最大 3 回やり直す。 */
async function commitLoop(sb, uid, batchId, writer, build) {
  let state = await readPrefs(sb, uid, batchId);
  if (state.replay && state.replay.status === "applied") return applied(state.replay);
  for (let attempt = 0; attempt <= MAX_CONFLICT_RETRIES; attempt++) {
    const { bag, dropped } = build(state.bag);
    if (bagBytes(bag) > LIMITS.bagBytes) throw tooLarge();
    const r = await sb.rpc("prefs_write", "commit_user_preferences", {
      p_user_id: uid,
      p_expected_revision: state.revision,
      p_op_batch_id: batchId,
      p_new_bag: bag,
      p_writer: writer,
      p_dropped: dropped,
    });
    switch (r.status) {
      case "applied":
        return applied(r);
      case "conflict":
        state = checkState(r, "prefs_write");
        continue;
      case "client_upgrade_required":
        throw new BffError(428, REASON_UPGRADE, { reason: REASON_UPGRADE, copy: "upgrade" });
      case "too_large":
        throw tooLarge();
      case "invalid":
        throw badRequest(typeof r.reason === "string" ? r.reason : "prefs_invalid");
      default:
        throw upstreamError("prefs_write", "upstream_invalid", 200);
    }
  }
  throw new BffError(409, "prefs_conflict", { reason: "prefs_conflict" });
}

export function commitOps(sb, uid, body) {
  if (!isUuid(body.op_batch_id)) throw badRequest("op_batch_id_invalid");
  if (!Number.isSafeInteger(body.base_revision) || body.base_revision < 0) throw badRequest("base_revision_invalid");
  try {
    validateOps(body.ops);
  } catch (err) {
    if (err instanceof InvalidOpError) throw new BffError(400, "bad_request", { reason: err.reason, extra: { index: err.index } });
    throw err;
  }
  return commitLoop(sb, uid, body.op_batch_id, "ops", (bag) => applyOps(bag, body.ops));
}

export function commitLegacy(sb, uid, body, batchId) {
  const patch = body.bag;
  if (!isObject(patch)) throw badRequest("bag_invalid");
  const blob = JSON.stringify(patch);
  if (blob.toLowerCase().includes("signed_url") || blob.includes("object_key")) {
    throw new BffError(403, "prefs_forbidden_field");
  }
  if (bagBytes(patch) > LIMITS.bagBytes) throw tooLarge();
  if (patch.favorites !== undefined) {
    const fav = patch.favorites;
    if (!isObject(fav)) throw badRequest("favorites_invalid");
    if (!Array.isArray(fav.lists) || fav.lists.length === 0) throw badRequest("favorites_lists_empty");
  }
  return commitLoop(sb, uid, batchId, "legacy", (bag) => ({ bag: mergeLegacyPatch(bag, patch), dropped: [] }));
}

export async function ackNotice(sb, uid, body) {
  if (!Number.isSafeInteger(body.id) || body.id < 1) throw badRequest("notice_id_invalid");
  const r = await sb.rpc("prefs_write", "ack_user_preferences_notice", { p_user_id: uid, p_notice_id: body.id });
  return { acknowledged: Number(r.acknowledged) || 0 };
}
