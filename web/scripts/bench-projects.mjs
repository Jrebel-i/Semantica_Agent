// Compare membership checks without HTTP, JSX creation or rendering.
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { visibleProjects, sameGrantProjects } from '../src/lib/rbac.ts';
import { documentSelection } from '../src/components/zoneATree.ts';

if (!process.argv[2]) throw new Error('Usage: node scripts/bench-projects.mjs /path/to/base/web/src/lib/rbac.ts');
const { isPlatformAdmin, getEffectivePermissions } = await import(pathToFileURL(process.argv[2]));

function measure(count, scenario, baseline, candidate, iterations = Math.max(1, Math.floor(10000 / count))) {
  const expected = baseline();
  const timings = [[], []];
  for (let i = 0; i < 9; i++) {
    for (const j of [i % 2, 1 - i % 2]) {
      const run = j ? candidate : baseline;
      const start = performance.now();
      let result;
      for (let n = 0; n < iterations; n++) result = run();
      const elapsed = (performance.now() - start) / iterations;
      assert.deepEqual(result, expected);
      if (i >= 2) timings[j].push(elapsed);
    }
  }
  const [before, after] = timings.map(times => times.sort((a, b) => a - b)[3]);
  console.log(JSON.stringify({
    count, ...scenario, iterations, samples: 7,
    baseline_ms: before, candidate_ms: after, speedup: before / after,
  }));
}

const grant = 'iam:grant_users';
for (const count of [10, 100, 1000, 5000, 10000]) {
  const projects = Array.from({ length: count }, (_, i) => ({ project_id: 'kb-' + i }));
  const session = {
    user: { status: 'active', permissions: [grant] },
    authorized_projects: projects.map(({ project_id }, i) => ({
      project_id, effective_permissions: i % 3 === 0 ? [] : i % 3 === 1 ? ['knowledge:assets'] : [grant],
    })).reverse(),
  };
  for (const required of [undefined, grant]) {
    const admin = isPlatformAdmin(session);
    measure(count, {required: required ?? 'any'},
      () => projects.filter(({ project_id }) => {
        const permissions = getEffectivePermissions(session, project_id);
        return admin || (required ? permissions.includes(required) : permissions.length > 0);
      }),
      () => visibleProjects(session, projects, required));
  }

  const ids = projects.map(p => p.project_id);
  const confirmed = [...ids].reverse();
  measure(count, {operation: 'confirm'}, () => ids.length === confirmed.length && ids.every(id => confirmed.includes(id)),
    () => sameGrantProjects(ids, confirmed));

  const paths = Object.fromEntries(ids.map(id => [id, id + '.md']));
  const rows = Array.from({length: 50}, (_, i) => i % 2 ? 'other-' + i : ids[Math.floor(i * count / 50)]);
  const scan = () => {
    const keys = Object.keys(paths);
    return [keys.length, rows.map(id => keys.includes(id))];
  };
  // A selection change still rebuilds the ordered migration list. Unrelated renders reuse that list.
  const cached = documentSelection(paths);
  for (const changed of [true, false]) {
    measure(count, {operation: 'document', changed}, scan,
      () => {
        const selection = changed ? documentSelection(paths) : cached;
        return [selection.ids.length, rows.map(selection.includes)];
      }, Math.max(80, Math.floor(50000 / count)));
  }
}
