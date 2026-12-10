// k6 load test for the gateway's chat endpoint (ROADMAP Phase 1, step 8).
//
// What it measures: how latency changes as load goes up. It offers the
// gateway a series of fixed request rates ("steps"), one after another, and
// records for each step the latency every request saw and how much work
// actually got done. Plotted together (loadtest/chart.py), that is the
// latency/throughput curve: flat while the model keeps up, then bending
// sharply upward once requests start queueing. Where it bends is the number
// Phase 1 is about, and the baseline that batching (step 7) has to beat.
// Design and reasoning: docs/adr/005-load-testing-with-k6.md.
// Walkthrough: docs/walkthroughs/phase-1-loadtest.md
//
// Run it with `make loadtest`, which runs this file in k6's container on the
// stack's network. Settings come from environment variables (all optional
// except MAF_KEY):
//
//   MAF_KEY         API key of the tenant the test runs as. Required. Use a
//                   tenant whose budget is far above what the model can
//                   produce (the walkthrough creates one), or budget
//                   rejections end the run (see thresholds below).
//   BASE_URL        Gateway address. Default http://gateway:8000 (the service
//                   name on the compose network).
//   MODEL           Default qwen2.5:0.5b, the model the stack pulls.
//   RATES           Offered request rates per second, one step each, in
//                   order. Default 0.25,0.5,1,2,4.
//   STEP_DURATION   How long each step offers its rate. Default 60s.
//   STEP_GAP        Pause between steps, so requests still running from one
//                   step finish before the next starts. Default 30s.
//   MAX_TOKENS      Output length cap per request. Default 128.
//   STREAM          true (default) or false.
//   RUN             A name for this run; results go to /results/<RUN>.json
//                   (loadtest/results/ on your machine). Default "summary".
//                   Name runs to compare them, e.g. RUN=parallel-2.

import http from 'k6/http';
import { check } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

// --- Settings ----------------------------------------------------------------

const BASE_URL = __ENV.BASE_URL || 'http://gateway:8000';
const MODEL = __ENV.MODEL || 'qwen2.5:0.5b';
const RATES = (__ENV.RATES || '0.25,0.5,1,2,4').split(',').map(Number);
const STEP_DURATION_S = seconds(__ENV.STEP_DURATION || '60s');
const STEP_GAP_S = seconds(__ENV.STEP_GAP || '30s');
const MAX_TOKENS = Number(__ENV.MAX_TOKENS || 128);
const STREAM = (__ENV.STREAM || 'true') === 'true';
const RUN = __ENV.RUN || 'summary';
if (!/^[A-Za-z0-9_-]+$/.test(RUN)) throw new Error(`RUN may hold letters, digits, - and _ only, got "${RUN}"`);
const RESULTS = `/results/${RUN}.json`;

// Read here, in the init context, so a missing key stops the run before any
// request is sent. The key is only ever put in a request header; it is never
// logged or written to the summary. (Do not run k6 with --http-debug=full
// against a real key: that option prints request headers, including this one.)
const API_KEY = __ENV.MAF_KEY;
if (!API_KEY) {
  throw new Error('MAF_KEY is not set. Create a key for the load test tenant first (see the walkthrough).');
}

for (const rate of RATES) {
  if (!(rate > 0)) throw new Error(`RATES must be positive numbers, got "${__ENV.RATES}"`);
}

// "90s", "2m", "1m30s" or a bare number of seconds -> seconds.
function seconds(text) {
  const match = /^(?:(\d+)m)?(?:(\d+)s)?$/.exec(text);
  if (/^\d+$/.test(text)) return Number(text);
  if (!match || (!match[1] && !match[2])) throw new Error(`Not a duration: "${text}"`);
  return Number(match[1] || 0) * 60 + Number(match[2] || 0);
}

// --- Scenarios: one per step ---------------------------------------------------
//
// Why an arrival-rate ("open") model and not a fixed number of virtual users
// ("closed" model): with N users that each wait for their answer before
// sending the next request, a slow gateway automatically receives fewer
// requests, so the test backs off exactly when the system struggles and the
// queueing it should reveal never builds up. Real clients do not wait for
// each other. constant-arrival-rate starts requests on a fixed schedule no
// matter how slow the answers are, so overload shows up as rising latency
// and, past a point, as "dropped iterations" (k6 had no free VU to start a
// request on time). See ADR-005 §2.
//
// Each step is its own scenario, so k6 tags every measurement with the
// step's name (scenario: step_1, step_2, ...) and the summary can report
// each step separately.

const scenarios = {};
RATES.forEach((rate, i) => {
  // k6 rates are whole numbers of iterations per timeUnit, so 0.25/s is
  // written as 1 per 4000 ms.
  const timeUnitMs = rate >= 1 ? 1000 : Math.round(1000 / rate);
  const perUnit = rate >= 1 ? rate : 1;
  if (!Number.isInteger(perUnit)) {
    throw new Error(`Rates of 1/s or more must be whole numbers, got ${rate}`);
  }
  // A virtual user (VU) runs one request at a time, so the step needs as many
  // VUs as requests in flight at once: rate x answer time. maxVUs allows for
  // answers of up to 60 s. k6 starts with preAllocatedVUs and adds more as
  // needed; starting 50 up front means early drops are not just k6 warming up.
  const inFlight = Math.ceil(rate * 60);
  scenarios[`step_${i + 1}`] = {
    executor: 'constant-arrival-rate',
    rate: perUnit,
    timeUnit: `${timeUnitMs}ms`,
    duration: `${STEP_DURATION_S}s`,
    preAllocatedVUs: Math.min(inFlight, 50),
    maxVUs: Math.max(inFlight, 50),
    startTime: `${i * (STEP_DURATION_S + STEP_GAP_S)}s`,
    // Requests still running when the step ends get this long to finish
    // before k6 interrupts them. Equal to the gap, so the next step starts
    // with nothing left over from this one. An interrupted request has no
    // latency to record, so its absence makes p99 look better than it was:
    // the summary reports how many there were, and a step with many needs a
    // longer STEP_GAP to be measured fully.
    gracefulStop: `${STEP_GAP_S}s`,
    tags: { offered_rps: String(rate) },
  };
});

// --- Metrics -------------------------------------------------------------------
//
// k6 already records http_req_duration (whole request, first byte sent to
// last byte received, which for a stream is the end of the answer) and
// http_req_waiting (time to the first response byte). These add what k6
// cannot know about an LLM call.

// Completion tokens per successful request, from the `usage` the model
// reports. Summed per step, it gives output tokens per second.
const completionTokens = new Counter('completion_tokens');
// Requests the gateway refused for budget (429). Any at all means the test
// measured the budget, not the model, so a threshold below fails the run.
const budgetRejections = new Counter('budget_rejections');
// Share of responses that were not a complete, successful answer.
const failed = new Rate('chat_failed');
// End-to-end latency of successful requests only. A fast 502 must not make
// the latency curve look better (http_req_duration includes failures).
const okDuration = new Trend('chat_ok_duration', true);

// --- Thresholds ----------------------------------------------------------------
//
// k6's summary only reports a metric per step if some threshold mentions that
// step's sub-metric, so each step gets thresholds that always pass ("p(99)>=0",
// "count>=0"). They exist to make k6 compute the per-step numbers chart.py
// plots. The two real pass/fail rules are at the end.

const thresholds = {};
Object.keys(scenarios).forEach((name) => {
  thresholds[`chat_ok_duration{scenario:${name}}`] = ['p(99)>=0'];
  thresholds[`http_req_waiting{scenario:${name}}`] = ['p(99)>=0'];
  thresholds[`completion_tokens{scenario:${name}}`] = ['count>=0'];
  thresholds[`chat_failed{scenario:${name}}`] = ['rate>=0'];
  thresholds[`iterations{scenario:${name}}`] = ['count>=0'];
  thresholds[`dropped_iterations{scenario:${name}}`] = ['count>=0'];
});
thresholds.budget_rejections = ['count==0'];

export const options = {
  scenarios,
  thresholds,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'],
  // Never send the client's own cookies or follow redirects silently; the
  // gateway uses neither, and an unexpected redirect should show as a failure.
  maxRedirects: 0,
  // Do not keep response bodies k6 does not need. This test parses them, so
  // it asks for them per request (responseType below).
  discardResponseBodies: true,
};

// --- The request ----------------------------------------------------------------

// A few short prompts, so every step sends the same mix. Output length is
// pinned by max_tokens, which matters more than the prompt: on a CPU, time is
// mostly spent generating, one token after another.
const PROMPTS = [
  'Explain what a load balancer does in three sentences.',
  'Write a short haiku about latency.',
  'List four reasons a web request can be slow.',
  'What is the difference between throughput and latency?',
];

export function setup() {
  // Recorded so chart.py can ask Prometheus about each step's time window.
  return { startedAt: Date.now() };
}

export default function () {
  const body = {
    model: MODEL,
    messages: [{ role: 'user', content: PROMPTS[__ITER % PROMPTS.length] }],
    max_tokens: MAX_TOKENS,
    stream: STREAM,
  };
  // Ask for a final usage chunk, so streamed answers report token counts too.
  if (STREAM) body.stream_options = { include_usage: true };

  const res = http.post(`${BASE_URL}/v1/chat/completions`, JSON.stringify(body), {
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${API_KEY}`,
    },
    responseType: 'text',
    // The gateway's own upstream timeout is 120 s; wait a little longer so
    // its 504 arrives rather than k6 giving up first.
    timeout: '130s',
  });

  if (res.status === 429) budgetRejections.add(1);

  const tokens = res.status === 200 ? usageTokens(res.body) : null;
  const ok = check(res, {
    'status is 200': (r) => r.status === 200,
    'answer completed with usage': () => tokens !== null,
  });
  failed.add(!ok);
  if (ok) {
    okDuration.add(res.timings.duration);
    completionTokens.add(tokens);
  }
}

// Completion tokens from a response body, or null if the answer did not
// complete. A non-streamed body is one JSON object with `usage`. A streamed
// body is server-sent events; the usage arrives in the last chunk before
// `data: [DONE]`, and an error the gateway reports mid-stream arrives as an
// event with an `error` field instead.
function usageTokens(text) {
  if (!text) return null;
  if (!STREAM) {
    try {
      const usage = JSON.parse(text).usage;
      return usage ? usage.completion_tokens : null;
    } catch (e) {
      return null;
    }
  }
  let tokens = null;
  let done = false;
  for (const line of text.split('\n')) {
    if (!line.startsWith('data: ')) continue;
    const data = line.slice(6).trim();
    if (data === '[DONE]') {
      done = true;
      continue;
    }
    let event;
    try {
      event = JSON.parse(data);
    } catch (e) {
      return null;
    }
    if (event.error) return null;
    if (event.usage) tokens = event.usage.completion_tokens;
  }
  return done ? tokens : null;
}

// --- Output -------------------------------------------------------------------
//
// Write the full summary (every metric, per step) as JSON for chart.py, with
// the run's settings added so the chart can label itself. Also print k6's
// usual text summary to the terminal.

export function handleSummary(data) {
  data.run = {
    started_at_ms: data.setup_data ? data.setup_data.startedAt : null,
    name: RUN,
    base_url: BASE_URL,
    model: MODEL,
    rates: RATES,
    step_duration_s: STEP_DURATION_S,
    step_gap_s: STEP_GAP_S,
    max_tokens: MAX_TOKENS,
    stream: STREAM,
  };
  return {
    [RESULTS]: JSON.stringify(data, null, 2),
    stdout: textSummary(data),
  };
}

// A short per-step table instead of k6's long default summary, because the
// per-step numbers are what this test is for.
function textSummary(data) {
  const m = data.metrics;
  const lines = ['', 'step  offered/s  done/s  failed  dropped  cut off  p50 s   p99 s   tokens/s'];
  RATES.forEach((rate, i) => {
    const s = `scenario:step_${i + 1}`;
    const ok = m[`chat_ok_duration{${s}}`];
    const n = (name) => (m[`${name}{${s}}`] ? m[`${name}{${s}}`].values : {});
    const done = (ok ? ok.values.count : 0) / STEP_DURATION_S;
    const fmt = (v, d) => (v === undefined ? '-' : v.toFixed(d));
    lines.push(
      [
        String(i + 1).padEnd(4),
        fmt(rate, 2).padStart(9),
        fmt(done, 2).padStart(7),
        fmt((n('chat_failed').rate || 0) * 100, 1).padStart(6) + '%',
        String(n('dropped_iterations').count || 0).padStart(8),
        String(cutOff(rate, n('iterations').count, n('dropped_iterations').count)).padStart(8),
        fmt(ok && ok.values.med / 1000, 2).padStart(7),
        fmt(ok && ok.values['p(99)'] / 1000, 2).padStart(7),
        fmt((n('completion_tokens').count || 0) / STEP_DURATION_S, 1).padStart(10),
      ].join(' '),
    );
  });
  lines.push(
    '',
    'done/s: answers completed per second of the step. dropped: requests k6 could not',
    'start on time. cut off: requests still running when the step\'s gap ended (their',
    'latency is missing from p50/p99). Latency is for successful answers only.',
    `Full results: ${RESULTS}`,
    '',
  );
  return lines.join('\n');
}

// Requests that were started but neither finished nor dropped: the ones k6
// interrupted at the end of the step's gap. k6 has no per-step metric for
// them, so they are worked out from the schedule.
function cutOff(rate, iterations, dropped) {
  const scheduled = Math.round(rate * STEP_DURATION_S);
  return Math.max(0, scheduled - (iterations || 0) - (dropped || 0));
}
