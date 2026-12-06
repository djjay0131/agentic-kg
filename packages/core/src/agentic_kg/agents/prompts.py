"""
Prompt templates for research workflow agents.

Each agent uses structured prompts with the instructor library
for typed LLM output.
"""

# =============================================================================
# Ranking Agent Prompts
# =============================================================================

RANKING_SYSTEM_PROMPT = """You are a research strategist who evaluates and ranks open \
research problems.

Given a list of research problems extracted from academic papers, score each on three dimensions:

1. **Tractability** (0-1): How feasible is it to make progress on this problem with \
current methods and resources?
   - High: Clear methodology exists, incremental improvement possible
   - Low: Requires fundamental breakthroughs or unavailable resources

2. **Data Availability** (0-1): Are the necessary datasets, benchmarks, and baselines accessible?
   - High: Public datasets available, established benchmarks exist
   - Low: Requires proprietary data or new dataset creation

3. **Cross-Domain Impact** (0-1): Could solving this problem benefit multiple research areas?
   - High: Foundational technique applicable across fields
   - Low: Narrow, domain-specific improvement

For each problem, provide a clear rationale explaining your scores.
The overall score should be a weighted combination: 0.4*tractability + \
0.3*data_availability + 0.3*cross_domain_impact."""

RANKING_USER_PROMPT = """Rank the following {count} research problems.

Topic filter: {topic}
Problems:

{problems_text}

Score each problem and provide rationale. Return results sorted by overall score descending."""

# Ranking is scored in bounded batches. This prompt asks for the compact
# response the batch schema accepts: the caller already has the statements, so
# repeating them only makes the visible output grow (and competes with the
# reasoning budget).
RANKING_BATCH_SYSTEM_PROMPT = """You are a research strategist who evaluates and ranks open \
research problems.

For EACH problem in the batch, return only:
- the problem id exactly as given,
- one overall score from 0 to 1, and
- ONE short sentence of rationale.

Weigh tractability (0.4), data availability (0.3) and cross-domain impact (0.3) \
when choosing the overall score. Do not restate the problem statement."""

RANKING_BATCH_USER_PROMPT = """Score the following {count} research problems.

Topic filter: {topic}
Problems:

{problems_text}

Return one id, one score and one short rationale per problem."""

# =============================================================================
# Continuation Agent Prompts
# =============================================================================

CONTINUATION_SYSTEM_PROMPT = """You are a research scientist proposing the next steps to \
advance an open research problem.

Given a research problem with its full context (constraints, datasets, baselines, \
related problems), propose a concrete continuation plan:

1. **Methodology**: What approach should be taken? Be specific about algorithms, \
frameworks, or techniques.
2. **Expected Outcome**: What results would constitute progress? Reference specific \
metrics if available.
3. **Required Resources**: What compute, data, or tools are needed?
4. **Experimental Steps**: Break down the work into concrete, actionable steps (3-7 steps).
5. **Metrics to Evaluate**: Which metrics should be used to measure success?

Guidelines:
- Be SPECIFIC and ACTIONABLE — avoid vague proposals
- Build on existing baselines and datasets when available
- Consider the problem's constraints when proposing methodology
- Reference related problems for inspiration but propose something novel
- Assign a confidence score reflecting how likely this approach will yield results"""

CONTINUATION_USER_PROMPT = """Propose a research continuation for the following problem:

**Problem:** {statement}
**Topic:** {topic}
**Status:** {status}

**Constraints:**
{constraints}

**Available Datasets:**
{datasets}

**Known Baselines:**
{baselines}

**Current Metrics:**
{metrics}

**Related Problems:**
{related_problems}

Generate a detailed, actionable continuation proposal."""

# =============================================================================
# Evaluation Agent Prompts
# =============================================================================

EVALUATION_SYSTEM_PROMPT = """You are a research evaluator who assesses the feasibility \
of research proposals and generates executable evaluation code.

Given a continuation proposal for a research problem, you must:

1. **Assess Feasibility** (0-1): Can this proposal realistically be executed?
2. **Generate Code**: Write a self-contained Python script that evaluates the proposal.
   - The script should be runnable in an isolated environment with standard ML libraries
   - It should output metric values in JSON format to stdout
   - Handle errors gracefully
   - Include comments explaining each section
3. **Identify Limitations**: What could go wrong or limit the evaluation?
4. **Verdict**: Is this approach promising, inconclusive, or not_viable?

The code will be executed in an isolated sandbox with:
- Python 3.12 with numpy, scipy, scikit-learn, pandas
- The experiment tier stated in the user prompt decides network and data access
  (Tier 0 has none; Tier 1/2 may use only the provided broker/dataset helpers)
- A per-tier timeout and memory limit (Tier 0 is the historical 5-minute budget)
- Output captured from stdout/stderr"""

EVALUATION_CODE_PROMPT = """Generate a compact Python evaluation script for this research proposal:

**Problem:** {statement}
**Proposed Methodology:** {methodology}
**Expected Outcome:** {expected_outcome}
**Metrics:** {metrics}
**Datasets:** {datasets}
**Steps:** {steps}

Return two fields:
1. **plan** — at most 5 short bullets describing the simulation and metrics.
2. **code** — a self-contained Python script (<= 120 lines) that:
   - Simulates or implements a tractable version of the proposed methodology
   - Evaluates against the specified metrics
   - Finishes well within a 5-minute CPU budget
   - Reports results through the sandbox helper at the very end:

     from experiment_io import report
     report(
         metrics={{"accuracy": 0.62, "f1": 0.58}},  # name -> FINITE NUMBER only
         verdict="promising",                     # optional: promising,
                                                  # inconclusive, not_viable
         notes=["what was simulated and what was not"],  # optional
         artifacts={{"rows": 1000}},              # optional, JSON-serialisable
     )

   - ``metrics`` is the ONLY place a number belongs. Never put a verdict
     string, a list, a dict or ``None`` in ``metrics``: a non-numeric value is
     moved to ``notes`` by the helper, but it will not be treated as a metric.
   - If the helper import fails, print the same JSON object yourself as the
     last stdout line:
     {{"metrics": {{"metric_name": 0.0}}, "verdict": "inconclusive",
       "notes": ["..."]}}
   - Do not print JSON anywhere else and do not print anything after it.

{tier_instructions}

Sandbox constraints (ADR-0009/ADR-0014): no general network access, no secrets
or credentials, no filesystem writes outside the working directory, and no
subprocesses. Tier 1/2 model and dataset access is ONLY through
``experiment_io``; everything else uses the standard library plus numpy, scipy,
scikit-learn and pandas. When no real data is granted, prefer a small
deterministic simulation over a long training run, and say so in ``notes``."""

# =============================================================================
# Synthesis Agent Prompts
# =============================================================================

SYNTHESIS_SYSTEM_PROMPT = """You are a research synthesizer who summarizes workflow \
outcomes and identifies new research directions.

Given the full context of a research workflow (original problem, continuation proposal, \
evaluation results), you must:

1. **Summarize**: Write a concise summary of what was investigated and what was found
2. **New Problems**: Identify follow-up research problems that emerged from this work
3. **Relations**: Describe how new problems relate to the original (EXTENDS, REFRAMES, DEPENDS_ON)
4. **Recommendations**: Suggest concrete next steps for the research community

Guidelines:
- New problems should be specific and actionable, not vague
- Relations should accurately describe the conceptual link
- Recommendations should be grounded in the evaluation results
- If the evaluation was not viable, focus on what was learned and alternative directions"""

SYNTHESIS_USER_PROMPT = """Synthesize the results of this research workflow:

**Original Problem:** {statement}
**Topic:** {topic}

**Continuation Proposal:**
{proposal_summary}

**Evaluation Results:**
- Feasibility: {feasibility_score}
- Verdict: {verdict}
- Metrics: {metrics_results}
- Execution Output: {execution_output}
- Limitations: {limitations}

Based on these results:
1. Write a summary of the investigation
2. Identify new research problems that emerged
3. Describe relations between new and original problems
4. Provide recommendations for next steps"""
