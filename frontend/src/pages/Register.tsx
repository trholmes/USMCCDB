import {
  Alert,
  Anchor,
  Autocomplete,
  Avatar,
  Button,
  Card,
  Center,
  Checkbox,
  Collapse,
  Divider,
  FileInput,
  Group,
  MultiSelect,
  NumberInput,
  Select,
  Stack,
  Text,
  TextInput,
  Title,
} from '@mantine/core'
import { notifications } from '@mantine/notifications'
import { useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { useSession } from '../auth/SessionContext'
import { joinList, REGISTRATION_POSITIONS, RESEARCH_AREAS, STUDENT_STAGES } from '../constants'
import { PublicListingChoice } from '../components/PublicListingChoice'
import PhotoCropModal from '../components/PhotoCropModal'
import { ACCEPTED_PHOTO_TYPES, PHOTO_EDGE, blobToDataUrl } from '../photos'

interface AuthConfig {
  orcid_enabled: boolean
}

interface InstitutionPublic {
  id: number
  name: string
  short_name: string | null
  is_us: boolean
}

// The ORCID sign-in waiting to be registered (GET /auth/orcid/registration):
// the authenticated iD lives in a short-lived cookie, and nothing is created
// until the form is submitted — or the member links an existing record.
interface OrcidRegistration {
  orcid: string
  name: string
  given_name: string
  family_name: string
  // Exactly one unlinked directory record carries this name: open the
  // "already a member" path by default.
  name_match: boolean
}

// The form takes no ORCID iD: an iD reaches a person record only through an
// authenticated ORCID sign-in or office entry, never as a self-typed claim
// (it would feed the sign-in auto-link with unverified data).

export default function RegisterPage() {
  const [form, setForm] = useState({
    given_name: '',
    middle_name: '',
    family_name: '',
    preferred_name: '',
    email: '',
    career_stage: '',
    // The "Other:" position in the registrant's own words ("Scientist
    // Emeritus"); shown on the public People page instead of "Other"
    // (issue #205).
    professional_title: '',
    usmcc_percent: '' as number | string,
    institution_name: '',
    // 'us' | 'non-us' | null — required when a free-text institution is
    // given; new institutions carry this declaration for office review.
    institution_is_us: null as string | null,
    is_voting: false,
    // Students confirm their advisor approved them joining (required for
    // grad/undergrad; the backend refuses a student registration without it).
    advisor_approved: false,
    // Permission to list name and photo on muoncollider.us/people. Listed
    // by default — members opt out explicitly (see PublicListingChoice).
    public_listing_consent: true,
    research_areas: [] as string[],
  })
  // "Too uncertain to estimate" for the research-time question: an answer is
  // required, but this checkbox satisfies it (submits a null percentage).
  const [percentUncertain, setPercentUncertain] = useState(false)
  // Optional photo, cropped to a square client-side and sent inline
  // (issue #165). cropFile is the picked file while the crop dialog is open.
  const [cropFile, setCropFile] = useState<File | null>(null)
  const [photoFile, setPhotoFile] = useState<File | null>(null)
  const [photo, setPhoto] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)
  const [insts, setInsts] = useState<InstitutionPublic[]>([])
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const { me } = useSession()
  const [config, setConfig] = useState<AuthConfig | null>(null)
  const fromOrcid = params.get('welcome') === 'orcid'
  const set = (k: string, v: unknown) => setForm((f) => ({ ...f, [k]: v }))

  // ORCID arrivals: 'loading' until the hand-off is read, null once it has
  // expired (they sign in again), otherwise the iD and name to prefill.
  const [orcidReg, setOrcidReg] = useState<OrcidRegistration | null | 'loading'>(
    fromOrcid ? 'loading' : null,
  )
  // "Already a member?" — link the ORCID iD to an existing record instead
  // of registering again. A verification link goes to the record's email.
  const [claimOpen, setClaimOpen] = useState(false)
  const [claimEmail, setClaimEmail] = useState('')
  const [claimBusy, setClaimBusy] = useState(false)
  const [claimSent, setClaimSent] = useState(false)

  const pickPhoto = (file: File | null) => {
    if (!file) {
      setPhotoFile(null)
      setPhoto(null)
      return
    }
    setCropFile(file) // the crop dialog takes it from here
  }
  const cropDone = async (blob: Blob) => {
    const file = cropFile
    setCropFile(null)
    try {
      setPhoto(await blobToDataUrl(blob))
      setPhotoFile(file)
    } catch (err: any) {
      setPhotoFile(null)
      setPhoto(null)
      notifications.show({ color: 'red', message: err.message || 'Could not read the photo' })
    }
  }

  useEffect(() => {
    api.get<AuthConfig>('/auth/config').then(setConfig).catch(() => setConfig(null))
    api.get<InstitutionPublic[]>('/institutions/public').then(setInsts).catch(() => setInsts([]))
  }, [])

  useEffect(() => {
    if (!fromOrcid) return
    api
      .get<OrcidRegistration>('/auth/orcid/registration')
      .then((reg) => {
        setOrcidReg(reg)
        setClaimOpen(reg.name_match)
        setForm((f) => ({
          ...f,
          given_name: f.given_name || reg.given_name,
          family_name: f.family_name || reg.family_name,
        }))
      })
      .catch(() => setOrcidReg(null))
  }, [fromOrcid])

  const sendClaim = async (e: React.FormEvent) => {
    e.preventDefault()
    setClaimBusy(true)
    try {
      await api.post('/auth/orcid/claim', { email: claimEmail.trim() })
      setClaimSent(true)
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setClaimBusy(false)
    }
  }

  // Typed text that names a known institution (by full or short name) links
  // to it — no US question, no duplicate entry for the office to merge.
  const instMatch = useMemo(() => {
    const typed = form.institution_name.trim().toLowerCase()
    if (!typed) return null
    return (
      insts.find((i) => i.name.toLowerCase() === typed) ??
      insts.find((i) => (i.short_name ?? '').toLowerCase() === typed) ??
      null
    )
  }, [insts, form.institution_name])

  const institutionIsUs = instMatch
    ? instMatch.is_us
    : form.institution_is_us === 'us'
      ? true
      : form.institution_is_us === 'non-us'
        ? false
        : null

  // Charter voting rules the form can check itself (mirrors the backend
  // validation on /people/register): students are not eligible, and voting
  // requires a US institution — so an institution must be given at all.
  const votingError = !form.is_voting
    ? null
    : STUDENT_STAGES.includes(form.career_stage)
      ? 'Graduate and undergraduate students are not eligible for voting membership — update your position or register as a non-voting member.'
      : !form.institution_name.trim()
        ? 'Voting membership requires a US institution — enter your primary institution above or register as a non-voting member.'
        : institutionIsUs === false
          ? 'Voting membership requires a US institution — register as a non-voting member.'
          : null

  // A new institution must be declared US or non-US (its US status gates
  // voting eligibility, so the backend refuses to guess).
  const instUsError =
    form.institution_name.trim() && !instMatch && !form.institution_is_us
      ? 'Please indicate whether this is a US institution.'
      : null

  const isStudent = STUDENT_STAGES.includes(form.career_stage)
  const otherPosition = form.career_stage === 'other'
  const positionError = !form.career_stage
    ? 'Please select your position.'
    : otherPosition && !form.professional_title.trim()
      ? 'Please describe your position next to "Other".'
      : null
  const advisorError =
    isStudent && !form.advisor_approved
      ? 'Please confirm that your advisor has approved you joining the USMCC.'
      : null
  // Only flag the missing confirmation once they try to submit, not the
  // moment a student stage is picked.
  const [attempted, setAttempted] = useState(false)

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setAttempted(true)
    const error = positionError || instUsError || advisorError || votingError
    if (error) {
      notifications.show({ color: 'red', message: error })
      return
    }
    setBusy(true)
    try {
      await api.post('/people/register', {
        ...form,
        // Only meaningful for students; drop a confirmation ticked before
        // switching to a non-student stage.
        advisor_approved: isStudent && form.advisor_approved,
        middle_name: form.middle_name || null,
        preferred_name: form.preferred_name || null,
        // Only the "Other:" answer is a free-text title; a title typed and
        // then abandoned for a listed position is dropped.
        professional_title: otherPosition ? form.professional_title.trim() || null : null,
        usmcc_percent:
          percentUncertain || form.usmcc_percent === '' ? null : Number(form.usmcc_percent),
        institution_id: instMatch?.id ?? null,
        institution_name: instMatch ? null : form.institution_name.trim() || null,
        institution_is_us:
          instMatch || !form.institution_name.trim() ? null : form.institution_is_us === 'us',
        research_areas: joinList(form.research_areas),
        photo,
      })
      setDone(true)
    } catch (err: any) {
      notifications.show({ color: 'red', message: err.message })
    } finally {
      setBusy(false)
    }
  }

  if (done) {
    return (
      <Center mih="60vh">
        <Card withBorder w={{ base: '100%', xs: 480 }} p="xl">
          <Title order={3}>Registration received</Title>
          <Text mt="sm">
            Thanks! Your membership is now pending review by the USMCC office. You'll be able
            to sign in once it's approved.
          </Text>
          <Button mt="md" onClick={() => navigate('/login')}>
            Back to sign in
          </Button>
        </Card>
      </Center>
    )
  }

  return (
    <Center p="md">
      <Card withBorder w={{ base: '100%', sm: 560 }} p="xl">
        <Stack>
          <div>
            <Title order={3}>{fromOrcid ? 'Complete your registration' : 'Join USMCC'}</Title>
            {fromOrcid && orcidReg && orcidReg !== 'loading' && (
              <Text c="green" size="sm">
                Signed in with ORCID iD {orcidReg.orcid}. New to the USMCC? Fill in the form
                below to register.
              </Text>
            )}
            {fromOrcid && orcidReg === null && (
              <Text c="red" size="sm">
                Your ORCID sign-in has expired —{' '}
                <Anchor href="/api/v1/auth/orcid/login">sign in with ORCID again</Anchor> to
                continue.
              </Text>
            )}
            {/* Someone who reached the form directly (not via the ORCID
                callback) gets a record with no login; approval then needs
                the office to link their ORCID sign-in by hand. Point them at
                the sign-in first so the record is created already linked. */}
            {!fromOrcid && !me && config?.orcid_enabled && (
              <Text c="dimmed" size="sm">
                Have an ORCID iD?{' '}
                <Anchor href="/api/v1/auth/orcid/login">Sign in with ORCID first</Anchor> so your
                membership record is linked to your login from the start. Use this form only if
                you have no ORCID iD.
              </Text>
            )}
          </div>
          {fromOrcid && orcidReg && orcidReg !== 'loading' && (
            <Card withBorder bg="var(--mantine-color-default-hover)" p="md">
              {orcidReg.name_match ? (
                <Alert color="yellow" title="You may already be a member" mb="xs">
                  The directory has a member record matching your name. If that's you,
                  link your ORCID iD to it here instead of registering again.
                </Alert>
              ) : (
                <Group justify="space-between" wrap="nowrap">
                  <Text size="sm" fw={600}>
                    Already a USMCC member?
                  </Text>
                  <Button variant="subtle" size="compact-sm" onClick={() => setClaimOpen((o) => !o)}>
                    {claimOpen ? 'Hide' : 'Link my existing record'}
                  </Button>
                </Group>
              )}
              <Collapse in={claimOpen}>
                {claimSent ? (
                  <Text size="sm" mt="xs">
                    If that address is on a member record, a verification link is on its way
                    to it — open the link to connect your ORCID iD and sign in. You can close
                    this page.
                  </Text>
                ) : (
                  <form onSubmit={sendClaim}>
                    <Stack gap="xs" mt="xs">
                      <Text size="sm" c="dimmed">
                        Enter the email address on your member record and we'll send it a
                        verification link. Opening the link connects your ORCID iD to your
                        record — nothing else is needed.
                      </Text>
                      <Group align="flex-end" wrap="nowrap">
                        <TextInput
                          label="Email on your member record"
                          type="email"
                          required
                          value={claimEmail}
                          onChange={(e) => setClaimEmail(e.currentTarget.value)}
                          style={{ flex: 1 }}
                        />
                        <Button type="submit" loading={claimBusy}>
                          Send link
                        </Button>
                      </Group>
                    </Stack>
                  </form>
                )}
              </Collapse>
            </Card>
          )}
          {fromOrcid && orcidReg && orcidReg !== 'loading' && (
            <Divider label="New member? Register below" labelPosition="center" />
          )}
          <form onSubmit={submit}>
            <Stack gap="sm">
              <TextInput
                label="First / given name"
                required
                value={form.given_name}
                onChange={(e) => set('given_name', e.currentTarget.value)}
              />
              <TextInput
                label="Middle name (optional)"
                value={form.middle_name}
                onChange={(e) => set('middle_name', e.currentTarget.value)}
              />
              <TextInput
                label="Last / family name"
                required
                value={form.family_name}
                onChange={(e) => set('family_name', e.currentTarget.value)}
              />
              <TextInput
                label="Preferred name (optional)"
                description="Shown in place of your first/given name in listings."
                value={form.preferred_name}
                onChange={(e) => set('preferred_name', e.currentTarget.value)}
              />
              <TextInput
                label="Email"
                type="email"
                required
                value={form.email}
                onChange={(e) => set('email', e.currentTarget.value)}
              />
              <Select
                label="Position"
                required
                placeholder="Select…"
                data={REGISTRATION_POSITIONS}
                value={form.career_stage || null}
                onChange={(v) => set('career_stage', v || '')}
                error={attempted && !form.career_stage ? positionError : undefined}
              />
              {otherPosition && (
                <TextInput
                  mt={-4}
                  label="Other:"
                  description='Your position in your own words, e.g. "Scientist Emeritus" — shown on the public People page.'
                  required
                  maxLength={200}
                  value={form.professional_title}
                  onChange={(e) => set('professional_title', e.currentTarget.value)}
                  error={attempted ? positionError : undefined}
                />
              )}
              {isStudent && (
                <Checkbox
                  mt={-4}
                  label="My advisor has approved my joining the USMCC"
                  description="Students join the collaboration with their advisor's approval."
                  checked={form.advisor_approved}
                  onChange={(e) => set('advisor_approved', e.currentTarget.checked)}
                  error={attempted ? advisorError : undefined}
                />
              )}
              <Autocomplete
                label="Primary institution"
                description="Start typing and pick your institution; if it isn't listed, enter its full name."
                data={insts.map((i) => i.name)}
                limit={8}
                value={form.institution_name}
                onChange={(v) => set('institution_name', v)}
              />
              {instMatch && (
                <Text size="xs" c="green" mt={-8}>
                  Matched to {instMatch.name}
                  {instMatch.short_name ? ` (${instMatch.short_name})` : ''}.
                </Text>
              )}
              {form.institution_name.trim() && !instMatch && (
                <Select
                  label="Is this a US institution?"
                  description="This institution isn't in our list yet — it will be reviewed by the USMCC office. US status gates voting eligibility."
                  placeholder="Select…"
                  data={[
                    { value: 'us', label: 'US institution' },
                    { value: 'non-us', label: 'Non-US institution' },
                  ]}
                  value={form.institution_is_us}
                  onChange={(v) => set('institution_is_us', v)}
                />
              )}
              <div>
                <NumberInput
                  label="Research time on µC (%)"
                  description="Fraction of your research time devoted to the muon collider."
                  min={0}
                  max={100}
                  required={!percentUncertain}
                  disabled={percentUncertain}
                  value={form.usmcc_percent}
                  onChange={(v) => set('usmcc_percent', v)}
                />
                <Checkbox
                  mt={6}
                  label="Too uncertain to estimate"
                  checked={percentUncertain}
                  onChange={(e) => {
                    setPercentUncertain(e.currentTarget.checked)
                    if (e.currentTarget.checked) set('usmcc_percent', '')
                  }}
                />
              </div>
              <PhotoCropModal
                file={cropFile}
                maxEdge={PHOTO_EDGE}
                onCancel={() => setCropFile(null)}
                onDone={cropDone}
              />
              <Group align="flex-end" gap="sm" wrap="nowrap">
                <Avatar src={photo} size={64} radius="xl" />
                <FileInput
                  label="Photo"
                  description="Please add a photo — it appears next to your name in the directory."
                  placeholder="Choose an image…"
                  accept={ACCEPTED_PHOTO_TYPES}
                  value={photoFile}
                  onChange={pickPhoto}
                  clearable
                  style={{ flex: 1 }}
                />
              </Group>
              <PublicListingChoice
                value={form.public_listing_consent}
                onChange={(v) => set('public_listing_consent', v)}
                note="You can change this later on your profile."
              />
              <div>
                <Text size="sm" fw={700}>
                  Register as a voting member
                </Text>
                <Text size="xs" c="dimmed">
                  Per the USMCC charter, voting members are PhD-holding physicists at a US
                  institution who are actively contributing to the muon collider effort.
                  Graduate and undergraduate students are not eligible.
                </Text>
                <Checkbox
                  mt={6}
                  label="I meet these requirements and register as a voting member"
                  checked={form.is_voting}
                  onChange={(e) => set('is_voting', e.currentTarget.checked)}
                  error={votingError}
                />
              </div>
              <MultiSelect
                label="Research area(s)"
                placeholder="Select all relevant areas…"
                data={RESEARCH_AREAS}
                value={form.research_areas}
                onChange={(v) => set('research_areas', v)}
                clearable
              />
              <Button type="submit" loading={busy}>
                Submit registration
              </Button>
              <Text size="xs" c="dimmed">
                Submitting emails your registration to the collaboration office and your
                institution's administrative contact for approval.
              </Text>
            </Stack>
          </form>
        </Stack>
      </Card>
    </Center>
  )
}
