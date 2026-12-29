import http from 'k6/http';
import { check, sleep } from 'k6';

// Same load as the original script: 30 VUs, 20 s, one fixed payload, 0.05 s pause.
export const options = {
  vus: 30,
  duration: __ENV.DURATION || '20s',
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)', 'count'],
};

// The token comes from the environment and is never written to the summary.
const TARGET_URL = __ENV.TARGET_URL || 'http://localhost:8000/api/invitations/';
const ORG_ID = __ENV.ORG_ID;
const AUTH_TOKEN = __ENV.AUTH_TOKEN;
if (!ORG_ID || !AUTH_TOKEN) {
  throw new Error('Set the ORG_ID and AUTH_TOKEN environment variables.');
}

export default function () {
  const payload = JSON.stringify({
    email: 'bench_test@example.com',
    role: 'MEMBER',
  });

  const params = {
    headers: {
      'Content-Type': 'application/json',
      'X-Organization-ID': ORG_ID,
      'Authorization': `Token ${AUTH_TOKEN}`,
    },
  };

  const res = http.post(TARGET_URL, payload, params);

  check(res, {
    'request succeeded': (r) => r.status === 201 || r.status === 200,
  });

  sleep(0.05);
}

export function handleSummary(data) {
  const out = { stdout: '' };
  out[__ENV.SUMMARY_PATH || 'summary.json'] = JSON.stringify(data, null, 2);
  return out;
}
