'use client';

import { useState } from 'react';

interface CheckpointFormProps {
  checkpointType: string;
  data: Record<string, unknown>;
  onSubmit: (decision: string, feedback: string, editedData?: Record<string, unknown>) => void;
  onRetry?: () => void;
  retrying?: boolean;
  loading?: boolean;
}

interface ProposalStep {
  step_number?: number;
  description?: string;
  expected_output?: string;
}

interface MetricRow {
  name?: string;
  value?: number | null;
  baseline_value?: number | null;
  improvement?: number | null;
  notes?: string;
}

interface ReviewRecommendation {
  action?: string;
  rationale?: string;
  confidence?: number | null;
}

interface ExperimentTierOption {
  tier: number;
  label: string;
  available: boolean;
  reason: string;
  default_budget_usd: number;
  wall_clock_seconds: number;
  memory: string;
  models: string[];
  datasets: string[];
}

interface ExperimentDatasetOption {
  name: string;
  task: string;
  version: string;
  licence: string;
  bundled: boolean;
}

interface ExperimentOptions {
  default_tier?: number;
  tiers?: ExperimentTierOption[];
  models?: string[];
  datasets?: ExperimentDatasetOption[];
  server_max_usd?: number;
}

function formatMetric(value: number | null | undefined): string {
  return typeof value === 'number' ? value.toFixed(4) : '—';
}

function RawJson({ value }: { value: unknown }) {
  return (
    <details className="mt-3">
      <summary className="cursor-pointer text-xs text-gray-500 hover:text-gray-700">
        Raw JSON
      </summary>
      <pre className="bg-white rounded p-3 text-xs overflow-auto max-h-48 mt-2 border">
        {JSON.stringify(value, null, 2)}
      </pre>
    </details>
  );
}

function ProposalSummary({ proposal }: { proposal: Record<string, unknown> }) {
  const steps = Array.isArray(proposal.experimental_steps)
    ? (proposal.experimental_steps as ProposalStep[])
    : [];
  const metrics = Array.isArray(proposal.metrics_to_evaluate)
    ? (proposal.metrics_to_evaluate as unknown[]).map(String)
    : [];
  const resources = Array.isArray(proposal.required_resources)
    ? (proposal.required_resources as unknown[]).map(String)
    : [];
  const confidence =
    typeof proposal.confidence === 'number' ? proposal.confidence : null;

  return (
    <div className="bg-white rounded border p-4 mb-4 space-y-3 text-sm">
      <div>
        <h4 className="text-base font-semibold text-gray-900">
          {String(proposal.title || 'Untitled proposal')}
        </h4>
        {confidence !== null && (
          <span className="inline-block mt-1 text-xs bg-gray-100 px-2 py-0.5 rounded">
            Confidence: {confidence.toFixed(2)}
          </span>
        )}
      </div>

      {proposal.methodology ? (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Methodology
          </p>
          <p className="text-gray-800 whitespace-pre-wrap">
            {String(proposal.methodology)}
          </p>
        </div>
      ) : null}

      {proposal.expected_outcome ? (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Expected outcome
          </p>
          <p className="text-gray-800 whitespace-pre-wrap">
            {String(proposal.expected_outcome)}
          </p>
        </div>
      ) : null}

      {steps.length > 0 && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Steps
          </p>
          <ol className="list-decimal list-inside text-gray-800 space-y-1">
            {steps.map((step, index) => (
              <li key={index}>
                {step.description || `Step ${step.step_number ?? index + 1}`}
                {step.expected_output ? (
                  <span className="text-gray-500"> — {step.expected_output}</span>
                ) : null}
              </li>
            ))}
          </ol>
        </div>
      )}

      {metrics.length > 0 && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Metrics
          </p>
          <ul className="list-disc list-inside text-gray-800">
            {metrics.map((metric, index) => (
              <li key={index}>{metric}</li>
            ))}
          </ul>
        </div>
      )}

      {resources.length > 0 && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Required resources
          </p>
          <p className="text-gray-800">{resources.join(', ')}</p>
        </div>
      )}

      <RawJson value={proposal} />
    </div>
  );
}

function ReviewEvaluationSummary({
  evaluation,
  recommendation,
}: {
  evaluation: Record<string, unknown>;
  recommendation: ReviewRecommendation | null;
}) {
  const plan = typeof evaluation.plan === 'string' ? evaluation.plan : '';
  const script =
    typeof evaluation.code_generated === 'string' ? evaluation.code_generated : '';
  const stdout =
    typeof evaluation.execution_output === 'string' ? evaluation.execution_output : '';
  const stderr =
    typeof evaluation.execution_stderr === 'string' ? evaluation.execution_stderr : '';
  const success = evaluation.execution_success === true;
  const exitCode =
    typeof evaluation.execution_exit_code === 'number'
      ? evaluation.execution_exit_code
      : null;
  const verdict = String(evaluation.verdict || 'unknown');
  const feasibility =
    typeof evaluation.feasibility_score === 'number'
      ? evaluation.feasibility_score
      : null;
  const failureKind =
    typeof evaluation.failure_kind === 'string' ? evaluation.failure_kind : '';
  const failureCategory =
    typeof evaluation.failure_category === 'string'
      ? evaluation.failure_category
      : '';
  const retryable =
    evaluation.retryable === true || failureKind === 'infrastructure';
  const metrics = Array.isArray(evaluation.metrics_results)
    ? (evaluation.metrics_results as MetricRow[])
    : [];
  const limitations = Array.isArray(evaluation.limitations)
    ? (evaluation.limitations as unknown[]).map(String)
    : [];
  const observations = Array.isArray(evaluation.observations)
    ? (evaluation.observations as unknown[]).map(String)
    : [];
  const experiment =
    (evaluation.experiment as Record<string, unknown> | undefined) || undefined;
  const tierLabel =
    typeof experiment?.tier_label === 'string'
      ? experiment.tier_label
      : 'simulation only';
  const realEvidence = experiment?.real_evidence === true;
  const modelsUsed = Array.isArray(experiment?.models_used)
    ? (experiment?.models_used as unknown[]).map(String)
    : [];
  const datasetsUsed = Array.isArray(experiment?.datasets_used)
    ? (experiment?.datasets_used as unknown[]).map(String)
    : [];
  const measuredOn = Array.isArray(experiment?.measured_on)
    ? (experiment?.measured_on as unknown[]).map(String)
    : [];
  const assumed = Array.isArray(experiment?.assumed)
    ? (experiment?.assumed as unknown[]).map(String)
    : [];
  const usage =
    experiment?.usage && typeof experiment.usage === 'object'
      ? (experiment.usage as Record<string, unknown>)
      : null;
  const degradedReason =
    typeof experiment?.degraded_reason === 'string'
      ? experiment.degraded_reason
      : '';

  return (
    <div className="bg-white rounded border p-4 mb-4 space-y-3 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        <span
          className={`text-xs px-2 py-0.5 rounded-full font-medium ${
            verdict === 'promising'
              ? 'bg-green-100 text-green-700'
              : verdict === 'infrastructure_failed'
              ? 'bg-orange-100 text-orange-700'
              : verdict === 'not_viable'
              ? 'bg-red-100 text-red-700'
              : 'bg-yellow-100 text-yellow-700'
          }`}
        >
          Verdict: {verdict}
        </span>
        {feasibility !== null && (
          <span className="text-xs bg-gray-100 px-2 py-0.5 rounded">
            Feasibility: {feasibility.toFixed(2)}
          </span>
        )}
        <span
          className={`text-xs px-2 py-0.5 rounded ${
            success ? 'bg-green-100 text-green-700' : 'bg-red-100 text-red-700'
          }`}
        >
          Execution: {success ? 'success' : 'failed'}
          {exitCode !== null ? ` (exit ${exitCode})` : ''}
        </span>
      </div>

      {failureKind === 'infrastructure' && (
        <div className="bg-orange-50 border border-orange-200 rounded p-3">
          <p className="font-medium text-orange-800">
            Experiment infrastructure failed
            {failureCategory ? ` (${failureCategory})` : ''}
          </p>
          <p className="text-orange-700 mt-1">
            The experiment never ran, so this is not a scientific verdict.
            Retry evaluation from the approved proposal; earlier steps are kept.
          </p>
        </div>
      )}

      <div
        className={`rounded p-3 border ${
          realEvidence
            ? 'bg-green-50 border-green-200'
            : 'bg-yellow-50 border-yellow-200'
        }`}
      >
        <p className="text-xs font-semibold uppercase tracking-wide text-gray-600">
          Experiment evidence
        </p>
        <p className="text-gray-800">
          <span className="font-medium">{tierLabel}</span>
          {' — '}
          {realEvidence
            ? 'measured on real models/data'
            : 'simulation only; the verdict is capped at inconclusive'}
        </p>
        {degradedReason && (
          <p className="text-orange-700 mt-1">{degradedReason}</p>
        )}
        {modelsUsed.length > 0 && (
          <p className="text-xs text-gray-700 mt-1">
            Models: {modelsUsed.join(', ')}
          </p>
        )}
        {datasetsUsed.length > 0 && (
          <p className="text-xs text-gray-700 mt-1">
            Datasets: {datasetsUsed.join(', ')}
          </p>
        )}
        {usage && (
          <p className="text-xs text-gray-700 mt-1">
            Usage: {String(usage.requests ?? 0)} call(s),{' '}
            {String(usage.input_tokens ?? 0)} input /{' '}
            {String(usage.output_tokens ?? 0)} output tokens, $
            {Number(usage.cost_usd ?? 0).toFixed(4)}
            {usage.over_cap ? ' (cap exceeded)' : ''}
          </p>
        )}
        {measuredOn.length > 0 && (
          <div className="mt-2">
            <p className="text-xs font-semibold text-gray-500">Measured on</p>
            <ul className="list-disc list-inside text-xs text-gray-700">
              {measuredOn.map((item, index) => (
                <li key={index}>{item}</li>
              ))}
            </ul>
          </div>
        )}
        {assumed.length > 0 && (
          <div className="mt-2">
            <p className="text-xs font-semibold text-gray-500">
              Still assumed
            </p>
            <ul className="list-disc list-inside text-xs text-gray-700">
              {assumed.map((item, index) => (
                <li key={index} className="break-words">
                  {item}
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {recommendation && (
        <div className="bg-gray-50 border rounded p-3">
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Agent recommendation
          </p>
          <p className="text-gray-800">
            <span className="font-medium capitalize">{recommendation.action || 'none'}</span>
            {recommendation.rationale ? ` — ${recommendation.rationale}` : ''}
          </p>
        </div>
      )}

      {plan && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Experiment plan
          </p>
          <pre className="whitespace-pre-wrap text-gray-800 text-xs">{plan}</pre>
        </div>
      )}

      {metrics.length > 0 && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Metrics
          </p>
          <table className="w-full text-xs">
            <thead>
              <tr className="text-left text-gray-500">
                <th className="py-1">Metric</th>
                <th className="py-1">Value</th>
                <th className="py-1">Baseline</th>
                <th className="py-1">Improvement</th>
                <th className="py-1">Notes</th>
              </tr>
            </thead>
            <tbody>
              {metrics.map((metric, index) => (
                <tr key={`${metric.name || 'metric'}-${index}`} className="border-t">
                  <td className="py-1 text-gray-800">{metric.name || '—'}</td>
                  <td className="py-1">{formatMetric(metric.value)}</td>
                  <td className="py-1">{formatMetric(metric.baseline_value)}</td>
                  <td className="py-1">{formatMetric(metric.improvement)}</td>
                  <td className="py-1 text-gray-500 break-words">
                    {metric.notes || ''}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {observations.length > 0 && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Observations
          </p>
          <ul className="list-disc list-inside text-gray-800 space-y-1">
            {observations.map((observation, index) => (
              <li key={index} className="whitespace-pre-wrap break-words">
                {observation}
              </li>
            ))}
          </ul>
        </div>
      )}

      <details>
        <summary className="cursor-pointer text-xs text-gray-500 hover:text-gray-700">
          Generated script {script ? `(${script.length} chars)` : '(not captured)'}
        </summary>
        <pre className="bg-gray-50 rounded p-3 text-xs overflow-auto max-h-72 mt-2 border">
          {script || 'No generated script was captured for this evaluation.'}
        </pre>
      </details>

      {(stdout || stderr) && (
        <details>
          <summary className="cursor-pointer text-xs text-gray-500 hover:text-gray-700">
            Execution output
          </summary>
          <div className="mt-2 space-y-2">
            {stdout && (
              <div>
                <p className="text-xs font-semibold text-gray-500">stdout excerpt</p>
                <pre className="bg-gray-50 rounded p-3 text-xs overflow-auto max-h-48 border">
                  {stdout}
                </pre>
              </div>
            )}
            {stderr && (
              <div>
                <p className="text-xs font-semibold text-gray-500">stderr excerpt</p>
                <pre className="bg-red-50 rounded p-3 text-xs overflow-auto max-h-48 border">
                  {stderr}
                </pre>
              </div>
            )}
          </div>
        </details>
      )}

      {limitations.length > 0 && (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
            Limitations
          </p>
          <ul className="list-disc list-inside text-gray-800 space-y-1">
            {limitations.map((limitation, index) => (
              <li key={index} className="whitespace-pre-wrap break-words">
                {limitation}
              </li>
            ))}
          </ul>
        </div>
      )}

      <RawJson value={evaluation} />
    </div>
  );
}

export default function CheckpointForm({
  checkpointType,
  data,
  onSubmit,
  onRetry,
  retrying = false,
  loading = false,
}: CheckpointFormProps) {
  const [feedback, setFeedback] = useState('');
  const [selectedProblemId, setSelectedProblemId] = useState<string>('');

  const isSelectProblem = checkpointType === 'select_problem';
  const isApproveProposal = checkpointType === 'approve_proposal';
  const isReviewEvaluation = checkpointType === 'review_evaluation';
  const rankedProblems = (data.ranked_problems as Record<string, unknown>[]) || [];
  const proposal = (data.proposal as Record<string, unknown> | null) || null;
  const evaluation =
    (data.evaluation_result as Record<string, unknown> | null) || null;
  const recommendation =
    (data.recommendation as ReviewRecommendation | null) || null;
  const experimentOptions =
    (data.experiment_options as ExperimentOptions | null) || null;
  const initialExperiment =
    (data.experiment_config as Record<string, unknown> | null) || null;
  const tiers = experimentOptions?.tiers || [];
  const initialTier =
    typeof initialExperiment?.tier === 'number'
      ? (initialExperiment.tier as number)
      : experimentOptions?.default_tier ?? 0;
  const [experimentTier, setExperimentTier] = useState<number>(initialTier);
  const [experimentModels, setExperimentModels] = useState<string[]>(
    Array.isArray(initialExperiment?.models)
      ? (initialExperiment?.models as string[])
      : [],
  );
  const [experimentDatasets, setExperimentDatasets] = useState<string[]>(
    Array.isArray(initialExperiment?.datasets)
      ? (initialExperiment?.datasets as string[])
      : [],
  );
  const [experimentBudget, setExperimentBudget] = useState<string>(
    typeof initialExperiment?.budget_usd === 'number'
      ? String(initialExperiment.budget_usd)
      : '',
  );
  const selectedTier = tiers.find((t) => t.tier === experimentTier) || null;
  const showRetry =
    isReviewEvaluation &&
    Boolean(onRetry) &&
    evaluation !== null &&
    (String(evaluation.failure_kind || '') === 'infrastructure' ||
      evaluation.retryable === true);

  return (
    <div className="bg-yellow-50 border border-yellow-200 rounded-lg p-4">
      <h3 className="text-lg font-semibold text-yellow-800 mb-3">
        Checkpoint: {checkpointType.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase())}
      </h3>

      {isSelectProblem && rankedProblems.length > 0 && (
        <div className="mb-4 space-y-2 max-h-80 overflow-y-auto">
          {rankedProblems.map((p, i) => {
            const score = typeof p.score === 'number' ? p.score : null;
            const domain = p.domain ? String(p.domain) : null;
            const rationale = p.rationale ? String(p.rationale) : null;
            return (
              <label
                key={String(p.problem_id || i)}
                className={`block p-3 border rounded-lg cursor-pointer transition-colors ${
                  selectedProblemId === String(p.problem_id)
                    ? 'border-blue-500 bg-blue-50'
                    : 'border-gray-200 hover:bg-gray-50'
                }`}
              >
                <input
                  type="radio"
                  name="problem"
                  value={String(p.problem_id)}
                  onChange={(e) => setSelectedProblemId(e.target.value)}
                  className="mr-2"
                />
                <span className="font-medium">#{i + 1}</span>
                {' — '}
                <span className="text-sm font-medium text-gray-900">
                  {String(p.statement || p.problem_id || '')}
                </span>
                <div className="mt-1 ml-5 flex flex-wrap items-center gap-2 text-xs text-gray-600">
                  {domain && (
                    <span className="bg-gray-100 px-2 py-0.5 rounded">
                      Domain: {domain}
                    </span>
                  )}
                  {score !== null && (
                    <span className="bg-gray-100 px-2 py-0.5 rounded">
                      Score: {score.toFixed(2)}
                    </span>
                  )}
                </div>
                {rationale && (
                  <p className="mt-1 ml-5 text-xs text-gray-500">{rationale}</p>
                )}
              </label>
            );
          })}
        </div>
      )}

      {isApproveProposal && proposal && <ProposalSummary proposal={proposal} />}

      {isApproveProposal && experimentOptions && (
        <div className="bg-white rounded border p-4 mb-4 space-y-3 text-sm">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wide text-gray-500">
              Experiment tier &amp; budget
            </p>
            <p className="text-xs text-gray-500">
              Tier 0 simulates offline. Tier 1 uses real models through a metered
              broker. Tier 2 adds curated real datasets. The chosen budget is a
              hard USD cap enforced server-side.
            </p>
          </div>
          <div className="space-y-2">
            {tiers.map((tier) => (
              <label
                key={tier.tier}
                className={`block p-2 border rounded cursor-pointer ${
                  experimentTier === tier.tier
                    ? 'border-blue-500 bg-blue-50'
                    : 'border-gray-200'
                } ${tier.available ? '' : 'opacity-60'}`}
              >
                <input
                  type="radio"
                  name="experiment-tier"
                  className="mr-2"
                  checked={experimentTier === tier.tier}
                  onChange={() => {
                    setExperimentTier(tier.tier);
                    if (tier.tier >= 1 && experimentModels.length === 0) {
                      setExperimentModels(tier.models);
                    }
                  }}
                />
                <span className="font-medium">
                  Tier {tier.tier} — {tier.label}
                </span>
                {!tier.available && (
                  <span className="ml-2 text-xs text-orange-700">
                    unavailable: {tier.reason}
                  </span>
                )}
                <span className="ml-2 text-xs text-gray-500">
                  {tier.wall_clock_seconds}s · {tier.memory}
                </span>
              </label>
            ))}
          </div>

          {selectedTier && experimentTier >= 1 && (
            <>
              <div>
                <p className="text-xs font-semibold text-gray-500">Models</p>
                <div className="flex flex-wrap gap-2 mt-1">
                  {(selectedTier.models.length > 0
                    ? selectedTier.models
                    : experimentOptions.models || []
                  ).map((model) => (
                    <label key={model} className="text-xs bg-gray-50 border rounded px-2 py-1">
                      <input
                        type="checkbox"
                        className="mr-1"
                        checked={experimentModels.includes(model)}
                        onChange={(e) =>
                          setExperimentModels((current) =>
                            e.target.checked
                              ? [...current, model]
                              : current.filter((m) => m !== model),
                          )
                        }
                      />
                      {model}
                    </label>
                  ))}
                </div>
              </div>
            </>
          )}

          {selectedTier && experimentTier >= 2 && (
            <div>
              <p className="text-xs font-semibold text-gray-500">Datasets</p>
              <div className="flex flex-wrap gap-2 mt-1">
                {(experimentOptions.datasets || []).map((dataset) => (
                  <label
                    key={dataset.name}
                    className="text-xs bg-gray-50 border rounded px-2 py-1"
                    title={`${dataset.licence} · ${dataset.version}`}
                  >
                    <input
                      type="checkbox"
                      className="mr-1"
                      checked={experimentDatasets.includes(dataset.name)}
                      onChange={(e) =>
                        setExperimentDatasets((current) =>
                          e.target.checked
                            ? [...current, dataset.name]
                            : current.filter((d) => d !== dataset.name),
                        )
                      }
                    />
                    {dataset.name}
                    <span className="text-gray-400"> ({dataset.licence})</span>
                  </label>
                ))}
              </div>
            </div>
          )}

          {experimentTier >= 1 && (
            <div>
              <label className="block text-xs font-semibold text-gray-500 mb-1">
                USD cap
              </label>
              <input
                type="number"
                min={0}
                step={0.01}
                value={experimentBudget}
                placeholder={`default ${selectedTier?.default_budget_usd ?? 0.5}`}
                onChange={(e) => setExperimentBudget(e.target.value)}
                className="w-40 border rounded p-1 text-sm"
              />
            </div>
          )}
        </div>
      )}

      {isReviewEvaluation && evaluation && (
        <ReviewEvaluationSummary
          evaluation={evaluation}
          recommendation={recommendation}
        />
      )}

      {!isSelectProblem && !isApproveProposal && !isReviewEvaluation && (
        <pre className="bg-white rounded p-3 text-xs overflow-auto max-h-48 mb-4 border">
          {JSON.stringify(data, null, 2)}
        </pre>
      )}

      <div className="mb-4">
        <label className="block text-sm font-medium text-gray-700 mb-1">
          Feedback (optional)
        </label>
        <textarea
          value={feedback}
          onChange={(e) => setFeedback(e.target.value)}
          rows={2}
          className="w-full border rounded-lg p-2 text-sm"
          placeholder="Add notes or feedback..."
        />
      </div>

      <div className="flex gap-3">
        {showRetry && (
          <button
            onClick={() => onRetry?.()}
            disabled={loading || retrying}
            className="px-4 py-2 bg-orange-600 text-white rounded-lg hover:bg-orange-700 disabled:opacity-50 text-sm font-medium"
          >
            {retrying ? 'Retrying...' : 'Retry evaluation'}
          </button>
        )}
        <button
          onClick={() => {
            const editedData: Record<string, unknown> = {};
            if (isSelectProblem && selectedProblemId) {
              editedData.problem_id = selectedProblemId;
            }
            if (isApproveProposal) {
              editedData.experiment = {
                tier: experimentTier,
                models: experimentTier >= 1 ? experimentModels : [],
                datasets: experimentTier >= 2 ? experimentDatasets : [],
                budget_usd: Number(experimentBudget) || 0,
              };
            }
            onSubmit(
              'approve',
              feedback,
              Object.keys(editedData).length > 0 ? editedData : undefined,
            );
          }}
          disabled={loading || (isSelectProblem && !selectedProblemId)}
          className="px-4 py-2 bg-green-600 text-white rounded-lg hover:bg-green-700 disabled:opacity-50 text-sm font-medium"
        >
          {loading ? 'Submitting...' : 'Approve'}
        </button>
        <button
          onClick={() => onSubmit('reject', feedback)}
          disabled={loading}
          className="px-4 py-2 bg-red-600 text-white rounded-lg hover:bg-red-700 disabled:opacity-50 text-sm font-medium"
        >
          Reject
        </button>
      </div>
    </div>
  );
}
