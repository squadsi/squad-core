import { useState, useEffect } from 'react'
import { Heart, Server, MessageSquare, Database, RefreshCw, Circle, Wifi } from 'lucide-react'
import { api } from '@/lib/api'

interface HealthData {
  agent: string
  whatsapp: string
  database: string
  uptime?: number
  version?: string
}

interface WaProvider {
  provider: string
  connected: boolean
  phone?: string
}

export function HealthPage() {
  const [health, setHealth] = useState<HealthData | null>(null)
  const [waProvider, setWaProvider] = useState<WaProvider | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  function load() {
    setLoading(true)
    setError('')
    Promise.all([
      api('/api/health').catch(() => null),
      api('/api/wa/provider').catch(() => null),
    ])
      .then(([h, wp]) => {
        if (h) setHealth({ agent: 'ok', whatsapp: h.whatsapp || 'unknown', database: h.database || 'unknown', uptime: h.uptime, version: h.version })
        else setError('Failed to load health data')
        if (wp) setWaProvider(wp)
      })
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  const statusColor = (status: string) => {
    if (status === 'ok' || status === 'connected') return 'text-emerald-400'
    if (status === 'degraded') return 'text-amber-400'
    if (status === 'unknown') return 'text-gray-500'
    return 'text-red-400'
  }

  const statusBg = (status: string) => {
    if (status === 'ok' || status === 'connected') return 'bg-emerald-500/10'
    if (status === 'degraded') return 'bg-amber-500/10'
    if (status === 'unknown') return 'bg-gray-500/10'
    return 'bg-red-500/10'
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  if (error && !health) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[60vh] gap-4">
        <p className="text-red-400 text-sm">{error}</p>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Retry
        </button>
      </div>
    )
  }

  const services = [
    { name: 'Agent Service', status: health?.agent || 'unknown', icon: Server, description: 'Core agent processing engine' },
    { name: 'WhatsApp', status: health?.whatsapp || 'unknown', icon: MessageSquare, description: 'WhatsApp messaging service' },
    { name: 'Database', status: health?.database || 'unknown', icon: Database, description: 'PostgreSQL persistence layer' },
  ]

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <Heart className="w-6 h-6 text-red-400" />
            System Health
          </h1>
          <p className="text-gray-500 text-sm mt-1">Real-time service status</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {/* Service Status Cards */}
      <div className="grid grid-cols-3 gap-4">
        {services.map(svc => (
          <div key={svc.name} className="bg-gray-900 border border-gray-800 rounded-xl p-5">
            <div className="flex items-center justify-between mb-4">
              <div className={`w-10 h-10 ${statusBg(svc.status)} rounded-lg flex items-center justify-center`}>
                <svc.icon className={`w-5 h-5 ${statusColor(svc.status)}`} />
              </div>
              <div className="flex items-center gap-1.5">
                <Circle className={`w-2.5 h-2.5 fill-current ${statusColor(svc.status)}`} />
                <span className={`text-xs font-medium ${statusColor(svc.status)}`}>{svc.status}</span>
              </div>
            </div>
            <div className="text-sm font-semibold text-white">{svc.name}</div>
            <div className="text-xs text-gray-500 mt-1">{svc.description}</div>
          </div>
        ))}
      </div>

      {/* WhatsApp Provider Info */}
      {waProvider && (
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-4 flex items-center gap-2">
            <Wifi className="w-4 h-4 text-blue-400" />
            WhatsApp Provider
          </h3>
          <div className="grid grid-cols-3 gap-6">
            <div>
              <div className="text-xs text-gray-500 mb-1">Provider</div>
              <div className="text-sm text-gray-200 font-medium">{waProvider.provider || 'Not configured'}</div>
            </div>
            <div>
              <div className="text-xs text-gray-500 mb-1">Connection</div>
              <div className="flex items-center gap-1.5">
                <Circle className={`w-2 h-2 fill-current ${waProvider.connected ? 'text-emerald-400' : 'text-red-400'}`} />
                <span className={`text-sm ${waProvider.connected ? 'text-emerald-400' : 'text-red-400'}`}>
                  {waProvider.connected ? 'Connected' : 'Disconnected'}
                </span>
              </div>
            </div>
            <div>
              <div className="text-xs text-gray-500 mb-1">Phone</div>
              <div className="text-sm text-gray-200">{waProvider.phone || 'N/A'}</div>
            </div>
          </div>
        </div>
      )}

      {/* System Info */}
      {(health?.uptime !== undefined || health?.version) && (
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-4">System Info</h3>
          <div className="grid grid-cols-2 gap-6">
            {health.uptime !== undefined && (
              <div>
                <div className="text-xs text-gray-500 mb-1">Uptime</div>
                <div className="text-sm text-gray-200">{Math.floor(health.uptime / 3600)}h {Math.floor((health.uptime % 3600) / 60)}m</div>
              </div>
            )}
            {health.version && (
              <div>
                <div className="text-xs text-gray-500 mb-1">Version</div>
                <div className="text-sm text-gray-200 font-mono">{health.version}</div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
