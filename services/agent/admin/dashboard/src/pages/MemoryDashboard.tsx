import { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  BrainCircuit,
  Sparkles,
  History,
  BarChart2,
  Trash2,
  Download,
  RefreshCw,
  Loader2,
  ChevronDown,
  ChevronUp,
  TrendingUp
} from 'lucide-react'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'

interface MemoryOverview {
  workspace_id: string
  tasks_learned: number
  patterns_extracted: number
  high_confidence: number
  ab_stats: {
    with_memory:    { total: number; success_rate: number }
    without_memory: { total: number; success_rate: number }
    lift: number
  }
}

interface Pattern {
  id: number
  task_type: string
  pattern: string
  occurrences: number
  confidence: number
  created_at: string
}

interface HistoryEntry {
  id: number
  task_summary: string
  root_cause: string
  solution: string
  files_changed: string[]
  patterns_learned: string[]
  project_name: string
  created_at: string
  pr_url: string
}

const TASK_TYPE_COLORS: Record<string, string> = {
  bug_fix:     'bg-red-100 text-red-700',
  feature:     'bg-blue-100 text-blue-700',
  refactor:    'bg-purple-100 text-purple-700',
  performance: 'bg-yellow-100 text-yellow-700',
  security:    'bg-orange-100 text-orange-700',
  test:        'bg-green-100 text-green-700',
  docs:        'bg-gray-100 text-gray-700',
  general:     'bg-slate-100 text-slate-700',
}

function ConfidenceBar({ value }: { value: number }) {
  const pct = Math.round(value * 100)
  const color = pct >= 70 ? 'bg-green-500' : pct >= 50 ? 'bg-yellow-500' : 'bg-red-400'
  return (
    <div className="flex items-center gap-2 mt-1">
      <div className="flex-1 bg-gray-100 rounded-full h-1.5">
        <div className={`${color} h-1.5 rounded-full`} style={{ width: `${pct}%` }} />
      </div>
      <span className="text-xs text-gray-500 w-8 text-right">{pct}%</span>
    </div>
  )
}

export function MemoryDashboardPage() {
  const [overview, setOverview]         = useState<MemoryOverview | null>(null)
  const [patterns, setPatterns]         = useState<Pattern[]>([])
  const [history, setHistory]           = useState<HistoryEntry[]>([])
  const [loading, setLoading]           = useState(true)
  const [extracting, setExtracting]     = useState(false)
  const [tab, setTab]                   = useState<'patterns' | 'history' | 'ab'>('patterns')
  const [expandedEntry, setExpandedEntry] = useState<number | null>(null)
  const [deletingId, setDeletingId]     = useState<number | null>(null)

  const loadAll = useCallback(async () => {
    setLoading(true)
    try {
      const [ov, pt, hi] = await Promise.all([
        fetch('/api/memory/overview', { credentials: 'include' }).then(r => r.json()),
        fetch('/api/memory/patterns', { credentials: 'include' }).then(r => r.json()),
        fetch('/api/memory/history?limit=30', { credentials: 'include' }).then(r => r.json()),
      ])
      setOverview(ov)
      setPatterns(pt.patterns || [])
      setHistory(hi.entries || [])
    } catch {
      // silent — API unavailable during local dev
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { loadAll() }, [loadAll])

  const handleExtract = async () => {
    setExtracting(true)
    try {
      await fetch('/api/memory/extract', { method: 'POST', credentials: 'include' })
      await loadAll()
    } finally {
      setExtracting(false)
    }
  }

  const handleDelete = async (id: number) => {
    setDeletingId(id)
    try {
      await fetch(`/api/memory/patterns/${id}`, { method: 'DELETE', credentials: 'include' })
      setPatterns(prev => prev.filter(p => p.id !== id))
    } finally {
      setDeletingId(null)
    }
  }

  const handleExport = () => {
    window.open('/api/memory/export', '_blank')
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <Loader2 className="w-8 h-8 animate-spin text-gray-400" />
      </div>
    )
  }

  const ab = overview?.ab_stats
  const lift = ab?.lift ?? 0

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.3 }}>
      {/* Header */}
      <div className="flex items-center justify-between mb-8">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2">
            <BrainCircuit className="w-7 h-7 text-primary-600" />
            Agent Memory
          </h1>
          <p className="text-gray-500 mt-1">What your AI agent has learned about your codebase</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" size="sm" onClick={handleExport}>
            <Download className="w-4 h-4 mr-1" /> Export
          </Button>
          <Button variant="secondary" size="sm" onClick={handleExtract} disabled={extracting}>
            {extracting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Sparkles className="w-4 h-4" />}
            <span className="ml-1">Extract Patterns</span>
          </Button>
          <Button variant="secondary" size="sm" onClick={loadAll}>
            <RefreshCw className="w-4 h-4" />
          </Button>
        </div>
      </div>

      {/* Stat cards */}
      <div className="grid grid-cols-1 md:grid-cols-4 gap-4 mb-8">
        {[
          { label: 'Tasks Learned From', value: overview?.tasks_learned ?? 0, icon: History,    color: 'text-blue-600',   bg: 'bg-blue-50' },
          { label: 'Patterns Extracted', value: overview?.patterns_extracted ?? 0, icon: BrainCircuit, color: 'text-purple-600', bg: 'bg-purple-50' },
          { label: 'High Confidence',    value: overview?.high_confidence ?? 0,    icon: Sparkles,  color: 'text-green-600',  bg: 'bg-green-50' },
          { label: 'Memory Lift',        value: `${lift >= 0 ? '+' : ''}${(lift * 100).toFixed(1)}%`, icon: TrendingUp, color: lift >= 0 ? 'text-green-600' : 'text-red-500', bg: lift >= 0 ? 'bg-green-50' : 'bg-red-50' },
        ].map((stat, i) => (
          <motion.div key={stat.label} initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: i * 0.08 }}>
            <Card>
              <CardBody>
                <div className="flex items-center justify-between">
                  <div>
                    <p className="text-sm font-medium text-gray-500">{stat.label}</p>
                    <p className="text-3xl font-bold text-gray-900 mt-1">{stat.value}</p>
                  </div>
                  <div className={`w-12 h-12 ${stat.bg} rounded-xl flex items-center justify-center`}>
                    <stat.icon className={`w-6 h-6 ${stat.color}`} />
                  </div>
                </div>
              </CardBody>
            </Card>
          </motion.div>
        ))}
      </div>

      {/* Tabs */}
      <div className="flex bg-gray-100 rounded-lg p-1 mb-6 w-fit">
        {([['patterns', 'Patterns'], ['history', 'Task History'], ['ab', 'A/B Results']] as const).map(([key, label]) => (
          <button
            key={key}
            onClick={() => setTab(key)}
            className={`px-4 py-1.5 text-sm font-medium rounded-md transition-colors ${
              tab === key ? 'bg-white shadow text-gray-900' : 'text-gray-500 hover:text-gray-700'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* Patterns tab */}
      {tab === 'patterns' && (
        <div className="space-y-3">
          {patterns.length === 0 ? (
            <Card>
              <CardBody>
                <p className="text-gray-400 text-center py-8">
                  No patterns extracted yet. Complete a few tasks and click "Extract Patterns".
                </p>
              </CardBody>
            </Card>
          ) : patterns.map((p, i) => (
            <motion.div key={p.id} initial={{ opacity: 0, x: -8 }} animate={{ opacity: 1, x: 0 }} transition={{ delay: i * 0.03 }}>
              <Card>
                <CardBody>
                  <div className="flex items-start justify-between gap-4">
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-2 mb-1">
                        <span className={`text-xs px-2 py-0.5 rounded-full font-medium ${TASK_TYPE_COLORS[p.task_type] || TASK_TYPE_COLORS.general}`}>
                          {p.task_type}
                        </span>
                        <span className="text-xs text-gray-400">{p.occurrences}× seen</span>
                      </div>
                      <p className="text-sm text-gray-800">{p.pattern}</p>
                      <ConfidenceBar value={p.confidence} />
                    </div>
                    <button
                      onClick={() => handleDelete(p.id)}
                      disabled={deletingId === p.id}
                      className="text-gray-300 hover:text-red-400 transition-colors shrink-0 mt-1"
                      title="Remove pattern"
                    >
                      {deletingId === p.id
                        ? <Loader2 className="w-4 h-4 animate-spin" />
                        : <Trash2 className="w-4 h-4" />
                      }
                    </button>
                  </div>
                </CardBody>
              </Card>
            </motion.div>
          ))}
        </div>
      )}

      {/* History tab */}
      {tab === 'history' && (
        <div className="space-y-3">
          {history.length === 0 ? (
            <Card>
              <CardBody>
                <p className="text-gray-400 text-center py-8">No task history yet.</p>
              </CardBody>
            </Card>
          ) : history.map((entry, i) => (
            <motion.div key={entry.id} initial={{ opacity: 0, x: -8 }} animate={{ opacity: 1, x: 0 }} transition={{ delay: i * 0.03 }}>
              <Card>
                <CardBody>
                  <div
                    className="flex items-center justify-between cursor-pointer"
                    onClick={() => setExpandedEntry(expandedEntry === entry.id ? null : entry.id)}
                  >
                    <div className="flex-1 min-w-0">
                      <p className="text-sm font-medium text-gray-800 truncate">{entry.task_summary}</p>
                      <p className="text-xs text-gray-400 mt-0.5">
                        {entry.project_name} · {entry.created_at ? entry.created_at.slice(0, 10) : ''}
                      </p>
                    </div>
                    {expandedEntry === entry.id
                      ? <ChevronUp className="w-4 h-4 text-gray-400 shrink-0" />
                      : <ChevronDown className="w-4 h-4 text-gray-400 shrink-0" />
                    }
                  </div>
                  {expandedEntry === entry.id && (
                    <div className="mt-4 pt-4 border-t border-gray-100 space-y-3">
                      {entry.root_cause && (
                        <div>
                          <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1">Root Cause</p>
                          <p className="text-sm text-gray-700">{entry.root_cause}</p>
                        </div>
                      )}
                      <div>
                        <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1">Solution</p>
                        <p className="text-sm text-gray-700">{entry.solution}</p>
                      </div>
                      {(entry.files_changed || []).length > 0 && (
                        <div>
                          <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1">Files</p>
                          <div className="flex flex-wrap gap-1">
                            {entry.files_changed.map(f => (
                              <code key={f} className="text-xs bg-gray-100 px-2 py-0.5 rounded">{f}</code>
                            ))}
                          </div>
                        </div>
                      )}
                      {(entry.patterns_learned || []).length > 0 && (
                        <div>
                          <p className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-1">Patterns Learned</p>
                          <ul className="space-y-1">
                            {entry.patterns_learned.map((p, j) => (
                              <li key={j} className="text-sm text-gray-700 flex items-start gap-1">
                                <Sparkles className="w-3 h-3 text-yellow-500 mt-0.5 shrink-0" />{p}
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}
                      {entry.pr_url && (
                        <a href={entry.pr_url} target="_blank" rel="noopener noreferrer"
                          className="text-xs text-primary-600 hover:underline">View PR →</a>
                      )}
                    </div>
                  )}
                </CardBody>
              </Card>
            </motion.div>
          ))}
        </div>
      )}

      {/* A/B Results tab */}
      {tab === 'ab' && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
          {[
            { label: 'With Memory Context', data: ab?.with_memory,    color: 'border-green-200 bg-green-50' },
            { label: 'Without Memory Context', data: ab?.without_memory, color: 'border-gray-200 bg-gray-50' },
          ].map(({ label, data, color }) => (
            <Card key={label}>
              <CardHeader>
                <CardTitle>{label}</CardTitle>
              </CardHeader>
              <CardBody>
                <div className={`rounded-lg border p-4 ${color}`}>
                  <div className="text-3xl font-bold text-gray-900">
                    {data?.total ? `${Math.round((data.success_rate ?? 0) * 100)}%` : '—'}
                  </div>
                  <div className="text-sm text-gray-500 mt-1">success rate</div>
                  <div className="text-xs text-gray-400 mt-1">{data?.total ?? 0} sessions</div>
                </div>
              </CardBody>
            </Card>
          ))}
          <Card className="md:col-span-2">
            <CardBody>
              <div className="flex items-center gap-4">
                <TrendingUp className={`w-8 h-8 ${lift >= 0 ? 'text-green-500' : 'text-red-400'}`} />
                <div>
                  <p className="text-lg font-bold text-gray-900">
                    {lift >= 0 ? '+' : ''}{(lift * 100).toFixed(1)}% lift from memory context
                  </p>
                  <p className="text-sm text-gray-500">
                    {lift > 0
                      ? 'Memory context is improving task success rates.'
                      : lift === 0
                      ? 'Collecting data — check back after more tasks complete.'
                      : 'Negative lift detected — review pattern quality.'}
                  </p>
                </div>
              </div>
            </CardBody>
          </Card>
        </div>
      )}
    </motion.div>
  )
}
