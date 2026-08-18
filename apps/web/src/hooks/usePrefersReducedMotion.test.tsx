import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { usePrefersReducedMotion } from "./usePrefersReducedMotion";

type Listener = () => void;

function mockMatchMedia(initial: boolean) {
	let matches = initial;
	const listeners = new Set<Listener>();
	vi.spyOn(window, "matchMedia").mockImplementation(
		(query: string) =>
			({
				media: query,
				get matches() {
					return matches;
				},
				addEventListener: (_: string, l: Listener) => listeners.add(l),
				removeEventListener: (_: string, l: Listener) =>
					listeners.delete(l),
			}) as unknown as MediaQueryList,
	);
	return {
		set(next: boolean) {
			matches = next;
			listeners.forEach((l) => l());
		},
	};
}

afterEach(() => {
	vi.restoreAllMocks();
});

describe("usePrefersReducedMotion", () => {
	it("reflects the media query and follows changes", () => {
		const mq = mockMatchMedia(false);
		const { result } = renderHook(() => usePrefersReducedMotion());
		expect(result.current).toBe(false);
		act(() => mq.set(true));
		expect(result.current).toBe(true);
		act(() => mq.set(false));
		expect(result.current).toBe(false);
	});

	it("starts true when reduced motion is requested", () => {
		mockMatchMedia(true);
		const { result } = renderHook(() => usePrefersReducedMotion());
		expect(result.current).toBe(true);
	});
});
