import {expect,it} from 'vitest';
import {modelLabel,operationText} from './operationLabels';

it.each([
  'gateway.ops.example.com:8443','service:8080','host.svc.cluster.local','db.svc',
  'worker.internal','test.local','app.corp','10.20.30.40:8080','10.20.30.40',
  'https://example.com','password=value','API_KEY = value','secret: value','token=value',
  'Bearer value','sk-fixture','{"password":"value"}','{"outer":[{"api_key":"value"}]}',
  '{"secret":"value"}','{"token":"value"}','{"access_token":"value"}',
  '{"dev_key":"demo"}','{"dtb_dev_key":"demo"}','{"pull_key":"demo"}','{"auth_code":"demo"}','{"clientSecret":"demo"}','{"accessToken":"demo"}',
  '[::1]:8080','[2001:db8::1]','2001:db8::1','::1','peer=::1; retry','peer=::1: retry','peer=::; retry',
  JSON.stringify({detail:JSON.stringify({password:'value'})}),
])('hides operational secrets and endpoints %#',value=>{
  expect(operationText(`说明 ${value}`)).toContain('已隐藏');
  expect(modelLabel(value)).toBe('受保护的模型');
});

it.each(['custom-runner','vendor/adapter','x','自定义'])('never displays routing suffix %s',suffix=>{
  expect(operationText(`model#${suffix}`)).toContain('已隐藏');
  expect(modelLabel(`model#${suffix}`)).toBe('model');
});

it.each(['任务已完成','model-v1.2','task-42','job_123','2026-06-11 12:30:00','dedupe_key: daily'])('keeps safe labels %s',value=>{
  expect(operationText(value)).toBe(value);
  expect(modelLabel(value)).toBe(value);
});
