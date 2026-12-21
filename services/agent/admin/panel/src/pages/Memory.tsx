import { useState, useEffect } from 'react'
import { Brain, RefreshCw, BookOpen, GitBranch, FlaskConical, AlertCircle } from 'lucide-react'
import { api } from '@/lib/api'

interface MemoryOverview {
  tasks_learned?: number
  patterns_extracted?: number
  total_memories?: number
  ab_tests?: ABTest[]
  recent_patterns?: Pattern[]
}

interface ABTest {
  name: string
  variant_a?: string
  variant_b?: string
  winner?: string
  confidence?: number
  status?: string
}

interface Pattern {
  pattern: string
  frequency?: number
  source?: string
  created_at?: string
}

export function MemoryPage() {
  const [data, setData] = useState<MemoryOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  function load() {
    setLoading(true)
    setError('')
    api('/api/memory/overview')
      .then(d => setData(d))
      .catch(err => {
        if (err.message?.includes('404')) {
          setData({ tasks_learned: 0, patterns_extracted: 0, total_memories: 0, ab_tests: [], recent_patterns: [] })
        } else {
          setError('Failed to load memory data')
        }
      })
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

  if (error && !data) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[60vh] gap-4">
        <p className="text-red-400 text-sm">{error}</p>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Retry
        </button>
      </div>
    )
  }

  const statCards = [
    { label: 'Tasks Learned', value: data?.tasks_learned ?? 0, icon: BookOpen, color: 'text-blue-400', bg: 'bg-blue-500/10' },
    { label: 'Patterns Extracted', value: data?.patterns_extracted ?? 0, icon: GitBranch, color: 'text-purple-400', bg: 'bg-purple-500/10' },
    { label: 'Total Memories', value: data?.total_memories ?? 0, icon: Brain, color: 'text-emerald-400', bg: 'bg-emerald-500/10' },
  ]

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <Brain className="w-6 h-6 text-purple-400" />
            Memory
          </h1>
          <p className="text-gray-500 text-sm mt-1">Learning and pattern extraction</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {/* Stat Cards */}
      <div className="grid grid-cols-3 gap-4">
        {statCards.map(card => (
          <div key={card.label} className="bg-gray-900 border border-gray-800 rounded-xl p-5">
            <div className="flex items-center justify-between mb-3">
              <div className={`w-10 h-10 ${card.bg} rounded-lg flex items-center justify-center`}>
                <card.icon className={`w-5 h-5 ${card.color}`} />
              </div>
            </div>
            <div className="text-2xl font-bold text-white">{card.value}</div>
            <div className="text-xs text-gray-500 mt-1">{card.label}</div>
          </div>
        ))}
      </div>

      {/* A/B Tests */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <h3 className="text-sm font-semibold text-white mb-4 flex items-center gap-2">
          <FlaskConical className="w-4 h-4 text-amber-400" />
          A/B Tests
        </h3>
        {data?.ab_tests && data.ab_tests.length > 0 ? (
          <div className="space-y-3">
            {data.ab_tests.map((test, i) => (
              <div key={i} className="flex items-center justify-between py-2.5 border-b border-gray-800/50 last:border-0">
                <div>
                  <div className="text-sm text-gray-200 font-medium">{test.name}</div>
                  <div className="text-xs text-gray-500 mt-0.5">
                    {test.variant_a && <span>A: {test.variant_a}</span>}
                    {test.variant_b && <span className="ml-3">B: {test.variant_b}</span>}
                  </div>
                </div>
                <div className="flex items-center gap-3">
                  {test.winner && (
                    <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-emerald-500/10 text-emerald-400">
                      Winner: {test.winner}
                    </span>
                  )}
                  {test.confidence !== undefined && (
                    <span className="text-xs text-gray-400">{(test.confidence * 100).toFixed(0)}% confidence</span>
                  )}
                  <span className={`px-2 py-0.5 rounded text-xs ${test.status === 'active' ? 'bg-blue-500/10 text-blue-400' : 'bg-gray-800 text-gray-500'}`}>
                    {test.status || 'pending'}
                  </span>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <div className="flex items-center gap-2 text-sm text-gray-500">
            <AlertCircle className="w-4 h-4" />
            No A/B tests running
          </div>
        )}
      </div>

      {/* Recent Patterns */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <h3 className="text-sm font-semibold text-white mb-4">Recent Patterns</h3>
        {data?.recent_patterns && data.recent_patterns.length > 0 ? (
          <div className="space-y-2">
            {data.recent_patterns.map((p, i) => (
              <div key={i} className="flex items-center justify-between py-2 border-b border-gray-800/50 last:border-0">
                <div className="text-sm text-gray-300">{p.pattern}</div>
                <div className="flex items-center gap-3">
                  {p.frequency !== undefined && (
                    <span className="text-xs text-gray-500">{p.frequency}x</span>
                  )}
                  {p.source && (
                    <span className="text-xs text-gray-600">{p.source}</span>
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-sm text-gray-500">No patterns extracted yet</p>
        )}
      </div>
    </div>
  )
}
