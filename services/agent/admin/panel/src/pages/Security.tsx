import { useState } from 'react'
import { Shield, Key, Webhook, RotateCcw, Lock, AlertTriangle } from 'lucide-react'

interface SecurityFeature {
  title: string
  description: string
  icon: React.ComponentType<{ className?: string }>
  color: string
  bg: string
  status: 'planned' | 'coming_soon'
}

export function SecurityPage() {
  const [acknowledged, setAcknowledged] = useState(false)

  const features: SecurityFeature[] = [
    {
      title: 'API Key Management',
      description: 'Generate, rotate, and revoke API keys for programmatic access. Set expiration dates and scope permissions per key.',
      icon: Key,
      color: 'text-blue-400',
      bg: 'bg-blue-500/10',
      status: 'planned',
    },
    {
      title: 'Webhook Secrets',
      description: 'Manage webhook signing secrets for GitHub, Sentry, and other integrations. Verify payload integrity on incoming webhooks.',
      icon: Webhook,
      color: 'text-emerald-400',
      bg: 'bg-emerald-500/10',
      status: 'planned',
    },
    {
      title: 'Admin Token Rotation',
      description: 'Rotate the admin authentication token on a schedule or on-demand. Invalidate old tokens and propagate new ones across services.',
      icon: RotateCcw,
      color: 'text-amber-400',
      bg: 'bg-amber-500/10',
      status: 'planned',
    },
  ]

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-white flex items-center gap-2">
          <Shield className="w-6 h-6 text-red-400" />
          Security
        </h1>
        <p className="text-gray-500 text-sm mt-1">Authentication and secrets management</p>
      </div>

      {/* Warning Banner */}
      <div className="bg-amber-500/5 border border-amber-500/20 rounded-xl p-4 flex items-start gap-3">
        <AlertTriangle className="w-5 h-5 text-amber-400 flex-shrink-0 mt-0.5" />
        <div>
          <div className="text-sm font-medium text-amber-400">Security features are under development</div>
          <p className="text-xs text-gray-400 mt-1">
            The features below are planned for upcoming releases. Currently, security is managed through environment variables and server configuration.
          </p>
        </div>
      </div>

      {/* Feature Cards */}
      <div className="grid grid-cols-1 gap-4">
        {features.map(feature => (
          <div key={feature.title} className="bg-gray-900 border border-gray-800 rounded-xl p-5">
            <div className="flex items-start gap-4">
              <div className={`w-10 h-10 ${feature.bg} rounded-lg flex items-center justify-center flex-shrink-0`}>
                <feature.icon className={`w-5 h-5 ${feature.color}`} />
              </div>
              <div className="flex-1">
                <div className="flex items-center justify-between">
                  <h3 className="text-sm font-semibold text-white">{feature.title}</h3>
                  <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-gray-800 text-gray-400">
                    {feature.status === 'planned' ? 'Planned' : 'Coming Soon'}
                  </span>
                </div>
                <p className="text-sm text-gray-400 mt-1.5 leading-relaxed">{feature.description}</p>
              </div>
            </div>
          </div>
        ))}
      </div>

      {/* Current Security Status */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <h3 className="text-sm font-semibold text-white mb-4 flex items-center gap-2">
          <Lock className="w-4 h-4 text-gray-400" />
          Current Security Measures
        </h3>
        <div className="space-y-3">
          {[
            { measure: 'Admin token authentication', status: 'active' },
            { measure: 'CORS origin restriction', status: 'active' },
            { measure: 'HTTPS enforcement (nginx)', status: 'active' },
            { measure: 'Environment-based secrets', status: 'active' },
            { measure: 'GitHub webhook signature verification', status: 'active' },
          ].map(item => (
            <div key={item.measure} className="flex items-center justify-between py-1.5">
              <span className="text-sm text-gray-300">{item.measure}</span>
              <span className="px-2 py-0.5 rounded text-xs bg-emerald-500/10 text-emerald-400">
                {item.status}
              </span>
            </div>
          ))}
        </div>
      </div>

      {/* Acknowledgment */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <label className="flex items-center gap-3 cursor-pointer">
          <input
            type="checkbox"
            checked={acknowledged}
            onChange={e => setAcknowledged(e.target.checked)}
            className="w-4 h-4 rounded border-gray-700 bg-gray-800 text-orange-500 focus:ring-orange-500/30"
          />
          <span className="text-sm text-gray-400">
            I understand that security features are managed through environment variables and will be available in the admin panel in a future release.
          </span>
        </label>
      </div>
    </div>
  )
}
