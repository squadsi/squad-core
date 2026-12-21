import { useState, useEffect } from 'react'
import { TrendingUp, DollarSign, Clock, Zap, RefreshCw, CheckCircle } from 'lucide-react'
import { api } from '@/lib/api'

interface ROIData {
  tasks_completed: number
  hours_saved: number
  cost_saved: number
  recent_tasks: RecentTask[]
}

interface RecentTask {
  task_id?: string
  title?: string
  description?: string
  status?: string
  completed_at?: string
  hours_saved?: number
  project_id?: string
}

export function ROIPage() {
  const [data, setData] = useState<ROIData | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [period, setPeriod] = useState('month')

  function load() {
    setLoading(true)
    setError('')
    api(`/api/stats/roi?period=${period}`)
      .then(d => setData({
        tasks_completed: d.tasks_completed || 0,
        hours_saved: d.hours_saved || 0,
        cost_saved: d.cost_saved || 0,
        recent_tasks: d.recent_tasks || [],
      }))
      .catch(() => setError('Failed to load ROI data'))
      .finally(() => setLoading(false))
  }

  useEffect(load, [period])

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
    { label: 'Tasks Completed', value: data?.tasks_completed || 0, icon: Zap, color: 'text-emerald-400', bg: 'bg-emerald-500/10' },
    { label: 'Hours Saved', value: data?.hours_saved || 0, icon: Clock, color: 'text-purple-400', bg: 'bg-purple-500/10' },
    { label: 'Cost Saved', value: `$${(data?.cost_saved || 0).toLocaleString()}`, icon: DollarSign, color: 'text-amber-400', bg: 'bg-amber-500/10' },
  ]

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <TrendingUp className="w-6 h-6 text-emerald-400" />
            ROI Dashboard
          </h1>
          <p className="text-gray-500 text-sm mt-1">Return on investment metrics</p>
        </div>
        <div className="flex items-center gap-3">
          <select
            value={period}
            onChange={e => setPeriod(e.target.value)}
            className="px-4 py-2 bg-gray-900 border border-gray-800 rounded-lg text-sm text-gray-300 focus:outline-none focus:ring-2 focus:ring-orange-500/30"
          >
            <option value="week">This Week</option>
            <option value="month">This Month</option>
            <option value="quarter">This Quarter</option>
            <option value="year">This Year</option>
          </select>
          <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
            <RefreshCw className="w-4 h-4" /> Refresh
          </button>
        </div>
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

      {/* Recent Tasks */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
        <h3 className="text-sm font-semibold text-white mb-4">Recent Tasks</h3>
        {data?.recent_tasks && data.recent_tasks.length > 0 ? (
          <div className="space-y-2">
            {data.recent_tasks.map((task, i) => (
              <div key={task.task_id || i} className="flex items-center justify-between py-2.5 border-b border-gray-800/50 last:border-0">
                <div className="flex items-center gap-3">
                  <CheckCircle className={`w-4 h-4 ${task.status === 'completed' || task.status === 'done' ? 'text-emerald-400' : 'text-gray-500'}`} />
                  <div>
                    <div className="text-sm text-gray-200">{task.title || task.description || task.task_id || 'Untitled task'}</div>
                    {task.project_id && (
                      <div className="text-xs text-gray-500 font-mono mt-0.5">{task.project_id.slice(0, 16)}</div>
                    )}
                  </div>
                </div>
                <div className="flex items-center gap-4">
                  {task.hours_saved !== undefined && (
                    <span className="text-xs text-purple-400">{task.hours_saved}h saved</span>
                  )}
                  {task.completed_at && (
                    <span className="text-xs text-gray-500">
                      {new Date(task.completed_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })}
                    </span>
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-sm text-gray-500">No recent tasks for this period</p>
        )}
      </div>
    </div>
  )
}
