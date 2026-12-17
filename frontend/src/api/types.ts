export type Role = 'admin' | 'office' | 'leadership' | 'speakers_committee' | 'member'

export interface User {
  id: number
  person_id: number | null
  username: string | null
  orcid: string | null
  role: Role
  is_active: boolean
  last_login_at: string | null
}

export interface Me {
  // The account the session acts as: the viewed account during an admin
  // "view as" session, otherwise the one that signed in.
  user: User
  person_id: number | null
  display_name: string | null
  permissions: string[]
  // The admin actually signed in while viewing the site as `user`; null
  // otherwise. Everything done in that state is recorded against them.
  actor: User | null
  orcid_enabled: boolean
  email_enabled: boolean
  contact_email: string
}

export interface SiteSettings {
  banner_message: string | null
  banner_level: 'info' | 'warning' | 'critical'
  login_message: string | null
  carto_api_key: string | null
}

export interface SystemStatus {
  db_size_bytes: number
  counts: Record<string, number>
  code_revision: string | null
  db_revision: string | null
  migrations_pending: boolean
  backup_hour_utc: string | null
}

export interface LoginEvent {
  id: number
  user_id: number | null
  method: string
  success: boolean
  username_attempted: string | null
  ip: string | null
  created_at: string
  login: string | null
}

export interface EmailLogEntry {
  id: number
  kind: string
  recipients: string
  subject: string
  body: string
  status: 'sent' | 'failed' | 'disabled'
  error: string | null
  context: string | null
  person_id: number | null
  actor_user_id: number | null
  created_at: string
  person_name: string | null
  actor_login: string | null
}

export interface EmailLogPage {
  items: EmailLogEntry[]
  total: number
  kinds: string[]
}

export interface EmailTestResult {
  sent_to: string[]
  email_enabled: boolean
  detail: string
}

export interface Institution {
  id: number
  name: string
  short_name: string | null
  ror_id: string | null
  country: string | null
  is_us: boolean
  latex_address: string | null
  is_active: boolean
  latitude: number | null
  longitude: number | null
  people_count: number
}

export interface Affiliation {
  id: number
  institution: Institution
  is_primary: boolean
  career_stage: string | null
  start_date: string
  end_date: string | null
}

export interface AuthorPeriod {
  id: number
  person_id: number
  start_date: string
  end_date: string | null
  signing_name: string | null
}

export interface PersonSummary {
  id: number
  given_name: string
  family_name: string
  preferred_name: string | null
  email: string
  orcid: string | null
  career_stage: string
  // The position in the member's own words when career_stage is 'other'.
  professional_title: string | null
  status: string
  is_voting: boolean
  photo_file: string | null
  research_areas: string | null
  primary_institution: { id: number; name: string; short_name: string | null } | null
  // When listing an institution's former members (institution_id + former):
  // the person's most recent affiliation period at that institution.
  affiliation_start?: string | null
  affiliation_end?: string | null
}

export interface WGMember extends PersonSummary {
  // That role's end date (inclusive): today means the term ends tonight.
  coordinator_until?: string | null
  // Holds an active coordinator role for the working group being listed.
  is_coordinator: boolean
}

export interface Person extends PersonSummary {
  middle_name: string | null
  professional_title: string | null
  usmcc_percent: number | null
  advisor_approved: boolean
  public_listing_consent: boolean
  expertise: string | null
  notes: string | null
  grant_number: string | null
  acknowledgement_text: string | null
  status_changed_at: string | null
  affiliations: Affiliation[]
  author_periods: AuthorPeriod[]
  working_groups: { id: number; name: string; slug: string }[]
}

export interface MembershipEvent {
  id: number
  person_id: number
  from_status: string | null
  to_status: string
  effective_date: string | null
  actor_user_id: number | null
  note: string | null
  created_at: string
}

export interface WorkingGroup {
  id: number
  name: string
  slug: string
  description: string | null
  is_active: boolean
  // Comma-separated subset of REPRESENTATIVE_AREAS; null for none.
  areas: string | null
  member_count: number
}

export interface CollabRole {
  id: number
  person_id: number
  role: string
  detail: string | null
  working_group_id: number | null
  institution_id: number | null
  start_date: string
  end_date: string | null
  person: PersonSummary | null
  working_group: { id: number; name: string; slug: string; areas: string | null } | null
  institution: { id: number; name: string; short_name: string | null } | null
}

export interface EventItem {
  id: number
  name: string
  url: string | null
  location: string | null
  start_date: string | null
  end_date: string | null
  abstract_deadline: string | null
  notes: string | null
  talk_count: number
}

export interface Nomination {
  id: number
  talk_id: number
  person: PersonSummary
  nominated_by_user_id: number | null
  status: string
  note: string | null
  created_at: string
}

export interface Talk {
  id: number
  title: string
  event_id: number | null
  venue: string | null
  url: string | null
  slides_url: string | null
  recording_url: string | null
  talk_type: string
  date: string | null
  working_group_id: number | null
  speaker_person_id: number | null
  status: string
  is_invited: boolean
  notes: string | null
  created_by_user_id: number | null
  speaker: PersonSummary | null
  nominations: Nomination[]
}

// Public talks page (issue #175): what anonymous visitors get from
// GET /talks/public — no status, notes or nominations, and the speaker's
// name only with their public-listing consent.
export interface EventPublic {
  id: number
  name: string
  url: string | null
  location: string | null
  start_date: string | null
  end_date: string | null
}

export interface TalkPublic {
  id: number
  title: string
  talk_type: string
  date: string | null
  is_invited: boolean
  url: string | null
  slides_url: string | null
  recording_url: string | null
  venue: string | null
  speaker_name: string | null
  // The speaker's institution at the time of the talk; only with the name.
  speaker_institution: string | null
  // Working group ("area") the talk was given for.
  working_group: string | null
  event: EventPublic | null
}

export interface TalkStatRow {
  key: string
  key_id: number
  year: number
  talks: number
  invited: number
}

export interface LabelCount {
  label: string
  count: number
}

export interface MemberStats {
  total_people: number
  active: number
  voting: number
  us_active: number
  institutions_with_active: number
  by_status: LabelCount[]
  by_career_stage: LabelCount[]
  by_research_area: LabelCount[]
  new_members_by_month: { month: string; count: number; areas: Record<string, number> }[]
  usmcc_reporting: number
  avg_usmcc_percent: number | null
  by_usmcc_percent: LabelCount[]
  usmcc_fte: number
}

export interface PubPerson {
  id: number
  person: PersonSummary
  role: string
  contribution: string | null
}

export interface Publication {
  id: number
  title: string
  short_code: string | null
  pub_type: string
  status: string
  working_group_id: number | null
  arxiv_id: string | null
  doi: string | null
  journal: string | null
  target_journal: string | null
  abstract: string | null
  author_cutoff_date: string | null
  people: PubPerson[]
  created_at: string
}

export interface AuthorListSnapshot {
  cutoff_date: string
  authors: {
    person_id: number
    display_name: string
    family_name: string
    given_name: string
    orcid: string | null
    institution_ids: number[]
  }[]
  institutions: Record<
    string,
    { id: number; index: number; name: string; short_name: string | null; latex_address: string | null }
  >
  // Absent in snapshots generated before warnings existed.
  warnings?: string[]
}

export interface BackupSnapshot {
  category: 'daily' | 'weekly' | 'monthly' | 'pre-restore' | 'uploads'
  filename: string
  size_bytes: number
  modified_at: string
}

export interface BackupStatus {
  snapshots: BackupSnapshot[]
  last_backup_at: string | null
  backup_hour_utc: string
}

export interface RestoreStatus {
  state: 'idle' | 'queued' | 'running' | 'success' | 'failed'
  detail: string | null
  backup: string | null
  at: string | null
}

export interface AuthorList {
  id: number
  publication_id: number | null
  cutoff_date: string
  generated_by_user_id: number | null
  snapshot: AuthorListSnapshot
  created_at: string
}

export interface PersonAlert {
  person_id: number
  name: string
  email: string | null
  detail: string | null
  // Pending registrations: the institution the detail names.
  institution_id?: number | null
}

// A public registration that matched an existing record (issue #215): kept
// as an alert until the office marks it handled.
export interface DuplicateRegistrationAlert {
  alert_id: number
  person_id: number | null
  summary: string
  submitted_at: string
}

// One resolved alert from the history (issue #215).
export interface AlertHistoryEntry {
  id: number
  category: string
  summary: string
  person_id: number | null
  institution_id: number | null
  user_id: number | null
  opened_at: string
  resolved_at: string
  resolved_by: string | null
  // "registration approved", "institution activated", …; "cleared" when
  // the alert vanished with no action recorded.
  resolution: string
}

export interface InstitutionAlert {
  institution_id: number
  name: string
  current_members: number
}

export interface AdminContactAwayAlert {
  person_id: number
  name: string
  email: string | null
  institution_id: number
  institution: string
  // Where they are instead: "now at X" or "no current affiliation".
  detail: string
}

export interface AccountAlert {
  user_id: number
  login: string
}

export interface RoleSuggestionAlert {
  user_id: number
  login: string
  person_id: number
  name: string
  current_role: Role
  suggested_role: Role
  detail: string
}

export interface AdminAlerts {
  // What the caller sees: everything (admin), membership and institutions
  // (office), pending registrations at their institutions (admin_contact),
  // or nothing.
  scope: 'admin' | 'office' | 'admin_contact' | 'none'
  pending_registrations: PersonAlert[]
  duplicate_registrations: DuplicateRegistrationAlert[]
  unreviewed_institutions: InstitutionAlert[]
  institutions_missing_admin_contact: InstitutionAlert[]
  admin_contacts_away: AdminContactAwayAlert[]
  incomplete_orcid_registrations: PersonAlert[]
  unlinked_accounts: AccountAlert[]
  role_suggestions: RoleSuggestionAlert[]
  active_without_affiliation: PersonAlert[]
  ineligible_voting_members: PersonAlert[]
  open_author_periods_not_active: PersonAlert[]
  affiliation_changes_to_review: AffiliationChangeAlert[]
  migrations_pending: boolean
  total: number
}

export interface AffiliationChangeAlert {
  affiliation_id: number
  person_id: number
  name: string
  email: string | null
  detail: string
}
