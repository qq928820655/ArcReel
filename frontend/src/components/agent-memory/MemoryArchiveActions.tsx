import { useRef, useState, type ChangeEvent } from "react";
import { Download, Loader2, Upload } from "lucide-react";
import { useTranslation } from "react-i18next";

import { API } from "@/api";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { useAppStore } from "@/stores/app-store";
import type { MemoryImportConflictPolicy } from "@/types/agent-memory";
import { errMsg } from "@/utils/async";
import { downloadBlob } from "@/utils/download";

/**
 * 用户记忆的导出 / 导入操作：导出把全部记忆打包成 ZIP 下载；导入选 ZIP 后先选同名文件处理方式，
 * 再调接口，按返回的落点提示写入了多少、跳过多少、重命名多少。只在用户记忆页渲染——
 * 项目记忆随项目归档走，不需要单独入口。
 */
export function MemoryArchiveActions({ onImported }: { onImported: () => void }) {
  const { t } = useTranslation(["dashboard", "common"]);
  const inputRef = useRef<HTMLInputElement>(null);
  const [exporting, setExporting] = useState(false);
  const [pending, setPending] = useState<File | null>(null);
  const [policy, setPolicy] = useState<MemoryImportConflictPolicy>("rename");
  const [importing, setImporting] = useState(false);

  const handleExport = async () => {
    setExporting(true);
    try {
      const blob = await API.exportAgentMemory();
      downloadBlob(blob, `agent-memory-${new Date().toISOString().slice(0, 10)}.zip`);
    } catch (err) {
      useAppStore.getState().pushToast(errMsg(err), "error");
    } finally {
      setExporting(false);
    }
  };

  const handlePick = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0] ?? null;
    event.target.value = "";
    if (file) setPending(file);
  };

  const handleImport = async () => {
    if (!pending) return;
    setImporting(true);
    try {
      const result = await API.importAgentMemory(pending, policy);
      const total = result.written.length + result.skipped.length;
      if (total === 0) {
        useAppStore.getState().pushToast(t("dashboard:agent_memory_import_empty"), "info");
      } else {
        let text = t("dashboard:agent_memory_import_succeeded", { written: result.written.length });
        if (result.skipped.length > 0) {
          text += t("dashboard:agent_memory_import_summary_skipped", { count: result.skipped.length });
        }
        if (result.renamed.length > 0) {
          text += t("dashboard:agent_memory_import_summary_renamed", { count: result.renamed.length });
        }
        useAppStore.getState().pushToast(text, "info");
      }
      setPending(null);
      onImported();
    } catch (err) {
      useAppStore.getState().pushToast(errMsg(err), "error");
    } finally {
      setImporting(false);
    }
  };

  const conflictOptions: { value: MemoryImportConflictPolicy; label: string }[] = [
    { value: "rename", label: t("dashboard:agent_memory_import_conflict_rename") },
    { value: "skip", label: t("dashboard:agent_memory_import_conflict_skip") },
    { value: "overwrite", label: t("dashboard:agent_memory_import_conflict_overwrite") },
  ];

  return (
    <div className="flex items-center gap-2">
      <Button
        variant="outline"
        size="sm"
        onClick={() => void handleExport()}
        disabled={exporting}
        title={t("dashboard:agent_memory_export_hint")}
      >
        {exporting ? <Loader2 aria-hidden className="animate-spin" data-icon="inline-start" /> : <Download aria-hidden data-icon="inline-start" />}
        {t("dashboard:agent_memory_export")}
      </Button>
      <Button variant="outline" size="sm" onClick={() => inputRef.current?.click()} disabled={importing}>
        <Upload aria-hidden data-icon="inline-start" />
        {t("dashboard:agent_memory_import")}
      </Button>
      <input
        ref={inputRef}
        type="file"
        accept=".zip,application/zip"
        className="hidden"
        aria-hidden
        tabIndex={-1}
        onChange={handlePick}
      />

      <Dialog
        open={pending !== null}
        onOpenChange={(next) => {
          if (!next && !importing) setPending(null);
        }}
      >
        <DialogContent size="sm">
          <DialogHeader>
            <DialogTitle>{t("dashboard:agent_memory_import_title")}</DialogTitle>
            <DialogDescription>{t("dashboard:agent_memory_import_description")}</DialogDescription>
          </DialogHeader>
          <DialogBody>
            <RadioGroup
              aria-label={t("dashboard:agent_memory_import_conflict_label")}
              value={policy}
              onValueChange={(next) => setPolicy(next as MemoryImportConflictPolicy)}
            >
              {conflictOptions.map((option) => (
                <label
                  key={option.value}
                  className="flex cursor-pointer items-center gap-3 rounded-lg border px-3 py-2.5 transition-colors duration-fast hover:bg-muted/50 has-data-checked:border-primary"
                >
                  <RadioGroupItem value={option.value} />
                  <span className="text-sm">{option.label}</span>
                </label>
              ))}
            </RadioGroup>
          </DialogBody>
          <DialogFooter>
            <DialogClose render={<Button variant="outline" disabled={importing} />}>
              {t("common:cancel")}
            </DialogClose>
            <Button onClick={() => void handleImport()} disabled={importing}>
              {importing && <Loader2 aria-hidden className="animate-spin" data-icon="inline-start" />}
              {t("dashboard:agent_memory_import_confirm")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
