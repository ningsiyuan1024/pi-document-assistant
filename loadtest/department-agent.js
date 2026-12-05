import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { Counter, Rate, Trend } from 'k6/metrics';

function required(name) {
  const value = (__ENV[name] || '').trim();
  if (!value) throw new Error(`${name} is required`);
  return value;
}

function positiveInteger(name, fallback) {
  const value = Number(__ENV[name] || fallback);
  if (!Number.isSafeInteger(value) || value < 1) {
    throw new Error(`${name} must be a positive integer`);
  }
  return value;
}

const base = required('BASE_URL').replace(/\/+$/, '');
const dept = required('DEPT_ID');
const token = required('INTERNAL_API_TOKEN');
const query = required('TEST_QUERY');
const expectedTerm = required('EXPECTED_ANSWER_TERM');
const expectedFile = required('EXPECTED_SOURCE_FILE');
const topology = __ENV.TOPOLOGY || 'single-process';
const replicas = positiveInteger('REPLICAS', 1);
if (!['single-process', 'kubernetes'].includes(topology) || (topology === 'single-process' && replicas !== 1)) {
  throw new Error('TOPOLOGY must be single-process (REPLICAS=1) or kubernetes');
}

const executor = __ENV.LOAD_EXECUTOR || 'constant-vus';
const timeout = __ENV.REQUEST_TIMEOUT || '10s';
const gracefulStop = __ENV.GRACEFUL_STOP || '15s';
let scenario;
switch (executor) {
  case 'constant-vus':
    scenario = {
      executor, vus: positiveInteger('VUS', 1), duration: __ENV.DURATION || '10s', gracefulStop,
    };
    break;
  case 'ramping-arrival-rate': {
    const preAllocatedVUs = positiveInteger('PRE_ALLOCATED_VUS', 20);
    const maxVUs = positiveInteger('MAX_VUS', 300);
    if (maxVUs < preAllocatedVUs) throw new Error('MAX_VUS must be at least PRE_ALLOCATED_VUS');
    const target = positiveInteger('TARGET_RATE', 50);
    scenario = {
      executor, startRate: positiveInteger('START_RATE', 5), timeUnit: '1s', preAllocatedVUs, maxVUs,
      stages: [
        { target, duration: __ENV.RAMP || '30s' },
        { target, duration: __ENV.HOLD || '2m' },
      ],
      gracefulStop,
    };
    break;
  }
  default:
    throw new Error('LOAD_EXECUTOR must be constant-vus or ramping-arrival-rate');
}

const usefulAnswers = new Counter('useful_answers');
const answerErrors = new Rate('answer_errors');
const usefulAnswerDuration = new Trend('useful_answer_duration', true);

export const options = {
  scenarios: { dept_agent: scenario },
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)'],
  thresholds: {
    answer_errors: ['rate<0.01'],
    useful_answers: ['count>0'],
    http_req_duration: ['p(95)<8000'],
    ...(executor === 'ramping-arrival-rate' ? { dropped_iterations: ['count==0'] } : {}),
  },
};

function hasExpectedEvidence(response) {
  if (response.status !== 200) return false;
  let payload;
  try {
    payload = response.json();
  } catch (_) {
    return false;
  }
  const result = payload?.data;
  if (payload?.code !== 0 || typeof result?.answer !== 'string' ||
      result.verification?.has_evidence !== true ||
      !['passed', 'extractive'].includes(result.verification?.status) ||
      !Array.isArray(result.dept_ids) || result.dept_ids.length !== 1 || result.dept_ids[0] !== dept ||
      !Array.isArray(result.citations) || result.citations.some((source) => source?.dept_id !== dept)) {
    return false;
  }
  return result.citations.some((source, index) => {
    const marker = `[来源${index + 1}]`;
    return source.file_name === expectedFile && typeof source.doc_id === 'string' && !!source.doc_id &&
      Number.isInteger(source.chunk_index) && typeof source.snippet === 'string' &&
      source.snippet.includes(expectedTerm) &&
      result.answer.split('\n').some((line) => line.includes(expectedTerm) && line.includes(marker));
  });
}

export function setup() {
  const scenarios = exec.test.options.scenarios;
  if (!scenarios?.dept_agent || Object.keys(scenarios).length !== 1 ||
      scenarios.dept_agent.executor !== scenario.executor) {
    throw new Error('Use -e workload variables instead of k6 scenario overrides such as --vus or --duration');
  }
  return { sessionPrefix: __ENV.RUN_ID || `loadtest-${Date.now()}` };
}

export default function ({ sessionPrefix }) {
  const response = http.post(`${base}/api/v1/internal/dept/answer`, JSON.stringify({
    query, dept_id: dept,
    session_id: `${sessionPrefix}-${exec.scenario.iterationInTest}`, user_id: 'loadtest',
  }), {
    headers: { 'Content-Type': 'application/json', 'X-Internal-Token': token },
    redirects: 0,
    timeout,
  });
  const useful = hasExpectedEvidence(response);
  usefulAnswers.add(useful ? 1 : 0);
  answerErrors.add(!useful);
  if (useful) usefulAnswerDuration.add(response.timings.duration);
  check(response, {
    'HTTP 200': (result) => result.status === 200,
    'verified answer cites expected source': () => useful,
  });
}

export function handleSummary(summary) {
  const effective = exec.test.options;
  const activeScenario = effective.scenarios?.dept_agent;
  const report = {
    schema_version: 1,
    run: {
      topology, replicas,
      dataset_id: __ENV.DATASET_ID || '',
      runtime_id: __ENV.RUNTIME_ID || '',
      target: base,
      workload: {
        scenario: activeScenario && Object.fromEntries(Object.keys(scenario).map((key) => [key, activeScenario[key]])),
        execution_segment: effective.executionSegment,
        execution_segment_sequence: effective.executionSegmentSequence,
        rate_limit: effective.rps,
        min_iteration_duration: effective.minIterationDuration,
        no_connection_reuse: effective.noConnectionReuse,
        no_vu_connection_reuse: effective.noVUConnectionReuse,
        timeout, dept, query, expected_term: expectedTerm, expected_file: expectedFile,
      },
    },
    k6_summary: summary,
  };
  return { [__ENV.RESULT_FILE || 'department-agent-result.json']: JSON.stringify(report, null, 2) + '\n' };
}
