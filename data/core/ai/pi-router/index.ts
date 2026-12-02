import { readFileSync } from "node:fs";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

// Loaded once: /reload registers newly created presets without changing existing sessions.
export default function (pi: ExtensionAPI) {
  const root = resolve(dirname(fileURLToPath(import.meta.url)), "../../../..");
  const path = resolve(process.env.SPACE_DATA || resolve(root, "space-data"), "settings.json");
  let presets: any[];
  try {
    const settings = JSON.parse(readFileSync(path, "utf8"));
    presets = Array.isArray(settings.router_presets) ? settings.router_presets : [];
  } catch (error: any) {
    if (error?.code !== "ENOENT") console.error(`Model router: cannot read ${path}: ${error}`);
    return;
  }
  for (const preset of presets) {
    if (!preset || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(preset.id || "") ||
        !preset.thinker?.model || !preset.doer?.model) continue;
    pi.registerVirtualModel({
      provider: "space-router", id: preset.id, name: preset.name,
      thinkingLevels: ["low", "high"],
      route(request, ctx) {
        const target = request.thinkingLevel === "high" ? preset.thinker : preset.doer;
        const split = target.model.indexOf("/");
        if (split < 1) throw new Error(`Invalid model: ${target.model}`);
        const model = ctx.modelRegistry.find(target.model.slice(0, split), target.model.slice(split + 1));
        if (!model) throw new Error(`Model ${target.model} is not in the pi catalog`);
        return { model, thinkingLevel: target.level };
      },
    });
  }
}
