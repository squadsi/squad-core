const BASE_URL = ''

// Types
export interface Workspace {
  id: string
  name: string
  created_at?: string
  status?: string
  progress_percent?: number
  readiness?: number
  readiness_status?: 'ready' | 'partial' | 'pending'
  project_count?: number
}

export interface Repo {
  url?: string
  branch?: string
  status?: string
  progress_percent?: number
  current_operation?: string
  file_count?: number
  indexed_at?: string
}

export interface Project {
  id: string
  name: string
  workspace_id: string
  repos: Record<string, Repo>
  status?: string
  progress_percent?: number
  current_operation?: string
  readiness?: number
  readiness_status?: 'ready' | 'partial' | 'pending'
  readiness_breakdown?: {
    indexing: { max: number; current: number; status: string }
    claude_md: { max: number; current: number; exists: boolean }
    agents_md: { max: number; current: number; exists: boolean }
    skills_md: { max: number; current: number; exists: boolean }
    readme_md: { max: number; current: number; exists: boolean }
  }
}

export interface WorkspaceReadiness {
  readiness: number
  status: 'ready' | 'partial' | 'pending'
  project_count: number
  projects: Array<{ id: string; name: string; readiness: number }>
}

export interface WorkspaceStats {
  status?: {
    status: string
    repos?: { indexed: number; total: number }
    files?: number
    context_files?: Record<string, string>
  }
  projects?: Array<{
    id: string
    name: string
    status?: string
    repos?: { length: number }
    indexing_in_progress?: boolean
  }>
}

export interface WorkspaceHealth {
  healthy: boolean
  issues: string[]  // e.g., "missing:CLAUDE.md", "empty:AGENTS.md"
  issues_found: number
  fixes_applied: Array<{ component: string; status: string; message: string }>
  checked_at?: string
}

export interface VibeFile {
  name: string
  exists: boolean
  content?: string
  size?: number
  updated_at?: string
}

// Extract admin token from URL, localStorage, or prompt
function getAdminToken(): string {
  // Check URL param first (from /app?token=...)
  const urlParams = new URLSearchParams(window.location.search)
  const urlToken = urlParams.get('token')
  if (urlToken) {
    localStorage.setItem('admin_token', urlToken)
    // Clean URL
    window.history.replaceState({}, '', window.location.pathname)
    return urlToken
  }
  // Check localStorage
  const saved = localStorage.getItem('admin_token')
  if (saved) return saved
  // No token — session cookie auth will be used (from Google login)
  return ''
}

// API helper
async function api<T = any>(
  path: string,
  options: { method?: string; body?: any } = {}
): Promise<T> {
  const { method = 'GET', body } = options
  const token = getAdminToken()

  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) {
    headers['x-admin-token'] = token
  }

  const res = await fetch(`${BASE_URL}${path}`, {
    method,
    headers,
    credentials: 'include',
    body: body ? JSON.stringify(body) : undefined,
  })

  if (!res.ok) {
    if (res.status === 401) {
      // Auth failed — redirect to login
      localStorage.removeItem('admin_token')
      window.location.href = '/login'
      throw new Error('Unauthorized')
    }
    const err = await res.json().catch(() => ({ error: 'Unknown error' }))
    throw new Error(err.error || err.detail || `HTTP ${res.status}`)
  }

  return res.json()
}

// API functions
export async function fetchWorkspaces(): Promise<Record<string, Workspace>> {
  const data = await api<{ workspaces?: Record<string, Workspace> } | Record<string, Workspace>>('/api/workspaces')
  return (data as any).workspaces || data
}

export async function fetchProjects(): Promise<Record<string, Project>> {
  const data = await api<{ projects?: Record<string, Project> } | Record<string, Project>>('/api/projects')
  return (data as any).projects || data
}

export const fetchWorkspaceStats = (wid: string) =>
  api<WorkspaceStats>(`/api/workspaces/${wid}/stats`)

export const fetchWorkspaceHealth = (wid: string) =>
  api<WorkspaceHealth>(`/api/workspaces/${wid}/health`)

export const fetchProjectStatus = (pid: string) =>
  api<any>(`/api/index/${pid}/status`)

export const fetchWorkspaceVibeFiles = (wid: string) =>
  api<{ files: VibeFile[] }>(`/api/workspaces/${wid}/vibe-files`)

export const fetchProjectVibeFiles = (pid: string) =>
  api<{ files: VibeFile[] }>(`/api/projects/${pid}/vibe-files`)

export const updateProjectVibeFile = (pid: string, filename: string, content: string) =>
  api(`/api/projects/${pid}/vibe-files/${filename}`, {
    method: 'PUT',
    body: { content }
  })

export const regenerateProjectContext = (pid: string) =>
  api<{ ok: boolean; updated: string[]; files: VibeFile[] }>(`/api/projects/${pid}/regenerate-context`, {
    method: 'POST'
  })

export const updateVibeFile = (wid: string, filename: string, content: string) =>
  api(`/api/workspaces/${wid}/vibe-files/${filename}`, {
    method: 'PUT',
    body: { content }
  })

export async function createWorkspace(name: string): Promise<Workspace> {
  const data = await api<{ id: string; name: string } | Workspace>('/api/workspaces', {
    method: 'POST',
    body: { name }
  })
  return {
    id: data.id,
    name: data.name || name,
    status: 'pending'
  }
}

export const deleteWorkspace = (wid: string) =>
  api('/api/workspaces/' + wid, { method: 'DELETE' })

export const createProject = (name: string, workspace_id: string) =>
  api<Project>('/api/projects', { method: 'POST', body: { name, workspace_id } })

export const deleteProject = (pid: string) =>
  api('/api/projects/' + pid, { method: 'DELETE' })

export const addRepoQuick = (pid: string, repo_name: string, full_repo: string) =>
  api(`/api/projects/${pid}/repos/quick`, { method: 'POST', body: { repo_name, full_repo } })

export async function setupWorkspace(
  workspaceId: string,
  projectName: string,
  repos: Array<{ url: string; branch: string }>
): Promise<void> {
  const project = await createProject(projectName, workspaceId)

  for (const repo of repos) {
    const repoName = repo.url.split('/').pop()?.replace('.git', '') || 'repo'
    await addRepoQuick(project.id, repoName, repo.url)
  }

  await api(`/api/index/${project.id}`, { method: 'POST' })
}

export const indexProject = (pid: string) =>
  api(`/api/index/${pid}`, { method: 'POST' })

export const runHealthFix = (fixId: string) =>
  api(`/api/health/fix/${fixId}`, { method: 'POST' })

// ── WhatsApp API ────────────────────────────────────────────────────────
export interface WhatsAppStatus {
  status: 'connected' | 'disconnected' | 'qr_pending' | 'connecting'
  connectedPhone?: string
  hasQR?: boolean
}

export const fetchWhatsAppStatus = () =>
  api<WhatsAppStatus>('/api/wa/status')

export const fetchWhatsAppQR = () =>
  api<{ qr?: string }>('/api/wa/qr')

export const connectWhatsApp = (sessionId = 'default') =>
  api('/api/wa/connect', { method: 'POST', body: { sessionId } })

export const disconnectWhatsApp = (sessionId = 'default') =>
  api('/api/wa/disconnect', { method: 'POST', body: { sessionId, deleteSession: false } })

export const logoutWhatsApp = (sessionId = 'default') =>
  api('/api/wa/logout', { method: 'POST', body: { sessionId } })

export const pairWhatsApp = (phone: string, sessionId = 'default') =>
  api<{ code?: string; error?: string }>('/api/wa/pair', { method: 'POST', body: { phone, sessionId } })

// ── Users API ───────────────────────────────────────────────────────────
export interface UserInfo {
  name?: string
  role?: string
  id_type?: string  // phone | email | discord | telegram | slack
}

export const fetchUsers = () =>
  api<Record<string, UserInfo>>('/api/users')

export const addUser = (phone: string, name: string, role: string = 'support', id_type: string = 'phone', workspace_id?: string) =>
  api('/api/users', { method: 'POST', body: { phone, name, role, id_type, workspace_id: workspace_id || null } })

export const deleteUser = (phone: string) =>
  api(`/api/users/${phone}`, { method: 'DELETE' })

// ── Memberships API ─────────────────────────────────────────────────────
export interface Membership {
  projects: Record<string, string>  // projectId -> role
}

export const fetchMemberships = () =>
  api<Record<string, Membership>>('/api/memberships')

export const assignRole = (phone: string, project_id: string, role: string) =>
  api('/api/assign', { method: 'POST', body: { phone, project_id, role } })

export const fetchROIStats = (period: string) =>
  api<any>(`/api/stats/roi?period=${period}`)

// ── Billing API ─────────────────────────────────────────────────────────
export interface BillingSubscription {
  tenant_id: string
  plan: string
  plan_name: string
  price_usd: number
  tasks_limit: number
  tasks_used: number
  tasks_remaining: number
  period_start: string | null
  period_end: string | null
  status: string
  stripe_customer_id: string | null
  available_plans: Array<{ key: string; name: string; price_usd: number; tasks: number }>
}

export const fetchBillingSubscription = () =>
  api<BillingSubscription>('/api/billing/subscription')

export const createBillingCheckout = (plan: string) =>
  api<{ checkout_url: string }>('/api/billing/checkout', { method: 'POST', body: { plan } })

// ── Growth API ────────────────────────────────────────────────────────────
export const fetchReferral = () =>
  api<{ code: string | null; clicks: number; conversions: number }>('/api/referral')

export const fetchShareStats = (period: string) =>
  api<{ period: string; tickets: number; hours_saved: number; money_saved: number; ai_cost: number; roi_x: number }>(`/api/stats/share?period=${period}`)
