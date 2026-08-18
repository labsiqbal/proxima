import React from 'react'

// Workflows owns a tabbed library home and a focused graph editor. Schedule
// management lives in each workflow row, so there is no second destination or mode.
export function WorkflowsScreen({ graphContent }: {
  /** The graph canvas. */
  graphContent: React.ReactNode
}) {
  return <section className="workflow-advanced-view">{graphContent}</section>
}
