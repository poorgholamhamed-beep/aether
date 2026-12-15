(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.OptimizerMonitorState = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";
  const TYPES = new Set(["run_started", "evaluation_started", "evaluation", "run_completed", "run_failed"]);
  const STATUSES = new Set(["RUNNING", "SUCCEEDED", "FAILED"]);
  const MAX_POINTS = 500;
  const MAX_ANGLE_HISTORY = 100;

  function validNullableNumber(x) { return x === null || (typeof x === "number" && Number.isFinite(x)); }
  function validArray(x) { return x === null || (Array.isArray(x) && x.every((v) => typeof v === "number" && Number.isFinite(v))); }
  function validateEvent(e, runId) {
    if (!e || typeof e !== "object" || Array.isArray(e)) return false;
    const keys = ["approximation_ratio", "beta", "event_type", "evaluation", "expected_cut", "gamma", "run_id", "sequence", "shots", "status", "timestamp", "version"];
    if (Object.keys(e).sort().join("|") !== keys.sort().join("|")) return false;
    if (!(e.version === "1.0" && e.run_id === runId && Number.isSafeInteger(e.sequence) && e.sequence >= 1 &&
      (e.evaluation === null || (Number.isSafeInteger(e.evaluation) && e.evaluation >= 1)) &&
      validNullableNumber(e.expected_cut) && validNullableNumber(e.approximation_ratio) &&
      (e.expected_cut === null || e.expected_cut >= 0) &&
      (e.approximation_ratio === null || (e.approximation_ratio >= 0 && e.approximation_ratio <= 1 + 1e-9)) &&
      (e.shots === null || (Number.isSafeInteger(e.shots) && e.shots > 0)) &&
      validArray(e.gamma) && validArray(e.beta) && typeof e.timestamp === "string" &&
      /^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(e.timestamp) && Number.isFinite(Date.parse(e.timestamp)) &&
      TYPES.has(e.event_type) && STATUSES.has(e.status))) return false;
    if (e.event_type === "evaluation") {
      return e.status === "RUNNING" && e.evaluation !== null && e.expected_cut !== null && e.shots !== null &&
        e.gamma !== null && e.beta !== null && e.gamma.length === e.beta.length;
    }
    if (e.event_type === "evaluation_started") {
      return e.status === "RUNNING" && e.evaluation !== null &&
        [e.expected_cut, e.approximation_ratio, e.shots, e.gamma, e.beta].every((v) => v === null);
    }
    const requiredStatus = e.event_type === "run_started" ? "RUNNING" : e.event_type === "run_completed" ? "SUCCEEDED" : "FAILED";
    return e.status === requiredStatus && [e.evaluation, e.expected_cut, e.approximation_ratio, e.shots, e.gamma, e.beta].every((v) => v === null);
  }
  function createState(runId) {
    return { runId, lastSequence: 0, status: "UNKNOWN", points: [], angles: [], olderPoints: [], olderAngles: [], accepted: 0, rejected: 0, duplicates: 0, gaps: 0 };
  }
  // Return accepted, duplicate, invalid, or gap. Gaps are not applied until durable replay fills them.
  function applyEvent(state, event) {
    if (!validateEvent(event, state.runId)) { state.rejected++; return "invalid"; }
    if (event.sequence <= state.lastSequence) { state.duplicates++; return "duplicate"; }
    if (event.sequence !== state.lastSequence + 1) { state.gaps++; return "gap"; }
    state.lastSequence = event.sequence;
    state.status = event.status;
    if (event.evaluation !== null && (event.expected_cut !== null || event.approximation_ratio !== null)) {
      state.points.push({ evaluation: event.evaluation, expected_cut: event.expected_cut, approximation_ratio: event.approximation_ratio, sequence: event.sequence });
      if (state.points.length > MAX_POINTS) state.points.splice(0, state.points.length - MAX_POINTS);
    }
    if (event.gamma !== null || event.beta !== null) {
      state.angles.push({ evaluation: event.evaluation, gamma: event.gamma && event.gamma.slice(), beta: event.beta && event.beta.slice(), sequence: event.sequence });
      if (state.angles.length > MAX_ANGLE_HISTORY) state.angles.splice(0, state.angles.length - MAX_ANGLE_HISTORY);
    }
    state.accepted++;
    return "accepted";
  }
  function applyHistory(state, events) {
    let applied = 0;
    for (const e of events.slice().sort((a, b) => a.sequence - b.sequence)) {
      const outcome = applyEvent(state, e);
      if (outcome === "accepted") applied++;
    }
    return applied;
  }
  function applyOlderHistory(state, events) {
    let added = 0;
    for (const e of events) {
      if (!validateEvent(e, state.runId) || e.sequence >= state.lastSequence ||
          (state.points.length && e.sequence >= state.points[0].sequence)) { state.rejected++; continue; }
      if (state.points.some((p) => p.sequence === e.sequence) || state.angles.some((p) => p.sequence === e.sequence) ||
          state.olderPoints.some((p) => p.sequence === e.sequence) || state.olderAngles.some((p) => p.sequence === e.sequence)) continue;
      if (e.evaluation !== null && (e.expected_cut !== null || e.approximation_ratio !== null)) {
        state.olderPoints.push({ evaluation: e.evaluation, expected_cut: e.expected_cut, approximation_ratio: e.approximation_ratio, sequence: e.sequence });
      }
      if (e.gamma !== null || e.beta !== null) state.olderAngles.push({ evaluation: e.evaluation, gamma: e.gamma && e.gamma.slice(), beta: e.beta && e.beta.slice(), sequence: e.sequence });
      added++;
    }
    state.olderPoints.sort((a, b) => a.sequence - b.sequence);
    state.olderAngles.sort((a, b) => a.sequence - b.sequence);
    if (state.olderPoints.length > MAX_POINTS) state.olderPoints = state.olderPoints.slice(-MAX_POINTS);
    if (state.olderAngles.length > MAX_ANGLE_HISTORY) state.olderAngles = state.olderAngles.slice(-MAX_ANGLE_HISTORY);
    return added;
  }
  return { MAX_POINTS, MAX_ANGLE_HISTORY, validateEvent, createState, applyEvent, applyHistory, applyOlderHistory };
});
