import { useState } from "react";

import type {
  CreateAgentCredentialRequest,
  PresetProvider,
} from "@/types/agent-credential";
import { parseMultiplier } from "@/utils/multiplier";

/** 空串视为未配置（undefined）；否则必须是正整数，非法返回 null 以标记错误。 */
function parsePositiveIntOrUndefined(text: string): number | undefined | null {
  const trimmed = text.trim();
  if (trimmed === "") return undefined;
  if (!/^\d+$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return Number.isSafeInteger(value) && value > 0 ? value : null;
}

/** 自动压缩窗口：空 = 未配置；否则须在 CLI 认可的 100000–1000000 内。 */
function parseAutocompactWindowOrUndefined(text: string): number | undefined | null {
  const value = parsePositiveIntOrUndefined(text);
  if (value === undefined || value === null) return value;
  return value >= 100_000 && value <= 1_000_000 ? value : null;
}

export interface CredentialForm {
  presetId: string;
  apiKey: string;
  baseUrl: string;
  displayName: string;
  model: string;
  haikuModel: string;
  sonnetModel: string;
  opusModel: string;
  subagentModel: string;
  /** 倍率输入框的原文；合法性见 multiplierInvalid。 */
  multiplierText: string;
  multiplierInvalid: boolean;
  /** 模型上下文窗口输入框原文；空 = 不配置（交给默认）。 */
  contextWindowText: string;
  contextWindowInvalid: boolean;
  /** 自动压缩窗口输入框原文；空 = 回落默认 300k。 */
  autoCompactWindowText: string;
  autoCompactWindowInvalid: boolean;
  setApiKey: (v: string) => void;
  setBaseUrl: (v: string) => void;
  setDisplayName: (v: string) => void;
  setModel: (v: string) => void;
  setHaikuModel: (v: string) => void;
  setSonnetModel: (v: string) => void;
  setOpusModel: (v: string) => void;
  setSubagentModel: (v: string) => void;
  setMultiplierText: (v: string) => void;
  setContextWindowText: (v: string) => void;
  setAutoCompactWindowText: (v: string) => void;
  /** 切预设：清空 model 字段；预设带 base_url+display_name 覆盖；自定义则清空。 */
  setPreset: (id: string) => void;
  /** 与 initial 比对，判断是否有可保存的变更（apiKey 任意非空即视为脏）。 */
  isDirty: (initial: Partial<CreateAgentCredentialRequest> | undefined) => boolean;
  /** 拼装提交 payload。 */
  buildRequest: () => CreateAgentCredentialRequest;
}

export function useCredentialForm(
  initial: Partial<CreateAgentCredentialRequest> | undefined,
  customSentinelId: string,
  presets: PresetProvider[],
): CredentialForm {
  const [presetId, setPresetId] = useState(initial?.preset_id ?? customSentinelId);
  const [apiKey, setApiKey] = useState(initial?.api_key ?? "");
  const [baseUrl, setBaseUrl] = useState(initial?.base_url ?? "");
  const [displayName, setDisplayName] = useState(initial?.display_name ?? "");
  const [model, setModel] = useState(initial?.model ?? "");
  const [haikuModel, setHaikuModel] = useState(initial?.haiku_model ?? "");
  const [sonnetModel, setSonnetModel] = useState(initial?.sonnet_model ?? "");
  const [opusModel, setOpusModel] = useState(initial?.opus_model ?? "");
  const [subagentModel, setSubagentModel] = useState(initial?.subagent_model ?? "");
  const [multiplierText, setMultiplierText] = useState(String(initial?.multiplier ?? 1));
  const [contextWindowText, setContextWindowText] = useState(
    initial?.context_window != null ? String(initial.context_window) : "",
  );
  const [autoCompactWindowText, setAutoCompactWindowText] = useState(
    initial?.auto_compact_window != null ? String(initial.auto_compact_window) : "",
  );
  const multiplier = parseMultiplier(multiplierText);
  const contextWindow = parsePositiveIntOrUndefined(contextWindowText);
  const autoCompactWindow = parseAutocompactWindowOrUndefined(autoCompactWindowText);

  const setPreset = (id: string) => {
    if (id === presetId) return;
    setPresetId(id);
    setModel("");
    setHaikuModel("");
    setSonnetModel("");
    setOpusModel("");
    setSubagentModel("");
    if (id === customSentinelId) {
      setBaseUrl("");
      setDisplayName("");
    } else {
      const next = presets.find((p) => p.id === id);
      setBaseUrl(next?.messages_url ?? "");
      setDisplayName(next?.display_name ?? "");
    }
  };

  const isDirty = (init: Partial<CreateAgentCredentialRequest> | undefined): boolean =>
    apiKey.trim() !== "" ||
    displayName !== (init?.display_name ?? "") ||
    baseUrl !== (init?.base_url ?? "") ||
    model !== (init?.model ?? "") ||
    haikuModel !== (init?.haiku_model ?? "") ||
    sonnetModel !== (init?.sonnet_model ?? "") ||
    opusModel !== (init?.opus_model ?? "") ||
    subagentModel !== (init?.subagent_model ?? "") ||
    contextWindow !== (init?.context_window ?? undefined) ||
    autoCompactWindow !== (init?.auto_compact_window ?? undefined) ||
    multiplier !== (init?.multiplier ?? 1);

  const buildRequest = (): CreateAgentCredentialRequest => ({
    preset_id: presetId,
    api_key: apiKey,
    display_name: displayName || undefined,
    base_url: baseUrl || undefined,
    model: model || undefined,
    haiku_model: haikuModel || undefined,
    sonnet_model: sonnetModel || undefined,
    opus_model: opusModel || undefined,
    subagent_model: subagentModel || undefined,
    context_window: contextWindow ?? undefined,
    auto_compact_window: autoCompactWindow ?? undefined,
    multiplier,
  });

  return {
    presetId,
    apiKey,
    baseUrl,
    displayName,
    model,
    haikuModel,
    sonnetModel,
    opusModel,
    subagentModel,
    multiplierText,
    multiplierInvalid: multiplier === undefined,
    contextWindowText,
    contextWindowInvalid: contextWindow === null,
    autoCompactWindowText,
    autoCompactWindowInvalid: autoCompactWindow === null,
    setApiKey,
    setBaseUrl,
    setDisplayName,
    setModel,
    setHaikuModel,
    setSonnetModel,
    setOpusModel,
    setSubagentModel,
    setMultiplierText,
    setContextWindowText,
    setAutoCompactWindowText,
    setPreset,
    isDirty,
    buildRequest,
  };
}
