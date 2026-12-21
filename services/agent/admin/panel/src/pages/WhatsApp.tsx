import { useState, useEffect } from 'react'
import { MessageSquare, RefreshCw, Circle, Phone, Wifi, ArrowRightLeft } from 'lucide-react'
import { api } from '@/lib/api'

interface WaStatus {
  connected: boolean
  phone?: string
  status?: string
  uptime?: number
}

interface WaProvider {
  provider: string
  connected: boolean
  phone?: string
  available_providers?: string[]
}

export function WhatsAppPage() {
  const [status, setStatus] = useState<WaStatus | null>(null)
  const [provider, setProvider] = useState<WaProvider | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [switching, setSwitching] = useState(false)

  function load() {
    setLoading(true)
    setError('')
    Promise.all([
      api('/api/wa/status').catch(() => null),
      api('/api/wa/provider').catch(() => null),
    ])
      .then(([s, p]) => {
        if (s) setStatus(s)
        if (p) setProvider(p)
        if (!s && !p) setError('Failed to load WhatsApp status')
      })
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  async function switchProvider(newProvider: string) {
    setSwitching(true)
    try {
      await api('/api/wa/provider', { method: 'POST', body: { provider: newProvider } })
      load()
    } catch {
      setError('Failed to switch provider')
    } finally {
      setSwitching(false)
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  if (error && !status && !provider) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[60vh] gap-4">
        <p className="text-red-400 text-sm">{error}</p>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Retry
        </button>
      </div>
    )
  }

  const isConnected = status?.connected || provider?.connected || false
  const currentProvider = provider?.provider || 'unknown'
  const connectedPhone = status?.phone || provider?.phone || 'N/A'
  const availableProviders = provider?.available_providers || ['baileys', 'whatsapp-web.js', 'evolution']

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <MessageSquare className="w-6 h-6 text-green-400" />
            WhatsApp
          </h1>
          <p className="text-gray-500 text-sm mt-1">Connection and provider management</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {/* Connection Status */}
      <div className="grid grid-cols-3 gap-4">
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <div className="flex items-center justify-between mb-3">
            <div className={`w-10 h-10 ${isConnected ? 'bg-emerald-500/10' : 'bg-red-500/10'} rounded-lg flex items-center justify-center`}>
              <Wifi className={`w-5 h-5 ${isConnected ? 'text-emerald-400' : 'text-red-400'}`} />
            </div>
            <Circle className={`w-3 h-3 fill-current ${isConnected ? 'text-emerald-400' : 'text-red-400'}`} />
          </div>
          <div className="text-sm font-semibold text-white">Connection Status</div>
          <div className={`text-lg font-bold mt-1 ${isConnected ? 'text-emerald-400' : 'text-red-400'}`}>
            {isConnected ? 'Connected' : 'Disconnected'}
          </div>
        </div>

        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <div className="flex items-center mb-3">
            <div className="w-10 h-10 bg-blue-500/10 rounded-lg flex items-center justify-center">
              <ArrowRightLeft className="w-5 h-5 text-blue-400" />
            </div>
          </div>
          <div className="text-sm font-semibold text-white">Current Provider</div>
          <div className="text-lg font-bold text-gray-200 mt-1">{currentProvider}</div>
        </div>

        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <div className="flex items-center mb-3">
            <div className="w-10 h-10 bg-purple-500/10 rounded-lg flex items-center justify-center">
              <Phone className="w-5 h-5 text-purple-400" />
            </div>
          </div>
          <div className="text-sm font-semibold text-white">Connected Phone</div>
          <div className="text-lg font-bold text-gray-200 mt-1">{connectedPhone}</div>
        </div>
      </div>

      {/* Provider Switcher */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <h3 className="text-sm font-semibold text-white mb-4">Switch Provider</h3>
        <div className="grid grid-cols-3 gap-3">
          {availableProviders.map(p => (
            <button
              key={p}
              disabled={switching || p === currentProvider}
              onClick={() => switchProvider(p)}
              className={`px-4 py-3 rounded-lg text-sm font-medium border transition-colors ${
                p === currentProvider
                  ? 'border-orange-500/50 bg-orange-500/10 text-orange-400 cursor-default'
                  : 'border-gray-700 bg-gray-800/50 text-gray-300 hover:bg-gray-800 hover:border-gray-600'
              } disabled:opacity-50`}
            >
              {p}
              {p === currentProvider && <span className="ml-2 text-xs text-orange-400/70">(active)</span>}
            </button>
          ))}
        </div>
        {switching && (
          <div className="flex items-center gap-2 mt-3 text-xs text-gray-400">
            <div className="w-3 h-3 border-2 border-orange-500 border-t-transparent rounded-full animate-spin" />
            Switching provider...
          </div>
        )}
      </div>

      {/* Raw Status */}
      {status && (
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-3">Raw Status</h3>
          <pre className="text-xs text-gray-400 font-mono bg-gray-950 rounded-lg p-4 overflow-x-auto">
            {JSON.stringify(status, null, 2)}
          </pre>
        </div>
      )}
    </div>
  )
}
