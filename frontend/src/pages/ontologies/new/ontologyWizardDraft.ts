export const ONTOLOGY_WIZARD_DRAFT_PREFIX = 'ontexus:ontology-wizard:'

export function hasOntologyWizardDraft(userId: string | null | undefined): boolean {
  if (!userId) return false
  try {
    const raw = localStorage.getItem(`${ONTOLOGY_WIZARD_DRAFT_PREFIX}${userId}`)
    if (!raw) return false
    const parsed = JSON.parse(raw) as { mode?: unknown; name?: unknown }
    return (parsed.mode === 'simple_llm' || parsed.mode === 'pipeline_mapping')
      && typeof parsed.name === 'string' && parsed.name.trim().length > 0
  } catch {
    return false
  }
}
