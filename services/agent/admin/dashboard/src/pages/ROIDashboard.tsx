import { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  BarChart3,
  TrendingUp,
  Clock,
  DollarSign,
  Zap,
  RefreshCw,
  Loader2,
  CheckCircle2,
  GitPullRequest,
  Bug,
  Code,
  Share2
} from 'lucide-react'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { fetchROIStats } from '@/lib/api'

interface ROIStats {
  tasks_completed: number
  hours_saved: number
  cost_saved: number
  avg_task_time_minutes: number
  prs_created: number
  bugs_fixed: number
  code_reviews: number
  period: string
}

interface TaskBreakdown {
  type: string
  count: number
  avg_time: number
}

export function ROIDashboardPage() {
  const [stats, setStats] = useState<ROIStats | null>(null)
  const [breakdown, setBreakdown] = useState<TaskBreakdown[]>([])
  const [recentTasks, setRecentTasks] = useState<any[]>([])
  const [loading, setLoading] = useState(true)
  const [period, setPeriod] = useState<'day' | 'week' | 'month'>('week')
  const [sharing, setSharing] = useState(false)
  const [shareUrl, setShareUrl] = useState<string | null>(null)

  const loadStats = useCallback(async () => {
    try {
      const data = await fetchROIStats(period)
      setStats({
        tasks_completed: data.tasks_completed || 0,
        hours_saved: data.hours_saved || 0,
        cost_saved: data.cost_saved || 0,
        avg_task_time_minutes: data.avg_task_time || 0,
        prs_created: data.prs_created || 0,
        bugs_fixed: data.bugs_fixed || 0,
        code_reviews: data.code_reviews || 0,
        period
      })
      setBreakdown(data.breakdown || [])
      setRecentTasks(data.recent_tasks || [])
    } catch (err) {
      // Show zeros when no data available
      setStats({
        tasks_completed: 0,
        hours_saved: 0,
        cost_saved: 0,
        avg_task_time_minutes: 0,
        prs_created: 0,
        bugs_fixed: 0,
        code_reviews: 0,
        period
      })
      setBreakdown([])
    } finally {
      setLoading(false)
    }
  }, [period])

  useEffect(() => {
    loadStats()
  }, [loadStats])

  const handleShare = async () => {
    setSharing(true)
    try {
      const res = await fetch(`/api/stats/share?period=${period}`, { credentials: 'include' })
      if (!res.ok) throw new Error('failed')
      const data = await res.json()
      const url = `${window.location.origin}/roi?tickets=${data.tickets}&hours=${data.hours_saved}&roi=${data.roi_x}`
      setShareUrl(url)
      await navigator.clipboard.writeText(url).catch(() => {})
    } catch {
      // silent
    } finally {
      setSharing(false)
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <Loader2 className="w-8 h-8 animate-spin text-gray-400" />
      </div>
    )
  }

  const statCards = [
    {
      title: 'Tasks Completed',
      value: stats?.tasks_completed || 0,
      icon: CheckCircle2,
      color: 'text-success-600',
      bg: 'bg-success-50'
    },
    {
      title: 'Hours Saved',
      value: stats?.hours_saved || 0,
      suffix: 'hrs',
      icon: Clock,
      color: 'text-primary-600',
      bg: 'bg-primary-50'
    },
    {
      title: 'Cost Saved',
      value: stats?.cost_saved || 0,
      prefix: '$',
      icon: DollarSign,
      color: 'text-warning-600',
      bg: 'bg-warning-50'
    },
    {
      title: 'Avg Task Time',
      value: stats?.avg_task_time_minutes || 0,
      suffix: 'min',
      icon: Zap,
      color: 'text-purple-600',
      bg: 'bg-purple-50'
    },
  ]

  const activityCards = [
    { title: 'PRs Created', value: stats?.prs_created || 0, icon: GitPullRequest, color: 'text-blue-600' },
    { title: 'Bugs Fixed', value: stats?.bugs_fixed || 0, icon: Bug, color: 'text-red-600' },
    { title: 'Code Reviews', value: stats?.code_reviews || 0, icon: Code, color: 'text-green-600' },
  ]

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.3 }}>
      <div className="flex items-center justify-between mb-8">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">ROI Dashboard</h1>
          <p className="text-gray-500 mt-1">Track the value SquadCode delivers to your team</p>
        </div>
        <div className="flex gap-2">
          <div className="flex bg-gray-100 rounded-lg p-1">
            {(['day', 'week', 'month'] as const).map(p => (
              <button
                key={p}
                onClick={() => setPeriod(p)}
                className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${
                  period === p ? 'bg-white shadow text-gray-900' : 'text-gray-500 hover:text-gray-700'
                }`}
              >
                {p.charAt(0).toUpperCase() + p.slice(1)}
              </button>
            ))}
          </div>
          <Button variant="secondary" size="sm" onClick={handleShare} disabled={sharing}>
            {sharing ? <Loader2 className="w-4 h-4 animate-spin" /> : <Share2 className="w-4 h-4" />}
            <span className="ml-1 hidden sm:inline">Share</span>
          </Button>
          <Button variant="secondary" size="sm" onClick={loadStats}>
            <RefreshCw className="w-4 h-4" />
          </Button>
        </div>
      </div>
      {shareUrl && (
        <div className="mb-6 p-3 bg-green-50 border border-green-200 rounded-lg flex items-center justify-between gap-2">
          <span className="text-sm text-green-700 truncate">{shareUrl}</span>
          <button onClick={() => setShareUrl(null)} className="text-green-600 text-xs shrink-0 hover:underline">Dismiss</button>
        </div>
      )}

      {/* Main Stats */}
      <div className="grid grid-cols-1 md:grid-cols-4 gap-4 mb-8">
        {statCards.map((stat, i) => (
          <motion.div
            key={stat.title}
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: i * 0.1 }}
          >
            <Card>
              <CardBody>
                <div className="flex items-center justify-between">
                  <div>
                    <p className="text-sm font-medium text-gray-500">{stat.title}</p>
                    <p className="text-3xl font-bold text-gray-900 mt-1">
                      {stat.prefix}{stat.value.toLocaleString()}{stat.suffix && <span className="text-lg ml-1">{stat.suffix}</span>}
                    </p>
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

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Activity Stats */}
        <Card className="lg:col-span-1">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <TrendingUp className="w-5 h-5 text-primary-500" />
              Activity
            </CardTitle>
          </CardHeader>
          <CardBody className="space-y-4">
            {activityCards.map(card => (
              <div key={card.title} className="flex items-center justify-between">
                <div className="flex items-center gap-3">
                  <card.icon className={`w-5 h-5 ${card.color}`} />
                  <span className="text-gray-600">{card.title}</span>
                </div>
                <span className="text-xl font-bold text-gray-900">{card.value}</span>
              </div>
            ))}
          </CardBody>
        </Card>

        {/* Task Breakdown */}
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <BarChart3 className="w-5 h-5 text-primary-500" />
              Task Breakdown
            </CardTitle>
          </CardHeader>
          <CardBody>
            {breakdown.length === 0 ? (
              <div className="text-center py-8">
                <BarChart3 className="w-12 h-12 text-gray-300 mx-auto mb-3" />
                <p className="text-gray-500">No tasks completed yet</p>
                <p className="text-sm text-gray-400 mt-1">Task breakdown will appear here once work begins</p>
              </div>
            ) : (
            <div className="space-y-4">
              {breakdown.map((item, i) => {
                const maxCount = Math.max(...breakdown.map(b => b.count))
                const percentage = (item.count / maxCount) * 100
                return (
                  <div key={item.type}>
                    <div className="flex items-center justify-between mb-1">
                      <span className="text-sm font-medium text-gray-700">{item.type}</span>
                      <div className="flex items-center gap-2">
                        <span className="text-sm text-gray-500">{item.count} tasks</span>
                        <Badge variant="default">{item.avg_time}m avg</Badge>
                      </div>
                    </div>
                    <div className="w-full bg-gray-100 rounded-full h-2">
                      <motion.div
                        className="bg-primary-500 h-2 rounded-full"
                        initial={{ width: 0 }}
                        animate={{ width: `${percentage}%` }}
                        transition={{ delay: i * 0.1, duration: 0.5 }}
                      />
                    </div>
                  </div>
                )
              })}
            </div>
            )}
          </CardBody>
        </Card>
      </div>

      {/* ROI Calculation */}
      <Card className="mt-6">
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <DollarSign className="w-5 h-5 text-warning-500" />
            ROI Calculation
          </CardTitle>
        </CardHeader>
        <CardBody>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <div className="text-center p-4 bg-gray-50 rounded-xl">
              <p className="text-sm text-gray-500 mb-1">Developer Hourly Rate</p>
              <p className="text-2xl font-bold text-gray-900">$100</p>
              <p className="text-xs text-gray-400">assumed average</p>
            </div>
            <div className="text-center p-4 bg-gray-50 rounded-xl">
              <p className="text-sm text-gray-500 mb-1">Hours Automated</p>
              <p className="text-2xl font-bold text-gray-900">{stats?.hours_saved || 0}</p>
              <p className="text-xs text-gray-400">this {period}</p>
            </div>
            <div className="text-center p-4 bg-success-50 rounded-xl">
              <p className="text-sm text-success-600 mb-1">Total Value</p>
              <p className="text-2xl font-bold text-success-700">${(stats?.cost_saved || 0).toLocaleString()}</p>
              <p className="text-xs text-success-500">saved this {period}</p>
            </div>
          </div>
        </CardBody>
      </Card>
    </motion.div>
  )
}
