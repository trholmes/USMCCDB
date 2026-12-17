// Person pickers and name searches. Every place that lets someone find a
// person must match the preferred name as well as the registered given
// name (issue #212), in any combination with the family name, plus the
// email — "Bob Smith", "Robert Smith", "Smith, Bob" and "bob@" all find
// "Smith, Bob (Robert)".
import type { ComboboxItem, ComboboxParsedItem, OptionsFilter } from '@mantine/core'

type Named = {
  given_name: string
  family_name: string
  preferred_name?: string | null
  email?: string | null
}

/** "Family, Preferred (Given)" — the given name in parentheses only when a
 * preferred name differs from it, so a hit on the given name is explained. */
export function personLabel(p: Named): string {
  const first = p.preferred_name || p.given_name
  const given = p.preferred_name && p.preferred_name !== p.given_name ? ` (${p.given_name})` : ''
  return `${p.family_name}, ${first}${given}`
}

/** Whether every word of the query appears in one of the person's names
 * (given, preferred, family — in any order) or their email. */
export function personMatches(p: Named, query: string): boolean {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean)
  if (words.length === 0) return true
  const haystack = [
    p.given_name,
    p.preferred_name ?? '',
    p.family_name,
    p.email ?? '',
  ]
    .join(' ')
    .toLowerCase()
  return words.every((w) => haystack.includes(w.replace(/,$/, '')))
}

/** Option list for a Mantine Select/MultiSelect plus the `filter` that
 * searches it by every name. `extra` adds context after the name
 * (institution, email). */
export function personOptions<P extends Named & { id: number }>(
  people: P[],
  extra?: (p: P) => string | null | undefined,
): { data: ComboboxItem[]; filter: OptionsFilter } {
  const byValue = new Map<string, P>()
  const data = people.map((p) => {
    const value = String(p.id)
    byValue.set(value, p)
    const suffix = extra?.(p)
    return { value, label: personLabel(p) + (suffix ? ` ${suffix}` : '') }
  })
  const filter: OptionsFilter = ({ options, search }) => {
    const keep = (o: ComboboxParsedItem): boolean => {
      if ('group' in o) return false
      const p = byValue.get(o.value)
      return p ? personMatches(p, search) : o.label.toLowerCase().includes(search.toLowerCase())
    }
    return options.filter(keep)
  }
  return { data, filter }
}
