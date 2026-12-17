import { Anchor, Badge, Button, Card, Group, Stack, Table, Text, Title } from '@mantine/core'
import { notifications } from '@mantine/notifications'
import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api/client'
import { useAlerts } from '../auth/AlertsContext'
import { useSession } from '../auth/SessionContext'
import { useEmailConfirm } from '../emailWarnings'
import type {
  AdminContactAwayAlert,
  AffiliationChangeAlert,
  AlertHistoryEntry,
  DuplicateRegistrationAlert,
  InstitutionAlert,
  PersonAlert,
  RoleSuggestionAlert,
} from '../api/types'

// Ledger categories (app/services/alert_log.py) as the history names them.
const CATEGORY_LABELS: Record<string, string> = {
  pending_registration: 'Pending registration',
  duplicate_registration: 'Duplicate registration',
  unreviewed_institution: 'Institution to review',
  institution_missing_admin_contact: 'No administrative contact',
  admin_contact_away: 'Administrative contact left',
  incomplete_orcid_registration: 'Incomplete ORCID registration',
  unlinked_account: 'Sign-in not linked',
  role_suggestion: 'Account role to review',
  active_without_affiliation: 'Active without affiliation',
  ineligible_voting_member: 'Voting member not eligible',
  open_author_period_not_active: 'Open-ended authorship',
  affiliation_change_to_review: 'Institution change to confirm',
}

const when = (iso: string) => new Date(iso).toLocaleString()

function Section({
  title,
  count,
  description,
  children,
}: {
  title: string
  count: number
  description: string
  children?: React.ReactNode
}) {
  if (count === 0) return null
  return (
    <Card withBorder>
      <Group gap="xs" mb={4}>
        <Title order={5}>{title}</Title>
        <Badge color="red" size="sm">
          {count}
        </Badge>
      </Group>
      <Text size="sm" c="dimmed" mb="xs">
        {description}
      </Text>
      <Stack gap={4}>{children}</Stack>
    </Card>
  )
}

function PersonRow({ item }: { item: PersonAlert }) {
  return (
    <Group gap="xs" wrap="nowrap">
      <Anchor component={Link} to={`/people/${item.person_id}`} size="sm">
        {item.name}
      </Anchor>
      {item.email && (
        <Text size="sm" c="dimmed" style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>
          {item.email}
        </Text>
      )}
      {item.detail && (
        <Text size="sm" c="dimmed">
          — {item.detail}
        </Text>
      )}
    </Group>
  )
}

/** A pending registration with the decision right there (issue #215):
 * approving is its own action, not a pick from the status list. */
function PendingRegistrationRow({ item, onDecided }: { item: PersonAlert; onDecided: () => void }) {
  const confirmEmail = useEmailConfirm()
  const [busy, setBusy] = useState(false)
  const decide = async (status: 'active' | 'rejected') => {
    const question =
      status === 'active'
        ? `Approve ${item.name}'s registration? They become an active member with access to the database.`
        : `Reject ${item.name}'s registration?`
    if (!confirmEmail(question, status === 'active' ? 'registration_approved' : 'registration_rejected'))
      return
    setBusy(true)
    try {
      await api.post(`/people/${item.person_id}/status`, { status })
      notifications.show({
        message: `${item.name}'s registration ${status === 'active' ? 'approved' : 'rejected'}`,
      })
      onDecided()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setBusy(false)
    }
  }
  return (
    <Group gap="xs" wrap="nowrap" justify="space-between">
      <PersonRow item={item} />
      <Group gap="xs" wrap="nowrap">
        <Button size="compact-xs" color="green" loading={busy} onClick={() => decide('active')}>
          Approve
        </Button>
        <Button
          size="compact-xs"
          variant="outline"
          color="red"
          disabled={busy}
          onClick={() => decide('rejected')}
        >
          Reject
        </Button>
      </Group>
    </Group>
  )
}

function DuplicateRegistrationRow({
  item,
  onHandled,
}: {
  item: DuplicateRegistrationAlert
  onHandled: () => void
}) {
  const [busy, setBusy] = useState(false)
  const handled = async () => {
    const note = window.prompt(
      'Mark this duplicate registration handled? Optionally note what you did (recorded in the alert history).',
      '',
    )
    if (note === null) return
    setBusy(true)
    try {
      await api.post(`/alerts/${item.alert_id}/resolve`, { note: note.trim() || null })
      notifications.show({ message: 'Duplicate registration marked handled' })
      onHandled()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setBusy(false)
    }
  }
  return (
    <Group gap="xs" wrap="nowrap" justify="space-between">
      <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
        {item.person_id ? (
          <Anchor component={Link} to={`/people/${item.person_id}`} size="sm">
            {item.summary}
          </Anchor>
        ) : (
          <Text size="sm">{item.summary}</Text>
        )}
        <Text size="sm" c="dimmed" style={{ whiteSpace: 'nowrap' }}>
          — {when(item.submitted_at)}
        </Text>
      </Group>
      <Button size="compact-xs" variant="light" loading={busy} onClick={handled}>
        Mark handled
      </Button>
    </Group>
  )
}

function IncompleteRegistrationRow({
  item,
  onDiscarded,
}: {
  item: PersonAlert
  onDiscarded: () => void
}) {
  const [busy, setBusy] = useState(false)
  const discard = async () => {
    if (!window.confirm(`Discard the incomplete registration '${item.name}' and its sign-in?`)) {
      return
    }
    setBusy(true)
    try {
      // DELETE /people/{id} removes a member-role login along with the record.
      await api.delete(`/people/${item.person_id}`)
      notifications.show({ message: 'Incomplete registration discarded' })
      onDiscarded()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setBusy(false)
    }
  }
  return (
    <Group gap="xs" wrap="nowrap">
      <PersonRow item={item} />
      <Button variant="light" color="red" size="compact-xs" loading={busy} onClick={discard}>
        Discard
      </Button>
    </Group>
  )
}

function AffiliationChangeRow({
  item,
  onConfirmed,
}: {
  item: AffiliationChangeAlert
  onConfirmed: () => void
}) {
  const [busy, setBusy] = useState(false)
  const confirm = async () => {
    setBusy(true)
    try {
      await api.post(`/alerts/affiliation-changes/${item.affiliation_id}/reviewed`, {})
      notifications.show({ message: `${item.name}'s institution change confirmed` })
      onConfirmed()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setBusy(false)
    }
  }
  return (
    <Group gap="xs" wrap="nowrap" justify="space-between">
      <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
        <Anchor component={Link} to={`/people/${item.person_id}`} size="sm">
          {item.name}
        </Anchor>
        <Text size="sm" c="dimmed" style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>
          — {item.detail}
        </Text>
      </Group>
      <Button size="compact-xs" variant="light" loading={busy} onClick={confirm}>
        Confirm
      </Button>
    </Group>
  )
}

function AdminContactAwayRow({ item }: { item: AdminContactAwayAlert }) {
  return (
    <Group gap="xs" wrap="nowrap">
      <Anchor component={Link} to={`/people/${item.person_id}`} size="sm">
        {item.name}
      </Anchor>
      <Text size="sm" c="dimmed">
        — contact for
      </Text>
      <Anchor component={Link} to={`/institutions/${item.institution_id}`} size="sm">
        {item.institution}
      </Anchor>
      <Text size="sm" c="dimmed" style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>
        , {item.detail}
      </Text>
    </Group>
  )
}

function InstitutionRow({ item }: { item: InstitutionAlert }) {
  return (
    <Group gap="xs">
      <Anchor component={Link} to={`/institutions/${item.institution_id}`} size="sm">
        {item.name}
      </Anchor>
      <Text size="sm" c="dimmed">
        — {item.current_members} current {item.current_members === 1 ? 'member' : 'members'}
      </Text>
    </Group>
  )
}

function RoleSuggestionRow({
  item,
  onApplied,
}: {
  item: RoleSuggestionAlert
  onApplied: () => void
}) {
  const { me } = useSession()
  const [busy, setBusy] = useState(false)
  const demotion = item.suggested_role === 'member'
  const run = async (action: () => Promise<unknown>, message: string) => {
    setBusy(true)
    try {
      await action()
      notifications.show({ message })
      onApplied()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setBusy(false)
    }
  }
  const apply = () =>
    run(
      () => api.patch(`/auth/users/${item.user_id}`, { role: item.suggested_role }),
      `${item.name} is now ${item.suggested_role}`,
    )
  // Rejecting keeps the role and silences this suggestion until the person's
  // positions change.
  const dismiss = () =>
    run(
      () =>
        api.post('/alerts/role-suggestions/dismiss', {
          user_id: item.user_id,
          suggested_role: item.suggested_role,
          detail: item.detail,
        }),
      `Suggestion for ${item.name} dismissed`,
    )
  return (
    <Group gap="xs" wrap="nowrap" justify="space-between">
      <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
        <Anchor component={Link} to={`/people/${item.person_id}`} size="sm">
          {item.name}
        </Anchor>
        <Text size="sm" c="dimmed" style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}>
          ({item.login}) — {item.detail}
        </Text>
      </Group>
      <Group gap="xs" wrap="nowrap">
        <Badge variant="light" color="gray" size="sm">
          {item.current_role}
        </Badge>
        <Text size="sm" c="dimmed">
          →
        </Text>
        <Badge variant="light" color={demotion ? 'gray' : 'indigo'} size="sm">
          {item.suggested_role}
        </Badge>
        <Button
          size="compact-xs"
          variant={demotion ? 'default' : 'light'}
          loading={busy}
          disabled={item.user_id === me?.user.id}
          onClick={apply}
        >
          Apply
        </Button>
        <Button size="compact-xs" variant="subtle" color="gray" disabled={busy} onClick={dismiss}>
          Dismiss
        </Button>
      </Group>
    </Group>
  )
}

const PAGE = 25

/** Resolved alerts, newest first: what was shown, when it appeared and
 * went, who made it go and how (issue #215). Reloaded with the panel so an
 * action taken here shows up at once. */
function History({ version }: { version: number }) {
  const [rows, setRows] = useState<AlertHistoryEntry[]>([])
  const [limit, setLimit] = useState(PAGE)
  const [loaded, setLoaded] = useState(false)
  const load = useCallback(async () => {
    try {
      setRows(await api.get<AlertHistoryEntry[]>(`/alerts/history?limit=${limit + 1}`))
    } catch {
      setRows([])
    } finally {
      setLoaded(true)
    }
  }, [limit])
  useEffect(() => {
    load()
  }, [load, version])
  if (!loaded) return null
  const more = rows.length > limit
  const shown = rows.slice(0, limit)
  const subject = (h: AlertHistoryEntry) =>
    h.person_id ? (
      <Anchor component={Link} to={`/people/${h.person_id}`} size="sm">
        {h.summary}
      </Anchor>
    ) : h.institution_id ? (
      <Anchor component={Link} to={`/institutions/${h.institution_id}`} size="sm">
        {h.summary}
      </Anchor>
    ) : (
      <Text size="sm">{h.summary}</Text>
    )
  return (
    <Card withBorder>
      <Title order={5} mb={4}>
        History
      </Title>
      <Text size="sm" c="dimmed" mb="xs">
        Alerts that have been resolved, newest first, with who did what. An alert is
        &ldquo;cleared&rdquo; when it went away with no action on record (the condition stopped
        holding, e.g. after an import). Got an email about something that isn&rsquo;t listed above?
        Look for it here.
      </Text>
      {shown.length === 0 ? (
        <Text size="sm" c="dimmed">
          No resolved alerts yet.
        </Text>
      ) : (
        <Table.ScrollContainer minWidth={700}>
          <Table striped highlightOnHover verticalSpacing={4}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>Resolved</Table.Th>
                <Table.Th>Alert</Table.Th>
                <Table.Th>Resolution</Table.Th>
                <Table.Th>By</Table.Th>
                <Table.Th>Raised</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {shown.map((h) => (
                <Table.Tr key={h.id}>
                  <Table.Td style={{ whiteSpace: 'nowrap' }}>{when(h.resolved_at)}</Table.Td>
                  <Table.Td>
                    <Text size="xs" c="dimmed">
                      {CATEGORY_LABELS[h.category] ?? h.category}
                    </Text>
                    {subject(h)}
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm" c={h.resolution === 'cleared' ? 'dimmed' : undefined}>
                      {h.resolution}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm" c={h.resolved_by ? undefined : 'dimmed'}>
                      {h.resolved_by ?? '—'}
                    </Text>
                  </Table.Td>
                  <Table.Td style={{ whiteSpace: 'nowrap' }}>{when(h.opened_at)}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      {more && (
        <Button mt="xs" size="compact-xs" variant="subtle" onClick={() => setLimit(limit + PAGE)}>
          Show more
        </Button>
      )}
    </Card>
  )
}

export default function AlertsPage() {
  const { alerts, refresh } = useAlerts()
  // Bumped on every refresh from this page so the history reloads too.
  const [version, setVersion] = useState(0)
  const reload = useCallback(async () => {
    await refresh()
    setVersion((v) => v + 1)
  }, [refresh])

  // The badge count may be minutes old — entering the panel re-checks.
  useEffect(() => {
    refresh()
  }, [refresh])

  if (!alerts) return null
  const contactOnly = alerts.scope === 'admin_contact'

  return (
    <Stack maw={900}>
      <div>
        <Title order={3}>Alerts</Title>
        <Text size="sm" c="dimmed">
          {contactOnly
            ? 'Things that need you as an administrative institutional contact. '
            : alerts.scope === 'office'
              ? 'Things that need the collaboration office. '
              : 'Things that need an administrator. '}
          Each alert clears itself as soon as the underlying issue is fixed; the history at the
          bottom records who fixed what.
        </Text>
      </div>

      {alerts.total === 0 && (
        <Card withBorder>
          <Text>Nothing needs attention right now. 🎉</Text>
        </Card>
      )}

      <Section
        title="Pending membership registrations"
        count={alerts.pending_registrations.length}
        description={
          contactOnly
            ? 'Registrations at your institution waiting for your approval — the person has no database access until someone decides. Approve or reject here, or open their profile page first to check the details.'
            : 'Registrations waiting for approval — the person has no database access until someone decides. Approve or reject here, or open their profile page first to check the details.'
        }
      >
        {alerts.pending_registrations.map((p) => (
          <PendingRegistrationRow key={p.person_id} item={p} onDecided={reload} />
        ))}
      </Section>

      <Section
        title="Duplicate registrations"
        count={alerts.duplicate_registrations.length}
        description="Public registrations that matched an existing record (by email or ORCID iD), so nothing was created. The submitter was only told the registration is pending and does not know about the match — contact them directly, then mark the alert handled."
      >
        {alerts.duplicate_registrations.map((d) => (
          <DuplicateRegistrationRow key={d.alert_id} item={d} onHandled={reload} />
        ))}
      </Section>

      <Section
        title="New institutions to review"
        count={alerts.unreviewed_institutions.length}
        description="Institutions created from free-text registrations, waiting for review. Check for duplicates, fill in the details (ROR, address), and activate them from the institution page."
      >
        {alerts.unreviewed_institutions.map((i) => (
          <InstitutionRow key={i.institution_id} item={i} />
        ))}
      </Section>

      <Section
        title="Institutions without an administrative contact"
        count={alerts.institutions_missing_admin_contact.length}
        description="Institutions with current members but no active Administrative Institutional Contact. Assign one from the institution page — they keep member info current and can approve registrations from their institution."
      >
        {alerts.institutions_missing_admin_contact.map((i) => (
          <InstitutionRow key={i.institution_id} item={i} />
        ))}
      </Section>

      <Section
        title="Administrative contacts who left their institution"
        count={alerts.admin_contacts_away.length}
        description="Administrative Institutional Contacts whose current primary affiliation is no longer at the institution they are the contact of. End the position on their profile page and assign a replacement from the institution page."
      >
        {alerts.admin_contacts_away.map((c) => (
          <AdminContactAwayRow key={`${c.person_id}-${c.institution_id}`} item={c} />
        ))}
      </Section>

      <Section
        title="Incomplete ORCID registrations"
        count={alerts.incomplete_orcid_registrations.length}
        description="Records left behind by ORCID sign-ins that never submitted the registration form (the sign-in used to create the record up front; it no longer does). Discard them — or, if the sign-in belongs to an existing member, link its login to their real record under Admin → User accounts (the stub is deleted with it)."
      >
        {alerts.incomplete_orcid_registrations.map((p) => (
          <IncompleteRegistrationRow key={p.person_id} item={p} onDiscarded={reload} />
        ))}
      </Section>

      <Section
        title="Sign-ins not linked to a person"
        count={alerts.unlinked_accounts.length}
        description="Member accounts (usually ORCID sign-ins) with no directory record attached. Link them to the right person under Admin → User accounts."
      >
        {alerts.unlinked_accounts.map((u) => (
          <Group key={u.user_id} gap="xs">
            <Anchor component={Link} to="/admin" size="sm">
              {u.login}
            </Anchor>
          </Group>
        ))}
      </Section>

      <Section
        title="Account roles to review"
        count={alerts.role_suggestions.length}
        description="Leadership positions come with database permissions — chair and vice chair as admin, representatives and deputies as leadership, the speakers committee as speakers_committee — but positions never change an account by themselves. These sign-ins hold a role that doesn't match the person's current positions (including admins whose term as chair has ended). Apply the suggestion, or dismiss it to keep the role — it comes back only if the person's positions change."
      >
        {alerts.role_suggestions.map((s) => (
          <RoleSuggestionRow key={s.user_id} item={s} onApplied={reload} />
        ))}
      </Section>

      <Section
        title="Active members without a current affiliation"
        count={alerts.active_without_affiliation.length}
        description="Active members with no open primary affiliation — they are invisible to author lists and voting eligibility. Add their current institution on their profile page."
      >
        {alerts.active_without_affiliation.map((p) => (
          <PersonRow key={p.person_id} item={p} />
        ))}
      </Section>

      <Section
        title="Voting members no longer eligible"
        count={alerts.ineligible_voting_members.length}
        description="The voting flag requires an active, non-student member currently at a US institution. These flags have drifted (e.g. after an import or an institution edit) — review and correct on the profile page."
      >
        {alerts.ineligible_voting_members.map((p) => (
          <PersonRow key={p.person_id} item={p} />
        ))}
      </Section>

      <Section
        title="Institution changes to confirm"
        count={alerts.affiliation_changes_to_review.length}
        description="Members who moved their own primary institution. The change is already applied and the office and institution admin contacts were emailed — check it looks right (correct the affiliation history on the profile page if not), then confirm."
      >
        {alerts.affiliation_changes_to_review.map((a) => (
          <AffiliationChangeRow key={a.affiliation_id} item={a} onConfirmed={reload} />
        ))}
      </Section>

      <Section
        title="Open-ended authorship for non-active members"
        count={alerts.open_author_periods_not_active.length}
        description="People who are not active members but have an author period with no end date — they stay on every future author list. Set an end date on their profile page if that isn't intended."
      >
        {alerts.open_author_periods_not_active.map((p) => (
          <PersonRow key={p.person_id} item={p} />
        ))}
      </Section>

      <Section
        title="Database migrations pending"
        count={alerts.migrations_pending ? 1 : 0}
        description="The database schema is behind the code's migrations — run the upgrade. Details under Admin → System."
      >
        <Anchor component={Link} to="/admin" size="sm">
          Admin → System
        </Anchor>
      </Section>

      <History version={version} />
    </Stack>
  )
}
