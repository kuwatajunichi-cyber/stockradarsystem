import cfg from "./schedule.generated.json" with { type: "json" };
import { runTick } from "./dispatch.js";

export default {
  async scheduled(controller, env) {
    const now = Number(controller.scheduledTime) || Date.now();
    // 完了を待ち、失敗は Cron の実行記録にも残す。
    const result = await runTick({ cfg, env, now });
    if (result.errors.length) throw new Error(`dispatch tick failed: ${result.errors.join("; ")}`);
  },
};
