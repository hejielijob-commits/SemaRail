export type Theme = "light" | "dark";

export type ConsoleSection =
  | "overview"
  | "datasources"
  | "schema"
  | "models"
  | "relationships"
  | "views"
  | "cubes"
  | "rules"
  | "sqlKnowledge"
  | "mcp"
  | "access"
  | "diagnostics"
  | "traces"
  | "traceComparison"
  | "evaluations"
  | "regressionCases"
  | "instructions"
  | "mdl";

export interface McpIntegrationResponse {
  schemaVersion: 2;
  transport: "streamable-http";
  endpoint: { url: string; authentication: "bearer" };
  authentication: {
    type: "bearer";
    acceptedCredentials: ("service_account_key" | "employee_session")[];
    tokenPlacement: "authorization_header";
  };
  readiness: {
    status: "ready" | "setup_required";
    semanticContext: "ready" | "setup_required";
    governedQuery: "ready" | "setup_required";
    datasourceType: string | null;
    endpointConfiguration: "ready" | "defaulted";
  };
  tools: string[];
  clientConfig: {
    mcpServers: Record<string, {
      url: string;
      transport: "streamable-http";
      headers: { Authorization: string };
    }>;
  };
  trustedLocalOperator: {
    status: "compatibility_only";
    transport: "stdio";
    audience: "trusted_local_operator";
    userIsolation: false;
  };
}

export type FeedbackCategory =
  | "ambiguity"
  | "knowledge_gap"
  | "agent_understanding"
  | "sql_generation"
  | "permission_configuration"
  | "runtime_failure"
  | "evaluation"
  | "other";

export type FeedbackStatus = "pending" | "classified" | "located" | "fixed" | "verified" | "closed_no_fix";

export type FeedbackEvidenceSource = "server" | "client" | "conversation";

export interface EvolutionJob {
  schemaVersion: 1;
  id: string;
  status: "queued" | "running" | "diagnosed" | "failed";
  replay?: {
    status: "candidate_published" | "passed" | "blocked";
    testProjectId: string;
    baselineRunId: string;
    comparison?: {
      status: "passed" | "blocked";
      baselineRunId: string;
      candidateRunId: string;
      reasons: string[];
      items: Array<{ caseId: string; round: number; group: "original" | "variant" | "protection"; baselineStatus: string | null; candidateStatus: string | null }>;
    };
  };
  promotion?: { versionId: string; previousVersionId: string; semanticRevision: string; assetPath: string };
  feedbackIds: string[];
  baseRevision: string;
  baseVersionId: string;
  createdAt: string;
  error?: string;
  ruleBasis?: { definition: string; source: string };
  proposal?: {
    rootCause: "rule_missing" | "rule_not_retrieved" | "rule_not_applied" | "one_off_requirement" | "other" | "insufficient_evidence";
    summary: string;
    evidenceIds: string[];
    missingEvidence: string[];
    rule: { ruleId: string | null; title: string; rationale: string; diff: string } | null;
    suggestedCases: Array<{ group: "original" | "variant" | "protection"; question: string; expectedBehavior: string }>;
  };
}

export interface DiagnosticFeedback {
  id: string;
  diagnosticId: string;
  traceId: string;
  queryId?: string | null;
  originalQueryId?: string | null;
  datasourceId?: string | null;
  subjectId: string;
  credentialId?: string | null;
  transport: string;
  method: string;
  stage: string;
  semanticVersion?: string | null;
  durationMs: number;
  policyVersions: string[];
  category: FeedbackCategory;
  description: string;
  expectedBehavior?: string | null;
  status: FeedbackStatus;
  duplicateOf?: string | null;
  evidence: {
    source: FeedbackEvidenceSource;
    question?: string | null;
    semanticSql?: string | null;
    nativeSql?: string | null;
    error?: Record<string, unknown> | null;
    contentPurgedAt?: string | null;
  };
  createdAt: string;
  diagnosticCreatedAt: string;
  updatedAt: string;
  history?: Array<{
    id: string;
    actorSubjectId: string;
    fromStatus?: FeedbackStatus | null;
    toStatus: FeedbackStatus;
    note?: string | null;
    createdAt: string;
  }>;
}

export type EvidenceCheckStatus = "passed" | "conflict" | "unverified" | "stale";

/** Safe query-context metadata for the feedback repair workbench. */
export type BusinessJsonValue = string | number | boolean | null | BusinessJsonValue[] | { [key: string]: BusinessJsonValue };

export interface BusinessEvidenceV1 {
  schemaVersion: 1;
  rulesVersion: string;
  projectRevision: string;
  references: Array<{ ruleId: string; model: string; column: string }>;
  models: BusinessJsonValue[];
  columns: BusinessJsonValue[];
  metrics: BusinessJsonValue[];
  unit: { status: "verified" | "unverified"; value?: string | null };
  grain: BusinessJsonValue[];
  time: { field?: string | null; value?: BusinessJsonValue; source: "confirmed" | "publishedDefault" | "sql" | "unknown"; groupedByOriginal?: boolean | null };
  defaultsApplied: Record<string, BusinessJsonValue>;
  conditions: Record<string, BusinessJsonValue>;
  confirmations: Record<string, "confirmed" | "defaulted" | "missing">;
  checks: Array<{
    id: string;
    ruleId: string;
    mandatory: boolean;
    status: EvidenceCheckStatus;
    reasonCode: string;
  }>;
  queryId: string;
  datasourceId: string;
  outcome: "success" | "failure" | "blocked";
  createdAt: string;
  expiresAt: string;
}

export interface FeedbackResolutionCheck {
  key: "feedbackEvidence" | "semanticAsset" | "regressionCase" | "sqlRun" | "agentEvaluation" | string;
  status: EvidenceCheckStatus;
  reasonCode: string;
}

export interface ExternalAgentEvaluationSummary {
  schemaVersion: 1;
  id: string;
  feedbackId: string;
  campaignId: string;
  reportSha256: string;
  source: string;
  model: string;
  reasoning: string;
  datasetVersion: string;
  semanticVersion: string;
  verdictAggregates: { passed: number; failed: number; inconclusive: number; total: number };
  revision: number;
  importedBy: string;
  importedAt: string;
  review: { decision: "approved" | "rejected"; reviewerSubjectId: string; reviewedAt: string } | null;
}

export interface FeedbackResolution {
  schemaVersion: 1;
  feedbackId: string;
  revision: number;
  assetPath: string | null;
  baseVersionId: string | null;
  publishedVersionId: string | null;
  assetSha256: string | null;
  caseId: string | null;
  caseRevision: number | null;
  runId: string | null;
  updatedAt: string | null;
  updatedBy: string | null;
  agentEvaluations: ExternalAgentEvaluationSummary[];
  verification: { schemaVersion: 1; status: "verified" | "incomplete" | "conflict" | "stale"; checks: FeedbackResolutionCheck[] };
}

/** Versioned, durable agent trace events returned by the Semantic Console API. */
export interface AgentTraceEvent {
  eventId: string;
  occurredAt: string;
  type: "turn_started" | "turn_completed" | "turn_interrupted" | "tool_started" | "tool_completed" | "subagent_started" | "subagent_completed" | "output";
  agentId?: string;
  parentAgentId?: string;
  toolUseId?: string;
  parentToolUseId?: string;
  toolName?: string;
  model?: string;
  status?: "running" | "success" | "failure" | "cancelled" | "unknown";
  coreTraceId?: string;
  tokenUsage?: TraceTokenUsage;
}

export interface TraceTokenUsage {
  input?: number;
  output?: number;
  total?: number;
}

/** Project-scoped trace summary; metrics remain absent when the source did not collect them. */
export interface AgentTraceSummary {
  id: string;
  source: string;
  sourceSessionId: string;
  sourceTurnId: string;
  subjectId: string;
  startedAt?: string | null;
  endedAt?: string | null;
  status: "running" | "success" | "failure" | "cancelled";
  model?: string | null;
  tokenUsage?: TraceTokenUsage | null;
  eventCount: number;
  issueCount: number;
  coreTraceIds: string[];
  issueIds: string[];
  createdAt: string;
  expiresAt: string;
}

/** Full trace read model, reconstructed from the stored ordered event stream. */
export interface AgentTraceDetail extends AgentTraceSummary {
  events: AgentTraceEvent[];
  coreDiagnostics?: CoreTraceDiagnostic[];
}

export interface CoreTraceDiagnostic {
  traceId: string;
  method: string;
  status: "success" | "failure" | "cancelled";
  stage: string;
  durationMs: number;
  phaseSpans: Array<{ name: "authentication" | "policy" | "runtime" | string; status: "success" | "failure" | "cancelled" | "unknown"; durationMs: number }>;
  issueIds?: string[];
  semanticVersion?: string | null;
  policyVersions?: string[];
  code?: string | null;
  reasonCode?: string | null;
  phase?: string | null;
}

export interface TraceDiagnosis {
  schemaVersion: 1;
  traceId: string;
  rulesVersion: string;
  status: "healthy" | "issues" | "incomplete";
  findings: Array<{
    id: string;
    category: "authentication" | "policy" | "preparation" | "datasource" | "sqlValidation" | "runtime" | string;
    code: string;
    severity: "info" | "warning" | "error";
    phase: string | null;
    evidenceIds: string[];
    rationale: string;
    suggestedAction: string;
  }>;
}

export interface TraceCollectorHealthItem {
  schemaVersion: number;
  collectorId: string;
  observedAt: string;
  pendingCount: number;
  retryCount: number;
  droppedCount: number;
  pausedCount: number;
  quarantinedCount: number;
  lastSuccessAt: string | null;
  dropReasons: { expired: number; capacity: number; invalid: number; conflict: number };
  subjectId: string;
  receivedAt: string;
  stale: boolean;
}

export interface TraceCollectorHealthResponse {
  schemaVersion: 1;
  items: TraceCollectorHealthItem[];
}

export interface TraceComparisonSide {
  traceId: string;
  status: AgentTraceSummary["status"];
  model: string | null;
  semanticVersion: string | null;
  semanticVersions?: string[];
  policyVersions: string[];
}

export interface TraceComparisonNode {
  id: string;
  status: "running" | "success" | "failure" | "cancelled" | "unknown";
  durationMs: number | null;
}

export interface TraceComparisonUnmatchedNode extends TraceComparisonNode {
  key: string;
  kind: "turn" | "agent" | "tool";
  toolName: string | null;
  agentPath: string[];
}

export interface TraceComparisonResponse {
  schemaVersion: 1;
  left: TraceComparisonSide;
  right: TraceComparisonSide;
  aligned: Array<{
    key: string;
    kind: "turn" | "agent" | "tool";
    toolName: string | null;
    agentPath: string[];
    left: TraceComparisonNode;
    right: TraceComparisonNode;
    stateChanged: boolean;
    durationDeltaMs: number | null;
    phaseDurations: Array<{ name: string; leftMs: number | null; rightMs: number | null; deltaMs: number | null }>;
  }>;
  leftOnly: TraceComparisonUnmatchedNode[];
  rightOnly: TraceComparisonUnmatchedNode[];
  versionChanges: {
    model: boolean | null;
    semanticVersion: boolean | null;
    policyVersions: boolean | null;
  };
}

export interface RegressionCaseRecord {
  id: string;
  feedbackId: string;
  status: "draft" | "enabled";
  schemaVersion: 1;
  kind: "deterministic_sql" | "agent_evidence";
  question: string;
  clarificationAnswers?: Record<string, unknown>;
  role?: string;
  policyTestConfig?: Record<string, unknown>;
  semanticVersion?: string;
  semanticSnapshot?: Record<string, unknown>;
  testDatasetId?: string;
  semanticSql?: string;
  expectedResult?: unknown;
  expectedError?: Record<string, unknown>;
}

export interface RegressionCaseExport {
  schemaVersion: 1;
  projectId: string;
  cases: RegressionCaseRecord[];
}

export type RegressionScalar = string | number | boolean | null;

export interface RegressionCellAssertion {
  row: number;
  column: string;
  expected: RegressionScalar;
  tolerance?: number;
}

export interface RegressionCaseV2 {
  schemaVersion: 2;
  kind: "deterministic_sql";
  question: string;
  semanticSql: string;
  conditions: Record<string, unknown>;
  confirmedConditions: string[];
  testDatasetId: string;
  assertions: {
    status: "success" | "failure";
    error?: { code?: string; reasonCode?: string; phase?: string };
    rowCount?: number;
    cells?: RegressionCellAssertion[];
  };
}

export interface LegacyRegressionCaseV1 {
  schemaVersion: 1;
  kind: "deterministic_sql" | "agent_evidence" | string;
  question?: string;
  [key: string]: unknown;
}

export interface RegressionCaseV2Record {
  id: string;
  feedbackId: string;
  sourceTraceId?: string | null;
  revision: number;
  status: "draft" | "enabled";
  case: RegressionCaseV2 | LegacyRegressionCaseV1;
  datasetVersion?: string | null;
  createdAt?: string;
  updatedAt?: string;
}

export interface RegressionCasesResponse {
  schemaVersion: 2;
  items: RegressionCaseV2Record[];
}

export interface RegressionCasesExportV2 {
  schemaVersion: 2;
  projectId: string;
  cases: RegressionCaseV2Record[];
}

export interface TestDatasetRecord {
  id: string;
  version: string;
  datasourceId: string;
  updatedAt: string;
}

export interface TestDatasetsResponse {
  schemaVersion: 1;
  items: TestDatasetRecord[];
}

export type RegressionRunStatus = "queued" | "running" | "completed" | "cancelled" | "interrupted";
export type RegressionResultStatus = "passed" | "failed" | "blocked" | "inconclusive" | "cancelled";

export interface RegressionRunResult {
  caseId: string;
  caseRevision: number;
  status: RegressionResultStatus;
  reasonCode: string | null;
  durationMs: number | null;
  coreTraceIds: string[];
  queryId?: string | null;
  assertions: Array<{
    kind: "status" | "error" | "rowCount" | "cell";
    status: "passed" | "failed" | "inconclusive";
    reasonCode: string;
  }>;
  environment: {
    datasourceId: string;
    datasetVersion: string;
    semanticVersion: string | null;
    policyVersions: string[] | null;
  };
  feedbackId: string;
  sourceTraceId: string | null;
}

export interface RegressionRun {
  id: string;
  schemaVersion: 1;
  status: RegressionRunStatus;
  subjectId: string;
  caseIds: string[];
  results: RegressionRunResult[];
  createdAt: string;
  updatedAt: string;
  expiresAt: string;
}

export interface RegressionRunsResponse {
  schemaVersion: 1;
  items: RegressionRun[];
}

export interface CoreDiagnosticRecord {
  schemaVersion: 1;
  traceId: string;
  method: string;
  status: "success" | "failure" | "cancelled";
  stage: string;
  durationMs: number;
  phaseSpans: Array<{ name: string; status: "success" | "failure" | "cancelled" | "unknown"; durationMs: number }>;
  code?: string | null;
  reasonCode?: string | null;
  phase?: string | null;
  semanticVersion?: string | null;
  policyVersions: string[];
  issueIds: string[];
  createdAt: string;
  expiresAt: string;
}

export interface AccessCredential {
  id: string;
  subjectId: string;
  label: string;
  createdAt: string;
  expiresAt?: string | null;
  revokedAt?: string | null;
  lastUsedAt?: string | null;
}

export interface ServiceAccount {
  id: string;
  organizationId: string;
  type: "service_account";
  name: string;
  attributes: Record<string, unknown>;
  status: "active" | "disabled";
  credentials: AccessCredential[];
  policyIds: string[];
}

export interface ExternalIdentity {
  provider: string;
  externalSubject: string;
  organizationExternalId?: string | null;
  profile: Record<string, unknown>;
  lastLoginAt: string;
}

export interface UserAccount {
  id: string;
  organizationId: string;
  type: "user";
  name: string;
  attributes: Record<string, unknown>;
  status: "active" | "disabled";
  identities: ExternalIdentity[];
  policyIds: string[];
}

export interface AccessPolicy {
  id: string;
  organizationId: string;
  name: string;
  version: number;
  document: Record<string, unknown>;
}

export interface AccessAuditEvent {
  id: string;
  occurredAt: string;
  organizationId?: string | null;
  subjectId?: string | null;
  credentialId?: string | null;
  action: string;
  decision: "allowed" | "denied" | "error";
  resource?: string | null;
  policyVersion?: string | null;
  details: Record<string, unknown>;
}

export interface IssuedApiKey {
  apiKey: string;
  credential: AccessCredential;
  replacedCredentialId?: string;
}

export interface HealthResponse {
  status: string;
  ok?: boolean;
  service?: string;
  version?: string;
  [key: string]: unknown;
}

export interface ProjectSummary {
  name?: string;
  projectName?: string;
  path?: string;
  status?: string;
  revision?: string;
  updatedAt?: string;
  fileCount?: number;
  modelCount?: number;
  relationshipCount?: number;
  viewCount?: number;
  schemaVersion?: number | null;
  dataSource?: string | null;
  draftCount?: number;
  projectExists?: boolean;
  activeDatasource?: Datasource | null;
  wren?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ActivateDatasourceResponse {
  activeDatasource?: Datasource | null;
  project?: ProjectSummary;
  [key: string]: unknown;
}

export interface DatasourceField {
  name: string;
  label?: string;
  inputType?: string;
  placeholder?: string;
  hint?: string;
  required?: boolean;
  sensitive?: boolean;
  alias?: string;
  examples?: string[];
  accept?: string;
}

export interface DatasourceType {
  type: string;
  label: string;
  available?: boolean;
  module?: string | null;
  supportsSchemaBrowse?: boolean;
  supportsTest?: boolean;
  note?: string;
  fields?: DatasourceField[];
}

export interface ConnectionValues {
  [key: string]: string | number | boolean | null | undefined;
}

export interface ConnectionTest {
  ok: boolean;
  latencyMs?: number;
  driver?: string;
  message?: string;
  [key: string]: unknown;
}

export interface Datasource {
  id: string;
  name: string;
  type: string;
  connection?: ConnectionValues;
  hasPassword?: boolean;
  createdAt?: string;
  updatedAt?: string;
  lastTest?: ConnectionTest | null;
}

export interface SchemaRecord {
  name: string;
  tableCount?: number;
  [key: string]: unknown;
}

export interface TableRecord {
  name: string;
  type?: string;
  schema?: string;
  [key: string]: unknown;
}

export interface ColumnRecord {
  name: string;
  type?: string;
  dataType?: string;
  nullable?: boolean;
  ordinal?: number;
  primaryKey?: boolean;
  [key: string]: unknown;
}

export interface ProjectFile {
  path: string;
  content?: string;
  size?: number;
  sha256?: string;
  draft?: boolean;
  revision?: string;
  /** Optional client classification used by fixtures and file index views. */
  kind?: string;
  [key: string]: unknown;
}

export interface ValidationIssue {
  path?: string;
  line?: number;
  severity?: "error" | "warning" | "info" | string;
  message: string;
  code?: string;
}

export interface ValidationResponse {
  valid: boolean;
  ok?: boolean;
  errorCount?: number;
  warningCount?: number;
  revision?: string;
  draft?: boolean;
  issues?: ValidationIssue[];
  errors?: ValidationIssue[];
  warnings?: ValidationIssue[];
  [key: string]: unknown;
}

export interface VersionRecord {
  id: string;
  revision: string;
  createdAt: string;
  fileCount?: number;
  label?: string;
}

export interface PublishResponse {
  version?: VersionRecord;
  project?: ProjectSummary;
  ok?: boolean;
  revision?: string;
  publishedAt?: string;
  message?: string;
  [key: string]: unknown;
}

export interface ApiErrorPayload {
  code?: string;
  message?: string;
  details?: Record<string, unknown>;
}

export interface ProjectFilePayload {
  path: string;
  content?: string;
  delete?: boolean;
  expectedRevision?: string;
}

export interface ProjectFileImport {
  path: string;
  content: string;
}

export interface ImportProjectResponse {
  files: ProjectFile[];
  revision: string;
  draft: boolean;
}

export interface GenerateModelResponse {
  model?: Record<string, unknown>;
  file: string;
  draft: boolean;
  revision: string;
}

/** A pair of human-facing values used by the semantic model editor. */
export interface LocalizedText {
  "zh-CN": string;
  "en-US": string;
}

/** A column projected from Wren metadata into the business-model editor. */
export interface SemanticColumn {
  name: string;
  type: string;
  primaryKey: boolean;
  notNull: boolean;
  relationship?: string | null;
  calculated: boolean;
  expression: string;
  displayName: LocalizedText;
  description: LocalizedText;
  semanticRole: string;
  format: string;
  visible: boolean;
}

/** A model with both source identity and editable business semantics. */
export interface SemanticModel {
  name: string;
  sourcePath: string;
  tableReference: { schema: string; table: string };
  /** Wren accepts either one column name or an ordered composite key. */
  primaryKey: string | string[];
  displayName: LocalizedText;
  description: LocalizedText;
  businessDomain: string;
  visible: boolean;
  columns: SemanticColumn[];
  draft: boolean;
}

/** A relationship projected from relationships.yml and its locale companion. */
export interface SemanticRelationship {
  name: string;
  models: [string, string];
  joinType: "ONE_TO_ONE" | "ONE_TO_MANY" | "MANY_TO_ONE" | "MANY_TO_MANY" | string;
  condition: string;
  displayName: LocalizedText;
  description: LocalizedText;
  /** Read-only projection derived from simple equality terms in condition. */
  fieldPairs?: SemanticRelationshipFieldPair[];
}

export interface SemanticRelationshipFieldPair {
  sourceModel: string;
  sourceField: string;
  targetModel: string;
  targetField: string;
}

/** The read model used by the visual semantic console. */
export interface SemanticProjectSnapshot {
  revision: string;
  draftCount: number;
  models: SemanticModel[];
  relationships: SemanticRelationship[];
  relationshipErrors?: Array<{ name: string; message: string }>;
  sourceFiles: ProjectFile[];
}

export type SemanticModelUpdate = Omit<SemanticModel, "sourcePath" | "draft"> & {
  expectedRevision?: string;
};

export interface SemanticRelationshipsUpdate {
  relationships: SemanticRelationship[];
  expectedRevision?: string;
}

/** A bounded unified diff for a project file. */
export interface ProjectDiff {
  path: string;
  changed: boolean;
  diff: string;
  revision: string;
}

export interface KnowledgeRuleRecord {
  id: string;
  title: string;
  content: string;
  enabled: boolean;
  sourcePath: string;
  scope?: string[];
  tags?: string[];
  confirmationRule?: QueryConfirmationRule;
  executionChecks?: ExecutionChecksV1;
  updatedAt?: string;
  draft?: boolean;
  sourceContent?: string;
  diff?: string;
}

export type ExecutionCheckV1 =
  | { id?: string; kind: "metric"; model: string; column: string; aggregation: "count" | "avg"; distinct?: boolean; mandatory?: boolean; unit?: string; grain?: string }
  | { id?: string; kind: "predicate"; model: string; column: string; operator: "="; value: string | number | boolean; mandatory?: boolean }
  | { id?: string; kind: "timeFilter"; model: string; column: string; conditionKey: string; valueType: "date" | "dateRange"; confirmation: "confirmed" | "confirmedOrDefault"; defaultValue?: string | { start: string; end: string }; mandatory?: boolean }
  | { id?: string; kind: "timeGrouping"; model: string; column: string; mode: "original"; whenGrouped?: boolean; conditionKey?: string; mandatory?: boolean }
  | { id?: string; kind: "reference"; model: string; column: string; mandatory?: boolean };

export interface ExecutionChecksV1 {
  schemaVersion: 1;
  checks: ExecutionCheckV1[];
}

export interface QueryConfirmationRule {
  kind: "metric" | "timeRange" | "granularity" | "businessDefinition";
  models: string[];
  conditionKey: string;
  required: boolean;
  allowedValues?: string[];
  valueType?: "string" | "date" | "dateRange" | "integer";
  defaultValue?: unknown;
  requireConfirmation: boolean;
  prompt: string;
}

export interface KnowledgeRulesResponse {
  schemaVersion: number;
  revision: string;
  rules: KnowledgeRuleRecord[];
  enabledCount: number;
  disabledCount: number;
}

export interface SqlCandidateRecord {
  id: string;
  question: string;
  sql: string;
  dialect?: string;
  queryId?: string;
  sessionId?: string;
  status: "pending" | "approved" | "rejected";
  stats?: Record<string, unknown>;
  sqlHistory?: Array<{ id: string; question: string; sql: string; sourcePath?: string }>;
  createdAt?: string;
  updatedAt?: string;
  reviewedAt?: string;
  reviewer?: string;
  reviewNote?: string;
  approvedPath?: string;
}

export interface SqlCandidatesResponse {
  schemaVersion: number;
  candidates: SqlCandidateRecord[];
  pendingCount: number;
  approvedCount: number;
  rejectedCount: number;
}

export interface CubeRecord {
  name: string;
  sourcePath: string;
  baseObject: string;
  measures: Array<{ name: string; expression: string; type: string }>;
  dimensions: Array<{ name: string; expression: string; type: string }>;
  timeDimensions: Array<{ name: string; expression: string; type: string }>;
  hierarchies: Record<string, string[]>;
  refreshTime?: string;
  properties?: Record<string, unknown>;
  draft?: boolean;
  [key: string]: unknown;
}

export interface CubeSnapshot {
  revision: string;
  draftCount: number;
  cubes: CubeRecord[];
  sourceFiles: ProjectFile[];
  availableBaseObjects?: string[];
}

export interface CubeValidationResponse {
  valid: boolean;
  errors: Array<{ path: string; message: string; severity: "error" }>;
  warnings: Array<{ path: string; message: string; severity: "warning" }>;
}

/** The actual Wren v5 view record exposed by the semantic-console server. */
export interface ViewDefinition {
  name: string;
  sourcePath: string;
  sqlPath?: string | null;
  statement: string;
  statementSource: "metadata" | "sql" | string;
  storage: "metadata" | "sql" | string;
  dialect?: string;
  properties: Record<string, unknown>;
  draft?: boolean;
  [key: string]: unknown;
}

/** A read model returned by GET /api/views. */
export interface ViewSnapshot {
  schemaVersion: number;
  revision: string;
  draftCount: number;
  views: ViewDefinition[];
  sourceFiles: ProjectFile[];
}

export type ViewWritePayload = Pick<ViewDefinition, "name" | "statement" | "storage" | "properties"> & {
  dialect?: string;
  expectedRevision?: string;
};

export interface ViewValidationIssue {
  path?: string;
  line?: number;
  severity?: "error" | "warning" | "info" | string;
  message: string;
  code?: string;
}

export interface ViewValidationResponse {
  valid: boolean;
  ok?: boolean;
  errorCount: number;
  warningCount: number;
  errors: ViewValidationIssue[];
  warnings: ViewValidationIssue[];
  [key: string]: unknown;
}

export interface ViewPreviewColumn {
  name: string;
  type?: string;
  semanticRole?: string;
}

export interface ViewPreviewStats {
  returnedRows: number;
  durationMs: number;
  truncated: boolean;
  [key: string]: unknown;
}

/** A bounded data_query-style SQL preview. The unavailable status is
 * intentional when the configured backend has no safe preview endpoint. */
export interface ViewPreviewResult {
  schemaVersion?: number;
  queryId?: string;
  status: "success" | "PREVIEW_UNAVAILABLE" | "error";
  semanticSql?: string;
  nativeSql?: string;
  columns?: ViewPreviewColumn[];
  previewRows?: Array<Record<string, unknown>>;
  stats?: ViewPreviewStats;
  message?: string;
  [key: string]: unknown;
}
