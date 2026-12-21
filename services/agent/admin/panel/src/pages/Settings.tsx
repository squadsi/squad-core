import { useState, useEffect } from 'react'
import { Settings as SettingsIcon, RefreshCw, Server, Globe, Database, Shield, Eye, EyeOff } from 'lucide-react'
import { api } from '@/lib/api'

interface EnvInfo {
  environment?: string
  version?: string
  debug?: boolean
  database_url?: string
  whatsapp_provider?: string
  github_app_configured?: boolean
  stripe_configured?: boolean
  sentry_configured?: boolean
  cors_origins?: string
  admin_token_set?: boolean
  anthropic_key_set?: boolean
}

export function SettingsPage() {
  const [envInfo, setEnvInfo] = useState<EnvInfo | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [showSensitive, setShowSensitive] = useState(false)

  function load() {
    setLoading(true)
    setError('')
    api('/api/health')
      .then(d => setEnvInfo({
        environment: d.environment || d.env || 'production',
        version: d.version || 'unknown',
        debug: d.debug || false,
        database_url: d.database ? 'configured' : 'not set',
        whatsapp_provider: d.whatsapp_provider || d.wa_provider || 'unknown',
        github_app_configured: d.github_app !== undefined ? !!d.github_app : undefined,
        stripe_configured: d.stripe !== undefined ? !!d.stripe : undefined,
        sentry_configured: d.sentry !== undefined ? !!d.sentry : undefined,
        cors_origins: d.cors_origins || undefined,
        admin_token_set: true,
        anthropic_key_set: d.anthropic !== undefined ? !!d.anthropic : undefined,
      }))
      .catch(() => setError('Failed to load settings'))
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  if (error && !envInfo) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[60vh] gap-4">
        <p className="text-red-400 text-sm">{error}</p>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Retry
        </button>
      </div>
    )
  }

  const configSections = [
    {
      title: 'Environment',
      icon: Server,
      color: 'text-blue-400',
      items: [
        { label: 'Environment', value: envInfo?.environment || 'unknown' },
        { label: 'Version', value: envInfo?.version || 'unknown' },
        { label: 'Debug Mode', value: envInfo?.debug ? 'Enabled' : 'Disabled' },
      ],
    },
    {
      title: 'Services',
      icon: Globe,
      color: 'text-emerald-400',
      items: [
        { label: 'WhatsApp Provider', value: envInfo?.whatsapp_provider || 'unknown' },
        { label: 'GitHub App', value: envInfo?.github_app_configured === undefined ? 'unknown' : envInfo.github_app_configured ? 'Configured' : 'Not configured' },
        { label: 'Stripe', value: envInfo?.stripe_configured === undefined ? 'unknown' : envInfo.stripe_configured ? 'Configured' : 'Not configured' },
        { label: 'Sentry', value: envInfo?.sentry_configured === undefined ? 'unknown' : envInfo.sentry_configured ? 'Configured' : 'Not configured' },
      ],
    },
    {
      title: 'Security',
      icon: Shield,
      color: 'text-amber-400',
      items: [
        { label: 'Admin Token', value: envInfo?.admin_token_set ? 'Set' : 'Not set', sensitive: true },
        { label: 'Anthropic API Key', value: envInfo?.anthropic_key_set === undefined ? 'unknown' : envInfo.anthropic_key_set ? 'Set' : 'Not set', sensitive: true },
        { label: 'CORS Origins', value: envInfo?.cors_origins || 'Not configured' },
      ],
    },
    {
      title: 'Database',
      icon: Database,
      color: 'text-purple-400',
      items: [
        { label: 'Database', value: envInfo?.database_url || 'unknown' },
      ],
    },
  ]

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <SettingsIcon className="w-6 h-6 text-gray-400" />
            Settings
          </h1>
          <p className="text-gray-500 text-sm mt-1">Environment configuration overview</p>
        </div>
        <div className="flex items-center gap-3">
          <button
            onClick={() => setShowSensitive(!showSensitive)}
            className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800"
          >
            {showSensitive ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
            {showSensitive ? 'Hide' : 'Show'} Sensitive
          </button>
          <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
            <RefreshCw className="w-4 h-4" /> Refresh
          </button>
        </div>
      </div>

      {/* Config Sections */}
      <div className="grid grid-cols-2 gap-4">
        {configSections.map(section => (
          <div key={section.title} className="bg-gray-900 border border-gray-800 rounded-xl p-5">
            <h3 className="text-sm font-semibold text-white mb-4 flex items-center gap-2">
              <section.icon className={`w-4 h-4 ${section.color}`} />
              {section.title}
            </h3>
            <div className="space-y-3">
              {section.items.map(item => (
                <div key={item.label} className="flex items-center justify-between">
                  <span className="text-sm text-gray-400">{item.label}</span>
                  <span className={`text-sm font-mono ${item.value === 'Not set' || item.value === 'Not configured' ? 'text-amber-400' : 'text-gray-200'}`}>
                    {'sensitive' in item && item.sensitive && !showSensitive ? '********' : item.value}
                  </span>
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>

      {/* Notice */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <p className="text-xs text-gray-500">
          Settings are read from environment variables and cannot be changed from this panel.
          Update your <span className="font-mono text-gray-400">.env</span> file or Docker Compose configuration to modify these values.
        </p>
      </div>
    </div>
  )
}
