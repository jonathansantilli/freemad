import '@testing-library/jest-dom/vitest';
import { vi } from 'vitest';

// jsdom lacks scrollIntoView; provide a no-op mock for tests
Element.prototype.scrollIntoView = vi.fn();

// jsdom lacks ResizeObserver, which the charts use to size themselves.
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver;
