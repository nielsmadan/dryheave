import { badge, block, bullets, caseLink, definitions, el, heading, idChip, note, section, table } from "./dom.mjs";
import { NO_VARIANT } from "./filters.mjs";
import {
  DONE_CHECK_CLASSES,
  DONE_CHECK_MARKS,
  OUTCOME_CLASSES,
  OUTCOME_MARKS,
  TOPLINE_LEGEND,
  reportWord,
  UNKNOWN,
  describeCheatCheck,
  describeRedGreen,
  describeCompletion,
  describeCoverage,
  describeDetail,
  describeGroup,
  describePairing,
  describePriceBasis,
  describeRole,
  describeRoleTotal,
  describeRunRow,
  describeSpend,
  attemptRoles,
  contentNotes,
  formatBytes,
  formatCost,
  formatCount,
  formatDistribution,
  formatDuration,
  formatMetricValue,
  formatMoney,
  formatNumber,
  formatRate,
  formatSeconds,
  formatTimestamp,
  formatTokens,
  formatTurns,
  groupDefinitions,
  groupLabel,
  labelNames,
  labelledId,
  priceBasis,
  reasoningMap,
  roleTotals,
  shortId,
  tokenLines,
} from "./format.mjs";

const STATE_TEXT = {
  loading: "Loading…",
  empty: "Nothing retained here.",
  error: "The viewer could not answer this request.",
};

export function stateCard(kind, message) {
  return el("section", { className: `card state state-${kind}`, attrs: { role: "status" } }, [
    el("p", { className: "state-text", text: message ?? STATE_TEXT[kind] ?? UNKNOWN }),
  ]);
}

export function runList(rows, selectedId, labels) {
  const list = el("ul", { className: "runs", attrs: { "aria-label": "Retained runs" } });
  for (const row of rows) {
    const selected = row.run_id === selectedId;
    const button = el(
      "button",
      {
        className: selected ? "run selected" : "run",
        attrs: {
          type: "button",
          "data-run": row.run_id,
          "aria-current": selected ? "true" : null,
        },
      },
      [
        el("code", { className: "run-id", text: row.run_id }),
        el("span", { className: "run-when", text: formatTimestamp(row.created_at) }),
        el("span", {
          className: row.error ? "run-detail corrupt" : "run-detail",
          text: describeRunRow(row),
        }),
      ],
    );
    const names = labelNames(labels, row.bench_id);
    if (names.length > 0) {
      button.append(el("span", { className: "run-name", text: `bench ${names.join(", ")}` }));
    }
    if (row.truncated) {
      button.append(badge("truncated prefix", "warn"));
    }
    if (row.error) {
      button.append(badge("unreadable", "bad"));
    }
    list.append(el("li", {}, [button]));
  }
  return list;
}

function groupsTable(groups) {
  return table(
    "Variant groups: finished, scored and counted are distinct populations.",
    [
      "Group",
      "Scheduled",
      "Attempts",
      "Finished",
      "Scored",
      "Counted",
      "Counted passes",
      "Completion rate",
      "Cheat-check excluded",
      "Agents claiming completion",
    ],
    groups.map((group) => [
      groupLabel(group),
      formatCount(group.scheduled_trials),
      formatCount(group.attempts),
      formatCount(group.completed),
      formatCount(group.scored),
      formatCount(group.counted),
      formatCount(group.counted_passes),
      group.counted_completion_rate === null
        ? "unknown (no counted attempts)"
        : `${(group.counted_completion_rate * 100).toFixed(1)}%`,
      formatCount(group.cheat_check_excluded),
      formatCount(group.agents_reporting_completion),
    ]),
  );
}

function groupCard(group) {
  const reasons = Object.entries(group.not_counted_reasons ?? {}).sort((left, right) =>
    left[0] < right[0] ? -1 : 1,
  );
  return section(`Group ${groupLabel(group)}`, [
    note(describeGroup(group)),
    note(describeSpend(group), "note spend"),
    definitions(groupDefinitions(group)),
    reasons.length === 0
      ? note("No reasons recorded for attempts that were not counted.")
      : table(
          "Not counted reasons",
          ["Reason", "Attempts"],
          reasons.map(([reason, count]) => [reason, String(count)]),
        ),
  ]);
}

function roleTotalsCard(attempts) {
  const totals = roleTotals(attempts);
  if (totals.length === 0) {
    return section("Role usage and cost", [
      note("No role accounting is retained for these attempts."),
    ]);
  }
  return section("Role usage and cost", [
    note("Spend covers every retained attempt, including superseded retries."),
    ...totals.flatMap((total) => [
      heading(4, total.role),
      note(describeRoleTotal(total)),
      note(describePriceBasis(priceBasis(total.records)), "note price"),
    ]),
  ]);
}

export function overview(report, labels) {
  const chip = (label, value) => idChip(label, value, labelNames(labels, value));
  const children = [
    section("Report", [
      el("p", { className: "chips" }, [
        chip("run", report.run_id),
        chip("bench", report.bench_id),
        chip("compatibility", report.compatibility_id),
      ]),
      definitions([
        ["Durable sequence", formatCount(report.durable_sequence)],
        ["Scheduled trials", formatCount(report.scheduled_trials)],
        ["Retained attempts", formatCount(report.attempts.length)],
        ["Portable report", report.portable ? "yes" : "no"],
        [
          "Unstarted trials",
          report.unstarted_trials.length === 0
            ? "none"
            : report.unstarted_trials.join(", "),
        ],
      ]),
      report.input_error ? note(`Input error: ${report.input_error}`, "note bad") : null,
      report.omissions.length > 0
        ? el("div", {}, [heading(4, "Omissions"), bullets(report.omissions)])
        : note("No omissions recorded."),
    ]),
  ];
  children.push(
    report.groups.length === 0
      ? stateCard("empty", "This report has no variant groups.")
      : section("Variant comparison", [groupsTable(report.groups)]),
  );
  for (const group of report.groups) {
    children.push(groupCard(group));
  }
  children.push(roleTotalsCard(report.attempts));
  children.push(section("Limitations", [bullets(report.limitations)]));
  return children;
}

function sortCaseId(left, right) {
  if (left[0] !== right[0]) {
    return left[0] < right[0] ? -1 : 1;
  }
  return left[1] < right[1] ? -1 : left[1] > right[1] ? 1 : 0;
}

function unionCaseKeys(groups, name, idField) {
  const keys = new Map();
  for (const group of groups) {
    for (const item of group[name] ?? []) {
      keys.set(JSON.stringify([item.case_id, item[idField]]), [item.case_id, item[idField]]);
    }
  }
  return [...keys.values()].sort(sortCaseId);
}

function findByCaseAndId(items, caseId, id, idField) {
  return (items ?? []).find((item) => item.case_id === caseId && item[idField] === id) ?? null;
}

function resultsSummaryTable(groups) {
  const whole = (value) => formatNumber(value, 0);
  const money = (value) => formatNumber(value, 4);
  const currencySuffix = (group, dist) => {
    if (!dist || dist.count === 0) {
      return "";
    }
    const currencies = group.price_basis?.currencies ?? [];
    return currencies.length === 0 ? "" : ` ${currencies.join("/")}`;
  };
  const moneyCell = (selector) => (group) => {
    const dist = selector(group);
    return `${formatDistribution(dist, money)}${currencySuffix(group, dist)}`;
  };
  const RETAINED = "all retained attempts, retries included";
  const COUNTED = "counted attempts only";
  const measures = [
    [
      `Cost (API-equivalent estimate) total (${RETAINED})`,
      moneyCell((group) => group.costs),
    ],
    [
      `Cost by role: agent (API-equivalent estimate, ${RETAINED})`,
      moneyCell((group) => group.cost_by_role?.agent),
    ],
    [
      `Cost by role: simulated user (API-equivalent estimate, ${RETAINED})`,
      moneyCell((group) => group.cost_by_role?.simulated_user),
    ],
    [
      `Cost by role: judge (API-equivalent estimate, ${RETAINED})`,
      moneyCell((group) => group.cost_by_role?.judge),
    ],
    [
      `Price basis (${RETAINED})`,
      (group) => describePriceBasis(group.price_basis),
    ],
    [
      `Total input tokens (${RETAINED})`,
      (group) => formatDistribution(group.total_input_tokens, whole),
    ],
    [
      `Cache read tokens (${RETAINED})`,
      (group) => formatDistribution(group.cache_read_tokens, whole),
    ],
    [
      `Cache write tokens (${RETAINED})`,
      (group) => formatDistribution(group.cache_write_tokens, whole),
    ],
    [`Agent output tokens (${COUNTED})`, (group) => formatDistribution(group.output_tokens, whole)],
    [`Accepted turns (${COUNTED})`, (group) => formatDistribution(group.accepted_turns, whole)],
    [`Agent duration (${COUNTED})`, (group) => formatDistribution(group.durations, formatSeconds)],
    [
      `Ordinary simulated user replies, nudges excluded (${COUNTED})`,
      (group) => formatDistribution(group.user_replies, whole),
    ],
  ];
  return table(
    "Cost is an API-equivalent estimate from a dated price table, not a provider invoice; "
      + "each row's label states whether it covers every retained attempt (retries included) "
      + "or counted attempts only.",
    ["Measure", ...groups.map(groupLabel)],
    measures.map(([label, render]) => [label, ...groups.map((group) => render(group))]),
  );
}

function counts(values) {
  const entries = Object.entries(values ?? {}).sort((left, right) => (left[0] < right[0] ? -1 : 1));
  return entries.length === 0 ? "none" : entries.map(([key, value]) => `${reportWord(key)} ${value}`).join(", ");
}

function phaseNudgeRounds(rounds) {
  if (rounds.length === 0) {
    return "none";
  }
  return rounds
    .map((item) => `${item.phase}: ${item.rounds} rounds (${item.criterion_ids.length > 0 ? item.criterion_ids.join(", ") : "none nudged"})`)
    .join("; ");
}

function creditColumn(credit) {
  if (!credit) {
    return [UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN];
  }
  const reasons = Object.keys(credit.outcome_reasons ?? {}).length > 0 ? ` (${counts(credit.outcome_reasons)})` : "";
  return [
    `${counts(credit.outcomes)}${reasons}`,
    credit.pass_rate === null ? UNKNOWN : formatRate(credit.pass_rate),
    formatDistribution(credit.unaided_score),
    formatDistribution(credit.nudge_rounds, (value) => formatNumber(value, 0)),
    formatCount(credit.unreached_attempts),
    formatCount(credit.other_problems ?? 0),
  ];
}

function creditCell(credit, caseId, criterionId) {
  const row = (credit?.criteria ?? []).find(
    (item) => item.case_id === caseId && item.criterion_id === criterionId,
  );
  if (!row) {
    return "not measured";
  }
  return [
    `met ${row.met}/${row.attempts}`,
    `unprompted ${row.unprompted}, mentioned ${row.mentioned}, nudged ${row.nudged}, missed ${row.missed}, unreached ${row.unreached}`,
    `nudged in ${row.nudged_rate === null ? UNKNOWN : formatRate(row.nudged_rate)}`,
    `right first time met ${row.right_first_time_met_rate === null ? "no done check" : formatRate(row.right_first_time_met_rate)}`,
    `regressions ${row.regressions}`,
    `conflicting ${row.disputed}, unclear ${row.unclear}`,
  ].join(" · ");
}

function creditResultsTables(groups, labels) {
  const columns = groups.map((group) => creditColumn(group.credit));
  const measures = ["Outcomes", "Pass rate", "Unaided score", "Nudge rounds", "Phases unreached", "Other problems"];
  const keys = new Map();
  for (const group of groups) {
    for (const item of group.credit?.criteria ?? []) {
      keys.set(`${item.case_id}\u0000${item.criterion_id}`, item);
    }
  }
  const rows = [...keys.values()];
  return [
    table(
      "Outcomes over the latest attempt per trial; unaided score, nudge rounds and criteria over counted attempts.",
      ["Measure", ...groups.map(groupLabel)],
      measures.map((label, index) => [label, ...columns.map((column) => column[index])]),
    ),
    rows.length === 0
      ? note("No credit results are retained for any variant.")
      : table(
          "Per criterion: final verdicts, how each met criterion was reached, how often the simulated user nudged it, and whether it was right first time.",
          ["Case", "Criterion", "Kind", "Phase", ...groups.map(groupLabel)],
          rows.map((item) => [
            caseLink(item.case_id, labelNames(labels, item.case_id)),
            item.criterion_id,
            mustLabel(item.must),
            item.phase ?? "–",
            ...groups.map((group) => creditCell(group.credit, item.case_id, item.criterion_id)),
          ]),
        ),
  ];
}

function criteriaResultsTable(groups, labels) {
  const keys = unionCaseKeys(groups, "criteria", "criterion_id");
  if (keys.length === 0) {
    return note("No criterion results are retained for any variant.");
  }
  return table(
    "Per-criterion pass rate and mean score by variant, among counted attempts.",
    ["Case", "Criterion", ...groups.map(groupLabel)],
    keys.map(([caseId, criterionId]) => [
      caseLink(caseId, labelNames(labels, caseId)),
      criterionId,
      ...groups.map((group) => {
        const item = findByCaseAndId(group.criteria, caseId, criterionId, "criterion_id");
        if (!item) {
          return "not measured";
        }
        return `${formatCount(item.passes)}/${formatCount(item.graded)} pass · mean score ${formatNumber(item.scores.mean, 2)}`;
      }),
    ]),
  );
}

function metricsResultsTable(groups, labels) {
  const keys = unionCaseKeys(groups, "metrics", "metric_id");
  if (keys.length === 0) {
    return note("No case metrics are retained for any variant.");
  }
  return table(
    "Per-metric value distribution by variant, among counted attempts.",
    ["Case", "Metric", "Unit", ...groups.map(groupLabel)],
    keys.map(([caseId, metricId]) => {
      const sample = groups
        .map((group) => findByCaseAndId(group.metrics, caseId, metricId, "metric_id"))
        .find(Boolean);
      return [
        caseLink(caseId, labelNames(labels, caseId)),
        sample ? sample.label : metricId,
        sample?.unit ?? UNKNOWN,
        ...groups.map((group) => {
          const item = findByCaseAndId(group.metrics, caseId, metricId, "metric_id");
          return item ? formatDistribution(item.values) : "not measured";
        }),
      ];
    }),
  );
}

function toplineCell(text, className = "") {
  return el("td", { className, text });
}

function turnsCell(turns) {
  return toplineCell(formatTurns(turns), "number");
}

function resourceCells(item) {
  return [formatDuration(item.seconds), formatTokens(item.tokens), formatCost(item.cost, item.currency)].map(
    (text) => toplineCell(text, "number"),
  );
}

function outcomeCell(outcome, reason) {
  if (!outcome) {
    return toplineCell("–");
  }
  const text = `${OUTCOME_MARKS[outcome] ?? "?"}${reason && outcome !== "pass" ? ` ${reportWord(reason)}` : ""}`;
  return toplineCell(text, `check ${OUTCOME_CLASSES[outcome] ?? ""}`.trim());
}

function groupOutcomeCell(passes, graded) {
  if (!graded) {
    return toplineCell("–");
  }
  const tone = passes === graded ? "pass" : passes === 0 ? "fail" : "";
  return toplineCell(`${passes}/${graded}`, `check ${tone}`.trim());
}

function unaidedScoreCell(value) {
  return value === null || value === undefined ? toplineCell("–") : toplineCell(formatNumber(value), "number");
}

function rightFirstTimeCell(value) {
  if (!value || value === "none") {
    return toplineCell("–");
  }
  return toplineCell(DONE_CHECK_MARKS[value] ?? "?", `check ${DONE_CHECK_CLASSES[value] ?? value}`);
}

function nudgeRoundsCell(value) {
  return value === null || value === undefined ? toplineCell("–") : toplineCell(formatCount(value), "number");
}

function followUpsCell(value) {
  return value === null || value === undefined ? toplineCell("–") : toplineCell(value);
}

function groupRightFirstTimeCell(passes, attempts) {
  if (!attempts) {
    return toplineCell("–");
  }
  const tone = passes === attempts ? "pass" : passes === 0 ? "fail" : "";
  return toplineCell(`${passes}/${attempts}`, `check ${tone}`.trim());
}

function groupNudgeRoundsCell(value) {
  return value === null || value === undefined ? toplineCell("–") : toplineCell(formatNumber(value), "number");
}

function groupFollowUpsCell(delivered, declared) {
  if (!declared) {
    return toplineCell("–");
  }
  const tone = delivered === declared ? "pass" : delivered === 0 ? "fail" : "";
  return toplineCell(`${delivered}/${declared}`, `check ${tone}`.trim());
}

function budgetText(budget) {
  return `${budget.max_turns} turns, ${budget.max_user_replies} simulated user replies, ${budget.max_done_checks} done checks`;
}

const NO_BASELINE = "No baseline: case untested, default budgets.";

function baselineRow(baseline) {
  const topline = baseline?.group?.topline;
  if (!topline) {
    return [];
  }
  return [
    el("tr", { className: "variant" }, [
      toplineCell(
        `${baseline.label} · baseline for case ${shortId(baseline.case_id, 8)} · budget ${budgetText(baseline.budget)}`,
      ),
      groupOutcomeCell(topline.passes ?? 0, topline.graded ?? 0),
      unaidedScoreCell(topline.unaided_score),
      turnsCell(topline.turns),
      groupRightFirstTimeCell(topline.right_first_time_passes, topline.right_first_time_attempts ?? 0),
      groupNudgeRoundsCell(topline.nudge_rounds),
      groupFollowUpsCell(topline.follow_ups_delivered ?? 0, topline.follow_ups_declared ?? 0),
      ...resourceCells(topline),
    ]),
  ];
}

function toplineTable(report) {
  const groups = (report.groups ?? []).filter((group) => group.topline);
  if (groups.length === 0) {
    return null;
  }
  const head = el(
    "tr",
    {},
    [
      "Variant / attempt",
      "Outcome",
      "Unaided score",
      "Turns",
      "Right first time",
      "Nudge rounds",
      "Follow-ups",
      "Time",
      "Tokens",
      "Cost",
    ].map((text) => el("th", { text, attrs: { scope: "col" } })),
  );
  const rows = groups.flatMap((group) => {
    const variant = group.variant || NO_VARIANT;
    const members = (report.attempts ?? []).filter(
      (attempt) => attempt.topline?.latest && (attempt.variant || NO_VARIANT) === variant,
    );
    return [
      el("tr", { className: "variant" }, [
        toplineCell(`${variant} · mean of ${group.topline.attempts}`),
        groupOutcomeCell(group.topline.passes ?? 0, group.topline.graded ?? 0),
        unaidedScoreCell(group.topline.unaided_score),
        turnsCell(group.topline.turns),
        groupRightFirstTimeCell(group.topline.right_first_time_passes, group.topline.right_first_time_attempts ?? 0),
        groupNudgeRoundsCell(group.topline.nudge_rounds),
        groupFollowUpsCell(group.topline.follow_ups_delivered ?? 0, group.topline.follow_ups_declared ?? 0),
        ...resourceCells(group.topline),
      ]),
      ...members.map((attempt) =>
        el("tr", {}, [
          el("td", { className: "attempt", text: shortId(attempt.attempt_id, 10), attrs: { title: attempt.attempt_id } }),
          outcomeCell(attempt.topline.outcome, attempt.topline.outcome_reason),
          unaidedScoreCell(attempt.topline.unaided_score),
          turnsCell(attempt.topline.turns),
          rightFirstTimeCell(attempt.topline.right_first_time),
          nudgeRoundsCell(attempt.topline.nudge_rounds),
          followUpsCell(attempt.topline.follow_ups),
          ...resourceCells(attempt.topline),
        ]),
      ),
    ];
  });
  rows.push(...(report.baselines ?? []).flatMap(baselineRow));
  return el("div", { className: "scroller" }, [
    el("table", { className: "topline" }, [
      el("caption", { text: "Per variant and attempt, agent only." }),
      el("thead", {}, [head]),
      el("tbody", {}, rows),
    ]),
  ]);
}

export function resultsView(report, labels) {
  const groups = report.groups ?? [];
  if (groups.length === 0) {
    return [stateCard("empty", "This report has no variant groups to compare.")];
  }
  const topline = toplineTable(report);
  const skipped = (report.skipped_baselines ?? []).map((caseId) =>
    note(`${NO_BASELINE} (case ${shortId(caseId, 8)})`),
  );
  return [
    topline ? section("Summary", [topline, note(TOPLINE_LEGEND), ...skipped]) : null,
    section("Results", [
      resultsSummaryTable(groups),
    ]),
    section("Credit by criterion", creditResultsTables(groups, labels)),
    section("Criteria", [criteriaResultsTable(groups, labels)]),
    section("Metrics", [metricsResultsTable(groups, labels)]),
  ];
}

export function attemptsTable(attempts, selectedId) {
  if (attempts.length === 0) {
    return stateCard("empty", "No attempt matches the current filter.");
  }
  const rows = attempts.map((attempt) => {
    const selected = attempt.attempt_id === selectedId;
    const button = el("button", {
      className: selected ? "pick selected" : "pick",
      text: attempt.attempt_id,
      attrs: {
        type: "button",
        "data-attempt": attempt.attempt_id,
        "aria-current": selected ? "true" : null,
      },
    });
    const exclusions = [
      ...(attempt.current_exclusions ?? []),
      ...(attempt.result?.not_counted_reasons ?? []),
    ];
    return [
      button,
      attempt.trial_id,
      attempt.variant ?? NO_VARIANT,
      attempt.stage,
      attempt.mode ?? UNKNOWN,
      attemptOutcome(attempt.result),
      attempt.counting ?? UNKNOWN,
      exclusions.length === 0 ? "none" : exclusions.join(", "),
      attempt.raw_evidence,
    ];
  });
  return table(
    "Attempts, including superseded retries of the same trial.",
    [
      "Attempt",
      "Trial",
      "Variant",
      "Stage",
      "Mode",
      "Outcome",
      "Counting",
      "Exclusions",
      "Raw evidence",
    ],
    rows,
  );
}

function attemptOutcome(result) {
  if (!result) {
    return "no grading";
  }
  return result.outcome_reason && result.outcome !== "pass"
    ? `${reportWord(result.outcome)} (${reportWord(result.outcome_reason)})`
    : result.outcome ? reportWord(result.outcome) : UNKNOWN;
}

function criterionRole(criterion) {
  if (criterion.source === "rubric") {
    return "rubric";
  }
  return mustLabel(criterion.must);
}

function criterionRationale(criterion, rationale) {
  const text = rationale.get(criterion.criterion_id);
  if (text) {
    return text;
  }
  if (criterion.source === "verifier") {
    return "not judged (deterministic)";
  }
  if (criterion.source === "judge" && criterion.observation) {
    return criterion.observation;
  }
  return "reasoning not included";
}

function criteriaCard(result, reasoning) {
  if (!result || result.criteria.length === 0) {
    return section("Criteria", [note("No criterion results are retained.")]);
  }
  const rationale = reasoningMap(reasoning?.criteria, "criterion_id");
  return section("Criteria", [
    table(
      "Criterion outcomes and verdicts with their red/green status and the judge's reasoning.",
      ["Criterion", "Source", "Role", "Outcome", "Verdict", "Score", "Red/green", "Error", "Rationale"],
      result.criteria.map((criterion) => [
        criterion.criterion_id,
        criterion.source,
        criterionRole(criterion),
        criterion.outcome,
        criterion.verdict ? reportWord(criterion.verdict) : "–",
        criterion.score === null ? UNKNOWN : formatNumber(criterion.score, 3),
        describeRedGreen(criterion.red_green),
        criterion.error ?? "none",
        criterionRationale(criterion, rationale),
      ]),
    ),
    table(
      "Criterion check executions.",
      ["Criterion", "Observed", "Return code", "Process", "Elapsed", "stdout", "stderr"],
      result.criteria.map((criterion) => {
        const execution = criterion.execution;
        return [
          criterion.criterion_id,
          execution ? (execution.execution_observed ? "yes" : "no") : "not run",
          execution ? formatCount(execution.returncode) : UNKNOWN,
          execution?.process_outcome ?? UNKNOWN,
          execution ? formatSeconds(execution.elapsed_seconds) : UNKNOWN,
          shortId(execution?.stdout_sha256),
          shortId(execution?.stderr_sha256),
        ];
      }),
    ),
  ]);
}

function creditCard(result) {
  const graded = (result?.criteria ?? []).filter((item) => item.verdict);
  const account = result?.criterion_account ?? null;
  if (!result || (graded.length === 0 && !account)) {
    return section("Credit", [note("No criterion results are retained for this attempt.")]);
  }
  const progress = new Map((account?.criteria ?? []).map((item) => [item.criterion_id, item]));
  const verdicts = new Map(graded.map((item) => [item.criterion_id, item]));
  const ids = [...new Set([...verdicts.keys(), ...progress.keys()])];
  const list = (values) => (values && values.length > 0 ? values.join(", ") : "none");
  return section("Credit", [
    definitions([
      ["Outcome", attemptOutcome(result)],
      ["Unaided score", account?.unaided_score === null || !account ? UNKNOWN : formatNumber(account.unaided_score)],
      ["Nudge rounds", account ? formatCount(account.nudge_rounds) : UNKNOWN],
      ["Nudge rounds by phase", account ? phaseNudgeRounds(account.nudge_rounds_by_phase ?? []) : UNKNOWN],
      ["Ordinary simulated user replies", account ? formatCount(account.user_replies) : UNKNOWN],
      ["Phases reached", list(account?.reached_phases)],
      ["Phases unreached", list(account?.unreached_phases)],
    ]),
    table(
      "Final verdict, credit, times nudged and right first time per criterion.",
      ["Criterion", "Verdict", "Credit", "Nudges", "Right first time", "Observation", "Evidence"],
      ids.map((id) => [
        id,
        reportWord(verdicts.get(id)?.verdict ?? "not graded"),
        progress.get(id)?.credit ?? UNKNOWN,
        progress.has(id) ? formatCount(progress.get(id).nudges) : UNKNOWN,
        progress.has(id) ? reportWord(progress.get(id).right_first_time ?? "–") : UNKNOWN,
        verdicts.get(id)?.observation ?? "",
        verdicts.get(id)?.evidence ?? "",
      ]),
    ),
    (result.other_problems ?? []).length > 0
      ? el("div", {}, [heading(4, "Other problems"), bullets(result.other_problems)])
      : null,
  ]);
}

function metricsCard(result) {
  const metrics = result?.metrics ?? [];
  if (metrics.length === 0) {
    return section("Metrics", [note("No case metrics are retained for this attempt.")]);
  }
  return section(
    "Metrics",
    metrics.flatMap((item) => [
      heading(4, item.metrics_id),
      note(`outcome ${item.outcome}${item.error ? ` · ${item.error}` : ""}`),
      item.values.length === 0
        ? note("No metric values recorded.")
        : table(
            `Metric values for ${item.metrics_id}.`,
            ["Metric", "Label", "Value", "Unit", "Better"],
            item.values.map((value) => [
              value.metric_id,
              value.label,
              formatMetricValue(value.value),
              value.unit ?? UNKNOWN,
              value.better ?? UNKNOWN,
            ]),
          ),
    ]),
  );
}

function feedbackCard(result) {
  const feedback = result?.feedback;
  if (!feedback) {
    return section("Done checks", [note("No done checks are retained for this attempt.")]);
  }
  const events =
    feedback.events.length === 0
      ? note("No done-check events are retained for this attempt.")
      : table(
          "Follow-up, done-check, nudge and dialog events in order.",
          ["ID", "Kind", "Outcome", "Turn", "Criteria not met"],
          feedback.events.map((event) => [
            event.follow_up_id,
            event.kind,
            event.outcome,
            formatCount(event.turn),
            event.failed_criteria.length === 0 ? "none" : event.failed_criteria.join(", "),
          ]),
        );
  return section("Done checks", [
    definitions([
      ["Declared follow-ups", feedback.follow_ups === 0 ? "off" : formatCount(feedback.follow_ups)],
      ["Delivered follow-ups", feedback.follow_ups === 0 ? "off" : formatCount(feedback.delivered_follow_ups)],
      ["Done checks", formatCount(feedback.done_checks)],
      ["Nudges", formatCount(feedback.nudges)],
      ["Fallback replies", formatCount(feedback.fallbacks ?? 0)],
      ["Dialogs answered", formatCount(feedback.dialogs_answered)],
      ["Right first time", feedback.right_first_time],
      ["Final done check", feedback.final_done_check],
      ["Completed", feedback.completed ? "yes" : "no"],
      ["Done-check time", formatSeconds(feedback.done_check_seconds)],
    ]),
    events,
  ]);
}

function cheatCheckCard(result) {
  if (!result) {
    return section("Cheat check", [note("No grading retained for this attempt.")]);
  }
  const cheatCheck = result.cheat_check;
  const findings =
    cheatCheck.findings.length === 0
      ? note("No cheat-check findings.")
      : table(
          "Cheat-check findings.",
          ["Finding", "Rule", "Confidence", "Description", "Evidence hash"],
          cheatCheck.findings.map((finding) => [
            finding.finding_id,
            finding.rule_id,
            finding.confidence,
            finding.description,
            shortId(finding.evidence_hash),
          ]),
        );
  const reviews =
    result.reviews.length === 0
      ? note("No cheat-check reviews.")
      : table(
          "Cheat-check reviews.",
          ["Finding", "Decision", "Reviewer", "Reason", "Reviewed at"],
          result.reviews.map((review) => [
            review.finding_id,
            review.decision,
            review.reviewer,
            review.reason,
            formatTimestamp(review.reviewed_at),
          ]),
        );
  return section("Cheat check", [
    note(describeCheatCheck(cheatCheck)),
    definitions([
      ["Coverage", cheatCheck.coverage.length === 0 ? "none" : cheatCheck.coverage.join(", ")],
      ["Evidence complete", result.evidence_complete ? "yes" : "no"],
      ["Stop reason", result.stop_reason],
      ["Agent observation", result.agent_observation ?? UNKNOWN],
    ]),
    findings,
    reviews,
  ]);
}

function rolesCard(attempt) {
  const roles = attemptRoles(attempt);
  if (roles.length === 0) {
    return section("Role usage and cost", [note("No role accounting retained.")]);
  }
  return section(
    "Role usage and cost",
    roles.flatMap((role) => [
      heading(4, role.role),
      note(describeRole(role)),
      definitions(tokenLines(role.known_tokens)),
      note(describePriceBasis(priceBasis(role.records)), "note price"),
      role.reasons.length === 0
        ? note("No coverage reasons recorded.")
        : bullets(role.reasons),
      role.records.length === 0
        ? note("No usage records retained.")
        : table(
            `Usage records for ${role.role}.`,
            [
              "Identity",
              "Observed model",
              "Requested model",
              "Model basis",
              "Cost (API-equivalent estimate)",
              "Cost kind",
              "Price table",
              "Price date",
              "Reason",
              "Raw evidence",
            ],
            role.records.map((record) => [
              record.identity,
              record.observed_model ?? UNKNOWN,
              record.requested_model ?? UNKNOWN,
              record.model_basis,
              formatMoney(record.cost, record.currency),
              record.cost_kind,
              record.price_version ?? "unrecorded",
              record.price_date ?? "unrecorded",
              record.reason,
              shortId(record.raw_evidence_sha256),
            ]),
          ),
    ]),
  );
}

function dialogueCard(view) {
  if (!view) {
    return section("Dialogue", [note("Not requested.")]);
  }
  const children = [
    note(describeDetail(view)),
    el("p", { className: "chips" }, [
      idChip("capture", view.capture_id),
      idChip("quarantine", view.quarantine_id),
    ]),
  ];
  if (view.quarantined) {
    children.push(note("This capture is quarantined.", "note warn"));
  }
  if (view.interaction_coverage) {
    children.push(note(`Interaction coverage: ${view.interaction_coverage}.`));
  }
  if (view.capture_errors.length > 0) {
    children.push(heading(4, "Capture errors"), bullets(view.capture_errors));
  }
  if (view.evidence_omissions.length > 0) {
    children.push(heading(4, "Evidence omissions"), bullets(view.evidence_omissions));
  }
  if (view.messages.length === 0) {
    children.push(note("No dialogue turns retained."));
  } else {
    const log = el("ol", { className: "dialogue" });
    for (const message of view.messages) {
      log.append(
        el("li", { className: `turn ${message.role}` }, [
          el("span", { className: "turn-role", text: message.role }),
          block(message.text),
        ]),
      );
    }
    children.push(log);
  }
  return section("Dialogue", children);
}

function patchCard(view) {
  if (!view) {
    return section("Final patch", [note("Not requested.")]);
  }
  const children = [
    note(describeDetail(view)),
    definitions([
      ["Patch file", view.name ?? "none retained"],
      [
        "Workspace complete",
        view.workspace_complete === null ? UNKNOWN : view.workspace_complete ? "yes" : "no",
      ],
      ["Bytes", view.bytes === null ? UNKNOWN : formatBytes(view.bytes)],
      ["SHA-256", view.sha256 ?? UNKNOWN],
      ["Encoding", view.encoding ?? UNKNOWN],
    ]),
  ];
  if (view.omissions.length > 0) {
    children.push(
      table(
        "Recorded capture omissions.",
        ["Path", "Reason", "Intentional"],
        view.omissions.map((omission) => [
          omission.path,
          omission.reason,
          omission.intentional ? "yes" : "no",
        ]),
      ),
    );
  }
  for (const text of contentNotes(view)) {
    children.push(note(text));
  }
  children.push(view.content === null ? note("No patch content served.") : block(view.content));
  return section("Final patch", children);
}

function evidenceCard(listing, file) {
  if (!listing) {
    return section("Verifier evidence", [note("Not requested.")]);
  }
  const children = [
    note(describeDetail(listing)),
    el("p", { className: "chips" }, [
      idChip("grading", listing.grading_id),
      idChip("evidence", listing.evidence_id),
    ]),
    definitions([
      [
        "Complete",
        listing.complete === null ? UNKNOWN : listing.complete ? "yes" : "no",
      ],
      ["Files", formatCount(listing.files.length)],
    ]),
  ];
  if (listing.omissions.length > 0) {
    children.push(heading(4, "Omissions"), bullets(listing.omissions));
  }
  if (listing.files.length === 0) {
    children.push(note("No evidence files retained."));
  } else {
    const picker = el("ul", { className: "files" });
    for (const name of listing.files) {
      const selected = file && file.name === name;
      picker.append(
        el("li", {}, [
          el("button", {
            className: selected ? "pick selected" : "pick",
            text: name,
            attrs: {
              type: "button",
              "data-evidence": name,
              "aria-current": selected ? "true" : null,
            },
          }),
        ]),
      );
    }
    children.push(picker);
  }
  if (file) {
    children.push(heading(4, file.name));
    children.push(note(describeDetail(file)));
    children.push(
      definitions([
        ["Bytes", file.bytes === null ? UNKNOWN : formatBytes(file.bytes)],
        ["SHA-256", file.sha256 ?? UNKNOWN],
        ["Encoding", file.encoding ?? UNKNOWN],
      ]),
    );
    for (const text of contentNotes(file)) {
      children.push(note(text));
    }
    children.push(file.content === null ? note("No content served.") : block(file.content));
  }
  return section("Verifier evidence", children);
}

const SCENE_LABELS = {
  simulated_user: "simulated user",
  fallback: "fallback nudge reply",
  done_check: "done check",
  nudge: "nudge",
  follow_up: "follow-up",
  stop: "stopped",
};

function present(value) {
  if (Array.isArray(value)) {
    return value.length > 0 ? value.join(", ") : null;
  }
  return value === null || value === undefined || value === "" ? null : String(value);
}

function filled(entries) {
  return definitions(
    entries
      .map(([label, value]) => [label, present(value)])
      .filter(([, value]) => value !== null),
  );
}

function conversationLane(lines) {
  if (lines.length === 0) {
    return note("No conversation retained.");
  }
  const log = el("ol", { className: "lane-log" });
  for (const line of lines) {
    const agent = line.role === "assistant";
    const origin = present(line.author) && line.author !== "unknown"
      ? ` (${line.author.replaceAll("_", " ")}${line.origin ? ` ${line.origin}` : ""})`
      : "";
    log.append(
      el("li", { className: agent ? "turn assistant" : "turn user" }, [
        el("span", {
          className: "turn-role",
          text: `turn ${formatCount(line.turn)} · ${agent ? "agent" : "user"}${origin}`,
        }),
        block(line.text),
      ]),
    );
  }
  return log;
}

function sceneItem(scene) {
  const label = [
    scene.turn === null || scene.turn === undefined ? null : `turn ${formatCount(scene.turn)}`,
    Object.hasOwn(SCENE_LABELS, scene.kind) ? SCENE_LABELS[scene.kind] : scene.kind,
    present(scene.purpose)?.replaceAll("_", " ") ?? null,
  ].filter((part) => part !== null);
  const children = [
    el("span", { className: "turn-role", text: label.join(" · ") }),
    filled([
      ["Call", scene.call_id],
      ["Done check", scene.done_check_id],
      ["Judge calls", scene.call_ids],
      ["Status", scene.status],
      ["Action", scene.action],
      ["Phase", scene.phase],
      [scene.kind === "done_check" ? "Not met" : "Handed", scene.handed],
      ["Cited", scene.cited],
      ["Rejected", scene.rejection],
      ["Reason", scene.reason],
      ["Detail", scene.detail],
    ]),
  ];
  if (present(scene.text) !== null) {
    children.push(block(scene.text));
  }
  if ((scene.criteria ?? []).length > 0) {
    children.push(
      table(
        "Each criterion's verdict at this done check.",
        ["Criterion", "Verdict", "Observation", "Evidence"],
        scene.criteria.map((criterion) => [criterion.criterion_id, reportWord(criterion.verdict), criterion.observation, criterion.evidence]),
      ),
    );
  }
  return el("li", { className: "turn scene" }, children);
}

function scenesLane(scenes) {
  if (scenes.length === 0) {
    return note("Nothing happened behind the scenes.");
  }
  const log = el("ol", { className: "lane-log" });
  for (const scene of scenes) {
    log.append(sceneItem(scene));
  }
  return log;
}

function gapsLane(gaps) {
  if (!gaps || !gaps.graded) {
    return note("Not graded yet.");
  }
  const children = [];
  if (gaps.criteria.length > 0) {
    const log = el("ol", { className: "lane-log" });
    for (const criterion of gaps.criteria) {
      log.append(
        el("li", { className: "turn gap" }, [
          el("span", { className: "turn-role", text: `${criterion.criterion_id} · ${reportWord(criterion.verdict)}` }),
          filled([
            ["Kind", mustLabel(criterion.must)],
            ["Phase", criterion.phase],
            ["Graded by", criterion.source],
            ["Wanted", criterion.user_knows],
            ["Saw", criterion.observation],
            ["Evidence", criterion.evidence],
          ]),
        ]),
      );
    }
    children.push(log);
  }
  if (gaps.other_problems.length > 0) {
    children.push(heading(5, "Other problems"), bullets(gaps.other_problems));
  }
  if (gaps.unreached_phases.length > 0) {
    children.push(note(`Unreached phases: ${gaps.unreached_phases.join(", ")}`));
  }
  return children.length > 0
    ? el("div", {}, children)
    : note("No gaps: every criterion was met and no other problems were found.");
}

function reviewCard(view) {
  if (!view) {
    return section("Review", [note("Not requested.")]);
  }
  const lanes = view.lanes;
  if (!lanes) {
    return section("Review", [note(describeDetail(view))]);
  }
  return section("Review", [
    filled([
      ["Outcome", lanes.outcome === null ? "not graded" : attemptOutcome(lanes)],
      ["Stop reason", lanes.stop_reason],
    ]),
    lanes.notes.length > 0 ? bullets(lanes.notes) : null,
    el("div", { className: "lanes" }, [
      el("div", { className: "lane" }, [
        heading(4, "Conversation"),
        note("What the agent saw."),
        conversationLane(lanes.conversation),
      ]),
      el("div", { className: "lane" }, [
        heading(4, "Behind the scenes"),
        note("Simulated user decisions, done checks and nudges the agent never saw."),
        scenesLane(lanes.behind_the_scenes),
      ]),
      el("div", { className: "lane" }, [
        heading(4, "Gaps"),
        note("What was still not met, unclear or conflicting at the end."),
        gapsLane(lanes.gaps),
      ]),
    ]),
  ]);
}

export function attemptDetail(attempt, details, labels) {
  const result = attempt.result;
  const chip = (label, value) => idChip(label, value, labelNames(labels, value));
  const gradedCaseId = result?.graded_case_id ?? result?.case_id ?? null;
  return [
    section(`Attempt ${attempt.attempt_id}`, [
      el("p", { className: "chips" }, [
        chip("trial", attempt.trial_id),
        chip("variant", attempt.variant ?? NO_VARIANT),
        chip("capture", attempt.capture_id),
        chip("quarantine", attempt.quarantine_id),
        chip("grading", attempt.grading_id),
        chip("pairing", attempt.pairing_id),
        gradedCaseId
          ? caseLink(gradedCaseId, labelNames(labels, gradedCaseId))
          : chip("case", null),
        chip("profile", result?.profile_id),
        chip("simulated user", result?.simulated_user_id),
        chip("scoring", result?.scoring_id),
        chip("criteria", result?.criteria_id),
      ]),
      note(describeCompletion(result)),
      definitions([
        ["Stage", attempt.stage],
        ["Execution mode", attempt.mode ?? UNKNOWN],
        ["Raw evidence", attempt.raw_evidence],
        ["Repetition", formatCount(result?.repetition)],
        ["Seed", formatCount(result?.seed)],
        ["Created at", formatTimestamp(result?.created_at)],
        ["Accepted turns", formatCount(result?.accepted_turns)],
        ["Agent seconds", formatSeconds(result?.agent_seconds)],
        ["Setup seconds", formatSeconds(result?.setup_seconds)],
        ["Previous grading", shortId(result?.previous_id)],
        [
          "Graded case",
          result?.graded_case_id ? result.graded_case_id : "same as captured case (not regraded)",
        ],
        ["Rubric set", result?.rubric_set ?? UNKNOWN],
      ]),
      result && result.limitations.length > 0
        ? el("div", {}, [heading(4, "Grading limitations"), bullets(result.limitations)])
        : null,
    ]),
    reviewCard(details.review),
    cheatCheckCard(result),
    creditCard(result),
    criteriaCard(result, details.reasoning),
    metricsCard(result),
    feedbackCard(result),
    rolesCard(attempt),
    dialogueCard(details.dialogue),
    patchCard(details.patch),
    evidenceCard(details.evidence, details.evidenceFile),
  ];
}

export function progressView(progress, labels) {
  return [
    section("Live progress", [
      el("p", { className: "chips" }, [
        idChip("run", progress.run_id, labelNames(labels, progress.run_id)),
        idChip("bench", progress.bench_id, labelNames(labels, progress.bench_id)),
      ]),
      definitions([
        ["Created at", formatTimestamp(progress.created_at)],
        ["Durable sequence", formatCount(progress.durable_sequence)],
        ["Mode", progress.mode ?? UNKNOWN],
        ["Attempts", formatCount(progress.attempts.length)],
      ]),
      progress.attempts.length === 0
        ? note("No attempts have been reserved yet.")
        : table(
            "Attempt stages recorded in the run journal.",
            ["Attempt", "Trial", "Stage", "Capture", "Quarantine", "Grading"],
            progress.attempts.map((attempt) => [
              attempt.attempt_id,
              attempt.trial_id,
              attempt.stage,
              shortId(attempt.capture_id),
              shortId(attempt.quarantine_id),
              shortId(attempt.grading_id),
            ]),
          ),
    ]),
  ];
}

function redGreenRows(entries, labels) {
  return table(
    "Red/green records verified within the viewer's per-request budget.",
    ["Red/green", "Case", "Verification", "Status", "Created at", "Evidence complete", "Reason"],
    entries.map((entry) => [
      entry.red_green_id,
      labelledId(entry.case_id, labelNames(labels, entry.case_id)),
      entry.verification,
      entry.status ?? UNKNOWN,
      formatTimestamp(entry.created_at),
      entry.evidence_complete === null
        ? UNKNOWN
        : entry.evidence_complete
          ? "yes"
          : `no (${entry.omissions.join(", ") || "unrecorded"})`,
      entry.reason ?? "none",
    ]),
  );
}

export function redGreenView(view, entries, labels) {
  const unreadable = view.unreadable_cases ?? [];
  const children = [
    note("Each frozen case names the red/green check it was frozen with."),
    view.input_error ? note(`Bench input error: ${view.input_error}`, "note bad") : null,
    unreadable.length > 0
      ? note(`Unreadable frozen case(s): ${unreadable.join(", ")}`, "note bad")
      : null,
    entries.length === 0
      ? note("No red/green record matched.")
      : redGreenRows(entries, labels),
  ];
  return [section("Red/green checks", children)];
}

export function compareView(comparison, labels) {
  const metrics = (title, groups) =>
    section(title, [
      groups.length === 0 ? note("No groups retained.") : groupsTable(groups),
    ]);
  const pairs =
    comparison.pairs.length === 0
      ? note("No trial paired across these runs.")
      : table(
          "Latest-compatible attempt pairs.",
          [
            "Case",
            "Repetition",
            "Before attempt",
            "After attempt",
            "Before outcome",
            "After outcome",
            "Verdict changes",
            "Criterion changes",
          ],
          comparison.pairs.map((pair) => [
            shortId(pair.case_id),
            String(pair.repetition),
            pair.before_attempt,
            pair.after_attempt,
            reportWord(pair.before_outcome),
            reportWord(pair.after_outcome),
            Object.entries(pair.verdict_changes ?? {})
              .sort((left, right) => (left[0] < right[0] ? -1 : 1))
              .map(([name, [before, after]]) => `${name}: ${reportWord(before)} → ${reportWord(after)}`)
              .join("; ") || "none",
            Object.entries(pair.criterion_changes)
              .sort((left, right) => (left[0] < right[0] ? -1 : 1))
              .map(([name, [before, after]]) => `${name}: ${before} → ${after}`)
              .join("; ") || "none",
          ]),
        );
  return [
    section("Comparison", [
      el("p", { className: "chips" }, [
        idChip("before run", comparison.before, labelNames(labels, comparison.before)),
        idChip("after run", comparison.after, labelNames(labels, comparison.after)),
      ]),
      definitions([
        ["Before input", comparison.before_input],
        ["After input", comparison.after_input],
        ["Before reference", comparison.before_reference],
        ["After reference", comparison.after_reference],
        ["Before variant", comparison.before_variant ?? "all variants"],
        ["After variant", comparison.after_variant ?? "all variants"],
      ]),
      note(describePairing(comparison)),
      pairs,
    ]),
    metrics("Before metrics", comparison.before_metrics),
    metrics("After metrics", comparison.after_metrics),
    section("Limitations", [bullets(comparison.limitations)]),
  ];
}

const CASE_CRITERIA_CAPTION =
  "Must criteria gate pass and fail; nice-to-haves are graded but never gate. The simulated user "
  + "sees user_knows; only the done-check judge and the final judge see pass_if, and a verifier's hidden "
  + "script is never shown.";

function mustLabel(must) {
  return must ? "must" : "nice-to-have";
}

function criterionCheck(item) {
  if (item.verifier) {
    return `verifier: ${item.verifier.argv.join(" ")}`;
  }
  return item.pass_if ?? "–";
}

export function caseDetail(view, labels) {
  if (!view) {
    return [stateCard("empty", "Enter a case ID, or open a case chip, to look it up.")];
  }
  const chip = (label, value) => idChip(label, value, labelNames(labels, value));
  return [
    section(`Case ${view.title}`, [
      el("p", { className: "chips" }, [
        chip("case", view.case_id),
        chip("repository", view.repository_id),
        chip("voice", view.voice_id),
      ]),
      definitions([
        ["Starting commit", view.starting_commit ?? UNKNOWN],
        ["Solution patch", view.solution_patch ? "present" : "none"],
        ["Phases", view.phases.length === 0 ? "none" : view.phases.join(" \u2192 ")],
        ["Agent seconds", formatSeconds(view.limits.agent_seconds)],
        ["Setup seconds", formatSeconds(view.limits.setup_seconds)],
        [
          "Required tools",
          view.required_tools.length === 0 ? "none" : view.required_tools.join(", "),
        ],
      ]),
      heading(4, "Opening prompt"),
      block(view.opening_prompt),
    ]),
    section(
      "Criteria",
      view.criteria.length === 0
        ? [note("No criteria are recorded for this case.")]
        : [
            table(
              CASE_CRITERIA_CAPTION,
              ["Criterion", "Kind", "Phase", "User shares", "User knows", "Pass if"],
              view.criteria.map((item) => [
                item.criterion_id,
                mustLabel(item.must),
                item.phase ?? "after the run",
                item.user_volunteers ? "volunteers" : "when asked",
                item.user_knows ?? "–",
                criterionCheck(item),
              ]),
            ),
            view.background.length === 0
              ? null
              : note(`Background the simulated user may mention: ${view.background.join(" / ")}`),
          ],
    ),
    section(
      "Follow-ups",
      view.follow_ups.length === 0
        ? [note("No follow-ups are declared for this case.")]
        : [
            table(
              "Prompts the simulated user sends once no phase up to the follow-up's phase has a "
                + "must criterion not met.",
              ["Follow-up", "Phase", "Sent as", "Prompt"],
              view.follow_ups.map((item) => [
                item.follow_up_id,
                item.phase,
                item.slash ? "slash command" : "chat",
                item.prompt,
              ]),
            ),
          ],
    ),
    section("Rubrics", [
      view.skip_defaults.length === 0
        ? note("No default rubrics are skipped for this case.")
        : note(`Skipped default rubrics: ${view.skip_defaults.join(", ")}.`),
      view.rubrics.length === 0
        ? note("No rubric criteria are retained for this case.")
        : table(
            "Quality rubrics scored by the judge; they never gate the outcome.",
            ["Criterion", "Origin", "Rubric"],
            view.rubrics.map((item) => [item.criterion_id, item.origin, item.rubric]),
          ),
    ]),
    section(
      "Metrics commands",
      view.metrics.length === 0
        ? [note("No case metrics commands are retained.")]
        : [
            table(
              "Case-supplied metrics commands run against the final workspace.",
              ["Metrics", "Description", "Command"],
              view.metrics.map((item) => [
                item.metrics_id,
                item.description,
                item.command.argv.join(" "),
              ]),
            ),
          ],
    ),
  ];
}

export function targetLine(session, labels) {
  if (!session || !session.target) {
    return "No focused target; showing every retained run in this store.";
  }
  const target = session.target;
  return `Focused ${target.kind}: ${labelledId(target.id, labelNames(labels, target.id))}`;
}
