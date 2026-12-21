import React, { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  Plug,
  Plus,
  Trash2,
  RefreshCw,
  Loader2,
  CheckCircle2,
  AlertCircle,
  Github,
  MessageSquare,
  Bell,
  Zap
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'

interface Integration {
  platform: string
  ext_key: string
  workspace_id?: string
  project_id?: string
  config?: Record<string, any>
  created_at?: string
  connected_at?: string
  status?: string
}

// SVG icons for platforms
const JiraIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M11.53 2c0 2.4 1.97 4.35 4.35 4.35h1.78v1.7c0 2.4 1.94 4.34 4.34 4.35V2.84a.84.84 0 0 0-.84-.84H11.53zM6.77 6.8a4.36 4.36 0 0 0 4.34 4.34h1.8v1.72a4.36 4.36 0 0 0 4.34 4.34V7.63a.84.84 0 0 0-.83-.83H6.77zM2 11.6c0 2.4 1.95 4.34 4.35 4.34h1.78v1.72c.01 2.39 1.95 4.34 4.34 4.34v-9.57a.84.84 0 0 0-.84-.83H2z"/>
  </svg>
)

const LinearIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M3 15.055v-.684c.126.053.255.1.386.14a2.52 2.52 0 0 0 1.434.053c.324-.09.604-.263.832-.513.09-.098.21-.326.358-.684l3.926-9.483a.766.766 0 0 1 .715-.482h2.706c.314 0 .593.188.715.482l3.926 9.483c.148.358.267.586.358.684.228.25.508.423.832.513a2.52 2.52 0 0 0 1.434-.053c.131-.04.26-.087.386-.14v.684c0 .314-.255.57-.57.57h-4.146a.57.57 0 0 1-.57-.57v-.684c.304.127.625.183.948.165a1.5 1.5 0 0 0 .877-.305c.105-.084.197-.208.277-.372l.57-1.38H8.607l.57 1.38c.08.164.172.288.277.372.217.175.522.28.877.305.323.018.644-.038.948-.165v.684a.57.57 0 0 1-.57.57H5.57a.57.57 0 0 1-.57-.57V15.055zM12 6.236l-2.385 5.778h4.77L12 6.236z"/>
  </svg>
)

const SentryIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M13.91 2.505c-.873-1.448-2.972-1.448-3.844 0L6.906 8.14a8.752 8.752 0 0 1 4.312 5.168h-1.875a3.75 3.75 0 0 0 3.605 2.715c1.97 0 3.594-1.529 3.737-3.465h1.868c.143 1.936 1.767 3.465 3.737 3.465.21 0 .416-.017.618-.05l-.18-.307a.938.938 0 0 1 .148-1.103l.004-.005a.937.937 0 0 1 1.49.127l.27.462A3.73 3.73 0 0 0 22.29 12a3.75 3.75 0 0 0-3.75-3.75H15.73l4.335-7.438.616 1.055-4.335 7.438h1.815l-4.21-7.8z"/>
  </svg>
)

const SlackIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M5.042 15.165a2.528 2.528 0 0 1-2.52 2.523A2.528 2.528 0 0 1 0 15.165a2.527 2.527 0 0 1 2.522-2.52h2.52v2.52zM6.313 15.165a2.527 2.527 0 0 1 2.521-2.52 2.527 2.527 0 0 1 2.521 2.52v6.313A2.528 2.528 0 0 1 8.834 24a2.528 2.528 0 0 1-2.521-2.522v-6.313zM8.834 5.042a2.528 2.528 0 0 1-2.521-2.52A2.528 2.528 0 0 1 8.834 0a2.528 2.528 0 0 1 2.521 2.522v2.52H8.834zM8.834 6.313a2.528 2.528 0 0 1 2.521 2.521 2.528 2.528 0 0 1-2.521 2.521H2.522A2.528 2.528 0 0 1 0 8.834a2.528 2.528 0 0 1 2.522-2.521h6.312zM18.956 8.834a2.528 2.528 0 0 1 2.522-2.521A2.528 2.528 0 0 1 24 8.834a2.528 2.528 0 0 1-2.522 2.521h-2.522V8.834zM17.688 8.834a2.528 2.528 0 0 1-2.523 2.521 2.527 2.527 0 0 1-2.52-2.521V2.522A2.527 2.527 0 0 1 15.165 0a2.528 2.528 0 0 1 2.523 2.522v6.312zM15.165 18.956a2.528 2.528 0 0 1 2.523 2.522A2.528 2.528 0 0 1 15.165 24a2.527 2.527 0 0 1-2.52-2.522v-2.522h2.52zM15.165 17.688a2.527 2.527 0 0 1-2.52-2.523 2.526 2.526 0 0 1 2.52-2.52h6.313A2.527 2.527 0 0 1 24 15.165a2.528 2.528 0 0 1-2.522 2.523h-6.313z"/>
  </svg>
)

const GoogleDriveIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M4.433 22.396l2-3.464H22l-2 3.464H4.433zm5.566-3.464L6.866 24H2l2-3.468h6zm4.001-6.932L8.866 20h-4l5.134-8.896 4 6.896zM12 1l4.133 7.164H7.867L12 1zm6 10.5l4 6.932h-4l-4-6.932L16 5l4 6.5z"/>
  </svg>
)

const WhatsAppIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M17.472 14.382c-.297-.149-1.758-.867-2.03-.967-.273-.099-.471-.148-.67.15-.197.297-.767.966-.94 1.164-.173.199-.347.223-.644.075-.297-.15-1.255-.463-2.39-1.475-.883-.788-1.48-1.761-1.653-2.059-.173-.297-.018-.458.13-.606.134-.133.298-.347.446-.52.149-.174.198-.298.298-.497.099-.198.05-.371-.025-.52-.075-.149-.669-1.612-.916-2.207-.242-.579-.487-.5-.669-.51-.173-.008-.371-.01-.57-.01-.198 0-.52.074-.792.372-.272.297-1.04 1.016-1.04 2.479 0 1.462 1.065 2.875 1.213 3.074.149.198 2.096 3.2 5.077 4.487.709.306 1.262.489 1.694.625.712.227 1.36.195 1.871.118.571-.085 1.758-.719 2.006-1.413.248-.694.248-1.289.173-1.413-.074-.124-.272-.198-.57-.347m-5.421 7.403h-.004a9.87 9.87 0 01-5.031-1.378l-.361-.214-3.741.982.998-3.648-.235-.374a9.86 9.86 0 01-1.51-5.26c.001-5.45 4.436-9.884 9.888-9.884 2.64 0 5.122 1.03 6.988 2.898a9.825 9.825 0 012.893 6.994c-.003 5.45-4.437 9.884-9.885 9.884m8.413-18.297A11.815 11.815 0 0012.05 0C5.495 0 .16 5.335.157 11.892c0 2.096.547 4.142 1.588 5.945L.057 24l6.305-1.654a11.882 11.882 0 005.683 1.448h.005c6.554 0 11.89-5.335 11.893-11.893a11.821 11.821 0 00-3.48-8.413z"/>
  </svg>
)

const FigmaIcon = () => (
  <svg viewBox="0 0 24 24" className="w-6 h-6" fill="currentColor">
    <path d="M8 24c2.208 0 4-1.792 4-4v-4H8c-2.208 0-4 1.792-4 4s1.792 4 4 4zm0-20c-2.208 0-4 1.792-4 4s1.792 4 4 4h4V4c0-2.208-1.792-4-4-4zm0 8c-2.208 0-4 1.792-4 4s1.792 4 4 4h4v-8H8zm8-8h-4v8h4c2.208 0 4-1.792 4-4s-1.792-4-4-4zm0 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z"/>
  </svg>
)

const PLATFORM_CONFIG: Record<string, { name: string; icon: React.ComponentType; color: string; textColor: string }> = {
  jira: { name: 'Jira', icon: JiraIcon, color: 'bg-blue-500', textColor: 'text-white' },
  linear: { name: 'Linear', icon: LinearIcon, color: 'bg-purple-600', textColor: 'text-white' },
  sentry: { name: 'Sentry', icon: SentryIcon, color: 'bg-purple-900', textColor: 'text-white' },
  github: { name: 'GitHub', icon: Github, color: 'bg-gray-900', textColor: 'text-white' },
  slack: { name: 'Slack', icon: SlackIcon, color: 'bg-[#4A154B]', textColor: 'text-white' },
  google_drive: { name: 'Google Drive', icon: GoogleDriveIcon, color: 'bg-[#1FA463]', textColor: 'text-white' },
  figma: { name: 'Figma', icon: FigmaIcon, color: 'bg-[#1E1E1E]', textColor: 'text-white' },
}

async function api<T = any>(path: string, options: { method?: string; body?: any } = {}): Promise<T> {
  const res = await fetch(path, {
    method: options.method || 'GET',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: options.body ? JSON.stringify(options.body) : undefined,
  })
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json()
}

interface ObsSetting {
  source: string
  action: string
  min_severity: string
}

export function IntegrationsPage() {
  const [integrations, setIntegrations] = useState<Integration[]>([])
  const [loading, setLoading] = useState(true)
  const [showAddModal, setShowAddModal] = useState(false)
  const [selectedPlatform, setSelectedPlatform] = useState<string | null>(null)
  const [formData, setFormData] = useState<Record<string, string>>({})
  const [submitting, setSubmitting] = useState(false)
  const [validating, setValidating] = useState(false)
  const [validationResult, setValidationResult] = useState<{ ok: boolean; message: string } | null>(null)

  // WhatsApp provider state
  const [showWaHelp, setShowWaHelp] = useState(false)
  const [waProvider, setWaProvider] = useState<{
    active: string
    providers: Record<string, any>
  } | null>(null)
  const [waCloudForm, setWaCloudForm] = useState({ phone_number_id: '', access_token: '', verify_token: '' })
  const [waDialogForm, setWaDialogForm] = useState({ api_key: '', phone_display: '' })
  const [waSaving, setWaSaving] = useState(false)
  const [waError, setWaError] = useState<string | null>(null)
  const [waSuccess, setWaSuccess] = useState<string | null>(null)

  // Observability settings
  const [workspaceId, setWorkspaceId] = useState<string>('')
  const [obsSettings, setObsSettings] = useState<Record<string, ObsSetting>>({
    sentry: { source: 'sentry', action: 'ask', min_severity: 'error' },
    grafana: { source: 'grafana', action: 'ask', min_severity: 'error' },
  })
  const [obsSaving, setObsSaving] = useState<string | null>(null)
  const [obsSaved, setObsSaved] = useState<string | null>(null)

  const loadIntegrations = useCallback(async () => {
    try {
      const data = await api<{ integrations: Integration[] }>('/api/integrations')
      setIntegrations(data.integrations || [])
    } catch (err) {
      console.error('Failed to load integrations:', err)
    } finally {
      setLoading(false)
    }
  }, [])

  const loadObsSettings = useCallback(async (wsId: string) => {
    if (!wsId) return
    try {
      const data = await api<{ settings: ObsSetting[] }>(`/api/settings/observability?workspace_id=${encodeURIComponent(wsId)}`)
      const map: Record<string, ObsSetting> = {
        sentry: { source: 'sentry', action: 'ask', min_severity: 'error' },
        grafana: { source: 'grafana', action: 'ask', min_severity: 'error' },
      }
      for (const s of (data.settings || [])) {
        map[s.source] = s
      }
      setObsSettings(map)
    } catch (err) {
      console.error('Failed to load obs settings:', err)
    }
  }, [])

  const loadWaProvider = useCallback(async () => {
    try {
      const data = await fetch('/api/wa/provider').then(r => r.json())
      setWaProvider(data)
    } catch { setWaProvider(null) }
  }, [])

  useEffect(() => {
    loadIntegrations()
    loadWaProvider()
    // Load workspaces to get workspace_id
    api<{ workspaces: Record<string, any> }>('/api/workspaces').then(data => {
      const ids = Object.keys(data.workspaces || {})
      if (ids.length > 0) {
        setWorkspaceId(ids[0])
        loadObsSettings(ids[0])
      }
    }).catch(() => {})
  }, [loadIntegrations, loadObsSettings])

  const platformSlug = (p: string) => p.replace('_', '-')

  const handleValidate = async () => {
    if (!selectedPlatform) return
    setValidating(true)
    setValidationResult(null)
    try {
      const result = await api<{ ok: boolean; message?: string; error?: string }>(
        `/api/integrations/${platformSlug(selectedPlatform)}/validate`,
        { method: 'POST', body: formData }
      )
      setValidationResult({ ok: result.ok, message: result.message || result.error || '' })
    } catch (err) {
      setValidationResult({ ok: false, message: 'Validation failed' })
    } finally {
      setValidating(false)
    }
  }

  const handleConnect = async () => {
    if (!selectedPlatform) return
    setSubmitting(true)
    try {
      await api(`/api/integrations/${platformSlug(selectedPlatform)}/connect`, {
        method: 'POST',
        body: formData
      })
      setShowAddModal(false)
      setSelectedPlatform(null)
      setFormData({})
      setValidationResult(null)
      loadIntegrations()
    } catch (err) {
      console.error('Failed to connect:', err)
    } finally {
      setSubmitting(false)
    }
  }

  const handleDelete = async (platform: string, extKey: string) => {
    if (!confirm(`Remove ${platform} integration?`)) return
    try {
      await api(`/api/integrations/${platform}/${extKey}`, { method: 'DELETE' })
      loadIntegrations()
    } catch (err) {
      console.error('Failed to delete:', err)
    }
  }

  const handleSaveObsSetting = async (source: string) => {
    if (!workspaceId) return
    const setting = obsSettings[source]
    setObsSaving(source)
    setObsSaved(null)
    try {
      await api('/api/settings/observability', {
        method: 'POST',
        body: { workspace_id: workspaceId, source, action: setting.action, min_severity: setting.min_severity },
      })
      setObsSaved(source)
      setTimeout(() => setObsSaved(null), 2000)
    } catch (err) {
      console.error('Failed to save obs setting:', err)
    } finally {
      setObsSaving(null)
    }
  }

  const updateObsSetting = (source: string, field: string, value: string) => {
    setObsSettings(prev => ({ ...prev, [source]: { ...prev[source], [field]: value } }))
  }

  const renderForm = () => {
    switch (selectedPlatform) {
      case 'jira':
        return (
          <>
            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Jira Domain</label>
                <input
                  type="text"
                  placeholder="your-company.atlassian.net"
                  value={formData.domain || ''}
                  onChange={e => setFormData({ ...formData, domain: e.target.value })}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Email</label>
                <input
                  type="email"
                  placeholder="you@company.com"
                  value={formData.email || ''}
                  onChange={e => setFormData({ ...formData, email: e.target.value })}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">API Token</label>
                <input
                  type="password"
                  placeholder="Jira API token"
                  value={formData.token || ''}
                  onChange={e => setFormData({ ...formData, token: e.target.value })}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Project Key</label>
                <input
                  type="text"
                  placeholder="PROJ"
                  value={formData.project_key || ''}
                  onChange={e => setFormData({ ...formData, project_key: e.target.value })}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                />
              </div>
            </div>
          </>
        )
      case 'linear':
        return (
          <div className="space-y-4">
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">API Key</label>
              <input
                type="password"
                placeholder="lin_api_..."
                value={formData.api_key || ''}
                onChange={e => setFormData({ ...formData, api_key: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Team ID (optional)</label>
              <input
                type="text"
                placeholder="team-id"
                value={formData.team_id || ''}
                onChange={e => setFormData({ ...formData, team_id: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
          </div>
        )
      case 'sentry':
        return (
          <div className="space-y-4">
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Auth Token</label>
              <input
                type="password"
                placeholder="sntrys_..."
                value={formData.auth_token || ''}
                onChange={e => setFormData({ ...formData, auth_token: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Organization</label>
              <input
                type="text"
                placeholder="your-org"
                value={formData.org || ''}
                onChange={e => setFormData({ ...formData, org: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Project</label>
              <input
                type="text"
                placeholder="your-project"
                value={formData.project || ''}
                onChange={e => setFormData({ ...formData, project: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
          </div>
        )
      case 'google_drive':
        return (
          <div className="space-y-4">
            <p className="text-sm text-gray-500">
              Allows agents to download files and videos from Google Drive links.
              Get an API key from{' '}
              <span className="font-medium text-gray-700">Google Cloud Console → APIs &amp; Services → Credentials</span>
              {' '}with the Drive API enabled.
            </p>
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">API Key</label>
              <input
                type="password"
                placeholder="AIza..."
                value={formData.api_key || ''}
                onChange={e => setFormData({ ...formData, api_key: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
          </div>
        )
      case 'figma':
        return (
          <div className="space-y-4">
            <p className="text-sm text-gray-500">
              Send Figma links via WhatsApp and the agent will extract the design
              (layout, colors, fonts, spacing) to generate matching code.
              Get a Personal Access Token from{' '}
              <span className="font-medium text-gray-700">Figma → Settings → Personal Access Tokens</span>.
            </p>
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Personal Access Token</label>
              <input
                type="password"
                placeholder="figd_..."
                value={formData.api_key || ''}
                onChange={e => setFormData({ ...formData, api_key: e.target.value })}
                className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
          </div>
        )
      default:
        return null
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <Loader2 className="w-8 h-8 animate-spin text-gray-400" />
      </div>
    )
  }

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.3 }}>
      <div className="flex items-center justify-between mb-8">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Integrations</h1>
          <p className="text-gray-500 mt-1">Connect external services to SquadCode</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" size="sm" onClick={loadIntegrations}>
            <RefreshCw className="w-4 h-4" />
            Refresh
          </Button>
          <Button onClick={() => setShowAddModal(true)}>
            <Plus className="w-4 h-4" />
            Add Integration
          </Button>
        </div>
      </div>

      {/* Available Platforms */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4 mb-8">
        {Object.entries(PLATFORM_CONFIG).map(([key, config]) => {
          const connected = integrations.some(i => i.platform === key)
          const IconComponent = config.icon
          return (
            <Card key={key} className={connected ? 'border-success-200 bg-success-50/30' : ''}>
              <CardBody className="flex items-center gap-4">
                <div className={`w-12 h-12 ${config.color} ${config.textColor} rounded-xl flex items-center justify-center`}>
                  <IconComponent />
                </div>
                <div className="flex-1">
                  <h3 className="font-semibold text-gray-900">{config.name}</h3>
                  <p className="text-sm text-gray-500">
                    {connected ? 'Connected' : 'Not connected'}
                  </p>
                </div>
                {connected ? (
                  <CheckCircle2 className="w-5 h-5 text-success-500" />
                ) : (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      setSelectedPlatform(key)
                      setShowAddModal(true)
                    }}
                  >
                    Connect
                  </Button>
                )}
              </CardBody>
            </Card>
          )
        })}
      </div>

      {/* Connected Integrations */}
      <Card>
        <CardHeader>
          <CardTitle>Connected Integrations</CardTitle>
        </CardHeader>
        {integrations.length === 0 ? (
          <CardBody className="text-center py-12">
            <Plug className="w-12 h-12 text-gray-300 mx-auto mb-4" />
            <p className="text-gray-500">No integrations connected yet</p>
          </CardBody>
        ) : (
          <div className="divide-y divide-gray-200">
            {integrations.map((integration, i) => {
              const config = PLATFORM_CONFIG[integration.platform] || { name: integration.platform, icon: Plug, color: 'bg-gray-500', textColor: 'text-white' }
              const IconComponent = config.icon
              return (
                <div key={i} className="px-6 py-4 flex items-center gap-4">
                  <div className={`w-10 h-10 ${config.color} ${config.textColor} rounded-lg flex items-center justify-center`}>
                    <IconComponent />
                  </div>
                  <div className="flex-1">
                    <h3 className="font-medium text-gray-900">{config.name}</h3>
                    <p className="text-sm text-gray-500">{integration.ext_key}</p>
                  </div>
                  <Badge variant="success">Active</Badge>
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => handleDelete(integration.platform, integration.ext_key)}
                    className="text-error-600 hover:bg-error-50"
                  >
                    <Trash2 className="w-4 h-4" />
                  </Button>
                </div>
              )
            })}
          </div>
        )}
      </Card>

      {/* WhatsApp Provider */}
      <Card className="mb-8">
        <CardHeader>
          <div className="flex items-center gap-2">
            <div className="w-8 h-8 bg-[#25D366] text-white rounded-lg flex items-center justify-center">
              <WhatsAppIcon />
            </div>
            <CardTitle>WhatsApp Provider</CardTitle>
          </div>
          <div className="flex items-center gap-2 mt-1">
            <p className="text-sm text-gray-500">
              Choose between the official WhatsApp Cloud API or Direct Connection (QR scan).
            </p>
            <button
              onClick={() => setShowWaHelp(true)}
              className="text-xs text-primary-600 hover:text-primary-700 font-medium whitespace-nowrap"
            >
              How to set up?
            </button>
          </div>
        </CardHeader>
        <CardBody className="space-y-4">
          {waProvider ? (
            <>
              <div className="flex items-center gap-4">
                <label className="text-sm font-medium text-gray-700">Active Provider:</label>
                <select
                  value={waProvider.active}
                  onChange={async (e) => {
                    setWaSaving(true)
                    setWaError(null)
                    try {
                      await fetch('/api/wa/provider', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ provider: e.target.value }),
                      })
                      setWaSuccess('Provider switched')
                      setTimeout(() => setWaSuccess(null), 2000)
                      loadWaProvider()
                    } catch (err: any) {
                      setWaError(err.message)
                    } finally {
                      setWaSaving(false)
                    }
                  }}
                  className="border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                  disabled={waSaving}
                >
                  <option value="baileys">Direct Connection (QR scan)</option>
                  <option value="360dialog">360dialog (Recommended)</option>
                  <option value="cloudapi">Official Cloud API (Direct Meta)</option>
                </select>
                <Badge variant={waProvider.providers?.[waProvider.active]?.status === 'connected' ? 'success' : 'default'}>
                  {waProvider.providers?.[waProvider.active]?.status || 'unknown'}
                </Badge>
              </div>

              {waProvider.active === 'cloudapi' && (
                <div className="border border-gray-200 rounded-xl p-4 space-y-3">
                  <p className="text-sm text-gray-500">
                    Enter your WhatsApp Cloud API credentials from{' '}
                    <span className="font-medium text-gray-700">Meta Business Manager</span>.
                    Set the webhook URL in Meta to: <code className="bg-gray-100 px-1 rounded text-xs">https://your-domain/webhook/whatsapp</code>
                  </p>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Phone Number ID</label>
                    <input
                      type="text"
                      placeholder="1234567890"
                      value={waCloudForm.phone_number_id}
                      onChange={e => setWaCloudForm(f => ({ ...f, phone_number_id: e.target.value }))}
                      className="w-full px-3 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Permanent Access Token</label>
                    <input
                      type="password"
                      placeholder="EAAx..."
                      value={waCloudForm.access_token}
                      onChange={e => setWaCloudForm(f => ({ ...f, access_token: e.target.value }))}
                      className="w-full px-3 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Webhook Verify Token</label>
                    <input
                      type="text"
                      placeholder="your-verify-token"
                      value={waCloudForm.verify_token}
                      onChange={e => setWaCloudForm(f => ({ ...f, verify_token: e.target.value }))}
                      className="w-full px-3 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    />
                  </div>
                  <Button
                    size="sm"
                    disabled={waSaving || !waCloudForm.phone_number_id || !waCloudForm.access_token}
                    onClick={async () => {
                      setWaSaving(true)
                      setWaError(null)
                      try {
                        const r = await fetch('/api/wa/cloudapi/setup', {
                          method: 'POST',
                          headers: { 'Content-Type': 'application/json' },
                          body: JSON.stringify(waCloudForm),
                        }).then(r => r.json())
                        if (r.ok) {
                          setWaSuccess('Cloud API connected!')
                          setTimeout(() => setWaSuccess(null), 3000)
                          loadWaProvider()
                        } else {
                          setWaError(r.error || 'Connection failed')
                        }
                      } catch (err: any) {
                        setWaError(err.message)
                      } finally {
                        setWaSaving(false)
                      }
                    }}
                  >
                    {waSaving ? <Loader2 className="w-4 h-4 animate-spin mr-1" /> : null}
                    Save & Connect
                  </Button>
                </div>
              )}

              {waProvider.active === '360dialog' && (
                <div className="border border-gray-200 rounded-xl p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <p className="text-sm text-gray-500">
                      Enter your 360dialog API key. Get one at{' '}
                      <span className="font-medium text-gray-700">360dialog.com</span> &rarr; Sign up &rarr; Get API key.
                      <br/>
                      <span className="text-xs text-gray-400">No Meta Developer Portal needed. 360dialog handles everything.</span>
                    </p>
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">D360 API Key</label>
                    <input
                      type="password"
                      placeholder="your-360dialog-api-key"
                      value={waDialogForm.api_key}
                      onChange={e => setWaDialogForm(f => ({ ...f, api_key: e.target.value }))}
                      className="w-full px-3 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Phone Number (display only, optional)</label>
                    <input
                      type="text"
                      placeholder="+1 555 123 4567"
                      value={waDialogForm.phone_display}
                      onChange={e => setWaDialogForm(f => ({ ...f, phone_display: e.target.value }))}
                      className="w-full px-3 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    />
                  </div>
                  <Button
                    size="sm"
                    disabled={waSaving || !waDialogForm.api_key}
                    onClick={async () => {
                      setWaSaving(true)
                      setWaError(null)
                      try {
                        const r = await fetch('/api/wa/360dialog/setup', {
                          method: 'POST',
                          headers: { 'Content-Type': 'application/json' },
                          body: JSON.stringify({
                            ...waDialogForm,
                            webhook_url: `${window.location.origin}/webhook/360dialog`,
                          }),
                        }).then(r => r.json())
                        if (r.ok) {
                          setWaSuccess('360dialog connected!')
                          setTimeout(() => setWaSuccess(null), 3000)
                          loadWaProvider()
                        } else {
                          setWaError(r.error || 'Connection failed')
                        }
                      } catch (err: any) {
                        setWaError(err.message)
                      } finally {
                        setWaSaving(false)
                      }
                    }}
                  >
                    {waSaving ? <Loader2 className="w-4 h-4 animate-spin mr-1" /> : null}
                    Save & Connect
                  </Button>
                </div>
              )}

              {waError && (
                <div className="flex items-center gap-2 text-red-600 text-sm bg-red-50 border border-red-200 rounded-lg px-3 py-2">
                  <AlertCircle className="w-4 h-4" />{waError}
                </div>
              )}
              {waSuccess && (
                <div className="flex items-center gap-2 text-green-600 text-sm bg-green-50 border border-green-200 rounded-lg px-3 py-2">
                  <CheckCircle2 className="w-4 h-4" />{waSuccess}
                </div>
              )}
            </>
          ) : (
            <p className="text-sm text-gray-400">WhatsApp service not reachable</p>
          )}
        </CardBody>
      </Card>

      {/* WhatsApp Cloud API Setup Guide Modal */}
      {showWaHelp && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50" onClick={() => setShowWaHelp(false)}>
          <motion.div
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="bg-white rounded-2xl shadow-xl w-full max-w-2xl mx-4 max-h-[85vh] overflow-y-auto"
            onClick={e => e.stopPropagation()}
          >
            <div className="sticky top-0 bg-white border-b border-gray-200 px-6 py-4 rounded-t-2xl flex items-center justify-between">
              <div className="flex items-center gap-3">
                <div className="w-10 h-10 bg-[#25D366] text-white rounded-xl flex items-center justify-center">
                  <WhatsAppIcon />
                </div>
                <h3 className="text-lg font-bold text-gray-900">WhatsApp Cloud API Setup</h3>
              </div>
              <button onClick={() => setShowWaHelp(false)} className="text-gray-400 hover:text-gray-600 text-xl">&times;</button>
            </div>
            <div className="px-6 py-5 space-y-6 text-sm text-gray-700">

              <div>
                <h4 className="font-semibold text-gray-900 text-base mb-2">Step 1: Create a Meta Business Account</h4>
                <ol className="list-decimal list-inside space-y-1 text-gray-600">
                  <li>Go to <span className="font-medium text-gray-800">business.facebook.com</span></li>
                  <li>Create a Business Account (or use an existing one)</li>
                  <li>Complete business verification if prompted</li>
                </ol>
              </div>

              <div>
                <h4 className="font-semibold text-gray-900 text-base mb-2">Step 2: Set up WhatsApp in Meta Developer Portal</h4>
                <ol className="list-decimal list-inside space-y-1 text-gray-600">
                  <li>Go to <span className="font-medium text-gray-800">developers.facebook.com</span></li>
                  <li>Click <span className="font-medium">"My Apps"</span> &rarr; <span className="font-medium">"Create App"</span></li>
                  <li>Select <span className="font-medium">"Other"</span> &rarr; <span className="font-medium">"Business"</span> type</li>
                  <li>In your app dashboard, click <span className="font-medium">"Add Product"</span> &rarr; <span className="font-medium">"WhatsApp"</span> &rarr; <span className="font-medium">"Set Up"</span></li>
                  <li>You'll see a test phone number — this works immediately for testing</li>
                </ol>
              </div>

              <div>
                <h4 className="font-semibold text-gray-900 text-base mb-2">Step 3: Get your credentials</h4>
                <div className="bg-gray-50 border border-gray-200 rounded-xl p-4 space-y-3">
                  <div>
                    <span className="font-medium text-gray-800">Phone Number ID</span>
                    <p className="text-gray-500 text-xs mt-0.5">Found at: App Dashboard &rarr; WhatsApp &rarr; API Setup &rarr; "Phone number ID"</p>
                  </div>
                  <div>
                    <span className="font-medium text-gray-800">Permanent Access Token</span>
                    <p className="text-gray-500 text-xs mt-0.5">
                      App Dashboard &rarr; WhatsApp &rarr; API Setup &rarr; click <span className="font-medium">"Generate"</span> under "Temporary access token".<br/>
                      For a permanent token: Go to Business Settings &rarr; System Users &rarr; Create a System User &rarr; Generate Token with <code className="bg-gray-100 px-1 rounded">whatsapp_business_messaging</code> permission.
                    </p>
                  </div>
                  <div>
                    <span className="font-medium text-gray-800">Webhook Verify Token</span>
                    <p className="text-gray-500 text-xs mt-0.5">Any string you choose (e.g., <code className="bg-gray-100 px-1 rounded">my-squadcode-verify-2024</code>). You'll enter the same string in both SquadCode and Meta.</p>
                  </div>
                </div>
              </div>

              <div>
                <h4 className="font-semibold text-gray-900 text-base mb-2">Step 4: Configure the webhook in Meta</h4>
                <ol className="list-decimal list-inside space-y-1 text-gray-600">
                  <li>In Meta App Dashboard &rarr; WhatsApp &rarr; <span className="font-medium">"Configuration"</span></li>
                  <li>Under "Webhook", click <span className="font-medium">"Edit"</span></li>
                  <li>Set the Callback URL to:
                    <div className="mt-1 mb-1">
                      <code className="bg-blue-50 text-blue-700 px-3 py-1.5 rounded-lg text-xs block">https://your-domain.com/webhook/whatsapp</code>
                    </div>
                    <span className="text-xs text-gray-400">Replace <code>your-domain.com</code> with your SquadCode server's public URL</span>
                  </li>
                  <li>Enter your <span className="font-medium">Verify Token</span> (same as step 3)</li>
                  <li>Click <span className="font-medium">"Verify and Save"</span></li>
                  <li>Subscribe to the <span className="font-medium">"messages"</span> field</li>
                </ol>
              </div>

              <div>
                <h4 className="font-semibold text-gray-900 text-base mb-2">Step 5: Enter credentials in SquadCode</h4>
                <ol className="list-decimal list-inside space-y-1 text-gray-600">
                  <li>Switch the provider dropdown to <span className="font-medium">"Official Cloud API"</span></li>
                  <li>Enter your Phone Number ID, Access Token, and Verify Token</li>
                  <li>Click <span className="font-medium">"Save & Connect"</span></li>
                  <li>Status should change to <span className="font-medium text-green-600">connected</span></li>
                </ol>
              </div>

              <div className="bg-amber-50 border border-amber-200 rounded-xl p-4">
                <h4 className="font-semibold text-amber-800 mb-1">Important Notes</h4>
                <ul className="list-disc list-inside space-y-1 text-amber-700 text-xs">
                  <li>The test phone number can only send to numbers you add in <span className="font-medium">"To" field</span> on the API Setup page</li>
                  <li>To message anyone, register and verify your own phone number under <span className="font-medium">"Phone Numbers"</span></li>
                  <li>Temporary tokens expire in 24 hours — create a System User token for production</li>
                  <li>Your server must have HTTPS for the webhook to work (Meta rejects HTTP)</li>
                  <li>Free tier: 1,000 service conversations per month</li>
                </ul>
              </div>

            </div>
            <div className="sticky bottom-0 bg-white border-t border-gray-200 px-6 py-4 rounded-b-2xl">
              <Button onClick={() => setShowWaHelp(false)} className="w-full">Got it</Button>
            </div>
          </motion.div>
        </div>
      )}

      {/* Observability Auto-Fix Settings */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Zap className="w-5 h-5 text-primary-600" />
            <CardTitle>Observability Auto-Fix</CardTitle>
          </div>
          <p className="text-sm text-gray-500 mt-1">
            Configure what SquadCode does when Sentry or Grafana fires an alert.
            Use your webhook URL: <code className="bg-gray-100 px-1 rounded text-xs">/webhook/grafana/YOUR_PROJECT_ID</code>
          </p>
        </CardHeader>
        <CardBody className="space-y-6">
          {(['sentry', 'grafana'] as const).map(source => {
            const setting = obsSettings[source]
            const isSaving = obsSaving === source
            const isSaved = obsSaved === source
            return (
              <div key={source} className="border border-gray-200 rounded-xl p-4">
                <div className="flex items-center gap-2 mb-4">
                  {source === 'sentry' ? (
                    <div className="w-8 h-8 bg-purple-900 text-white rounded-lg flex items-center justify-center">
                      <SentryIcon />
                    </div>
                  ) : (
                    <div className="w-8 h-8 bg-orange-500 text-white rounded-lg flex items-center justify-center">
                      <Bell className="w-4 h-4" />
                    </div>
                  )}
                  <span className="font-semibold text-gray-900 capitalize">{source}</span>
                </div>
                <div className="grid grid-cols-2 gap-4 mb-4">
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Action</label>
                    <select
                      value={setting.action}
                      onChange={e => updateObsSetting(source, 'action', e.target.value)}
                      className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    >
                      <option value="ask">Ask me first (WhatsApp)</option>
                      <option value="auto_fix">Auto-fix (open PR immediately)</option>
                      <option value="ignore">Ignore</option>
                    </select>
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Min Severity</label>
                    <select
                      value={setting.min_severity}
                      onChange={e => updateObsSetting(source, 'min_severity', e.target.value)}
                      className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
                    >
                      <option value="fatal">Fatal only</option>
                      <option value="error">Error and above</option>
                      <option value="warning">Warning and above</option>
                      <option value="info">All (info+)</option>
                    </select>
                  </div>
                </div>
                <div className="flex items-center justify-between">
                  <div className="text-xs text-gray-400">
                    {setting.action === 'auto_fix' && 'SquadCode will immediately analyze and open a PR when an alert fires.'}
                    {setting.action === 'ask' && 'You\'ll receive a WhatsApp message asking if you want SquadCode to fix it.'}
                    {setting.action === 'ignore' && 'Alerts from this source will be silently ignored.'}
                  </div>
                  <Button
                    size="sm"
                    onClick={() => handleSaveObsSetting(source)}
                    disabled={isSaving || !workspaceId}
                  >
                    {isSaving ? <Loader2 className="w-4 h-4 animate-spin mr-1" /> : isSaved ? <CheckCircle2 className="w-4 h-4 mr-1 text-green-500" /> : null}
                    {isSaved ? 'Saved!' : 'Save'}
                  </Button>
                </div>
              </div>
            )
          })}
        </CardBody>
      </Card>

      {/* Add Integration Modal */}
      {showAddModal && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50" onClick={() => { setShowAddModal(false); setSelectedPlatform(null); setFormData({}); setValidationResult(null) }}>
          <motion.div
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="bg-white rounded-2xl shadow-xl w-full max-w-md mx-4 p-6"
            onClick={e => e.stopPropagation()}
          >
            {!selectedPlatform ? (
              <>
                <h3 className="text-lg font-bold text-gray-900 mb-6">Select Platform</h3>
                <div className="space-y-2">
                  {Object.entries(PLATFORM_CONFIG).map(([key, config]) => {
                    const IconComponent = config.icon
                    return (
                      <button
                        key={key}
                        onClick={() => setSelectedPlatform(key)}
                        className="w-full flex items-center gap-4 p-4 rounded-xl border border-gray-200 hover:border-primary-300 hover:bg-primary-50/50 transition-all"
                      >
                        <div className={`w-10 h-10 ${config.color} ${config.textColor} rounded-lg flex items-center justify-center`}>
                          <IconComponent />
                        </div>
                        <span className="font-medium text-gray-900">{config.name}</span>
                      </button>
                    )
                  })}
                </div>
              </>
            ) : (
              <>
                <h3 className="text-lg font-bold text-gray-900 mb-6">
                  Connect {PLATFORM_CONFIG[selectedPlatform]?.name}
                </h3>
                {renderForm()}

                {validationResult && (
                  <div className={`mt-4 p-3 rounded-lg flex items-center gap-2 ${validationResult.ok ? 'bg-success-50 text-success-700' : 'bg-error-50 text-error-700'}`}>
                    {validationResult.ok ? <CheckCircle2 className="w-4 h-4" /> : <AlertCircle className="w-4 h-4" />}
                    <span className="text-sm">{validationResult.message || (validationResult.ok ? 'Validation successful!' : 'Validation failed')}</span>
                  </div>
                )}

                <div className="flex justify-end gap-2 mt-6 pt-4 border-t border-gray-200">
                  <Button variant="secondary" onClick={() => { setSelectedPlatform(null); setFormData({}); setValidationResult(null) }}>
                    Back
                  </Button>
                  <Button variant="secondary" onClick={handleValidate} disabled={validating}>
                    {validating ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
                    Validate
                  </Button>
                  <Button onClick={handleConnect} disabled={submitting || !validationResult?.ok}>
                    {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
                    Connect
                  </Button>
                </div>
              </>
            )}
          </motion.div>
        </div>
      )}
    </motion.div>
  )
}
