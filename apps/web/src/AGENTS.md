# apps/web/src/ (map)

The React PWA frontend. One global stylesheet (`styles.css`) driven by CSS
custom properties - see root `DESIGN.md` before styling anything.

- `App.tsx` - shell and routing; `work/` and `master/` - the two URL-durable modes
- `screens/` - top-level destinations (Chat, Tasks, Workflows, Artifacts, Design, Inbox)
- `components/` - shared component vocabulary (reuse, do not reinvent)
- `lib/` - api client, routing helpers, utilities
- `hooks/` - shared React hooks
- `api/`, `types.ts` - backend contract types
- `theme.ts` / `styles.css` - design tokens and the global register

Tests sit beside their subjects (`*.test.tsx`). This file is only a map;
rules live in the root [AGENTS.md](../../../AGENTS.md).
