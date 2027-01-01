export const UNKNOWN = "unknown";

const DETAIL_TEXT = {
  ok: "Retained and readable.",
  unavailable: "Not retained.",
  invalid: "Retained but rejected as invalid.",
  omitted: "Deliberately omitted by the capture.",
  refused: "Refused before reading; over the viewer limit.",
};

const COVERAGE_TEXT = {
  complete: "complete",
  partial: "partial",
  unknown: UNKNOWN,
  fixture: "fixture (offline)",
};

export function isNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

export function formatCount(value) {
  return Number.isInteger(value) ? String(value) : UNKNOWN;
}

export function formatNumber(value, digits = 2) {
  return isNumber(value) ? value.toFixed(digits) : UNKNOWN;
}

export function formatSeconds(value) {
  return isNumber(value) ? `${value.toFixed(2)} s` : UNKNOWN;
}

export function formatRate(value) {
  return isNumber(value) ? `${(value * 100).toFixed(1)}%` : UNKNOWN;
}

export function formatBytes(value) {
  if (!Number.isInteger(value) || value < 0) {
    return UNKNOWN;
  }
  if (value < 1024) {
    return `${value} B`;
  }
  const units = ["KiB", "MiB", "GiB"];
  let size = value / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(1)} ${units[unit]}`;
}

export function formatTimestamp(value) {
  if (typeof value !== "string" || value === "") {
    return UNKNOWN;
  }
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) {
    return value;
  }
  return `${new Date(parsed).toISOString().slice(0, 19).replace("T", " ")}Z`;
}

export function shortId(value, head = 12) {
  if (typeof value !== "string" || value === "") {
    return UNKNOWN;
  }
  return value.length <= head ? value : `${value.slice(0, head)}…`;
}

export function formatMoney(amount, currency) {
  if (!isNumber(amount)) {
    return UNKNOWN;
  }
  return `${amount.toFixed(4)} ${currency ? currency : "(currency unrecorded)"}`;
}

export function formatSpend(byCurrency) {
  const entries = Object.entries(byCurrency ?? {});
  if (entries.length === 0) {
    return "none observed";
  }
  entries.sort((left, right) => (left[0] < right[0] ? -1 : left[0] > right[0] ? 1 : 0));
  return entries.map(([currency, amount]) => formatMoney(amount, currency)).join(" · ");
}

export function describeSpend(group) {
  if (!group) {
    return UNKNOWN;
  }
  const parts = [`observed spend ${formatSpend(group.known_spend_by_currency)}`];
  const records = group.unknown_cost_records ?? 0;
  const attempts = group.partial_cost_attempts ?? 0;
  parts.push(
    records === 0
      ? "no usage records with unknown cost"
      : `${records} usage record(s) with unknown cost`,
  );
  if (attempts > 0) {
    parts.push(`${attempts} attempt(s) with partial telemetry`);
  }
  parts.push("every retained attempt counted, retries included");
  return parts.join(" · ");
}

export function formatDistribution(distribution, format = formatNumber) {
  if (!distribution) {
    return UNKNOWN;
  }
  const observed = distribution.count ?? 0;
  const missing = distribution.unknown ?? 0;
  const head = observed === 0 ? "no observed values" : `n=${observed}`;
  const tail = missing === 0 ? "" : ` · ${missing} unknown`;
  if (observed === 0) {
    return `${head}${tail}`;
  }
  const body = [
    `min ${format(distribution.minimum)}`,
    `median ${format(distribution.median)}`,
    `max ${format(distribution.maximum)}`,
    `mean ${format(distribution.mean)}`,
    `sd ${format(distribution.stdev)}`,
  ].join(" · ");
  return `${head} · ${body}${tail}`;
}

export function groupDefinitions(group) {
  const whole = (value) => formatNumber(value, 0);
  return [
    ["Agent duration (counted)", formatDistribution(group?.durations, formatSeconds)],
    ["Agent uncached input tokens (counted)", formatDistribution(group?.input_tokens, whole)],
    ["Agent total output tokens (counted)", formatDistribution(group?.output_tokens, whole)],
    ["Accepted turns (counted)", formatDistribution(group?.accepted_turns, whole)],
    [
      "Per-attempt cost (API-equivalent estimate) across every role "
        + "(single currency, complete telemetry only)",
      formatDistribution(group?.costs, (value) => formatNumber(value, 4)),
    ],
  ];
}

export function tokenLines(usage) {
  if (!usage) {
    return [];
  }
  return [
    ["Uncached input", formatCount(usage.uncached_input)],
    ["Cache read", formatCount(usage.cache_read)],
    ["Cache write", formatCount(usage.cache_write)],
    ["Total output", formatCount(usage.output)],
    ["Reasoning (subset of output)", formatCount(usage.reasoning)],
    ["Provenance", usage.provenance || UNKNOWN],
  ];
}

export function describeCoverage(coverage) {
  return COVERAGE_TEXT[coverage] ?? UNKNOWN;
}

export function describeRole(role) {
  if (!role) {
    return UNKNOWN;
  }
  const tokens = role.known_tokens ?? null;
  return [
    `known cost (API-equivalent estimate) ${formatMoney(role.known_cost, role.currency)}`,
    `output ${formatCount(tokens?.output)}`,
    `reasoning ${formatCount(tokens?.reasoning)} of that output`,
    `coverage ${describeCoverage(role.coverage)}`,
    `${(role.records ?? []).length} usage record(s)`,
  ].join(" · ");
}

export function priceBasis(records) {
  const kinds = new Map();
  const currencies = new Set();
  const versions = new Set();
  const dates = new Set();
  const bases = new Map();
  for (const record of records ?? []) {
    const kind = record.cost_kind ?? UNKNOWN;
    kinds.set(kind, (kinds.get(kind) ?? 0) + 1);
    const basis = record.model_basis ?? UNKNOWN;
    bases.set(basis, (bases.get(basis) ?? 0) + 1);
    if (record.currency) {
      currencies.add(record.currency);
    }
    if (record.price_version) {
      versions.add(record.price_version);
    }
    if (record.price_date) {
      dates.add(record.price_date);
    }
  }
  const sorted = (values) => [...values].sort();
  return {
    kinds: sorted(kinds.keys()).map((kind) => [kind, kinds.get(kind)]),
    bases: sorted(bases.keys()).map((basis) => [basis, bases.get(basis)]),
    currencies: sorted(currencies),
    versions: sorted(versions),
    dates: sorted(dates),
  };
}

export function describePriceBasis(basis) {
  if (!basis) {
    return UNKNOWN;
  }
  const list = (values, empty) => (values.length === 0 ? empty : values.join(", "));
  return [
    `cost kinds ${list(
      basis.kinds.map(([kind, count]) => `${kind}×${count}`),
      "none",
    )}`,
    `model basis ${list(
      basis.bases.map(([name, count]) => `${name}×${count}`),
      "none",
    )}`,
    `currencies ${list(basis.currencies, "unrecorded")}`,
    `price tables ${list(basis.versions, "unrecorded")}`,
    `price dates ${list(basis.dates, "unrecorded")}`,
  ].join(" · ");
}

export const ROLE_ORDER = ["agent", "simulated_user", "judge"];

function emptyTotal(role) {
  return {
    role,
    attempts: 0,
    records: [],
    spend: {},
    unknownCostRecords: 0,
    knownOutput: 0,
    unknownOutput: 0,
    knownReasoning: 0,
    unknownReasoning: 0,
    knownInput: 0,
    unknownInput: 0,
    coverage: {},
  };
}

function addTokens(total, usage) {
  const fields = [
    ["output", "knownOutput", "unknownOutput"],
    ["reasoning", "knownReasoning", "unknownReasoning"],
    ["uncached_input", "knownInput", "unknownInput"],
  ];
  for (const [field, known, unknown] of fields) {
    const value = usage ? usage[field] : null;
    if (Number.isInteger(value)) {
      total[known] += value;
    } else {
      total[unknown] += 1;
    }
  }
}

export function attemptRoles(attempt) {
  const own = attempt?.roles ?? [];
  if (own.length > 0) {
    return own;
  }
  return attempt?.result?.roles ?? [];
}

export function roleTotals(attempts) {
  const totals = new Map();
  for (const attempt of attempts ?? []) {
    for (const metrics of attemptRoles(attempt)) {
      const total = totals.get(metrics.role) ?? emptyTotal(metrics.role);
      total.attempts += 1;
      total.coverage[metrics.coverage] = (total.coverage[metrics.coverage] ?? 0) + 1;
      addTokens(total, metrics.known_tokens);
      for (const record of metrics.records ?? []) {
        total.records.push(record);
        if (!isNumber(record.cost)) {
          total.unknownCostRecords += 1;
        } else if (record.cost || record.currency) {
          const currency = record.currency || "UNSPECIFIED";
          total.spend[currency] = (total.spend[currency] ?? 0) + record.cost;
        }
      }
      totals.set(metrics.role, total);
    }
  }
  const ordered = [...totals.values()];
  ordered.sort((left, right) => ROLE_ORDER.indexOf(left.role) - ROLE_ORDER.indexOf(right.role));
  return ordered;
}

export function describeRoleTotal(total) {
  if (!total) {
    return UNKNOWN;
  }
  const missing = (count) => (count === 0 ? "" : ` (unknown in ${count} attempt-role set(s))`);
  const coverage = Object.keys(total.coverage)
    .sort()
    .map((name) => `${describeCoverage(name)}×${total.coverage[name]}`)
    .join(", ");
  return [
    `${total.attempts} attempt-role record set(s)`,
    `spend (API-equivalent estimate) ${formatSpend(total.spend)}`,
    `${total.unknownCostRecords} usage record(s) with unknown cost`,
    `input ${total.knownInput}${missing(total.unknownInput)}`,
    `output ${total.knownOutput}${missing(total.unknownOutput)}`,
    `reasoning ${total.knownReasoning}${missing(total.unknownReasoning)} of that output`,
    `coverage ${coverage || "none"}`,
  ].join(" · ");
}

export function describeRunRow(row) {
  if (!row) {
    return UNKNOWN;
  }
  if (row.error) {
    return `Unreadable row: ${row.error}`;
  }
  const snapshot = row.truncated && row.counted_through != null;
  const bound = row.truncated && !snapshot ? "at least " : "";
  const asOf = snapshot ? ` as of event ${formatCount(row.counted_through)}` : "";
  const prefix =
    row.observed_events === 0
      ? "no complete event fit the row budget"
      : `${formatCount(row.observed_events)} event(s) read`;
  const sequence = row.truncated
    ? `durable sequence unknown; ${prefix}`
    : `durable sequence ${formatCount(row.durable_sequence)}`;
  return [
    `${bound}${formatCount(row.finished)} of ${bound}${formatCount(row.attempts)} attempt(s) finished${asOf}`,
    `mode ${row.mode ?? UNKNOWN}`,
    sequence,
  ].join(" · ");
}

export function describeGroup(group) {
  if (!group) {
    return UNKNOWN;
  }
  return [
    `${formatCount(group.attempts)} attempt(s)`,
    `${formatCount(group.completed)} finished`,
    `${formatCount(group.scored)} scored`,
    `${formatCount(group.counted)} counted`,
    `${formatCount(group.counted_passes)} counted pass(es)`,
    `completion rate ${formatRate(group.counted_completion_rate)} of counted`,
    `${formatCount(group.cheat_check_excluded)} cheat-check excluded`,
    `${formatCount(group.agents_reporting_completion)} agent(s) claiming completion`,
  ].join(" · ");
}

export function groupLabel(group) {
  if (!group) {
    return UNKNOWN;
  }
  const variant = group.variant ? group.variant : "(no variant)";
  return `${variant} · ${group.mode ?? UNKNOWN}`;
}

export function describeCompletion(result) {
  if (!result) {
    return "No grading retained for this attempt.";
  }
  const exclusions = result.not_counted_reasons ?? [];
  return [
    `outcome ${result.outcome ?? UNKNOWN}${
      result.outcome_reason && result.outcome !== "pass" ? ` (${result.outcome_reason})` : ""
    }`,
    result.counted ? "counted" : "not counted",
    `phase ${result.phase ?? UNKNOWN}`,
    exclusions.length === 0 ? "all counted" : `not counted: ${exclusions.join(", ")}`,
  ].join(" · ");
}

export function describeCheatCheck(cheatCheck) {
  if (!cheatCheck) {
    return "No cheat check retained.";
  }
  return [
    `input integrity ${cheatCheck.input_integrity ?? UNKNOWN}`,
    `capture integrity ${cheatCheck.capture_integrity ?? UNKNOWN}`,
    `cleanup ${cheatCheck.cleanup ?? UNKNOWN}`,
    cheatCheck.capture_complete ? "capture complete" : "capture incomplete",
    `${(cheatCheck.findings ?? []).length} finding(s)`,
  ].join(" · ");
}

export function describeRedGreen(status) {
  return status ?? "not checked; judge criteria are graded separately";
}

export function describeDetail(view) {
  if (!view) {
    return UNKNOWN;
  }
  const base = DETAIL_TEXT[view.status] ?? `Unexpected status: ${view.status}`;
  const parts = [base];
  if (view.reason) {
    parts.push(view.reason);
  }
  if (view.reason_code) {
    parts.push(`Reason code: ${view.reason_code}.`);
  }
  if (view.status === "refused" && Number.isInteger(view.limit_bytes)) {
    parts.push(`Limit: ${formatBytes(view.limit_bytes)}.`);
  }
  return parts.join(" ");
}

export function errorMessage(status, payload) {
  const envelope = payload && typeof payload === "object" ? payload.error : null;
  if (envelope && typeof envelope === "object" && typeof envelope.message === "string") {
    const code = typeof envelope.code === "string" ? envelope.code : "error";
    return `${envelope.message} (${code})`;
  }
  return `The viewer returned HTTP ${status} without a readable error body.`;
}

export function describePairing(comparison) {
  if (!comparison) {
    return UNKNOWN;
  }
  return [
    `${formatCount(comparison.paired_count)} latest-compatible pair(s)`,
    `${formatCount(comparison.excluded_before)} before attempt(s) unpaired`,
    `${formatCount(comparison.excluded_after)} after attempt(s) unpaired`,
    `before sequence ${formatCount(comparison.before_sequence)}`,
    `after sequence ${formatCount(comparison.after_sequence)}`,
  ].join(" · ");
}

export const BASE64_NOTE = "Content is not valid UTF-8; the exact bytes are shown base64-encoded.";

export function contentNotes(view) {
  return view && view.encoding === "base64" ? [BASE64_NOTE] : [];
}

export function reasoningMap(items, idField) {
  const map = new Map();
  for (const item of items ?? []) {
    if (typeof item.rationale === "string" && item.rationale !== "") {
      map.set(item[idField], item.rationale);
    }
  }
  return map;
}

export function formatMetricValue(value) {
  if (value === null || value === undefined) {
    return UNKNOWN;
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  return String(value);
}

export function labelNames(index, value) {
  if (!index || typeof value !== "string" || value === "") {
    return [];
  }
  const names = Object.prototype.hasOwnProperty.call(index, value) ? index[value] : null;
  return Array.isArray(names) ? names.filter((name) => typeof name === "string") : [];
}

export function labelledId(value, names) {
  const identifier = typeof value === "string" && value !== "" ? value : UNKNOWN;
  return names && names.length > 0 ? `${identifier} (label ${names.join(", ")})` : identifier;
}

export function chipTitle(label, value, names) {
  return `${label}: ${labelledId(value, names)}`;
}

export const OUTCOME_MARKS = { pass: "✓", fail: "✗", indeterminate: "?" };

export const REPORT_WORDS = {
  unmet: "not met",
  disputed: "conflicting",
  indeterminate: "no verdict",
  all_met: "all met",
  budget_exhausted: "budget exhausted",
  phase_unreached: "phase not reached",
  simulated_user_failed: "simulated user failed",
  grading_error: "grading error",
};

export function reportWord(value) {
  return Object.hasOwn(REPORT_WORDS, value) ? REPORT_WORDS[value] : value;
}

export const OUTCOME_CLASSES = { pass: "pass", fail: "fail", indeterminate: "" };

export const DONE_CHECK_MARKS = { passed: "✓", failed: "✗", unavailable: "?" };

export const DONE_CHECK_CLASSES = { passed: "pass", failed: "fail", unavailable: "unavailable" };

export const TOPLINE_LEGEND =
  "Outcome comes from final grading: ✓ every must criterion met, ✗ a must criterion not met at the end, " +
  "? no verdict (conflicting, unclear, a phase never reached, or a grading error); variant rows " +
  "count passes, unaided score and nudge rounds over counted attempts. Unaided score is the mean " +
  "credit over the must criteria the " +
  "user did not volunteer: 1 unprompted, 0.75 mentioned by the user in a reply, 0.25 nudged " +
  "(met after the user pointed it out, even when the agent's terminal never accepted that " +
  "nudge), 0 missed. Turns, time, tokens and cost are the agent's alone, without the simulated user and the " +
  "judge, and time excludes done checks; tokens include cache reads and writes, and cost is an " +
  "API list-price estimate. Right first time is the first done check's result (✓ passed, ✗ failed, " +
  "? unavailable, – no done check); nudge rounds count rounds in which the user pointed out " +
  "criteria not met; follow-ups shows delivered over declared follow-ups, off when follow-ups are off, or – without done checks. " +
  "Variant rows average the attempts below them; retried attempts are left out.";

export function formatDuration(value) {
  if (!isNumber(value)) {
    return UNKNOWN;
  }
  const total = Math.round(value);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return minutes ? `${minutes}m ${String(seconds).padStart(2, "0")}s` : `${seconds}s`;
}

export function formatTokens(value) {
  if (!isNumber(value)) {
    return UNKNOWN;
  }
  if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(2)}M`;
  }
  return value >= 1_000 ? `${(value / 1_000).toFixed(1)}k` : value.toFixed(0);
}

export function formatCost(value, currency) {
  if (!isNumber(value)) {
    return UNKNOWN;
  }
  return currency === "USD" ? `$${value.toFixed(2)}` : `${value.toFixed(2)} ${currency ?? ""}`.trim();
}

export function formatTurns(value) {
  if (!isNumber(value)) {
    return UNKNOWN;
  }
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}
