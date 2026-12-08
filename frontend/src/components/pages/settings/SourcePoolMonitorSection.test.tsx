import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { API } from "@/api";
import { useAppStore } from "@/stores/app-store";
import { SourcePoolMonitorSection } from "./SourcePoolMonitorSection";

function stubCommon() {
  vi.spyOn(API, "listSourcePools").mockResolvedValue([
    {
      id: 1,
      provider_id: "pool-1",
      name: "双源池",
      model_name: null,
      capability_provider_id: null,
      capability_model_id: null,
      enabled: true,
      members: [],
    },
  ] as never);
  vi.spyOn(API, "getProviders").mockResolvedValue({ providers: [] } as never);
  vi.spyOn(API, "listCustomProviders").mockResolvedValue({ providers: [] } as never);
  vi.spyOn(API, "getSourcePoolAvailability").mockResolvedValue([] as never);
}

const TASK = {
  task_id: "t1",
  project_name: "demo",
  task_type: "video",
  resource_id: "E1S01",
  source_pool_id: 1,
  pool_name: "双源池",
  provider_id: "custom-5",
  model_id: "seedance-2.0",
  status: "succeeded",
  error_message: null,
  queued_at: "2026-01-01T00:00:00Z",
  started_at: "2026-01-01T00:00:00Z",
  finished_at: "2026-01-01T00:01:30Z",
  call_count: 2,
  success_count: 1,
  failed_count: 1,
  last_call_finished_at: "2026-01-01T00:01:30Z",
};

beforeEach(() => {
  useAppStore.setState(useAppStore.getInitialState(), true);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SourcePoolMonitorSection", () => {
  it("列出池任务：池名、真实成员、调用与耗时", async () => {
    stubCommon();
    vi.spyOn(API, "listSourcePoolTasks").mockResolvedValue({
      items: [TASK],
      total: 1,
      page: 1,
      page_size: 50,
    } as never);

    render(<SourcePoolMonitorSection />);

    // 「双源池」同时出现在筛选下拉与表格里，故用 getAllByText
    await waitFor(() => expect(screen.getAllByText("双源池").length).toBeGreaterThan(0));
    expect(screen.getByText("demo")).toBeInTheDocument();
    // 真实成员：custom-5（目录无译名时回退 id）
    expect(screen.getByText("custom-5")).toBeInTheDocument();
    // 调用 1 成功 / 2 次，耗时 1m 30s
    expect(screen.getByText("1/2")).toBeInTheDocument();
    expect(screen.getByText("1m 30s")).toBeInTheDocument();
  });

  it("无池任务时显示空态", async () => {
    stubCommon();
    vi.spyOn(API, "listSourcePoolTasks").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 50,
    } as never);

    render(<SourcePoolMonitorSection />);

    await waitFor(() => expect(screen.getByText("还没有任务经汇总源分配。")).toBeInTheDocument());
  });

  it("展示成员可用态，限流不可用的成员可手动恢复", async () => {
    stubCommon();
    vi.spyOn(API, "listSourcePoolTasks").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 50,
    } as never);
    const availability = [
      {
        provider_id: "custom-5",
        quota_streak: 0,
        network_streak: 0,
        rate_limit_streak: 3,
        available: false,
        unavailable_reason: "rate_limit" as const,
        manually_disabled: false,
      },
    ];
    vi.spyOn(API, "getSourcePoolAvailability").mockResolvedValue(availability as never);
    const reset = vi.spyOn(API, "resetSourcePoolMemberAvailability").mockResolvedValue({ reset: true } as never);

    render(<SourcePoolMonitorSection />);

    await waitFor(() => expect(screen.getByText("custom-5")).toBeInTheDocument());
    expect(screen.getByText("限流")).toBeInTheDocument();
    expect(screen.getByText("不可用")).toBeInTheDocument();

    // 恢复后接口把该成员置为可用，按钮随之禁用
    vi.spyOn(API, "getSourcePoolAvailability").mockResolvedValue([
      { ...availability[0], rate_limit_streak: 0, available: true, unavailable_reason: null },
    ] as never);
    screen.getByRole("button", { name: /恢复/ }).click();

    await waitFor(() => expect(reset).toHaveBeenCalledWith(1, "custom-5"));
    await waitFor(() => expect(screen.getByText("可用")).toBeInTheDocument());
  });

  it("可手动今日停用可用成员，停用后按钮变为恢复", async () => {
    stubCommon();
    vi.spyOn(API, "listSourcePoolTasks").mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 50,
    } as never);
    const availability = [
      {
        provider_id: "custom-5",
        quota_streak: 0,
        network_streak: 0,
        rate_limit_streak: 0,
        available: true,
        unavailable_reason: null,
        manually_disabled: false,
      },
    ];
    vi.spyOn(API, "getSourcePoolAvailability").mockResolvedValue(availability as never);
    const disable = vi
      .spyOn(API, "disableSourcePoolMemberAvailability")
      .mockResolvedValue({ disabled: true } as never);

    render(<SourcePoolMonitorSection />);

    await waitFor(() => expect(screen.getByText("custom-5")).toBeInTheDocument());
    expect(screen.getByText("可用")).toBeInTheDocument();

    // 停用后接口把该成员置为手动不可用，按钮变为「恢复」
    vi.spyOn(API, "getSourcePoolAvailability").mockResolvedValue([
      { ...availability[0], available: false, unavailable_reason: "manual", manually_disabled: true },
    ] as never);
    screen.getByRole("button", { name: /今日停用/ }).click();

    await waitFor(() => expect(disable).toHaveBeenCalledWith(1, "custom-5"));
    await waitFor(() => expect(screen.getByText("手动停用")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: /恢复/ })).toBeInTheDocument();
  });
});
