import assert from "node:assert/strict";
import { test } from "node:test";

import {
  attemptFacets,
  filterAttempts,
  filterRedGreen,
  filterRuns,
  matchesQuery,
  moveSelection,
  pageBounds,
  resolveSelection,
} from "../../src/dryheave/resources/viewer/filters.mjs";

const attempts = [
  {
    attempt_id: "a1",
    counting: "counted",
    trial_id: "t1",
    variant: "haiku",
    stage: "finished",
    mode: "native",
    raw_evidence: "available",
    current_exclusions: [],
    result: {
      outcome: "pass",
      outcome_reason: "all_met",
      counted: true,
      not_counted_reasons: [],
      case_id: "c".repeat(64),
      stop_reason: "completed",
      agent_observation: "completed",
    },
  },
  {
    attempt_id: "a2",
    counting: "excluded",
    trial_id: "t1",
    variant: "sonnet",
    stage: "finished",
    mode: "native",
    raw_evidence: "unavailable",
    current_exclusions: ["not_scored"],
    result: {
      outcome: "indeterminate",
      outcome_reason: "unclear",
      counted: false,
      not_counted_reasons: ["not_scored"],
      case_id: "d".repeat(64),
      stop_reason: "budget",
      agent_observation: null,
    },
  },
  {
    attempt_id: "a3",
    counting: "unchecked",
    trial_id: "t2",
    variant: null,
    stage: "preparing",
    mode: null,
    raw_evidence: "unavailable",
    current_exclusions: [],
    result: null,
  },
];

test("matchesQuery requires every term", () => {
  assert.equal(matchesQuery(["alpha beta"], ""), true);
  assert.equal(matchesQuery(["alpha", "beta"], "alpha beta"), true);
  assert.equal(matchesQuery(["alpha"], "alpha gamma"), false);
  assert.equal(matchesQuery(["Alpha"], "alpha"), true);
  assert.equal(matchesQuery([null, undefined, 42], "42"), true);
});

test("filterRuns matches run id, mode and truncation", () => {
  const rows = [
    { run_id: "a".repeat(32), mode: "native", experiment_id: "e", error: null, truncated: false },
    { run_id: "b".repeat(32), mode: null, experiment_id: "f", error: null, truncated: true },
    { run_id: "c".repeat(32), mode: null, experiment_id: "g", error: "integrity_error" },
  ];
  assert.deepEqual(
    filterRuns(rows, "native").map((row) => row.run_id),
    ["a".repeat(32)],
  );
  assert.deepEqual(
    filterRuns(rows, "truncated").map((row) => row.run_id),
    ["b".repeat(32)],
  );
  assert.deepEqual(
    filterRuns(rows, "integrity").map((row) => row.run_id),
    ["c".repeat(32)],
  );
  assert.equal(filterRuns(rows, "").length, 3);
});

test("filterAttempts selects a cheat-checked but ungraded attempt by its reported counting", () => {
  assert.deepEqual(
    filterAttempts(
      [
        ...attempts,
        {
          attempt_id: "a4",
          counting: "ungraded",
          trial_id: "t3",
          variant: null,
          stage: "grading",
          mode: "native",
          raw_evidence: "available",
          current_exclusions: [],
          result: { phase: "checked", counted: false, not_counted_reasons: [] },
        },
      ],
      { counting: "ungraded" },
    ).map((item) => item.attempt_id),
    ["a4"],
  );
});

test("attemptFacets lists variants including the unnamed one", () => {
  const facets = attemptFacets(attempts);
  assert.deepEqual(facets.variants, ["(no variant)", "haiku", "sonnet"]);
  assert.deepEqual(facets.stages, ["finished", "preparing"]);
});

test("filterAttempts narrows by variant, stage and counting", () => {
  assert.deepEqual(
    filterAttempts(attempts, { variant: "haiku" }).map((item) => item.attempt_id),
    ["a1"],
  );
  assert.deepEqual(
    filterAttempts(attempts, { variant: "(no variant)" }).map((item) => item.attempt_id),
    ["a3"],
  );
  assert.deepEqual(
    filterAttempts(attempts, { stage: "finished" }).map((item) => item.attempt_id),
    ["a1", "a2"],
  );
  assert.deepEqual(
    filterAttempts(attempts, { counting: "unchecked" }).map((item) => item.attempt_id),
    ["a3"],
  );
  assert.deepEqual(
    filterAttempts(attempts, { variant: "haiku", counting: "excluded" }),
    [],
  );
  assert.equal(filterAttempts(attempts, {}).length, 3);
});

test("filterAttempts searches exclusion reasons and case ids", () => {
  assert.deepEqual(
    filterAttempts(attempts, { query: "not_scored" }).map((item) => item.attempt_id),
    ["a2"],
  );
  assert.deepEqual(
    filterAttempts(attempts, { query: "d".repeat(64) }).map((item) => item.attempt_id),
    ["a2"],
  );
  assert.deepEqual(
    filterAttempts(attempts, { query: "t1 pass" }).map((item) => item.attempt_id),
    ["a1"],
  );
});

test("filterRedGreen matches verification and omissions", () => {
  const entries = [
    {
      red_green_id: "1".repeat(64),
      case_id: "c".repeat(64),
      verification: "verified",
      status: "passed",
      reason_code: null,
      omissions: [],
    },
    {
      red_green_id: "2".repeat(64),
      case_id: "c".repeat(64),
      verification: "failed",
      status: null,
      reason_code: "integrity_error",
      omissions: ["stdout"],
    },
  ];
  assert.deepEqual(
    filterRedGreen(entries, "failed").map((entry) => entry.red_green_id),
    ["2".repeat(64)],
  );
  assert.deepEqual(
    filterRedGreen(entries, "stdout").map((entry) => entry.red_green_id),
    ["2".repeat(64)],
  );
  assert.equal(filterRedGreen(entries, "").length, 2);
});

test("resolveSelection keeps a present selection and falls back to the first", () => {
  assert.equal(resolveSelection(["a", "b"], "b"), "b");
  assert.equal(resolveSelection(["a", "b"], "z"), "a");
  assert.equal(resolveSelection([], "a"), null);
});

test("moveSelection clamps at both ends", () => {
  assert.equal(moveSelection(["a", "b", "c"], "a", -1), "a");
  assert.equal(moveSelection(["a", "b", "c"], "a", 1), "b");
  assert.equal(moveSelection(["a", "b", "c"], "c", 1), "c");
  assert.equal(moveSelection([], "a", 1), null);
});

test("moveSelection starts from either end when nothing is selected", () => {
  assert.equal(moveSelection(["a", "b"], null, 1), "a");
  assert.equal(moveSelection(["a", "b"], null, -1), "b");
});

test("pageBounds reports the visible window and paging offsets", () => {
  const bounds = pageBounds({ offset: 25, limit: 25, total: 60, runs: new Array(25).fill({}) });
  assert.deepEqual(bounds, {
    first: 26,
    last: 50,
    total: 60,
    hasPrevious: true,
    hasNext: true,
    previousOffset: 0,
    nextOffset: 50,
  });
  const empty = pageBounds({ offset: 0, limit: 25, total: 0, runs: [] });
  assert.equal(empty.first, 0);
  assert.equal(empty.hasNext, false);
  assert.equal(empty.hasPrevious, false);
  assert.equal(pageBounds(null).total, 0);
});
