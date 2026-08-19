import { api } from './client'

// ICM stage contracts (model 3): a project's optional execution stages, scanned
// from <ops>/stages/NN_<slug>/ on disk. Stages are opt-in - a project without
// any runs ad-hoc exactly as before, so an empty list is a normal state, never
// an error. "icm" stays in the type names so this stage vocabulary can never be
// read as a workflow's IterateStage steps.
export type IcmStage = {
  slug: string
  nn: string
  name: string
  has_contract: boolean
  has_output: boolean
}
export type IcmStagesState = { stages: IcmStage[]; active: string | null }

export const getStages = (token: string, slug: string) =>
  api<IcmStagesState>(`/api/projects/${encodeURIComponent(slug)}/stages`, token)
// Scaffold a new stage folder (NN_<slug>/CONTEXT.md + output/); the server
// answers 201 with the refreshed list.
export const createStage = (token: string, slug: string, name: string) =>
  api<IcmStagesState>(`/api/projects/${encodeURIComponent(slug)}/stages`, token, { method: 'POST', body: JSON.stringify({ name }) })
// The owner gate: name the stage whose contract runs, or null to go back to
// ad-hoc. The server validates the slug against its own scan.
export const setActiveStage = (token: string, slug: string, stage: string | null) =>
  api<IcmStagesState>(`/api/projects/${encodeURIComponent(slug)}/stages/active`, token, { method: 'PUT', body: JSON.stringify({ stage }) })
