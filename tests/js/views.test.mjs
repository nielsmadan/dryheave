import assert from "node:assert/strict";
import { test } from "node:test";

import { installDom, matching, renderedText } from "./dom-shim.mjs";

installDom();

const {
  attemptDetail,
  attemptsTable,
  redGreenView,
  caseDetail,
  compareView,
  overview,
  progressView,
  resultsView,
  runList,
  stateCard,
  targetLine,
} = await import("../../src/dryheave/resources/viewer/views.mjs");

const BENCH = "e".repeat(64);
const CASE = "c".repeat(64);
const RUN = "a".repeat(32);

const attempt = {
  attempt_id: "attempt-1",
  trial_id: "trial-1",
  variant: "haiku",
  stage: "finished",
  mode: "offline-fixture",
  raw_evidence: "available",
  capture_id: null,
  quarantine_id: null,
  grading_id: null,
  pairing_id: null,
  current_exclusions: [],
  roles: [],
  result: null,
};

function report(extra = {}) {
  return {
    run_id: RUN,
    bench_id: BENCH,
    compatibility_id: null,
    durable_sequence: 4,
    scheduled_trials: 1,
    unstarted_trials: [],
    input_error: null,
    attempts: [attempt],
    groups: [],
    portable: false,
    omissions: [],
    limitations: [],
    ...extra,
  };
}

test("evidence content that is base64 carries the same note the patch view gets", () => {
  const nodes = attemptDetail(attempt, {
    dialogue: null,
    patch: null,
    evidence: {
      attempt_id: "attempt-1",
      grading_id: null,
      evidence_id: null,
      status: "ok",
      files: ["stderr.bin"],
      omissions: [],
      complete: true,
    },
    evidenceFile: {
      name: "stderr.bin",
      status: "ok",
      bytes: 3,
      sha256: "f".repeat(64),
      encoding: "base64",
      content: "AAEC",
    },
  });
  const text = renderedText(nodes);
  assert.match(text, /Content is not valid UTF-8; the exact bytes are shown base64-encoded\./);
  assert.match(text, /AAEC/);
});

test("utf-8 evidence content carries no base64 note", () => {
  const nodes = attemptDetail(attempt, {
    dialogue: null,
    patch: null,
    evidence: {
      attempt_id: "attempt-1",
      grading_id: null,
      evidence_id: null,
      status: "ok",
      files: ["stdout.txt"],
      omissions: [],
      complete: true,
    },
    evidenceFile: {
      name: "stdout.txt",
      status: "ok",
      bytes: 2,
      sha256: "f".repeat(64),
      encoding: "utf-8",
      content: "ok",
    },
  });
  assert.equal(/base64-encoded/.test(renderedText(nodes)), false);
});

function resultWithGrading(overrides = {}) {
  return {
    case_id: "c".repeat(64),
    graded_case_id: null,
    rubric_set: null,
    profile_id: null,
    simulated_user_id: null,
    scoring_id: null,
    criteria_id: null,
    outcome: "pass",
    outcome_reason: "all_met",
    counted: true,
    phase: "finished",
    not_counted_reasons: [],
    repetition: 1,
    seed: 1,
    created_at: null,
    accepted_turns: 1,
    agent_seconds: 1,
    setup_seconds: 1,
    previous_id: null,
    limitations: [],
    stop_reason: "done",
    agent_observation: "completed",
    evidence_complete: true,
    reviews: [],
    cheat_check: {
      input_integrity: "verified",
      capture_integrity: "verified",
      cleanup: "stopped",
      capture_complete: true,
      coverage: [],
      findings: [],
    },
    criteria: [
      {
        criterion_id: "quality",
        phase: null,
        must: false,
        source: "rubric",
        outcome: "pass",
        verdict: null,
        observation: "",
        evidence: "",
        score: 1,
        error: null,
        red_green: null,
        execution: null,
      },
      {
        criterion_id: "asked",
        phase: "fix",
        must: true,
        source: "judge",
        outcome: "pass",
        verdict: "met",
        observation: "The greeting asks first.",
        evidence: "greet.py:2",
        score: null,
        error: null,
        red_green: null,
        execution: null,
      },
    ],
    other_problems: [],
    metrics: [],
    criterion_account: null,
    roles: [],
    ...overrides,
  };
}

test("attemptDetail shows the judge's rationale for a criterion and each criterion's final verdict", () => {
  const agent = { ...attempt, result: resultWithGrading() };
  const reasoning = {
    attempt_id: "attempt-1",
    grading_id: null,
    status: "ok",
    criteria: [{ criterion_id: "quality", rationale: "Judged on its merits." }],
  };
  const text = renderedText(
    attemptDetail(agent, { reasoning, dialogue: null, patch: null, evidence: null, evidenceFile: null }, {}),
  );
  assert.match(text, /Judged on its merits\./);
  assert.match(text, /The greeting asks first\./);
  assert.match(text, /qualityrubricrubricpass–/);
  assert.match(text, /askedjudgemustpassmet/);
  assert.match(text, /askedmetunknown/);
  assert.equal(text.includes("reasoning not included"), false);
});

function lanes(overrides = {}) {
  return {
    attempt_id: "attempt-1",
    status: "ok",
    reason: null,
    reason_code: null,
    lanes: {
      run_id: RUN,
      attempt_id: "attempt-1",
      case_id: CASE,
      outcome: "fail",
      outcome_reason: "unmet",
      stop_reason: "done_check_passed",
      conversation: [
        { turn: 1, role: "user", text: "Fix the greeting.", author: "initial", origin: null },
        { turn: 1, role: "assistant", text: "Done.", author: null, origin: null },
        { turn: 2, role: "user", text: "No comma yet.", author: "simulated_user", origin: "c-fix" },
      ],
      behind_the_scenes: [
        {
          kind: "done_check",
          turn: 1,
          call_id: null,
          purpose: null,
          status: "completed",
          action: null,
          text: null,
          reason: null,
          cited: [],
          phase: null,
          handed: ["punctuation"],
          rejection: null,
          done_check_id: "i-1",
          call_ids: ["j-one", "j-two"],
          criteria: [{ criterion_id: "punctuation", verdict: "unmet", observation: "No comma.", evidence: "greet.py:2" }],
          detail: null,
        },
        {
          kind: "simulated_user",
          turn: 1,
          call_id: "c-fix",
          purpose: "nudge",
          status: "completed",
          action: "reply",
          text: "No comma yet.",
          reason: "The user tried it.",
          cited: ["punctuation"],
          phase: null,
          handed: ["punctuation"],
          rejection: null,
          done_check_id: null,
          criteria: [],
          detail: null,
        },
      ],
      gaps: {
        graded: true,
        criteria: [
          {
            criterion_id: "punctuation",
            must: true,
            phase: "fix",
            verdict: "unmet",
            user_knows: "Use a comma after Hello.",
            observation: "Still no comma.",
            evidence: "greet.py:2",
            source: "verifier",
          },
        ],
        other_problems: [],
        unreached_phases: [],
      },
      notes: [],
      ...overrides,
    },
  };
}

test("attemptDetail renders the three review lanes in order", () => {
  const nodes = attemptDetail(
    attempt,
    { review: lanes(), reasoning: null, dialogue: null, patch: null, evidence: null, evidenceFile: null },
    {},
  );
  const text = renderedText(nodes);
  assert.ok(text.indexOf("Conversation") < text.indexOf("Behind the scenes"));
  assert.ok(text.indexOf("Behind the scenes") < text.indexOf("Gaps"));
  assert.match(text, /turn 2 · user \(simulated user c-fix\)/);
  assert.match(text, /turn 1 · simulated user · nudge/);
  assert.match(text, /HandedpunctuationCitedpunctuation/);
  assert.match(text, /Done checki-1Judge callsj-one, j-twoStatuscompletedNot metpunctuation/);
  assert.match(text, /Judge callsj-one, j-two/);
  assert.match(text, /punctuationnot metNo comma\.greet\.py:2/);
  assert.match(text, /punctuation · not met/);
  assert.match(text, /WantedUse a comma after Hello\.SawStill no comma\./);
  assert.match(text, /fail \(not met\)/);
});

test("the review card says when lanes are empty or not graded", () => {
  const empty = lanes({
    conversation: [],
    behind_the_scenes: [],
    gaps: { graded: false, criteria: [], other_problems: [], unreached_phases: [] },
  });
  const text = renderedText(
    attemptDetail(attempt, { review: empty, reasoning: null, dialogue: null, patch: null, evidence: null, evidenceFile: null }, {}),
  );
  assert.match(text, /No conversation retained\./);
  assert.match(text, /Nothing happened behind the scenes\./);
  assert.match(text, /Not graded yet\./);
  const met = lanes({ gaps: { graded: true, criteria: [], other_problems: [], unreached_phases: [] } });
  assert.match(
    renderedText(attemptDetail(attempt, { review: met }, {})),
    /No gaps: every criterion was met and no other problems were found\./,
  );
});

test("attemptDetail lists feedback events in order and falls back without done checks", () => {
  const withoutFeedback = { ...attempt, result: resultWithGrading() };
  const emptyText = renderedText(
    attemptDetail(withoutFeedback, { reasoning: null, dialogue: null, patch: null, evidence: null, evidenceFile: null }, {}),
  );
  assert.match(emptyText, /No done checks are retained for this attempt\./);

  const feedback = {
    follow_ups: 2,
    delivered_follow_ups: 2,
    done_checks: 1,
    nudges: 1,
    dialogs_answered: 0,
    right_first_time: "passed",
    final_done_check: "passed",
    done_check_seconds: 5,
    events: [
      { follow_up_id: "review", kind: "follow_up", outcome: "sent", turn: 1, failed_criteria: [], call_ids: [], seconds: null },
      {
        follow_up_id: "check",
        kind: "done_check",
        outcome: "failed",
        turn: 1,
        failed_criteria: ["greeting"],
        call_ids: [],
        seconds: 2,
      },
      { follow_up_id: "check", kind: "done_check", outcome: "nudged", turn: 1, failed_criteria: ["greeting"], call_ids: [], seconds: null },
      { follow_up_id: "check", kind: "done_check", outcome: "passed", turn: 2, failed_criteria: [], call_ids: [], seconds: 3 },
    ],
  };
  const withFeedback = { ...attempt, result: resultWithGrading({ feedback }) };
  const text = renderedText(
    attemptDetail(withFeedback, { reasoning: null, dialogue: null, patch: null, evidence: null, evidenceFile: null }, {}),
  );
  assert.match(text, /Follow-up, done-check, nudge and dialog events in order\./);
  assert.match(text, /greeting/);
  assert.match(text, /nudged/);
  assert.match(text, /passed/);
});

test("attemptDetail keeps hostile judge rationale, criterion text and metric values inert", () => {
  const hostile = "<script>alert(1)</script>";
  const result = resultWithGrading({
    metrics: [
      {
        metrics_id: hostile,
        outcome: "ok",
        error: null,
        values: [{ metric_id: hostile, label: hostile, value: hostile, unit: hostile, better: hostile }],
      },
    ],
    other_problems: [hostile],
    criterion_account: {
      unaided_score: 1,
      user_replies: 1,
      nudge_rounds: 0,
      reached_phases: [hostile],
      unreached_phases: [],
      nudge_rounds_by_phase: [{ phase: hostile, rounds: 2, criterion_ids: [hostile] }],
      criteria: [
        { criterion_id: hostile, must: true, phase: hostile, credit: "unprompted", nudges: 0, mentioned: false, right_first_time: null, regressions: 0 },
      ],
    },
  });
  const agent = { ...attempt, result };
  const reasoning = {
    attempt_id: "attempt-1",
    grading_id: null,
    status: "ok",
    criteria: [{ criterion_id: "quality", rationale: hostile }],
  };
  const nodes = attemptDetail(
    agent,
    { reasoning, dialogue: null, patch: null, evidence: null, evidenceFile: null },
    {},
  );
  assert.ok(renderedText(nodes).includes(hostile));
  assert.ok(renderedText(nodes).includes(`${hostile}: 2 rounds (${hostile})`));
  const elements = matching(nodes, (node) => node.nodeName !== "#text");
  assert.equal(matching(elements, (node) => node.nodeName === "SCRIPT").length, 0);
  for (const node of elements) {
    for (const [name, value] of Object.entries(node.attributes ?? {})) {
      assert.equal(/^on/i.test(name), false, name);
      assert.equal(UNSAFE_ATTRS.has(name.toLowerCase()), false, name);
      assert.equal(/^\s*(javascript|data|vbscript):/i.test(value), false, `${name}=${value}`);
    }
  }
});

test("identity chips show the human label beside the immutable id", () => {
  const labels = { [BENCH]: ["nightly", "baseline"] };
  const chips = matching(overview(report(), labels), (node) =>
    (node.className ?? "").split(" ").includes("chip"),
  );
  const bench = chips.find((chip) => chip.textContent.includes(BENCH));
  assert.ok(bench);
  assert.match(bench.textContent, /nightly, baseline/);
  assert.match(bench.textContent, new RegExp(BENCH));
  assert.equal(bench.getAttribute("title"), `bench: ${BENCH} (label nightly, baseline)`);
  const run = chips.find((chip) => chip.textContent.includes(RUN));
  assert.ok(run);
  assert.equal(run.getAttribute("title"), `run: ${RUN}`);
});

test("identity chips invent no label when the store records none", () => {
  const chips = matching(overview(report(), {}), (node) =>
    (node.className ?? "").split(" ").includes("chip"),
  );
  const bench = chips.find((chip) => chip.textContent.includes(BENCH));
  assert.equal(bench.textContent, `bench${BENCH}`);
  assert.equal(matching(chips, (node) => node.className === "chip-name").length, 0);
});

test("the run list and the focused target line show labels with their ids", () => {
  const rows = [
    { run_id: RUN, bench_id: BENCH, created_at: null, truncated: false, error: null },
  ];
  const labelled = renderedText(runList(rows, null, { [BENCH]: ["nightly"] }));
  assert.match(labelled, /bench nightly/);
  assert.match(labelled, new RegExp(RUN));
  assert.equal(/nightly/.test(renderedText(runList(rows, null, {}))), false);
  assert.equal(
    targetLine({ target: { kind: "report", id: "b".repeat(64) } }, { ["b".repeat(64)]: ["import"] }),
    `Focused report: ${"b".repeat(64)} (label import)`,
  );
  assert.equal(
    targetLine({ target: { kind: "run", id: RUN } }, {}),
    `Focused run: ${RUN}`,
  );
});

function redGreen(unreadable) {
  return {
    run_id: RUN,
    bench_id: BENCH,
    input_error: null,
    red_green: {},
    unreadable_cases: unreadable,
  };
}

test("the red/green view lists each frozen case's record and names unreadable cases", () => {
  const entries = [
    {
      red_green_id: "1".repeat(64),
      case_id: CASE,
      verification: "verified",
      status: "passed",
      created_at: null,
      evidence_complete: true,
      omissions: [],
      reason: null,
    },
  ];
  const view = redGreenView(redGreen(["d".repeat(64)]), entries, { [CASE]: ["task"] });
  const text = renderedText(view);
  assert.match(text, new RegExp(`${CASE} \\(label task\\)`));
  assert.match(text, /passed/);
  assert.match(text, new RegExp(`Unreadable frozen case\\(s\\): ${"d".repeat(64)}`));
  assert.match(renderedText(redGreenView(redGreen([]), [], {})), /No red\/green record matched/);
});

const HOSTILE = [
  "<script>alert(1)</script>",
  "<img src=x onerror=alert(1)>",
  "javascript:alert(1)",
  "data:text/html,<script>alert(1)</script>",
  "\uD800",
  "innerHTML",
  '"><svg onload=alert(1)>',
  "</pre><iframe src=javascript:alert(1)>",
];

const SAFE_TAGS = new Set([
  "SECTION", "DIV", "P", "SPAN", "CODE", "PRE", "UL", "OL", "LI", "DL", "DT", "DD",
  "TABLE", "CAPTION", "THEAD", "TBODY", "TR", "TH", "TD", "BUTTON",
  "H1", "H2", "H3", "H4", "H5", "H6",
]);

const UNSAFE_ATTRS = new Set([
  "href", "src", "srcdoc", "style", "action", "formaction", "xlink:href", "background", "data",
]);

function payloads(mark) {
  let seen = 0;
  return () => {
    const value = mark(seen);
    seen += 1;
    return value;
  };
}

function fixtures(next) {
  const distribution = { count: 2, unknown: 1, minimum: 1, median: 2, maximum: 3, mean: 2, stdev: 1 };
  const record = () => ({
    identity: next(),
    observed_model: next(),
    requested_model: next(),
    model_basis: next(),
    cost: 1.5,
    currency: next(),
    cost_kind: next(),
    price_version: next(),
    price_date: next(),
    reason: next(),
    raw_evidence_sha256: next(),
  });
  const role = () => ({
    role: next(),
    coverage: next(),
    known_cost: 2.5,
    currency: next(),
    known_tokens: {
      uncached_input: 1,
      cache_read: 2,
      cache_write: 3,
      output: 4,
      reasoning: 5,
      provenance: next(),
    },
    reasons: [next()],
    records: [record()],
  });
  const group = () => ({
    variant: next(),
    mode: next(),
    scheduled_trials: 2,
    attempts: 2,
    completed: 2,
    scored: 2,
    counted: 1,
    counted_passes: 1,
    counted_completion_rate: 0.5,
    cheat_check_excluded: 1,
    agents_reporting_completion: 1,
    not_counted_reasons: { [next()]: 1 },
    durations: distribution,
    input_tokens: distribution,
    output_tokens: distribution,
    accepted_turns: distribution,
    costs: distribution,
    known_spend_by_currency: { USD: 1 },
    unknown_cost_records: 1,
    partial_cost_attempts: 1,
  });
  const result = {
    case_id: next(),
    profile_id: next(),
    simulated_user_id: next(),
    scoring_id: next(),
    criteria_id: next(),
    outcome: next(),
    outcome_reason: next(),
    counted: false,
    phase: next(),
    not_counted_reasons: [next()],
    repetition: 1,
    seed: 2,
    created_at: next(),
    accepted_turns: 3,
    agent_seconds: 1.5,
    setup_seconds: 0.5,
    previous_id: next(),
    limitations: [next()],
    stop_reason: next(),
    agent_observation: next(),
    evidence_complete: false,
    reviews: [
      {
        finding_id: next(),
        decision: next(),
        reviewer: next(),
        reason: next(),
        reviewed_at: next(),
      },
    ],
    cheat_check: {
      input_integrity: next(),
      capture_integrity: next(),
      cleanup: next(),
      capture_complete: false,
      coverage: [next()],
      findings: [
        {
          finding_id: next(),
          rule_id: next(),
          confidence: next(),
          description: next(),
          evidence_hash: next(),
        },
      ],
    },
    criteria: [
      {
        criterion_id: next(),
        phase: "fix",
        must: true,
        source: next(),
        outcome: next(),
        verdict: "unmet",
        observation: next(),
        evidence: next(),
        score: 0.5,
        error: next(),
        red_green: next(),
        execution: {
          execution_observed: true,
          returncode: 0,
          process_outcome: next(),
          elapsed_seconds: 1,
          stdout_sha256: next(),
          stderr_sha256: next(),
        },
      },
    ],
    roles: [role()],
  };
  const agent = {
    attempt_id: next(),
    trial_id: next(),
    variant: next(),
    stage: next(),
    mode: next(),
    raw_evidence: next(),
    capture_id: next(),
    quarantine_id: next(),
    grading_id: next(),
    pairing_id: next(),
    current_exclusions: [next()],
    roles: [role()],
    result,
  };
  return {
    attempt: agent,
    report: {
      run_id: next(),
      bench_id: next(),
      compatibility_id: next(),
      durable_sequence: 3,
      scheduled_trials: 2,
      unstarted_trials: [next()],
      input_error: next(),
      attempts: [agent],
      groups: [group()],
      portable: true,
      omissions: [next()],
      limitations: [next()],
    },
    details: {
      dialogue: {
        status: next(),
        reason: next(),
        reason_code: next(),
        capture_id: next(),
        quarantine_id: next(),
        quarantined: true,
        interaction_coverage: next(),
        capture_errors: [next()],
        evidence_omissions: [next()],
        messages: [{ role: next(), text: next() }],
      },
      patch: {
        status: next(),
        reason: next(),
        reason_code: next(),
        name: next(),
        workspace_complete: false,
        bytes: 12,
        sha256: next(),
        encoding: "base64",
        omissions: [{ path: next(), reason: next(), intentional: false }],
        content: next(),
      },
      evidence: {
        status: next(),
        reason: next(),
        reason_code: next(),
        grading_id: next(),
        evidence_id: next(),
        files: [next()],
        omissions: [next()],
        complete: false,
      },
      review: {
        attempt_id: next(),
        status: "ok",
        reason: null,
        reason_code: null,
        lanes: {
          run_id: next(),
          attempt_id: next(),
          case_id: next(),
          outcome: next(),
          outcome_reason: next(),
          stop_reason: next(),
          conversation: [{ turn: 1, role: next(), text: next(), author: next(), origin: next() }],
          behind_the_scenes: [
            {
              kind: next(),
              turn: 2,
              call_id: next(),
              purpose: next(),
              status: next(),
              action: next(),
              text: next(),
              reason: next(),
              cited: [next()],
              phase: next(),
              handed: [next()],
              rejection: next(),
              done_check_id: next(),
              criteria: [
                { criterion_id: next(), verdict: next(), observation: next(), evidence: next() },
              ],
              detail: next(),
            },
          ],
          gaps: {
            graded: true,
            criteria: [
              {
                criterion_id: next(),
                must: true,
                phase: next(),
                verdict: next(),
                user_knows: next(),
                observation: next(),
                evidence: next(),
                source: next(),
              },
            ],
            other_problems: [next()],
            unreached_phases: [next()],
          },
          notes: [next()],
        },
      },
      evidenceFile: {
        name: next(),
        status: next(),
        reason: next(),
        reason_code: next(),
        bytes: 4,
        sha256: next(),
        encoding: "base64",
        content: next(),
      },
    },
    progress: {
      run_id: next(),
      bench_id: next(),
      created_at: next(),
      durable_sequence: 4,
      mode: next(),
      attempts: [
        {
          attempt_id: next(),
          trial_id: next(),
          stage: next(),
          capture_id: next(),
          quarantine_id: next(),
          grading_id: next(),
        },
      ],
    },
    redGreen: {
      view: {
        run_id: next(),
        bench_id: next(),
        input_error: next(),
        red_green: {},
        unreadable_cases: [next()],
      },
      entries: [
        {
          red_green_id: next(),
          case_id: next(),
          verification: next(),
          status: next(),
          created_at: next(),
          evidence_complete: false,
          omissions: [next()],
          reason: next(),
        },
      ],
    },
    comparison: {
      before: next(),
      after: next(),
      before_input: next(),
      after_input: next(),
      before_reference: next(),
      after_reference: next(),
      before_variant: next(),
      after_variant: next(),
      paired_count: 1,
      excluded_before: 1,
      excluded_after: 0,
      before_sequence: 2,
      after_sequence: 3,
      pairs: [
        {
          case_id: next(),
          repetition: 1,
          before_attempt: next(),
          after_attempt: next(),
          before_outcome: next(),
          after_outcome: next(),
          verdict_changes: { [next()]: [next(), next()] },
          criterion_changes: { [next()]: [next(), next()] },
        },
      ],
      before_metrics: [group()],
      after_metrics: [group()],
      limitations: [next()],
    },
    rows: [
      {
        run_id: next(),
        created_at: next(),
        mode: next(),
        bench_id: next(),
        error: next(),
        truncated: true,
        durable_sequence: null,
        observed_events: 2,
        attempts: 2,
        finished: 1,
      },
    ],
    session: { target: { kind: next(), id: next() } },
  };
}

function render(data) {
  return [
    ...overview(data.report, {}),
    attemptsTable([data.attempt], data.attempt.attempt_id),
    ...attemptDetail(data.attempt, data.details, {}),
    ...progressView(data.progress, {}),
    ...redGreenView(data.redGreen.view, data.redGreen.entries, {}),
    ...compareView(data.comparison, {}),
    runList(data.rows, data.rows[0].run_id, {}),
    stateCard("error", data.report.input_error),
  ];
}

function tagCounts(nodes) {
  const counts = {};
  for (const node of matching(nodes, (item) => item.nodeName !== "#text")) {
    counts[node.nodeName] = (counts[node.nodeName] ?? 0) + 1;
  }
  return counts;
}

test("hostile response strings reach the page as text and create no element node", () => {
  const safe = fixtures(payloads((index) => `benign-${index}`));
  const hostile = fixtures(payloads((index) => HOSTILE[index % HOSTILE.length]));
  const safeTree = render(safe);
  const hostileTree = render(hostile);
  assert.deepEqual(tagCounts(hostileTree), tagCounts(safeTree));
  const text = renderedText(hostileTree);
  for (const payload of HOSTILE) {
    assert.ok(text.includes(payload), payload);
  }
  const carriers = matching(hostileTree, (node) =>
    HOSTILE.some((payload) => (node.value ?? "").includes(payload)),
  );
  assert.ok(carriers.length >= HOSTILE.length);
  for (const carrier of carriers) {
    assert.equal(carrier.nodeName, "#text");
  }
});

test("only inert tags are created and no handler, url or style attribute is produced", () => {
  const hostile = fixtures(payloads((index) => HOSTILE[index % HOSTILE.length]));
  const nodes = matching(render(hostile), (node) => node.nodeName !== "#text");
  assert.ok(nodes.length > 0);
  for (const node of nodes) {
    assert.ok(SAFE_TAGS.has(node.nodeName), node.nodeName);
    for (const [name, value] of Object.entries(node.attributes)) {
      assert.equal(/^on/i.test(name), false, name);
      assert.equal(UNSAFE_ATTRS.has(name.toLowerCase()), false, name);
      assert.equal(/^\s*(javascript|data|vbscript):/i.test(value), false, `${name}=${value}`);
    }
  }
});

test("the focused target line quotes a hostile identity without markup", () => {
  const hostile = fixtures(payloads((index) => HOSTILE[index % HOSTILE.length]));
  const line = targetLine(hostile.session, {});
  assert.equal(typeof line, "string");
  assert.ok(line.includes(hostile.session.target.id));
  const node = stateCard("error", line);
  assert.equal(renderedText(node), line);
  assert.equal(matching(node, (item) => item.nodeName === "SCRIPT").length, 0);
});

test("an unparsable hostile timestamp is rendered as text by the real view path", () => {
  const rows = [
    {
      run_id: "a".repeat(32),
      created_at: "<script>alert(1)</script>",
      mode: "offline-fixture",
      bench_id: BENCH,
      error: null,
      truncated: false,
      durable_sequence: 1,
      observed_events: 1,
      attempts: 1,
      finished: 1,
    },
  ];
  const tree = runList(rows, null, {});
  assert.ok(renderedText(tree).includes("<script>alert(1)</script>"));
  assert.equal(matching(tree, (node) => node.nodeName === "SCRIPT").length, 0);
});

const distribution = { count: 2, unknown: 0, minimum: 1, median: 2, maximum: 3, mean: 2, stdev: 1 };

function group(variant, extra = {}) {
  return {
    variant,
    mode: "native",
    scheduled_trials: 2,
    attempts: 2,
    completed: 2,
    scored: 2,
    counted: 2,
    counted_passes: 1,
    counted_completion_rate: 0.5,
    cheat_check_excluded: 0,
    agents_reporting_completion: 1,
    not_counted_reasons: {},
    durations: distribution,
    input_tokens: distribution,
    output_tokens: distribution,
    accepted_turns: distribution,
    costs: distribution,
    known_spend_by_currency: { USD: 1 },
    unknown_cost_records: 0,
    partial_cost_attempts: 0,
    ...extra,
  };
}

test("resultsView reports an empty state when a report has no variant groups", () => {
  const nodes = resultsView(report({ groups: [] }), {});
  assert.ok(renderedText(nodes).includes("no variant groups"));
});

test("resultsView renders old-shape groups as not measured rather than crash", () => {
  const nodes = resultsView(report({ groups: [group("haiku")] }), {});
  const text = renderedText(nodes);
  assert.match(text, /No credit results are retained for any variant/);
  assert.match(text, /No criterion results are retained for any variant/);
  assert.match(text, /No case metrics are retained/);
  assert.match(text, /Total input tokens \(all retained attempts, retries included\)[^|]*unknown/);
  assert.match(text, /Unaided score/);
});

test("resultsView renders the backend's group price basis and criterion summary", () => {
  const haiku = group("haiku", {
    price_basis: {
      kinds: [["estimated", 2]],
      bases: [["observed", 2]],
      currencies: ["USD"],
      versions: ["v1"],
      dates: ["2026-10-01"],
    },
    credit: {
      attempts: 2,
      outcomes: { fail: 1, pass: 1 },
      outcome_reasons: { all_met: 1, unmet: 1 },
      pass_rate: 0.5,
      unaided_score: distribution,
      nudge_rounds: distribution,
      unreached_attempts: 0,
      other_problems: 3,
      criteria: [
        {
          case_id: CASE,
          criterion_id: "budget",
          must: true,
          phase: "fix",
          attempts: 2,
          met: 1,
          unmet: 1,
          unclear: 0,
          disputed: 0,
          unprompted: 0,
          mentioned: 1,
          nudged: 0,
          missed: 1,
          unreached: 0,
          nudged_attempts: 1,
          nudged_rate: 0.5,
          right_first_time_met: 0,
          first_checked: 2,
          right_first_time_met_rate: 0,
          regressions: 0,
        },
      ],
    },
  });
  const text = renderedText(resultsView(report({ groups: [haiku] }), {}));
  assert.match(text, /cost kinds estimated×2 · model basis observed×2 · currencies USD · price tables v1/);
  assert.match(text, /sd 1\.0000 USD/);
  assert.match(text, /fail 1, pass 1 \(all met 1, not met 1\)/);
  assert.match(text, /met 1\/2 · unprompted 0, mentioned 1, nudged 0, missed 1, unreached 0 · nudged in 50\.0%/);
  const rows = matching(resultsView(report({ groups: [haiku] }), {}), (node) => node.nodeName === "TR")
    .map((row) => renderedText([row]));
  assert.ok(rows.includes("Other problems3"));
});

test("attemptsTable shows each attempt's reported counting", () => {
  const text = renderedText(attemptsTable([{ ...attempt, counting: "ungraded" }], null));
  assert.match(text, /ungraded/);
});

test("resultsView compares multiple variants side by side and marks missing ones not measured", () => {
  const haiku = group("haiku", {
    criteria: [{ case_id: CASE, criterion_id: "quality", passes: 1, graded: 1, scores: distribution }],
    metrics: [
      { case_id: CASE, metric_id: "changed_lines", label: "Changed lines", unit: "lines", values: distribution },
    ],
  });
  const opus = group("opus");
  const nodes = resultsView(report({ groups: [haiku, opus] }), {});
  const text = renderedText(nodes);
  assert.match(text, /haiku/);
  assert.match(text, /opus/);
  assert.match(text, /quality/);
  assert.match(text, /not measured/);
  const caseButtons = matching(nodes, (node) => node.getAttribute?.("data-case") === CASE);
  assert.ok(caseButtons.length > 0);
});

test("resultsView keeps hostile criterion, criterion and metric ids as text", () => {
  const hostile = "<script>alert(1)</script>";
  const haiku = group("haiku", {
    criteria: [{ case_id: CASE, criterion_id: hostile, passes: 1, graded: 1, scores: distribution }],
    credit: {
      attempts: 1,
      outcomes: { pass: 1 },
      outcome_reasons: {},
      pass_rate: 1,
      unaided_score: distribution,
      nudge_rounds: distribution,
      unreached_attempts: 0,
      other_problems: 0,
      criteria: [
        {
          case_id: CASE,
          criterion_id: hostile,
          must: true,
          phase: hostile,
          attempts: 1,
          met: 1,
          unmet: 0,
          unclear: 0,
          disputed: 0,
          unprompted: 1,
          mentioned: 0,
          nudged: 0,
          missed: 0,
          unreached: 0,
          nudged_attempts: 0,
          nudged_rate: 0,
          right_first_time_met: 0,
          first_checked: 0,
          right_first_time_met_rate: null,
          regressions: 0,
        },
      ],
    },
    metrics: [{ case_id: CASE, metric_id: hostile, label: hostile, unit: null, values: distribution }],
  });
  const nodes = resultsView(report({ groups: [haiku] }), {});
  assert.ok(renderedText(nodes).includes(hostile));
  assert.equal(matching(nodes, (node) => node.nodeName === "SCRIPT").length, 0);
});

function caseView(extra = {}) {
  return {
    case_id: CASE,
    title: "Fix the greeting",
    opening_prompt: "Fix the greeting; ask which punctuation to use.",
    phases: ["fix", "docs"],
    criteria: [
      {
        criterion_id: "greeting",
        must: true,
        phase: "fix",
        user_knows: "The greeting prints the expected text.",
        user_volunteers: false,
        pass_if: null,
        verifier: { argv: ["python3", "{verifier}/check.py"], cwd: ".", timeout_seconds: 60, max_output_bytes: 1024, environment: [] },
      },
      {
        criterion_id: "punctuation",
        must: false,
        phase: "docs",
        user_knows: "Use a comma.",
        user_volunteers: true,
        pass_if: "The README shows Hello, NAME.",
        verifier: null,
      },
    ],
    background: ["The team likes commas."],
    follow_ups: [{ follow_up_id: "fix-follow-up-1", phase: "fix", prompt: "/review the change", if_asked: null, slash: true }],
    rubrics: [
      { criterion_id: "quality", rubric: "The greeting keeps its interface.", origin: "case" },
      { criterion_id: "code-quality", rubric: "Default code quality rubric.", origin: "default" },
    ],
    skip_defaults: ["test-quality"],
    metrics: [
      {
        metrics_id: "greeting-metrics",
        description: "Measure how the final greeting differs from the baseline.",
        command: { argv: ["python3", "measure.py"], cwd: ".", timeout_seconds: 60, max_output_bytes: 1024, environment: [] },
      },
    ],
    limits: { agent_seconds: 180, setup_seconds: 120 },
    required_tools: ["edit"],
    repository_id: "r".repeat(64),
    voice_id: "p".repeat(64),
    starting_commit: "f".repeat(40),
    solution_patch: true,
    ...extra,
  };
}

test("caseDetail renders phases, criteria with kinds and checks, follow-ups, rubrics and metrics", () => {
  const nodes = caseDetail(caseView(), {});
  const text = renderedText(nodes);
  assert.match(text, /Fix the greeting/);
  assert.match(text, /fix \u2192 docs/);
  const rows = matching(nodes, (node) => node.nodeName === "TR").map((row) => renderedText([row]));
  assert.ok(rows.includes("greetingmustfixwhen askedThe greeting prints the expected text.verifier: python3 {verifier}/check.py"));
  assert.ok(rows.includes("punctuationnice-to-havedocsvolunteersUse a comma.The README shows Hello, NAME."));
  assert.match(text, /Background the simulated user may mention: The team likes commas\./);
  assert.ok(rows.includes("fix-follow-up-1fixslash command/review the change"));
  assert.ok(rows.includes("code-qualitydefaultDefault code quality rubric."));
  assert.match(text, /Skipped default rubrics: test-quality\./);
  assert.match(text, /greeting-metrics/);
  assert.match(text, /measure\.py/);
});

test("caseDetail reports an empty state without a case and keeps hostile text inert", () => {
  const empty = caseDetail(null, {});
  assert.ok(renderedText(empty).includes("case ID"));
  const hostile = "<script>alert(1)</script>";
  const nodes = caseDetail(
    caseView({
      title: hostile,
      opening_prompt: hostile,
      criteria: [
        { criterion_id: "x", must: true, phase: "fix", user_knows: hostile, user_volunteers: false, pass_if: hostile, verifier: null },
      ],
      follow_ups: [{ follow_up_id: "fix-follow-up-1", phase: "fix", prompt: hostile, if_asked: null, slash: false }],
    }),
    {},
  );
  assert.ok(renderedText(nodes).split(hostile).length - 1 >= 5);
  assert.ok(renderedText(nodes).includes(hostile));
  assert.equal(matching(nodes, (node) => node.nodeName === "SCRIPT").length, 0);
});

test("resultsView opens with an agent summary of each variant and its latest attempts", () => {
  const measures = { turns: 2, seconds: 269.5, tokens: 1548589, cost: 0.906648, currency: "USD" };
  const sonnet = group("sonnet-high", {
    topline: { attempts: 1, ...measures, passes: 0, graded: 1, unaided_score: 0.75, nudge_rounds: 2 },
  });
  const latest = {
    ...attempt,
    attempt_id: "a-4ff975651a324a13893fb9edf14b4bef",
    variant: "sonnet-high",
    topline: {
      latest: true,
      ...measures,
      outcome: "fail",
      outcome_reason: "budget_exhausted",
      unaided_score: 0.75,
      nudge_rounds: 2,
    },
  };
  const retried = { ...latest, attempt_id: "a-103f02dc00", topline: { ...latest.topline, latest: false } };
  const nodes = resultsView(report({ groups: [sonnet], attempts: [retried, latest] }), {});
  const rows = matching(nodes[0], (node) => node.nodeName === "TR").map((row) => renderedText(row));
  assert.deepEqual(rows, [
    "Variant / attemptOutcomeUnaided scoreTurnsRight first timeNudge roundsFollow-upsTimeTokensCost",
    "sonnet-high · mean of 10/10.752–2.00–4m 30s1.55M$0.91",
    "a-4ff97565…✗ budget exhausted0.752–2–4m 30s1.55M$0.91",
  ]);
  const tones = matching(nodes[0], (node) => node.nodeName === "TD" && /check/.test(node.className)).map(
    (node) => node.className,
  );
  assert.deepEqual(tones, ["check fail", "check fail"]);
  assert.equal(renderedText(nodes[0]).startsWith("Summary"), true);
});

test("resultsView ends the summary with each case's baseline row and its budget", () => {
  const measures = { turns: 4, seconds: 60, tokens: 1000, cost: 1.5, currency: "USD" };
  const topline = (passes) => ({ attempts: 1, ...measures, passes, graded: 1, unaided_score: 1, nudge_rounds: 0 });
  const sonnet = group("sonnet-high", { topline: topline(0) });
  const baseline = (caseId) => ({
    case_id: caseId,
    run_id: RUN,
    label: "baseline (n=1)",
    budget: { max_turns: 60, max_user_replies: 40, max_done_checks: 20 },
    group: group("baseline", { topline: topline(1) }),
  });
  const baselines = [baseline("c".repeat(64)), baseline("d".repeat(64))];
  const nodes = resultsView(report({ groups: [sonnet], attempts: [], baselines }), {});
  const rows = matching(nodes[0], (node) => node.nodeName === "TR").map((row) => renderedText(row));
  assert.equal(rows.length, 4);
  assert.ok(
    rows[2].startsWith(
      "baseline (n=1) · baseline for case cccccccc… · budget 60 turns, 40 simulated user replies, 20 done checks",
    ),
    rows[2],
  );
  assert.ok(rows[3].startsWith("baseline (n=1) · baseline for case dddddddd"), rows[3]);
});

test("resultsView notes each case without a baseline under the summary", () => {
  const topline = { attempts: 1, turns: 4, passes: 1, graded: 1, unaided_score: 1, nudge_rounds: 0 };
  const nodes = resultsView(
    report({ groups: [group("sonnet-high", { topline })], attempts: [], skipped_baselines: ["e".repeat(64)] }),
    {},
  );
  assert.match(
    renderedText(nodes[0]),
    /No baseline: case untested, default budgets\. \(case eeeeeeee/,
  );
});

test("resultsView renders feedback topline cells matching the Python renderer's cells", () => {
  const measures = { turns: 2, seconds: 15, tokens: 1000, cost: 1.5, currency: "USD" };
  const sonnet = group("sonnet-high", {
    topline: {
      attempts: 1,
      ...measures,
      passes: 1,
      graded: 1,
      right_first_time_passes: 1,
      right_first_time_attempts: 1,
      nudge_rounds: 1,
      follow_ups_delivered: 1,
      follow_ups_declared: 1,
    },
  });
  const latest = {
    ...attempt,
    attempt_id: "a-4ff975651a324a13893fb9edf14b4bef",
    variant: "sonnet-high",
    topline: {
      latest: true,
      ...measures,
      outcome: "pass",
      outcome_reason: "all_met",
      right_first_time: "passed",
      nudge_rounds: 1,
      follow_ups: "2/2",
    },
  };
  const nodes = resultsView(report({ groups: [sonnet], attempts: [latest] }), {});
  const rows = matching(nodes[0], (node) => node.nodeName === "TR").map((row) => renderedText(row));
  assert.deepEqual(rows, [
    "Variant / attemptOutcomeUnaided scoreTurnsRight first timeNudge roundsFollow-upsTimeTokensCost",
    "sonnet-high · mean of 11/1–21/11.001/115s1.0k$1.50",
    "a-4ff97565…✓–2✓12/215s1.0k$1.50",
  ]);
  const tones = matching(nodes[0], (node) => node.nodeName === "TD" && /check/.test(node.className)).map(
    (node) => node.className,
  );
  assert.deepEqual(tones, ["check pass", "check pass", "check pass", "check pass", "check pass"]);
});
