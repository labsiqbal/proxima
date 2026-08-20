# apps/web/src/screens/ (map)

One component per product destination, each with co-located tests.

- `ChatScreen.tsx` - the front door (default landing)
- `ActivityScreen.tsx` (Tasks), `GraphScreen.tsx` (Workflows canvas), `ArtifactsScreen.tsx`
- `DesignStudio.tsx` - the AI canvas destination
- `AuthGate.tsx` - the single-user gate

Component behavior contracts live in `docs/CAPABILITIES.md`; visual language
in root `DESIGN.md`. This file is only a map; rules live in the root
[AGENTS.md](../../../../AGENTS.md).
