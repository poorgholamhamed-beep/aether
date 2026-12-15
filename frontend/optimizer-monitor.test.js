"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const M = require("./optimizer-monitor.js");
function event(sequence, patch = {}) {
  return { version: "1.0", run_id: "run-uuid", sequence, evaluation: sequence, expected_cut: sequence / 2,
    approximation_ratio: Math.min(sequence / 10, 1), shots: 100, gamma: [sequence], beta: [sequence + 1],
    timestamp: "2026-12-16T00:00:00+03:30", event_type: "evaluation", status: "RUNNING", ...patch };
}
test("validates exact schema and rejects malformed fields", () => {
  assert.equal(M.validateEvent(event(1), "run-uuid"), true);
  for (const bad of [event(1, { version: "2" }), event(1, { run_id: "other" }), event(1, { sequence: 1.2 }),
    event(1, { timestamp: "2026-12-16T00:00:00" }), event(1, { gamma: [NaN] }), event(1, { status: "DONE" }),
    event(1, { event_type: "unknown" }), event(0), event(1, { evaluation: 0 }), event(1, { shots: 0 }), null, []]) assert.equal(M.validateEvent(bad, "run-uuid"), false);
});
test("validates status transition semantics", () => {
  const done = event(2, { event_type: "run_completed", status: "SUCCEEDED", evaluation: null,
    expected_cut: null, approximation_ratio: null, shots: null, gamma: null, beta: null });
  assert.equal(M.validateEvent(done, "run-uuid"), true);
  assert.equal(M.validateEvent({ ...done, status: "RUNNING" }, "run-uuid"), false);
  assert.equal(M.validateEvent({ ...done, expected_cut: 1 }, "run-uuid"), false);
  const started = event(2, { event_type: "evaluation_started", evaluation: 2, expected_cut: null,
    approximation_ratio: null, shots: null, gamma: null, beta: null });
  assert.equal(M.validateEvent(started, "run-uuid"), true);
  assert.equal(M.validateEvent({ ...started, gamma: [1] }, "run-uuid"), false);
});
test("ignores duplicates and does not apply out-of-order events", () => {
  const s = M.createState("run-uuid");
  assert.equal(M.applyEvent(s, event(1)), "accepted");
  assert.equal(M.applyEvent(s, event(1)), "duplicate");
  assert.equal(M.applyEvent(s, event(3)), "gap");
  assert.equal(s.lastSequence, 1);
  assert.equal(s.points.length, 1);
});
test("durable history fills a detected gap and duplicate replay is harmless", () => {
  const s = M.createState("run-uuid");
  assert.equal(M.applyEvent(s, event(1)), "accepted");
  assert.equal(M.applyEvent(s, event(4)), "gap");
  assert.equal(M.applyHistory(s, [event(3), event(2), event(4)]), 3);
  assert.equal(M.applyEvent(s, event(4)), "duplicate");
  assert.equal(s.lastSequence, 4);
});
test("older-history pages stay separate and bounded without rewinding or evicting the live window", () => {
  const s = M.createState("run-uuid");
  s.lastSequence = 11;
  s.points = [10, 11].map((n) => ({ evaluation:n, expected_cut:n / 2, approximation_ratio:n / 10, sequence:n }));
  assert.equal(M.applyOlderHistory(s, [event(8), event(9)]), 2);
  assert.deepEqual(s.points.map((p) => p.sequence), [10, 11]);
  assert.deepEqual(s.olderPoints.map((p) => p.sequence), [8, 9]);
  assert.equal(s.lastSequence, 11);
  assert.equal(M.applyOlderHistory(s, [event(6), event(7)]), 2);
  assert.deepEqual(s.olderPoints.map((p) => p.sequence), [6, 7, 8, 9]);
  assert.deepEqual(s.olderAngles.map((p) => p.sequence), [6, 7, 8, 9]);
});
test("accumulated older history stays capped across pages", () => {
  const s = M.createState("run-uuid");
  s.lastSequence = 1000;
  s.points = [{ evaluation:1000, expected_cut:1, approximation_ratio:1, sequence:1000 }];
  M.applyOlderHistory(s, Array.from({length:600}, (_, i) => event(i + 1)));
  assert.equal(s.olderPoints.length, M.MAX_POINTS);
  assert.equal(s.olderPoints[0].sequence, 101);
  assert.equal(s.olderAngles.length, M.MAX_ANGLE_HISTORY);
  assert.equal(s.olderAngles[0].sequence, 501);
});
test("10k messages retain at most 500 metric points and bounded angle snapshots", () => {
  const s = M.createState("run-uuid");
  for (let i = 1; i <= 10000; i++) assert.equal(M.applyEvent(s, event(i)), "accepted");
  assert.equal(s.accepted, 10000);
  assert.equal(s.points.length, 500);
  assert.equal(s.points[0].evaluation, 9501);
  assert.equal(s.angles.length, M.MAX_ANGLE_HISTORY);
  assert.equal(s.angles[0].sequence, 9901);
  assert.equal(s.lastSequence, 10000);
});
