import {
  Anchor,
  Badge,
  Button,
  Card,
  Checkbox,
  Group,
  Modal,
  MultiSelect,
  NumberInput,
  Select,
  Stack,
  Table,
  TagsInput,
  Text,
  Textarea,
  TextInput,
  Title,
} from '@mantine/core'
import { notifications } from '@mantine/notifications'
import PhotoCropModal from '../components/PhotoCropModal'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { api, photoUrl, uploadFile } from '../api/client'
import type {
  Affiliation,
  AuthorPeriod,
  CollabRole,
  Institution,
  MembershipEvent,
  Person,
  Talk,
  WorkingGroup,
} from '../api/types'
import PersonAvatar from '../components/PersonAvatar'
import { PublicListingChoice } from '../components/PublicListingChoice'
import RoleDetailInput from '../components/RoleDetailInput'
import StatusBadge from '../components/StatusBadge'
import { useSession } from '../auth/SessionContext'
import { coordinatorChangeEmails, useEmailConfirm } from '../emailWarnings'
import {
  CAREER_STAGES,
  careerStageLabel,
  positionLabel,
  COLLAB_ROLES,
  collabRoleLabel,
  joinList,
  RESEARCH_AREAS,
  SELF_STATUSES,
  splitList,
  STUDENT_STAGES,
} from '../constants'
import { today } from '../dates'

// Oxford-comma list: "A", "A and B", "A, B, and C".
function listJoin(items: string[]): string {
  if (items.length <= 1) return items[0] ?? ''
  if (items.length === 2) return `${items[0]} and ${items[1]}`
  return `${items.slice(0, -1).join(', ')}, and ${items[items.length - 1]}`
}

// Default funding acknowledgement seeded from one or more grant numbers
// (issue #127); each funder is guessed from its numbers' shape and grants
// are grouped per funder. The text stays freely editable — only the final
// text is stored and used.
function defaultAckText(person: Person, grants: string[]): string {
  const name = `${person.given_name} ${person.family_name}`
  const doe: string[] = []
  const nsf: string[] = []
  const other: string[] = []
  for (const g of grants.map((g) => g.trim()).filter(Boolean)) {
    if (/^de[- ]/i.test(g)) doe.push(g)
    else if (/^(nsf[- ]?)?(phy|oac|mps)[- ]?\d/i.test(g)) nsf.push(g)
    else other.push(g)
  }
  const grantNos = (nums: string[]) =>
    `Grant ${nums.length > 1 ? 'Nos.' : 'No.'} ${listJoin(nums)}`
  const clauses: string[] = []
  if (doe.length) clauses.push(`by the U.S. Department of Energy under ${grantNos(doe)}`)
  if (nsf.length) clauses.push(`by the National Science Foundation under ${grantNos(nsf)}`)
  if (other.length) clauses.push(`under ${grantNos(other)}`)
  if (clauses.length === 0) return ''
  return `The work of ${name} was supported ${listJoin(clauses)}.`
}

export default function PersonPage() {
  const { id } = useParams()
  const [person, setPerson] = useState<Person | null>(null)
  const [editing, setEditing] = useState(false)
  const [form, setForm] = useState<Record<string, string>>({})
  const [usmccPercent, setUsmccPercent] = useState<number | string>('')
  const [voting, setVoting] = useState(false)
  const [publicListing, setPublicListing] = useState(false)
  const [researchAreas, setResearchAreas] = useState<string[]>([])
  const { me, isOffice, isAdmin, canManageWGs } = useSession()
  const navigate = useNavigate()
  const confirmEmail = useEmailConfirm()
  const fileInput = useRef<HTMLInputElement>(null)
  const [photoHover, setPhotoHover] = useState(false)

  const [talks, setTalks] = useState<Talk[]>([])
  const [institutions, setInstitutions] = useState<Institution[]>([])
  const [events, setEvents] = useState<MembershipEvent[]>([])

  // Institution move form (collapsed behind a button until requested).
  const [instOpen, setInstOpen] = useState(false)
  const [instId, setInstId] = useState<string | null>(null)
  const [instName, setInstName] = useState('')
  // 'us' | 'non-us' | null — required with a free-text institution name; new
  // institutions carry this declaration for office review.
  const [instIsUs, setInstIsUs] = useState<string | null>(null)
  const [instDate, setInstDate] = useState(today())
  const [instStage, setInstStage] = useState<string | null>(null) // null = keep current
  const [instBusy, setInstBusy] = useState(false)

  // Secondary affiliation form (issue #3; collapsed behind a button).
  const [secOpen, setSecOpen] = useState(false)
  const [secInstId, setSecInstId] = useState<string | null>(null)
  const [secInstName, setSecInstName] = useState('')
  const [secInstIsUs, setSecInstIsUs] = useState<string | null>(null)
  const [secDate, setSecDate] = useState(today())
  const [secBusy, setSecBusy] = useState(false)

  // Status change form (self-service; collapsed behind a button until requested).
  const [statusOpen, setStatusOpen] = useState(false)
  const [newStatus, setNewStatus] = useState<string | null>(null)
  const [statusDate, setStatusDate] = useState(today())
  // Research time on µC, editable alongside the status (issue #161): the
  // moment someone's involvement changes is when the percentage moves too.
  const [statusPercent, setStatusPercent] = useState<number | string>('')
  const [statusBusy, setStatusBusy] = useState(false)

  // Collaboration roles (leadership positions; office-managed).
  const [roles, setRoles] = useState<CollabRole[]>([])
  const [wgs, setWgs] = useState<WorkingGroup[]>([])
  const [roleType, setRoleType] = useState<string | null>(null)
  const [roleDetail, setRoleDetail] = useState('')
  const [roleWG, setRoleWG] = useState<string | null>(null)
  const [roleInst, setRoleInst] = useState<string | null>(null)
  const [roleStart, setRoleStart] = useState(today())
  const [roleBusy, setRoleBusy] = useState(false)

  // Office-only history editing (affiliations, role dates, author periods).
  const [affEdit, setAffEdit] = useState<Affiliation | null>(null)
  const [affForm, setAffForm] = useState({
    career_stage: '' as string | null,
    is_primary: false,
    start_date: '',
    end_date: '',
  })
  const [roleEdit, setRoleEdit] = useState<CollabRole | null>(null)
  const [roleForm, setRoleForm] = useState({ detail: '', start_date: '', end_date: '' })
  // 'new' opens the modal in create mode.
  const [apEdit, setApEdit] = useState<AuthorPeriod | 'new' | null>(null)
  const [apForm, setApForm] = useState({ start_date: '', end_date: '', signing_name: '' })

  const load = useCallback(() => {
    api.get<Person>(`/people/${id}`).then(setPerson).catch(() => setPerson(null))
    api
      .get<Talk[]>(`/talks?speaker_person_id=${id}`)
      .then(setTalks)
      .catch(() => setTalks([]))
  }, [id])
  useEffect(load, [load])

  // isSelf via the route param so it (and everything keyed on it) is stable
  // across profile re-fetches.
  const isSelf = me?.person_id != null && me.person_id === Number(id)
  const canEditFull = isSelf || isOffice

  useEffect(() => {
    if (!canEditFull) return // list feeds the edit cards only
    api.get<Institution[]>('/institutions').then(setInstitutions).catch(() => setInstitutions([]))
  }, [canEditFull])

  // Institutions the signed-in user is currently Administrative Institutional
  // Contact for — they may keep the institutional info of people at those
  // institutions up to date (mirrors ADMIN_CONTACT_EDITABLE on the backend).
  const [adminContactInstIds, setAdminContactInstIds] = useState<number[]>([])
  useEffect(() => {
    if (me?.person_id == null || canEditFull) {
      setAdminContactInstIds([])
      return
    }
    const t = today()
    api
      .get<CollabRole[]>(`/collab-roles?person_id=${me.person_id}&role=admin_contact`)
      .then((rs) =>
        setAdminContactInstIds(
          rs
            .filter((r) => r.start_date <= t && (!r.end_date || r.end_date >= t))
            .map((r) => r.institution_id)
            .filter((x): x is number => x != null),
        ),
      )
      .catch(() => setAdminContactInstIds([]))
  }, [me?.person_id, canEditFull])

  const loadRoles = useCallback(() => {
    api
      .get<CollabRole[]>(`/collab-roles?person_id=${id}`)
      .then(setRoles)
      .catch(() => setRoles([]))
  }, [id])
  useEffect(loadRoles, [loadRoles])

  useEffect(() => {
    if (!canManageWGs) return // list feeds the add-role form only
    api.get<WorkingGroup[]>('/working-groups').then(setWgs).catch(() => setWgs([]))
  }, [canManageWGs])

  // Office manages every role; leadership accounts (representatives and
  // deputies) only working-group coordinators — mirrors _require_collab_role_editor.
  const canEditRole = (role: string) => isOffice || (canManageWGs && role === 'wg_coordinator')
  const rolePickerData = COLLAB_ROLES.filter(
    (r) => !r.hidden && (isOffice || r.value === 'wg_coordinator'),
  ).map((r) => ({ value: r.value, label: r.label }))

  // The picked file while the crop dialog is open; the cropped square is
  // what gets uploaded.
  const [cropFile, setCropFile] = useState<File | null>(null)
  // Re-crop the photo already on file (older uploads were not cropped).
  const recropExisting = async () => {
    if (!person?.photo_file) return
    try {
      const resp = await fetch(photoUrl(person.id, person.photo_file), { credentials: 'same-origin' })
      if (!resp.ok) throw new Error('Could not load the current photo')
      setCropFile(new File([await resp.blob()], 'current.webp', { type: 'image/webp' }))
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }
  const uploadPhoto = async (blob: Blob) => {
    setCropFile(null)
    if (!person) return
    try {
      const file = new File([blob], 'photo.jpg', { type: 'image/jpeg' })
      const res = await uploadFile<{ warning?: string | null }>(`/people/${person.id}/photo`, file)
      notifications.show({ message: 'Photo updated' })
      // Too small to look sharp on the public People page (issue #205).
      if (res.warning) notifications.show({ color: 'yellow', message: res.warning, autoClose: 10000 })
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  // Membership status history — visible to the member themselves and office.
  // Keyed on the route id (not the person object) so profile saves and photo
  // uploads don't re-fetch it; status changes refresh it explicitly.
  const loadEvents = useCallback(() => {
    if (!canEditFull) return
    api
      .get<MembershipEvent[]>(`/people/${id}/events`)
      .then(setEvents)
      .catch(() => setEvents([]))
  }, [id, canEditFull])
  useEffect(loadEvents, [loadEvents])

  if (!person) return <Text c="dimmed">Loading…</Text>

  const startEdit = () => {
    setForm({
      preferred_name: person.preferred_name ?? '',
      email: person.email,
      orcid: person.orcid ?? '',
      career_stage: person.career_stage,
      professional_title: person.professional_title ?? '',
      grant_number: person.grant_number ?? '',
      acknowledgement_text: person.acknowledgement_text ?? '',
    })
    setUsmccPercent(person.usmcc_percent ?? '')
    setResearchAreas(splitList(person.research_areas))
    setVoting(person.is_voting)
    setPublicListing(person.public_listing_consent)
    setEditing(true)
  }

  const currentPrimary = person.affiliations.find((a) => a.is_primary && a.end_date === null)

  // An admin contact for this person's current institution may edit the
  // institutional-info fields only; the rest of the form is disabled.
  const isAdminContact =
    currentPrimary != null && adminContactInstIds.includes(currentPrimary.institution.id)
  const canEdit = canEditFull || isAdminContact

  // Voting eligibility per the charter (mirrors the backend rule, which
  // enforces it for every actor at save time): active, non-student, and
  // currently at a US institution. The checkbox stays editable either way —
  // an ineligible request is rejected by the backend with an explanation.
  const votingEligible =
    person.status === 'active' &&
    !STUDENT_STAGES.includes(form.career_stage) &&
    (currentPrimary?.institution.is_us ?? false)

  const otherPosition = form.career_stage === 'other'
  const otherPositionMissing = otherPosition && !form.professional_title.trim()
  const save = async () => {
    if (otherPositionMissing) {
      notifications.show({ color: 'red', message: 'Please describe the position next to "Other".' })
      return
    }
    // PATCH only what changed, so unrelated edits can never clobber fields
    // (e.g. an office save must not silently strip a voting flag).
    const payload: Record<string, unknown> = {}
    const changed = (key: string, next: unknown, current: unknown) => {
      if (next !== current) payload[key] = next
    }
    changed('preferred_name', form.preferred_name || null, person.preferred_name)
    changed('email', form.email, person.email)
    // ORCID iDs are office-editable only — set by an authenticated ORCID
    // sign-in or by the office, never self-asserted (the sign-in auto-link
    // trusts this field).
    if (isOffice) changed('orcid', form.orcid || null, person.orcid)
    changed('career_stage', form.career_stage, person.career_stage)
    changed(
      'professional_title',
      form.career_stage === 'other' ? form.professional_title.trim() || null : null,
      person.professional_title,
    )
    changed(
      'usmcc_percent',
      usmccPercent === '' ? null : Number(usmccPercent),
      person.usmcc_percent,
    )
    // Compare canonical forms so an untouched field (possibly stored with
    // older free-text separators) isn't rewritten on every save.
    changed(
      'research_areas',
      joinList(researchAreas),
      joinList(splitList(person.research_areas)),
    )
    changed('is_voting', voting, person.is_voting)
    changed('public_listing_consent', publicListing, person.public_listing_consent)
    // Canonical comma-separated form, like research_areas above.
    changed(
      'grant_number',
      joinList(splitList(form.grant_number)),
      joinList(splitList(person.grant_number)),
    )
    changed(
      'acknowledgement_text',
      form.acknowledgement_text.trim() || null,
      person.acknowledgement_text,
    )
    if (Object.keys(payload).length === 0) {
      setEditing(false)
      return
    }
    // A stage change saved here is stamped onto the current affiliation, so a
    // promotion that came with an institution move would rewrite the position
    // held at the OLD institution — steer those to the move form, which
    // records the new stage together with the move.
    if (
      'career_stage' in payload &&
      !window.confirm(
        'You changed the position / career stage.\n\n' +
          'If this change came with a move to a new institution, press Cancel and use ' +
          '“Change institution” instead — it records the new position together with the ' +
          'move, so the old institution keeps the position held there.\n\n' +
          `OK: the new position is at the current institution` +
          `${currentPrimary ? ` (${currentPrimary.institution.name})` : ''}.`,
      )
    )
      return
    try {
      await api.patch(`/people/${person.id}`, payload)
      notifications.show({ message: 'Profile updated' })
      setEditing(false)
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  // Single path for all status changes (office header select and the
  // self-service card); returns whether the change was accepted. Someone
  // else's change mails the person (a member's own change tells nobody).
  // Admin-only: remove the record outright instead of rejecting it — also
  // after the fact, for approved members. Always confirmed; there is no undo.
  const deletePerson = async () => {
    const name = `${person.given_name} ${person.family_name}`
    const approved = !['pending', 'rejected'].includes(person.status)
    const lines = [
      `Delete ${name}'s record (${person.status}) permanently?`,
      approved
        ? 'This is an approved member: their affiliations, author periods, membership history, working-group memberships, collaboration positions and photo are all deleted with the record. Talks they gave stay, without a speaker link. Consider setting the status to inactive or alumni instead.'
        : 'Their registration details, photo and membership history are deleted. If they signed in with ORCID, that login is deleted too.',
      'This cannot be undone.',
    ]
    if (!window.confirm(lines.join('\n\n'))) return
    try {
      await api.delete(`/people/${person.id}`)
      notifications.show({ message: `${name}'s record was deleted` })
      navigate('/directory')
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const postStatus = async (status: string, effectiveDate?: string) => {
    if (me?.person_id !== person.id) {
      const kind =
        person.status === 'pending' && status === 'active'
          ? 'registration_approved'
          : person.status === 'pending' && status === 'rejected'
            ? 'registration_rejected'
            : 'membership_status_changed'
      const name = `${person.given_name} ${person.family_name}`
      const question =
        kind === 'registration_approved'
          ? `Approve ${name}'s registration? They become an active member with access to the database.`
          : kind === 'registration_rejected'
            ? `Reject ${name}'s registration?`
            : `Set ${name}'s status to ${status}?`
      if (!confirmEmail(question, kind)) return false
    }
    try {
      await api.post(`/people/${person.id}/status`, {
        status,
        ...(effectiveDate ? { effective_date: effectiveDate } : {}),
      })
      notifications.show({ message: `Status set to ${status}` })
      // Leaving active membership usually means leaving the author list too,
      // but the authorship period doesn't close itself — offer to end it now
      // rather than surface it later as an "open-ended authorship" alert.
      if (isOffice && status !== 'active') {
        const endDate = effectiveDate ?? today()
        const open = person.author_periods.find(
          (p) => p.end_date === null && p.start_date <= endDate,
        )
        if (
          open &&
          window.confirm(
            `${person.given_name} ${person.family_name} still has an open authorship period ` +
              `(since ${open.start_date}). End it on ${endDate} as well? ` +
              `They stay on author lists generated up to that date and drop off after it.`,
          )
        ) {
          try {
            await api.patch(`/people/${person.id}/author-periods/${open.id}`, {
              end_date: endDate,
            })
            notifications.show({ message: `Authorship period ended ${endDate}` })
          } catch (err: any) {
            notifications.show({ color: 'red', message: err.message })
          }
        }
      }
      load()
      loadEvents()
      return true
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
      return false
    }
  }

  const closeInstForm = () => {
    setInstOpen(false)
    setInstId(null)
    setInstName('')
    setInstIsUs(null)
    setInstDate(today())
    setInstStage(null)
  }

  const moveInstitution = async () => {
    if (!instId && !instName.trim()) {
      notifications.show({ color: 'red', message: 'Pick an institution or enter a name' })
      return
    }
    if (!instId && !instIsUs) {
      notifications.show({
        color: 'red',
        message: 'Please indicate whether the new institution is US-based',
      })
      return
    }
    setInstBusy(true)
    try {
      await api.post(`/people/${person.id}/institution`, {
        institution_id: instId ? Number(instId) : null,
        institution_name: instId ? null : instName.trim(),
        institution_is_us: instId ? null : instIsUs === 'us',
        start_date: instDate,
        career_stage: instStage,
      })
      notifications.show({ message: 'Institution updated' })
      closeInstForm()
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setInstBusy(false)
    }
  }

  const closeSecForm = () => {
    setSecOpen(false)
    setSecInstId(null)
    setSecInstName('')
    setSecInstIsUs(null)
    setSecDate(today())
  }

  const addSecondaryAffiliation = async () => {
    if (!secInstId && !secInstName.trim()) {
      notifications.show({ color: 'red', message: 'Pick an institution or enter a name' })
      return
    }
    if (!secInstId && !secInstIsUs) {
      notifications.show({
        color: 'red',
        message: 'Please indicate whether the institution is US-based',
      })
      return
    }
    setSecBusy(true)
    try {
      await api.post(`/people/${person.id}/secondary-affiliation`, {
        institution_id: secInstId ? Number(secInstId) : null,
        institution_name: secInstId ? null : secInstName.trim(),
        institution_is_us: secInstId ? null : secInstIsUs === 'us',
        start_date: secDate,
      })
      notifications.show({ message: 'Secondary affiliation added' })
      closeSecForm()
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setSecBusy(false)
    }
  }

  const openStatusForm = () => {
    setStatusPercent(person.usmcc_percent ?? '')
    setStatusOpen(true)
  }

  const closeStatusForm = () => {
    setStatusOpen(false)
    setNewStatus(null)
    setStatusDate(today())
    setStatusPercent('')
  }

  const percentValue = statusPercent === '' ? null : Number(statusPercent)
  const percentChanged = percentValue !== (person?.usmcc_percent ?? null)

  // Status and research time are independent: either alone, or both, can be
  // submitted from the same card.
  const submitStatus = async () => {
    if (!newStatus && !percentChanged) return
    setStatusBusy(true)
    let ok = true
    if (percentChanged) {
      try {
        await api.patch(`/people/${person.id}`, { usmcc_percent: percentValue })
        notifications.show({ message: 'Research time updated' })
        if (!newStatus) load()
      } catch (err: any) {
        notifications.show({ color: 'red', message: err.message })
        ok = false
      }
    }
    if (ok && newStatus) ok = await postStatus(newStatus, statusDate)
    setStatusBusy(false)
    if (ok) closeStatusForm()
  }

  const roleDef = COLLAB_ROLES.find((r) => r.value === roleType)

  const addRole = async () => {
    if (!roleType) return
    if (
      coordinatorChangeEmails({ role: roleType, end_date: null }, 'add') &&
      !confirmEmail(`Add ${person.given_name} ${person.family_name} as coordinator?`, 'wg_coordinator_changed')
    )
      return
    setRoleBusy(true)
    try {
      await api.post('/collab-roles', {
        person_id: person.id,
        role: roleType,
        detail: roleDef?.needsDetail ? roleDetail.trim() || null : null,
        working_group_id: roleDef?.needsWG && roleWG ? Number(roleWG) : null,
        institution_id: roleDef?.needsInstitution && roleInst ? Number(roleInst) : null,
        start_date: roleStart,
      })
      notifications.show({ message: 'Role added' })
      setRoleType(null)
      setRoleDetail('')
      setRoleWG(null)
      setRoleInst(null)
      setRoleStart(today())
      loadRoles()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setRoleBusy(false)
    }
  }

  const endRole = async (r: CollabRole) => {
    if (coordinatorChangeEmails(r, 'end') && !confirmEmail('End this coordinator term today?', 'wg_coordinator_changed'))
      return
    try {
      await api.patch(`/collab-roles/${r.id}`, { end_date: today() })
      notifications.show({ message: 'Role ended today' })
      loadRoles()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const deleteRole = async (r: CollabRole) => {
    const question = 'Delete this role? This removes it from the leadership history.'
    if (coordinatorChangeEmails(r, 'delete')) {
      if (!confirmEmail(question, 'wg_coordinator_changed', { always: true })) return
    } else if (!window.confirm(question)) return
    try {
      await api.delete(`/collab-roles/${r.id}`)
      notifications.show({ message: 'Role deleted' })
      loadRoles()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const openRoleEdit = (r: CollabRole) => {
    setRoleForm({ detail: r.detail ?? '', start_date: r.start_date, end_date: r.end_date ?? '' })
    setRoleEdit(r)
  }

  const saveRoleEdit = async () => {
    if (!roleEdit) return
    if (
      coordinatorChangeEmails(roleEdit, { end_date: roleForm.end_date || null }) &&
      !confirmEmail('Save these dates? The coordinator term ends with them.', 'wg_coordinator_changed')
    )
      return
    try {
      await api.patch(`/collab-roles/${roleEdit.id}`, {
        detail: roleForm.detail.trim() || null,
        start_date: roleForm.start_date,
        end_date: roleForm.end_date || null,
      })
      notifications.show({ message: 'Role updated' })
      setRoleEdit(null)
      loadRoles()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const openAffEdit = (a: Affiliation) => {
    setAffForm({
      career_stage: a.career_stage,
      is_primary: a.is_primary,
      start_date: a.start_date,
      end_date: a.end_date ?? '',
    })
    setAffEdit(a)
  }

  const saveAffEdit = async () => {
    if (!affEdit || !person) return
    try {
      await api.patch(`/people/${person.id}/affiliations/${affEdit.id}`, {
        career_stage: affForm.career_stage || null,
        is_primary: affForm.is_primary,
        start_date: affForm.start_date,
        end_date: affForm.end_date || null,
      })
      notifications.show({ message: 'Affiliation updated' })
      setAffEdit(null)
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const deleteAffiliation = async (a: Affiliation) => {
    if (
      !window.confirm(
        `Delete the ${a.institution.name} affiliation? Use this only for records added in error — an institution move should get an end date instead.`,
      )
    )
      return
    try {
      await api.delete(`/people/${person!.id}/affiliations/${a.id}`)
      notifications.show({ message: 'Affiliation deleted' })
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const openApEdit = (p: AuthorPeriod | 'new') => {
    if (p === 'new') setApForm({ start_date: today(), end_date: '', signing_name: '' })
    else setApForm({ start_date: p.start_date, end_date: p.end_date ?? '', signing_name: p.signing_name ?? '' })
    setApEdit(p)
  }

  const saveApEdit = async () => {
    if (!apEdit || !person) return
    const body = {
      start_date: apForm.start_date,
      end_date: apForm.end_date || null,
      signing_name: apForm.signing_name.trim() || null,
    }
    try {
      if (apEdit === 'new') await api.post(`/people/${person.id}/author-periods`, body)
      else await api.patch(`/people/${person.id}/author-periods/${apEdit.id}`, body)
      notifications.show({ message: 'Authorship period saved' })
      setApEdit(null)
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  const deleteAp = async (p: AuthorPeriod) => {
    if (!window.confirm('Delete this authorship period? Generated author lists depend on it.'))
      return
    try {
      await api.delete(`/people/${person!.id}/author-periods/${p.id}`)
      notifications.show({ message: 'Authorship period deleted' })
      load()
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    }
  }

  return (
    <Stack>
      <Group justify="space-between">
        <Group align="flex-start">
          <Stack gap={2} align="center">
          {isSelf || isOffice ? (
            <div
              style={{ position: 'relative', width: 72, height: 72, cursor: 'pointer' }}
              title="Click to change photo"
              onClick={() => fileInput.current?.click()}
              onMouseEnter={() => setPhotoHover(true)}
              onMouseLeave={() => setPhotoHover(false)}
            >
              <PersonAvatar person={person} size={72} />
              <div
                style={{
                  position: 'absolute',
                  inset: 0,
                  borderRadius: '50%',
                  background: 'rgba(0, 0, 0, 0.55)',
                  color: 'white',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  fontSize: 11,
                  fontWeight: 600,
                  textAlign: 'center',
                  lineHeight: 1.2,
                  opacity: photoHover ? 1 : 0,
                  transition: 'opacity 120ms ease',
                  pointerEvents: 'none',
                }}
              >
                📷 Change
              </div>
            </div>
          ) : (
            <PersonAvatar person={person} size={72} />
          )}
          {(isSelf || isOffice) && person.photo_file && (
            <Anchor size="xs" c="dimmed" onClick={recropExisting} title="Reposition or zoom the current photo">
              Adjust crop
            </Anchor>
          )}
          </Stack>
          <input
            ref={fileInput}
            type="file"
            accept="image/jpeg,image/png,image/webp,image/gif"
            hidden
            onChange={(e) => {
              setCropFile(e.currentTarget.files?.[0] ?? null)
              e.currentTarget.value = '' // so picking the same file again re-opens the dialog
            }}
          />
          <PhotoCropModal file={cropFile} onCancel={() => setCropFile(null)} onDone={uploadPhoto} />
        <div>
          <Title order={3}>
            {[person.given_name, person.middle_name, person.family_name]
              .filter(Boolean)
              .join(' ')}{' '}
            {person.is_voting && <Badge variant="light">voting member</Badge>}
          </Title>
          <Group gap="xs" mt={4}>
            <StatusBadge status={person.status} />
            <Text c="dimmed" size="sm">
              {positionLabel(person)}
            </Text>
            {person.orcid && (
              <Anchor
                href={`https://orcid.org/${person.orcid}`}
                target="_blank"
                rel="noopener noreferrer"
                size="sm"
              >
                ORCID: {person.orcid}
              </Anchor>
            )}
          </Group>
        </div>
        </Group>
        <Group>
          {/* Deciding a pending registration is its own action, not a pick
              from the status list (issue #215): the office and the
              institution's administrative contact both get the buttons —
              the latter may do nothing else to the status. */}
          {(isOffice || isAdminContact) && person.status === 'pending' && (
            <>
              <Button color="green" onClick={() => postStatus('active')}>
                Approve registration
              </Button>
              <Button variant="outline" color="red" onClick={() => postStatus('rejected')}>
                Reject
              </Button>
            </>
          )}
          {isOffice && (
            <Select
              placeholder="Change status…"
              data={['pending', 'active', 'inactive', 'alumni', 'rejected']}
              value={null}
              onChange={(v) => v && postStatus(v)}
              w={160}
            />
          )}
          {canEdit && !editing && <Button onClick={startEdit}>Edit profile</Button>}
          {isAdmin && me?.person_id !== person.id && (
            <Button variant="outline" color="red" onClick={deletePerson}>
              Delete record
            </Button>
          )}
        </Group>
      </Group>

      {editing ? (
        <Card withBorder maw={520}>
          <Stack gap="sm">
            {!canEditFull && (
              <Text size="xs" c="dimmed">
                As the administrative institutional contact for{' '}
                {currentPrimary?.institution.name}, you can update the institutional info
                fields below; the rest of the profile is member/office-editable only.
              </Text>
            )}
            <TextInput
              label="Preferred name"
              description="Shown in place of your first/given name in listings."
              value={form.preferred_name}
              disabled={!canEditFull}
              onChange={(e) => setForm({ ...form, preferred_name: e.currentTarget.value })}
            />
            <TextInput
              label="Email"
              value={form.email}
              disabled={!canEditFull}
              onChange={(e) => setForm({ ...form, email: e.currentTarget.value })}
            />
            <TextInput
              label="ORCID iD"
              description={
                isOffice
                  ? undefined
                  : 'Linked automatically when you sign in with ORCID; contact the office to change it.'
              }
              value={form.orcid}
              disabled={!isOffice}
              onChange={(e) => setForm({ ...form, orcid: e.currentTarget.value })}
            />
            <Select
              label="Position / career stage"
              data={CAREER_STAGES}
              value={form.career_stage}
              onChange={(v) => setForm({ ...form, career_stage: v || 'other' })}
            />
            {otherPosition && (
              <TextInput
                mt={-4}
                label="Other:"
                description='The position in your own words, e.g. "Scientist Emeritus".'
                required
                maxLength={200}
                value={form.professional_title}
                onChange={(e) => setForm({ ...form, professional_title: e.currentTarget.value })}
                error={otherPositionMissing ? 'Required for "Other"' : undefined}
              />
            )}
            <NumberInput
              label="Research time on µC (%)"
              description="Fraction of your research time devoted to the muon collider."
              min={0}
              max={100}
              value={usmccPercent}
              onChange={setUsmccPercent}
            />
            <MultiSelect
              label="Research area(s)"
              placeholder="Select all relevant areas…"
              data={RESEARCH_AREAS}
              value={researchAreas}
              onChange={setResearchAreas}
              disabled={!canEditFull}
              clearable
            />
            <Checkbox
              label="Voting member"
              checked={voting}
              disabled={!canEditFull}
              onChange={(e) => setVoting(e.currentTarget.checked)}
              description="Per the USMCC charter: a PhD-holding physicist at a US institution, actively contributing to the muon collider effort."
              error={
                voting && !votingEligible
                  ? 'Voting membership requires an active, non-student member (not a grad or undergrad student) currently at a US institution.'
                  : undefined
              }
            />
            <PublicListingChoice
              value={publicListing}
              onChange={setPublicListing}
              disabled={!canEditFull}
              saved={person.public_listing_consent}
            />
            <Group align="flex-end" gap="xs">
              <TagsInput
                label="Grant numbers"
                description="Add one or more grants (press Enter after each); they seed a default funding acknowledgement below."
                placeholder={splitList(form.grant_number).length ? undefined : 'DE-SC0012345'}
                value={splitList(form.grant_number)}
                disabled={!canEditFull}
                onChange={(v) => setForm({ ...form, grant_number: v.join(', ') })}
                style={{ flex: 1 }}
              />
              <Button
                variant="light"
                disabled={!canEditFull || splitList(form.grant_number).length === 0}
                onClick={() =>
                  setForm({
                    ...form,
                    acknowledgement_text: defaultAckText(person, splitList(form.grant_number)),
                  })
                }
              >
                Generate text
              </Button>
            </Group>
            <Textarea
              label="Funding acknowledgement"
              description="Appended to the suggested acknowledgment text of every publication you are attached to. Edit freely."
              autosize
              minRows={2}
              maxLength={2000}
              value={form.acknowledgement_text}
              disabled={!canEditFull}
              onChange={(e) => setForm({ ...form, acknowledgement_text: e.currentTarget.value })}
            />
            <Group>
              <Button onClick={save}>Save</Button>
              <Button variant="subtle" onClick={() => setEditing(false)}>
                Cancel
              </Button>
            </Group>
          </Stack>
        </Card>
      ) : (
        <Card withBorder maw={640}>
          <Stack gap={6}>
            <Text size="sm">
              <b>Email:</b> {person.email}
            </Text>
            {currentPrimary && (
              <Text size="sm">
                <b>Institution:</b> {currentPrimary.institution.name}
              </Text>
            )}
            {person.affiliations
              .filter((a) => !a.is_primary && a.end_date === null)
              .map((a) => (
                <Text size="sm" key={a.id}>
                  <b>Also at:</b> {a.institution.name}
                </Text>
              ))}
            {person.usmcc_percent != null && (
              <Text size="sm">
                <b>Research time on µC:</b> {person.usmcc_percent}%
              </Text>
            )}
            <Text size="sm">
              <b>Public people page:</b>{' '}
              {person.public_listing_consent ? 'listed' : 'opted out'}
            </Text>
            {person.acknowledgement_text && (
              <Text size="sm">
                <b>Funding acknowledgement:</b> {person.acknowledgement_text}
              </Text>
            )}
            {person.research_areas && (
              <Group gap={6}>
                <Text size="sm">
                  <b>Research areas:</b>
                </Text>
                {splitList(person.research_areas).map((area) => (
                  <Badge key={area} variant="light" size="sm">
                    {area}
                  </Badge>
                ))}
              </Group>
            )}
            {(person.working_groups.length > 0 || isSelf) && (
              <Group gap={6}>
                <Text size="sm">
                  <b>Working groups:</b>
                </Text>
                {person.working_groups.length === 0 ? (
                  <Text size="sm" c="dimmed">
                    none
                  </Text>
                ) : (
                  person.working_groups.map((wg) => (
                    <Badge key={wg.id} variant="light" color="gray" size="sm">
                      {wg.name}
                    </Badge>
                  ))
                )}
                {isSelf && (
                  <Text size="sm" c="dimmed">
                    — join or leave on the{' '}
                    <Anchor component={Link} to="/working-groups" inherit>
                      working groups
                    </Anchor>{' '}
                    page
                  </Text>
                )}
              </Group>
            )}
          </Stack>
        </Card>
      )}

      {canEditFull && (
        <Group align="flex-start" gap="md">
          {instOpen ? (
            <Card withBorder w={{ base: '100%', xs: 340 }}>
              <Stack gap="sm">
                <Title order={5}>Change institution</Title>
                <Text size="xs" c="dimmed">
                  Records a move as of the date you enter; your current affiliation is closed
                  on that date and history is kept.
                  {!isOffice &&
                    ' The office and your institutions’ administrative contacts are notified of the change.'}
                </Text>
                <Select
                  label="New institution"
                  placeholder="Search institutions…"
                  searchable
                  clearable
                  data={institutions.map((i) => ({
                    value: String(i.id),
                    label: i.short_name ? `${i.name} (${i.short_name})` : i.name,
                  }))}
                  value={instId}
                  onChange={setInstId}
                />
                {!instId && (
                  <TextInput
                    label="…or a new institution not in the list"
                    placeholder="Institution name"
                    value={instName}
                    onChange={(e) => setInstName(e.currentTarget.value)}
                  />
                )}
                {!instId && instName.trim() && (
                  <Select
                    label="Is this a US institution?"
                    description="US status gates voting eligibility; new institutions are reviewed by the USMCC office."
                    placeholder="Select…"
                    data={[
                      { value: 'us', label: 'US institution' },
                      { value: 'non-us', label: 'Non-US institution' },
                    ]}
                    value={instIsUs}
                    onChange={setInstIsUs}
                  />
                )}
                <Select
                  label="Career stage at the new institution"
                  placeholder={`Keep current (${careerStageLabel(person.career_stage)})`}
                  data={CAREER_STAGES}
                  value={instStage}
                  onChange={setInstStage}
                  clearable
                />
                <TextInput
                  label="Effective date"
                  type="date"
                  value={instDate}
                  onChange={(e) => setInstDate(e.currentTarget.value)}
                />
                <Group>
                  <Button onClick={moveInstitution} loading={instBusy}>
                    Update institution
                  </Button>
                  <Button variant="subtle" onClick={closeInstForm}>
                    Cancel
                  </Button>
                </Group>
              </Stack>
            </Card>
          ) : (
            <Button variant="default" onClick={() => setInstOpen(true)}>
              Change institution…
            </Button>
          )}

          {/* One additional affiliation alongside the primary (issue #3). */}
          {!person.affiliations.some((a) => !a.is_primary && a.end_date === null) &&
            (secOpen ? (
              <Card withBorder w={{ base: '100%', xs: 340 }}>
                <Stack gap="sm">
                  <Title order={5}>Add secondary affiliation</Title>
                  <Text size="xs" c="dimmed">
                    An additional affiliation held alongside the primary one — shown on the
                    profile and in author lists. Contact the office to end or correct it later.
                  </Text>
                  <Select
                    label="Institution"
                    placeholder="Search institutions…"
                    searchable
                    clearable
                    data={institutions.map((i) => ({
                      value: String(i.id),
                      label: i.short_name ? `${i.name} (${i.short_name})` : i.name,
                    }))}
                    value={secInstId}
                    onChange={setSecInstId}
                  />
                  {!secInstId && (
                    <TextInput
                      label="…or a new institution not in the list"
                      placeholder="Institution name"
                      value={secInstName}
                      onChange={(e) => setSecInstName(e.currentTarget.value)}
                    />
                  )}
                  {!secInstId && secInstName.trim() && (
                    <Select
                      label="Is this a US institution?"
                      description="New institutions are reviewed by the USMCC office."
                      placeholder="Select…"
                      data={[
                        { value: 'us', label: 'US institution' },
                        { value: 'non-us', label: 'Non-US institution' },
                      ]}
                      value={secInstIsUs}
                      onChange={setSecInstIsUs}
                    />
                  )}
                  <TextInput
                    label="Since"
                    type="date"
                    value={secDate}
                    onChange={(e) => setSecDate(e.currentTarget.value)}
                  />
                  <Group>
                    <Button onClick={addSecondaryAffiliation} loading={secBusy}>
                      Add affiliation
                    </Button>
                    <Button variant="subtle" onClick={closeSecForm}>
                      Cancel
                    </Button>
                  </Group>
                </Stack>
              </Card>
            ) : (
              <Button variant="default" onClick={() => setSecOpen(true)}>
                Add secondary affiliation…
              </Button>
            ))}

          {statusOpen ? (
            <Card withBorder w={{ base: '100%', xs: 340 }}>
              <Stack gap="sm">
                <Title order={5}>Change status</Title>
                <Text size="xs" c="dimmed">
                  Update your membership status as of a date, and/or the share of your research
                  time on the muon collider. Status changes are recorded in your membership
                  history.
                </Text>
                <Select
                  label="New status"
                  placeholder="Select status…"
                  data={SELF_STATUSES}
                  value={newStatus}
                  onChange={setNewStatus}
                  clearable
                />
                <TextInput
                  label="Effective date"
                  type="date"
                  value={statusDate}
                  onChange={(e) => setStatusDate(e.currentTarget.value)}
                  disabled={!newStatus}
                />
                <NumberInput
                  label="Research time on µC (%)"
                  description="Leave empty if too uncertain to estimate."
                  min={0}
                  max={100}
                  value={statusPercent}
                  onChange={setStatusPercent}
                />
                <Group>
                  <Button
                    onClick={submitStatus}
                    loading={statusBusy}
                    disabled={!newStatus && !percentChanged}
                  >
                    {newStatus ? 'Update status' : 'Update research time'}
                  </Button>
                  <Button variant="subtle" onClick={closeStatusForm}>
                    Cancel
                  </Button>
                </Group>
              </Stack>
            </Card>
          ) : (
            <Button variant="default" onClick={openStatusForm}>
              Change status…
            </Button>
          )}
        </Group>
      )}

      <Title order={5}>Affiliations</Title>
      <Table.ScrollContainer minWidth={600} maw={860}>
      <Table>
        <Table.Thead>
          <Table.Tr>
            <Table.Th>Institution</Table.Th>
            <Table.Th>Position</Table.Th>
            <Table.Th>Primary</Table.Th>
            <Table.Th>From</Table.Th>
            <Table.Th>To</Table.Th>
            {isOffice && <Table.Th />}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {person.affiliations.map((a) => (
            <Table.Tr key={a.id}>
              <Table.Td>
                <Anchor component={Link} to={`/institutions/${a.institution.id}`} size="sm">
                  {a.institution.name}
                </Anchor>
              </Table.Td>
              <Table.Td>{careerStageLabel(a.career_stage) || '—'}</Table.Td>
              <Table.Td>{a.is_primary ? 'yes' : ''}</Table.Td>
              <Table.Td>{a.start_date}</Table.Td>
              <Table.Td>{a.end_date ?? 'present'}</Table.Td>
              {isOffice && (
                <Table.Td>
                  <Group gap={4} justify="flex-end" wrap="nowrap">
                    <Button size="compact-xs" variant="subtle" onClick={() => openAffEdit(a)}>
                      Edit
                    </Button>
                    <Button
                      size="compact-xs"
                      variant="subtle"
                      color="red"
                      onClick={() => deleteAffiliation(a)}
                    >
                      Delete
                    </Button>
                  </Group>
                </Table.Td>
              )}
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      </Table.ScrollContainer>

      {(roles.length > 0 || canManageWGs) && (
        <>
          <Title order={5}>Collaboration roles</Title>
          {roles.length === 0 ? (
            <Text size="sm" c="dimmed">
              No leadership roles recorded.
            </Text>
          ) : (
            <Table.ScrollContainer minWidth={600} maw={860}>
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Role</Table.Th>
                  <Table.Th>Scope</Table.Th>
                  <Table.Th>From</Table.Th>
                  <Table.Th>To</Table.Th>
                  {canManageWGs && <Table.Th />}
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {roles.map((r) => (
                  <Table.Tr key={r.id}>
                    <Table.Td>{collabRoleLabel(r.role, r.detail)}</Table.Td>
                    <Table.Td>
                      {r.working_group?.name ?? r.institution?.name ?? '—'}
                    </Table.Td>
                    <Table.Td>{r.start_date}</Table.Td>
                    <Table.Td>{r.end_date ?? 'present'}</Table.Td>
                    {canManageWGs && (
                      <Table.Td>
                        {canEditRole(r.role) && (
                          <Group gap="xs" justify="flex-end" wrap="nowrap">
                            {!r.end_date && (
                              <Button size="compact-xs" variant="light" onClick={() => endRole(r)}>
                                End today
                              </Button>
                            )}
                            <Button
                              size="compact-xs"
                              variant="subtle"
                              onClick={() => openRoleEdit(r)}
                            >
                              Edit
                            </Button>
                            <Button
                              size="compact-xs"
                              variant="subtle"
                              color="red"
                              onClick={() => deleteRole(r)}
                            >
                              Delete
                            </Button>
                          </Group>
                        )}
                      </Table.Td>
                    )}
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
            </Table.ScrollContainer>
          )}
          {canManageWGs && (
            <Card withBorder w={{ base: '100%', xs: 340 }}>
              <Stack gap="sm">
                <Title order={6}>{isOffice ? 'Add role' : 'Add working group coordinator'}</Title>
                <Select
                  label="Role"
                  placeholder="Select role…"
                  data={rolePickerData}
                  value={roleType}
                  onChange={setRoleType}
                  searchable
                />
                {roleType && (
                  <RoleDetailInput role={roleType} value={roleDetail} onChange={setRoleDetail} />
                )}
                {roleDef?.needsWG && (
                  <Select
                    label="Working group"
                    placeholder="Select working group…"
                    data={wgs.map((w) => ({ value: String(w.id), label: w.name }))}
                    value={roleWG}
                    onChange={setRoleWG}
                    searchable
                  />
                )}
                {roleDef?.needsInstitution && (
                  <Select
                    label="Institution"
                    placeholder="Select institution…"
                    data={institutions.map((i) => ({
                      value: String(i.id),
                      label: i.short_name ? `${i.name} (${i.short_name})` : i.name,
                    }))}
                    value={roleInst}
                    onChange={setRoleInst}
                    searchable
                  />
                )}
                <TextInput
                  label="Start date"
                  type="date"
                  value={roleStart}
                  onChange={(e) => setRoleStart(e.currentTarget.value)}
                />
                <Button
                  onClick={addRole}
                  loading={roleBusy}
                  disabled={
                    !roleType ||
                    (roleDef?.needsDetail && !roleDetail.trim()) ||
                    (roleDef?.needsWG && !roleWG) ||
                    (roleDef?.needsInstitution && !roleInst)
                  }
                >
                  Add role
                </Button>
              </Stack>
            </Card>
          )}
        </>
      )}

      {canEditFull && events.length > 0 && (
        <>
          <Title order={5}>Membership history</Title>
          <Table.ScrollContainer minWidth={500} maw={720}>
          <Table>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>Effective</Table.Th>
                <Table.Th>From</Table.Th>
                <Table.Th>To</Table.Th>
                <Table.Th>Note</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {events.map((e) => (
                <Table.Tr key={e.id}>
                  <Table.Td>{e.effective_date ?? e.created_at.slice(0, 10)}</Table.Td>
                  <Table.Td>{e.from_status ?? '—'}</Table.Td>
                  <Table.Td>{e.to_status}</Table.Td>
                  <Table.Td>{e.note ?? ''}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
          </Table.ScrollContainer>
        </>
      )}

      <Title order={5}>Talks</Title>
      {talks.length === 0 ? (
        <Text size="sm" c="dimmed">
          No talks recorded. Browse{' '}
          <Anchor component={Link} to="/talks" inherit>
            talks & speakers
          </Anchor>
          .
        </Text>
      ) : (
        <Table.ScrollContainer minWidth={600} maw={860}>
        <Table>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>Date</Table.Th>
              <Table.Th>Title</Table.Th>
              <Table.Th>Type</Table.Th>
              <Table.Th>Status</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {talks.map((t) => (
              <Table.Tr key={t.id}>
                <Table.Td>{t.date}</Table.Td>
                <Table.Td>
                  <Anchor component={Link} to="/talks" size="sm">
                    {t.title}
                  </Anchor>
                </Table.Td>
                <Table.Td>
                  {t.talk_type}
                  {t.is_invited ? ' (invited)' : ''}
                </Table.Td>
                <Table.Td>
                  <StatusBadge status={t.status} />
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
        </Table.ScrollContainer>
      )}

      {/* Office-only: authorship periods drive collaboration-wide author-list
          generation and only confuse members on their own profile (issue #123). */}
      {isOffice && (
        <>
          <Title order={5}>Collaboration author list periods</Title>
          <Text size="sm" c="dimmed">
            Date ranges during which this person is included in generated
            collaboration author lists. Managed by the office.
          </Text>
          {person.author_periods.length === 0 ? (
            <Text size="sm" c="dimmed">
              Not currently on the author list.
            </Text>
          ) : (
            <Table.ScrollContainer minWidth={500} maw={720}>
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>From</Table.Th>
                  <Table.Th>To</Table.Th>
                  <Table.Th>Signing name</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {person.author_periods.map((p) => (
                  <Table.Tr key={p.id}>
                    <Table.Td>{p.start_date}</Table.Td>
                    <Table.Td>{p.end_date ?? 'present'}</Table.Td>
                    <Table.Td>{p.signing_name ?? '—'}</Table.Td>
                    <Table.Td>
                      <Group gap={4} justify="flex-end" wrap="nowrap">
                        <Button size="compact-xs" variant="subtle" onClick={() => openApEdit(p)}>
                          Edit
                        </Button>
                        <Button
                          size="compact-xs"
                          variant="subtle"
                          color="red"
                          onClick={() => deleteAp(p)}
                        >
                          Delete
                        </Button>
                      </Group>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
            </Table.ScrollContainer>
          )}
          <Button size="xs" variant="light" w="fit-content" onClick={() => openApEdit('new')}>
            Add authorship period
          </Button>
        </>
      )}

      <Modal
        opened={affEdit !== null}
        onClose={() => setAffEdit(null)}
        title={`Edit affiliation — ${affEdit?.institution.name ?? ''}`}
      >
        <Stack gap="sm">
          <Select
            label="Position"
            data={CAREER_STAGES}
            value={affForm.career_stage}
            onChange={(v) => setAffForm({ ...affForm, career_stage: v })}
            clearable
          />
          <Checkbox
            label="Primary affiliation"
            checked={affForm.is_primary}
            onChange={(e) => setAffForm({ ...affForm, is_primary: e.currentTarget.checked })}
          />
          <Group grow>
            <TextInput
              label="From"
              type="date"
              required
              value={affForm.start_date}
              onChange={(e) => setAffForm({ ...affForm, start_date: e.currentTarget.value })}
            />
            <TextInput
              label="To (empty = present)"
              type="date"
              value={affForm.end_date}
              onChange={(e) => setAffForm({ ...affForm, end_date: e.currentTarget.value })}
            />
          </Group>
          <Button onClick={saveAffEdit} disabled={!affForm.start_date}>
            Save
          </Button>
        </Stack>
      </Modal>

      <Modal
        opened={roleEdit !== null}
        onClose={() => setRoleEdit(null)}
        title={`Edit role — ${roleEdit ? collabRoleLabel(roleEdit.role, roleEdit.detail) : ''}`}
      >
        <Stack gap="sm">
          <TextInput
            label="Detail / qualifier"
            value={roleForm.detail}
            onChange={(e) => setRoleForm({ ...roleForm, detail: e.currentTarget.value })}
          />
          <Group grow>
            <TextInput
              label="From"
              type="date"
              required
              value={roleForm.start_date}
              onChange={(e) => setRoleForm({ ...roleForm, start_date: e.currentTarget.value })}
            />
            <TextInput
              label="To (empty = open)"
              type="date"
              value={roleForm.end_date}
              onChange={(e) => setRoleForm({ ...roleForm, end_date: e.currentTarget.value })}
            />
          </Group>
          <Button onClick={saveRoleEdit} disabled={!roleForm.start_date}>
            Save
          </Button>
        </Stack>
      </Modal>

      <Modal
        opened={apEdit !== null}
        onClose={() => setApEdit(null)}
        title={apEdit === 'new' ? 'Add authorship period' : 'Edit authorship period'}
      >
        <Stack gap="sm">
          <Group grow>
            <TextInput
              label="From"
              type="date"
              required
              value={apForm.start_date}
              onChange={(e) => setApForm({ ...apForm, start_date: e.currentTarget.value })}
            />
            <TextInput
              label="To (empty = open)"
              type="date"
              value={apForm.end_date}
              onChange={(e) => setApForm({ ...apForm, end_date: e.currentTarget.value })}
            />
          </Group>
          <TextInput
            label="Signing name"
            placeholder="Defaults to profile name"
            value={apForm.signing_name}
            onChange={(e) => setApForm({ ...apForm, signing_name: e.currentTarget.value })}
          />
          <Button onClick={saveApEdit} disabled={!apForm.start_date}>
            Save
          </Button>
        </Stack>
      </Modal>
    </Stack>
  )
}
