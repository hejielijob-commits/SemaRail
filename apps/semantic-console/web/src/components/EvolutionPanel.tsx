import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { DiagnosticFeedback, EvolutionJob } from "../types";
import { Badge, Button, Field, InlineNotice, TextArea, TextInput } from "./ui";

type Locale = "en-US" | "zh-CN";

const copy = {
  "en-US": {
    title: "AI improvement", select: "Related feedback", rules: "Related published rule IDs (optional)",
    confirmedDefinition: "Confirmed definition (optional)", confirmedSource: "Source of the confirmed definition",
    create: "Generate proposal", refresh: "Refresh", empty: "Choose related feedback to start a diagnosis.",
    base: "Baseline revision", diagnosis: "Diagnosis", missing: "Missing evidence", suggested: "Suggested regression cases",
    change: "Proposed business rule change", error: "AI improvement failed", retry: "Generate another proposal",
    statuses: { queued: "Queued", running: "Diagnosing", diagnosed: "Diagnosed", failed: "Failed" },
    causes: { rule_missing: "Missing business rule", rule_not_retrieved: "Rule was not retrieved", rule_not_applied: "Rule was not applied", one_off_requirement: "One-time requirement", other: "Other", insufficient_evidence: "Insufficient evidence" },
    groups: { original: "Original failure", variant: "Variant", protection: "Protected behavior" },
    worker: "A project AI worker must be running to process queued requests.",
    replay: "Paired evaluation", waiting: "Waiting for isolated replay", publish: "Publish reviewed rule",
    published: "Published version", before: "Baseline", after: "Candidate", testProject: "Test project", caseLabel: "Case",
    replayPassed: "Replay passed", replayBlocked: "Replay blocked",
    outcome: { passed: "Passed", failed: "Failed" },
    automation: "Automatic diagnosis settings", enabled: "Group classified knowledge gaps automatically",
    support: "Minimum independent cases", save: "Save settings",
  },
  "zh-CN": {
    title: "AI 改进", select: "关联反馈", rules: "相关的已发布规则 ID（可选）",
    confirmedDefinition: "已确认的业务口径（可选）", confirmedSource: "口径来源",
    create: "生成改进提案", refresh: "刷新", empty: "选择相关反馈后发起诊断。",
    base: "基线版本", diagnosis: "诊断", missing: "缺少的证据", suggested: "建议的回归用例",
    change: "业务规则修改建议", error: "AI 改进失败", retry: "生成另一份提案",
    statuses: { queued: "已排队", running: "诊断中", diagnosed: "已诊断", failed: "失败" },
    causes: { rule_missing: "业务规则缺失", rule_not_retrieved: "未召回业务规则", rule_not_applied: "业务规则未执行", one_off_requirement: "本次查询要求", other: "其他", insufficient_evidence: "证据不足" },
    groups: { original: "原失败问题", variant: "同类变体", protection: "需保护的行为" },
    worker: "排队任务由正在运行的项目 AI worker 处理。",
    replay: "基线与候选回放", waiting: "等待隔离回放", publish: "发布已审核规则",
    published: "已发布版本", before: "基线", after: "候选", testProject: "测试项目", caseLabel: "用例",
    replayPassed: "回放通过", replayBlocked: "回放未通过",
    outcome: { passed: "通过", failed: "失败" },
    automation: "自动归并设置", enabled: "自动归并已分类的知识缺失反馈",
    support: "最少独立案例数", save: "保存设置",
  },
} as const;

export default function EvolutionPanel({ locale, feedback, anchorId }: {
  locale: Locale;
  feedback: DiagnosticFeedback[];
  anchorId: string;
}) {
  const c = copy[locale];
  const [selected, setSelected] = useState([anchorId]);
  const [ruleIds, setRuleIds] = useState("");
  const [definition, setDefinition] = useState("");
  const [definitionSource, setDefinitionSource] = useState("");
  const [jobs, setJobs] = useState<EvolutionJob[]>([]);
  const [selectedJob, setSelectedJob] = useState("");
  const [busy, setBusy] = useState(false);
  const [automation, setAutomation] = useState<{ enabled: boolean; minimumSupport: number } | null>(null);
  const [error, setError] = useState("");
  const requestId = useRef<{ selection: string; value: string } | null>(null);
  const mounted = useRef(true);
  const job = jobs.find((item) => item.id === selectedJob) ?? jobs[0];
  const active = job?.status === "queued" || job?.status === "running";
  const comparison = job?.replay?.comparison;
  const awaitingReplay = Boolean(job?.proposal?.rule && !comparison && !job.promotion);
  const incompleteBasis = Boolean(definition.trim()) !== Boolean(definitionSource.trim());

  const refresh = useCallback(async () => {
    try {
      const result = await api.listEvolutionJobs(anchorId);
      if (mounted.current) {
        setJobs(result.items);
        setError("");
      }
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : c.error);
    }
  }, [anchorId, c.error]);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    return () => { mounted.current = false; };
  }, [refresh]);

  useEffect(() => {
    if (!active && !awaitingReplay) return;
    const timer = window.setInterval(() => { void refresh(); }, 3000);
    return () => window.clearInterval(timer);
  }, [active, awaitingReplay, refresh]);

  async function create() {
    const rules = ruleIds.split(/[\s,，]+/).filter(Boolean);
    const ruleBasis = definition.trim() && definitionSource.trim()
      ? { definition: definition.trim(), source: definitionSource.trim() }
      : undefined;
    const selection = JSON.stringify([selected, rules, ruleBasis]);
    if (requestId.current?.selection !== selection) {
      requestId.current = { selection, value: crypto.randomUUID() };
    }
    setBusy(true);
    setError("");
    try {
      const created = await api.createEvolutionJob(selected, rules, requestId.current.value, ruleBasis);
      if (mounted.current) {
        setJobs((items) => [created, ...items.filter((item) => item.id !== created.id)]);
        setSelectedJob(created.id);
        requestId.current = null;
      }
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : c.error);
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  async function editAutomation(save: boolean) {
    setBusy(true);
    setError("");
    try {
      const result = save && automation
        ? await api.saveEvolutionAutomation(automation.enabled, automation.minimumSupport)
        : await api.getEvolutionAutomation();
      if (mounted.current) setAutomation(result);
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : c.error);
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  async function publish(job: EvolutionJob, baselineRunId: string, candidateRunId: string) {
    setBusy(true);
    setError("");
    try {
      const result = await api.publishEvolutionJob(job.id, baselineRunId, candidateRunId);
      if (mounted.current) setJobs((items) => items.map((item) => item.id === result.id ? result : item));
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : c.error);
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function outcome(value: string | null) {
    return value === "passed" || value === "failed" ? c.outcome[value] : "—";
  }

  return <section className="panel evolution-panel">
    <header><h2>{c.title}</h2><Button size="sm" variant="ghost" onClick={() => void refresh()}>{c.refresh}</Button></header>
    <fieldset>
      <legend>{c.select}</legend>
      {feedback.map((item) => {
        const checked = selected.includes(item.id);
        const sameTrace = feedback.some((other) => other.id !== item.id && other.traceId === item.traceId && selected.includes(other.id));
        return <label key={item.id}>
          <input type="checkbox" checked={checked} disabled={item.id === anchorId || (!checked && (sameTrace || selected.length >= 12))}
            onChange={(event) => setSelected(event.target.checked ? [...selected, item.id] : selected.filter((id) => id !== item.id))} />
          <span>{item.description}</span>
        </label>;
      })}
    </fieldset>
    <Field label={c.rules} htmlFor="evolution-rule-ids">
      <TextInput id="evolution-rule-ids" value={ruleIds} maxLength={1500} onChange={(event) => setRuleIds(event.target.value)} />
    </Field>
    <Field label={c.confirmedDefinition} htmlFor="evolution-confirmed-definition">
      <TextArea id="evolution-confirmed-definition" value={definition} maxLength={4000} onChange={(event) => setDefinition(event.target.value)} />
    </Field>
    <Field label={c.confirmedSource} htmlFor="evolution-confirmed-source" required={Boolean(definition.trim())}>
      <TextInput id="evolution-confirmed-source" value={definitionSource} maxLength={1000} onChange={(event) => setDefinitionSource(event.target.value)} />
    </Field>
    <Button variant="primary" onClick={() => void create()} disabled={active || incompleteBasis} loading={busy}>{job ? c.retry : c.create}</Button>
    <Button size="sm" variant="ghost" onClick={() => automation ? setAutomation(null) : void editAutomation(false)}>{c.automation}</Button>
    {automation ? <fieldset>
      <label><input type="checkbox" checked={automation.enabled}
        onChange={(event) => setAutomation({ ...automation, enabled: event.target.checked })} />{c.enabled}</label>
      <Field label={c.support} htmlFor="evolution-minimum-support">
        <select className="input select" id="evolution-minimum-support" value={automation.minimumSupport}
          onChange={(event) => setAutomation({ ...automation, minimumSupport: Number(event.target.value) })}>
          {Array.from({ length: 11 }, (_, index) => index + 2).map((count) => <option key={count}>{count}</option>)}
        </select>
      </Field>
      <Button size="sm" onClick={() => void editAutomation(true)} loading={busy}>{c.save}</Button>
    </fieldset> : null}
    {error ? <InlineNotice tone="error" title={c.error}>{error}</InlineNotice> : null}
    {!job ? <p>{c.empty}</p> : <>
      {jobs.length > 1 ? <select className="input select" aria-label={c.diagnosis} value={job.id} onChange={(event) => setSelectedJob(event.target.value)}>
        {jobs.map((item) => <option key={item.id} value={item.id}>{item.createdAt} · {c.statuses[item.status]}</option>)}
      </select> : null}
      <div><Badge tone={job.status === "failed" ? "red" : job.status === "diagnosed" ? "green" : "amber"}>{c.statuses[job.status]}</Badge>
        <p>{c.base} <code>{job.baseRevision}</code></p>
      </div>
      {job.ruleBasis ? <div><h3>{c.confirmedDefinition}</h3><p>{job.ruleBasis.definition}</p><p>{c.confirmedSource} {job.ruleBasis.source}</p></div> : null}
      {active ? <p>{c.worker}</p> : null}
      {job.error ? <InlineNotice tone="error" title={c.error}>{job.error}</InlineNotice> : null}
      {job.proposal ? <div>
        <h3>{c.diagnosis} · {c.causes[job.proposal.rootCause]}</h3>
        <p>{job.proposal.summary}</p>
        {job.proposal.evidenceIds.length ? <p><code>{job.proposal.evidenceIds.join(", ")}</code></p> : null}
        {job.proposal.missingEvidence.length ? <><h3>{c.missing}</h3><ul>{job.proposal.missingEvidence.map((message, index) => <li key={index}>{message}</li>)}</ul></> : null}
        {job.proposal.rule ? <><h3>{c.change}</h3><p>{job.proposal.rule.title} · {job.proposal.rule.rationale}</p><pre>{job.proposal.rule.diff}</pre></> : null}
        {job.proposal.suggestedCases.length ? <><h3>{c.suggested}</h3><ul>{job.proposal.suggestedCases.map((item, index) => <li key={index}>
          <strong>{c.groups[item.group]} · {item.question}</strong><p>{item.expectedBehavior}</p>
        </li>)}</ul></> : null}
      </div> : null}
      {awaitingReplay ? <p>{c.waiting}</p> : null}
      {comparison ? <div>
        <h3>{c.replay}</h3>
        <Badge tone={comparison.status === "passed" ? "green" : "red"}>{comparison.status === "passed" ? c.replayPassed : c.replayBlocked}</Badge>
        <p>{c.testProject} <code>{job.replay?.testProjectId}</code></p>
        <p>{c.before} <code>{comparison.baselineRunId}</code> · {c.after} <code>{comparison.candidateRunId}</code></p>
        <table className="evolution-comparison">
          <thead><tr><th>{c.caseLabel}</th><th>{c.before}</th><th>{c.after}</th></tr></thead>
          <tbody>{comparison.items.map((row) => <tr key={row.caseId + ":" + row.round}>
            <td>{c.groups[row.group]} · {row.caseId} · {row.round}</td>
            <td>{outcome(row.baselineStatus)}</td><td>{outcome(row.candidateStatus)}</td>
          </tr>)}</tbody>
        </table>
        {comparison.reasons.length ? <ul>{comparison.reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul> : null}
        {job.promotion ? <p>{c.published} <code>{job.promotion.versionId}</code></p> : null}
        {comparison.status === "passed" && !job.promotion ? <Button variant="primary" loading={busy}
          onClick={() => void publish(job, comparison.baselineRunId, comparison.candidateRunId)}>{c.publish}</Button> : null}
      </div> : null}
    </>}
  </section>;
}
