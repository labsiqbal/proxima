import React from "react";

const QUERY = "(prefers-reduced-motion: reduce)";

/**
 * Live `prefers-reduced-motion` flag. The CSS media query can't reach
 * JS-driven motion (rAF reveals, `scrollTo({ behavior: "smooth" })`,
 * word-cycling intervals), so those branch on this hook instead.
 */
export function usePrefersReducedMotion(): boolean {
	const [reduced, setReduced] = React.useState(
		() =>
			typeof window !== "undefined" &&
			typeof window.matchMedia === "function" &&
			window.matchMedia(QUERY).matches,
	);
	React.useEffect(() => {
		if (typeof window.matchMedia !== "function") return;
		const mq = window.matchMedia(QUERY);
		const onChange = () => setReduced(mq.matches);
		onChange();
		mq.addEventListener("change", onChange);
		return () => mq.removeEventListener("change", onChange);
	}, []);
	return reduced;
}
