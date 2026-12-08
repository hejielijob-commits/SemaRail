import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { DiagnosticFeedback, EvolutionJob } from "../types";
import EvolutionPanel from "./EvolutionPanel";

const issue = (id: string, description: string) => ({
  id, traceId: "trace-" + id, description,
}) as DiagnosticFeedback;

afterEach(() => { vi.restoreAllMocks(); });

it("submits selected feedback and restores a saved rule proposal", async () => {
  const created: EvolutionJob = {
    schemaVersion: 1, id: "evo-1", status: "diagnosed", createdAt: "2026-12-07T00:00:00Z",
    feedbackIds: ["fb-1", "fb-2"], baseRevision: "semantic-v1", baseVersionId: "baseline",
    proposal: {
      rootCause: "rule_missing", summary: "规则缺少在职条件", evidenceIds: ["fb-1", "fb-2"], missingEvidence: [],
      rule: { ruleId: "headcount", title: "在职口径", rationale: "仅约束当前人数", diff: "+仅统计在职员工" },
      suggestedCases: [{ group: "protection", question: "去年底员工人数？", expectedBehavior: "按历史时点统计" }],
    },
  };
  const list = vi.spyOn(api, "listEvolutionJobs").mockResolvedValueOnce({ items: [] }).mockResolvedValue({ items: [created] });
  const submit = vi.spyOn(api, "createEvolutionJob").mockResolvedValue(created);
  const props = { locale: "zh-CN" as const, anchorId: "fb-1", feedback: [issue("fb-1", "人数口径有误"), issue("fb-2", "请排除离职员工")] };

  const first = render(<EvolutionPanel {...props} />);
  await waitFor(() => expect(list).toHaveBeenCalledWith("fb-1"));
  fireEvent.click(screen.getByLabelText("请排除离职员工"));
  fireEvent.change(screen.getByLabelText("相关的已发布规则 ID（可选）"), { target: { value: "headcount" } });
  fireEvent.change(screen.getByLabelText("已确认的业务口径（可选）"), { target: { value: "仅统计在职员工" } });
  expect(screen.getByRole("button", { name: "生成改进提案" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/口径来源/), { target: { value: "HR-HEADCOUNT-1" } });
  const uuid = "00000000-0000-4000-8000-000000000001";
  vi.spyOn(crypto, "randomUUID").mockReturnValue(uuid);
  fireEvent.click(screen.getByRole("button", { name: "生成改进提案" }));
  await waitFor(() => expect(submit).toHaveBeenCalledWith(["fb-1", "fb-2"], ["headcount"], uuid, {
    definition: "仅统计在职员工", source: "HR-HEADCOUNT-1",
  }));
  expect(await screen.findByText("+仅统计在职员工")).toBeInTheDocument();
  expect(screen.getByText("按历史时点统计")).toBeInTheDocument();

  first.unmount();
  render(<EvolutionPanel {...props} />);
  expect(await screen.findByText("规则缺少在职条件")).toBeInTheDocument();
  expect(submit).toHaveBeenCalledTimes(1);
});

it("shows paired outcomes and requires an explicit publication action", async () => {
  const reviewed: EvolutionJob = {
    schemaVersion: 1, id: "evo-reviewed", status: "diagnosed", createdAt: "2026-12-08T00:00:00Z",
    feedbackIds: ["fb-1"], baseRevision: "semantic-1", baseVersionId: "baseline",
    replay: {
      status: "passed", testProjectId: "hr-test", baselineRunId: "before",
      comparison: {
        status: "passed", baselineRunId: "before", candidateRunId: "after", reasons: [],
        items: [{ caseId: "original", round: 1, group: "original", baselineStatus: "failed", candidateStatus: "passed" }],
      },
    },
  };
  vi.spyOn(api, "listEvolutionJobs").mockResolvedValue({ items: [reviewed] });
  const publish = vi.spyOn(api, "publishEvolutionJob").mockResolvedValue({
    ...reviewed, promotion: { versionId: "version-two", previousVersionId: "baseline", semanticRevision: "semantic-2", assetPath: "knowledge/rules/headcount.md" },
  });
  render(<EvolutionPanel locale="zh-CN" anchorId="fb-1" feedback={[issue("fb-1", "员工口径错误")]} />);
  expect(await screen.findByText("回放通过")).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "失败" })).toBeInTheDocument();
  expect(publish).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "发布已审核规则" }));
  expect(await screen.findByText("version-two")).toBeInTheDocument();
  expect(publish).toHaveBeenCalledWith("evo-reviewed", "before", "after");
});
