import { useCallback, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { API } from "@/api";
import { ArchiveDiagnosticsDialog } from "@/components/shared/ArchiveDiagnosticsDialog";
import { useAppStore } from "@/stores/app-store";
import { errMsg } from "@/utils/async";
import { triggerBrowserDownload } from "@/utils/download";
import { getToken } from "@/utils/auth";
import { canStreamToDisk, pickExportSink, writeExportZip } from "@/utils/export-zip";
import type { ExportDiagnostics } from "@/types";
import { ExportScopeDialog, type ExportScope } from "./ExportScopeDialog";

interface ProjectExportOptions {
  /** 对话框提示里「打开『集名』的剪辑视图」链接指向的集；不传时只显示成片在剪辑视图导出的说明。 */
  editViewEpisode?: { episode: number; name: string } | null;
  onOpenEditView?: (episode: number) => void;
}

interface ProjectExport {
  /** 打开导出范围对话框，选定范围后导出 `projectName`。 */
  open: (projectName: string) => void;
  /** 关闭尚未选定范围的对话框，如切到别的项目或演示项目时。 */
  close: () => void;
  /** 正在为哪个项目请求导出；下载开始后复位。 */
  exporting: string | null;
  /** 导出范围对话框与诊断对话框，渲染在调用方组件树里。 */
  element: ReactNode;
}

function diagnosticCount(found: ExportDiagnostics): number {
  return found.blocking.length + found.auto_fixed.length + found.warnings.length;
}

function timestampSuffix(): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
}

/**
 * 导出项目 ZIP：工作区顶栏与大厅卡片菜单共用。浏览器支持 File System Access API 时按清单
 * 多线程拉取并流式写盘，其他浏览器回退到服务端单流导出。导出包带诊断时提示条数并列出诊断，
 * 失败时提示原因并记入工作区通知。
 */
export function useProjectExport({ editViewEpisode, onOpenEditView }: ProjectExportOptions = {}): ProjectExport {
  const { t } = useTranslation("dashboard");
  const [target, setTarget] = useState<string | null>(null);
  const [exporting, setExporting] = useState<string | null>(null);
  const [diagnostics, setDiagnostics] = useState<ExportDiagnostics | null>(null);

  const close = useCallback(() => setTarget(null), []);

  const exportProject = async (projectName: string, scope: ExportScope) => {
    setTarget(null);
    setExporting(projectName);
    try {
      let found: ExportDiagnostics;
      if (canStreamToDisk()) {
        // 系统保存框要在用户点击的激活窗口内弹出；清单准备要几十秒，先拿可写文件再拉清单。
        const picked = await pickExportSink(`${projectName}-${timestampSuffix()}.zip`);
        if (picked.kind === "cancelled") return;
        if (picked.kind === "sink") {
          try {
            const manifest = await API.getExportFileManifest(projectName, scope);
            found = manifest.diagnostics;
            await writeExportZip(manifest, picked.sink, { token: getToken() });
          } catch (err) {
            await picked.sink.abort?.();
            throw err;
          }
          const count = diagnosticCount(found);
          if (count > 0) {
            setDiagnostics(found);
            useAppStore.getState().pushToast(t("project_zip_exported_with_diagnostics", { count }), "warning");
          }
          return;
        }
      }
      const result = await API.requestExportToken(projectName, scope);
      found = result.diagnostics;
      triggerBrowserDownload(API.getExportDownloadUrl(projectName, result.download_token, scope));
      const count = diagnosticCount(found);
      if (count > 0) {
        setDiagnostics(found);
        useAppStore.getState().pushToast(t("project_zip_download_started_with_diagnostics", { count }), "warning");
      }
    } catch (err) {
      useAppStore.getState().pushNotification(t("export_failed", { message: errMsg(err) }), "error");
    } finally {
      setExporting(null);
    }
  };

  const element = (
    <>
      <ExportScopeDialog
        open={target !== null}
        onClose={() => setTarget(null)}
        onSelect={(scope) => {
          if (target) void exportProject(target, scope);
        }}
        editViewEpisode={editViewEpisode}
        onOpenEditView={
          onOpenEditView &&
          ((episode) => {
            setTarget(null);
            onOpenEditView(episode);
          })
        }
      />
      {diagnostics && (
        <ArchiveDiagnosticsDialog
          title={t("export_diagnostics_title")}
          description={t("export_diagnostics_description")}
          sections={[
            { key: "blocking", title: t("diagnostics_blocking"), severity: "blocking", items: diagnostics.blocking },
            { key: "auto_fixed", title: t("diagnostics_auto_fixed"), severity: "auto_fixed", items: diagnostics.auto_fixed },
            { key: "warnings", title: t("diagnostics_warnings"), severity: "warnings", items: diagnostics.warnings },
          ]}
          onClose={() => setDiagnostics(null)}
        />
      )}
    </>
  );

  return {
    open: setTarget,
    close,
    exporting,
    element,
  };
}
