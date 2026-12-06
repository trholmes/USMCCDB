// Shared UI constants mirroring backend enums/rules
// (backend/app/models/membership.py and backend/app/routers/people.py).

export const CAREER_STAGES = [
  { value: 'faculty', label: 'Faculty' },
  { value: 'staff', label: 'Lab Scientist' },
  { value: 'postdoc', label: 'Postdoc' },
  { value: 'grad', label: 'Graduate Student' },
  { value: 'undergrad', label: 'Undergraduate Student' },
  { value: 'engineer', label: 'Engineer' },
  { value: 'other', label: 'Other' },
]

// The Position choices on the registration form, in the order and with the
// labels of the old registration form (issue #205). Picking "Other" reveals
// a free-text box whose answer is stored as the professional title; the
// office can still assign the remaining career stages (engineer, …). Labels
// come from CAREER_STAGES so a position reads the same on the profile.
export const REGISTRATION_POSITIONS = ['undergrad', 'grad', 'postdoc', 'faculty', 'staff', 'other'].map(
  (value) => CAREER_STAGES.find((s) => s.value === value)!,
)

// Display label for a career stage value (falls back to the raw value for
// anything unknown, and '' for missing history).
export const careerStageLabel = (value: string | null | undefined): string =>
  CAREER_STAGES.find((s) => s.value === value)?.label ?? value ?? ''

// A member's position as shown everywhere: the career stage's label, or
// for "other" the position in their own words when they gave one.
export const positionLabel = (p: {
  career_stage: string
  professional_title?: string | null
}): string =>
  p.career_stage === 'other' && p.professional_title
    ? p.professional_title
    : careerStageLabel(p.career_stage)

// Account roles, most to least privileged (mirrors UserRole / ROLE_RANK in
// backend/app/models/auth.py). Each role holds every permission of the ones
// below it. `leadership` and `speakers_committee` (issue #167) are assigned explicitly
// by an admin — the alerts panel suggests them from a person's leadership
// positions but never applies them.
export const USER_ROLES = [
  { value: 'admin', label: 'admin', description: 'Everything, incl. accounts and system' },
  { value: 'office', label: 'office', description: 'Membership, institutions, all roles' },
  {
    value: 'leadership',
    label: 'leadership',
    description: 'Representatives & deputies: working groups, publications, talks',
  },
  {
    value: 'speakers_committee',
    label: 'speakers_committee',
    description: 'Speakers committee: talks & events',
  },
  { value: 'member', label: 'member', description: 'Own profile, own talks, publications' },
]

// Stages not eligible for voting membership (see _voting_eligible).
export const STUDENT_STAGES = ['undergrad', 'grad']

// Statuses a member may set on themselves (see SELF_SETTABLE_STATUSES).
export const SELF_STATUSES = ['active', 'inactive', 'alumni']

// Fields an Administrative Institutional Contact may keep up to date for
// people currently at their institution (see ADMIN_CONTACT_EDITABLE in
// backend/app/routers/people.py).
export const ADMIN_CONTACT_EDITABLE = [
  'career_stage',
  'professional_title',
  'usmcc_percent',
]

// Standard research areas (mirrors RESEARCH_AREAS in
// backend/app/models/membership.py) — the options from the membership
// registration form plus a catch-all; people.research_areas stores a
// comma-separated subset of these names.
export const RESEARCH_AREAS = [
  'Experimental Particle Physics',
  'Theoretical Particle Physics',
  'Accelerator Physics',
  'Other',
]

// Collaboration leadership roles (mirrors CollabRoleType and
// DETAIL_REQUIRED_ROLES in backend/app/models/membership.py). `detail`
// qualifies the generic types; `template` shows where the qualifier lands in
// the printed title ("Accelerator Representative", "Deputy Communications
// Coordinator", …). needsWG / needsInstitution mirror the backend's scoped
// role requirements.
export interface CollabRoleDef {
  value: string
  label: string
  template?: string
  needsDetail?: boolean
  needsWG?: boolean
  needsInstitution?: boolean
  // Valid backend value the collaboration doesn't currently assign: kept here
  // so existing rows label and sort correctly, but left out of the add-role
  // picker. Never delete/comment out an entry while the backend enum keeps
  // the value — rows would display as raw enum values and sort last.
  hidden?: boolean
}

export const COLLAB_ROLES: CollabRoleDef[] = [
  { value: 'chair', label: 'Chair' },
  { value: 'vice_chair', label: 'Vice Chair' },
  {
    value: 'representative',
    label: 'Representative',
    template: '{detail} Representative',
    needsDetail: true,
  },
  {
    value: 'deputy_representative',
    label: 'Deputy Representative',
    template: 'Deputy {detail} Representative',
    needsDetail: true,
  },
  {
    value: 'coordinator',
    label: 'Coordinator',
    template: '{detail} Coordinator',
    needsDetail: true,
    hidden: true,
  },
  {
    value: 'deputy_coordinator',
    label: 'Deputy Coordinator',
    template: 'Deputy {detail} Coordinator',
    needsDetail: true,
    hidden: true,
  },
  {
    value: 'area_lead',
    label: 'Focus Area Lead',
    template: '{detail} Lead',
    needsDetail: true,
    hidden: true,
  },
  { value: 'lsg_member', label: 'Leadership Strategy Group' },
  {
    value: 'ib_rep',
    label: 'Institutional Board Representative',
    needsInstitution: true,
    hidden: true,
  },
  { value: 'admin_contact', label: 'Administrative Institutional Contact', needsInstitution: true },
  { value: 'wg_coordinator', label: 'Working Group Coordinator', needsWG: true },
  { value: 'speakers_comm', label: 'Speakers Committee' },
  { value: 'pub_chair', label: 'Publications Committee Chair', hidden: true },
  { value: 'secretary', label: 'Secretary', hidden: true },
  { value: 'other', label: 'Other (free-form title)', template: '{detail}', needsDetail: true },
]

// Leadership Council areas a representative / deputy representative stands
// for (mirrors REPRESENTATIVE_AREAS and AREA_CONSTRAINED_ROLES in
// backend/app/models/membership.py, issue #159). The detail of these roles
// must be one of the areas; other detail roles stay free text.
export const REPRESENTATIVE_AREAS = ['Accelerator', 'Experimental', 'Theory', 'Communications']
export const AREA_CONSTRAINED_ROLES = ['representative', 'deputy_representative']

// One Mantine colour per area, used by AreaBadge wherever areas are shown so
// working groups and leadership positions in the same area match visually.
export const AREA_COLORS: Record<string, string> = {
  Accelerator: 'blue',
  Experimental: 'teal',
  Theory: 'violet',
  Communications: 'orange',
}

// Printed title for a role instance ("Accelerator Representative"); falls
// back to the raw value for anything unknown.
export const collabRoleLabel = (role: string, detail?: string | null): string => {
  const def = COLLAB_ROLES.find((r) => r.value === role)
  if (!def) return detail ? `${role} (${detail})` : role
  if (def.template && detail) return def.template.replace('{detail}', detail)
  return def.label
}

// Talk types (mirrors TalkType in backend/app/models/speakers.py). Seminars
// and colloquia are talks with no associated conference — they carry a
// free-text venue instead of an event.
export const TALK_TYPES = [
  'plenary',
  'parallel',
  'poster',
  'seminar',
  'colloquium',
  'outreach',
]

// Types given outside a conference: the public page lists these together
// (their venue is a host, not a conference to group by).
export const NON_CONFERENCE_TALK_TYPES = ['seminar', 'colloquium', 'outreach']

// people.research_areas and people.expertise are comma-separated text
// columns; these round-trip them to arrays for the multi-value inputs
// (splitting on semicolons too, for imported free text).
export const splitList = (s: string | null | undefined): string[] =>
  (s ?? '')
    .split(/[,;]/)
    .map((v) => v.trim())
    .filter(Boolean)

export const joinList = (values: string[]): string | null =>
  values.length ? values.join(', ') : null
