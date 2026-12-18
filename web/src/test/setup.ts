import '@testing-library/jest-dom/vitest';
import { transferableAbortController } from 'node:util';
import { afterEach, beforeEach, vi } from 'vitest';

// React Router constructs Node's native Request, which rejects jsdom's AbortSignal.
const controller = transferableAbortController();
beforeEach(() => {
  vi.stubGlobal('AbortController', controller.constructor);
  vi.stubGlobal('AbortSignal', controller.signal.constructor);
});
afterEach(() => vi.unstubAllGlobals());
