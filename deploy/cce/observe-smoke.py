#!/usr/bin/env python3
"""Synthetic receiver/query validation, never a benchmark or model run."""
import argparse
import json
from pathlib import Path
import secrets
import subprocess
import time
import urllib.parse
import urllib.request

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()

def service(name, port):
    data = json.loads(subprocess.check_output(['kubectl', '-n', 'aries-cce', 'get', 'service', name, '-o', 'json']))
    return 'http://' + data['spec']['clusterIP'] + ':' + str(port)

def post(url, payload):
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=20) as response:
        return {'http_status': response.status, 'response': response.read(4096).decode()}

def get(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)

jaeger = service('aries-jaeger', 16686)
otlp = service('aries-jaeger', 4318)
prom = service('aries-prometheus', 9090)
trace_id, span_id = secrets.token_hex(16), secrets.token_hex(8)
start = time.time_ns()
resource = {'attributes': [{'key': 'service.name', 'value': {'stringValue': 'aries-cce-deployment-validation'}}]}
trace = {'resourceSpans': [{'resource': resource, 'scopeSpans': [{'scope': {'name': 'deployment-validation'}, 'spans': [{
    'traceId': trace_id, 'spanId': span_id, 'name': 'synthetic-receiver-query-check', 'kind': 1,
    'startTimeUnixNano': str(start), 'endTimeUnixNano': str(start + 1000000),
    'attributes': [{'key': 'measurement.kind', 'value': {'stringValue': 'synthetic_infrastructure_check'}}]}]}]}]}
metric = {'resourceMetrics': [{'resource': resource, 'scopeMetrics': [{'scope': {'name': 'deployment-validation'}, 'metrics': [{
    'name': 'aries_cce_deployment_probe', 'gauge': {'dataPoints': [{'timeUnixNano': str(start), 'asInt': '1'}]}}]}]}]}
# Exactly one send per receiver. Querying independently establishes visibility.
report = {'synthetic': True, 'benchmark_sample': False, 'trace_id': trace_id,
          'traces_delivery': post(otlp + '/v1/traces', trace),
          'metrics_delivery': post(prom + '/api/v1/otlp/v1/metrics', metric)}
for _ in range(12):
    try:
        data = get(jaeger + '/api/v3/traces/' + trace_id)
        if 'synthetic-receiver-query-check' in json.dumps(data):
            report['trace_query_verified'] = True
            break
    except Exception:
        pass
    time.sleep(1)
query = get(prom + '/api/v1/query?query=' + urllib.parse.quote('aries_cce_deployment_probe'))
report['metric_query_verified'] = query.get('status') == 'success' and any(float(row['value'][1]) == 1 for row in query.get('data', {}).get('result', []))
report['trace_query_verified'] = report.get('trace_query_verified', False)
report['passed'] = report['trace_query_verified'] and report['metric_query_verified']
args.output.write_text(json.dumps(report, indent=2) + '\n')
print(json.dumps(report))
raise SystemExit(0 if report['passed'] else 1)
