import { useState, useEffect } from 'react'
import { FileText, RefreshCw, Filter } from 'lucide-react'
import { api } from '@/lib/api'

interface AuditEntry {
  timestamp: string
  action: string
  actor: string
  project_id: string
  status: string
  target?: string
}

export function AuditLogPage() {
  const [entries, setEntries] = useState<AuditEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [filterAction, setFilterAction] = useState('all')

  function load() {
    setLoading(true)
    setError('')
    api('/api/audit?limit=50')
      .then(d => setEntries(d.entries || d || []))
      .catch(() => setError('Failed to load audit log'))
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  const actions = [...new Set(entries.map(e => e.action))].sort()
  const filtered = filterAction === 'all' ? entries : entries.filter(e => e.action === filterAction)

  const statusDot = (status: string) => {
    if (status === 'success') return 'bg-emerald-400'
    if (status === 'failure' || status === 'error') return 'bg-red-400'
    return 'bg-gray-500'
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  if (error && entries.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[60vh] gap-4">
        <p className="text-red-400 text-sm">{error}</p>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Retry
        </button>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <FileText className="w-6 h-6 text-blue-400" />
            Audit Log
          </h1>
          <p className="text-gray-500 text-sm mt-1">{entries.length} entries</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {/* Filter */}
      <div className="flex gap-3">
        <div className="relative">
          <Filter className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500" />
          <select
            value={filterAction}
            onChange={e => setFilterAction(e.target.value)}
            className="pl-10 pr-8 py-2.5 bg-gray-900 border border-gray-800 rounded-lg text-sm text-gray-300 focus:outline-none focus:ring-2 focus:ring-orange-500/30 appearance-none"
          >
            <option value="all">All Actions</option>
            {actions.map(a => <option key={a} value={a}>{a}</option>)}
          </select>
        </div>
      </div>

      {/* Table */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-800 bg-gray-900/50">
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Timestamp</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Action</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Actor</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Project</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Status</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Target</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-800/50">
            {filtered.map((entry, i) => (
              <tr key={i} className="hover:bg-gray-800/30 transition-colors">
                <td className="px-5 py-3 text-xs text-gray-400 font-mono whitespace-nowrap">
                  {entry.timestamp ? new Date(entry.timestamp).toLocaleString() : '\u2014'}
                </td>
                <td className="px-5 py-3">
                  <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-gray-800 text-gray-300">
                    {entry.action}
                  </span>
                </td>
                <td className="px-5 py-3 text-sm text-gray-300">{entry.actor || 'system'}</td>
                <td className="px-5 py-3 text-xs text-gray-500 font-mono">
                  {entry.project_id ? entry.project_id.slice(0, 16) : '\u2014'}
                </td>
                <td className="px-5 py-3">
                  <div className="flex items-center gap-1.5">
                    <div className={`w-1.5 h-1.5 rounded-full ${statusDot(entry.status)}`} />
                    <span className="text-xs text-gray-400">{entry.status || 'unknown'}</span>
                  </div>
                </td>
                <td className="px-5 py-3 text-xs text-gray-500">{entry.target || '\u2014'}</td>
              </tr>
            ))}
            {filtered.length === 0 && (
              <tr>
                <td colSpan={6} className="px-5 py-12 text-center text-gray-500 text-sm">
                  {filterAction !== 'all' ? 'No entries match this filter' : 'No audit entries yet'}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
