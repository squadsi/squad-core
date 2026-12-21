import { useState, useEffect } from 'react'
import { Link } from 'react-router-dom'
import { Users, Zap, DollarSign, Activity, ArrowUpRight, Circle } from 'lucide-react'
import { api } from '@/lib/api'

interface Stats {
  tenants: number
  tasks_completed: number
  hours_saved: number
  cost_saved: number
}

interface AuditEntry {
  action: string
  actor: string
  project_id: string
  timestamp: string
  status: string
}

interface HealthStatus {
  agent: string
  whatsapp: string
  database: string
}

export function DashboardPage() {
  const [stats, setStats] = useState<Stats>({ tenants: 0, tasks_completed: 0, hours_saved: 0, cost_saved: 0 })
  const [recentActivity, setRecentActivity] = useState<AuditEntry[]>([])
  const [health, setHealth] = useState<HealthStatus>({ agent: 'unknown', whatsapp: 'unknown', database: 'unknown' })
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    Promise.all([
      api('/api/admin/billing/subscriptions').then(d => {
        setStats(s => ({ ...s, tenants: d.subscriptions?.length || 0 }))
      }).catch(() => {}),
      api('/api/stats/roi?period=month').then(d => {
        setStats(s => ({
          ...s,
          tasks_completed: d.tasks_completed || 0,
          hours_saved: d.hours_saved || 0,
          cost_saved: d.cost_saved || 0,
        }))
      }).catch(() => {}),
      api('/api/audit?limit=10').then(d => {
        setRecentActivity(d.entries || d || [])
      }).catch(() => {}),
      api('/api/health').then(d => {
        setHealth({
          agent: 'ok',
          whatsapp: d.whatsapp || 'unknown',
          database: d.database || 'unknown',
        })
      }).catch(() => { setHealth({ agent: 'ok', whatsapp: 'unknown', database: 'unknown' }) }),
    ]).finally(() => setLoading(false))
  }, [])

  const statCards = [
    { label: 'Customers', value: stats.tenants, icon: Users, color: 'text-blue-400', bg: 'bg-blue-500/10' },
    { label: 'Tasks (Month)', value: stats.tasks_completed, icon: Zap, color: 'text-emerald-400', bg: 'bg-emerald-500/10' },
    { label: 'Hours Saved', value: stats.hours_saved, icon: Activity, color: 'text-purple-400', bg: 'bg-purple-500/10' },
    { label: 'Cost Saved', value: `$${stats.cost_saved.toLocaleString()}`, icon: DollarSign, color: 'text-amber-400', bg: 'bg-amber-500/10' },
  ]

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-white">Dashboard</h1>
        <p className="text-gray-500 text-sm mt-1">SquadCode system overview</p>
      </div>

      {/* Stat Cards */}
      <div className="grid grid-cols-4 gap-4">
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

      <div className="grid grid-cols-3 gap-4">
        {/* System Health */}
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-4">System Health</h3>
          <div className="space-y-3">
            {[
              { name: 'Agent Service', status: health.agent },
              { name: 'WhatsApp', status: health.whatsapp },
              { name: 'Database', status: health.database },
            ].map(s => (
              <div key={s.name} className="flex items-center justify-between">
                <span className="text-sm text-gray-400">{s.name}</span>
                <div className="flex items-center gap-1.5">
                  <Circle className={`w-2.5 h-2.5 fill-current ${s.status === 'ok' || s.status === 'connected' ? 'text-emerald-400' : s.status === 'unknown' ? 'text-gray-500' : 'text-red-400'}`} />
                  <span className={`text-xs ${s.status === 'ok' || s.status === 'connected' ? 'text-emerald-400' : 'text-gray-500'}`}>
                    {s.status}
                  </span>
                </div>
              </div>
            ))}
          </div>
          <Link to="/health" className="flex items-center gap-1 text-xs text-orange-400 hover:text-orange-300 mt-4">
            View details <ArrowUpRight className="w-3 h-3" />
          </Link>
        </div>

        {/* Recent Activity */}
        <div className="col-span-2 bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-4">Recent Activity</h3>
          <div className="space-y-2">
            {recentActivity.length === 0 ? (
              <p className="text-sm text-gray-500">No recent activity</p>
            ) : (
              recentActivity.slice(0, 8).map((entry, i) => (
                <div key={i} className="flex items-center justify-between py-1.5 border-b border-gray-800/50 last:border-0">
                  <div className="flex items-center gap-2">
                    <div className={`w-1.5 h-1.5 rounded-full ${entry.status === 'success' ? 'bg-emerald-400' : entry.status === 'failure' ? 'bg-red-400' : 'bg-gray-500'}`} />
                    <span className="text-xs text-gray-300">{entry.action}</span>
                    {entry.project_id && (
                      <span className="text-xs text-gray-500">{entry.project_id.slice(0, 12)}</span>
                    )}
                  </div>
                  <span className="text-xs text-gray-600">
                    {entry.actor || 'system'}
                  </span>
                </div>
              ))
            )}
          </div>
          <Link to="/audit" className="flex items-center gap-1 text-xs text-orange-400 hover:text-orange-300 mt-4">
            View all <ArrowUpRight className="w-3 h-3" />
          </Link>
        </div>
      </div>
    </div>
  )
}
